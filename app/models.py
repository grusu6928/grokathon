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
    # Proves which build is live (jams mashups lack this + sessions).
    build: str = "feeder-social-01b0a4d"
