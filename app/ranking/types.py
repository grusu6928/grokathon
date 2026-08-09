"""Local FeedItem types matching CONTRACTS/feed_item.schema.json.

Kept inside ranking/ so the scorer runs without waiting on W5 models.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional, TypedDict

SourceType = Literal[
    "x_post",
    "synthetic_post",
    "user_post",
]

MediaKind = Literal["image", "video", "audio", "none"]

TIMELINE_KINDS = frozenset({"x_post", "synthetic_post", "user_post"})

# Pure-synth source types (diversity budget)
SYNTH_SOURCE_TYPES = frozenset({"synthetic_post"})

# Source priors are the *only* source_type differentiator in the pipeline
# scorer (there is no hotness term downstream), so a few percent here is a
# permanent thumb on the scale applied to every query.
#
# Previously: x_post 1.05 / user_post 1.00. Combined with mixer.hotness pinning
# every in-app post to the floor (nothing in the app can like a post), a
# colleague's post lost to scraped chatter twice on every tie. Rebalanced —
# same 5% magnitude as before, just no longer pointed at the scraper:
#
#   user_post      1.05  a human on your team, writing in your workspace, is
#                        the scarcest and most trustworthy content we have,
#                        and it is the only content that is actually ours.
#   x_post         1.00  neutral, not demoted. X still wins whenever it is
#                        more relevant, fresher or genuinely popular — it has
#                        a real engagement channel that in-app posts lack — it
#                        just no longer wins ties for free.
#   synthetic_post 1.00  unchanged. Synth is already capped by the MMR
#                        diversity budget; taxing it here too would double-count.
SOURCE_PRIORS: Dict[str, float] = {
    "x_post": 1.00,
    "synthetic_post": 1.00,
    "user_post": 1.05,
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


class SocialDict(TypedDict, total=False):
    """Peer / cohort signals attached at query time.

    Produced by the cohort merge (peer endorsement) and the synth origin
    classifier; consumed by mixer.merge_and_score and ranking.scorer.
    Every sub-key is optional — most candidates carry no ``social`` block at
    all, and scoring must treat absent as zero rather than raising.
    """

    # "cohort" when a peer working the same problem explicitly saved this.
    source: Optional[str]
    # distinct peers who endorsed (store / context / use).
    peer_count: int
    # summed weighted endorsement across those peers.
    endorse_weight: float
    # for synthetic_post: whose work caused generation.
    #   "cohort"  -> a peer's session      (boost)
    #   "self"    -> your own session      (damp: echo of your own prompt)
    #   "foreign" -> unrelated user        (dropped upstream; scored ~0 here)
    synth_origin: Optional[str]
    origin_handle: Optional[str]


class FeedItemDict(TypedDict, total=False):
    """JSON-shaped FeedItem (schema-compatible).

    Ranker-internal optional keys: embedding, content_hash, store_count,
    engagement, social.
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
    social: SocialDict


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
    include_compose_cta: bool = False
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
