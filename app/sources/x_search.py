"""X (Twitter) search source via xAI Grok + x_search tool.

Builds a query from feed context, fetches posts when XAI_API_KEY is set,
and falls back to fixtures / fakes when FEEDER_FIXTURE_MODE=1 or no key.

Public API:
  build_search_query(context) -> str
  search_x(context, *, limit=10, timeout_s=8.0) -> list[dict]  # FeedItem-shaped
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

XAI_BASE_URL = os.environ.get("XAI_BASE_URL", "https://api.x.ai/v1").rstrip("/")
XAI_MODEL = os.environ.get("XAI_MODEL", "grok-4-fast")
DEFAULT_LIMIT = 8
MAX_LIMIT = 20

_FIXTURE_CANDIDATES = [
    Path(__file__).resolve().parents[2] / ".." / "grokathon-shared" / "fixtures" / "feed_items.json",
    Path("/Users/abishankasaha/Documents/grokathon-shared/fixtures/feed_items.json"),
    Path(__file__).resolve().parents[3] / "grokathon-shared" / "fixtures" / "feed_items.json",
]

_STATUS_URL_RE = re.compile(
    r"https?://(?:x|twitter)\.com/([^/\s\"']+)/status/(\d+)",
    re.IGNORECASE,
)
_HANDLE_RE = re.compile(r"^@?([A-Za-z0-9_]{1,15})$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _env_truthy(name: str, default: str = "0") -> bool:
    return os.environ.get(name, default).strip().lower() in {"1", "true", "yes", "on"}


def fixture_mode() -> bool:
    """True when callers should skip live X API."""
    if _env_truthy("FEEDER_FIXTURE_MODE", "0"):
        return True
    if not _env_truthy("FEEDER_ENABLE_X_SEARCH", "1"):
        return True
    if not (os.environ.get("XAI_API_KEY") or "").strip():
        return True
    return False


def build_search_query(context: dict[str, Any] | None) -> str:
    """Compose a concise X search string from feed query context.

    Prefers error_snippet + recent prompts + diff_summary keywords.
    """
    ctx = context or {}
    parts: list[str] = []

    error = (ctx.get("error_snippet") or "").strip()
    if error:
        # Keep first line / ~120 chars — errors are high-signal
        first = error.splitlines()[0].strip()
        parts.append(first[:120])

    prompts = ctx.get("recent_prompts") or []
    if isinstance(prompts, str):
        prompts = [prompts]
    for p in prompts[:3]:
        p = (p or "").strip()
        if p:
            parts.append(p[:100])

    diff = (ctx.get("diff_summary") or "").strip()
    if diff:
        parts.append(diff[:100])

    open_files = ctx.get("open_files") or []
    if isinstance(open_files, list) and open_files:
        # file basenames as weak signal
        bases = []
        for f in open_files[:4]:
            name = Path(str(f)).name
            if name and name not in bases:
                bases.append(name)
        if bases:
            parts.append(" ".join(bases))

    # Dedupe while preserving order
    seen: set[str] = set()
    uniq: list[str] = []
    for p in parts:
        key = p.lower()
        if key not in seen:
            seen.add(key)
            uniq.append(p)

    if not uniq:
        return "software engineering tips oauth jwt"

    # Collapse whitespace; cap total length for tool query
    q = " | ".join(uniq)
    q = re.sub(r"\s+", " ", q).strip()
    return q[:400]


def _topic_key_from_query(query: str) -> str:
    raw = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")
    while "--" in raw:
        raw = raw.replace("--", "-")
    return (raw[:64] or "general").rstrip("-") or "general"


def _truncate(s: str, n: int) -> str:
    s = (s or "").strip()
    if len(s) <= n:
        return s
    return s[: n - 1].rstrip() + "…"


def _post_to_feed_item(
    *,
    text: str,
    x_post_id: str | None,
    author_handle: str | None,
    url: str | None,
    topic_key: str | None = None,
    workspace_key: str | None = None,
    created_at: str | None = None,
    quality_score: float = 0.72,
) -> dict[str, Any]:
    handle = author_handle or "unknown"
    if handle and not handle.startswith("@"):
        handle = f"@{handle}"
    handle_clean = handle.lstrip("@") or "unknown"

    urls: list[str] = []
    if url:
        urls.append(url)
    elif x_post_id and handle_clean != "unknown":
        urls.append(f"https://x.com/{handle_clean}/status/{x_post_id}")
    elif x_post_id:
        urls.append(f"https://x.com/i/status/{x_post_id}")

    title_src = text.splitlines()[0] if text else "X post"
    title = _truncate(title_src, 120) or "X post"
    body = text.strip() or title

    item_id = str(uuid.uuid4())
    # Stable-ish id when we have an x_post_id (helps dedupe across runs in memory)
    if x_post_id:
        # Deterministic UUID5 from post id namespace
        item_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"x:post:{x_post_id}"))

    return {
        "id": item_id,
        "source_type": "x_post",
        "title": title,
        "body_md": body,
        "media": {"kind": "none"},
        "provenance": {
            "ai_generated": False,
            "urls": urls,
            "x_post_id": x_post_id,
            "author_handle": handle if handle != "@unknown" else None,
            "model": None,
        },
        "ai_generated": False,
        "topic_key": topic_key,
        "workspace_key": workspace_key,
        "user_id": None,  # shared catalog
        "author_id": f"x:{handle_clean}" if handle_clean != "unknown" else None,
        "quality_score": quality_score,
        "score": None,
        "reason_chips": ["From X"],
        "created_at": created_at or _now_iso(),
    }


def _load_fixture_x_posts(limit: int = 3) -> list[dict[str, Any]]:
    for path in _FIXTURE_CANDIDATES:
        try:
            resolved = path.resolve()
            if not resolved.is_file():
                continue
            data = json.loads(resolved.read_text(encoding="utf-8"))
            items = [it for it in data if isinstance(it, dict) and it.get("source_type") == "x_post"]
            if items:
                # Return copies so callers can mutate safely
                out = []
                for it in items[:limit]:
                    copy = json.loads(json.dumps(it))
                    chips = list(copy.get("reason_chips") or [])
                    if "From X" not in chips:
                        chips.insert(0, "From X")
                    copy["reason_chips"] = chips
                    out.append(copy)
                return out
        except (OSError, json.JSONDecodeError, TypeError):
            continue
    return []


def _fake_x_posts(query: str, limit: int = 3) -> list[dict[str, Any]]:
    """Reasonable oauth/context-related fakes when fixtures unavailable."""
    topic = _topic_key_from_query(query)
    samples = [
        {
            "text": (
                f"Seeing refresh tokens invalidated early when clock skew > 20s. "
                f"Add leeway on exp check. Context: {query[:80]}"
            ),
            "x_post_id": "fake_x_oauth_1",
            "author_handle": "@authdev",
            "url": "https://x.com/authdev/status/1000000000000000001",
        },
        {
            "text": (
                "JWT tip: rotate refresh tokens on use + reuse detection. "
                "TokenExpired 30s early is almost always clock skew or missing nbf/exp leeway."
            ),
            "x_post_id": "fake_x_oauth_2",
            "author_handle": "@secpatterns",
            "url": "https://x.com/secpatterns/status/1000000000000000002",
        },
        {
            "text": (
                "Mobile OAuth: store refresh in keychain, not UserDefaults. "
                "Also NTP-sync before validating exp if devices drift."
            ),
            "x_post_id": "fake_x_oauth_3",
            "author_handle": "@mobileauth",
            "url": "https://x.com/mobileauth/status/1000000000000000003",
        },
    ]
    out: list[dict[str, Any]] = []
    for s in samples[: max(1, min(limit, len(samples)))]:
        out.append(
            _post_to_feed_item(
                text=s["text"],
                x_post_id=s["x_post_id"],
                author_handle=s["author_handle"],
                url=s["url"],
                topic_key=topic,
                quality_score=0.7,
            )
        )
    return out


def _extract_json_array(text: str) -> list[Any] | None:
    """Best-effort extract of a JSON array from model output."""
    if not text:
        return None
    text = text.strip()
    # Fenced block
    fence = re.search(r"```(?:json)?\s*(\[[\s\S]*?\])\s*```", text, re.IGNORECASE)
    if fence:
        try:
            val = json.loads(fence.group(1))
            return val if isinstance(val, list) else None
        except json.JSONDecodeError:
            pass
    # Raw array
    start = text.find("[")
    end = text.rfind("]")
    if start >= 0 and end > start:
        try:
            val = json.loads(text[start : end + 1])
            return val if isinstance(val, list) else None
        except json.JSONDecodeError:
            return None
    return None


def _parse_handle(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if s.startswith("@"):
        s = s[1:]
    # From URL path
    m = re.search(r"(?:x|twitter)\.com/([^/\s\"'?]+)", s, re.I)
    if m and m.group(1).lower() not in {"i", "intent", "search", "hashtag"}:
        return m.group(1)
    if _HANDLE_RE.match(s):
        return s
    return None


def _map_raw_posts(raw_posts: list[Any], *, query: str, workspace_key: str | None) -> list[dict[str, Any]]:
    topic = _topic_key_from_query(query)
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for raw in raw_posts:
        if not isinstance(raw, dict):
            continue
        text = (
            raw.get("text")
            or raw.get("body")
            or raw.get("body_md")
            or raw.get("content")
            or raw.get("summary")
            or ""
        )
        text = str(text).strip()
        if not text:
            continue

        x_post_id = raw.get("x_post_id") or raw.get("id") or raw.get("post_id")
        if x_post_id is not None:
            x_post_id = str(x_post_id).strip() or None

        url = raw.get("url") or raw.get("permalink")
        if isinstance(url, list) and url:
            url = url[0]
        url = str(url).strip() if url else None

        handle = _parse_handle(raw.get("author_handle") or raw.get("author") or raw.get("username") or raw.get("handle"))

        if url:
            m = _STATUS_URL_RE.search(url)
            if m:
                handle = handle or m.group(1)
                x_post_id = x_post_id or m.group(2)

        # Also scan text for status URLs
        if not x_post_id or not handle:
            m = _STATUS_URL_RE.search(text)
            if m:
                handle = handle or m.group(1)
                x_post_id = x_post_id or m.group(2)
                url = url or m.group(0)

        # Dedup by x_post_id when present
        dedupe_key = x_post_id or f"{handle}:{text[:80]}"
        if dedupe_key in seen_ids:
            continue
        seen_ids.add(dedupe_key)

        items.append(
            _post_to_feed_item(
                text=text,
                x_post_id=x_post_id,
                author_handle=handle,
                url=url,
                topic_key=raw.get("topic_key") or topic,
                workspace_key=workspace_key,
                created_at=raw.get("created_at"),
                quality_score=float(raw.get("quality_score") or 0.72),
            )
        )
    return items


def _walk_collect_text(obj: Any, out: list[str]) -> None:
    if obj is None:
        return
    if isinstance(obj, str):
        if obj.strip():
            out.append(obj)
        return
    if isinstance(obj, dict):
        # Prefer content-ish fields
        for k in ("output_text", "text", "content", "value", "result"):
            if k in obj:
                _walk_collect_text(obj[k], out)
        for k, v in obj.items():
            if k in {"output_text", "text", "content", "value", "result"}:
                continue
            if k in {"output", "message", "parts", "items", "data", "citations", "annotations", "outputs"}:
                _walk_collect_text(v, out)
        return
    if isinstance(obj, list):
        for x in obj:
            _walk_collect_text(x, out)


def _extract_citations_as_posts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Pull X status URLs from citations/annotations if present."""
    posts: list[dict[str, Any]] = []
    blob = json.dumps(payload)
    for m in _STATUS_URL_RE.finditer(blob):
        handle, pid = m.group(1), m.group(2)
        posts.append(
            {
                "text": f"X post by @{handle}",
                "x_post_id": pid,
                "author_handle": handle,
                "url": m.group(0),
            }
        )
    # Dedupe by id
    seen: set[str] = set()
    uniq: list[dict[str, Any]] = []
    for p in posts:
        if p["x_post_id"] in seen:
            continue
        seen.add(p["x_post_id"])
        uniq.append(p)
    return uniq


