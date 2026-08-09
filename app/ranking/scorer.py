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

# Peer endorsement (ranking.md v2 — social).
# A peer working the same problem explicitly saved this item. That is the
# strongest human signal in the product, so it sits just under task_sim: at
# full saturation it is worth 0.70, roughly a +0.7 swing in task_sim, enough
# to lift a moderately-relevant peer pick over a highly-relevant stranger, but
# never enough to float an off-topic item (task_sim ~0 + peer 0.70 still loses
# to task_sim 0.8 + quality + recency).
W_PEER = 0.70

# Synth origin (see SocialDict.synth_origin).
# Deliberately smaller than W_PEER: origin says who *caused* generation, not
# that anyone judged the result useful.
W_SYNTH_ORIGIN = 0.40
SYNTH_ORIGIN_FACTORS: dict[str, float] = {
    "cohort": 1.00,   # a peer's work produced it -> +0.40
    "self": -0.50,    # echo of your own prompt   -> -0.20 (damped, not banned)
    "foreign": -1.00, # unrelated user            -> -0.40, plus the hard damp below
}

# Defensive only. Foreign-origin synth is dropped upstream before scoring; if
# one ever reaches us we pin it to ~2% of its score rather than trusting that
# the filter ran.
FOREIGN_ORIGIN_DAMP = 0.02

# Peer saturation: log curve normalised so N distinct peers reads as "full".
# 1 peer -> 0.43, 2 -> 0.68, 4 -> 1.00, 8 -> clamped at 1.00. An item saved by
# eight people is worth ~2.3x one saved by one person, not 8x, so a single
# popular artefact cannot own the slate.
PEER_SATURATION_N = 4.0
PEER_WEIGHT_REFERENCE = 4.0

# Peer endorsement amplifies relevance, it does not substitute for it. Without
# this gate a post saved by eight peers outranks a bang-on X post regardless of
# whether it has anything to do with the query (calibration caught exactly that:
# an 8-peer "team lunch poll" beating the on-topic result).
# The gate is partial, not multiplicative-by-task_sim: cohort items are relevant
# *by construction* (a peer working the same problem saved them) and the
# heuristic bag-overlap task_sim is noisy when embeddings are missing, so a hard
# gate would throw the signal away exactly when we most need it. Instead a fixed
# fraction is always paid and the rest ramps in with relevance.
PEER_GATE_SIM = 0.35          # task_sim at which peer credit is paid in full
PEER_UNGATED_FRACTION = 0.35  # share of peer credit paid at task_sim == 0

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


# ---------------------------------------------------------------------------
# Social signals (peer endorsement + synth origin)
#
# The `social` block is attached at query time by the cohort merge and the
# synth origin classifier. It is optional everywhere: most candidates (scraped
# X posts, catalog items) will not have one, and none of these helpers may
# raise on a malformed or missing block.
# ---------------------------------------------------------------------------
def social_of(item: FeedItemDict) -> dict:
    """Return the item's `social` block, or {} if absent/malformed."""
    s = item.get("social")
    return s if isinstance(s, dict) else {}


def _as_float(value: object, default: float = 0.0) -> float:
    try:
        if value is None or isinstance(value, bool):
            return default
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def peer_endorsement(item: FeedItemDict) -> float:
    """Saturating 0..1 strength of peer endorsement.

    Blends distinct-peer count (breadth) with summed endorse_weight (intensity)
    on log curves, then clamps. Cohort membership with no explicit count still
    implies at least one endorser, so it earns the one-peer floor.
    """
    s = social_of(item)
    if not s:
        return 0.0
    peers = int(max(0.0, _as_float(s.get("peer_count"))))
    weight = max(0.0, _as_float(s.get("endorse_weight")))
    if str(s.get("source") or "") == "cohort" and peers <= 0:
        peers = 1
    if peers <= 0 and weight <= 0.0:
        return 0.0
    count_sig = math.log1p(peers) / math.log1p(PEER_SATURATION_N)
    weight_sig = math.log1p(weight) / math.log1p(PEER_WEIGHT_REFERENCE)
    return max(0.0, min(1.0, 0.6 * count_sig + 0.4 * weight_sig))


def peer_relevance_gate(task_sim: float) -> float:
    """Fraction of peer credit earned at this relevance (PEER_UNGATED_FRACTION..1)."""
    ramp = min(1.0, max(0.0, task_sim) / PEER_GATE_SIM)
    return PEER_UNGATED_FRACTION + (1.0 - PEER_UNGATED_FRACTION) * ramp


