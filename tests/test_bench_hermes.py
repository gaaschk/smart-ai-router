"""Hermes bench harness: usage accounting, budget, schedule and runner (offline)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

from scripts.bench_hermes import estimate_next, next_run_allowed, run_usage

T0 = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)


def _usage_db(path: Path, rows: list[tuple]) -> Path:
    """rows: (ts, key_prefix, routed_model, prompt, completion, cached, cost, status)."""
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE usage_log (id INTEGER PRIMARY KEY, ts TEXT, user TEXT, key_prefix TEXT,"
        " routed_model TEXT, domain TEXT, complexity TEXT, prompt_tokens INTEGER,"
        " completion_tokens INTEGER, cost_usd REAL, status INTEGER, cached_tokens INTEGER)"
    )
    for ts, key, model, p, c, cached, cost, status in rows:
        con.execute(
            "INSERT INTO usage_log (ts, user, key_prefix, routed_model, domain, complexity,"
            " prompt_tokens, completion_tokens, cost_usd, status, cached_tokens)"
            " VALUES (?, '', ?, ?, '', '', ?, ?, ?, ?, ?)",
            (ts.isoformat(), key, model, p, c, cost, status, cached),
        )
    con.commit()
    con.close()
    return path


def test_run_usage_filters_key_and_window(tmp_path):
    db = _usage_db(
        tmp_path / "u.db",
        [
            (T0 + timedelta(seconds=5), "sk-bench", "m/a", 100, 10, 50, 0.01, 200),
            (T0 + timedelta(seconds=9), "sk-bench", "m/b", 200, 20, 0, 0.02, 200),
            (T0 + timedelta(seconds=7), "sk-other", "m/a", 999, 99, 0, 9.0, 200),
            (T0 + timedelta(seconds=90), "sk-bench", "m/a", 999, 99, 0, 9.0, 200),
            (T0 - timedelta(seconds=1), "sk-bench", "m/a", 999, 99, 0, 9.0, 200),
        ],
    )
    u = run_usage(db, "sk-bench", T0, T0 + timedelta(seconds=60))
    assert (u.calls, u.errors) == (2, 0)
    assert (u.prompt_tokens, u.completion_tokens, u.cached_tokens) == (300, 30, 50)
    assert abs(u.cost_usd - 0.03) < 1e-9
    assert u.models == {"m/a": 1, "m/b": 1}


def test_run_usage_counts_errors_with_zero_cost(tmp_path):
    db = _usage_db(
        tmp_path / "u.db",
        [(T0 + timedelta(seconds=1), "sk-bench", "", 0, 0, 0, 0.0, 502)],
    )
    u = run_usage(db, "sk-bench", T0, T0 + timedelta(seconds=10))
    assert (u.calls, u.errors, u.cost_usd) == (1, 1, 0.0)


def test_budget_blocks_run_that_would_cross_cap():
    assert next_run_allowed(9.8, 10, 0.3) is False
    assert next_run_allowed(9.5, 10, 0.5) is True


def test_estimate_next_defaults_then_max():
    assert estimate_next([]) == 0.50
    assert estimate_next([0.1, 0.4]) == 0.4
