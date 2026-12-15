"""Cache affinity remembers which model answered a conversation."""

from smart_ai_router import cache_affinity as ca


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _msgs(*turns, tool_round=False):
    out = []
    for i, turn in enumerate(turns):
        out.append({"role": "user", "content": turn})
        if i < len(turns) - 1:
            out.append({"role": "assistant", "content": "answer"})
    if tool_round:
        out += [
            {"role": "assistant", "content": "", "tool_calls": []},
            {"role": "tool", "content": "result"},
        ]
    return out


def test_new_turn_and_tool_round_find_the_last_answer():
    t = ca.AffinityTracker(clock=_Clock())
    t.remember("u", _msgs("fix the parser"), "openrouter/a")
    assert t.last_model("u", _msgs("fix the parser", tool_round=True)) == "openrouter/a"
    assert t.last_model("u", _msgs("fix the parser", "now add tests")) == "openrouter/a"
    assert t.last_model("other", _msgs("fix the parser", "now add tests")) is None
    assert t.last_model("u", _msgs("something else")) is None


def test_entries_expire_with_the_cache():
    clock = _Clock()
    t = ca.AffinityTracker(clock=clock)
    t.remember("u", _msgs("q"), "m")
    clock.now += ca.TTL_S + 1
    assert t.last_model("u", _msgs("q", "q2")) is None


def test_oldest_entries_are_evicted():
    t = ca.AffinityTracker(cap=2, clock=_Clock())
    for turn in ("a", "b", "c"):
        t.remember("u", _msgs(turn), turn)
    assert t.last_model("u", _msgs("a", "next")) is None
    assert t.last_model("u", _msgs("c", "next")) == "c"


def test_mode_and_price_rule():
    assert ca.mode("ON") == "on" and ca.mode("bogus") == "off"
    assert ca.should_keep(previous_price=3.0, new_price=1.0, max_price_ratio=4.0)
    assert not ca.should_keep(previous_price=5.0, new_price=1.0, max_price_ratio=4.0)
    assert not ca.should_keep(previous_price=1.0, new_price=0.0, max_price_ratio=4.0)
    assert ca.should_keep(previous_price=0.0, new_price=2.0, max_price_ratio=4.0)
