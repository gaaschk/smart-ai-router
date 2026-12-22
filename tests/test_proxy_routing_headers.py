"""Integration tests for the routing headers and caveat the proxy emits.

The router now knows something the old one couldn't: that *nothing available*
clears the bar a prompt sets. That knowledge is worthless unless it reaches the
caller, so these tests pin the wire contract — the profile, the reason, the
qualified flag, and the caveat prepended to an under-qualified answer.
"""

import json
import warnings

import httpx
import pytest
from fastapi.testclient import TestClient

from smart_ai_router import ops_shadow
from smart_ai_router.api.app import create_app
from smart_ai_router.facade import CapabilityRouter
from smart_ai_router.models import ModelSpec
from smart_ai_router.store.sqlite_store import SqliteStore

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


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("SMART_ROUTER_API_KEYS", raising=False)
    monkeypatch.delenv("SMART_ROUTER_MODEL_DENYLIST", raising=False)
    # No classifier models configured → the chain is empty and the keyword
    # profiler runs, so these tests never touch a network classifier.
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_MODEL", "")
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_FALLBACK", "")
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_REFINE_MODEL", "")

    sent: list[dict] = []

    async def fake_post(self, url, **kwargs):
        sent.append(kwargs.get("json") or {})
        return httpx.Response(200, json=_REPLY, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    store = SqliteStore(":memory:")
    store.upsert_model(
        ModelSpec(
            value="openrouter/cheap-coder",
            provider="openrouter",
            cost=1,
            ctx_k=200,
            reliability=1.0,
            tools=True,
            profile={
                "software_engineering": 0.95,
                "law_regulatory": 0.55,
                "medicine_health": 0.50,
                "general_knowledge": 0.70,
            },
            competence={"coding": 0.95, "reasoning": 0.55, "docs": 0.7, "general": 0.7},
        )
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        c = TestClient(create_app(CapabilityRouter(store=store)))
    c.sent = sent  # forwarded bodies, for asserting what the provider saw
    c.store = store  # for asserting what landed in the usage log
    return c


def _chat(client, prompt):
    return client.post(
        "/v1/chat/completions",
        json={
            "model": "auto",
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
        },
    )


def test_headers_carry_the_profile_and_the_reason(client):
    r = _chat(client, "Write a Python function to reverse a linked list.")
    assert r.status_code == 200
    assert r.headers["X-Routed-Model"] == "openrouter/cheap-coder"
    assert r.headers["X-Qualified"] == "true"
    assert r.headers["X-Prompt-Profile"]  # human-readable profile
    assert r.headers["X-Routing-Why"]  # the binding constraint
    assert r.headers["X-Classifier"] == "keyword"
    # Legacy headers still populated, derived from the profile.
    assert r.headers["X-Domain"] in {"coding", "docs", "reasoning", "general"}
    assert r.headers["X-Complexity"] in {"trivial", "moderate", "hard", "expert"}


def test_qualified_answer_carries_no_caveat(client):
    r = _chat(client, "Write a Python function to reverse a linked list.")
    assert r.headers["X-Escalated"] == "false"
    assert r.json()["choices"][0]["message"]["content"] == "answer."


def test_underqualified_answer_is_flagged_and_caveated(client):
    # The prompt from the transcript that started this: high-stakes regulatory
    # depth, answered confidently by a model with a 0.55 law score.
    r = _chat(
        client,
        "Analyze the statutory and regulatory liability of an autonomous reactor "
        "control system under the licensing regimes of 48 jurisdictions, citing "
        "the controlling provisions for each.",
    )
    assert r.status_code == 200
    assert r.headers["X-Qualified"] == "false"
    assert r.headers["X-Escalated"] == "true"

    content = r.json()["choices"][0]["message"]["content"]
    assert content.endswith("answer.")
    assert "no available model clears that bar" in content
    assert "unverified" in content


def test_headers_survive_an_unencodable_profile(client):
    # Header values must be latin-1; the profile string is built from field
    # labels, so a non-ascii label would 500 every response.
    r = _chat(client, "Explain the GDPR joint-controller test for a data broker.")
    assert r.status_code == 200
    r.headers["X-Prompt-Profile"].encode("latin-1")


def test_forwarded_body_keeps_the_provider_model_id(client):
    _chat(client, "Write a Python function to reverse a linked list.")
    assert client.sent[-1]["model"] == "cheap-coder"  # provider prefix stripped
    assert client.sent[-1]["max_tokens"] > 0  # generous default applied


def test_usage_log_records_the_profile_that_routed(client):
    """The profile is what chose the model, so it is what has to be recorded:
    (domain, complexity) is too lossy to replay a routing decision from, and
    replaying real decisions is how a profiling change gets judged."""
    _chat(
        client,
        "Analyze the regulatory and safety implications of an autonomous reactor "
        "control system under the licensing regimes of 48 jurisdictions.",
    )
    rows = client.store.usage_profiles()
    assert len(rows) == 1
    recorded = rows[0]["profile"]
    assert recorded["stakes"] in {"low", "medium", "high"}
    assert recorded["domains"]  # at least one named field, with its depth
    assert all({"field", "depth"} == set(d) for d in recorded["domains"])

    # And it round-trips into the same requirements the router actually used.
    from smart_ai_router.taxonomy import normalize_profile

    replayed = normalize_profile(recorded)
    assert replayed is not None
    assert replayed.requirements()


def test_usage_log_profile_matches_the_header_the_caller_saw(client):
    """The recorded profile and the X-Prompt-Profile header must describe the
    same decision, or the audit replays something the user was never told."""
    r = _chat(client, "Write a Python function to reverse a linked list.")
    from smart_ai_router.taxonomy import normalize_profile

    recorded = normalize_profile(client.store.usage_profiles()[0]["profile"])
    assert recorded.describe() == r.headers["X-Prompt-Profile"]


def test_usage_log_records_which_classifier_ran(client):
    """The header already says which classifier profiled one request; the log is
    what turns that into a rate, which is the only form in which "the configured
    model stopped answering and nobody noticed" is visible."""
    r = _chat(client, "Write a Python function to reverse a linked list.")
    assert r.headers["X-Classifier"] == "keyword"  # no models configured here
    rows = client.store.recent_usage("", "1970-01-01T00:00:00+00:00")
    assert [row.classifier for row in rows] == ["keyword"]


def test_usage_log_classifier_matches_the_header(client):
    """An empty prompt is profiled as "default" rather than by any classifier —
    a distinct value, so it can't be mistaken for a fallback."""
    r = _chat(client, "")
    rows = client.store.recent_usage("", "1970-01-01T00:00:00+00:00")
    assert rows[0].classifier == r.headers["X-Classifier"] == "default"


def test_classifier_budget_is_applied_at_chat_endpoint(client, monkeypatch):
    import asyncio

    from smart_ai_router.llm_classifier import ClassifierTarget
    from smart_ai_router.taxonomy import DomainNeed, PromptProfile

    monkeypatch.setattr(
        "smart_ai_router.api.proxy._classifier_targets",
        lambda _router: [ClassifierTarget("local", "http://local/v1", "", "llm")],
    )

    finished = []

    async def slow_profile(*_args, **_kwargs):
        await asyncio.sleep(0.15)
        finished.append(True)
        return PromptProfile(domains=(DomainNeed("general_knowledge", "surface"),))

    monkeypatch.setattr(
        "smart_ai_router.llm_classifier.classify_profile_llm", slow_profile
    )
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_BUDGET_MS", "0")
    baseline = _chat(client, "Write a Python function to reverse a linked list.")
    assert baseline.status_code == 200
    assert baseline.headers["X-Classifier"] == "llm"

    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_BUDGET_MS", "25")
    bounded = _chat(client, "Write a Python function to reverse a linked list.")
    assert bounded.status_code == 200
    assert bounded.headers["X-Classifier"] == "keyword"
    assert bounded.headers["X-Routed-Model"] == baseline.headers["X-Routed-Model"]
    assert len(client.sent) == 2
    assert finished == [True]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mode", [None, "on", "off"])
def test_gbrain_request_opt_out(client, monkeypatch, stream, mode):
    from contextlib import asynccontextmanager
    from unittest.mock import Mock

    from smart_ai_router.api import proxy

    messages = [
        {"role": "user", "content": "Write a Python function to reverse a linked list."}
    ]
    enrich = Mock(
        return_value=messages + [{"role": "system", "content": "Memory fixture"}]
    )
    remember = Mock()
    monkeypatch.setattr(proxy, "_enrich_with_gbrain_context", enrich)
    monkeypatch.setattr(proxy, "_schedule_gbrain_save_back", remember)

    @asynccontextmanager
    async def fake_stream(self, method, url, **kwargs):
        client.sent.append(kwargs["json"])
        assert "x-smart-router-memory" not in {k.lower() for k in kwargs["headers"]}

        class Reply:
            status_code = 200

            async def aiter_raw(self):
                yield b'data: {"choices":[{"delta":{"content":"answer."},"finish_reason":"stop"}]}\n\n'
                yield b"data: [DONE]\n\n"

        yield Reply()

    monkeypatch.setattr(httpx.AsyncClient, "stream", fake_stream)
    response = client.post(
        "/v1/chat/completions",
        headers={} if mode is None else {"X-Smart-Router-Memory": mode},
        json={
            "model": "smart-auto",
            "agent": False,
            "messages": messages,
            "stream": stream,
        },
    )
    assert response.status_code == 200
    assert response.headers["X-Smart-Router-Memory"] == (mode or "on")
    if mode == "off":
        enrich.assert_not_called()
        remember.assert_not_called()
        assert client.sent[-1]["messages"] == messages
    else:
        enrich.assert_called_once()
        remember.assert_called_once()
        assert client.sent[-1]["messages"][-1]["content"] == "Memory fixture"


def test_invalid_gbrain_memory_header_is_rejected(client):
    response = client.post(
        "/v1/chat/completions",
        headers={"X-Smart-Router-Memory": "maybe"},
        json={"model": "smart-auto", "messages": []},
    )
    assert response.status_code == 400
    assert client.sent == []


def test_request_trace_correlation_and_safe_error(client, monkeypatch, capsys):
    import json
    from uuid import uuid4

    request_id = str(uuid4())

    async def fail(self, url, **kwargs):
        raise httpx.ReadTimeout("provider-secret")

    monkeypatch.setattr(httpx.AsyncClient, "post", fail)
    response = client.post(
        "/v1/chat/completions",
        headers={"X-Request-ID": request_id, "X-Smart-Router-Memory": "off"},
        json={
            "messages": [{"role": "user", "content": "private prompt sentinel"}],
            "agent": False,
        },
    )
    assert response.status_code == 502
    assert response.headers["x-request-id"] == request_id
    records = [
        line.removeprefix("[request_trace] ")
        for line in capsys.readouterr().err.splitlines()
        if line.startswith("[request_trace] ")
    ]
    assert all(
        "provider-secret" not in line and "private prompt sentinel" not in line
        for line in records
    )
    entries = [json.loads(line) for line in records]
    assert all(e["request_id"] == request_id and e["elapsed_ms"] >= 0 for e in entries)
    assert [e["event"] for e in entries] == [
        "request_received",
        "model_selected",
        "upstream_start",
        "upstream_end",
        "upstream_fallback",
        "response_headers",
        "first_response_bytes",
        "request_end",
    ]
    assert entries[3]["error_kind"] == "ReadTimeout"
    assert entries[-1]["outcome"] == "http_error" and entries[-1]["status"] == 502


def test_request_trace_replaces_invalid_client_ids(client, capsys):
    from uuid import UUID

    response = client.post(
        "/v1/chat/completions",
        headers={"X-Request-ID": "not-for-logs", "X-Smart-Router-Memory": "invalid"},
        json={},
    )
    assert response.status_code == 400
    UUID(response.headers["x-request-id"])
    assert "not-for-logs" not in capsys.readouterr().err


def request_body(monkeypatch):
    system = "A fixed system template"
    fmt = {"type": "json_schema", "json_schema": {"strict": True}}
    monkeypatch.setattr(ops_shadow, "_SYSTEM", ops_shadow._digest(system))
    monkeypatch.setattr(
        ops_shadow,
        "_SCHEMAS",
        {ops_shadow._digest(json.dumps(fmt, sort_keys=True, separators=(",", ":")))},
    )
    return {
        "model": "smart-auto",
        "agent": False,
        "stream": False,
        "messages": [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "situation": "call_failed",
                        "observations": [],
                        "shell_enabled": False,
                    }
                ),
            },
        ],
        "response_format": fmt,
    }


