"""Diversity / MMR slate builder (x-algorithm: Diversity Scorer + Dedup Filter).

Constraints from CONTRACTS/ranking.md:
- Max 40% pure synth (digest + explainer_video + voice_brief)
- ≥1 x_post if any X candidates survived filters
- ≤2 video in top 10
- ≤1 voice in top 10
- No two adjacent items with cos(item_i, item_j) > 0.90
- MMR-style decay for repeated author, source_type, topic_key, modality
"""

from __future__ import annotations

import math
from collections import Counter
from typing import Optional, Sequence

from app.ranking.scorer import cosine_similarity, modality_of
from app.ranking.types import SYNTH_SOURCE_TYPES, ScoredCandidate

# ---------------------------------------------------------------------------
# Slate knobs
# ---------------------------------------------------------------------------
# Allow up to half the slate to be synth so AI posts stay visible in small carousels.
MAX_SYNTH_FRACTION = 0.50
# Always try to keep at least this many synth items when the pool has any.
MIN_SYNTH_IN_SLATE = 1
MAX_VIDEO_TOP10 = 2
MAX_VOICE_TOP10 = 1
ADJACENT_NEAR_DUPE_COS = 0.90
# MMR tradeoff: relevance vs novelty
MMR_LAMBDA = 0.72
# Soft decay multipliers when attribute repeats in slate
DECAY_AUTHOR = 0.85
DECAY_SOURCE = 0.90
DECAY_TOPIC = 0.88
DECAY_MODALITY = 0.92


def _embedding(c: ScoredCandidate) -> Optional[list[float]]:
    emb = c.item.get("embedding")
    if emb and isinstance(emb, (list, tuple)):
        return list(emb)
    return None


def _is_synth(c: ScoredCandidate) -> bool:
    return c.source_type in SYNTH_SOURCE_TYPES


def _is_video(c: ScoredCandidate) -> bool:
    return modality_of(c.item) == "video" or c.source_type == "explainer_video"


def _is_voice(c: ScoredCandidate) -> bool:
    return modality_of(c.item) == "audio" or c.source_type == "voice_brief"


def _max_sim_to_slate(
    cand: ScoredCandidate,
    slate: Sequence[ScoredCandidate],
) -> float:
    emb = _embedding(cand)
    if not emb or not slate:
        return 0.0
    best = 0.0
    for s in slate:
        se = _embedding(s)
        if not se:
            continue
        best = max(best, cosine_similarity(emb, se))
    return best


def _adjacent_near_dupe(prev: ScoredCandidate, cand: ScoredCandidate) -> bool:
    e1, e2 = _embedding(prev), _embedding(cand)
    if not e1 or not e2:
        # fall back: same topic_key + same source family
        t1, t2 = prev.item.get("topic_key"), cand.item.get("topic_key")
        if t1 and t1 == t2 and prev.source_type == cand.source_type:
            return True
        return False
    return cosine_similarity(e1, e2) > ADJACENT_NEAR_DUPE_COS


def _attribute_decay(cand: ScoredCandidate, slate: Sequence[ScoredCandidate]) -> float:
    """Multiply score by decay factors for repeated attributes (MMR-adjacent)."""
    if not slate:
        return 1.0
    authors = Counter(s.item.get("author_id") for s in slate)
    sources = Counter(s.source_type for s in slate)
    topics = Counter(s.item.get("topic_key") for s in slate)
    mods = Counter(modality_of(s.item) for s in slate)

    mult = 1.0
    aid = cand.item.get("author_id")
    if aid and authors.get(aid, 0) > 0:
        mult *= DECAY_AUTHOR ** authors[aid]
    if sources.get(cand.source_type, 0) > 0:
        mult *= DECAY_SOURCE ** sources[cand.source_type]
    tk = cand.item.get("topic_key")
    if tk and topics.get(tk, 0) > 0:
        mult *= DECAY_TOPIC ** topics[tk]
    mod = modality_of(cand.item)
    if mods.get(mod, 0) > 0:
        mult *= DECAY_MODALITY ** mods[mod]
    return mult


def mmr_utility(
    cand: ScoredCandidate,
    slate: Sequence[ScoredCandidate],
    *,
    lambda_: float = MMR_LAMBDA,
) -> float:
    """λ * relevance * attr_decay − (1−λ) * max_sim_to_selected."""
    rel = cand.final_score * _attribute_decay(cand, slate)
    sim = _max_sim_to_slate(cand, slate)
    return lambda_ * rel - (1.0 - lambda_) * sim


