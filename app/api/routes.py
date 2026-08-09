"""Feeder HTTP routes."""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any, Optional

from fastapi import APIRouter, Header, HTTPException, Request

from app.config import get_settings
from app.db import get_store
from app.embeddings import get_embeddings
from app.models import (
    FeedbackRequest,
    HealthResponse,
    IngestRequest,
    OkResponse,
    PostRequest,
    QueryMeta,
    QueryRequest,
    QueryResponse,
)
from app.ranking import STAGE_NAMES, RankContext, run_pipeline
from app.secrets_filter import context_to_query_text, redact_context, redact_text
from app.sources import (
    load_fixture_catalog,
    merge_candidates,
    normalize_ingest_payload,
    search_catalog,
    search_x_sync,
)
from app.sources.catalog import content_hash, ensure_content_hash

log = logging.getLogger("feeder.api")
router = APIRouter()


def _resolve_user(
    body_user: Optional[str],
    x_user_id: Optional[str],
) -> str:
    settings = get_settings()
    return (body_user or x_user_id or settings.feeder_default_user or "local").strip()


def _check_api_key(authorization: Optional[str]) -> None:
    settings = get_settings()
    if not settings.feeder_api_key:
        return
    expected = f"Bearer {settings.feeder_api_key}"
    if authorization != expected:
        raise HTTPException(status_code=401, detail="invalid api key")


def _public_item(item: dict[str, Any]) -> dict[str, Any]:
    """Strip internal fields before JSON response."""
    out = dict(item)
    out.pop("embedding", None)
    out.pop("content_hash", None)
    out.pop("store_count", None)
    prov = out.get("provenance") or {}
    if "ai_generated" not in out:
        out["ai_generated"] = bool(prov.get("ai_generated"))
    return out


@router.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    settings = get_settings()
    # fixture_mode = forced offline path; memory store is OK for live X/synth
    return HealthResponse(fixture_mode=settings.fixture_mode)


@router.post("/v1/feed/query", response_model=QueryResponse)
def feed_query(
    body: QueryRequest,
    authorization: Optional[str] = Header(default=None),
    x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
) -> QueryResponse:
    t0 = time.perf_counter()
    _check_api_key(authorization)
    settings = get_settings()
    user_id = _resolve_user(body.user_id, x_user_id)
    query_id = str(uuid.uuid4())
    ctx_raw = body.context.model_dump() if body.context else {}
    ctx = redact_context(ctx_raw)
    query_text = context_to_query_text(ctx)

    store = get_store()
    emb_client = get_embeddings()
    query_embedding = emb_client.embed_query(query_text) if query_text else None

    sources_used: list[str] = []
    candidates: list[dict[str, Any]] = []

    from app.feed_slice import is_timeline_item, _ensure_timeline, _legacy_to_post

    # Remember context FIRST so background gen + this request share work terms.
    try:
        from app.feed_slice import remember_context

        remember_context(ctx)
    except Exception:
        pass

    # Catalog ranked against the user's recent prompts / session text.
    catalog_items = store.list_catalog(limit=200)
    # Do not inject hardcoded fixtures into live mode — empty is OK until
    # session X pull / gen fills the catalog from the user's work.
    if not catalog_items and settings.fixture_mode:
        catalog_items = load_fixture_catalog()
    catalog_items = [
        p
        for p in (_ensure_timeline(dict(i)) or _legacy_to_post(dict(i)) for i in catalog_items)
        if p and is_timeline_item(p)
    ]
    # Prefer items that actually overlap the session query — drop pure noise.
    min_sim = 0.05 if (query_text or "").strip() else 0.0
    cat = search_catalog(
        catalog_items,
        query_embedding=query_embedding,
        workspace_key=body.workspace_key,
        user_id=user_id,
        limit=40,
        query_text=query_text,
        min_similarity=min_sim,
    )
    candidates = merge_candidates(candidates, cat)
    sources_used.append("catalog")

    # Fast, context-shaped X pull (short timeout) so the slate tracks the session
    # instead of whatever the background loop last dumped (oauth/rust defaults).
    if not settings.fixture_mode and (ctx.get("recent_prompts") or query_text):
        try:
            from app.sources.search_terms import curate_search_terms
            from app.sources.x_api import fetch_x_posts

            terms = curate_search_terms(ctx, limit=3)
            x_live = fetch_x_posts(terms, max_per_term=2, timeout_s=4.0)
            if x_live:
                for p in x_live[:5]:
                    store.upsert_item(p)
                candidates = merge_candidates(candidates, x_live[:5])
                sources_used.append("x_session")
                log.info(
                    "query session x terms=%s n=%d prompts=%s",
                    terms,
                    len(x_live),
                    (ctx.get("recent_prompts") or [])[:2],
                )
        except Exception as e:
            log.warning("session x pull failed: %s", e)

    # Async gen with *this* context so catalog catches up for the next refresh.
    synth_enqueued = False
    if not settings.fixture_mode:
        try:
            import threading

            from app.feed_slice import generate_feed_slice

            ctx_copy = dict(ctx)
            ws = body.workspace_key

            def _bg() -> None:
                try:
                    stats = generate_feed_slice(
                        ctx_copy,
                        workspace_key=ws,
                        synth=settings.feeder_enable_synth,
                    )
                    log.info("query-triggered gen %s", stats)
                except Exception:
                    log.exception("query-triggered gen failed")

            threading.Thread(target=_bg, name="feeder-query-gen", daemon=True).start()
            synth_enqueued = True
            sources_used.append("gen_async")
        except Exception as e:
            log.warning("could not enqueue gen: %s", e)

    # Rank — no compose CTA
    seen = store.recent_seen_ids(user_id)

    slate_limit = max(1, min(int(body.limit or 10), 25))
    rank_ctx = RankContext(
        user_id=user_id,
        workspace_key=body.workspace_key,
        query_text=query_text,
        query_embedding=query_embedding,
        seen_recently_ids=seen,
        limit=slate_limit,
        include_compose_cta=False,
    )
    # Drop non-timeline before rank
    candidates = [c for c in candidates if is_timeline_item(c) or _ensure_timeline(c)]
    candidates = [c for c in candidates if c and is_timeline_item(c)]
    # If session filter wiped the pool, fall back to unfiltered catalog top-k
    if not candidates and catalog_items:
        candidates = list(catalog_items)[:40]
        sources_used.append("catalog_fallback")
    result = run_pipeline(candidates, rank_ctx)
    items = [_public_item(it) for it in result.items if is_timeline_item(it)]

    # Ensure kind is set for TUI clients that prefer `kind` over `source_type`
    for it in items:
        if not it.get("kind") and it.get("source_type"):
            it["kind"] = it["source_type"]
        # Mirror reason chips into feed.reason_chips for nested readers
        chips = it.get("reason_chips") or []
        feed = it.get("feed") if isinstance(it.get("feed"), dict) else {}
        if chips and not feed.get("reason_chips"):
            feed = dict(feed)
            feed["reason_chips"] = list(chips)
            it["feed"] = feed

    store.log_impressions(user_id, query_id, items)

    took_ms = int((time.perf_counter() - t0) * 1000)
    return QueryResponse(
        query_id=query_id,
        items=items,
        meta=QueryMeta(
            took_ms=took_ms,
            sources_used=sources_used,
            synth_enqueued=synth_enqueued,
            stages=list(STAGE_NAMES),
        ),
    )


