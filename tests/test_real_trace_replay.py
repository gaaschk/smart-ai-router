"""Issue #152: replay of a real, structure-only OwnPilot loop. Offline only."""

import asyncio
import json
import re
import runpy
import socket
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.replay_real_trace import FIXTURE, main, replay

ROOT = Path(__file__).resolve().parents[1]
PLACEHOLDER = re.compile(
    r"^(\[[a-z ]+ redacted: \d+ chars\]|<str:\d+>|[A-Za-z0-9_.:/~\-]{1,80})$"
)


@pytest.fixture(scope="module")
def results():
    with patch.object(
        socket.socket, "connect", side_effect=AssertionError("Network forbidden")
    ):
        return asyncio.run(replay(json.loads(FIXTURE.read_text())))["results"]


def runs(results, scenario, path):
    rows = [r for r in results if r["scenario"] == scenario and r["path"] == path]
    assert len(rows) == 2  # streaming and not
    return rows


def strings(value, key=""):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from strings(v, k)
    elif isinstance(value, list):
        for v in value:
            yield from strings(v, key)
    elif isinstance(value, str):
        yield key, value


def test_fixture_holds_no_captured_text():
    """The repo is public: every string is a placeholder, an identifier, or a
    tool-call argument blob made only of placeholders and identifiers."""
    fixture = json.loads(FIXTURE.read_text())
    for key, value in strings({k: v for k, v in fixture.items() if k != "provenance"}):
        if key == "arguments":
            for _, inner in strings(json.loads(value)):
                assert PLACEHOLDER.match(inner), inner[:40]
        else:
            assert PLACEHOLDER.match(value), (key, value[:40])


def test_sanitizer_redacts_a_capture(tmp_path, capsys):
    secret = "my bank PIN is 4321 at 1 Main St"
    capture = {
        "lane": "orchestrator",
        "routed_model": "openrouter/x/y",
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "use_tool",
                    "description": secret,
                    "parameters": {
                        "type": "object",
                        "properties": {"q": {"type": "string", "description": secret}},
                    },
                },
            }
        ],
        "messages": [
            {"role": "system", "content": secret},
            {"role": "user", "content": secret},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "use_tool",
                            "arguments": json.dumps(
                                {
                                    "tool_name": "core.http_request",
                                    "q": secret,
                                    "n": 4321,
                                }
                            ),
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": secret},
        ],
        "reference": {"tool_calls": [], "content_len": 12},
    }
    path = tmp_path / "c.jsonl"
    path.write_text(json.dumps(capture) + "\n")
    # In-process rather than a subprocess, so coverage sees the script.
    script = str(ROOT / "scripts/sanitize_capture_trace.py")
    with patch.object(sys, "argv", [script, "--index", "0", str(path)]):
        runpy.run_path(script, run_name="__main__")
    out = capsys.readouterr().out
    assert "PIN" not in out and "4321" not in out and "Main" not in out
    fixture = json.loads(out)
    call = fixture["turns"][0]["calls"][0]
    assert json.loads(call["function"]["arguments"]) == {
        "tool_name": "core.http_request",
        "q": "<str:32>",
        "n": 0,
    }
    assert fixture["turns"][-1]["text"] == "[final answer redacted: 12 chars]"


def test_real_trace_replays_cleanly_on_both_paths(results):
    for path in ("native_chat", "router_chat", "router_responses"):
        for row in runs(results, "clean", path):
            assert row["clean_success"], row
            assert row["turns"] == 8 and row["tool_calls"] == 10
            assert row["provider_requests"] == 8 and not row["continuation_drift"]
            assert row["est_cost_usd_low"] <= row["est_cost_usd_high"]
            # Replayed at the recorded size, not as short placeholders.
            assert row["max_request_chars"] > 250_000
    for row in runs(results, "clean", "router_chat") + runs(
        results, "clean", "router_responses"
    ):
        # Valid long tool loop: no false stall, one usage row per request.
        assert [u["status"] for u in row["router_usage"]] == [200] * 8
        assert not any(u["tool_stalled"] for u in row["router_usage"])


def test_router_failover_is_eventual_not_clean_success(results):
    for row in runs(results, "provider_502_once_at_turn_3", "native_chat"):
        assert not row["task_success"] and "502" in row["error"]
    for row in runs(results, "provider_502_once_at_turn_3", "router_chat") + runs(
        results, "provider_502_once_at_turn_3", "router_responses"
    ):
        assert row["task_success"] and not row["clean_success"]
        assert row["provider_requests"] == 9 and row["provider_errors"] == 1
        assert row["cost_unavailable_calls"] == 1
        assert len(set(row["provider_models"])) == 2  # failed over to the other model


def test_cli_writes_the_results_file(tmp_path):
    out = tmp_path / "results.json"
    with patch.object(sys, "argv", ["replay_real_trace", "--output", str(out)]):
        main()
    assert json.loads(out.read_text())["fixture_sha256"]
