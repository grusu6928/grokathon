"""Peer-endorsement / synth-origin scoring (Lane C: C1, C2, C3).

Self-contained — deliberately does not use the shared `feed_items` fixture, so
these run without the external fixtures checkout.

Timestamps are omitted throughout: `mixer.hotness` decays against the real wall
clock, so leaving `created_at` unset keeps every assertion deterministic
(no decay in the mixer, neutral recency in the pipeline).
"""

from __future__ import annotations

import pytest

from app import mixer
from app.ranking.scorer import (
    W_PEER,
    peer_endorsement,
    peer_relevance_gate,
    score_candidates,
    score_components,
    score_item,
    social_reason_chips,
    synth_origin_signal,
    tokenize,
)
from app.ranking.types import SOURCE_PRIORS, RankContext

QUERY = "fix oauth refresh token expiry clock leeway"


@pytest.fixture
def ctx() -> RankContext:
    return RankContext(
        user_id="alice",
        query_text=QUERY,
        query_tokens=frozenset(tokenize(QUERY)),
        now_iso="2026-08-08T12:00:00Z",
        limit=10,
    )


def item(iid: str, **kw) -> dict:
    base = {
        "id": iid,
        "source_type": "x_post",
        "title": "",
        "body_md": "",
        "quality_score": 0.7,
        "metrics": {"replies": 0, "reposts": 0, "likes": 0, "views": None},
    }
    base.update(kw)
    return base


ON_TOPIC = {
    "title": "oauth refresh token expiry",
    "body_md": "TokenExpired on refresh is clock skew. Add clock leeway to the expiry check.",
    "topic_key": "oauth-refresh",
}


# ---------------------------------------------------------------------------
# Contract robustness — social is optional everywhere
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "social",
    [
        None,
        {},
        {"source": None},
        {"peer_count": None, "endorse_weight": None},
        {"peer_count": "not-a-number", "endorse_weight": "nope"},
        {"synth_origin": None},
        {"synth_origin": "unrecognised-value"},
        "not-a-dict",
        [1, 2, 3],
    ],
)
def test_missing_or_malformed_social_never_raises(social, ctx):
    it = item("x", **ON_TOPIC)
    if social is not None:
        it["social"] = social
    assert peer_endorsement(it) == 0.0
    assert synth_origin_signal(it) == 0.0
    assert social_reason_chips(it) == []
    assert isinstance(score_item(it, ctx).final_score, float)
    assert mixer.hotness(it) >= 0.0
    assert mixer.merge_and_score([it], query_text=QUERY)


def test_candidate_without_social_scores_same_as_before_the_feature(ctx):
    """No social block ⇒ the new terms contribute exactly nothing."""
    comps = score_components(item("x", **ON_TOPIC), ctx)
    assert comps["peer_endorsement"] == 0.0
    assert comps["synth_origin"] == 0.0


# ---------------------------------------------------------------------------
# C1 — peer endorsement
# ---------------------------------------------------------------------------
def test_peer_endorsement_saturates():
    def peer(n, w):
        return peer_endorsement(item("i", social={"source": "cohort", "peer_count": n,
                                                  "endorse_weight": w}))

    one, two, four, eight = peer(1, 1.0), peer(2, 2.0), peer(4, 4.0), peer(8, 8.0)
    assert 0.0 < one < two < four
    assert four == pytest.approx(1.0)
    # 8 endorsers cannot buy more than the cap, let alone 8x a single endorser
    assert eight == pytest.approx(1.0)
    assert eight < one * 2.5


def test_cohort_membership_alone_earns_the_one_peer_floor():
    """A cohort item with no explicit count still had at least one endorser."""
    bare = item("i", social={"source": "cohort"})
    explicit = item("j", social={"source": "cohort", "peer_count": 1})
    assert peer_endorsement(bare) > 0.0
    assert peer_endorsement(bare) == pytest.approx(peer_endorsement(explicit))


def test_peer_endorsement_lifts_a_user_post_over_an_equally_relevant_x_post(ctx):
    plain_x = item("x", **ON_TOPIC)
    peer_post = item(
        "u",
        source_type="user_post",
        social={"source": "cohort", "peer_count": 2, "endorse_weight": 1.6},
        **ON_TOPIC,
    )
    assert score_item(peer_post, ctx).final_score > score_item(plain_x, ctx).final_score


def test_peer_term_is_relevance_gated(ctx):
    """Endorsement amplifies relevance; it does not substitute for it."""
    assert peer_relevance_gate(0.0) < peer_relevance_gate(0.2) < peer_relevance_gate(1.0)
    assert peer_relevance_gate(1.0) == pytest.approx(1.0)

    relevant_x = item("x", **ON_TOPIC)
    offtopic_swarm = item(
        "u",
        source_type="user_post",
        title="team lunch poll results",
        body_md="Thai won again.",
        topic_key="misc",
        social={"source": "cohort", "peer_count": 8, "endorse_weight": 9.0},
    )
    # 8 peers on something unrelated must not outrank the on-topic result
    assert score_item(offtopic_swarm, ctx).final_score < score_item(relevant_x, ctx).final_score


