"""Periodic X + catalog warm via generate_feed_slice."""

from __future__ import annotations

import logging

from app.config import get_settings
from app.feed_slice import generate_feed_slice

log = logging.getLogger("feeder.worker.aggregate")


def run_aggregate_tick() -> int:
    settings = get_settings()
    if settings.feeder_fixture_mode and not settings.feeder_enable_x_search:
        log.info("aggregate skip")
        return 0
    stats = generate_feed_slice(synth=settings.feeder_enable_synth)
    return int(stats.get("x_upserted") or 0) + int(stats.get("synth_upserted") or 0)
