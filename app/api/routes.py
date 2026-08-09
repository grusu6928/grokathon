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
from app.mixer import (  # multi-search + LLM rerank
    FETCH_POOL,
    LOAD_TOP_K,
    build_query_pack,
    fanout_x_search,
    llm_rerank,
    merge_and_score,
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
    return HealthResponse(
        fixture_mode=settings.fixture_mode,
        build="feeder-pool-leak-fix-v6",
    )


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

    # 1. Multi-search: diverse query pack → fanout ~FETCH_POOL (default 20) X posts
    prefs = store.get_user_prefs(user_id)
    mutes = prefs.get("mutes", [])
    query_pack = build_query_pack(ctx, mutes)
    x_candidates = fanout_x_search(
        query_pack, mutes, max_per=4, pool_cap=FETCH_POOL
    )
    for p in x_candidates[:FETCH_POOL]:
        store.upsert_item(p)
    candidates = merge_candidates(candidates, x_candidates)
    sources_used.append("x_multi")
    log.info(
        "multi-search pack=%d x_fetched=%d pool=%d",
        len(query_pack),
        len(x_candidates),
        FETCH_POOL,
    )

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
        workspace_key=body.workspace_key,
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
        log.info("cohort moments=%d users=%d engaged=%d", len(cohort_moments), len(cohort_user_ids), len(engaged))

    # Legacy single-term X kept for compat but de-emphasized (multi-search dominates)
    # Removed duplicate fanout to avoid over-fetch; mixer already did diverse X.

    # Sync synth so THIS response includes an AI post (async was too late for carousel).
    synth_enqueued = False
    if settings.feeder_enable_synth and not settings.fixture_mode:
        try:
            from app.synth.generate_post import generate_post
            from app.sources.search_terms import match_label_from_context

            label = match_label_from_context(ctx, fallback_terms=query_pack) or (
                query_pack[0] if query_pack else "coding"
            )
            synth_terms = list(dict.fromkeys([label] + list(query_pack[:4])))
            existing = [
                c
                for c in candidates
                if (c.get("kind") or c.get("source_type")) == "synthetic_post"
            ][:12]
            post = generate_post(
                synth_terms,
                seed_x_posts=x_candidates[:3],
                existing_similar=existing or store.list_catalog(limit=30),
                workspace_key=body.workspace_key,
                triggered_by=user_id,
                with_media=False,  # fast path; Imagine fills in on bg tick
            )
            if post:
                # Strong match chip from the real user intent
                chips = list(post.get("reason_chips") or [])
                mchip = f"Matched: {label[:56]}"
                chips = [c for c in chips if not str(c).lower().startswith("matched:")]
                chips.insert(0, "AI post")
                if "AI" not in chips:
                    chips.append("AI")
                chips.append(mchip)
                post["reason_chips"] = chips
                feed = post.setdefault("feed", {})
                feed["reason_chips"] = list(chips)
                feed["search_terms"] = synth_terms
                store.upsert_item(post)
                candidates = merge_candidates(candidates, [post])
                sources_used.append("synth_sync")
                log.info("sync synth id=%s label=%s", post.get("id"), label)
            synth_enqueued = True
        except Exception as e:
            log.warning("sync synth failed: %s", e)

    # Background: X fill + Imagine media for synth (next refresh gets images)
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
                        user_id=user_id,
                    )
                    log.info("query-triggered gen %s", stats)
                except Exception:
                    log.exception("query-triggered gen failed")

            threading.Thread(target=_bg, name="feeder-query-gen", daemon=True).start()
            sources_used.append("gen_async")
        except Exception as e:
            log.warning("could not enqueue gen: %s", e)

    # 4. Mixer score → pool ~20 → LLM rerank → load top K (default 5)
    dismissed_ids = store.recent_seen_ids(user_id)  # reuse for dismiss
    boosts = prefs.get("boosts", [])
    scored = merge_and_score(
        candidates,
        query_text=query_text,
        query_emb=query_embedding,
        mutes=mutes,
        boosts=boosts,
        dismissed_ids=dismissed_ids,
        viewer_id=user_id,
    )
    scored = [c for c in scored if c and is_timeline_item(c)]
    pool = scored[:FETCH_POOL]
    slate_limit = max(1, min(int(body.limit or LOAD_TOP_K), 25))
    if len(pool) > slate_limit:
        pool = llm_rerank(
            pool,
            query_text=query_text or " ".join(query_pack[:4]),
            top_k=slate_limit,
            context=ctx,
            viewer_id=user_id,
        )
        sources_used.append("llm_rerank")
    # Hard guarantee: at least one synth in the dock pool when any exist
    def _is_synth_item(c: dict) -> bool:
        return (c.get("kind") or c.get("source_type")) == "synthetic_post"

    if not any(_is_synth_item(c) for c in pool):
        for c in scored:
            if _is_synth_item(c):
                if len(pool) >= slate_limit and pool:
                    pool[-1] = c
                else:
                    pool.append(c)
                sources_used.append("synth_guarantee")
                break
    # Final diversity pass via pipeline on the already-narrow slate
    rank_ctx = RankContext(
        user_id=user_id,
        workspace_key=body.workspace_key,
        query_text=query_text,
        query_embedding=query_embedding,
        seen_recently_ids=dismissed_ids,
        muted_topic_keys=set(mutes),  # reuse mutes as topics
        limit=slate_limit,
        include_compose_cta=False,
    )
    candidates = [c for c in pool if c and is_timeline_item(c)]
    # NO catalog_fallback: if empty after mixer, return only X/cohort or empty (per spec)
    result = run_pipeline(candidates, rank_ctx)
    items = [_public_item(it) for it in result.items if is_timeline_item(it)]
    # Pipeline/diversity can over-prune small carousels — pad back from the
    # scored pool so the dock still gets a full batch (prefer X, then synth).
    if len(items) < slate_limit:
        seen = {str(it.get("id")) for it in items}
        pad_src = list(pool) + list(scored)
        # X first so we don't fill 5/5 with synth clones
        pad_src.sort(
            key=lambda c: (
                0 if (c.get("kind") or c.get("source_type")) == "x_post" else 1,
                -float(c.get("score") or 0),
            )
        )
        for c in pad_src:
            if len(items) >= slate_limit:
                break
            if not c or not is_timeline_item(c):
                continue
            cid = str(c.get("id") or "")
            if not cid or cid in seen:
                continue
            items.append(_public_item(c))
            seen.add(cid)
        if len(items) > len(result.items or []):
            sources_used.append("slate_pad")
    items = items[:slate_limit]
    # Keep ≥1 synth near front when present, but not the whole slate
    synths = [
        it
        for it in items
        if (it.get("kind") or it.get("source_type")) == "synthetic_post"
    ]
    xs = [
        it
        for it in items
        if (it.get("kind") or it.get("source_type")) != "synthetic_post"
    ]
    if synths and xs:
        # pattern: X, synth, X, X, … (or synth first if only one X)
        mixed: list = []
        si, xi = 0, 0
        # lead with best X if available, else synth
        if xs:
            mixed.append(xs[0])
            xi = 1
        if synths:
            mixed.append(synths[0])
            si = 1
        while len(mixed) < len(items):
            if xi < len(xs):
                mixed.append(xs[xi])
                xi += 1
            elif si < len(synths):
                mixed.append(synths[si])
                si += 1
            else:
                break
        items = mixed[:slate_limit]
    elif synths and not xs:
        # all synth — still ok, keep them
        pass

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
