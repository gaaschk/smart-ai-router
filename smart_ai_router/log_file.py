"""Copy the server's stdout and stderr into a size-rotated file.

In the container, stderr only reaches `docker logs`, which Docker deletes with
the container, so every update lost the request_trace lines (bump_cap_shadow,
routing_shadow, ...) that the summary scripts read. Set SMART_ROUTER_LOG_FILE
to a path on the mounted data folder and the same lines also land there; the
console output is unchanged.
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

DEFAULT_MAX_BYTES = 20 * 1024 * 1024
DEFAULT_BACKUPS = 5


class RotatingLogFile:
    """An append-only text file that rolls over to .1 ... .N past max_bytes."""

    def __init__(self, path, max_bytes=DEFAULT_MAX_BYTES, backups=DEFAULT_BACKUPS):
        self.path = Path(path)
        self.max_bytes = max(1, int(max_bytes))
        self.backups = max(0, int(backups))
        self.lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a", encoding="utf-8", errors="replace")

    def write(self, text: str) -> None:
        with self.lock:
            self._fh.write(text)
            self._fh.flush()
            if text.endswith("\n") and self._fh.tell() >= self.max_bytes:
                self._rotate()

    def _rotate(self) -> None:
        self._fh.close()
        if self.backups:
            for n in range(self.backups - 1, 0, -1):
                older = self.path.with_name(f"{self.path.name}.{n}")
                if older.exists():
                    os.replace(older, self.path.with_name(f"{self.path.name}.{n + 1}"))
            os.replace(self.path, self.path.with_name(f"{self.path.name}.1"))
        else:
            self.path.unlink(missing_ok=True)
        self._fh = open(self.path, "a", encoding="utf-8", errors="replace")


class Tee:
    """A text stream that writes to the original stream and to the log file.

    A failing log file never breaks the console stream or the request.
    """

    def __init__(self, stream, sink: RotatingLogFile):
        self._stream = stream
        self._sink = sink

    def write(self, text):
        n = self._stream.write(text)
        try:
            self._sink.write(text)
        except Exception:  # noqa: BLE001 - logging must never break the server
            pass
        return n

    def flush(self):
        self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def install_from_env(environ=os.environ) -> RotatingLogFile | None:
    """Tee sys.stdout and sys.stderr into SMART_ROUTER_LOG_FILE when it is set.

    Call before uvicorn configures logging, so its handlers bind to the tee.
    SMART_ROUTER_LOG_MAX_BYTES and SMART_ROUTER_LOG_BACKUPS size the rotation.
    """
    path = (environ.get("SMART_ROUTER_LOG_FILE") or "").strip()
    if not path:
        return None
    try:
        sink = RotatingLogFile(
            path,
            max_bytes=int(
                environ.get("SMART_ROUTER_LOG_MAX_BYTES") or DEFAULT_MAX_BYTES
            ),
            backups=int(environ.get("SMART_ROUTER_LOG_BACKUPS") or DEFAULT_BACKUPS),
        )
    except (OSError, ValueError) as exc:
        print(f"Not writing a log file at {path}: {exc}", file=sys.stderr, flush=True)
        return None
    sys.stdout = Tee(sys.stdout, sink)
    sys.stderr = Tee(sys.stderr, sink)
    return sink
