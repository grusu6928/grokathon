"""Synthetic content generation (W3).

Public entrypoint:
  synthesize_for_topic(context, topic_key, existing_similar) -> FeedItem dict | None
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from typing import Any, Sequence

from app.synth import dedupe, generator, imagine, judge, planner, voice
from app.synth.dedupe import (
    ITEM_SIM_THRESHOLD,
    QUERY_SIM_THRESHOLD,
    content_hash,
    content_hash_parts,
    is_near_dupe,
    should_skip_generation,
    slugify_topic,
    topic_key_from_context,
)
from app.synth.generator import fixture_mode_enabled
from app.synth.generator import generate_post as generate_legacy_post
from app.synth.judge import QUALITY_DROP_THRESHOLD, judge_post, should_keep
from app.synth.planner import (
    CADENCE_CAPS,
    COVERAGE_ENQUEUE_THRESHOLD,
    compute_coverage,
    plan_synth,
    pillars_to_fill,
)

__all__ = [
    "synthesize_for_topic",
    "plan_synth",
    "compute_coverage",
    "content_hash",
    "slugify_topic",
    "is_near_dupe",
    "judge_post",
    "fixture_mode_enabled",
    "ITEM_SIM_THRESHOLD",
    "QUERY_SIM_THRESHOLD",
    "QUALITY_DROP_THRESHOLD",
    "CADENCE_CAPS",
    "COVERAGE_ENQUEUE_THRESHOLD",
    "dedupe",
    "generator",
    "judge",
    "imagine",
    "voice",
    "planner",
]


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _enable_imagine() -> bool:
    return os.environ.get("FEEDER_ENABLE_IMAGINE", "1").strip() not in {"0", "false", "no"}


def _enable_voice() -> bool:
    return os.environ.get("FEEDER_ENABLE_VOICE", "1").strip() not in {"0", "false", "no"}


def _enable_synth() -> bool:
    return os.environ.get("FEEDER_ENABLE_SYNTH", "1").strip() not in {"0", "false", "no"}


def _pillar_to_source_type(pillar: str) -> str:
    if pillar in {
        "digest",
        "explainer_video",
        "voice_brief",
        "activity",
        "user_post",
        "x_post",
    }:
        return pillar
    return "digest"


def _reason_chips(source_type: str, topic_key: str) -> list[str]:
    chips = ["AI-generated"]
    label = topic_key.replace("-", " ") if topic_key else ""
    if label:
        chips.append(f"Matched: {label}")
    if source_type == "explainer_video":
        chips.append("Imagine video")
    elif source_type == "voice_brief":
        chips.append("Voice brief")
    elif source_type == "digest":
        chips.append("Digest")
    return chips


def build_feed_item(
    post: dict[str, Any],
    *,
    quality_score: float,
    source_type: str | None = None,
    media: dict[str, Any] | None = None,
    workspace_key: str | None = None,
    user_id: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Assemble a FeedItem-shaped dict (feed_item.schema.json)."""
    st = source_type or _pillar_to_source_type(str(post.get("pillar") or "digest"))
    tk = slugify_topic(str(post.get("topic_key") or "general"))
    title = str(post.get("title") or f"Synth: {tk}")[:200]
    body = str(post.get("body_md") or "")
    urls = list(post.get("x_cite_urls") or [])
    model_name = model or post.get("_model") or (
        "fixture" if post.get("_fixture") else os.environ.get("XAI_MODEL", "grok-3-mini")
    )

    media_out = None
    if media:
        media_out = {
            "kind": media.get("kind") or "none",
            "url": media.get("url"),
            "poster_url": media.get("poster_url"),
            "duration_s": media.get("duration_s"),
            "mime": media.get("mime"),
        }
    else:
        media_out = {"kind": "none"}

    item = {
        "id": str(uuid.uuid4()),
        "source_type": st,
        "title": title,
        "body_md": body,
        "media": media_out,
        "provenance": {
            "ai_generated": True,
            "urls": urls,
            "model": model_name,
            "x_post_id": None,
            "session_origin": None,
            "author_handle": None,
        },
        "ai_generated": True,
        "topic_key": tk,
        "workspace_key": workspace_key,
        "user_id": user_id,  # null = shared catalog for digests/videos
        "author_id": "feeder-synth",
        "quality_score": quality_score,
        "score": None,
        "reason_chips": _reason_chips(st, tk),
        "created_at": _utcnow_iso(),
        # Non-schema helper for catalog writers (ignored by strict clients)
        "content_hash": content_hash_parts(title, body),
    }
    return item


