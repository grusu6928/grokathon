"""Supabase access with in-memory fixture fallback."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from app.config import Settings, get_settings
from app.sources.catalog import content_hash, load_fixture_catalog

log = logging.getLogger("feeder.db")


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class FeedStore:
    """Catalog store: Supabase when configured, else process-local fixtures."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._sb = None
        self._mem: list[dict[str, Any]] = []
        self._impressions: list[dict[str, Any]] = []
        self._feedback: list[dict[str, Any]] = []
        self._fingerprints: list[dict[str, Any]] = []
        if not self.settings.has_supabase or self.settings.fixture_mode:
            self._mem = [dict(x) for x in load_fixture_catalog()]
            log.info("FeedStore: fixture/memory mode (%d items)", len(self._mem))
        else:
            try:
                from supabase import create_client

                self._sb = create_client(
                    self.settings.supabase_url,
                    self.settings.supabase_service_role_key,
                )
                log.info("FeedStore: supabase connected")
            except Exception as e:
                log.warning("supabase init failed, falling back to fixtures: %s", e)
                self._mem = [dict(x) for x in load_fixture_catalog()]

    @property
    def using_memory(self) -> bool:
        return self._sb is None

    def list_catalog(self, limit: int = 200) -> list[dict[str, Any]]:
        if self._sb is None:
            return list(self._mem)[:limit]
        try:
            res = (
                self._sb.table("feed_items")
                .select("*")
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
            return list(res.data or [])
        except Exception as e:
            log.warning("list_catalog failed: %s", e)
            if not self._mem:
                self._mem = [dict(x) for x in load_fixture_catalog()]
            return list(self._mem)[:limit]

    def upsert_item(self, item: dict[str, Any]) -> dict[str, Any]:
        row = dict(item)
        row.setdefault("id", str(uuid.uuid4()))
        row.setdefault("created_at", _now())
        if not row.get("content_hash"):
            row["content_hash"] = content_hash(row.get("title") or "", row.get("body_md") or "")
        # strip ranker-only fields that aren't columns
        for k in ("score", "reason_chips", "embedding", "store_count"):
            # keep embedding if list for supabase
            pass
        emb = row.pop("embedding", None)
        score = row.pop("score", None)
        chips = row.pop("reason_chips", None)
        row.pop("store_count", None)

        if self._sb is None:
            # exact dupe by content_hash
            for i, existing in enumerate(self._mem):
                if existing.get("content_hash") == row["content_hash"]:
                    return existing
            self._mem.insert(0, row)
            # reattach for response
            if score is not None:
                row["score"] = score
            if chips is not None:
                row["reason_chips"] = chips
            return row

        try:
            payload = {
                "id": row["id"],
                "user_id": row.get("user_id"),
                "author_id": row.get("author_id"),
                "workspace_key": row.get("workspace_key"),
                "source_type": row["source_type"],
                "title": row["title"],
                "body_md": row.get("body_md") or "",
                "media": row.get("media") or {},
                "provenance": row.get("provenance") or {"ai_generated": False},
                "content_hash": row["content_hash"],
                "topic_key": row.get("topic_key"),
                "quality_score": row.get("quality_score") or 0.5,
                "engagement": row.get("engagement") or {},
            }
            if emb is not None:
                payload["embedding"] = emb
            res = (
                self._sb.table("feed_items")
                .upsert(payload, on_conflict="content_hash")
                .execute()
            )
            data = (res.data or [payload])[0]
            if score is not None:
                data["score"] = score
            if chips is not None:
                data["reason_chips"] = chips
            return data
        except Exception as e:
            log.warning("upsert_item failed: %s", e)
            self._mem.insert(0, row)
            return row

    def log_impressions(
        self,
        user_id: str,
        query_id: str,
        items: list[dict[str, Any]],
    ) -> None:
        rows = []
        for pos, it in enumerate(items):
            rows.append(
                {
                    "user_id": user_id,
                    "item_id": it.get("id"),
                    "query_id": query_id,
                    "position": pos,
                    "created_at": _now(),
                }
            )
        if self._sb is None:
            self._impressions.extend(rows)
            return
        try:
            self._sb.table("impressions").insert(rows).execute()
        except Exception as e:
            log.warning("log_impressions failed: %s", e)
            self._impressions.extend(rows)

    def log_feedback(self, user_id: str, item_id: str, action: str) -> None:
        row = {
            "user_id": user_id,
            "item_id": item_id,
            "action": action,
            "created_at": _now(),
        }
        if self._sb is None:
            self._feedback.append(row)
            # bump store_count in mem
            if action == "store":
                for it in self._mem:
                    if it.get("id") == item_id:
                        eng = dict(it.get("engagement") or {})
                        eng["store_count"] = int(eng.get("store_count") or 0) + 1
                        it["engagement"] = eng
            return
        try:
            self._sb.table("feedback").insert(row).execute()
        except Exception as e:
            log.warning("log_feedback failed: %s", e)

    def recent_seen_ids(self, user_id: str, limit: int = 50) -> set[str]:
        if self._sb is None:
            ids = [
                r["item_id"]
                for r in reversed(self._impressions)
                if r.get("user_id") == user_id and r.get("item_id")
            ]
            return set(ids[:limit])
        try:
            res = (
                self._sb.table("impressions")
                .select("item_id")
                .eq("user_id", user_id)
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
            return {r["item_id"] for r in (res.data or []) if r.get("item_id")}
        except Exception:
            return set()


_store: FeedStore | None = None


def get_store() -> FeedStore:
    global _store
    if _store is None:
        _store = FeedStore()
    return _store
