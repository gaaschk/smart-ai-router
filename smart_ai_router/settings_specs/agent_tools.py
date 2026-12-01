"""Agent tool–related SettingSpec definitions."""

from __future__ import annotations

from smart_ai_router.settings import SettingSpec, _reject_negative

_DEFAULT_EMPTY_ANSWER_NOTE = (
    "_[no answer returned — the model produced no output. This usually means "
    "the output token budget was exhausted (often by a reasoning model's "
    "thinking tokens). Try again, or raise max_tokens.]_"
)


# Accepts 1–32 rounds. 0 or negatives are nonsensical (the loop must run at
# least once) and >32 grows cost/exploit surface with no real upside.
def _agent_rounds_range(value: str) -> None:
    try:
        v = int(value)
    except ValueError:
        raise ValueError("expects an integer") from None
    if not 1 <= v <= 32:
        raise ValueError("must be between 1 and 32")


SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="bash_timeout_s",
        env="SMART_ROUTER_BASH_TIMEOUT_S",
        type="int",
        default=30,
        label="Bash tool timeout (s)",
        group="Agent tools",
        help="Wall-clock limit for a single sandboxed bash command.",
    ),
    SettingSpec(
        key="enable_bash",
        env="SMART_ROUTER_ENABLE_BASH",
        type="bool",
        default=False,
        label="Enable sandboxed bash tool",
        group="Agent tools",
        help=(
            "Allow agent mode to execute shell commands in the sandbox. "
            "Security-sensitive: this turns on code execution."
        ),
        sensitive=True,
    ),
    SettingSpec(
        key="agent_max_rounds",
        env="SMART_ROUTER_AGENT_MAX_ROUNDS",
        type="int",
        default=12,
        label="Agent tool-call max rounds",
        group="Agent tools",
        help=(
            "Hard ceiling on how many tool-call rounds a single request can "
            "execute. Generous enough for real multi-step tasks, low enough to "
            "bound cost and stop runaway loops."
        ),
        validate=_agent_rounds_range,
    ),
    SettingSpec(
        key="agent_empty_answer_note",
        env="SMART_ROUTER_AGENT_EMPTY_ANSWER_NOTE",
        type="str",
        default=_DEFAULT_EMPTY_ANSWER_NOTE,
        label="Agent empty-answer note",
        group="Agent tools",
        help=(
            "What to show when an agent round returns neither tool calls nor "
            "text. A blank bubble is indistinguishable from a crashed stream, "
            "so we always emit something; this is that something. Leave blank to "
            "use the built-in default."
        ),
    ),
)