@router.post("/v1/feed/feedback", response_model=OkResponse)
def feed_feedback(
    body: FeedbackRequest,
    authorization: Optional[str] = Header(default=None),
    x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
) -> OkResponse:
    _check_api_key(authorization)
    user_id = _resolve_user(body.user_id, x_user_id)
    get_store().log_feedback(user_id, body.item_id, body.action)
    return OkResponse(ok=True)


@router.post("/v1/feed/post")
def feed_post(
    body: PostRequest,
    authorization: Optional[str] = Header(default=None),
    x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
) -> dict[str, Any]:
    _check_api_key(authorization)
    user_id = _resolve_user(body.user_id, x_user_id)
    title = redact_text(body.title)
    body_md = redact_text(body.body_md)
    text = body_md or title
    handle = user_id.replace(" ", "_")[:24] or "user"
    item = {
        "id": str(uuid.uuid4()),
        "kind": "user_post",
        "source_type": "user_post",
        "author": {
            "handle": handle,
            "display_name": user_id,
            "avatar_url": None,
            "verified": False,
        },
        "text": text,
        "title": title or text[:120],
        "body_md": text,
        "created_at": __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc
        ).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "media": [],
        "metrics": {"replies": 0, "reposts": 0, "likes": 0, "views": None},
        "x": {"post_id": None, "url": None},
        "ai": {"generated": False, "model": None},
        "provenance": {"ai_generated": False, "urls": []},
        "ai_generated": False,
        "topic_key": None,
        "workspace_key": body.workspace_key,
        "user_id": None,
        "author_id": user_id,
        "quality_score": 0.85,
        "content_hash": content_hash(title, body_md),
        "reason_chips": ["Shared post"],
        "feed": {
            "topic_key": None,
            "search_terms": [],
            "reason_chips": ["Shared post"],
            "score": None,
            "workspace_key": body.workspace_key,
        },
    }
    # optional embed
    emb = get_embeddings().embed_document(f"{title}\n{body_md}")
    if emb:
        item["embedding"] = emb
    stored = get_store().upsert_item(item)
    return {"ok": True, "item": _public_item(stored)}


@router.post("/v1/feed/ingest")
def feed_ingest(
    body: IngestRequest,
    authorization: Optional[str] = Header(default=None),
    x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
) -> dict[str, Any]:
    _check_api_key(authorization)
    user_id = _resolve_user(body.user_id, x_user_id)
    normalized = normalize_ingest_payload({"user_id": user_id, "items": body.items})
    ids: list[str] = []
    for it in normalized:
        it = ensure_content_hash(it)
        stored = get_store().upsert_item(it)
        if stored.get("id"):
            ids.append(stored["id"])
    return {"ok": True, "upserted": len(ids), "ids": ids}
