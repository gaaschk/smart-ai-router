"""Tests for the LLM profile classifier — parsing, schema, chain, two-speed.

No network: every call either short-circuits before HTTP or goes through an
httpx MockTransport.
"""

import asyncio
import datetime as dt
import json

import httpx

from smart_ai_router import settings as _settings
from smart_ai_router.llm_classifier import (
    ClassifierTarget,
    _parse_profile,
    _system_prompt,
    classifier_advisory,
    classifier_fallback_model,
    classifier_model,
    classify_chain,
    classify_llm,
    classify_profile_chain,
    classify_profile_llm,
    classify_profile_two_speed,
    needs_refinement,
)
from smart_ai_router.taxonomy import (
    DEMAND_KEYS,
    DEPTH_KEYS,
    FIELD_KEYS,
    STAKES_KEYS,
    DomainNeed,
    PromptProfile,
)


def _profile(*needs, demands=(), stakes="low"):
    """PromptProfile from (field, depth) pairs — test brevity helper."""
    return PromptProfile(
        domains=tuple(DomainNeed(f, d) for f, d in needs),
        demands=frozenset(demands),
        stakes=stakes,
    )


# ── Parsing ───────────────────────────────────────────────────────────────────


def test_parses_clean_json():
    p = _parse_profile(
        '{"domains":[{"field":"law_regulatory","depth":"specialist"}],'
        '"demands":["factual_precision"],"stakes":"high"}'
    )
    assert p == _profile(
        ("law_regulatory", "specialist"), demands=["factual_precision"], stakes="high"
    )


def test_parses_with_code_fence_and_prose():
    text = (
        'Sure!\n```json\n{"domains":[{"field":"software_engineering",'
        '"depth":"practitioner"}],"demands":[],"stakes":"low"}\n```'
    )
    assert _parse_profile(text) == _profile(("software_engineering", "practitioner"))


def test_drops_out_of_vocabulary_field():
    # "nuclear_engineering" isn't in FIELDS; the in-vocabulary entry survives.
    p = _parse_profile(
        '{"domains":[{"field":"nuclear_engineering","depth":"frontier"},'
        '{"field":"natural_science","depth":"specialist"}],'
        '"demands":[],"stakes":"low"}'
    )
    assert p == _profile(("natural_science", "specialist"))


def test_an_empty_domains_reply_profiles_as_a_trivial_prompt():
    """The live 3B triage model answers 'hi' and 'what's the capital of France?'
    with a schema-valid `{"domains": []}`. Dropping that on the floor cost the
    two-speed chain a third of its replies — all of them the easy prompts — and
    the fallback it landed on was the keyword classifier."""
    p = _parse_profile('{"domains": [], "demands": [], "stakes": "low"}')
    assert p == _profile(("general_knowledge", "surface"))


def test_returns_none_when_no_field_survives():
    # Nothing usable → None, so the caller falls through to the next target
    # rather than routing on an empty profile.
    assert (
        _parse_profile('{"domains":[{"field":"astrology","depth":"frontier"}]}') is None
    )


def test_rejects_garbage():
    assert _parse_profile("not json at all") is None
    assert _parse_profile("") is None
    assert _parse_profile("[]") is None


def test_unknown_depth_and_stakes_fall_back_to_defaults():
    p = _parse_profile(
        '{"domains":[{"field":"general_knowledge","depth":"godlike"}],'
        '"demands":["telepathy"],"stakes":"catastrophic"}'
    )
    assert p == _profile(("general_knowledge", "practitioner"))


# ── Config ────────────────────────────────────────────────────────────────────


def test_disabled_model_env(monkeypatch):
    # Empty env value disables the LLM path.
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_MODEL", "")
    assert classifier_model() == ""


