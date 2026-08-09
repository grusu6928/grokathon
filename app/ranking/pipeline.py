"""Feeder multi-stage ranking pipeline (x-algorithm Home-Mixer shape).

Stages (in order, demo-friendly names):
  1. QueryHydration       — normalize RankContext (secret-safe text already assumed)
  2. CandidateIngest      — accept pre-fetched candidates (sources run outside)
  3. FeatureHydration     — ensure quality_score / media / engagement defaults
  4. EarlyFilter          — hash dupe, muted topics, low quality, seen window
  5. MultiActionScore     — Phoenix-style weighted score + source priors
  6. DiversityMMR         — slate constraints + attribute decay
  7. BlendComposeCTA      — optional trailing compose_cta card
  8. TopKSelect           — attach score + reason_chips

Pure orchestration — no DB / Cohere. Callers supply candidates + RankContext
(with optional embeddings). W5 wires hydrate/embed/impressions I/O around this.
"""

from __future__ import annotations

import copy
import hashlib
import re
from typing import Any, Optional, Sequence
from uuid import uuid4

from app.ranking.diversity import select_diverse_slate, slate_stats
from app.ranking.scorer import score_candidates, tokenize
from app.ranking.types import (
    FeedItemDict,
    PipelineResult,
    RankContext,
    ScoredCandidate,
)

# Vector near-dupe within slate (pre-diversity filter among candidates)
CANDIDATE_NEAR_DUPE_COS = 0.92


def _content_hash(item: FeedItemDict) -> str:
    existing = item.get("content_hash")
    if existing:
        return str(existing)
    basis = f"{item.get('source_type','')}|{item.get('title','')}|{item.get('body_md','')}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Stage 1 — Query Hydration
# ---------------------------------------------------------------------------
def stage_query_hydrate(ctx: RankContext) -> RankContext:
    """Normalize query tokens / defaults. (Embeddings injected by caller.)"""
    if not ctx.query_tokens and ctx.query_text:
        ctx.query_tokens = frozenset(tokenize(ctx.query_text))
    if ctx.limit <= 0:
        ctx.limit = 15
    return ctx


# ---------------------------------------------------------------------------
# Stage 3 — Feature Hydration
# ---------------------------------------------------------------------------
def stage_hydrate(items: Sequence[FeedItemDict]) -> list[FeedItemDict]:
    """Ensure media, quality_score, engagement present (non-destructive copy)."""
    out: list[FeedItemDict] = []
    for raw in items:
        it: FeedItemDict = copy.deepcopy(raw)  # type: ignore[assignment]
        media = it.get("media")
        if media is None:
            # recover from provenance.media if present
            prov = it.get("provenance") if isinstance(it.get("provenance"), dict) else {}
            pm = prov.get("media")
            it["media"] = pm if isinstance(pm, list) else []
        elif isinstance(media, dict):
            if media.get("kind") == "list" and isinstance(media.get("items"), list):
                it["media"] = media["items"]
            elif not media.get("kind") or media.get("kind") == "none":
                prov = it.get("provenance") if isinstance(it.get("provenance"), dict) else {}
                pm = prov.get("media")
                it["media"] = pm if isinstance(pm, list) else []
            # else keep single media dict — TUI accepts object or list
        if it.get("quality_score") is None:
            # mild heuristic: longer structured body → slightly higher
            body = str(it.get("body_md") or "")
            base = 0.55
            if len(body) > 200:
                base += 0.1
            if "```" in body:
                base += 0.05
            it["quality_score"] = min(0.9, base)
        if it.get("engagement") is None:
            it["engagement"] = {}
        if not it.get("content_hash"):
            it["content_hash"] = _content_hash(it)
        # normalize ai_generated from provenance if missing
        if "ai_generated" not in it:
            prov = it.get("provenance") or {}
            it["ai_generated"] = bool(prov.get("ai_generated", False))
        out.append(it)
    return out


