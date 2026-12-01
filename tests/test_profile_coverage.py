"""The profile-coverage gauge: how much of the catalog's shape has been judged.

Routing quality rests on model profiles — benchmarks own the level, the cue
table plus the optional LLM rater own the shape. Until now nothing answered
"how good are the profiles right now". These tests pin the three buckets:
LLM-rated, cue-table-only, and flat (the no-cue-matched signature that makes a
model look equally good at everything).
"""

from smart_ai_router.models import ModelSpec
from smart_ai_router.store.sqlite_store import SqliteStore
from smart_ai_router.taxonomy import FIELD_KEYS


def _spec(value, profile, **kw):
    return ModelSpec(value=value, profile=profile, **kw)


def test_empty_catalog_reports_zeroes():
    store = SqliteStore(":memory:")
    cov = store.profile_coverage()
    assert cov["models"] == 0
    assert cov["rated"] == 0
    assert cov["rules_only"] == 0
    assert cov["flat"] == 0
    assert cov["missing_desc"] == 0
    assert cov["fractions"]["rated"] == 0.0
    assert cov["fractions"]["rules_only"] == 0.0
    assert cov["fractions"]["flat"] == 0.0
    assert cov["fractions"]["missing_desc"] == 0.0


def test_flat_profile_is_counted_as_flat():
    """A profile identical across every field is the shape of a blurb that
    matched no cue — the exact case profile routing exists to eliminate."""
    store = SqliteStore(":memory:")
    store.upsert_model(_spec("m/flat", {f: 0.72 for f in FIELD_KEYS}))
    cov = store.profile_coverage()
    assert cov["models"] == 1
    assert cov["rated"] == 0
    assert cov["rules_only"] == 0
    assert cov["flat"] == 1
    assert cov["missing_desc"] == 1
    assert cov["fractions"]["rated"] == 0.0
    assert cov["fractions"]["rules_only"] == 0.0
    assert cov["fractions"]["flat"] == 1.0
    assert cov["fractions"]["missing_desc"] == 1.0


def test_shaped_profile_counts_as_rules_only():
    store = SqliteStore(":memory:")
    profile = {f: 0.70 for f in FIELD_KEYS}
    profile["software_engineering"] = 0.92
    profile["law_regulatory"] = 0.55
    store.upsert_model(_spec("m/shaped", profile))
    cov = store.profile_coverage()
    assert cov["models"] == 1
    assert cov["rated"] == 0
    assert cov["flat"] == 0
    assert cov["missing_desc"] == 1
    assert cov["fractions"]["rated"] == 0.0
    assert cov["fractions"]["rules_only"] == 1.0
    assert cov["fractions"]["flat"] == 0.0
    assert cov["fractions"]["missing_desc"] == 1.0


def test_rated_model_is_counted_even_when_composed_profile_is_flat():
    store = SqliteStore(":memory:")
    store.upsert_model(
        _spec(
            "m/rated",
            {f: 0.72 for f in FIELD_KEYS},
            profile_ratings={"medicine_health": "unsuited"},
        )
    )
    cov = store.profile_coverage()
    assert cov["models"] == 1
    assert cov["rated"] == 1
    assert cov["flat"] == 0
    assert cov["missing_desc"] == 1
    assert cov["fractions"]["rated"] == 1.0
    assert cov["fractions"]["rules_only"] == 0.0
    assert cov["fractions"]["flat"] == 0.0
    assert cov["fractions"]["missing_desc"] == 1.0


def test_mixed_catalog_counts_each_model_once():
    store = SqliteStore(":memory:")
    flat = {f: 0.72 for f in FIELD_KEYS}
    shaped = {f: 0.70 for f in FIELD_KEYS}
    shaped["software_engineering"] = 0.92
    shaped["law_regulatory"] = 0.55
    store.upsert_model(_spec("m/a", flat))
    store.upsert_model(_spec("m/b", shaped))
    store.upsert_model(
        _spec("m/c", shaped, profile_ratings={"math_formal": "specialty"})
    )
    cov = store.profile_coverage()
    assert cov["models"] == 3
    assert cov["rated"] == 1
    assert cov["flat"] == 1
    assert cov["missing_desc"] == 3
    assert cov["fractions"]["rated"] in (0.3333, 0.3334)
    assert cov["fractions"]["rules_only"] in (0.3333, 0.3334)
    assert cov["fractions"]["flat"] in (0.3333, 0.3334)
    assert cov["fractions"]["missing_desc"] == 1.0


def test_pre_profiling_row_is_neither_flat_nor_shaped():
    """A row with no profile at all (pre-migration) is honestly unclassifiable;
    it counts toward `models` and `rules_only` but never into `flat`."""
    store = SqliteStore(":memory:")
    store.upsert_model(ModelSpec(value="m/old"))
    cov = store.profile_coverage()
    assert cov["models"] == 1
    assert cov["flat"] == 0