def metrics(*, correct, latency, samples=30):
    return {
        "samples": samples,
        "correct": correct,
        "on_time": 0.97,
        "p95_seconds": latency,
        "usd_per_correct_on_time": 0.001,
    }


def test_match_is_opt_in_to_the_existing_contract(monkeypatch):
    body = request_body(monkeypatch)
    assert ops_shadow.matches(body, authenticated=True, memory_off=True)
    assert not ops_shadow.matches(body, authenticated=False, memory_off=True)
    assert not ops_shadow.matches(body, authenticated=True, memory_off=False)
    for other in (
        {**body, "model": "smart-anthropic"},
        {**body, "stream": True},
        {**body, "response_format": {"type": "json_object"}},
        {
            **body,
            "messages": [
                {"role": "system", "content": "different"},
                body["messages"][1],
            ],
        },
        {
            **body,
            "messages": [
                body["messages"][0],
                {"role": "user", "content": "bad JSON"},
            ],
        },
    ):
        assert not ops_shadow.matches(other, authenticated=True, memory_off=True)


def test_weights_can_trade_speed_against_correctness_without_overriding_floors():
    rows = {
        "fast": metrics(correct=0.86, latency=4),
        "accurate": metrics(correct=0.98, latency=6),
        "wrong": metrics(correct=0.50, latency=1),
        "late": metrics(correct=1, latency=31),
        "insufficient": metrics(correct=1, latency=1, samples=3),
    }
    assert [m for m, _ in ops_shadow.ranked_evidence(json.dumps({"models": rows}))] == [
        "accurate",
        "fast",
    ]
    weights = {"correct": 1, "on_time": 0, "latency": 10, "cost": 0}
    assert [
        m
        for m, _ in ops_shadow.ranked_evidence(
            json.dumps(
                {
                    "models": rows,
                    "weights": weights,
                }
            )
        )
    ] == ["fast", "accurate"]
    assert not ops_shadow.ranked_evidence("{}")