# ---------------------------------------------------------------------------
# Stage 4 — Early Filter
# ---------------------------------------------------------------------------
def stage_filter(
    items: Sequence[FeedItemDict],
    ctx: RankContext,
) -> tuple[list[FeedItemDict], dict[str, int]]:
    """Drop exact hash dupes, muted topics, low quality, seen-recently (hard).

    Note: seen_recently is also a soft penalty in the scorer; here we only
    hard-drop when explicitly listed in ctx.seen_recently_ids *and* the caller
    wants aggressive filtering. We hard-drop muted + quality + hash/x_post_id
    dupes always; seen is soft-only by default (kept for scoring penalty).
    """
    dropped = {
        "hash_dupe": 0,
        "x_post_id_dupe": 0,
        "muted_topic": 0,
        "low_quality": 0,
        "near_dupe_emb": 0,
    }
    kept: list[FeedItemDict] = []
    seen_hash: set[str] = set()
    seen_x: set[str] = set()
    kept_embs: list[list[float]] = []

    from app.ranking.scorer import cosine_similarity

    for it in items:
        ch = _content_hash(it)
        if ch in seen_hash:
            dropped["hash_dupe"] += 1
            continue

        prov = it.get("provenance") or {}
        xpid = prov.get("x_post_id") if isinstance(prov, dict) else None
        if xpid:
            xs = str(xpid)
            if xs in seen_x:
                dropped["x_post_id_dupe"] += 1
                continue

        tk = it.get("topic_key")
        if tk and str(tk) in ctx.muted_topic_keys:
            dropped["muted_topic"] += 1
            continue

        q = it.get("quality_score")
        try:
            qv = float(q) if q is not None else 1.0
        except (TypeError, ValueError):
            qv = 1.0
        if qv < ctx.min_quality:
            dropped["low_quality"] += 1
            continue

        emb = it.get("embedding")
        if emb and kept_embs:
            if any(
                cosine_similarity(emb, prev) >= CANDIDATE_NEAR_DUPE_COS
                for prev in kept_embs
            ):
                dropped["near_dupe_emb"] += 1
                continue

        seen_hash.add(ch)
        if xpid:
            seen_x.add(str(xpid))
        if emb:
            kept_embs.append(list(emb))
        kept.append(it)

    return kept, dropped


# ---------------------------------------------------------------------------
# Stage 5 — Multi-Action Score
# ---------------------------------------------------------------------------
def stage_score(
    items: Sequence[FeedItemDict],
    ctx: RankContext,
) -> list[ScoredCandidate]:
    return score_candidates(items, ctx)


# ---------------------------------------------------------------------------
# Stage 6 — Diversity / MMR
# ---------------------------------------------------------------------------
def stage_diversity(
    scored: Sequence[ScoredCandidate],
    ctx: RankContext,
) -> list[ScoredCandidate]:
    return select_diverse_slate(scored, k=ctx.limit)


# ---------------------------------------------------------------------------
# Stage 7 — Blend (compose_cta)
# ---------------------------------------------------------------------------
def make_compose_cta(
    ctx: RankContext,
    *,
    hint: Optional[str] = None,
) -> FeedItemDict:
    """Trailing call-to-action card (not scored against organic candidates)."""
    topic = hint or (
        " ".join(sorted(ctx.query_tokens)[:4]) if ctx.query_tokens else "your workspace"
    )
    return {
        "id": str(uuid4()),
        "source_type": "compose_cta",
        "title": "Share a tip with your team",
        "body_md": f"Compose a post about **{topic}** for the shared Feeder catalog.",
        "media": {"kind": "none"},
        "provenance": {"ai_generated": False},
        "ai_generated": False,
        "topic_key": None,
        "workspace_key": ctx.workspace_key,
        "user_id": ctx.user_id,
        "author_id": ctx.user_id,
        "quality_score": 1.0,
        "score": None,
        "reason_chips": ["Compose"],
        "created_at": ctx.now_iso,
    }


def stage_blend(
    slate: list[ScoredCandidate],
    ctx: RankContext,
) -> list[ScoredCandidate]:
    if not ctx.include_compose_cta:
        return slate
    # Don't double-add
    if any(c.source_type == "compose_cta" for c in slate):
        return slate
    cta_item = make_compose_cta(ctx)
    cta = ScoredCandidate(
        item=cta_item,
        raw_score=0.0,
        final_score=0.0,
        components={},
        reason_chips=["Compose"],
    )
    return list(slate) + [cta]


