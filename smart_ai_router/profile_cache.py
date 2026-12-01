"""
Follow-up profile cache — don't re-classify "continue".

Classification sits in front of every request: the two-speed chain runs a local
triage model on up to `classifier_context_chars` of conversation, and a paid
refine call when the profile is consequential. On a follow-up like "continue",
"ok" or "you do it", the conversation's demand is by construction the same as on
the turn the router just classified — that is the whole premise of
_classify_text. Re-profiling it buys nothing and adds triage latency (and
sometimes a refine call) to every such reply.

So the profile that routed a turn is remembered, and the next turn of the same
conversation reuses it when — and only when — the new user turn is a bare
continuation.

Why a phrase whitelist and not "any short turn"
───────────────────────────────────────────────
Short is not the same as content-free. "unrelated: what's the capital of
France?" is short, and _classify_text's labelled headings exist precisely so
that turn profiles `general/trivial` instead of inheriting a coding session's
`coding/hard`. Reusing the cached profile for it would quietly undo that fix and
over-route. A continuation is recognisable by what it says, not by how long it
is, so only turns that are *entirely* an acknowledgement or go-ahead hit the
cache. Anything else — a question, a new noun, a file, a number — classifies
exactly as before. The miss direction always costs one triage call; it can never
cost answer quality.

What else forces a fresh profile
────────────────────────────────
- The conversation's prefix changed (edited history, a different conversation):
  the key is a hash of the user's identity and every earlier user turn, so it
  simply misses.
- Client tools appeared or disappeared, or an image entered the conversation:
  the entry records both and must match.
- The setting is off (`classifier_followup_cache`).

Process-local, bounded LRU, lock-guarded. Nothing here raises.
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass

from smart_ai_router.taxonomy import PromptProfile

# The label suffix appended to the original classifier's label on a hit, so the
# X-Classifier header and the usage log's by-classifier table show reuse, e.g.
# "llm+cache". The original label is kept because which classifier produced the
# profile is still the interesting fact.
CACHE_LABEL_SUFFIX = "+cache"

# Bounded so a public deployment can't grow it without limit; a live conversation
# touches its entry every turn, so LRU keeps the active ones.
_MAX_ENTRIES = 512

# A whole turn that is only a continuation / acknowledgement. Anchored at both
# ends: the turn must be *nothing but* these words (plus filler and punctuation).
# "yes, but use postgres instead" carries work and must not match.
_FILLER = r"(?:please|pls|now|then|just|ok|okay|so|and|great|thanks|thank you|cool|nice|perfect)"
_GO = (
    r"(?:y|yes|yep|yeah|yup|sure|ok|okay|k|go|go ahead|go on|continue|carry on|"
    r"keep going|proceed|next|do it|you do it|do that|make it so|ship it|"
    r"sounds good|looks good|lgtm|approved|agreed|correct|right|exactly|"
    r"thanks|thank you|ty|great|perfect|cool|nice|done|got it|understood|"
    r"go for it|let'?s do it|let'?s go|start|begin|implement it|run it|"
    r"apply it|apply that|finish it|finish|keep at it|same|again|retry|try again)"
)
_CONTINUATION_RE = re.compile(
    rf"^\s*(?:{_FILLER}[\s,.!]*)*{_GO}(?:[\s,.!]+(?:{_GO}|{_FILLER}))*[\s.!]*$",
    re.IGNORECASE,
)


def is_continuation(text: str) -> bool:
    """True when the turn is a bare go-ahead with no work of its own."""
    return bool(text) and len(text) <= 80 and bool(_CONTINUATION_RE.match(text))


@dataclass(frozen=True)
class CachedProfile:
    profile: PromptProfile
    classifier: str
    client_tools: bool
    has_image: bool


class _LRU:
    def __init__(self, cap: int) -> None:
        self._cap = cap
        self._lock = threading.Lock()
        self._data: OrderedDict[str, CachedProfile] = OrderedDict()

    def get(self, key: str) -> CachedProfile | None:
        with self._lock:
            value = self._data.get(key)
            if value is not None:
                self._data.move_to_end(key)
            return value

    def put(self, key: str, value: CachedProfile) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self._cap:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


_cache = _LRU(_MAX_ENTRIES)


def reset() -> None:
    """Forget every cached profile (test isolation, settings changes)."""
    _cache.clear()


def size() -> int:
    return len(_cache)


def _text_of(msg: dict) -> str:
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


def _user_turns(messages: list[dict]) -> list[str]:
    return [_text_of(m) for m in messages if m.get("role") == "user"]


def _key(user: str, turns: list[str]) -> str:
    h = hashlib.sha256()
    h.update(user.encode("utf-8", "replace"))
    for turn in turns:
        h.update(b"\x1e")
        h.update(turn.encode("utf-8", "replace"))
    return h.hexdigest()


def lookup(
    user: str,
    messages: list[dict],
    *,
    client_tools: bool,
    has_image: bool,
) -> CachedProfile | None:
    """The previous turn's profile, if this turn is a bare continuation of it.

    Keyed on every user turn *before* the newest one — exactly what store() keyed
    the previous turn on — so turn N+1 finds what turn N stored, and an edited or
    different conversation misses.
    """
    turns = _user_turns(messages)
    if len(turns) < 2 or not is_continuation(turns[-1]):
        return None
    hit = _cache.get(_key(user, turns[:-1]))
    if hit is None:
        return None
    if hit.client_tools != client_tools or hit.has_image != has_image:
        return None
    return hit


def store(
    user: str,
    messages: list[dict],
    profile: PromptProfile,
    classifier: str,
    *,
    client_tools: bool,
    has_image: bool,
) -> None:
    """Remember the profile that routed this turn, for the next one to reuse.

    Keyed on every user turn up to and including this one. A reused profile is
    stored again under the new prefix, so a run of continuations keeps hitting.
    The "+cache" suffix is stripped so it never stacks.
    """
    turns = _user_turns(messages)
    if not turns:
        return
    label = classifier.removesuffix(CACHE_LABEL_SUFFIX)
    _cache.put(
        _key(user, turns),
        CachedProfile(
            profile=profile,
            classifier=label,
            client_tools=client_tools,
            has_image=has_image,
        ),
    )
