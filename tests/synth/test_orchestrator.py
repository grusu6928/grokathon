"""End-to-end synthesize_for_topic in fixture mode (no live API)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.synth import synthesize_for_topic
from app.synth.dedupe import content_hash_parts


def test_synthesize_digest_fixture(monkeypatch):
    monkeypatch.setenv("FEEDER_FIXTURE_MODE", "1")
    monkeypatch.delenv("XAI_API_KEY", raising=False)

    ctx = {
        "cwd": "/Users/you/proj",
        "recent_prompts": ["fix oauth refresh token expiry"],
        "error_snippet": "TokenExpired: refresh failed",
        "diff_summary": "touched auth/session.rs",
        "open_files": ["src/auth/session.rs"],
    }
    item = synthesize_for_topic(
        ctx,
        "oauth-refresh",
        existing_similar=[],
        pillar="digest",
        workspace_key="repo:demo",
    )
    assert item is not None
    assert item["ai_generated"] is True
    assert item["provenance"]["ai_generated"] is True
    assert item["source_type"] == "digest"
    assert item["topic_key"] == "oauth-refresh"
    assert item["quality_score"] is not None
    assert item["quality_score"] >= 0.6
    assert "AI-generated" in item["reason_chips"]
    assert item["id"]
    assert item["title"]
    assert item["body_md"]
    assert item["media"]["kind"] == "none"
    # content_hash helper present for catalog writers
    assert item["content_hash"] == content_hash_parts(item["title"], item["body_md"])


def test_synthesize_skips_near_dupe(monkeypatch):
    monkeypatch.setenv("FEEDER_FIXTURE_MODE", "1")
    item = synthesize_for_topic(
        {"error_snippet": "TokenExpired"},
        "oauth-refresh",
        existing_similar=[{"id": "x", "similarity": 0.95, "source_type": "digest"}],
        pillar="digest",
    )
    assert item is None


def test_synthesize_video_fixture_media(monkeypatch):
    monkeypatch.setenv("FEEDER_FIXTURE_MODE", "1")
    monkeypatch.setenv("FEEDER_ENABLE_IMAGINE", "1")
    item = synthesize_for_topic(
        {"recent_prompts": ["explain refresh rotation"]},
        "oauth-refresh",
        [],
        pillar="explainer_video",
        workspace_key="repo:demo",
    )
    assert item is not None
    assert item["source_type"] == "explainer_video"
    assert item["media"]["kind"] == "video"
    assert item["media"]["url"]
    assert "Imagine video" in item["reason_chips"]


def test_synthesize_voice_fixture_media(monkeypatch):
    monkeypatch.setenv("FEEDER_FIXTURE_MODE", "1")
    monkeypatch.setenv("FEEDER_ENABLE_VOICE", "1")
    item = synthesize_for_topic(
        {"error_snippet": "TokenExpired refresh"},
        "oauth-refresh",
        [],
        pillar="voice_brief",
        user_id="alice",
    )
    assert item is not None
    assert item["source_type"] == "voice_brief"
    assert item["media"]["kind"] == "audio"
    assert "Voice script" in item["body_md"] or item["body_md"]
    assert item["user_id"] == "alice"
