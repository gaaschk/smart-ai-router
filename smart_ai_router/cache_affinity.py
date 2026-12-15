"""Keep a conversation on the model that answered it, while its prompt cache is warm.

Providers cache a long prompt's prefix and bill repeat reads at a fraction of
list price (roughly 10% at Anthropic and OpenAI, 25% at some others), but only
on the model that built the cache. The router re-picks every turn, so a coding
session whose profile wobbles between turns can hop between two models and pay
full price for 50k tokens of history each time.

This module only remembers which model answered each conversation; the proxy
decides whether to keep it (see `should_keep`). Keyed like profile_cache: user
plus the user turns so far, so a tool-loop round finds its own turn and a new
user turn finds the one before it. In memory and per process, like the reject
tracker: a restart forgets, which costs one cold cache.

Adapted from magpie's session affinity, which pins a conversation to the account
that answered it for the same reason.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

from smart_ai_router.profile_cache import _key, _user_turns

_MAX_ENTRIES = 4096
# Provider prompt caches live 5 minutes by default (refreshed on every hit) and
# up to an hour on request. Past this, the cache is probably cold, so keeping the
# old model buys nothing.
TTL_S = 15 * 60


@dataclass(frozen=True)
class Answered:
    model: str
    at: float


class AffinityTracker:
    def __init__(self, cap: int = _MAX_ENTRIES, clock=time.monotonic) -> None:
        self._cap = cap
        self._clock = clock
        self._lock = threading.Lock()
        self._data: OrderedDict[str, Answered] = OrderedDict()

    def remember(self, user: str, messages: list[dict], model: str) -> None:
        turns = _user_turns(messages)
        if not turns or not model:
            return
        key = _key(user, turns)
        with self._lock:
            self._data[key] = Answered(model, self._clock())
            self._data.move_to_end(key)
            while len(self._data) > self._cap:
                self._data.popitem(last=False)

    def last_model(self, user: str, messages: list[dict]) -> str | None:
        """The model that last answered this conversation, if its cache may be warm.

        Same user turns: a tool-loop round of the turn in flight. One fewer: the
        first request of a new user turn. Not consumed, unlike the reject tracker:
        every round of a long tool loop reads it.
        """
        turns = _user_turns(messages)
        if not turns:
            return None
        now = self._clock()
        with self._lock:
            for prefix in (turns, turns[:-1]):
                if not prefix:
                    continue
                hit = self._data.get(_key(user, prefix))
                if hit is not None and now - hit.at <= TTL_S:
                    return hit.model
        return None


def mode(raw: str) -> str:
    value = (raw or "").strip().lower()
    return value if value in ("off", "shadow", "on") else "off"


def should_keep(
    *,
    previous_price: float,
    new_price: float,
    max_price_ratio: float,
) -> bool:
    """Whether the previous model's input price is close enough to keep it.

    Prices are list $/1M input tokens, 0 meaning free/local or unknown. A free new
    pick is never overridden by a paid previous model: there is no cache discount
    on zero. A free previous model is always close enough.
    """
    if previous_price <= 0:
        return True
    if new_price <= 0:
        return False
    return previous_price <= new_price * max(0.0, max_price_ratio)


tracker = AffinityTracker()
