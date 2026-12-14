# Service management (macOS)

The setup wizard installs a LaunchAgent in `~/Library/LaunchAgents/com.smart-ai-router.plist`. Manage it with:

```bash
# Restart
launchctl kickstart -k gui/$(id -u)/com.smart-ai-router

# Stop
launchctl kill SIGTERM gui/$(id -u)/com.smart-ai-router

# Unload (disable)
launchctl unload ~/Library/LaunchAgents/com.smart-ai-router.plist

# View logs
tail -f /path/to/smart-ai-router/logs/server.log
tail -f /path/to/smart-ai-router/logs/server.err
```

## Updating a source install

`git pull`, then restart the job as above. The dashboard's update button only works
for the Docker install below; elsewhere it says updates are not managed.

## Docker install (the mini)

```
~/Services/smart-ai-router/
  repo/   clone of this repository     app/   compose.yaml and deploy/ of the installed version
  data/   the database, files, router.env (API keys) and .gbrain
```

`data/` is mounted in the container at your home path, so stored file paths stay valid.

| Task | Command (on the mini) |
|------|------------------------|
| Set up, once | `deploy/install.sh mini`, run from your own machine |
| Try on port 8002 with a copy of the data | `bash ~/Services/smart-ai-router/app/deploy/cutover.sh trial <version>` |
| Move for real (old router stopped) | `bash ~/Services/smart-ai-router/app/deploy/cutover.sh live <version>` |
| Go back to the launchd install | `bash ~/Services/smart-ai-router/app/deploy/rollback.sh` |
| Manage keys | `docker compose -p smart-ai-router exec router smart-ai-router keys list` |
| Logs | `docker compose -p smart-ai-router logs -f` |

**Updating.** CI publishes an image for each commit to `main` that passes. Every minute
`deploy/update.sh` notes the newest one; the dashboard's **Update** button asks it to
install it. It backs up the database to `data/backups/` (last 3), starts the new
version, and puts the previous one back if `GET /` does not answer within 60 seconds.
`~/Services/smart-ai-router/update.log` says why.

Rollback needs a working Docker: it stops the container before moving anything.

The shell tool needs macOS `sandbox-exec`, so it is not offered in the container.
