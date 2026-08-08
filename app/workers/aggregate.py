"""Periodic X aggregate for hot topics (best-effort)."""

from __future__ import annotations

import logging

from app.config import get_settings
from app.db import get_store
from app.sources.x_search import search_x_sync

log = logging.getLogger("feeder.worker.aggregate")


def run_aggregate_tick() -> int:
    settings = get_settings()
    if settings.fixture_mode or not settings.feeder_enable_x_search:
        log.info("aggregate skip (fixture or disabled)")
        return 0
    store = get_store()
    # Pull a generic eng query; real system would use active topic_keys
    ctx = {
        "recent_prompts": ["software engineering oauth rust python"],
        "error_snippet": "",
        "diff_summary": "",
    }
    items = search_x_sync(ctx, limit=5)
    n = 0
    for it in items:
        store.upsert_item(it)
        n += 1
    log.info("aggregate upserted %d", n)
    return n
