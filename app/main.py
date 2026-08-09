"""Feeder FastAPI entrypoint."""

from __future__ import annotations

import logging
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import router
from app.config import get_settings

settings = get_settings()
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

app = FastAPI(title="Feeder", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(router)


@app.on_event("startup")
def _startup() -> None:
    # Eager store init so fixture load happens once
    from app.db import get_store

    store = get_store()
    logging.getLogger("feeder").info(
        "feeder up role=%s memory=%s fixture=%s x_bearer=%s xai=%s",
        settings.feeder_role,
        store.using_memory,
        settings.fixture_mode,
        bool(settings.x_bearer_token),
        bool(settings.xai_api_key),
    )
    # Continuous catalog generation — feed keeps growing while the API is up.
    if not settings.fixture_mode:
        import threading
        import time

        log = logging.getLogger("feeder")

        def _loop() -> None:
            from app.feed_slice import generate_feed_slice, recent_contexts

            interval = int(os.environ.get("FEEDER_WORKER_INTERVAL_S", "40"))
            # Cap fan-out: one tick generates for at most N recently-active users
            # so a busy server cannot blow up a single tick.
            max_users = max(1, int(os.environ.get("FEEDER_TICK_MAX_USERS", "3")))
            # No startup warm with default oauth/rust terms — that poisons the catalog.
            # Gen only after a real user query has set session context.
            while True:
                time.sleep(max(15, interval))
                sessions = recent_contexts(limit=max_users)
                if not sessions:
                    log.debug("feed tick skip — waiting for user session context")
                    continue
                for uid, _ctx in sessions:
                    try:
                        # Pass user_id only: generate_feed_slice re-reads that
                        # user's stored context (passing it back in would keep
                        # refreshing its TTL and never let it go stale).
                        stats = generate_feed_slice(
                            user_id=uid, synth=settings.feeder_enable_synth
                        )
                        log.info("feed tick user=%s %s", uid or "-", stats)
                    except Exception:
                        log.exception("feed tick failed user=%s", uid or "-")

        threading.Thread(target=_loop, name="feeder-gen-loop", daemon=True).start()
        log.info(
            "feeder-gen-loop started interval=%ss max_users_per_tick=%s (no default warm)",
            os.environ.get("FEEDER_WORKER_INTERVAL_S", "40"),
            os.environ.get("FEEDER_TICK_MAX_USERS", "3"),
        )


def run() -> None:
    import uvicorn

    port = int(os.environ.get("PORT", settings.port))
    uvicorn.run("app.main:app", host="0.0.0.0", port=port, reload=False)


if __name__ == "__main__":
    run()
