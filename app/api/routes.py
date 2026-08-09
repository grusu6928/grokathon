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
    MomentRequest,
    OkResponse,
    PostRequest,
    QueryMeta,
    QueryRequest,
    QueryResponse,
    SessionRequest,
    SessionResponse,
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
from app.mixer import build_query_pack, fanout_x_search, merge_and_score  # new cohort mixer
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
    return HealthResponse(fixture_mode=settings.fixture_mode, jams=True)


@router.post("/v1/sessions", response_model=SessionResponse)
def create_session(
    body: SessionRequest,
    authorization: Optional[str] = Header(default=None),
    x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
) -> SessionResponse:
    """Create or resolve session for live cohort / moment tracking."""
    _check_api_key(authorization)
    user_id = _resolve_user(body.user_id, x_user_id)
    session_id = str(uuid.uuid4())
    store = get_store()
    store.upsert_session(session_id, user_id, body.workspace_key, body.device_id)
    log.info("created session %s for user %s ws=%s", session_id, user_id, body.workspace_key)
    return SessionResponse(session_id=session_id, user_id=user_id)


@router.post("/v1/sessions/{session_id}/heartbeat")
def session_heartbeat(session_id: str, authorization: Optional[str] = Header(default=None)) -> OkResponse:
    """Touch session last_seen."""
    _check_api_key(authorization)
    store = get_store()
    touched = store.touch_session(session_id)
    return OkResponse(ok=touched)


