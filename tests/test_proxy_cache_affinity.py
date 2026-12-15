"""The proxy keeps a conversation's previous model only when it still fits."""

from types import SimpleNamespace

import pytest

from smart_ai_router.api import proxy


def _decision(model, qualified=True):
    return SimpleNamespace(model=model, qualified=qualified, explored=False)


class _Router:
    def __init__(self, prices):
        self.prices = prices

    def get_model(self, value):
        if value not in self.prices:
            return None
        return SimpleNamespace(value=value, cost_input=self.prices[value])


def _apply(mode="on", previous="prev", est_tokens=10_000, prices=None, **kw):
    prices = prices if prices is not None else {"prev": 3.0, "new": 1.0}
    picked = []

    def pick(spec, exclude):
        picked.append(spec.value)
        if kw.get("unqualified"):
            return _decision(spec.value, qualified=False)
        return _decision(spec.value)

    return proxy._apply_cache_affinity(
        SimpleNamespace(state=SimpleNamespace()),
        _Router(prices),
        mode=mode,
        decision=_decision("new"),
        previous=previous,
        est_tokens=est_tokens,
        candidates=kw.get("candidates"),
        pick=pick,
        exclude=kw.get("exclude", set()),
    ).model


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_CACHE_AFFINITY_MIN_TOKENS", "4000")
    monkeypatch.setenv("SMART_ROUTER_CACHE_AFFINITY_MAX_PRICE_RATIO", "4.0")


def test_on_keeps_a_qualified_previous_model():
    assert _apply() == "prev"


def test_shadow_never_changes_the_pick():
    assert _apply(mode="shadow") == "new"


@pytest.mark.parametrize(
    "kw",
    [
        {"previous": None},
        {"est_tokens": 100},
        {"exclude": {"prev"}},
        {"candidates": [SimpleNamespace(value="new")]},
        {"prices": {"prev": 5.0, "new": 1.0}},
        {"prices": {"prev": 1.0, "new": 0.0}},
        {"prices": {"new": 1.0}},
        {"unqualified": True},
    ],
)
def test_falls_back_to_the_new_pick(kw):
    assert _apply(**kw) == "new"
