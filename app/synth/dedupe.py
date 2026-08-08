"""Near-dupe helpers: content_hash, topic_key slugify, similarity gates.

Thresholds from CONTRACTS/ranking.md:
  - item embedding cos >= 0.92 → reuse (near-dupe item)
  - query fingerprint cos >= 0.88 → reuse slate / skip regen
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Literal

# Contract thresholds
ITEM_SIM_THRESHOLD: float = 0.92
QUERY_SIM_THRESHOLD: float = 0.88

_WHITESPACE_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def normalize_text(text: str) -> str:
    """Normalize text for stable hashing: NFKC, lower, collapse whitespace."""
    if text is None:
        return ""
    s = unicodedata.normalize("NFKC", str(text)).strip().lower()
    s = _WHITESPACE_RE.sub(" ", s)
    return s


def content_hash(*parts: str | None) -> str:
    """SHA-256 hex digest of normalized text (exact-dupe key).

    Accepts one or more string parts (e.g. title, body); parts are
    normalized individually and joined before hashing.
    """
    if not parts:
        normalized = ""
    elif len(parts) == 1:
        normalized = normalize_text(parts[0] or "")
    else:
        normalized = "\n".join(normalize_text(p or "") for p in parts)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def content_hash_parts(*parts: str | None) -> str:
    """Alias for content_hash(*parts) — multi-field exact-dupe key."""
    return content_hash(*parts)


def slugify_topic(text: str, *, max_len: int = 64) -> str:
    """Slugify free text into a topic_key (kebab-case, alphanumeric)."""
    if not text:
        return "general"
    s = unicodedata.normalize("NFKC", str(text)).strip().lower()
    s = _NON_ALNUM_RE.sub("-", s)
    s = s.strip("-")
    while "--" in s:
        s = s.replace("--", "-")
    if not s:
        return "general"
    if len(s) > max_len:
        s = s[:max_len].rstrip("-")
    return s or "general"


def topic_key_from_context(
    context: dict | None = None,
    *,
    fallback: str | None = None,
) -> str:
    """Derive a topic_key from query context fields (error/prompt/diff)."""
    ctx = context or {}
    candidates = [
        ctx.get("error_snippet"),
        (ctx.get("recent_prompts") or [None])[0] if isinstance(ctx.get("recent_prompts"), list) else ctx.get("recent_prompts"),
        ctx.get("diff_summary"),
        fallback,
    ]
    for c in candidates:
        if c and str(c).strip():
            # Prefer first meaningful token span
            return slugify_topic(str(c)[:120])
    return slugify_topic(fallback or "general")


def is_near_dupe(
    similarity: float,
    *,
    kind: Literal["item", "query"] = "item",
    item_threshold: float = ITEM_SIM_THRESHOLD,
    query_threshold: float = QUERY_SIM_THRESHOLD,
) -> bool:
    """Return True if similarity meets/exceeds the near-dupe threshold.

    kind='item'  → cos >= 0.92 (default)
    kind='query' → cos >= 0.88 (default)
    """
    if similarity is None:
        return False
    try:
        sim = float(similarity)
    except (TypeError, ValueError):
        return False
    thr = item_threshold if kind == "item" else query_threshold
    return sim >= thr


def should_skip_generation(
    existing_similar: list[dict] | None = None,
    *,
    item_sim: float | None = None,
    query_sim: float | None = None,
    item_threshold: float = ITEM_SIM_THRESHOLD,
    query_threshold: float = QUERY_SIM_THRESHOLD,
) -> bool | tuple[bool, dict | None]:
    """Decide whether to skip synth due to near-dupe.

    Two call styles:

    1. Scalar sims (bool return):
         should_skip_generation(item_sim=0.93)
         should_skip_generation(query_sim=0.90)

    2. Catalog hits (tuple return for orchestrator):
         should_skip_generation([{...similarity...}])
         → (skip: bool, best_match: dict|None)
    """
    # Scalar path — used by unit tests / simple callers
    if item_sim is not None or query_sim is not None:
        if item_sim is not None and is_near_dupe(
            item_sim, kind="item", item_threshold=item_threshold
        ):
            return True
        if query_sim is not None and is_near_dupe(
            query_sim, kind="query", query_threshold=query_threshold
        ):
            return True
        # If only scalars provided (no list), return bool
        if existing_similar is None:
            return False

    if not existing_similar:
        # No list and no scalar hit
        if item_sim is not None or query_sim is not None:
            return False
        return False, None

    best: dict | None = None
    best_sim = -1.0
    for item in existing_similar:
        sim = item.get("similarity", item.get("score", item.get("task_sim")))
        try:
            sim_f = float(sim) if sim is not None else -1.0
        except (TypeError, ValueError):
            sim_f = -1.0
        if sim_f > best_sim:
            best_sim = sim_f
            best = item
    if best is not None and is_near_dupe(
        best_sim, kind="item", item_threshold=item_threshold
    ):
        return True, best
    return False, best
