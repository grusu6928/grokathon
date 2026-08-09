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
from app.ranking.scorer import (
    cosine_similarity,
    peer_endorsement,
    social_of,
    social_reason_chips,
    synth_origin,
    tokenize,
)

log = logging.getLogger("feeder.mixer")

PEER_SYNTH_BOOST = 1.20
PEER_SYNTH_MIN_SIM = 0.25
SELF_SYNTH_BOOST = 1.05

# Fetch pool size before LLM/heuristic rerank; dock loads top-K (default 5).
FETCH_POOL = int(os.environ.get("FEEDER_FETCH_POOL", "20"))
LOAD_TOP_K = int(os.environ.get("FEEDER_LOAD_TOP_K", "5"))
# ---------------------------------------------------------------------------
# Recall-stage weights
#
# This stage truncates to the top RECALL_LIMIT, so anything it drops is invisible
# to the pipeline scorer no matter how the pipeline weights it. Peer and origin
# signals therefore have to be honoured *here* as well, and the recall stage is
# deliberately more generous with them than the pipeline is: over-recall costs
# one extra candidate, under-recall costs the signal entirely.
# ---------------------------------------------------------------------------
RECALL_LIMIT = 50
W_RECALL_SIM = 0.6
W_RECALL_HOT = 0.3
# Saturated peer term maxes out at 0.9 — on par with the whole sim+hotness
# budget (0.6 + 0.3), so a peer-endorsed item survives truncation even with
# mediocre keyword overlap. A single-peer item gets ~0.39, which is comparable
# to a strongly-hot X post; it competes, it does not steamroll.
W_RECALL_PEER = 0.9
RECALL_SYNTH_ORIGIN_ADJ: dict[str, float] = {
    "cohort": 0.35,   # a peer's work sparked this synth post
    "self": -0.20,    # echo of your own prompt — keep, but behind everything else
    "foreign": -5.0,  # defensive: dropped upstream; if seen, sink it outright
}

# --- hotness normalisation (per source_type) -------------------------------
# X engagement counts and in-app endorsement are different scales measured by
# different instruments. Comparing them raw meant a user_post with the
# hardcoded {"likes":0,"reposts":0,"replies":0} scored a constant 1.0 while a
# 100-like X post scored ~6.3 — with hotness at 30% of the recall score, human
# posts were structurally unable to place. Each channel now maps into 0..1
# against its own reference point.
X_ENGAGEMENT_REFERENCE = 2000.0   # weighted X points (~1k likes) reads as 1.0
IN_APP_ENDORSEMENT_REFERENCE = 8.0  # weighted in-app points reads as 1.0
# In-app posts have no like button, so a zero count is *missing data*, not
# measured unpopularity. Impute the neutral midpoint and let real endorsement
# lift above it. X posts get a real measurement, so a genuine zero stays low —
# but not zero, since freshly-scraped posts have had no time to accumulate.
NEUTRAL_HOTNESS = 0.45
X_HOTNESS_FLOOR = 0.10
HOTNESS_HALF_LIFE_H = 12.0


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
                pack_chip = f"Matched: {term[:40]}"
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
        peer = bool(
            (c.get("source_type") or c.get("kind")) == "synthetic_post"
            and triggered_s
            and viewer_s
            and triggered_s != viewer_s
        )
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
Prefer: concrete technical signal, match to session terms, real X over fluff,
diversity of angles (not 5 near-dupes).
Peer multiplayer: when peer_ai=true (synthetic post triggered by another coder on
similar work), prefer it if task_sim/score is solid — shared lab signal, not spam.
Imagine media (image/video) is a plus only when the post is already on-topic.
Demote: spam, engagement bait, off-topic, duplicate angles.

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


def _source_type_of(item: dict[str, Any]) -> str:
    return str(item.get("source_type") or item.get("kind") or "")


def _x_engagement_points(item: dict[str, Any]) -> float:
    """Weighted X engagement (reposts > likes > replies)."""
    met = item.get("metrics") or item.get("engagement") or {}
    if not isinstance(met, dict):
        return 0.0

    def _n(*keys: str) -> int:
        for k in keys:
            v = met.get(k)
            if v is None:
                continue
            try:
                return max(0, int(v))
            except (TypeError, ValueError):
                continue
        return 0

    likes = _n("likes", "like_count")
    rts = _n("reposts", "retweet_count", "rt")
    replies = _n("replies", "reply_count")
    return float(likes * 2 + rts * 3 + replies)


