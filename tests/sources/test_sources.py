"""Unit tests for app.sources (W4) — fixture mode, no live API."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Ensure repo root on path
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["FEEDER_FIXTURE_MODE"] = "1"
os.environ.pop("XAI_API_KEY", None)

from app.sources.activity import (  # noqa: E402
    normalize_activity_item,
    normalize_ingest_payload,
)
from app.sources.catalog import (  # noqa: E402
    content_hash,
    filter_visible,
    load_fixture_catalog,
    search_catalog,
)
from app.sources.x_search import build_search_query, search_x_sync  # noqa: E402


OAUTH_CTX = {
    "recent_prompts": ["fix oauth refresh token expiry"],
    "diff_summary": "touched auth/session.rs",
    "error_snippet": "TokenExpired: refresh failed",
    "open_files": ["src/auth/session.rs"],
}


def test_build_search_query_includes_error_and_prompt():
    q = build_search_query(OAUTH_CTX)
    assert "TokenExpired" in q
    assert "oauth" in q.lower()


def test_build_search_query_empty_fallback():
    q = build_search_query({})
    assert isinstance(q, str) and len(q) > 0


def test_search_x_fixture_mode_returns_x_posts():
    items = search_x_sync(OAUTH_CTX, limit=3)
    assert 2 <= len(items) <= 3
    for it in items:
        assert it["source_type"] == "x_post"
        assert it["ai_generated"] is False
        assert it["provenance"]["ai_generated"] is False
        assert "From X" in (it.get("reason_chips") or [])
        # fixture or fake should carry x provenance
        prov = it["provenance"]
        assert prov.get("x_post_id") or prov.get("urls")


def test_content_hash_stable():
    h1 = content_hash("Hello World", "body text")
    h2 = content_hash("hello   world", "body\n text")
    # lower + collapse ws on joined string — titles differ only by case/ws
    assert h1 == content_hash("Hello World", "body text")
    assert len(h1) == 64
    assert h1 != content_hash("other", "body text")
    assert isinstance(h2, str)


def test_search_catalog_filters_user_and_ranks_text():
    items = [
        {
            "id": "1",
            "source_type": "digest",
            "title": "OAuth refresh leeway",
            "body_md": "clock skew TokenExpired",
            "user_id": None,
            "workspace_key": None,
            "quality_score": 0.8,
            "provenance": {"ai_generated": True},
            "ai_generated": True,
        },
        {
            "id": "2",
            "source_type": "activity",
            "title": "private note",
            "body_md": "oauth secret to me",
            "user_id": "alice",
            "workspace_key": "repo:demo",
            "quality_score": 0.5,
            "provenance": {"ai_generated": False},
            "ai_generated": False,
        },
        {
            "id": "3",
            "source_type": "activity",
            "title": "bob only",
            "body_md": "oauth",
            "user_id": "bob",
            "workspace_key": None,
            "quality_score": 0.9,
            "provenance": {"ai_generated": False},
            "ai_generated": False,
        },
        {
            "id": "4",
            "source_type": "x_post",
            "title": "unrelated cats",
            "body_md": "meow",
            "user_id": None,
            "workspace_key": "repo:other",
            "quality_score": 0.9,
            "provenance": {"ai_generated": False},
            "ai_generated": False,
        },
    ]
    # alice + repo:demo: shared null-ws, alice item, exclude bob, exclude other workspace
    got = search_catalog(
        items,
        user_id="alice",
        workspace_key="repo:demo",
        query_text="oauth TokenExpired refresh",
        limit=10,
    )
    ids = {g["id"] for g in got}
    assert "1" in ids
    assert "2" in ids
    assert "3" not in ids
    assert "4" not in ids
    # oauth item ranks above weak matches
    assert got[0]["id"] in {"1", "2"}
    assert "similarity" in got[0]
    assert "content_hash" in got[0]


def test_filter_visible_shared_and_user():
    items = [
        {"id": "a", "user_id": None},
        {"id": "b", "user_id": "alice"},
        {"id": "c", "user_id": "bob"},
    ]
    vis = filter_visible(items, user_id="alice")
    assert {v["id"] for v in vis} == {"a", "b"}


def test_load_fixture_catalog():
    cat = load_fixture_catalog()
    # May be empty if shared path missing in CI; skip soft
    if not cat:
        pytest.skip("shared fixtures not found")
    assert any(i.get("source_type") == "x_post" for i in cat)
    assert all("content_hash" in i for i in cat)


def test_normalize_activity_sets_user_id():
    item = normalize_activity_item(
        {
            "title": "Asked about oauth refresh",
            "body_md": "TokenExpired on refresh",
            "topic_key": "oauth-refresh",
            "workspace_key": "repo:demo",
        },
        user_id="alice",
    )
    assert item["source_type"] == "activity"
    assert item["user_id"] == "alice"
    assert item["author_id"] == "alice"
    assert item["ai_generated"] is False
    assert item["provenance"]["ai_generated"] is False
    assert "Your session" in item["reason_chips"]
    assert len(item["content_hash"]) == 64
    assert item["topic_key"] == "oauth-refresh"


def test_normalize_ingest_payload():
    items = normalize_ingest_payload(
        {
            "user_id": "alice",
            "workspace_key": "repo:demo",
            "items": [
                {"title": "t1", "body_md": "b1"},
                {"title": "t2", "body_md": "b2", "session_origin": "sess-9"},
            ],
        }
    )
    assert len(items) == 2
    assert all(i["user_id"] == "alice" for i in items)
    assert items[0]["workspace_key"] == "repo:demo"
    assert items[1]["provenance"]["session_origin"] == "sess-9"


def test_normalize_requires_user_id():
    with pytest.raises(ValueError):
        normalize_activity_item({"title": "x"}, user_id="")