def test_default_model(monkeypatch):
    # With no override, the shipped spec default applies. Compared against the
    # registry rather than a literal: which small model classifies best is a
    # benchmarked tuning decision, and re-tuning it shouldn't fail this test.
    monkeypatch.delenv("SMART_ROUTER_CLASSIFIER_MODEL", raising=False)
    shipped = next(s for s in _settings.SPECS if s.key == "classifier_model").default
    assert classifier_model() == shipped


def test_default_fallback_model(monkeypatch):
    monkeypatch.delenv("SMART_ROUTER_CLASSIFIER_FALLBACK", raising=False)
    assert classifier_fallback_model() == "nvidia/nemotron-nano-9b-v2:free"


def test_fallback_can_be_disabled(monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_FALLBACK", "")
    assert classifier_fallback_model() == ""


# ── The HTTP call ─────────────────────────────────────────────────────────────


def test_returns_none_when_disabled(monkeypatch):
    # Non-blank prompt, but the model is disabled → None (fall back), no network.
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_MODEL", "")
    result = asyncio.run(
        classify_profile_llm(
            "Derive the hydrogen orbitals", base_url="http://localhost:11434/v1"
        )
    )
    assert result is None


def test_returns_none_on_empty_prompt():
    assert (
        asyncio.run(classify_profile_llm("", base_url="http://localhost:11434/v1"))
        is None
    )


def _mock_reply(monkeypatch, content: str, captured: dict):
    """Point llm_classifier's httpx at a transport returning `content`."""
    import smart_ai_router.llm_classifier as lc

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        captured["headers"] = dict(request.headers)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": content}}]}
        )

    real_client = httpx.AsyncClient

    def fake_client(*args, **kwargs):
        kwargs.pop("timeout", None)
        return real_client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(lc.httpx, "AsyncClient", fake_client)


def test_requests_strict_profile_schema(monkeypatch):
    # The request MUST ask for a strict json_schema. Without a *schema* (a bare
    # json_object, or nothing), chatty instruct models answer the prompt instead
    # of profiling it and the whole chain silently falls through to the keyword
    # classifier — the live bug this guards.
    captured: dict = {}
    _mock_reply(
        monkeypatch,
        '{"domains":[{"field":"software_engineering","depth":"specialist"}],'
        '"demands":[],"stakes":"medium"}',
        captured,
    )
    result = asyncio.run(
        classify_profile_llm(
            "write a parser", base_url="http://localhost:11434/v1", model="llama3.1:8b"
        )
    )
    assert result == _profile(("software_engineering", "specialist"), stakes="medium")

    rf = captured["body"]["response_format"]
    assert rf["type"] == "json_schema"
    js = rf["json_schema"]
    assert js["strict"] is True
    schema = js["schema"]
    assert schema["required"] == ["domains", "demands", "stakes", "followup"]
    item_props = schema["properties"]["domains"]["items"]["properties"]
    assert tuple(item_props["field"]["enum"]) == FIELD_KEYS
    assert tuple(item_props["depth"]["enum"]) == DEPTH_KEYS
    assert tuple(schema["properties"]["demands"]["items"]["enum"]) == DEMAND_KEYS
    assert tuple(schema["properties"]["stakes"]["enum"]) == STAKES_KEYS
    # OpenAI strict mode rejects these outright, which would 400 every call.
    assert "minItems" not in schema["properties"]["domains"]
    assert "maxItems" not in schema["properties"]["domains"]
    # Three {field, depth} objects plus demands need real headroom; truncated
    # JSON parses as nothing at all.
    assert captured["body"]["max_tokens"] >= 200


def test_system_prompt_override_is_sent(monkeypatch):
    # The refine pass works by appending the triage profile to the rubric.
    captured: dict = {}
    _mock_reply(
        monkeypatch,
        '{"domains":[{"field":"general_knowledge","depth":"surface"}],'
        '"demands":[],"stakes":"low"}',
        captured,
    )
    asyncio.run(
        classify_profile_llm(
            "hi",
            base_url="http://x/v1",
            model="m",
            system_prompt="CUSTOM RUBRIC",
        )
    )
    assert captured["body"]["messages"][0] == {
        "role": "system",
        "content": "CUSTOM RUBRIC",
    }


