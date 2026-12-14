# Docker deploy Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Update the router on the mini by installing a tested GitHub-built image, keep its data, and be able to return to the launchd install.

**Architecture:** One container, its data folder mounted at the mini user's home path. The app's Update button leaves a request file; a host LaunchDaemon installs the newest built image and falls back to the previous one if it does not answer. Cutover and rollback are scripts.

**Tech Stack:** Python 3.12, FastAPI, Docker Compose (Colima), bash, launchd, GitHub Actions, GHCR.

**Spec:** `docs/superpowers/specs/2026-12-14-docker-deploy-design.md`

**Model:** `/Users/kevingaasch/ProjectHome/quantum-crews-embabel` (`Dockerfile`, `compose.yaml`, `deploy/`, `.github/workflows/build.yml`). Read only.

## Global Constraints

- Change nothing on the mini, and do not merge or push, without the owner's OK (Tasks 1–5 are laptop only).
- Image: `ghcr.io/gaaschk/smart-ai-router:<sha7>`, `linux/arm64`, base `python:3.12-slim`, bun `1.4.2`, gbrain `github:garrytan/gbrain#668b9ba` (reports `0.50.5.0`). No secrets or data in it.
- Mini base folder: `~/Services/smart-ai-router/` with `repo/`, `app/`, `data/`. No registry token, no deploy key, no Docker socket in the container.
- Compose project name is `smart-ai-router` (set in `compose.yaml`; a folder named `app` would otherwise collide with quantum-crews).
- Port `0.0.0.0:8001`; container user `501:20`; `restart: unless-stopped`; `stop_grace_period: 60s`; capped logs.
- Health check: `GET /` returns 200 within 60 s. (`/health` needs a key.)
- Updater: `com.quantumhorizon.router-updater`, every 60 s, runs as the user; keeps 3 database backups.
- The `/updates` routes keep their response shape; one field is added (`state`).
- Shell scripts put the Homebrew folders **after** `$PATH`, so tests can substitute `docker`, `curl` and `git`.
- Run `ruff format` before committing Python; CI fails on formatting, and coverage must stay ≥ 80%.

## Review Focus

1. `router.env` missing `SMART_ROUTER_API_KEYS`: the public router would run open. `apply.sh` refuses to start (Task 4).
2. Cutover run a second time: must refuse, not overwrite newer data with the old home copy (Task 5).
3. Rollback when `data/` has no database: refuses before moving anything (Task 5).
4. New image never answers: the previous image and its `app/` are back and the button reports the failure (Task 4).
5. GitHub unreachable: the button is off with a reason, and a request fails without touching the running app (Tasks 1, 4).

---

### Task 1: Update status and apply, without git

**Files:**
- Rewrite: `smart_ai_router/updates.py`
- Modify: `smart_ai_router/api/schemas.py` (`UpdateStatusResponse`, `ApplyUpdateResponse`), `smart_ai_router/api/routes.py:1000` (comment only)
- Rewrite: `tests/test_updates.py`

**Interfaces:**
- Produces: env `SMART_ROUTER_UPDATE_DIR` (folder holding `latest`, `request`, `status`), env `SMART_ROUTER_VERSION` (sha7).
- `updates.INSTANCE: str` (unchanged); `source_update_status(fetch: bool = True) -> dict` with `ok, local, remote, behind (0|1), ahead (0), update_available, detail, instance, state`; `apply_source_update() -> dict` with `ok, detail, instance`. Both read the env on each call. `local` is the running version, `remote` is `latest`, `state` is the text of `status`.
- `apply_source_update` writes `status` = `updating`, then creates `request`.
- `UpdateStatusResponse.state: str = ""`. `hint` and `pulled` stay in the schema, empty.

- [ ] **Step 1: Write the failing tests** (replace the file; fixture `updir` = `tmp_path`, sets both env vars with version `aaaaaaa`)

