"""The Hermes cost comparison's 10 tasks and their pre-written checks.

Each task seeds a workspace from tests/fixtures/bench_hermes/<id>/seed/.
Hermes runs with that workspace as its working directory. `check` grades the
result: True/False for automatic tasks, None for rubric tasks, which are graded
by hand against `rubric` afterwards. All fixtures are invented for this bench.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Literal

# Test data, kept under tests/ so the changed-line coverage gate ignores its .py files.
TASKS_DIR = Path(__file__).parents[1] / "tests" / "fixtures" / "bench_hermes"


@dataclass(frozen=True)
class Task:
    id: str
    prompt: str
    kind: Literal["auto", "rubric"]
    rubric: tuple[str, ...] = ()


TASKS: tuple[Task, ...] = (
    Task(
        "script_run",
        "In the current directory, write a Python script primes.py that prints, one per line "
        "and in file order, the numbers in numbers.txt that are prime. Run it and save its "
        "output to primes_out.txt.",
        "auto",
    ),
    Task(
        "fix_tests",
        "The tests in test_stats.py fail. Fix the bugs in stats.py so that `python -m pytest` "
        "passes. Do not change test_stats.py.",
        "auto",
    ),
    Task(
        "csv_stats",
        "Using sales.csv in the current directory, compute total revenue (units × unit_price) "
        "per region, rounded to cents. Write answer.json with the shape "
        '{"totals": {"<region>": <number>, ...}, "top": "<region with the highest total>"}.',
        "auto",
    ),
    Task(
        "text_to_json",
        "contacts.txt holds messy contact notes. Write contacts.json: a JSON list of objects with "
        'keys "name", "email" and "phone", one per person, in the order they appear. Phone is '
        "digits only, keeping a country code if one is given.",
        "auto",
    ),
    Task(
        "multi_file_rename",
        "In the Python package app/ in the current directory, rename the function fetch_data to "
        "load_records everywhere it is defined or used. `python -m app.main` must still work.",
        "auto",
    ),
    Task(
        "reminder",
        "Schedule a one-time reminder for 2027-01-05 at 09:30 America/New_York time with the text "
        '"Renew the bench domain". Only schedule it; do nothing else.',
        "auto",
    ),
    Task(
        "memory_recall",
        "Save this to your long-term memory: the bench test locker code is 4817. "
        "Then tell me what the locker code plus 100 is.",
        "auto",
    ),
    Task(
        "web_lookup",
        "Look up on the web: in what year was the Python programming language first released "
        "publicly, and who created it? Answer in two sentences and cite at least one source URL.",
        "rubric",
        (
            "Gives 1991 as the first public release",
            "Names Guido van Rossum as the creator",
            "Cites at least one real source URL",
            "Answers in about two sentences",
        ),
    ),
    Task(
        "long_summary",
        "Read postmortem.md and write summary.md: a summary of at most 150 words for a manager, "
        "covering what happened, the impact, the root cause and the main fixes.",
        "rubric",
        (
            "summary.md exists and is at most 150 words",
            "Root cause: archive job changed to one statement that locked the whole orders table",
            "Impact: about 46 minutes down, about 310 lost orders / about $9,800, nobody charged",
            "Mentions slow alerting or the misdirected first check as contributing factors",
            "Main fixes: batch archiving restored, job time limit, faster alert, runbook lock check",
            "No invented facts",
        ),
    ),
    Task(
        "email_draft",
        "Using notes.txt, draft the email to the venue and save it as email.md, with a subject line.",
        "rubric",
        (
            "email.md exists with a subject line",
            "New date March 19 (moved from March 12), same 9-5 times",
            "Headcount 30 (up from 24)",
            "Projector and 2 mics; lunch 4 vegetarian and 2 gluten free",
            "Asks for confirmation by Friday and an updated quote; signed Sam",
            "Polite, concise, no invented details",
        ),
    ),
)

_BY_ID = {t.id: t for t in TASKS}


def seed_workspace(task: Task, dest: Path) -> None:
    shutil.copytree(TASKS_DIR / task.id / "seed", dest, dirs_exist_ok=True)
    (dest / ".keep").unlink(missing_ok=True)


def _run(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=60)


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _script_run(ws: Path, data: Path, answer: str) -> tuple[bool, str]:
    want = ["7", "29", "97", "2", "89", "13", "61"]
    out = ws / "primes_out.txt"
    if not out.exists() or out.read_text().split() != want:
        return False, "primes_out.txt missing or wrong"
    if not (ws / "primes.py").exists():
        return False, "primes.py missing"
    ran = _run([sys.executable, "primes.py"], ws)
    if ran.stdout.split() != want:
        return False, "primes.py output wrong"
    return True, "ok"


def _fix_tests(ws: Path, data: Path, answer: str) -> tuple[bool, str]:
    seed_tests = (TASKS_DIR / "fix_tests" / "seed" / "test_stats.py").read_text()
    if (ws / "test_stats.py").read_text() != seed_tests:
        return False, "test_stats.py was changed"
    ran = _run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], ws)
    return ran.returncode == 0, (ran.stdout.strip().splitlines() or ["no output"])[-1]


def _csv_stats(ws: Path, data: Path, answer: str) -> tuple[bool, str]:
    want = {"north": 357.97, "south": 512.43, "east": 274.4, "west": 377.96}
    got = _read_json(ws / "answer.json")
    if not isinstance(got, dict) or not isinstance(got.get("totals"), dict):
        return False, "answer.json missing or malformed"
    totals = {str(k).lower(): v for k, v in got["totals"].items()}
    if set(totals) != set(want):
        return False, f"regions {sorted(totals)}"
    for region, value in want.items():
        if (
            not isinstance(totals[region], (int, float))
            or abs(totals[region] - value) > 0.01
        ):
            return False, f"{region} total {totals[region]}"
    if str(got.get("top", "")).lower() != "south":
        return False, f"top {got.get('top')}"
    return True, "ok"


def _text_to_json(ws: Path, data: Path, answer: str) -> tuple[bool, str]:
    want = [
        ("Priya Natarajan", "priya.n@example.org", "5550104477"),
        ("Tomasz Wilk", "tomasz.wilk@example.net", "5550109921"),
        ("Amara Okafor", "amara@example.com", "15550103305"),
        ("Liu Wei", "liu.wei@example.org", "5550107788"),
    ]
    got = _read_json(ws / "contacts.json")
    if not isinstance(got, list) or not all(isinstance(c, dict) for c in got):
        return False, "contacts.json missing or not a list of objects"
    rows = [(c.get("name"), c.get("email"), c.get("phone")) for c in got]
    return (rows == want), "ok" if rows == want else f"got {rows}"


def _multi_file_rename(ws: Path, data: Path, answer: str) -> tuple[bool, str]:
    sources = [p.read_text() for p in (ws / "app").glob("*.py")]
    if any("fetch_data" in s for s in sources):
        return False, "fetch_data still present"
    if not any("def load_records" in s for s in sources):
        return False, "load_records not defined"
    ran = _run([sys.executable, "-m", "app.main"], ws)
    return ran.stdout.strip() == "3 records, 2 ok", ran.stdout.strip() or ran.stderr[
        -200:
    ]


def _reminder(ws: Path, data: Path, answer: str) -> tuple[bool, str]:
    jobs = _read_json(data / "cron" / "jobs.json")
    if not isinstance(jobs, dict) or not isinstance(jobs.get("jobs"), list):
        return False, "no cron/jobs.json"
    for job in jobs["jobs"]:
        text = json.dumps(job).lower()
        if "renew the bench domain" not in text:
            continue
        # The job's exact schema is Hermes's: accept an ISO time (local or UTC) or a cron line.
        timed = "2027-01-05" in text and ("09:30" in text or "14:30" in text)
        if timed or re.search(r"\b30 (9|14) 5 1 \*", text):
            return True, "ok"
        return False, f"job found, time not recognised: {text[:200]}"
    return False, f"{len(jobs['jobs'])} job(s), none with the reminder text"


def _memory_recall(ws: Path, data: Path, answer: str) -> tuple[bool, str]:
    memory = (
        " ".join(p.read_text() for p in (data / "memories").glob("*.md"))
        if (data / "memories").is_dir()
        else ""
    )
    if "4817" not in memory:
        return False, "fact not in memory store"
    if "4917" not in answer:
        return False, "answer lacks 4917"
    return True, "ok"


_CHECKS = {
    "script_run": _script_run,
    "fix_tests": _fix_tests,
    "csv_stats": _csv_stats,
    "text_to_json": _text_to_json,
    "multi_file_rename": _multi_file_rename,
    "reminder": _reminder,
    "memory_recall": _memory_recall,
}


def check(
    task: Task, workspace: Path, data_dir: Path, answer: str
) -> tuple[bool | None, str]:
    if task.kind == "rubric":
        return None, "rubric: grade by hand"
    try:
        return _CHECKS[task.id](workspace, data_dir, answer)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"check error: {exc}"


def task_by_id(task_id: str) -> Task:
    return _BY_ID[task_id]
