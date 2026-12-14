# Run the router on the mini in Docker, from GitHub-built images

Status: approved 2026-12-14. Based on `origin/main` at `a9b874b`.

## Intent

Update the router on the mini by downloading a tested image, keep its data, and be able to
go back to the old launchd install. It deploys the way quantum-crews-embabel does.

Non-goals: changing routing behaviour, the tunnel, how clients connect, or the data format.
Not acceptable: losing data, or a rollback that drops what was written after the cutover.

Constraints: nothing changes on the mini, and nothing is merged or pushed, without the
owner's OK. The router is in live use (quantum-crews, and public through Cloudflare).

## The mini today (checked 2026-12-14)

- Live: system LaunchDaemon `com.kevingaasch.smart-ai-router` (KeepAlive, port 8001),
  checkout `~/ProjectHome/smart-ai-router` at `68f3ab4`.
- Tunnel: system LaunchDaemon `com.cloudflare.cloudflared`, `~/.cloudflared/config.yml`,
  `smart-router.kevingaasch.com` to `localhost:8001`.
- Not live: `com.smart-ai-router` agent (disabled); `com.cloudflare.smart-ai-router` agent
  (not loaded, but not disabled either). Both are left alone.
- State, all in `/Users/kevingaasch`: `.smart_ai_router.db` (12 MB; `files.path` holds
  absolute paths), `.smart_ai_router_files/`, `.smart_ai_router_workspaces/`,
  `.smart_ai_router_captures.jsonl*`, `.gbrain/`. The checkout holds `.env`
  (`SMART_ROUTER_API_KEYS` only), `logs/`, and a stale `router.db`.
- Ollama on the host, `127.0.0.1:11434`, reachable from Colima as `host.docker.internal`.
  The database stores the Ollama provider as `http://localhost:11434`.
- Docker is Colima, started by the `sh.brew.colima` user agent.
- Shell tool (`enable_bash=true`) uses macOS `sandbox-exec`.
- gbrain 0.50.5.0 (commit `668b9ba`), bun 1.4.2. Its database URL is
  `localhost:5432/gbrain`. Homebrew `postgresql@16` is not running and the
  `ownpilot-postgres` container holds 5432, so memory appears broken now.

## Approaches

1. **Everything in one container (chosen).** Same shape as quantum-crews. Loses the shell tool.
2. Container plus a helper on the host for the shell tool. Keeps it, at the cost of a second
   program that runs commands on the mini for a public service.
3. Download builds and run them natively under launchd. Keeps every host feature, but is not
   a move to Docker.

## Design

### Image

- `python:3.12-slim`, the package installed with pip, bun 1.4.2 and gbrain at `668b9ba`
  installed outside the home folder and on `PATH`.
- No secrets and no data in it. The version (short sha) is passed in as `SMART_ROUTER_VERSION`.
- Built for `linux/arm64` on an arm runner, by an `image` job in `.github/workflows/ci.yml`
  that needs `test` and `quality`, runs only on pushes to `main`, and alone has
  `packages: write`. Tag: `ghcr.io/gaaschk/smart-ai-router:<sha7>`.
- The package is made public (the repo is), once, after the first publish. So the mini needs
  no registry token and no deploy key.

### On the mini

```
~/Services/smart-ai-router/
  repo/        clone over https; the updater reads main from it
  app/         compose.yaml and deploy/ of the installed version
  data/        mounted in the container as /Users/kevingaasch, which is HOME there
    router.env   API keys, GBRAIN_DATABASE_URL (mode 600)
    .smart_ai_router.db  ..._files/  ..._workspaces/  ..._captures.jsonl*  .gbrain/
    update/      latest, request, status
```

- Mounting data at the old home path keeps the stored file paths valid, with no rewrite.
- `compose.yaml`: `restart: unless-stopped`, user 501:20, port `0.0.0.0:8001` as today,
  `stop_grace_period: 60s`, Docker logs capped in size. No Docker socket in the container.
- The one data change: the Ollama provider's address becomes
  `http://host.docker.internal:11434`.
- The classifier warm-up agent stays on the host.

### Features

- Shell tool: gone. No `sandbox-exec` means the router already stops offering it.
  `enable_bash` is left as it is, so a rollback brings it back.
- Memory: gbrain is in the image and reads `GBRAIN_DATABASE_URL`. Fixing its database is a
  separate step with its own OK, and does not block the move. Until then memory stays
  broken, as today.
- Commands such as `smart-ai-router keys` run with `docker compose exec`.

### Updating

Replaces git pull and restart. The `/updates` routes keep their response shape, so the
UI barely changes.

- A LaunchDaemon (`com.quantumhorizon.router-updater`, every 60 s, runs as the user) notes
  the newest commit on `main` that has an image in `data/update/latest`.
- The Update button writes `data/update/request`. The job then downloads the image, backs up
  the database (keeps 3), starts the new version, and waits up to 60 s for `GET /` to
  return 200. If it does not, it starts the previous image again and reports the failure.
- Without `SMART_ROUTER_UPDATE_DIR` (a source install) the routes report that updates are
  not managed here.
- Calls made during the few seconds of the restart fail. Calls in flight get 60 s to finish.

### First cutover

Each step on the mini needs the owner's OK.

1. Merge to `main`, let CI publish the image, make the package public.
2. Install `~/Services/smart-ai-router` and try the image on port 8002 against a copy of the
   data: pages and keys, an uploaded file, a chat through Ollama.
3. Check that Colima comes back after a reboot without someone logging in. If it does not,
   agree a fix before going on, because today's router does not depend on a login.
4. Owner runs, with their password: `bootout` and `disable` the old daemon.
5. Back up the home-folder state to a tarball, copy it into `data/`, write `router.env`,
   change the Ollama address, start on 8001. Expected downtime about a minute.
6. Check locally, through the public address, and from the quantum-crews container.
7. Owner installs the updater daemon (password).

Do not press the old Update button between steps 1 and 4: it would pull the new code into
the old checkout.

### Rollback

One script: stop the container; copy `data/`'s state back to the home folder (keeping the
previous copies aside); restore the Ollama address to `localhost`; then the owner
`enable`s and `bootstrap`s the old daemon. The old checkout, its `.venv` and `.env` are never
touched. After a rollback its Update button must not be used, since `main` no longer updates
a source install. Tried once during cutover, before the updater is installed.

## Testing

- Unit tests for the new update status and apply behaviour (replacing `tests/test_updates.py`).
- A shell check of the updater's failure path: a bad image leaves the old one running.
- CI builds the image and starts it: `GET /` returns 200 and `gbrain --version` works.

## Left to the builder

File layout under `deploy/`, script details, and wording in the UI.