```python
def test_newer_image_is_offered(updir):
    (updir / "latest").write_text("bbbbbbb\n")
    s = updates.source_update_status()
    assert (s["ok"], s["update_available"], s["local"], s["remote"], s["behind"]) == (True, True, "aaaaaaa", "bbbbbbb", 1)

def test_same_version_is_up_to_date(updir):
    (updir / "latest").write_text("aaaaaaa\n")
    assert updates.source_update_status()["update_available"] is False

def test_unknown_latest_is_not_ok(updir):
    s = updates.source_update_status()
    assert s["ok"] is False and s["update_available"] is False

def test_source_install_says_updates_are_not_managed(monkeypatch):
    monkeypatch.delenv("SMART_ROUTER_UPDATE_DIR", raising=False)
    for out in (updates.source_update_status(), updates.apply_source_update()):
        assert out["ok"] is False and "not managed" in out["detail"]

def test_apply_leaves_a_request_and_marks_updating(updir):
    (updir / "latest").write_text("bbbbbbb\n")
    out = updates.apply_source_update()
    assert out["ok"] is True and out["instance"] == updates.INSTANCE
    assert (updir / "request").exists()
    assert updates.source_update_status()["state"] == "updating"

def test_status_endpoint_carries_state_and_instance(updir): ...
    # GET /api/updates?fetch=false, app built as tests/test_updates.py does today;
    # (updir/"status") = "failed: x" -> body["state"] == "failed: x", body["instance"] == updates.INSTANCE
```

- [ ] **Step 2:** `.venv/bin/python -m pytest tests/test_updates.py -q` → FAIL.
- [ ] **Step 3: Implement.** Delete all git and launchd code.
- [ ] **Step 4:** `.venv/bin/python -m pytest -q` → PASS (includes `test_rbac_roles.py`).
- [ ] **Step 5:** Commit: `Update status from the image updater instead of git`.

### Task 2: Update button in the UI

**Files:** Modify `smart_ai_router/api/ui/index.html` (`doCheckUpdates`, `doApplyUpdate`, `pollUntilBack`, lines ~4885–5010, and the banner text at ~1608).

**Interfaces:** Consumes Task 1's fields.

- [ ] **Step 1: Change the wording.** Available: `Version <remote> available` (banner code element shows `<remote>`). Confirm: `Install the new version and restart?`. Not ok: show `detail` as the status.
- [ ] **Step 2: Change the wait.** Poll `?fetch=false` every 2 s for up to 10 minutes. Reload when a different `instance` answers **and** `state == "ok"`. When `state` starts with `failed`, stop, show it, re-enable the buttons. No answer means keep waiting. On timeout: `No result yet — see update.log on the server`. `doCheckUpdates` also shows a `failed…` state.
- [ ] **Step 3: Check by hand.** Start the app with `SMART_ROUTER_UPDATE_DIR` set to a scratch folder, `latest` = `bbbbbbb`, and a scratch `HOME`, on port 8765. In the browser pane: banner shows `bbbbbbb`; press Update; write `failed: test` to `status`; the message appears and the button is usable again.
- [ ] **Step 4:** Commit: `UI: install a built version and report how it went`.

### Task 3: Image and CI

**Files:** Create `Dockerfile`, `.dockerignore`. Modify `.github/workflows/ci.yml`.

**Interfaces:** Produces image that runs `python -m smart_ai_router` on 8001 as any uid, with `gbrain` on `PATH`, build arg `VERSION` → env `SMART_ROUTER_VERSION`.

- [ ] **Step 1: Dockerfile.** bun copied from `oven/bun:1.4.2`; `BUN_INSTALL=/opt/bun`, `bun install -g github:garrytan/gbrain#668b9ba`, `/opt/bun/bin` on `PATH`; `pip install .`; `WORKDIR /app`; no `HOME` baked in. `.dockerignore` excludes `.git .worktrees .venv *.db .env logs`.
- [ ] **Step 2: CI `image` job.** `needs: [test, quality]`, `if: github.event_name == 'push'` on `main`, `runs-on: ubuntu-24.04-arm`, its own `permissions: {contents: read, packages: write}`. Steps: build with `--build-arg VERSION=<sha7>`; run it, wait for `curl -sf http://127.0.0.1:8001/`, check `docker exec <c> gbrain --version` contains `0.50.5.0`; only then log in and push `ghcr.io/gaaschk/smart-ai-router:<sha7>`.
- [ ] **Step 3: Verify locally** (skip with a note if the laptop has no running Docker): `docker build --build-arg VERSION=local -t router-test .`, then `docker run --rm -u 501:20 -e HOME=/tmp router-test gbrain --version` → `0.50.5.0`; run the server the same way and `GET /` → 200.
- [ ] **Step 4:** Commit: `Docker image, built and smoke-tested in CI`.

### Task 4: Compose, apply and the updater

