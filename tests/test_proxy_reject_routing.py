"""Proxy wiring for reject-rate routing: outcomes recorded, counts and
exploration passed into selection, and an explored pick reported as such."""

import warnings

import httpx
import pytest
from fastapi.testclient import TestClient

from smart_ai_router import public_access as _public
from smart_ai_router import rejects as _rejects
from smart_ai_router.api.app import create_app
from smart_ai_router.facade import CapabilityRouter
from smart_ai_router.models import ModelSpec
from smart_ai_router.store.sqlite_store import SqliteStore

_KEY = "admin-secret-key"
_AUTH = {"Authorization": f"Bearer {_KEY}"}
_BROWSER = {"sec-fetch-site": "same-origin"}
_Q = "Write a Python function to reverse a linked list."
_HIGH = (
    "Analyze the statutory and regulatory liability of an autonomous reactor "
    "control system under the licensing regimes of 48 jurisdictions, citing "
    "the controlling provisions for each."
)
_REPLY = {
    "id": "cmpl-1",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "answer."},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
}


def _spec(value, cost, price, score):
    fields = (
        "software_engineering",
        "general_knowledge",
        "law_regulatory",
        "natural_science",
    )
    return ModelSpec(
        value=value,
        provider="openrouter",
        cost=cost,
        cost_input=price,
        cost_output=price,
        ctx_k=200,
        reliability=1.0,
        tools=True,
        profile={f: score for f in fields},
    )


GOOD = "openrouter/openai/gpt-good"
CHEAP = "openrouter/openai/gpt-cheap"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_API_KEYS", _KEY)
    monkeypatch.delenv("SMART_ROUTER_MODEL_DENYLIST", raising=False)
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_MODEL", "")
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_FALLBACK", "")
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_REFINE_MODEL", "")
    monkeypatch.setenv("SMART_ROUTER_EXPLORE_PERCENT", "0")
    monkeypatch.setenv("SMART_ROUTER_EXPLORE_MARGIN", "0.5")
    # The tracker is process-global; each test starts from no pending turns.
    monkeypatch.setattr(_rejects, "tracker", _rejects.TurnTracker())

    async def fake_post(self, url, **kwargs):
        return httpx.Response(200, json=_REPLY, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    store = SqliteStore(":memory:")
    store.upsert_model(_spec(GOOD, 3, 5.0, 0.95))
    # Cheaper and under every bar, but within the exploration margin.
    store.upsert_model(_spec(CHEAP, 1, 0.1, 0.30))
    cr = CapabilityRouter(store=store)
    calls: list[dict] = []
    for name in ("select", "select_from"):
        real = getattr(cr, name)

        def spy(*a, _real=real, **kw):
            calls.append(kw)
            return _real(*a, **kw)

        monkeypatch.setattr(cr, name, spy)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        c = TestClient(create_app(cr))
    c.store = store
    c.calls = calls
    return c


def _post(client, messages, *, model="auto", headers=_AUTH):
    return client.post(
        "/v1/chat/completions",
        json={"model": model, "messages": messages, "stream": False},
        headers=headers,
    )


def _two_turns(client, **kw):
    first = _post(client, [{"role": "user", "content": _Q}], **kw)
    assert first.status_code == 200
    second = _post(
        client,
        [
            {"role": "user", "content": _Q},
            {"role": "assistant", "content": "answer."},
            {"role": "user", "content": "that's wrong"},
        ],
        **kw,
    )
    assert second.status_code == 200
    return first


def _outcomes(store):
    return [
        dict(r)
        for r in store._conn.execute(
            "SELECT model, outcome, source FROM turn_outcome"
        ).fetchall()
    ]


def test_reask_records_a_reject_against_the_previous_model(client):
    first = _two_turns(client)
    rows = _outcomes(client.store)
    assert rows == [
        {
            "model": first.headers["X-Routed-Model"],
            "outcome": "reject",
            "source": "keyword",
        }
    ]
    assert all("rejects" in kw for kw in client.calls)


def test_anonymous_turns_record_nothing(client, monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_PUBLIC_CHAT", "true")
    monkeypatch.setenv("SMART_ROUTER_PUBLIC_DAILY_BUDGET", "5.00")
    monkeypatch.setenv("SMART_ROUTER_PUBLIC_MAX_TIER", "8")
    monkeypatch.setenv("SMART_ROUTER_PUBLIC_RL_MAX_REQ", "100")
    monkeypatch.setenv("SMART_ROUTER_PUBLIC_MAX_CONCURRENT", "0")
    _public.reset_rate_limits()
    _two_turns(client, headers=_BROWSER)
    assert _outcomes(client.store) == []


def test_explicit_model_records_nothing_and_skips_rejects(client, monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_EXPLICIT_ONLY_MODELS", "gpt-good")
    first = _two_turns(client, model=GOOD)
    assert first.headers["X-Routed-Model"] == GOOD
    assert _outcomes(client.store) == []
    assert client.calls and not any("rejects" in kw for kw in client.calls)


def test_exploration_is_flagged_and_logged(client, monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_EXPLORE_PERCENT", "100")
    r = _post(client, [{"role": "user", "content": _Q}])
    assert r.status_code == 200
    assert r.headers["X-Routed-Model"] == CHEAP
    assert r.headers["X-Explore"] == "true"
    # Exploring is not escalating: no caveat, still reported as qualified.
    assert r.headers["X-Qualified"] == "true"
    assert r.json()["choices"][0]["message"]["content"] == "answer."
    assert "exploring" in r.headers["X-Routing-Why"]
    row = client.store._conn.execute(
        "SELECT explored FROM usage_log ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    assert row["explored"] == 1


def test_high_stakes_never_explores(client, monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_EXPLORE_PERCENT", "100")
    r = _post(client, [{"role": "user", "content": _HIGH}])
    assert r.status_code == 200
    assert "X-Explore" not in r.headers


def test_vendor_pin_never_explores(client, monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_EXPLORE_PERCENT", "100")
    r = _post(client, [{"role": "user", "content": _Q}], model="smart-openai")
    assert r.status_code == 200
    assert r.headers["X-Routed-Model"] == GOOD
    assert "X-Explore" not in r.headers
    # Still ranked on rejects, just never explored.
    assert all("rejects" in kw and not kw.get("explore") for kw in client.calls)