# ---------------------------------------------------------------------------
# Stage 8 — Top-K materialize
# ---------------------------------------------------------------------------
def stage_materialize(slate: Sequence[ScoredCandidate]) -> list[FeedItemDict]:
    """Attach score + reason_chips onto item dicts for API response."""
    out: list[FeedItemDict] = []
    for c in slate:
        it: FeedItemDict = copy.deepcopy(c.item)  # type: ignore[assignment]
        it["score"] = round(float(c.final_score), 6)
        chips = list(c.reason_chips) if c.reason_chips else list(it.get("reason_chips") or [])
        it["reason_chips"] = chips
        # strip ranker-internal fields from response shape
        it.pop("embedding", None)
        it.pop("content_hash", None)
        it.pop("engagement", None)
        out.append(it)
    return out


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------
def run_pipeline(
    candidates: Sequence[FeedItemDict],
    ctx: Optional[RankContext] = None,
    **ctx_kwargs: Any,
) -> PipelineResult:
    """Run hydrate → filter → score → diversity → blend → top-K.

    Parameters
    ----------
    candidates:
        Pre-fetched items from catalog / x_search / activity / user_posts.
        (Source fan-out is owned by W4/W5; this stage only ranks.)
    ctx:
        RankContext or None (built from kwargs).
    """
    if ctx is None:
        ctx = RankContext(**ctx_kwargs)
    else:
        # allow override kwargs
        for k, v in ctx_kwargs.items():
            if hasattr(ctx, k):
                setattr(ctx, k, v)

    ctx = stage_query_hydrate(ctx)

    stage_counts: dict[str, int] = {"candidates_in": len(candidates)}

    hydrated = stage_hydrate(candidates)
    stage_counts["hydrated"] = len(hydrated)

    filtered, dropped = stage_filter(hydrated, ctx)
    stage_counts["filtered"] = len(filtered)

    scored = stage_score(filtered, ctx)
    stage_counts["scored"] = len(scored)

    diverse = stage_diversity(scored, ctx)
    stage_counts["diversity"] = len(diverse)

    blended = stage_blend(diverse, ctx)
    stage_counts["blended"] = len(blended)

    items = stage_materialize(blended)
    stage_counts["emitted"] = len(items)

    # attach stats under dropped for demo introspection
    dropped = dict(dropped)
    stats = slate_stats(diverse)
    dropped["slate_synth"] = int(stats["synth"])
    dropped["slate_videos_top10"] = int(stats["videos_top10"])

    return PipelineResult(items=items, stage_counts=stage_counts, dropped=dropped)


def rank_feed(
    candidates: Sequence[FeedItemDict],
    *,
    user_id: str = "anon",
    workspace_key: Optional[str] = None,
    query_text: str = "",
    query_embedding: Optional[list[float]] = None,
    limit: int = 15,
    **kwargs: Any,
) -> list[FeedItemDict]:
    """Convenience wrapper returning just the ranked item list."""
    ctx = RankContext(
        user_id=user_id,
        workspace_key=workspace_key,
        query_text=query_text,
        query_embedding=query_embedding,
        limit=limit,
        **{k: v for k, v in kwargs.items() if k in RankContext.__dataclass_fields__},
    )
    return run_pipeline(candidates, ctx).items


# Re-export stage names for demo narration
STAGE_NAMES = (
    "QueryHydration",
    "CandidateIngest",
    "FeatureHydration",
    "EarlyFilter",
    "MultiActionScore",
    "DiversityMMR",
    "BlendComposeCTA",
    "TopKSelect",
)

__all__ = [
    "STAGE_NAMES",
    "stage_query_hydrate",
    "stage_hydrate",
    "stage_filter",
    "stage_score",
    "stage_diversity",
    "stage_blend",
    "stage_materialize",
    "make_compose_cta",
    "run_pipeline",
    "rank_feed",
]