def _parse_xai_response(payload: dict[str, Any], *, query: str, workspace_key: str | None) -> list[dict[str, Any]]:
    texts: list[str] = []
    _walk_collect_text(payload, texts)
    joined = "\n\n".join(texts)

    raw_posts: list[Any] = []
    arr = _extract_json_array(joined)
    if arr:
        raw_posts.extend(arr)

    # If model returned an object with posts key
    if not raw_posts:
        for t in texts:
            try:
                obj = json.loads(t)
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(obj, dict):
                for key in ("posts", "results", "items", "x_posts"):
                    if isinstance(obj.get(key), list):
                        raw_posts.extend(obj[key])
                        break
            elif isinstance(obj, list):
                raw_posts.extend(obj)

    items = _map_raw_posts(raw_posts, query=query, workspace_key=workspace_key)
    if items:
        return items

    # Last resort: citations only (thin text)
    cite_posts = _extract_citations_as_posts(payload)
    return _map_raw_posts(cite_posts, query=query, workspace_key=workspace_key)


async def _fetch_x_via_xai(
    query: str,
    *,
    limit: int,
    timeout_s: float,
    workspace_key: str | None,
) -> list[dict[str, Any]]:
    api_key = (os.environ.get("XAI_API_KEY") or "").strip()
    if not api_key:
        return []

    prompt = (
        "Search X (Twitter) for recent developer posts relevant to this coding context.\n"
        f"Search focus: {query}\n\n"
        f"Return up to {limit} real posts as a JSON array only (no markdown). "
        "Each element must be an object with keys:\n"
        '  "text": string (post body),\n'
        '  "author_handle": string (without or with @),\n'
        '  "x_post_id": string (numeric status id if known),\n'
        '  "url": string (https://x.com/.../status/...)\n'
        "Prefer concrete debugging tips over generic hype. "
        "If fewer posts exist, return fewer."
    )

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    # Prefer Responses API with server-side x_search tool
    body_responses = {
        "model": XAI_MODEL,
        "input": [{"role": "user", "content": prompt}],
        "tools": [{"type": "x_search"}],
        "temperature": 0.2,
    }

    timeout = httpx.Timeout(timeout_s)
    async with httpx.AsyncClient(base_url=XAI_BASE_URL, headers=headers, timeout=timeout) as client:
        # Try /responses first
        try:
            r = await client.post("/responses", json=body_responses)
            if r.status_code < 400:
                payload = r.json()
                items = _parse_xai_response(payload, query=query, workspace_key=workspace_key)
                if items:
                    return items[:limit]
        except (httpx.HTTPError, json.JSONDecodeError, ValueError):
            pass

        # Fallback: chat completions + ask model (may not have live X without tools)
        body_chat = {
            "model": XAI_MODEL,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You retrieve relevant X/Twitter developer posts. "
                        "Respond with JSON array only."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
        }
        # Some deployments accept tools on chat completions
        body_chat_tools = {**body_chat, "tools": [{"type": "x_search"}]}
        for body in (body_chat_tools, body_chat):
            try:
                r = await client.post("/chat/completions", json=body)
                if r.status_code >= 400:
                    continue
                payload = r.json()
                # Normalize chat shape into text walk
                items = _parse_xai_response(payload, query=query, workspace_key=workspace_key)
                if items:
                    return items[:limit]
                # Explicit choices path
                choices = payload.get("choices") or []
                texts = []
                for ch in choices:
                    msg = ch.get("message") or {}
                    c = msg.get("content")
                    if isinstance(c, str):
                        texts.append(c)
                if texts:
                    arr = _extract_json_array("\n".join(texts)) or []
                    mapped = _map_raw_posts(arr, query=query, workspace_key=workspace_key)
                    if mapped:
                        return mapped[:limit]
            except (httpx.HTTPError, json.JSONDecodeError, ValueError):
                continue

    return []


