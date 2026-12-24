"""
Core routing logic — given what a prompt demands, pick the cheapest model that
is actually qualified to answer it.

No role knowledge. No pricing tables. The caller supplies explicit hints.

The match
─────────
A PromptProfile (see taxonomy.py) names the fields the prompt reaches into and
how deep it goes in each. A model's profile scores it on those same fields. To
qualify, a model must clear the requirement on **every** named field — so a
cheap coding specialist is disqualified from a law-plus-engineering prompt by its
law score, instead of winning on price because its coding score was high. Among
models that do qualify, cheapest still wins: that is the router's whole point.

Legacy callers that pass (domain, complexity) are adapted to a single-field
profile, which reproduces the old single-bar behavior exactly.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from smart_ai_router import settings as _settings
from smart_ai_router.models import ModelSpec
from smart_ai_router.pricing import blended_rate
from smart_ai_router.routing_performance import PerformanceSummary
from smart_ai_router.scope import ModelScope
from smart_ai_router.store.base import MatrixStore
from smart_ai_router.taxonomy import (
    AGENTIC_FLOOR,
    FIELDS,
    PromptProfile,
    profile_from_labels,
)


# Default thresholds — callers can override by passing their own dict.
#
# The per-complexity bars are the legacy path only: they apply when a caller
# supplies (domain, complexity) with no profile, and are kept at their historical
# values so that path routes exactly as it did before. Profile-based routing
# derives its bars from taxonomy.DEPTHS instead.
DEFAULT_THRESHOLDS: dict[str, float] = {
    "trivial": 0.50,
    "moderate": 0.70,
    "hard": 0.88,
    "expert": 0.94,
    "min_reliability": 0.70,
    # Only consulted for requests that involve tool use, and only for models whose
    # loop stamina has actually been measured. See taxonomy.AGENTIC_FLOOR.
    "min_agentic": AGENTIC_FLOOR,
}


def _denylisted() -> tuple[str, ...]:
    """Substrings of model `value`s to never route to.

    Read from SMART_ROUTER_MODEL_DENYLIST (comma-separated). Matched as
    case-insensitive substrings so a whole family can be excluded with one
    entry (e.g. "mxfp8" or "qwen3.6:35b"). This is a durable, config-driven
    override: unlike a hand-edited reliability value, it survives sync(),
    which re-seeds models with reliability=1.0. Use it to route away from a
    model that's installed but broken in this environment (e.g. an MLX-quant
    model whose runtime can't load) without deleting it from the catalog.

    UI-managed (Settings page) with SMART_ROUTER_MODEL_DENYLIST as env fallback.
    """
    raw = _settings.get_str("model_denylist")
    return tuple(s.strip().lower() for s in raw.split(",") if s.strip())


def explicit_only_patterns() -> tuple[str, ...]:
    return tuple(
        token.strip().lower()
        for token in _settings.get_str("explicit_only_models").split(",")
        if token.strip()
    )


def is_explicit_only(model: str) -> bool:
    return any(token in model.lower() for token in explicit_only_patterns())


def _agent_denylisted() -> tuple[str, ...]:
    """Substrings of model `value`s to never route to *in agent mode*.

    Read from SMART_ROUTER_AGENT_DENYLIST (comma-separated, case-insensitive
    substring match — same shape as SMART_ROUTER_MODEL_DENYLIST).

    Some models advertise tools=True (so they pass the needs_tools filter) yet
    are unreliable at driving a streamed, multi-step tool-calling loop: they
    stall, emit tool calls they never close, or never produce a first token.
    Routing an agent task to one of those wedges the request. This denylist
    excludes such models from agent routing only — they stay eligible for plain
    chat, where single-shot generation is fine. Like the general denylist it is
    config-driven and survives sync() (which re-seeds reliability=1.0).

    UI-managed (Settings page) with SMART_ROUTER_AGENT_DENYLIST as env fallback.
    """
    raw = _settings.get_str("agent_denylist")
    return tuple(s.strip().lower() for s in raw.split(",") if s.strip())


def field_score(spec: ModelSpec, field: str) -> float:
    """This model's competence on one taxonomy field.

    Prefers the per-field profile written by sync. Falls back to the legacy
    4-value competence vector via the field's legacy domain, which keeps rows
    written before profiling existed (and any store implementation that doesn't
    persist profiles) routable instead of scoring them 0 and excluding them.
    """
    if spec.profile:
        val = spec.profile.get(field)
        if val is not None:
            return float(val)
    legacy_domain = FIELDS.get(field, ("", "general"))[1]
    return float(spec.competence.get(legacy_domain, 0.0))


def _needs_agentic(profile: PromptProfile, needs_tools: bool, agent_mode: bool) -> bool:
    """Whether this request will actually put a model in a tool loop.

    Three independent signals, any of which is enough:

      - `needs_tools` — the request carries a `tools` array, so the model may be
        asked to call one and then use the result.
      - `agent_mode` — the router itself will drive a multi-step loop.
      - the `agentic` demand — the classifier read the prompt as multi-step work
        even where the client sent no tools (e.g. "research X, then write Y").

    Derived here rather than taken as a parameter so no caller can request tool use
    and forget the floor — the two arrive together or not at all.
    """
    return needs_tools or agent_mode or "agentic" in profile.demands


def _output_floor(profile: PromptProfile) -> int:
    """Output capacity a request prefers its model to have, 0 = don't care.

    Only documents care. A model's own max_output is the one ceiling the router
    cannot raise by asking, and the cheap end of the catalog is where the low ones
    live — several cap at 2–4k tokens — so cheapest-qualified-wins will reliably
    hand a story to a model that must stop partway through it. Expressed as a
    floor on capacity rather than a hard requirement: see _select().
    """
    if not profile.is_long_form():
        return 0
    return max(0, _settings.get_int("long_form_min_model_output"))


def _context_reserve() -> int:
    """Output tokens a pick must leave room for inside its context window.

    The proxy injects a default max_tokens whenever the caller omits one
    (see api/proxy.py _output_budget), and several providers reject — rather
    than truncate — a request whose prompt + max_tokens exceeds the model's
    context. Measured live: an ~89K-estimated prompt (really ~115K after the
    estimate's known under-count) plus the 16K injected budget died as a 400
    against a 131K window on 2026-10-03, the dashboard's failed-request bump.

    The base ceiling is what gets reserved, not the long-form one: the
    long-form budget arms only on a profile that turns out long-form, and
    reserving a story's budget against every prompt would shrink the pool for
    replies that never needed it. A model whose own max_output is smaller than
    the reserve still qualifies — the proxy clamps to that ceiling too, and a
    smaller ask only risks truncation, never a rejected request.
    """
    return max(1, _settings.get_int("default_max_tokens"))


def _price(spec: ModelSpec) -> float:
    """What this model really costs, for ranking inside a cost tier.

    ModelSpec.cost is a coarse bucket — that is what makes it usable as an API
    key's max_tier ceiling — so models at visibly different prices share one:
    claude-sonnet-4 ($3/$15) and claude-sonnet-5 ($2/$10) are both tier 5. With
    only the tier to sort on, the tie fell to routing margin, and margin is
    decided by field scores that need not have anything to do with price. On the
    live deployment that sent 195 requests to Sonnet 4 over Sonnet 5 — same 0.95
    on the binding field, 33% dearer — on a margin difference of 0.001 in a field
    the prompt touched only at surface depth.

    Zero for local and unknown-price models, which is what the tier already says
    about them; ordering between those stays the tier's business.
    """
    return blended_rate(spec.cost_input, spec.cost_output)


def _cost_quality_bias() -> float:
    """Operator preference between price and headroom, 0.0-1.0. 0 = cheapest."""
    return max(0, min(100, _settings.get_int("cost_quality_bias"))) / 100.0


def _rank_by_bias(
    pool: list[ModelSpec],
    requirements: dict[str, float],
    bias: float,
    smoothed: Callable[[ModelSpec], float] | None = None,
) -> list[ModelSpec]:
    """Order `pool` by a blend of price and headroom, cheapest-leaning at low bias.

    Both axes are normalized against this pool rather than compared raw, because
    they are not remotely commensurable: on a live 323-model qualified pool the
    price spread was $0 to $487.50 per 1M tokens while the margin spread was 0.000
    to 0.300 (margin is bounded by the profiler's 0.98 ceiling minus the bar). A
    raw `price - k * margin` score is therefore a step function — no k changes the
    pick until one suddenly buys the most expensive model in the catalog.

    Price is normalized on a log scale, so the distance from $0.05 to $0.50 counts
    like the distance from $5 to $50. On a linear scale every model under a dollar
    collapses into the same point, which is exactly the range where the
    interesting choices are.
    """
    top_margin = max(_margin(s, requirements) for s in pool)
    top_price = max(_price(s) for s in pool)
    log_ceiling = math.log1p(top_price) or 1.0

    def score(spec: ModelSpec) -> tuple:
        cheapness = math.log1p(_price(spec)) / log_ceiling
        shortfall = 1.0 - (
            _margin(spec, requirements) / top_margin if top_margin else 1.0
        )
        # `spec.value` keeps the order stable when two models score identically,
        # which is common among the free local models. The smoothed reject rate,
        # when routing on it, breaks the tie before the name does.
        blend = (1.0 - bias) * cheapness + bias * shortfall
        if smoothed is None:
            return (blend, spec.value)
        return (blend, smoothed(spec), spec.value)

    return sorted(pool, key=score)


# Weighted-mode split between price and headroom at cost_quality_bias 0. Speed
# keeps its own fixed weight; see _weighted_score.
_WEIGHTED_COST = 0.60
_WEIGHTED_QUALITY = 0.30


def _weighted_weights(bias: float) -> tuple[float, float]:
    """(cost weight, quality weight) for weighted mode at this bias, 0.0-1.0.

    Bias 0 is the split weighted mode always used, so a deployment that never
    touched the setting routes exactly as before. Raising it moves weight from
    price to headroom until, at 1.0, price no longer counts. Before this the
    setting did nothing at all in weighted mode: the ranking branch below never
    read it, while the Settings page still offered it.
    """
    bias = max(0.0, min(1.0, bias))
    return (_WEIGHTED_COST * (1.0 - bias), _WEIGHTED_QUALITY + _WEIGHTED_COST * bias)


def _weighted_score(
    spec: ModelSpec,
    requirements: dict[str, float],
    performance: dict[str, PerformanceSummary],
    bias: float = 0.0,
) -> tuple[float, str]:
    # Fixed scales make comparisons stable when an unrelated model enters the
    # pool. No maximum price; the higher-cost candidate has to earn its place.
    cost_w, quality_w = _weighted_weights(bias)
    cost = math.log1p(_price(spec)) / math.log(11.0)
    quality = _margin(spec, requirements) / 0.20
    stats = performance.get(spec.value)
    # Center unknowns at the reference, not at fast or slow. Bound the effect
    # of speed on the score, including for an unusually slow tail.
    penalty = 0.0
    if stats:
        if stats.median_tps:
            penalty += 0.5 * max(-1.0, min(1.0, math.log2(30 / stats.median_tps)))
        if stats.p95_latency_ms:
            penalty += 0.5 * max(
                -1.0, min(1.0, math.log2(stats.p95_latency_ms / 30000))
            )
    return (cost_w * cost - quality_w * quality + 0.10 * penalty, spec.value)


def _margin(spec: ModelSpec, requirements: dict[str, float]) -> float:
    """How much room this model has on its *weakest* required field.

    Negative means unqualified, and its magnitude is how far short it falls on
    the binding constraint. Ranking the unqualified pool by this picks the model
    that is least wrong where it matters most, rather than the one that happens
    to be strong on a field the prompt barely touches.
    """
    if not requirements:
        return 0.0
    return min(field_score(spec, f) - req for f, req in requirements.items())


@dataclass(frozen=True)
class RouteDecision:
    """The chosen model and an honest account of why.

    `qualified` is False when nothing cleared every bar and we fell back to the
    closest available model — the caller surfaces that rather than implying the
    pick was fully competent.
    """

    model: str
    requirements: dict[str, float]
    scores: dict[str, float]  # the chosen model's score on each required field
    qualified: bool
    eligible_count: int  # models that passed the hard filters
    qualified_count: int  # of those, how many cleared every field bar
    slow_excluded: int = 0
    # Models removed by the throughput floor. Same reason as `agentic_excluded`:
    # measured slowness appears in no score, so without this the pick looks
    # arbitrary.
    agentic_excluded: int = 0
    # Models dropped by the tool-loop floor (see taxonomy.AGENTIC_FLOOR). Reported
    # separately from eligible_count because this filter is the one exclusion that
    # leaves no trace in `scores`: the field scores of a model rejected for loop
    # stamina look fine, so without a count the decision reads as if that model
    # was never in the catalog.
    output_deprioritized: int = 0
    # Qualified models that were cheaper but couldn't emit a whole document, so a
    # dearer one was picked. Counted for the same reason as above and one more: this
    # is the only case where the router knowingly declines the cheapest qualified
    # model, and a bill that went up for no visible reason is the kind of thing an
    # operator should be able to read off the decision.
    reject_excluded: int = 0
    # Qualified models removed for a raw reject rate over max_reject_rate, once
    # they have reject_min_outcomes turns in this bucket. Same reason as above.
    context_excluded: int = 0
    # Models that passed every other filter but whose context window can't hold
    # the estimated prompt plus the reply reserve.
    context_excluded_qualified: int = 0
    # Of those, how many would have cleared every bar. Non-zero means prompt size,
    # not the quality bar, ruled out a qualified model, so the pick may be dearer
    # than the prompt's bar alone required. Logged so a replay can attribute it.
    explored: bool = False
    # Picked as an unproven cheaper model near the bar, not as the normal pick.
    explore_window: float = 0.0  # how far under the bar an explored pick may be
    max_reject_pct: int = 0
    pick_rejects: tuple[int, int] = (0, 0)  # (rejects, n) for the pick
    # The caller-named output size that set the capacity preference, 0 when the
    # preference (if any) came from the long-form floor instead.
    asked_output: int = 0

    def shortfalls(self) -> dict[str, tuple[float, float]]:
        """field → (required, actual) for every field the pick falls short on."""
        return {
            f: (req, self.scores.get(f, 0.0))
            for f, req in self.requirements.items()
            if self.scores.get(f, 0.0) < req
        }

    def explain(self) -> str:
        """One line naming the binding constraint, for logs and the UI badge."""
        if self.explored:
            # Not a fallback: the normal pick cleared the bar, so the "no model
            # clears every bar" wording would be false here.
            return (
                "exploring an unproven cheaper model "
                f"(within {self.explore_window:.2f} of the bar)"
            ) + self._agentic_clause()
        if self.qualified:
            if not self.requirements:
                return "no capability constraints" + self._agentic_clause()
            binding = min(
                self.requirements,
                key=lambda f: self.scores.get(f, 0.0) - self.requirements[f],
            )
            return (
                f"cheapest of {self.qualified_count} qualified; binding constraint "
                f"{binding} needed {self.requirements[binding]:.2f}, "
                f"has {self.scores.get(binding, 0.0):.2f}"
            ) + self._agentic_clause()
        if not self.shortfalls():
            # Capable on paper; only the reject ceiling kept it out.
            return (
                "every qualified model is rejected too often; "
                "least-rejected picked" + self._agentic_clause()
            )
        gaps = ", ".join(
            f"{f} needed {req:.2f}, best available has {actual:.2f}"
            for f, (req, actual) in self.shortfalls().items()
        )
        return (
            f"no model of {self.eligible_count} clears every bar ({gaps})"
            + self._agentic_clause()
        )

    def _agentic_clause(self) -> str:
        """The exclusions that leave no trace in `scores`, appended when there were any."""
        clauses = ""
        if self.agentic_excluded:
            clauses += (
                f"; {self.agentic_excluded} skipped as measured weak at tool loops"
            )
        if self.slow_excluded:
            clauses += f"; {self.slow_excluded} skipped as measured too slow"
        if self.output_deprioritized:
            clauses += (
                f"; {self.output_deprioritized} cheaper but capped below the "
                f"{self.asked_output} output tokens asked for"
                if self.asked_output
                else f"; {self.output_deprioritized} cheaper but capped too low to "
                "finish a document"
            )
        if self.reject_excluded:
            clauses += (
                f"; {self.reject_excluded} skipped as rejected too often "
                f"(max {self.max_reject_pct}%)"
            )
        rejects, n = self.pick_rejects
        if n:
            short = self.model.rsplit("/", 1)[-1]
            clauses += f"; {short} {rejects / n:.0%} reject (n={n})"
        return clauses


def select(
    store: MatrixStore,
    *,
    profile: PromptProfile,
    needs_tools: bool,
    needs_vision: bool = False,
    needs_structured: bool = False,
    est_tokens: int = 0,
    exclude: set[str] | None = None,
    scope: ModelScope | None = None,
    thresholds: dict[str, float] | None = None,
    agent_mode: bool = False,
    rejects: dict[str, tuple[int, int]] | None = None,
    explore: bool = False,
    max_bump: float | None = None,
    requested_output: int = 0,
) -> RouteDecision:
    """Pick the cheapest model qualified on every field the prompt demands.

    Args:
        store:        MatrixStore implementation to read models from.
        profile:      What the prompt demands (see taxonomy.PromptProfile).
        needs_tools:  If True, exclude models where tools=False.
        needs_vision: If True, exclude models where vision=False.
        needs_structured: If True, exclude models that don't honor a
                      `response_format` json_schema. Set by callers whose reply
                      must fill in a fixed shape rather than read as an answer —
                      the router's own helper calls (see helper_models.py).
        est_tokens:   Estimated prompt size in tokens (0 = skip ctx filter).
        exclude:      Model value strings to skip (e.g. previously rate-limited).
        scope:        Per-user ModelScope; models outside it are ineligible
                      (applies to the fallback pick too).
        thresholds:   Override the reliability threshold (and the legacy
                      per-complexity bars used by route()).
        agent_mode:   If True, also exclude models in SMART_ROUTER_AGENT_DENYLIST
                      (models that pass needs_tools but can't reliably drive the
                      streamed multi-step tool loop).
        max_bump:     Requirement-bump cap to route with instead of the
                      max_requirement_bump setting (the shadow comparison).
        requested_output: The max_tokens the caller named (0 = none). Models that
                      can emit that much, with that much room left in their
                      context window, are preferred; see _select().

    Raises RuntimeError only when the matrix has no eligible model at all.
    """
    return _select(
        store.all_models(),
        performance=store.performance_summaries()
        if _settings.get_bool("weighted_model_routing")
        and hasattr(store, "performance_summaries")
        else None,
        requirements=profile.requirements(max_bump=max_bump),
        described_as=profile.describe(),
        needs_tools=needs_tools,
        needs_agentic=_needs_agentic(profile, needs_tools, agent_mode),
        needs_vision=needs_vision,
        needs_structured=needs_structured,
        est_tokens=est_tokens,
        min_output=_output_floor(profile),
        requested_output=requested_output,
        exclude=exclude,
        scope=scope,
        thresholds=thresholds,
        agent_mode=agent_mode,
        rejects=rejects,
        explore=explore,
    )


def select_from(
    models: list[ModelSpec],
    *,
    profile: PromptProfile,
    needs_tools: bool = False,
    needs_vision: bool = False,
    needs_structured: bool = False,
    est_tokens: int = 0,
    exclude: set[str] | None = None,
    scope: ModelScope | None = None,
    thresholds: dict[str, float] | None = None,
    agent_mode: bool = False,
    allow_explicit_only: bool = False,
    rejects: dict[str, tuple[int, int]] | None = None,
    explore: bool = False,
    performance: dict[str, PerformanceSummary] | None = None,
    max_bump: float | None = None,
    requested_output: int = 0,
) -> RouteDecision:
    """select() against an explicit candidate list instead of a store.

    For callers holding models that aren't (or aren't yet) in the store: the
    profile audit compares a decision made with today's profiles against one made
    with proposed profiles, and both must go through the real selection rules for
    the comparison to mean anything.
    """
    return _select(
        models,
        requirements=profile.requirements(max_bump=max_bump),
        described_as=profile.describe(),
        needs_tools=needs_tools,
        needs_agentic=_needs_agentic(profile, needs_tools, agent_mode),
        needs_vision=needs_vision,
        needs_structured=needs_structured,
        est_tokens=est_tokens,
        min_output=_output_floor(profile),
        requested_output=requested_output,
        exclude=exclude,
        scope=scope,
        thresholds=thresholds,
        agent_mode=agent_mode,
        allow_explicit_only=allow_explicit_only,
        rejects=rejects,
        explore=explore,
        performance=performance,
    )


def _select(
    models: list[ModelSpec],
    *,
    requirements: dict[str, float],
    described_as: str,
    needs_tools: bool,
    needs_agentic: bool = False,
    needs_vision: bool = False,
    needs_structured: bool = False,
    est_tokens: int = 0,
    min_output: int = 0,
    exclude: set[str] | None = None,
    scope: ModelScope | None = None,
    thresholds: dict[str, float] | None = None,
    agent_mode: bool = False,
    allow_explicit_only: bool = False,
    rejects: dict[str, tuple[int, int]] | None = None,
    explore: bool = False,
    performance: dict[str, PerformanceSummary] | None = None,
    requested_output: int = 0,
) -> RouteDecision:
    """The matcher, against an explicit {field: minimum score} map.

    Split out from select() so the legacy (domain, complexity) path can supply a
    caller-tuned bar directly instead of one derived from a depth label.

    Takes the candidate models rather than a store: this is a pure function of
    (models, requirements), which is what lets the profile audit replay past
    decisions against a hypothetical set of profiles and see which ones would
    flip — no store, no mutation, no second copy of the selection rules to drift.
    """
    thr = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    min_rel: float = thr.get("min_reliability", 0.70)
    min_agentic: float = thr.get("min_agentic", AGENTIC_FLOOR)
    _exclude = exclude or set()
    _deny = _denylisted()
    _explicit = () if allow_explicit_only else explicit_only_patterns()
    _agent_deny = _agent_denylisted() if agent_mode else ()
    assumed_local_tps: float = max(0.0, float(_settings.get_int("assumed_local_tps")))
    stale_days: int = max(0, _settings.get_int("tps_staleness_days"))
    # Stored as a percentage in settings (a floor of "70" reads better than "0.7"
    # in the UI) and compared against the 0..1 average.
    min_tool_health: float = max(0.0, _settings.get_int("min_tool_health") / 100.0)
    # Reject-rate routing. `rejects` is {decision.model: (rejects, n)} for this
    # request's bucket; None means no data, so every model counts as unproven.
    # The switch gates the ceiling and the tiebreak only — exploration is the
    # caller's call (it already gated `explore` on stakes, user and coin flip).
    on_rejects = rejects is not None and _settings.get_bool("reject_routing")
    # GitHub's reject policy takes precedence on requests using outcome data
    # or exploration. Weighted routing remains available on the other path.
    weighted = (
        _settings.get_bool("weighted_model_routing") and not on_rejects and not explore
    )
    min_tps = (
        0.0 if weighted else max(0.0, float(_settings.get_int("min_tokens_per_second")))
    )
    max_reject_pct = max(0, _settings.get_int("max_reject_rate"))
    min_outcomes = max(1, _settings.get_int("reject_min_outcomes"))
    counts = rejects or {}
    reject_excluded = 0
    agentic_excluded = 0
    slow_excluded = 0
    too_big_for: list[ModelSpec] = []
    output_deprioritized = 0
    reserve = _context_reserve()
    # A caller that names its own max_tokens has told us how long a reply it is
    # prepared to receive. Before, that number never reached routing: the pick
    # went to the cheapest qualified model and the proxy then quietly lowered the
    # ask to that model's ceiling (or to the room left in its window), so a
    # client sizing for a long answer got one cut off at a few thousand tokens
    # and a 200 that said nothing about it. Now the ask joins the same capacity
    # preference long-form documents already get - a ranking preference, never a
    # filter, so an ask nothing can meet still routes exactly as before.
    asked_output = (
        max(0, int(requested_output or 0))
        if _settings.get_bool("fit_requested_output")
        else 0
    )
    if asked_output > min_output:
        min_output = asked_output

    def _drives_loops(spec: ModelSpec) -> bool:
        """Whether this model may be handed a multi-step tool task.

        Two independent readings, because they come from different places and one
        of them cannot see most of the catalog:

        `spec.agentic` is the profiler's benchmark index. 0.0 means never measured,
        not incapable — two thirds of the catalog and **every local model** are in
        that position — so an unmeasured model is admitted and judged on its other
        fields. That exemption is deliberate, but on its own it was a hole exactly
        where it hurt: the models nobody benchmarks are the ones most likely to fail
        a tool loop, so the filter removed measured-weak cloud models and then
        handed the turn to an unmeasured local one because it was free.

        `spec.observed_tool_health` closes it with evidence this deployment
        gathered itself — the share of tool-bearing turns the model answered with
        anything at all. Same 0.0-means-unmeasured convention, same expiry, and off
        entirely until the operator sets a floor.
        """
        if spec.agentic > 0.0 and spec.agentic < min_agentic:
            return False
        if min_tool_health > 0.0:
            health = spec.observed_tool_health
            if health > 0.0 and not _stale(spec.observed_tool_health_at):
                return health >= min_tool_health
        return True

    def _stale(measured_at: str) -> bool:
        """Whether a measurement is too old to route on.

        An unparseable or missing stamp counts as stale: those are rows written
        before the column existed, and the safe reading of a figure whose age we
        cannot establish is to go and take a fresh one.
        """
        if stale_days <= 0:
            return False
        try:
            when = datetime.fromisoformat(measured_at)
        except ValueError:
            return True
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - when).days >= stale_days

    def _known_tps(spec: ModelSpec) -> float:
        """Best tokens/sec estimate available for this model, 0.0 = no idea.

        A fresh measurement always beats the assumption, so `assumed_local_tps`
        decides the first call to a local model and then steps aside. It steps back
        in if that measurement ages out, which is the behavior you want across a
        hardware change: the stale figures expire and the prior covers the gap
        until new ones form.

        The assumption is offered for local models alone because that is the one
        place a prior is defensible without measuring: local decode is bounded by
        the host's memory bandwidth, which is an order of magnitude under a
        datacenter GPU's, and that gap is a property of the machine rather than of
        any particular weights. There is deliberately no size-derived estimate on
        top of it — parameter count looks like it should predict speed and doesn't,
        since an MoE reads only its active experts per token (a 30B-A3B decodes
        roughly like a 3B), so a formula would be most confidently wrong exactly
        where it mattered.
        """
        if spec.observed_tps > 0.0 and not _stale(spec.observed_tps_at):
            return spec.observed_tps
        if assumed_local_tps > 0.0 and spec.provider == "ollama":
            return assumed_local_tps
        return 0.0

    def _fast_enough(spec: ModelSpec) -> bool:
        """Whether this model is too slow to be worth routing to.

        Same convention as `_drives_loops`: an unknown rate passes. That is what
        makes the floor self-populating rather than a chicken-and-egg problem — an
        unmeasured model stays reachable, gets picked on price, and measures itself
        on the way through. Only models with evidence against them are removed, and
        a demoted model is one good run away from coming back (see _TPS_ALPHA).
        """
        tps = _known_tps(spec)
        return tps <= 0.0 or tps >= min_tps

    def _eligible(spec: ModelSpec) -> bool:
        nonlocal agentic_excluded, slow_excluded
        if spec.value in _exclude:
            return False
        if _deny and any(d in spec.value.lower() for d in _deny):
            return False
        if any(token in spec.value.lower() for token in _explicit):
            return False
        if _agent_deny and any(d in spec.value.lower() for d in _agent_deny):
            return False
        if scope is not None and not scope.permits(spec):
            return False
        if spec.reliability < min_rel:
            return False
        if needs_tools and not spec.tools:
            return False
        if needs_tools and spec.tool_probe in ("text", "unsupported"):
            # Measured by handing it a trivial tool task (tool_probe.py): it wrote
            # the call as prose, or the provider has no tool endpoint for it. The
            # client can't run either, so no later turn would have been any better.
            return False
        if needs_agentic and not _drives_loops(spec):
            # Counted, not just dropped: this filter is new and invisible in the
            # scores, so a caller left wondering why a model it expected did not
            # win — or why nothing was eligible — needs it named.
            agentic_excluded += 1
            return False
        if min_tps > 0 and not _fast_enough(spec):
            # Counted for the same reason as the agentic floor: a model missing
            # from the pool for a reason that appears in no score is otherwise
            # indistinguishable from one that simply lost on price.
            slow_excluded += 1
            return False
        if needs_vision and not spec.vision:
            return False
        if needs_structured and not spec.structured_outputs:
            return False
        if est_tokens > 0 and spec.ctx_k > 0:
            # The provider rejects prompt + max_tokens over the window rather
            # than truncating (measured: 400 "you requested about N tokens" from
            # OpenRouter), so the injected output budget has to fit too. est
            # already includes the tool schemas and the chars/3 correction —
            # see _estimate_request_tokens in api/proxy.py. The +10% is the
            # estimate's own error bar: worst measured density was 2.85
            # chars/token against this 3.0 divisor, and the asymmetric cost
            # (a mistaken exclusion routes one prompt to a dearer model, an
            # optimistic estimate is a provider 400) says bias the check high.
            if est_tokens * 11 // 10 + reserve > spec.ctx_k * 1000:
                too_big_for.append(spec)
                return False
        return True

    eligible = [spec for spec in models if _eligible(spec)]
    if not eligible:
        raise RuntimeError(
            f"route: no eligible model for {described_as}, "
            f"needs_tools={needs_tools}"
            + (
                f" ({agentic_excluded} excluded as measured below the "
                f"{min_agentic:.2f} tool-loop floor)"
                if agentic_excluded
                else ""
            )
            # Same reason the tool-loop floor names itself here: a configured floor
            # that empties the pool is not a catalog problem, and "run sync()" sends
            # the operator to fix something that isn't broken.
            + (
                f" ({slow_excluded} excluded as slower than the "
                f"{min_tps:.0f} tokens/sec floor)"
                if slow_excluded
                else ""
            )
            + ". Run sync() to populate the matrix."
        )

    def _roomy(spec: ModelSpec) -> bool:
        # Unknown ceiling (0, every local model) counts as roomy; see below.
        if not (spec.max_output <= 0 or spec.max_output >= min_output):
            return False
        # A named ask also has to fit the window beside the prompt, or the proxy
        # lowers it to the room left - the same cut-off by another route. Same
        # +10% error bar as the eligibility check above.
        if asked_output and est_tokens > 0 and spec.ctx_k > 0:
            return est_tokens * 11 // 10 + asked_output <= spec.ctx_k * 1000
        return True

    def _counts(spec: ModelSpec) -> tuple[int, int]:
        return counts.get(spec.value, (0, 0))

    def _smoothed(spec: ModelSpec) -> float:
        # Laplace-style prior: no data reads as 10%, so one early reject doesn't
        # bury a model and one early pass doesn't crown it.
        r, n = _counts(spec)
        return (r + 1) / (n + 10)

    def _over_ceiling(spec: ModelSpec) -> bool:
        # The raw rate, and only once there is enough of it to mean something.
        r, n = _counts(spec)
        return n >= min_outcomes and r / n > max_reject_pct / 100

    def _decision(
        spec: ModelSpec,
        qualified: bool,
        qualified_count: int,
        explored: bool = False,
        explore_window: float = 0.0,
    ) -> RouteDecision:
        return RouteDecision(
            model=spec.value,
            requirements=dict(requirements),
            scores={f: field_score(spec, f) for f in requirements},
            qualified=qualified,
            eligible_count=len(eligible),
            qualified_count=qualified_count,
            agentic_excluded=agentic_excluded,
            slow_excluded=slow_excluded,
            context_excluded=len(too_big_for),
            context_excluded_qualified=sum(
                1 for s in too_big_for if _margin(s, requirements) >= 0
            ),
            output_deprioritized=output_deprioritized,
            reject_excluded=reject_excluded,
            explored=explored,
            explore_window=explore_window,
            max_reject_pct=max_reject_pct,
            pick_rejects=_counts(spec),
            # Only when the caller's ask, not the long-form floor, set the bar.
            asked_output=(
                asked_output if asked_output and asked_output == min_output else 0
            ),
        )

    # Qualified = clears the bar on EVERY named field. Cheapest wins — by tier,
    # then by real blended price within the tier (see _price) — and only models
    # that cost the same are separated by how comfortably they clear, rather than
    # a field score deciding which of two different prices gets paid.
    qualified = [spec for spec in eligible if _margin(spec, requirements) >= 0]
    if on_rejects:
        # Out of `qualified` only: the model stays eligible, so if this empties
        # the pool the closest-fit fallback below can still pick it.
        kept = [s for s in qualified if not _over_ceiling(s)]
        reject_excluded = len(qualified) - len(kept)
        qualified = kept
    if qualified:
        # For a document, prefer a model that can actually emit one. A ranking
        # preference rather than a filter, and deliberately so: it costs money —
        # the cramped models are the cheap ones — and a request must never fail
        # because nothing roomy qualified. An unknown ceiling (max_output == 0,
        # every local model) counts as roomy, since the alternative is excluding
        # models on no evidence.
        roomy = qualified
        if min_output > 0:
            spacious = [s for s in qualified if _roomy(s)]
            if spacious:
                output_deprioritized = len(qualified) - len(spacious)
                roomy = spacious
        # Bias 0 keeps the tier-first order exactly, so a deployment that never
        # touches the setting sees no change: the blend below ranks on real price
        # and would reorder within a tier even at bias 0.
        bias = _cost_quality_bias()
        if weighted:
            roomy.sort(
                key=lambda s: _weighted_score(s, requirements, performance or {}, bias)
            )
        elif bias <= 0:
            # Preserve upstream reject-aware ordering when active.
            roomy.sort(
                key=lambda s: (
                    s.cost,
                    _price(s),
                    _smoothed(s) if on_rejects else 0.0,
                    -_margin(s, requirements),
                    s.value,
                )
            )
        else:
            roomy = _rank_by_bias(
                roomy, requirements, bias, _smoothed if on_rejects else None
            )
        pick, is_qualified, n_qualified = roomy[0], True, len(qualified)
    else:
        # Nothing is genuinely qualified. Take the model that falls shortest on
        # the binding field — cost is only a tiebreak here, because at this point
        # the question is capability, not price. Margins above the bar all count
        # as 0: when the reject ceiling emptied the pool, every capable model ties
        # on capability and the least-rejected, then cheapest, one wins.
        if weighted:
            best_margin = max(_margin(s, requirements) for s in eligible)
            nearby = [
                s for s in eligible if _margin(s, requirements) >= best_margin - 0.03
            ]
            return _decision(
                min(
                    nearby,
                    key=lambda s: _weighted_score(
                        s, requirements, performance or {}, _cost_quality_bias()
                    ),
                ),
                False,
                0,
            )
        eligible.sort(
            key=lambda s: (
                -min(_margin(s, requirements), 0.0),
                _smoothed(s) if on_rejects else 0.0,
                s.cost,
                _price(s),
                s.value,
            )
        )
        pick, is_qualified, n_qualified = eligible[0], False, 0

    # Only beside a qualified pick: when nothing clears the bar, the closest fit
    # is already the best guess, and trading it for a cheaper, weaker one isn't
    # exploring.
    if explore and is_qualified:
        # Give an unproven model just under the bar a turn, so a cheap model that
        # never clears a bar on paper can still earn a record. Strictly cheaper
        # than the normal pick, so exploring never costs more.
        # When the normal pick has room for a whole document, so must the explored
        # one — the same output-room preference the qualified pool got above.
        window = float(_settings.get("explore_margin"))
        ceiling = _price(pick)
        need_room = min_output > 0 and _roomy(pick)
        unproven = [
            s
            for s in eligible
            if _margin(s, requirements) >= -window
            and _price(s) < ceiling
            and _counts(s)[1] < min_outcomes
            and (not need_room or _roomy(s))
        ]
        if unproven:
            cheapest = min(unproven, key=lambda s: (_price(s), s.cost, s.value))
            return _decision(
                cheapest, False, n_qualified, explored=True, explore_window=window
            )
    return _decision(pick, is_qualified, n_qualified)


def route(
    store: MatrixStore,
    domain: str,
    complexity: str,
    *,
    needs_tools: bool,
    needs_vision: bool = False,
    est_tokens: int = 0,
    exclude: set[str] | None = None,
    scope: ModelScope | None = None,
    thresholds: dict[str, float] | None = None,
    agent_mode: bool = False,
    profile: PromptProfile | None = None,
) -> str:
    """Return the model string for these hints — the legacy string-only entry point.

    Kept so existing callers (the /route API and anything that only has the old
    labels) work unchanged. Pass `profile` to route on a full prompt profile;
    otherwise the (domain, complexity) pair is adapted to a single-field profile
    whose bar is the historical per-complexity threshold, reproducing the old
    behavior exactly.

    Callers that want to explain the decision should use select() instead.
    """
    if profile is not None:
        return select(
            store,
            profile=profile,
            needs_tools=needs_tools,
            needs_vision=needs_vision,
            est_tokens=est_tokens,
            exclude=exclude,
            scope=scope,
            thresholds=thresholds,
            agent_mode=agent_mode,
        ).model

    # Legacy path: one field, and the bar comes from the caller's thresholds dict
    # rather than from a depth label, so a deployment that tuned `thresholds`
    # keeps its tuning and routes exactly as it did before profiles existed.
    thr = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    field = profile_from_labels(domain, complexity).primary_field()
    bar = thr.get(complexity, thr.get("moderate", 0.70))
    return _select(
        store.all_models(),
        requirements={field: bar},
        described_as=f"{domain}/{complexity} ({field} >= {bar:.2f})",
        needs_tools=needs_tools,
        # The legacy pair carries no demands to read, so tool use is the only
        # signal available. The floor still applies: this path's promise is that
        # the *bar* is unchanged, not that a model measured unable to finish a
        # tool loop should keep receiving tool traffic.
        needs_agentic=needs_tools or agent_mode,
        needs_vision=needs_vision,
        est_tokens=est_tokens,
        exclude=exclude,
        scope=scope,
        thresholds=thresholds,
        agent_mode=agent_mode,
    ).model
