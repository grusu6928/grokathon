"""Jam multiplayer HTTP + SSE routes (aligned to app.jam.store)."""

from __future__ import annotations

import json
import logging
import queue
import time
from typing import Any, Optional

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, StreamingResponse

from app.config import get_settings
from app.db import get_store
from app.jam.redact import redact_stream_event
from app.jam.store import get_jam_store
from app.models import (
    CreateJamRequest,
    JoinJamRequest,
    LeaveJamRequest,
    StreamBatchRequest,
)
from app.secrets_filter import redact_text

log = logging.getLogger("feeder.jams")
router = APIRouter(tags=["jams"])


def _token_from(
    request: Request | None = None,
    *,
    authorization: Optional[str] = None,
    x_jam_token: Optional[str] = None,
    body_token: Optional[str] = None,
) -> Optional[str]:
    if x_jam_token and str(x_jam_token).strip():
        return str(x_jam_token).strip()
    if authorization:
        auth = authorization.strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return auth
    if body_token and str(body_token).strip():
        return str(body_token).strip()
    if request is not None:
        q = request.query_params.get("token") or request.query_params.get("t")
        if q:
            return q.strip()
    return None


def _http_err(exc: Exception) -> HTTPException:
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=401, detail=str(exc) or "unauthorized")
    if isinstance(exc, KeyError):
        return HTTPException(status_code=404, detail=str(exc) or "not found")
    if isinstance(exc, (ValueError, RuntimeError)):
        return HTTPException(status_code=400, detail=str(exc) or "bad request")
    log.exception("jam error")
    return HTTPException(status_code=500, detail="internal jam error")


def _upsert_seed_to_catalog(jam_id: str, items: list[dict[str, Any]]) -> int:
    if not items:
        return 0
    import uuid as _uuid

    store = get_store()
    n = 0
    for it in items:
        try:
            row = dict(it)
            row["workspace_key"] = f"jam:{jam_id}"
            row["user_id"] = None
            # Postgres feed_items.id is uuid — coerce non-uuid ids
            rid = str(row.get("id") or "")
            try:
                _uuid.UUID(rid)
            except Exception:
                row["id"] = str(_uuid.uuid4())
            if not row.get("title"):
                row["title"] = (row.get("text") or row.get("body_md") or "seed")[:200]
            if not row.get("body_md"):
                row["body_md"] = row.get("text") or row.get("title") or ""
            row["title"] = redact_text(str(row["title"]))
            row["body_md"] = redact_text(str(row["body_md"]))
            row.setdefault("kind", row.get("source_type") or "user_post")
            row.setdefault("source_type", row["kind"])
            store.upsert_item(row)
            n += 1
        except Exception:
            log.exception("seed upsert failed jam=%s", jam_id)
    return n