**Files:** Create `compose.yaml`, `deploy/apply.sh`, `deploy/update.sh`, `tests/test_deploy_update.py`.

**Interfaces:**
- `apply.sh`: env `ROUTER_IMAGE` (required), `ROUTER_DATA` (default `$BASE/data`), `ROUTER_PORT` (default 8001), `ROUTER_PROJECT` (default `smart-ai-router`), where `BASE=$HOME/Services/smart-ai-router`. Exits non-zero if `$ROUTER_DATA/router.env` has no non-empty `SMART_ROUTER_API_KEYS`. Runs `docker compose -p "$ROUTER_PROJECT" -f "$BASE/app/compose.yaml" up -d --no-build`.
- `compose.yaml`: `name: smart-ai-router`; service `router`; mounts `${ROUTER_DATA}:${ROUTER_HOME}` with `HOME=${ROUTER_HOME}` and `SMART_ROUTER_UPDATE_DIR=${ROUTER_HOME}/update` (`apply.sh` exports `ROUTER_HOME=$HOME`); `env_file: ${ROUTER_DATA}/router.env`; logs `max-size: 20m`, `max-file: 5`.
- `update.sh`: follows the model's `update.sh` (`put`/`say`/`fail`, `latest`, `built`). Differences: clone is public https; image `ghcr.io/gaaschk/smart-ai-router`; no crews run check. On request: note the running image (`docker inspect -f '{{.Config.Image}}' smart-ai-router-router-1`); back up the database from inside the container with `sqlite3.Connection.backup` into `$HOME/backups/`, keep 3; copy `app/` to `app.prev/`; pull; reset `repo`; rsync to `app/`; `apply.sh`; poll health `${HEALTH_TRIES:-60}` times at 1 s. On failure restore `app.prev/`, apply the noted image, and `fail "<version> did not start; still on the previous version"`.

- [ ] **Step 1: Write the failing tests.** Fixture: temp `HOME` with `Services/smart-ai-router/{data/update,app,repo}`, a `bin/` of fake `docker`, `curl`, `git`, `rsync`-free (real rsync) first on `PATH`; the fake docker logs its arguments and `ROUTER_IMAGE`; the fake curl succeeds unless the last applied image ends in a tag listed in `$BROKEN`.

```python
def test_healthy_new_version_is_installed(mini):
    mini.request(latest="bbbbbbb")
    assert mini.run_update() == 0
    assert mini.status() == "ok" and mini.applied()[-1].endswith(":bbbbbbb")

def test_version_that_does_not_answer_is_replaced_by_the_previous_one(mini):
    mini.request(latest="bbbbbbb", broken="bbbbbbb")
    assert mini.run_update() != 0
    assert mini.status().startswith("failed:")
    assert mini.applied()[-1].endswith(":aaaaaaa")

def test_github_unreachable_leaves_the_app_alone(mini):
    mini.request(latest="bbbbbbb", git_fails=True)
    assert mini.run_update() != 0
    assert mini.applied() == [] and not mini.file("data/update/latest").exists()

def test_apply_refuses_to_start_without_api_keys(mini):
    mini.file("data/router.env").write_text("SMART_ROUTER_API_KEYS=\n")
    assert mini.run_apply("ghcr.io/x:bbbbbbb") != 0 and mini.applied() == []
```

- [ ] **Step 2:** `.venv/bin/python -m pytest tests/test_deploy_update.py -q` → FAIL.
- [ ] **Step 3:** Write the three files.
- [ ] **Step 4:** Tests PASS; `ROUTER_DATA=/tmp/x ROUTER_HOME=/tmp/x ROUTER_IMAGE=x docker compose -f compose.yaml config` parses (skip with a note without Docker).
- [ ] **Step 5:** Commit: `Compose file and the updater, with fallback to the previous image`.

### Task 5: Install, cutover, rollback and docs

**Files:** Create `deploy/install.sh`, `deploy/cutover.sh`, `deploy/rollback.sh`, `tests/test_deploy_cutover.py`. Modify `README.md`, `docs/operations.md`.

