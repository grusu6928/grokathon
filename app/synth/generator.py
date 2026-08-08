"""Grok chat structured post generation via xAI API.

Env:
  XAI_API_KEY
  XAI_BASE_URL (default https://api.x.ai/v1)
  FEEDER_FIXTURE_MODE=1 → mock without network
  Missing key also enables fixture mode.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

import httpx

from app.synth.dedupe import slugify_topic

DEFAULT_BASE_URL = "https://api.x.ai/v1"
DEFAULT_MODEL = os.environ.get("XAI_MODEL", "grok-3-mini")
CHAT_PATH = "/chat/completions"

VALID_PILLARS = frozenset(
    {"digest", "explainer_video", "voice_brief", "activity", "user_post"}
)


def fixture_mode_enabled() -> bool:
    flag = os.environ.get("FEEDER_FIXTURE_MODE", "").strip().lower()
    if flag in {"1", "true", "yes", "on"}:
        return True
    if not (os.environ.get("XAI_API_KEY") or "").strip():
        return True
    return False


def _base_url() -> str:
    return (os.environ.get("XAI_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")


def _api_key() -> str | None:
    key = (os.environ.get("XAI_API_KEY") or "").strip()
    return key or None


def _context_blurb(context: dict[str, Any] | None) -> str:
    ctx = context or {}
    parts: list[str] = []
    if ctx.get("cwd"):
        parts.append(f"cwd: {ctx['cwd']}")
    prompts = ctx.get("recent_prompts") or []
    if prompts:
        parts.append("recent_prompts: " + " | ".join(str(p) for p in prompts[:5]))
    if ctx.get("diff_summary"):
        parts.append(f"diff: {ctx['diff_summary']}")
    if ctx.get("error_snippet"):
        parts.append(f"error: {ctx['error_snippet']}")
    files = ctx.get("open_files") or []
    if files:
        parts.append("open_files: " + ", ".join(str(f) for f in files[:8]))
    return "\n".join(parts) if parts else "(no context)"


def _system_prompt(pillar: str) -> str:
    return (
        "You are Feeder's synthetic content writer for a developer feed inside Grok Build.\n"
        "Write concrete, specific, non-generic content grounded in the user context.\n"
        "Return ONLY valid JSON (no markdown fences) with keys:\n"
        "  title (string, <=120 chars),\n"
        "  body_md (markdown string),\n"
        "  pillar (one of: digest, explainer_video, voice_brief),\n"
        "  topic_key (kebab-case slug),\n"
        "  code_cite (optional string),\n"
        "  x_cite_urls (optional string array),\n"
        "  image_prompt (string — visual brief for Imagine if video/image),\n"
        "  voice_script (string — spoken 20-40s brief if voice).\n"
        f"Target pillar for this call: {pillar}.\n"
        "Label uncertainty. Never invent secret keys or credentials.\n"
        "Keep body_md under ~400 words. Prefer actionable takeaways."
    )


def fixture_post(
    *,
    topic_key: str,
    pillar: str = "digest",
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministic structured post for offline / no-key mode."""
    tk = slugify_topic(topic_key or "general")
    ctx = context or {}
    err = (ctx.get("error_snippet") or "").strip()
    prompt0 = ""
    rp = ctx.get("recent_prompts") or []
    if isinstance(rp, list) and rp:
        prompt0 = str(rp[0])

    title_map = {
        "digest": f"Digest: {tk.replace('-', ' ')} patterns",
        "explainer_video": f"60s: {tk.replace('-', ' ')} explained",
        "voice_brief": f"Voice brief: {tk.replace('-', ' ')}",
    }
    title = title_map.get(pillar, f"Note: {tk}")

    takeaway = err or prompt0 or f"Focus on {tk.replace('-', ' ')} with concrete checks."
    body = (
        f"## Takeaway\n{takeaway}\n\n"
        f"### Why it matters\n"
        f"Context-grounded notes for `{tk}` — verify against your tree before shipping.\n\n"
        f"*AI-generated {pillar.replace('_', ' ')} — fixture mode.*\n"
    )
    image_prompt = (
        f"Clean technical explainer animation about {tk.replace('-', ' ')}, "
        "dark IDE aesthetic, minimal text overlays, 16:9"
    )
    voice_script = (
        f"Quick brief on {tk.replace('-', ' ')}. "
        f"{takeaway[:180]} "
        "Check expiry leeway, logs, and one failing test before you move on."
    )

    return {
        "title": title[:200],
        "body_md": body,
        "pillar": pillar if pillar in VALID_PILLARS else "digest",
        "topic_key": tk,
        "code_cite": None,
        "x_cite_urls": [],
        "image_prompt": image_prompt,
        "voice_script": voice_script,
        "_fixture": True,
        "_model": "fixture",
    }


