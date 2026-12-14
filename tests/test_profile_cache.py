"""The follow-up profile cache — don't re-classify 'continue'.

Two layers are pinned here:

  unit      is_continuation() decides which turns may reuse a profile, and the
            key binds a profile to one user's one conversation shape;
  end-to-end a real proxied two-turn conversation: the second, bare 'continue'
            turn reports the same profile with an '+cache' label and makes no
            classifier calls at all, while any turn carrying new work re-runs
            the classifier chain exactly as before.

Offline throughout — every provider call goes through a fake transport.
"""

from __future__ import annotations

import warnings

import httpx
import pytest
from fastapi.testclient import TestClient

from smart_ai_router import profile_cache
from smart_ai_router.api.app import create_app
from smart_ai_router.facade import CapabilityRouter
from smart_ai_router.models import ModelSpec, ProviderConfig
from smart_ai_router.store.sqlite_store import SqliteStore
from smart_ai_router.taxonomy import PromptProfile, DomainNeed

# ── is_continuation ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "continue",
        "Continue.",
        "yes",
        "ok",
        "OK!",
        "k",
        "you do it",
        "go ahead",
        "go on",
        "keep going",
        "proceed",
        "next",
        "sounds good",
        "lgtm",
        "thank you",
        "thanks!",
        "great, proceed",
        "yes, please continue",
        "ok then, go ahead",
        "try again",
        "do that",
        "  continue  ",
        "Let's do it",
        "carry on",
        "got it",
    ],
)
def test_bare_go_aheads_are_continuations(text):
    assert profile_cache.is_continuation(text)


@pytest.mark.parametrize(
    "text",
    [
        "unrelated: what's the capital of France?",
        "yes, but use postgres instead",
        "ok — now also write tests for it",
        "continue with the migration, not the API",
        "what about security?",
        "no",
        "stop",
        "wait",
        "rewrite the whole thing",
    ],
)
def test_turns_with_content_are_not_continuations(text):
    assert not profile_cache.is_continuation(text)


def test_an_oversized_turn_is_never_a_continuation():
    # Length is a hard cap, not a judgment call: anything past it classifies.
    assert not profile_cache.is_continuation("ok " * 40)


def test_empty_text_is_not_a_continuation():
    assert not profile_cache.is_continuation("")


# ── The key ───────────────────────────────────────────────────────────────────


def _convo(*turns):
    return [{"role": r, "content": t} for r, t in turns]


def test_key_binds_user_identity():
    a = profile_cache._key("alice", ["work", "continue"])
    b = profile_cache._key("bob", ["work", "continue"])
    assert a != b


def test_key_tracks_the_whole_user_prefix():
    base = profile_cache._key("u", ["one", "two"])
    assert profile_cache._key("u", ["one", "two", "three"]) != base
    assert profile_cache._key("u", ["one", "two"]) == base


def test_assistant_turns_do_not_change_the_key():
    # The user's side defines the conversation; a regenerated reply must still hit.
    a = _convo(("user", "work"), ("assistant", "draft one"), ("user", "continue"))
    b = _convo(("user", "work"), ("assistant", "draft two"), ("user", "continue"))
    assert profile_cache._user_turns(a) == profile_cache._user_turns(b)


def test_key_is_order_sensitive():
    assert profile_cache._key("u", ["a", "b"]) != profile_cache._key("u", ["b", "a"])


# ── lookup / store round-trip ─────────────────────────────────────────────────

_PROFILE = PromptProfile(domains=(DomainNeed("software_engineering", "practitioner"),))


def test_store_then_lookup_on_a_continuation():
    convo = _convo(("user", "build the migration"), ("assistant", "done"))
    profile_cache.store(
        "u", convo, _PROFILE, "llm", client_tools=False, has_image=False
    )
    hit = profile_cache.lookup(
        "u",
        convo + [{"role": "user", "content": "continue"}],
        client_tools=False,
        has_image=False,
    )
    assert hit is not None
    assert hit.profile is _PROFILE
    assert hit.classifier == "llm"  # suffix never stacks


def test_lookup_misses_without_a_prior_turn():
    assert (
        profile_cache.lookup(
            "u",
            _convo(("user", "continue")),
            client_tools=False,
            has_image=False,
        )
        is None
    )


def test_lookup_misses_when_the_new_turn_has_content():
    convo = _convo(("user", "build the migration"), ("assistant", "done"))
    profile_cache.store(
        "u", convo, _PROFILE, "llm", client_tools=False, has_image=False
    )
    assert (
        profile_cache.lookup(
            "u",
            convo + [{"role": "user", "content": "now the security review?"}],
            client_tools=False,
            has_image=False,
        )
        is None
    )


def test_lookup_misses_when_tools_or_images_changed():
    convo = _convo(("user", "build the migration"), ("assistant", "done"))
    profile_cache.store(
        "u", convo, _PROFILE, "llm", client_tools=False, has_image=False
    )
    with_tools = profile_cache.lookup(
        "u",
        convo + [{"role": "user", "content": "continue"}],
        client_tools=True,
        has_image=False,
    )
    assert with_tools is None
    with_image = profile_cache.lookup(
        "u",
        convo + [{"role": "user", "content": "continue"}],
        client_tools=False,
        has_image=True,
    )
    assert with_image is None


def test_a_run_of_continuations_keeps_hitting():
    convo = _convo(("user", "build the migration"))
    profile_cache.store(
        "u", convo, _PROFILE, "llm", client_tools=False, has_image=False
    )
    for word in ("continue", "ok", "next"):
        convo = convo + [
            {"role": "assistant", "content": "..."},
            {"role": "user", "content": word},
        ]
        hit = profile_cache.lookup("u", convo, client_tools=False, has_image=False)
        assert hit is not None and hit.profile is _PROFILE
        # What the proxy does after a hit: re-store under the longer prefix.
        profile_cache.store(
            "u",
            convo,
            hit.profile,
            hit.classifier + "+cache",
            client_tools=False,
            has_image=False,
        )
        assert (
            profile_cache.lookup(
                "u",
                convo + [{"role": "user", "content": "go"}],
                client_tools=False,
                has_image=False,
            ).classifier
            == "llm"
        )


