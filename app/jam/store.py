"""In-memory Jam multiplayer store.

Primary implementation for tests and fixture mode. Optional Postgres
persistence can be layered later; schema lives in migrations_0002_jams.sql.

Redaction is the caller's responsibility — this store stores events as given.
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from typing import Any

from app.jam.bus import JamBus
from app.jam.status import derive_status
from app.jam.tokens import hash_token, new_id, new_token

log = logging.getLogger("feeder.jam")


class JamStore:
    """Thread-safe in-memory jam / plane / stream-event store."""

    def __init__(self, bus: JamBus | None = None) -> None:
        self._lock = threading.RLock()
        self.bus = bus or JamBus()
        self._jams: dict[str, dict[str, Any]] = {}
        self._planes: dict[str, dict[str, Any]] = {}  # plane_id -> plane
        self._planes_by_jam: dict[str, list[str]] = {}  # jam_id -> [plane_id]
        self._events: list[dict[str, Any]] = []  # global ordered with monotonic id
        self._event_id_seq = 0

    # ── helpers ──────────────────────────────────────────────────────────

    def _workspace_for(self, jam_id: str) -> dict[str, Any]:
        """Shared workspace contract for MVP multiplayer.

        Modes:
        - docker_volume: named volume members can mount (same host / tunnel)
        - bind_hint: host path when JAM_WORKSPACE_ROOT is set
        """
        import os

        root = (os.environ.get("JAM_WORKSPACE_ROOT") or "").strip()
        vol = f"jam-{jam_id}"
        ws: dict[str, Any] = {
            "key": f"jam:{jam_id}",
            "mode": "docker_volume",
            "volume": vol,
            "mount_hint": "/workspace",
            "docker_run": (
                f"docker run --rm -it -v {vol}:/workspace "
                f"-w /workspace alpine:3.20 sh"
            ),
            "instructions": (
                "Host: create/share the volume or bind a git checkout. "
                "Peers: mount the same volume or clone the same repo branch. "
                "Feed/planes sync via feeder; files sync via this workspace."
            ),
        }
        if root:
            path = f"{root.rstrip('/')}/{jam_id}"
            ws["mode"] = "bind_path"
            ws["host_path"] = path
            ws["bind_hint"] = path
            ws["docker_run"] = (
                f"docker run --rm -it -v {path}:/workspace "
                f"-w /workspace alpine:3.20 sh"
            )
            ws["mkdir"] = f"mkdir -p {path} && cd {path}"
        return ws

    def _persist(self, jam_id: str) -> None:
        """Best-effort durable snapshot (no-op without Postgres)."""
        try:
            from app.jam.persist import save_jam_snapshot

            with self._lock:
                jam = self._jams.get(jam_id)
                if not jam:
                    return
                plane_ids = list(self._planes_by_jam.get(jam_id) or [])
                planes = {
                    pid: copy.deepcopy(self._planes[pid])
                    for pid in plane_ids
                    if pid in self._planes
                }
                events = [
                    copy.deepcopy(e)
                    for e in self._events
                    if e.get("jam_id") == jam_id
                ][-500:]
                # token is not stored on jam dict — only hash; keep hash
                token_hash = jam.get("token_hash") or ""
                payload = {
                    "jam": copy.deepcopy(jam),
                    "planes": planes,
                    "planes_order": plane_ids,
                    "events": events,
                    "event_id_seq": self._event_id_seq,
                }
                # stash plaintext token only in memory; never in PG payload
                payload["jam"].pop("token", None)
            save_jam_snapshot(
                jam_id,
                token_hash,
                payload,
                status=str(jam.get("status") or "active"),
            )
        except Exception as e:
            log.warning("persist jam %s: %s", jam_id, e)

    def _hydrate_from_disk(self, jam_id: str) -> bool:
        """Load jam from durable store into memory if missing."""
        if jam_id in self._jams:
            return True
        try:
            from app.jam.persist import load_jam_snapshot

            snap = load_jam_snapshot(jam_id)
            if not snap:
                return False
            payload = snap.get("payload") or {}
            jam = payload.get("jam")
            if not isinstance(jam, dict):
                return False
            jam["token_hash"] = snap.get("token_hash") or jam.get("token_hash")
            jam["status"] = snap.get("status") or jam.get("status") or "active"
            planes = payload.get("planes") or {}
            order = payload.get("planes_order") or list(planes.keys())
            events = payload.get("events") or []
            with self._lock:
                self._jams[jam_id] = jam
                self._planes_by_jam[jam_id] = list(order)
                for pid, p in planes.items():
                    if isinstance(p, dict):
                        self._planes[pid] = p
                # merge events (avoid id collisions by bumping seq)
                max_eid = self._event_id_seq
                for e in events:
                    if not isinstance(e, dict):
                        continue
                    eid = int(e.get("id") or 0)
                    max_eid = max(max_eid, eid)
                    self._events.append(e)
                self._event_id_seq = max(
                    max_eid, int(payload.get("event_id_seq") or 0)
                )
            log.info("hydrated jam %s from durable store (%d events)", jam_id, len(events))
            return True
        except Exception as e:
            log.warning("hydrate jam %s failed: %s", jam_id, e)
            return False

    def _public_plane(self, plane: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": plane["id"],
            "jam_id": plane["jam_id"],
            "origin": plane["origin"],
            "display_name": plane.get("display_name"),
            "role": plane["role"],
            "local_session_id": plane.get("local_session_id"),
            "status": plane.get("status") or "connecting",
            "status_detail": plane.get("status_detail"),
            "headline": plane.get("headline"),
            "digest_md": plane.get("digest_md"),
            "last_seq": int(plane.get("last_seq") or 0),
            "last_event_at": plane.get("last_event_at"),
            "connected_at": plane.get("connected_at"),
            "seed_json": copy.deepcopy(plane.get("seed_json") or {}),
        }

    def _public_jam(self, jam: dict[str, Any], *, include_planes: bool = True) -> dict[str, Any]:
        status = jam.get("status") or "active"
        out: dict[str, Any] = {
            "id": jam["id"],
            "jam_id": jam["id"],
            "host_plane_id": jam.get("host_plane_id"),
            "title": jam.get("title"),
            "status": status,
            "ended": status == "ended",
            "workspace": copy.deepcopy(jam.get("workspace_json") or {}),
            "workspace_json": copy.deepcopy(jam.get("workspace_json") or {}),
            "workspace_key": f"jam:{jam['id']}",
            "created_at": jam.get("created_at"),
            "expires_at": jam.get("expires_at"),
            "ended_at": jam.get("ended_at"),
        }
        if include_planes:
            out["planes"] = self.list_planes(jam["id"])
        return out

    def _auth(self, jam_id: str, token: str) -> dict[str, Any] | None:
        jam = self._jams.get(jam_id)
        if not jam:
            return None
        if jam.get("token_hash") != hash_token(token):
            return None
        return jam

    def _get_plane_locked(self, jam_id: str, plane_id: str) -> dict[str, Any] | None:
        plane = self._planes.get(plane_id)
        if not plane or plane.get("jam_id") != jam_id:
            return None
        return plane

    # ── public API ───────────────────────────────────────────────────────

    def create_jam(
        self,
        *,
        title: str,
        host_origin: str,
        display_name: str | None,
        local_session_id: str | None,
        seed: dict | None,
        public_base_url: str,
    ) -> dict:
        with self._lock:
            jam_id = new_id("jam_")
            plane_id = new_id("plane_")
            token = new_token()
            now = time.time()
            workspace = self._workspace_for(jam_id)

            host_plane: dict[str, Any] = {
                "id": plane_id,
                "jam_id": jam_id,
                "origin": host_origin,
                "display_name": display_name or host_origin,
                "role": "host",
                "local_session_id": local_session_id,
                "status": "idle",
                "status_detail": None,
                "headline": None,
                "digest_md": None,
                "last_seq": 0,
                "last_event_at": now,
                "connected_at": now,
                "seed_json": copy.deepcopy(seed) if seed else {},
            }

            jam: dict[str, Any] = {
                "id": jam_id,
                "host_plane_id": plane_id,
                "token_hash": hash_token(token),
                "title": title or "Jam",
                "status": "active",
                "workspace_json": workspace,
                "created_at": now,
                "expires_at": None,
                "ended_at": None,
            }

            self._jams[jam_id] = jam
            self._planes[plane_id] = host_plane
            self._planes_by_jam[jam_id] = [plane_id]

            base = (public_base_url or "").rstrip("/")
            join_url = f"{base}/j/{jam_id}?t={token}"

            result = {
                "ok": True,
                "jam_id": jam_id,
                "token": token,
                "join_url": join_url,
                "plane_id": plane_id,
                "workspace": copy.deepcopy(workspace),
                "workspace_key": f"jam:{jam_id}",
                "host_plane": self._public_plane(host_plane),
                "planes": [self._public_plane(host_plane)],
                "title": title or "Jam",
            }

        self.bus.publish(
            jam_id,
            "jam_created",
            {"jam_id": jam_id, "plane_id": plane_id, "title": title or "Jam"},
        )
        self._persist(jam_id)
        return result

    def join_jam(
        self,
        jam_id: str,
        token: str,
        *,
        origin: str,
        display_name: str | None,
        local_session_id: str | None,
        seed: dict | None,
    ) -> dict:
        with self._lock:
            jam = self._auth(jam_id, token)
            if jam is None:
                raise PermissionError("invalid jam or token")
            if jam.get("status") == "ended":
                raise RuntimeError("jam has ended")

            # Rejoin same origin → return existing plane
            for pid in self._planes_by_jam.get(jam_id, []):
                p = self._planes.get(pid)
                if p and p.get("origin") == origin:
                    if seed:
                        existing_seed = dict(p.get("seed_json") or {})
                        existing_seed.update(seed)
                        p["seed_json"] = existing_seed
                    if display_name:
                        p["display_name"] = display_name
                    if local_session_id:
                        p["local_session_id"] = local_session_id
                    if p.get("status") == "offline":
                        p["status"] = "connecting"
                    plane_out = self._public_plane(p)
                    result = {
                        "jam_id": jam_id,
                        "plane_id": p["id"],
                        "role": p["role"],
                        "workspace": copy.deepcopy(jam.get("workspace_json") or {}),
                        "plane": plane_out,
                        "planes": self.list_planes(jam_id),
                        "rejoined": True,
                    }
                    break
            else:
                plane_id = new_id("plane_")
                now = time.time()
                member: dict[str, Any] = {
                    "id": plane_id,
                    "jam_id": jam_id,
                    "origin": origin,
                    "display_name": display_name or origin,
                    "role": "member",
                    "local_session_id": local_session_id,
                    "status": "connecting",
                    "status_detail": None,
                    "headline": None,
                    "digest_md": None,
                    "last_seq": 0,
                    "last_event_at": None,
                    "connected_at": now,
                    "seed_json": copy.deepcopy(seed) if seed else {},
                }
                self._planes[plane_id] = member
                self._planes_by_jam.setdefault(jam_id, []).append(plane_id)
                plane_out = self._public_plane(member)
                result = {
                    "jam_id": jam_id,
                    "plane_id": plane_id,
                    "role": "member",
                    "workspace": copy.deepcopy(jam.get("workspace_json") or {}),
                    "plane": plane_out,
                    "planes": self.list_planes(jam_id),
                    "rejoined": False,
                }

        self.bus.publish(
            jam_id,
            "plane_joined",
            {
                "jam_id": jam_id,
                "plane_id": result["plane_id"],
                "origin": origin,
                "role": result["role"],
                "rejoined": result.get("rejoined", False),
            },
        )
        self._persist(jam_id)
        return result

    def get_jam(self, jam_id: str) -> dict | None:
        if jam_id not in self._jams:
            self._hydrate_from_disk(jam_id)
        with self._lock:
            jam = self._jams.get(jam_id)
            if not jam:
                return None
            return self._public_jam(jam, include_planes=True)

    def list_planes(self, jam_id: str) -> list[dict]:
        with self._lock:
            ids = list(self._planes_by_jam.get(jam_id) or [])
            out = []
            for pid in ids:
                p = self._planes.get(pid)
                if p:
                    out.append(self._public_plane(p))
            return out

    def auth_jam(self, jam_id: str, token: str) -> bool:
        if jam_id not in self._jams:
            self._hydrate_from_disk(jam_id)
        with self._lock:
            return self._auth(jam_id, token) is not None

    def get_plane(self, jam_id: str, plane_id: str) -> dict | None:
        with self._lock:
            plane = self._get_plane_locked(jam_id, plane_id)
            if not plane:
                return None
            return self._public_plane(plane)

    def append_events(
        self,
        jam_id: str,
        plane_id: str,
        token: str,
        events: list[dict],
    ) -> dict:
        if jam_id not in self._jams:
            self._hydrate_from_disk(jam_id)
        with self._lock:
            jam = self._auth(jam_id, token)
            if jam is None:
                raise PermissionError("invalid jam or token")
            if jam.get("status") == "ended":
                raise RuntimeError("jam has ended")

            plane = self._get_plane_locked(jam_id, plane_id)
            if plane is None:
                raise KeyError(f"plane not found: {plane_id}")

            accepted = 0
            last_seq = int(plane.get("last_seq") or 0)
            status = plane.get("status") or "idle"
            status_detail = plane.get("status_detail")
            headline = plane.get("headline")
            published: list[dict[str, Any]] = []

            for raw in events or []:
                if not isinstance(raw, dict):
                    continue
                kind = raw.get("kind") or raw.get("type") or "unknown"
                payload = raw.get("payload")
                if payload is None:
                    payload = {
                        k: v
                        for k, v in raw.items()
                        if k
                        not in (
                            "kind",
                            "type",
                            "seq",
                            "ts",
                            "title",
                            "text",
                            "content_hash",
                            "id",
                        )
                    }

                client_seq = raw.get("seq")
                if client_seq is not None:
                    try:
                        client_seq = int(client_seq)
                    except (TypeError, ValueError):
                        client_seq = None

                if client_seq is not None:
                    if client_seq <= last_seq:
                        # duplicate / already applied — skip
                        continue
                    seq = client_seq
                else:
                    seq = last_seq + 1

                ts = raw.get("ts")
                if ts is None:
                    ts = time.time()
                else:
                    try:
                        ts = float(ts)
                    except (TypeError, ValueError):
                        ts = time.time()

                self._event_id_seq += 1
                eid = self._event_id_seq

                title = raw.get("title")
                text = raw.get("text")
                if text is None and isinstance(payload, dict):
                    t = payload.get("text")
                    if isinstance(t, str):
                        text = t

                event_row: dict[str, Any] = {
                    "id": eid,
                    "jam_id": jam_id,
                    "plane_id": plane_id,
                    "origin": plane.get("origin"),
                    "seq": seq,
                    "ts": ts,
                    "kind": kind,
                    "title": title,
                    "text": text,
                    "payload": copy.deepcopy(payload) if isinstance(payload, dict) else {},
                    "content_hash": raw.get("content_hash"),
                }
                self._events.append(event_row)
                published.append(event_row)

                last_seq = max(last_seq, seq)
                new_status, detail, hl = derive_status(
                    str(kind),
                    payload if isinstance(payload, dict) else None,
                    prev_status=status,
                )
                status = new_status
                if detail is not None:
                    status_detail = detail
                elif new_status != "tool":
                    status_detail = None
                if hl is not None:
                    headline = hl

                accepted += 1

            plane["last_seq"] = last_seq
            plane["status"] = status
            plane["status_detail"] = status_detail
            plane["headline"] = headline
            if accepted:
                plane["last_event_at"] = time.time()

            plane_snap = self._public_plane(plane)
            result = {
                "ok": True,
                "accepted": accepted,
                "appended": accepted,
                "last_seq": last_seq,
                "status": status,
                "status_detail": status_detail,
                "headline": headline,
                "plane": plane_snap,
                "planes": self.list_planes(jam_id),
                "events": copy.deepcopy(published),
            }

        for ev in published:
            self.bus.publish(
                jam_id,
                "stream_event",
                {
                    "jam_id": jam_id,
                    "plane_id": plane_id,
                    "event": ev,
                    "status": status,
                },
            )
        if accepted:
            self.bus.publish(
                jam_id,
                "plane_status",
                {
                    "jam_id": jam_id,
                    "plane_id": plane_id,
                    "status": status,
                    "status_detail": status_detail,
                    "headline": headline,
                    "last_seq": last_seq,
                },
            )
            self._persist(jam_id)
            # Materialize high-signal stream events into the shared jam feed
            try:
                self._emit_activity_cards(jam_id, plane_snap, published)
            except Exception:
                log.exception("activity cards failed")
            # fire-and-forget digest refresh every few events
            try:
                n_ev = sum(1 for e in self._events if e.get("jam_id") == jam_id)
                if n_ev > 0 and n_ev % 5 == 0:
                    import threading

                    def _dig() -> None:
                        try:
                            from app.jam.digest import room_digest, plane_digest
                            from app.db import get_store
                            from app.sources.catalog import content_hash

                            planes = self.list_planes(jam_id)
                            events = self.events_since(jam_id, since_id=0, limit=40)
                            if isinstance(events, dict):
                                events = events.get("events") or []
                            for p in planes:
                                pid = p.get("id")
                                pev = [e for e in events if e.get("plane_id") == pid]
                                dig = plane_digest(
                                    str(p.get("origin") or "?"),
                                    pev,
                                    headline=p.get("headline"),
                                )
                                with self._lock:
                                    raw = self._planes.get(pid or "")
                                    if raw is not None:
                                        raw["digest_md"] = dig
                            room = room_digest(planes, events)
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
                                "content_hash": content_hash(
                                    f"jam room digest {n_ev}", room
                                ),
                                "quality_score": 0.9,
                                "author": {
                                    "handle": "jam_digest",
                                    "display_name": "Jam Digest",
                                    "avatar_url": None,
                                    "verified": False,
                                },
                            }
                            get_store().upsert_item(item)
                            self.bus.publish(
                                jam_id, "digest", {"jam_id": jam_id, "brief": room}
                            )
                            self._persist(jam_id)
                        except Exception:
                            log.exception("async digest failed")

                    threading.Thread(
                        target=_dig, name=f"jam-digest-{jam_id[:8]}", daemon=True
                    ).start()
            except Exception:
                pass
        return result

    def events_since(
        self,
        jam_id: str,
        *,
        since_id: int = 0,
        plane_id: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        with self._lock:
            if jam_id not in self._jams:
                return []
            out: list[dict] = []
            for ev in self._events:
                if ev.get("jam_id") != jam_id:
                    continue
                if int(ev.get("id") or 0) <= int(since_id or 0):
                    continue
                if plane_id is not None and ev.get("plane_id") != plane_id:
                    continue
                out.append(copy.deepcopy(ev))
                if len(out) >= max(1, int(limit)):
                    break
            return out

    def leave(self, jam_id: str, plane_id: str, token: str) -> dict:
        if jam_id not in self._jams:
            self._hydrate_from_disk(jam_id)
        with self._lock:
            jam = self._auth(jam_id, token)
            if jam is None:
                raise PermissionError("invalid jam or token")
            plane = self._get_plane_locked(jam_id, plane_id)
            if plane is None:
                raise KeyError(f"plane not found: {plane_id}")
            plane["status"] = "offline"
            plane["status_detail"] = None
            plane["last_event_at"] = time.time()
            result = {
                "jam_id": jam_id,
                "plane_id": plane_id,
                "status": "offline",
            }

        self.bus.publish(jam_id, "plane_left", result)
        self._persist(jam_id)
        return result

    def end_jam(self, jam_id: str, token: str) -> dict:
        if jam_id not in self._jams:
            self._hydrate_from_disk(jam_id)
        with self._lock:
            jam = self._auth(jam_id, token)
            if jam is None:
                raise PermissionError("invalid jam or token")
            jam["status"] = "ended"
            jam["ended_at"] = time.time()
            offline_ids: list[str] = []
            for pid in list(self._planes_by_jam.get(jam_id) or []):
                p = self._planes.get(pid)
                if p:
                    p["status"] = "offline"
                    p["status_detail"] = None
                    offline_ids.append(pid)
            result = {
                "jam_id": jam_id,
                "status": "ended",
                "planes_offline": offline_ids,
            }

        self.bus.publish(jam_id, "jam_ended", result)
        self._persist(jam_id)
        return result

    def _emit_activity_cards(
        self,
        jam_id: str,
        plane: dict[str, Any],
        events: list[dict[str, Any]],
    ) -> None:
        """Turn stream events into shared feed cards so the jam feed moves live."""
        from app.db import get_store
        from app.sources.catalog import content_hash
        import uuid

        origin = str(plane.get("origin") or "member")
        store = get_store()
        for ev in events:
            kind = str(ev.get("kind") or "")
            if kind in (
                "heartbeat",
                "ping",
                "agent_thought_chunk",
                "agent_message_chunk",
            ):
                # skip noise / token firehose
                if kind == "agent_message_chunk":
                    # only promote longer chunks
                    body = str(ev.get("text") or "")
                    if len(body) < 80:
                        continue
                else:
                    continue
            title = ev.get("title") or kind
            text = ev.get("text") or ""
            tool = (ev.get("payload") or {}).get("tool") if isinstance(ev.get("payload"), dict) else None
            if isinstance(tool, dict) and tool.get("name"):
                title = f"{origin} · tool:{tool.get('name')}"
                text = text or str(ev.get("title") or tool.get("status") or "")
            elif kind in ("user_message", "user_message_chunk", "prompt"):
                title = f"{origin} · prompt"
                text = text or str(ev.get("title") or "")
            else:
                title = f"{origin} · {kind}"
            body = (text or title)[:800]
            title_s = str(title)[:160]
            # stable-ish hash per event id
            eid = ev.get("id") or ev.get("seq") or uuid.uuid4().hex
            ch = content_hash(f"jam-act-{jam_id}-{eid}", body)
            item = {
                "id": str(uuid.uuid4()),
                "title": title_s,
                "body_md": body,
                "text": body,
                "kind": "user_post",
                "source_type": "user_post",
                "workspace_key": f"jam:{jam_id}",
                "user_id": None,
                "ai_generated": False,
                "quality_score": 0.82,
                "content_hash": ch,
                "reason_chips": ["Jam activity", origin],
                "provenance": {
                    "ai_generated": False,
                    "jam_activity": True,
                    "jam_id": jam_id,
                    "plane_id": plane.get("id"),
                    "origin": origin,
                    "event_kind": kind,
                    "event_id": eid,
                },
                "author": {
                    "handle": origin.replace(" ", "_")[:24],
                    "display_name": origin,
                    "avatar_url": None,
                    "verified": False,
                },
                "feed": {
                    "workspace_key": f"jam:{jam_id}",
                    "reason_chips": ["Jam activity", origin],
                },
            }
            try:
                store.upsert_item(item)
            except Exception:
                log.exception("upsert activity card")

    def list_jams(self, *, include_ended: bool = False, limit: int = 30) -> list[dict]:
        """List jams currently in memory (+ durable active if available)."""
        out: list[dict] = []
        seen: set[str] = set()
        with self._lock:
            for jid, jam in self._jams.items():
                if not include_ended and jam.get("status") == "ended":
                    continue
                seen.add(jid)
                out.append(self._public_jam(jam, include_planes=True))
        try:
            from app.jam.persist import list_active_jam_ids

            for jid in list_active_jam_ids(limit=limit):
                if jid in seen:
                    continue
                if self._hydrate_from_disk(jid):
                    meta = self.get_jam(jid)
                    if meta and (include_ended or not meta.get("ended")):
                        out.append(meta)
        except Exception:
            pass
        out.sort(key=lambda j: float(j.get("created_at") or 0), reverse=True)
        return out[:limit]

    def promote_seed_items(
        self,
        jam_id: str,
        plane_id: str,
        items: list[dict],
    ) -> int:
        """Stash seed feed items on the plane; return count added."""
        with self._lock:
            plane = self._get_plane_locked(jam_id, plane_id)
            if plane is None:
                raise KeyError(f"plane not found: {plane_id}")
            seed = dict(plane.get("seed_json") or {})
            existing = list(seed.get("items") or [])
            seen = {
                it.get("id")
                for it in existing
                if isinstance(it, dict) and it.get("id")
            }
            added = 0
            for it in items or []:
                if not isinstance(it, dict):
                    continue
                iid = it.get("id")
                if iid and iid in seen:
                    continue
                existing.append(copy.deepcopy(it))
                if iid:
                    seen.add(iid)
                added += 1
            seed["items"] = existing
            plane["seed_json"] = seed
            return added

    def snapshot_feed_hint(self, jam_id: str) -> list[dict]:
        """Merge seed items from all planes for bootstrap (feed-like dicts)."""
        with self._lock:
            if jam_id not in self._jams:
                return []
            merged: list[dict] = []
            seen: set[str] = set()
            for pid in self._planes_by_jam.get(jam_id) or []:
                p = self._planes.get(pid)
                if not p:
                    continue
                seed = p.get("seed_json") or {}
                items = seed.get("items") if isinstance(seed, dict) else None
                if not isinstance(items, list):
                    if isinstance(seed, dict) and seed.get("id"):
                        items = [seed]
                    else:
                        continue
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    iid = it.get("id")
                    key = str(iid) if iid else None
                    if key and key in seen:
                        continue
                    if key:
                        seen.add(key)
                    row = copy.deepcopy(it)
                    row.setdefault("_plane_id", pid)
                    row.setdefault("_origin", p.get("origin"))
                    merged.append(row)
            return merged


# ── singleton ────────────────────────────────────────────────────────────

_store: JamStore | None = None
_store_lock = threading.Lock()


def get_jam_store() -> JamStore:
    global _store
    with _store_lock:
        if _store is None:
            try:
                from app.jam.persist import ensure_runtime_table

                ensure_runtime_table()
            except Exception:
                pass
            _store = JamStore()
        return _store


def reset_jam_store() -> None:
    """Test helper — drop the process singleton."""
    global _store
    with _store_lock:
        _store = None
