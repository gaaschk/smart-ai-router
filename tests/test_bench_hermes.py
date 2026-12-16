"""Hermes bench harness: usage accounting, budget, schedule and runner (offline)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.bench_hermes import (
    SETUPS,
    estimate_next,
    hermes_cmd,
    main,
    next_run_allowed,
    run_usage,
    schedule,
)
from scripts.bench_hermes_tasks import TASKS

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


# --- runner (Task 3) ---------------------------------------------------------


IDS = [t.id for t in TASKS]


class FakeDocker:
    """Stands in for subprocess.run: logs one usage row per Hermes run."""

    def __init__(self, db: Path, cost: float = 0.01, raise_timeout: bool = False):
        self.db, self.cost, self.raise_timeout = db, cost, raise_timeout
        self.runs: list[list[str]] = []
        self.removed: list[str] = []

    def __call__(self, args, **kwargs):
        if args[:3] == ["docker", "rm", "-f"]:
            self.removed.append(args[3])
            return subprocess.CompletedProcess(args, 0, "", "")
        self.runs.append(args)
        con = sqlite3.connect(self.db)
        con.execute(
            "INSERT INTO usage_log (ts, key_prefix, routed_model, prompt_tokens,"
            " completion_tokens, cost_usd, status, cached_tokens)"
            " VALUES (?, 'sk-bench', 'm/x', 10, 1, ?, 200, 0)",
            (datetime.now(timezone.utc).isoformat(), self.cost),
        )
        con.commit()
        con.close()
        if self.raise_timeout:
            raise subprocess.TimeoutExpired(args, kwargs.get("timeout"))
        return subprocess.CompletedProcess(args, 0, "final answer", "")


def _argv(tmp_path: Path, db: Path, *extra: str) -> list[str]:
    template = tmp_path / "template"
    template.mkdir(exist_ok=True)
    (template / "config.yaml").write_text("model: {}\n")
    return [
        "--results", str(tmp_path / "results.json"),
        "--template", str(template),
        "--work-root", str(tmp_path / "runs"),
        "--db", str(db),
        "--key-prefix", "sk-bench",
        *extra,
    ]  # fmt: skip


def _results(tmp_path: Path) -> list[dict]:
    return json.loads((tmp_path / "results.json").read_text())["runs"]


def test_schedule_alternates_and_counts():
    s = schedule(IDS, reps=2)
    assert len(s) == 40 and len(set(s)) == 40
    assert s[0][0] == s[1][0] and (s[0][1], s[1][1]) == ("A", "B")
    assert SETUPS == {
        "A": "smart-auto",
        "B": "openrouter/~anthropic/claude-sonnet-latest",
    }


def test_resume_skips_done_runs(tmp_path):
    db = _usage_db(tmp_path / "u.db", [])
    done = [
        {"task": t, "setup": s, "rep": r, "usage": {"cost_usd": 0.0}}
        for t, s, r in schedule(IDS)[:3]
    ]
    (tmp_path / "results.json").write_text(json.dumps({"runs": done}))
    fake = FakeDocker(db)
    main(_argv(tmp_path, db), exec_fn=fake, settle_s=0)
    assert len(fake.runs) == 37
    assert len(_results(tmp_path)) == 40


def test_timeout_recorded_as_fail_with_usage(tmp_path):
    db = _usage_db(tmp_path / "u.db", [])
    fake = FakeDocker(db, raise_timeout=True)
    main(
        _argv(tmp_path, db, "--only", "script_run", "--reps", "1"),
        exec_fn=fake,
        settle_s=0,
    )
    runs = _results(tmp_path)
    assert len(runs) == 2
    assert all(r["passed"] is False and "timeout" in r["note"] for r in runs)
    assert all(r["usage"]["calls"] == 1 for r in runs)
    # one clean-up before each run, one kill of each timed-out container
    assert len(fake.removed) == 4


def test_budget_stop_before_crossing_cap(tmp_path):
    db = _usage_db(tmp_path / "u.db", [])
    fake = FakeDocker(db, cost=4.0)
    main(_argv(tmp_path, db, "--cap", "10"), exec_fn=fake, settle_s=0)
    # A then B at $4 each = $8; the next A is estimated at $4 and would cross $10.
    assert len(fake.runs) == 2
    assert sum(r["usage"]["cost_usd"] for r in _results(tmp_path)) <= 10


def test_hermes_cmd_never_mounts_owners_hermes(tmp_path):
    argv = hermes_cmd("smart-auto", tmp_path / "hermes-bench" / "d", "n")
    assert not any("Services/hermes/" in a for a in argv)
    assert argv[:3] == ["docker", "run", "--rm"]
    assert "smart-auto" in argv


def test_workspace_lives_inside_hermes_data_dir(tmp_path):
    # Hermes only lets its file tools write under /opt/data (HERMES_WRITE_SAFE_ROOT),
    # as in the owner's own Hermes, so the task folder must sit inside the data dir.
    argv = hermes_cmd("smart-auto", tmp_path / "d", "n")
    assert argv.count("-v") == 1
    assert argv[argv.index("--in") + 1] == "/opt/data/workspace"
    assert argv[argv.index("--query-file") + 1] == "/opt/data/.bench_prompt"
    db = _usage_db(tmp_path / "u.db", [])
    main(
        _argv(tmp_path, db, "--only", "script_run", "--reps", "1"),
        exec_fn=FakeDocker(db),
        settle_s=0,
    )
    data = tmp_path / "runs" / "script_run-A-1" / "data"
    assert (data / "workspace" / "numbers.txt").exists()
    assert (data / ".bench_prompt").exists()
    assert not (data / "workspace" / ".prompt").exists()


def test_stale_container_removed_before_each_run(tmp_path):
    # A crashed earlier harness can leave a container with the same name behind.
    db = _usage_db(tmp_path / "u.db", [])
    calls: list[list[str]] = []
    fake = FakeDocker(db)

    def spy(args, **kwargs):
        calls.append(args)
        return fake(args, **kwargs)

    main(
        _argv(tmp_path, db, "--only", "script_run", "--reps", "1"),
        exec_fn=spy,
        settle_s=0,
    )
    runs = [i for i, a in enumerate(calls) if a[:2] == ["docker", "run"]]
    for i in runs:
        assert calls[i - 1][:3] == ["docker", "rm", "-f"]
        assert calls[i - 1][3] == calls[i][calls[i].index("--name") + 1]


def test_docker_error_is_not_recorded_as_a_task_fail(tmp_path):
    # Exit 125 is Docker failing to start the container, not Hermes failing the task.
    db = _usage_db(tmp_path / "u.db", [])

    def broken(args, **kwargs):
        if args[:3] == ["docker", "rm", "-f"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 125, "", "docker: Conflict.")

    rc = main(
        _argv(tmp_path, db, "--only", "script_run", "--reps", "1"),
        exec_fn=broken,
        settle_s=0,
    )
    assert rc != 0
    assert not (tmp_path / "results.json").exists()
