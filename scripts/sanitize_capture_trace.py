"""Turn one captured tool loop into a structure-only replay fixture (issue #152).

Captures (smart_ai_router/capture.py) hold real prompts verbatim, and this repo is
public, so nothing a person wrote or a tool returned leaves the machine: every
text becomes a placeholder carrying only its length. What survives is the shape a
router replay needs: roles, tool names, call order, argument keys, call ids, per-
turn routed models and catalog prices.

Stdlib only, so it runs where the captures live:

    ssh mini 'python3 - --index 348 --db ~/.smart_ai_router.db \
        ~/.smart_ai_router_captures.jsonl.1 ~/.smart_ai_router_captures.jsonl' \
        < scripts/sanitize_capture_trace.py > tests/fixtures/real_ownpilot_trace.json
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import sys

IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:\-]{1,80}$")
# Argument values kept verbatim: OwnPilot's catalog tool names, which name a
# capability, never user data.
KEEP_VALUE_KEYS = {"tool_name"}


def text(kind: str, value) -> str:
    n = len(value) if isinstance(value, str) else len(json.dumps(value or ""))
    return f"[{kind} redacted: {n} chars]"


def scrub(value, key: str = ""):
    if isinstance(value, dict):
        return {k: scrub(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v, key) for v in value]
    if isinstance(value, str):
        if key in KEEP_VALUE_KEYS and IDENTIFIER.match(value):
            return value
        return f"<str:{len(value)}>"
    if isinstance(value, bool) or value is None:
        return value
    return 0  # numbers can be amounts or ids; keep the type only


def scrub_args(raw: str) -> str:
    try:
        return json.dumps(scrub(json.loads(raw)), sort_keys=True)
    except ValueError:
        return json.dumps(f"<unparsed:{len(raw)}>")


def scrub_tool(tool: dict) -> dict:
    fn = tool.get("function", tool)
    params = json.loads(json.dumps(fn.get("parameters") or {}))

    def strip(node):
        if isinstance(node, dict):
            for k in list(node):
                if k == "description" and isinstance(node[k], str):
                    node[k] = text("description", node[k])
                else:
                    strip(node[k])
        elif isinstance(node, list):
            for v in node:
                strip(v)

    strip(params)
    return {
        "type": "function",
        "function": {
            "name": fn["name"],
            "description": text("description", fn.get("description", "")),
            "parameters": params,
        },
    }


def chars(messages) -> int:
    return sum(len(json.dumps(m.get("content") or "")) for m in messages) + sum(
        len(c["function"].get("arguments") or "")
        for m in messages
        for c in m.get("tool_calls") or []
    )


def tokens(n_chars: int) -> int:
    return math.ceil(n_chars / 4)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--db", help="router SQLite, read-only, for catalog prices")
    p.add_argument("files", nargs="+")
    args = p.parse_args()

    rows = []
    for path in args.files:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    final = rows[args.index]
    messages = final["messages"]
    if final["reference"]["tool_calls"]:
        sys.exit("capture is not a final answer")

    # Each earlier capture of this conversation records the model routed for the
    # assistant message that followed it. Matched on structure, not text: the
    # client rewrites older tool results between turns, so exact prefixes miss.
    def shape(msgs):
        return [
            (m["role"], tuple(c["id"] for c in m.get("tool_calls") or [])) for m in msgs
        ]

    full, routed, rewritten = shape(messages), {}, 0
    for r in rows[: args.index]:
        n = len(r["messages"])
        if (
            n < len(messages)
            and r["messages"][0] == messages[0]
            and (shape(r["messages"]) == full[:n])
        ):
            routed[n] = r["routed_model"]
            rewritten += sum(a != b for a, b in zip(r["messages"], messages))
    routed[len(messages)] = final["routed_model"]

    start = next(i for i, m in enumerate(messages) if m["role"] == "assistant")
    prefix = [
        {"role": m["role"], "content": text(m["role"], m.get("content"))}
        for m in messages[:start]
    ]
    tools_chars = len(json.dumps(final["tools"]))
    turns, i = [], start
    while i < len(messages):
        m = messages[i]
        assert m["role"] == "assistant" and m.get("tool_calls"), (i, m["role"])
        calls = [
            {
                "id": c["id"],
                "type": "function",
                "function": {
                    "name": c["function"]["name"],
                    "arguments": scrub_args(c["function"].get("arguments") or ""),
                },
            }
            for c in m["tool_calls"]
        ]
        results, j = [], i + 1
        while j < len(messages) and messages[j]["role"] == "tool":
            results.append(
                {
                    "tool_call_id": messages[j]["tool_call_id"],
                    "content": text("tool result", messages[j].get("content")),
                }
            )
            j += 1
        turns.append(
            {
                "calls": calls,
                "results": results,
                "routed_model": routed.get(i),
                "est_prompt_tokens": tokens(chars(messages[:i]) + tools_chars),
                "est_completion_tokens": tokens(chars([m])),
            }
        )
        i = j
    n = final["reference"]["content_len"]
    turns.append(
        {
            "text": f"[final answer redacted: {n} chars]",
            "routed_model": final["routed_model"],
            "est_prompt_tokens": tokens(chars(messages) + tools_chars),
            "est_completion_tokens": tokens(n),
        }
    )

    prices = {}
    if args.db:
        db = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
        for model in {t["routed_model"] for t in turns if t["routed_model"]}:
            row = db.execute(
                "SELECT cost_input, cost_output FROM models WHERE value = ?", (model,)
            ).fetchone()
            prices[model] = (
                {"usd_per_million_input": row[0], "usd_per_million_output": row[1]}
                if row
                else None
            )

    json.dump(
        {
            "fixture_version": 1,
            "provenance": {
                "kind": "real capture, structure-only",
                "capture_index": args.index,
                "lane": final["lane"],
                "earlier_turns_captured": sorted(routed),
                "messages_rewritten_by_client_between_captures": rewritten,
                "redaction": "Every message, tool result, description and argument "
                "value is a length placeholder; tool_name argument values and tool "
                "parameter schemas are kept. Raw capture never leaves its host.",
            },
            "tools": [scrub_tool(t) for t in final["tools"]],
            "prefix": prefix,
            "turns": turns,
            "prices": prices,
        },
        sys.stdout,
        indent=1,
        sort_keys=True,
    )
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
