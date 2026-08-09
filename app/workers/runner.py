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
    interval = int(__import__("os").environ.get("FEEDER_WORKER_INTERVAL_S", "60"))
    while True:
        try:
            from app.feed_slice import generate_feed_slice

            # One combined slice: X fetch + optional synth
            generate_feed_slice(synth=settings.feeder_enable_synth)
        except Exception as e:
            log.exception("worker tick failed: %s", e)
        time.sleep(max(15, interval))


if __name__ == "__main__":
    main()
