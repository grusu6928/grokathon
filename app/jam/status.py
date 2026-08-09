"""Plane status derivation from stream event kinds."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

PLANE_STATUSES = frozenset(
    {
        "connecting",
        "idle",
        "prompting",
        "thinking",
        "streaming",
        "tool",
        "awaiting_perm",
        "compacting",
        "error",
        "offline",
    }
)

_HEADLINE_MAX = 120


def _clip(text: str | None, n: int = _HEADLINE_MAX) -> str | None:
    if not text:
        return None
    t = text.strip()
    if not t:
        return None
    if len(t) <= n:
        return t
    return t[: n - 1].rstrip() + "…"


def _tool_name(payload: dict | None) -> str | None:
    if not payload:
        return None
    for key in ("name", "tool_name", "function"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    # nested tool dict: {"tool": {"name": "grep", "status": "..."}}
    tool = payload.get("tool") or payload.get("tool_call") or payload.get("toolCall")
    if isinstance(tool, dict):
        name = tool.get("name") or tool.get("tool_name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    if isinstance(tool, str) and tool.strip():
        return tool.strip()
    return None


def _tool_status(payload: dict | None) -> str | None:
    if not payload:
        return None
    for key in ("status", "state", "phase"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    tool = payload.get("tool")
    if isinstance(tool, dict):
        val = tool.get("status") or tool.get("state")
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    return None


def derive_status(
    kind: str,
    payload: dict | None = None,
    prev_status: str = "idle",
    *,
    title: str | None = None,
    text: str | None = None,
) -> tuple[str, str | None, str | None]:
    """Return (status, status_detail, headline_clip) from an event kind."""
    k = (kind or "").strip().lower()
    payload = payload if isinstance(payload, dict) else None
    prev = prev_status if prev_status in PLANE_STATUSES else "idle"

    if k in ("heartbeat", "ping", "keep_alive"):
        if prev == "offline":
            return "idle", None, None
        return prev, None, None

    if k in ("error", "agent_error", "run_error"):
        detail = None
        if payload:
            msg = payload.get("message") or payload.get("error") or payload.get("text")
            if isinstance(msg, str):
                detail = _clip(msg, 80)
        return "error", detail or _clip(title or text, 80), _clip(title or text)

    if k in ("awaiting_perm", "awaiting_permission", "permission_request"):
        return "awaiting_perm", _tool_name(payload), _clip(title or text)

    if k in ("compacting", "compaction", "context_compact"):
        return "compacting", None, _clip(title or "compacting")

    if k in ("user_message", "user_message_chunk", "user", "prompt"):
        raw = text
        if not raw and payload:
            r = payload.get("text") or payload.get("content") or payload.get("message")
            if isinstance(r, str):
                raw = r
        if not raw:
            raw = title
        return "prompting", None, _clip(raw)

    if k in ("agent_thought_chunk", "thought_chunk", "thinking", "agent_thought"):
        return "thinking", None, _clip(title)

    if k in (
        "agent_message_chunk",
        "message_chunk",
        "agent_message",
        "assistant_message",
        "streaming",
    ):
        return "streaming", None, _clip(title or text)

    if k in (
        "tool_call",
        "tool_call_update",
        "tool_use",
        "tool_result",
        "tool",
    ):
        name = _tool_name(payload) or (title if title else None)
        st = _tool_status(payload)
        if st in ("completed", "complete", "done", "success", "finished"):
            if prev in ("tool", "streaming", "thinking"):
                return "streaming", name, _clip(title or name)
            return "idle", name, _clip(title or name)
        if st in ("error", "failed"):
            return "error", name, _clip(title or name)
        return "tool", name, _clip(title or name)

    if k in ("run_end", "done", "turn_end", "idle"):
        return "idle", None, None

    if k in ("run_start", "turn_start", "agent_start"):
        return "thinking", None, None

    if k in ("offline", "disconnect", "left"):
        return "offline", None, None

    if k in ("connecting", "connect", "joined"):
        return "connecting", None, None

    # Unknown kind: preserve previous status
    return prev, None, None


def idle_if_stale(
    last_event_at: datetime | float | str | None,
    now: datetime | float | None,
    status: str,
    idle_s: float = 30,
) -> str:
    """If status is active and last event is older than idle_s, return idle.

    Offline/error/connecting are left unchanged. Already-idle stays idle.
    """
    if status in ("offline", "error", "connecting", "idle"):
        return status

    if last_event_at is None:
        return status

    def _to_epoch(v: datetime | float | str | None) -> float | None:
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, datetime):
            dt = v if v.tzinfo else v.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        if isinstance(v, str):
            s = v.strip()
            if not s:
                return None
            try:
                return float(s)
            except ValueError:
                pass
            # ISO-8601
            try:
                if s.endswith("Z"):
                    s = s[:-1] + "+00:00"
                return datetime.fromisoformat(s).timestamp()
            except ValueError:
                return None
        return None

    last_ts = _to_epoch(last_event_at)
    now_ts = _to_epoch(now)
    if now_ts is None:
        now_ts = datetime.now(timezone.utc).timestamp()
    if last_ts is None:
        return status

    if (now_ts - last_ts) >= float(idle_s):
        return "idle"
    return status