**Interfaces:**
- `install.sh [host]` (laptop, default `mini`): creates the folders, clones `https://github.com/gaaschk/smart-ai-router.git` into `repo/`, copies `compose.yaml` and `deploy/` to `app/`, writes `updater.plist` (not installed) and prints the `sudo install … && sudo launchctl bootstrap system …` command.
- `cutover.sh trial|live <sha7>` (mini). State = `$HOME/.smart_ai_router*` and `$HOME/.gbrain`. `trial`: copy (database via `sqlite3` backup) into `$BASE/trial/`, start on 8002 as project `smart-ai-router-trial`. `live`: refuse if `127.0.0.1:8001` answers, or `data/.smart_ai_router.db` exists; write `$BASE/pre-cutover-<time>.tar.gz` (mode 600); copy into `data/`; write `router.env` from the checkout's `.env` (mode 600); set `providers.base_url` to `http://host.docker.internal:11434` where `kind='ollama'`; create `data/update`; `apply.sh`.
- `rollback.sh` (mini): refuse if `data/.smart_ai_router.db` is missing; `docker compose -p smart-ai-router down`; move home `.smart_ai_router*` to `$HOME/router-before-rollback-<time>/`; copy `data/.smart_ai_router*` home; set the Ollama address back to `http://localhost:11434`; rename the data database to `.rolled-back` so a later cutover is allowed; print the `sudo launchctl enable` and `bootstrap system /Library/LaunchDaemons/com.kevingaasch.smart-ai-router.plist` commands. `~/.gbrain` and the checkout are not touched.

- [ ] **Step 1: Write the failing tests** (temp `HOME` with a real small SQLite database, `.env`, one uploaded file; fake `docker` and `curl` as in Task 4)

```python
def test_cutover_then_rollback_keeps_data_written_in_between(home):
    assert home.cutover("live") == 0
    assert home.ollama_url("data") == "http://host.docker.internal:11434"
    home.write_row("data", "after-cutover")
    assert home.rollback() == 0
    assert home.has_row("home", "after-cutover")
    assert home.ollama_url("home") == "http://localhost:11434"

def test_second_cutover_is_refused(home):
    home.cutover("live"); home.write_row("data", "newer")
    assert home.cutover("live") != 0 and home.has_row("data", "newer")

def test_cutover_is_refused_while_the_old_router_answers(home): ...   # fake curl ok on 8001 -> non-zero, data/ has no database
def test_rollback_without_a_database_moves_nothing(home): ...         # non-zero; home files unchanged
def test_trial_leaves_the_live_state_alone(home): ...                 # home db bytes unchanged, data/ has no database
```

- [ ] **Step 2:** Run → FAIL. **Step 3:** Write the scripts. **Step 4:** `.venv/bin/python -m pytest -q` PASS; `bash -n deploy/*.sh`.
- [ ] **Step 5: Docs.** `docs/operations.md`: layout, update, `keys` via `docker compose -p smart-ai-router exec router smart-ai-router keys`, rollback. `README.md`: source installs update with `git pull`; remove any claim that the UI does it.
- [ ] **Step 6:** Commit: `Install, cutover and rollback scripts`.

### Task 6: Move the mini (with the owner, one OK per step)

No code. Each step: say what will change, wait for the OK.

- [ ] Show the diff; on OK push `docker-deploy`, open a PR, merge. CI green and the image published. Tell the owner not to press the current Update button from here on.
- [ ] Owner makes the package public. Check: `docker manifest inspect ghcr.io/gaaschk/smart-ai-router:<sha7>` works without a login.
- [ ] `deploy/install.sh mini`, then `cutover.sh trial <sha7>`. On 8002 check: pages load, API keys listed, an uploaded file downloads, a chat routed through Ollama replies. Then `docker compose -p smart-ai-router-trial down`.
- [ ] Reboot behaviour: find out whether Colima starts with nobody logged in (read the plists first; a real reboot needs its own OK and someone to unlock FileVault). If not, agree a fix before continuing.
- [ ] Owner: `sudo launchctl bootout system/com.kevingaasch.smart-ai-router && sudo launchctl disable system/com.kevingaasch.smart-ai-router`. Then `cutover.sh live <sha7>`.
- [ ] Verify: `GET /` on the mini and at `https://smart-router.kevingaasch.com`; one completion from inside the quantum-crews container via `host.docker.internal:8001`; row counts of `usage_log`, `conversations`, `files`, `api_keys` not lower than before.
- [ ] Try the rollback once, verify the old daemon serves, then cut over again (the data database was renamed, so `live` is allowed).
- [ ] Owner installs the updater daemon (printed command). Check `data/update/latest` appears.
- [ ] Separate, later, with its own OK: repair gbrain's Postgres and add `GBRAIN_DATABASE_URL` to `router.env`.
