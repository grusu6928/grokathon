"""Quality judge: second Grok call or heuristic. Drop if score < 0.6."""

from __future__ import annotations

import json
import os
import re
from typing import Any

import httpx

from app.synth.generator import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    _api_key,
    _base_url,
    fixture_mode_enabled,
)

QUALITY_DROP_THRESHOLD: float = 0.6

_GENERIC_PHRASES = (
    "in today's fast-paced",
    "it is important to note",
    "as an ai",
    "delve into",
    "game changer",
    "at the end of the day",
    "in conclusion",
    "without further ado",
    "landscape of",
    "leverage synergies",
)

_SPECIFIC_SIGNALS = (
    r"\b\d+s\b",  # 60s, 30s
    r"\b\d+m\b",
    r"`[^`]+`",  # code ticks
    r"\bexp\b",
    r"\boauth\b",
    r"\btoken\b",
    r"\bjwt\b",
    r"\berror\b",
    r"\bfix\b",
    r"\bhttps?://",
    r"\b[A-Za-z0-9_./-]+\.(rs|py|ts|tsx|js|go)\b",
)


def heuristic_quality_score(
    post: dict[str, Any],
    *,
    context: dict[str, Any] | None = None,
) -> float:
    """Cheap 0..1 score on specificity, non-generic, groundedness."""
    title = str(post.get("title") or "")
    body = str(post.get("body_md") or post.get("body") or "")
    text = f"{title}\n{body}".strip()
    if not text:
        return 0.0

    score = 0.45  # baseline for non-empty

    # Length sweet spot
    n = len(body)
    if 80 <= n <= 2500:
        score += 0.12
    elif n < 40:
        score -= 0.25
    elif n > 6000:
        score -= 0.1

    lower = text.lower()
    generic_hits = sum(1 for p in _GENERIC_PHRASES if p in lower)
    score -= min(0.35, generic_hits * 0.12)

    specific_hits = sum(1 for pat in _SPECIFIC_SIGNALS if re.search(pat, text, re.I))
    score += min(0.28, specific_hits * 0.05)

    # Grounding vs context tokens
    ctx = context or {}
    ctx_bits: list[str] = []
    if ctx.get("error_snippet"):
        ctx_bits.extend(re.findall(r"[A-Za-z]{4,}", str(ctx["error_snippet"]).lower()))
    for p in ctx.get("recent_prompts") or []:
        ctx_bits.extend(re.findall(r"[A-Za-z]{4,}", str(p).lower()))
    if ctx.get("diff_summary"):
        ctx_bits.extend(re.findall(r"[A-Za-z]{4,}", str(ctx["diff_summary"]).lower()))
    # unique-ish tokens
    stop = {"that", "this", "with", "from", "your", "have", "about", "into", "when", "were"}
    ctx_tokens = {t for t in ctx_bits if t not in stop and len(t) > 3}
    if ctx_tokens:
        overlap = sum(1 for t in ctx_tokens if t in lower)
        ratio = overlap / max(1, min(12, len(ctx_tokens)))
        score += min(0.2, ratio * 0.2)

    # Citations / structure
    if post.get("x_cite_urls") or "http" in lower:
        score += 0.05
    if "##" in body or "###" in body:
        score += 0.04
    if post.get("code_cite"):
        score += 0.05

    # Topic key present
    tk = str(post.get("topic_key") or "")
    if tk and tk.replace("-", " ") in lower:
        score += 0.03

    return float(max(0.0, min(1.0, round(score, 4))))


def _parse_judge_response(content: str) -> float:
    raw = (content or "").strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw)
    if fence:
        raw = fence.group(1).strip()
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            for k in ("quality_score", "score", "quality"):
                if k in data:
                    return float(max(0.0, min(1.0, float(data[k]))))
        if isinstance(data, (int, float)):
            return float(max(0.0, min(1.0, float(data))))
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    m = re.search(r"([01](?:\.\d+)?)", raw)
    if m:
        return float(max(0.0, min(1.0, float(m.group(1)))))
    return 0.5


def llm_quality_score(
    post: dict[str, Any],
    *,
    context: dict[str, Any] | None = None,
    model: str | None = None,
    timeout_s: float = 30.0,
    client: httpx.Client | None = None,
) -> float:
    """Second Grok call for quality 0..1. Falls back to heuristic on failure."""
    if fixture_mode_enabled():
        return heuristic_quality_score(post, context=context)

    key = _api_key()
    if not key:
        return heuristic_quality_score(post, context=context)

    model_name = model or os.environ.get("XAI_JUDGE_MODEL") or DEFAULT_MODEL
    url = f"{_base_url()}/chat/completions"
    user_blob = {
        "title": post.get("title"),
        "body_md": (post.get("body_md") or "")[:2000],
        "pillar": post.get("pillar"),
        "topic_key": post.get("topic_key"),
        "context_keys": list((context or {}).keys()),
    }
    payload = {
        "model": model_name,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You judge developer feed cards. Score 0.0-1.0 on: "
                    "specificity, non-generic writing, groundedness in context. "
                    "Return ONLY JSON: {\"quality_score\": 0.0}"
                ),
            },
            {"role": "user", "content": json.dumps(user_blob)},
        ],
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }

    own = client is None
    http = client or httpx.Client(timeout=timeout_s)
    try:
        resp = http.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        content = (
            resp.json()
            .get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
        )
        return _parse_judge_response(content)
    except Exception:
        return heuristic_quality_score(post, context=context)
    finally:
        if own:
            http.close()


def judge_post(
    post: dict[str, Any],
    *,
    context: dict[str, Any] | None = None,
    threshold: float = QUALITY_DROP_THRESHOLD,
    use_llm: bool = True,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Score a post and decide keep/drop.

    Returns:
      {
        "quality_score": float,
        "keep": bool,
        "threshold": float,
        "method": "llm"|"heuristic",
      }
    """
    method = "heuristic"
    if use_llm and not fixture_mode_enabled() and _api_key():
        score = llm_quality_score(post, context=context, client=client)
        method = "llm"
    else:
        score = heuristic_quality_score(post, context=context)

    return {
        "quality_score": score,
        "keep": score >= threshold,
        "threshold": threshold,
        "method": method,
    }


def should_keep(
    quality_score: float,
    *,
    threshold: float = QUALITY_DROP_THRESHOLD,
) -> bool:
    """Drop if quality_score < threshold (default 0.6)."""
    try:
        return float(quality_score) >= threshold
    except (TypeError, ValueError):
        return False
