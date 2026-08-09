"""Generate a single X-shaped synthetic post from search terms (+ optional X seeds).

Levels up over plain text:
  - richer LLM prompt (hot take + concrete tip + optional code)
  - Imagine IMAGE (default) and optional VIDEO media
  - stronger personas and reason chips
"""

from __future__ import annotations

import json
import logging
import os
import random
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
    ("shipyard_dev", "Shipyard", "senior systems engineer who ships boring reliable code"),
    ("null_pointer", "Null Pointer", "debugger who lives in stack traces and flamegraphs"),
    ("compile_time", "Compile Time", "type-system nerd who finds bugs before runtime"),
    ("edge_cases", "Edge Cases", "QA-minded builder obsessed with failure modes"),
    ("pr_reviewer", "PR Reviewer", "ruthlessly kind code reviewer"),
    ("latency_wolf", "Latency Wolf", "performance hunter who measures before optimizing"),
    ("schema_witch", "Schema Witch", "data modeler who hates N+1 and loves constraints"),
    ("terminal_fox", "Terminal Fox", "CLI/TUI craftsperson who cares about keybindings"),
    ("cache_miss", "Cache Miss", "distributed systems realist"),
    ("green_build", "Green Build", "CI gardener who kills flaky tests on sight"),
]


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _fixture_mode() -> bool:
    v = os.environ.get("FEEDER_FIXTURE_MODE", "0").lower()
    return v in {"1", "true", "yes", "on"} or not (os.environ.get("XAI_API_KEY") or "").strip()


