"""Diversity caps + MMR slate constraints."""

from __future__ import annotations

import copy

from app.ranking.diversity import (
    MAX_SYNTH_FRACTION,
    select_diverse_slate,
    slate_stats,
)
from app.ranking.scorer import score_candidates
from app.ranking.types import RankContext, ScoredCandidate


def _scored(items, ctx):
    return score_candidates(items, ctx)


def test_synth_fraction_cap(feed_items, oauth_ctx):
    """With many synth clones, slate stays ≤ 40% pure synth."""
    base_synth = next(i for i in feed_items if i.get("kind") == "synthetic_post" or i.get("source_type") == "synthetic_post")
    pool = list(feed_items)
    for n in range(20):
        clone = copy.deepcopy(base_synth)
        clone["id"] = f"synth-flood-{n:04d}"
        clone["text"] = (base_synth.get("text") or "") + f"\n\nvariant {n} oauth token"
        clone["body_md"] = clone["text"]
        clone["title"] = f"synth flood {n} oauth refresh"
        clone["quality_score"] = 0.9
        clone["kind"] = "synthetic_post"
        clone["source_type"] = "synthetic_post"
        pool.append(clone)

    scored = _scored(pool, oauth_ctx)
    k = 10
    slate = select_diverse_slate(scored, k=k)
    stats = slate_stats(slate)
    assert stats["synth_fraction"] <= MAX_SYNTH_FRACTION + 1e-9
    assert stats["synth"] <= int(MAX_SYNTH_FRACTION * k + 1e-9)


def test_x_post_guaranteed_when_available(feed_items, oauth_ctx):
    scored = _scored(feed_items, oauth_ctx)
    slate = select_diverse_slate(scored, k=5)
    assert any(c.source_type == "x_post" for c in slate)


def test_adjacent_near_dupe_blocked_by_embedding(oauth_ctx):
    emb_a = [1.0, 0.0, 0.0, 0.0]
    emb_b = [0.99, 0.01, 0.0, 0.0]
    emb_c = [0.0, 1.0, 0.0, 0.0]

    def cand(id_, emb, score, source="x_post"):
        return ScoredCandidate(
            item={
                "id": id_,
                "source_type": source,
                "kind": source,
                "title": id_,
                "body_md": id_,
                "text": id_,
                "embedding": emb,
                "quality_score": 0.9,
            },
            raw_score=score,
            final_score=score,
            components={},
            reason_chips=[],
        )

    slate = select_diverse_slate(
        [cand("a", emb_a, 3.0), cand("b", emb_b, 2.9), cand("c", emb_c, 2.0)],
        k=3,
    )
    ids = [c.id for c in slate]
    # a and b should not be adjacent if diversity works
    if "a" in ids and "b" in ids:
        assert abs(ids.index("a") - ids.index("b")) != 1 or len(ids) < 2
