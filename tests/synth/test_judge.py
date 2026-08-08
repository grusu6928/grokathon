"""Judge threshold + heuristic quality tests (no live API)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.synth.judge import (
    QUALITY_DROP_THRESHOLD,
    heuristic_quality_score,
    judge_post,
    should_keep,
)


def test_quality_drop_threshold_is_0_6():
    assert QUALITY_DROP_THRESHOLD == 0.6


def test_should_keep_boundary():
    assert should_keep(0.6) is True
    assert should_keep(0.599) is False
    assert should_keep(1.0) is True
    assert should_keep(0.0) is False
    assert should_keep("bad") is False  # type: ignore[arg-type]


def test_heuristic_empty_is_low():
    assert heuristic_quality_score({"title": "", "body_md": ""}) == 0.0


def test_heuristic_generic_scores_lower_than_specific():
    generic = {
        "title": "Thoughts",
        "body_md": (
            "In today's fast-paced landscape of software it is important to note "
            "that we should delve into best practices at the end of the day."
        ),
        "topic_key": "general",
    }
    specific = {
        "title": "OAuth refresh leeway",
        "body_md": (
            "## Takeaway\nAdd 60–120s clock leeway on `exp` validation for "
            "TokenExpired errors in session.rs.\n\n"
            "Fix oauth refresh token rotation and check https://example.com/rfc.\n"
        ),
        "topic_key": "oauth-refresh",
        "code_cite": "if exp + leeway < now",
        "x_cite_urls": ["https://x.com/example/1"],
    }
    ctx = {
        "error_snippet": "TokenExpired: refresh failed",
        "recent_prompts": ["fix oauth refresh token expiry"],
        "diff_summary": "touched auth/session.rs",
    }
    g = heuristic_quality_score(generic, context=ctx)
    s = heuristic_quality_score(specific, context=ctx)
    assert s > g
    assert s >= QUALITY_DROP_THRESHOLD
    assert g < QUALITY_DROP_THRESHOLD or s - g >= 0.1


def test_judge_post_fixture_mode_keeps_good_content(monkeypatch):
    monkeypatch.setenv("FEEDER_FIXTURE_MODE", "1")
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    post = {
        "title": "Digest: oauth refresh patterns",
        "body_md": (
            "## Takeaway\nHandle TokenExpired with 90s leeway on JWT `exp` "
            "in session.rs when oauth refresh fails.\n\n"
            "Also rotate refresh tokens on use."
        ),
        "pillar": "digest",
        "topic_key": "oauth-refresh",
        "code_cite": "leeway",
    }
    ctx = {"error_snippet": "TokenExpired: refresh failed", "recent_prompts": ["oauth refresh"]}
    verdict = judge_post(post, context=ctx, use_llm=True)
    assert "quality_score" in verdict
    assert verdict["method"] == "heuristic"
    assert verdict["threshold"] == 0.6
    # Good grounded content should pass
    assert verdict["keep"] is True
    assert verdict["quality_score"] >= 0.6


def test_judge_post_drops_thin_content(monkeypatch):
    monkeypatch.setenv("FEEDER_FIXTURE_MODE", "1")
    post = {"title": "Hi", "body_md": "ok", "topic_key": "x"}
    verdict = judge_post(post, context={}, use_llm=False)
    assert verdict["keep"] is False
    assert verdict["quality_score"] < QUALITY_DROP_THRESHOLD
