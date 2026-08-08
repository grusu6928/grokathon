"""Coverage scoring + pillar fill planning with cadence caps.

See CADENCE.md and CONTENT_PILLARS.md.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

# --- Pillar groups used for coverage (CADENCE.md) ---
# coverage = fraction of pillars {x_post, digest, explainer_video|voice, activity|user_post}
#            with ≥1 candidate task_sim > 0.6

PILLAR_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"x_post"}),
    frozenset({"digest"}),
    frozenset({"explainer_video", "voice_brief"}),
    frozenset({"activity", "user_post"}),
)

ALL_SOURCE_TYPES: frozenset[str] = frozenset(
    {
        "x_post",
        "digest",
        "explainer_video",
        "voice_brief",
        "activity",
        "user_post",
        "compose_cta",
    }
)

# Synth-producible pillars (planner may enqueue these)
SYNTH_PILLARS: tuple[str, ...] = ("digest", "explainer_video", "voice_brief")

# task_sim gate for "covered"
TASK_SIM_COVERED: float = 0.6
# Enqueue when coverage below this
COVERAGE_ENQUEUE_THRESHOLD: float = 0.5

# --- Cadence caps (interfaces/constants) ---


@dataclass(frozen=True)
class CadenceCap:
    """Budget window for a synth job type."""

    name: str
    max_count: int
    window: timedelta
    scope: str  # "workspace" | "topic_key" | "user"


# From CADENCE.md workers table
CAP_DIGEST = CadenceCap(
    name="digest",
    max_count=3,
    window=timedelta(hours=1),
    scope="workspace",
)
CAP_IMAGINE = CadenceCap(
    name="explainer_video",
    max_count=1,
    window=timedelta(hours=24),
    scope="topic_key",
)
CAP_VOICE = CadenceCap(
    name="voice_brief",
    max_count=1,
    window=timedelta(minutes=15),
    scope="user",
)

CADENCE_CAPS: dict[str, CadenceCap] = {
    "digest": CAP_DIGEST,
    "explainer_video": CAP_IMAGINE,
    "voice_brief": CAP_VOICE,
}


@dataclass
class PillarCoverage:
    """Per-group coverage result."""

    group: frozenset[str]
    covered: bool
    best_sim: float = 0.0
    count: int = 0
    matching_types: list[str] = field(default_factory=list)


@dataclass
class CoverageResult:
    coverage: float
    pillars: list[PillarCoverage]
    missing_groups: list[frozenset[str]]
    should_enqueue: bool

    @property
    def missing_synth_pillars(self) -> list[str]:
        """Map missing groups to preferred synth source_types to generate."""
        out: list[str] = []
        for g in self.missing_groups:
            if g == frozenset({"digest"}):
                out.append("digest")
            elif g == frozenset({"explainer_video", "voice_brief"}):
                # Prefer video if both missing; voice is alternate
                out.append("explainer_video")
            # x_post and activity/user_post are not pure-synth text path
            # (x from W4; activity from TUI ingest)
        return out


def _item_sim(item: dict[str, Any]) -> float:
    for key in ("task_sim", "similarity", "score"):
        v = item.get(key)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    # If already in ranked candidate set without score, treat as present but weak
    return 0.0


def _item_source_type(item: dict[str, Any]) -> str | None:
    st = item.get("source_type") or item.get("pillar")
    return str(st) if st else None


def compute_coverage(
    candidates: Sequence[dict[str, Any]] | None,
    *,
    task_sim_threshold: float = TASK_SIM_COVERED,
    enqueue_threshold: float = COVERAGE_ENQUEUE_THRESHOLD,
) -> CoverageResult:
    """Compute pillar coverage fraction over the four CADENCE groups.

    A group is covered if ≥1 candidate in that group has task_sim > threshold.
    """
    items = list(candidates or [])
    pillars: list[PillarCoverage] = []
    covered_count = 0
    missing: list[frozenset[str]] = []

    for group in PILLAR_GROUPS:
        best = 0.0
        count = 0
        matching: list[str] = []
        for it in items:
            st = _item_source_type(it)
            if st not in group:
                continue
            sim = _item_sim(it)
            if sim > best:
                best = sim
            if sim > task_sim_threshold:
                count += 1
                matching.append(st)
        is_covered = count >= 1
        if is_covered:
            covered_count += 1
        else:
            missing.append(group)
        pillars.append(
            PillarCoverage(
                group=group,
                covered=is_covered,
                best_sim=best,
                count=count,
                matching_types=matching,
            )
        )

    n = len(PILLAR_GROUPS) or 1
    cov = covered_count / n
    return CoverageResult(
        coverage=cov,
        pillars=pillars,
        missing_groups=missing,
        should_enqueue=cov < enqueue_threshold,
    )


def pillars_to_fill(
    candidates: Sequence[dict[str, Any]] | None,
    *,
    prefer_voice: bool = False,
    task_sim_threshold: float = TASK_SIM_COVERED,
) -> list[str]:
    """Return ordered list of synth pillars to generate for coverage gaps.

    Only returns synth-able types: digest, explainer_video, voice_brief.
    """
    result = compute_coverage(candidates, task_sim_threshold=task_sim_threshold)
    to_fill: list[str] = []
    for g in result.missing_groups:
        if g == frozenset({"digest"}):
            to_fill.append("digest")
        elif g == frozenset({"explainer_video", "voice_brief"}):
            to_fill.append("voice_brief" if prefer_voice else "explainer_video")
        # Skip non-synth groups (x_post, activity|user_post) — other workstreams
    return to_fill


def _parse_ts(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def count_recent(
    items: Iterable[dict[str, Any]],
    *,
    source_type: str,
    window: timedelta,
    now: datetime | None = None,
    scope_key: str | None = None,
    scope_field: str | None = None,
) -> int:
    """Count items of source_type created within window (optionally scoped)."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - window
    n = 0
    for it in items:
        if _item_source_type(it) != source_type:
            continue
        if scope_key is not None and scope_field:
            if str(it.get(scope_field) or "") != str(scope_key):
                continue
        ts = _parse_ts(it.get("created_at"))
        if ts is None:
            # Unknown age — count conservatively toward cap
            n += 1
            continue
        if ts >= cutoff:
            n += 1
    return n


