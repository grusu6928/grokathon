"""Local FeedItem types matching CONTRACTS/feed_item.schema.json.

Kept inside ranking/ so the scorer runs without waiting on W5 models.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional, TypedDict

SourceType = Literal[
    "x_post",
    "digest",
    "explainer_video",
    "voice_brief",
    "activity",
    "user_post",
    "compose_cta",
]

MediaKind = Literal["image", "video", "audio", "none"]

# Pure-synth source types (diversity budget)
SYNTH_SOURCE_TYPES = frozenset({"digest", "explainer_video", "voice_brief"})

SOURCE_PRIORS: Dict[str, float] = {
    "x_post": 1.05,
    "digest": 1.00,
    "explainer_video": 1.02,
    "voice_brief": 0.95,
    "activity": 0.90,
    "user_post": 1.00,
    "compose_cta": 1.00,
}


class MediaDict(TypedDict, total=False):
    kind: MediaKind
    url: Optional[str]
    poster_url: Optional[str]
    duration_s: Optional[float]
    mime: Optional[str]


class ProvenanceDict(TypedDict, total=False):
    ai_generated: bool
    urls: List[str]
    model: Optional[str]
    x_post_id: Optional[str]
    session_origin: Optional[str]
    author_handle: Optional[str]


class FeedItemDict(TypedDict, total=False):
    """JSON-shaped FeedItem (schema-compatible).

    Ranker-internal optional keys: embedding, content_hash, store_count, engagement.
    """

    id: str
    source_type: SourceType
    title: str
    body_md: str
    media: Optional[MediaDict]
    provenance: ProvenanceDict
    ai_generated: bool
    topic_key: Optional[str]
    workspace_key: Optional[str]
    user_id: Optional[str]
    author_id: Optional[str]
    quality_score: Optional[float]
    score: Optional[float]
    reason_chips: List[str]
    created_at: Optional[str]
    # Ranker-internal (stripped before API emit)
    embedding: Optional[List[float]]
    content_hash: Optional[str]
    store_count: int
    engagement: Dict[str, Any]


@dataclass
class RankContext:
    """Query-time signals for scoring / filtering (pure, no I/O)."""

    user_id: str = "anon"
    workspace_key: Optional[str] = None
    query_text: str = ""
    query_embedding: Optional[List[float]] = None
    # topic_key -> dismiss rate 0..1
    topic_dismiss_rates: Dict[str, float] = field(default_factory=dict)
    muted_topic_keys: set = field(default_factory=set)
    # item ids impressed in the last hour
    seen_recently_ids: set = field(default_factory=set)
    # modality affinity 0..1 (e.g. user opens video often)
    modality_affinity: Dict[str, float] = field(
        default_factory=lambda: {
            "video": 0.5,
            "audio": 0.4,
            "image": 0.3,
            "none": 0.2,
            "text": 0.2,
        }
    )
    now_iso: Optional[str] = None  # override clock for tests
    limit: int = 15
    min_quality: float = 0.4
    include_compose_cta: bool = True
    # keyword tokens for heuristic task_sim when embeddings absent
    query_tokens: frozenset = field(default_factory=frozenset)


@dataclass
class ScoredCandidate:
    """Candidate after Phoenix-style multi-action scoring."""

    item: FeedItemDict
    raw_score: float
    final_score: float
    components: Dict[str, float] = field(default_factory=dict)
    reason_chips: List[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        return str(self.item.get("id", ""))

    @property
    def source_type(self) -> str:
        return str(self.item.get("source_type", ""))


@dataclass
class PipelineResult:
    """Output of the full ranking pipeline."""

    items: List[FeedItemDict]
    stage_counts: Dict[str, int] = field(default_factory=dict)
    dropped: Dict[str, int] = field(default_factory=dict)
