"""In-memory / list-backed catalog retrieval.

Interface for loading candidates from a list (and later Supabase). Ranking
pipeline can pass pre-fetched rows here; W5 owns live DB I/O.

Public API:
  content_hash(title, body) -> str
  search_catalog(items, query_embedding=None, workspace_key=None, user_id=None, limit=50, query_text=None)
  load_fixture_catalog() -> list[dict]
  filter_visible(items, user_id=None, workspace_key=None)

Upsert notes
------------
`feed_items.content_hash` is UNIQUE (see SCHEMA/0001_init.sql). Before insert:

  h = content_hash(title, body_md)
  # Prefer ON CONFLICT (content_hash) DO NOTHING / DO UPDATE
  # Also unique on provenance->>'x_post_id' when present.

Use the same normalization as this module so seed scripts, synth, and sources
agree. For multi-field hashes matching synth/dedupe.content_hash_parts, hash
``title + "\\n" + body`` after whitespace-collapse + lowercasing (here).

Do **not** re-embed on pure content_hash collision — treat as exact dupe and
reuse the existing row id.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, Iterable, Sequence

_FIXTURE_CANDIDATES = [
    Path(__file__).resolve().parents[2] / ".." / "grokathon-shared" / "fixtures" / "feed_items.json",
    Path("/Users/abishankasaha/Documents/grokathon-shared/fixtures/feed_items.json"),
    Path(__file__).resolve().parents[3] / "grokathon-shared" / "fixtures" / "feed_items.json",
]

_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")


def content_hash(title: str | None, body: str | None = "") -> str:
    """Stable SHA-256 for exact-dupe upserts on (title, body_md).

    Normalization: lower case, collapse whitespace, join title + body with newline.
    Matches scripts/seed_fixtures.py so seeds and runtime collide correctly.
    """
    title_s = title or ""
    body_s = body or ""
    norm = " ".join((title_s + "\n" + body_s).lower().split())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def content_hash_for_item(item: dict[str, Any]) -> str:
    """Compute content_hash from a FeedItem-like dict."""
    return content_hash(item.get("title") or "", item.get("body_md") or "")


def ensure_content_hash(item: dict[str, Any]) -> dict[str, Any]:
    """Return item with content_hash set (copy-on-write if missing)."""
    if item.get("content_hash"):
        return item
    out = dict(item)
    out["content_hash"] = content_hash_for_item(item)
    return out


def _item_workspace_key(item: dict[str, Any]) -> str | None:
    """Resolve workspace_key from top-level or nested feed.workspace_key."""
    ws = item.get("workspace_key")
    if ws is None or ws == "":
        feed = item.get("feed")
        if isinstance(feed, dict):
            ws = feed.get("workspace_key")
    if ws is None or ws == "":
        return None
    return str(ws)


def filter_visible(
    items: Iterable[dict[str, Any]],
    *,
    user_id: str | None = None,
    workspace_key: str | None = None,
) -> list[dict[str, Any]]:
    """Shared catalog (user_id is null) + caller's personal items.

    Workspace: keep items whose workspace_key is null OR matches the request
    (same semantics as match_feed_items in SQL).

    ``jam:{id}`` keys use exact string equality only (no prefix match), so
    ``jam:j_abc`` never collides with ``jam:j_abcd`` or ``repo:…``. Nested
    ``feed.workspace_key`` is honored when top-level is unset.
    """
    req_ws = str(workspace_key) if workspace_key is not None and workspace_key != "" else None
    out: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        uid = it.get("user_id")
        # Shared OR this user
        if uid is not None and uid != "":
            if user_id is None or uid != user_id:
                continue
        ws = _item_workspace_key(it)
        if req_ws is not None and ws is not None and ws != req_ws:
            continue
        out.append(it)
    return out


def _tokenize(text: str) -> set[str]:
    return set(_TOKEN_RE.findall((text or "").lower()))


def _item_text(item: dict[str, Any]) -> str:
    parts = [
        item.get("title") or "",
        item.get("body_md") or "",
        item.get("topic_key") or "",
        item.get("source_type") or "",
    ]
    prov = item.get("provenance") or {}
    if isinstance(prov, dict):
        parts.append(str(prov.get("author_handle") or ""))
    return " ".join(str(p) for p in parts)


def _text_overlap_score(query_tokens: set[str], item: dict[str, Any]) -> float:
    if not query_tokens:
        return 0.0
    it_tokens = _tokenize(_item_text(item))
    if not it_tokens:
        return 0.0
    inter = query_tokens & it_tokens
    if not inter:
        return 0.0
    # Jaccard-ish with slight boost for coverage of query
    jacc = len(inter) / len(query_tokens | it_tokens)
    cover = len(inter) / len(query_tokens)
    return 0.55 * cover + 0.45 * jacc


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        fx = float(x)
        fy = float(y)
        dot += fx * fy
        na += fx * fx
        nb += fy * fy
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


def _item_embedding(item: dict[str, Any]) -> list[float] | None:
    emb = item.get("embedding")
    if emb is None:
        return None
    if isinstance(emb, str):
        # pgvector sometimes serialized as "[1,2,...]"
        try:
            emb = json.loads(emb)
        except json.JSONDecodeError:
            return None
    if not isinstance(emb, (list, tuple)) or not emb:
        return None
    try:
        return [float(x) for x in emb]
    except (TypeError, ValueError):
        return None


def search_catalog(
    items: Sequence[dict[str, Any]] | None,
    query_embedding: Sequence[float] | None = None,
    workspace_key: str | None = None,
    user_id: str | None = None,
    limit: int = 50,
    query_text: str | None = None,
    *,
    min_similarity: float = 0.0,
) -> list[dict[str, Any]]:
    """Filter shared + user items and rank.

    Ranking:
      1. If query_embedding and item.embedding present → cosine similarity
      2. Else basic text-token overlap against query_text (or item fields only → recency/quality)

    Returns FeedItem-shaped dicts (copies) with optional ``similarity`` float
    for the ranker. Does not mutate inputs. Caps at ``limit`` (default 50).
    """
    limit = max(1, min(int(limit or 50), 200))
    pool = filter_visible(items or [], user_id=user_id, workspace_key=workspace_key)
    if not pool:
        return []

    q_tokens: set[str] = _tokenize(query_text or "")
    use_emb = query_embedding is not None and len(query_embedding) > 0

    scored: list[tuple[float, dict[str, Any]]] = []
    for it in pool:
        sim = 0.0
        if use_emb:
            emb = _item_embedding(it)
            if emb is not None:
                sim = _cosine(query_embedding, emb)  # type: ignore[arg-type]
            elif q_tokens:
                sim = _text_overlap_score(q_tokens, it)
            else:
                # No emb on item: weak prior from quality
                sim = float(it.get("quality_score") or 0.0) * 0.3
        else:
            if q_tokens:
                sim = _text_overlap_score(q_tokens, it)
            else:
                # Stable fallback: quality + slight recency bias via created_at string sort later
                sim = float(it.get("quality_score") or 0.5)

        if sim < min_similarity:
            continue

        row = dict(it)
        row["similarity"] = round(float(sim), 6)
        # content_hash handy for upserts downstream
        if not row.get("content_hash"):
            row["content_hash"] = content_hash_for_item(row)
        scored.append((float(sim), row))

    # Secondary key: quality_score, then created_at desc
    def sort_key(pair: tuple[float, dict[str, Any]]) -> tuple:
        sim, row = pair
        q = float(row.get("quality_score") or 0.0)
        created = row.get("created_at") or ""
        return (sim, q, created)

    scored.sort(key=sort_key, reverse=True)
    return [row for _, row in scored[:limit]]


def load_fixture_catalog(
    path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Load FeedItems from shared fixtures (for local/dev without Supabase)."""
    paths: list[Path] = []
    if path is not None:
        paths.append(Path(path))
    paths.extend(_FIXTURE_CANDIDATES)

    for p in paths:
        try:
            resolved = p.resolve()
            if not resolved.is_file():
                continue
            data = json.loads(resolved.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                continue
            out: list[dict[str, Any]] = []
            for it in data:
                if isinstance(it, dict):
                    out.append(ensure_content_hash(json.loads(json.dumps(it))))
            return out
        except (OSError, json.JSONDecodeError, TypeError):
            continue
    return []


def merge_candidates(*groups: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Dedupe candidate lists by id, then content_hash, then x_post_id."""
    seen_ids: set[str] = set()
    seen_hash: set[str] = set()
    seen_x: set[str] = set()
    out: list[dict[str, Any]] = []

    for group in groups:
        for it in group or []:
            if not isinstance(it, dict):
                continue
            iid = it.get("id")
            if iid and str(iid) in seen_ids:
                continue
            h = it.get("content_hash") or content_hash_for_item(it)
            if h in seen_hash:
                continue
            prov = it.get("provenance") or {}
            xpid = None
            if isinstance(prov, dict):
                xpid = prov.get("x_post_id")
            if xpid and str(xpid) in seen_x:
                continue

            row = dict(it)
            row["content_hash"] = h
            if iid:
                seen_ids.add(str(iid))
            seen_hash.add(h)
            if xpid:
                seen_x.add(str(xpid))
            out.append(row)
    return out


__all__ = [
    "content_hash",
    "content_hash_for_item",
    "ensure_content_hash",
    "filter_visible",
    "_item_workspace_key",
    "search_catalog",
    "load_fixture_catalog",
    "merge_candidates",
]