def synth_origin(item: FeedItemDict) -> str:
    """'cohort' | 'self' | 'foreign' | '' (unknown / not synth)."""
    return str(social_of(item).get("synth_origin") or "")


def synth_origin_signal(item: FeedItemDict) -> float:
    """Signed -1..1 origin weight (see SYNTH_ORIGIN_FACTORS)."""
    return SYNTH_ORIGIN_FACTORS.get(synth_origin(item), 0.0)


def damp_foreign_origin(final: float, item: FeedItemDict) -> float:
    """Belt-and-braces floor for foreign-origin synth that slipped the filter."""
    if synth_origin(item) != "foreign":
        return final
    return final * FOREIGN_ORIGIN_DAMP if final > 0.0 else final


def social_reason_chips(item: FeedItemDict) -> list[str]:
    """Chips for peer endorsement / synth origin (shared with the mixer)."""
    s = social_of(item)
    if not s:
        return []
    chips: list[str] = []
    handle = str(s.get("origin_handle") or "").lstrip("@").strip()

    if peer_endorsement(item) > 0.0:
        peers = int(max(0.0, _as_float(s.get("peer_count"))))
        if peers >= 2:
            chips.append(f"Saved by {peers} peers")
        elif handle:
            chips.append(f"Saved by @{handle}")
        else:
            chips.append("Saved by a peer")

    origin = synth_origin(item)
    if origin == "cohort":
        chips.append(f"From @{handle}'s work" if handle else "From peer work")
    elif origin == "self":
        chips.append("From your work")
    return chips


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
        # relevance-gated: reported as the effective contribution, not raw strength
        "peer_endorsement": peer_endorsement(item) * peer_relevance_gate(tsim),
        "synth_origin": synth_origin_signal(item),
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
        # .get() so hand-built component dicts (older callers / unit tests)
        # that predate the social terms still score identically.
        + W_PEER * components.get("peer_endorsement", 0.0)
        + W_SYNTH_ORIGIN * components.get("synth_origin", 0.0)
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
        triggered = prov.get("triggered_by") or ""
        viewer = getattr(ctx, "user_id", None) or ""
        if triggered and viewer and str(triggered) != str(viewer):
            tsim = components.get("task_sim", 0.0)
            if tsim >= 0.25:
                chips.insert(0, "Peer AI")
    elif kind == "user_post" or st == "user_post":
        chips.append("Shared post")

    # Peer endorsement / synth origin — the reason we surfaced it at all,
    # so it leads ahead of the topic match chip.
    chips.extend(social_reason_chips(item))

    ai = item.get("ai") or {}
    if (item.get("ai_generated") or ai.get("generated")) and "AI" not in chips and "AI-generated" not in chips:
        chips.append("AI")

    # Matched: <topic fragment>
    tsim = components.get("task_sim", 0.0)
    topic = item.get("topic_key")
    if tsim >= 0.25 and topic:
        label = str(topic).replace("-", " ")
        # prefer a query token if present
        q_tokens = set(ctx.query_tokens) if ctx.query_tokens else tokenize(ctx.query_text)
        topic_tokens = tokenize(label)
        hit = sorted(q_tokens & topic_tokens)
        if hit:
            chips.append(f"Matched: {' '.join(hit[:3])}")
        else:
            chips.append(f"Matched: {label}")
    elif tsim >= 0.4 and ctx.query_text:
        # fall back to first meaningful query words
        words = [w for w in ctx.query_text.split() if len(w) > 2][:3]
        if words:
            chips.append(f"Matched: {' '.join(words)}")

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
    final = damp_foreign_origin(final, item)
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
    "W_PEER",
    "W_SYNTH_ORIGIN",
    "SYNTH_ORIGIN_FACTORS",
    "FOREIGN_ORIGIN_DAMP",
    "cosine_similarity",
    "tokenize",
    "task_similarity",
    "heuristic_task_sim",
    "recency_score",
    "social_of",
    "peer_endorsement",
    "peer_relevance_gate",
    "synth_origin",
    "synth_origin_signal",
    "damp_foreign_origin",
    "social_reason_chips",
    "score_components",
    "weighted_score",
    "score_item",
    "score_candidates",
    "build_reason_chips",
    "modality_of",
]