def synthesize_for_topic(
    context: dict[str, Any] | None,
    topic_key: str,
    existing_similar: Sequence[dict[str, Any]] | None = None,
    *,
    pillar: str | None = None,
    workspace_key: str | None = None,
    user_id: str | None = None,
    recent_items: Sequence[dict[str, Any]] | None = None,
    skip_near_dupe: bool = False,
    prefer_voice: bool = False,
    run_imagine: bool | None = None,
    run_voice: bool | None = None,
) -> dict[str, Any] | None:
    """Generate one synthetic FeedItem for topic_key, or None if skipped/dropped.

    Pipeline:
      1. Near-dupe check against existing_similar (item cos >= 0.92)
      2. Optional cadence/pillar plan if pillar not forced
      3. generate_post (Grok JSON or fixture)
      4. judge (drop if quality_score < 0.6)
      5. optional Imagine video / voice brief media
      6. return FeedItem dict with ai_generated=true
    """
    if not _enable_synth():
        return None

    ctx = dict(context or {})
    tk = slugify_topic(topic_key or topic_key_from_context(ctx))

    # --- 1. Dedupe ---
    if not skip_near_dupe:
        skip, _match = should_skip_generation(list(existing_similar or []))
        if skip:
            return None

    # --- 2. Pillar selection ---
    chosen = pillar
    if not chosen:
        plan = plan_synth(
            list(existing_similar or []),
            recent_items=recent_items,
            workspace_key=workspace_key,
            topic_key=tk,
            user_id=user_id,
            prefer_voice=prefer_voice,
            force=True,  # explicit synthesize_for_topic call
        )
        pillars = plan.get("pillars") or ["digest"]
        chosen = pillars[0] if pillars else "digest"

    chosen = _pillar_to_source_type(str(chosen))

    # Cadence gate even when pillar forced
    allowed = planner.respect_cadence_caps(
        [chosen],
        recent_items=recent_items,
        workspace_key=workspace_key,
        topic_key=tk,
        user_id=user_id,
    )
    if not allowed:
        return None

    # --- 3. Generate ---
    # Use generator.generate_post (legacy pillars). Do NOT bind name generate_post —
    # app.synth.generate_post is the timeline synth *module* and would shadow it.
    post = generate_legacy_post(topic_key=tk, context=ctx, pillar=chosen)
    post["topic_key"] = slugify_topic(str(post.get("topic_key") or tk))
    post["pillar"] = chosen

    # --- 4. Judge ---
    verdict = judge_post(post, context=ctx)
    if not verdict["keep"]:
        return None
    q = float(verdict["quality_score"])

    # --- 5. Media ---
    media: dict[str, Any] | None = None
    do_imagine = _enable_imagine() if run_imagine is None else run_imagine
    do_voice = _enable_voice() if run_voice is None else run_voice

    if chosen == "explainer_video" and do_imagine:
        prompt = post.get("image_prompt") or (
            f"Technical explainer animation: {post.get('title')}"
        )
        raw = imagine.generate_video(str(prompt), duration_s=20.0, poll=True)
        media = imagine.media_public_fields(raw)
    elif chosen == "voice_brief" and do_voice:
        vb = voice.produce_voice_brief(
            script=post.get("voice_script"),
            title=post.get("title"),
            body_md=post.get("body_md"),
        )
        post["body_md"] = vb["body_md_with_script"]
        media = voice.media_public_fields(vb["media"])
    else:
        media = {"kind": "none"}

    # Shared catalog for digests/videos; voice may be user-scoped
    item_user = user_id if chosen == "voice_brief" else None

    return build_feed_item(
        post,
        quality_score=q,
        source_type=chosen,
        media=media,
        workspace_key=workspace_key,
        user_id=item_user,
    )
