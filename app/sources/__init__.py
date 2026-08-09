"""Feeder content sources: catalog, X search, activity ingest."""

from app.sources.activity import (
    normalize_activity_item,
    normalize_ingest_items,
    normalize_ingest_payload,
)
from app.sources.catalog import (
    content_hash,
    load_fixture_catalog,
    merge_candidates,
    search_catalog,
)
from app.sources.x_search import build_search_query, search_x, search_x_sync
from app.sources.search_terms import curate_search_terms
from app.sources.x_api import fetch_x_posts
# mixer imported directly in routes.py to avoid circulars

__all__ = [
    "build_search_query",
    "search_x",
    "search_x_sync",
    "curate_search_terms",
    "fetch_x_posts",
    "content_hash",
    "search_catalog",
    "load_fixture_catalog",
    "merge_candidates",
    "normalize_activity_item",
    "normalize_ingest_items",
    "normalize_ingest_payload",
]
