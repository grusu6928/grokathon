"""W3 core tests — no live API."""

import os

from app.synth import synthesize_for_topic
from app.synth.dedupe import (
    content_hash,
    content_hash_parts,
    is_near_dupe,
    should_skip_generation,
    slugify_topic,
)
from app.synth.judge import QUALITY_DROP_THRESHOLD, should_keep
from app.synth.planner import compute_coverage


def test_content_hash_stable():
    assert content_hash("hello world") == content_hash("hello world")
    assert content_hash_parts("Hello", "body") == content_hash_parts("Hello", "body")
    assert isinstance(content_hash("x"), str) and len(content_hash("x")) >= 16


def test_slugify():
    assert "oauth" in slugify_topic("OAuth Refresh!! Tokens")


def test_near_dupe_thresholds():
    assert is_near_dupe(0.95, kind="item") is True
    assert is_near_dupe(0.5, kind="item") is False
    assert is_near_dupe(0.90, kind="query") is True


def test_should_skip():
    skip, _ = should_skip_generation([{"similarity": 0.95, "id": "a"}])
    assert skip is True
    skip2, _ = should_skip_generation([{"similarity": 0.1, "id": "b"}])
    assert skip2 is False
    skip3, _ = should_skip_generation([])
    assert skip3 is False


def test_judge_threshold():
    assert should_keep(0.7) is True
    assert should_keep(QUALITY_DROP_THRESHOLD - 0.01) is False


def test_coverage_runs():
    items = [
        {"source_type": "x_post", "score": 0.9},
        {"source_type": "digest", "score": 0.8},
    ]
    r = compute_coverage(items)
    assert hasattr(r, "coverage")
    assert 0.0 <= r.coverage <= 1.0


def test_synthesize_fixture_mode():
    os.environ["FEEDER_FIXTURE_MODE"] = "1"
    item = synthesize_for_topic(
        {"recent_prompts": ["oauth refresh token"]},
        "oauth-refresh",
        existing_similar=[],
    )
    assert item is not None
    assert item.get("ai_generated") is True
    assert item.get("title")
