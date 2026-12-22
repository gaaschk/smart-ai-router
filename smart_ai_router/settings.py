"""Runtime settings — UI-managed application behavior with env fallback.

The principle (Kevin, 2026-07): env vars are only for values intrinsic to a
specific machine/deployment (port, filesystem paths, launchd label, and the
bootstrap admin secret SMART_ROUTER_API_KEYS which gates the admin UI itself).
Everything that is application *behavior/policy* lives here — persisted in the
DB, editable from the Settings page, applied live with no restart.

Read precedence for every setting: **DB value → env var → default.** So an
existing deployment that set an env var keeps working unchanged, and a value
saved in the UI takes precedence the moment it lands (values are read uncached).

Tests that don't bind a store still get env → default resolution, so nothing
that relied on env vars breaks.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable

from smart_ai_router.store.base import MatrixStore


@dataclass(frozen=True)
class SettingSpec:
    """One tunable: its canonical key, env fallback, type, default, and UI metadata."""

    key: str
    env: str
    type: str  # "str" | "int" | "float" | "bool"
    default: Any
    label: str
    group: str
    help: str = ""
    sensitive: bool = False  # flagged in the UI (e.g. toggles code execution)
    secret: bool = False  # write-only credential; never returned by the settings API
    # Optional extra check on an incoming value, beyond its type. Raises
    # ValueError (→ 422) to reject. For values that are well-typed but wrong in a
    # way the type system can't see — a word that means something for every
    # *other* setting in the group but not this one.
    validate: Callable[[str], None] | None = None


# The word every *other* helper-model setting uses for "route it". Defined here
# rather than imported from helper_models to keep settings dependency-free.
AUTO_WORD = "auto"


def _reject_auto_triage(value: str) -> None:
    """Refuse `auto` for the triage classifier, with the reason.

    Every other model setting in the Classifier group takes `auto` to mean "route
    it like any other prompt", so typing it here is the obvious move and it would
    fail in the worst way: `auto` is not a model, so every request's profiling
    call would 404 and fall through to the keyword classifier, silently.

    Triage is excluded from routing on purpose, and the reason is measured rather
    than stylistic — see helper_models.py, "Why triage is not a HelperTask".
    """
    if value.strip().lower() == AUTO_WORD:
        raise ValueError(
            "classifier_model does not accept 'auto': routing picks the "
            "highest-scoring free local model, which is measured to be the worst "
            "triage model available (see helper_models.py). Name a model, or "
            "leave it empty to disable local triage."
        )


def _reject_negative(value: str) -> None:
    """Refuse a negative number for a cap/ceiling.

    Caps are the only thing standing between anonymous traffic and the operator's
    bill, and a negative one reads as "no limit" in a naive comparison. Rejecting
    it here means the failure is a 422 on the Settings page rather than a cap that
    silently never triggers.
    """
    try:
        if float(value) < 0:
            raise ValueError("must be zero or greater")
    except ValueError as exc:
        raise ValueError(f"expects a number of zero or greater ({exc})") from None


def _validate_subscription_cost(value: str) -> None:
    import math

    if not math.isfinite(float(value)) or float(value) < 0:
        raise ValueError("Annual subscription cost must be finite and zero or greater")


def _reject_outside_percent(value: str) -> None:
    """Refuse a percentage outside 0-100.

    The router clamps rather than trusting this, but a typed 500 means the
    operator believes something the slider cannot do, and silently clamping hides
    that from them.
    """
    try:
        if not 0 <= float(value) <= 100:
            raise ValueError("must be between 0 and 100")
    except ValueError as exc:
        raise ValueError(f"expects 0-100 ({exc})") from None


# Mirrors taxonomy.MAX_BUMP_LIMIT; kept here so settings stays dependency-free.
_MAX_BUMP_LIMIT = 0.12


def _expect_bump_cap(value: str) -> None:
    """Refuse a requirement-bump cap outside 0 to 0.12.

    The router clamps rather than trusting it, but a typed 0.8 is almost always
    a percentage typed as a fraction, and a silent clamp would hide that.
    """
    try:
        cap = float(value)
    except ValueError:
        raise ValueError("expects a number such as 0.06") from None
    if not 0 <= cap <= _MAX_BUMP_LIMIT:
        raise ValueError(f"expects 0 to {_MAX_BUMP_LIMIT}, such as 0.06")


def _expect_optional_bump_cap(value: str) -> None:
    """Empty turns the shadow comparison off; anything else is a bump cap."""
    if value.strip():
        _expect_bump_cap(value)


def _expect_affinity_mode(value: str) -> None:
    """cache_affinity is one of off, shadow, on."""
    if value.strip().lower() not in ("off", "shadow", "on"):
        raise ValueError("expects off, shadow or on")


def _expect_owner_slash_name(value: str) -> None:
    """Refuse anything that isn't `owner/name`.

    A URL pasted from the browser bar is the obvious thing to type here, and it
    would fail as a 404 from GitHub recorded against each individual report —
    days later, in a place nobody looks. Cheaper to refuse it on the way in.
    """
    repo = value.strip().strip("/")
    if repo and (repo.count("/") != 1 or not all(repo.split("/"))):
        raise ValueError("expects owner/name, e.g. gaaschk/smart-ai-router")


def _expect_http_url(value: str) -> None:
    """Refuse anything that isn't an absolute http(s) URL with a host.

    This value is copied into other people's editor settings, so a typo here is
    not a cosmetic one: it becomes a connection refused that looks like the
    router being down, reported from a machine that is not the operator's. The
    obvious mistakes are all worth refusing at the Settings page instead — a
    bare hostname with no scheme (which many clients reject outright), a
    `localhost:8001/v1` pasted where the scheme was expected to be implied, or
    the browser bar's `.../v1/models` trailing path.
    """
    url = value.strip()
    if not url:
        return  # empty = unset; the UI falls back to the address in the bar
    if not url.startswith(("http://", "https://")):
        raise ValueError("must start with http:// or https://")
    # What follows the scheme must be a host, not empty and not a bare ":port"
    # with no host in front of it.
    rest = url.split("://", 1)[1]
    host = rest.split("/", 1)[0]
    if not host or host.startswith(":"):
        raise ValueError("expects a host, e.g. https://router.example.com")
    if " " in url:
        raise ValueError("cannot contain spaces")


# The registry. Order here is the order the UI renders. Keep keys stable — they
# are the DB primary keys and the JSON field names in the settings API.
# Groups with their own module under settings_specs/ are imported and spliced in
# at the position they held before the split, so the UI order is unchanged.
from smart_ai_router.settings_specs.agent_tools import SPECS as _AGENT_TOOLS_SPECS

SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="model_denylist",
        env="SMART_ROUTER_MODEL_DENYLIST",
        type="str",
        default="",
        label="Model denylist",
        group="Routing",
        help="Comma-separated substrings; any model whose id contains one is "
        "excluded from routing (case-insensitive). e.g. mxfp8",
    ),
    SettingSpec(
        key="weighted_model_routing",
        env="SMART_ROUTER_WEIGHTED_MODEL_ROUTING",
        type="bool",
        default=False,
        label="Weighted model routing",
        group="Routing",
        help="Rank on price, competence and rolling provider performance. "
        "Replaces the hard speed floor when enabled; keeps model and key restrictions.",
    ),
    SettingSpec(
        key="explicit_only_models",
        env="SMART_ROUTER_EXPLICIT_ONLY_MODELS",
        type="str",
        default="",
        label="Explicit-only models",
        group="Routing",
        help="Comma-separated model ID substrings excluded from automatic picks, "
        "retries and internal helpers. A matching smart-<family> pin or exact "
        "catalog model ID opts in; model denylist and key scopes still apply.",
    ),
    SettingSpec(
        key="agent_denylist",
        env="SMART_ROUTER_AGENT_DENYLIST",
        type="str",
        default="",
        label="Agent-mode denylist",
        group="Routing",
        help="Comma-separated substrings excluded specifically when agent mode "
        "is active (in addition to the model denylist).",
    ),
    SettingSpec(
        key="default_max_tokens",
        env="SMART_ROUTER_DEFAULT_MAX_TOKENS",
        type="int",
        default=4096,
        label="Default max output tokens",
        group="Routing",
        help="Output-token ceiling applied when a request omits max_tokens. "
        "Caps output only — for reasoning models this covers thinking plus the "
        "answer, so too low a value yields empty or truncated replies.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="long_form_max_tokens",
        env="SMART_ROUTER_LONG_FORM_MAX_TOKENS",
        type="int",
        default=32768,
        label="Long-form max output tokens",
        group="Routing",
        help="Output ceiling for a prompt whose answer is a document — a story, "
        "a guide, a lesson, a translation. The ordinary default is sized for a "
        "reply; asking for a short story and getting one paragraph, cut "
        "mid-sentence, is that default doing exactly what it was set to do. "
        "Generous on purpose: this is a ceiling, not a target, and you are billed "
        "for what the model actually writes. Automatically lowered to the chosen "
        "model's own output limit, so a large value here can't produce a request "
        "the provider rejects.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="long_form_min_model_output",
        env="SMART_ROUTER_LONG_FORM_MIN_MODEL_OUTPUT",
        type="int",
        default=8192,
        label="Long-form minimum model capacity",
        group="Routing",
        help="For a document request, prefer a model that can emit at least this "
        "many tokens. Some cheap models cap output at 2–4k no matter what we ask "
        "for, and cheapest-qualified-wins would hand them a story they physically "
        "cannot finish. A preference, not a filter: if no roomier model qualifies, "
        "the cheapest qualified one still answers rather than the request failing. "
        "Set to 0 to rank documents on price alone.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="fit_requested_output",
        env="SMART_ROUTER_FIT_REQUESTED_OUTPUT",
        type="bool",
        default=True,
        label="Pick models that fit the requested reply size",
        group="Routing",
        help="When a request names its own max_tokens, prefer models that can "
        "write that much and still have room for it beside the prompt. Off, the "
        "cheapest qualified model wins and the ask is lowered to fit it, which "
        "cuts long replies off early. A preference, not a filter: an ask no "
        "model can meet still routes. Can cost more, since the cheapest models "
        "are the ones with small output limits.",
    ),
    SettingSpec(
        key="gbrain_context_reserve_tokens",
        env="SMART_ROUTER_GBRAIN_CONTEXT_RESERVE_TOKENS",
        type="int",
        default=4000,
        label="Room kept for memory context (tokens)",
        group="Routing",
        help="Memory (GBrain) context is added to a chat request after the model "
        "is picked, so routing counts this many extra prompt tokens whenever "
        "memory is on. Too low and a request can overfill a small model's "
        "window, which shortens or rejects the reply. 0 counts none.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="prompt_caching",
        env="SMART_ROUTER_PROMPT_CACHING",
        type="bool",
        default=True,
        label="Cache the repeated part of long conversations",
        group="Routing",
        help="Mark the unchanging front of a long request — tool definitions, "
        "system prompt, earlier turns — so Claude models re-read it from cache at "
        "10% of the input price instead of being billed for it again on every "
        "turn. This is measured, not theoretical: 92% of this router's lifetime "
        "spend was one five-minute coding session in which the same growing "
        "prefix was re-billed 52 times. Claude models only (every other family "
        "either caches automatically or not at all), only from the second turn "
        "onward, and only above ~2k tokens, because writing a cache entry costs "
        "25% extra and a one-shot prompt would never read it back. Turn off if "
        "you see cache-related provider errors.",
    ),
    SettingSpec(
        key="web_search_enabled",
        env="SMART_ROUTER_WEB_SEARCH",
        type="bool",
        default=True,
        label="Search the web for current facts and precise references",
        group="Routing",
        help="Search when the classifier requests current information or factual "
        "precision, including named methods, standards, statutes and citations. "
        "Retrieval gives the model sources to check instead of relying only on "
        "training data. Costs about $0.007 per searched request (OpenRouter's web "
        "plugin, billed per search, "
        "not per token). OpenRouter models only — a request routed to a local Ollama "
        "model or to Bedrock answers unsearched, and the X-Web-Search response "
        "header says which happened.",
    ),
    SettingSpec(
        key="web_search_max_results",
        env="SMART_ROUTER_WEB_SEARCH_MAX_RESULTS",
        type="int",
        default=5,
        label="Web results per search",
        group="Routing",
        help="How many search results to put in front of the model. Up to 10 are "
        "included in the per-search price, so lowering this saves nothing — it "
        "only narrows what the model can check. Raising it past 10 costs $0.001 "
        "per extra result and mostly adds prompt tokens.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="chat_rich_output_prompt",
        env="SMART_ROUTER_CHAT_RICH_OUTPUT_PROMPT",
        type="str",
        default=(
            "You are answering in a chat UI that renders your reply as Markdown, "
            "and additionally renders fenced ```html and ```svg blocks as live, "
            "sandboxed previews the reader can open, download, or print. Use them "
            "when a visual genuinely helps — diagrams, charts, tables, timelines, "
            "styled documents — and write self-contained markup with inline CSS. "
            "Sandboxed previews cannot load anything over the network, so draw "
            "with inline SVG or CSS rather than linking to external images, "
            "fonts, or scripts. When asked for a document — a story, a guide, a "
            "lesson — write the whole thing, at the length the request implies, "
            "rather than an outline or an excerpt."
        ),
        label="Chat rich-output prompt",
        group="Routing",
        help="System note prepended to requests from the chat page only, so the "
        "model knows the page renders HTML and SVG previews. Never sent to /v1 API "
        "clients or tool-using requests, where an injected turn would change their "
        "output and then persist in their history. Blank it to send nothing.",
    ),
    SettingSpec(
        key="classifier_model",
        env="SMART_ROUTER_CLASSIFIER_MODEL",
        type="str",
        default="llama3.1:8b",
        label="Classifier model",
        group="Classifier",
        help="Local model used to profile each prompt (which fields it needs and "
        "how deep). Prefer a small non-reasoning instruct model: thinking models "
        "burn the classifier's tiny output budget before emitting the JSON. "
        "Pinned rather than routed (unlike the refine model below) on purpose — "
        "this runs on every request, so changing which model does triage needs a "
        "measured comparison first (scripts/bakeoff_classifier.py). Does not "
        "accept `auto`: routing would pick the highest-scoring free local model, "
        "which is measured to be the worst triage model available.",
        validate=_reject_auto_triage,
    ),
    SettingSpec(
        key="classifier_fallback",
        env="SMART_ROUTER_CLASSIFIER_FALLBACK",
        type="str",
        default="nvidia/nemotron-nano-9b-v2:free",
        label="Classifier fallback model",
        group="Classifier",
        help="Used when the primary classifier model is unavailable.",
    ),
    SettingSpec(
        key="routing_shadow",
        env="SMART_ROUTER_ROUTING_SHADOW",
        type="bool",
        default=False,
        label="Compare keyword routing in shadow mode",
        group="Classifier",
        help="Trace the keyword-only comparison for chat and Responses requests "
        "without changing live routing or forwarding a second request.",
    ),
    SettingSpec(
        key="operations_routing_shadow",
        env="SMART_ROUTER_OPERATIONS_ROUTING_SHADOW",
        type="bool",
        default=False,
        label="Compare Operations routing in shadow mode",
        group="Classifier",
        help="Trace the candidate for recognized Operations requests without "
        "changing live routing or forwarding a second request.",
    ),
    SettingSpec(
        key="operations_shadow_evidence",
        env="SMART_ROUTER_OPERATIONS_SHADOW_EVIDENCE",
        type="str",
        default="{}",
        label="Operations shadow evaluation evidence",
        group="Classifier",
        help="Optional JSON evidence and weights for weighted Operations comparison. "
        "Use only measured, workload-specific data.",
    ),
    SettingSpec(
        key="classifier_budget_ms",
        env="SMART_ROUTER_CLASSIFIER_BUDGET_MS",
        type="int",
        default=0,
        label="Total LLM classifier budget (milliseconds)",
        group="Classifier",
        help="Opt-in wall-clock budget shared by triage, fallback, and refinement. "
        "On expiry, keep completed triage or use the usual keyword fallback. "
        "0 keeps the existing per-attempt timeouts only.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="classifier_refine_model",
        env="SMART_ROUTER_CLASSIFIER_REFINE_MODEL",
        type="str",
        default="auto",
        label="Classifier refine model",
        group="Classifier",
        help="Second-pass profiler, used only when the local classifier reports "
        "high stakes, two or more specialist-depth fields, or frontier depth — "
        "the judgments a small local model gets wrong expensively. Runs only on prompts "
        "already headed for a costly model. `auto` routes it like any other "
        "prompt — cheapest model that clears frontier depth and honors a JSON "
        "schema. A model name pins it instead. Empty disables the second pass.",
    ),
    SettingSpec(
        key="model_profiler_model",
        env="SMART_ROUTER_MODEL_PROFILER_MODEL",
        type="str",
        default="auto",
        label="Model profiler model",
        group="Model profiling",
        help="Model asked to judge what each catalog model is good and bad at, "
        "refining the deterministic profile sync computes from benchmarks. Runs "
        "when you press Refine on the Models page, and after a sync for models it "
        "just added — never on a request path. `auto` routes it like any other "
        "prompt — cheapest model that clears specialist depth and honors a JSON "
        "schema. A model name pins it instead. Empty disables refinement "
        "entirely.",
    ),
    SettingSpec(
        key="model_profiler_limit",
        env="SMART_ROUTER_MODEL_PROFILER_LIMIT",
        type="int",
        default=40,
        label="Models per refine run",
        group="Model profiling",
        help="Ceiling on how many models one Refine run profiles. The catalog "
        "holds hundreds, so runs are bounded and resumable: cheapest models are "
        "profiled first, because the router picks the cheapest qualifying model "
        "and an overstated cheap profile is what wins prompts it shouldn't.",
    ),
    SettingSpec(
        key="model_profiler_on_sync",
        env="SMART_ROUTER_MODEL_PROFILER_ON_SYNC",
        type="bool",
        default=True,
        label="Profile new models on sync",
        group="Model profiling",
        help="After a sync, profile the models it just added (and any whose "
        "vendor description was rewritten), so a new model never routes on a "
        "cue-table guess for long. Bounded by the per-run ceiling above and "
        "billed the same way — one short call per model. Models that only "
        "changed price or benchmark scores are not re-profiled: the stored "
        "judgment is relative, so it survives a new level for free.",
    ),
    SettingSpec(
        key="max_file_mb",
        env="SMART_ROUTER_MAX_FILE_MB",
        type="int",
        default=512,
        label="Max upload size (MB)",
        group="Files",
        help="Largest file accepted by the upload endpoint.",
    ),
    SettingSpec(
        key="ocr_max_pages",
        env="SMART_ROUTER_OCR_MAX_PAGES",
        type="int",
        default=10,
        label="OCR max pages",
        group="Files",
        help="Maximum PDF pages rasterized for OCR text extraction.",
    ),
    SettingSpec(
        key="ocr_dpi",
        env="SMART_ROUTER_OCR_DPI",
        type="int",
        default=150,
        label="OCR DPI",
        group="Files",
        help="Rasterization resolution for OCR; higher is slower but sharper.",
    ),
    *_AGENT_TOOLS_SPECS,
    # ── Public access ───────────────────────────────────────────────────────────
    # An anonymous visitor spends the operator's money, so every setting here is a
    # ceiling and the feature ships off. See public_access.py for the policy these
    # values feed, and why a *degraded* ceiling beats refusing service.
    SettingSpec(
        key="public_chat_enabled",
        env="SMART_ROUTER_PUBLIC_CHAT",
        type="bool",
        default=False,
        label="Allow anonymous chat",
        group="Public access",
        help="Let visitors without an API key use the chat page. The OpenAI API "
        "(/v1) still requires a key — anonymous requests are accepted only from "
        "the chat UI itself (same-origin, with a session cookie). Anonymous "
        "users can never use agent mode, upload files, or see admin pages. "
        "Security-sensitive: this exposes your router, and your bill, to the "
        "public internet.",
        sensitive=True,
    ),
    SettingSpec(
        key="public_daily_budget_usd",
        env="SMART_ROUTER_PUBLIC_DAILY_BUDGET",
        type="float",
        default=1.00,
        label="Anonymous daily spend cap (USD)",
        group="Public access",
        help="Ceiling on what all anonymous traffic may cost per UTC day. Past "
        "it, anonymous users are limited to free and local models rather than "
        "cut off. Set 0 to allow no paid spend at all (free/local only).",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="public_max_tier",
        env="SMART_ROUTER_PUBLIC_MAX_TIER",
        type="int",
        default=3,
        label="Anonymous max cost tier",
        group="Public access",
        help="Most expensive cost tier anonymous traffic may reach while budget "
        "remains (0 = local only, 1 = adds free models, 3 ≈ Haiku, 5 ≈ Sonnet, "
        "8 ≈ Opus). Kept low so no single conversation can drain the daily cap.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="public_degraded_max_tier",
        env="SMART_ROUTER_PUBLIC_DEGRADED_MAX_TIER",
        type="int",
        default=1,
        label="Anonymous max tier once budget is spent",
        group="Public access",
        help="Tier ceiling applied after the daily cap is reached. 1 keeps the "
        "site working on free and local models; 0 restricts it to local only.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="public_max_output_tokens",
        env="SMART_ROUTER_PUBLIC_MAX_OUTPUT_TOKENS",
        type="int",
        default=16384,
        label="Anonymous max output tokens",
        group="Public access",
        help="Hard ceiling on max_tokens for an anonymous request. This is what "
        "bounds how far concurrent requests can overshoot the daily cap, since a "
        "call's real cost is only known after it returns. Deliberately roomy — a "
        "stranger asking for a story should get a whole one, and what actually "
        "bounds the bill is the daily budget, the rate limit, and the tier ceiling "
        "rather than a ceiling that truncates every long answer. Lower it if you "
        "would rather cut replies off than risk a single expensive call.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="public_rl_max_req",
        env="SMART_ROUTER_PUBLIC_RL_MAX_REQ",
        type="int",
        default=30,
        label="Anonymous requests per window",
        group="Public access",
        help="Per-IP request cap inside the rate-limit window (0 = no cap). The "
        "IP is the real defense: a session cookie is trivially discarded.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="public_rl_window_s",
        env="SMART_ROUTER_PUBLIC_RL_WINDOW_S",
        type="int",
        default=3600,
        label="Anonymous rate-limit window (s)",
        group="Public access",
        help="Length of the rolling window for anonymous rate limits.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="public_max_concurrent",
        env="SMART_ROUTER_PUBLIC_MAX_CONCURRENT",
        type="int",
        default=4,
        label="Anonymous concurrent requests",
        group="Public access",
        help="How many anonymous requests may be in flight at once across the "
        "whole deployment (0 = unlimited). Protects the local GPU from being "
        "monopolized, and bounds budget overshoot.",
        validate=_reject_negative,
    ),
    # ── Self-serve accounts ─────────────────────────────────────────────────────
    # Keys anyone can mint for themselves, with no personal information collected.
    # Read the "pool" cap as the actual bill ceiling: signing up is free, so a
    # per-account cap alone buys an abuser N accounts × N caps. See
    # self_signup.py. Ships off.
    SettingSpec(
        key="self_signup_enabled",
        env="SMART_ROUTER_SELF_SIGNUP",
        type="bool",
        default=False,
        label="Let visitors create their own API keys",
        group="Self-serve accounts",
        help="Adds a button that mints an API key on the spot — no email, no "
        "name, nothing to verify. A self-issued key can never use agent mode or "
        "manage anything; it is capped by the two budgets below. Requires an "
        "admin key (SMART_ROUTER_API_KEYS) to be configured. "
        "Security-sensitive: this lets strangers spend your money.",
        sensitive=True,
    ),
    SettingSpec(
        key="self_signup_pool_daily_budget_usd",
        env="SMART_ROUTER_SIGNUP_POOL_DAILY_BUDGET",
        type="float",
        default=2.00,
        label="All self-serve accounts: daily spend cap (USD)",
        group="Self-serve accounts",
        help="THE bill ceiling — what every self-issued key together may cost per "
        "UTC day. Past it they are limited to free and local models rather than "
        "cut off. This is the number that matters: the per-account cap below does "
        "not bound your bill, because anyone can create more accounts.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="self_signup_daily_budget_usd",
        env="SMART_ROUTER_SIGNUP_DAILY_BUDGET",
        type="float",
        default=0.25,
        label="Per self-serve account: daily spend cap (USD)",
        group="Self-serve accounts",
        help="What one self-issued key may cost per UTC day, so a single heavy "
        "user can't drain the pool above and leave nothing for anyone else. "
        "Fairness between accounts, not protection from them.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="self_signup_max_tier",
        env="SMART_ROUTER_SIGNUP_MAX_TIER",
        type="int",
        default=3,
        label="Self-serve max cost tier",
        group="Self-serve accounts",
        help="Most expensive cost tier a self-issued key may reach while budget "
        "remains (0 = local only, 1 = adds free models, 3 ≈ Haiku, 5 ≈ Sonnet, "
        "8 ≈ Opus). Read live, so lowering it applies to keys that already exist.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="self_signup_degraded_max_tier",
        env="SMART_ROUTER_SIGNUP_DEGRADED_MAX_TIER",
        type="int",
        default=1,
        label="Self-serve max tier once budget is spent",
        group="Self-serve accounts",
        help="Tier ceiling applied once either daily cap above is reached. 1 keeps "
        "these accounts working on free and local models; 0 restricts them to local.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="self_signup_max_output_tokens",
        env="SMART_ROUTER_SIGNUP_MAX_OUTPUT_TOKENS",
        type="int",
        default=16384,
        label="Self-serve max output tokens",
        group="Self-serve accounts",
        help="Hard ceiling on max_tokens for a self-issued key's request. This is "
        "what bounds how far concurrent requests can overshoot the daily caps, "
        "since a call's real cost is only known after it returns. Roomy enough for "
        "a whole document, because truncating one to save a fraction of a cent is "
        "a bad trade; the daily caps are what bound the bill.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="self_signup_rl_max_req",
        env="SMART_ROUTER_SIGNUP_RL_MAX_REQ",
        type="int",
        default=60,
        label="Self-serve requests per window",
        group="Self-serve accounts",
        help="Request cap per key inside the window below (0 = no cap). Baked into "
        "each key when it is created, so changing it affects new keys only.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="self_signup_rl_window_s",
        env="SMART_ROUTER_SIGNUP_RL_WINDOW_S",
        type="int",
        default=3600,
        label="Self-serve rate-limit window (s)",
        group="Self-serve accounts",
        help="Length of the rolling window for a self-issued key's rate limit. "
        "0 disables its rate limit entirely.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="self_signup_max_accounts",
        env="SMART_ROUTER_SIGNUP_MAX_ACCOUNTS",
        type="int",
        default=100,
        label="Maximum self-serve accounts",
        group="Self-serve accounts",
        help="How many self-issued keys may exist at once (0 = unlimited). "
        "Creating one is free and scriptable, so this is how you say 'I'll take "
        "fifty users, not five thousand'.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="voice_native_model",
        env="SMART_ROUTER_VOICE_NATIVE_MODEL",
        type="str",
        default="openrouter/openai/gpt-audio-mini",
        label="Native-voice model",
        group="Voice",
        help="The audio-in/audio-out model used by 🔊 Talk (admin only). Unlike "
        "every other model choice here this one is NOT routed — barely any model "
        "emits audio, so there is nothing to choose between on price. "
        "openai/gpt-audio-mini is roughly $0.11 an hour of conversation; "
        "openai/gpt-audio sounds better and is roughly $1.70. Both bill audio "
        "tokens, which the usage page reads from the provider rather than from "
        "the text rate.",
    ),
    SettingSpec(
        key="tts_model",
        env="SMART_ROUTER_TTS_MODEL",
        type="str",
        default="openrouter/elevenlabs/eleven-v3",
        label="Text-to-speech model",
        group="Voice",
        help="The model behind /v1/audio/speech (OpenAI-compatible). Must be an "
        "ElevenLabs or other OpenAI-compatible TTS route exposed by OpenRouter. "
        "Admin-only. OpenRouter's ElevenLabs models support voices and "
        "bracketed delivery tags like [whispering].",
    ),
    SettingSpec(
        key="elevenlabs_annual_cost_usd",
        env="ELEVENLABS_ANNUAL_COST_USD",
        type="float",
        default=235.40,
        label="ElevenLabs annual subscription (USD)",
        group="Voice",
        help="Your annual bill, including tax if desired. Shown divided by 12; separate from router request costs.",
        validate=_validate_subscription_cost,
    ),
    SettingSpec(
        key="elevenlabs_api_key",
        env="ELEVENLABS_API_KEY",
        type="str",
        default="",
        label="ElevenLabs API key",
        group="Voice",
        help="Direct ElevenLabs key for custom voice design and MP3 generation. "
        "Saved server-side and applied immediately. A key added to OpenRouter "
        "is not available to these tools. Leave the field blank to keep the current key.",
        sensitive=True,
        secret=True,
    ),
    SettingSpec(
        key="stt_model",
        env="SMART_ROUTER_STT_MODEL",
        type="str",
        default="openrouter/elevenlabs/scribe-v2",
        label="Speech-to-text model",
        group="Voice",
        help="The model behind /v1/audio/transcriptions (OpenAI-compatible). "
        "Scribe v2 adds speaker diarization in verbose_json responses. "
        "Admin-only.",
    ),
    SettingSpec(
        key="min_tokens_per_second",
        env="SMART_ROUTER_MIN_TOKENS_PER_SECOND",
        type="int",
        default=0,
        label="Throughput floor (tokens/sec)",
        group="Routing",
        help="Skip models this deployment has measured generating slower than "
        "this. 0 (the default) is off. Throughput is measured from your own "
        "traffic rather than read from a catalog, because it is not a property of "
        "the model alone — the same local weights run at whatever speed this "
        "machine manages. A model with no measurement yet is never skipped, so "
        "the floor cannot lock out a model before it has had a chance to prove "
        "itself; it only removes ones with real evidence against them, and a "
        "demoted model returns after a few good runs. Useful when a free local "
        "model keeps winning on price and then takes a minute to answer.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="tps_staleness_days",
        env="SMART_ROUTER_TPS_STALENESS_DAYS",
        type="int",
        default=30,
        label="Forget measured speeds older than (days)",
        group="Routing",
        help="How long a measured throughput figure stays trusted. Past this it is "
        "discarded and the model goes back to being unmeasured — which the "
        "throughput floor exempts — so it gets traffic again and re-measures "
        "itself. This is what stops the floor being a one-way ratchet: a model it "
        "excludes receives no requests, so nothing would ever redeem it, and one "
        "bad afternoon on a provider would look identical to a permanently slow "
        "model. It is also why changing machines needs no detection — the figures "
        "the old hardware produced simply expire. 0 disables expiry, which trusts "
        "a measurement forever; don't, unless you never change anything.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="assumed_local_tps",
        env="SMART_ROUTER_ASSUMED_LOCAL_TPS",
        type="int",
        default=0,
        label="Assumed speed of unmeasured local models (tokens/sec)",
        group="Routing",
        help="What to assume a local (Ollama) model generates at before it has "
        "been measured here. 0 (the default) assumes nothing and lets the "
        "throughput floor exempt it until it has been called once. Set this when "
        "you already know your own hardware is the slow part: local decode speed "
        "is bounded by memory bandwidth, and a workstation's is an order of "
        "magnitude below a datacenter GPU's, so 'local is slower' is a safe prior "
        "in a way that no per-model catalog figure would be. A real measurement "
        "always wins over this number — it only fills the gap before one exists, "
        "which is why it costs nothing to set it pessimistically. Read a starting "
        "value off the Speed column in Models rather than guessing, and revisit it "
        "if you change machines.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="classifier_context_chars",
        env="SMART_ROUTER_CLASSIFIER_CONTEXT_CHARS",
        type="int",
        default=4000,
        label="Conversation context given to the classifier (characters)",
        group="Routing",
        help="How much of the earlier conversation the prompt classifier reads "
        "along with the newest message. 0 profiles the last message alone, which "
        "is right for a first turn and wrong for every turn after it: an agentic "
        "session's user turns are routinely 'you do it' or 'continue', three words "
        "that profile as trivial general knowledge while the implementation work "
        "they refer to is invisible — so the hardest turn of a session gets routed "
        "to the cheapest model in the catalog. Only user turns are included, never "
        "the assistant's replies, so the classifier profiles the request and not "
        "its own answer. Costs tokens on every request, since triage runs in front "
        "of all of them: raise it if follow-ups are still under-routed, lower it if "
        "classification latency starts showing up in replies. Too high on a client "
        "that changes subject often will over-route — the old topic keeps voting.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="classifier_followup_cache",
        env="SMART_ROUTER_CLASSIFIER_FOLLOWUP_CACHE",
        type="bool",
        default=True,
        label="Reuse the profile for bare follow-ups ('continue', 'ok')",
        group="Routing",
        help="When the newest message is only a go-ahead — 'continue', 'ok', "
        "'you do it', 'yes' — reuse the profile that routed the previous turn of "
        "the same conversation instead of classifying it again. The demand hasn't "
        "changed, so the classifier call (and any refine call) is pure latency and "
        "overhead. Any other turn, including a short new question, is classified "
        "as usual, as is any turn where tools or images change. Reused profiles "
        "show as e.g. 'llm+cache' in X-Classifier and the Usage page.",
    ),
    SettingSpec(
        key="min_tool_health",
        env="SMART_ROUTER_MIN_TOOL_HEALTH",
        type="int",
        default=0,
        label="Tool-loop health floor (%)",
        group="Routing",
        help="Skip models that stall when handed tools, measured from your own "
        "traffic. 0 (the default) is off — the figure is still measured and shown "
        "in Models, so you can watch it before letting it route. A stall is a turn "
        "that was given tools and came back with neither a tool call nor a real "
        "answer; answering in prose is not a stall, since that is the right reply "
        "to a question that merely happened to have tools attached. This exists "
        "because the catalog's agentic index only covers models someone "
        "benchmarked, and no local model is among them — so the tool-loop filter "
        "was structurally blind to exactly the models most likely to fail. A model "
        "with no measurement yet is never skipped, and a demoted one recovers "
        "after a few clean turns or when its reading expires. 70 is a reasonable "
        "first setting: it removes models that stall more often than not.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="reject_routing",
        env="SMART_ROUTER_REJECT_ROUTING",
        type="bool",
        default=True,
        label="Route on reject rate",
        group="Routing",
        help="Use each model's reject rate, per request type, as a qualification "
        "ceiling and a tiebreak. A reject is a re-ask: the user sent a follow-up "
        "that redoes the same request, which says the previous answer missed. A "
        "conversation that simply ends counts as neither a reject nor a move-on, "
        "since silence could mean satisfied or gone. Off disables both the "
        "ceiling and the tiebreak (exploration is governed by its own setting).",
    ),
    SettingSpec(
        key="max_reject_rate",
        env="SMART_ROUTER_MAX_REJECT_RATE",
        type="int",
        default=20,
        label="Max reject rate (%)",
        group="Routing",
        help="A model whose reject rate in a request type is above this is skipped "
        "for that type. Only applies once the model has at least 'Min outcomes' "
        "outcomes (rejects plus move-ons) in that request type; below that it is "
        "unproven and exempt, so new models are never shut out before they have "
        "had a fair trial.",
        validate=_reject_outside_percent,
    ),
    SettingSpec(
        key="reject_min_outcomes",
        env="SMART_ROUTER_REJECT_MIN_OUTCOMES",
        type="int",
        default=20,
        label="Min outcomes before the reject ceiling applies",
        group="Routing",
        help="How many outcomes (rejects plus move-ons; silence is not counted) a "
        "model needs in a request type before its reject rate is trusted enough "
        "to enforce the max reject rate. Below this the model is unproven and "
        "exempt from the ceiling.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="reject_window_days",
        env="SMART_ROUTER_REJECT_WINDOW_DAYS",
        type="int",
        default=30,
        label="Reject-rate window (days)",
        group="Routing",
        help="Only outcomes from the last this-many days count toward a model's "
        "reject rate, so a model that improved (or regressed) is judged on "
        "recent behaviour rather than its whole history.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="explore_percent",
        env="SMART_ROUTER_EXPLORE_PERCENT",
        type="int",
        default=5,
        label="Exploration share (%)",
        group="Routing",
        help="Share of requests sent to a cheaper, still-unproven model so it can "
        "earn outcomes and a reject rate. 0 turns exploration off. Exploration "
        "never happens on high-stakes requests, whatever this is set to.",
        validate=_reject_outside_percent,
    ),
    SettingSpec(
        key="explore_margin",
        env="SMART_ROUTER_EXPLORE_MARGIN",
        type="float",
        default=0.05,
        label="Exploration score margin",
        group="Routing",
        help="How far below the capability bar (on the 0-1 score scale, e.g. 0.05) "
        "an unproven model that is cheaper than the normal pick may score and "
        "still be tried. A score distance, not a price fraction. Only used when "
        "exploration is on.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="tool_probe_max_cost",
        env="SMART_ROUTER_TOOL_PROBE_MAX_COST",
        type="int",
        default=20,
        label="Tool-call probe: max output price ($/M)",
        group="Routing",
        help="After a sync, the router hands each new OpenRouter model one trivial "
        "tool task and checks it answers with a real tool call, not prose like "
        "<function=…>. Models that don't are kept out of tool-bearing requests. "
        "Costs a fraction of a cent per model; models priced above this per "
        "million output tokens are skipped. 0 turns probing off.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="provider_circuit_enabled",
        env="SMART_ROUTER_PROVIDER_CIRCUIT_ENABLED",
        type="bool",
        default=False,
        label="Provider availability circuits",
        group="Routing",
        help="Opt-in process-local provider outage protection for Chat/Responses and agent rounds. "
        "Opens on transport errors, HTTP429 or5xx; permits one recovery probe. "
        "Does not change model semantic health. Restart clears these circuits.",
    ),
    SettingSpec(
        key="circuit_openrouter_failures",
        env="SMART_ROUTER_CIRCUIT_OPENROUTER_FAILURES",
        type="int",
        default=5,
        label="openrouter circuit failure threshold",
        group="Routing",
        help="Positive provider circuit parameter; values below one are treated as one.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="circuit_openrouter_recovery_seconds",
        env="SMART_ROUTER_CIRCUIT_OPENROUTER_RECOVERY_SECONDS",
        type="int",
        default=60,
        label="openrouter circuit recovery seconds",
        group="Routing",
        help="Positive provider circuit parameter; values below one are treated as one.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="circuit_ollama_failures",
        env="SMART_ROUTER_CIRCUIT_OLLAMA_FAILURES",
        type="int",
        default=3,
        label="ollama circuit failure threshold",
        group="Routing",
        help="Positive provider circuit parameter; values below one are treated as one.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="circuit_ollama_recovery_seconds",
        env="SMART_ROUTER_CIRCUIT_OLLAMA_RECOVERY_SECONDS",
        type="int",
        default=30,
        label="ollama circuit recovery seconds",
        group="Routing",
        help="Positive provider circuit parameter; values below one are treated as one.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="circuit_bedrock_failures",
        env="SMART_ROUTER_CIRCUIT_BEDROCK_FAILURES",
        type="int",
        default=10,
        label="bedrock circuit failure threshold",
        group="Routing",
        help="Positive provider circuit parameter; values below one are treated as one.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="circuit_bedrock_recovery_seconds",
        env="SMART_ROUTER_CIRCUIT_BEDROCK_RECOVERY_SECONDS",
        type="int",
        default=120,
        label="bedrock circuit recovery seconds",
        group="Routing",
        help="Positive provider circuit parameter; values below one are treated as one.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="failover_attempts",
        env="SMART_ROUTER_FAILOVER_ATTEMPTS",
        type="int",
        default=2,
        label="Failover attempts",
        group="Routing",
        help="How many times to re-route a request to the next-best model when "
        "the one picked fails before sending anything (a 4xx/5xx from the "
        "provider, or a connection error). Every failure is recorded with its "
        "status and the provider's own message. 0 turns failover off.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="failure_cooldown_minutes",
        env="SMART_ROUTER_FAILURE_COOLDOWN_MINUTES",
        type="int",
        default=10,
        label="Failing-model cooldown (minutes)",
        group="Routing",
        help="A model that fails twice inside this window is left out of routing "
        "until the window passes, so a broken model costs one slow request "
        "instead of one per request. 0 disables the cooldown.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="typed_failure_cooldowns",
        env="SMART_ROUTER_TYPED_FAILURE_COOLDOWNS",
        type="bool",
        default=True,
        label="Cooldown by failure type",
        group="Routing",
        help="Rest a failing model by why it failed. Out of credit (402, or a "
        "quota/balance error) benches it for an hour after one failure; a rate "
        "limit (429) benches it for the provider's Retry-After, or a minute, "
        "after one failure; anything else keeps the twice-in-the-window rule "
        "above. A model that fails the same way again soon after coming back "
        "rests twice as long each time, up to 8x (6 hours at most). Off restores "
        "the plain twice-in-the-window rule for every failure.",
    ),
    SettingSpec(
        key="cache_affinity",
        env="SMART_ROUTER_CACHE_AFFINITY",
        type="str",
        default="shadow",
        label="Keep a conversation on one model",
        group="Routing",
        help="Prompt caching makes a long conversation's repeated context cheap, "
        "but only on the model that cached it. When a turn would switch models "
        "and the previous turn's model still clears this turn's bar, 'on' keeps "
        "the previous model; 'shadow' (the default) only logs a cache_affinity "
        "trace event saying what it would have done; 'off' does neither. Only "
        "applies above the minimum context below and within the price ratio.",
        validate=_expect_affinity_mode,
    ),
    SettingSpec(
        key="cache_affinity_min_tokens",
        env="SMART_ROUTER_CACHE_AFFINITY_MIN_TOKENS",
        type="int",
        default=4000,
        label="Model affinity: minimum context (tokens)",
        group="Routing",
        help="Below this estimated request size there is too little cached "
        "context to be worth keeping, so routing picks freely. Providers only "
        "cache prompts past roughly 1-4k tokens.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="cache_affinity_max_price_ratio",
        env="SMART_ROUTER_CACHE_AFFINITY_MAX_PRICE_RATIO",
        type="float",
        default=4.0,
        label="Model affinity: max price ratio",
        group="Routing",
        help="Keep the previous model only if its input price is at most this "
        "many times the new pick's. Cached input is billed at roughly 10-25% of "
        "list price, so up to about 4x can still come out cheaper; a free or "
        "local new pick is never overridden by a paid previous model.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="tool_stall_max_tokens",
        env="SMART_ROUTER_TOOL_STALL_MAX_TOKENS",
        type="int",
        default=96,
        label="Legacy tool-stall token threshold (unused)",
        group="Routing",
        help="Retained for compatibility with saved settings. Tool health now counts "
        "empty replies and recognized unexecutable tool-call text as stalls; "
        "nonempty final answers are independent of token count. This value no "
        "longer changes classification.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="cost_quality_bias",
        env="SMART_ROUTER_COST_QUALITY_BIAS",
        type="int",
        default=0,
        label="Prefer capability over cost (%)",
        group="Routing",
        help="How much to pay for headroom among models that ALL already clear "
        "the prompt's bar. 0 (the default) is strict cheapest-first: the coarse "
        "cost tier decides, so a free local model beats a $0.31 cloud one no "
        "matter how much stronger the cloud model is — which is how a slow local "
        "model wins work it only barely qualifies for. 100 ignores price and "
        "takes the most capable. In between, price and headroom are weighed "
        "together, price on a log scale because the catalog spans $0 to $487 per "
        "1M tokens while headroom spans 0.00 to 0.30. Try 30-40 if local models "
        "are winning too much. Note this buys measured *capability*, not speed — "
        "nothing in the catalog measures tokens/sec — but the practical effect is "
        "to move work off your own hardware and onto hosted models. With "
        "weighted model routing on, 0 keeps that mode's own price/headroom "
        "split, and higher values shift weight from price to headroom.",
        validate=_reject_outside_percent,
    ),
    SettingSpec(
        key="max_requirement_bump",
        env="SMART_ROUTER_MAX_REQUIREMENT_BUMP",
        type="float",
        default=0.08,
        label="Max requirement bump",
        group="Routing",
        help="Most that stakes, precision and breadth together can add to a "
        "prompt's bar. At 0.08 (the default) specialist work with every bump "
        "lands exactly on the frontier bar (0.93), so it can only go to Opus-class "
        "models. 0.06 tops specialist work out at 0.91, just under Sonnet-5. "
        "Explicit frontier prompts are not affected. Try a value in shadow first "
        "(next setting).",
        validate=_expect_bump_cap,
    ),
    SettingSpec(
        key="shadow_max_requirement_bump",
        env="SMART_ROUTER_SHADOW_MAX_REQUIREMENT_BUMP",
        type="str",
        default="",
        label="Shadow-test a max requirement bump",
        group="Routing",
        help="A candidate value for Max requirement bump, such as 0.06. Each "
        "request also picks a model with this cap and logs both picks as a "
        "bump_cap_shadow trace event, without changing live routing or calling "
        "a second model. Empty (the default) is off. Summarize with "
        "scripts/summarize_bump_shadow.py.",
        validate=_expect_optional_bump_cap,
    ),
    SettingSpec(
        key="orchestrator_canary_model",
        env="SMART_ROUTER_ORCHESTRATOR_CANARY_MODEL",
        type="str",
        default="",
        label="Orchestrator canary model",
        group="Measurement",
        help="One named tool-capable model to try on a slice of orchestrator "
        "traffic. Name it exactly as the catalog does. Ignored unless the percent "
        "below is above zero. The same capability and loop-health checks apply; "
        "a turn it does not qualify for falls back to the normal capable pool.",
    ),
    SettingSpec(
        key="orchestrator_canary_percent",
        env="SMART_ROUTER_ORCHESTRATOR_CANARY_PERCENT",
        type="int",
        default=0,
        label="Orchestrator canary share (%)",
        group="Measurement",
        help="What share of orchestrator requests the canary above takes "
        "(0 = off, which is the default). Start small: this is your editor's "
        "main loop, and a model that mishandles a tool call costs you a turn. "
        "Compare cost per request on the Usage page, and turn on turn capture "
        "below to compare what the two actually did.",
        validate=_reject_negative,
    ),
    SettingSpec(
        key="capture_turn_percent",
        env="SMART_ROUTER_CAPTURE_TURN_PERCENT",
        type="int",
        default=0,
        label="Capture tool-loop turns (%)",
        group="Measurement",
        help="Sample this share of your own tool-bearing requests to "
        "~/.smart_ai_router_captures.jsonl, so "
        "`bakeoff_orchestrator.py --replay` can judge a candidate on turns that "
        "really happened. The prompt is written to disk verbatim — file "
        "contents and all — so: only the admin user is ever captured (not "
        "configurable), only requests that carry tools, and of the reply only "
        "its tool calls, never its prose. 0 = off.",
        sensitive=True,
        validate=_reject_negative,
    ),
    SettingSpec(
        key="github_issues_enabled",
        env="SMART_ROUTER_GITHUB_ISSUES",
        type="bool",
        default=False,
        label="File reports as GitHub issues",
        group="Feedback",
        help="Also open an issue on the repo below for every report filed from "
        "the ⚑ Feedback button. Reports are always stored locally first, so a "
        "bad token or a GitHub outage costs you the issue, never the report.",
        sensitive=True,
    ),
    SettingSpec(
        key="github_repo",
        env="SMART_ROUTER_GITHUB_REPO",
        type="str",
        default="",
        label="GitHub repository",
        group="Feedback",
        help="owner/name of the repo that receives the issues.",
        validate=_expect_owner_slash_name,
    ),
    SettingSpec(
        key="github_token",
        env="SMART_ROUTER_GITHUB_TOKEN",
        type="str",
        default="",
        label="GitHub token",
        group="Feedback",
        help="A fine-grained token with Issues: write on that repo alone. It can "
        "open issues as you, so give it nothing else.",
        sensitive=True,
    ),
    SettingSpec(
        key="github_include_transcript",
        env="SMART_ROUTER_GITHUB_TRANSCRIPT",
        type="bool",
        default=False,
        label="Put the conversation in the issue",
        group="Feedback",
        help="Off by default, and think before turning it on: a report carries "
        "the whole chat, and an issue is public. Left off, the issue cites the "
        "local report id and the transcript stays on this machine.",
        sensitive=True,
    ),
    # ── Public address ─────────────────────────────────────────────────────────
    # How a client should reach this router from another machine. A deployment
    # fact rather than application behavior, but a setting rather than an env var
    # for the reason settings.py exists at all: it is edited in the UI, by whoever
    # runs the router, and it is worth changing without a redeploy.
    SettingSpec(
        key="public_base_url",
        env="SMART_ROUTER_PUBLIC_BASE_URL",
        type="str",
        default="",
        label="Public base URL",
        group="Public address",
        help="The address clients should point at, shown in the dashboard's "
        "Connect-a-client block — e.g. https://router.example.com. Include the "
        "/v1 suffix; that is the part most clients need and the part most often "
        "omitted. Set this when the router is reached by a hostname, a tunnel, or "
        "a reverse proxy, since the address in the browser bar is whatever the "
        "reader happens to be using and is wrong for everyone else. Leave it "
        "empty on a plain local install, where the bar is already right.",
        validate=_expect_http_url,
    ),
)

_BY_KEY: dict[str, SettingSpec] = {s.key: s for s in SPECS}

# The store is bound once at app startup. Unbound (e.g. in unit tests that only
# exercise env fallback) resolution skips the DB layer entirely.
_store: MatrixStore | None = None


def bind_store(store: MatrixStore | None) -> None:
    """Point the settings layer at the live store (called from create_app)."""
    global _store
    _store = store


_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


def _coerce(spec: SettingSpec, raw: str) -> Any:
    """Parse a stored/env string into the spec's type, falling back to the
    default on malformed input rather than raising into a request path."""
    if spec.type == "bool":
        return raw.strip().lower() in _TRUE
    if spec.type == "int":
        try:
            return int(raw)
        except (TypeError, ValueError):
            return spec.default
    if spec.type == "float":
        try:
            return float(raw)
        except (TypeError, ValueError):
            return spec.default
    return raw


def _raw(key: str) -> str | None:
    """Resolve the raw string for a key via DB → env, or None if neither set."""
    spec = _BY_KEY[key]
    if _store is not None:
        db_val = _store.get_setting(key)
        if db_val is not None:
            return db_val
    env_val = os.environ.get(spec.env)
    if env_val is not None:
        return env_val
    return None


def get(key: str) -> Any:
    """Typed value for a setting: DB → env → default."""
    spec = _BY_KEY[key]
    raw = _raw(key)
    if raw is None:
        return spec.default
    return _coerce(spec, raw)


def get_str(key: str) -> str:
    return str(get(key))


def get_int(key: str) -> int:
    return int(get(key))


def get_bool(key: str) -> bool:
    return bool(get(key))


def source(key: str) -> str:
    """Where the effective value comes from: 'db', 'env', or 'default'.

    Used by the settings API so the UI can show whether a value is overriding
    an env var or still falling back."""
    spec = _BY_KEY[key]
    if _store is not None and _store.get_setting(key) is not None:
        return "db"
    if os.environ.get(spec.env) is not None:
        return "env"
    return "default"


def effective() -> list[dict]:
    """All settings with their spec metadata + current value + source, for the
    UI form and the GET endpoint."""
    out: list[dict] = []
    for spec in SPECS:
        out.append(
            {
                "key": spec.key,
                "label": spec.label,
                "group": spec.group,
                "help": spec.help,
                "type": spec.type,
                "value": "" if spec.secret else get(spec.key),
                "default": spec.default,
                "env": spec.env,
                "source": source(spec.key),
                "sensitive": spec.sensitive,
                "secret": spec.secret,
                "configured": bool(get(spec.key)) if spec.secret else False,
            }
        )
    return out


def normalize(key: str, value: Any) -> str:
    """Validate + serialize an incoming API value to its stored string form.

    Raises ValueError if the key is unknown or the value doesn't fit the type.
    """
    spec = _BY_KEY.get(key)
    if spec is None:
        raise ValueError(f"unknown setting {key!r}")
    if spec.secret:
        if (
            not isinstance(value, str)
            or len(value) > 512
            or any(c in value for c in "\r\n")
        ):
            raise ValueError(
                f"{key} expects a single-line credential of at most 512 characters"
            )
        return value.strip()
    if spec.type == "bool":
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, str) and value.strip().lower() in _TRUE | _FALSE:
            return "true" if value.strip().lower() in _TRUE else "false"
        raise ValueError(f"{key} expects a boolean")
    if spec.type == "int":
        try:
            text = str(int(value))
        except (TypeError, ValueError):
            raise ValueError(f"{key} expects an integer")
    elif spec.type == "float":
        try:
            text = repr(float(value))
        except (TypeError, ValueError):
            raise ValueError(f"{key} expects a number")
    else:
        text = str(value)
    # Applied to every type, not just str: a value can be well-typed and still
    # wrong (a negative spend cap, `auto` for the triage model).
    if spec.validate is not None:
        spec.validate(text)
    return text


def apply(updates: dict[str, Any]) -> None:
    """Persist a batch of setting updates (validated). Requires a bound store."""
    if _store is None:
        raise RuntimeError("settings store not bound")
    for key, value in updates.items():
        _store.set_setting(key, normalize(key, value))
