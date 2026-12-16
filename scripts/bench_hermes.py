"""Hermes cost comparison harness: smart-auto vs one pinned strong model.

Runs each task in a throwaway Hermes container on the mini, checks the result,
and totals the router's usage_log rows for the bench key over the run's window.
See docs/superpowers/specs/2026-12-16-hermes-cost-comparison-design.md.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.bench_hermes_tasks import TASKS, Task, check, seed_workspace, task_by_id


@dataclass
class RunUsage:
    calls: int = 0
    errors: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float = 0.0
    models: dict[str, int] = field(default_factory=dict)


def run_usage(
    db_path: Path, key_prefix: str, start: datetime, end: datetime
) -> RunUsage:
    """Usage for one key between start and end (inclusive), read-only."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT ts, routed_model, prompt_tokens, completion_tokens,"
            " COALESCE(cached_tokens, 0), cost_usd, status FROM usage_log WHERE key_prefix = ?",
            (key_prefix,),
        ).fetchall()
    finally:
        con.close()
    u = RunUsage()
    for ts, model, prompt, completion, cached, cost, status in rows:
        # Parsed, not compared as text: the router's ISO strings omit zero microseconds.
        if not start <= datetime.fromisoformat(ts) <= end:
            continue
        u.calls += 1
        u.errors += status != 200
        u.prompt_tokens += prompt or 0
        u.completion_tokens += completion or 0
        u.cached_tokens += cached or 0
        u.cost_usd += cost or 0.0
        if model:
            u.models[model] = u.models.get(model, 0) + 1
    return u


def next_run_allowed(spent: float, cap: float, est_next: float) -> bool:
    return spent + est_next <= cap


def estimate_next(costs_so_far: list[float], default: float = 0.50) -> float:
    return max(costs_so_far, default=default)


# --- runner ------------------------------------------------------------------


SETUPS = {"A": "smart-auto", "B": "openrouter/~anthropic/claude-sonnet-latest"}
IMAGE = "nousresearch/hermes-agent@sha256:d4d5a7ccb8970eb225a094b96e310c3ab72f7ce271d79e9c54e91b5e7bf2bd7b"
HARD_TIMEOUT_S = 660
TAIL = timedelta(seconds=5)
DOCKER_ERROR = 125  # `docker run` itself failed: not a Hermes result


class DockerError(RuntimeError):
    """Docker could not start the run; nothing about the task is known."""


def schedule(task_ids: list[str], reps: int = 2) -> list[tuple[str, str, int]]:
    """rep -> task -> A then B, so a task's two setups run back to back."""
    return [(t, s, r) for r in range(1, reps + 1) for t in task_ids for s in SETUPS]


def hermes_cmd(model: str, data_dir: Path, name: str) -> list[str]:
    """The task folder is data_dir/workspace: Hermes's file tools only write under
    /opt/data (HERMES_WRITE_SAFE_ROOT), as in the owner's own Hermes."""
    return [
        "docker", "run", "--rm", "--name", name,
        "-e", "HERMES_UID=501", "-e", "HERMES_GID=20",
        "-v", f"{data_dir}:/opt/data",
        IMAGE,
        "chat", "-Q", "--query-file", "/opt/data/.bench_prompt", "-m", model,
        "--in", "/opt/data/workspace", "--max-turns", "30", "--run-budget", "600",
    ]  # fmt: skip


def run_one(
    task: Task,
    setup: str,
    rep: int,
    *,
    template_dir: Path,
    work_root: Path,
    db_path: Path,
    key_prefix: str,
    exec_fn=subprocess.run,
    settle_s: float = 3,
) -> dict:
    run_dir = work_root / f"{task.id}-{setup}-{rep}"
    shutil.rmtree(run_dir, ignore_errors=True)  # a crashed earlier attempt
    data = run_dir / "data"
    ws = data / "workspace"
    shutil.copytree(template_dir, data)
    seed_workspace(task, ws)
    (data / ".bench_prompt").write_text(task.prompt)
    name = f"hermes-bench-{task.id}-{setup}-{rep}".replace("_", "-")

    # A harness killed mid-run can leave this container behind; its name would clash.
    exec_fn(["docker", "rm", "-f", name], capture_output=True, text=True)
    start = datetime.now(timezone.utc)
    t0 = time.monotonic()
    answer, timed_out = "", False
    try:
        done = exec_fn(
            hermes_cmd(SETUPS[setup], data, name),
            capture_output=True,
            text=True,
            timeout=HARD_TIMEOUT_S,
        )
        if done.returncode == DOCKER_ERROR:
            raise DockerError((done.stderr or "")[-500:])
        answer = (done.stdout or "") + (
            f"\n[stderr] {done.stderr[-2000:]}" if done.returncode else ""
        )
    except subprocess.TimeoutExpired:
        timed_out = True
        exec_fn(["docker", "rm", "-f", name], capture_output=True, text=True)
    seconds = round(time.monotonic() - t0, 1)
    time.sleep(settle_s)  # the router logs usage just after the reply
    usage = run_usage(db_path, key_prefix, start, datetime.now(timezone.utc) + TAIL)

    if timed_out:
        passed, note = False, f"timeout after {HARD_TIMEOUT_S}s"
    else:
        passed, note = check(task, ws, data, answer)
    return {
        "task": task.id,
        "setup": setup,
        "model": SETUPS[setup],
        "rep": rep,
        "passed": passed,
        "note": note,
        "seconds": seconds,
        "usage": asdict(usage),
        "answer": answer[-4000:],
    }


def main(
    argv: list[str] | None = None, *, exec_fn=subprocess.run, settle_s: float = 3
) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--results", type=Path, required=True)
    ap.add_argument("--template", type=Path, required=True)
    ap.add_argument("--work-root", type=Path, required=True)
    ap.add_argument("--db", type=Path, required=True)
    ap.add_argument("--key-prefix", required=True)
    ap.add_argument("--cap", type=float, default=10.0)
    ap.add_argument("--only", default="")
    ap.add_argument("--reps", type=int, default=2)
    args = ap.parse_args(argv)

    runs: list[dict] = []
    if args.results.exists():
        runs = json.loads(args.results.read_text())["runs"]
    done = {(r["task"], r["setup"], r["rep"]) for r in runs}
    ids = [args.only] if args.only else [t.id for t in TASKS]

    for task_id, setup, rep in schedule(ids, args.reps):
        if (task_id, setup, rep) in done:
            continue
        spent = sum(r["usage"]["cost_usd"] for r in runs)
        est = estimate_next(
            [r["usage"]["cost_usd"] for r in runs if r["setup"] == setup]
        )
        if not next_run_allowed(spent, args.cap, est):
            print(
                f"budget stop: spent ${spent:.4f}, next run est ${est:.4f}, cap ${args.cap}"
            )
            return 0
        try:
            result = run_one(
                task_by_id(task_id),
                setup,
                rep,
                template_dir=args.template,
                work_root=args.work_root,
                db_path=args.db,
                key_prefix=args.key_prefix,
                exec_fn=exec_fn,
                settle_s=settle_s,
            )
        except DockerError as exc:
            print(f"docker error on {task_id} {setup} rep{rep}, not recorded: {exc}")
            return 2
        runs.append(result)
        args.results.parent.mkdir(parents=True, exist_ok=True)
        args.results.write_text(json.dumps({"runs": runs}, indent=2) + "\n")
        u = result["usage"]
        print(
            f"{task_id} {setup} rep{rep}: passed={result['passed']} "
            f"${u['cost_usd']:.4f} calls={u['calls']} {result['seconds']}s",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
