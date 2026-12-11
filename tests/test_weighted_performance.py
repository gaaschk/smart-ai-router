import unittest

from smart_ai_router.routing_performance import PerformanceSample, summarize_performance


class PerformanceTests(unittest.TestCase):
    def test_robust_statistics(self):
        rows = [PerformanceSample("a", 100 + i, 100 + i, 30) for i in range(39)]
        rows.append(PerformanceSample("a", 150, 99999, 0.1))
        a = summarize_performance(rows, now=160)["a"]
        self.assertEqual(a.median_tps, 30)
        self.assertEqual(a.p95_latency_ms, 137)

    def test_window_cap_and_invalid_samples(self):
        rows = [
            PerformanceSample("a", 100, 10, 12),
            PerformanceSample("a", 120, 20, 20),
            PerformanceSample("a", 140, 30, None),
            PerformanceSample("a", 150, 40, float("nan")),
            PerformanceSample("a", 161, 50, 50),
            PerformanceSample("a", 159, float("inf"), 100),
            PerformanceSample("b", 159, 50, 10),
        ]
        result = summarize_performance(
            rows,
            now=160,
            window_seconds=50,
            max_samples=2,
            min_throughput_samples=2,
            min_latency_samples=2,
        )
        self.assertEqual(result["a"].latency_count, 2)
        self.assertEqual(result["a"].p95_latency_ms, 40)
        self.assertIsNone(result["a"].median_tps)
        self.assertIsNone(result["b"].p95_latency_ms)
        self.assertEqual(result["b"].throughput_count, 1)


if __name__ == "__main__":
    unittest.main()


def test_weighted_policy_lets_slow_openai_compete_and_keeps_premium_opt_in(monkeypatch):
    from smart_ai_router.models import ModelSpec
    from smart_ai_router.router import select_from
    from smart_ai_router.taxonomy import DomainNeed, PromptProfile

    def spec(name, price, quality, speed=0):
        from datetime import datetime, timezone

        return ModelSpec(
            name,
            provider="openrouter",
            reliability=1,
            cost_input=price,
            cost_output=price,
            observed_tps=speed,
            observed_tps_at=datetime.now(timezone.utc).isoformat(),
            profile={"software_engineering": quality},
        )

    monkeypatch.setenv("SMART_ROUTER_MIN_TOKENS_PER_SECOND", "30")
    monkeypatch.setenv("SMART_ROUTER_EXPLICIT_ONLY_MODELS", "opus")
    p = PromptProfile((DomainNeed("software_engineering", "specialist"),))
    cheap = spec("openrouter/test/cheap", 0.4, 0.84)
    sol = spec("openrouter/openai/sol", 2, 0.93, 25)
    pricey = spec("openrouter/test/pricey", 8, 0.94)
    opus = spec("openrouter/test/opus", 0.1, 0.99)
    assert select_from([cheap, sol, pricey, opus], profile=p).model == pricey.value
    monkeypatch.setenv("SMART_ROUTER_WEIGHTED_MODEL_ROUTING", "true")
    d = select_from([cheap, sol, pricey, opus], profile=p)
    assert d.model == sol.value and d.qualified and not d.slow_excluded
    # A pricier model is still eligible if it is the only qualified option.
    assert select_from([cheap, pricey, opus], profile=p).model == pricey.value


def test_store_uses_only_completed_attempt_samples():
    from smart_ai_router.models import UsageRecord
    from smart_ai_router.store.sqlite_store import SqliteStore

    store = SqliteStore(":memory:")
    for _ in range(39):
        store.record_usage(
            UsageRecord(
                routed_model="example",
                modality="text",
                status=200,
                completion_tokens=100,
                provider_attempt_ms=2500,
                latency_ms=9000,
            )
        )
    store.record_usage(
        UsageRecord(
            routed_model="example",
            modality="text",
            status=200,
            completion_tokens=60,
            provider_attempt_ms=30000,
        )
    )
    for _ in range(50):
        store.record_usage(
            UsageRecord(
                routed_model="example",
                modality="text",
                status=200,
                completion_tokens=100,
                latency_ms=100000,
            )
        )
    stats = store.performance_summaries()["example"]
    assert stats.throughput_count == stats.latency_count == 40
    assert stats.median_tps == 40
    assert stats.p95_latency_ms == 2500


def test_usage_round_trips_exploration_and_attempt_timing():
    from smart_ai_router.models import UsageRecord
    from smart_ai_router.store.sqlite_store import SqliteStore

    store = SqliteStore(":memory:")
    store.record_usage(
        UsageRecord(
            user="demo", routed_model="demo", explored=True, provider_attempt_ms=275
        )
    )
    (usage,) = store.recent_usage("demo", "")
    assert usage.explored is True
    assert usage.provider_attempt_ms == 275


def test_mini_usage_schema_migrates_without_losing_history(tmp_path):
    import sqlite3

    from smart_ai_router.models import UsageRecord
    from smart_ai_router.store.sqlite_store import SqliteStore

    path = tmp_path / "mini.db"
    initial = SqliteStore(path)
    initial.record_usage(
        UsageRecord(user="demo", routed_model="demo", provider_attempt_ms=125)
    )
    with sqlite3.connect(path) as con:
        con.execute("ALTER TABLE usage_log DROP COLUMN explored")
        con.execute("DROP TABLE turn_outcome")

    merged = SqliteStore(path)
    merged.record_usage(
        UsageRecord(
            user="demo", routed_model="demo", explored=True, provider_attempt_ms=275
        )
    )
    rows = sorted(
        merged.recent_usage("demo", ""), key=lambda row: row.provider_attempt_ms
    )
    assert [(r.provider_attempt_ms, r.explored) for r in rows] == [
        (125, False),
        (275, True),
    ]
