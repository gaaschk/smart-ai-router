"""
OpenAI-compatible proxy endpoint.

Every POST /v1/chat/completions is:
  1. Classified (domain + complexity) from the last user message.
  2. Routed to the cheapest-qualifying model via CapabilityRouter.
  3. Forwarded to the real provider with async httpx, streaming back verbatim.

Routing modes (selected by the incoming `model` name). Both classify the prompt
and route on the resulting profile; they differ only in the candidate pool:
  smart-orchestrator  -> tool-capable models across providers, with loop-health checks
  smart-worker / *    -> every model in scope, cheapest that qualifies

Supported provider prefixes in the routed model value:
  openrouter/<vendor>/<model>  -> https://openrouter.ai/api/v1
  ollama/<model>               -> stored ollama base_url (default http://localhost:11434)
  bedrock/<model>              -> https://bedrock-runtime.{region}.amazonaws.com/openai/v1
"""

from __future__ import annotations

from functools import partial

import asyncio
import datetime as _dt
import json
import random
import re
import sys
import time
from typing import Any, AsyncIterator

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from smart_ai_router import cache_affinity as _affinity
from smart_ai_router import capture as _capture
from smart_ai_router import failure_cooldown as _cooldown
from smart_ai_router import helper_models as _helpers
from smart_ai_router import overhead as _overhead
from smart_ai_router import ops_shadow
from smart_ai_router import profile_cache as _profile_cache
from smart_ai_router import public_access as _public
from smart_ai_router import rejects as _rejects
from smart_ai_router import self_signup as _signup
from smart_ai_router import settings as _settings
from smart_ai_router.agent_loop import run_agent_loop
from smart_ai_router.api.request_trace import TracedUpstream, trace_event
from smart_ai_router.classifier import classify_profile, is_actionable
from smart_ai_router.fileref import FileRefError, contains_image, resolve_file_refs
from smart_ai_router.gbrain_client import get_client as get_gbrain
from smart_ai_router.gbrain_client import source_id_for_user
from smart_ai_router.llm_classifier import (
    ClassifierTarget,
    classifier_fallback_model,
    classifier_model,
    classify_profile_two_speed,
)
from smart_ai_router.models import ModelSpec, UsageRecord
from smart_ai_router.ratelimit import check_rate_limit, window_start_for
from smart_ai_router.proxy_body import (
    _cache_marked as _cache_marked,
    _default_max_tokens as _default_max_tokens,
    _drop_unsupported as _drop_unsupported,
    _inject_cache_breakpoints as _inject_cache_breakpoints,
    _output_budget as _output_budget,
    _supports_cache_control as _supports_cache_control,
)
from smart_ai_router.proxy_headers import build_routing_headers
from smart_ai_router.proxy_headers import header_safe as _header_safe
from smart_ai_router.router import explicit_only_patterns, is_explicit_only
from smart_ai_router.scope import ModelScope, parse_scope
from smart_ai_router.taxonomy import (
    DomainNeed,
    PromptProfile,
    clamp_bump,
    max_bump_setting,
)
from smart_ai_router.tools import tool_schemas as _tool_schemas

proxy_router = APIRouter()


def _agent_tool_schemas(user: str = "") -> list[dict]:
    """Tools advertised to the model in agent mode.

    Read + write are always offered; bash is included only when the OS sandbox
    is actually available (tools.tool_schemas gates it on sandbox.available()).
    Paid custom voice tools are advertised only to the admin identity.
    """
    return _tool_schemas(allow_write=True, allow_bash=None, allow_audio=user == "admin")


def _audio_followup(messages: list[dict], prompt: str) -> bool:
    """Keep preview selections in agent mode; explicit Agent Off still wins."""
    previous = next((m for m in reversed(messages) if m.get("role") == "assistant"), {})
    return "design_voice(" in _message_text(previous) and bool(
        re.search(
            r"\b(use|save|choose|select|pick|first|second|third|preview|[123])\b",
            prompt,
            re.I,
        )
    )


_OPENROUTER_BASE = "https://openrouter.ai/api/v1"

# Model-name markers that force the tool-capable orchestrator path.
_ORCHESTRATOR_MARKERS = ("smart-orchestrator", "orchestrator")

# Routing-mode names meaning "the whole catalog" - which is also what any
# unrecognized name has always meant. Listed explicitly so `smart-openai` (a
# vendor pin) can be told apart from `smart-opnai` (a typo): the typo has to fail
# loudly, because silently widening to every vendor looks exactly like a pin that
# worked, and the caller would never learn its restriction was ignored.
_OPEN_POOL_NAMES = frozenset(
    {
        "smart",
        "smart-auto",
        "smart-all",
        "smart-router",
        "smart-worker",
    }
)


def _pool_pin(requested_model: str) -> str:
    """The vendor or family a `smart-<name>` request restricts the pool to.

    "" means the open pool. Claudish sends `ll@smart-orchestrator`, so the routing
    name is only the segment after the last "@".
    """
    name = requested_model.strip().lower().rsplit("@", 1)[-1]
    if not name.startswith("smart-") or name in _OPEN_POOL_NAMES:
        return ""
    return name[len("smart-") :]


def _vendor_tokens(spec: ModelSpec) -> set[str]:
    """The names `spec` answers to as a vendor: its provider and id segments.

    `openrouter/openai/gpt-5.6-sol` → {"openrouter", "openai"}; a one-segment id
    like `ollama/gemma4:12b` has no vendor of its own, so the provider is it.
    OpenRouter's `~vendor` variants are the same vendor under alternate routing.
    """
    parts = spec.value.lower().split("/")
    tokens = {spec.provider.lower(), parts[0]}
    if len(parts) > 2:
        tokens.add(parts[1].lstrip("~"))
    return tokens - {""}


def _pinned_pool(pin: str, models: list[ModelSpec]) -> list[ModelSpec]:
    """The models `pin` selects, by vendor if it names one and by substring if not.

    The fallback is what makes the feature match how people actually name things:
    `smart-grok` and `smart-sonnet` are the obvious requests, and neither is a
    vendor - those models ship under x-ai and anthropic. Vendor first so an exact
    vendor never loses to a coincidental substring elsewhere in the catalog.
    """
    return [s for s in models if pin in _vendor_tokens(s)] or [
        s for s in models if pin in s.value.lower()
    ]


# Header the chat page sends on its own requests. The distinction matters because
# the two kinds of caller want opposite things from us: a browser wants a rendered
# document, while a program driving `/v1` wants exactly the messages it sent and
# nothing else - an injected system turn changes its output, and because the turn
# becomes conversation history it keeps changing it for the rest of the session.
# So the capability note below is browser-only, and this is how we can tell.
_UI_CLIENT_HEADER = "x-smart-router-client"
_UI_CLIENT_VALUE = "ui"


def _is_ui_client(request) -> bool:
    return (
        request.headers.get(_UI_CLIENT_HEADER) or ""
    ).strip().lower() == _UI_CLIENT_VALUE


def _rich_output_preamble() -> str:
    """A system turn telling the model what the chat page can actually render.

    Without it a model has no way to know, and defaults to plain prose - which is
    why asking for something visual produced no visuals. Nothing here asks for
    decoration: it says what the surface supports and leaves the judgement of
    whether a diagram helps to the model, because a mandatory chart on a prompt
    that didn't want one is worse than no chart.

    UI-managed so the wording is tunable without a deploy, and blankable - an
    operator who wants the model unprompted sets it to empty.
    """
    return (_settings.get("chat_rich_output_prompt") or "").strip()


def _todays_date_note() -> str:
    """A system turn stating today's date.

    A model has no clock. Asked what is current it answers from training and calls
    a 2024 season "current" in 2026, with no way to notice - the reported bug, and
    half of it is fixed by this one line, no search required. Knowing the date is
    also what lets a model say "my information may be out of date" instead of
    asserting a stale fact, and what makes "this year" resolvable at all.

    Server-side rather than in the tunable preamble because it has to be computed
    per request, and unconditional because a wrong date is never the better input.
    """
    return (
        f"Today's date is {_dt.date.today().isoformat()}. Your training data has a "
        "cutoff before this. For anything that can change over time - who holds a "
        "position, prices, counts, standings, what is 'current' or 'latest' - say "
        "plainly that your information may be out of date, and give the date your "
        "figure refers to rather than calling it current."
    )


def _web_search_plugin(profile, model_value: str) -> list[dict] | None:
    """OpenRouter's web plugin for current facts or source-sensitive specifics.

    Search runs provider-side: OpenRouter does the retrieval, puts the results in
    front of the model, and returns citations as message annotations. That is the
    reason this is a body field and not a tool in tools.py - a `web_search` tool
    would mean an agent loop, several round trips, and a search API key of our own,
    to arrive at the same place.

    Returns None when it can't or shouldn't run, and the caller reports which:
    OpenRouter-only, since a local Ollama model and Bedrock's OpenAI-compatible
    endpoint both ignore `plugins`. Answering unsearched is the right fallback -
    the alternative is refusing a question the model can still partly answer - but
    it is only honest if the caller can tell, hence X-Web-Search.
    """
    if not _settings.get_bool("web_search_enabled"):
        return None
    if profile is None or not (
        profile.needs_current_info() or "factual_precision" in profile.demands
    ):
        return None
    if not model_value.startswith("openrouter/"):
        return None
    return [
        {
            "id": "web",
            "max_results": max(1, _settings.get_int("web_search_max_results")),
        }
    ]


# Seconds of silence in an SSE stream before we emit a keepalive comment. A
# model round (especially the first token of a slow reasoning model) can take
# many seconds during which the agent loop yields nothing; without a heartbeat
# the client's bubble looks frozen. An SSE comment line (":\n\n") is ignored by
# the OpenAI wire format but proves the connection is alive.
_HEARTBEAT_SECS = 10.0


def _sse_error(message: str, status: int) -> bytes:
    """A mid-stream failure in the shape OpenAI clients parse, then [DONE].

    The 200 is already sent by the time upstream fails, so the body is the only
    place to say so. A bare-string `error` with no terminator leaves Cursor
    waiting forever with nothing on screen.
    """
    err = {"error": {"message": message, "type": "upstream_error", "code": status}}
    return f"data: {json.dumps(err)}\n\ndata: [DONE]\n\n".encode()


async def _with_heartbeat(
    gen: AsyncIterator[bytes], interval: float = _HEARTBEAT_SECS
) -> AsyncIterator[bytes]:
    """Yield from `gen`, injecting an SSE keepalive comment after every
    `interval` seconds of silence so a slow round never looks like a hang.

    Implementation note - why a pump task and a queue instead of the obvious
    `wait_for(shield(anext(...)))`:

    `asyncio.shield` deliberately leaves the inner `__anext__()` task *running*
    when the outer `wait_for` times out (that's the point - we don't want a
    heartbeat tick to cancel an in-flight provider read). But an async
    generator may not be closed while one of its `__anext__()` calls is still
    in flight: when the client disconnects mid-stream, Starlette calls
    `aclose()` on us, that propagates to the shielded generator, and CPython
    raises

        RuntimeError: aclose(): asynchronous generator is already running

    The generator then never unwinds, so the underlying httpx stream is never
    released and the response wedges - the client's bubble stops updating and
    the request hangs until the read timeout. (Observed in production as
    "Task exception was never retrieved ... aclose(): asynchronous generator is
    already running".)

    Instead we drain `gen` in a dedicated task that owns it exclusively, and
    communicate over a queue. Only the pump ever calls `__anext__`, so a
    heartbeat tick can never overlap iteration, and cancellation has exactly
    one owner: on client disconnect our `finally` cancels the pump and awaits
    it, which closes `gen` from the same task that was iterating it.
    """
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=1)

    async def _pump() -> None:
        """Drain `gen` into the queue, then post a terminal sentinel."""
        try:
            async for chunk in gen:
                await queue.put(("chunk", chunk))
            await queue.put(("end", None))
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 - forwarded to the consumer
            await queue.put(("error", exc))

    pump = asyncio.ensure_future(_pump())
    try:
        while True:
            try:
                kind, payload = await asyncio.wait_for(queue.get(), timeout=interval)
            except asyncio.TimeoutError:
                # Silence from the provider - prove the connection is alive.
                yield b": keepalive\n\n"
                continue
            if kind == "chunk":
                yield payload
            elif kind == "end":
                return
            else:
                raise payload
    finally:
        # Client disconnect, downstream error, or normal completion: make sure
        # the pump (and therefore `gen`) is torn down before we return, so the
        # provider connection is released rather than leaked.
        if not pump.done():
            pump.cancel()
        try:
            await pump
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        await gen.aclose()


# ── helpers ───────────────────────────────────────────────────────────────────


