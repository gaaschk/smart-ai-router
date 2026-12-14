#!/usr/bin/env bash
# Run on the serving machine: starts ROUTER_IMAGE with the data in ROUTER_DATA.
set -euo pipefail
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
BASE="$HOME/Services/smart-ai-router"
DATA="${ROUTER_DATA:-$BASE/data}"
: "${ROUTER_IMAGE:?set ROUTER_IMAGE}"
# Without keys the router accepts anyone, and it is public. Compose takes the last assignment in any spelling,
# and fills in $names, so that line must be a plain value.
keys="$(grep -E '^[[:space:]]*(export[[:space:]]+)?SMART_ROUTER_API_KEYS[[:space:]]*[=:]' "$DATA/router.env" 2>/dev/null | tail -1)"
[[ "$keys" =~ ^SMART_ROUTER_API_KEYS=[\"\']?[^\"\'[:space:],#] && "$keys" != *'$'* ]] || {
  echo "No plain SMART_ROUTER_API_KEYS=... (without \$) in $DATA/router.env, so not starting." >&2
  exit 1
}
ROUTER_IMAGE="$ROUTER_IMAGE" ROUTER_DATA="$DATA" ROUTER_HOME="$HOME" ROUTER_PORT="${ROUTER_PORT:-8001}" \
  ROUTER_UID="$(id -u)" ROUTER_GID="$(id -g)" \
  docker compose -p "${ROUTER_PROJECT:-smart-ai-router}" -f "$BASE/app/compose.yaml" up -d --no-build