def _imagine_enabled() -> bool:
    return os.environ.get("FEEDER_ENABLE_IMAGINE", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def generate_post(
    search_terms: list[str],
    *,
    seed_x_posts: list[dict[str, Any]] | None = None,
    existing_similar: list[dict[str, Any]] | None = None,
    workspace_key: str | None = None,
    triggered_by: str | None = None,
    with_media: bool = True,
) -> dict[str, Any] | None:
    """Return one synthetic_post or None if skipped/failed quality.

    with_media=False skips Imagine (fast path for sync query injection).
    """
    terms = [t for t in search_terms if t and t.strip()]
    if not terms:
        return None

    skip, _ = should_skip_generation(existing_similar or [])
    if skip:
        log.info("generate_post skip near-dupe")
        return None

    topic = slugify_topic(terms[0])
    if _fixture_mode():
        post = _fixture_post(terms, topic, workspace_key, triggered_by=triggered_by)
    else:
        post = _llm_post(
            terms,
            seed_x_posts or [],
            topic,
            workspace_key,
            triggered_by=triggered_by,
        )
        if not post:
            post = _fixture_post(
                terms, topic, workspace_key, triggered_by=triggered_by
            )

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

    # Attach Imagine media (image default; video when FEEDER_SYNTH_VIDEO=1)
    if with_media and _imagine_enabled() and not _fixture_mode():
        try:
            from app.synth import imagine

            img_prompt = post.pop("_image_prompt", None) or _default_image_prompt(
                terms, post.get("text") or ""
            )
            prefer_video = bool(post.pop("_prefer_video", False))
            # ~25% of posts also try a short video when env allows, else image only
            if not prefer_video and random.random() < 0.25:
                if os.environ.get("FEEDER_SYNTH_VIDEO", "auto").strip().lower() in {
                    "1",
                    "true",
                    "yes",
                    "on",
                    "auto",
                }:
                    prefer_video = os.environ.get("FEEDER_SYNTH_VIDEO", "auto").strip().lower() != "auto" or random.random() < 0.15

            media_list = imagine.generate_media_for_post(
                image_prompt=img_prompt,
                video_prompt=img_prompt,
                prefer_video=prefer_video,
                post_text=post.get("text"),
            )
            if media_list:
                post["media"] = media_list
                chips = list(post.get("reason_chips") or [])
                kinds = {m.get("kind") for m in media_list}
                if "image" in kinds and "Imagine" not in chips:
                    chips.append("Imagine")
                if "video" in kinds:
                    chips.append("Imagine video")
                post["reason_chips"] = chips
                feed = post.setdefault("feed", {})
                feed_chips = list(feed.get("reason_chips") or chips)
                for c in chips:
                    if c not in feed_chips:
                        feed_chips.append(c)
                feed["reason_chips"] = feed_chips
                log.info("generate_post media kinds=%s", [m.get("kind") for m in media_list])
        except Exception as e:
            log.warning("generate_post imagine failed: %s", e)

    post["ai"] = {"generated": True, "model": XAI_MODEL if not _fixture_mode() else "fixture"}
    post["ai_generated"] = True
    post["kind"] = "synthetic_post"
    post["source_type"] = "synthetic_post"
    post["user_id"] = None
    prov = dict(post.get("provenance") or {})
    prov["ai_generated"] = True
    if triggered_by and str(triggered_by).strip():
        prov["triggered_by"] = str(triggered_by).strip()
    post["provenance"] = prov
    chips = list(post.get("reason_chips") or [])
    if "AI" not in chips:
        chips.insert(0, "AI")
    post["reason_chips"] = chips
    feed = dict(post.get("feed") or {}) if isinstance(post.get("feed"), dict) else {}
    feed_chips = list(feed.get("reason_chips") or chips)
    if "AI" not in feed_chips:
        feed_chips.insert(0, "AI")
    feed["reason_chips"] = feed_chips
    post["feed"] = feed
    return post



def _default_image_prompt(terms: list[str], text: str) -> str:
    term = ", ".join(terms[:3]) if terms else "software engineering"
    snippet = " ".join(text.split())[:200]
    return (
        f"Editorial tech illustration for a developer social feed about {term}. "
        f"Mood from: {snippet}. "
        "Dark neon terminal aesthetic, abstract diagrams, subtle code glyphs, "
        "no logos, no real people, no readable fake UI text, cinematic 16:9."
    )


def _fixture_post(
    terms: list[str],
    topic: str,
    workspace_key: str | None,
    *,
    triggered_by: str | None = None,
) -> dict[str, Any]:
    handle, name, vibe = _PERSONAS[hash(topic) % len(_PERSONAS)]
    term = terms[0]
    text = (
        f"Hot take on «{term}»:\n\n"
        f"Most teams debug symptoms. Write down the failing signal first, "
        f"bisect the last green commit, then change one variable.\n\n"
        f"Concrete tip: add a single structured log at the boundary you distrust "
        f"— request id, latency, and the decision branch. Re-run once.\n\n"
        f"— {name} ({vibe.split()[0]})"
    )
    post = _pack(
        handle=handle,
        display_name=name,
        text=text,
        topic=topic,
        terms=terms,
        workspace_key=workspace_key,
        likes=12,
        reposts=2,
        replies=1,
        image_prompt=_default_image_prompt(terms, text),
        triggered_by=triggered_by,
    )
    return post


def _llm_post(
    terms: list[str],
    seeds: list[dict[str, Any]],
    topic: str,
    workspace_key: str | None,
    *,
    triggered_by: str | None = None,
) -> dict[str, Any] | None:
    key = (os.environ.get("XAI_API_KEY") or "").strip()
    if not key:
        return None

    persona = _PERSONAS[hash(topic + str(terms[:2])) % len(_PERSONAS)]
    handle0, name0, vibe0 = persona

    seed_bits = []
    for s in seeds[:4]:
        t = (s.get("text") or s.get("body_md") or "")[:220]
        h = (s.get("author") or {}).get("handle") or "?"
        if t:
            seed_bits.append(f"@{h}: {t}")
    seeds_txt = "\n".join(seed_bits) if seed_bits else "(none — invent from terms only)"

    prompt = f"""You write ONE standout developer social post (X/Twitter style) for Feeder.

Persona to inhabit (FICTIONAL — never a real person):
  handle: {handle0}
  name: {name0}
  vibe: {vibe0}

Ground the post in these live search terms from the user's session:
  {terms!r}

Optional real posts for flavor only (do NOT copy wording; do NOT impersonate):
{seeds_txt}

Craft something a sharp engineer would actually stop scrolling for:
- Open with a specific claim or tension (not "In today's world…")
- 1 concrete technique, checklist step, or failure mode
- Optional tiny code/config snippet (≤6 lines) if it earns its place
- End with a sharp closer or question — no hashtag spam, no emoji walls
- 80–320 words; short paragraphs; markdown ok for code fences

Also invent a vivid IMAGE PROMPT for Grok Imagine (visual, cinematic, no logos/faces).

Return ONLY JSON:
{{
  "handle": "{handle0}",
  "display_name": "{name0}",
  "text": "post body…",
  "image_prompt": "visual brief for Imagine…",
  "prefer_video": false
}}
Rules: technical, helpful, no celebrity names, no fake breaking-news claims, no secret keys.
"""
    try:
        with httpx.Client(timeout=60.0) as client:
            r = client.post(
                f"{XAI_BASE}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "model": XAI_MODEL,
                    "temperature": 0.85,
                    "messages": [
                        {
                            "role": "system",
                            "content": (
                                "You are Feeder's synthetic voice — a sharp senior engineer "
                                "writing scroll-stopping posts. Return JSON only, no fences."
                            ),
                        },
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
    handle = re.sub(r"[^a-z0-9_]", "", str(data.get("handle") or handle0).lower())[:20] or handle0
    name = str(data.get("display_name") or name0)[:40]
    text = str(data.get("text") or "").strip()
    if len(text) < 40:
        return None
    image_prompt = str(data.get("image_prompt") or "").strip() or _default_image_prompt(terms, text)
    prefer_video = bool(data.get("prefer_video"))
    post = _pack(
        handle=handle,
        display_name=name,
        text=text,
        topic=topic,
        terms=terms,
        workspace_key=workspace_key,
        likes=random.randint(4, 48),
        reposts=random.randint(0, 12),
        replies=random.randint(1, 15),
        image_prompt=image_prompt,
        triggered_by=triggered_by,
    )
    post["_prefer_video"] = prefer_video
    return post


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
    image_prompt: str | None = None,
    triggered_by: str | None = None,
) -> dict[str, Any]:
    h = content_hash(text, handle)
    # Title = first non-empty line, full (TUI wraps it) — keep generous length
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), text[:160])
    title = first[:200]
    match_label = terms[0][:48] if terms else topic
    chips = ["AI post", f"Matched: {match_label}"]
    if len(terms) > 1:
        chips.append(f"pack:{terms[1][:28]}")
    prov: dict[str, Any] = {"ai_generated": True, "model": XAI_MODEL, "urls": []}
    if triggered_by:
        prov["triggered_by"] = triggered_by
        prov["triggered_by_user_id"] = triggered_by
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
        "title": title,
        "body_md": text,
        "created_at": _now(),
        "media": [],
        "metrics": {"replies": replies, "reposts": reposts, "likes": likes, "views": None},
        "x": {"post_id": None, "url": None},
        "ai": {"generated": True, "model": XAI_MODEL},
        "ai_generated": True,
        "feed": {
            "topic_key": topic,
            "search_terms": list(terms),
            "reason_chips": list(chips),
            "score": None,
            "workspace_key": workspace_key,
        },
        "reason_chips": list(chips),
        "topic_key": topic,
        "workspace_key": workspace_key,
        "content_hash": h,
        "user_id": None,
        "author_id": f"synth:{handle}",
        "quality_score": 0.75,
        "provenance": prov,
        "_image_prompt": image_prompt,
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
