# Real agent workflow replay: OwnPilot tool loop (issue #152)

The October replay (`../agent-workflow-replay-2026-10-28/`) was a synthetic reconstruction; the original framework trace was never available. This replay uses a **real** trace instead: one OwnPilot conversation captured by the router's own turn capture (`smart_ai_router/capture.py`) on the Mac mini deployment.

## Source evidence

| Item | Value |
|---|---|
| Framework | OwnPilot 0.8.3 (`ownpilot-gateway` image built 2026-09-12), calling the router over Chat Completions, lane `orchestrator` |
| Corpus | 349 captured admin tool-loop turns: 328 OwnPilot, 21 Factory Droid. OwnPilot is the representative workload. |
| Trace | capture #348: system + user prompt, 7 tool rounds (10 calls: `search_tools`, and `batch_use_tool` fanning out to `core.http_request`), then a 12,765-character final answer |
| Models | Known for 3 of 8 turns from captures of the same conversation: turn 5 `qwen/qwen3.7-flash`, turns 6 and 8 `deepseek/deepseek-v4-flash-0731` (catalog prices in the fixture). The other turns were not sampled. |
| Expected outcome | The recorded run: the same tool calls in the same order, then the final answer. |
| Client behaviour seen | Comparing the final capture with earlier ones found 3 message differences (summed across captures, so one message can count twice; roles not recorded). The history OwnPilot sends is not append-only. |

**Privacy.** The repository is public and captures hold prompts verbatim, so the fixture (`tests/fixtures/real_ownpilot_trace.json`) is structure-only. Every message, tool result, description and argument value becomes a length placeholder. Only roles, tool names, call ids, argument keys, `tool_name` values and parameter schemas survive. `test_fixture_holds_no_captured_text` guards this, but only partly: it accepts any space-free string up to 80 characters and ignores object keys. The sanitizer also keeps argument keys and schema values such as `enum` and `default` verbatim, so read a new fixture before committing it. The raw capture was not copied off the mini.

**Missing.** Provider latency, real token counts, the routed model for 5 turns, the final answer's text, any prompt or tool-schema version (descriptions are redacted and unhashed), and which upstream backend served each call: the capture stores none of these.

## Method

`scripts/replay_real_trace.py` plays OwnPilot: it sends the recorded history plus tools, checks that each reply carries exactly the recorded tool calls, and feeds back the recorded tool results. The provider is an `httpx.MockTransport` that answers each turn with the recorded tool calls or final answer. Each length placeholder is replaced with filler of that length, so requests and replies are about the captured size (largest request about 303k characters). The text itself is not real. It shares `offline_router` with the October replay, so every client is pinned to the mock and the database is in memory. A socket tripwire in the tests forbids any network. External spend is zero.

Three paths, each run streaming and non-streaming:
- `native_chat`: client straight to the provider, no router.
- `router_chat`: client through the router's `/v1/chat/completions` (OwnPilot's real path).
- `router_responses`: the same history sent to the router's `/v1/responses`. OwnPilot does not use this path; it is here to compare against native Chat (#152).

The catalog holds two identical models so the router has somewhere to fail over to.

**What the checks cover.** Each reply must carry exactly the recorded calls (ids, names, arguments) in order, so a repeated, extra or changed call fails the run; the recorded trace itself has no identical repeats among its 10 calls. Drift compares message count, roles, text, tool-result ids and tool-call ids, not call names, arguments or the tool list. Tool arguments are not validated against their schemas: values are filler, and Responses tools are sent with `strict: false`.

Two scenarios:
- `clean`: the trace as recorded.
- `provider_502_once_at_turn_3`: the provider returns one 502 on the fourth request.

Cost is an estimate: tokens are characters ÷ 4. Each turn uses its captured model's price where known, otherwise it is bounded by the cheapest and dearest model seen in this conversation, giving low/high values.

## Results

| Scenario | Path | Task success | Clean success | Provider requests | Router usage rows | Est. cost (USD) |
|---|---|---|---|---|---|---|
| clean | native_chat | yes | yes | 8 | none | 0.0077–0.0092 |
| clean | router_chat | yes | yes | 8 | 8 × 200, no stalls | 0.0077–0.0092 |
| clean | router_responses | yes | yes | 8 | 8 × 200, no stalls | 0.0077–0.0092 |
| 502 at turn 3 | native_chat | no (HTTP 502) | no | 4 | none | 0.0005–0.0009 so far, 1 call cost unknown |
| 502 at turn 3 | router_chat | yes, eventual | no | 9 | 8 × 200 | 0.0077–0.0092, plus 1 call cost unknown |
| 502 at turn 3 | router_responses | yes, eventual | no | 9 | 8 × 200 | 0.0077–0.0092, plus 1 call cost unknown |

Streaming and non-streaming agree on every task result. Full per-run data, including provider models and router health, is in `results.json`.

## Findings

1. **The router carries a real-shaped 8-turn OwnPilot loop at full size.** Continuation drift is zero on both router paths. The Responses adapter wraps message text in a one-element text part before it reaches the provider; the text is unchanged. Tool calls pass through intact, both streamed and not. All 8 usage rows are 200 and none is marked `tool_stalled`, so #151's false-stall fix holds on this trace's shape and size, including the 12.7k-character final turn.
2. **Router failover turns a provider error into eventual success.** The router retried on the other catalog model and the workflow completed. The native client here fails the task at the same point because it never retries; a client that retries a 502 itself could also recover. That recovery costs one extra provider request, whose cost is unknown because the provider returned no usage.
3. **One usage row per client request, streamed or not.** The first run of this replay showed streaming also logging the failed-over attempt as its own 502 row (9 rows for 8 requests), which counted against request quotas. That is fixed: the failed attempt is recorded in `model_failures` only, and both modes log 8 rows.
4. **Real-trace estimated cost is about $0.008–0.009 per conversation.** 58–70% of it is the last turn, whose prompt carries ~80k estimated tokens of accumulated tool results. Earlier turns are estimated from the history as last sent, after any client rewrites, so they may be low.

These are protocol and attribution results for one real workload. They do not grade any model, and they do not justify a routing-policy change (the #153 gate).

## Reproduce

```bash
uv run pytest -q tests/test_real_trace_replay.py tests/test_workflow_replay.py
uv run python -m scripts.replay_real_trace --output /tmp/real-replay.json
```

To regenerate the fixture from captures (run where the captures live; read-only). Capture files rotate, so check that `--index` still points at this conversation:

```bash
ssh mini 'cd ~/Services/smart-ai-router/data && python3 - --index 348 --db .smart_ai_router.db .smart_ai_router_captures.jsonl.1 .smart_ai_router_captures.jsonl' < scripts/sanitize_capture_trace.py > /tmp/fixture.json
```

Review the output, then move it to `tests/fixtures/real_ownpilot_trace.json`.
