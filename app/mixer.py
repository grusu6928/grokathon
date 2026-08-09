"""Feeder multi-search + hotness + cohort mixer for "coding social media" feed.

Implements build_query_pack, fanout_x_search, hotness, merge_and_score, llm_rerank.
Wires diverse X fanout (~20 candidates), LLM rerank → top 5, mute penalties, diversity.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
from typing import Any

import httpx

from app.sources.search_terms import curate_search_terms, expand_query_variants
from app.sources.x_api import fetch_x_posts
from app.ranking.scorer import cosine_similarity, tokenize

log = logging.getLogger("feeder.mixer")

PEER_SYNTH_BOOST = 1.20
PEER_SYNTH_MIN_SIM = 0.25
SELF_SYNTH_BOOST = 1.05

# Fetch pool size before LLM/heuristic rerank; dock loads top-K (default 5).
FETCH_POOL = int(os.environ.get("FEEDER_FETCH_POOL", "20"))
LOAD_TOP_K = int(os.environ.get("FEEDER_LOAD_TOP_K", "5"))


def build_query_pack(context: dict[str, Any], mutes: list[str]) -> list[str]:
    """Build 6–10 diverse X queries from prompts + variants, strip mutes."""
    ctx = dict(context or {})
    if "recent_prompts" not in ctx:
        ctx["recent_prompts"] = []
    terms = curate_search_terms(ctx, limit=10, mutes=mutes)
    # Expand each base term into alternate phrasings for multi-param search
    expanded: list[str] = []
    for t in terms:
        expanded.append(t)
        for v in expand_query_variants(t)[:2]:
            expanded.append(v)
    muted_set = {m.lower() for m in mutes or []}
    clean_terms: list[str] = []
    for t in expanded:
        if any(mut in t.lower() for mut in muted_set):
            continue
        clean_terms.append(t)
    seen: set[str] = set()
    pack: list[str] = []
    for t in clean_terms:
        key = t.lower()
        if key not in seen:
            seen.add(key)
            pack.append(t)
            if len(pack) >= 10:
                break
    log.info("build_query_pack -> %d terms: %s", len(pack), pack[:6])
    return pack or [
        "coding tools",
        "developer workflow",
        "ai coding",
        "rust async",
        "tui terminal",
    ]


def fanout_x_search(
    terms: list[str],
    mutes: list[str],
    max_per: int = 4,
    pool_cap: int | None = None,
) -> list[dict[str, Any]]:
    """Fetch X posts across many search params; aim for ~FETCH_POOL candidates."""
    if not terms:
        terms = ["programming"]
    # mutes reserved for query-side filtering in callers; keep signature stable
    _ = mutes
    cap = pool_cap if pool_cap is not None else FETCH_POOL
    all_posts: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    n_terms = min(len(terms), 10)
    per = max(2, min(max_per, max(2, cap // max(n_terms, 1))))
    for term in terms[:n_terms]:
        if len(all_posts) >= cap:
            break
        try:
            posts = fetch_x_posts([term], max_per_term=per, timeout_s=8.0)
            for p in posts:
                pid = str(p.get("id") or "")
                if pid and pid in seen_ids:
                    continue
                if pid:
                    seen_ids.add(pid)
                p = dict(p)
                p.setdefault("search_terms", [term])
                feed = p.setdefault("feed", {})
                st = list(feed.get("search_terms") or p.get("search_terms") or [])
                if term not in st:
                    st.append(term)
                feed["search_terms"] = st
                chips = list(p.get("reason_chips") or feed.get("reason_chips") or [])
                if "From X" not in chips:
                    chips.insert(0, "From X")
                from app.sources.search_terms import is_good_match_label

                label = term.strip()[:48]
                if is_good_match_label(label):
                    pack_chip = f"Matched: {label}"
                    if pack_chip not in chips:
                        chips.append(pack_chip)
                p["reason_chips"] = chips
                feed["reason_chips"] = chips
                all_posts.append(p)
        except Exception as e:
            log.warning("fanout_x_search term=%s failed: %s", term, e)
    log.info("fanout_x_search terms=%d returned=%d cap=%d", n_terms, len(all_posts), cap)
    return all_posts[:cap]


def llm_rerank(
    candidates: list[dict[str, Any]],
    query_text: str,
    *,
    top_k: int | None = None,
    context: dict[str, Any] | None = None,
    viewer_id: str | None = None,
) -> list[dict[str, Any]]:
    """Rerank a pool of ~20 candidates down to top_k (default 5) via Grok.

    Falls back to score/hotness order if no API key or LLM fails.
    Honors peer-multiplayer signals (triggered_by ≠ viewer) already scored in merge_and_score.
    """
    k = top_k if top_k is not None else LOAD_TOP_K
    k = max(1, min(k, 25))
    if not candidates:
        return []
    if len(candidates) <= k:
        return list(candidates)

    key = (os.environ.get("XAI_API_KEY") or "").strip()
    if not key or os.environ.get("FEEDER_FIXTURE_MODE", "0").lower() in {"1", "true", "yes"}:
        return _heuristic_top(candidates, k)

    viewer_s = str(viewer_id).strip() if viewer_id else ""
    cards = []
    for i, c in enumerate(candidates[:FETCH_POOL]):
        author = (c.get("author") or {}).get("handle") or "?"
        text = (c.get("text") or c.get("body_md") or c.get("title") or "")[:280]
        terms = c.get("search_terms") or (c.get("feed") or {}).get("search_terms") or []
        prov = c.get("provenance") if isinstance(c.get("provenance"), dict) else {}
        triggered = prov.get("triggered_by") or ""
        triggered_s = str(triggered).strip() if triggered else ""
        is_synth = (c.get("source_type") or c.get("kind")) == "synthetic_post"
        peer = bool(is_synth and triggered_s and viewer_s and triggered_s != viewer_s)
        # Align with merge_and_score: peer only "counts" if already scored on-topic
        if peer:
            pr = c.get("peer_rel")
            ts = c.get("task_sim")
            chips_l = [str(x) for x in (c.get("reason_chips") or [])]
            if "Peer AI" not in chips_l and not (
                (pr is not None and float(pr) >= PEER_SYNTH_MIN_SIM)
                or (ts is not None and float(ts) >= PEER_SYNTH_MIN_SIM)
            ):
                peer = False
        media = c.get("media") or []
        if isinstance(media, dict):
            media_kinds = [media.get("kind")] if media.get("kind") else []
        elif isinstance(media, list):
            media_kinds = [m.get("kind") for m in media if isinstance(m, dict) and m.get("kind")]
        else:
            media_kinds = []
        cards.append(
            {
                "i": i,
                "id": str(c.get("id") or i),
                "handle": author,
                "kind": c.get("kind") or c.get("source_type") or "?",
                "text": text,
                "terms": terms[:3],
                "score": c.get("score"),
                "task_sim": c.get("task_sim"),
                "triggered_by": triggered_s or None,
                "peer_ai": peer,
                "media": media_kinds[:3],
                "chips": list(c.get("reason_chips") or [])[:6],
            }
        )

    prompts = []
    if context:
        rp = context.get("recent_prompts") or []
        if isinstance(rp, list):
            prompts = [str(p)[:120] for p in rp[:4]]
        elif rp:
            prompts = [str(rp)[:120]]

    user_msg = f"""You rank developer-feed posts for relevance to the user's live coding session.

