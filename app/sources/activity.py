"""Normalize TUI ingest payloads into activity FeedItems.

Maps POST /v1/feed/ingest item bodies → FeedItem-shaped dicts with
source_type=activity and user_id set (personal, not shared catalog).

Public API:
  normalize_activity_item(raw, *, user_id, workspace_key=None) -> dict
  normalize_ingest_payload(payload) -> list[dict]
  normalize_ingest_items(items, *, user_id, workspace_key=None) -> list[dict]
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from app.sources.catalog import content_hash


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _as_str(val: Any, default: str = "") -> str:
    if val is None:
        return default
    return str(val)


def _truncate(s: str, n: int) -> str:
    s = (s or "").strip()
    if len(s) <= n:
        return s
    return s[: n - 1].rstrip() + "…"


def normalize_activity_item(
    raw: dict[str, Any] | None,
    *,
    user_id: str,
    workspace_key: str | None = None,
    default_session_origin: str | None = None,
) -> dict[str, Any]:
    """Normalize one ingest item into an activity FeedItem dict.

    - Forces source_type=activity
    - Sets user_id (required for personal scope)
    - author_id defaults to user_id
    - ai_generated=false
    - Ensures provenance.session_origin when available
    - Fills content_hash for catalog upsert
    """
    if not user_id or not str(user_id).strip():
        raise ValueError("user_id is required for activity items")

    raw = raw or {}
    uid = str(user_id).strip()

    title = _as_str(raw.get("title")).strip()
    body = _as_str(raw.get("body_md", raw.get("body"))).strip()
    if not title and body:
        title = _truncate(body.splitlines()[0], 120)
    if not title:
        title = "Session activity"
    title = _truncate(title, 200)

    # workspace: item wins, else caller default
    ws = raw.get("workspace_key")
    if ws is None or ws == "":
        ws = workspace_key
    if ws is not None:
        ws = str(ws) if ws != "" else None

    topic = raw.get("topic_key")
    if topic is not None:
        topic = str(topic).strip() or None

    media = raw.get("media")
    if media is None:
        media = {"kind": "none"}
    elif not isinstance(media, dict):
        media = {"kind": "none"}
    else:
        media = dict(media)
        media.setdefault("kind", "none")

    prov_in = raw.get("provenance") if isinstance(raw.get("provenance"), dict) else {}
    session_origin = (
        prov_in.get("session_origin")
        or raw.get("session_origin")
        or default_session_origin
    )
    provenance: dict[str, Any] = {
        "ai_generated": False,
        "urls": list(prov_in.get("urls") or raw.get("urls") or []),
        "model": None,
        "x_post_id": None,
        "session_origin": str(session_origin) if session_origin else None,
        "author_handle": prov_in.get("author_handle"),
    }

    # Preserve caller id if valid uuid-ish, else mint
    item_id = raw.get("id")
    if item_id:
        item_id = str(item_id)
        try:
            uuid.UUID(item_id)
        except (ValueError, TypeError, AttributeError):
            item_id = str(uuid.uuid4())
    else:
        item_id = str(uuid.uuid4())

    author_id = raw.get("author_id") or uid
    created_at = raw.get("created_at") or _now_iso()

    chips = raw.get("reason_chips")
    if not isinstance(chips, list) or not chips:
        chips = ["Your session"]
    else:
        chips = [str(c) for c in chips]
        if "Your session" not in chips:
            chips = ["Your session", *chips]

    quality = raw.get("quality_score")
    try:
        quality_f = float(quality) if quality is not None else 0.6
    except (TypeError, ValueError):
        quality_f = 0.6

    item: dict[str, Any] = {
        "id": item_id,
        "source_type": "activity",
        "title": title,
        "body_md": body,
        "media": media,
        "provenance": provenance,
        "ai_generated": False,
        "topic_key": topic,
        "workspace_key": ws,
        "user_id": uid,
        "author_id": str(author_id),
        "quality_score": quality_f,
        "score": raw.get("score"),
        "reason_chips": chips,
        "created_at": created_at,
        "content_hash": content_hash(title, body),
    }
    return item


def normalize_ingest_items(
    items: list[dict[str, Any]] | None,
    *,
    user_id: str,
    workspace_key: str | None = None,
) -> list[dict[str, Any]]:
    """Normalize a list of raw ingest items."""
    out: list[dict[str, Any]] = []
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        # Allow only activity-ish source types on this path; coerce others to activity
        st = raw.get("source_type")
        if st and st not in ("activity", None, ""):
            # Still accept but force activity for this normalizer
            raw = dict(raw)
            raw["source_type"] = "activity"
        out.append(
            normalize_activity_item(
                raw,
                user_id=user_id,
                workspace_key=workspace_key,
            )
        )
    return out


def normalize_ingest_payload(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Normalize a full POST /v1/feed/ingest body.

    Expected shape:
      {
        "user_id": "alice",
        "workspace_key": "repo:demo",   # optional default
        "items": [ { title, body_md, topic_key, ... }, ... ]
      }
    """
    payload = payload or {}
    user_id = payload.get("user_id")
    if not user_id or not str(user_id).strip():
        raise ValueError("ingest payload requires user_id")

    ws = payload.get("workspace_key")
    items = payload.get("items") or []
    if not isinstance(items, list):
        raise ValueError("ingest payload items must be a list")

    return normalize_ingest_items(
        items,
        user_id=str(user_id).strip(),
        workspace_key=str(ws) if ws else None,
    )


__all__ = [
    "normalize_activity_item",
    "normalize_ingest_items",
    "normalize_ingest_payload",
]