def test_the_classifier_is_told_what_day_it_is(monkeypatch):
    # current_info asks "could this fact have been superseded since training?",
    # which is unanswerable without knowing how much time has passed. A model has
    # no clock, so the date has to be in the rubric it actually receives — the
    # answering model already gets one (proxy._todays_date_note); the classifier,
    # which decides whether to search at all, was the one left guessing.
    captured: dict = {}
    _mock_reply(
        monkeypatch,
        '{"domains":[{"field":"general_knowledge","depth":"surface"}],'
        '"demands":["current_info"],"stakes":"low"}',
        captured,
    )
    asyncio.run(
        classify_profile_llm(
            "what does an H100 cost?", base_url="http://x/v1", model="m"
        )
    )
    sent = captured["body"]["messages"][0]["content"]
    assert dt.date.today().isoformat() in sent
    # And that the gap is described, not just the date: "today is 2026-09-10"
    # means nothing to a model with no sense of when its own training stopped.
    assert "training data ends" in sent


def test_the_search_rule_is_about_the_answer_not_the_wording():
    # The whole point of leaving this to the model: the prompts that need live
    # facts mostly don't say so. A rubric that lists time words would just be a
    # regex with extra steps — so it has to say, in words, judge the answer.
    rubric = _system_prompt()
    assert "NOT to the wording" in rubric
    for volatile_example_without_a_time_word in ("Which GPU should I buy", "go for"):
        assert volatile_example_without_a_time_word in rubric
    # …and the asymmetry, so the model knows which way to err.
    assert "look something up before" in rubric


def test_the_refine_pass_keeps_the_date_too(monkeypatch):
    # Refinement re-profiles from scratch; it needs the same clock as triage.
    import smart_ai_router.llm_classifier as lc

    seen: list[str] = []

    async def fake(
        prompt, *, base_url, model=None, api_key="", system_prompt=None, kind=""
    ):
        seen.append(system_prompt or "")
        return _profile(("law_regulatory", "frontier"), stakes="high")

    monkeypatch.setattr(lc, "classify_profile_llm", fake)
    asyncio.run(
        classify_profile_two_speed(
            "does this violate the AI Act?",
            [ClassifierTarget(model="triage", base_url="http://x/v1")],
            lambda: ClassifierTarget(model="refine", base_url="http://y/v1"),
        )
    )
    assert len(seen) == 2  # triage escalated to refine
    assert dt.date.today().isoformat() in seen[1]


def test_http_error_returns_none(monkeypatch):
    import smart_ai_router.llm_classifier as lc

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "rate limited"})

    real_client = httpx.AsyncClient

    def fake_client(*args, **kwargs):
        kwargs.pop("timeout", None)
        return real_client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(lc.httpx, "AsyncClient", fake_client)
    assert (
        asyncio.run(classify_profile_llm("x", base_url="http://x/v1", model="m"))
        is None
    )


# ── The fallback chain ────────────────────────────────────────────────────────


def test_chain_falls_through_to_second_target(monkeypatch):
    # First target fails; the chain must try the second.
    import smart_ai_router.llm_classifier as lc

    calls = []

    async def fake(prompt, *, base_url, model=None, api_key="", system_prompt=None):
        calls.append(model)
        if model == "local-bad":
            return None
        return _profile(("math_formal", "specialist"))

    monkeypatch.setattr(lc, "classify_profile_llm", fake)
    targets = [
        ClassifierTarget(model="local-bad", base_url="http://x/v1", label="llm"),
        ClassifierTarget(model="free-good", base_url="http://y/v1", label="llm-free"),
    ]
    profile, label = asyncio.run(classify_profile_chain("prompt", targets))
    assert profile == _profile(("math_formal", "specialist"))
    assert label == "llm-free"
    assert calls == ["local-bad", "free-good"]