@pytest.mark.parametrize(
    "policy",
    [
        "[]",
        '{"weights": {}}',
        '{"models": {"m": []}}',
        '{"models": {"m": {"samples": 20, "correct": NaN}}}',
    ],
)
def test_invalid_evidence_is_rejected(policy):
    with pytest.raises(ValueError):
        ops_shadow.ranked_evidence(policy)


def test_operations_shadow_never_changes_live_pick_or_dispatches_again(
    client, monkeypatch, capsys
):
    import json

    from smart_ai_router.taxonomy import DomainNeed, PromptProfile

    body = request_body(monkeypatch)
    monkeypatch.setenv("SMART_ROUTER_API_KEYS", "test-admin-key")
    monkeypatch.setenv("SMART_ROUTER_OPERATIONS_ROUTING_SHADOW", "true")
    monkeypatch.setenv(
        "SMART_ROUTER_OPERATIONS_SHADOW_EVIDENCE",
        json.dumps(
            {
                "models": {
                    "openrouter/predictable": metrics(correct=0.97, latency=6),
                }
            }
        ),
    )
    for name, price in (("cheap-coder", 1), ("predictable", 4)):
        client.store.upsert_model(
            ModelSpec(
                value=f"openrouter/{name}",
                provider="openrouter",
                cost=price,
                ctx_k=200,
                structured_outputs=True,
                profile={"general_knowledge": 0.95, "software_engineering": 0.95},
            )
        )

    calls = []

    async def classify(*_args, **_kwargs):
        calls.append(1)
        return PromptProfile(
            domains=(DomainNeed("general_knowledge", "surface"),)
        ), "llm"

    monkeypatch.setattr(
        "smart_ai_router.api.proxy.classify_profile_two_speed", classify
    )
    r = client.post(
        "/v1/chat/completions",
        json=body,
        headers={
            "Authorization": "Bearer test-admin-key",
            "X-Smart-Router-Memory": "off",
        },
    )
    assert r.status_code == 200
    assert r.headers["X-Routed-Model"] == "openrouter/cheap-coder"
    assert calls == [1]
    assert [b["model"] for b in client.sent] == ["cheap-coder"]
    records = [
        json.loads(line.removeprefix("[request_trace] "))
        for line in capsys.readouterr().err.splitlines()
        if line.startswith("[request_trace] ")
    ]
    (event,) = [row for row in records if row["event"] == "operations_routing_shadow"]
    assert event["actual_model"] == event["profile_model"] == "openrouter/cheap-coder"
    assert event["weighted_model"] == "openrouter/predictable"
    assert event["classification_ms"] >= 0