def _normalize_events(raw_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for ev in raw_events:
        if not isinstance(ev, dict):
            continue
        e = dict(ev)
        # fold tool into payload for status derivation
        payload = dict(e.get("payload") or {}) if isinstance(e.get("payload"), dict) else {}
        if isinstance(e.get("tool"), dict):
            payload["tool"] = e["tool"]
            if e["tool"].get("name"):
                payload.setdefault("name", e["tool"]["name"])
            if e["tool"].get("status"):
                payload.setdefault("status", e["tool"]["status"])
        if e.get("text") and "text" not in payload:
            payload["text"] = e["text"]
        if e.get("title") and "title" not in payload:
            payload["title"] = e["title"]
        e["payload"] = payload
        if e.get("session_update") and not e.get("kind"):
            e["kind"] = e["session_update"]
        red = redact_stream_event(e)
        if red is not None:
            out.append(red)
    return out


@router.get("/v1/jams")
def list_jams(
    include_ended: bool = Query(default=False),
    limit: int = Query(default=30, ge=1, le=100),
) -> dict[str, Any]:
    """List active jams (memory + durable)."""
    jams = get_jam_store().list_jams(include_ended=include_ended, limit=limit)
    return {"ok": True, "jams": jams, "count": len(jams)}


@router.post("/v1/jams")
def create_jam(body: CreateJamRequest) -> dict[str, Any]:
    js = get_jam_store()
    settings = get_settings()
    seed = body.seed.model_dump() if body.seed else {}
    try:
        result = js.create_jam(
            title=body.title or "jam",
            host_origin=body.origin or "host",
            display_name=body.display_name,
            local_session_id=body.local_session_id,
            seed=seed,
            public_base_url=settings.public_base_url,
        )
    except Exception as e:
        raise _http_err(e) from e

    jam_id = result["jam_id"]
    plane_id = result["plane_id"]
    items = list(seed.get("items") or [])
    if items:
        try:
            js.promote_seed_items(jam_id, plane_id, items)
        except Exception:
            log.exception("promote_seed on create")
        hints = js.snapshot_feed_hint(jam_id)
        _upsert_seed_to_catalog(jam_id, hints or items)

    result["ok"] = True
    result["planes"] = js.list_planes(jam_id)
    result["workspace_key"] = f"jam:{jam_id}"
    return result


@router.post("/v1/jams/{jam_id}/join")
def join_jam(
    jam_id: str,
    body: JoinJamRequest,
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_jam_token: Optional[str] = Header(default=None, alias="X-Jam-Token"),
) -> dict[str, Any]:
    token = _token_from(
        request,
        authorization=authorization,
        x_jam_token=x_jam_token,
        body_token=body.token,
    )
    if not token:
        raise HTTPException(status_code=401, detail="jam token required")
    js = get_jam_store()
    seed = body.seed.model_dump() if body.seed else {}
    try:
        result = js.join_jam(
            jam_id,
            token,
            origin=body.origin,
            display_name=body.display_name,
            local_session_id=body.local_session_id,
            seed=seed,
        )
    except Exception as e:
        raise _http_err(e) from e

    plane_id = result["plane_id"]
    items = list(seed.get("items") or [])
    if items:
        try:
            js.promote_seed_items(jam_id, plane_id, items)
        except Exception:
            log.exception("promote_seed on join")
        hints = js.snapshot_feed_hint(jam_id)
        seed_ids = {i.get("id") for i in items if isinstance(i, dict) and i.get("id")}
        to_up = [h for h in hints if not seed_ids or h.get("id") in seed_ids] or hints
        _upsert_seed_to_catalog(jam_id, to_up)

    result["ok"] = True
    result["workspace_key"] = f"jam:{jam_id}"
    return result


@router.get("/v1/jams/{jam_id}")
def get_jam(
    jam_id: str,
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_jam_token: Optional[str] = Header(default=None, alias="X-Jam-Token"),
    token: Optional[str] = Query(default=None),
) -> dict[str, Any]:
    js = get_jam_store()
    try:
        meta = js.get_jam(jam_id)
    except Exception as e:
        raise _http_err(e) from e
    if not meta:
        raise HTTPException(status_code=404, detail="jam not found")
    tok = _token_from(
        request,
        authorization=authorization,
        x_jam_token=x_jam_token,
        body_token=token,
    )
    out = dict(meta)
    out["jam_id"] = jam_id
    out["token_ok"] = bool(tok and js.auth_jam(jam_id, tok))
    out["workspace_key"] = f"jam:{jam_id}"
    return out


@router.get("/v1/jams/{jam_id}/planes")
def list_planes(jam_id: str) -> dict[str, Any]:
    js = get_jam_store()
    try:
        planes = js.list_planes(jam_id)
    except Exception as e:
        raise _http_err(e) from e
    if js.get_jam(jam_id) is None:
        raise HTTPException(status_code=404, detail="jam not found")
    return {"jam_id": jam_id, "planes": planes}


@router.post("/v1/jams/{jam_id}/planes/{plane_id}/stream")
def stream_batch(
    jam_id: str,
    plane_id: str,
    body: StreamBatchRequest,
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_jam_token: Optional[str] = Header(default=None, alias="X-Jam-Token"),
) -> dict[str, Any]:
    token = _token_from(
        request,
        authorization=authorization,
        x_jam_token=x_jam_token,
        body_token=body.token,
    )
    if not token:
        raise HTTPException(status_code=401, detail="jam token required")
    events = _normalize_events([e.model_dump() for e in (body.events or [])])
    try:
        result = get_jam_store().append_events(jam_id, plane_id, token, events)
    except Exception as e:
        raise _http_err(e) from e
    # normalize response keys for clients/tests
    if "accepted" in result and "appended" not in result:
        result["appended"] = result["accepted"]
    result["ok"] = True
    return result


@router.get("/v1/jams/{jam_id}/events")
def events_since(
    jam_id: str,
    request: Request,
    since_id: int = Query(default=0),
    plane_id: Optional[str] = Query(default=None),
    limit: int = Query(default=200, ge=1, le=1000),
    authorization: Optional[str] = Header(default=None),
    x_jam_token: Optional[str] = Header(default=None, alias="X-Jam-Token"),
    token: Optional[str] = Query(default=None),
) -> dict[str, Any]:
    tok = _token_from(
        request,
        authorization=authorization,
        x_jam_token=x_jam_token,
        body_token=token,
    )
    js = get_jam_store()
    try:
        if tok:
            if not js.auth_jam(jam_id, tok):
                raise PermissionError("invalid jam token")
        events = js.events_since(
            jam_id, since_id=since_id, plane_id=plane_id, limit=limit
        )
    except Exception as e:
        raise _http_err(e) from e
    # store may return list or dict
    if isinstance(events, dict):
        return events
    return {
        "jam_id": jam_id,
        "events": events,
        "count": len(events),
        "since_id": since_id,
    }


@router.get("/v1/jams/{jam_id}/stream")
async def jam_sse(
    jam_id: str,
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_jam_token: Optional[str] = Header(default=None, alias="X-Jam-Token"),
    token: Optional[str] = Query(default=None),
) -> StreamingResponse:
    tok = _token_from(
        request,
        authorization=authorization,
        x_jam_token=x_jam_token,
        body_token=token,
    )
    js = get_jam_store()
    if js.get_jam(jam_id) is None:
        raise HTTPException(status_code=404, detail="jam not found")
    if tok and not js.auth_jam(jam_id, tok):
        raise HTTPException(status_code=401, detail="invalid jam token")

    bus = js.bus

    def event_gen():
        q = bus.subscribe(jam_id)
        try:
            hello = {
                "jam_id": jam_id,
                "planes": js.list_planes(jam_id),
            }
            yield f"event: hello\ndata: {json.dumps(hello)}\n\n"
            while True:
                if request is not None:
                    # cooperative cancel when client disconnects (TestClient ignores)
                    pass
                try:
                    msg = q.get(timeout=15)
                    et = msg.get("type") or "message"
                    data = msg.get("data") if isinstance(msg.get("data"), dict) else msg
                    yield f"event: {et}\ndata: {json.dumps(data, default=str)}\n\n"
                except queue.Empty:
                    yield f"event: heartbeat\ndata: {json.dumps({'ts': time.time()})}\n\n"
        finally:
            bus.unsubscribe(jam_id, q)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/v1/jams/{jam_id}/leave")
def leave_jam(
    jam_id: str,
    body: LeaveJamRequest,
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_jam_token: Optional[str] = Header(default=None, alias="X-Jam-Token"),
) -> dict[str, Any]:
    token = _token_from(
        request,
        authorization=authorization,
        x_jam_token=x_jam_token,
        body_token=body.token,
    )
    if not token:
        raise HTTPException(status_code=401, detail="jam token required")
    try:
        result = get_jam_store().leave(jam_id, body.plane_id, token)
    except Exception as e:
        raise _http_err(e) from e
    result["ok"] = True
    return result


@router.post("/v1/jams/{jam_id}/end")
def end_jam(
    jam_id: str,
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_jam_token: Optional[str] = Header(default=None, alias="X-Jam-Token"),
    token: Optional[str] = Query(default=None),
) -> dict[str, Any]:
    tok = _token_from(
        request,
        authorization=authorization,
        x_jam_token=x_jam_token,
        body_token=token,
    )
    if not tok:
        raise HTTPException(status_code=401, detail="jam token required")
    try:
        result = get_jam_store().end_jam(jam_id, tok)
    except Exception as e:
        raise _http_err(e) from e
    result["ok"] = True
    result["ended"] = True
    return result


@router.get("/v1/jams/{jam_id}/brief")
def jam_brief(
    jam_id: str,
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_jam_token: Optional[str] = Header(default=None, alias="X-Jam-Token"),
    token: Optional[str] = Query(default=None),
) -> dict[str, Any]:
    """Room + plane digests for TUI autotx inject."""
    from app.jam.digest import plane_digest, room_digest

    tok = _token_from(
        request,
        authorization=authorization,
        x_jam_token=x_jam_token,
        body_token=token,
    )
    js = get_jam_store()
    meta = js.get_jam(jam_id)
    if not meta:
        raise HTTPException(status_code=404, detail="jam not found")
    if tok and not js.auth_jam(jam_id, tok):
        raise HTTPException(status_code=401, detail="invalid jam token")

    planes = js.list_planes(jam_id)
    events = js.events_since(jam_id, since_id=0, limit=80)
    if isinstance(events, dict):
        events = events.get("events") or []

    plane_briefs = []
    for p in planes:
        pid = p.get("id") or p.get("plane_id")
        pev = [e for e in events if e.get("plane_id") == pid]
        # attach origin onto events for room digest
        for e in pev:
            e.setdefault("origin", p.get("origin"))
        dig = plane_digest(
            str(p.get("origin") or "?"),
            pev,
            headline=p.get("headline"),
        )
        # stash on plane if store supports it
        try:
            with js._lock:  # type: ignore[attr-defined]
                raw = js._planes.get(pid)  # type: ignore[attr-defined]
                if raw is not None:
                    raw["digest_md"] = dig
        except Exception:
            pass
        plane_briefs.append(
            {
                "plane_id": pid,
                "origin": p.get("origin"),
                "status": p.get("status"),
                "status_detail": p.get("status_detail"),
                "headline": p.get("headline"),
                "digest_md": dig,
            }
        )

    # refresh plane list with digests
    planes = js.list_planes(jam_id)
    for e in events:
        if not e.get("origin"):
            pl = next((p for p in planes if p.get("id") == e.get("plane_id")), None)
            if pl:
                e["origin"] = pl.get("origin")
    room = room_digest(planes, events)

    # optional: push digest card into shared feed catalog
    try:
        from app.sources.catalog import content_hash

        item = {
            "title": "jam room digest",
            "body_md": room,
            "text": room,
            "kind": "user_post",
            "source_type": "user_post",
            "workspace_key": f"jam:{jam_id}",
            "user_id": None,
            "ai_generated": True,
            "provenance": {
                "ai_generated": True,
                "jam_digest": True,
                "jam_id": jam_id,
            },
            "reason_chips": ["Jam digest", "AI"],
            "content_hash": content_hash("jam room digest", room),
            "quality_score": 0.88,
            "author": {
                "handle": "jam_digest",
                "display_name": "Jam Digest",
                "avatar_url": None,
                "verified": False,
            },
        }
        get_store().upsert_item(item)
    except Exception:
        log.exception("digest catalog upsert failed")

    return {
        "ok": True,
        "jam_id": jam_id,
        "room_digest": room,
        "planes": plane_briefs,
        "brief": room,  # alias for autotx
    }


@router.post("/v1/jams/{jam_id}/invite/post")
def invite_post(
    jam_id: str,
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_jam_token: Optional[str] = Header(default=None, alias="X-Jam-Token"),
) -> dict[str, Any]:
    """Compose invite text (+ mock post). Live X OAuth can plug in later."""
    from app.models import InvitePostRequest

    body_token = None
    override = None
    try:
        raw = request.headers.get("content-type", "")
        if "json" in raw:
            # best-effort parse
            import asyncio

            # sync path: TestClient provides body via request._body sometimes
            pass
    except Exception:
        pass

    tok = _token_from(
        request,
        authorization=authorization,
        x_jam_token=x_jam_token,
        body_token=body_token,
    )
    # also accept query token
    if not tok:
        tok = request.query_params.get("token") or request.query_params.get("t")
    if not tok:
        raise HTTPException(status_code=401, detail="jam token required")

    js = get_jam_store()
    if not js.auth_jam(jam_id, tok):
        raise HTTPException(status_code=401, detail="invalid jam token")
    meta = js.get_jam(jam_id) or {}
    settings = get_settings()
    base = settings.public_base_url.rstrip("/")
    join_url = f"{base}/j/{jam_id}?t={tok}"
    title = meta.get("title") or "code jam"
    text = (
        f"Join my Grok Build jam: {title}\n"
        f"{join_url}\n"
        f"#GrokBuild #buildinpublic"
    )
    text = redact_text(text)[:280]
    # Mock post for hackathon; wire OAuth2 later
    return {
        "ok": True,
        "mock": True,
        "text": text,
        "join_url": join_url,
        "jam_id": jam_id,
        "message": "invite composed (mock post — copy text or connect X OAuth)",
    }


@router.get("/j/{jam_id}", response_class=HTMLResponse)
def jam_landing(
    jam_id: str,
    t: Optional[str] = Query(default=None),
    token: Optional[str] = Query(default=None),
) -> HTMLResponse:
    """Live lurker page: planes + SSE + shared feed poll."""
    tok = t or token or ""
    js = get_jam_store()
    meta = js.get_jam(jam_id)
    if not meta:
        return HTMLResponse(
            f"<!doctype html><title>jam</title><body style='font:15px monospace;background:#0d1117;color:#e6edf3;padding:2rem'>"
            f"<p>No jam <code>{jam_id}</code>.</p></body>",
            status_code=404,
        )
    title = meta.get("title") or "Jam"
    status = meta.get("status") or "active"
    # Escape for JS string embedding
    jam_js = json.dumps(jam_id)
    tok_js = json.dumps(tok)
    title_js = json.dumps(title)
    html = f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Jam · {title}</title>
<style>
:root {{ --bg:#0d1117; --panel:#161b22; --text:#e6edf3; --muted:#8b949e; --accent:#58a6ff; --ok:#3fb950; --warn:#d29922; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; font:14px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace; background:var(--bg); color:var(--text); }}
header {{ padding:1rem 1.25rem; border-bottom:1px solid #30363d; display:flex; flex-wrap:wrap; gap:.75rem; align-items:baseline; }}
header h1 {{ margin:0; font-size:1.1rem; }}
header .meta {{ color:var(--muted); font-size:12px; }}
main {{ display:grid; grid-template-columns: 1fr 1.2fr; gap:0; min-height:calc(100vh - 56px); }}
@media (max-width:900px) {{ main {{ grid-template-columns:1fr; }} }}
section {{ padding:1rem 1.25rem; border-right:1px solid #30363d; }}
section h2 {{ margin:0 0 .75rem; font-size:.85rem; color:var(--muted); text-transform:uppercase; letter-spacing:.04em; }}
.plane {{ background:var(--panel); border:1px solid #30363d; border-radius:8px; padding:.65rem .8rem; margin-bottom:.5rem; }}
.plane b {{ color:var(--accent); }}
.badge {{ display:inline-block; padding:.1rem .4rem; border-radius:4px; background:#21262d; font-size:11px; color:var(--warn); }}
.badge.idle {{ color:var(--muted); }} .badge.tool {{ color:var(--warn); }} .badge.streaming {{ color:var(--ok); }}
.card {{ background:var(--panel); border:1px solid #30363d; border-radius:8px; padding:.75rem; margin-bottom:.6rem; }}
.card .t {{ font-weight:600; margin-bottom:.35rem; }}
.card .b {{ color:var(--muted); white-space:pre-wrap; max-height:8rem; overflow:auto; }}
#log {{ font-size:11px; color:var(--muted); max-height:8rem; overflow:auto; border-top:1px solid #30363d; margin-top:1rem; padding-top:.5rem; }}
.join {{ margin-top:1rem; padding:.75rem; background:#21262d; border-radius:8px; font-size:12px; word-break:break-all; }}
a {{ color:var(--accent); }}
</style></head>
<body>
<header>
  <h1>jam · <span id="title"></span></h1>
  <span class="meta">id <code id="jid"></code> · <span id="st">{status}</span> · lurker live</span>
</header>
<main>
  <section>
    <h2>Planes</h2>
    <div id="planes">loading…</div>
    <div class="join">
      <div><b>Join in Grok Build TUI</b></div>
      <div style="margin-top:.4rem">export FEEDER_BASE_URL=location.origin</div>
      <div>/feeder jam join '<span id="joinurl"></span>'</div>
    </div>
    <div id="log"></div>
  </section>
  <section>
    <h2>Shared feed</h2>
    <div id="feed">loading…</div>
  </section>
</main>
<script>
const JAM = {jam_js};
const TOK = {tok_js};
const TITLE = {title_js};
document.getElementById('title').textContent = TITLE;
document.getElementById('jid').textContent = JAM;
const join = location.origin + '/j/' + JAM + (TOK ? ('?t=' + encodeURIComponent(TOK)) : '');
document.getElementById('joinurl').textContent = join;
function log(m) {{
  const el = document.getElementById('log');
  el.textContent = new Date().toISOString().slice(11,19) + ' ' + m + '\\n' + el.textContent.slice(0,2000);
}}
function renderPlanes(planes) {{
  const root = document.getElementById('planes');
  if (!planes || !planes.length) {{ root.textContent = '(none)'; return; }}
  root.innerHTML = planes.map(p => {{
    const st = p.status || 'idle';
    const det = p.status_detail ? (':' + p.status_detail) : '';
    const hl = p.headline || p.digest_md || '';
    return '<div class="plane"><b>' + (p.origin||'?') + '</b> '
      + '<span class="badge ' + st + '">' + st + det + '</span>'
      + (hl ? ('<div style="margin-top:.35rem;color:var(--muted)">' + esc(hl) + '</div>') : '')
      + '</div>';
  }}).join('');
}}
function esc(s) {{
  return String(s).replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}})[c]);
}}
function renderFeed(items) {{
  const root = document.getElementById('feed');
  if (!items || !items.length) {{ root.textContent = '(empty — waiting for activity)'; return; }}
  root.innerHTML = items.map(it => {{
    const t = it.title || (it.author && it.author.handle) || 'post';
    const b = it.text || it.body_md || '';
    return '<div class="card"><div class="t">' + esc(t) + '</div><div class="b">' + esc(b).slice(0,500) + '</div></div>';
  }}).join('');
}}
async function refreshPlanes() {{
  try {{
    const r = await fetch('/v1/jams/' + encodeURIComponent(JAM) + '/planes');
    const d = await r.json();
    renderPlanes(d.planes || []);
  }} catch (e) {{ log('planes err ' + e); }}
}}
async function refreshFeed() {{
  try {{
    const r = await fetch('/v1/feed/query', {{
      method:'POST',
      headers:{{'Content-Type':'application/json'}},
      body: JSON.stringify({{ jam_id: JAM, limit: 8, context: {{ recent_prompts: ['jam lurker'] }} }})
    }});
    const d = await r.json();
    renderFeed(d.items || []);
  }} catch (e) {{ log('feed err ' + e); }}
}}
function connectSSE() {{
  const q = TOK ? ('?token=' + encodeURIComponent(TOK)) : '';
  const es = new EventSource('/v1/jams/' + encodeURIComponent(JAM) + '/stream' + q);
  es.addEventListener('hello', e => {{ log('sse hello'); try {{ const d=JSON.parse(e.data); renderPlanes(d.planes||[]); }} catch(_){{}} }});
  es.addEventListener('plane_status', e => {{ log('plane_status'); refreshPlanes(); }});
  es.addEventListener('plane', e => {{ log('plane'); refreshPlanes(); }});
  es.addEventListener('stream_event', e => {{ log('stream_event'); refreshPlanes(); refreshFeed(); }});
  es.addEventListener('digest', e => {{ log('digest'); refreshFeed(); }});
  es.addEventListener('heartbeat', () => {{}});
  es.onerror = () => log('sse reconnecting…');
}}
refreshPlanes(); refreshFeed(); connectSSE();
setInterval(refreshFeed, 20000);
setInterval(refreshPlanes, 15000);
</script>
</body></html>"""
    return HTMLResponse(html)
