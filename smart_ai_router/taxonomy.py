"""
The routing vocabulary — the shared language between "what does this prompt
need" and "what was this model trained to do".

Why this module exists
──────────────────────
Routing used to compare two 4-element vectors: a prompt collapsed to
(domain, complexity) and a model collapsed to {coding, docs, reasoning,
general}. Both sides were too coarse to express the thing that actually decides
model choice. "Analyze the legal, ethical, and technical implications of an
autonomous reactor control system against 48 jurisdictions' regulations" and
"refactor this god class" both classified as reasoning/hard and competed for the
same competence bar — so the cheapest model at 0.88 won both, and the first one
got answered by a model with no regulatory depth at all.

The fix is to name *which* fields a prompt reaches into and *how deep* into each
one, then require a model to clear the bar on **every** named field. A
coding-specialist with a high coding score is disqualified by the law axis
rather than winning on price.

Two vocabularies, deliberately closed
─────────────────────────────────────
FIELDS is a closed set because both sides must be scored on it: a small local
classifier has to pick from it reliably, and sync has to infer it from provider
catalog metadata. An open-ended "subject" string would be unroutable — there
would be nothing to compare it against.

DEPTHS is 4 levels rather than a 0-1 float for the same reason: a 3B model can
choose between four described tiers far more reliably than it can calibrate a
continuous score.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# ── Fields ────────────────────────────────────────────────────────────────────
# Each entry maps a field to (short label, legacy domain). The legacy domain is
# how this field summarizes into the old coding/docs/reasoning/general vocabulary,
# which is still what the usage log, the /route API, and the dashboard speak.
#
# Coverage rule: every prompt must land somewhere, so `general_knowledge` is the
# residual. Fields are chosen to be distinguishable by a small model from the
# prompt alone AND inferable for a model from its catalog description.
FIELDS: dict[str, tuple[str, str]] = {
    "software_engineering": ("Software engineering", "coding"),
    "systems_architecture": ("Systems architecture", "reasoning"),
    "data_analysis": ("Data & statistics", "reasoning"),
    "math_formal": ("Math & formal reasoning", "reasoning"),
    "natural_science": ("Natural science & eng.", "reasoning"),
    "medicine_health": ("Medicine & health", "reasoning"),
    "law_regulatory": ("Law & regulatory", "reasoning"),
    "finance_business": ("Finance & business", "reasoning"),
    "humanities_social": ("Humanities & social sci.", "reasoning"),
    "creative_writing": ("Creative writing", "docs"),
    "technical_writing": ("Technical writing", "docs"),
    "education_explanation": ("Teaching & explanation", "docs"),
    "translation_multilingual": ("Translation & multilingual", "docs"),
    "product_design": ("Product & design", "reasoning"),
    "operations_process": ("Operations & process", "general"),
    "general_knowledge": ("General knowledge", "general"),
}

FIELD_KEYS = tuple(FIELDS)

# Fields whose answer *is* a document. Naming them is the difference between "a
# short story" and one paragraph of one: the output ceiling that keeps a chatty
# model from burning tokens on a factual question is the same ceiling that cuts a
# story off mid-sentence, because nothing upstream distinguished the two. These
# get a much larger output budget — see `api/proxy.py:_output_budget`.
#
# Deliberately narrow. `humanities_social` and `product_design` produce long
# answers too, but they produce *analysis*, which is bounded by the question;
# these four produce artifacts, whose length is set by the artifact.
LONG_FORM_FIELDS: frozenset[str] = frozenset(
    {
        "creative_writing",
        "technical_writing",
        "education_explanation",
        "translation_multilingual",  # output length is the *input's* length
    }
)

# ── Depth ─────────────────────────────────────────────────────────────────────
# How far into a field the answer has to go, and the model score that demands.
#
# The numbers are calibrated against the scores the profiler actually emits (see
# profiler.py) so the tiers stay meaningful:
#   surface       any model that can hold a conversation
#   practitioner  excludes the weakest models only
#   specialist    sonnet / gpt-4o class and up
#   frontier      opus / fable class only
DEPTHS: dict[str, float] = {
    "surface": 0.45,
    "practitioner": 0.68,
    "specialist": 0.85,
    "frontier": 0.93,
}

DEPTH_KEYS = tuple(DEPTHS)

# Ordinal for comparisons ("is this at least specialist?").
DEPTH_RANK: dict[str, int] = {name: i for i, name in enumerate(DEPTH_KEYS)}

# ── Demands ───────────────────────────────────────────────────────────────────
# Task properties that raise the bar without naming a new field. Each describes
# the whole request, so its bump applies to every named field.
#
# factual_precision is the heaviest because it is the hallucination axis: a
# prompt that must name real statutes, standards, APIs, or citations punishes a
# weaker model far more than one that only needs coherent prose.
#
# current_info carries a bump of 0.0 on purpose. Every other demand says "this
# needs a better model"; this one says "this needs data the model does not have,
# however good it is". Training cutoffs don't move with capability, so routing to
# a stronger model buys nothing — it just makes a confidently stale answer more
# expensive. What it gates is a web search (see api.proxy), not a higher bar.
DEMANDS: dict[str, tuple[float, str]] = {
    "factual_precision": (
        0.05,
        "must name real statutes/standards/APIs/citations exactly",
    ),
    "quantitative": (0.03, "requires numeric derivation or estimation, not prose"),
    "long_synthesis": (0.03, "must integrate many sources into one coherent artifact"),
    "agentic": (0.02, "requires multi-step tool use"),
    "current_info": (0.00, "answer depends on facts that change after training"),
}

DEMAND_KEYS = tuple(DEMANDS)

# `agentic` is the one demand that also asks for something no *field* score can
# express: staying coherent across many tool calls. Models are measured on that
# separately (ModelSpec.agentic), and this is the bar they must clear when the
# request involves tool use at all.
#
# Set at `surface` rather than higher because the measurement collapses steeply —
# on the live catalog, agentic_index 1.8 maps to 0.25 while intelligence 14.8 maps
# to 0.60 for the same model. A `practitioner` bar here would disqualify half of
# every benchmarked model from all tool traffic, which is a far bigger claim than
# the evidence supports. `surface` excludes only the models measured as unable to
# complete a multi-step task at all, and leaves everything else to the fields.
#
# Measured at the time of the change, and worth knowing before tuning it: on a
# 347-model catalog this fires on **0 of 64** tool-traffic demands. 33 models are
# measured below it, but only three of those have knowledge scores high enough to
# reach a bar at all (gpt-4o-mini at agentic 0.23, two gemini flash variants), and
# none of the three is ever the cheapest qualifying model. So this is a guard, not
# a routing change: it exists because removing the old `operations_process`
# override let those models compete for tool traffic on knowledge alone, and
# gpt-4o-mini is exactly the shape — strong fields, measured unable to hold a loop
# — that would otherwise win it on price the moment the catalog shifts.
AGENTIC_FLOOR: float = DEPTHS["surface"]

# Consequence of being wrong. High stakes buys a stricter bar, not a different one.
STAKES: dict[str, float] = {"low": 0.0, "medium": 0.02, "high": 0.05}

STAKES_KEYS = tuple(STAKES)

FOLLOWUP_KEYS = ("new", "continue", "reask")

# Cross-domain synthesis is harder than either domain alone — holding two
# specialist frames at once is where generalists start producing plausible
# nonsense. Applied when 2+ named fields are at specialist depth or deeper.
_MULTI_DOMAIN_BUMP = 0.04

# Ceiling on the *sum* of all bumps. Without it, a high-stakes precise prompt at
# specialist depth would demand ~0.97 and escalate to the priciest tier — which
# would quietly undo the router's whole reason to exist. With the default cap the
# ladder is: specialist + every bump == frontier (opus class), frontier + every
# bump == above any model's score, which deliberately triggers route()'s
# best-available-model escalation path.
#
# This is the default for the `max_requirement_bump` setting (see max_bump()).
# A replay of 30 days of live traffic found that at 0.08 most of the spend was
# specialist work lifted onto the frontier bar by bumps alone — long agentic
# coding sessions sent to Opus — and that 0.06 (specialist tops out at 0.91,
# just under Sonnet-5) cut the estimate by about a third with no request left
# under-qualified. It stays 0.08 by default so deploying changes nothing; the
# `shadow_max_requirement_bump` setting traces what a lower cap would pick first.
_MAX_BUMP = 0.08

# Upper end of what the setting accepts. Past this a specialist prompt would
# outrank an explicit frontier one, so the setting is refused rather than obeyed.
MAX_BUMP_LIMIT = 0.12

# No requirement may exceed this; above it, nothing would ever qualify and the
# escalation path would fire on prompts that a top model handles fine.
_MAX_REQUIREMENT = 0.97

# ── Current-info detection regex (single source of truth) ────────────────────
#
# The answer depends on facts that move after training. Two kinds of cue:
# explicit recency words, and questions whose answers changed since the model
# stopped learning — "how many teams are in the WNBA" is the reported case.
#
# A bare four-digit year is included because a prompt naming one asks about a
# specific moment, and the model's sense of "now" cannot be trusted. Deliberately
# broader than the long-form cues: a false positive here costs ~$0.007 per search,
# a false negative is a confidently wrong answer.
_CURRENT_INFO_RE = re.compile(
    r"\b(?:current\w*|currently|latest|most recent|recent\w*|today|todays|"
    r"tonight|yesterday|this (?:year|month|week|season)|"
    r"right now|as of|up[- ]to[- ]date|so far|"
    r"news|headline\w*|breaking|announce\w*|release\w*|launch\w*|"
    r"who won|standing\w*|score\w*|schedule\w*|roster\w*|lineup\w*|"
    r"price|prices|cost of|stock|share price|exchange rate|"
    # "still" only in shapes asking whether something has since changed — not bare.
    r"still (?:the|in|a|an|called|named|true|valid|active|available|"
    r"supported|maintained|around|working)\b|"
    r"how many (?:teams|players|members|states|countries|models)|"
    r"\b20[2-9]\d)\b",
    re.IGNORECASE,
)

# Legacy complexity summary. The profile is the real signal; these labels exist
# because the usage log, X-Complexity, and the dashboard still speak them. The
# thresholds are read off the requirement scale, so the summary can never
# disagree with the routing decision it describes.
_LEGACY_COMPLEXITY: tuple[tuple[float, str], ...] = (
    (0.55, "trivial"),
    (0.72, "moderate"),
    (0.90, "hard"),
)
_LEGACY_COMPLEXITY_TOP = "expert"


def clamp_bump(value: float) -> float:
    """A bump cap kept inside 0..MAX_BUMP_LIMIT; anything unusable is the default."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return _MAX_BUMP
    if value != value:  # NaN
        return _MAX_BUMP
    return max(0.0, min(MAX_BUMP_LIMIT, value))


