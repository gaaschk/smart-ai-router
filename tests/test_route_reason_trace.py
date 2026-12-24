"""A decision says how many models the context filter removed, and whether any
of them would have qualified, so a dear pick can be attributed after the fact."""

from smart_ai_router.models import ModelSpec
from smart_ai_router.router import select_from
from smart_ai_router.taxonomy import DomainNeed, PromptProfile

PROFILE = PromptProfile(
    domains=(DomainNeed("software_engineering", "specialist"),),
    demands=frozenset(),
    stakes="low",
)


def _spec(name, price, score, ctx_k):
    return ModelSpec(
        name,
        provider="openrouter",
        reliability=1,
        tools=True,
        cost_input=price,
        cost_output=price * 5,
        ctx_k=ctx_k,
        profile={"software_engineering": score},
    )


CHEAP_SMALL = _spec("openrouter/x/cheap-small", 0.1, 0.95, 128)
WEAK_SMALL = _spec("openrouter/x/weak-small", 0.05, 0.40, 128)
DEAR_BIG = _spec("openrouter/x/dear-big", 5.0, 0.95, 1000)
MODELS = [CHEAP_SMALL, WEAK_SMALL, DEAR_BIG]


def test_short_prompt_excludes_nothing_for_context():
    d = select_from(MODELS, profile=PROFILE, est_tokens=1000)
    assert d.model == CHEAP_SMALL.value
    assert d.context_excluded == 0 and d.context_excluded_qualified == 0


def test_long_prompt_counts_the_qualified_model_it_ruled_out():
    d = select_from(MODELS, profile=PROFILE, est_tokens=200_000)
    assert d.model == DEAR_BIG.value and d.qualified
    assert d.context_excluded == 2
    # Only cheap-small cleared the bar; weak-small would not have qualified anyway.
    assert d.context_excluded_qualified == 1


def test_unknown_window_is_never_counted():
    unknown = _spec("ollama/local", 0.0, 0.95, 0)
    d = select_from([unknown, DEAR_BIG], profile=PROFILE, est_tokens=500_000)
    assert d.model == unknown.value and d.context_excluded == 0
