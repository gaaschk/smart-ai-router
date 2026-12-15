"""Typed failure cooldowns: how long a model rests depends on why it failed."""

from datetime import datetime, timedelta, timezone

from smart_ai_router import failure_cooldown as fc

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def _row(model, status, seconds_ago, detail="", retry_after_s=0):
    return {
        "ts": (NOW - timedelta(seconds=seconds_ago)).isoformat(),
        "model": model,
        "status": status,
        "detail": detail,
        "retry_after_s": retry_after_s,
    }


def _benched(rows, window_s=600):
    return fc.benched_until(rows, other_window_s=window_s, now=NOW)


def test_classify():
    assert fc.classify(402) == fc.OUT_OF_CREDIT
    assert (
        fc.classify(429, '{"error":{"code":"insufficient_quota"}}') == fc.OUT_OF_CREDIT
    )
    assert fc.classify(403, "Your credit balance is too low") == fc.OUT_OF_CREDIT
    assert fc.classify(429, "slow down") == fc.RATE_LIMIT
    assert fc.classify(503, "billing service down") == fc.OTHER
    assert fc.classify(403, "model not permitted") == fc.OTHER
    assert fc.classify(0, "") == fc.OTHER


def test_out_of_credit_benches_for_an_hour_after_one_failure():
    until = _benched([_row("m", 402, 30)])
    assert until["m"] == NOW - timedelta(seconds=30) + timedelta(hours=1)


def test_rate_limit_benches_a_minute_or_retry_after():
    assert "m" in _benched([_row("m", 429, 30)])
    assert "m" not in _benched([_row("m", 429, 61)])
    until = _benched([_row("m", 429, 30, retry_after_s=300)])
    assert until["m"] == NOW + timedelta(seconds=270)


def test_other_failures_keep_the_twice_in_a_window_rule():
    assert _benched([_row("m", 503, 30)]) == {}
    assert "m" in _benched([_row("m", 503, 300), _row("m", 503, 30)])
    # Two failures farther apart than the window don't bench it.
    assert _benched([_row("m", 503, 900), _row("m", 503, 30)]) == {}


def test_repeats_double_the_rest_up_to_the_cap():
    # Third rate limit in the lookback: two repeats, 4x the one-minute base.
    rows = [_row("m", 429, 3000), _row("m", 429, 2000), _row("m", 429, 10)]
    assert _benched(rows)["m"] == NOW - timedelta(seconds=10) + timedelta(minutes=4)
    many = [_row("m", 429, 60 * i + 10) for i in range(20)]
    assert _benched(many)["m"] == NOW - timedelta(seconds=10) + timedelta(minutes=8)


def test_failures_past_the_lookback_are_forgotten():
    rows = [_row("m", 429, fc.ESCALATION_LOOKBACK_S + 5), _row("m", 429, 10)]
    assert _benched(rows)["m"] == NOW - timedelta(seconds=10) + timedelta(minutes=1)


def test_classes_are_counted_separately_and_models_independent():
    rows = [_row("a", 503, 30), _row("a", 429, 120), _row("b", 503, 30)]
    assert _benched(rows) == {}


def test_parse_retry_after():
    assert fc.parse_retry_after(None) == 0
    assert fc.parse_retry_after("") == 0
    assert fc.parse_retry_after("30") == 30
    assert fc.parse_retry_after("-5") == 0
    assert fc.parse_retry_after("999999") == fc.MAX_RETRY_AFTER_S
    assert fc.parse_retry_after("Tue, 15 Dec 2026 12:02:00 GMT", now=NOW) == 120
    assert fc.parse_retry_after("not a date") == 0
