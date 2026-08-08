"""End-to-end pipeline tests against shared fixtures."""

from __future__ import annotations

import copy

from app.ranking.pipeline import STAGE_NAMES, rank_feed, run_pipeline, stage_filter, stage_hydrate
from app.ranking.types import RankContext


def test_stage_names_demo_friendly():
    assert "MultiActionScore" in STAGE_NAMES
    assert "DiversityMMR" in STAGE_NAMES
    assert len(STAGE_NAMES) >= 6


def test_pipeline_returns_top_k_with_scores(feed_items, oauth_ctx):
    oauth_ctx.limit = 5
    oauth_ctx.include_compose_cta = False
    result = run_pipeline(feed_items, oauth_ctx)
    assert result.stage_counts["candidates_in"] == len(feed_items)
    assert result.stage_counts["emitted"] == 5
    assert len(result.items) == 5
    for it in result.items:
        assert it.get("score") is not None
        assert isinstance(it.get("reason_chips"), list)
        assert len(it["reason_chips"]) >= 1


def test_reason_chips_present_on_all_items(feed_items, oauth_ctx):
    oauth_ctx.include_compose_cta = False
    items = rank_feed(
        feed_items,
        user_id=oauth_ctx.user_id,
        workspace_key=oauth_ctx.workspace_key,
        query_text=oauth_ctx.query_text,
        limit=8,
        now_iso=oauth_ctx.now_iso,
        include_compose_cta=False,
    )
    assert items
    for it in items:
        assert it.get("reason_chips"), f"missing chips on {it.get('id')}"


def test_compose_cta_appended(feed_items, oauth_ctx):
    oauth_ctx.limit = 5
    oauth_ctx.include_compose_cta = True
    result = run_pipeline(feed_items, oauth_ctx)
    assert result.items[-1]["source_type"] == "compose_cta"
    assert "Compose" in result.items[-1]["reason_chips"]
    # organic capped at limit; cta is trailing extra
    organic = [i for i in result.items if i["source_type"] != "compose_cta"]
    assert len(organic) <= 5


def test_filter_drops_low_quality(feed_items, oauth_ctx):
    junk = copy.deepcopy(feed_items[0])
    junk["id"] = "low-q"
    junk["quality_score"] = 0.1
    junk["title"] = "totally different low quality noise"
    junk["body_md"] = "unique low quality body that must not hash-collide"
    junk["provenance"] = {"ai_generated": False, "x_post_id": "unique-low-q"}
    hydrated = stage_hydrate(feed_items + [junk])
    kept, dropped = stage_filter(hydrated, oauth_ctx)
    assert dropped["low_quality"] >= 1
    assert all(i["id"] != "low-q" for i in kept)


def test_filter_drops_muted_topic(feed_items, oauth_ctx):
    oauth_ctx.muted_topic_keys = {"oauth-refresh"}
    hydrated = stage_hydrate(feed_items)
    kept, dropped = stage_filter(hydrated, oauth_ctx)
    assert dropped["muted_topic"] >= 1
    assert all(i.get("topic_key") != "oauth-refresh" for i in kept)


def test_filter_hash_dupe(feed_items, oauth_ctx):
    dup = copy.deepcopy(feed_items[0])
    # same title/body/source → same hash; new id
    dup["id"] = "dupe-id"
    hydrated = stage_hydrate(feed_items + [dup])
    kept, dropped = stage_filter(hydrated, oauth_ctx)
    assert dropped["hash_dupe"] >= 1


def test_oauth_query_prefers_oauth_items(feed_items, oauth_ctx):
    oauth_ctx.include_compose_cta = False
    oauth_ctx.limit = 4
    result = run_pipeline(feed_items, oauth_ctx)
    topics = [i.get("topic_key") for i in result.items]
    assert topics.count("oauth-refresh") >= 2
