"""Exercise both public API adapters without contacting providers."""

import pytest

from smart_ai_router import helper_models
from smart_ai_router.api.proxy import _classifier_targets
from tests.test_proxy_failover import _client, _spec

OPUS = "openrouter/anthropic/claude-opus-5.5"
SONNET = "openrouter/anthropic/claude-sonnet-5"
HAIKU = "openrouter/anthropic/claude-haiku-4.5"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_EXPLICIT_ONLY_MODELS", "Sonnet, opus")
    c = _client(monkeypatch)
    for name in (OPUS, SONNET, HAIKU):
        c.store.upsert_model(_spec(name, cost=2 if name != HAIKU else 6))
    return c


def run(client, endpoint, model, *, stream=False):
    if endpoint == "responses":
        body = {"model": model, "input": "Refactor this Python parser.", "store": False}
    else:
        body = {
            "model": model,
            "messages": [{"role": "user", "content": "Refactor this Python parser."}],
        }
    return client.post(f"/v1/{endpoint}", json={**body, "stream": stream})


@pytest.mark.parametrize("endpoint", ["chat/completions", "responses"])
def test_automatic_failover_excludes_both_families(client, endpoint):
    assert run(client, endpoint, "smart-auto").status_code == 200
    assert client.sent == ["cheap-coder", "dear-coder"]


def test_provider_pool_does_not_opt_in(client):
    assert run(client, "chat/completions", "smart-anthropic").status_code == 200
    assert client.sent == [HAIKU.removeprefix("openrouter/")]


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        ("smart-sonnet", SONNET),
        ("smart-opus", OPUS),
        (OPUS, OPUS),
        (SONNET.removeprefix("openrouter/"), SONNET),
    ],
)
def test_explicit_family_and_exact_names_still_work(client, requested, expected):
    assert run(client, "chat/completions", requested, stream=True).status_code == 200
    assert client.sent == [expected.removeprefix("openrouter/")]


def test_explicit_request_cannot_bypass_the_hard_denylist(client, monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_MODEL_DENYLIST", "opus")
    assert run(client, "chat/completions", "smart-opus").status_code == 422
    assert client.sent == []


def test_unknown_explicit_model_does_not_silently_autoroute(client):
    assert (
        run(client, "chat/completions", "anthropic/claude-opus-typo").status_code == 422
    )
    assert client.sent == []


def test_helper_does_not_use_a_restricted_setting_pin(client, monkeypatch):
    cr = client.app.state.capability_router
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_REFINE_MODEL", OPUS)
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_MODEL", SONNET)
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_FALLBACK", OPUS)
    assert helper_models.resolve(helper_models.REFINE, cr) is None
    assert _classifier_targets(cr) == []