def _shadow_events(capsys):
    return [
        json.loads(line.removeprefix("[request_trace] "))
        for line in capsys.readouterr().err.splitlines()
        if line.startswith("[request_trace] ")
    ]


def _install_shadow_challenger(client, monkeypatch):
    from smart_ai_router.taxonomy import DomainNeed, PromptProfile

    client.store.upsert_model(
        ModelSpec(
            value="openrouter/law-model",
            provider="openrouter",
            cost=2,
            ctx_k=200,
            reliability=1.0,
            profile={"law_regulatory": 1.0},
        )
    )

    async def classify(*_args, **_kwargs):
        return PromptProfile(
            domains=(DomainNeed("law_regulatory", "specialist"),)
        ), "llm"

    monkeypatch.setattr(
        "smart_ai_router.api.proxy.classify_profile_two_speed", classify
    )


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/responses"])
def test_routing_shadow_compares_without_dispatching_keyword_pick(
    client, monkeypatch, capsys, path
):
    _install_shadow_challenger(client, monkeypatch)
    monkeypatch.setenv("SMART_ROUTER_ROUTING_SHADOW", "true")
    sentinel = "Write a Python function. Private prompt sentinel."
    body = {"model": "smart-auto", "stream": False}
    if path == "/v1/responses":
        body.update(input=sentinel, store=False)
    else:
        body.update(agent=False, messages=[{"role": "user", "content": sentinel}])
    r = client.post(path, json=body, headers={"X-Smart-Router-Memory": "off"})
    assert r.status_code == 200
    assert r.headers["X-Routed-Model"] == "openrouter/law-model"
    assert [b["model"] for b in client.sent] == ["law-model"]
    records = _shadow_events(capsys)
    (event,) = [row for row in records if row["event"] == "routing_shadow"]
    assert event["request_id"] == r.headers["X-Request-ID"]
    assert event["actual_model"] == "openrouter/law-model"
    assert event["keyword_model"] == "openrouter/cheap-coder"
    assert event["mode"] == "open_pool"
    assert event["actual_qualified"] and event["keyword_qualified"]
    assert event["classification_ms"] >= 0 and event["comparison_ms"] >= 0
    assert sentinel not in json.dumps(records)


