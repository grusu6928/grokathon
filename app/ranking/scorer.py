"""Phoenix-inspired multi-action weighted scorer.

Stage name (x-algorithm): **Weighted Multi-Action Scoring**
Mirrors Phoenix engagement-probability fusion with hand-tuned Feeder weights
from CONTRACTS/ranking.md.

Pure functions — no DB, no Cohere.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Iterable, Optional, Sequence

from app.ranking.types import (
    SOURCE_PRIORS,
    FeedItemDict,
    RankContext,
    ScoredCandidate,
)

# ---------------------------------------------------------------------------
# Formula weights (ranking.md v1)
# ---------------------------------------------------------------------------
W_TASK_SIM = 1.00
W_QUALITY = 0.40
W_RECENCY = 0.30
W_MODALITY = 0.20
W_STORE = 0.15
W_USE_CONTEXT = 0.50
W_DISMISS = -1.00
W_SEEN = -0.50

RECENCY_HALF_LIFE_HOURS = 36.0
CODE_FENCE_RE = re.compile(r"```")
TOKEN_RE = re.compile(r"[a-z0-9_]+", re.IGNORECASE)


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        if ts.endswith("Z"):
            ts = ts[:-1] + "+00:00"
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def now_utc(ctx: Optional[RankContext] = None) -> datetime:
    if ctx and ctx.now_iso:
        parsed = _parse_iso(ctx.now_iso)
        if parsed:
            return parsed
    return datetime.now(timezone.utc)


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine similarity in pure Python (no numpy)."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


def tokenize(text: str) -> set[str]:
    return {t.lower() for t in TOKEN_RE.findall(text or "") if len(t) > 1}


def heuristic_task_sim(item: FeedItemDict, ctx: RankContext) -> float:
    """Bag-overlap proxy when embeddings are unavailable (demo / unit tests)."""
    q_tokens = set(ctx.query_tokens) if ctx.query_tokens else tokenize(ctx.query_text)
    if not q_tokens:
        return 0.0
    blob = " ".join(
        filter(
            None,
            [
                str(item.get("title") or ""),
                str(item.get("body_md") or ""),
                str(item.get("topic_key") or "").replace("-", " "),
            ],
        )
    )
    i_tokens = tokenize(blob)
    if not i_tokens:
        return 0.0
    inter = q_tokens & i_tokens
    # Jaccard-ish with bias toward query coverage
    coverage = len(inter) / max(len(q_tokens), 1)
    jacc = len(inter) / max(len(q_tokens | i_tokens), 1)
    return max(0.0, min(1.0, 0.65 * coverage + 0.35 * jacc))


def task_similarity(item: FeedItemDict, ctx: RankContext) -> float:
    """cos(query_emb, item_emb) with heuristic fallback."""
    q_emb = ctx.query_embedding
    i_emb = item.get("embedding")
    if q_emb and i_emb:
        sim = cosine_similarity(q_emb, i_emb)
        # clamp to [0, 1] for ranking stability (negative cos rare for cohere)
        return max(0.0, min(1.0, float(sim)))
    return heuristic_task_sim(item, ctx)


def recency_score(item: FeedItemDict, ctx: RankContext) -> float:
    """exp(-age_hours / 36)."""
    created = _parse_iso(item.get("created_at"))
    if created is None:
        return 0.5  # neutral when unknown
    age_s = max(0.0, (now_utc(ctx) - created).total_seconds())
    age_h = age_s / 3600.0
    return math.exp(-age_h / RECENCY_HALF_LIFE_HOURS)


def modality_of(item: FeedItemDict) -> str:
    media = item.get("media") or {}
    kind = (media.get("kind") if isinstance(media, dict) else None) or "none"
    st = item.get("source_type")
    if st == "explainer_video":
        return "video"
    if st == "voice_brief":
        return "audio"
    return str(kind)


def modality_affinity(item: FeedItemDict, ctx: RankContext) -> float:
    kind = modality_of(item)
    return float(ctx.modality_affinity.get(kind, 0.2))


def use_context_proxy(item: FeedItemDict, task_sim: float) -> float:
    """Code fence + high task_sim → actionable snippet boost."""
    body = str(item.get("body_md") or "")
    has_fence = 1.0 if CODE_FENCE_RE.search(body) else 0.0
    # also treat fenced-like patterns: `code` density
    backtick_density = min(1.0, body.count("`") / 20.0)
    code_signal = max(has_fence, 0.5 * backtick_density)
    if code_signal <= 0.0:
        return 0.0
    # only fire when relevant
    return code_signal * (1.0 if task_sim >= 0.35 else task_sim / 0.35)


def topic_dismiss_rate(item: FeedItemDict, ctx: RankContext) -> float:
    tk = item.get("topic_key")
    if not tk:
        return 0.0
    return float(ctx.topic_dismiss_rates.get(str(tk), 0.0))


def seen_recently(item: FeedItemDict, ctx: RankContext) -> float:
    return 1.0 if str(item.get("id", "")) in ctx.seen_recently_ids else 0.0


def store_count_feature(item: FeedItemDict) -> float:
    n = item.get("store_count")
    if n is None:
        # provenance urls length as weak proxy for shared-ness
        prov = item.get("provenance") or {}
        urls = prov.get("urls") if isinstance(prov, dict) else None
        n = len(urls) if urls else 0
    try:
        return math.log1p(max(0, int(n)))
    except (TypeError, ValueError):
        return 0.0


def quality_feature(item: FeedItemDict) -> float:
    q = item.get("quality_score")
    if q is None:
        return 0.5
    try:
        return max(0.0, min(1.0, float(q)))
    except (TypeError, ValueError):
        return 0.5


def source_prior(item: FeedItemDict) -> float:
    return float(SOURCE_PRIORS.get(str(item.get("source_type", "")), 1.0))


def score_components(item: FeedItemDict, ctx: RankContext) -> dict[str, float]:
    """Break out each term for demo / reason-chip introspection."""
    tsim = task_similarity(item, ctx)
    comps = {
        "task_sim": tsim,
        "quality": quality_feature(item),
        "recency": recency_score(item, ctx),
        "modality_affinity": modality_affinity(item, ctx),
        "store_count": store_count_feature(item),
        "use_context_proxy": use_context_proxy(item, tsim),
        "topic_dismiss_rate": topic_dismiss_rate(item, ctx),
        "seen_recently": seen_recently(item, ctx),
        "source_prior": source_prior(item),
    }
    return comps


def weighted_score(components: dict[str, float]) -> float:
    """Apply ranking.md linear combination (pre-prior)."""
    return (
        W_TASK_SIM * components["task_sim"]
        + W_QUALITY * components["quality"]
        + W_RECENCY * components["recency"]
        + W_MODALITY * components["modality_affinity"]
        + W_STORE * components["store_count"]
        + W_USE_CONTEXT * components["use_context_proxy"]
        + W_DISMISS * components["topic_dismiss_rate"]
        + W_SEEN * components["seen_recently"]
    )


def apply_source_prior(raw: float, prior: float) -> float:
    """Multiplicative source prior tweak after additive score."""
    return raw * prior


def build_reason_chips(
    item: FeedItemDict,
    components: dict[str, float],
    ctx: RankContext,
) -> list[str]:
    """Human-readable chips for the TUI (ranking.md examples)."""
    chips: list[str] = []
    st = str(item.get("source_type", ""))

    kind = str(item.get("kind") or st)
    if kind == "x_post" or st == "x_post":
        chips.append("From X")
    elif kind == "synthetic_post" or st == "synthetic_post":
        chips.append("AI")
        prov = item.get("provenance") if isinstance(item.get("provenance"), dict) else {}
        triggered = prov.get("triggered_by") or prov.get("triggered_by_user_id") or ""
        viewer = getattr(ctx, "user_id", None) or ""
        if triggered and viewer and str(triggered) != str(viewer):
            # Prefer mixer peer_rel; else task_sim; else title/topic token hit
            tsim = float(components.get("task_sim", 0.0) or 0.0)
            peer_rel = float(item.get("peer_rel") or 0.0)
            on_topic = max(tsim, peer_rel) >= 0.25
            if not on_topic:
                q_tokens = set(ctx.query_tokens) if getattr(ctx, "query_tokens", None) else tokenize(ctx.query_text or "")
                focus = f"{item.get('title') or ''} {str(item.get('topic_key') or '').replace('-', ' ')}".lower()
                on_topic = any(len(t) >= 3 and t in focus for t in q_tokens)
            if on_topic:
                chips.insert(0, "Peer AI")
    elif kind == "user_post" or st == "user_post":
        chips.append("Shared post")

    ai = item.get("ai") or {}
    if (item.get("ai_generated") or ai.get("generated")) and "AI" not in chips and "AI-generated" not in chips:
        chips.append("AI")

    # Matched: prefer existing good chips / search terms / content phrase from query.
    # Never invent short garbage like "LLM give" from post body or stopword scraps.
    from app.sources.search_terms import (
        content_phrase,
        is_good_match_label,
        match_label_from_context,
    )

    existing_matched = ""
    for c in (item.get("reason_chips") or []) + (
        (item.get("feed") or {}).get("reason_chips") or []
        if isinstance(item.get("feed"), dict)
        else []
    ):
        s = str(c)
        if s.lower().startswith("matched:"):
            existing_matched = s.split(":", 1)[-1].strip()
            break

    feed_terms = []
    if isinstance(item.get("feed"), dict):
        feed_terms = list(item["feed"].get("search_terms") or [])
    feed_terms = feed_terms or list(item.get("search_terms") or [])

    label = ""
    if existing_matched and is_good_match_label(existing_matched):
        label = existing_matched
    else:
        for t in feed_terms:
            if is_good_match_label(str(t)):
                label = str(t).strip()
                break
    if not label:
        # Content phrase from the live query (not first 3 raw words)
        label = match_label_from_context(
            {"recent_prompts": [ctx.query_text] if ctx.query_text else []},
            fallback_terms=feed_terms,
        )
    if not label and item.get("topic_key"):
        tk = str(item.get("topic_key")).replace("-", " ")
        if is_good_match_label(tk):
            label = tk
    if not label and ctx.query_text:
        label = content_phrase(ctx.query_text, max_words=5)

    tsim = float(components.get("task_sim", 0.0) or 0.0)
    # Always attach a good match label when we have one; soft threshold for weak sim
    if label and is_good_match_label(label) and (tsim >= 0.12 or feed_terms or existing_matched):
        chips.append(f"Matched: {label[:56]}")

    # Preserve Imagine / LLM rank / pack chips from upstream
    for c in item.get("reason_chips") or []:
        s = str(c)
        sl = s.lower()
        if sl.startswith("matched:"):
            continue
        if s in ("From X", "AI", "AI post", "Peer AI", "Shared post", "You"):
            continue
        if s not in chips:
            chips.append(s)

    store_n = item.get("store_count")
    if isinstance(store_n, int) and store_n >= 2:
        chips.append(f"Shared · {store_n} stores")

    # de-dupe preserve order
    seen: set[str] = set()
    out: list[str] = []
    for c in chips:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def score_item(item: FeedItemDict, ctx: RankContext) -> ScoredCandidate:
    """Score a single hydrated candidate."""
    comps = score_components(item, ctx)
    raw = weighted_score(comps)
    final = apply_source_prior(raw, comps["source_prior"])
    chips = build_reason_chips(item, comps, ctx)
    return ScoredCandidate(
        item=item,
        raw_score=raw,
        final_score=final,
        components=comps,
        reason_chips=chips,
    )


def score_candidates(
    items: Iterable[FeedItemDict],
    ctx: RankContext,
) -> list[ScoredCandidate]:
    """Score and sort descending by final_score (stable by id)."""
    scored = [score_item(it, ctx) for it in items]
    scored.sort(key=lambda s: (-s.final_score, s.id))
    return scored


__all__ = [
    "W_TASK_SIM",
    "W_QUALITY",
    "W_RECENCY",
    "W_MODALITY",
    "W_STORE",
    "W_USE_CONTEXT",
    "W_DISMISS",
    "W_SEEN",
    "cosine_similarity",
    "tokenize",
    "task_similarity",
    "heuristic_task_sim",
    "recency_score",
    "score_components",
    "weighted_score",
    "score_item",
    "score_candidates",
    "build_reason_chips",
    "modality_of",
]
