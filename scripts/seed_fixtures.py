#!/usr/bin/env python3
"""W1 helper: seed Supabase feed_items from grokathon-shared fixtures.

Usage:
  export SUPABASE_URL=...
  export SUPABASE_SERVICE_ROLE_KEY=...
  python scripts/seed_fixtures.py

Requires: pip install supabase python-dotenv
Applies rows without embeddings (W5/worker can backfill embeds later).
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHARED = ROOT.parent / "grokathon-shared"
FIXTURES = SHARED / "fixtures" / "feed_items.json"


def content_hash(title: str, body: str) -> str:
    norm = " ".join((title + "\n" + body).lower().split())
    return hashlib.sha256(norm.encode()).hexdigest()


def main() -> int:
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        print("Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY", file=sys.stderr)
        return 1

    try:
        from supabase import create_client
    except ImportError:
        print("pip install supabase", file=sys.stderr)
        return 1

    items = json.loads(FIXTURES.read_text())
    sb = create_client(url, key)
    rows = []
    for it in items:
        rows.append(
            {
                "id": it["id"],
                "user_id": it.get("user_id"),
                "author_id": it.get("author_id"),
                "workspace_key": it.get("workspace_key"),
                "source_type": it["source_type"],
                "title": it["title"],
                "body_md": it.get("body_md") or "",
                "media": it.get("media") or {},
                "provenance": it.get("provenance") or {"ai_generated": False},
                "content_hash": content_hash(it["title"], it.get("body_md") or ""),
                "topic_key": it.get("topic_key"),
                "quality_score": it.get("quality_score") or 0.5,
                "engagement": {},
            }
        )

    # upsert on id
    res = sb.table("feed_items").upsert(rows, on_conflict="id").execute()
    print(f"upserted {len(rows)} fixtures")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
