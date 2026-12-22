"""A retry can name the models that already failed it, and the router routes around them.

The crews app asks again when a reply is cut off or unusable. Without this the
classifier, picking on price, hands the retry to the same model. The field is
non-standard (like `agent`), so it is stripped before the request is forwarded.
"""

import warnings

import httpx
import pytest
from fastapi.testclient import TestClient

from smart_ai_router.api.app import create_app
from smart_ai_router.api.proxy import _models_named
from smart_ai_router.facade import CapabilityRouter
from smart_ai_router.models import ModelSpec
from smart_ai_router.store.sqlite_store import SqliteStore

_PROFILE = {"software_engineering": 0.95, "general_knowledge": 0.75}
_OK = {
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
}


def _spec(value, cost) -> ModelSpec:
    return ModelSpec(
        value=value,
        provider="openrouter",
        ctx_k=200,
        reliability=1.0,
        tools=True,
        cost=cost,
        profile=dict(_PROFILE),
        competence={"coding": 0.95, "reasoning": 0.8, "docs": 0.8, "general": 0.8},
    )


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("SMART_ROUTER_API_KEYS", raising=False)
    monkeypatch.delenv("SMART_ROUTER_MODEL_DENYLIST", raising=False)
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_MODEL", "")
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_FALLBACK", "")
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_REFINE_MODEL", "")
    sent: list[dict] = []

    async def fake_post(self, url, **kw):
        sent.append(kw["json"])
        return httpx.Response(200, json=_OK, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    store = SqliteStore(":memory:")
    store.upsert_model(_spec("openrouter/mistralai/cheap-coder", cost=1))
    store.upsert_model(_spec("openrouter/acme/dear-coder", cost=5))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        c = TestClient(create_app(CapabilityRouter(store=store)))
    c.sent = sent
    return c


def _chat(c, **extra):
    return c.post(
        "/v1/chat/completions",
        json={
            "model": "auto",
            "stream": False,
            "messages": [{"role": "user", "content": "Refactor this Python parser."}],
            **extra,
        },
    )


def test_without_the_field_the_cheapest_model_answers(client):
    assert _chat(client).status_code == 200
    assert client.sent[-1]["model"] == "mistralai/cheap-coder"


@pytest.mark.parametrize(
    "named",
    [
        "mistralai/cheap-coder",
        "openrouter/mistralai/cheap-coder",
        "MistralAI/Cheap-Coder",
    ],
)
def test_a_named_model_is_not_picked_again(client, named):
    r = _chat(client, exclude_models=[named])
    assert r.status_code == 200
    assert client.sent[-1]["model"] == "acme/dear-coder"


def test_the_field_is_not_forwarded_to_the_provider(client):
    _chat(client, exclude_models=["mistralai/cheap-coder"])
    assert "exclude_models" not in client.sent[-1]


def test_excluding_every_model_fails_instead_of_repeating_one(client):
    r = _chat(client, exclude_models=["mistralai/cheap-coder", "acme/dear-coder"])
    assert r.status_code >= 400
    assert client.sent == []


@pytest.mark.parametrize("junk", ["mistralai/cheap-coder", {"a": 1}, 7, [None, 3, ""]])
def test_a_malformed_field_is_ignored(client, junk):
    assert _chat(client, exclude_models=junk).status_code == 200
    assert client.sent[-1]["model"] == "mistralai/cheap-coder"


def test_a_partial_name_does_not_match():
    catalog = [_spec("openrouter/acme/coder-large", 1)]
    assert _models_named(["coder"], catalog) == set()
    assert _models_named(["acme/coder-large"], catalog) == {
        "openrouter/acme/coder-large"
    }


def _remember_dear_answered_last(monkeypatch):
    """Cache affinity on, with the dearer model recorded as last answering."""
    from smart_ai_router import cache_affinity

    tracker = cache_affinity.AffinityTracker()
    monkeypatch.setattr(cache_affinity, "tracker", tracker)
    monkeypatch.setenv("SMART_ROUTER_CACHE_AFFINITY", "on")
    monkeypatch.setenv("SMART_ROUTER_CACHE_AFFINITY_MIN_TOKENS", "0")
    messages = [{"role": "user", "content": "Refactor this Python parser."}]
    tracker.remember("", messages, "openrouter/acme/dear-coder")


def test_cache_affinity_keeps_the_last_model_when_nothing_is_excluded(
    client, monkeypatch
):
    _remember_dear_answered_last(monkeypatch)
    assert _chat(client).status_code == 200
    assert client.sent[-1]["model"] == "acme/dear-coder"


def test_cache_affinity_does_not_pin_a_retry_to_an_excluded_model(client, monkeypatch):
    _remember_dear_answered_last(monkeypatch)
    r = _chat(client, exclude_models=["acme/dear-coder"])
    assert r.status_code == 200
    assert client.sent[-1]["model"] == "mistralai/cheap-coder"
