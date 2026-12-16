"""Offline replay of one real, structure-only OwnPilot tool loop (issue #152).

The fixture comes from scripts/sanitize_capture_trace.py: a real captured
conversation with every text replaced by a length placeholder. The provider is
a MockTransport that answers each turn with what the real model did; the client
plays OwnPilot, feeding back the recorded tool results. No network, no spend.

    uv run python -m scripts.replay_real_trace --output /tmp/real-replay.json
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack
import copy
import hashlib
import json
from pathlib import Path
import re
import time

import httpx

from scripts.replay_agent_workflow import BASE, MODEL, offline_router, sse
from smart_ai_router.models import ModelSpec

# A second, otherwise identical catalog entry, so the router has somewhere to
# fail over to. The provider mock answers for either; the request body says which.
FALLBACK = "openrouter/replay/fallback-v1"

FIXTURE = (
    Path(__file__).resolve().parents[1] / "tests/fixtures/real_ownpilot_trace.json"
)
REQUEST_TIMEOUT_S = 2
# Scenarios layered on the real trace. A 502 once at turn 3 separates clean
# success from eventual success, and router recovery from client recovery.
SCENARIOS = {"clean": None, "provider_502_once_at_turn_3": 3}


class TraceProvider:
    def __init__(self, fixture, fail_at=None):
        self.turns, self.fail_at = fixture["turns"], fail_at
        self.requests, self.ledger, self.served = [], [], 0

    async def handle_async(self, request):
        return self(request)

    def __call__(self, request):
        if str(request.url) != BASE + "/chat/completions":
            raise ValueError("Offline replay rejected an unexpected URL")
        body = json.loads(request.content)
        self.requests.append(body)
        if self.served >= len(self.turns):
            raise ValueError("Trace exhausted without a final answer")
        index = self.served
        if index == self.fail_at and not any(e["status"] != 200 for e in self.ledger):
            self.ledger.append({"turn": index, "status": 502, "usage": None})
            return httpx.Response(502, json={"error": {"message": "replay 502"}})
        turn = self.turns[index]
        self.served += 1
        usage = {
            "prompt_tokens": turn["est_prompt_tokens"],
            "completion_tokens": turn["est_completion_tokens"],
        }
        self.ledger.append({"turn": index, "status": 200, "usage": usage})
        message = {"role": "assistant", "content": turn.get("text")}
        if turn.get("calls"):
            message["tool_calls"] = turn["calls"]
        finish = "tool_calls" if turn.get("calls") else "stop"
        if not body.get("stream"):
            return httpx.Response(
                200,
                json={
                    "model": MODEL.removeprefix("openrouter/"),
                    "choices": [
                        {"index": 0, "message": message, "finish_reason": finish}
                    ],
                    "usage": usage,
                },
            )
        delta = dict(message)
        if turn.get("calls"):
            delta["tool_calls"] = [
                {"index": i, **c} for i, c in enumerate(turn["calls"])
            ]
        data = sse({"choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
        data += sse({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
        data += sse({"choices": [], "usage": usage}) + b"data: [DONE]\n\n"
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=httpx.ByteStream(data),
        )


PLACEHOLDER = re.compile(r"\[[a-z ]+ redacted: (\d+) chars\]|<str:(\d+)>")


def inflate(value):
    """Swap each length placeholder for filler of that length, so requests and
    replies are the size the captured ones were."""
    if isinstance(value, dict):
        return {
            k: json.dumps(inflate(json.loads(v)), sort_keys=True)
            if k == "arguments" and isinstance(v, str)
            else inflate(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [inflate(v) for v in value]
    if isinstance(value, str) and (match := PLACEHOLDER.fullmatch(value)):
        return "x" * int(match[1] or match[2])
    return value


def parse_chat(response, stream):
    """Chat reply as (text, calls), assembling streamed call fragments by index."""
    if response.status_code >= 400:
        raise ValueError(f"HTTP {response.status_code}: {response.text[:200]}")
    if not stream:
        message = response.json()["choices"][0]["message"]
        return message.get("content"), message.get("tool_calls") or []
    text, calls = "", {}
    for line in response.text.splitlines():
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        data = json.loads(line[6:])
        if data.get("error"):
            raise ValueError(f"stream error: {json.dumps(data['error'])[:200]}")
        for choice in data.get("choices", []):
            delta = choice.get("delta") or {}
            text += delta.get("content") or ""
            for frag in delta.get("tool_calls") or []:
                call = calls.setdefault(
                    frag.get("index", 0),
                    {
                        "id": None,
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    },
                )
                call["id"] = call["id"] or frag.get("id")
                fn = frag.get("function") or {}
                call["function"]["name"] += fn.get("name") or ""
                call["function"]["arguments"] += fn.get("arguments") or ""
    return text or None, [calls[i] for i in sorted(calls)]


def responses_request(messages, tools):
    """The Chat history and tools as a Responses client would send them."""
    items = []
    for m in messages:
        if m["role"] == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": m["tool_call_id"],
                    "output": m["content"],
                }
            )
        elif m.get("tool_calls"):
            items += [
                {"type": "function_call", "call_id": c["id"], **c["function"]}
                for c in m["tool_calls"]
            ]
        else:
            items.append({"role": m["role"], "content": m["content"]})
    return {
        "input": items,
        "tools": [
            {"type": "function", "strict": False, **t["function"]} for t in tools
        ],
    }


def parse_responses(response, stream):
    """Responses reply as (text, calls), in the Chat shape."""
    if response.status_code >= 400:
        raise ValueError(f"HTTP {response.status_code}: {response.text[:200]}")
    if stream:
        events = [
            json.loads(line[6:])
            for line in response.text.splitlines()
            if line.startswith("data: ") and line != "data: [DONE]"
        ]
        ends = ("response.completed", "response.failed", "response.incomplete")
        result = next(e["response"] for e in events if e.get("type") in ends)
    else:
        result = response.json()
    if result["status"] != "completed":
        raise ValueError(f"response {result['status']}: {result.get('error')}")
    text = "".join(
        part.get("text", "")
        for item in result["output"]
        if item["type"] == "message"
        for part in item["content"]
    )
    calls = [
        {
            "id": item["call_id"],
            "type": "function",
            "function": {"name": item["name"], "arguments": item["arguments"]},
        }
        for item in result["output"]
        if item["type"] == "function_call"
    ]
    return text or None, calls


def same_call(got, want):
    return (
        got.get("id") == want["id"]
        and got["function"]["name"] == want["function"]["name"]
        and json.loads(got["function"]["arguments"] or "null")
        == json.loads(want["function"]["arguments"])
    )


def plain(content):
    """The Responses adapter wraps message text in one text part; same content."""
    if isinstance(content, list) and len(content) == 1:
        if content[0].get("type") == "text" and set(content[0]) == {"type", "text"}:
            return content[0]["text"]
    return content


def continuation_drift(sent, received):
    """Where the provider's view of the history differs from what the client sent."""
    if len(sent) != len(received):
        return f"message count {len(sent)} sent, {len(received)} received"
    for i, (a, b) in enumerate(zip(sent, received)):
        for key in ("role", "content", "tool_call_id"):
            if plain(a.get(key)) != plain(b.get(key)):
                return f"message {i} {key}"
        ids = [c["id"] for c in a.get("tool_calls") or []]
        if ids != [c["id"] for c in b.get("tool_calls") or []]:
            return f"message {i} tool_call ids"
    return None


