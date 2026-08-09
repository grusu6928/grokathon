"""Periodic X + catalog warm via generate_feed_slice."""

from __future__ import annotations

import logging
import os

from app.config import get_settings
from app.feed_slice import generate_feed_slice, recent_contexts

log = logging.getLogger("feeder.worker.aggregate")


def run_aggregate_tick(*, user_id: str | None = None) -> int:
    """Warm the catalog for recently-active users (capped fan-out per tick)."""
    settings = get_settings()
    if settings.feeder_fixture_mode and not settings.feeder_enable_x_search:
        log.info("aggregate skip")
        return 0
    if user_id:
        sessions: list[tuple[str | None, dict]] = [(user_id, {})]
    else:
        max_users = max(1, int(os.environ.get("FEEDER_TICK_MAX_USERS", "3")))
        sessions = recent_contexts(limit=max_users)
    total = 0
    for uid, _ctx in sessions:
        stats = generate_feed_slice(user_id=uid, synth=settings.feeder_enable_synth)
        total += int(stats.get("x_upserted") or 0) + int(stats.get("synth_upserted") or 0)
    return total
