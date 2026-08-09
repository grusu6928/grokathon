#!/usr/bin/env python3
"""Wipe feed_items catalog (impressions/feedback cascade).

Usage (from repo root, with .env):
  PYTHONPATH=. python scripts/clear_catalog.py
"""

from __future__ import annotations

import os
import sys

# repo root on path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv

load_dotenv(".env", override=True)
os.environ.setdefault("FEEDER_FIXTURE_MODE", "0")

from app.config import get_settings
from app.db import get_store, reset_store

get_settings.cache_clear()
reset_store()
store = get_store()
before = len(store.list_catalog(limit=5000))
stats = store.clear_catalog()
print("cleared", stats, "listed_before", before)