@router.post("/v1/sessions/{session_id}/moment")
def post_moment(
    session_id: str,
    body: MomentRequest,
    authorization: Optional[str] = Header(default=None),
    x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
) -> OkResponse:
    """Update live moment from recent prompts (for cohort matching)."""
    _check_api_key(authorization)
    user_id = _resolve_user(None, x_user_id)
    store = get_store()
    store.upsert_session(session_id, user_id)  # ensure
    emb_client = get_embeddings()
    summary = body.prompt_summary or " ".join(body.recent_prompts[:2])[:120]
    # build embedding from redacted summary (avoid leaking full private prompts)
    emb = emb_client.embed_query(summary) if summary else None
    topic_tokens = build_query_pack({"recent_prompts": body.recent_prompts}, [])[:6]  # reuse mixer
    store.upsert_moment(
        user_id=user_id,
        session_id=session_id,
        topic_tokens=topic_tokens,
        prompt_summary=summary,
        embedding=emb,
        mutes=body.mutes,
    )
    log.info("moment updated session=%s user=%s tokens=%d", session_id, user_id, len(topic_tokens))
    from app.feed_slice import remember_context
    remember_context({"recent_prompts": body.recent_prompts})
    return OkResponse(ok=True)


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
    session_id = body.session_id
    query_id = str(uuid.uuid4())
    ctx_raw = body.context.model_dump() if body.context else {}
    ctx = redact_context(ctx_raw)
    query_text = context_to_query_text(ctx)

    # Jam workspace: force workspace_key = jam:{jam_id}
    workspace_key = body.workspace_key
    jam_id = getattr(body, "jam_id", None) or None
    if jam_id:
        workspace_key = f"jam:{jam_id}"

    store = get_store()
    emb_client = get_embeddings()
    query_embedding = emb_client.embed_query(query_text) if query_text else None

    sources_used: list[str] = []
    candidates: list[dict[str, Any]] = []

    from app.feed_slice import is_timeline_item, _ensure_timeline, _legacy_to_post

    # Session / moment integration for cohort (backward compat if no session_id)
    if session_id:
        store.touch_session(session_id)
        # build moment for this query
        summary = " ".join((ctx.get("recent_prompts") or [])[:3])[:200]
        emb_m = emb_client.embed_query(summary) if summary else None
        tokens = build_query_pack(ctx, [])
        store.upsert_moment(
            user_id=user_id,
            session_id=session_id,
            workspace_key=body.workspace_key,
            topic_tokens=tokens,
            prompt_summary=summary,
            embedding=emb_m,
        )

    # Remember context FIRST so background gen + this request share work terms.
    try:
        from app.feed_slice import remember_context

        remember_context(ctx)
    except Exception:
        pass

    # 1. Multi-search: build diverse query pack from prompts (respects mutes later)
    prefs = store.get_user_prefs(user_id)
    mutes = prefs.get("mutes", [])
    query_pack = build_query_pack(ctx, mutes)
    x_candidates = fanout_x_search(query_pack, mutes, max_per=4)
    for p in x_candidates[:8]:
        store.upsert_item(p)
    candidates = merge_candidates(candidates, x_candidates)
    sources_used.append("x_multi")

    # 2. Catalog with min_sim, NO random fallback (per spec: empty -> only X or [])
    catalog_items = store.list_catalog(limit=200)
    if not catalog_items and settings.fixture_mode:
        catalog_items = load_fixture_catalog()
    catalog_items = [
        p
        for p in (_ensure_timeline(dict(i)) or _legacy_to_post(dict(i)) for i in catalog_items)
        if p and is_timeline_item(p)
    ]
    min_sim = 0.15  # higher bar without weak single-term
    cat = search_catalog(
        catalog_items,
        query_embedding=query_embedding,
        workspace_key=workspace_key,
        user_id=user_id,
        limit=30,
        query_text=query_text,
        min_similarity=min_sim,
    )
    candidates = merge_candidates(candidates, cat)
    sources_used.append("catalog")

    # 3. Cohort: similar moments -> engaged items
    cohort_moments = store.find_similar_moments(
        embedding=query_embedding,
        topic_tokens=query_pack,
        exclude_user_id=user_id,
        limit=6,
        max_age_hours=6,
    )
    cohort_user_ids = list({m["user_id"] for m in cohort_moments if m.get("user_id")})
    if cohort_user_ids:
        engaged = store.items_engaged_by_users(
            cohort_user_ids, actions=["store", "context", "use"], limit=20, hours=24
        )
        candidates = merge_candidates(candidates, engaged)
        sources_used.append("cohort")
        log.info(
            "cohort moments=%d users=%d engaged=%d",
            len(cohort_moments),
            len(cohort_user_ids),
            len(engaged),
        )

    # Jam multiplayer: merge snapshot_feed_hint into candidates before rank.
    # Normalize to timeline items (user_post fallback) so rank keeps them.
    if jam_id:
        try:
            from app.jam.store import get_jam_store

            hints = get_jam_store().snapshot_feed_hint(jam_id)
            jam_ws = workspace_key or f"jam:{jam_id}"
            hint_items: list[dict[str, Any]] = []
            for h in hints or []:
                if not isinstance(h, dict):
                    continue
                row = dict(h)
                row["workspace_key"] = jam_ws
                feed = row.get("feed") if isinstance(row.get("feed"), dict) else {}
                feed = dict(feed)
                feed["workspace_key"] = jam_ws
                row["feed"] = feed
                p = _ensure_timeline(row) or _legacy_to_post(row)
                if not p:
                    # last-resort coerce so seed titles still surface
                    p = dict(row)
                    p.setdefault("source_type", p.get("kind") or "user_post")
                    p.setdefault("kind", p["source_type"])
                    if not p.get("text"):
                        p["text"] = p.get("body_md") or p.get("title") or ""
                    if not p.get("body_md"):
                        p["body_md"] = p["text"]
                if p.get("source_type") not in ("x_post", "synthetic_post", "user_post"):
                    p["source_type"] = "user_post"
                    p["kind"] = "user_post"
                if p and (is_timeline_item(p) or p.get("kind") == "user_post"):
                    hint_items.append(p)
            if hint_items:
                candidates = merge_candidates(candidates, hint_items)
        except KeyError:
            log.warning("jam_id %s not found for feed query", jam_id)
        except Exception:
            log.exception("jam seed merge failed")
        if "jam" not in sources_used:
            sources_used.append("jam")

    # Async gen with *this* context so catalog catches up for the next refresh.
    synth_enqueued = False
    if not settings.fixture_mode:
        try:
            import threading

            from app.feed_slice import generate_feed_slice

            ctx_copy = dict(ctx)
            ws = workspace_key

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

    # 4. Mixer scoring: hotness + task sim + mute penalty + boosts + diversity (no catalog_fallback per spec)
    dismissed_ids = store.recent_seen_ids(user_id)  # reuse for dismiss
    boosts = prefs.get("boosts", [])
    scored = merge_and_score(
        candidates,
        query_text=query_text,
        query_emb=query_embedding,
        mutes=mutes,
        boosts=boosts,
        dismissed_ids=dismissed_ids,
    )
    # Final rank via pipeline for full features (diversity, chips)
    slate_limit = max(1, min(int(body.limit or 10), 25))
    rank_ctx = RankContext(
        user_id=user_id,
        workspace_key=workspace_key,
        query_text=query_text,
        query_embedding=query_embedding,
        seen_recently_ids=dismissed_ids,
        muted_topic_keys=set(mutes),  # reuse mutes as topics
        limit=slate_limit,
        include_compose_cta=False,
    )

    # Drop non-timeline before rank (jam seeds may be user_post — keep those)
    def _keep(c: dict[str, Any]) -> bool:
        if not c:
            return False
        if is_timeline_item(c):
            return True
        t = _ensure_timeline(c)
        if t and is_timeline_item(t):
            c.update(t)
            return True
        # jam seed user posts
        k = (c.get("kind") or c.get("source_type") or "").lower()
        return k in ("user_post", "x_post", "synthetic_post") or bool(
            (c.get("provenance") or {}).get("jam_seed")
        )

    # Mixer output first; no catalog_fallback (empty after mixer = only X/cohort/jam)
    candidates = [c for c in scored if _keep(c)]
    result = run_pipeline(candidates, rank_ctx)
    items = [_public_item(it) for it in result.items if _keep(it)]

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
    store = get_store()
    store.log_feedback(user_id, body.item_id, body.action)

    # On dismiss: extract simple tokens from item (if available) and mute them + author
    if body.action == "dismiss":
        try:
            item = None
            # Try to fetch item for title/body/author (catalog or memory)
            catalog = store.list_catalog(limit=500)
            for it in catalog:
                if str(it.get("id")) == str(body.item_id):
                    item = it
                    break
            if item:
                title = item.get("title", "") or ""
                body_md = item.get("body_md", "") or item.get("text", "") or ""
                text = f"{title} {body_md}"
                # simple tokenize for mutes (reuse from search_terms)
                from app.sources.search_terms import _tokens
                tokens = _tokens(text)[:5]  # top tokens
                if tokens:
                    store.add_mute_tokens(user_id, tokens)
                author = item.get("author") or {}
                handle = author.get("handle") or ""
                if handle:
                    store.add_muted_author(user_id, handle)
                log.info("dismiss mutes added for user=%s tokens=%s author=%s", user_id, tokens[:3], handle)
        except Exception as e:
            log.warning("dismiss mute extraction failed: %s", e)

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
