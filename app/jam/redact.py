"""Redact ACP-shaped stream events before persist / fanout."""

from __future__ import annotations

from typing import Any, Optional

from app.secrets_filter import redact_text

_THOUGHT_KINDS = frozenset(
    {"agent_thought_chunk", "thought", "thinking", "agent_thought"}
)


def _clamp(s: str, n: int) -> str:
    if len(s) <= n:
        return s
    return s[: n - 1] + "…"


def redact_stream_event(ev: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Return a redacted copy, or None to drop (e.g. thought chunks)."""
    kind = str(ev.get("kind") or ev.get("session_update") or "").lower()
    if kind in _THOUGHT_KINDS:
        return None

    out = dict(ev)
    if "session_update" in out and not out.get("kind"):
        out["kind"] = out["session_update"]
    out["kind"] = str(out.get("kind") or "event")

    if out.get("title") is not None:
        out["title"] = _clamp(redact_text(str(out["title"])), 200)
    if out.get("text") is not None:
        out["text"] = _clamp(redact_text(str(out["text"])), 2000)

    # Scrub nested tool raw fields lightly
    tool = out.get("tool")
    if isinstance(tool, dict):
        tool = dict(tool)
        for k in ("rawInput", "raw_input", "rawOutput", "raw_output", "input", "output"):
            if k in tool and tool[k] is not None:
                val = tool[k]
                if isinstance(val, str):
                    tool[k] = _clamp(redact_text(val), 500)
                elif isinstance(val, dict):
                    tool[k] = {"_redacted": True, "keys": list(val.keys())[:20]}
        out["tool"] = tool

    payload = out.get("payload")
    if isinstance(payload, dict):
        payload = dict(payload)
        if "tool" in payload and isinstance(payload["tool"], dict):
            # already handled top-level; keep small
            pass
        out["payload"] = payload

    return out
