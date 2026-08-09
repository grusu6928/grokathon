"""HTTP API tests for jam multiplayer."""

from __future__ import annotations

import os

import pytest

os.environ["FEEDER_FIXTURE_MODE"] = "1"

from fastapi.testclient import TestClient

from app.jam.store import reset_jam_store
from app.main import app


@pytest.fixture(autouse=True)
def _reset():
    reset_jam_store()
    yield
    reset_jam_store()


@pytest.fixture
def client():
    return TestClient(app)


def test_jam_lifecycle(client: TestClient):
    r = client.post(
        "/v1/jams",
        json={
            "title": "demo",
            "origin": "alice",
            "seed": {
                "work_context": {"recent_prompts": ["fix jam stream"]},
                "items": [
                    {
                        "id": "seed-1",
                        "title": "Alice was here",
                        "text": "personal slate promoted",
                        "kind": "user_post",
                    }
                ],
            },
        },
    )
    assert r.status_code == 200, r.text
    data = r.json()
    jam_id = data["jam_id"]
    token = data["token"]
    alice_plane = data["plane_id"]
    assert "join_url" in data
    assert data["workspace"]["mode"] == "docker_volume"

    r = client.post(
        f"/v1/jams/{jam_id}/join",
        headers={"X-Jam-Token": token},
        json={
            "origin": "bob",
            "token": token,
            "seed": {
                "items": [
                    {
                        "id": "seed-2",
                        "title": "Bob seed",
                        "text": "from bob",
                        "kind": "user_post",
                    }
                ]
            },
        },
    )
    assert r.status_code == 200, r.text
    bob_plane = r.json()["plane_id"]
    assert bob_plane != alice_plane

    r = client.post(
        f"/v1/jams/{jam_id}/planes/{alice_plane}/stream",
        headers={"X-Jam-Token": token},
        json={
            "events": [
                {
                    "kind": "tool_call",
                    "title": "rg multiplayer",
                    "tool": {"name": "grep", "status": "in_progress"},
                }
            ]
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("appended") == 1 or body.get("accepted") == 1
    assert body["plane"]["status"] == "tool"

    r = client.get(f"/v1/jams/{jam_id}/planes")
    assert r.status_code == 200
    planes = {p["origin"]: p for p in r.json()["planes"]}
    assert planes["alice"]["status"] == "tool"
    assert planes["bob"]["status"] in ("idle", "connecting")

    r = client.get(f"/v1/jams/{jam_id}/events", headers={"X-Jam-Token": token})
    assert r.status_code == 200
    assert r.json()["count"] >= 1

    r = client.post(
        "/v1/feed/query",
        json={
            "user_id": "alice",
            "jam_id": jam_id,
            "limit": 5,
            "context": {"recent_prompts": ["multiplayer jam"]},
        },
    )
    assert r.status_code == 200, r.text
    fq = r.json()
    assert "jam" in fq["meta"]["sources_used"] or fq["items"] is not None

    r = client.post(
        f"/v1/jams/{jam_id}/leave",
        headers={"X-Jam-Token": token},
        json={"plane_id": bob_plane, "token": token},
    )
    assert r.status_code == 200

    r = client.post(f"/v1/jams/{jam_id}/end", headers={"X-Jam-Token": token})
    assert r.status_code == 200
    assert r.json().get("ended") is True


def test_health(client: TestClient):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_landing(client: TestClient):
    r = client.post("/v1/jams", json={"origin": "h", "title": "x"})
    assert r.status_code == 200, r.text
    jam_id = r.json()["jam_id"]
    token = r.json()["token"]
    page = client.get(f"/j/{jam_id}?t={token}")
    assert page.status_code == 200
    assert jam_id in page.text


def test_brief_and_invite(client: TestClient):
    r = client.post(
        "/v1/jams",
        json={"origin": "alice", "title": "digest me"},
    )
    assert r.status_code == 200, r.text
    jam_id = r.json()["jam_id"]
    token = r.json()["token"]
    plane = r.json()["plane_id"]

    client.post(
        f"/v1/jams/{jam_id}/planes/{plane}/stream",
        headers={"X-Jam-Token": token},
        json={
            "events": [
                {"kind": "user_message", "text": "wiring jam digests"},
                {
                    "kind": "tool_call",
                    "tool": {"name": "grep", "status": "in_progress"},
                },
            ]
        },
    )

    r = client.get(
        f"/v1/jams/{jam_id}/brief",
        headers={"X-Jam-Token": token},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("room_digest") or body.get("brief")
    assert body.get("planes")

    r = client.post(
        f"/v1/jams/{jam_id}/invite/post",
        headers={"X-Jam-Token": token},
    )
    assert r.status_code == 200, r.text
    inv = r.json()
    assert inv.get("join_url")
    assert inv.get("text")
    assert inv.get("mock") is True
