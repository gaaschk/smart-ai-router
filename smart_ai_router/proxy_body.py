"""Helper utilities extracted from api.proxy for body parameter handling,
output budgeting, prompt caching, etc.  This file exists so those helpers can
be imported by routes other than api.proxy without introducing a giant import
cycle, and so unit tests can target them directly.

Only pure helpers live here – nothing that reaches into request objects or the
CapabilitityRouter.  All functions remain **private-ish** (prefixed with an
underscore) because the public surface area of smart-ai-router is still the
proxy endpoints; these helpers are an internal implementation detail.
"""
from __future__ import annotations

from typing import Any

from smart_ai_router import settings as _settings
from smart_ai_router.taxonomy import PromptProfile

# ───────────────────────────────────────────────────────────────────────────────
# Output-token budgeting
# ───────────────────────────────────────────────────────────────────────────────

def _default_max_tokens() -> int:  # copied verbatim from api.proxy
    """Return the operator-configured default max_tokens floor (always ≥ 1)."""
    return max(1, _settings.get_int("default_max_tokens"))


def _output_budget(profile: PromptProfile | None, spec=None) -> int:
    """Compute the generous `max_tokens` value for a request that omitted it.

    Logic is unchanged – only migrated out of api.proxy so it can be reused by
    voice_routes.py (and future endpoints) without grabbing half of proxy.py in
    an import cycle.
    """
    base = _default_max_tokens()
    want = base
    if profile is not None and profile.is_long_form():  # type: ignore[attr-defined]
        want = max(base, _settings.get_int("long_form_max_tokens"))
    limit = int(getattr(spec, "max_output", 0) or 0)
    if limit > 0:
        want = min(want, limit)
    return max(1, want)

# ───────────────────────────────────────────────────────────────────────────────
# Request-body parameter filtering (reasoning knobs) – unchanged behaviour
# ───────────────────────────────────────────────────────────────────────────────

# Thinking knobs a client might send.  Keep list here so api.proxy can import it
_REASONING_PARAMS = (
    "reasoning",
    "reasoning_effort",
    "include_reasoning",
    "thinking",
)


def _drop_unsupported(forward_body: dict, spec) -> list[str]:
    """Strip parameters the routed model cannot honour.  Returns names dropped."""
    # The model advertises a `reasoning` capability flag.  Unknown/None ⇒ no.
    if getattr(spec, "reasoning", False):
        return []
    dropped = [p for p in _REASONING_PARAMS if p in forward_body]
    for p in dropped:
        forward_body.pop(p)
    return dropped

# ───────────────────────────────────────────────────────────────────────────────
# Prompt-caching helpers (Claude prompt cache via cache_control)
# ───────────────────────────────────────────────────────────────────────────────

_CACHE_MIN_TOKENS = 2048  # duplicated constant – see original comment in proxy


def _supports_cache_control(routed_model: str) -> bool:
    """Whether explicit cache breakpoints are honoured for *routed_model*."""
    m = routed_model.lower()
    return m.startswith("openrouter/") and "claude" in m


def _cache_marked(msg: dict) -> dict | None:  # noqa: PLR0911 – straight copy
    """Return *msg* with a cache breakpoint attached, or None if no content."""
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
                blocks[i] = {
                    **block,
                    "cache_control": {"type": "ephemeral"},
                }
                return {**msg, "content": blocks}
    return None


def _inject_cache_breakpoints(
    forward_body: dict,
    routed_model: str,
    est_tokens: int,
    *,
    loops: bool = False,
) -> int:
    """Mark stable prompt prefix as cacheable.  Returns number of breakpoints set."""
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
        for b in (
            m.get("content") if isinstance(m.get("content"), list) else []
        )
    ):
        return 0

    marked: set[int] = set()
    system_i = max((i for i, m in enumerate(msgs) if m.get("role") == "system"), default=-1)
    if system_i >= 0:
        stamped = _cache_marked(msgs[system_i])
        if stamped is not None:
            msgs[system_i] = stamped
            marked.add(system_i)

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
