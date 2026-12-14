#!/usr/bin/env bash
# Run every minute by launchd on the serving machine. It notes the newest version GitHub has built an image of,
# and when the app has left a request, installs it. A version that does not answer is taken back out.
set -uo pipefail
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
BASE="$HOME/Services/smart-ai-router"
U="$BASE/data/update"
CONTAINER=smart-ai-router-router-1
REAL="$(cd -P "$BASE" 2>/dev/null && pwd)" || exit 0

# The app can write data/, so nothing there is trusted to be what it looks like. Enter the update folder and
# check where that landed: a link leads elsewhere, and swapping one in afterwards no longer matters.
inbox() { cd -P "$U" 2>/dev/null && [ "$PWD" = "$REAL/data/update" ]; }
(inbox) || exit 0

# Written aside and renamed, which replaces a link instead of following it (mv would go into a linked folder).
put() {
  printf '%s\n' "$2" >"$BASE/$1.tmp" &&
    (inbox && perl -e 'rename $ARGV[0], $ARGV[1] or exit 1' "$BASE/$1.tmp" "./$1")
}
remove() { (inbox && rm -f "./$1"); }
# Stops a command, and whatever it started, after $1 seconds. macOS has no timeout(1).
limit() {
  perl -e '$s = shift; $p = fork; if (!$p) { setpgrp(0, 0); exec @ARGV; exit 127 }
    $SIG{ALRM} = sub { kill "KILL", -$p }; alarm $s; waitpid $p, 0; exit($? ? 1 : 0)' "$@"
}
say() { put status "$1"; }
fail() { say "failed: $1"; exit 1; }

# The image is public. A config of its own, with an entry that matches nothing, keeps docker from using a
# credential helper; it has no Docker context, so the daemon is named here.
mkdir -p "$BASE/docker"
[ -f "$BASE/docker/config.json" ] || echo '{"auths":{"none.invalid":{}}}' >"$BASE/docker/config.json"
registry() {
  DOCKER_HOST="${DOCKER_HOST:-$(docker context inspect -f '{{.Endpoints.docker.Host}}')}" \
    limit "${LIMIT:-60}" docker --config "$BASE/docker" "$@"
}
image() { echo "ghcr.io/gaaschk/smart-ai-router:$1"; }

# The newest of main's last commits that has an image. Remembered, so a quiet minute asks GitHub only for git.
newest() {
  local head commit found=
  limit "${FETCH_LIMIT:-120}" git -C "$BASE/repo" fetch -q origin main 2>"$BASE/fetch.log" || return 1
  # CI tags images with exactly seven characters; git's own abbreviations grow with the repository.
  head="$(git -C "$BASE/repo" rev-parse origin/main | cut -c1-7)"
  [ "$(cat "$BASE/built" 2>/dev/null)" = "$head" ] && { echo "$head"; return; }
  for commit in $(git -C "$BASE/repo" log -10 --format=%H origin/main | cut -c1-7); do
    if registry manifest inspect "$(image "$commit")" >/dev/null 2>>"$BASE/fetch.log"; then
      found="$commit"
      break
    fi
  done
  [ -n "$found" ] || return 1
  echo "$found" > "$BASE/built"
  echo "$found"
}

start() { ROUTER_IMAGE="$1" bash "$BASE/app/deploy/apply.sh" >>"$BASE/update.log" 2>&1; }

healthy() {
  local i
  for ((i = 0; i < ${HEALTH_TRIES:-60}; i++)); do
    curl -sf -m 3 -o /dev/null http://127.0.0.1:8001/ && return
    sleep 1
  done
  return 1
}

# Taken inside the container, the only place the database can be read safely while it is in use.
backup() {
  docker exec "$CONTAINER" python -c '
import os, sqlite3, time
home = os.environ["HOME"]
folder = os.path.join(home, "backups")
os.makedirs(folder, exist_ok=True)
src = sqlite3.connect(os.path.join(home, ".smart_ai_router.db"))
dst = sqlite3.connect(os.path.join(folder, time.strftime("%Y%m%d-%H%M%S.db")))
src.backup(dst)
dst.close()
for old in sorted(os.listdir(folder))[:-3]:
    os.remove(os.path.join(folder, old))
'
}

running="$(docker inspect -f '{{.Config.Image}}' "$CONTAINER" 2>/dev/null)"
current="${running##*:}"
older=
if version="$(newest)"; then
  # A newer build can be missing for a moment. Never offer what is behind the one running.
  if [ -n "$current" ] && [ "$version" != "$current" ] &&
    git -C "$BASE/repo" merge-base --is-ancestor "$version^{commit}" "$current^{commit}" 2>/dev/null; then
    older="$version" version="$current"
  fi
  put latest "$version"
else
  version=
  remove latest # better unknown than out of date
fi
[ -e "$U/request" ] || exit 0

say updating
remove request
: > "$BASE/update.log"

[ -n "$version" ] || fail "no image found on GitHub, see fetch.log"
[ -z "$older" ] || fail "GitHub only offered $older, older than the running $current"
LIMIT="${PULL_LIMIT:-900}" registry pull -q "$(image "$version")" >>"$BASE/update.log" 2>&1 || fail "could not download the image, see update.log"
backup >>"$BASE/update.log" 2>&1 || fail "could not back up the database, see update.log"
rsync -a --delete "$BASE/app/" "$BASE/app.prev/" || fail "could not keep the current version"
git -C "$BASE/repo" reset -q --hard "$version^{commit}" 2>>"$BASE/update.log" || fail "could not check out $version"
rsync -a --delete --exclude .git "$BASE/repo/" "$BASE/app/" || fail "could not copy the code"

# A rollback removes this folder: the container must then stay down.
[ -d "$U" ] || exit 0
if start "$(image "$version")" && healthy; then
  say ok
  exit 0
fi
rsync -a --delete "$BASE/app.prev/" "$BASE/app/"
[ -n "$running" ] && start "$running"
fail "$version did not start; still on the previous version"