Session query: {query_text[:500]!r}
Recent prompts: {prompts!r}
Viewer id: {viewer_s or "unknown"}

Candidates (JSON):
{json.dumps(cards, ensure_ascii=False)[:12000]}

Pick the best {k} posts a sharp engineer would want next, ordered best-first.
Prefer: concrete technical signal, match to session terms,
diversity of angles (not 5 near-dupes).
CRITICAL: If ANY candidate is kind/source synthetic_post (or peer_ai=true),
include at least ONE synthetic_post in the top {k}. AI posts are required in the dock.
Peer multiplayer: when peer_ai=true and on-topic, rank it highly.
Imagine media is a plus only when the post is already on-topic.
Demote: spam, engagement bait, off-topic, duplicate angles, and posts that only
share a stopword with the query (e.g. "give"/"more"/"tell").

Return ONLY JSON: {{"order": [<candidate i integers>], "why": "one short sentence"}}
"""
    model = os.environ.get("XAI_MODEL", "grok-4-fast")
    base = os.environ.get("XAI_BASE_URL", "https://api.x.ai/v1").rstrip("/")
    try:
        with httpx.Client(timeout=35.0) as client:
            r = client.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "model": model,
                    "temperature": 0.2,
                    "messages": [
                        {
                            "role": "system",
                            "content": "You are Feeder's ranking judge. JSON only.",
                        },
                        {"role": "user", "content": user_msg},
                    ],
                },
            )
            r.raise_for_status()
            content = r.json()["choices"][0]["message"]["content"]
        order = _parse_order(content, n=len(cards))
        if not order:
            log.warning("llm_rerank empty order — heuristic fallback")
            return _heuristic_top(candidates, k)
        out: list[dict[str, Any]] = []
        used: set[int] = set()
        for idx in order:
            if idx in used or idx < 0 or idx >= len(candidates):
                continue
            used.add(idx)
            item = dict(candidates[idx])
            item["rerank_pos"] = len(out) + 1
            chips = list(item.get("reason_chips") or [])
            if "LLM rank" not in chips:
                chips.append("LLM rank")
            item["reason_chips"] = chips
            feed = item.setdefault("feed", {})
            feed["reason_chips"] = list(feed.get("reason_chips") or chips)
            out.append(item)
            if len(out) >= k:
                break
        if len(out) < k:
            for c in _heuristic_top(candidates, k * 2):
                cid = str(c.get("id"))
                if any(str(o.get("id")) == cid for o in out):
                    continue
                out.append(c)
                if len(out) >= k:
                    break
        log.info("llm_rerank pool=%d -> %d", len(candidates), len(out))
        return out[:k]
    except Exception as e:
        log.warning("llm_rerank failed: %s", e)
        return _heuristic_top(candidates, k)


def _heuristic_top(candidates: list[dict[str, Any]], k: int) -> list[dict[str, Any]]:
    def key(c: dict[str, Any]) -> float:
        s = float(c.get("score") or 0)
        h = float(c.get("hotness") or 0)
        return s * 2 + h

    ranked = sorted(candidates, key=key, reverse=True)
    return list(ranked[:k])


def _parse_order(content: str, *, n: int) -> list[int]:
    content = (content or "").strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", content)
        if not m:
            m2 = re.search(r"\[[\s\d,]+\]", content)
            if m2:
                try:
                    arr = json.loads(m2.group(0))
                    return [int(x) for x in arr if isinstance(x, (int, float)) and 0 <= int(x) < n]
                except Exception:
                    return []
            return []
        try:
            data = json.loads(m.group(0))
        except json.JSONDecodeError:
            return []
    order = data.get("order") if isinstance(data, dict) else data
    if not isinstance(order, list):
        return []
    out: list[int] = []
    for x in order:
        try:
            i = int(x)
        except (TypeError, ValueError):
            continue
        if 0 <= i < n:
            out.append(i)
    return out


def hotness(item: dict[str, Any]) -> float:
    """Hotness from metrics (likes/rts/replies) + recency bias."""
    met = item.get("metrics") or item.get("engagement") or {}
    likes = int(met.get("likes") or met.get("like_count") or 0)
    rts = int(met.get("reposts") or met.get("retweet_count") or met.get("rt") or 0)
    replies = int(met.get("replies") or met.get("reply_count") or 0)
    base = math.log1p(likes * 2 + rts * 3 + replies) + 1.0
    ca = item.get("created_at") or ""
    if "T" in ca and "Z" in ca:
        try:
            from datetime import datetime, timezone

            dt = datetime.fromisoformat(ca.replace("Z", "+00:00"))
            age_h = (datetime.now(timezone.utc) - dt).total_seconds() / 3600
            base *= math.exp(-age_h / 12.0)
        except Exception:
            pass
    return round(base, 3)


def merge_and_score(
    candidates: list[dict[str, Any]],
    query_text: str = "",
    query_emb: list[float] | None = None,
    mutes: list[str] | None = None,
    boosts: list[str] | None = None,
    dismissed_ids: set[str] | None = None,
    viewer_id: str | None = None,
) -> list[dict[str, Any]]:
    """Score candidates with hotness + task sim + mute penalty + boosts. Add diversity via simple dedupe."""
    mutes = mutes or []
    boosts = boosts or []
    dismissed = dismissed_ids or set()
    mute_set = {m.lower() for m in mutes}
    scored: list[tuple[float, dict[str, Any]]] = []
    seen = set()

    q_tokens = tokenize(query_text) if query_text else set()

    for item in candidates:
        iid = str(item.get("id", ""))
        if iid in seen or iid in dismissed:
            continue
        seen.add(iid)

        sim = 0.6
        i_emb = item.get("embedding")
        if query_emb and i_emb:
            try:
                sim = max(0.0, min(1.0, cosine_similarity(query_emb, i_emb)))
            except Exception:
                pass
        elif q_tokens:
            i_text = (item.get("title") or "") + " " + (item.get("body_md") or item.get("text") or "")
            i_toks = tokenize(i_text)
            inter = len(q_tokens & i_toks)
            sim = inter / max(len(q_tokens | i_toks), 1) if i_toks else 0.3

        h = hotness(item)

        penalty = 0.0
        item_text = (
            (item.get("title") or "")
            + " "
            + (item.get("body_md") or "")
            + " "
            + str(item.get("author", {}).get("handle", ""))
        )
        for mut in mute_set:
            if mut in item_text.lower():
                penalty -= 0.8
                break

        boost = 1.0
        author_h = str(item.get("author", {}).get("handle", "")).lower()
        if any(b.lower() in author_h or b.lower() in item_text.lower() for b in boosts):
            boost = 1.5

        st = str(item.get("source_type") or item.get("kind") or "")
        prov = item.get("provenance") if isinstance(item.get("provenance"), dict) else {}
        triggered = prov.get("triggered_by") or prov.get("triggered_by_user_id")
        triggered_s = str(triggered).strip() if triggered else ""
        viewer_s = str(viewer_id).strip() if viewer_id else ""

        peer_synth = (
            st == "synthetic_post"
            and bool(triggered_s)
            and bool(viewer_s)
            and triggered_s != viewer_s
        )
        self_synth = (
            st == "synthetic_post"
            and bool(triggered_s)
            and bool(viewer_s)
            and triggered_s == viewer_s
        )

        # Peer relevance: full-body Jaccard dilutes long synth posts. Also use
        # title / topic_key / search_terms overlap so multiplayer chips fire when
        # the *topic* matches even if embeddings are missing.
        peer_rel = sim
        if peer_synth and q_tokens:
            title = item.get("title") or ""
            topic = str(item.get("topic_key") or "").replace("-", " ")
            terms = item.get("search_terms") or (item.get("feed") or {}).get("search_terms") or []
            focus = " ".join(
                [title, topic] + [str(t) for t in (terms if isinstance(terms, list) else [])[:4]]
            )
            focus_toks = tokenize(focus)
            if focus_toks:
                focus_sim = len(q_tokens & focus_toks) / max(len(q_tokens | focus_toks), 1)
                peer_rel = max(peer_rel, focus_sim)
            # Any meaningful query token in title/topic counts as on-topic peer
            focus_l = focus.lower()
            if any(len(t) >= 3 and t in focus_l for t in q_tokens):
                peer_rel = max(peer_rel, PEER_SYNTH_MIN_SIM)

        peer_on_topic = peer_synth and peer_rel >= PEER_SYNTH_MIN_SIM

        if peer_on_topic:
            boost *= PEER_SYNTH_BOOST
        elif self_synth:
            boost *= SELF_SYNTH_BOOST

        final_score = (sim * 0.6 + h * 0.3 + penalty) * boost
        item = dict(item)
        item["score"] = round(final_score, 3)
        item.setdefault("hotness", h)
        item.setdefault("task_sim", round(sim, 3))
        if peer_synth:
            item["peer_rel"] = round(peer_rel, 3)

        if peer_on_topic:
            # Preserve concurrent chips (Imagine, Matched:, LLM rank, pack terms)
            existing = item.get("reason_chips") or []
            if not isinstance(existing, list):
                existing = []
            other = [c for c in existing if str(c) not in ("AI", "Peer AI")]
            chips = ["Peer AI", "AI"] + other
            item["reason_chips"] = chips
            feed = item.get("feed") if isinstance(item.get("feed"), dict) else {}
            feed = dict(feed)
            # Keep feed chips in sync but do not drop Imagine / media labels
            feed_other = [
                c
                for c in (feed.get("reason_chips") or existing)
                if str(c) not in ("AI", "Peer AI")
            ]
            feed["reason_chips"] = ["Peer AI", "AI"] + feed_other
            item["feed"] = feed

        scored.append((final_score, item))

    scored.sort(key=lambda x: -x[0])
    # Keep a wide pool for LLM rerank (FETCH_POOL), not just top-10
    result = [it for _, it in scored[: max(FETCH_POOL, 50)]]
    log.debug("merge_and_score: %d candidates -> %d scored", len(candidates), len(result))
    return result
