#!/usr/bin/env bash
# Run every minute by launchd on the serving machine. It notes the newest version GitHub has built an image of,
# and when the app has left a request, installs it. A version that does not answer is taken back out.
set -uo pipefail
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
BASE="$HOME/Services/smart-ai-router"
U="$BASE/data/update"
CONTAINER=smart-ai-router-router-1
[ -d "$U" ] || exit 0

# Written aside and moved, so a link planted in the app's folder is replaced, not followed.
put() { printf '%s\n' "$2" > "$BASE/$1.tmp" && mv -f "$BASE/$1.tmp" "$U/$1"; }
say() { put status "$1"; }
fail() { say "failed: $1"; exit 1; }

# The image is public. An empty config of its own avoids any credential helper; it has no Docker context,
# so the daemon is named here.
registry() {
  DOCKER_HOST="${DOCKER_HOST:-$(docker context inspect -f '{{.Endpoints.docker.Host}}')}" \
    docker --config "$BASE/docker" "$@"
}
image() { echo "ghcr.io/gaaschk/smart-ai-router:$1"; }

# The newest of main's last commits that has an image. Remembered, so a quiet minute asks GitHub only for git.
newest() {
  local head commit found=
  git -C "$BASE/repo" fetch -q origin main 2>"$BASE/fetch.log" || return 1
  head="$(git -C "$BASE/repo" rev-parse --short=7 origin/main)"
  [ "$(cat "$BASE/built" 2>/dev/null)" = "$head" ] && { echo "$head"; return; }
  for commit in $(git -C "$BASE/repo" log -10 --abbrev=7 --format=%h origin/main); do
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

if version="$(newest)"; then
  put latest "$version"
else
  version=
  rm -f "$U/latest" # better unknown than out of date
fi
[ -e "$U/request" ] || exit 0

say updating
rm -f "$U/request"
: > "$BASE/update.log"

[ -n "$version" ] || fail "no image found on GitHub, see fetch.log"
previous="$(docker inspect -f '{{.Config.Image}}' "$CONTAINER" 2>>"$BASE/update.log")"
registry pull -q "$(image "$version")" >>"$BASE/update.log" 2>&1 || fail "could not download the image, see update.log"
backup >>"$BASE/update.log" 2>&1 || fail "could not back up the database, see update.log"
rsync -a --delete "$BASE/app/" "$BASE/app.prev/" || fail "could not keep the current version"
git -C "$BASE/repo" reset -q --hard "$version" 2>>"$BASE/update.log" || fail "could not check out $version"
rsync -a --delete --exclude .git "$BASE/repo/" "$BASE/app/" || fail "could not copy the code"

if start "$(image "$version")" && healthy; then
  say ok
  exit 0
fi
rsync -a --delete "$BASE/app.prev/" "$BASE/app/"
[ -n "$previous" ] && start "$previous"
fail "$version did not start; still on the previous version"
