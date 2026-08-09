"""Fetch real X posts via Twitter/X API v2 recent search."""

from __future__ import annotations

import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx

from app.sources.catalog import content_hash

log = logging.getLogger("feeder.x_api")

X_API = "https://api.x.com/2"
TWEET_FIELDS = "created_at,public_metrics,author_id,entities"
USER_FIELDS = "username,name,verified,profile_image_url"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _bearer() -> str | None:
    return (os.environ.get("X_BEARER_TOKEN") or "").strip() or None


def _x_query(term: str) -> str:
    """Build a valid recent-search query (no bare operators).

    Multi-word terms become AND keywords (not one ultra-rare phrase),
    except 2-word pairs which we try as a quoted phrase for precision.
    """
    t = re.sub(r'[:\"\'()\[\]{}]', " ", term)
    t = re.sub(r"\s+", " ", t).strip()
    words = [w for w in t.split() if w and not w.isdigit()]
    if not words:
        return "programming -is:retweet lang:en"
    if len(words) == 1:
        core = words[0]
    elif len(words) == 2:
        core = f'"{words[0]} {words[1]}"'
    else:
        # AND of first 4 keywords — broader recall
        core = " ".join(words[:4])
    return f"({core}) -is:retweet lang:en"


def fetch_x_posts(
    search_terms: list[str],
    *,
    max_per_term: int = 5,
    timeout_s: float = 15.0,
) -> list[dict[str, Any]]:
    """Search recent posts for each term; return Post-shaped dicts."""
    token = _bearer()
    if not token:
        log.warning("X_BEARER_TOKEN missing — skip X API")
        return []

    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    headers = {"Authorization": f"Bearer {token}"}

    with httpx.Client(timeout=timeout_s, headers=headers) as client:
        for term in search_terms[:6]:
            q = _x_query(term)
            try:
                r = client.get(
                    f"{X_API}/tweets/search/recent",
                    params={
                        "query": q[:512],
                        "max_results": 10,
                        "tweet.fields": TWEET_FIELDS,
                        "expansions": "author_id",
                        "user.fields": USER_FIELDS,
                    },
                )
                if r.status_code == 429:
                    log.warning("X API rate limited")
                    break
                if r.status_code >= 400:
                    log.warning("X API %s query=%r body=%s", r.status_code, q, r.text[:240])
                    continue
                data = r.json()
            except Exception as e:
                log.warning("X API request failed: %s", e)
                continue

            users = {
                u["id"]: u
                for u in (data.get("includes") or {}).get("users") or []
                if isinstance(u, dict) and u.get("id")
            }
            n_term = 0
            for tw in data.get("data") or []:
                pid = str(tw.get("id") or "")
                if not pid or pid in seen_ids:
                    continue
                seen_ids.add(pid)
                author = users.get(str(tw.get("author_id") or ""), {})
                handle = (author.get("username") or "user").lstrip("@")
                name = author.get("name") or handle
                text = (tw.get("text") or "").strip()
                if not text:
                    continue
                metrics_raw = tw.get("public_metrics") or {}
                url = f"https://x.com/{handle}/status/{pid}"
                post = make_x_post(
                    post_id=pid,
                    text=text,
                    handle=handle,
                    display_name=name,
                    created_at=tw.get("created_at") or _now(),
                    metrics={
                        "replies": int(metrics_raw.get("reply_count") or 0),
                        "reposts": int(metrics_raw.get("retweet_count") or 0),
                        "likes": int(metrics_raw.get("like_count") or 0),
                        "views": metrics_raw.get("impression_count"),
                    },
                    url=url,
                    verified=bool(author.get("verified")),
                    avatar_url=author.get("profile_image_url"),
                    search_terms=[term],
                )
                out.append(post)
                n_term += 1
                if n_term >= max_per_term:
                    break
            log.info("X term %r -> %d posts", term, n_term)
    log.info("X API total %d posts for %d terms", len(out), len(search_terms))
    return out


def make_x_post(
    *,
    post_id: str,
    text: str,
    handle: str,
    display_name: str,
    created_at: str,
    metrics: dict[str, Any],
    url: str,
    verified: bool = False,
    avatar_url: str | None = None,
    search_terms: list[str] | None = None,
    topic_key: str | None = None,
) -> dict[str, Any]:
    handle = handle.lstrip("@")
    h = content_hash(text, handle + post_id)
    return {
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"x:{post_id}")),
        "kind": "x_post",
        "source_type": "x_post",
        "author": {
            "handle": handle,
            "display_name": display_name,
            "avatar_url": avatar_url,
            "verified": verified,
        },
        "text": text,
        "title": text.split("\n", 1)[0][:120],
        "body_md": text,
        "created_at": created_at,
        "media": [],
        "metrics": {
            "replies": int(metrics.get("replies") or 0),
            "reposts": int(metrics.get("reposts") or 0),
            "likes": int(metrics.get("likes") or 0),
            "views": metrics.get("views"),
        },
        "x": {"post_id": post_id, "url": url},
        "ai": {"generated": False, "model": None},
        "ai_generated": False,
        "feed": {
            "topic_key": topic_key,
            "search_terms": search_terms or [],
            "reason_chips": ["From X"] + ([f"Matched: {search_terms[0][:40]}"] if search_terms else []),
            "score": None,
            "workspace_key": None,
        },
        "reason_chips": ["From X"],
        "topic_key": topic_key,
        "content_hash": h,
        "user_id": None,
        "author_id": f"x:{handle}",
        "quality_score": 0.85,
        "provenance": {
            "ai_generated": False,
            "urls": [url],
            "x_post_id": post_id,
            "author_handle": f"@{handle}",
        },
    }
