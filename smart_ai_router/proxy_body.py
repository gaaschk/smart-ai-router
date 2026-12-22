"""Shared output-budget, parameter-filtering, and prompt-caching helpers."""

from smart_ai_router import settings as _settings


def _default_max_tokens() -> int:
    return max(1, _settings.get_int("default_max_tokens"))


def _output_budget(profile, spec=None, base_default: int = 0) -> int:
    """Output ceiling for a caller who didn't name one, given what they asked for.

    One number cannot serve both "what's the capital of France" and "write me a
    short story". Sized for the first, the second comes back a paragraph long and
    cut mid-sentence; sized for the second, every trivial question carries a
    budget it will never use - which costs nothing directly, since billing follows
    the tokens actually written, but on a reasoning model an oversized budget is an
    invitation to think for a while.

    So the prompt profile decides. It already knows the answer is a document (see
    `PromptProfile.is_long_form`), and it knew it *before* this function existed -
    the information was there and simply wasn't being used. Never lowers the
    ordinary default: an operator who raised that meant it.

    Then the model's own ceiling clamps whatever we arrived at, because asking for
    more than a model can emit is not a harmless overshoot - several providers
    reject the call, which turns a long answer into no answer at all. Output limits
    on the live catalog run from 2048 to 1.8M, so this is the difference between a
    generous setting and a broken one. `max_output == 0` means the catalog didn't
    say; we send the budget unclamped, which is right for local models (Ollama
    treats max_tokens as num_predict and just stops).
    """
    # A key's own default (ApiKey.default_max_tokens) replaces the setting for
    # that key's requests; 0 means it set none.
    base = base_default if base_default > 0 else _default_max_tokens()
    want = base
    if profile is not None and profile.is_long_form():
        want = max(base, _settings.get_int("long_form_max_tokens"))
    limit = int(getattr(spec, "max_output", 0) or 0)
    if limit > 0:
        want = min(want, limit)
    return max(1, want)


# Thinking knobs, in every spelling a client might use: OpenAI's
# `reasoning_effort`, OpenRouter's `reasoning` config object and its legacy
# `include_reasoning` bool, and Anthropic's `thinking` (which is what a
# translation layer in front of the router forwards).
_REASONING_PARAMS = ("reasoning", "reasoning_effort", "include_reasoning", "thinking")


def _drop_unsupported(forward_body: dict, spec) -> list[str]:
    """Remove params the *routed* model can't take. Returns what was removed.

    The caller names a model class ("smart-worker") and never learns which model
    answered, so every model-specific knob in its body is a guess about a pick it
    can't see - and a wrong guess is not ignored, it is a provider 400 that turns
    a routed request into no answer at all:

        reasoning_effort + a coding prompt → ollama/qwen3-coder:30b
        → 400 '"qwen3-coder:30b" does not support thinking'

    Only the flags the catalog actually tracks can be filtered honestly, so this
    is deliberately narrow - a knob we have no capability bit for is left alone
    rather than guessed at. An unknown spec (`None`) is treated as incapable:
    dropping a preference degrades the answer, a 400 removes it.
    """
    if getattr(spec, "reasoning", False):
        return []
    dropped = [p for p in _REASONING_PARAMS if p in forward_body]
    for p in dropped:
        forward_body.pop(p)
    return dropped


# ── prompt caching ────────────────────────────────────────────────────────────
# The single largest cost lever this router has, and for a long time the one it
# wasn't pulling. Measured from the live usage log: 92% of lifetime spend was one
# five-minute coding session - 52 requests, median 69,571 prompt tokens each,
# every one of them re-sending the same growing prefix, `cached_tokens: 0`
# throughout. Routing had nothing left to give there (the pick was already Haiku,
# the cheapest Claude), so the money was never in *which* model answered. It was
# in being billed full price for the same 60k tokens 52 times.
#
# Anthropic caches only what you mark; OpenRouter passes `cache_control` through
# to it. A client that sets its own breakpoints loses them to the Anthropic→OpenAI
# translation layer in front of the router (LiteLLM strips every one), so by the
# time a body arrives here the intent is gone and no client can restore it. The
# router is the last place that can.

# Minimum prompt Anthropic will cache at all: 1024 tokens on Sonnet/Opus, 2048 on
# Haiku. Below it a breakpoint is ignored rather than an error, so this guard is
# about not writing pointless markers - and it takes the larger number because
# cheapest-qualified-wins routes to Haiku often.
_CACHE_MIN_TOKENS = 2048


