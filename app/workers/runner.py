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
    interval = 300  # 5 min
    while True:
        try:
            from app.workers.aggregate import run_aggregate_tick
            from app.workers.synthesize import run_synthesize_tick

            run_aggregate_tick()
            run_synthesize_tick()
        except Exception as e:
            log.exception("worker tick failed: %s", e)
        time.sleep(interval)


if __name__ == "__main__":
    main()
