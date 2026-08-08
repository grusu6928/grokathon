"""Budgeted synth gap-fill tick."""

from __future__ import annotations

import logging

from app.config import get_settings
from app.db import get_store

log = logging.getLogger("feeder.worker.synth")


def run_synthesize_tick() -> int:
    settings = get_settings()
    if settings.fixture_mode or not settings.feeder_enable_synth:
        log.info("synth skip (fixture or disabled)")
        return 0
    try:
        from app.synth import compute_coverage, synthesize_for_topic
    except Exception as e:
        log.warning("synth import failed: %s", e)
        return 0

    store = get_store()
    items = store.list_catalog(limit=100)
    cov_result = compute_coverage(items)
    cov = float(getattr(cov_result, "coverage", cov_result) or 0.0)
    if cov >= 0.5:
        log.info("synth skip coverage=%.2f", cov)
        return 0
    ctx = {"recent_prompts": ["improve coding agent feed ranking"]}
    new_item = synthesize_for_topic(ctx, "feeder-ranking", existing_similar=items[:20])
    if not new_item:
        return 0
    store.upsert_item(new_item)
    log.info("synth created %s", new_item.get("id"))
    return 1