def search_x_sync(
    context: dict[str, Any] | None = None,
    *,
    limit: int = DEFAULT_LIMIT,
    timeout_s: float = 8.0,
    workspace_key: str | None = None,
) -> list[dict[str, Any]]:
    """Sync wrapper around search_x (uses anyio/asyncio if needed)."""
    import asyncio

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        # Nested: run in thread
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(
                asyncio.run,
                search_x(context, limit=limit, timeout_s=timeout_s, workspace_key=workspace_key),
            )
            return fut.result()
    return asyncio.run(
        search_x(context, limit=limit, timeout_s=timeout_s, workspace_key=workspace_key)
    )


async def search_x(
    context: dict[str, Any] | None = None,
    *,
    limit: int = DEFAULT_LIMIT,
    timeout_s: float = 8.0,
    workspace_key: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch X posts grounded in feed context as FeedItem-shaped dicts.

    Fixture/mock mode when FEEDER_FIXTURE_MODE=1, X search disabled, or no XAI_API_KEY.
    """
    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    ctx = context or {}
    ws = workspace_key if workspace_key is not None else ctx.get("workspace_key")
    query = build_search_query(ctx)

    if fixture_mode():
        fixtures = _load_fixture_x_posts(limit=limit)
        if fixtures:
            # Light relevance filter: prefer items whose text overlaps query tokens
            tokens = {t for t in re.findall(r"[a-z0-9_]{3,}", query.lower()) if t}
            if tokens:
                def score(it: dict[str, Any]) -> int:
                    blob = f"{it.get('title','')} {it.get('body_md','')} {it.get('topic_key','')}".lower()
                    return sum(1 for t in tokens if t in blob)

                fixtures = sorted(fixtures, key=score, reverse=True)
            # If query looks oauth-ish and we have them, fine; else still return 2-3
            return fixtures[: min(limit, max(2, min(3, len(fixtures))))] if limit >= 2 else fixtures[:limit]

        return _fake_x_posts(query, limit=min(limit, 3))

    try:
        live = await _fetch_x_via_xai(query, limit=limit, timeout_s=timeout_s, workspace_key=ws)
    except Exception:
        live = []

    if live:
        return live[:limit]

    # Soft fallback so the feed still has X pillar coverage
    fixtures = _load_fixture_x_posts(limit=min(limit, 3))
    if fixtures:
        return fixtures
    return _fake_x_posts(query, limit=min(limit, 3))


__all__ = [
    "build_search_query",
    "search_x",
    "search_x_sync",
    "fixture_mode",
]