def test_peer_endorsed_item_survives_mixer_recall_truncation():
    """C1's whole point: the pipeline never sees what the top-50 cut drops."""
    peer_post = item(
        "peer",
        source_type="user_post",
        title="notes on token handling",
        body_md="Some workspace notes.",
        social={"source": "cohort", "peer_count": 3, "endorse_weight": 3.0},
    )
    # 80 viral, keyword-stuffed X posts — enough to blow past RECALL_LIMIT
    filler = [
        item(
            f"x{i}",
            title="oauth refresh token expiry clock leeway",
            body_md="oauth refresh token expiry clock leeway thread",
            metrics={"likes": 5000, "reposts": 900, "replies": 300},
        )
        for i in range(80)
    ]
    out = mixer.merge_and_score(filler + [peer_post], query_text=QUERY)
    assert len(out) == mixer.RECALL_LIMIT
    assert "peer" in {i["id"] for i in out}


def test_peer_reason_chips():
    single = item("a", social={"source": "cohort", "peer_count": 1, "origin_handle": "@dana"})
    many = item("b", social={"source": "cohort", "peer_count": 4, "endorse_weight": 4.0})
    anon = item("c", social={"source": "cohort", "peer_count": 1})
    assert "Saved by @dana" in social_reason_chips(single)
    assert "Saved by 4 peers" in social_reason_chips(many)
    assert "Saved by a peer" in social_reason_chips(anon)


def test_mixer_attaches_peer_chips_without_dropping_existing_ones():
    it = item(
        "a",
        reason_chips=["From X", "pack:oauth"],
        social={"source": "cohort", "peer_count": 2},
        **ON_TOPIC,
    )
    out = mixer.merge_and_score([it], query_text=QUERY)[0]
    assert out["reason_chips"][:2] == ["From X", "pack:oauth"]
    assert "Saved by 2 peers" in out["reason_chips"]


# ---------------------------------------------------------------------------
# C2 — human posts are no longer structurally pinned to the floor
# ---------------------------------------------------------------------------
def test_user_post_with_zero_metrics_is_not_pinned_below_a_modest_x_post():
    """The old formula gave every user_post a constant 1.0 vs ~6.3 for 100 likes."""
    human = item("u", source_type="user_post", **ON_TOPIC)
    modest_x = item("x", metrics={"likes": 10, "reposts": 1, "replies": 2}, **ON_TOPIC)
    assert mixer.hotness(human) >= mixer.hotness(modest_x)
    assert mixer.hotness(human) == pytest.approx(mixer.NEUTRAL_HOTNESS)


def test_x_hotness_still_rewards_real_engagement_and_stays_ordered():
    quiet = item("a", metrics={"likes": 0, "reposts": 0, "replies": 0})
    small = item("b", metrics={"likes": 10, "reposts": 1, "replies": 2})
    big = item("c", metrics={"likes": 100, "reposts": 20, "replies": 8})
    viral = item("d", metrics={"likes": 5000, "reposts": 900, "replies": 300})
    hs = [mixer.hotness(i) for i in (quiet, small, big, viral)]
    assert hs == sorted(hs)
    assert hs[0] == pytest.approx(mixer.X_HOTNESS_FLOOR)  # measured zero, not banished
    assert hs[-1] <= 1.0                                  # normalised, not unbounded
    # a genuinely popular X post still beats an unendorsed human post
    assert hs[2] > mixer.NEUTRAL_HOTNESS


def test_in_app_endorsement_stands_in_for_the_missing_popularity_signal():
    plain = item("u", source_type="user_post")
    endorsed = item("v", source_type="user_post",
                    social={"source": "cohort", "peer_count": 2, "endorse_weight": 1.6})
    assert mixer.hotness(endorsed) > mixer.hotness(plain)
    assert mixer.hotness(endorsed) <= 1.0


def test_peer_saved_x_post_also_benefits():
    plain = item("x", metrics={"likes": 5, "reposts": 0, "replies": 0})
    saved = item("y", metrics={"likes": 5, "reposts": 0, "replies": 0},
                 social={"source": "cohort", "peer_count": 3, "endorse_weight": 3.0})
    assert mixer.hotness(saved) > mixer.hotness(plain)


def test_source_priors_no_longer_favour_scraped_chatter():
    assert SOURCE_PRIORS["user_post"] >= SOURCE_PRIORS["x_post"]
    # ...but X is not demoted below neutral either
    assert SOURCE_PRIORS["x_post"] == pytest.approx(1.00)


def test_x_post_still_wins_when_it_is_genuinely_better(ctx):
    """Fairness, not an inverted bias: X must still be able to take the top slot."""
    strong_x = item("x", metrics={"likes": 400, "reposts": 90, "replies": 30}, **ON_TOPIC)
    weak_human = item(
        "u",
        source_type="user_post",
        title="untitled note",
        body_md="wip",
        topic_key="misc",
    )
    ranked = score_candidates([weak_human, strong_x], ctx)
    assert ranked[0].id == "x"


