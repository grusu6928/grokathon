"""Synth tick — generate_feed_slice with synth enabled."""

from __future__ import annotations

import logging
import os

from app.config import get_settings
from app.feed_slice import generate_feed_slice, recent_contexts

log = logging.getLogger("feeder.worker.synth")


def run_synthesize_tick(*, user_id: str | None = None) -> int:
    """Generate synth posts for recently-active users (capped fan-out per tick)."""
    settings = get_settings()
    if settings.fixture_mode and not settings.xai_api_key:
        # still allow fixture synth posts via generate_post fixture path
        pass
    if not settings.feeder_enable_synth:
        log.info("synth disabled")
        return 0
    if user_id:
        sessions: list[tuple[str | None, dict]] = [(user_id, {})]
    else:
        max_users = max(1, int(os.environ.get("FEEDER_TICK_MAX_USERS", "3")))
        sessions = recent_contexts(limit=max_users)
    n = 0
    for uid, _ctx in sessions:
        stats = generate_feed_slice(user_id=uid, synth=True)
        got = int(stats.get("synth_upserted") or 0)
        n += got
        log.info("synth tick user=%s upserted=%d terms=%s", uid or "-", got, stats.get("terms"))
    return n
