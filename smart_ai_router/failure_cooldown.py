"""How long a failing model sits out, by why it failed.

Before this, every failure counted the same: two of anything inside
`failure_cooldown_minutes` benched a model for that window. That is right for a
flaky upstream and wrong for the two failures that say exactly how long they
will last:

- **Out of credit** (402, or a 429 whose body says the quota or balance is gone)
  will not heal in ten minutes, and every request until it does pays for a
  failed dispatch first. One is enough to bench it, for an hour.
- **Rate limited** (429) heals on the provider's schedule. One is enough, and if
  the provider sent Retry-After, that is the rest; otherwise a minute.

Everything else (5xx, connection errors, other 4xx) keeps the old rule.

A model that fails the same way again soon after it comes back rests twice as
long each time, up to a cap, so a model that is down for the afternoon costs a
handful of failed requests instead of one every window. The memory for that is
`ESCALATION_LOOKBACK_S`: failures older than that are forgotten.

The idea comes from magpie's per-failure-class rest periods. Pure functions over
the stored failure rows, so the facade stays the only thing that reads the store.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

OUT_OF_CREDIT = "out_of_credit"
RATE_LIMIT = "rate_limit"
OTHER = "other"

# Provider wording for "you have no money/quota left", across OpenRouter, OpenAI
# (429 insufficient_quota), Anthropic/Bedrock and Gemini. Matched case-insensitively
# against the error body the provider returned.
_CREDIT_RE = re.compile(
    r"insufficient[_ ](?:credit|quota|balance|funds)|credit balance|"
    r"out of credits?|requires more credits|exceeded your current quota|"
    r"billing|payment required|quota exceeded",
    re.IGNORECASE,
)

ESCALATION_LOOKBACK_S = 6 * 3600
# Doubling stops here, relative to the class's base rest, and never past MAX_REST_S.
MAX_MULTIPLIER = 8
MAX_REST_S = 6 * 3600
# A Retry-After longer than this is treated as this: a provider asking for a day
# should not bench a model past the escalation memory.
MAX_RETRY_AFTER_S = 3600


@dataclass(frozen=True)
class Policy:
    base_s: int  # rest after the failure that trips the class
    trip_after: int  # failures inside base_s that bench the model


def classify(status: int, detail: str = "") -> str:
    """Which kind of failure a provider status and body describe."""
    text = detail or ""
    if status == 402 or (status in (400, 403, 429) and _CREDIT_RE.search(text)):
        return OUT_OF_CREDIT
    if status == 429:
        return RATE_LIMIT
    return OTHER


def policies(other_window_s: int, other_trip_after: int = 2) -> dict[str, Policy]:
    """Per-class rest. `other_window_s` is the failure_cooldown_minutes setting."""
    return {
        OUT_OF_CREDIT: Policy(base_s=3600, trip_after=1),
        RATE_LIMIT: Policy(base_s=60, trip_after=1),
        OTHER: Policy(base_s=other_window_s, trip_after=max(1, other_trip_after)),
    }


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> int:
    """Seconds from a Retry-After header (delta-seconds or HTTP date); 0 if absent."""
    if not value:
        return 0
    value = value.strip()
    try:
        seconds = int(float(value))
    except ValueError:
        from email.utils import parsedate_to_datetime

        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return 0
        if when is None:
            return 0
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = int((when - (now or datetime.now(timezone.utc))).total_seconds())
    return max(0, min(seconds, MAX_RETRY_AFTER_S))


def _ts(row: dict) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(row.get("ts") or ""))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def benched_until(
    rows: list[dict],
    *,
    other_window_s: int,
    other_trip_after: int = 2,
    now: datetime | None = None,
) -> dict[str, datetime]:
    """model -> when it may route again, for every model still resting at `now`.

    `rows` are stored failures (ts, model, status, detail, and optionally
    retry_after_s) from at least the last ESCALATION_LOOKBACK_S, in any order.
    """
    now = now or datetime.now(timezone.utc)
    table = policies(other_window_s, other_trip_after)
    grouped: dict[tuple[str, str], list[tuple[datetime, dict]]] = {}
    for row in rows:
        when = _ts(row)
        if when is None or now - when > timedelta(seconds=ESCALATION_LOOKBACK_S):
            continue
        kind = classify(int(row.get("status") or 0), str(row.get("detail") or ""))
        grouped.setdefault((str(row.get("model") or ""), kind), []).append((when, row))

    until: dict[str, datetime] = {}
    for (model, kind), hits in grouped.items():
        policy = table[kind]
        if not model or policy.base_s <= 0:
            continue
        hits.sort(key=lambda h: h[0])
        last, last_row = hits[-1]
        window_start = last - timedelta(seconds=policy.base_s)
        if sum(1 for when, _ in hits if when >= window_start) < policy.trip_after:
            continue
        # Failures beyond the ones that tripped it are repeats: each doubles the rest.
        repeats = max(0, len(hits) - policy.trip_after)
        rest = policy.base_s * min(2**repeats, MAX_MULTIPLIER)
        retry_after = int(last_row.get("retry_after_s") or 0)
        if kind == RATE_LIMIT and retry_after > 0:
            rest = max(retry_after, rest if repeats else 0)
        rest = min(rest, MAX_REST_S)
        end = last + timedelta(seconds=rest)
        if end > now and (model not in until or end > until[model]):
            until[model] = end
    return until