def max_bump_setting() -> float:
    """The live `max_requirement_bump` setting, or the built-in default.

    Imported lazily: settings sits above the store, and this module has to stay
    importable on its own (the classifier and the profile cache use it with no
    settings bound).
    """
    try:
        from smart_ai_router import settings as _settings

        return clamp_bump(_settings.get("max_requirement_bump"))
    except Exception:  # noqa: BLE001 - a settings failure must not break routing
        return _MAX_BUMP


@dataclass(frozen=True)
class DomainNeed:
    """One field the prompt reaches into, and how deep it goes."""

    field: str
    depth: str

    @property
    def label(self) -> str:
        return FIELDS.get(self.field, (self.field, "general"))[0]


@dataclass(frozen=True)
class PromptProfile:
    """What answering this prompt actually demands of a model.

    `domains` is ordered by importance — the first entry is the primary field.
    """

    domains: tuple[DomainNeed, ...]
    demands: frozenset[str] = frozenset()
    stakes: str = "low"
    # Triage's read of how this turn relates to the previous one; routing and
    # profile identity ignore it.
    followup: str = field(default="new", compare=False)

    # ── Derived requirements ──────────────────────────────────────────────────

    def bump(self, max_bump: float | None = None) -> float:
        """Total addition to every field's bar, from demands + stakes + breadth.

        Capped at `max_bump`, or at the `max_requirement_bump` setting when None.
        """
        cap = max_bump_setting() if max_bump is None else clamp_bump(max_bump)
        total = sum(DEMANDS[d][0] for d in self.demands if d in DEMANDS)
        total += STAKES.get(self.stakes, 0.0)
        if self.deep_field_count() >= 2:
            total += _MULTI_DOMAIN_BUMP
        return min(total, cap)

    def deep_field_count(self) -> int:
        """How many named fields sit at specialist depth or deeper."""
        floor = DEPTH_RANK["specialist"]
        return sum(1 for d in self.domains if DEPTH_RANK.get(d.depth, 0) >= floor)

    def requirements(self, *, max_bump: float | None = None) -> dict[str, float]:
        """field → minimum model score. A model must clear *every* entry.

        This is the whole point of the profile: the nuclear-regulation prompt
        yields {law_regulatory: 0.97, natural_science: 0.93, ...} and a model
        that is brilliant at code but shallow on law fails on the law key.

        `max_bump` overrides the `max_requirement_bump` setting, so the shadow
        comparison and the savings replay can price a candidate cap against the
        same request without changing live routing.
        """
        bump = self.bump(max_bump)
        out: dict[str, float] = {}
        for need in self.domains:
            base = DEPTHS.get(need.depth, DEPTHS["practitioner"])
            required = min(base + bump, _MAX_REQUIREMENT)
            # A field named twice takes its strictest requirement.
            out[need.field] = max(out.get(need.field, 0.0), required)
        return out

    def peak_requirement(self) -> float:
        """The binding constraint — the strictest single field requirement."""
        reqs = self.requirements()
        return max(reqs.values()) if reqs else DEPTHS["surface"]

    # ── Summaries ─────────────────────────────────────────────────────────────

    def primary_field(self) -> str:
        return self.domains[0].field if self.domains else "general_knowledge"

    def is_long_form(self) -> bool:
        """Whether the answer is a document, and so needs room to be one.

        Any named field being long-form counts, not just the primary one: "write
        the API guide for this service" names technical_writing *second*, behind
        a primary the classifier reads off the subject matter, and it is still a
        document. `long_synthesis` counts on its own because that demand means
        "integrate many sources into one coherent artifact", which is a length
        claim in everything but name.
        """
        if "long_synthesis" in self.demands:
            return True
        return any(d.field in LONG_FORM_FIELDS for d in self.domains)

    def needs_current_info(self) -> bool:
        """Whether the answer depends on facts that may have changed since training.

        A model cannot detect this about itself: from the inside, a fact learned in
        training and a fact that is still true are indistinguishable, which is how a
        reply written in 2026 called a 2024 season "current" and had no reason to
        doubt it. The signal has to come from the prompt instead.
        """
        return "current_info" in self.demands

    def legacy_labels(self) -> tuple[str, str]:
        """(domain, complexity) in the old vocabulary, for the usage log, the
        X- headers, and the dashboard. Derived, never independently decided."""
        domain = FIELDS.get(self.primary_field(), ("", "general"))[1]
        peak = self.peak_requirement()
        for ceiling, name in _LEGACY_COMPLEXITY:
            if peak < ceiling:
                return domain, name
        return domain, _LEGACY_COMPLEXITY_TOP

    def to_dict(self) -> dict:
        """Serializable form that round-trips through normalize_profile().

        Exists so a routing decision can be *recorded* and replayed later: the
        usage log stores this, and the profile audit rebuilds the exact profile a
        past request routed on to check whether a profiler change would have sent
        it somewhere else. Keys and value vocabularies match the classifier's
        schema, so there is one shape to reason about, not two.
        """
        return {
            "domains": [
                {"field": need.field, "depth": need.depth} for need in self.domains
            ],
            "demands": sorted(self.demands),
            "stakes": self.stakes,
        }

    def describe(self) -> str:
        """One-line human explanation of the demand, for the routing badge and
        the escalation note. Honest about *why* a model was required."""
        parts = [f"{need.label} @ {need.depth}" for need in self.domains]
        text = " + ".join(parts) if parts else "general knowledge"
        extras: list[str] = []
        if self.stakes != "low":
            extras.append(f"{self.stakes} stakes")
        extras.extend(sorted(self.demands & set(DEMAND_KEYS)))
        if extras:
            text += f" ({', '.join(extras)})"
        return text