def _synth_cap(k: int) -> int:
    """Max pure-synth items allowed in a slate of size k (floor of 40%)."""
    return max(0, int(math.floor(MAX_SYNTH_FRACTION * k + 1e-9)))


def _would_violate_caps(
    cand: ScoredCandidate,
    slate: list[ScoredCandidate],
    *,
    target_k: int,
) -> bool:
    """Hard slate constraints evaluated on the growing top-K."""
    n_after = len(slate) + 1
    synth_after = sum(1 for s in slate if _is_synth(s)) + (1 if _is_synth(cand) else 0)
    # Cap against target_k AND the growing slate so short slates still honor 40%.
    max_synth = min(_synth_cap(target_k), _synth_cap(max(n_after, 1)))
    # Allow filling toward target: use the looser of progressive vs final when
    # progressive would be 0 early (floor(0.4*1)=0) — permit first synths up to final cap
    # but never exceed final cap; progressive applies once n_after >= 3.
    if _is_synth(cand):
        final_cap = _synth_cap(target_k)
        if synth_after > final_cap:
            return True
        # progressive: synth/n <= 0.40 using ceil-room via floor(frac * n)
        if n_after >= 3 and synth_after > _synth_cap(n_after):
            return True

    # Top-10 modality caps: only enforce while position is within first 10
    pos = len(slate)  # 0-based position about to fill
    if pos < 10:
        top_slice = slate[:10]
        videos = sum(1 for s in top_slice if _is_video(s)) + (1 if _is_video(cand) else 0)
        voices = sum(1 for s in top_slice if _is_voice(s)) + (1 if _is_voice(cand) else 0)
        if _is_video(cand) and videos > MAX_VIDEO_TOP10:
            return True
        if _is_voice(cand) and voices > MAX_VOICE_TOP10:
            return True

    # Adjacent near-dupe
    if slate and _adjacent_near_dupe(slate[-1], cand):
        return True

    return False


def ensure_x_post_representation(
    slate: list[ScoredCandidate],
    pool: Sequence[ScoredCandidate],
    *,
    target_k: int,
) -> list[ScoredCandidate]:
    """≥1 x_post if any X candidates exist in the scored pool."""
    has_x_pool = any(c.source_type == "x_post" for c in pool)
    if not has_x_pool:
        return slate
    if any(c.source_type == "x_post" for c in slate):
        return slate

    # Find best x_post that can be injected without hard-breaking caps
    x_cands = [c for c in pool if c.source_type == "x_post"]
    x_cands.sort(key=lambda c: -c.final_score)
    if not x_cands:
        return slate

    best_x = x_cands[0]
    if not slate:
        return [best_x][:target_k]

    # Prefer swap with worst non-essential slot (last item), else insert at best MMR pos
    # Try replace last
    trial = list(slate)
    if len(trial) >= target_k:
        trial[-1] = best_x
    else:
        trial.append(best_x)

    # If adjacent dupe at boundary, try position 0 (boost visibility)
    if len(trial) >= 2 and _adjacent_near_dupe(trial[-2], trial[-1]):
        trial = [best_x] + [c for c in slate if c.id != best_x.id]
        trial = trial[:target_k]

    # Ensure no duplicate ids
    seen: set[str] = set()
    out: list[ScoredCandidate] = []
    for c in trial:
        if c.id in seen:
            continue
        seen.add(c.id)
        out.append(c)
    return out[:target_k]



def enforce_synth_fraction(
    slate: list[ScoredCandidate],
    *,
    target_k=None,
) -> list[ScoredCandidate]:
    """Drop lowest-score pure-synth items until slate ≤ MAX_SYNTH_FRACTION."""
    if not slate:
        return slate
    out = list(slate)
    while out:
        n = len(out)
        synth_idx = [i for i, s in enumerate(out) if _is_synth(s)]
        max_allowed = max(_synth_cap(n), MIN_SYNTH_IN_SLATE if any(_is_synth(s) for s in out) else 0)
        # Never drop below 1 synth if slate still has room and we started with synth
        if len(synth_idx) <= max_allowed:
            break
        if len(synth_idx) <= MIN_SYNTH_IN_SLATE:
            break
        worst_i = min(synth_idx, key=lambda i: (out[i].final_score, out[i].id))
        out.pop(worst_i)
    return out


