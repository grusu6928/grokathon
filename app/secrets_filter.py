"""Outbound secret redaction before any external API call."""

from __future__ import annotations

import re
from typing import Any

# API-key shaped tokens
_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"sk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"sk_live_[A-Za-z0-9_\-]{20,}"),
    re.compile(r"sk_test_[A-Za-z0-9_\-]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"ghp_[A-Za-z0-9]{36,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY-----[\s\S]*?-----END"),
    # high-entropy-ish long tokens
    re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9_\-]{40,}(?![A-Za-z0-9])"),
]

_REDACTED = "[REDACTED]"


def redact_text(text: str | None) -> str:
    if not text:
        return ""
    out = text
    for pat in _PATTERNS:
        out = pat.sub(_REDACTED, out)
    return out


def redact_context(context: dict[str, Any] | None) -> dict[str, Any]:
    """Return a copy of feed context with secrets stripped."""
    if not context:
        return {}
    ctx = dict(context)
    for key in ("diff_summary", "error_snippet", "cwd"):
        if key in ctx and isinstance(ctx[key], str):
            ctx[key] = redact_text(ctx[key])
    if isinstance(ctx.get("recent_prompts"), list):
        ctx["recent_prompts"] = [redact_text(str(p)) for p in ctx["recent_prompts"]]
    if isinstance(ctx.get("open_files"), list):
        # paths usually fine; still redact odd tokens in path strings
        ctx["open_files"] = [redact_text(str(p)) for p in ctx["open_files"]]
    return ctx


def context_to_query_text(context: dict[str, Any] | None) -> str:
    ctx = redact_context(context)
    parts: list[str] = []
    if ctx.get("error_snippet"):
        parts.append(str(ctx["error_snippet"]))
    for p in ctx.get("recent_prompts") or []:
        parts.append(str(p))
    if ctx.get("diff_summary"):
        parts.append(str(ctx["diff_summary"]))
    for f in (ctx.get("open_files") or [])[:5]:
        parts.append(str(f))
    return "\n".join(parts).strip()