def test_cache_is_bounded():
    for i in range(profile_cache._MAX_ENTRIES + 50):
        profile_cache.store(
            f"u{i}",
            _convo(("user", f"work {i}")),
            _PROFILE,
            "llm",
            client_tools=False,
            has_image=False,
        )
    assert profile_cache.size() == profile_cache._MAX_ENTRIES


def test_reset_clears_everything():
    profile_cache.store(
        "u",
        _convo(("user", "work")),
        _PROFILE,
        "llm",
        client_tools=False,
        has_image=False,
    )
    profile_cache.reset()
    assert profile_cache.size() == 0


# ── End to end through the proxy ──────────────────────────────────────────────

_PROFILE_JSON = (
    '{"domains":[{"field":"software_engineering","depth":"practitioner"}],'
    '"demands":[],"stakes":"low"}'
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


@pytest.fixture
def client(monkeypatch):
    """A deployment with the local triage classifier configured, so real
    classification calls happen (and can be counted) on every fresh turn."""
    monkeypatch.delenv("SMART_ROUTER_API_KEYS", raising=False)
    monkeypatch.delenv("SMART_ROUTER_MODEL_DENYLIST", raising=False)
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_MODEL", "qwen-test")
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_FALLBACK", "")
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_REFINE_MODEL", "")

    classifier_calls: list[dict] = []

    async def fake_post(self, url, **kwargs):
        body = kwargs.get("json") or {}
        if body.get("model") == "qwen-test":
            classifier_calls.append(body)
            payload = {
                "choices": [{"message": {"content": _PROFILE_JSON}}],
                "message": {"content": _PROFILE_JSON},  # Ollama's shape
                "usage": {"prompt_tokens": 120, "completion_tokens": 30},
            }
        else:
            payload = _REPLY
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    store = SqliteStore(":memory:")
    store.upsert_provider(
        ProviderConfig(
            name="openrouter",
            kind="openrouter",
            api_key="sk-or-test",
        )
    )
    store.upsert_model(
        ModelSpec(
            value="openrouter/coder",
            provider="openrouter",
            cost=1,
            ctx_k=200,
            reliability=1.0,
            profile={"software_engineering": 0.9, "general_knowledge": 0.8},
            tools=True,  # the tool-carrying test needs a tool-capable pick
        )
    )
    store.upsert_model(ModelSpec(value="ollama/qwen-test", provider="ollama"))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        c = TestClient(create_app(CapabilityRouter(store=store)))
    c.classifier_calls = classifier_calls
    c.store = store
    return c


def _chat(client, messages):
    return client.post(
        "/v1/chat/completions",
        json={
            "model": "auto",
            "messages": messages,
            "stream": False,
        },
    )


def test_a_bare_continuation_hits_the_cache(client):
    first = _chat(client, [{"role": "user", "content": "write the migration"}])
    assert first.status_code == 200
    assert first.headers["X-Classifier"] == "llm"
    assert len(client.classifier_calls) == 1

    second = _chat(
        client,
        [
            {"role": "user", "content": "write the migration"},
            {"role": "assistant", "content": "answer."},
            {"role": "user", "content": "continue"},
        ],
    )
    assert second.status_code == 200
    assert second.headers["X-Classifier"] == "llm+cache"
    # The load-bearing assertion: no triage call was made for the follow-up.
    assert len(client.classifier_calls) == 1


def test_a_content_bearing_follow_up_reclassifies(client):
    _chat(client, [{"role": "user", "content": "write the migration"}])
    _chat(
        client,
        [
            {"role": "user", "content": "write the migration"},
            {"role": "assistant", "content": "answer."},
            {
                "role": "user",
                "content": "ok — now also review the security implications",
            },
        ],
    )
    assert len(client.classifier_calls) == 2


def test_a_different_conversation_misses(client):
    _chat(client, [{"role": "user", "content": "write the migration"}])
    r = _chat(
        client,
        [
            {"role": "user", "content": "a different conversation entirely"},
            {"role": "assistant", "content": "answer."},
            {"role": "user", "content": "continue"},
        ],
    )
    assert r.headers["X-Classifier"] == "llm"
    assert len(client.classifier_calls) == 2


def test_the_setting_turns_the_cache_off(client, monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_FOLLOWUP_CACHE", "0")
    _chat(client, [{"role": "user", "content": "write the migration"}])
    r = _chat(
        client,
        [
            {"role": "user", "content": "write the migration"},
            {"role": "assistant", "content": "answer."},
            {"role": "user", "content": "continue"},
        ],
    )
    assert r.headers["X-Classifier"] == "llm"
    assert len(client.classifier_calls) == 2


def test_client_brought_tools_miss_the_cache(client):
    """A continuation that arrives in a tool-calling request must classify fresh:
    the profile was built without tools, and tools change what routing needs."""
    _chat(client, [{"role": "user", "content": "write the migration"}])
    r = client.post(
        "/v1/chat/completions",
        json={
            "model": "auto",
            "messages": [
                {"role": "user", "content": "write the migration"},
                {"role": "assistant", "content": "answer."},
                {"role": "user", "content": "continue"},
            ],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "edit",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
            "stream": False,
        },
    )
    assert r.status_code == 200
    assert r.headers["X-Classifier"] == "llm"
    assert len(client.classifier_calls) == 2