def test_chain_returns_none_when_all_fail(monkeypatch):
    import smart_ai_router.llm_classifier as lc

    async def always_none(
        prompt, *, base_url, model=None, api_key="", system_prompt=None
    ):
        return None

    monkeypatch.setattr(lc, "classify_profile_llm", always_none)
    targets = [ClassifierTarget(model="a", base_url="http://x/v1")]
    assert asyncio.run(classify_profile_chain("prompt", targets)) is None


def test_chain_empty_targets_returns_none():
    assert asyncio.run(classify_profile_chain("prompt", [])) is None


def test_chain_stops_at_first_success(monkeypatch):
    import smart_ai_router.llm_classifier as lc

    calls = []

    async def fake(prompt, *, base_url, model=None, api_key="", system_prompt=None):
        calls.append(model)
        return _profile(("technical_writing", "practitioner"))

    monkeypatch.setattr(lc, "classify_profile_llm", fake)
    targets = [
        ClassifierTarget(model="first", base_url="http://x/v1", label="llm"),
        ClassifierTarget(model="second", base_url="http://y/v1", label="llm-free"),
    ]
    profile, label = asyncio.run(classify_profile_chain("prompt", targets))
    assert label == "llm"
    assert calls == ["first"]  # second target never tried


# ── Escalation trigger ────────────────────────────────────────────────────────


def test_needs_refinement_on_high_stakes():
    assert needs_refinement(
        _profile(("medicine_health", "practitioner"), stakes="high")
    )


def test_needs_refinement_on_two_specialist_fields():
    # Cross-domain synthesis: where generalists produce their best nonsense.
    assert needs_refinement(
        _profile(("law_regulatory", "specialist"), ("natural_science", "specialist"))
    )


def test_needs_refinement_on_frontier_depth():
    assert needs_refinement(_profile(("math_formal", "frontier")))


def test_no_refinement_for_ordinary_prompts():
    assert not needs_refinement(_profile(("software_engineering", "practitioner")))
    assert not needs_refinement(_profile(("general_knowledge", "surface")))
    # One specialist field at medium stakes is exactly the case the local model
    # is trusted with — refining it would spend money on every serious prompt.
    assert not needs_refinement(
        _profile(("software_engineering", "specialist"), stakes="medium")
    )


# ── Two-speed chain ───────────────────────────────────────────────────────────

_TRIAGE = ClassifierTarget(model="local", base_url="http://x/v1", label="llm")
_REFINE = ClassifierTarget(
    model="big", base_url="http://y/v1", api_key="k", label="llm-refined"
)


def _stub_two_speed(monkeypatch, triage, refined, calls):
    import smart_ai_router.llm_classifier as lc

    async def fake(
        prompt, *, base_url, model=None, api_key="", system_prompt=None, kind="classify"
    ):
        calls.append(model)
        return refined if model == "big" else triage

    monkeypatch.setattr(lc, "classify_profile_llm", fake)


def test_two_speed_skips_refine_for_ordinary_prompt(monkeypatch):
    calls: list = []
    triage = _profile(("software_engineering", "practitioner"))
    _stub_two_speed(monkeypatch, triage, _profile(("math_formal", "frontier")), calls)
    profile, label = asyncio.run(
        classify_profile_two_speed("fix my test", [_TRIAGE], lambda: _REFINE)
    )
    assert (profile, label) == (triage, "llm")
    assert calls == ["local"]  # no paid call for an ordinary prompt


def test_two_speed_refines_consequential_prompt(monkeypatch):
    calls: list = []
    triage = _profile(
        ("law_regulatory", "specialist"), ("natural_science", "specialist")
    )
    refined = _profile(
        ("law_regulatory", "frontier"),
        ("natural_science", "specialist"),
        demands=["factual_precision"],
        stakes="high",
    )
    _stub_two_speed(monkeypatch, triage, refined, calls)
    profile, label = asyncio.run(
        classify_profile_two_speed(
            "48 jurisdictions of reactor law", [_TRIAGE], lambda: _REFINE
        )
    )
    assert (profile, label) == (refined, "llm-refined")
    assert calls == ["local", "big"]


