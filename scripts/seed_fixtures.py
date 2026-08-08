#!/usr/bin/env python3
"""Seed Postgres feed_items from grokathon-shared fixtures via DB_CONNECTION_STRING.

Usage:
  export DB_CONNECTION_STRING='postgresql://...'
  python scripts/seed_fixtures.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Allow running without install
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("FEEDER_FIXTURE_MODE", "0")


def main() -> int:
    if not (
        os.environ.get("DB_CONNECTION_STRING")
        or os.environ.get("DATABASE_URL")
        or os.environ.get("POSTGRES_URL")
    ):
        # load .env if present
        env_path = Path(__file__).resolve().parents[1] / ".env"
        if env_path.is_file():
            for line in env_path.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())

    from app.config import get_settings
    from app.db import FeedStore, reset_store

    get_settings.cache_clear()
    reset_store()
    s = get_settings()
    if not s.has_postgres:
        print("Set DB_CONNECTION_STRING", file=sys.stderr)
        return 1

    store = FeedStore(s)
    if store.using_memory:
        print("Failed to connect to postgres (still in memory mode)", file=sys.stderr)
        return 1

    items = store.list_catalog(limit=500)
    print(f"postgres ok — {len(items)} feed_items")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
