"""The Hermes bench's 10 tasks and their pre-written checks (offline)."""

from __future__ import annotations

from pathlib import Path
import re
import shutil

import pytest

from scripts.bench_hermes_tasks import TASKS, TASKS_DIR, check, seed_workspace

IDS = [
    "script_run",
    "fix_tests",
    "csv_stats",
    "text_to_json",
    "multi_file_rename",
    "reminder",
    "memory_recall",
    "web_lookup",
    "long_summary",
    "email_draft",
]
AUTO = [t for t in TASKS if t.kind == "auto"]
RUBRIC = [t for t in TASKS if t.kind == "rubric"]


def _seeded(task, tmp_path: Path) -> tuple[Path, Path]:
    ws, data = tmp_path / "ws", tmp_path / "data"
    data.mkdir()
    seed_workspace(task, ws)
    return ws, data


def test_ten_tasks_unique_ids():
    assert [t.id for t in TASKS] == IDS


@pytest.mark.parametrize("task", AUTO, ids=lambda t: t.id)
def test_auto_check_fails_on_untouched_workspace(task, tmp_path):
    ws, data = _seeded(task, tmp_path)
    assert check(task, ws, data, "")[0] is False


@pytest.mark.parametrize("task", AUTO, ids=lambda t: t.id)
def test_auto_check_passes_on_solution(task, tmp_path):
    ws, data = _seeded(task, tmp_path)
    sol = TASKS_DIR / task.id / "solution"
    if (sol / "workspace").is_dir():
        shutil.copytree(sol / "workspace", ws, dirs_exist_ok=True)
    if (sol / "data").is_dir():
        shutil.copytree(sol / "data", data, dirs_exist_ok=True)
    answer = (sol / "answer.txt").read_text() if (sol / "answer.txt").exists() else ""
    passed, note = check(task, ws, data, answer)
    assert passed is True, note


@pytest.mark.parametrize("task", RUBRIC, ids=lambda t: t.id)
def test_rubric_tasks_return_none(task, tmp_path):
    ws, data = _seeded(task, tmp_path)
    assert check(task, ws, data, "anything")[0] is None
    assert len(task.rubric) >= 3


def test_fixtures_hold_no_private_text():
    banned = ("kevin", "gaasch", "@gmail")
    key = re.compile(r"sk-(smart|or|ant|proj)-[a-z0-9]")
    repo = TASKS_DIR.parents[2]
    published = [
        *TASKS_DIR.rglob("*"),
        repo / "scripts" / "bench_hermes.py",
        repo / "scripts" / "bench_hermes_tasks.py",
        *(repo / "docs" / "investigations" / "hermes-cost-2026-12").rglob("*"),
        repo / "docs/superpowers/specs/2026-12-16-hermes-cost-comparison-design.md",
        repo / "docs/superpowers/plans/2026-12-16-hermes-cost-comparison.md",
    ]
    texts = [p.read_text(errors="ignore").lower() for p in published if p.is_file()]
    texts += [t.prompt.lower() for t in TASKS]
    for text in texts:
        assert not any(b in text for b in banned)
        assert not key.search(text)
