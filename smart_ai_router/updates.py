"""
The app's side of updating. It installs nothing itself.

`deploy/update.sh`, run every minute on the host, writes the newest version
GitHub has built into `latest`, and installs it when the app leaves a `request`
file, reporting in `status`. A source install (no SMART_ROUTER_UPDATE_DIR) has
no updater, and says so.
"""

from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

# Identity of this process, minted once at import and reported in every status
# response. The UI remembers it before applying an update, so that it can tell a
# replacement from the process it asked.
INSTANCE = uuid4().hex[:12]

_UNMANAGED = "Updates are not managed here"


def _dir() -> Path | None:
    raw = os.environ.get("SMART_ROUTER_UPDATE_DIR", "").strip()
    return Path(raw) if raw else None


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def source_update_status(fetch: bool = True) -> dict:
    """Compare the running version with the newest one built. `fetch` is unused:
    the updater does the asking."""
    folder = _dir()
    if folder is None:
        return {"ok": False, "detail": _UNMANAGED, "instance": INSTANCE}
    local = os.environ.get("SMART_ROUTER_VERSION", "").strip()
    latest = _read(folder / "latest")
    out = {
        "local": local,
        "remote": latest,
        "state": _read(folder / "status"),
        "instance": INSTANCE,
    }
    if not latest:
        return out | {
            "ok": False,
            "update_available": False,
            "detail": "The updater has not found a built version",
        }
    newer = latest != local
    return out | {
        "ok": True,
        "behind": int(newer),
        "update_available": newer,
        "detail": f"Version {latest} available" if newer else "up to date",
    }


def apply_source_update() -> dict:
    """Ask the updater to install the newest version."""
    folder = _dir()
    if folder is None:
        return {"ok": False, "detail": _UNMANAGED, "instance": INSTANCE}
    try:
        # Status first, so an old "ok" is never read as the answer to this request.
        (folder / "status").write_text("updating\n")
        (folder / "request").touch()
    except OSError as exc:
        return {
            "ok": False,
            "detail": f"Could not ask for an update: {exc}",
            "instance": INSTANCE,
        }
    return {"ok": True, "detail": "Update requested", "instance": INSTANCE}
