"""Reject-rate routing in _select: the ceiling, the tiebreak and exploration."""

from smart_ai_router import settings as _settings
from smart_ai_router.models import ModelSpec
from smart_ai_router.router import _select

REQ = {"software_engineering": 0.68}


def _m(name, cost, price, score):
    return ModelSpec(
        name,
        cost=cost,
        cost_input=price,
        cost_output=price,
        profile={"software_engineering": score},
    )


C = _m("cheap", 2, 1.0, 0.70)
M = _m("mid", 3, 3.0, 0.75)
P = _m("pricey", 4, 10.0, 0.90)
U = _m("unproven", 1, 0.5, 0.65)  # cheaper, 0.03 under the bar
POOL = [C, M, P]


def _pick(models=POOL, **kw):
    return _select(
        models, requirements=REQ, described_as="test", needs_tools=False, **kw
    )


def test_no_rejects_picks_cheapest():
    d = _pick()
    assert d.model == "cheap" and d.reject_excluded == 0 and not d.explored


def test_ceiling_excludes_a_proven_bad_model():
    d = _pick(rejects={"cheap": (10, 20)})
    assert d.model == "mid" and d.qualified and d.reject_excluded == 1
    assert "1 skipped as rejected too often (max 20%)" in d.explain()


def test_ceiling_waits_for_minimum_outcomes():
    d = _pick(rejects={"cheap": (10, 15)})
    assert d.model == "cheap" and d.reject_excluded == 0
    assert "cheap 67% reject (n=15)" in d.explain()


def test_all_over_the_ceiling_still_routes():
    bad = (10, 20)
    d = _pick(rejects={"cheap": bad, "mid": bad, "pricey": bad})
    # Every model clears the capability bar, so the fallback is about rejects
    # and price, not margin: the cheapest of equally-rejected models.
    assert not d.qualified and d.model == "cheap"
    assert d.shortfalls() == {}
    assert "()" not in d.explain()
    assert "rejected too often" in d.explain()


def test_all_over_the_ceiling_prefers_the_least_rejected():
    d = _pick(rejects={"cheap": (15, 20), "mid": (10, 20), "pricey": (10, 20)})
    assert not d.qualified and d.model == "mid"


def test_nothing_clears_the_bar_still_ranks_by_margin_over_rejects():
    # Both under the bar: the closest miss wins even with the worse record.
    close = _m("close", 3, 3.0, 0.66)
    far = _m("far", 1, 0.5, 0.40)
    d = _pick([close, far], rejects={"close": (10, 20), "far": (0, 20)})
    assert d.model == "close" and not d.qualified


def test_ceiling_off_when_reject_routing_disabled(monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_REJECT_ROUTING", "false")
    assert not _settings.get_bool("reject_routing")
    d = _pick(rejects={"cheap": (10, 20)})
    assert d.model == "cheap" and d.reject_excluded == 0


def test_smoothed_rate_breaks_a_price_tie():
    # Same tier and price; "a-roomy" wins on margin and name without rejects.
    roomy = _m("a-roomy", 2, 1.0, 0.90)
    tight = _m("b-tight", 2, 1.0, 0.70)
    assert _pick([roomy, tight]).model == "a-roomy"
    # smoothed: a-roomy (3+1)/(10+10)=0.20, b-tight (0+1)/(10+10)=0.05
    d = _pick([roomy, tight], rejects={"a-roomy": (3, 10), "b-tight": (0, 10)})
    assert d.model == "b-tight"


def test_explore_picks_unproven_cheaper_near_bar_model():
    d = _pick([*POOL, U], rejects={}, explore=True)
    assert d.model == "unproven" and d.explored and not d.qualified
    assert "exploring an unproven cheaper model" in d.explain()


def test_explore_skips_a_proven_model():
    d = _pick([*POOL, U], rejects={"unproven": (0, 25)}, explore=True)
    assert d.model == "cheap" and not d.explored


def test_explore_without_rejects_treats_all_as_unproven():
    d = _pick([*POOL, U], explore=True)
    assert d.model == "unproven" and d.explored


def test_explore_never_picks_pricier_than_the_normal_pick():
    far = _m("far-under", 1, 0.5, 0.50)  # 0.18 under: outside the margin
    d = _pick([*POOL, far], explore=True)
    assert d.model == "cheap" and not d.explored


def test_free_model_over_the_ceiling_is_excluded():
    free = _m("free", 0, 0.0, 0.80)
    d = _pick([*POOL, free], rejects={"free": (10, 20)})
    assert d.model == "cheap" and d.reject_excluded == 1


def test_explored_explain_is_not_the_fallback_text():
    text = _pick([*POOL, U], explore=True).explain()
    assert "clears every bar" not in text
    assert text.startswith(
        "exploring an unproven cheaper model (within 0.05 of the bar)"
    )


def test_explore_respects_output_room_for_long_documents():
    cramped = ModelSpec(
        "cramped",
        cost=1,
        cost_input=0.5,
        cost_output=0.5,
        max_output=1000,
        profile={"software_engineering": 0.65},
    )
    d = _pick([*POOL, cramped], explore=True, min_output=8000)
    assert d.model == "cheap" and not d.explored
    # Without the long-output need it is explorable.
    assert _pick([*POOL, cramped], explore=True).model == "cramped"


def test_smoothed_rate_breaks_a_tie_under_cost_quality_bias(monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_COST_QUALITY_BIAS", "50")
    a = _m("a-model", 2, 1.0, 0.80)
    b = _m("b-model", 2, 1.0, 0.80)
    assert _pick([a, b]).model == "a-model"
    d = _pick([a, b], rejects={"a-model": (3, 10), "b-model": (0, 10)})
    assert d.model == "b-model"


def test_no_explore_when_nothing_qualifies():
    # Closest fit 0.01 under the bar; U is cheaper and inside the window but weaker.
    near = _m("near", 3, 3.0, 0.67)
    d = _pick([near, U], explore=True)
    assert d.model == "near" and not d.explored and not d.qualified


def test_no_explore_beside_a_free_pick():
    free = _m("free", 0, 0.0, 0.80)
    d = _pick([free, U], explore=True)
    assert d.model == "free" and not d.explored


def test_github_reject_policy_precedes_local_weighted_ranking(monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_WEIGHTED_MODEL_ROUTING", "true")
    monkeypatch.setenv("SMART_ROUTER_REJECT_ROUTING", "true")
    roomy = _m("a-roomy", 2, 1.0, 0.90)
    tight = _m("b-tight", 2, 1.0, 0.70)
    stats = {"a-roomy": (3, 10), "b-tight": (0, 10)}
    assert _pick([roomy, tight], rejects=stats).model == "b-tight"
    monkeypatch.setenv("SMART_ROUTER_REJECT_ROUTING", "false")
    assert _pick([roomy, tight], rejects=stats).model == "a-roomy"
