"""Background: curate terms → fetch X + generate AI posts → catalog."""

from __future__ import annotations

import logging
from typing import Any

from app.db import get_store
from app.sources.search_terms import curate_search_terms
from app.sources.x_api import fetch_x_posts
from app.synth.generate_post import generate_post

log = logging.getLogger("feeder.feed_slice")

TIMELINE_KINDS = frozenset({"x_post", "synthetic_post", "user_post"})

# Default terms when no harness context yet
_DEFAULT_CONTEXT = {
    "recent_prompts": [
        "rust async debugging",
        "oauth refresh token",
        "developer tooling TUI",
    ],
    "error_snippet": "",
    "open_files": [],
}


# Last context seen by a *real* user query — background loop reuses it.
# Never fall back to hardcoded oauth/rust defaults for gen (that poisons catalog).
_LAST_CONTEXT: dict[str, Any] | None = None


def remember_context(context: dict[str, Any] | None) -> None:
    global _LAST_CONTEXT
    if not context:
        return
    prompts = context.get("recent_prompts") or []
    if isinstance(prompts, str):
        prompts = [prompts]
    # Ignore empty / bootstrap junk
    cleaned = [str(p).strip() for p in prompts if str(p).strip()]
    if not cleaned and not (context.get("error_snippet") or "").strip():
        return
    _LAST_CONTEXT = dict(context)
    _LAST_CONTEXT["recent_prompts"] = cleaned


def last_context() -> dict[str, Any] | None:
    """Return last user session context, or None if none yet (skip blind gen)."""
    return dict(_LAST_CONTEXT) if _LAST_CONTEXT else None


def has_session_context() -> bool:
    return _LAST_CONTEXT is not None


def generate_feed_slice(
    context: dict[str, Any] | None = None,
    usage: list[dict[str, Any]] | None = None,
    *,
    workspace_key: str | None = None,
    synth: bool = True,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Materialize a *small* slate into the catalog. Safe to call from worker.

    Caps: few X posts + at most one synth so the feed stays fresh and
    query-shaped rather than a giant dump.
    """
    if context:
        remember_context(context)
    ctx = context or last_context()
    if not ctx:
        log.info("feed_slice skip — no user session context yet")
        return {"terms": [], "x_upserted": 0, "synth_upserted": 0, "skipped": True}
    terms = curate_search_terms(ctx, usage, limit=8)
    if not terms:
        log.info("feed_slice skip — no search terms from context")
        return {"terms": [], "x_upserted": 0, "synth_upserted": 0, "skipped": True}
    # Multi-param: keep a wider pack for background materialization
    terms = terms[:6]
    store = get_store()
    existing = store.list_catalog(limit=40)

    x_posts = fetch_x_posts(terms, max_per_term=3)
    # Fallback: Grok x_search if X API empty
    if not x_posts:
        try:
            from app.sources.x_search import search_x_sync

            raw = search_x_sync(ctx, limit=8)
            x_posts = [_legacy_to_post(r) for r in raw if r]
            x_posts = [p for p in x_posts if p]
        except Exception as e:
            log.warning("x_search fallback failed: %s", e)

    # Cap X upserts per tick (~half of fetch pool)
    x_posts = x_posts[:10]
    x_n = 0
    for p in x_posts:
        p = _ensure_timeline(p)
        if not p:
            continue
        if workspace_key:
            p.setdefault("feed", {})["workspace_key"] = workspace_key
            p["workspace_key"] = workspace_key
        store.upsert_item(p)
        x_n += 1

    synth_n = 0
    if synth:
        post = generate_post(
            terms,
            seed_x_posts=x_posts[:2],
            existing_similar=existing,
            workspace_key=workspace_key,
            triggered_by=user_id,
        )
        if post:
            store.upsert_item(post)
            synth_n = 1

    log.info("feed_slice user=%s terms=%s x=%d synth=%d", user_id, terms[:3], x_n, synth_n)
    return {"terms": terms, "x_upserted": x_n, "synth_upserted": synth_n}


def is_timeline_item(item: dict[str, Any]) -> bool:
    k = item.get("kind") or item.get("source_type") or ""
    return k in TIMELINE_KINDS


def _ensure_timeline(item: dict[str, Any] | None) -> dict[str, Any] | None:
    if not item:
        return None
    k = item.get("kind") or item.get("source_type")
    if k in ("digest", "voice_brief", "compose_cta", "activity", "explainer_video"):
        return None
    if k not in TIMELINE_KINDS:
        # coerce legacy x_post-shaped
        if item.get("provenance", {}).get("x_post_id") or k == "x_post":
            item["kind"] = "x_post"
            item["source_type"] = "x_post"
        else:
            return None
    # Ensure text
    if not item.get("text"):
        item["text"] = item.get("body_md") or item.get("title") or ""
    if not item.get("body_md"):
        item["body_md"] = item["text"]
    if not item.get("author"):
        h = (item.get("provenance") or {}).get("author_handle") or "user"
        h = str(h).lstrip("@")
        item["author"] = {
            "handle": h,
            "display_name": h,
            "avatar_url": None,
            "verified": False,
        }
    item.setdefault("metrics", {"replies": 0, "reposts": 0, "likes": 0, "views": None})
    item.setdefault("media", [])
    item.setdefault("ai", {"generated": bool(item.get("ai_generated")), "model": None})
    item.setdefault(
        "feed",
        {
            "topic_key": item.get("topic_key"),
            "search_terms": [],
            "reason_chips": item.get("reason_chips") or [],
            "score": item.get("score"),
            "workspace_key": item.get("workspace_key"),
        },
    )
    return item


def _legacy_to_post(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize x_search fixture/tool rows into Post shape."""
    if not raw:
        return None
    text = (raw.get("body_md") or raw.get("text") or raw.get("title") or "").strip()
    if not text:
        return None
    prov = raw.get("provenance") or {}
    handle = (prov.get("author_handle") or raw.get("author_id") or "user").lstrip("@")
    handle = str(handle).removeprefix("x:")
    raw.setdefault("kind", raw.get("source_type") or "x_post")
    raw["source_type"] = raw.get("kind")
    raw["text"] = text
    raw["body_md"] = text
    raw.setdefault(
        "author",
        {
            "handle": handle,
            "display_name": handle,
            "avatar_url": None,
            "verified": False,
        },
    )
    raw.setdefault(
        "x",
        {
            "post_id": prov.get("x_post_id"),
            "url": (prov.get("urls") or [None])[0],
        },
    )
    raw.setdefault("ai", {"generated": bool(raw.get("ai_generated")), "model": None})
    raw.setdefault("metrics", {"replies": 0, "reposts": 0, "likes": 0, "views": None})
    raw.setdefault("media", [])
    return _ensure_timeline(raw)
