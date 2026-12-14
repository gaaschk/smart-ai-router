#!/usr/bin/env bash
# Run on the serving machine: moves the router's data from the launchd install into the container.
#   cutover.sh trial <version>   a copy of the data on port 8002; the old router keeps running
#   cutover.sh live  <version>   the real move; stop the old router first
set -euo pipefail
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
BASE="$HOME/Services/smart-ai-router"
OLD="$HOME/ProjectHome/smart-ai-router"
mode="${1:-}" version="${2:-}"
die() { echo "$1" >&2; exit 1; }
[ -n "$version" ] && { [ "$mode" = trial ] || [ "$mode" = live ]; } || die "usage: cutover.sh trial|live <version>"
image="ghcr.io/gaaschk/smart-ai-router:$version"
[ -f "$HOME/.smart_ai_router.db" ] || die "No database at $HOME/.smart_ai_router.db"

if [ "$mode" = live ]; then
  data="$BASE/data" port=8001 project=smart-ai-router
  ! curl -s -m 3 -o /dev/null http://127.0.0.1:8001/ || die "The old router still answers on 8001. Stop it first."
  [ ! -e "$data/.cut-over" ] || die "Already cut over. Running this again would lose what was written since."
else
  data="$BASE/trial" port=8002 project=smart-ai-router-trial
  (cd "$HOME" && docker compose -p "$project" down) # a running trial would keep the deleted folder
  rm -rf "$data"
fi

# Downloaded first, so a failure here costs nothing. The image is public; see update.sh for the config.
mkdir -p "$BASE/docker"
[ -f "$BASE/docker/config.json" ] || echo '{"auths":{"none.invalid":{}}}' >"$BASE/docker/config.json"
DOCKER_HOST="${DOCKER_HOST:-$(docker context inspect -f '{{.Endpoints.docker.Host}}')}" \
  docker --config "$BASE/docker" pull -q "$image"

umask 077
if [ "$mode" = live ]; then
  cd "$HOME"
  tar -czf "$BASE/pre-cutover-$(date +%Y%m%d-%H%M%S).tar.gz" \
    $(ls -d .smart_ai_router* .gbrain ProjectHome/smart-ai-router/.env 2>/dev/null)
fi

mkdir -p "$data/update"
cp -pR "$HOME"/.smart_ai_router* "$data/"
if [ -d "$HOME/.gbrain" ]; then cp -pR "$HOME/.gbrain" "$data/"; fi
[ -f "$data/router.env" ] || cp "$OLD/.env" "$data/router.env"
chmod 600 "$data/router.env"

# The old router is still writing during a trial, so take a consistent copy. Ollama stays on the host.
python3 - "$HOME/.smart_ai_router.db" "$data/.smart_ai_router.db" <<'PY'
import os, sqlite3, sys
source, target = sys.argv[1:]
for path in (target, target + "-journal"):
    if os.path.exists(path):
        os.remove(path)
src, dst = sqlite3.connect(source), sqlite3.connect(target)
src.backup(dst)
with dst:
    dst.execute("update providers set base_url = 'http://host.docker.internal:11434' where kind = 'ollama'")
dst.close()
PY

if [ "$mode" = live ]; then touch "$data/.cut-over"; fi
ROUTER_IMAGE="$image" ROUTER_DATA="$data" ROUTER_PORT="$port" ROUTER_PROJECT="$project" \
  bash "$BASE/app/deploy/apply.sh" || { rm -f "$data/.cut-over"; die "The container did not start."; }
echo "Started $version on port $port."
if [ "$mode" = trial ]; then echo "When done: docker compose -p $project down"; fi
