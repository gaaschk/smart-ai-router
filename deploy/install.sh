#!/usr/bin/env bash
# One-time set-up, from your own machine.   deploy/install.sh [host]   (default: mini)
# Creates ~/Services/smart-ai-router there. Starts nothing and installs nothing as root.
set -euo pipefail
TARGET="${1:-mini}"

ssh "$TARGET" bash -s <<'REMOTE'
set -euo pipefail
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
BASE="$HOME/Services/smart-ai-router"
mkdir -p "$BASE"
[ -d "$BASE/repo/.git" ] || git clone -q https://github.com/gaaschk/smart-ai-router.git "$BASE/repo"
git -C "$BASE/repo" fetch -q origin main
git -C "$BASE/repo" reset -q --hard origin/main
rsync -a --delete --exclude .git "$BASE/repo/" "$BASE/app/"
cat > "$BASE/updater.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.quantumhorizon.router-updater</string>
  <key>UserName</key><string>$(id -un)</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>$BASE/app/deploy/update.sh</string></array>
  <key>EnvironmentVariables</key><dict><key>HOME</key><string>$HOME</string></dict>
  <key>StartInterval</key><integer>60</integer>
</dict></plist>
PLIST
plutil -lint "$BASE/updater.plist"
REMOTE

plist=com.quantumhorizon.router-updater.plist
echo "After the cut-over, install the updater (asks for the password of $TARGET):"
echo "ssh -t $TARGET 'sudo install -m 644 -o root -g wheel Services/smart-ai-router/updater.plist /Library/LaunchDaemons/$plist && sudo launchctl bootstrap system /Library/LaunchDaemons/$plist'"
