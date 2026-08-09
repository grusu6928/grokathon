"""Generate a single X-shaped synthetic post from search terms (+ optional X seeds)."""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx

from app.sources.catalog import content_hash
from app.synth.dedupe import should_skip_generation, slugify_topic
from app.synth.judge import QUALITY_DROP_THRESHOLD, judge_post, should_keep

log = logging.getLogger("feeder.generate_post")

XAI_BASE = os.environ.get("XAI_BASE_URL", "https://api.x.ai/v1").rstrip("/")
XAI_MODEL = os.environ.get("XAI_MODEL", "grok-4-fast")

_PERSONAS = [
    ("shipyard_dev", "Shipyard"),
    ("null_pointer", "Null Pointer"),
    ("compile_time", "Compile Time"),
    ("edge_cases", "Edge Cases"),
    ("pr_reviewer", "PR Reviewer"),
    ("latency_wolf", "Latency Wolf"),
]


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _fixture_mode() -> bool:
    v = os.environ.get("FEEDER_FIXTURE_MODE", "0").lower()
    return v in {"1", "true", "yes", "on"} or not (os.environ.get("XAI_API_KEY") or "").strip()


def generate_post(
    search_terms: list[str],
    *,
    seed_x_posts: list[dict[str, Any]] | None = None,
    existing_similar: list[dict[str, Any]] | None = None,
    workspace_key: str | None = None,
) -> dict[str, Any] | None:
    """Return one synthetic_post or None if skipped/failed quality."""
    terms = [t for t in search_terms if t and t.strip()]
    if not terms:
        return None

    skip, _ = should_skip_generation(existing_similar or [])
    if skip:
        log.info("generate_post skip near-dupe")
        return None

    topic = slugify_topic(terms[0])
    if _fixture_mode():
        post = _fixture_post(terms, topic, workspace_key)
    else:
        post = _llm_post(terms, seed_x_posts or [], topic, workspace_key)
        if not post:
            post = _fixture_post(terms, topic, workspace_key)

    # Judge
    try:
        q = judge_post(
            {"title": post.get("title") or "", "body_md": post.get("text") or ""},
            topic_key=topic,
        )
        score = float(q.get("quality_score") if isinstance(q, dict) else q or 0.7)
    except Exception:
        score = 0.72
    post["quality_score"] = score
    if not should_keep(score, threshold=QUALITY_DROP_THRESHOLD):
        log.info("generate_post dropped quality=%.2f", score)
        return None

    post["ai"] = {"generated": True, "model": XAI_MODEL if not _fixture_mode() else "fixture"}
    post["ai_generated"] = True
    post["kind"] = "synthetic_post"
    post["source_type"] = "synthetic_post"
    return post


def _fixture_post(terms: list[str], topic: str, workspace_key: str | None) -> dict[str, Any]:
    handle, name = _PERSONAS[hash(topic) % len(_PERSONAS)]
    term = terms[0]
    text = (
        f"Working through «{term}» today.\n\n"
        f"If you're hitting the same class of bug: write down the failing signal, "
        f"bisect the last green commit, and only then reach for a rewrite.\n\n"
        f"Search: {', '.join(terms[:3])}"
    )
    return _pack(
        handle=handle,
        display_name=name,
        text=text,
        topic=topic,
        terms=terms,
        workspace_key=workspace_key,
        likes=12,
        reposts=2,
        replies=1,
    )


def _llm_post(
    terms: list[str],
    seeds: list[dict[str, Any]],
    topic: str,
    workspace_key: str | None,
) -> dict[str, Any] | None:
    key = (os.environ.get("XAI_API_KEY") or "").strip()
    if not key:
        return None
    seed_bits = []
    for s in seeds[:3]:
        t = (s.get("text") or s.get("body_md") or "")[:180]
        h = (s.get("author") or {}).get("handle") or "?"
        if t:
            seed_bits.append(f"@{h}: {t}")
    seeds_txt = "\n".join(seed_bits) if seed_bits else "(none)"
    prompt = f"""Write ONE short social post (like an X/Twitter post) for developers.
Ground it in these search terms: {terms!r}
Optional real posts for flavor (do NOT copy; do NOT impersonate real people):
{seeds_txt}

Return ONLY JSON:
{{
  "handle": "snake_case_persona_not_a_real_person",
  "display_name": "Short Name",
  "text": "post body, 1-4 short paragraphs, concrete, no hashtag spam"
}}
Rules: technical, helpful, no celebrity names, no fake breaking news claims.
"""
    try:
        with httpx.Client(timeout=45.0) as client:
            r = client.post(
                f"{XAI_BASE}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "model": XAI_MODEL,
                    "temperature": 0.7,
                    "messages": [
                        {"role": "system", "content": "You write concise developer social posts as JSON only."},
                        {"role": "user", "content": prompt},
                    ],
                },
            )
            r.raise_for_status()
            content = r.json()["choices"][0]["message"]["content"]
    except Exception as e:
        log.warning("generate_post LLM failed: %s", e)
        return None

    data = _parse_json(content)
    if not data:
        return None
    handle = re.sub(r"[^a-z0-9_]", "", str(data.get("handle") or "dev_notes").lower())[:20] or "dev_notes"
    name = str(data.get("display_name") or handle)[:40]
    text = str(data.get("text") or "").strip()
    if len(text) < 20:
        return None
    return _pack(
        handle=handle,
        display_name=name,
        text=text,
        topic=topic,
        terms=terms,
        workspace_key=workspace_key,
        likes=8,
        reposts=1,
        replies=2,
    )


def _pack(
    *,
    handle: str,
    display_name: str,
    text: str,
    topic: str,
    terms: list[str],
    workspace_key: str | None,
    likes: int,
    reposts: int,
    replies: int,
) -> dict[str, Any]:
    h = content_hash(text, handle)
    return {
        "id": str(uuid.uuid4()),
        "kind": "synthetic_post",
        "source_type": "synthetic_post",
        "author": {
            "handle": handle,
            "display_name": display_name,
            "avatar_url": None,
            "verified": False,
        },
        "text": text,
        "title": text.split("\n", 1)[0][:120],
        "body_md": text,
        "created_at": _now(),
        "media": [],
        "metrics": {"replies": replies, "reposts": reposts, "likes": likes, "views": None},
        "x": {"post_id": None, "url": None},
        "ai": {"generated": True, "model": XAI_MODEL},
        "ai_generated": True,
        "feed": {
            "topic_key": topic,
            "search_terms": terms,
            "reason_chips": ["AI", f"Matched: {terms[0][:40]}" if terms else "AI"],
            "score": None,
            "workspace_key": workspace_key,
        },
        "reason_chips": ["AI"],
        "topic_key": topic,
        "workspace_key": workspace_key,
        "content_hash": h,
        "user_id": None,
        "author_id": f"synth:{handle}",
        "quality_score": 0.75,
        "provenance": {"ai_generated": True, "model": XAI_MODEL, "urls": []},
    }


def _parse_json(content: str) -> dict[str, Any] | None:
    content = content.strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", content)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                return None
    return None
