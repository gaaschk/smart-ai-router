#!/usr/bin/env bash
# Run on the serving machine: stops the container and puts its data back where the launchd install reads it.
set -euo pipefail
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
BASE="$HOME/Services/smart-ai-router"
data="$BASE/data"
die() { echo "$1" >&2; exit 1; }
[ -e "$data/.cut-over" ] && [ -f "$data/.smart_ai_router.db" ] ||
  die "No cut-over data in $data, so there is nothing to move back."

! pgrep -f app/deploy/update.sh >/dev/null || die "An update is running. Try again when it has finished."
rm -rf "$data/update" # without it the updater does nothing
cd "$HOME"            # away from any compose file: the project is found by its containers
docker compose -p smart-ai-router down

aside="$HOME/router-before-rollback-$(date +%Y%m%d-%H%M%S)"
mkdir "$aside"
for old in "$HOME"/.smart_ai_router*; do
  if [ -e "$old" ]; then mv "$old" "$aside/"; fi
done
cp -pR "$data"/.smart_ai_router* "$HOME/"
python3 - "$HOME/.smart_ai_router.db" <<'PY'
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
with db:
    db.execute("update providers set base_url = 'http://localhost:11434' where kind = 'ollama'")
PY
rm "$data/.cut-over"

plist=/Library/LaunchDaemons/com.kevingaasch.smart-ai-router.plist
echo "Data is back in $HOME (the previous copies are in $aside). Now start the old router:"
echo "sudo launchctl enable system/com.kevingaasch.smart-ai-router && sudo launchctl bootstrap system $plist"
echo "Do not use its Update button: main no longer updates a source install."