async def replay_one(fixture, scenario, path, stream):
    fixture = inflate(fixture)
    provider = TraceProvider(fixture, SCENARIOS[scenario])
    transport = httpx.MockTransport(provider.handle_async)
    messages = copy.deepcopy(fixture["prefix"])
    turns = fixture["turns"]
    parse = parse_responses if path == "router_responses" else parse_chat
    row = {
        "scenario": scenario,
        "path": path,
        "stream": stream,
        "turns": 0,
        "tool_calls": 0,
        "violations": {},
        "continuation_drift": [],
        "task_success": False,
    }

    def violate(kind):
        row["violations"][kind] = row["violations"].get(kind, 0) + 1

    with offline_router(transport, 0, 0) as (cr, adapter_transport):
        primary = cr.get_model(MODEL)
        cr._store.upsert_model(ModelSpec(**{**vars(primary), "value": FALLBACK}))
        async with AsyncExitStack() as clients:
            direct = await clients.enter_async_context(
                httpx.AsyncClient(transport=transport)
            )
            router = await clients.enter_async_context(
                httpx.AsyncClient(
                    transport=adapter_transport, base_url="http://replay-adapter"
                )
            )
            started = time.perf_counter()
            for want in turns:
                row["turns"] += 1
                payload = {
                    "messages": messages,
                    "tools": fixture["tools"],
                    "stream": stream,
                }
                before = len(provider.requests)
                try:
                    if path == "native_chat":
                        call = direct.post(
                            BASE + "/chat/completions",
                            json={
                                **payload,
                                "model": MODEL.removeprefix("openrouter/"),
                            },
                        )
                    elif path == "router_responses":
                        call = router.post(
                            "/v1/responses",
                            headers={"Authorization": "Bearer synthetic-replay-key"},
                            json={
                                **responses_request(messages, fixture["tools"]),
                                "model": "smart-orchestrator",
                                "stream": stream,
                            },
                        )
                    else:
                        call = router.post(
                            "/v1/chat/completions",
                            headers={"Authorization": "Bearer synthetic-replay-key"},
                            json={**payload, "model": "smart-orchestrator"},
                        )
                    response = await asyncio.wait_for(call, REQUEST_TIMEOUT_S)
                    text, calls = parse(response, stream)
                except (httpx.HTTPError, asyncio.TimeoutError, ValueError) as exc:
                    row["error"] = type(exc).__name__ + ": " + str(exc)[:200]
                    break
                drift = [
                    continuation_drift(messages, r["messages"])
                    for r in provider.requests[before:]
                ]
                row["continuation_drift"] += [d for d in drift if d]
                if "calls" not in want:
                    if calls:
                        violate("calls_instead_of_final")
                    elif text != want["text"]:
                        violate("final_answer_changed")
                    else:
                        row["task_success"] = True
                    break
                if not calls:
                    violate("early_final")
                    break
                if len(calls) != len(want["calls"]) or not all(
                    same_call(g, w) for g, w in zip(calls, want["calls"])
                ):
                    violate("tool_calls_changed")
                    break
                row["tool_calls"] += len(calls)
                messages.append(
                    {"role": "assistant", "content": None, "tool_calls": want["calls"]}
                )
                messages += [{"role": "tool", **r} for r in want["results"]]
            row["local_replay_latency_s"] = round(time.perf_counter() - started, 3)
        row["router_usage"] = [
            {"status": r.status, "tool_stalled": r.tool_stalled}
            for r in cr.recent_usage("admin", "")
        ]
        row["health_after"] = cr.get_model(MODEL).observed_tool_health

    row["max_request_chars"] = max(len(json.dumps(r)) for r in provider.requests)
    row["provider_requests"] = len(provider.requests)
    row["provider_models"] = [r["model"] for r in provider.requests]
    row["provider_errors"] = sum(e["status"] != 200 for e in provider.ledger)
    row["clean_success"] = (
        row["task_success"]
        and not row["violations"]
        and not row["continuation_drift"]
        and row["provider_requests"] == len(turns)
    )
    row.update(estimate_cost(fixture, provider.ledger))
    return row


