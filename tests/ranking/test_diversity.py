"""Diversity caps + MMR slate constraints."""

from __future__ import annotations

import copy

from app.ranking.diversity import (
    MAX_SYNTH_FRACTION,
    MAX_VIDEO_TOP10,
    MAX_VOICE_TOP10,
    select_diverse_slate,
    slate_stats,
)
from app.ranking.scorer import score_candidates
from app.ranking.types import RankContext, ScoredCandidate


def _scored(items, ctx):
    return score_candidates(items, ctx)


def test_synth_fraction_cap(feed_items, oauth_ctx):
    """With many synth clones, slate stays ≤ 40% pure synth."""
    base_synth = next(i for i in feed_items if i["source_type"] == "digest")
    pool = list(feed_items)
    # flood with synth variants
    for n in range(20):
        clone = copy.deepcopy(base_synth)
        clone["id"] = f"synth-flood-{n:04d}"
        clone["title"] = f"Digest flood {n} oauth refresh"
        clone["body_md"] = base_synth["body_md"] + f"\n\nvariant {n} oauth token"
        clone["quality_score"] = 0.9
        pool.append(clone)

    scored = _scored(pool, oauth_ctx)
    k = 10
    slate = select_diverse_slate(scored, k=k)
    stats = slate_stats(slate)
    assert stats["synth_fraction"] <= MAX_SYNTH_FRACTION + 1e-9
    assert stats["synth"] <= int(MAX_SYNTH_FRACTION * k + 1e-9)


def test_video_and_voice_top10_caps(feed_items, oauth_ctx):
    pool = list(feed_items)
    video = next(i for i in feed_items if i["source_type"] == "explainer_video")
    voice = next(i for i in feed_items if i["source_type"] == "voice_brief")
    for n in range(8):
        v = copy.deepcopy(video)
        v["id"] = f"video-{n}"
        v["title"] = f"video oauth refresh {n}"
        v["quality_score"] = 0.95
        pool.append(v)
        a = copy.deepcopy(voice)
        a["id"] = f"voice-{n}"
        a["title"] = f"voice oauth refresh {n}"
        a["quality_score"] = 0.95
        pool.append(a)

    scored = _scored(pool, oauth_ctx)
    slate = select_diverse_slate(scored, k=10)
    stats = slate_stats(slate)
    assert stats["videos_top10"] <= MAX_VIDEO_TOP10
    assert stats["voice_top10"] <= MAX_VOICE_TOP10


def test_x_post_guaranteed_when_available(feed_items, oauth_ctx):
    scored = _scored(feed_items, oauth_ctx)
    slate = select_diverse_slate(scored, k=5)
    assert any(c.source_type == "x_post" for c in slate)


def test_adjacent_near_dupe_blocked_by_embedding(oauth_ctx):
    """Two near-identical embeddings must not sit adjacent."""
    emb_a = [1.0, 0.0, 0.0, 0.0]
    emb_b = [0.99, 0.01, 0.0, 0.0]  # cos ~ 0.999
    emb_c = [0.0, 1.0, 0.0, 0.0]

    def cand(id_, emb, score, source="x_post"):
        return ScoredCandidate(
            item={
                "id": id_,
                "source_type": source,
                "title": id_,
                "body_md": "oauth refresh",
                "provenance": {"ai_generated": False},
                "ai_generated": False,
                "embedding": emb,
                "author_id": id_,
                "topic_key": "oauth-refresh",
                "quality_score": 0.9,
            },
            raw_score=score,
            final_score=score,
            components={"task_sim": 0.9},
            reason_chips=["From X"],
        )

    pool = [
        cand("a", emb_a, 1.0),
        cand("b", emb_b, 0.99),
        cand("c", emb_c, 0.5),
    ]
    slate = select_diverse_slate(pool, k=3)
    # b should not be directly adjacent to a if both present; ideally c between or b dropped
    ids = [c.id for c in slate]
    if "a" in ids and "b" in ids:
        ia, ib = ids.index("a"), ids.index("b")
        assert abs(ia - ib) > 1 or len(ids) == 1
