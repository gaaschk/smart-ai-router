"""Per-key limit profiles, routing that fits the requested reply size, and a
usage log that says why each reply stopped.

The failures these cover were all silent. A caller that asked for a long reply
was routed to the cheapest model and its ask quietly lowered to that model's
ceiling, so the reply came back cut off with a 200. Every tool on the operator's
env key logged as the same anonymous "admin", so nobody could say which tool hit
which limit. And the usage log recorded no finish_reason, so a cut-off reply
could not be counted at all.
"""

import sqlite3
import warnings

import httpx
import pytest
from fastapi.testclient import TestClient

from smart_ai_router import keys_cli
from smart_ai_router import router as _router
from smart_ai_router.api import proxy as _proxy
from smart_ai_router.api.app import create_app
from smart_ai_router.apikeys import (
    display_prefix,
    env_key_prefix,
    generate_key,
    hash_key,
)
from smart_ai_router.facade import CapabilityRouter
from smart_ai_router.models import ApiKey, ModelSpec, UsageRecord
from smart_ai_router.store.sqlite_store import SqliteStore

_ENV_KEY = "env-admin-secret"
_PROFILE = {
    "software_engineering": 0.95,
    "general_knowledge": 0.95,
    "technical_writing": 0.95,
    "creative_writing": 0.95,
}
_COMPETENCE = {"coding": 0.95, "reasoning": 0.95, "docs": 0.95, "general": 0.95}


def _spec(value, *, cost=1, max_output=0, ctx_k=200) -> ModelSpec:
    return ModelSpec(
        value=value,
        provider="openrouter",
        cost=cost,
        ctx_k=ctx_k,
        max_output=max_output,
        reliability=1.0,
        tools=True,
        profile=dict(_PROFILE),
        competence=dict(_COMPETENCE),
    )