def test_two_speed_can_lower_the_bar(monkeypatch):
    # Correcting downward matters as much as upward: a small model reading topic
    # words as depth is the expensive-in-the-other-direction failure.
    calls: list = []
    triage = _profile(("law_regulatory", "frontier"), stakes="high")
    refined = _profile(("general_knowledge", "surface"))
    _stub_two_speed(monkeypatch, triage, refined, calls)
    profile, label = asyncio.run(
        classify_profile_two_speed(
            "what does GDPR stand for?", [_TRIAGE], lambda: _REFINE
        )
    )
    assert (profile, label) == (refined, "llm-refined")


def test_two_speed_keeps_triage_when_refine_fails(monkeypatch):
    # A classifier upgrade must never turn a routable request into a failed one.
    calls: list = []
    triage = _profile(("math_formal", "frontier"))
    _stub_two_speed(monkeypatch, triage, None, calls)
    profile, label = asyncio.run(
        classify_profile_two_speed("prove it", [_TRIAGE], lambda: _REFINE)
    )
    assert (profile, label) == (triage, "llm")
    assert calls == ["local", "big"]


def test_two_speed_does_not_resolve_a_refine_model_it_will_not_use(monkeypatch):
    """The refine target is a factory, not a value, because resolving it now means
    routing — a read of the whole model catalog. The escalation fires on a small
    minority of prompts, and the caller builds its arguments on every one, so the
    decision must not be made until a prompt actually escalates."""
    calls: list = []
    resolved: list[str] = []
    triage = _profile(("software_engineering", "practitioner"))
    _stub_two_speed(monkeypatch, triage, _profile(("math_formal", "frontier")), calls)

    def factory():
        resolved.append("resolved")
        return _REFINE

    asyncio.run(classify_profile_two_speed("fix my test", [_TRIAGE], factory))
    assert resolved == []


def test_two_speed_keeps_triage_when_no_refine_model_is_available(monkeypatch):
    """A factory returning None is the normal outcome of "nothing qualified to
    refine with" (helper_models.resolve). It degrades the routing decision to the
    local model's read of the prompt; it must never fail the request."""
    calls: list = []
    triage = _profile(("math_formal", "frontier"))
    _stub_two_speed(
        monkeypatch, triage, _profile(("general_knowledge", "surface")), calls
    )
    assert asyncio.run(
        classify_profile_two_speed("prove it", [_TRIAGE], lambda: None)
    ) == (triage, "llm")
    assert calls == ["local"]


def test_two_speed_without_refine_target(monkeypatch):
    calls: list = []
    triage = _profile(("math_formal", "frontier"))
    _stub_two_speed(
        monkeypatch, triage, _profile(("general_knowledge", "surface")), calls
    )
    assert asyncio.run(classify_profile_two_speed("prove it", [_TRIAGE], None)) == (
        triage,
        "llm",
    )
    assert calls == ["local"]


def test_two_speed_returns_none_when_triage_fails(monkeypatch):
    import smart_ai_router.llm_classifier as lc

    async def always_none(
        prompt, *, base_url, model=None, api_key="", system_prompt=None
    ):
        return None

    monkeypatch.setattr(lc, "classify_profile_llm", always_none)
    assert (
        asyncio.run(classify_profile_two_speed("x", [_TRIAGE], lambda: _REFINE)) is None
    )


# ── Legacy label wrappers ─────────────────────────────────────────────────────


def test_legacy_classify_llm_derives_labels(monkeypatch):
    captured: dict = {}
    _mock_reply(
        monkeypatch,
        '{"domains":[{"field":"software_engineering","depth":"specialist"}],'
        '"demands":[],"stakes":"low"}',
        captured,
    )
    assert asyncio.run(
        classify_llm("refactor this", base_url="http://x/v1", model="m")
    ) == ("coding", "hard")


