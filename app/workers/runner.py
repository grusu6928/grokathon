"""Background worker loop — aggregate + optional synth gap-fill."""

from __future__ import annotations

import logging
import time

from app.config import get_settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("feeder.worker")


def main() -> None:
    settings = get_settings()
    log.info("worker starting role=%s fixture=%s", settings.feeder_role, settings.fixture_mode)
    # Warm catalog often so the dock never waits on LLM/X
    import os

    interval = int(os.environ.get("FEEDER_WORKER_INTERVAL_S", "60"))
    # Cap fan-out per tick so one tick cannot generate for unboundedly many users.
    max_users = max(1, int(os.environ.get("FEEDER_TICK_MAX_USERS", "3")))
    while True:
        try:
            from app.feed_slice import generate_feed_slice, recent_contexts

            # One combined slice per recently-active user: X fetch + optional synth
            sessions = recent_contexts(limit=max_users)
            if not sessions:
                log.debug("worker tick skip — no user session context")
            for uid, _ctx in sessions:
                generate_feed_slice(user_id=uid, synth=settings.feeder_enable_synth)
        except Exception as e:
            log.exception("worker tick failed: %s", e)
        time.sleep(max(15, interval))


if __name__ == "__main__":
    main()