# ---------------------------------------------------------------------------
# C3 — origin-aware synth weighting
# ---------------------------------------------------------------------------
def synth(iid: str, origin: str | None) -> dict:
    social = {"synth_origin": origin, "origin_handle": "dana"} if origin else {}
    return item("s-" + iid, source_type="synthetic_post", ai_generated=True,
                social=social, **ON_TOPIC)


def test_synth_origin_ordering_in_pipeline_scorer(ctx):
    cohort = score_item(synth("cohort", "cohort"), ctx).final_score
    unknown = score_item(synth("none", None), ctx).final_score
    own = score_item(synth("self", "self"), ctx).final_score
    foreign = score_item(synth("foreign", "foreign"), ctx).final_score
    assert cohort > unknown > own > foreign
    assert foreign == pytest.approx(0.0, abs=0.05)  # near zero, defensively


def test_synth_origin_ordering_in_mixer_recall():
    cands = [synth("cohort", "cohort"), synth("none", None),
             synth("self", "self"), synth("foreign", "foreign")]
    out = mixer.merge_and_score(cands, query_text=QUERY)
    order = [i["id"] for i in out]
    assert order.index("s-cohort") < order.index("s-none") < order.index("s-self")
    assert order[-1] == "s-foreign"
    assert out[-1]["score"] < 0.0


def test_foreign_origin_is_damped_even_when_everything_else_is_perfect(ctx):
    """Lane E filters these upstream — do not depend on that having happened."""
    great = item(
        "s",
        source_type="synthetic_post",
        quality_score=1.0,
        store_count=50,
        social={"source": "cohort", "peer_count": 8, "endorse_weight": 9.0,
                "synth_origin": "foreign"},
        **ON_TOPIC,
    )
    assert score_item(great, ctx).final_score < 0.1


def test_synth_origin_reason_chips():
    assert "From @dana's work" in social_reason_chips(synth("c", "cohort"))
    assert "From your work" in social_reason_chips(synth("s", "self"))
    assert social_reason_chips(synth("f", "foreign")) == []


# ---------------------------------------------------------------------------
# Calibration: the full slate ordering these constants are tuned to produce
# ---------------------------------------------------------------------------
def test_calibrated_slate_ordering(ctx):
    cands = [
        item("A-peer-userpost", source_type="user_post",
             title="How we fixed oauth refresh token expiry",
             body_md="Our refresh token expiry fired early. Added 60s clock leeway.\n```py\nleeway=60\n```",
             topic_key="oauth-refresh",
             social={"source": "cohort", "peer_count": 2, "endorse_weight": 1.6,
                     "origin_handle": "dana"}),
        item("B-hot-x-relevant", metrics={"likes": 100, "reposts": 20, "replies": 8},
             **ON_TOPIC),
        synth("cohort", "cohort"),
        synth("self", "self"),
        item("E-viral-x-unrelated", title="my cat wrote rust and it compiled",
             body_md="unbelievable scenes", topic_key="rust-memes",
             metrics={"likes": 5000, "reposts": 900, "replies": 300}),
        synth("foreign", "foreign"),
        item("G-peer-offtopic", source_type="user_post",
             title="kubernetes ingress annotations cheatsheet",
             body_md="nginx ingress annotations I keep forgetting.",
             topic_key="k8s-ingress",
             social={"source": "cohort", "peer_count": 3, "endorse_weight": 3.0}),
    ]

    recall = mixer.merge_and_score(cands, query_text=QUERY)
    # nothing is lost at recall
    assert {i["id"] for i in recall} == {i["id"] for i in cands}

    order = [s.id for s in score_candidates(recall, ctx)]
    assert order == [
        "A-peer-userpost",     # peer-endorsed human post on the exact problem
        "s-cohort",            # synth sparked by a peer's work
        "B-hot-x-relevant",    # relevant, genuinely popular X post
        "s-self",              # echo of your own prompt — damped below the above
        "G-peer-offtopic",     # peer-endorsed but off-topic: kept, demoted
        "E-viral-x-unrelated", # viral but irrelevant
        "s-foreign",           # defensive near-zero
    ]


def test_peer_term_supplies_most_of_the_margin(ctx, monkeypatch):
    """Guard against the peer post's win being an accident of another weight.

    Two items with identical text; the only differences are the peer block and
    the source prior. Zeroing W_PEER must collapse the margin to just the prior.
    """
    peer_post = item("u", source_type="user_post",
                     social={"source": "cohort", "peer_count": 2, "endorse_weight": 1.6},
                     **ON_TOPIC)
    rival = item("x", metrics={"likes": 100, "reposts": 20, "replies": 8}, **ON_TOPIC)

    margin = score_item(peer_post, ctx).final_score - score_item(rival, ctx).final_score
    peer_share = score_components(peer_post, ctx)["peer_endorsement"] * W_PEER

    monkeypatch.setattr("app.ranking.scorer.W_PEER", 0.0)
    prior_only = score_item(peer_post, ctx).final_score - score_item(rival, ctx).final_score

    assert W_PEER > 0.0
    assert prior_only < margin
    # the peer term, not the 5% prior, is doing the work
    assert peer_share > 2 * prior_only
    assert margin - prior_only == pytest.approx(
        peer_share * SOURCE_PRIORS["user_post"], rel=1e-6
    )
