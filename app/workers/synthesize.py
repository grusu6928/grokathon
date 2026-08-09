"""Synth tick — generate_feed_slice with synth enabled."""

from __future__ import annotations

import logging

from app.config import get_settings
from app.feed_slice import generate_feed_slice

log = logging.getLogger("feeder.worker.synth")


def run_synthesize_tick() -> int:
    settings = get_settings()
    if settings.fixture_mode and not settings.xai_api_key:
        # still allow fixture synth posts via generate_post fixture path
        pass
    if not settings.feeder_enable_synth:
        log.info("synth disabled")
        return 0
    stats = generate_feed_slice(synth=True)
    n = int(stats.get("synth_upserted") or 0)
    log.info("synth tick upserted=%d terms=%s", n, stats.get("terms"))
    return n
