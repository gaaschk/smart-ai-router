from smart_ai_router import rejects
from smart_ai_router.llm_classifier import _RESPONSE_FORMAT
from smart_ai_router.rejects import TurnTracker, bucket_of
from smart_ai_router.taxonomy import DomainNeed, PromptProfile, normalize_profile

U = "alice"


def _u(text):
    return {"role": "user", "content": text}


A = {"role": "assistant", "content": "ok"}
T = {"role": "tool", "content": "result"}


def _obs(t, msgs, model="A"):
    t.observe(U, msgs, model=model, bucket="b", stakes="low")


def _res(t, msgs, followup="new", cached=False):
    return t.resolve(U, msgs, followup=followup, cached=cached)


def test_bucket_of():
    p = PromptProfile(domains=(DomainNeed("software_engineering", "practitioner"),))
    assert bucket_of(p) == "software_engineering@practitioner"
    assert bucket_of(PromptProfile(domains=())) == "general_knowledge@surface"


def test_tool_loop_keeps_last_model():
    t = TurnTracker()
    _obs(t, [_u("build X")], "A")
    _obs(t, [_u("build X"), A, T], "B")
    assert _res(t, [_u("build X"), A, T]) is None
    pending, outcome, source = _res(t, [_u("build X"), A, _u("thanks, next do Y")])
    assert (pending.model, outcome, source) == ("B", "moved_on", "llm")


def test_regenerate():
    t = TurnTracker()
    _obs(t, [_u("q")])
    pending, outcome, source = _res(t, [_u("q")])
    assert (outcome, source) == ("reject", "regenerate")
    assert _res(t, [_u("q")]) is None  # consumed


def test_reask_and_keyword_and_moved_on():
    prior = [_u("q"), A]
    for text, kw, want in [
        ("asking again", {"followup": "reask"}, ("reject", "llm")),
        ("that's wrong, the date is off", {}, ("reject", "keyword")),
        ("why didn't work-stealing scale?", {}, ("moved_on", "llm")),
        ("next", {"cached": True}, ("moved_on", "cache")),
    ]:
        t = TurnTracker()
        _obs(t, [_u("q")])
        _, outcome, source = _res(t, prior + [_u(text)], **kw)
        assert (outcome, source) == want, text


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_regenerate_after_ten_minutes_is_unknown():
    clock = _Clock()
    t = TurnTracker(clock=clock)
    _obs(t, [_u("q")])
    clock.now += 11 * 60
    assert _res(t, [_u("q")]) is None
    assert _res(t, [_u("q")]) is None  # dropped, not kept for later


def test_regenerate_within_ten_minutes_counts():
    clock = _Clock()
    t = TurnTracker(clock=clock)
    _obs(t, [_u("q")])
    clock.now += 9 * 60
    assert _res(t, [_u("q")])[1:] == ("reject", "regenerate")


def test_next_turn_after_a_day_is_unknown():
    clock = _Clock()
    t = TurnTracker(clock=clock)
    _obs(t, [_u("q")])
    clock.now += 25 * 3600
    assert _res(t, [_u("q"), A, _u("that's wrong")]) is None


def test_user_turn_right_after_a_tool_result_is_not_a_new_turn():
    t = TurnTracker()
    _obs(t, [_u("q")])
    assert _res(t, [_u("q"), A, T, _u("that's wrong")]) is None


def test_explored_is_carried_to_the_outcome():
    t = TurnTracker()
    t.observe(U, [_u("q")], model="A", bucket="b", stakes="low", explored=True)
    pending, _, _ = _res(t, [_u("q"), A, _u("next")])
    assert pending.explored
    _obs(t, [_u("r")])
    assert not _res(t, [_u("r"), A, _u("next")])[0].explored


def test_no_prior():
    assert _res(TurnTracker(), [_u("q")]) is None


def test_followup_field():
    base = {"domains": [{"field": "software_engineering", "depth": "practitioner"}]}
    assert normalize_profile(base).followup == "new"
    assert normalize_profile({**base, "followup": "bogus"}).followup == "new"
    assert normalize_profile({**base, "followup": "reask"}).followup == "reask"
    a = PromptProfile(domains=(DomainNeed("general_knowledge", "surface"),))
    b = PromptProfile(domains=a.domains, followup="reask")
    assert a == b and hash(a) == hash(b)


def test_schema_requires_followup():
    schema = _RESPONSE_FORMAT["json_schema"]["schema"]
    assert "followup" in schema["required"]
    assert "followup" in schema["properties"]


def test_module_tracker():
    assert isinstance(rejects.tracker, TurnTracker)


def test_correction_curly_and_hyphen():
    assert rejects.is_correction("That’s wrong")
    assert rejects.is_correction("didn’t work again")
    assert not rejects.is_correction("Didn't work-stealing help?")


def test_cap_evicts_oldest():
    t = TurnTracker(cap=2)
    for q in ("q1", "q2", "q3"):
        _obs(t, [_u(q)])
    assert _res(t, [_u("q1")]) is None
    assert _res(t, [_u("q3")]) is not None
