"""Background: curate terms → fetch X + generate AI posts → catalog."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import OrderedDict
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


# --------------------------------------------------------------------------
# Per-user session context
#
# Last context seen by a *real* user query, keyed by user id — background gen
# reuses it. Never fall back to hardcoded oauth/rust defaults for gen (that
# poisons the catalog).
#
# The map is bounded twice over: entries older than the TTL are dropped, and
# the map is an LRU capped at _CONTEXT_MAX_USERS. This is a long-lived process,
# so an unbounded dict keyed by user id would be a slow memory leak.
# --------------------------------------------------------------------------

# A few hours — a context is only useful while the session is warm.
CONTEXT_TTL_S: float = float(os.environ.get("FEEDER_CONTEXT_TTL_S", "10800"))  # 3h
CONTEXT_MAX_USERS: int = int(os.environ.get("FEEDER_CONTEXT_MAX_USERS", "256"))

# TODO(lane-E): remove shim — key used when a caller has no user_id yet.
_ANON_USER_KEY = "__anon__"

_CONTEXT_LOCK = threading.Lock()
# user_id -> {"context": dict, "ts": monotonic seconds}; ordered oldest -> newest.
_CONTEXTS: OrderedDict[str, dict[str, Any]] = OrderedDict()
_shim_warned = False


def _clean_context(context: dict[str, Any] | None) -> dict[str, Any] | None:
    """Normalize recent_prompts; return None for empty / bootstrap junk."""
    if not context:
        return None
    prompts = context.get("recent_prompts") or []
    if isinstance(prompts, str):
        prompts = [prompts]
    cleaned = [str(p).strip() for p in prompts if str(p).strip()]
    if not cleaned and not (context.get("error_snippet") or "").strip():
        return None
    out = dict(context)
    out["recent_prompts"] = cleaned
    return out


def _prune_locked(now: float) -> None:
    """Drop expired entries, then LRU-evict down to the cap. Caller holds lock."""
    for uid in [u for u, e in _CONTEXTS.items() if now - e["ts"] > CONTEXT_TTL_S]:
        _CONTEXTS.pop(uid, None)
    while len(_CONTEXTS) > CONTEXT_MAX_USERS:
        _CONTEXTS.popitem(last=False)  # oldest touched


def remember_context(context: dict[str, Any] | None, *, user_id: str | None = None) -> None:
    """Store this user's current work context.

    ``user_id=None`` is a temporary compatibility shim: the context is stored
    under an anonymous sentinel key so pre-per-user callers keep working.
    """
    global _shim_warned
    cleaned = _clean_context(context)
    if cleaned is None:
        return
    key = str(user_id) if user_id else _ANON_USER_KEY
    if key == _ANON_USER_KEY:
        # TODO(lane-E): remove shim — routes.py must pass user_id.
        if not _shim_warned:
            _shim_warned = True
            log.warning(
                "remember_context() called without user_id — deprecated, "
                "storing under anonymous key; contexts cannot be isolated per user"
            )
        else:
            log.debug("remember_context() without user_id (anonymous key)")
    now = time.monotonic()
    with _CONTEXT_LOCK:
        _CONTEXTS.pop(key, None)  # re-insert so ordering is most-recent-last
        _CONTEXTS[key] = {"context": cleaned, "ts": now}
        _prune_locked(now)


def _lookup(user_id: str | None) -> tuple[str | None, dict[str, Any]] | None:
    """Resolve (owner_user_id, context) for a user; None user_id -> most recent."""
    now = time.monotonic()
    with _CONTEXT_LOCK:
        _prune_locked(now)
        if user_id:
            entry = _CONTEXTS.get(str(user_id))
            return (str(user_id), dict(entry["context"])) if entry else None
        # TODO(lane-E): remove shim — no user_id: prefer the anonymous bucket,
        # else the most recently touched user.
        entry = _CONTEXTS.get(_ANON_USER_KEY)
        if entry:
            return (None, dict(entry["context"]))
        for key in reversed(_CONTEXTS):
            return (None if key == _ANON_USER_KEY else key, dict(_CONTEXTS[key]["context"]))
    return None


def last_context(user_id: str | None = None) -> dict[str, Any] | None:
    """Return this user's last session context, or None (skip blind gen)."""
    found = _lookup(user_id)
    return found[1] if found else None


def has_session_context(user_id: str | None = None) -> bool:
    """True if we have a live context for this user (or for anyone, if None)."""
    if user_id:
        return _lookup(user_id) is not None
    now = time.monotonic()
    with _CONTEXT_LOCK:
        _prune_locked(now)
        return bool(_CONTEXTS)


def recent_contexts(limit: int = 3) -> list[tuple[str | None, dict[str, Any]]]:
    """Most-recently-active user contexts, newest first.

    Returns ``(user_id, context)`` pairs; ``user_id`` is None for contexts
    stored through the no-user_id shim. Callers cap fan-out with ``limit``.
    """
    if limit <= 0:
        return []
    now = time.monotonic()
    out: list[tuple[str | None, dict[str, Any]]] = []
    with _CONTEXT_LOCK:
        _prune_locked(now)
        for key in reversed(_CONTEXTS):
            out.append(
                (None if key == _ANON_USER_KEY else key, dict(_CONTEXTS[key]["context"]))
            )
            if len(out) >= limit:
                break
    return out


def forget_context(user_id: str | None = None) -> None:
    """Drop one user's context (None clears everything). Mostly for tests."""
    with _CONTEXT_LOCK:
        if user_id is None:
            _CONTEXTS.clear()
        else:
            _CONTEXTS.pop(str(user_id), None)


def generate_feed_slice(
    context: dict[str, Any] | None = None,
    usage: list[dict[str, Any]] | None = None,
    *,
    user_id: str | None = None,
    workspace_key: str | None = None,
    synth: bool = True,
) -> dict[str, Any]:
    """Materialize a *small* slate into the catalog. Safe to call from worker.

    ``user_id`` is whose work this slice is generated from: it selects the
    session context and is stamped onto synth posts as provenance origin.

    Caps: few X posts + at most one synth so the feed stays fresh and
    query-shaped rather than a giant dump.
    """
    origin_user_id = str(user_id) if user_id else None
    if context:
        remember_context(context, user_id=user_id)
        ctx: dict[str, Any] | None = context
    else:
        found = _lookup(user_id)
        origin_user_id, ctx = (found[0], found[1]) if found else (origin_user_id, None)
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
            triggered_by=origin_user_id,
        )
        if post:
            store.upsert_item(post)
            synth_n = 1

    log.info(
        "feed_slice user=%s terms=%s x=%d synth=%d",
        origin_user_id or "-",
        terms[:3],
        x_n,
        synth_n,
    )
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
