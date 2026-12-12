"""Bumped specialist work stays out of the frontier tier, weighted mode honors
cost_quality_bias, and cache reads are persisted per request."""

from pytest import approx

from smart_ai_router.models import ModelSpec, UsageRecord
from smart_ai_router.router import select_from
from smart_ai_router.taxonomy import DEPTHS, DomainNeed, PromptProfile

_LOADED = dict(demands=frozenset({"factual_precision", "agentic"}), stakes="high")


def _p(*needs, demands=frozenset(), stakes="low"):
    return PromptProfile(
        domains=tuple(DomainNeed(f, d) for f, d in needs),
        demands=demands,
        stakes=stakes,
    )


def _spec(name, price, score):
    return ModelSpec(
        name,
        provider="openrouter",
        reliability=1,
        tools=True,
        cost_input=price,
        cost_output=price * 5,
        profile={"software_engineering": score},
    )


# Scores from profiler.py's spot checks against the live catalog.
SONNET = _spec("openrouter/anthropic/sonnet-5", 2.0, 0.917)
OPUS = _spec("openrouter/anthropic/opus-5", 5.0, 0.955)
SONNET_OLD = _spec("openrouter/anthropic/sonnet-4.6", 3.0, 0.880)


# ── Requirements ──────────────────────────────────────────────────────────────


def test_bumps_no_longer_lift_specialist_work_to_the_frontier_bar():
    reqs = _p(("software_engineering", "specialist"), **_LOADED).requirements()
    assert reqs["software_engineering"] < DEPTHS["frontier"]
    assert reqs["software_engineering"] == 0.91


def test_bumps_still_tighten_specialist_work():
    plain = _p(("software_engineering", "specialist")).requirements()
    loaded = _p(("software_engineering", "specialist"), **_LOADED).requirements()
    assert loaded["software_engineering"] > plain["software_engineering"]


def test_uncapped_requirements_reproduce_the_old_ladder():
    profile = _p(("software_engineering", "specialist"), **_LOADED)
    reqs = profile.requirements(cap_below_frontier=False)
    assert reqs["software_engineering"] == approx(DEPTHS["frontier"])


def test_frontier_depth_is_not_capped():
    reqs = _p(("software_engineering", "frontier"), **_LOADED).requirements()
    # Still bumped, up to the global 0.97 ceiling.
    assert reqs["software_engineering"] == approx(0.97)


def test_practitioner_bumps_are_unchanged():
    reqs = _p(("data_analysis", "practitioner"), **_LOADED).requirements()
    assert reqs["data_analysis"] == approx(DEPTHS["practitioner"] + 0.08)


# ── Selection ─────────────────────────────────────────────────────────────────


def test_loaded_specialist_coding_routes_to_sonnet_not_opus():
    profile = _p(("software_engineering", "specialist"), **_LOADED)
    pick = select_from([SONNET_OLD, SONNET, OPUS], profile=profile, needs_tools=True)
    assert pick.model == SONNET.value and pick.qualified


def test_explicit_frontier_still_routes_to_opus():
    profile = _p(("software_engineering", "frontier"))
    pick = select_from([SONNET_OLD, SONNET, OPUS], profile=profile, needs_tools=True)
    assert pick.model == OPUS.value and pick.qualified


def test_weighted_bias_zero_keeps_the_existing_pick(monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_WEIGHTED_MODEL_ROUTING", "true")
    profile = _p(("software_engineering", "practitioner"))
    pool = [SONNET_OLD, SONNET, OPUS]
    monkeypatch.setenv("SMART_ROUTER_COST_QUALITY_BIAS", "0")
    assert select_from(pool, profile=profile).model == SONNET.value


def test_weighted_mode_honors_cost_quality_bias(monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_WEIGHTED_MODEL_ROUTING", "true")
    profile = _p(("software_engineering", "practitioner"))
    pool = [SONNET_OLD, SONNET, OPUS]
    monkeypatch.setenv("SMART_ROUTER_COST_QUALITY_BIAS", "100")
    # Price no longer counts, so the most headroom wins.
    assert select_from(pool, profile=profile).model == OPUS.value


def test_weighted_weights_shift_from_price_to_headroom():
    from smart_ai_router.router import _weighted_weights

    assert _weighted_weights(0.0) == (0.60, 0.30)
    cost_w, quality_w = _weighted_weights(1.0)
    assert cost_w == 0.0 and abs(quality_w - 0.90) < 1e-9
    assert _weighted_weights(2.0) == _weighted_weights(1.0)


# ── Cache reads ───────────────────────────────────────────────────────────────


def test_cached_tokens_round_trip():
    from smart_ai_router.store.sqlite_store import SqliteStore

    store = SqliteStore(":memory:")
    store.record_usage(
        UsageRecord(
            user="demo", routed_model="m", prompt_tokens=1000, cached_tokens=800
        )
    )
    (usage,) = store.recent_usage("demo", "")
    assert usage.cached_tokens == 800


def test_cached_tokens_column_is_added_to_an_old_database(tmp_path):
    import sqlite3

    from smart_ai_router.store.sqlite_store import SqliteStore

    path = tmp_path / "old.db"
    SqliteStore(path)
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE usage_log DROP COLUMN cached_tokens")
    conn.commit()
    conn.close()
    store = SqliteStore(path)
    store.record_usage(UsageRecord(user="demo", routed_model="m", cached_tokens=5))
    (usage,) = store.recent_usage("demo", "")
    assert usage.cached_tokens == 5


# ── Savings replay ────────────────────────────────────────────────────────────


def test_savings_replay_prices_the_move_without_writing(tmp_path):
    import hashlib

    from scripts.replay_routing_savings import main, open_read_only, replay
    from smart_ai_router import settings
    from smart_ai_router.store.sqlite_store import SqliteStore

    path = tmp_path / "live.db"
    live = SqliteStore(path)
    for spec in (SONNET_OLD, SONNET, OPUS):
        live.upsert_model(spec)
    loaded = _p(("software_engineering", "specialist"), **_LOADED).to_dict()
    for _ in range(3):
        live.record_usage(
            UsageRecord(
                user="kevin",
                routed_model=OPUS.value,
                prompt_tokens=100_000,
                completion_tokens=2_000,
                cost_usd=0.55,
                profile=loaded,
                tools_offered=True,
            )
        )
    # A pinned request the replay can't reproduce: left out, not mispriced.
    live.record_usage(
        UsageRecord(
            user="kevin",
            routed_model="openrouter/other/pinned",
            cost_usd=1.0,
            profile=loaded,
            tools_offered=True,
        )
    )
    live._conn.close()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    store = open_read_only(str(path))
    settings.bind_store(store)
    try:
        result = replay(store, days=30)
    finally:
        settings.bind_store(None)
    assert result["reproduced"] == 3 and result["not_reproduced"] == 1
    assert result["moved"] == 3
    (flip,) = result["flips"]
    assert flip["from"] == OPUS.value and flip["to"] == SONNET.value
    # Sonnet at $2/$10 on the same tokens: 3 x (0.2 + 0.02) = $0.66.
    assert flip["estimated_cost"] == approx(0.66)
    assert result["estimated_saving_usd"] == approx(1.65 - 0.66)

    assert main(["--db", str(path), "--json"]) == 0
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