def test_legacy_classify_chain_derives_labels(monkeypatch):
    import smart_ai_router.llm_classifier as lc

    async def fake(prompt, *, base_url, model=None, api_key="", system_prompt=None):
        return _profile(("general_knowledge", "surface"))

    monkeypatch.setattr(lc, "classify_profile_llm", fake)
    assert asyncio.run(
        classify_chain("hi", [ClassifierTarget(model="m", base_url="http://x/v1")])
    ) == ("general", "trivial", "llm")


# ── Advisory on the configured triage model ───────────────────────────────────


def _catalog_spec(value: str, **kw):
    from smart_ai_router.models import ModelSpec

    return ModelSpec(
        value=value,
        provider="ollama",
        cost=0,
        reliability=1.0,
        structured_outputs=True,
        **kw,
    )


def test_advisory_silent_when_deliberately_disabled(monkeypatch):
    # "" means the operator chose the keyword classifier. Not a mistake.
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_MODEL", "")
    assert classifier_advisory([_catalog_spec("ollama/llama3.1:8b")]) == ""


def test_advisory_silent_for_a_healthy_pin(monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_MODEL", "llama3.1:8b")
    assert classifier_advisory([_catalog_spec("ollama/llama3.1:8b")]) == ""


def test_advisory_warns_when_the_name_is_not_in_the_catalog(monkeypatch):
    """The failure this catches: a typo or an un-pulled model 404s on every
    profiling call, and the chain hides it by degrading to keywords."""
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_MODEL", "llama3.1:8b")
    warning = classifier_advisory([_catalog_spec("ollama/qwen2.5:3b-instruct")])
    assert "not in the model catalog" in warning
    assert "llama3.1:8b" in warning


def test_advisory_warns_for_a_reasoning_model(monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_MODEL", "qwen3:30b-a3b")
    warning = classifier_advisory(
        [_catalog_spec("ollama/qwen3:30b-a3b", reasoning=True)]
    )
    assert "reasoning model" in warning


def test_advisory_matches_a_bare_name_against_a_prefixed_catalog_value(monkeypatch):
    """The setting holds a provider-side name; the catalog stores it prefixed.
    Comparing them naively would warn about every correctly-configured host."""
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_MODEL", "qwen2.5:3b-instruct")
    assert classifier_advisory([_catalog_spec("ollama/qwen2.5:3b-instruct")]) == ""


def test_classifier_budget_cancels_stalled_triage_and_does_not_restart_clock(
    monkeypatch,
):
    import smart_ai_router.llm_classifier as lc

    calls = []
    cancelled = []

    async def stalled(_prompt, *, model, **_kwargs):
        calls.append(model)
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(model)

    monkeypatch.setattr(lc, "classify_profile_llm", stalled)
    assert (
        asyncio.run(
            classify_profile_two_speed(
                "x",
                [_TRIAGE, _REFINE],
                budget_seconds=0.03,
            )
        )
        is None
    )
    assert calls == cancelled == ["local"]


def test_classifier_budget_keeps_triage_if_refinement_stalls(monkeypatch):
    import smart_ai_router.llm_classifier as lc

    triage = _profile(("math_formal", "frontier"))
    cancelled = []

    async def probe(_prompt, *, model, **_kwargs):
        if model == "local":
            return triage
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(model)

    monkeypatch.setattr(lc, "classify_profile_llm", probe)
    assert asyncio.run(
        classify_profile_two_speed(
            "x",
            [_TRIAGE],
            lambda: _REFINE,
            budget_seconds=0.05,
        )
    ) == (triage, "llm")
    assert cancelled == ["big"]


def test_classifier_budget_still_tries_fallback_after_quick_failure(monkeypatch):
    import smart_ai_router.llm_classifier as lc

    triage = _profile(("general_knowledge", "surface"))

    async def probe(_prompt, *, model, **_kwargs):
        return None if model == "local" else triage

    monkeypatch.setattr(lc, "classify_profile_llm", probe)
    assert asyncio.run(
        classify_profile_two_speed(
            "x",
            [_TRIAGE, _REFINE],
            budget_seconds=1,
        )
    ) == (triage, "llm-refined")


def test_parent_cancellation_is_not_swallowed_by_classifier_budget(monkeypatch):
    import smart_ai_router.llm_classifier as lc

    async def exercise():
        began = asyncio.Event()

        async def stalled(*_args, **_kwargs):
            began.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(lc, "classify_profile_llm", stalled)
        task = asyncio.create_task(
            classify_profile_two_speed(
                "x",
                [_TRIAGE],
                budget_seconds=1,
            )
        )
        await began.wait()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return
        raise AssertionError("Parent cancellation was not propagated")

    asyncio.run(exercise())


def test_rubric_says_stakes_is_about_the_decision_not_the_topic():
    text = _system_prompt()
    assert "loan-servicing" in text
    assert "not the topic" in text


def test_classifier_attempt_logs_timing_without_inputs(monkeypatch, caplog):
    import logging

    _mock_reply(monkeypatch, "secret-response-body", {})
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        result = asyncio.run(
            classify_profile_llm(
                "secret-prompt",
                base_url="http://localhost:11434/v1",
                model="test-model",
                api_key="secret-api-key",
            )
        )
    assert result is None
    line = next(
        r.message
        for r in caplog.records
        if r.message.startswith("[classifier_attempt] ")
    )
    event = json.loads(line.split(" ", 1)[1])
    assert event["model"] == "test-model"
    assert event["outcome"] == "invalid_profile"
    assert event["status"] == 200
    assert event["http_ms"] >= 0
    assert event["processing_ms"] >= 0
    assert "secret-" not in line


def test_ollama_native_call_logs_load_and_evaluation_times(monkeypatch, caplog):
    import logging

    import smart_ai_router.llm_classifier as lc

    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "message": {
                    "content": '{"domains":[],"demands":[],"stakes":"low",'
                    '"followup":"new"}'
                },
                "load_duration": 1_760_000_000,
                "prompt_eval_duration": 512_000_000,
                "eval_duration": 84_400_000,
                "prompt_eval_count": 929,
                "eval_count": 23,
            },
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        lc.httpx,
        "AsyncClient",
        lambda *a, **k: real_client(transport=httpx.MockTransport(handler)),
    )
    target = lc.ClassifierTarget(
        model="m", base_url="http://localhost:11434/v1", ollama=True
    )
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        result = asyncio.run(lc.classify_profile_chain("hi", [target]))
    assert result is not None
    assert seen["url"] == "http://localhost:11434/api/chat"
    assert seen["body"]["format"] == lc._RESPONSE_FORMAT["json_schema"]["schema"]
    assert seen["body"]["options"] == {"temperature": 0, "num_predict": 256}
    assert seen["body"]["stream"] is False
    event = json.loads(
        next(
            r.message
            for r in caplog.records
            if r.message.startswith("[classifier_attempt] ")
        ).split(" ", 1)[1]
    )
    assert (event["load_ms"], event["prompt_eval_ms"], event["eval_ms"]) == (
        1760,
        512,
        84,
    )
    assert (event["prompt_tokens"], event["completion_tokens"]) == (929, 23)


def test_only_the_local_classifier_uses_ollamas_native_call(monkeypatch):
    from smart_ai_router.api import proxy

    monkeypatch.setattr(proxy, "classifier_model", lambda: "local-model")
    monkeypatch.setattr(proxy, "classifier_fallback_model", lambda: "free-model")
    monkeypatch.setattr(proxy, "is_explicit_only", lambda m: False)
    monkeypatch.setattr(proxy, "_openrouter_key", lambda cr: "key")
    monkeypatch.setattr(proxy, "_ollama_base", lambda cr: "http://o/v1")
    assert [t.ollama for t in proxy._classifier_targets(None)] == [True, False]