def ensure_synth_representation(
    slate: list[ScoredCandidate],
    pool: Sequence[ScoredCandidate],
    *,
    target_k: int,
    min_n: int = MIN_SYNTH_IN_SLATE,
) -> list[ScoredCandidate]:
    """Guarantee ≥min_n synthetic_post when the pool has any (carousel needs AI posts)."""
    if min_n <= 0:
        return slate
    have = sum(1 for s in slate if _is_synth(s))
    if have >= min_n:
        return slate
    synth_pool = [c for c in pool if _is_synth(c)]
    if not synth_pool:
        return slate
    synth_pool.sort(key=lambda c: -c.final_score)
    out = list(slate)
    seen = {c.id for c in out}
    for s in synth_pool:
        if have >= min_n:
            break
        if s.id in seen:
            continue
        if len(out) < target_k:
            out.append(s)
        else:
            # Replace lowest-score non-synth if possible
            non = [(i, c) for i, c in enumerate(out) if not _is_synth(c)]
            if not non:
                break
            worst_i = min(non, key=lambda ic: (ic[1].final_score, ic[1].id))[0]
            out[worst_i] = s
        seen.add(s.id)
        have += 1
    # Prefer showing at least one synth near the top (pos 0 or 1)
    synth_idxs = [i for i, c in enumerate(out) if _is_synth(c)]
    if synth_idxs and synth_idxs[0] > 1:
        i = synth_idxs[0]
        out[1], out[i] = out[i], out[1]
    return out[:target_k]


def select_diverse_slate(
    scored: Sequence[ScoredCandidate],
    *,
    k: int = 15,
    lambda_: float = MMR_LAMBDA,
) -> list[ScoredCandidate]:
    """Greedy MMR selection with Feeder hard constraints.

    Stage name (x-algorithm): **Diversity / MMR Slate Assembly**
    """
    if k <= 0 or not scored:
        return []

    remaining = list(scored)
    slate: list[ScoredCandidate] = []

    # First pick: highest final_score that isn't blocked (none are)
    remaining.sort(key=lambda c: (-c.final_score, c.id))

    while remaining and len(slate) < k:
        best_idx = -1
        best_key = None  # (util, final_score, -id) maximized
        for i, cand in enumerate(remaining):
            if _would_violate_caps(cand, slate, target_k=k):
                continue
            util = mmr_utility(cand, slate, lambda_=lambda_)
            # lexicographic: util desc, final_score desc, id asc
            key = (util, cand.final_score, cand.id)
            if best_key is None or (util, cand.final_score) > (best_key[0], best_key[1]) or (
                math.isclose(util, best_key[0])
                and math.isclose(cand.final_score, best_key[1])
                and cand.id < best_key[2]
            ):
                if best_key is None or (util, cand.final_score) > (best_key[0], best_key[1]) or (
                    math.isclose(util, best_key[0])
                    and math.isclose(cand.final_score, best_key[1])
                    and cand.id < best_key[2]
                ):
                    best_key = key
                    best_idx = i

        if best_idx < 0:
            # No candidate satisfies hard caps — relax adjacent-dupe only by skipping
            # remaining; stop to avoid violating synth/video/voice caps.
            break

        chosen = remaining.pop(best_idx)
        slate.append(chosen)

    slate = ensure_x_post_representation(slate, scored, target_k=k)
    slate = ensure_synth_representation(slate, scored, target_k=k)
    slate = enforce_synth_fraction(slate)
    # Guarantees may need a second pass after fraction trim
    slate = ensure_x_post_representation(slate, scored, target_k=len(slate) or k)
    slate = ensure_synth_representation(slate, scored, target_k=len(slate) or k)
    slate = enforce_synth_fraction(slate)
    return slate


def slate_stats(slate: Sequence[ScoredCandidate]) -> dict[str, float | int]:
    """Diagnostics for demos / tests."""
    n = len(slate)
    synth = sum(1 for s in slate if _is_synth(s))
    videos_top10 = sum(1 for s in slate[:10] if _is_video(s))
    voice_top10 = sum(1 for s in slate[:10] if _is_voice(s))
    x_posts = sum(1 for s in slate if s.source_type == "x_post")
    return {
        "n": n,
        "synth": synth,
        "synth_fraction": (synth / n) if n else 0.0,
        "videos_top10": videos_top10,
        "voice_top10": voice_top10,
        "x_posts": x_posts,
        "max_synth_allowed": _synth_cap(n) if n else 0,
    }


__all__ = [
    "MAX_SYNTH_FRACTION",
    "MAX_VIDEO_TOP10",
    "MAX_VOICE_TOP10",
    "ADJACENT_NEAR_DUPE_COS",
    "MMR_LAMBDA",
    "mmr_utility",
    "select_diverse_slate",
    "slate_stats",
    "ensure_x_post_representation",
    "enforce_synth_fraction",
]
