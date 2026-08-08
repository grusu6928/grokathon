"""Scoring order + component coverage tests."""

from __future__ import annotations

from app.ranking.scorer import (
    W_QUALITY,
    W_RECENCY,
    W_TASK_SIM,
    build_reason_chips,
    cosine_similarity,
    recency_score,
    score_candidates,
    score_components,
    score_item,
    weighted_score,
)
from app.ranking.types import RankContext


def test_cosine_similarity_basic():
    assert cosine_similarity([1, 0, 0], [1, 0, 0]) == pytest_approx(1.0)
    assert cosine_similarity([1, 0], [0, 1]) == pytest_approx(0.0)
    assert cosine_similarity([], [1]) == 0.0


def pytest_approx(x, rel=1e-6):
    import pytest

    return pytest.approx(x, rel=rel)


def test_scoring_order_oauth_beats_unrelated(feed_items, oauth_ctx):
    """OAuth-related fixtures should outrank the pgvector / TUI digests."""
    scored = score_candidates(feed_items, oauth_ctx)
    assert scored, "expected scored candidates"
    by_id = {s.id: s for s in scored}

    oauth_x = by_id["11111111-1111-1111-1111-111111111111"]
    oauth_digest = by_id["22222222-2222-2222-2222-222222222222"]
    pgvector = by_id["77777777-7777-7777-7777-777777777777"]
    tui = by_id["88888888-8888-8888-8888-888888888888"]

    assert oauth_x.final_score > pgvector.final_score
    assert oauth_digest.final_score > tui.final_score
    # top of list should be oauth-ish
    top_topics = [s.item.get("topic_key") for s in scored[:4]]
    assert "oauth-refresh" in top_topics


def test_source_prior_boosts_x_post(feed_items, oauth_ctx):
    scored = {s.id: s for s in score_candidates(feed_items, oauth_ctx)}
    x = scored["11111111-1111-1111-1111-111111111111"]
    assert x.components["source_prior"] == 1.05
    assert x.final_score == pytest_approx(x.raw_score * 1.05)


def test_seen_recently_penalty(feed_items, oauth_ctx):
    item = next(i for i in feed_items if i["id"].startswith("1111"))
    base = score_item(item, oauth_ctx)
    oauth_ctx.seen_recently_ids = {item["id"]}
    penalized = score_item(item, oauth_ctx)
    assert penalized.final_score < base.final_score
    assert penalized.components["seen_recently"] == 1.0


def test_dismiss_rate_penalty(feed_items, oauth_ctx):
    item = next(i for i in feed_items if i["id"].startswith("1111"))
    base = score_item(item, oauth_ctx)
    oauth_ctx.topic_dismiss_rates = {"oauth-refresh": 0.8}
    penalized = score_item(item, oauth_ctx)
    assert penalized.final_score < base.final_score


def test_recency_decays_with_age(oauth_ctx):
    fresh = {"created_at": "2026-08-08T11:30:00Z"}
    old = {"created_at": "2026-08-01T12:00:00Z"}
    assert recency_score(fresh, oauth_ctx) > recency_score(old, oauth_ctx)


def test_weighted_score_matches_formula():
    comps = {
        "task_sim": 1.0,
        "quality": 1.0,
        "recency": 1.0,
        "modality_affinity": 1.0,
        "store_count": 0.0,
        "use_context_proxy": 0.0,
        "topic_dismiss_rate": 0.0,
        "seen_recently": 0.0,
        "source_prior": 1.0,
    }
    expected = W_TASK_SIM + W_QUALITY + W_RECENCY + 0.20  # modality weight
    assert weighted_score(comps) == pytest_approx(expected)


def test_reason_chips_from_x(feed_items, oauth_ctx):
    item = next(i for i in feed_items if i["source_type"] == "x_post" and "oauth" in i["title"].lower())
    comps = score_components(item, oauth_ctx)
    chips = build_reason_chips(item, comps, oauth_ctx)
    assert "From X" in chips
    assert any(c.startswith("Matched:") for c in chips)


def test_reason_chips_imagine_and_voice(feed_items, oauth_ctx):
    video = next(i for i in feed_items if i["source_type"] == "explainer_video")
    voice = next(i for i in feed_items if i["source_type"] == "voice_brief")
    v_chips = build_reason_chips(video, score_components(video, oauth_ctx), oauth_ctx)
    a_chips = build_reason_chips(voice, score_components(voice, oauth_ctx), oauth_ctx)
    assert "Imagine video" in v_chips
    assert "Voice brief" in a_chips
