"""deploy/update.sh and apply.sh against a pretend mini: fake docker, git and curl."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

DOCKER = r"""#!/usr/bin/env bash
[ "$1" = --config ] && shift 2
case "$1" in
  context) echo unix:///fake ;;
  inspect) echo ghcr.io/gaaschk/smart-ai-router:aaaaaaa ;;
  pull) [ -e "$HOME/pull-hangs" ] && sleep 20; if [ -e "$HOME/rollback-during-pull" ]; then rm -rf "$HOME/Services/smart-ai-router/data/update"; fi ;;
  compose) echo "$ROUTER_IMAGE" >> "$HOME/applied" ;;
esac
"""
GIT = r"""#!/usr/bin/env bash
[ -e "$HOME/git-fails" ] && exit 1
echo "${@:3}" >> "$HOME/gitlog"
# A child, as git fetch has: stopping git alone would leave it holding the pipe.
[ "$3" = fetch ] && [ -e "$HOME/fetch-hangs" ] && sleep 20
case "$3" in
  rev-parse|log) cat "$HOME/head" ;;
  merge-base) [ -e "$HOME/head-is-older" ]; exit ;;
esac
"""
# Answers unless the image applied last is the broken one.
CURL = r"""#!/usr/bin/env bash
[ -e "$HOME/broken" ] && [[ "$(tail -1 "$HOME/applied")" == *:"$(cat "$HOME/broken")" ]] && exit 7
exit 0
"""


class Mini:
    def __init__(self, home: Path):
        self.home = home
        self.base = home / "Services" / "smart-ai-router"
        for d in ("data/update", "repo", "bin"):
            (self.base / d).mkdir(parents=True)
        for d in ("repo", "app"):
            shutil.copytree(ROOT / "deploy", self.base / d / "deploy")
            shutil.copy(ROOT / "compose.yaml", self.base / d)
        for name, body in (("docker", DOCKER), ("git", GIT), ("curl", CURL)):
            exe = self.base / "bin" / name
            exe.write_text(body)
            exe.chmod(0o755)
        self.file("data/router.env").write_text("SMART_ROUTER_API_KEYS=k1\n")

    def file(self, name: str) -> Path:
        return self.base / name

    def request(self, latest: str, broken: str = "", git_fails: bool = False):
        (self.home / "head").write_text(latest + "\n")
        if broken:
            (self.home / "broken").write_text(broken)
        if git_fails:
            (self.home / "git-fails").touch()
        self.file("data/update/request").touch()

    def _run(self, script: str, **env) -> int:
        path = f"{self.base / 'bin'}:/usr/bin:/bin"
        return subprocess.run(
            ["bash", str(self.base / "app" / "deploy" / script)],
            env={
                "HOME": str(self.home),
                "PATH": path,
                "HEALTH_TRIES": "1",
                "FETCH_LIMIT": "1",
                "PULL_LIMIT": "1",
            }
            | env,
            timeout=10,
            capture_output=True,
        ).returncode

    def run_update(self) -> int:
        return self._run("update.sh")

    def run_apply(self, image: str) -> int:
        return self._run("apply.sh", ROUTER_IMAGE=image)

    def status(self) -> str:
        return self.file("data/update/status").read_text().strip()

    def applied(self) -> list[str]:
        log = self.home / "applied"
        return log.read_text().split() if log.exists() else []


@pytest.fixture
def mini(tmp_path):
    if os.name != "posix":
        pytest.skip("shell scripts")
    return Mini(tmp_path)


def test_healthy_new_version_is_installed(mini):
    mini.request(latest="bbbbbbb")
    assert mini.run_update() == 0
    assert mini.status() == "ok"
    assert mini.applied()[-1].endswith(":bbbbbbb")
    assert not mini.file("data/update/request").exists()
    assert mini.file("data/update/latest").read_text().strip() == "bbbbbbb"


def test_version_that_does_not_answer_is_replaced_by_the_previous_one(mini):
    mini.request(latest="bbbbbbb", broken="bbbbbbb")
    mini.file("repo/new-file").write_text("new")
    assert mini.run_update() != 0
    assert mini.status().startswith("failed:")
    assert mini.applied()[-1].endswith(":aaaaaaa")
    assert not mini.file("app/new-file").exists()


def test_github_unreachable_leaves_the_app_alone(mini):
    mini.request(latest="bbbbbbb", git_fails=True)
    assert mini.run_update() != 0
    assert mini.applied() == []
    assert not mini.file("data/update/latest").exists()


@pytest.mark.parametrize(
    "line",
    [
        "SMART_ROUTER_API_KEYS=",
        'SMART_ROUTER_API_KEYS=""',
        "",
        # Compose takes the last one, and fills in $names, usually with nothing.
        "SMART_ROUTER_API_KEYS=k1\nSMART_ROUTER_API_KEYS=",
        "SMART_ROUTER_API_KEYS=k1\nexport SMART_ROUTER_API_KEYS=",
        "SMART_ROUTER_API_KEYS=$X",
        "SMART_ROUTER_API_KEYS=ab$cd",
    ],
)
def test_apply_refuses_to_start_without_api_keys(mini, line):
    mini.file("data/router.env").write_text(line + "\n")
    assert mini.run_apply("ghcr.io/x:bbbbbbb") != 0
    assert mini.applied() == []


def test_registry_config_stops_docker_looking_for_a_credential_helper(mini):
    mini.request(latest="bbbbbbb")
    assert mini.run_update() == 0
    assert json.loads(mini.file("docker/config.json").read_text())["auths"]


def test_an_older_image_is_never_installed(mini):
    mini.request(latest="9999999")
    (mini.home / "head-is-older").touch()
    assert mini.run_update() != 0
    assert mini.status().startswith("failed:")
    assert mini.applied() == []
    assert mini.file("data/update/latest").read_text().strip() == "aaaaaaa"


def test_rollback_during_an_update_is_not_undone(mini):
    mini.request(latest="bbbbbbb")
    (mini.home / "rollback-during-pull").touch()
    mini.run_update()
    assert mini.applied() == []


def test_a_stalled_fetch_is_given_up(mini):
    mini.request(latest="bbbbbbb")
    (mini.home / "fetch-hangs").touch()
    assert mini.run_update() != 0
    assert mini.status().startswith("failed:")
    assert mini.applied() == []


def test_a_stalled_download_is_given_up(mini):
    mini.request(latest="bbbbbbb")
    (mini.home / "pull-hangs").touch()
    assert mini.run_update() != 0
    assert mini.status().startswith("failed: could not download")
    assert mini.applied() == []


@pytest.mark.parametrize("name", ["latest", "status"])
def test_a_link_in_the_update_folder_is_replaced_not_followed(mini, name):
    outside = mini.home / "outside"
    outside.mkdir()
    mini.file(f"data/update/{name}").symlink_to(outside)
    mini.request(latest="bbbbbbb")
    assert mini.run_update() == 0
    assert list(outside.iterdir()) == []
    assert not mini.file(f"data/update/{name}").is_symlink()


def test_a_linked_update_folder_is_ignored(mini):
    outside = mini.home / "outside"
    outside.mkdir()
    (outside / "latest").write_text("mine")
    (outside / "request").touch()
    mini.file("data/update").rmdir()
    mini.file("data/update").symlink_to(outside)
    (mini.home / "head").write_text("bbbbbbb\n")
    assert mini.run_update() == 0
    assert mini.applied() == []
    assert sorted(p.name for p in outside.iterdir()) == ["latest", "request"]
    assert (outside / "latest").read_text() == "mine"


def test_image_tag_is_seven_characters_however_long_git_abbreviates(mini):
    mini.request(latest="b" * 40)
    assert mini.run_update() == 0
    assert mini.applied()[-1].endswith(":bbbbbbb")
    assert "reset -q --hard bbbbbbb^{commit}" in (mini.home / "gitlog").read_text()