def _estimate_tokens(text: str) -> int:
    """Rough token count from character length (~4 chars/token). Used as a
    fallback when a streaming provider doesn't return a usage block. Request
    routing uses the stricter _estimate_request_tokens instead, which also
    counts tool schemas and corrects for code-dense tokenization."""
    return max(0, len(str(text)) // 4)


def _gbrain_reserve() -> int:
    """Prompt tokens to keep free for memory context, 0 when GBrain is absent.

    A deployment without GBrain gets the dummy client, which never adds context,
    so reserving room for it there would only shrink the pool for nothing.
    """
    reserve = max(0, _settings.get_int("gbrain_context_reserve_tokens"))
    if not reserve:
        return 0
    try:
        if type(get_gbrain()).__name__ == "_DummyGBrainClient":
            return 0
    except Exception:  # noqa: BLE001 - no client, no context, no reserve
        return 0
    return reserve


def _finish_reason(data) -> str:
    """finish_reason of a non-streamed reply's first choice, "" if absent."""
    if not isinstance(data, dict):
        return ""
    choices = data.get("choices") or []
    if choices and isinstance(choices[0], dict):
        reason = choices[0].get("finish_reason")
        if isinstance(reason, str):
            return reason
    return ""


def _requested_output(body: dict) -> int:
    """The output ceiling a caller named, 0 when it named none or nonsense.

    OpenAI's newer `max_completion_tokens` counts too: a client that sends only
    that spelling is asking for the same thing.
    """
    for name in ("max_tokens", "max_completion_tokens"):
        raw = body.get(name)
        if raw in (None, "", 0):
            continue
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return 0
        return max(0, value)
    return 0


def _key_failover_attempts(request: Request) -> int:
    """Failover attempts for this request: the key's own, else the setting."""
    record = getattr(request.state, "api_key", None)
    own = getattr(record, "failover_attempts", -1)
    if isinstance(own, int) and own >= 0:
        return own
    return _settings.get_int("failover_attempts")


def _lower_output(forward_body: dict, limit: int, reason: str, state) -> None:
    """Lower forward_body's max_tokens to `limit`, remembering why.

    The first reason that actually lowers the ceiling is the one recorded for
    the usage log: later caps can only lower it further, and the question a
    cut-off reply raises is "who first made this smaller than asked".
    """
    try:
        current = int(forward_body.get("max_tokens") or 0)
    except (TypeError, ValueError):
        return
    if limit <= 0 or not current or limit >= current:
        return
    forward_body["max_tokens"] = limit
    if not getattr(state, "usage_clamp_reason", ""):
        state.usage_clamp_reason = reason


def _estimate_request_tokens(messages: list, tools) -> int:
    """Estimated provider-side token count for a whole request: message text,
    the tool schemas, and per-message wire overhead.

    Two inputs the per-message chars//4 heuristic missed, both measured on
    live traffic: agent-framework clients ship ~19K chars of tool definitions
    on every turn (none of it inside message content), and code-dense text
    tokenizes nearer 3 chars/token than 4 - a repro against the live provider
    counted 136,975 tokens on 390K chars. Under-counting here is not a
    rounding footnote: it is how an ~89K-estimated turn reached the provider
    as ~115K real tokens plus a 16K output budget and died as a 400 against a
    131K window (the dashboard's failed-request count, 2026-10-03).
    """
    text_chars = sum(len(str(m.get("content", "") or "")) for m in messages)
    tool_chars = len(json.dumps(tools)) if tools else 0
    return (text_chars + tool_chars) // 3 + 4 * len(messages)


class _StreamUsageScanner:
    """Incrementally scans an OpenAI SSE byte stream (fed a copy of the raw
    chunks) to recover token usage without disturbing the forwarded bytes.

    OpenAI-compatible backends, when sent stream_options.include_usage, emit a
    final data chunk carrying a top-level `usage` block (with choices: []). We
    remember it. Providers that ignore the flag emit none, so we also accumulate
    streamed delta content length as an estimate fallback.
    """

    def __init__(self) -> None:
        self._buf = ""
        self.usage: dict | None = None
        # The last finish_reason the stream carried ("stop", "length", ...).
        self.finish_reason = ""
        self.completed = False
        self.provider_error = False
        self._content_len = 0
        # Tool calls arrive as fragments - a name in one delta, arguments split
        # across the next several - keyed by index. Accumulated here because the
        # forwarded bytes are never buffered, so this scanner is the only place a
        # streamed reply can be observed at all. Used by turn capture; harmless
        # (a few hundred bytes) when capture is off.
        self._calls: dict[int, dict] = {}
        # Full reply text, for the GBrain save-back (see _schedule_gbrain_save_back).
        # A second accumulator alongside _content_len rather than deriving one
        # from the other, because content_len exists for a cheap token estimate
        # and losing that cheap-path property to hold a growing string would be
        # a needless behavior change for callers that only want the count.
        self._content_parts: list[str] = []

    def feed(self, chunk: bytes) -> None:
        """Feed one raw network chunk. Parses only whole lines; a partial
        trailing line is retained until the rest arrives."""
        self._buf += chunk.decode("utf-8", errors="replace")
        # Keep the last (possibly partial) line in the buffer.
        *lines, self._buf = self._buf.split("\n")
        for line in lines:
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                self.completed = True
                continue
            if not payload:
                continue
            try:
                obj = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                self.provider_error |= bool(obj.get("error"))
                u = obj.get("usage")
                if isinstance(u, dict):
                    self.usage = u
                for choice in obj.get("choices") or []:
                    if isinstance(choice, dict):
                        self.completed |= choice.get("finish_reason") is not None
                        if isinstance(choice.get("finish_reason"), str):
                            self.finish_reason = choice["finish_reason"]
                        self.provider_error |= choice.get("finish_reason") == "error"
                        delta = choice.get("delta") or {}
                        piece = delta.get("content")
                        if isinstance(piece, str):
                            self._content_len += len(piece)
                            self._content_parts.append(piece)
                        for frag in delta.get("tool_calls") or []:
                            self._feed_call(frag)

    def _feed_call(self, frag: Any) -> None:
        """Merge one tool_call delta fragment into the call it belongs to."""
        if not isinstance(frag, dict):
            return
        fn = frag.get("function")
        if not isinstance(fn, dict):
            return
        try:
            idx = int(frag.get("index", 0))
        except (TypeError, ValueError):
            idx = 0
        slot = self._calls.setdefault(idx, {"name": "", "arguments": ""})
        if fn.get("name"):
            slot["name"] = str(fn["name"])
        if isinstance(fn.get("arguments"), str):
            slot["arguments"] += fn["arguments"]

    @property
    def content_len(self) -> int:
        """Characters of prose streamed (not stored anywhere - see capture.py)."""
        return self._content_len

    @property
    def content_text(self) -> str:
        """The full assembled reply text, for the GBrain save-back."""
        return "".join(self._content_parts)

    def tool_calls(self) -> list[dict]:
        """The reassembled calls, in index order and in the shape a non-streamed
        response would have used, so both paths capture the same thing."""
        return [
            {"function": self._calls[i]}
            for i in sorted(self._calls)
            if self._calls[i]["name"]
        ]

    def resolve(self, messages: list[dict]) -> tuple[dict, bool]:
        """Return (usage_block, tokens_estimated). Prefers the provider's real
        usage; otherwise estimates prompt tokens from the request messages and
        completion tokens from accumulated delta content."""
        if self.usage is not None:
            return self.usage, False
        prompt_tokens = sum(len(str(m.get("content", ""))) // 4 for m in messages)
        return (
            {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": max(0, self._content_len // 4),
            },
            True,
        )


# The two headings that separate "what the conversation was about" from "what is
# being asked now". Without them the classifier profiles the concatenation, and a
# change of subject inherits the previous topic's difficulty.
_CLASSIFY_CONTEXT_HEADING = (
    "# Earlier in this conversation (context only, do not profile this)"
)
_CLASSIFY_REQUEST_HEADING = "# The request to profile"
# Newest message cap for triage: ~4k tokens, a few seconds on the local model.
# Uncapped, 20-31k-token pastes timed out triage on 2026-12-08 and fell back to
# the keyword classifier, which over-profiles and routes to frontier models.
# ponytail: fixed head+tail cut; make it a UI setting if anyone needs to tune it.
_CLASSIFY_LAST_MAX_CHARS = 12_000


def _message_text(msg: dict) -> str:
    """A message's text, whether it came as a string or as OpenAI content parts."""
    content = msg.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def _extract_prompt(messages: list[dict]) -> str:
    """The last user message - what the request is literally asking for.

    This is the caller's own turn, used for GBrain retrieval and save-back where
    the point is the question itself. For routing, see _classify_text: the last
    turn alone is not enough to know how hard the *work* is.
    """
    for msg in reversed(messages):
        if msg.get("role") == "user":
            return _message_text(msg)
    return ""


def _classify_text(messages: list[dict]) -> str:
    """What the classifier profiles: the last user turn, plus earlier user turns
    back to a character budget.

    Profiling the last message alone is correct only for the first turn of a
    conversation. After that, an agentic session's user turns are routinely "you do
    it", "continue", "yes" - three words that profile as trivial general knowledge
    while the tens of thousands of tokens of implementation work they refer to are
    invisible. The router then hands the hardest turn of the session to the
    cheapest model in the catalog, which is how a request to write a database
    migration was profiled `general_knowledge @ surface` and answered by a local
    model that invented the migration and the command to run it.

    The context is **labelled** rather than concatenated, and that turned out to be
    the whole ballgame. Handed one undifferentiated blob, the triage model profiles
    all of it, so a genuine change of subject gets dragged back to the old topic -
    measured on this deployment's own triage model, "unrelated: what's the capital
    of France?" after a planning conversation profiled `general/trivial` alone and
    `coding/hard` when the conversation was merely prepended. Telling the model
    which part is the request restores it to `general/trivial`, 5/5, while the real
    work follow-up stays `coding/hard`, 5/5.

    User turns only. Including the assistant's replies would let the classifier
    grade the answer rather than the request, and its code blocks would assert a
    domain the user never asked for.

    Budgeted, because triage sits in front of every request and its latency is
    added to every reply - an unbounded conversation would put the whole history
    through a local 8B on every turn. The last message is included whole up to
    _CLASSIFY_LAST_MAX_CHARS (head and tail past that),
    and with no earlier turns to add the text is returned bare, so a first turn
    classifies byte-for-byte as it did before.
    """
    last = _extract_prompt(messages)
    if len(last) > _CLASSIFY_LAST_MAX_CHARS:
        # The ask sits at the start or end of a big paste, rarely the middle.
        half = _CLASSIFY_LAST_MAX_CHARS // 2
        last = f"{last[:half]}\n[…]\n{last[-half:]}"
    budget = max(0, _settings.get_int("classifier_context_chars"))
    if not last or not budget:
        return last
    earlier: list[str] = []
    skipped_last = False
    for msg in reversed(messages):
        if msg.get("role") != "user":
            continue
        if not skipped_last:
            skipped_last = True  # the one _extract_prompt already returned
            continue
        # Tail of each turn: when a turn has to be cut, its end is the part that
        # led to what came next.
        chunk = _message_text(msg)[-budget:]
        if not chunk:
            continue
        earlier.append(chunk)
        budget -= len(chunk)
        if budget <= 0:
            break
    if not earlier:
        return last
    earlier.reverse()
    return (
        f"{_CLASSIFY_CONTEXT_HEADING}\n"
        + "\n\n".join(earlier)
        + f"\n\n{_CLASSIFY_REQUEST_HEADING}\n{last}"
    )


def _ollama_base(cr) -> str:
    """OpenAI-compatible base URL for the stored ollama provider (or default)."""
    base_url = next(
        (
            p.base_url.rstrip("/")
            for p in cr.all_providers()
            if p.kind == "ollama" and p.base_url
        ),
        "http://localhost:11434",
    )
    return f"{base_url}/v1"


def _openrouter_key(cr) -> str:
    """API key for the stored openrouter provider, or "" if none configured."""
    return next(
        (p.api_key for p in cr.all_providers() if p.kind == "openrouter" and p.api_key),
        "",
    )


def _classifier_targets(cr) -> list[ClassifierTarget]:
    """Build the ordered classifier fallback chain from config + providers.

    1. Local Ollama model (fast, private, no rate limit) - primary.
    2. A free OpenRouter model - resilience backstop, only if a key is stored.
    Either step is skipped when its model is unset or its provider unavailable.
    """
    targets: list[ClassifierTarget] = []
    local = classifier_model()
    if local and not is_explicit_only(local):
        targets.append(
            ClassifierTarget(
                model=local, base_url=_ollama_base(cr), label="llm", ollama=True
            )
        )
    fallback = classifier_fallback_model()
    or_key = _openrouter_key(cr)
    if fallback and or_key and not is_explicit_only(fallback):
        targets.append(
            ClassifierTarget(
                model=fallback,
                base_url=_OPENROUTER_BASE,
                api_key=or_key,
                label="llm-free",
            )
        )
    return targets


def _refine_target(cr) -> ClassifierTarget | None:
    """The second-pass profiler, or None when it isn't available.

    Which model this is comes from helper_models.resolve(), so by default it is
    the cheapest model that clears frontier depth and honors a JSON schema rather
    than a name someone typed. Called lazily - only for a prompt that actually
    escalates - because resolving it reads the model catalog.

    Absent an available model or a provider to reach it through, the two-speed
    chain simply routes on the local triage profile: a degraded routing decision,
    never a failed request. That is why the HTTPException _resolve_provider raises
    is swallowed here - for a user request it is a fixable 422, but for an
    optional second opinion it is just a reason to skip.
    """
    choice = _helpers.resolve(_helpers.REFINE, cr)
    if choice is None:
        return None
    try:
        base_url, api_key, real_model = _resolve_provider(choice.model, cr)
    except HTTPException:
        return None
    return ClassifierTarget(
        model=real_model,
        base_url=base_url,
        api_key=api_key,
        label=_helpers.REFINE.label,
    )


def _bedrock_base(cr) -> tuple[str, str] | None:
    """Return (base_url, api_key) for the stored bedrock provider, or None.

    `/openai/v1` - not the bare `/v1` this used to send - because that's the
    path AWS's docs now document as the canonical OpenAI-compatible route on
    `bedrock-runtime` (a plain `/v1/chat/completions` shows up only as a
    legacy override in some SDK docs, never as the default). Unverified
    against a live account here (the stored bedrock provider's key is a
    placeholder), so re-check against a real account if requests start
    404ing instead of routing.
    """
    for p in cr.all_providers():
        if p.kind == "bedrock" and p.api_key:
            region = p.base_url.strip() or "us-east-1"
            return (
                f"https://bedrock-runtime.{region}.amazonaws.com/openai/v1",
                p.api_key,
            )
    return None


def _circuit_policy():
    from smart_ai_router.circuit_breaker import DEFAULTS

    return {
        name: (
            max(1, _settings.get_int(f"circuit_{name}_failures")),
            max(1, _settings.get_int(f"circuit_{name}_recovery_seconds")),
        )
        for name in DEFAULTS
    }


@proxy_router.get("/api/provider-circuits")
async def provider_circuit_status(request: Request):
    # Explicitly restricted even if the surrounding app's API policy changes.
    if getattr(request.state, "user", "") != "admin":
        raise HTTPException(403, "Admin access required")
    cr = request.app.state.capability_router
    return {
        "enabled": _settings.get_bool("provider_circuit_enabled"),
        "scope": "process",
        "providers": cr.provider_circuits.snapshot(_circuit_policy()),
    }


def _resolve_provider(model_value: str, cr) -> tuple[str, str, str]:
    """Return (base_url, api_key, real_model_id)."""
    if model_value.startswith("bedrock/"):
        real_model = model_value[len("bedrock/") :]
        bedrock = _bedrock_base(cr)
        if not bedrock:
            raise HTTPException(
                status_code=422, detail="No bedrock provider configured"
            )
        base_url, api_key = bedrock
        return base_url, api_key, real_model

    if model_value.startswith("openrouter/"):
        real_model = model_value[len("openrouter/") :]
        api_key = next(
            (
                p.api_key
                for p in cr.all_providers()
                if p.kind == "openrouter" and p.api_key
            ),
            "",
        )
        return _OPENROUTER_BASE, api_key, real_model

    if model_value.startswith("ollama/"):
        real_model = model_value[len("ollama/") :]
        base_url = next(
            (
                p.base_url.rstrip("/")
                for p in cr.all_providers()
                if p.kind == "ollama" and p.base_url
            ),
            "http://localhost:11434",
        )
        return f"{base_url}/v1", "", real_model

    # Unknown prefix - fall through to OpenRouter
    api_key = next(
        (p.api_key for p in cr.all_providers() if p.kind == "openrouter" and p.api_key),
        "",
    )
    if not api_key:
        raise HTTPException(
            status_code=422, detail=f"Cannot resolve provider for model {model_value!r}"
        )
    return _OPENROUTER_BASE, api_key, model_value


# Tool eligibility is separate from the prompt-specific competence bar.
def _orchestrator_capable(spec: ModelSpec) -> bool:
    """Provider-independent tool eligibility; selection applies loop-health floors."""
    # shortcut: unprobed models stay eligible; require positive evidence when coverage improves.
    return spec.tools and spec.tool_probe not in ("text", "unsupported")


def _canary_spec(cr) -> ModelSpec | None:
    """Optionally try a named challenger before the normal capable pool."""
    name = _settings.get_str("orchestrator_canary_model").strip()
    share = _settings.get_int("orchestrator_canary_percent")
    if not name or share <= 0:
        return None
    if share < 100 and random.random() * 100 >= share:
        return None
    return cr.get_model(name)


def _enforce_rate_limit(cr, request: Request) -> None:
    """Raise 429 if the authenticated key is over its request/token quota.

    No-op for admin/open requests (no key record). Uses the usage log as the
    counter, so a key with no limits configured is never queried.
    """
    record = getattr(request.state, "api_key", None)
    if record is None or not record.rl_window_s:
        return
    if not record.rl_max_req and not record.rl_max_tokens:
        return
    if getattr(record, "is_admin", False):
        # Every admin key logs as the one admin identity, so count only this
        # key's own rows: one tool's traffic must not use up another's limit.
        recent = [
            r
            for r in cr.recent_usage("admin", window_start_for(record))
            if r.key_prefix == record.key_prefix
        ]
    else:
        recent = cr.recent_usage(record.user, window_start_for(record))
    status = check_rate_limit(record, recent)
    if not status.allowed:
        raise HTTPException(
            status_code=429,
            detail=status.reason,
            headers={"Retry-After": str(status.retry_after_s)},
        )


def _request_scope(request: Request) -> ModelScope | None:
    """Per-user model scope for the authenticated key, or None if unrestricted.

    Admin/env keys and open (no-auth) requests carry no `api_key` record, so
    they are unscoped. A per-user key's scope is built from its stored
    `scope_models` JSON + `max_tier`.

    Anonymous visitors are the exception: their ceiling comes from the public
    access settings and the day's spend, not from a stored key, and it is never
    None - an anonymous request is always scoped.

    Self-issued keys are the same exception wearing a key. Their ceiling also has
    to move with the day's spend, so it can't live in the row; it is read live and
    *tightened onto* whatever the row already said, never loosening it.
    """
    if getattr(request.state, "is_anon", False):
        return _public.anon_scope(request.app.state.capability_router)
    record = getattr(request.state, "api_key", None)
    if record is None:
        return None
    scope = parse_scope(record.scope_models, record.max_tier)
    if _signup.is_signup_user(record.user):
        scope = scope.capped_at(
            _signup.tier_ceiling(request.app.state.capability_router, record.user)
        )
    return scope if scope.is_restricted else None


def _apply_cache_affinity(
    request: Request,
    cr,
    *,
    mode: str,
    decision,
    previous: str | None,
    est_tokens: int,
    candidates,
    pick,
    exclude: set[str],
):
    """Keep the model that answered this conversation's last turn, if it still fits.

    Returns the decision to route on: `decision` unchanged unless mode is 'on' and
    the previous model clears this turn's bar, is not resting or blocked, sits in
    the same pool, and costs at most cache_affinity_max_price_ratio times the new
    pick. Logs a cache_affinity trace event whenever it would keep the previous
    model, in shadow or on. Never raises: affinity is an optimization, not a gate.
    """
    if not previous or previous == decision.model:
        return decision
    try:
        if est_tokens < _settings.get_int("cache_affinity_min_tokens"):
            return decision
        if previous in exclude:
            return decision
        if candidates is not None and previous not in {s.value for s in candidates}:
            return decision
        prev_spec = cr.get_model(previous)
        new_spec = cr.get_model(decision.model)
        if prev_spec is None:
            return decision
        prev_price = float(getattr(prev_spec, "cost_input", 0.0) or 0.0)
        new_price = float(getattr(new_spec, "cost_input", 0.0) or 0.0)
        ratio = float(_settings.get("cache_affinity_max_price_ratio"))
        if not _affinity.should_keep(
            previous_price=prev_price, new_price=new_price, max_price_ratio=ratio
        ):
            return decision
        try:
            kept = pick(prev_spec, exclude)
        except RuntimeError:
            return decision
        if not kept.qualified or kept.model != previous:
            return decision
        trace_event(
            request,
            "cache_affinity",
            mode=mode,
            kept=mode == "on",
            previous_model=previous,
            pick_model=decision.model,
            previous_price_in=prev_price,
            pick_price_in=new_price,
            est_tokens=est_tokens,
        )
        return kept if mode == "on" else decision
    except Exception:  # noqa: BLE001 - never let affinity break routing
        return decision


def _retry_after_header(resp) -> str | None:
    """The provider's Retry-After, if it sent one. Test doubles have no headers."""
    headers = getattr(resp, "headers", None)
    try:
        return headers.get("retry-after") if headers is not None else None
    except Exception:  # noqa: BLE001 - a header we can't read is one we don't have
        return None


def _bump_shadow_cap() -> float | None:
    """The candidate max_requirement_bump to shadow-test, or None when off."""
    raw = _settings.get_str("shadow_max_requirement_bump").strip()
    if not raw:
        return None
    try:
        return clamp_bump(float(raw))
    except ValueError:
        return None


def _peak_bar(profile: PromptProfile, cap: float) -> float:
    return round(max(profile.requirements(max_bump=cap).values(), default=0.0), 4)


def _trace_bump_shadow(request: Request, cr, **kw) -> None:
    """Log what a candidate requirement-bump cap would have picked. Never raises.

    Same contract as routing_shadow: selection only, no second provider call, no
    prompt text, and the live decision is never touched. Prices are list $/1M so
    the summary script can estimate what the candidate would have cost.
    """
    try:
        fields = _bump_shadow_fields(cr, **kw)
    except Exception:  # noqa: BLE001 - diagnostics must never affect the response
        fields = {"mode": kw.get("mode"), "outcome": "comparison_failed"}
    if fields is not None:
        trace_event(request, "bump_cap_shadow", **fields)


def _bump_shadow_fields(
    cr,
    *,
    decision,
    profile: PromptProfile,
    candidate_cap: float,
    pick,
    mode: str,
    est_tokens: int,
) -> dict | None:
    """The bump_cap_shadow event fields, or None when the candidate is the live cap."""
    live_cap = max_bump_setting()
    if abs(candidate_cap - live_cap) < 1e-9:
        return None
    started = time.monotonic()
    try:
        candidate = pick()
        outcome = "compared"
    except RuntimeError:
        candidate, outcome = None, "no_candidate"
    fields = {
        "mode": mode,
        "outcome": outcome,
        "live_cap": live_cap,
        "candidate_cap": candidate_cap,
        "live_bar": _peak_bar(profile, live_cap),
        "candidate_bar": _peak_bar(profile, candidate_cap),
        "actual_model": decision.model,
        "actual_qualified": decision.qualified,
        "explored": decision.explored,
        "candidate_model": candidate.model if candidate else None,
        "candidate_qualified": candidate.qualified if candidate else None,
        "changed": bool(candidate) and candidate.model != decision.model,
        "est_tokens": est_tokens,
    }
    if fields["changed"]:
        try:
            specs = {
                s.value: s
                for s in cr.all_models()
                if s.value in (decision.model, candidate.model)
            }
            for key, model in (
                ("actual", decision.model),
                ("candidate", candidate.model),
            ):
                spec = specs.get(model)
                fields[f"{key}_input_per_m"] = spec.cost_input if spec else None
                fields[f"{key}_output_per_m"] = spec.cost_output if spec else None
        except Exception:  # noqa: BLE001 - prices are a convenience
            pass
    fields["comparison_ms"] = round((time.monotonic() - started) * 1000)
    return fields


def _cached_tokens(usage: dict | None) -> int:
    """Prompt tokens the provider served from its cache, 0 if it didn't say.

    Two spellings: OpenAI's `prompt_tokens_details.cached_tokens`, which is what
    OpenRouter normalizes to, and Anthropic's own `cache_read_input_tokens` in
    case a provider leaks it through an OpenAI-shaped reply. Reading both is a
    one-line hedge against the failure that would otherwise be silent - billing
    a cache read at full price looks exactly like caching not working.
    """
    u = usage or {}
    details = u.get("prompt_tokens_details")
    if isinstance(details, dict) and details.get("cached_tokens"):
        return int(details["cached_tokens"] or 0)
    return int(u.get("cache_read_input_tokens", 0) or 0)


def _billable_prompt(prompt_tokens: int, cached_tokens: int) -> int:
    """Prompt tokens priced at the full input rate, cache reads discounted.

    A cache read costs 10% of the input rate, so it can't be counted like a fresh
    token or the Usage page reports a bill nobody was sent.

    ponytail: a cache *write* costs 1.25× and the OpenAI usage shape doesn't
    separate it out, so a turn that writes is under-counted by a quarter of the
    written portion. Off in the harmless direction (the provider's own dashboard
    remains the source of truth), and fixable only when a provider reports writes.
    """
    if cached_tokens <= 0:
        return prompt_tokens
    fresh = max(0, prompt_tokens - cached_tokens)
    return fresh + int(cached_tokens * 0.1)


# A tool call written out as text instead of sent through the tool-call API:
# <function=Read>{...}, <tool_call>, Llama's <|python_tag|>, or a bare
# {"name": ..., "parameters": ...} object. Also the client's own prompt wrapper
# (Cursor's <user_query>) parroted back, which is what a model does when it
# announces a step and then fails to take it. The client can't execute any of
# these, so the turn is a stall even though the reply is long enough to look like
# prose.
_LEAKED_CALL = re.compile(
    r"<function=\w+|<\|?/?tool_call\|?>|<\|python_tag\|>|</?user_query>|call:\w+::\w+|"
    r'\{\s*"name"\s*:\s*"[^"]+"\s*,\s*"(?:parameters|arguments)"\s*:'
)


def _leaks_tool_call(content: str) -> bool:
    return bool(content) and _LEAKED_CALL.search(content) is not None


def _cost_usd(cr, routed_model: str, usage: dict | None) -> float | None:
    """Estimated price of a call from its token block, or None if it is unknown."""
    u = usage or {}
    try:
        prompt = int(u.get("prompt_tokens", 0) or 0)
        completion = int(u.get("completion_tokens", 0) or 0)
        if not (prompt or completion):
            return None
        return cr.cost_for(
            routed_model, _billable_prompt(prompt, _cached_tokens(u)), completion
        )
    except Exception:  # noqa: BLE001 - pricing lookup must not break a reply
        return None


class _CostStamper:
    """Adds `cost_usd` to the usage block of an SSE byte stream.

    Only whole lines are passed on, since a usage line can arrive in pieces; every
    other line goes out byte for byte.
    """

    def __init__(self, cr, routed_model: str) -> None:
        self._cr, self._model, self._buf = cr, routed_model, b""

    def feed(self, chunk: bytes) -> bytes:
        *lines, self._buf = (self._buf + chunk).split(b"\n")
        return b"".join(self._stamp(line) + b"\n" for line in lines)

    def flush(self) -> bytes:
        rest, self._buf = self._buf, b""
        return rest

    def _stamp(self, line: bytes) -> bytes:
        if not line.startswith(b"data:") or b'"usage"' not in line:
            return line
        try:
            obj = json.loads(line[5:])
            cost = _cost_usd(self._cr, self._model, obj["usage"])
            if cost is None:
                return line
            obj["usage"]["cost_usd"] = cost
        except (ValueError, KeyError, TypeError):
            return line
        end = b"\r" if line.endswith(b"\r") else b""
        return b"data: " + json.dumps(obj).encode() + end


def _log_usage(
    cr,
    request: Request,
    *,
    routed_model: str,
    domain: str,
    complexity: str,
    usage: dict | None,
    status: int,
    tokens_estimated: bool = False,
    profile: PromptProfile | None = None,
    classifier: str = "",
    started: float = 0.0,
    provider_attempt_ms: int = 0,
    tools_offered: bool = False,
    tool_calls: list | None = None,
    content: str = "",
    finish_reason: str = "",
) -> None:
    """Attribute a proxied request to its user in the usage log (best-effort).

    Never raises - usage accounting must not break a request that already
    succeeded. `usage` is an OpenAI-style token block: for non-streaming calls
    it's the provider's; for streams it's either the provider's trailing
    include_usage chunk or a locally estimated one (tokens_estimated=True).

    `profile` is the full prompt profile that chose the model, recorded alongside
    the lossy (domain, complexity) summary. It is what lets a later profiling
    change be judged against traffic that really happened - see
    profile_audit.py - so a routing change can be evaluated on its effect rather
    than on how its score diff reads.

    `classifier` is which profiler produced it, stored for the same reason it is
    reported in X-Classifier: the chain degrades silently, so the only way to
    notice that every request is being profiled by the keyword fallback is to
    count.

    `started` is a time.monotonic() stamp taken just before the provider call, so
    the recorded latency is the dispatch and nothing else. Passed in rather than
    measured here because for a stream the call isn't over until the last chunk
    lands, and this runs at that point - which is what makes
    completion_tokens/latency the model's real delivered throughput.

    `tools_offered` / `tool_calls` are the sample behind observed_tool_health. A
    stall is a turn that was handed tools and came back with neither a tool call nor
    nonempty text. Optional tools do not require another call; text length and
    token counts cannot establish semantic task completion. Recognized leaked
    tool-call text remains unexecutable and is still a stall.
    """
    if getattr(request.state, "responses_defer_usage", False) and status < 400:
        # The protocol adapter must validate output before accounting it as success.
        request.state.responses_usage = partial(
            _log_usage,
            cr,
            request,
            routed_model=routed_model,
            domain=domain,
            complexity=complexity,
            usage=usage,
            tokens_estimated=tokens_estimated,
            profile=profile,
            classifier=classifier,
            started=started,
            provider_attempt_ms=provider_attempt_ms,
            tools_offered=tools_offered,
            tool_calls=tool_calls,
            content=content,
            finish_reason=finish_reason,
        )
        return
    user = getattr(request.state, "user", "") or ""
    key_prefix = getattr(request.state, "key_prefix", "") or ""
    # No identity and no usage → nothing worth recording (e.g. open/no-auth mode).
    if not user and not key_prefix and not usage:
        return
    prompt_tokens = int((usage or {}).get("prompt_tokens", 0) or 0)
    completion_tokens = int((usage or {}).get("completion_tokens", 0) or 0)
    cached_tokens = _cached_tokens(usage)
    cost_usd = _cost_usd(cr, routed_model, usage) or 0.0
    if cached_tokens:
        # Also persisted as usage_log.cached_tokens; this line is the live view.
        print(
            f"[proxy] cache hit: {cached_tokens} of {prompt_tokens} prompt "
            f"tokens read at 10% on {routed_model}",
            file=sys.stderr,
            flush=True,
        )
    if tools_offered and not tool_calls and _leaks_tool_call(content):
        # Proof, not a statistic: it just wrote a call the client cannot run. Say
        # so now rather than waiting for the health average to sink - and keep the
        # text, which is this model's leak format.
        try:
            cr.set_tool_probe(routed_model, "text", content[-300:])
        except Exception:  # noqa: BLE001 - best-effort
            pass
    try:
        cr.record_usage(
            UsageRecord(
                user=user,
                key_prefix=key_prefix,
                routed_model=routed_model,
                requested_model=getattr(request.state, "requested_model", ""),
                escalated=getattr(request.state, "usage_escalated", False),
                explored=getattr(request.state, "usage_explored", False),
                domain=domain,
                complexity=complexity,
                modality=getattr(request.state, "usage_modality", "text"),
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=cost_usd,
                status=status,
                tokens_estimated=tokens_estimated,
                profile=profile.to_dict() if profile is not None else None,
                classifier=classifier,
                latency_ms=int((time.monotonic() - started) * 1000) if started else 0,
                provider_attempt_ms=provider_attempt_ms if 200 <= status < 300 else 0,
                cached_tokens=cached_tokens,
                tools_offered=tools_offered,
                tool_stalled=tools_offered
                and not tool_calls
                and (not content.strip() or _leaks_tool_call(content)),
                finish_reason=finish_reason,
                requested_max_tokens=int(
                    getattr(request.state, "usage_requested_max_tokens", 0) or 0
                ),
                sent_max_tokens=int(
                    getattr(request.state, "usage_sent_max_tokens", 0) or 0
                ),
                clamp_reason=getattr(request.state, "usage_clamp_reason", "") or "",
            )
        )
    except Exception:  # noqa: BLE001 — logging is best-effort
        pass


def _headers(api_key: str) -> dict[str, str]:
    h = {
        "Content-Type": "application/json",
        # Ask the upstream not to compress: the streaming path forwards raw
        # socket bytes verbatim (aiter_raw) for immediate token delivery, and
        # raw bytes must be uncompressed or the browser would see garbage.
        "Accept-Encoding": "identity",
        "HTTP-Referer": "https://github.com/smart-ai-router/smart-ai-router",
    }
    if api_key:
        h["Authorization"] = f"Bearer {api_key}"
    return h


# ── endpoints ─────────────────────────────────────────────────────────────────


@proxy_router.get("/v1/models")
def list_models(request: Request):
    """The model names a client may send - the routing modes, not the catalog.

    An editor that only speaks OpenAI (Cursor, Continue, Zed, aider) asks here
    before it will let you pick anything, and a 404 reads as a broken endpoint.
    But listing the catalog would be a lie: `model` in a completions body never
    selects a model, it is overwritten with the router's pick. So this lists
    exactly what a caller can decide - the modes, plus one `smart-<vendor>` per
    vendor present, since a pin the dropdown doesn't offer is a pin nobody finds.
    Derived from the catalog rather than hardcoded so syncing a new provider
    surfaces its vendors without a deploy. /api/models still serves the real
    catalog, with the capability flags and prices this shape has nowhere to put.
    """
    vendors = sorted(
        {
            v
            for s in request.app.state.capability_router.all_models()
            for v in _vendor_tokens(s)
        }
    )
    return {
        "object": "list",
        "data": [
            # created: a constant. OpenAI's typed clients require the field, and
            # a real timestamp would be invented — the modes ship with the code.
            {"id": name, "object": "model", "created": 0, "owned_by": "smart-ai-router"}
            for name in ["smart-auto", _ORCHESTRATOR_MARKERS[0]]
            + [f"smart-{v}" for v in vendors]
        ],
    }


def _enrich_with_gbrain_context(
    messages: list[dict[str, Any]], prompt_text: str, source_id: str = ""
) -> list[dict[str, Any]]:
    """
    Retrieve relevant context from GBrain and prepend it to the message list.

    This implements Retrieval-Augmented Generation (RAG) so every chat has access
    to the user's personal knowledge base. If GBrain is unavailable or retrieval
    fails, returns messages unchanged (best-effort, non-blocking).

    Args:
        messages: Incoming message list from the client
        prompt_text: Extracted last user message for context retrieval
        source_id: GBrain source to search - "" for the shared/default brain
            (admin, open-mode), a per-user slug otherwise. See
            gbrain_client.source_id_for_user(). A source with nothing written
            to it yet simply returns no results, same as an empty brain.

    Returns:
        Message list with GBrain context prepended as a system message
    """
    if not prompt_text or len(prompt_text) < 10:
        return messages  # Too short to search meaningfully

    try:
        gbrain = get_gbrain()
        results = gbrain.hybrid_query(
            prompt_text, limit=5, expand=True, source_id=source_id
        )

        if not results:
            return messages  # No context found

        # Format context chunks into a readable block
        context_chunks = [
            f"[{r.get('title', 'Untitled')}] {r.get('chunk_text', '')}"
            for r in results
            if r.get("chunk_text")
        ]

        if not context_chunks:
            return messages

        context_text = "\n\n".join(context_chunks)
        context_msg = {
            "role": "system",
            "content": f"## Relevant Context from Personal Knowledge:\n{context_text}",
        }

        print(
            f"[proxy] gbrain context: {len(results)} chunks, "
            f"{len(context_text)} chars"
            + (f", source={source_id}" if source_id else ""),
            file=sys.stderr,
            flush=True,
        )

        # Prepend context after any existing system messages
        enriched = list(messages)
        system_count = sum(1 for m in enriched if m.get("role") == "system")
        enriched.insert(system_count, context_msg)
        return enriched

    except Exception as e:
        print(
            f"[proxy] gbrain context retrieval failed: {e}", file=sys.stderr, flush=True
        )
        return messages  # Return unchanged on any error


def _schedule_gbrain_save_back(
    user: str, source_id: str, prompt_text: str, reply_text: str
) -> None:
    """Fire-and-forget: remember this Q&A exchange in the caller's GBrain source.

    Runs after the response has already been sent to the client - nothing here
    may affect the reply or its latency, so failures are logged and swallowed,
    never raised. `ensure_source` is called first because a per-user source
    doesn't exist until something writes to it, and `remember` does not
    auto-create one (verified against a live instance; see
    docs/gbrain-deployment.md). Skipped entirely for empty exchanges (nothing
    worth remembering) and for the shared/default source (`source_id == ""`):
    the admin/open-mode brain already holds curated project docs - see
    docs/gbrain-deployment.md - and auto-saving every chat turn into that same
    space would pollute retrieval for everyone sharing it, unlike a per-user
    source where the exchange only ever surfaces back to its own owner.
    """
    if not source_id or not prompt_text or not reply_text:
        return

    async def _run() -> None:
        try:
            gbrain = get_gbrain()
            await asyncio.to_thread(gbrain.ensure_source, source_id)
            title = prompt_text[:120]
            content = f"Q: {prompt_text}\n\nA: {reply_text}"
            await asyncio.to_thread(
                gbrain.remember,
                title,
                content,
                "chat-learnings",
                source_id,
                f"smart-ai-router chat ({user})" if user else "smart-ai-router chat",
            )
        except Exception as e:  # noqa: BLE001 - best-effort, never surfaces to the caller
            print(f"[proxy] gbrain save-back failed: {e}", file=sys.stderr, flush=True)

    asyncio.create_task(_run())


@proxy_router.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body: dict[str, Any] = await request.json()
    memory_mode = request.headers.get("X-Smart-Router-Memory", "on").strip().lower()
    if memory_mode not in {"on", "off"}:
        raise HTTPException(
            status_code=400, detail="X-Smart-Router-Memory must be on or off"
        )
    use_memory = memory_mode == "on"
    cr = request.app.state.capability_router

    messages = body.get("messages", [])
    stream = bool(body.get("stream", False))
    requested_model = str(body.get("model", ""))
    request.state.requested_model = requested_model
    is_orchestrator = any(m in requested_model for m in _ORCHESTRATOR_MARKERS)
    pool_pin = "" if is_orchestrator else _pool_pin(requested_model)

    routing_shadow = _settings.get_bool("routing_shadow")
    shadow = False
    if _settings.get_bool("operations_routing_shadow"):
        try:
            shadow = ops_shadow.matches(
                body,
                authenticated=bool(getattr(request.state, "user", ""))
                and not getattr(request.state, "is_anon", False),
                memory_off=not use_memory,
            )
        except (ValueError, TypeError, RecursionError):
            pass

    # Agent mode: the client asks the assistant to use the filesystem tools
    # (read/write/bash over its per-user workspace). Signaled by a non-standard
    # `agent` flag in the body; stripped before forwarding so providers never
    # see it. The flag is tri-state:
    #   True / False  - explicit opt-in / opt-out (honored as given)
    #   "auto" / absent - let the classifier decide (default)
    # Resolved to a concrete bool below, once prompt text and scope are known.
    agent_flag = body.pop("agent", "auto")

    # Expand any uploaded-file references (file-… ids) into inline content the
    # backend understands: images → base64 data: URIs, documents → their
    # server-extracted text. Owner-scoped, so a key can only attach its own
    # files. Done before classification/routing so document text informs the
    # classifier and image parts drive the vision decision below.
    user = getattr(request.state, "user", "") or ""
    try:
        messages = resolve_file_refs(
            messages, cr, user=user, is_admin=(user == "admin")
        )
    except FileRefError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    body = {**body, "messages": messages}

    # 1. Profile the prompt - which fields it needs and how deep into each (see
    # taxonomy.py). The two-speed LLM classifier is primary, escalating to a
    # stronger profiler only for consequential prompts; the deterministic keyword
    # classifier is the fallback whenever the LLM path is disabled or fails
    # (network error, timeout, malformed output). Profiling never blocks or fails
    # the request.
    prompt_text = _extract_prompt(messages)
    # What routes is the conversation's demand, not this turn's word count - see
    # _classify_text. GBrain keeps reading `prompt_text`, since retrieval and
    # save-back are about the question the user actually asked.
    classification_started = time.monotonic() if routing_shadow or shadow else None
    classify_text = _classify_text(messages)
    # A bare "continue"/"ok" re-uses the profile that routed the previous turn of
    # this conversation instead of paying for triage again - see profile_cache.py.
    use_profile_cache = _settings.get_bool("classifier_followup_cache")
    cache_client_tools = bool(body.get("tools"))
    cache_has_image = contains_image(messages)
    cached = (
        _profile_cache.lookup(
            user, messages, client_tools=cache_client_tools, has_image=cache_has_image
        )
        if use_profile_cache and prompt_text
        else None
    )
    if not prompt_text:
        profile = PromptProfile(domains=(DomainNeed("general_knowledge", "surface"),))
        classifier_used = "default"
    elif cached is not None:
        profile = cached.profile
        classifier_used = cached.classifier + _profile_cache.CACHE_LABEL_SUFFIX
    else:
        # Classification is billable work the user didn't ask for by name, so the
        # calls it makes are collected and logged as overhead rows against this
        # request's identity. Recorded after the fact rather than inside the
        # classifier so the classifier stays store-free - see overhead.py.
        with _overhead.collect() as overhead_calls:
            chain_result = await classify_profile_two_speed(
                classify_text,
                _classifier_targets(cr),
                # Passed unevaluated: resolving the refine model routes, and the
                # pass fires on a small minority of prompts. See
                # classify_profile_two_speed().
                lambda: _refine_target(cr),
                budget_seconds=_settings.get_int("classifier_budget_ms") / 1000,
            )
        _overhead.record(
            cr,
            overhead_calls,
            user=getattr(request.state, "user", "") or "",
            key_prefix=getattr(request.state, "key_prefix", "") or "",
        )
        if chain_result is not None:
            profile, classifier_used = chain_result
        else:
            profile = classify_profile(classify_text)
            classifier_used = "keyword"

    classification_ms = (
        round((time.monotonic() - classification_started) * 1000)
        if classification_started is not None
        else 0
    )
    # Remember LLM-produced profiles (fresh or reused) for the next turn. Keyword
    # and default profiles are not cached, so a transient classifier outage
    # doesn't pin the rest of the conversation to the fallback's cruder profile.
    if (
        use_profile_cache
        and prompt_text
        and classifier_used not in ("keyword", "default")
    ):
        _profile_cache.store(
            user,
            messages,
            profile,
            classifier_used,
            client_tools=cache_client_tools,
            has_image=cache_has_image,
        )

    # Legacy labels for the usage log, the X- headers, and the dashboard. Always
    # derived from the profile that actually routed, so the two can't disagree.
    domain, complexity = profile.legacy_labels()

    # Detect image content in any message (after file-ref resolution, so an
    # image attached by file id counts too).
    needs_vision = contains_image(messages)
    request.state.usage_modality = "image" if needs_vision else "text"

    # Enforce per-user quota before doing any routing/forwarding work.
    _enforce_rate_limit(cr, request)

    # Per-user model scope (None for admin/open requests).
    scope = _request_scope(request)

    # Capability guard: if the request needs vision but no reachable model
    # (within this key's scope) accepts images, fail clearly rather than
    # silently dropping the image and returning a confused answer. This is the
    # locked no-vision-model behavior - better than claudish's silent strip.
    if needs_vision and not cr.capabilities(scope=scope).vision:
        raise HTTPException(
            status_code=422,
            detail="This request includes an image, but no image-capable "
            "(vision) model is available for your key. Register a "
            "vision-capable model (via ollama or openrouter) or remove "
            "the image.",
        )

    # Resolve the tri-state agent flag into a concrete decision.
    #
    #   explicit True    → agent mode; hard-fail (422) if no tool-capable model,
    #                      because the caller asked for it and a silent downgrade
    #                      would be surprising.
    #   explicit False   → never agent mode.
    #   "auto" / absent  → enter agent mode only if the prompt is *actionable*
    #                      (wants a file produced / filesystem work), a
    #                      tool-capable model is in scope, AND the caller sent no
    #                      tools of its own. Otherwise fall back silently to
    #                      plain chat - auto must never lock a user out or
    #                      needlessly escalate a plain question.
    #
    # That last condition is the one that isn't obvious. A client that supplies
    # `tools` runs its own tool loop by definition - a coding agent (Claude Code
    # through claudish, Codex, anything speaking the OpenAI tool protocol) sends
    # its editor, shell and search tools expecting `tool_calls` back to execute
    # itself. Its prompts are maximally actionable, so "auto" fired on every one
    # of them and the router answered with a server-side filesystem loop over
    # *its own* workspace instead: the caller's tools were never called, its
    # sandbox was never touched, and the reply described work done somewhere the
    # user could not see. Nothing errored, which is what made it hard to spot.
    # Only an explicit `agent: true` overrides this, because then the caller has
    # asked for the router's loop by name.
    # Anonymous visitors never get agent mode, whatever they ask for. The tools
    # are read/write/bash over a workspace on the operator's own machine, so
    # this is the difference between a public chat page and a public shell. A
    # flat refusal (not a silent downgrade) so an explicit `agent: true` from a
    # stranger is never quietly answered as if it had worked.
    is_anon = getattr(request.state, "is_anon", False)
    # A self-issued key is a stranger who clicked a button, not someone the
    # operator decided to trust, so the same refusal applies - and here it is the
    # load-bearing one. Handing a public shell to anyone who can complete a POST
    # would be worse than anonymous chat, not better, because the key also works
    # from outside the browser.
    is_self_serve = _signup.is_signup_user(getattr(request.state, "user", "") or "")
    if (is_anon or is_self_serve) and agent_flag is True:
        raise HTTPException(
            status_code=403,
            detail=(
                "Agent (filesystem) mode is not available for anonymous use. "
                "Sign in with an API key to use it."
                if is_anon
                else "Agent (filesystem) mode is not available on a self-serve account. "
                "It needs an API key issued by this deployment's operator."
            ),
        )

    tools_available = cr.capabilities(scope=scope).tools
    agent_auto = isinstance(agent_flag, str) and agent_flag.lower() == "auto"
    if is_anon or is_self_serve:
        agent_mode = False  # settled above; auto must not re-enable it
    elif agent_flag is True:
        if not tools_available:
            raise HTTPException(
                status_code=422,
                detail="Agent (filesystem) mode needs a tool-capable model, but "
                "none is available for your key. Register a model that "
                "supports function calling (via ollama or openrouter).",
            )
        agent_mode = True
    elif agent_auto:
        client_brought_tools = bool(body.get("tools"))
        agent_mode = (
            not client_brought_tools
            and tools_available
            and (
                is_actionable(prompt_text)
                or (user == "admin" and _audio_followup(messages, prompt_text))
            )
        )
    else:
        agent_mode = False

    if agent_auto and agent_mode:
        print(
            f"[proxy] agent auto-detected for actionable prompt",
            file=sys.stderr,
            flush=True,
        )

    # 2. Route
    needs_tools = bool(body.get("tools")) or agent_mode
    # A caller asking for a json_schema reply needs a model that honors the
    # *schema*, not merely one that emits JSON. This is a routing constraint and
    # not a dropped param for the same reason vision is: a model that ignores the
    # schema answers the prompt in prose, the caller's parse finds nothing, and
    # nothing anywhere reports an error. Filtering the pick is the only place the
    # requirement can be met - see ModelSpec.structured_outputs.
    _rf = body.get("response_format")
    needs_structured = isinstance(_rf, dict) and _rf.get("type") == "json_schema"
    if getattr(request.state, "responses_api", False):
        needs_structured = needs_structured or any(
            t.get("function", {}).get("strict") is True for t in body.get("tools", [])
        )
    est_tokens = _estimate_request_tokens(messages, body.get("tools"))
    # Memory context is added after routing (see _enrich_with_gbrain_context), so
    # the pick has to leave room for it or a small window overflows - the reply
    # is then lowered to the room left, or the provider refuses it outright.
    route_est = est_tokens + (_gbrain_reserve() if use_memory else 0)
    # The output size this request is prepared to receive: what the caller named,
    # else this key's own default, never more than this key's ceiling. Routing
    # prefers models that can write that much (see router._select).
    key_record = getattr(request.state, "api_key", None)
    key_output_cap = max(0, int(getattr(key_record, "max_output_tokens", 0) or 0))
    key_output_default = max(0, int(getattr(key_record, "default_max_tokens", 0) or 0))
    requested_output = _requested_output(body)
    request.state.usage_requested_max_tokens = requested_output
    route_output = requested_output or key_output_default
    if key_output_cap and route_output:
        route_output = min(route_output, key_output_cap)

    exact_model = None
    if not is_orchestrator and not pool_pin and is_explicit_only(requested_model):
        named = requested_model.strip().lower()
        exact_model = next(
            (
                spec
                for spec in cr.all_models()
                if named == spec.value.lower()
                or (
                    spec.value.lower().startswith("openrouter/")
                    and named == spec.value.lower().removeprefix("openrouter/")
                )
            ),
            None,
        )
        if exact_model is None:
            raise HTTPException(
                status_code=422,
                detail="Unknown explicit model ID; use a catalog ID or a smart-<family> alias.",
            )
    explicit_family = bool(pool_pin and pool_pin in explicit_only_patterns())
    explicit_request = exact_model is not None or explicit_family

    # Reject-rate learning: did this turn re-ask the previous answer? Only for a
    # known caller whose model the router chose - an anonymous session or a named
    # model says nothing about how the pool picks. Store trouble never fails the
    # request; the outcome is lost, the reply is not.
    tracks = bool(user) and not is_anon and not explicit_request
    bucket = _rejects.bucket_of(profile)
    if tracks:
        # A cached profile carries the followup of the turn that stored it.
        from_cache = classifier_used.endswith(_profile_cache.CACHE_LABEL_SUFFIX)
        try:
            got = _rejects.tracker.resolve(
                user,
                messages,
                followup="new" if from_cache else profile.followup,
                cached=from_cache,
            )
            if got is not None:
                prev, outcome, source = got
                cr.record_turn_outcome(
                    user=user,
                    model=prev.model,
                    bucket=prev.bucket,
                    stakes=prev.stakes,
                    outcome=outcome,
                    source=source,
                    explored=prev.explored,
                )
        except Exception as exc:  # noqa: BLE001 - best-effort
            print(f"[proxy] turn outcome not recorded: {exc}", file=sys.stderr)
    if exact_model is not None:
        candidates = [exact_model]
    elif is_orchestrator:
        candidates = [s for s in cr.all_models() if _orchestrator_capable(s)]
        if not candidates:
            raise HTTPException(
                status_code=422,
                detail="Orchestrator mode requires a tool-capable model with no failed tool probe.",
            )
    elif pool_pin:
        # `smart-<vendor>` pins the vendor and nothing else: the profile still
        # picks *which* of that vendor's models, exactly as on the open pool.
        candidates = _pinned_pool(pool_pin, cr.all_models())
        if explicit_family:
            candidates = [s for s in candidates if pool_pin in s.value.lower()]
        if not candidates:
            raise HTTPException(
                status_code=422,
                detail=f"No model in the catalog matches '{pool_pin}'. Use "
                "smart-auto for every vendor, or see /v1/models for the "
                "names this deployment can pin.",
            )
    else:
        candidates = None

    # A scoped key that can reach none of the pool cannot use it. Checked against
    # the pool rather than after the pick, so the error names the real cause
    # instead of surfacing as a generic "no eligible model".
    if (
        candidates is not None
        and scope is not None
        and not any(scope.permits(s) for s in candidates)
    ):
        raise HTTPException(
            status_code=403,
            detail="Your key's scope does not permit any model in the "
            f"'{requested_model}' pool.",
        )

    route_kw = dict(
        needs_tools=needs_tools or is_orchestrator,
        needs_vision=needs_vision,
        needs_structured=needs_structured,
        est_tokens=route_est,
        requested_output=route_output,
        scope=scope,
        agent_mode=agent_mode or is_orchestrator,
    )
    if _settings.get_bool("reject_routing") and not explicit_request:
        since = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(
            days=_settings.get_int("reject_window_days")
        )
        try:
            route_kw["rejects"] = cr.reject_counts(bucket, since_ts=since.isoformat())
        except Exception as exc:  # noqa: BLE001 - route without them
            print(f"[proxy] reject counts unavailable: {exc}", file=sys.stderr)
    # A named challenger takes its share of orchestrator traffic - but only if it
    # would have been picked on the merits. Routed through the same select_from as
    # the pool, so scope, the tool/vision/structured requirements, the context
    # ceiling and the profile's own bar all apply unchanged: a canary that isn't
    # eligible (RuntimeError) or doesn't clear the bar (`qualified` false) loses
    # the turn to the normal pool instead of degrading it.
    canary = _canary_spec(cr) if is_orchestrator else None

    def _pick_canary(routing_profile: PromptProfile):
        if canary is not None:
            try:
                attempt = cr.select_from([canary], routing_profile, **route_kw)
            except RuntimeError:
                return None
            if attempt.qualified:
                return attempt
        return None

    decision = _pick_canary(profile)

    from smart_ai_router.circuit_breaker import (
        CircuitClient,
        CircuitUnavailable,
        provider_for,
    )

    circuits_enabled = _settings.get_bool("provider_circuit_enabled")
    circuit_policy = _circuit_policy()

    def circuit_exclusions():
        return (
            {
                spec.value
                for spec in cr.all_models()
                if cr.provider_circuits.blocked(
                    provider_for(spec.value),
                    circuit_policy[provider_for(spec.value)][1],
                )
            }
            if circuits_enabled
            else set()
        )

    if decision is not None and decision.model in circuit_exclusions():
        decision = None

    def dispatch_client(client):
        upstream = (
            CircuitClient(
                client,
                cr.provider_circuits,
                lambda: provider_for(routed_model),
                circuit_policy,
            )
            if circuits_enabled
            else client
        )
        trace = getattr(request.state, "request_trace", None)
        return TracedUpstream(upstream, trace, routed_model) if trace else upstream

    canary_used = decision is not None

    if explicit_request:
        route_kw["allow_explicit_only"] = True

    def _pick(
        exclude: set[str],
        *,
        apply_circuits: bool = True,
        routing_profile: PromptProfile = profile,
        explore: bool = False,
        max_bump: float | None = None,
    ):
        blocked = circuit_exclusions() if apply_circuits else set()
        kw = {
            **route_kw,
            "exclude": (exclude | blocked) or None,
            "explore": explore,
            "max_bump": max_bump,
        }
        return (
            cr.select(routing_profile, **kw)
            if candidates is None
            else cr.select_from(candidates, routing_profile, **kw)
        )

    # Models that have been failing lately sit out, so a broken one costs a single
    # slow request rather than one per request. If sitting them out leaves nothing
    # eligible, route as if they hadn't failed: a flaky answer beats a 422.
    cooling = cr.cooling_models(
        window_s=_settings.get_int("failure_cooldown_minutes") * 60, min_failures=2
    )

    def _pick_available(
        routing_profile: PromptProfile,
        *,
        explore: bool = False,
        max_bump: float | None = None,
    ):
        kw = dict(routing_profile=routing_profile, explore=explore, max_bump=max_bump)
        try:
            return _pick(cooling, **kw), cooling
        except RuntimeError:
            if not cooling:
                raise
            return _pick(set(), **kw), set()

    # Now and then try a cheaper, unproven model near the bar so it can earn a
    # record. Never on high stakes, a pinned vendor or named model, the canary's
    # turn, or for a caller whose outcome won't be tracked (nothing to learn).
    explore = (
        tracks
        and profile.stakes != "high"
        and not pool_pin
        and not canary_used
        and random.random() * 100 < _settings.get_int("explore_percent")
    )

    shadow_kind = (
        "orchestrator"
        if is_orchestrator
        else "pinned_pool"
        if pool_pin
        else "open_pool"
    )
    try:
        if decision is None:
            decision, _ = _pick_available(profile, explore=explore)
    except RuntimeError as exc:
        # Diagnose with the same pool/scope/capabilities but no circuit filter.
        # This is selection only: never dispatch to the blocked provider. An
        # unrelated outage must not make an invalid constrained request retryable.
        status = 422
        if circuits_enabled:
            try:
                _pick(set(), apply_circuits=False)
            except RuntimeError:
                pass
            else:
                status = 503
        if routing_shadow:
            trace_event(
                request,
                "routing_shadow",
                mode=shadow_kind,
                classifier=classifier_used,
                classification_ms=classification_ms,
                outcome="live_selection_failed",
            )
        raise HTTPException(status_code=status, detail=str(exc))
    affinity_mode = _affinity.mode(_settings.get_str("cache_affinity"))
    if (
        affinity_mode != "off"
        and not canary_used
        and not explicit_request
        and exact_model is None
        and not decision.explored
    ):
        decision = _apply_cache_affinity(
            request,
            cr,
            mode=affinity_mode,
            decision=decision,
            previous=_affinity.tracker.last_model(user, messages),
            est_tokens=est_tokens,
            candidates=candidates,
            pick=lambda spec, exclude: cr.select_from(
                [spec], profile, **{**route_kw, "exclude": exclude or None}
            ),
            exclude=cooling | circuit_exclusions(),
        )
    routed_model = decision.model
    request.state.routed_model = routed_model
    request.state.usage_explored = decision.explored
    trace_event(
        request,
        "model_selected",
        model=routed_model,
        classifier=classifier_used,
        stream=stream,
        agent=agent_mode,
    )

    if routing_shadow:
        started = time.monotonic()
        comparison = None
        try:
            # If the live request already used keywords (or the empty-prompt
            # default), replaying the same selector would add no information.
            if classifier_used in {"keyword", "default"}:
                comparison = decision
            else:
                keyword_profile = classify_profile(classify_text)
                comparison = _pick_canary(keyword_profile)
                if comparison is None or comparison.model in circuit_exclusions():
                    comparison, _ = _pick_available(keyword_profile)
            outcome = "compared"
        except RuntimeError:
            comparison = None
            outcome = "no_keyword_candidate"
        except Exception:  # diagnostics must never affect the response
            comparison = None
            outcome = "comparison_failed"
        trace_event(
            request,
            "routing_shadow",
            mode=shadow_kind,
            classifier=classifier_used,
            classification_ms=classification_ms,
            outcome=outcome,
            actual_model=routed_model,
            actual_qualified=decision.qualified,
            explored=decision.explored,
            keyword_model=comparison.model if comparison else None,
            keyword_qualified=comparison.qualified if comparison else None,
            comparison_ms=round((time.monotonic() - started) * 1000),
        )

    bump_shadow = _bump_shadow_cap()
    if bump_shadow is not None and not canary_used:
        _trace_bump_shadow(
            request,
            cr,
            decision=decision,
            profile=profile,
            candidate_cap=bump_shadow,
            pick=lambda: _pick_available(profile, max_bump=bump_shadow)[0],
            mode=shadow_kind,
            est_tokens=est_tokens,
        )

    if shadow:
        # Shadow never replaces decision, and dispatch/fallback use the usual profile.
        try:
            baseline, exclusions = _pick_available(ops_shadow.PROFILE)
            kw = {**route_kw, "exclude": exclusions | circuit_exclusions()}
            weighted = None
            evidence = ops_shadow.ranked_evidence(
                _settings.get_str("operations_shadow_evidence")
            )
            models = {spec.value: spec for spec in cr.all_models()} if evidence else {}
            for model, score in evidence:
                if model not in models:
                    continue
                try:
                    pick = cr.select_from([models[model]], ops_shadow.PROFILE, **kw)
                except RuntimeError:
                    continue
                if pick.qualified:
                    weighted = (model, round(score, 4))
                    break
            trace_event(
                request,
                "operations_routing_shadow",
                actual_model=routed_model,
                classification_ms=classification_ms,
                profile_model=baseline.model if baseline.qualified else None,
                weighted_model=weighted[0] if weighted else None,
                score=weighted[1] if weighted else None,
            )
        except Exception as exc:  # advisory only: never break the real request
            trace_event(
                request,
                "operations_routing_shadow_unavailable",
                error_kind=type(exc).__name__,
            )

    # Worker path escalated to Claude - no cheaper model cleared the quality bar.
    # Claude is the most expensive tier, so surface a note to the user.
    # A pinned request is excluded for the same reason orchestrator mode is: the
    # caller named the vendor, so "this cost you Claude money" is not news.
    claude_tier = not (is_orchestrator or pool_pin or explicit_request) and (
        "claude" in routed_model.lower()
    )

    # Nothing available cleared every bar this prompt sets, so the pick is the
    # closest miss rather than a qualified model. This is the case the old router
    # could not even detect, and the case the fabricated-regulatory-answer came
    # from: the honest move is to say so up front, not to answer confidently.
    # An explored pick sits under the bar on purpose; that is not an escalation.
    # Nor is a fallback whose only cause was the reject ceiling: the pick clears
    # every capability bar, so there is no gap to warn about.
    underqualified = (
        not decision.qualified and not decision.explored and bool(decision.shortfalls())
    )

    # Either condition earns the user a prepended caveat: one is about cost, the
    # other about how far to trust the answer.
    escalated = claude_tier or underqualified
    request.state.usage_escalated = escalated

    # …but only a *human* reader. A client that ships its own tool definitions is
    # a program driving a tool loop, and prose injected into the assistant turn
    # derails it - mid-loop it reads as the model's answer, and because it becomes
    # conversation history the client re-sends it on every later turn, so one note
    # is billed for the rest of the session. Orchestrator mode is always such a
    # client. The response headers still report the truth either way, which is
    # where a program should be reading it from.
    inject_note = escalated and not (
        is_orchestrator
        or bool(body.get("tools"))
        or getattr(request.state, "responses_api", False)
    )

    # 3. Resolve provider
    base_url, api_key, real_model = _resolve_provider(routed_model, cr)
    # The chosen model's spec, for its output ceiling. One store read, and only
    # this: everything else about the decision is already in `decision`.
    routed_spec = cr.get_model(routed_model)

    mode = "orchestrator" if is_orchestrator else profile.describe()
    if pool_pin:
        mode = f"[pin:{pool_pin} {len(candidates)}] {mode}"
    print(
        f"[proxy] {mode} ({classifier_used}) → {routed_model} (real: {real_model})"
        f"{' [CANARY]' if canary_used else ''}"
        f"{' [EXPLORE]' if decision.explored else ''}"
        f"{' [ESCALATED]' if claude_tier else ''}"
        f"{' [UNDERQUALIFIED]' if underqualified else ''}",
        file=sys.stderr,
        flush=True,
    )
    print(f"[proxy] why: {decision.explain()}", file=sys.stderr, flush=True)

    forward_body = {**body, "model": real_model}
    # The caller chose its params for a model it never saw; the pick may not take
    # them. Done before anything else touches the body so nothing downstream has
    # to reason about a param that isn't going to survive.
    dropped_params = _drop_unsupported(forward_body, routed_spec)
    if dropped_params:
        print(
            f"[proxy] dropped for {routed_model}: {', '.join(dropped_params)}",
            file=sys.stderr,
            flush=True,
        )
    # Tell the model what the chat page can render — but only when the caller *is*
    # the chat page, and only after classification, so the note never influences
    # the routing profile it isn't part of. Prepended rather than merged into an
    # existing system turn: the caller's own instructions stay verbatim, and a
    # later turn wins any disagreement, which is the right precedence for a note
    # about the display surface.
    # The date comes first and is not conditional on `tools`: an agent loop needs to
    # know what day it is as much as a chat reply does, and unlike the rendering note
    # it is a fact rather than a suggestion, so it is never noise.
    if _is_ui_client(request):
        notes = [_todays_date_note()]
        if not forward_body.get("tools"):
            notes.append(_rich_output_preamble())
        forward_body["messages"] = [
            {"role": "system", "content": n} for n in notes if n
        ] + list(forward_body.get("messages") or [])

    # Enrich with GBrain context (personal knowledge retrieval-augmented generation).
    # This injects relevant knowledge from the user's brain before routing to the LLM.
    # Best-effort; if retrieval fails, proceeds normally. Scoped to this caller's
    # own GBrain source - see source_id_for_user() - so one user's chats never
    # surface another's private knowledge.
    gbrain_source = source_id_for_user(user) if use_memory else ""
    if use_memory:
        forward_body["messages"] = _enrich_with_gbrain_context(
            forward_body.get("messages") or [], prompt_text, source_id=gbrain_source
        )

    # Search the web when the prompt turns on facts that move. Set on forward_body
    # before the agent branch reads it, so an agent round searches too.
    search_plugin = _web_search_plugin(profile, routed_model)
    if search_plugin:
        forward_body["plugins"] = search_plugin
    # Apply a generous output-token default when the caller omits one, so
    # reasoning models have budget for thinking + answer instead of truncating -
    # and a document-sized one when the profile says the answer is a document.
    if not forward_body.get("max_tokens"):
        if forward_body.get("max_completion_tokens") and requested_output:
            # Same ask in OpenAI's newer spelling: carry it over rather than
            # put our default beside it, which left the two disagreeing.
            forward_body["max_tokens"] = requested_output
        else:
            forward_body["max_tokens"] = _output_budget(
                profile, routed_spec, base_default=key_output_default
            )
    # A caller who *named* a max_tokens gets clamped to the pick's ceiling too:
    # `_output_budget` only clamps the number it computed itself, so a client
    # sizing its request for the model it thinks it's talking to could still ask
    # for more than the routed model can emit - which several providers reject
    # outright rather than truncate (see ModelSpec.max_output). 0 = the catalog
    # didn't say, so send it unclamped.
    model_ceiling = int(getattr(routed_spec, "max_output", 0) or 0)
    try:
        asked_output = int(forward_body["max_tokens"])
    except (TypeError, ValueError):
        # Not a number at all. Nothing to clamp, and inventing one would hide a
        # malformed body - leave it for the provider to reject.
        asked_output = 0
    if model_ceiling and asked_output:
        _lower_output(forward_body, model_ceiling, "model_ceiling", request.state)
    # Prompt + output must fit the context window too, and several providers
    # reject the sum rather than truncate. The route already guaranteed the
    # *injected* budget fits (router._select reserves it), so only a caller
    # who named a bigger one can still arrive here oversized - clamp that ask
    # to the room actually left. Estimated from the body as it will be sent -
    # system notes and GBrain context included, unlike the pre-routing
    # estimate the route saw - and applied to the value already in the body so
    # the model-ceiling clamp above is never undone by a wider window.
    if asked_output and routed_spec is not None:
        ctx_k = int(getattr(routed_spec, "ctx_k", 0) or 0)
        if ctx_k > 0:
            final_est = _estimate_request_tokens(
                forward_body.get("messages") or [], forward_body.get("tools")
            )
            # Same +10% error bar as the router's eligibility check - an
            # optimistic room here is the same provider 400 one door over.
            room = ctx_k * 1000 - final_est * 11 // 10
            if room < int(forward_body["max_tokens"] or 0):
                _lower_output(forward_body, max(1, room), "context", request.state)
    # Callers the operator never vetted - anonymous visitors and self-issued keys
    # - get a hard output ceiling, applied after the default and over anything they
    # asked for. This is what bounds the damage while the spend cap is blind: a
    # call's cost isn't known until it returns, so the protection has to be a limit
    # on how expensive one call can possibly be.
    output_cap = 0
    if is_anon:
        output_cap = _public.max_output_tokens()
    elif is_self_serve:
        output_cap = _signup.max_output_tokens()
    if output_cap:
        if not forward_body.get("max_tokens"):
            forward_body["max_tokens"] = output_cap
        _lower_output(forward_body, output_cap, "public_cap", request.state)
    # This key's own output ceiling, the operator's choice for this tool.
    if key_output_cap:
        if not forward_body.get("max_tokens"):
            forward_body["max_tokens"] = key_output_cap
        _lower_output(forward_body, key_output_cap, "key_cap", request.state)
    try:
        request.state.usage_sent_max_tokens = int(forward_body.get("max_tokens") or 0)
    except (TypeError, ValueError):
        request.state.usage_sent_max_tokens = 0
    # Last thing done to the body, because the breakpoints have to land on the
    # messages actually sent - including the system notes prepended above, which
    # sit at the front of the prefix and belong inside the cached region.
    cache_breakpoints = _inject_cache_breakpoints(
        forward_body, routed_model, est_tokens, loops=agent_mode
    )
    url = f"{base_url}/chat/completions"
    # Turn capture: a sampled copy of the operator's own tool-bearing turns, so a
    # candidate model can be judged on traffic that really happened rather than a
    # corpus written by hand. Decided once, here - the sampling coin is flipped
    # per request, not per code path - and only for requests that still carry
    # tools after _drop_unsupported, since a turn with no tools cannot exercise a
    # tool loop and would only put ordinary chat on disk. See capture.py.
    capture_lane = "orchestrator" if is_orchestrator else "worker"
    capture_this = bool(forward_body.get("tools")) and _capture.wanted(user)
    routing_headers = build_routing_headers(
        memory_mode=memory_mode,
        routed_model=routed_model,
        domain=domain,
        complexity=complexity,
        escalated=escalated,
        classifier_used=classifier_used,
        user=user,
        profile=profile,
        output_limit=forward_body.get("max_tokens") or 0,
        search_plugin_present=bool(search_plugin),
        dropped_params=dropped_params,
        cache_breakpoints=cache_breakpoints,
        routing_decision_explanation=decision.explain(),
        underqualified=underqualified,
        canary_used=canary_used,
        explored=decision.explored,
    )
    clamp_reason = getattr(request.state, "usage_clamp_reason", "") or ""
    if clamp_reason:
        # Say so when the router sent a smaller output ceiling than the caller
        # asked for. Without it a cut-off reply looks like the model's own
        # choice to stop, and the caller retries into the same wall.
        routing_headers["X-Output-Limit-Lowered"] = (
            f"{getattr(request.state, 'usage_requested_max_tokens', 0) or 0}"
            f"->{getattr(request.state, 'usage_sent_max_tokens', 0) or 0}"
            f" ({clamp_reason})"
        )

    if underqualified:
        _ESCALATION_NOTE = (
            f"> _[smart-ai-router] This request looks like **{profile.describe()}**, "
            f"and no available model clears that bar - {decision.explain()}. "
            f"It was sent to {routed_model}, the closest available. Treat "
            f"specifics (citations, standards, figures) as unverified._\n\n"
        )
    else:
        _ESCALATION_NOTE = (
            f"> _[smart-ai-router] This request looks like **{profile.describe()}**, "
            f"which exceeded the capability of every available lower-cost model, "
            f"so it was escalated to {routed_model} - the most capable (and most "
            f"expensive) tier. Escalation happens only when necessary._\n\n"
        )

    # Generous timeout: reasoning models can take minutes to first token.
    # connect short, read/write/pool long - the read budget covers slow
    # time-to-first-token and long generations.
    _timeout = httpx.Timeout(connect=10.0, read=600.0, write=60.0, pool=600.0)

    # Everything above is ours - classification, routing, body rewriting - and
    # none of it belongs in a figure meant to describe how fast the *model* is.
    # So the clock starts here, at the last line before any of the three dispatch
    # paths below.
    dispatch_started = time.monotonic()

    tried: set[str] = set()

    no_tokens = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def _observe_answer() -> None:
        """Remember who answered this turn, so the next one can judge it.

        Called only once a reply came back, and read late so a failover's model
        is the one remembered, not the one first picked.
        """
        try:
            _affinity.tracker.remember(user, messages, routed_model)
        except Exception:  # noqa: BLE001 - best-effort
            pass
        if not tracks:
            return
        try:
            _rejects.tracker.observe(
                user,
                messages,
                model=routed_model,
                bucket=bucket,
                stakes=profile.stakes,
                explored=bool(getattr(request.state, "usage_explored", False)),
            )
        except Exception as exc:  # noqa: BLE001 - best-effort
            print(f"[proxy] turn not observed: {exc}", file=sys.stderr)

    def _fail_over(
        status: int,
        detail: str,
        *,
        attempted: bool = True,
        retry_after: str | None = None,
    ) -> bool:
        """Record an attempted model failure, then re-point the request at the
        next-best model. False when failover is exhausted or off, in which case
        the caller reports the failure instead.

        Local circuit rejections use attempted=False: no model failure or cooldown.
        Only valid before any reply bytes have gone out — after that the client
        has half an answer and a different model can't finish it.
        """
        nonlocal routed_model, real_model, base_url, api_key, url, routed_spec
        failed = routed_model
        tried.add(failed)
        nxt = None
        if len(tried) <= _key_failover_attempts(request):
            try:
                nxt = _pick(cooling | tried, explore=False)
                # Resolved before anything is recorded or re-pointed: a model
                # with no usable provider is no failover, and the caller then
                # reports and logs the failure it already has.
                target = _resolve_provider(nxt.model, cr)
            except (RuntimeError, HTTPException):
                nxt = None
        try:
            if attempted:
                cr.record_model_failure(
                    failed,
                    status=status,
                    detail=detail,
                    user=user,
                    failed_over_to=nxt.model if nxt else "",
                    retry_after_s=_cooldown.parse_retry_after(retry_after),
                    key_prefix=getattr(request.state, "key_prefix", "") or "",
                )
        except Exception:  # noqa: BLE001 — recording is best-effort
            pass
        trace_event(
            request,
            "upstream_fallback",
            model=failed,
            status=status,
            next_model=nxt.model if nxt else None,
            attempted=attempted,
        )
        if nxt is None:
            return False
        if circuits_enabled:
            cr.provider_circuits.record_fallback(provider_for(failed))
        routed_model = nxt.model
        request.state.routed_model = routed_model
        request.state.usage_explored = False
        request.state.usage_escalated = (
            not nxt.qualified and bool(nxt.shortfalls())
        ) or (
            not (is_orchestrator or pool_pin or explicit_request)
            and "claude" in routed_model.lower()
        )
        base_url, api_key, real_model = target
        routed_spec = cr.get_model(routed_model)
        url = f"{base_url}/chat/completions"
        forward_body["model"] = real_model
        # The new pick may not take what the old one did, or emit as much.
        _drop_unsupported(forward_body, routed_spec)
        ceiling = int(getattr(routed_spec, "max_output", 0) or 0)
        if ceiling and forward_body.get("max_tokens"):
            _lower_output(forward_body, ceiling, "model_ceiling", request.state)
            request.state.usage_sent_max_tokens = int(forward_body["max_tokens"])
        return True

    # 4a. Agent mode: run the tool-calling loop server-side, executing the
    # filesystem tools against the caller's workspace and streaming tool
    # activity + the final answer back as SSE. The loop reuses this same
    # provider/keys via a non-streaming call_model closure.
    if agent_mode:

        async def _stream_model(req_body: dict) -> AsyncIterator[dict]:
            """Stream one model round from the provider, yielding each
            choices[0].delta dict. The agent loop passes content through live
            and reassembles tool calls from the fragments."""
            sent = False  # Never switch models after this round has emitted a delta.
            while True:
                fwd = {**req_body, "model": real_model, "stream": True}
                _drop_unsupported(fwd, routed_spec)
                if not fwd.get("max_tokens"):
                    fwd["max_tokens"] = _output_budget(
                        profile, routed_spec, base_default=key_output_default
                    )
                if key_output_cap:
                    fwd["max_tokens"] = min(int(fwd["max_tokens"]), key_output_cap)
                ceiling = int(getattr(routed_spec, "max_output", 0) or 0)
                if ceiling:
                    fwd["max_tokens"] = min(int(fwd["max_tokens"]), ceiling)
                try:
                    async with httpx.AsyncClient(timeout=_timeout) as client:
                        async with dispatch_client(client).stream(
                            "POST",
                            url,
                            headers=_headers(api_key),
                            json=fwd,
                        ) as resp:
                            if resp.status_code >= 400:
                                err = await resp.aread()
                                detail = err.decode(errors="replace")
                                if _fail_over(
                                    resp.status_code,
                                    detail,
                                    retry_after=_retry_after_header(resp),
                                ):
                                    continue
                                raise RuntimeError(
                                    f"provider {resp.status_code}: {detail[:500]}"
                                )
                            async for line in resp.aiter_lines():
                                line = line.strip()
                                if not line or not line.startswith("data:"):
                                    continue
                                payload = line[5:].strip()
                                if payload == "[DONE]":
                                    break
                                try:
                                    obj = json.loads(payload)
                                except json.JSONDecodeError:
                                    continue
                                choices = obj.get("choices") or []
                                if choices and isinstance(choices[0], dict):
                                    delta = choices[0].get("delta")
                                    if isinstance(delta, dict):
                                        sent = True
                                        yield delta
                            return
                except CircuitUnavailable as exc:
                    if not sent and _fail_over(503, str(exc), attempted=False):
                        continue
                    raise HTTPException(status_code=503, detail=str(exc)) from exc
                except httpx.RequestError as exc:
                    if not sent and _fail_over(502, str(exc) or type(exc).__name__):
                        continue
                    raise

        _log_usage(
            cr,
            request,
            routed_model=routed_model,
            domain=domain,
            complexity=complexity,
            usage=None,
            status=200,
            profile=profile,
            classifier=classifier_used,
            started=dispatch_started,
        )

        def _register_file(data: bytes, filename: str, mime: str) -> str:
            """Register an agent-created file in the Files API, owned by the
            caller, so it downloads from the chat and shows in the Files tab."""
            rec = cr.upload_file(
                data,
                filename=filename,
                mime=mime,
                purpose="assistants",
                user=user,
            )
            return rec.id

        async def _agent_generator() -> AsyncIterator[bytes]:
            failed = False
            yield b": smart-ai-router connected\n\n"
            if inject_note:
                yield f"data: {json.dumps({'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': _ESCALATION_NOTE}, 'finish_reason': None}]})}\n\n".encode()
            async for chunk in run_agent_loop(
                user=user,
                # forward_body, not the raw body: every round of the loop hits the
                # same routed model, so it needs the same param filtering, output
                # ceiling and system notes a single forwarded request gets. Seeding
                # from `body` here meant a dropped param came straight back.
                body=forward_body,
                tool_schemas=_agent_tool_schemas(user),
                stream_model=_stream_model,
                register_file=_register_file,
            ):
                # The loop reports a provider failure as an error frame and ends
                # normally; that turn was never answered, so it isn't observed.
                failed = failed or chunk.startswith(b'data: {"error"')
                yield chunk
            if not failed:
                _observe_answer()

        return StreamingResponse(
            _with_heartbeat(_agent_generator()),
            media_type="text/event-stream",
            headers={
                **routing_headers,
                "X-Agent": "true",
                "X-Agent-Auto": "true" if agent_auto else "false",
            },
        )

    # 4. Forward with async httpx
    if stream:
        # Ask OpenAI-compatible backends to emit a trailing usage chunk so
        # streamed requests can be token-accounted. Providers that ignore this
        # fall back to a local estimate (see _StreamUsageScanner).
        forward_body["stream_options"] = {"include_usage": True}

        async def _stream_generator() -> AsyncIterator[bytes]:
            # Emit an SSE comment immediately so the client sees the stream is
            # alive while we wait for the upstream provider's first token.
            yield b": smart-ai-router connected\n\n"
            scanner = _StreamUsageScanner()
            logged = False  # guard: log usage exactly once (drain or error)
            drained = False  # the reply arrived whole (see capture below)
            attempt_started = 0.0

            def _record(status: int) -> None:
                nonlocal logged
                if logged:
                    return
                logged = True
                # An error before any reply byte consumed nothing: the row
                # counts the request, with no tokens or cost.
                usage, estimated = (
                    (no_tokens, False)
                    if status >= 400 and not sent
                    else scanner.resolve(messages)
                )
                _log_usage(
                    cr,
                    request,
                    routed_model=routed_model,
                    domain=domain,
                    complexity=complexity,
                    usage=usage,
                    status=status,
                    tokens_estimated=estimated,
                    profile=profile,
                    classifier=classifier_used,
                    started=dispatch_started,
                    provider_attempt_ms=(
                        int((time.monotonic() - attempt_started) * 1000)
                        if drained and scanner.completed and not scanner.provider_error
                        else 0
                    ),
                    # Only a drained stream is a usable sample: a client that hung
                    # up mid-reply leaves a half-built tool call, which would read
                    # as a stall the model never committed. Same reason capture
                    # below requires it. Not a sample, so not counted at all.
                    tools_offered=drained and bool(forward_body.get("tools")),
                    tool_calls=scanner.tool_calls(),
                    content=scanner.content_text,
                    finish_reason=scanner.finish_reason,
                )
                # Only a whole reply is a usable reference: a client that
                # disconnected mid-stream leaves a half-built tool call, which
                # would read as malformed arguments when replayed.
                if capture_this and drained:
                    _capture.record(
                        lane=capture_lane,
                        routed_model=routed_model,
                        messages=forward_body.get("messages") or [],
                        tools=forward_body.get("tools"),
                        tool_calls=scanner.tool_calls(),
                        content_len=scanner.content_len,
                    )
                # Save this exchange back into the caller's own GBrain source -
                # only for a whole reply, same reasoning as capture above (a
                # partial answer isn't worth remembering as fact).
                if use_memory and drained and status < 400:
                    _schedule_gbrain_save_back(
                        user, gbrain_source, prompt_text, scanner.content_text
                    )

            sent = False  # a reply byte has gone out: too late to fail over
            try:
                while True:
                    attempt_started = time.monotonic()
                    try:
                        async with httpx.AsyncClient(timeout=_timeout) as client:
                            async with dispatch_client(client).stream(
                                "POST",
                                url,
                                headers=_headers(api_key),
                                json=forward_body,
                            ) as resp:
                                if resp.status_code >= 400:
                                    error = await resp.aread()
                                    detail = error.decode(errors="replace")
                                    if _fail_over(
                                        resp.status_code,
                                        detail,
                                        retry_after=_retry_after_header(resp),
                                    ):
                                        scanner = _StreamUsageScanner()
                                        continue
                                    # One usage row per request, not per attempt:
                                    # quotas count rows. Failed attempts are in
                                    # model_failures.
                                    _record(resp.status_code)
                                    trace_event(
                                        request, "stream_error", status=resp.status_code
                                    )
                                    yield _sse_error(detail, resp.status_code)
                                    return
                                # Prepend escalation note as a synthetic first delta chunk
                                if inject_note:
                                    note_chunk = {
                                        "choices": [
                                            {
                                                "index": 0,
                                                "delta": {
                                                    "role": "assistant",
                                                    "content": _ESCALATION_NOTE,
                                                },
                                                "finish_reason": None,
                                            }
                                        ],
                                    }
                                    yield f"data: {json.dumps(note_chunk)}\n\n".encode()
                                # Forward each network chunk the instant it arrives.
                                # aiter_bytes(4096) *buffers* until 4 KB accumulates
                                # before yielding, which stalls SSE token-by-token
                                # streaming into visible ~4 KB bursts ("a line every few
                                # seconds"). aiter_raw() hands us bytes as they land on
                                # the socket, so tokens reach the browser immediately. We
                                # forward each chunk verbatim and feed a copy to the
                                # scanner to recover the trailing usage block.
                                stamper = _CostStamper(cr, routed_model)
                                async for chunk in resp.aiter_raw():
                                    scanner.feed(chunk)
                                    if out := stamper.feed(chunk):
                                        sent = True
                                        yield out
                                if rest := stamper.flush():
                                    sent = True
                                    yield rest
                                drained = True
                                _observe_answer()
                                _record(resp.status_code)
                                return
                    except CircuitUnavailable as exc:
                        if not sent and _fail_over(503, str(exc), attempted=False):
                            continue
                        _record(503)
                        trace_event(request, "stream_error", status=503)
                        yield _sse_error(str(exc), 503)
                        return
                    except httpx.RequestError as exc:
                        if not sent and _fail_over(502, f"proxy upstream error: {exc}"):
                            scanner = _StreamUsageScanner()
                            continue
                        _record(502)
                        trace_event(request, "stream_error", status=502)
                        yield _sse_error(f"proxy upstream error: {exc}", 502)
                        return
            finally:
                # Client disconnect / cancellation mid-drain still records what
                # streamed (no-ops if _record already ran on drain/error).
                _record(200)

        return StreamingResponse(
            # Same keepalive treatment as agent mode: a slow time-to-first-token
            # on a reasoning model can otherwise leave the bubble silent long
            # enough to look like a hang.
            _with_heartbeat(_stream_generator()),
            media_type="text/event-stream",
            headers=routing_headers,
        )
    else:

        def _record_failure(status: int) -> None:
            """The one usage row for a request no model answered."""
            _log_usage(
                cr,
                request,
                routed_model=routed_model,
                domain=domain,
                complexity=complexity,
                usage=no_tokens,
                status=status,
                profile=profile,
                classifier=classifier_used,
                started=dispatch_started,
            )

        while True:
            attempt_started = time.monotonic()
            async with httpx.AsyncClient(timeout=_timeout) as client:
                try:
                    resp = await dispatch_client(client).post(
                        url,
                        headers=_headers(api_key),
                        json=forward_body,
                    )
                except CircuitUnavailable as exc:
                    if _fail_over(503, str(exc), attempted=False):
                        continue
                    _record_failure(503)
                    raise HTTPException(status_code=503, detail=str(exc)) from exc
                except httpx.RequestError as exc:
                    if _fail_over(502, f"Provider unreachable: {exc}"):
                        continue
                    _record_failure(502)
                    raise HTTPException(
                        status_code=502, detail=f"Provider unreachable: {exc}"
                    )

            if resp.status_code >= 400:
                # The detail goes back to the caller, but the caller is often a
                # program that drops it - and the router's own logs were silent on
                # exactly this line while six provider 400s went undiagnosable
                # (2026-10-03). _fail_over prints the body, so the server.err log
                # alone explains a failed dispatch.
                if _fail_over(
                    resp.status_code,
                    resp.text,
                    retry_after=_retry_after_header(resp),
                ):
                    continue
                _record_failure(resp.status_code)
                raise HTTPException(status_code=resp.status_code, detail=resp.text)
            break

        _observe_answer()
        data = resp.json()
        # Pulled out ahead of logging because the reply's tool calls are now part of
        # what gets recorded, not only part of what gets captured. `msg` is a
        # reference into `data`, so the note below still edits the response.
        msg: dict = {}
        if isinstance(data, dict):
            msg = ((data.get("choices") or [{}])[0] or {}).get("message") or {}
        if inject_note and msg:
            msg["content"] = _ESCALATION_NOTE + (msg.get("content") or "")
        _log_usage(
            cr,
            request,
            routed_model=routed_model,
            domain=domain,
            complexity=complexity,
            usage=data.get("usage") if isinstance(data, dict) else None,
            status=resp.status_code,
            profile=profile,
            classifier=classifier_used,
            started=dispatch_started,
            provider_attempt_ms=(
                int((time.monotonic() - attempt_started) * 1000)
                if msg and not data.get("error")
                else 0
            ),
            tools_offered=bool(forward_body.get("tools")),
            tool_calls=msg.get("tool_calls") or [],
            content=msg.get("content") or "",
            finish_reason=_finish_reason(data),
        )
        if isinstance(data, dict):
            if capture_this:
                _capture.record(
                    lane=capture_lane,
                    routed_model=routed_model,
                    messages=forward_body.get("messages") or [],
                    tools=forward_body.get("tools"),
                    tool_calls=msg.get("tool_calls") or [],
                    content_len=len(msg.get("content") or ""),
                )
            if use_memory:
                _schedule_gbrain_save_back(
                    user, gbrain_source, prompt_text, msg.get("content") or ""
                )
        if not request.state.usage_explored:  # failed over off the explored pick
            routing_headers.pop("X-Explore", None)
        if isinstance(data, dict) and isinstance(data.get("usage"), dict):
            cost = _cost_usd(cr, routed_model, data["usage"])
            if cost is not None:
                data["usage"]["cost_usd"] = cost
        return JSONResponse(content=data, headers=routing_headers)
