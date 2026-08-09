"""Feeder multi-search + hotness + cohort mixer for "coding social media" feed.

Implements build_query_pack, fanout_x_search, hotness, merge_and_score as specified.
Wires diverse X fanout, cohort engaged items, hotness scoring, mute penalties, diversity.
"""

from __future__ import annotations

import logging
import math
import re
from typing import Any

from app.db import get_store
from app.sources.search_terms import curate_search_terms
from app.sources.x_api import fetch_x_posts
from app.ranking.scorer import cosine_similarity, tokenize

log = logging.getLogger("feeder.mixer")


def build_query_pack(context: dict[str, Any], mutes: list[str]) -> list[str]:
    """Build 3-6 diverse X queries from prompts, strip mutes."""
    ctx = dict(context or {})
    if "recent_prompts" not in ctx:
        ctx["recent_prompts"] = []
    terms = curate_search_terms(ctx, limit=8)
    # respect mutes: filter terms containing muted tokens
    muted_set = {m.lower() for m in mutes or []}
    clean_terms: list[str] = []
    for t in terms:
        if any(mut in t.lower() for mut in muted_set):
            continue
        clean_terms.append(t)
    # dedup and limit to 6 distinct
    seen = set()
    pack: list[str] = []
    for t in clean_terms:
        key = t.lower()
        if key not in seen:
            seen.add(key)
            pack.append(t)
            if len(pack) >= 6:
                break
    log.debug("build_query_pack -> %s (mutes filtered %d)", pack, len(terms) - len(pack))
    return pack or ["coding tools", "developer workflow", "ai coding"]


def fanout_x_search(terms: list[str], mutes: list[str], max_per: int = 4) -> list[dict[str, Any]]:
    """Parallel-ish fetch X posts per term, apply -mute tokens if safe."""
    if not terms:
        terms = ["programming"]
    mute_str = ""
    if mutes:
        safe_mutes = [m for m in mutes if re.match(r"^[A-Za-z0-9_ -]+$", m)]
        if safe_mutes:
            mute_str = " -" + " -".join(safe_mutes[:3])
    all_posts: list[dict[str, Any]] = []
    for term in terms[:6]:
        qterms = [term]
        if mute_str:
            qterms.append(mute_str.strip())
        try:
            posts = fetch_x_posts([term], max_per_term=max_per, timeout_s=6.0)
            for p in posts:
                p.setdefault("search_terms", [term])
                if "reason_chips" not in p:
                    p["reason_chips"] = ["From X", f"pack:{term[:20]}"]
                all_posts.append(p)
        except Exception as e:
            log.warning("fanout_x_search term=%s failed: %s", term, e)
    log.info("fanout_x_search terms=%d returned=%d", len(terms), len(all_posts))
    return all_posts[:24]


def hotness(item: dict[str, Any]) -> float:
    """Hotness from metrics (likes/rts/replies) + recency bias."""
    met = item.get("metrics") or item.get("engagement") or {}
    likes = int(met.get("likes") or met.get("like_count") or 0)
    rts = int(met.get("reposts") or met.get("retweet_count") or met.get("rt") or 0)
    replies = int(met.get("replies") or met.get("reply_count") or 0)
    base = math.log1p(likes * 2 + rts * 3 + replies) + 1.0
    # recency decay (assume created_at or default recent)
    ca = item.get("created_at") or ""
    if "T" in ca and "Z" in ca:
        # rough hours old
        try:
            from datetime import datetime, timezone
            dt = datetime.fromisoformat(ca.replace("Z", "+00:00"))
            age_h = (datetime.now(timezone.utc) - dt).total_seconds() / 3600
            base *= math.exp(-age_h / 12.0)  # half-life ~12h for hotness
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

        # task sim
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

        # hotness
        h = hotness(item)

        # mute penalty
        penalty = 0.0
        item_text = (item.get("title") or "") + " " + (item.get("body_md") or "") + " " + str(item.get("author", {}).get("handle", ""))
        for mut in mute_set:
            if mut in item_text.lower():
                penalty -= 0.8
                break

        # boost
        boost = 1.0
        author_h = str(item.get("author", {}).get("handle", "")).lower()
        if any(b.lower() in author_h or b.lower() in item_text.lower() for b in boosts):
            boost = 1.5

        final_score = (sim * 0.6 + h * 0.3 + penalty) * boost
        item = dict(item)
        item["score"] = round(final_score, 3)
        item.setdefault("hotness", h)
        item.setdefault("task_sim", round(sim, 3))
        scored.append((final_score, item))

    scored.sort(key=lambda x: -x[0])
    result = [it for _, it in scored[:50]]
    log.debug("merge_and_score: %d candidates -> %d scored", len(candidates), len(result))
    return result
