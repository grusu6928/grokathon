"""Feeder FastAPI entrypoint."""

from __future__ import annotations

import logging
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import router
from app.api.jams import router as jams_router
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
app.include_router(jams_router)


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
            from app.feed_slice import generate_feed_slice, has_session_context, last_context

            interval = int(os.environ.get("FEEDER_WORKER_INTERVAL_S", "40"))
            # No startup warm with default oauth/rust terms — that poisons the catalog.
            # Gen only after a real user query has set session context.
            while True:
                time.sleep(max(15, interval))
                if not has_session_context():
                    log.debug("feed tick skip — waiting for user session context")
                    continue
                try:
                    stats = generate_feed_slice(
                        last_context(), synth=settings.feeder_enable_synth
                    )
                    log.info("feed tick %s", stats)
                except Exception:
                    log.exception("feed tick failed")

        threading.Thread(target=_loop, name="feeder-gen-loop", daemon=True).start()
        log.info(
            "feeder-gen-loop started interval=%ss (no default warm)",
            os.environ.get("FEEDER_WORKER_INTERVAL_S", "40"),
        )


def run() -> None:
    import uvicorn

    port = int(os.environ.get("PORT", settings.port))
    uvicorn.run("app.main:app", host="0.0.0.0", port=port, reload=False)


if __name__ == "__main__":
    run()
