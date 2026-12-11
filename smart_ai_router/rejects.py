"""Reject-rate detection: a reject is the user re-asking after an answer.

TurnTracker remembers the last answered turn of each conversation (in memory,
keyed like profile_cache) so the next request can say how the previous one went.
"""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

from smart_ai_router.profile_cache import _key, _user_turns
from smart_ai_router.taxonomy import PromptProfile

_MAX_ENTRIES = 2048
# A resend this long after the answer is a new visit, not an impatient retry.
_REGENERATE_WINDOW_S = 600
# Past this, a pending turn says nothing about the next one: drop it.
_MAX_AGE_S = 24 * 3600

# Anchored: the phrase must start the turn, so "why didn't work-stealing scale"
# is not a correction.
_CORRECTION_RE = re.compile(
    r"^\s*(?:that['’]?s wrong|that is wrong|didn['’]?t work|doesn['’]?t work|still broken|"
    r"still not working|try again|not what i asked|that['’]?s not right)(?![-\w])",
    re.IGNORECASE,
)


def bucket_of(profile: PromptProfile) -> str:
    if not profile.domains:
        return "general_knowledge@surface"
    return f"{profile.primary_field()}@{profile.domains[0].depth}"


def is_correction(text: str) -> bool:
    return bool(_CORRECTION_RE.match(text))


@dataclass(frozen=True)
class PendingTurn:
    model: str
    bucket: str
    stakes: str
    at: float  # tracker clock (monotonic) when the answer was observed
    explored: bool = False  # the answer came from an explored pick


class TurnTracker:
    def __init__(self, cap: int = _MAX_ENTRIES, clock=time.monotonic) -> None:
        self._cap = cap
        self._clock = clock
        self._lock = threading.Lock()
        self._data: OrderedDict[str, PendingTurn] = OrderedDict()

    def resolve(
        self, user: str, messages: list[dict], *, followup: str, cached: bool
    ) -> tuple[PendingTurn, str, str] | None:
        """Outcome of the previous answered turn, consuming it; None if unknown."""
        if not messages or messages[-1].get("role") != "user":
            return None  # a tool-loop round, not a new user turn
        if len(messages) >= 2 and messages[-2].get("role") == "tool":
            return None  # a real new turn follows an assistant message
        turns = _user_turns(messages)
        if not turns:
            return None
        now = self._clock()
        with self._lock:
            same = self._data.pop(_key(user, turns), None)
            if same is not None:
                if now - same.at < _REGENERATE_WINDOW_S:
                    return same, "reject", "regenerate"
                return None  # too late to be a retry; dropped
            prev = self._data.pop(_key(user, turns[:-1]), None)
        if prev is None or now - prev.at > _MAX_AGE_S:
            return None
        if followup == "reask":
            return prev, "reject", "llm"
        if is_correction(turns[-1]):
            return prev, "reject", "keyword"
        return prev, "moved_on", "cache" if cached else "llm"

    def observe(
        self,
        user: str,
        messages: list[dict],
        *,
        model: str,
        bucket: str,
        stakes: str,
        explored: bool = False,
    ) -> None:
        turns = _user_turns(messages)
        if not turns:
            return
        key = _key(user, turns)
        with self._lock:
            self._data[key] = PendingTurn(
                model, bucket, stakes, self._clock(), explored
            )
            self._data.move_to_end(key)
            while len(self._data) > self._cap:
                self._data.popitem(last=False)


tracker = TurnTracker()
