"""Coverage score + cadence cap tests."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.synth.planner import (
    CADENCE_CAPS,
    COVERAGE_ENQUEUE_THRESHOLD,
    CAP_DIGEST,
    CAP_IMAGINE,
    CAP_VOICE,
    PILLAR_GROUPS,
    TASK_SIM_COVERED,
    compute_coverage,
    pillars_to_fill,
    plan_synth,
    respect_cadence_caps,
)


def test_coverage_empty_is_zero_and_enqueues():
    r = compute_coverage([])
    assert r.coverage == 0.0
    assert r.should_enqueue is True
    assert len(r.missing_groups) == len(PILLAR_GROUPS)


def test_coverage_full_four_pillars():
    cands = [
        {"source_type": "x_post", "task_sim": 0.9},
        {"source_type": "digest", "task_sim": 0.7},
        {"source_type": "explainer_video", "task_sim": 0.8},
        {"source_type": "activity", "task_sim": 0.65},
    ]
    r = compute_coverage(cands)
    assert r.coverage == 1.0
    assert r.should_enqueue is False
    assert r.missing_groups == []


def test_coverage_partial_voice_covers_media_group():
    cands = [
        {"source_type": "x_post", "task_sim": 0.9},
        {"source_type": "voice_brief", "task_sim": 0.75},
    ]
    r = compute_coverage(cands)
    # 2 of 4 groups
    assert r.coverage == 0.5
    # coverage < 0.5 is enqueue; 0.5 is NOT < 0.5
    assert r.should_enqueue is False


def test_coverage_below_threshold_enqueues():
    cands = [{"source_type": "x_post", "task_sim": 0.9}]
    r = compute_coverage(cands)
    assert r.coverage == 0.25
    assert r.coverage < COVERAGE_ENQUEUE_THRESHOLD
    assert r.should_enqueue is True


def test_low_task_sim_does_not_cover():
    cands = [
        {"source_type": "digest", "task_sim": TASK_SIM_COVERED},  # not >
        {"source_type": "digest", "task_sim": 0.59},
    ]
    r = compute_coverage(cands)
    assert r.coverage == 0.0


def test_pillars_to_fill_digest_and_video():
    cands = [{"source_type": "x_post", "task_sim": 0.9}]
    fill = pillars_to_fill(cands)
    assert "digest" in fill
    assert "explainer_video" in fill
    assert "x_post" not in fill  # not synth


def test_pillars_to_fill_prefer_voice():
    fill = pillars_to_fill([], prefer_voice=True)
    assert "voice_brief" in fill
    assert "explainer_video" not in fill


def test_cadence_caps_constants():
    assert CAP_DIGEST.max_count == 3
    assert CAP_DIGEST.window == timedelta(hours=1)
    assert CAP_IMAGINE.max_count == 1
    assert CAP_IMAGINE.window == timedelta(hours=24)
    assert CAP_VOICE.max_count == 1
    assert CAP_VOICE.window == timedelta(minutes=15)
    assert "digest" in CADENCE_CAPS


def test_respect_cadence_caps_blocks_over_budget():
    now = datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc)
    recent = [
        {
            "source_type": "explainer_video",
            "topic_key": "oauth-refresh",
            "created_at": "2026-08-08T10:00:00Z",
        }
    ]
    allowed = respect_cadence_caps(
        ["explainer_video", "digest"],
        recent_items=recent,
        topic_key="oauth-refresh",
        now=now,
    )
    assert "explainer_video" not in allowed
    assert "digest" in allowed


def test_respect_cadence_digest_hourly_cap():
    now = datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc)
    recent = [
        {
            "source_type": "digest",
            "workspace_key": "repo:demo",
            "created_at": (now - timedelta(minutes=10)).isoformat(),
        }
        for _ in range(3)
    ]
    allowed = respect_cadence_caps(
        ["digest"],
        recent_items=recent,
        workspace_key="repo:demo",
        now=now,
    )
    assert allowed == []


def test_plan_synth_force_with_empty_catalog():
    plan = plan_synth([], force=True, workspace_key="repo:demo", topic_key="oauth")
    assert plan["coverage"] == 0.0
    assert plan["should_enqueue"] is True
    assert len(plan["pillars"]) >= 1