def respect_cadence_caps(
    desired_pillars: Sequence[str],
    *,
    recent_items: Sequence[dict[str, Any]] | None = None,
    workspace_key: str | None = None,
    topic_key: str | None = None,
    user_id: str | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Filter desired pillars by cadence caps; returns allowed list."""
    recent = list(recent_items or [])
    now = now or datetime.now(timezone.utc)
    allowed: list[str] = []

    for pillar in desired_pillars:
        cap = CADENCE_CAPS.get(pillar)
        if cap is None:
            allowed.append(pillar)
            continue

        if cap.scope == "workspace":
            cnt = count_recent(
                recent,
                source_type=pillar,
                window=cap.window,
                now=now,
                scope_key=workspace_key,
                scope_field="workspace_key" if workspace_key else None,
            )
            # If no workspace scope provided, count all of that type in window
            if workspace_key is None:
                cnt = count_recent(
                    recent, source_type=pillar, window=cap.window, now=now
                )
        elif cap.scope == "topic_key":
            cnt = count_recent(
                recent,
                source_type=pillar,
                window=cap.window,
                now=now,
                scope_key=topic_key,
                scope_field="topic_key" if topic_key else None,
            )
            if topic_key is None:
                cnt = count_recent(
                    recent, source_type=pillar, window=cap.window, now=now
                )
        elif cap.scope == "user":
            cnt = count_recent(
                recent,
                source_type=pillar,
                window=cap.window,
                now=now,
                scope_key=user_id,
                scope_field="user_id" if user_id else None,
            )
            if user_id is None:
                cnt = count_recent(
                    recent, source_type=pillar, window=cap.window, now=now
                )
        else:
            cnt = 0

        if cnt < cap.max_count:
            allowed.append(pillar)
    return allowed


def plan_synth(
    candidates: Sequence[dict[str, Any]] | None,
    *,
    recent_items: Sequence[dict[str, Any]] | None = None,
    workspace_key: str | None = None,
    topic_key: str | None = None,
    user_id: str | None = None,
    prefer_voice: bool = False,
    force: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """High-level planner: coverage + missing pillars + cadence-filtered plan.

    Returns:
      {
        "coverage": float,
        "should_enqueue": bool,
        "pillars": [source_type, ...],  # after caps
        "skipped_by_cap": [...],
        "missing_groups": [list[str], ...],
      }
    """
    cov = compute_coverage(candidates)
    desired = pillars_to_fill(candidates, prefer_voice=prefer_voice)
    if force and not desired:
        desired = ["digest"]

    allowed = respect_cadence_caps(
        desired,
        recent_items=recent_items,
        workspace_key=workspace_key,
        topic_key=topic_key,
        user_id=user_id,
        now=now,
    )
    skipped = [p for p in desired if p not in allowed]

    should = cov.should_enqueue or force
    if not allowed:
        should = False if not force else should

    return {
        "coverage": cov.coverage,
        "should_enqueue": should and bool(allowed),
        "pillars": allowed,
        "skipped_by_cap": skipped,
        "missing_groups": [sorted(g) for g in cov.missing_groups],
    }