def estimate_cost(fixture, ledger):
    """Token counts are chars/4 estimates; per-turn prices come from the model the
    router actually picked when that turn was captured, else bound by the cheapest
    and dearest model seen in this conversation."""
    prices = [p for p in fixture["prices"].values() if p]
    low = high = 0.0
    unknown = 0
    for entry in ledger:
        if entry["usage"] is None:
            continue
        u = entry["usage"]
        known = fixture["prices"].get(
            fixture["turns"][entry["turn"]]["routed_model"] or ""
        )
        options = [known] if known else prices
        unknown += not known
        costs = [
            (
                u["prompt_tokens"] * p["usd_per_million_input"]
                + u["completion_tokens"] * p["usd_per_million_output"]
            )
            / 1e6
            for p in options
        ]
        low, high = low + min(costs), high + max(costs)
    return {
        "est_cost_usd_low": round(low, 8),
        "est_cost_usd_high": round(high, 8),
        "turns_priced_by_bound": unknown,
        "cost_unavailable_calls": sum(e["usage"] is None for e in ledger),
    }


async def replay(fixture):
    rows = [
        await replay_one(fixture, scenario, path, stream)
        for scenario in SCENARIOS
        for path in ("native_chat", "router_chat", "router_responses")
        for stream in (False, True)
    ]
    return {
        "provenance": fixture["provenance"],
        "framework": "OwnPilot 0.8.3 (ownpilot-gateway image built 2026-09-12)",
        "actual_external_spend_usd": 0,
        "latency": "Provider latency was not captured; only local replay wall time.",
        "results": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    raw = FIXTURE.read_bytes()
    result = asyncio.run(replay(json.loads(raw)))
    result["fixture_sha256"] = hashlib.sha256(raw).hexdigest()
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(f"Wrote {len(result['results'])} offline runs to {args.output}")


if __name__ == "__main__":
    main()
