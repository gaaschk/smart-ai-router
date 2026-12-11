"""Reject-rate detection: a reject is the user re-asking after an answer.

TurnTracker remembers the last answered turn of each conversation (in memory,
keyed like profile_cache) so the next request can say how the previous one went.
"""

from __future__ import annotations

import re
import threading
from collections import OrderedDict
from dataclasses import dataclass

from smart_ai_router.profile_cache import _key, _user_turns
from smart_ai_router.taxonomy import PromptProfile

_MAX_ENTRIES = 2048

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
    last_turn: str


class TurnTracker:
    def __init__(self, cap: int = _MAX_ENTRIES) -> None:
        self._cap = cap
        self._lock = threading.Lock()
        self._data: OrderedDict[str, PendingTurn] = OrderedDict()

    def resolve(
        self, user: str, messages: list[dict], *, followup: str, cached: bool
    ) -> tuple[PendingTurn, str, str] | None:
        """Outcome of the previous answered turn, consuming it; None if unknown."""
        if not messages or messages[-1].get("role") != "user":
            return None  # a tool-loop round, not a new user turn
        turns = _user_turns(messages)
        if not turns:
            return None
        with self._lock:
            same = self._data.get(_key(user, turns))
            if same is not None and same.last_turn == turns[-1]:
                del self._data[_key(user, turns)]
                return same, "reject", "regenerate"
            prev_key = _key(user, turns[:-1])
            prev = self._data.pop(prev_key, None)
        if prev is None:
            return None
        if followup == "reask":
            return prev, "reject", "llm"
        if is_correction(turns[-1]):
            return prev, "reject", "keyword"
        return prev, "moved_on", "cache" if cached else "llm"

    def observe(
        self, user: str, messages: list[dict], *, model: str, bucket: str, stakes: str
    ) -> None:
        turns = _user_turns(messages)
        if not turns:
            return
        key = _key(user, turns)
        with self._lock:
            self._data[key] = PendingTurn(model, bucket, stakes, turns[-1])
            self._data.move_to_end(key)
            while len(self._data) > self._cap:
                self._data.popitem(last=False)


tracker = TurnTracker()
