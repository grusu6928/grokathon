"""Grok Imagine image + video generation client (xAI).

Image:  POST {XAI_BASE_URL}/images/generations  (sync URL)
Video:  POST {XAI_BASE_URL}/videos/generations  + poll until complete
Fixture mode returns placeholder media dicts (no network).
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from typing import Any

import httpx

from app.synth.generator import _api_key, _base_url, fixture_mode_enabled

log = logging.getLogger("feeder.imagine")

IMAGES_PATH = "/images/generations"
VIDEOS_PATH = "/videos/generations"
DEFAULT_POLL_INTERVAL_S = 2.0
DEFAULT_POLL_TIMEOUT_S = 120.0
PLACEHOLDER_VIDEO_URL = "https://example.com/fixtures/feeder-imagine-placeholder.mp4"
PLACEHOLDER_POSTER_URL = "https://example.com/fixtures/feeder-imagine-poster.jpg"
PLACEHOLDER_IMAGE_URL = "https://example.com/fixtures/feeder-imagine-image.jpg"


def fixture_media(
    *,
    prompt: str | None = None,
    duration_s: float = 20.0,
    kind: str = "video",
) -> dict[str, Any]:
    """Placeholder media dict matching feed_item.schema media shape."""
    if kind == "image":
        return {
            "kind": "image",
            "url": PLACEHOLDER_IMAGE_URL,
            "poster_url": None,
            "duration_s": None,
            "mime": "image/jpeg",
            "_fixture": True,
            "_prompt": (prompt or "")[:500] or None,
            "_request_id": f"fixture-img-{uuid.uuid4().hex[:12]}",
        }
    return {
        "kind": "video",
        "url": PLACEHOLDER_VIDEO_URL,
        "poster_url": PLACEHOLDER_POSTER_URL,
        "duration_s": duration_s,
        "mime": "video/mp4",
        "_fixture": True,
        "_prompt": (prompt or "")[:500] or None,
        "_request_id": f"fixture-vid-{uuid.uuid4().hex[:12]}",
    }


def _headers() -> dict[str, str]:
    key = _api_key()
    return {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }


def _normalize_media(payload: dict[str, Any], *, prompt: str | None = None) -> dict[str, Any]:
    """Map various API response shapes into schema media object."""
    # Direct media
    if payload.get("kind") in {"video", "image"} and payload.get("url"):
        return {
            "kind": payload.get("kind") or "video",
            "url": payload.get("url"),
            "poster_url": payload.get("poster_url") or payload.get("thumbnail_url"),
            "duration_s": payload.get("duration_s") or payload.get("duration"),
            "mime": payload.get("mime") or "video/mp4",
            "_fixture": False,
            "_prompt": prompt,
            "_request_id": payload.get("id") or payload.get("request_id"),
        }

    # OpenAI-ish: data[0].url
    data = payload.get("data") or payload.get("videos") or []
    if isinstance(data, list) and data:
        first = data[0] if isinstance(data[0], dict) else {"url": data[0]}
        url = first.get("url") or first.get("video_url")
        if url:
            return {
                "kind": "video",
                "url": url,
                "poster_url": first.get("poster_url") or first.get("thumbnail_url"),
                "duration_s": first.get("duration_s") or first.get("duration") or payload.get("duration"),
                "mime": first.get("mime") or "video/mp4",
                "_fixture": False,
                "_prompt": prompt,
                "_request_id": payload.get("id") or first.get("id"),
            }

    # Nested video object
    video = payload.get("video") or payload.get("result") or {}
    if isinstance(video, dict) and (video.get("url") or video.get("video_url")):
        return {
            "kind": "video",
            "url": video.get("url") or video.get("video_url"),
            "poster_url": video.get("poster_url") or video.get("thumbnail_url"),
            "duration_s": video.get("duration_s") or video.get("duration"),
            "mime": video.get("mime") or "video/mp4",
            "_fixture": False,
            "_prompt": prompt,
            "_request_id": payload.get("id"),
        }

    # Still processing
    status = str(payload.get("status") or payload.get("state") or "").lower()
    if status in {"queued", "pending", "processing", "in_progress", "running"}:
        return {
            "kind": "video",
            "url": None,
            "poster_url": None,
            "duration_s": None,
            "mime": "video/mp4",
            "_fixture": False,
            "_status": status,
            "_request_id": payload.get("id") or payload.get("request_id"),
            "_prompt": prompt,
        }

    # Fallback: treat whole payload as incomplete
    return {
        "kind": "video",
        "url": payload.get("url"),
        "poster_url": payload.get("poster_url"),
        "duration_s": payload.get("duration_s"),
        "mime": payload.get("mime") or "video/mp4",
        "_fixture": False,
        "_request_id": payload.get("id"),
        "_prompt": prompt,
        "_raw_status": payload.get("status"),
    }


def start_generation(
    prompt: str,
    *,
    duration_s: float = 20.0,
    model: str | None = None,
    timeout_s: float = 60.0,
    client: httpx.Client | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """POST video generation job. Returns media or job stub with _request_id."""
    if fixture_mode_enabled():
        return fixture_media(prompt=prompt, duration_s=duration_s)

    key = _api_key()
    if not key:
        return fixture_media(prompt=prompt, duration_s=duration_s)

    model_name = model or os.environ.get("XAI_IMAGINE_MODEL") or "grok-imagine-video"
    url = f"{_base_url()}{VIDEOS_PATH}"
    body: dict[str, Any] = {
        "model": model_name,
        "prompt": prompt,
        "duration": duration_s,
    }
    if extra:
        body.update(extra)

    own = client is None
    http = client or httpx.Client(timeout=timeout_s)
    try:
        resp = http.post(url, headers=_headers(), json=body)
        resp.raise_for_status()
        return _normalize_media(resp.json(), prompt=prompt)
    except Exception as exc:
        media = fixture_media(prompt=prompt, duration_s=duration_s)
        media["_fallback_error"] = str(exc)[:300]
        return media
    finally:
        if own:
            http.close()


def poll_generation(
    request_id: str,
    *,
    interval_s: float = DEFAULT_POLL_INTERVAL_S,
    timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Poll GET /videos/generations/{id} until url ready or timeout → fixture."""
    if fixture_mode_enabled() or not request_id or str(request_id).startswith("fixture-"):
        return fixture_media()

    if not _api_key():
        return fixture_media()

    url = f"{_base_url()}{VIDEOS_PATH}/{request_id}"
    own = client is None
    http = client or httpx.Client(timeout=30.0)
    deadline = time.monotonic() + timeout_s
    last: dict[str, Any] = {}
    try:
        while time.monotonic() < deadline:
            try:
                resp = http.get(url, headers=_headers())
                if resp.status_code == 404:
                    # Some APIs return result only on create
                    break
                resp.raise_for_status()
                last = _normalize_media(resp.json())
                if last.get("url"):
                    last["_request_id"] = request_id
                    return last
                status = str(last.get("_status") or last.get("_raw_status") or "").lower()
                if status in {"failed", "error", "cancelled"}:
                    break
            except Exception:
                pass
            time.sleep(interval_s)
        # Timed out / failed — placeholder so pipeline continues
        media = fixture_media()
        media["_poll_timeout"] = True
        media["_request_id"] = request_id
        if last:
            media["_last_status"] = last.get("_status") or last.get("_raw_status")
        return media
    finally:
        if own:
            http.close()


