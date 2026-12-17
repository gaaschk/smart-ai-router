import io
import sys

from smart_ai_router.log_file import RotatingLogFile, Tee, install_from_env


def test_tee_writes_console_and_file(tmp_path):
    console = io.StringIO()
    sink = RotatingLogFile(tmp_path / "logs" / "router.log")
    tee = Tee(console, sink)
    print('[request_trace] {"event":"bump_cap_shadow"}', file=tee)
    assert console.getvalue() == '[request_trace] {"event":"bump_cap_shadow"}\n'
    assert (tmp_path / "logs" / "router.log").read_text() == console.getvalue()


def test_rotates_past_max_bytes_and_keeps_backups(tmp_path):
    path = tmp_path / "router.log"
    sink = RotatingLogFile(path, max_bytes=10, backups=2)
    for n in range(4):
        sink.write(f"line {n} xxxx\n")
    assert path.read_text() == ""
    assert (tmp_path / "router.log.1").read_text() == "line 3 xxxx\n"
    assert (tmp_path / "router.log.2").read_text() == "line 2 xxxx\n"
    assert not (tmp_path / "router.log.3").exists()


def test_appends_across_restarts(tmp_path):
    path = tmp_path / "router.log"
    RotatingLogFile(path).write("before\n")
    RotatingLogFile(path).write("after\n")
    assert path.read_text() == "before\nafter\n"


def test_broken_sink_never_breaks_console(tmp_path):
    class Broken:
        def write(self, text):
            raise OSError("disk full")

    console = io.StringIO()
    Tee(console, Broken()).write("still here\n")
    assert console.getvalue() == "still here\n"


def test_install_from_env_off_by_default(monkeypatch):
    before = sys.stderr
    assert install_from_env({}) is None
    assert sys.stderr is before


def test_install_from_env_tees_stderr(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    path = tmp_path / "router.log"
    assert install_from_env({"SMART_ROUTER_LOG_FILE": str(path)}) is not None
    print("to stderr", file=sys.stderr)
    print("to stdout")
    assert path.read_text() == "to stderr\nto stdout\n"


def test_install_from_env_bad_path_keeps_console(tmp_path, monkeypatch):
    err = io.StringIO()
    monkeypatch.setattr(sys, "stderr", err)
    blocker = tmp_path / "file"
    blocker.write_text("")
    assert (
        install_from_env({"SMART_ROUTER_LOG_FILE": str(blocker / "router.log")}) is None
    )
    assert sys.stderr is err
    assert "Not writing a log file" in err.getvalue()