def test_routing_shadow_honors_pinned_pool_and_cooldown_fallback(
    client, monkeypatch, capsys
):
    _install_shadow_challenger(client, monkeypatch)
    monkeypatch.setenv("SMART_ROUTER_ROUTING_SHADOW", "true")
    client.store.upsert_model(
        ModelSpec(
            value="ollama/excluded-cheap",
            provider="ollama",
            cost=0,
            ctx_k=200,
            reliability=1.0,
            profile={"software_engineering": 1.0, "law_regulatory": 1.0},
        )
    )
    monkeypatch.setattr(
        client.app.state.capability_router,
        "cooling_models",
        lambda **_: {"openrouter/law-model", "openrouter/cheap-coder"},
    )
    r = client.post(
        "/v1/chat/completions",
        json={
            "model": "smart-openrouter",
            "agent": False,
            "messages": [{"role": "user", "content": "Write a Python function."}],
        },
    )
    assert r.status_code == 200
    (event,) = [
        row for row in _shadow_events(capsys) if row["event"] == "routing_shadow"
    ]
    assert event["mode"] == "pinned_pool"
    assert event["actual_model"] == "openrouter/law-model"
    assert event["keyword_model"] == "openrouter/cheap-coder"
    assert [b["model"] for b in client.sent] == ["law-model"]


