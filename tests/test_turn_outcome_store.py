import pytest

from smart_ai_router.models import UsageRecord
from smart_ai_router.store.sqlite_store import SqliteStore


def _store(tmp_path):
    s = SqliteStore(tmp_path / "t.db")
    kw = dict(user="u", bucket="b", stakes="low", source="t")
    for _ in range(3):
        s.record_turn_outcome(model="A", outcome="reject", **kw)
    for _ in range(7):
        s.record_turn_outcome(model="A", outcome="moved_on", **kw)
    s.record_turn_outcome(model="B", outcome="moved_on", **kw)
    return s


def test_reject_counts_and_window(tmp_path):
    s = _store(tmp_path)
    assert s.reject_counts("b", "") == {"A": (3, 10), "B": (0, 1)}
    assert s.reject_counts("b", "9999") == {}
    assert s.reject_counts("other", "") == {}


def test_invalid_outcome(tmp_path):
    s = SqliteStore(tmp_path / "t.db")
    with pytest.raises(ValueError):
        s.record_turn_outcome(
            user="u", model="A", bucket="b", stakes="", outcome="x", source="t"
        )


def test_by_reject(tmp_path):
    s = _store(tmp_path)
    rows = s.usage_summary()["by_reject"]
    assert [r["model"] for r in rows] == ["A", "B"]
    a = rows[0]
    assert (a["n"], a["rejects"], a["moved_on"], a["bucket"]) == (10, 3, 7, "b")
    assert a["reject_rate"] == 0.3
    assert a["smoothed_rate"] == 4 / 20
    assert s.usage_summary(user="nobody")["by_reject"] == []
    assert len(s.usage_summary(user="u")["by_reject"]) == 2


def test_explored_roundtrip(tmp_path):
    s = SqliteStore(tmp_path / "t.db")
    s.record_usage(UsageRecord(user="u", routed_model="A", explored=True))
    s.record_usage(UsageRecord(user="u", routed_model="A"))
    got = s.recent_usage("u", "")
    assert [r.explored for r in got] == [True, False]


def test_explored_outcomes_are_counted_separately(tmp_path):
    s = _store(tmp_path)
    kw = dict(user="u", model="A", bucket="b", stakes="low", source="t")
    s.record_turn_outcome(outcome="reject", explored=True, **kw)
    s.record_turn_outcome(outcome="moved_on", explored=True, **kw)
    rows = {r["model"]: r for r in s.usage_summary()["by_reject"]}
    assert (rows["A"]["n"], rows["A"]["explored_n"]) == (12, 2)
    assert rows["A"]["explored_rejects"] == 1
    assert (rows["B"]["explored_n"], rows["B"]["explored_rejects"]) == (0, 0)


def test_turn_outcome_gains_explored_column(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE turn_outcome (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "ts TEXT DEFAULT '', user TEXT DEFAULT '', model TEXT DEFAULT '', "
        "bucket TEXT DEFAULT '', stakes TEXT DEFAULT '', outcome TEXT DEFAULT '', "
        "source TEXT DEFAULT '')"
    )
    conn.execute("INSERT INTO turn_outcome (model, outcome) VALUES ('A', 'reject')")
    conn.commit()
    conn.close()
    s = SqliteStore(path)
    s.record_turn_outcome(
        user="u",
        model="A",
        bucket="",
        stakes="",
        outcome="reject",
        source="t",
        explored=True,
    )
    row = s.usage_summary()["by_reject"][0]
    assert (row["n"], row["explored_n"], row["explored_rejects"]) == (2, 1, 1)
