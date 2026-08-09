"""Unit tests for in-memory JamStore (canonical API)."""

from __future__ import annotations

import pytest

from app.jam.store import JamStore, reset_jam_store


@pytest.fixture
def store() -> JamStore:
    return JamStore()


@pytest.fixture(autouse=True)
def _reset_singleton():
    reset_jam_store()
    yield
    reset_jam_store()


BASE = "http://127.0.0.1:8787"


def test_create_jam_shape(store: JamStore):
    out = store.create_jam(
        title="Hack night",
        host_origin="alice",
        display_name="Alice",
        local_session_id="sess-a",
        seed={"items": [{"id": "f1", "title": "seed A", "text": "hello"}]},
        public_base_url=BASE,
    )
    assert out["jam_id"].startswith("jam_")
    assert out["plane_id"].startswith("plane_")
    assert out["token"]
    assert out["join_url"] == f"{BASE}/j/{out['jam_id']}?t={out['token']}"
    assert out["workspace"]["mode"] == "docker_volume"
    assert out["workspace_key"] == f"jam:{out['jam_id']}"
    assert out["host_plane"]["role"] == "host"
    assert out["host_plane"]["origin"] == "alice"


def test_join_stream_end(store: JamStore):
    created = store.create_jam(
        title="t",
        host_origin="alice",
        display_name=None,
        local_session_id=None,
        seed=None,
        public_base_url=BASE,
    )
    jam_id, token, host_plane = created["jam_id"], created["token"], created["plane_id"]

    joined = store.join_jam(
        jam_id,
        token,
        origin="bob",
        display_name="Bob",
        local_session_id=None,
        seed={"items": [{"id": "b1", "title": "bob seed"}]},
    )
    assert joined["plane_id"] != host_plane
    assert len(joined["planes"]) == 2

    store.promote_seed_items(jam_id, joined["plane_id"], [{"id": "b1", "title": "bob seed"}])
    assert len(store.snapshot_feed_hint(jam_id)) >= 1

    res = store.append_events(
        jam_id,
        host_plane,
        token,
        [
            {
                "kind": "tool_call",
                "title": "rg feeder",
                "payload": {"tool": {"name": "grep", "status": "in_progress"}},
            }
        ],
    )
    assert res["appended"] == 1
    assert res["status"] == "tool"
    assert res["status_detail"] == "grep"
    assert res["plane"]["status"] == "tool"

    evs = store.events_since(jam_id, since_id=0)
    assert isinstance(evs, list)
    assert len(evs) == 1

    store.leave(jam_id, joined["plane_id"], token)
    bob = next(p for p in store.list_planes(jam_id) if p["origin"] == "bob")
    assert bob["status"] == "offline"

    ended = store.end_jam(jam_id, token)
    assert ended["status"] == "ended"
    meta = store.get_jam(jam_id)
    assert meta is not None
    assert meta["ended"] is True


def test_auth_rejects_bad_token(store: JamStore):
    c = store.create_jam(
        title="x",
        host_origin="h",
        display_name=None,
        local_session_id=None,
        seed=None,
        public_base_url=BASE,
    )
    assert store.auth_jam(c["jam_id"], c["token"]) is True
    assert store.auth_jam(c["jam_id"], "nope") is False
