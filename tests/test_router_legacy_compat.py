"""Contract between the legacy route() entry point and the profile select().

route() is a compatibility shim: callers that still speak the old
(domain, complexity) labels keep working unchanged. It promises two things that
a tuning change could silently break:

1. With an explicit profile, route() is exactly select() — nothing in the
   legacy path reinterprets the profile.
2. Without one, it routes on the *same field* the profile path would name
   (software_engineering for "coding", technical_writing for "docs", ...) and
   through the same `_select` machinery — the bars legitimately differ
   (DEFAULT_THRESHOLDS vs taxonomy.DEPTHS), so this pins field agreement only.

The second is the load-bearing part: if route() ever started mapping a label to
a different field, its picks would silently diverge from what the profile path
reports in X-Prompt-Profile, and nothing in the UI would explain it.
"""

import pytest

from smart_ai_router.models import ModelSpec
from smart_ai_router.router import route, select
from smart_ai_router.store.sqlite_store import SqliteStore
from smart_ai_router.taxonomy import DomainNeed, PromptProfile, profile_from_labels

# Every legacy label, plus the "expert" alias the /route API accepts.
_LABELS = [
    ("coding", "trivial"),
    ("coding", "moderate"),
    ("coding", "hard"),
    ("docs", "trivial"),
    ("docs", "moderate"),
    ("docs", "hard"),
    ("reasoning", "trivial"),
    ("reasoning", "moderate"),
    ("reasoning", "hard"),
    ("general", "trivial"),
    ("general", "moderate"),
    ("general", "hard"),
    ("coding", "expert"),
    ("reasoning", "expert"),
]


def _store(**profiles):
    """Catalog where every model clears any bar in the seed field AND dominates
    others, so bar differences can never flip a pick."""
    store = SqliteStore(":memory:")
    for value, field in profiles.items():
        store.upsert_model(
            ModelSpec(
                value=value,
                cost=0,
                reliability=1.0,
                profile={
                    f: (0.99 if f == field else 0.40)
                    for f in (
                        "software_engineering",
                        "technical_writing",
                        "math_formal",
                        "general_knowledge",
                    )
                },
            )
        )
    return store


@pytest.mark.parametrize("domain, complexity", _LABELS)
def test_route_with_profile_is_select(domain, complexity):
    """The documented passthrough: feeding route() a profile must not be
    reinterpreted by the legacy path."""
    store = _store(se="m/software", tw="m/docs", mf="m/math", gk="m/general")
    profile = PromptProfile(
        domains=(DomainNeed("software_engineering", "practitioner"),)
    )
    assert (
        route(store, domain, complexity, needs_tools=False, profile=profile)
        == select(store, profile=profile, needs_tools=False).model
    )


@pytest.mark.parametrize("domain, complexity", _LABELS)
def test_legacy_route_picks_same_field_as_profile_path(domain, complexity):
    """Without a profile, route() names the same field the profile path would.

    Every model clears every bar (0.99 in its seed field), so the only way the
    two picks can differ is if they disagree about which field the label maps
    to — exactly the drift this pins.
    """
    store = _store(se="m/software", tw="m/docs", mf="m/math", gk="m/general")
    legacy = route(store, domain, complexity, needs_tools=False)
    profiled = select(
        store, profile=profile_from_labels(domain, complexity), needs_tools=False
    ).model
    assert legacy == profiled


def test_legacy_route_honors_real_bars_not_just_field_names():
    """The bars are the historical thresholds, not taxonomy depths: a model that
    clears coder depth but sits below the legacy 'hard' bar must still lose on
    the legacy path. This is what 'reproduces the old behavior exactly' means."""
    store = _store(se="m/software")
    # 0.87 > taxonomy specialist (0.85) but < legacy hard (0.88): profile path
    # qualifies it, legacy path must fall back to the closest miss.
    store.upsert_model(
        ModelSpec(
            "m/barely",
            cost=0,
            reliability=1.0,
            profile={
                f: (0.87 if f == "software_engineering" else 0.40)
                for f in (
                    "software_engineering",
                    "technical_writing",
                    "math_formal",
                    "general_knowledge",
                )
            },
        )
    )
    assert (
        select(
            store, profile=profile_from_labels("coding", "hard"), needs_tools=False
        ).qualified
        is True
    )
    # Legacy path: still the same model, but reported as the closest miss.
    assert route(store, "coding", "hard", needs_tools=False) == "m/barely"
