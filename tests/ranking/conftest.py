"""Shared fixtures for ranking tests — loads grokathon-shared JSON."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

# Ensure grokathon root on path
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SHARED = Path("/Users/abishankasaha/Documents/grokathon-shared")
FIXTURES = SHARED / "fixtures" / "feed_items.json"

# Fixed "now" aligned with fixture created_at timestamps (2026-08-08)
NOW_ISO = "2026-08-08T12:00:00Z"

OAUTH_QUERY = "fix oauth refresh token expiry TokenExpired clock leeway"


@pytest.fixture(scope="session")
def feed_items_raw() -> list[dict]:
    with FIXTURES.open() as f:
        return json.load(f)


@pytest.fixture
def feed_items(feed_items_raw) -> list[dict]:
    # deep copy per test
    return json.loads(json.dumps(feed_items_raw))


@pytest.fixture
def oauth_ctx():
    from app.ranking.types import RankContext
    from app.ranking.scorer import tokenize

    return RankContext(
        user_id="alice",
        workspace_key="repo:demo",
        query_text=OAUTH_QUERY,
        query_tokens=frozenset(tokenize(OAUTH_QUERY)),
        now_iso=NOW_ISO,
        limit=15,
        include_compose_cta=True,
        modality_affinity={
            "video": 0.6,
            "audio": 0.3,
            "image": 0.3,
            "none": 0.25,
            "text": 0.25,
        },
    )
