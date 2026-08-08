"""Voice brief media production.

Tries xAI TTS if available; otherwise fixture audio placeholder + script.
The spoken script is expected on the post as voice_script (also kept in body).
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import httpx

from app.synth.generator import _api_key, _base_url, fixture_mode_enabled

TTS_PATH = "/audio/speech"
PLACEHOLDER_AUDIO_URL = "https://example.com/fixtures/feeder-voice-placeholder.mp3"
DEFAULT_DURATION_S = 30.0


def fixture_voice_media(
    *,
    script: str | None = None,
    duration_s: float = DEFAULT_DURATION_S,
) -> dict[str, Any]:
    """Placeholder audio media dict for feed_item.schema."""
    return {
        "kind": "audio",
        "url": PLACEHOLDER_AUDIO_URL,
        "poster_url": None,
        "duration_s": duration_s,
        "mime": "audio/mpeg",
        "_fixture": True,
        "_script": (script or "")[:2000] or None,
        "_request_id": f"fixture-aud-{uuid.uuid4().hex[:12]}",
    }


def estimate_duration_s(script: str | None, *, wpm: int = 150) -> float:
    """Rough spoken duration from word count."""
    words = len((script or "").split())
    if words <= 0:
        return DEFAULT_DURATION_S
    seconds = (words / max(1, wpm)) * 60.0
    return float(max(15.0, min(45.0, round(seconds, 1))))


def _try_xai_tts(
    script: str,
    *,
    timeout_s: float = 45.0,
    client: httpx.Client | None = None,
) -> dict[str, Any] | None:
    """Best-effort xAI (OpenAI-compatible) speech endpoint.

    Returns media dict on success, None if unsupported / error.
    Real binary audio hosting is out of scope for the hackathon service;
    if the API returns a URL we use it; if bytes, we still fall back to
    placeholder URL but mark _tts_bytes_len for callers that can store blobs.
    """
    key = _api_key()
    if not key or not script.strip():
        return None

    model = os.environ.get("XAI_TTS_MODEL") or "grok-tts"
    voice = os.environ.get("XAI_TTS_VOICE") or "alloy"
    url = f"{_base_url()}{TTS_PATH}"
    payload = {
        "model": model,
        "input": script[:4000],
        "voice": voice,
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }

    own = client is None
    http = client or httpx.Client(timeout=timeout_s)
    try:
        resp = http.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            return None
        ctype = (resp.headers.get("content-type") or "").lower()
        # JSON with URL
        if "application/json" in ctype:
            data = resp.json()
            audio_url = (
                data.get("url")
                or data.get("audio_url")
                or (data.get("data") or [{}])[0].get("url")
                if isinstance(data.get("data"), list)
                else None
            )
            if not audio_url and isinstance(data, dict):
                audio_url = data.get("url")
            if audio_url:
                return {
                    "kind": "audio",
                    "url": audio_url,
                    "poster_url": None,
                    "duration_s": estimate_duration_s(script),
                    "mime": data.get("mime") or "audio/mpeg",
                    "_fixture": False,
                    "_script": script[:2000],
                    "_request_id": data.get("id"),
                }
            return None
        # Raw audio bytes — no object store in this workstream
        if "audio" in ctype or resp.content[:4] in (b"ID3", b"RIFF", b"\x1aE\xdf\xa3"):
            return {
                "kind": "audio",
                "url": PLACEHOLDER_AUDIO_URL,  # bytes not persisted here
                "poster_url": None,
                "duration_s": estimate_duration_s(script),
                "mime": ctype.split(";")[0] if ctype else "audio/mpeg",
                "_fixture": True,
                "_tts_bytes_len": len(resp.content),
                "_script": script[:2000],
                "_note": "tts_bytes_not_hosted",
            }
        return None
    except Exception:
        return None
    finally:
        if own:
            http.close()


def produce_voice_brief(
    *,
    script: str | None,
    title: str | None = None,
    body_md: str | None = None,
    prefer_real_tts: bool = True,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Produce voice_brief media dict + resolved script.

    Returns:
      {
        "media": { kind, url, poster_url, duration_s, mime },
        "script": str,
        "body_md_with_script": str,  # body with script appended if needed
      }
    """
    text = (script or "").strip()
    if not text:
        # Derive a short script from title/body
        base = (body_md or title or "Quick Feeder voice brief.").strip()
        # Strip markdown headers lightly
        lines = [
            ln.lstrip("#").strip()
            for ln in base.splitlines()
            if ln.strip() and not ln.strip().startswith("http")
        ]
        text = " ".join(lines)[:600]
        if not text:
            text = "Quick Feeder voice brief on your current task."

    duration = estimate_duration_s(text)
    media: dict[str, Any] | None = None

    if prefer_real_tts and not fixture_mode_enabled() and _api_key():
        media = _try_xai_tts(text, client=client)

    if media is None:
        media = fixture_voice_media(script=text, duration_s=duration)

    # Ensure script lands in body for TUI/readability when audio is placeholder
    body = body_md or ""
    if text and text not in body:
        suffix = f"\n\n---\n**Voice script**\n\n{text}\n"
        body_with = (body.rstrip() + suffix) if body else f"**Voice script**\n\n{text}\n"
    else:
        body_with = body

    return {
        "media": media,
        "script": text,
        "body_md_with_script": body_with,
    }


def media_public_fields(media: dict[str, Any] | None) -> dict[str, Any] | None:
    if not media:
        return None
    return {
        "kind": media.get("kind") or "audio",
        "url": media.get("url"),
        "poster_url": media.get("poster_url"),
        "duration_s": media.get("duration_s"),
        "mime": media.get("mime"),
    }
