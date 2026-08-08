"""Tests for content_hash, topic_key slugify, near-dupe thresholds."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.synth.dedupe import (
    ITEM_SIM_THRESHOLD,
    QUERY_SIM_THRESHOLD,
    content_hash,
    content_hash_parts,
    is_near_dupe,
    normalize_text,
    should_skip_generation,
    slugify_topic,
    topic_key_from_context,
)


def test_normalize_collapses_whitespace_and_case():
    assert normalize_text("  Foo   BAR\n") == "foo bar"
    assert normalize_text("Café") == normalize_text("CAFÉ")


def test_content_hash_stable_and_case_insensitive():
    a = content_hash("Hello World")
    b = content_hash("  hello   world  ")
    c = content_hash("hello world!")
    assert a == b
    assert len(a) == 64
    assert all(ch in "0123456789abcdef" for ch in a)
    assert a != c  # punctuation preserved after normalize (only ws/case)


def test_content_hash_parts_joins_fields():
    h1 = content_hash_parts("Title", "Body text")
    h2 = content_hash_parts("title", "  body   text ")
    h3 = content_hash_parts("Title", "Other")
    assert h1 == h2
    assert h1 != h3


def test_slugify_topic_kebab():
    assert slugify_topic("OAuth Refresh Tokens!") == "oauth-refresh-tokens"
    assert slugify_topic("  ") == "general"
    assert slugify_topic("a" * 100).count("-") >= 0
    assert len(slugify_topic("a" * 100)) <= 64


def test_topic_key_from_context_prefers_error():
    ctx = {
        "error_snippet": "TokenExpired: refresh failed",
        "recent_prompts": ["unrelated prompt"],
    }
    assert "token" in topic_key_from_context(ctx) or "expired" in topic_key_from_context(ctx)


def test_item_near_dupe_threshold_0_92():
    assert ITEM_SIM_THRESHOLD == 0.92
    assert is_near_dupe(0.92, kind="item") is True
    assert is_near_dupe(0.919, kind="item") is False
    assert is_near_dupe(0.99, kind="item") is True
    assert is_near_dupe(0.5, kind="item") is False


def test_query_near_dupe_threshold_0_88():
    assert QUERY_SIM_THRESHOLD == 0.88
    assert is_near_dupe(0.88, kind="query") is True
    assert is_near_dupe(0.879, kind="query") is False
    assert is_near_dupe(0.90, kind="query") is True
    # item threshold should NOT fire at 0.90 if kind=item... wait 0.90 < 0.92
    assert is_near_dupe(0.90, kind="item") is False


def test_should_skip_generation_on_high_similarity():
    skip, match = should_skip_generation(
        [
            {"id": "a", "similarity": 0.5},
            {"id": "b", "similarity": 0.95, "title": "near"},
        ]
    )
    assert skip is True
    assert match is not None
    assert match["id"] == "b"


def test_should_not_skip_below_threshold():
    skip, match = should_skip_generation(
        [{"id": "a", "task_sim": 0.91}, {"id": "b", "score": 0.8}]
    )
    assert skip is False
    assert match["id"] == "a"


def test_should_skip_empty():
    skip, match = should_skip_generation([])
    assert skip is False
    assert match is None