def test_routing_shadow_disabled_and_shadow_failure_are_observational(
    client, monkeypatch, capsys
):
    _install_shadow_challenger(client, monkeypatch)

    def broken(_text):
        raise ValueError("private shadow error")

    monkeypatch.setattr("smart_ai_router.api.proxy.classify_profile", broken)
    monkeypatch.setenv("SMART_ROUTER_ROUTING_SHADOW", "false")
    assert _chat(client, "Write a Python function.").status_code == 200
    assert not any(row["event"] == "routing_shadow" for row in _shadow_events(capsys))

    monkeypatch.setenv("SMART_ROUTER_ROUTING_SHADOW", "true")
    assert _chat(client, "Write a Python function.").status_code == 200
    (event,) = [
        row for row in _shadow_events(capsys) if row["event"] == "routing_shadow"
    ]
    assert event["outcome"] == "comparison_failed"
    assert event["keyword_model"] is None
    assert "private shadow error" not in json.dumps(event)
    assert [b["model"] for b in client.sent] == ["law-model", "law-model"]


def test_routing_shadow_reports_when_live_already_uses_keywords(
    client, monkeypatch, capsys
):
    monkeypatch.setenv("SMART_ROUTER_ROUTING_SHADOW", "true")
    r = _chat(client, "Write a Python function.")
    assert r.status_code == 200
    (event,) = [
        row for row in _shadow_events(capsys) if row["event"] == "routing_shadow"
    ]
    assert event["classifier"] == "keyword"
    assert event["actual_model"] == event["keyword_model"] == "openrouter/cheap-coder"
    assert len(client.sent) == 1


def test_routing_shadow_streams_only_live_pick_within_key_scope(
    client, monkeypatch, capsys
):
    from contextlib import asynccontextmanager

    from smart_ai_router.scope import ModelScope

    _install_shadow_challenger(client, monkeypatch)
    monkeypatch.setenv("SMART_ROUTER_ROUTING_SHADOW", "true")
    monkeypatch.setattr(
        "smart_ai_router.api.proxy._request_scope",
        lambda _request: ModelScope(allow=("law-model",)),
    )

    @asynccontextmanager
    async def fake_stream(self, method, url, **kwargs):
        client.sent.append(kwargs["json"])

        class Reply:
            status_code = 200

            async def aiter_raw(self):
                yield b'data: {"choices":[{"delta":{"content":"answer."},"finish_reason":"stop"}]}\n\n'
                yield b"data: [DONE]\n\n"

        yield Reply()

    monkeypatch.setattr(httpx.AsyncClient, "stream", fake_stream)
    r = client.post(
        "/v1/chat/completions",
        json={
            "model": "smart-auto",
            "agent": False,
            "stream": True,
            "messages": [{"role": "user", "content": "Write a Python function."}],
        },
        headers={"X-Smart-Router-Memory": "off"},
    )
    assert r.status_code == 200 and "data: [DONE]" in r.text
    assert [b["model"] for b in client.sent] == ["law-model"]
    (event,) = [
        row for row in _shadow_events(capsys) if row["event"] == "routing_shadow"
    ]
    assert event["actual_model"] == event["keyword_model"] == "openrouter/law-model"
    assert event["actual_qualified"] is True
    assert event["keyword_qualified"] is False


def test_routing_shadow_labels_selection_failure_without_forwarding(
    client, monkeypatch, capsys
):
    from smart_ai_router.scope import ModelScope

    monkeypatch.setenv("SMART_ROUTER_ROUTING_SHADOW", "true")
    monkeypatch.setattr(
        "smart_ai_router.api.proxy._request_scope",
        lambda _request: ModelScope(deny=("openrouter/",)),
    )
    r = _chat(client, "Write a Python function.")
    assert r.status_code == 422
    assert not client.sent
    (event,) = [
        row for row in _shadow_events(capsys) if row["event"] == "routing_shadow"
    ]
    assert event["outcome"] == "live_selection_failed"
    assert event["request_id"] == r.headers["X-Request-ID"]


