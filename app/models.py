"""Pydantic request/response models matching CONTRACTS/api.md."""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


class FeedContext(BaseModel):
    cwd: Optional[str] = None
    recent_prompts: list[str] = Field(default_factory=list)
    diff_summary: Optional[str] = None
    error_snippet: Optional[str] = None
    open_files: list[str] = Field(default_factory=list)


class QueryRequest(BaseModel):
    user_id: Optional[str] = None
    session_id: Optional[str] = None  # optional for backward compat + cohort
    workspace_key: Optional[str] = None
    jam_id: Optional[str] = None
    limit: int = Field(default=10, ge=1, le=25)
    context: FeedContext = Field(default_factory=FeedContext)


class SessionRequest(BaseModel):
    user_id: Optional[str] = None
    device_id: Optional[str] = None
    workspace_key: Optional[str] = None


class SessionResponse(BaseModel):
    session_id: str
    user_id: str
    ok: bool = True


class MomentRequest(BaseModel):
    recent_prompts: list[str] = Field(default_factory=list)
    mutes: Optional[list[str]] = None
    prompt_summary: Optional[str] = None


class QueryMeta(BaseModel):
    took_ms: int = 0
    sources_used: list[str] = Field(default_factory=list)
    synth_enqueued: bool = False
    stages: list[str] = Field(default_factory=list)


class QueryResponse(BaseModel):
    query_id: str
    items: list[dict[str, Any]]
    meta: QueryMeta


class FeedbackRequest(BaseModel):
    user_id: Optional[str] = None
    item_id: str
    action: Literal[
        "open",
        "discuss",
        "explain",
        "store",
        "context",
        "dismiss",
        "mute",
        "post_like",
    ]


class PostRequest(BaseModel):
    user_id: Optional[str] = None
    workspace_key: Optional[str] = None
    title: str
    body_md: str = ""
    media: Optional[dict[str, Any]] = None
    from_diff: bool = False


class IngestRequest(BaseModel):
    user_id: Optional[str] = None
    items: list[dict[str, Any]] = Field(default_factory=list)


class OkResponse(BaseModel):
    ok: bool = True
    error: Optional[str] = None


class HealthResponse(BaseModel):
    ok: bool = True
    service: str = "feeder"
    version: str = "0.1.0"
    fixture_mode: bool = False
    jams: bool = True


# ---------------------------------------------------------------------------
# Jam models
# ---------------------------------------------------------------------------

PlaneStatus = Literal[
    "connecting",
    "idle",
    "prompting",
    "thinking",
    "streaming",
    "tool",
    "awaiting_perm",
    "compacting",
    "error",
    "offline",
]


class JamSeed(BaseModel):
    work_context: dict[str, Any] = Field(default_factory=dict)  # recent_prompts etc
    items: list[dict[str, Any]] = Field(default_factory=list)  # personal slate FeedItems


class CreateJamRequest(BaseModel):
    title: str = "jam"
    origin: str = "host"
    display_name: Optional[str] = None
    local_session_id: Optional[str] = None
    user_id: Optional[str] = None
    seed: JamSeed = Field(default_factory=JamSeed)


class JoinJamRequest(BaseModel):
    origin: str
    token: str  # also accept header
    display_name: Optional[str] = None
    local_session_id: Optional[str] = None
    user_id: Optional[str] = None
    seed: JamSeed = Field(default_factory=JamSeed)


class StreamEventIn(BaseModel):
    seq: Optional[int] = None
    ts: Optional[float] = None
    kind: str
    session_update: Optional[str] = None
    title: Optional[str] = None
    text: Optional[str] = None
    tool: Optional[dict[str, Any]] = None
    payload: Optional[dict[str, Any]] = None
    content_hash: Optional[str] = None
    local_session_id: Optional[str] = None


class StreamBatchRequest(BaseModel):
    token: Optional[str] = None
    events: list[StreamEventIn] = Field(default_factory=list)


class LeaveJamRequest(BaseModel):
    token: Optional[str] = None
    plane_id: str


class InvitePostRequest(BaseModel):
    token: Optional[str] = None
    text: Optional[str] = None  # optional override; else server composes