# ── Parsing / construction ────────────────────────────────────────────────────

# A classifier that names more fields than this is pattern-matching on topic
# words rather than judging the task; the extra entries only inflate the bar.
_MAX_DOMAINS = 3


def normalize_profile(raw: object) -> PromptProfile | None:
    """Build a PromptProfile from loosely-shaped classifier output, or None.

    Tolerant of the ways a small model bends a schema (a bare string instead of
    an object, unknown field names, a missing depth) but never invents a demand
    or a field that wasn't in-vocabulary — an out-of-vocabulary label is dropped,
    and if nothing survives we return None so the caller can fall back.

    The one exception is an explicitly *empty* domains list, which is an answer
    rather than a failure: see below.
    """
    if not isinstance(raw, dict):
        return None

    entries = raw.get("domains")
    needs: list[DomainNeed] = []
    seen: set[str] = set()
    for entry in entries or []:
        if isinstance(entry, str):
            field, depth = entry, "practitioner"
        elif isinstance(entry, dict):
            field = str(entry.get("field", "")).strip().lower()
            depth = str(entry.get("depth", "practitioner")).strip().lower()
        else:
            continue
        if field not in FIELDS or field in seen:
            continue
        if depth not in DEPTHS:
            depth = "practitioner"
        seen.add(field)
        needs.append(DomainNeed(field=field, depth=depth))
        if len(needs) >= _MAX_DOMAINS:
            break

    if not needs:
        # `"domains": []` is a judgment — "nothing here needs expertise in any
        # particular field" — and it's the honest profile of every trivial
        # prompt. Measured on the live host, it was ~31% of a 3B triage model's
        # replies, all of them chit-chat and one-line lookups, every one thrown
        # away here and silently downgraded to the keyword classifier.
        #
        # Dropped entries are a different thing and still fall through: a model
        # naming `nuclear_engineering` misunderstood the vocabulary, so its whole
        # reply is suspect. Only the empty list is trusted.
        #
        # Underrouting risk is bounded: demands and stakes survive, so a reply
        # of "no field, but high stakes" still escalates to the refine pass.
        if not isinstance(entries, list) or entries:
            return None
        needs = [DomainNeed(field="general_knowledge", depth="surface")]

    # Demands arrive either as a list of names or as an object of booleans;
    # accept both, since which shape a small model emits is not reliable.
    raw_demands = raw.get("demands")
    demands: set[str] = set()
    if isinstance(raw_demands, dict):
        demands = {k for k, v in raw_demands.items() if k in DEMANDS and bool(v)}
    elif isinstance(raw_demands, list):
        demands = {
            str(d).strip().lower()
            for d in raw_demands
            if str(d).strip().lower() in DEMANDS
        }

    stakes = str(raw.get("stakes", "low")).strip().lower()
    if stakes not in STAKES:
        stakes = "low"

    followup = str(raw.get("followup", "new")).strip().lower()
    if followup not in FOLLOWUP_KEYS:
        followup = "new"

    return PromptProfile(
        domains=tuple(needs),
        demands=frozenset(demands),
        stakes=stakes,
        followup=followup,
    )


# Legacy (domain, complexity) → the field we treat as that domain's stand-in.
# Used by callers that still supply only the old pair (the /route endpoint, and
# any client that predates the profile).
_DOMAIN_TO_FIELD: dict[str, str] = {
    "coding": "software_engineering",
    "docs": "technical_writing",
    "reasoning": "math_formal",
    "general": "general_knowledge",
}

# Old complexity labels → depth. "expert" is accepted so a caller can ask for
# the top tier explicitly through the legacy API.
_COMPLEXITY_TO_DEPTH: dict[str, str] = {
    "trivial": "surface",
    "moderate": "practitioner",
    "hard": "specialist",
    "expert": "frontier",
}


def profile_from_labels(domain: str, complexity: str) -> PromptProfile:
    """Adapt a legacy (domain, complexity) pair into a single-field profile.

    Keeps every existing caller working: a one-field profile at the mapped depth
    reproduces the old single-bar behavior exactly.
    """
    field = _DOMAIN_TO_FIELD.get((domain or "").strip().lower(), "general_knowledge")
    depth = _COMPLEXITY_TO_DEPTH.get((complexity or "").strip().lower(), "practitioner")
    return PromptProfile(domains=(DomainNeed(field=field, depth=depth),))