def _extract_json(text: str) -> dict[str, Any]:
    """Parse model output into a dict; tolerate fenced blocks."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("empty model content")
    # Strip ```json ... ```
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw)
    if fence:
        raw = fence.group(1).strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        # Try first {...} span
        m = re.search(r"\{[\s\S]*\}", raw)
        if not m:
            raise
        data = json.loads(m.group(0))
    if not isinstance(data, dict):
        raise ValueError("model JSON was not an object")
    return data


def _normalize_post(data: dict[str, Any], *, topic_key: str, pillar: str) -> dict[str, Any]:
    title = str(data.get("title") or f"Note: {topic_key}")[:200]
    body = str(data.get("body_md") or data.get("body") or "").strip()
    if not body:
        body = f"(empty body for {topic_key})"
    p = str(data.get("pillar") or pillar)
    if p not in VALID_PILLARS:
        p = pillar if pillar in VALID_PILLARS else "digest"
    tk = slugify_topic(str(data.get("topic_key") or topic_key))
    urls = data.get("x_cite_urls") or data.get("urls") or []
    if not isinstance(urls, list):
        urls = [str(urls)]
    urls = [str(u) for u in urls if u]

    return {
        "title": title,
        "body_md": body,
        "pillar": p,
        "topic_key": tk,
        "code_cite": data.get("code_cite"),
        "x_cite_urls": urls,
        "image_prompt": str(data.get("image_prompt") or "") or None,
        "voice_script": str(data.get("voice_script") or "") or None,
        "_fixture": False,
        "_model": data.get("_model"),
    }


def generate_post(
    *,
    topic_key: str,
    context: dict[str, Any] | None = None,
    pillar: str = "digest",
    model: str | None = None,
    timeout_s: float = 60.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Generate a structured synth post. Fixture mode if no key / flag set."""
    pillar = pillar if pillar in VALID_PILLARS else "digest"
    tk = slugify_topic(topic_key)

    if fixture_mode_enabled():
        return fixture_post(topic_key=tk, pillar=pillar, context=context)

    key = _api_key()
    assert key  # fixture_mode would have caught missing key
    model_name = model or DEFAULT_MODEL
    url = f"{_base_url()}{CHAT_PATH}"
    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": _system_prompt(pillar)},
            {
                "role": "user",
                "content": (
                    f"topic_key: {tk}\n"
                    f"pillar: {pillar}\n"
                    f"context:\n{_context_blurb(context)}\n\n"
                    "Produce the JSON post now."
                ),
            },
        ],
        "temperature": 0.4,
        # Prefer JSON object when supported
        "response_format": {"type": "json_object"},
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }

    own_client = client is None
    http = client or httpx.Client(timeout=timeout_s)
    try:
        resp = http.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        body = resp.json()
        content = (
            body.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
        )
        data = _extract_json(content)
        data["_model"] = body.get("model") or model_name
        return _normalize_post(data, topic_key=tk, pillar=pillar)
    except Exception:
        # Graceful degrade to fixture rather than crash workers
        post = fixture_post(topic_key=tk, pillar=pillar, context=context)
        post["_fallback_error"] = True
        return post
    finally:
        if own_client:
            http.close()


async def generate_post_async(
    *,
    topic_key: str,
    context: dict[str, Any] | None = None,
    pillar: str = "digest",
    model: str | None = None,
    timeout_s: float = 60.0,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Async variant of generate_post."""
    pillar = pillar if pillar in VALID_PILLARS else "digest"
    tk = slugify_topic(topic_key)

    if fixture_mode_enabled():
        return fixture_post(topic_key=tk, pillar=pillar, context=context)

    key = _api_key()
    assert key
    model_name = model or DEFAULT_MODEL
    url = f"{_base_url()}{CHAT_PATH}"
    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": _system_prompt(pillar)},
            {
                "role": "user",
                "content": (
                    f"topic_key: {tk}\n"
                    f"pillar: {pillar}\n"
                    f"context:\n{_context_blurb(context)}\n\n"
                    "Produce the JSON post now."
                ),
            },
        ],
        "temperature": 0.4,
        "response_format": {"type": "json_object"},
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }

    own_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout_s)
    try:
        resp = await http.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        body = resp.json()
        content = (
            body.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
        )
        data = _extract_json(content)
        data["_model"] = body.get("model") or model_name
        return _normalize_post(data, topic_key=tk, pillar=pillar)
    except Exception:
        post = fixture_post(topic_key=tk, pillar=pillar, context=context)
        post["_fallback_error"] = True
        return post
    finally:
        if own_client:
            await http.aclose()