def _supports_cache_control(routed_model: str) -> bool:
    """Whether an explicit cache breakpoint does anything for this model.

    Claude is the family that *requires* one: OpenAI, Grok and DeepSeek cache long
    prefixes automatically on OpenRouter, and Ollama has no prompt cache to mark.
    So the set of models a breakpoint helps is exactly the Claude family - which
    its id names precisely.

    OpenRouter only. Bedrock also serves Claude and also has prompt caching, but
    AWS's OpenAI-compatible Chat Completions docs never mention `cache_control`
    or `cachePoint` - those only appear under the native Converse API
    (`cachePoint`, a standalone content block) and the native Anthropic
    Messages/InvokeModel API (`cache_control`, inside a content block). Nothing
    suggests the OpenAI-shaped body this proxy sends passes it through, so this
    stays Bedrock-excluded - the same call as `structured_outputs` in sync.py,
    where the safe direction is to not claim a capability rather than to trust
    one. Not live-tested against a real Bedrock account (only doc research);
    revisit if that ever becomes possible.

    ponytail: an id substring, not a stored capability. The honest signal is
    OpenRouter's per-model `pricing.input_cache_read`, which sync doesn't keep -
    add a column when a second family needs explicit breakpoints.
    """
    m = routed_model.lower()
    return m.startswith("openrouter/") and "claude" in m


def _cache_marked(msg: dict) -> dict | None:
    """`msg` with a cache breakpoint on its last content block, or None if it has
    no content to hang one on (an assistant turn that is nothing but tool_calls).

    Copies rather than mutating: these dicts come straight from the request body
    and are shared with it.
    """
    content = msg.get("content")
    if isinstance(content, str):
        if not content.strip():
            return None
        return {
            **msg,
            "content": [
                {
                    "type": "text",
                    "text": content,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
        }
    if isinstance(content, list):
        for i in range(len(content) - 1, -1, -1):
            block = content[i]
            if isinstance(block, dict) and block.get("type"):
                blocks = list(content)
                blocks[i] = {**block, "cache_control": {"type": "ephemeral"}}
                return {**msg, "content": blocks}
    return None


def _inject_cache_breakpoints(
    forward_body: dict, routed_model: str, est_tokens: int, *, loops: bool = False
) -> int:
    """Mark this request's stable prefix as cacheable. Returns breakpoints set.

    Two of them, which is the standard shape for a growing conversation:

    1. **End of the system block.** Anthropic's cache prefix is ordered
       tools → system → messages, so a breakpoint here also covers the tool
       definitions - which is where the tokens actually are. (Measured on a real
       Claude Code request: 146,296 of 153,507 bytes were tool schemas, ~40k
       tokens, against ~1.9k tokens of conversation.) That matters because a
       breakpoint on `tools` itself isn't expressible in the OpenAI wire shape,
       and this makes one unnecessary.
    2. **End of the history.** Rolling: what this turn writes, the next turn
       reads, since each turn's prefix contains the last one's.

    Three guards, each of which is a way injecting could *cost* money or break:

    - Second turn onward only. A cache write is billed at 1.25×, a read at 0.10×,
      so a marker nobody comes back to read is a 25% surcharge. An assistant turn
      in the history is proof the client re-sends its prefix, which is the thing
      that makes a write pay for itself. `loops=True` is the same proof arrived at
      differently: agent mode re-sends the whole prefix on every round of its tool
      loop, so even a first turn is guaranteed to read back what it writes - and
      that loop is precisely the traffic shape the burst was made of.
    - Above `_CACHE_MIN_TOKENS`, below which Anthropic ignores the marker anyway.
      `est_tokens` counts messages only, so tools are excluded and the estimate
      errs low - the guard is conservative in the harmless direction.
    - Never over a caller that set its own breakpoints. It knows its prefix better
      than this heuristic does; the only reason to guess is that its intent
      usually doesn't survive translation.
    """
    if not _settings.get_bool("prompt_caching"):
        return 0
    if not _supports_cache_control(routed_model) or est_tokens < _CACHE_MIN_TOKENS:
        return 0
    msgs = list(forward_body.get("messages") or [])
    if not loops and not any(m.get("role") == "assistant" for m in msgs):
        return 0
    if any(
        isinstance(b, dict) and "cache_control" in b
        for m in msgs
        for b in (m.get("content") if isinstance(m.get("content"), list) else [])
    ):
        return 0

    marked: set[int] = set()
    system_i = max(
        (i for i, m in enumerate(msgs) if m.get("role") == "system"), default=-1
    )
    if system_i >= 0:
        stamped = _cache_marked(msgs[system_i])
        if stamped is not None:
            msgs[system_i] = stamped
            marked.add(system_i)
    # Backwards, because the final message can be an assistant turn carrying only
    # tool_calls - nothing to mark, but the turn before it will have content.
    for i in range(len(msgs) - 1, -1, -1):
        if i in marked:
            break
        stamped = _cache_marked(msgs[i])
        if stamped is not None:
            msgs[i] = stamped
            marked.add(i)
            break

    if marked:
        forward_body["messages"] = msgs
    return len(marked)
