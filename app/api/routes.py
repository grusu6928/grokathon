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
    return HealthResponse(fixture_mode=settings.fixture_mode or get_store().using_memory)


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

    # Catalog
    catalog_items = store.list_catalog(limit=200)
    if not catalog_items:
        catalog_items = load_fixture_catalog()
    cat = search_catalog(
        catalog_items,
        query_embedding=query_embedding,
        workspace_key=body.workspace_key,
        user_id=user_id,
        limit=50,
        query_text=query_text,
    )
    candidates = merge_candidates(candidates, cat)
    sources_used.append("catalog")

    # X search
    try:
        x_items = search_x_sync(ctx, limit=8)
        if x_items:
            candidates = merge_candidates(candidates, x_items)
            sources_used.append("x_search")
    except Exception as e:
        log.warning("x_search failed: %s", e)

    # Rank
    seen = store.recent_seen_ids(user_id)
    rank_ctx = RankContext(
        user_id=user_id,
        workspace_key=body.workspace_key,
        query_text=query_text,
        query_embedding=query_embedding,
        seen_recently_ids=seen,
        limit=body.limit or 15,
        include_compose_cta=True,
    )
    result = run_pipeline(candidates, rank_ctx)
    items = [_public_item(it) for it in result.items]

    store.log_impressions(user_id, query_id, items)

    # Optional async-ish synth enqueue signal (sync no-op enqueue flag)
    synth_enqueued = False
    if settings.feeder_enable_synth and not settings.fixture_mode:
        try:
            from app.synth import compute_coverage, synthesize_for_topic, topic_key_from_context

            cov_result = compute_coverage(candidates)
            cov = float(getattr(cov_result, "coverage", cov_result) or 0.0)
            if cov < 0.5:
                topic = topic_key_from_context(ctx) or "general"
                # best-effort inline once in non-fixture (may be slow — skip if fixture)
                synth_enqueued = True
                # Don't block demo path heavily: only try if few items
                if len(items) < 5:
                    new_item = synthesize_for_topic(ctx, topic, existing_similar=candidates[:10])
                    if new_item:
                        store.upsert_item(new_item)
                        # re-rank quickly with new item
                        candidates = merge_candidates(candidates, [new_item])
                        result = run_pipeline(candidates, rank_ctx)
                        items = [_public_item(it) for it in result.items]
                        sources_used.append("synth")
                        synth_enqueued = False
        except Exception as e:
            log.warning("synth path: %s", e)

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
    item = {
        "id": str(uuid.uuid4()),
        "source_type": "user_post",
        "title": title,
        "body_md": body_md,
        "media": body.media or {"kind": "none"},
        "provenance": {"ai_generated": False, "urls": []},
        "ai_generated": False,
        "topic_key": None,
        "workspace_key": body.workspace_key,
        "user_id": None,  # shared catalog
        "author_id": user_id,
        "quality_score": 0.85,
        "content_hash": content_hash(title, body_md),
        "reason_chips": ["Shared post"],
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
