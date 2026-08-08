"""Image and video generation, plus video extension (last-frame
continuation) for chaining shots — the core of the world-state engine's
location rendering. Verified against docs.x.ai; plain REST over `requests`
rather than the openai SDK, since the video endpoints aren't part of it.
"""
import time

import requests

from . import config

_HEADERS = {"Authorization": f"Bearer {config.API_KEY}", "Content-Type": "application/json"}


def _post(path: str, body: dict) -> dict:
    resp = requests.post(f"{config.BASE_URL}{path}", json=body, headers=_HEADERS, timeout=120)
    resp.raise_for_status()
    return resp.json()


def generate_image(prompt: str) -> dict:
    """Returns {"data": [{"url": "..."}]}"""
    return _post("/images/generations", {"model": "grok-imagine-image-quality", "prompt": prompt})


def generate_video(prompt: str, image_url: str | None = None, duration: int = 12) -> str:
    """Starts a video generation job (image-to-video if image_url given).
    Returns a request_id — poll with poll_video() / wait_for_video()."""
    body = {"model": "grok-imagine-video-1.5", "prompt": prompt, "duration": duration}
    if image_url:
        body["image"] = {"url": image_url}
    return _post("/videos/generations", body)["request_id"]


def extend_video(prompt: str, source_video_url: str, duration: int = 6) -> str:
    """Continues an existing video from its last frame — the chaining
    primitive that keeps locations visually continuous. `duration` is the
    length of the NEW portion only (2-10s), not the total output."""
    body = {
        "model": "grok-imagine-video",
        "prompt": prompt,
        "duration": duration,
        "video": {"url": source_video_url},
    }
    return _post("/videos/extensions", body)["request_id"]


def poll_video(request_id: str) -> dict:
    """Returns {"status": "done"|"failed"|"expired", "video": {"url": "..."}}"""
    resp = requests.get(f"{config.BASE_URL}/videos/{request_id}", headers=_HEADERS, timeout=30)
    resp.raise_for_status()
    return resp.json()


def wait_for_video(request_id: str, timeout: float = 120) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = poll_video(request_id)
        if result.get("status") in ("done", "failed", "expired"):
            return result
        time.sleep(2)
    raise TimeoutError(f"timed out waiting for video {request_id}")