def _install_bump_shadow_models(client, monkeypatch):
    from smart_ai_router.taxonomy import DomainNeed, PromptProfile

    for value, cost_in, score in (
        ("openrouter/sonnet-like", 2.0, 0.917),
        ("openrouter/opus-like", 5.0, 0.955),
    ):
        client.store.upsert_model(
            ModelSpec(
                value=value,
                provider="openrouter",
                cost=5,
                ctx_k=200,
                reliability=1.0,
                cost_input=cost_in,
                cost_output=cost_in * 5,
                profile={"law_regulatory": score},
            )
        )

    async def classify(*_args, **_kwargs):
        return PromptProfile(
            domains=(DomainNeed("law_regulatory", "specialist"),),
            demands=frozenset({"factual_precision"}),
            stakes="high",
        ), "llm"

    monkeypatch.setattr(
        "smart_ai_router.api.proxy.classify_profile_two_speed", classify
    )


def test_bump_cap_shadow_traces_the_candidate_without_dispatching_it(
    client, monkeypatch, capsys
):
    _install_bump_shadow_models(client, monkeypatch)
    monkeypatch.setenv("SMART_ROUTER_SHADOW_MAX_REQUIREMENT_BUMP", "0.06")
    sentinel = "Private bump shadow sentinel."
    r = _chat(client, sentinel)
    assert r.status_code == 200
    # Live routing still uses the default cap: 0.85 + 0.08 = the frontier bar.
    assert r.headers["X-Routed-Model"] == "openrouter/opus-like"
    assert [b["model"] for b in client.sent] == ["opus-like"]
    records = _shadow_events(capsys)
    (event,) = [row for row in records if row["event"] == "bump_cap_shadow"]
    assert event["request_id"] == r.headers["X-Request-ID"]
    assert event["live_cap"] == 0.08 and event["candidate_cap"] == 0.06
    assert event["live_bar"] == 0.93 and event["candidate_bar"] == 0.91
    assert event["actual_model"] == "openrouter/opus-like"
    assert event["candidate_model"] == "openrouter/sonnet-like"
    assert event["changed"] and event["candidate_qualified"]
    assert event["actual_input_per_m"] == 5.0
    assert event["candidate_input_per_m"] == 2.0
    assert event["est_tokens"] > 0
    assert sentinel not in json.dumps(records)


def test_bump_cap_shadow_is_off_by_default_and_when_it_matches_live(
    client, monkeypatch, capsys
):
    _install_bump_shadow_models(client, monkeypatch)
    assert _chat(client, "hello").status_code == 200
    monkeypatch.setenv("SMART_ROUTER_SHADOW_MAX_REQUIREMENT_BUMP", "0.08")
    assert _chat(client, "hello").status_code == 200
    assert not any(row["event"] == "bump_cap_shadow" for row in _shadow_events(capsys))


def test_bump_cap_shadow_failure_is_observational(client, monkeypatch, capsys):
    _install_bump_shadow_models(client, monkeypatch)
    monkeypatch.setenv("SMART_ROUTER_SHADOW_MAX_REQUIREMENT_BUMP", "0.06")

    def broken(*_args, **_kwargs):
        raise ValueError("private shadow error")

    monkeypatch.setattr("smart_ai_router.api.proxy.max_bump_setting", broken)
    r = _chat(client, "hello")
    assert r.status_code == 200
    assert r.headers["X-Routed-Model"] == "openrouter/opus-like"
    (event,) = [
        row for row in _shadow_events(capsys) if row["event"] == "bump_cap_shadow"
    ]
    assert event["outcome"] == "comparison_failed"
    assert "private shadow error" not in json.dumps(event)


def test_slow_gbrain_does_not_block_the_event_loop(client, monkeypatch):
    """gbrain is a blocking subprocess; other requests must keep being served."""
    import asyncio
    import threading

    from smart_ai_router.api import proxy

    loop_ran = threading.Event()
    seen = []

    def enrich(messages, *args, **kwargs):
        # Only a free event loop can run the callback while we wait here.
        client.loop.call_soon_threadsafe(loop_ran.set)
        seen.append(loop_ran.wait(timeout=2))
        return messages

    monkeypatch.setattr(proxy, "_enrich_with_gbrain_context", enrich)

    async def check():
        client.loop = asyncio.get_running_loop()
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
            return await http.request(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "smart-auto",
                    "agent": False,
                    "messages": [{"role": "user", "content": "Reverse a list."}],
                },
            )

    asyncio.run(check())
    assert seen == [True]