def in_app_endorsement_points(item: dict[str, Any]) -> float:
    """In-app popularity: distinct peers who saved it + summed endorse weight.

    This is the stand-in for the like counts in-app posts can never earn.
    """
    s = social_of(item)
    try:
        peers = max(0.0, float(s.get("peer_count") or 0))
    except (TypeError, ValueError):
        peers = 0.0
    try:
        weight = max(0.0, float(s.get("endorse_weight") or 0.0))
    except (TypeError, ValueError):
        weight = 0.0
    try:
        stores = max(0.0, float(item.get("store_count") or 0))
    except (TypeError, ValueError):
        stores = 0.0
    return peers * 2.0 + weight + stores


def hotness(item: dict[str, Any]) -> float:
    """Popularity in 0..1, normalised per source_type, then decayed by age.

    X posts are scored against X engagement; in-app posts (user_post,
    synthetic_post) are scored against in-app endorsement, with a neutral
    imputation when no one has endorsed them yet — they must not be pinned to
    the floor just because the app has no like button.
    """
    st = _source_type_of(item)
    x_points = _x_engagement_points(item)
    inapp_points = in_app_endorsement_points(item)

    x_norm = math.log1p(x_points) / math.log1p(X_ENGAGEMENT_REFERENCE)
    inapp_norm = math.log1p(inapp_points) / math.log1p(IN_APP_ENDORSEMENT_REFERENCE)

    if st == "x_post":
        base = max(x_norm, X_HOTNESS_FLOOR)
        # A peer saving an X post is still an endorsement — let it lift.
        if inapp_points > 0.0:
            base = max(base, inapp_norm)
    else:
        base = max(NEUTRAL_HOTNESS, inapp_norm)
        # Honour real X metrics if an in-app item happens to carry them
        # (e.g. a quoted/reposted X item stored as a user_post).
        if x_points > 0.0:
            base = max(base, x_norm)

    base = max(0.0, min(1.0, base))

    # recency decay (assume created_at or default recent)
    ca = item.get("created_at") or ""
    if "T" in ca and "Z" in ca:
        try:
            from datetime import datetime, timezone

            dt = datetime.fromisoformat(ca.replace("Z", "+00:00"))
            age_h = (datetime.now(timezone.utc) - dt).total_seconds() / 3600
            base *= math.exp(-age_h / HOTNESS_HALF_LIFE_H)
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

        # Peer endorsement — the reason cohort items were fetched at all.
        # Deliberately NOT relevance-gated here (the pipeline scorer gates it):
        # this stage only decides *membership* in the top-RECALL_LIMIT set, and
        # the pipeline re-sorts from scratch, so an off-topic peer pick riding
        # in costs one candidate slot while dropping one loses the signal for good.
        peer = peer_endorsement(item)

        # synth origin — peer-sparked boosted, self-sparked damped, foreign sunk.
        origin_adj = RECALL_SYNTH_ORIGIN_ADJ.get(synth_origin(item), 0.0)

        final_score = (
            sim * W_RECALL_SIM
            + h * W_RECALL_HOT
            + peer * W_RECALL_PEER
            + origin_adj
            + penalty
        ) * boost
        item = dict(item)
        item["score"] = round(final_score, 3)
        item.setdefault("hotness", h)
        item.setdefault("task_sim", round(sim, 3))
        if peer > 0.0:
            item.setdefault("peer_signal", round(peer, 3))
        chips = social_reason_chips(item)
        if chips:
            existing = list(item.get("reason_chips") or [])
            item["reason_chips"] = existing + [c for c in chips if c not in existing]
        scored.append((final_score, item))

    scored.sort(key=lambda x: -x[0])
    # Wide pool: routes.py LLM-reranks these down to LOAD_TOP_K.
    result = [it for _, it in scored[: max(FETCH_POOL, RECALL_LIMIT)]]
    log.debug("merge_and_score: %d candidates -> %d scored", len(candidates), len(result))
    return result
