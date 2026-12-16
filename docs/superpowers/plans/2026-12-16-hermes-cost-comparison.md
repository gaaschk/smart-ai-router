# Hermes cost comparison Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Measure what Hermes costs, and how often it finishes, on 10 real tasks through `smart-auto` vs one pinned strong model, and publish the result.

**Architecture:** A harness on the mini runs each task in a throwaway Hermes container with a fresh copy of a template data folder and a fresh workspace. It then runs that task's check and sums the router's `usage_log` rows for the dedicated bench key over the run's time window. Pure logic goes in two small modules with offline tests. The paid runs happen on the mini, with two gates for the owner: the key, and a trial run before the full run.

**Tech Stack:** Python 3 (repo's `uv` env), stdlib `sqlite3`/`subprocess`, pytest, Docker on the mini, Hermes image `nousresearch/hermes-agent@sha256:d4d5a7ccb8970eb225a094b96e310c3ab72f7ce271d79e9c54e91b5e7bf2bd7b`.

**Spec:** `docs/superpowers/specs/2026-12-16-hermes-cost-comparison-design.md`

## Global Constraints

- Setup A model: `smart-auto`. Setup B model: `openrouter/~anthropic/claude-sonnet-latest`.
- 10 tasks × 2 runs × 2 setups = 40 runs, alternating A/B, each in a fresh session, workspace and data folder.
- Spending cap: **$10 total**, enforced by the harness, because router keys have no dollar cap.
- Dedicated router key `hermes-bench`, created by the owner. The key is never printed, logged or committed.
- Never touch `~/Services/hermes/` (the owner's Hermes) or its container. The bench lives in `~/Services/hermes-bench/`.
- The repo is public: task text and fixtures are written from scratch, and nothing captured from the owner goes in.
- Checks are committed before the first paid run.
- Per run: about 30 turns and about 600 s (`--max-turns 30 --run-budget 600`), plus a hard kill at 660 s.
- Estimated or missing costs are labelled as such in the report. Rubric grades are labelled "model-graded".

## Review Focus

1. **A run that hangs**, for example Hermes waiting on a manual approval in one-shot mode: it's killed at the hard limit, recorded as `fail` with reason `timeout`, and its usage is still counted.
2. **A harness crash or restart mid-way:** a rerun skips runs already in `results.json` and never pays for the same run twice.
3. **Other traffic in the same time window:** the owner's Hermes and the crews app hit the router at the same time. Only rows whose `key_prefix` matches the bench key count.
4. **Requests that fail with no model answering:** `status != 200` rows are counted as errors, cost included even when it's zero, and the run's check decides pass or fail.
5. **The budget edge:** the run that would cross $10 is not started. The estimate is the most expensive run seen so far for that setup, or $0.50 before any run.

---

### Task 1: Tasks and their checks

**Files:**
- Create: `scripts/bench_hermes_tasks.py`
- Create: `scripts/bench_hermes_tasks/<task_id>/` (workspace seed files per task; `solution/` overlay used only by tests)
- Test: `tests/test_bench_hermes_tasks.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class Task: id: str; prompt: str; kind: Literal["auto", "rubric"]; rubric: tuple[str, ...] = ()`
  - `TASKS: tuple[Task, ...]` with exactly 10 entries, ids `script_run, fix_tests, csv_stats, text_to_json, multi_file_rename, reminder, memory_recall, web_lookup, long_summary, email_draft`.
  - `seed_workspace(task: Task, dest: Path) -> None` copies the seed files.
  - `check(task: Task, workspace: Path, data_dir: Path, answer: str) -> tuple[bool | None, str]` returns `(passed, note)`, and `None` for rubric tasks.

- [ ] **Step 1: Write the failing tests**
  - `test_ten_tasks_unique_ids`: `len(TASKS) == 10` and the ids are unique and match the list above.
  - `test_auto_check_fails_on_untouched_workspace[task]` (parametrized over the `auto` tasks): seed into `tmp_path`, `check(...)[0] is False`.
  - `test_auto_check_passes_on_solution[task]`: seed, copy `solution/` over the workspace (and a solution data dir for `reminder`/`memory_recall`), use a solution answer string, then `check(...)[0] is True`.
  - `test_rubric_tasks_return_none`: `check(...)[0] is None`, and each rubric task has ≥3 rubric points.
  - `test_fixtures_hold_no_private_text`: no published bench file contains the owner's name, an email address or a router key (case-insensitive).
- [ ] **Step 2: Run `uv run pytest tests/test_bench_hermes_tasks.py -v`**. Expected: FAIL (module missing).
- [ ] **Step 3: Write the 10 tasks, the seeds and `check`.** Notes:
  - `fix_tests` runs `python -m pytest -q` in the workspace with a 60 s timeout.
  - `reminder`: find where Hermes stores cron jobs inside the data dir. Run `docker exec hermes hermes cron --help` and inspect `~/Services/hermes/data` read-only, but don't modify it. Assert one job with the requested time and text.
  - `memory_recall`: the prompt asks Hermes to save a made-up fact to memory, then answer a question that needs it. The check requires the fact in Hermes's memory store and the right value in `answer`.
  - `web_lookup` must ask for a stable public fact with sources.
- [ ] **Step 4: Run the tests.** Expected: PASS.
- [ ] **Step 5: Commit** `git add scripts/bench_hermes_tasks.py scripts/bench_hermes_tasks tests/test_bench_hermes_tasks.py && git commit -m "Hermes bench: 10 tasks with pre-written checks"`

### Task 2: Usage and budget accounting

**Files:**
- Create: `scripts/bench_hermes.py` (accounting part)
- Test: `tests/test_bench_hermes.py`

**Interfaces:**
- Produces:
  - `@dataclass class RunUsage: calls: int; errors: int; prompt_tokens: int; completion_tokens: int; cached_tokens: int; cost_usd: float; models: dict[str, int]`
  - `run_usage(db_path: Path, key_prefix: str, start: datetime, end: datetime) -> RunUsage` opens the db read-only (`file:…?mode=ro`, `uri=True`). It reads `usage_log` rows with `key_prefix = ?` and `ts` in `[start, end]` (UTC ISO strings, as the router writes them). `errors` counts `status != 200`. `models` counts `routed_model`.
  - `next_run_allowed(spent: float, cap: float, est_next: float) -> bool` is `spent + est_next <= cap`.
  - `estimate_next(costs_so_far: list[float], default: float = 0.50) -> float` returns the max, or the default when the list is empty.

- [ ] **Step 1: Write the failing tests** against a temp sqlite holding the `usage_log` columns from `smart_ai_router/store/sqlite_store.py` plus `cached_tokens`:
  - `test_run_usage_filters_key_and_window`: rows for another key and outside the window are ignored. Totals and `models` match the hand-computed values.
  - `test_run_usage_counts_errors_with_zero_cost`: a `status=502, cost_usd=0` row gives `errors == 1` and `calls` includes it.
  - `test_budget_blocks_run_that_would_cross_cap`: `next_run_allowed(9.8, 10, 0.3) is False`, and `next_run_allowed(9.5, 10, 0.5) is True`.
  - `test_estimate_next_defaults_then_max`: `estimate_next([]) == 0.50`, and `estimate_next([0.1, 0.4]) == 0.4`.
- [ ] **Step 2: Run `uv run pytest tests/test_bench_hermes.py -v`**. Expected: FAIL.
- [ ] **Step 3: Implement the three functions** in `scripts/bench_hermes.py`.
- [ ] **Step 4: Run the tests.** Expected: PASS.
- [ ] **Step 5: Commit** `"Hermes bench: usage and budget accounting"`

### Task 3: Runner (schedule, resume, one run)

**Files:**
- Modify: `scripts/bench_hermes.py`
- Test: `tests/test_bench_hermes.py`

**Interfaces:**
- Consumes: `TASKS`, `seed_workspace`, `check` (Task 1), `run_usage`, `next_run_allowed`, `estimate_next` (Task 2).
- Produces:
  - `SETUPS = {"A": "smart-auto", "B": "openrouter/~anthropic/claude-sonnet-latest"}`
  - `schedule(task_ids: list[str], reps: int = 2) -> list[tuple[str, str, int]]` returns `(task_id, setup, rep)` in the order rep → task → A then B, alternating so each task's A and B run back to back.
  - `hermes_cmd(model: str, prompt_file: str) -> list[str]` builds the `docker run --rm` argv. It mounts the fresh data dir at `/opt/data` and the workspace at `/workspace`, adds `--add-host host.docker.internal:host-gateway` only if the existing Hermes compose does the same (check it), passes `-e HERMES_UID=501 -e HERMES_GID=20`, and runs `chat -Q --query-file /workspace/.prompt -m <model> --in /workspace --max-turns 30 --run-budget 600`.
  - `run_one(task, setup, rep, *, template_dir: Path, work_root: Path, db_path: Path, key_prefix: str, exec_fn=subprocess.run) -> dict` copies `template_dir` to a fresh data dir, seeds the workspace, writes the prompt, calls `exec_fn` with `timeout=660` (on `TimeoutExpired`, the result is `fail` with reason `timeout`), runs `check`, and attaches `run_usage` for the run's window plus a 5 s tail. It returns `{task, setup, rep, passed, note, seconds, usage: asdict(RunUsage), answer}`.
  - `main(argv)` takes `--results PATH`, `--template DIR`, `--db PATH`, `--key-prefix STR`, `--cap 10`, `--only TASK_ID` and `--reps N`. It loads existing results and skips done `(task, setup, rep)`. Before each run it checks `next_run_allowed` against the setup's past costs, stopping with a message if not allowed. It appends and rewrites `results.json` after every run.
- [ ] **Step 1: Write the failing tests** (`exec_fn` is a fake, so no Docker and no network):
  - `test_schedule_alternates_and_counts`: there are 40 entries for 10 tasks, `[0:2]` are the same task with setups A then B, and there are no duplicates.
  - `test_resume_skips_done_runs`: with a results file holding 3 done runs, `main` calls `exec_fn` 37 times.
  - `test_timeout_recorded_as_fail_with_usage`: a fake raising `TimeoutExpired` gives `passed is False`, a note containing `timeout`, and `usage` still present.
  - `test_budget_stop_before_crossing_cap`: with the usage db seeded so each run costs $4, a cap of $10 runs 2 runs per setup at most and then stops. No run starts once `spent + estimate > cap`.
  - `test_hermes_cmd_never_mounts_owners_hermes`: no argv element contains `Services/hermes/` (only `hermes-bench`).
- [ ] **Step 2: Run the tests.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run `uv run pytest tests/test_bench_hermes.py tests/test_bench_hermes_tasks.py -v` and the full `uv run pytest -q`.** Expected: PASS. Coverage gate ≥80% (`uv run coverage run -m pytest && uv run coverage report`).
- [ ] **Step 5: Commit** `"Hermes bench: runner with resume, timeout and budget stop"`

### Task 4: Bench folder on the mini, and the trial run (gate: the owner)

**Files:** none in the repo. The mini gets `~/Services/hermes-bench/{template/,runs/,results/}`.

- [ ] **Step 1: Copy the harness to the mini.** Copy the branch's `scripts/bench_hermes*.py` and `scripts/bench_hermes_tasks/` to `~/Services/hermes-bench/harness/`, and check that `python3 -c "import sqlite3"` works there. Put the harness's two module files in a folder it can import as `scripts.*`, or run it from the repo checkout at `~/Services/smart-ai-router/repo` on this branch.
- [ ] **Step 2: Build the template data dir.** Copy only `config.yaml` from `~/Services/hermes/data/` into `~/Services/hermes-bench/template/`, then set `webapp.enabled: false` and remove `plugins`. Create `template/.env` with an empty `OPENAI_API_KEY=` (use the same variable name the owner's `.env` uses for the router key; read the names only, never the values).
- [ ] **Step 3: the owner creates the router key `hermes-bench`** on the router's keys page and pastes it into the template `.env` (`ssh -t mini nano Services/hermes-bench/template/.env`). Then read its `key_prefix` from `api_keys` read-only.
- [ ] **Step 4: Trial run:** `--only script_run --reps 1`, which is 2 runs. Expected: 2 rows in `results.json`, each with `usage.calls > 0`. Setup B's `models` contains only an Anthropic Sonnet id, and nothing appears in `~/Services/hermes/data`. Run `ls -la --time-style=full-iso` before and after and compare.
- [ ] **Step 5: Report to the owner:** the trial's two costs and an estimate for the full run. Wait for his OK before Task 5.

### Task 5: Full run

- [ ] **Step 1: Run on the mini in the background**, writing a log: `--cap 10 --reps 2 --results ~/Services/hermes-bench/results/results.json`.
- [ ] **Step 2: Verify.** Expect 40 rows, or a logged budget stop with the total under $10. Cross-check the sum of `cost_usd` against a direct `usage_log` query for the bench key over the whole run.

### Task 6: Grading, report, review

**Files:**
- Create: `docs/investigations/hermes-cost-2026-12/README.md`
- Create: `docs/investigations/hermes-cost-2026-12/results.json` (copied from the mini; `answer` fields of rubric tasks kept, nothing private in them by construction)

- [ ] **Step 1: Grade the 3 rubric tasks** against their rubric points. Record `passed` and a note in `results.json`, marked `"grader": "model"`, and list them for a human to spot-check.
- [ ] **Step 2: Write the README.** Cover the source and setup (image digest, models, key isolation), the method, a table per task per setup (passes/2, cost, calls, seconds, models used), totals, the headline sentence, findings, and limits: 2 runs, one strong baseline, a model grader, catalog prices and cache effects.
- [ ] **Step 3: Write a ≤120-word post summary** at the end of the README, under "Summary for posting".
- [ ] **Step 4: Run an independent review** with `superpowers:requesting-code-review` on the branch. Fix what it confirms.
- [ ] **Step 5: Commit, push the branch and open a PR.** Opening the PR needs the owner's yes.