def _reply(finish_reason="stop"):
    return {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


# ── the store ──────────────────────────────────────────────────────────────────


def test_a_keys_limit_profile_round_trips():
    store = SqliteStore(":memory:")
    store.create_api_key(
        ApiKey(
            key_hash="h",
            user="crews",
            key_prefix="sk-smart-crews",
            is_admin=True,
            max_output_tokens=64000,
            default_max_tokens=8192,
            failover_attempts=4,
        )
    )
    k = store.get_api_key_by_hash("h")
    assert k.is_admin is True
    assert (k.max_output_tokens, k.default_max_tokens, k.failover_attempts) == (
        64000,
        8192,
        4,
    )


def test_a_new_key_defaults_to_todays_behavior():
    store = SqliteStore(":memory:")
    store.create_api_key(ApiKey(key_hash="h", user="u", key_prefix="p"))
    k = store.get_api_key_by_hash("h")
    assert k.is_admin is False
    assert (k.max_output_tokens, k.default_max_tokens, k.failover_attempts) == (
        0,
        0,
        -1,
    )


def test_limits_change_in_place_and_only_where_asked():
    store = SqliteStore(":memory:")
    store.create_api_key(
        ApiKey(key_hash="h", user="u", key_prefix="p", max_tier=3, rl_max_req=9)
    )
    k = store.update_api_key_limits("p", max_output_tokens=16000, is_admin=True)
    assert k.max_output_tokens == 16000 and k.is_admin is True
    # Fields not sent are left alone.
    assert k.max_tier == 3 and k.rl_max_req == 9
    # No changes just reads the key back.
    assert store.update_api_key_limits("p").max_output_tokens == 16000


def test_limits_for_a_missing_key_or_an_unknown_field():
    store = SqliteStore(":memory:")
    assert store.update_api_key_limits("nope", max_tier=1) is None
    store.create_api_key(ApiKey(key_hash="h", user="u", key_prefix="p"))
    with pytest.raises(ValueError, match="unknown key limit"):
        store.update_api_key_limits("p", key_hash="x")


def test_an_existing_database_gains_the_new_columns(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE api_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT, key_hash TEXT UNIQUE NOT NULL,
            user TEXT NOT NULL, key_prefix TEXT DEFAULT '', enabled INTEGER DEFAULT 1,
            scope_models TEXT DEFAULT '', max_tier INTEGER DEFAULT 0,
            rl_window_s INTEGER DEFAULT 0, rl_max_req INTEGER DEFAULT 0,
            rl_max_tokens INTEGER DEFAULT 0, created_at TEXT DEFAULT '',
            last_used_at TEXT DEFAULT '')"""
    )
    conn.execute(
        "INSERT INTO api_keys (key_hash, user, key_prefix) VALUES ('h', 'u', 'p')"
    )
    conn.commit()
    conn.close()
    k = SqliteStore(str(path)).get_api_key_by_hash("h")
    assert k.user == "u" and k.is_admin is False and k.failover_attempts == -1


def test_usage_rows_keep_why_the_reply_stopped():
    store = SqliteStore(":memory:")
    store.record_usage(
        UsageRecord(
            user="admin",
            key_prefix="env:1234",
            routed_model="m",
            finish_reason="length",
            requested_max_tokens=32000,
            sent_max_tokens=8192,
            clamp_reason="model_ceiling",
        )
    )
    row = store.recent_usage("admin", "1970-01-01")[0]
    assert row.finish_reason == "length"
    assert (row.requested_max_tokens, row.sent_max_tokens) == (32000, 8192)
    assert row.clamp_reason == "model_ceiling"


def test_the_limits_report_counts_cut_offs_and_refusals_per_key():
    store = SqliteStore(":memory:")
    rows = (("length", "model_ceiling"), ("stop", ""), ("length", "context"))
    for finish, clamp in rows:
        store.record_usage(
            UsageRecord(
                user="admin",
                key_prefix="sk-smart-crews",
                routed_model="m",
                finish_reason=finish,
                clamp_reason=clamp,
            )
        )
    store.record_model_failure(
        "m2",
        status=400,
        detail="maximum context length",
        user="admin",
        key_prefix="sk-smart-crews",
        failed_over_to="m3",
    )
    report = store.limits_report("1970-01-01")
    usage = report["usage"][0]
    assert usage["key_prefix"] == "sk-smart-crews"
    assert (usage["requests"], usage["cut_off"], usage["lowered"]) == (3, 2, 2)
    assert usage["lowered_model_ceiling"] == 1 and usage["lowered_context"] == 1
    failure = report["failures"][0]
    assert failure["key_prefix"] == "sk-smart-crews"
    assert (failure["status"], failure["failures"], failure["rescued"]) == (400, 1, 1)


# ── the keys command ───────────────────────────────────────────────────────────


def _cr():
    return CapabilityRouter(store=SqliteStore(":memory:"))


def test_keys_add_mints_an_admin_key_with_its_own_limits(capsys):
    cr = _cr()
    args = keys_cli.build_parser().parse_args(
        ["add", "crews", "--admin", "--max-output", "64000", "--failover", "4"]
    )
    assert keys_cli._cmd_add(cr, args) == 0
    k = cr.all_api_keys()[0]
    assert k.is_admin and k.max_output_tokens == 64000 and k.failover_attempts == 4
    keys_cli._cmd_list(cr, args)
    out = capsys.readouterr().out
    assert "crews (admin)" in out and "max_output=64000" in out and "failover=4" in out


def test_keys_limits_changes_an_existing_key(capsys):
    cr = _cr()
    cr.create_api_key(ApiKey(key_hash="h", user="cursor", key_prefix="sk-smart-cur"))
    parser = keys_cli.build_parser()
    args = parser.parse_args(
        ["limits", "sk-smart-cur", "--admin", "--default-output", "8192"]
    )
    assert keys_cli._cmd_limits(cr, args) == 0
    k = cr.all_api_keys()[0]
    assert k.is_admin and k.default_max_tokens == 8192
    assert "default_output=8192" in capsys.readouterr().out
    args = parser.parse_args(["limits", "sk-smart-cur", "--no-admin"])
    keys_cli._cmd_limits(cr, args)
    assert cr.all_api_keys()[0].is_admin is False


def test_keys_limits_needs_a_change_and_a_real_key():
    cr = _cr()
    parser = keys_cli.build_parser()
    assert keys_cli._cmd_limits(cr, parser.parse_args(["limits", "p"])) == 2
    assert (
        keys_cli._cmd_limits(cr, parser.parse_args(["limits", "p", "--max-tier", "2"]))
        == 1
    )
    assert keys_cli.run_keys_cli(["limits", "p", "--failover", "0"]) == 1


# ── routing on the requested reply size ───────────────────────────────────────


def _cheap_and_roomy(cheap_output=8192):
    return [
        _spec("cheap", cost=1, max_output=cheap_output),
        _spec("roomy", cost=5, max_output=64000),
    ]


def _pick(models, **kw):
    return _router._select(
        models,
        requirements={"general_knowledge": 0.5},
        described_as="a question",
        needs_tools=False,
        **kw,
    )


def test_a_named_ask_prefers_a_model_that_can_write_that_much():
    models = _cheap_and_roomy()
    assert _pick(models).model == "cheap"
    d = _pick(models, requested_output=32000)
    assert d.model == "roomy"
    assert "capped below the 32000 output tokens asked for" in d.explain()


def test_a_small_ask_still_takes_the_cheapest():
    models = _cheap_and_roomy()
    assert _pick(models, requested_output=4000).model == "cheap"


def test_an_ask_nothing_can_meet_still_routes():
    models = _cheap_and_roomy()
    d = _pick(models, requested_output=500_000)
    assert d.model == "cheap"
    assert d.output_deprioritized == 0


def test_the_ask_has_to_fit_the_window_beside_the_prompt():
    models = [
        _spec("cheap-small-window", cost=1, max_output=64000, ctx_k=40),
        _spec("roomy", cost=5, max_output=64000, ctx_k=200),
    ]
    assert _pick(models, est_tokens=20_000, requested_output=32000).model == "roomy"


def test_the_preference_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_FIT_REQUESTED_OUTPUT", "false")
    models = _cheap_and_roomy()
    assert _pick(models, requested_output=32000).model == "cheap"


def test_a_document_floor_keeps_its_own_wording():
    models = _cheap_and_roomy(cheap_output=2048)
    d = _pick(models, min_output=8192, requested_output=4000)
    assert d.model == "roomy"
    assert "finish a document" in d.explain()


# ── through the proxy ─────────────────────────────────────────────────────────


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_API_KEYS", _ENV_KEY)
    monkeypatch.delenv("SMART_ROUTER_MODEL_DENYLIST", raising=False)
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_MODEL", "")
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_FALLBACK", "")
    monkeypatch.setenv("SMART_ROUTER_CLASSIFIER_REFINE_MODEL", "")
    monkeypatch.setenv("SMART_ROUTER_DEFAULT_MAX_TOKENS", "4096")

    sent: list[dict] = []
    replies: dict = {"status": 200, "finish": "stop", "refuse": ()}

    async def fake_post(self, url, **kw):
        body = kw.get("json") or {}
        sent.append(body)
        req = httpx.Request("POST", url)
        if any(name in body.get("model", "") for name in replies["refuse"]):
            return httpx.Response(500, text="upstream broke", request=req)
        return httpx.Response(
            replies["status"], json=_reply(replies["finish"]), request=req
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    store = SqliteStore(":memory:")
    store.upsert_model(_spec("openrouter/cheap", cost=1, max_output=8192))
    cr = CapabilityRouter(store=store)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        client = TestClient(create_app(cr))
    client.sent, client.cr, client.replies = sent, cr, replies
    return client


def _mint(cr, **limits) -> str:
    plaintext = generate_key()
    cr.create_api_key(
        ApiKey(
            key_hash=hash_key(plaintext),
            user=limits.pop("user", "tool"),
            key_prefix=display_prefix(plaintext),
            **limits,
        )
    )
    return plaintext


def _chat(client, token, **body):
    payload = {
        "model": "auto",
        "stream": False,
        "messages": [{"role": "user", "content": "What is a Python decorator?"}],
    }
    payload.update(body)
    return client.post(
        "/v1/chat/completions",
        json=payload,
        headers={"Authorization": f"Bearer {token}"},
    )


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _rows(client, user="admin"):
    return client.cr.recent_usage(user, "1970-01-01")


def test_an_env_key_logs_under_its_own_label(app):
    assert _chat(app, _ENV_KEY).status_code == 200
    row = _rows(app)[-1]
    assert row.key_prefix == env_key_prefix(_ENV_KEY)
    assert row.key_prefix.startswith("env:") and _ENV_KEY not in row.key_prefix


def test_an_admin_database_key_is_admin_with_its_own_prefix(app):
    token = _mint(app.cr, user="crews", is_admin=True)
    who = app.get("/api/whoami", headers=_bearer(token)).json()
    assert who["is_admin"] is True
    assert app.get("/api/keys", headers=_bearer(token)).status_code == 200
    _chat(app, token)
    row = _rows(app)[-1]
    assert row.key_prefix == display_prefix(token)


def test_a_plain_database_key_is_not_admin(app):
    token = _mint(app.cr, user="cursor")
    assert app.get("/api/keys", headers=_bearer(token)).status_code == 403


def test_a_keys_output_ceiling_lowers_the_ask_and_says_so(app):
    token = _mint(app.cr, user="small", max_output_tokens=2000)
    r = _chat(app, token, max_tokens=6000)
    assert app.sent[-1]["max_tokens"] == 2000
    assert r.headers["X-Output-Limit-Lowered"] == "6000->2000 (key_cap)"
    row = _rows(app, "small")[-1]
    assert (row.requested_max_tokens, row.sent_max_tokens, row.clamp_reason) == (
        6000,
        2000,
        "key_cap",
    )


def test_a_keys_ceiling_also_bounds_the_default(app):
    token = _mint(app.cr, user="small", max_output_tokens=1000)
    _chat(app, token)
    assert app.sent[-1]["max_tokens"] == 1000


def test_a_keys_default_replaces_the_setting(app):
    token = _mint(app.cr, user="roomy", default_max_tokens=6000)
    _chat(app, token)
    assert app.sent[-1]["max_tokens"] == 6000


def test_the_model_ceiling_is_recorded_as_the_reason(app):
    app.replies["finish"] = "length"
    r = _chat(app, _ENV_KEY, max_tokens=32000)
    assert app.sent[-1]["max_tokens"] == 8192
    assert r.headers["X-Output-Limit-Lowered"] == "32000->8192 (model_ceiling)"
    row = _rows(app)[-1]
    assert row.finish_reason == "length"
    assert row.clamp_reason == "model_ceiling"


def test_an_unlowered_ask_carries_no_header(app):
    r = _chat(app, _ENV_KEY, max_tokens=1000)
    assert "X-Output-Limit-Lowered" not in r.headers
    row = _rows(app)[-1]
    assert row.finish_reason == "stop" and row.clamp_reason == ""
    assert row.requested_max_tokens == 1000 and row.sent_max_tokens == 1000


def test_max_completion_tokens_counts_as_the_ask(app):
    _chat(app, _ENV_KEY, max_completion_tokens=3000)
    assert app.sent[-1]["max_tokens"] == 3000
    assert _rows(app)[-1].requested_max_tokens == 3000


def test_a_named_ask_routes_to_a_model_that_fits(app):
    app.cr.upsert_model(_spec("openrouter/roomy", cost=5, max_output=64000))
    r = _chat(app, _ENV_KEY, max_tokens=32000)
    assert r.headers["X-Routed-Model"] == "openrouter/roomy"
    assert app.sent[-1]["max_tokens"] == 32000


def test_failover_follows_the_keys_own_setting(app):
    app.cr.upsert_model(_spec("openrouter/dear", cost=5, max_output=8192))
    app.replies["refuse"] = ("cheap",)
    off = _mint(app.cr, user="nofail", failover_attempts=0)
    r = _chat(app, off)
    assert r.status_code == 500
    assert not any("dear" in b.get("model", "") for b in app.sent)
    failure = app.cr.recent_model_failures("1970-01-01")[0]
    assert failure["model"] == "openrouter/cheap"
    app.sent.clear()
    on = _mint(app.cr, user="fails-over", failover_attempts=2)
    assert _chat(app, on).status_code == 200


def test_key_limits_can_be_changed_over_the_api(app):
    token = _mint(app.cr, user="cursor")
    prefix = display_prefix(token)
    admin = {"Authorization": f"Bearer {_ENV_KEY}"}
    url = f"/api/keys/{prefix}/limits"
    r = app.put(url, json={"max_output_tokens": 12000}, headers=admin)
    assert r.status_code == 200
    assert r.json()["max_output_tokens"] == 12000
    assert r.json()["failover_attempts"] == -1
    missing = app.put("/api/keys/nope/limits", json={"max_tier": 1}, headers=admin)
    assert missing.status_code == 404
    mine = {"Authorization": f"Bearer {token}"}
    assert app.put(url, json={"is_admin": True}, headers=mine).status_code == 403


def test_a_new_key_can_be_created_admin_over_the_api(app):
    admin = {"Authorization": f"Bearer {_ENV_KEY}"}
    r = app.post(
        "/api/keys",
        json={"user": "hermes", "is_admin": True, "max_output_tokens": 64000},
        headers=admin,
    )
    assert r.status_code == 201
    assert r.json()["is_admin"] is True and r.json()["max_output_tokens"] == 64000


def test_the_limits_report_is_served_to_admins_only(app):
    app.replies["finish"] = "length"
    _chat(app, _ENV_KEY, max_tokens=32000)
    r = app.get("/api/limits?days=7", headers=_bearer(_ENV_KEY))
    assert r.status_code == 200
    body = r.json()
    assert body["days"] == 7
    assert body["usage"][0]["cut_off"] == 1
    token = _mint(app.cr, user="cursor")
    assert app.get("/api/limits", headers=_bearer(token)).status_code == 403


def test_an_admin_keys_rate_limit_counts_only_its_own_traffic(app):
    token = _mint(app.cr, user="crews", is_admin=True, rl_window_s=3600, rl_max_req=1)
    # Another admin tool's traffic in the same window must not use up this key.
    app.cr.record_usage(UsageRecord(user="admin", key_prefix="env:other"))
    assert _chat(app, token).status_code == 200
    r = _chat(app, token)
    assert r.status_code == 429


# ── room for memory context ───────────────────────────────────────────────────


def test_no_room_is_kept_when_there_is_no_memory(monkeypatch):
    # conftest makes get_gbrain raise; a dummy client counts as absent too.
    assert _proxy._gbrain_reserve() == 0

    class _DummyGBrainClient:
        pass

    monkeypatch.setattr(_proxy, "get_gbrain", lambda: _DummyGBrainClient())
    assert _proxy._gbrain_reserve() == 0


def test_room_is_kept_for_memory_when_it_is_present(monkeypatch):
    class Real:
        pass

    monkeypatch.setattr(_proxy, "get_gbrain", lambda: Real())
    assert _proxy._gbrain_reserve() == 4000
    monkeypatch.setenv("SMART_ROUTER_GBRAIN_CONTEXT_RESERVE_TOKENS", "0")
    assert _proxy._gbrain_reserve() == 0


def test_the_requested_output_helper():
    assert _proxy._requested_output({}) == 0
    assert _proxy._requested_output({"max_tokens": "1200"}) == 1200
    assert _proxy._requested_output({"max_completion_tokens": 900}) == 900
    assert _proxy._requested_output({"max_tokens": "lots"}) == 0
    assert _proxy._finish_reason({"choices": [{"finish_reason": "length"}]}) == "length"
    assert _proxy._finish_reason(None) == ""
    assert _proxy._finish_reason({"choices": []}) == ""
