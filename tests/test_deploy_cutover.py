"""deploy/cutover.sh and rollback.sh on a pretend mini: no data may be lost."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

DOCKER = r"""#!/usr/bin/env bash
[ "$1" = --config ] && shift 2
[ "$1" = context ] && echo unix:///fake
[ "$1" = compose ] && [ -e "$HOME/compose-fails" ] && exit 1
echo "$*" >> "$HOME/docker.log"
"""
# Port 8001 answers only while the old router is "running".
CURL = r"""#!/usr/bin/env bash
[ -e "$HOME/old-answers" ] && exit 0
exit 7
"""
PGREP = r"""#!/usr/bin/env bash
[ -e "$HOME/updater-running" ]
"""


class Home:
    def __init__(self, home: Path):
        self.home = home
        self.base = home / "Services" / "smart-ai-router"
        (self.base / "bin").mkdir(parents=True)
        shutil.copytree(ROOT / "deploy", self.base / "app" / "deploy")
        shutil.copy(ROOT / "compose.yaml", self.base / "app")
        for name, body in (("docker", DOCKER), ("curl", CURL), ("pgrep", PGREP)):
            exe = self.base / "bin" / name
            exe.write_text(body)
            exe.chmod(0o755)
        old = home / "ProjectHome" / "smart-ai-router"
        old.mkdir(parents=True)
        (old / ".env").write_text("SMART_ROUTER_API_KEYS=k1\n")
        (home / ".smart_ai_router_files").mkdir()
        (home / ".smart_ai_router_files" / "file-1").write_text("upload")
        (home / ".gbrain").mkdir()
        db = sqlite3.connect(self.db("home"))
        db.execute("create table providers (kind text, base_url text)")
        db.execute("insert into providers values ('ollama','http://localhost:11434')")
        db.execute("create table rows (v text)")
        db.commit()
        db.close()

    def db(self, where: str) -> Path:
        root = {"home": self.home, "data": self.base / "data"}[where]
        return root / ".smart_ai_router.db"

    def _sql(self, where: str, query: str, *args):
        db = sqlite3.connect(self.db(where))
        try:
            with db:
                return db.execute(query, args).fetchall()
        finally:
            db.close()

    def write_row(self, where: str, value: str):
        self._sql(where, "insert into rows values (?)", value)

    def has_row(self, where: str, value: str) -> bool:
        return bool(self._sql(where, "select 1 from rows where v = ?", value))

    def ollama_url(self, where: str) -> str:
        return self._sql(where, "select base_url from providers")[0][0]

    def _run(self, script: str, *args) -> int:
        return subprocess.run(
            ["bash", str(self.base / "app" / "deploy" / script), *args],
            env={
                "HOME": str(self.home),
                "PATH": f"{self.base / 'bin'}:/usr/bin:/bin",
            },
            capture_output=True,
        ).returncode

    def cutover(self, mode: str) -> int:
        return self._run("cutover.sh", mode, "bbbbbbb")

    def rollback(self) -> int:
        return self._run("rollback.sh")


@pytest.fixture
def home(tmp_path):
    if os.name != "posix":
        pytest.skip("shell scripts")
    return Home(tmp_path)


def test_cutover_then_rollback_keeps_data_written_in_between(home):
    assert home.cutover("live") == 0
    assert home.ollama_url("data") == "http://host.docker.internal:11434"
    assert (home.base / "data" / ".smart_ai_router_files" / "file-1").exists()
    assert (home.base / "data" / ".gbrain").is_dir()
    assert (home.base / "data" / "update").is_dir()
    assert (home.base / "data" / "router.env").stat().st_mode & 0o777 == 0o600
    (backup,) = home.base.glob("pre-cutover-*.tar.gz")
    assert backup.stat().st_mode & 0o777 == 0o600

    home.write_row("data", "after-cutover")
    (home.base / "data" / ".smart_ai_router_files" / "file-2").write_text("new")
    assert home.rollback() == 0
    assert home.has_row("home", "after-cutover")
    assert (home.home / ".smart_ai_router_files" / "file-2").read_text() == "new"
    assert home.ollama_url("home") == "http://localhost:11434"
    assert not (home.base / "data" / "update").exists()
    (aside,) = home.home.glob("router-before-rollback-*")
    assert (aside / ".smart_ai_router.db").exists()


def test_cutover_works_again_after_a_rollback(home):
    home.cutover("live")
    home.rollback()
    home.write_row("home", "on-the-old-router")
    assert home.cutover("live") == 0
    assert home.has_row("data", "on-the-old-router")


def test_second_cutover_is_refused(home):
    assert home.cutover("live") == 0
    home.write_row("data", "newer")
    assert home.cutover("live") != 0
    assert home.has_row("data", "newer")


def test_cutover_that_did_not_start_can_be_run_again(home):
    (home.home / "compose-fails").touch()
    assert home.cutover("live") != 0
    assert home.rollback() != 0
    (home.home / "compose-fails").unlink()
    assert home.cutover("live") == 0


def test_cutover_is_refused_while_the_old_router_answers(home):
    (home.home / "old-answers").touch()
    assert home.cutover("live") != 0
    assert not home.db("data").exists()


def test_rollback_without_a_cutover_moves_nothing(home):
    assert home.rollback() != 0
    assert home.db("home").exists()
    assert not list(home.home.glob("router-before-rollback-*"))


def test_trial_leaves_the_live_state_alone(home):
    (home.home / "old-answers").touch()
    before = home.db("home").read_bytes()
    assert home.cutover("trial") == 0
    assert home.db("home").read_bytes() == before
    assert (home.base / "trial" / ".smart_ai_router.db").exists()
    assert not home.db("data").exists()
    assert "-p smart-ai-router-trial" in (home.home / "docker.log").read_text()


def test_cutover_leaves_a_registry_config_without_credential_helpers(home):
    assert home.cutover("live") == 0
    config = json.loads((home.base / "docker" / "config.json").read_text())
    assert config["auths"]


def test_rollback_works_when_the_old_home_copies_are_gone(home):
    home.cutover("live")
    home.write_row("data", "after-cutover")
    shutil.rmtree(home.home / ".smart_ai_router_files")
    home.db("home").unlink()
    assert home.rollback() == 0
    assert home.has_row("home", "after-cutover")


def test_rollback_waits_for_a_running_update(home):
    home.cutover("live")
    (home.home / "updater-running").touch()
    assert home.rollback() != 0
    assert "down" not in (home.home / "docker.log").read_text()
    assert (home.base / "data" / "update").is_dir()


def test_trial_rerun_stops_the_old_trial_before_replacing_its_data(home):
    (home.home / "old-answers").touch()
    assert home.cutover("trial") == 0
    (home.home / "docker.log").unlink()
    assert home.cutover("trial") == 0
    calls = (home.home / "docker.log").read_text().splitlines()
    down = calls.index("compose -p smart-ai-router-trial down")
    assert down < next(i for i, c in enumerate(calls) if c.endswith("--no-build"))
