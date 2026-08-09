"""LLM plane/room digests for jam multiplayer."""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from app.config import get_settings
from app.secrets_filter import redact_text

log = logging.getLogger("feeder.jam.digest")

XAI_BASE = os.environ.get("XAI_BASE_URL", "https://api.x.ai/v1").rstrip("/")
XAI_MODEL = os.environ.get("XAI_MODEL", "grok-4-fast")


def _fixture() -> bool:
    s = get_settings()
    return s.fixture_mode or not (s.xai_api_key or "").strip()


def _clip(s: str, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _chat(system: str, user: str, *, max_tokens: int = 180) -> str | None:
    settings = get_settings()
    key = (settings.xai_api_key or "").strip()
    if not key:
        return None
    url = f"{settings.xai_base_url.rstrip('/')}/chat/completions"
    payload = {
        "model": XAI_MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.35,
        "max_tokens": max_tokens,
    }
    try:
        with httpx.Client(timeout=25.0) as client:
            res = client.post(
                url,
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            if res.status_code >= 300:
                log.warning("digest chat %s: %s", res.status_code, res.text[:200])
                return None
            data = res.json()
            choices = data.get("choices") or []
            if not choices:
                return None
            text = (choices[0].get("message") or {}).get("content") or ""
            text = redact_text(str(text).strip())
            return text or None
    except Exception:
        log.exception("digest chat failed")
        return None


def plane_digest(origin: str, events: list[dict[str, Any]], *, headline: str | None = None) -> str:
    """1–3 sentence digest of a plane's recent stream."""
    lines: list[str] = []
    if headline:
        lines.append(f"headline: {redact_text(headline)}")
    for ev in events[-12:]:
        kind = ev.get("kind") or "?"
        title = redact_text(str(ev.get("title") or ""))
        text = redact_text(str(ev.get("text") or ""))[:160]
        lines.append(f"- {kind}: {title} {text}".strip())
    blob = "\n".join(lines) or "(no events)"
    if _fixture():
        return _clip(
            f"{origin} is active in the jam"
            + (f" — {headline}" if headline else "")
            + f" ({len(events)} recent events).",
            280,
        )
    out = _chat(
        "Summarize what one coding agent is doing in a multiplayer jam. "
        "1-2 concrete sentences. No URLs. No hashtags. No secrets.",
        f"Plane origin: {origin}\nRecent events:\n{blob}",
        max_tokens=120,
    )
    return out or _clip(f"{origin}: {headline or 'working'}", 280)


def room_digest(planes: list[dict[str, Any]], events: list[dict[str, Any]]) -> str:
    """Short room brief for jam autotx inject + feed digest card."""
    bits = []
    for p in planes:
        bits.append(
            f"{p.get('origin')}[{p.get('status')}"
            f"{('/' + str(p['status_detail'])) if p.get('status_detail') else ''}] "
            f"{p.get('headline') or p.get('digest_md') or ''}"
        )
    recent = []
    for ev in events[-20:]:
        recent.append(
            f"- {ev.get('origin') or ev.get('plane_id')}: "
            f"{ev.get('kind')} {redact_text(str(ev.get('title') or ev.get('text') or ''))[:100]}"
        )
    body = "Planes:\n" + "\n".join(bits[:12]) + "\n\nRecent:\n" + "\n".join(recent[:15])
    if _fixture():
        origins = ", ".join(str(p.get("origin") or "?") for p in planes[:6]) or "none"
        return _clip(f"Jam room with {len(planes)} planes ({origins}). Shared feed is live.", 400)
    out = _chat(
        "Write a 2-sentence research/work brief for coders in a multiplayer Grok Build jam. "
        "Be concrete about what peers are doing. No URLs. No hashtags.",
        body,
        max_tokens=160,
    )
    return out or _clip(f"Jam active · {len(planes)} planes", 400)
