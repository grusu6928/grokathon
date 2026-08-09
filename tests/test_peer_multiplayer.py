"""Peer multiplayer: triggered_by provenance + mixer peer boost."""

from __future__ import annotations

from app.mixer import merge_and_score
from app.synth.generate_post import generate_post


def test_generate_post_stamps_triggered_by(monkeypatch):
    monkeypatch.setenv("FEEDER_FIXTURE_MODE", "1")
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    post = generate_post(["oauth refresh"], triggered_by="alice")
    assert post is not None
    assert post.get("user_id") is None  # shared wall
    assert post["provenance"].get("triggered_by") == "alice"
    assert post["source_type"] == "synthetic_post"
    assert "AI" in (post.get("reason_chips") or [])


def test_peer_synth_boosted_over_unrelated():
    peer = {
        "id": "1",
        "source_type": "synthetic_post",
        "title": "oauth refresh token tips",
        "body_md": "oauth refresh token expiry",
        "provenance": {"ai_generated": True, "triggered_by": "alice"},
        "reason_chips": ["AI"],
        "author": {"handle": "shipyard_dev"},
    }
    other = {
        "id": "2",
        "source_type": "synthetic_post",
        "title": "unrelated cooking recipe",
        "body_md": "pasta carbonara",
        "provenance": {"ai_generated": True, "triggered_by": "alice"},
        "reason_chips": ["AI"],
        "author": {"handle": "x"},
    }
    out = merge_and_score(
        [peer, other],
        query_text="oauth refresh token",
        viewer_id="bob",
    )
    assert out[0]["id"] == "1"
    assert "Peer AI" in (out[0].get("reason_chips") or [])


def test_self_synth_no_peer_chip():
    item = {
        "id": "1",
        "source_type": "synthetic_post",
        "title": "oauth refresh",
        "body_md": "oauth refresh",
        "provenance": {"triggered_by": "bob"},
        "reason_chips": ["AI"],
        "author": {"handle": "a"},
    }
    out = merge_and_score([item], query_text="oauth refresh", viewer_id="bob")
    assert "Peer AI" not in (out[0].get("reason_chips") or [])


def test_peer_chip_on_title_match_despite_long_body():
    """Long synth bodies dilute Jaccard; title/topic match must still mark Peer AI."""
    item = {
        "id": "1",
        "source_type": "synthetic_post",
        "kind": "synthetic_post",
        "title": "Hot take on «oauth refresh token»:",
        "body_md": (
            "Most teams debug symptoms. Write down the failing signal first, "
            "bisect the last green commit, then change one variable. " * 8
        ),
        "topic_key": "oauth-refresh-token",
        "provenance": {"ai_generated": True, "triggered_by": "alice"},
        "reason_chips": ["AI", "Imagine"],
        "author": {"handle": "shipyard_dev"},
    }
    out = merge_and_score(
        [item],
        query_text="oauth refresh token expiry",
        viewer_id="bob",
    )
    assert "Peer AI" in (out[0].get("reason_chips") or [])
    assert "Imagine" in (out[0].get("reason_chips") or [])
    assert out[0].get("peer_rel", 0) >= 0.25
