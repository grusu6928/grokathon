"""Feeder ranking package — multi-stage x-algorithm-inspired pipeline."""

from app.ranking.diversity import select_diverse_slate, slate_stats
from app.ranking.pipeline import STAGE_NAMES, rank_feed, run_pipeline
from app.ranking.scorer import score_candidates, score_item
from app.ranking.types import FeedItemDict, PipelineResult, RankContext, ScoredCandidate

__all__ = [
    "STAGE_NAMES",
    "FeedItemDict",
    "RankContext",
    "ScoredCandidate",
    "PipelineResult",
    "score_item",
    "score_candidates",
    "select_diverse_slate",
    "slate_stats",
    "run_pipeline",
    "rank_feed",
]