def generate_video(
    prompt: str,
    *,
    duration_s: float = 20.0,
    poll: bool = True,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    poll_timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Create (and optionally poll) an Imagine video; always returns media dict."""
    if fixture_mode_enabled():
        return fixture_media(prompt=prompt, duration_s=duration_s, kind="video")

    started = start_generation(
        prompt, duration_s=duration_s, client=client
    )
    if started.get("url") or not poll:
        return started

    rid = started.get("_request_id")
    if not rid:
        return started if started.get("url") else fixture_media(prompt=prompt, duration_s=duration_s)

    return poll_generation(
        str(rid),
        interval_s=poll_interval_s,
        timeout_s=poll_timeout_s,
        client=client,
    )


def generate_image(
    prompt: str,
    *,
    model: str | None = None,
    aspect_ratio: str = "16:9",
    timeout_s: float = 90.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """POST /images/generations — Grok Imagine image. Returns media dict."""
    if fixture_mode_enabled():
        return fixture_media(prompt=prompt, kind="image")

    key = _api_key()
    if not key:
        return fixture_media(prompt=prompt, kind="image")

    model_name = model or os.environ.get("XAI_IMAGINE_IMAGE_MODEL") or "grok-imagine-image"
    url = f"{_base_url()}{IMAGES_PATH}"
    body: dict[str, Any] = {
        "model": model_name,
        "prompt": prompt,
        "n": 1,
        "aspect_ratio": aspect_ratio,
        "response_format": "url",
    }

    own = client is None
    http = client or httpx.Client(timeout=timeout_s)
    try:
        resp = http.post(url, headers=_headers(), json=body)
        resp.raise_for_status()
        payload = resp.json()
        # OpenAI-style: data[0].url
        data = payload.get("data") or []
        if isinstance(data, list) and data:
            first = data[0] if isinstance(data[0], dict) else {"url": data[0]}
            img_url = first.get("url") or first.get("image_url")
            if img_url:
                return {
                    "kind": "image",
                    "url": img_url,
                    "poster_url": None,
                    "duration_s": None,
                    "mime": "image/jpeg",
                    "_fixture": False,
                    "_prompt": prompt,
                    "_request_id": payload.get("id") or first.get("id"),
                    "_model": model_name,
                }
        # Alternate shapes
        if payload.get("url"):
            return {
                "kind": "image",
                "url": payload["url"],
                "poster_url": None,
                "duration_s": None,
                "mime": "image/jpeg",
                "_fixture": False,
                "_prompt": prompt,
                "_model": model_name,
            }
        log.warning("imagine image: unexpected response keys=%s", list(payload.keys())[:12])
        media = fixture_media(prompt=prompt, kind="image")
        media["_fallback_error"] = "no_url_in_response"
        return media
    except Exception as exc:
        log.warning("imagine image failed: %s", exc)
        media = fixture_media(prompt=prompt, kind="image")
        media["_fallback_error"] = str(exc)[:300]
        return media
    finally:
        if own:
            http.close()


def generate_media_for_post(
    *,
    image_prompt: str | None,
    video_prompt: str | None = None,
    prefer_video: bool = False,
    post_text: str | None = None,
) -> list[dict[str, Any]]:
    """Produce 0–2 public media objects for a synth post (image and/or video).

    Default path: Imagine IMAGE. Optionally also/instead video when prefer_video
    or FEEDER_SYNTH_VIDEO=1. Skips fixture/example.com URLs so the TUI never
    shows dead placeholders in live mode.
    """
    enable = os.environ.get("FEEDER_ENABLE_IMAGINE", "1").strip().lower()
    if enable in {"0", "false", "no", "off"}:
        return []

    prompt = (image_prompt or video_prompt or "").strip()
    if not prompt and post_text:
        # Derive a visual brief from the post body
        snippet = " ".join((post_text or "").split())[:280]
        prompt = (
            f"Cinematic developer-tooling still: abstract technical illustration "
            f"inspired by: {snippet}. Dark UI aesthetic, no readable fake logos, "
            f"no celebrity faces, high contrast, 16:9."
        )
    if not prompt:
        return []

    out: list[dict[str, Any]] = []
    force_video = prefer_video or os.environ.get("FEEDER_SYNTH_VIDEO", "0").strip() in {
        "1",
        "true",
        "yes",
        "on",
    }

    # Always try image first (fast, great for TUI preview)
    if not force_video or os.environ.get("FEEDER_SYNTH_IMAGE", "1").strip() not in {
        "0",
        "false",
        "no",
    }:
        raw_img = generate_image(prompt if not force_video else (image_prompt or prompt))
        pub = media_public_fields(raw_img)
        if pub and pub.get("url") and "example.com" not in str(pub.get("url")):
            out.append(pub)

    # Optional short video (slower) — only when explicitly preferred or env on
    if force_video:
        vprompt = (video_prompt or image_prompt or prompt).strip()
        raw_vid = generate_video(vprompt, duration_s=6.0, poll=True, poll_timeout_s=90.0)
        pub_v = media_public_fields(raw_vid)
        if pub_v and pub_v.get("url") and "example.com" not in str(pub_v.get("url")):
            # Prefer video first so preview_image_url can use poster if present
            out.insert(0, pub_v)

    return out


def media_public_fields(media: dict[str, Any] | None) -> dict[str, Any] | None:
    """Strip internal _* keys for FeedItem.media."""
    if not media:
        return None
    kind = media.get("kind") or "video"
    url = media.get("url")
    # Never ship example.com placeholders into the live catalog
    if url and "example.com" in str(url) and not media.get("_fixture"):
        return None
    if media.get("_fixture") and os.environ.get("FEEDER_FIXTURE_MODE", "0") not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        # Live mode: drop fixtures so TUI doesn't show broken cards
        return None
    return {
        "kind": kind,
        "url": url,
        "poster_url": media.get("poster_url"),
        "duration_s": media.get("duration_s"),
        "mime": media.get("mime") or ("image/jpeg" if kind == "image" else "video/mp4"),
    }
