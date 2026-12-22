"""Route handlers — mounted onto the FastAPI app by create_app()."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from smart_ai_router import github_issues as _github
from smart_ai_router import settings as _settings
from smart_ai_router import public_access as _public
from smart_ai_router import self_signup as _signup
from smart_ai_router.apikeys import display_prefix, generate_key, hash_key
from smart_ai_router.models import ApiKey, ProviderConfig
from smart_ai_router.scope import parse_scope
from smart_ai_router.taxonomy import FIELD_KEYS, normalize_profile, profile_from_labels
from smart_ai_router.api.schemas import (
    ApiKeyCreatedResponse,
    ApiKeyCreateRequest,
    ApiKeyEnabledRequest,
    ApiKeyLimitsRequest,
    ApiKeyResponse,
    ApplyUpdateResponse,
    CapabilitiesResponse,
    CostRequest,
    CostResponse,
    ModelSpecResponse,
    OverviewFlow,
    OverviewMine,
    OverviewResponse,
    OverviewSystem,
    ProfileRefineRequest,
    ProfileRefineResponse,
    ProviderRequest,
    ProviderResponse,
    RouteRequest,
    RouteResponse,
    SettingResponse,
    SettingsResponse,
    SettingsUpdateRequest,
    SyncRequest,
    SyncResponse,
    UpdateStatusResponse,
    UsageSummaryResponse,
    WhoAmIResponse,
)

api_router = APIRouter()


def _router_instance(request: Request):
    return request.app.state.capability_router


def _is_admin(request: Request) -> bool:
    """Whether this caller holds the admin identity.

    The "admin" identity is set by the middleware for an env
    (SMART_ROUTER_API_KEYS) key. When no keys are configured at all the router is
    open (first-run), and everyone counts as admin — otherwise you could never
    mint the first key.
    """
    if (getattr(request.state, "user", "") or "") == "admin":
        return True
    # An anonymous visitor is never an admin, even on a deployment with no keys
    # configured. Without this, turning on public chat on a first-run install
    # would hand the internet the Keys page.
    if getattr(request.state, "is_anon", False):
        return False
    # Nor is a key someone minted for themselves. The check below can't catch this
    # on its own — it asks whether any keys exist, and a self-issued key *is* one —
    # but stating it outright means the answer never depends on that coincidence.
    if _signup.is_signup_user(getattr(request.state, "user", "") or ""):
        return False
    return (
        not os.environ.get("SMART_ROUTER_API_KEYS", "").strip()
        and not request.app.state.capability_router.all_api_keys()
    )


def _require_admin(request: Request) -> None:
    """Guard admin-only surfaces (keys, providers, models catalog, sync, updates,
    brain-wide GBrain ops). A per-user DB key authenticates but must not reach
    operator controls — see the guest/user/admin access matrix in docs and the
    UI's `data-admin` / `data-user` tab gating.
    """
    if _is_admin(request):
        return
    raise HTTPException(
        status_code=403,
        detail="This endpoint requires an admin key (SMART_ROUTER_API_KEYS).",
    )


@api_router.post("/route", response_model=RouteResponse)
def route(body: RouteRequest, request: Request):
    cr = _router_instance(request)

    # A caller that names fields gets profile matching; one that sends only the
    # legacy label pair is adapted to a single-field profile, which reproduces
    # the old single-bar behavior exactly.
    if body.domains:
        profile = normalize_profile(
            {
                "domains": [d.model_dump() for d in body.domains],
                "demands": body.demands,
                "stakes": body.stakes,
            }
        )
        if profile is None:
            raise HTTPException(
                status_code=422,
                detail="No recognized field in `domains`. Valid fields: "
                + ", ".join(FIELD_KEYS),
            )
    else:
        profile = profile_from_labels(body.domain, body.complexity)

    try:
        decision = cr.select(
            profile,
            needs_tools=body.needs_tools,
            needs_vision=body.needs_vision,
            est_tokens=body.est_tokens,
            exclude=set(body.exclude) if body.exclude else None,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    domain, complexity = profile.legacy_labels()
    return RouteResponse(
        model=decision.model,
        profile=profile.describe(),
        requirements=decision.requirements,
        scores=decision.scores,
        qualified=decision.qualified,
        why=decision.explain(),
        domain=domain,
        complexity=complexity,
    )


@api_router.get("/models", response_model=list[ModelSpecResponse])
def list_models(request: Request):
    # Dashboard Models tab / catalog management — admin only. Chat clients use
    # /v1/models (OpenAI-compatible), which stays available to any authenticated
    # caller including guests when public chat is on.
    _require_admin(request)
    cr = _router_instance(request)
    return [_to_response(s) for s in cr.all_models()]


@api_router.get("/models/{model_id:path}", response_model=ModelSpecResponse)
def get_model(model_id: str, request: Request):
    _require_admin(request)
    cr = _router_instance(request)
    spec = cr.get_model(model_id)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Model {model_id!r} not found")
    return _to_response(spec)


@api_router.get("/capabilities", response_model=CapabilitiesResponse)
def capabilities(request: Request):
    """What this deployment can do right now, derived live from the reachable
    model matrix. Narrowed to the caller's scope when a per-user key is used, so
    a scoped client sees only the features its allowed models provide.
    """
    cr = _router_instance(request)
    record = getattr(request.state, "api_key", None)
    scope = None
    if record is not None:
        parsed = parse_scope(record.scope_models, record.max_tier)
        scope = parsed if parsed.is_restricted else None
    caps = cr.capabilities(scope=scope)
    return CapabilitiesResponse(
        vision=caps.vision,
        tools=caps.tools,
        max_context_k=caps.max_context_k,
        model_count=caps.model_count,
        providers=list(caps.providers),
    )


@api_router.get("/profile-coverage")
def profile_coverage(request: Request):
    """How much of the catalog's profile *shape* has been judged.

    Routing quality rests on model profiles: benchmarks own the level, the cue
    table plus the optional LLM rater own the shape. This reports, per model,
    whether its shape is LLM-rated, cue-table-only, or flat — where flat is the
    signature of a vendor blurb that matched no cue, the case profile routing
    exists to eliminate. Read-only and cheap; admin-only because the counts
    describe the whole catalog.
    """
    _require_admin(request)
    return _router_instance(request).profile_coverage()


def _whoami(**fields) -> WhoAmIResponse:
    """One whoami answer, with the flags every branch shares filled in.

    Whether feedback becomes a public issue is a property of the deployment, not
    of who is asking, so it is added here rather than repeated in each branch.
    """
    public = _github.enabled()
    return WhoAmIResponse(
        reports_public=public,
        reports_public_transcript=public
        and _settings.get_bool("github_include_transcript"),
        **fields,
    )


@api_router.get("/whoami", response_model=WhoAmIResponse)
def whoami(request: Request):
    """Who the current key authenticates as, for the UI to display.

    Reads the identity the auth middleware attached to the request:
      - "admin"  → the env/root key (SMART_ROUTER_API_KEYS); may manage keys.
      - a per-user label → a generated DB key; shows the label + key prefix.
      - ""       → open (no-auth) mode, when no keys are configured at all.
    Never exposes the secret — only a label and the non-secret prefix.
    """
    user = getattr(request.state, "user", "") or ""
    key_prefix = getattr(request.state, "key_prefix", "") or ""

    # An anonymous visitor: a real (per-session) identity, but not authenticated
    # and never an admin. Reported before the generic per-user branch below
    # because the session id is not something to display.
    if getattr(request.state, "is_anon", False):
        cr = _router_instance(request)
        return _whoami(
            authenticated=False,
            kind="anon",
            is_admin=False,
            anon=True,
            degraded=_public.budget_status(cr).degraded,
            agent_available=False,
        )

    if user == "admin":
        return _whoami(authenticated=True, kind="admin", user="admin", is_admin=True)
    if _signup.is_signup_user(user):
        # A real authenticated identity, but a capped and unvetted one, and the UI
        # needs to know both: `degraded` so it can explain a sudden drop in answer
        # quality, `agent_available` so it doesn't offer a button that 403s.
        cr = _router_instance(request)
        return _whoami(
            authenticated=True,
            kind="user",
            user=user,
            key_prefix=key_prefix,
            self_serve=True,
            degraded=_signup.budget_status(cr, user).degraded,
            agent_available=False,
        )
    if user:
        return _whoami(
            authenticated=True, kind="user", user=user, key_prefix=key_prefix
        )
    # No identity: either open mode (no keys configured) or an unauthenticated
    # request that slipped through an open path. Report first-run admin ability
    # so the UI knows whether the Keys page is usable.
    no_keys_configured = (
        not os.environ.get("SMART_ROUTER_API_KEYS", "").strip()
        and not _router_instance(request).all_api_keys()
    )
    return _whoami(authenticated=False, kind="open", is_admin=no_keys_configured)


@api_router.post("/sync", response_model=SyncResponse)
async def sync(body: SyncRequest, request: Request):
    """Fetch provider catalogs, then profile whatever the sync just introduced.

    The catalog fetch is blocking I/O, so it runs in a worker thread rather than
    on the event loop; the profiling pass that follows is genuinely concurrent.
    Admin-only: a per-user key must not be able to mutate the shared model matrix.
    """
    _require_admin(request)
    cr = _router_instance(request)
    result = await run_in_threadpool(
        cr.sync,
        openrouter_key=body.openrouter_key,
        ollama_base_url=body.ollama_base_url,
        timeout=body.timeout,
    )

    # Post-sync lifecycle: rating new models and probing tool support. Extracted
    # to one helper so every sync path shares the same best-effort rules.
    profiled, pending = await _after_sync(
        cr,
        result,
        profile=body.profile,
        admin=_is_admin(request),
        user=getattr(request.state, "user", "") or "",
    )

    return SyncResponse(
        added=result.added,
        updated=result.updated,
        unchanged=result.unchanged,
        removed=result.removed,
        total=result.total,
        errors=result.errors,
        profiled=profiled,
        profile_pending=pending,
    )


@api_router.post("/tool-probe")
async def tool_probe(request: Request, limit: int = 200, retest: bool = False):
    """Probe models for real tool-calling now, instead of waiting for the next
    sync. `retest` re-probes models that already have a recent verdict.
    Admin-only: it spends a few cents of the operator's provider credit."""
    _require_admin(request)
    from smart_ai_router.tool_probe import probe_models

    return await probe_models(
        _router_instance(request), limit=max(1, min(limit, 500)), retest=retest
    )


def _rater_target(cr, pinned: str = "") -> tuple[str, str, str, str] | None:
    """(base_url, api_key, model, why) for the model profiler, or None if there
    is no rater to use.

    None means "don't profile": either the setting is empty (profiling off) or
    nothing in the catalog qualifies to rate models. Both callers treat that as a
    reason to skip rather than an error.

    `pinned` overrides the choice for a single run — the Refine endpoint's `model`
    field, which is how an admin tries a specific rater without changing settings.

    Raises HTTPException when the chosen model can't actually be reached — no
    provider configured for it, or one configured without a key. That is a real,
    fixable setup problem for someone who pressed Refine, so it propagates there;
    the sync path catches it, because a sync must not fail over an optional
    profiling pass.
    """
    from smart_ai_router import helper_models as _helpers
    from smart_ai_router.api.proxy import _resolve_provider

    choice = (
        _helpers.HelperChoice(model=pinned, why="requested for this run", pinned=True)
        if pinned
        else _helpers.resolve(_helpers.PROFILER, cr)
    )
    if choice is None:
        return None
    base_url, api_key, real_model = _resolve_provider(choice.model, cr)
    # A hosted provider with no key would 401 once per model in the run. Said
    # plainly here instead, because it is fixable on the Providers page — and
    # because _resolve_provider hands back a keyless base URL rather than
    # raising, which is right for the proxy (a request can carry its own key)
    # and wrong for a burst the router initiates itself. Local providers
    # legitimately have no key, so only the remote ones are checked.
    if not api_key and not choice.model.startswith("ollama/"):
        raise HTTPException(
            status_code=422,
            detail=(
                f"No API key for the provider behind {real_model!r}. "
                "Add one on the Providers page."
            ),
        )
    return base_url, api_key, real_model, choice.why


async def _after_sync(
    cr,
    result,
    *,
    profile: bool | None,
    admin: bool,
    user: str,
):
    """After a catalog sync, update profiles and probe tool support.

    1. Rate models whose profile evidence changed (see _profile_new_models).
    2. Fire the tool-call probe so a fresh catalog quickly learns real health.

    Both passes are best-effort: any error is appended to ``result.errors`` but
    never fails the sync itself. Returns ``(profiled_report, pending)`` mirroring
    the fields in ``SyncResponse``.
    """
    # Profile new/changed models ------------------------------------------------
    profiled, pending = await _profile_new_models(
        cr,
        result,
        profile,  # request override or None to fall back to setting
        admin=admin,
        user=user,
    )

    # Probe tool-calling --------------------------------------------------------
    try:
        from smart_ai_router.tool_probe import probe_models

        await probe_models(cr)
    except Exception as exc:  # noqa: BLE001
        # Optional pass: record but never fail the sync.
        result.errors.append(f"tool probe failed: {exc}")

    return profiled, pending


async def _profile_new_models(
    cr, result, override: bool | None, *, admin: bool = True, user: str = ""
) -> tuple[ProfileRefineResponse | None, int]:
    """Profile the models a sync just introduced. Never fails the sync.

    A new model arrives with a profile shaped by a cue table reading a marketing
    blurb, and the router starts sending it traffic immediately — so waiting for
    someone to notice and press Refine is waiting with a known-bad profile in
    play. This closes that window without touching models whose stored judgment
    is still valid (see sync._needs_profiling).

    Returns (report, pending) where `pending` counts models that warranted
    profiling but exceeded this run's ceiling, so a bounded run can say so
    instead of looking complete.

    Everything here is best-effort: a sync's job is to get the catalog right, and
    it has done that by the time we are called. A profiler that is unconfigured,
    unreachable, or broken must not turn a successful sync into a failed request.
    """
    from smart_ai_router import llm_profiler

    enabled = (
        override
        if override is not None
        else _settings.get_bool("model_profiler_on_sync")
    )
    if not enabled or not result.needs_profiling:
        return None, 0
    if not admin:
        # Refine is admin-only because it spends money; a sync that quietly did
        # the same thing would be a way around that gate. Non-admins still get
        # the catalog, and the models keep their deterministic profiles.
        return None, len(result.needs_profiling)

    try:
        rater = _rater_target(cr)
    except HTTPException:
        # The chosen rater's provider isn't configured. A sync must survive that.
        rater = None
    if rater is None:
        # No rater available — disabled in settings, or nothing in the catalog
        # qualifies. Not an error here: the sync itself succeeded, and the models
        # keep the deterministic profiles it just computed.
        return None, len(result.needs_profiling)
    base_url, api_key, real_model, why = rater

    limit = llm_profiler.profiler_limit()
    try:
        out = await cr.refine_model_profiles(
            base_url=base_url,
            api_key=api_key,
            model=real_model,
            rater_why=why,
            # The caller already narrowed this to models whose shape evidence
            # changed, which includes re-rating a model whose description was
            # rewritten — so the "skip already-rated" filter must not apply.
            only_missing=False,
            only_values=set(result.needs_profiling),
            limit=limit,
            user=user,
        )
    except Exception as exc:  # noqa: BLE001 - a sync must survive any of this
        result.errors.append(f"profiling after sync failed: {exc}")
        return None, len(result.needs_profiling)

    considered = int(out.get("enrich", {}).get("considered") or 0)
    return ProfileRefineResponse(**out), max(
        0, len(result.needs_profiling) - considered
    )


@api_router.post("/models/profile", response_model=ProfileRefineResponse)
async def refine_profiles(body: ProfileRefineRequest, request: Request):
    """Refine model profiles with an LLM, and report the routing effect.

    Admin-only and never on a request path: this spends money on one call per
    model profiled. `dry_run` computes the same answer — including the audit of
    which real routed prompts would change model — and writes nothing, which is
    the intended way to look before committing.

    422 when there is no rater to run it with, since that is a fixable setup
    problem rather than a failed run.
    """
    _require_admin(request)

    cr = _router_instance(request)
    rater = _rater_target(cr, pinned=(body.model or "").strip())
    if rater is None:
        raise HTTPException(
            status_code=422,
            detail="No model available to profile with. Set 'Model profiler "
            "model' to auto (and sync the catalog) or name a model explicitly.",
        )
    base_url, api_key, real_model, why = rater
    since = (
        datetime.now(timezone.utc) - timedelta(days=max(0, body.audit_days))
    ).isoformat()
    out = await cr.refine_model_profiles(
        base_url=base_url,
        api_key=api_key,
        model=real_model,
        rater_why=why,
        only_missing=body.only_missing,
        limit=body.limit,
        dry_run=body.dry_run,
        audit_since=since,
        user=getattr(request.state, "user", "") or "",
    )
    return ProfileRefineResponse(**out)


@api_router.post("/cost", response_model=CostResponse)
def cost(body: CostRequest, request: Request):
    cr = _router_instance(request)
    cost_usd = cr.cost_for(body.model, body.prompt_tokens, body.completion_tokens)
    return CostResponse(model=body.model, cost_usd=cost_usd)


@api_router.get("/usage", response_model=UsageSummaryResponse)
def usage(request: Request, days: int = 30, hours: int | None = None):
    """Aggregated usage for the dashboard.

    Scoped like conversations: the admin identity sees all users (with a
    by_user breakdown); a per-user key sees only its own rows. Open (no-auth)
    mode has caller "", which matches the ""-owner rows written in that mode.

    The window is `hours` when given, else `days` — clamped to 1 hour … 1 year
    either way. Two parameters rather than one because a day is the wrong unit
    for "what has this deployment been doing since lunch" and `days` is already
    a public query param: an external caller's ?days=7 has to keep working, and
    ?days=0.25 is a worse way to ask for six hours than ?hours=6.
    """
    cr = _router_instance(request)
    caller = getattr(request.state, "user", "") or ""
    is_admin = caller == "admin"
    span_h = hours if hours is not None else days * 24
    span_h = max(1, min(span_h, 365 * 24))
    since = (datetime.now(timezone.utc) - timedelta(hours=span_h)).isoformat()
    scope_user = None if is_admin else caller
    return cr.usage_summary(user=scope_user, since_ts=since)


@api_router.get("/model-failures")
def model_failures(request: Request, hours: int = 24, limit: int = 200):
    """Dispatches that failed before replying — which model, the provider's status
    and own message, and where the request went instead. Admin-only: the detail is
    the provider's raw error text."""
    _require_admin(request)
    since = (
        datetime.now(timezone.utc) - timedelta(hours=max(1, min(hours, 24 * 30)))
    ).isoformat()
    return _router_instance(request).recent_model_failures(
        since, max(1, min(limit, 1000))
    )


# ── Dashboard overview ────────────────────────────────────────────────────────


def _system_shape(cr) -> OverviewSystem:
    """What this deployment can do: catalog size, capability coverage, key count.

    Deliberately the same for every caller. A per-user key is not an operator and
    cannot see Providers, Keys or Settings, but "is this router real, and what
    can it route to" is not an operator secret -- it is the thing they have to be
    able to see to decide whether to use it. So this reads the catalog (which
    /api/models already exposes to any key) and reports shape, never
    configuration: no keys, no URLs, no enabled/disabled state, nothing to probe.
    """
    specs = cr.all_models()
    providers = {p.name for p in cr.all_providers() if p.enabled}
    tiers: dict[str, int] = {}
    for s in specs:
        tiers[str(s.cost)] = tiers.get(str(s.cost), 0) + 1
    keys = cr.all_api_keys()
    return OverviewSystem(
        models=len(specs),
        providers=sorted({s.provider for s in specs if s.provider}),
        providers_enabled=len(providers),
        tool_capable=sum(1 for s in specs if s.tools),
        vision_capable=sum(1 for s in specs if s.vision),
        reasoning=sum(1 for s in specs if s.reasoning),
        free_or_local=sum(1 for s in specs if s.cost <= 1),
        cost_tiers=tiers,
        max_context=max((s.ctx_k for s in specs), default=0) * 1000,
        max_output=max((s.max_output for s in specs), default=0),
        active_keys=sum(1 for k in keys if k.enabled),
        total_keys=len(keys),
    )


def _flow(
    cr, *, since: str, user: str | None, usage: dict, errors: int
) -> OverviewFlow:
    """One traffic block: volume, spend, failures, and the cheap-vs-escalated split.

    `usage` and `errors` are passed in rather than re-derived: the caller has
    already paid for exactly this scope, and asking the store a second time for
    the same numbers is a second full table scan per block on a page load that
    fires several of these at once. `errors` cannot come from `usage` at all --
    usage_summary has no column for it -- which is why the per-user rollup is
    the source for both.

    The split is the honest version of the router's pitch. "Cheap" is a tier the
    catalog assigns, and what is left over is escalated -- deliberately *not*
    equated to "went to Claude", because the escalation test in proxy.py is
    `claude in model.lower()`, which would misreport a non-Claude expensive model
    as cheap. So a request is cheap when the catalog priced it at tier <= 2,
    escalated when priced above that, and a request whose model has left the
    catalog is counted in neither rather than guessed into one.
    """
    totals = usage["totals"]
    cheap = cr.cheap_model_requests(since_ts=since, user=user)
    priced = cr.priced_model_requests(since_ts=since, user=user)

    savings: float | None = None
    premium: float | None = None
    if priced:
        # Both halves describe the priced subset, so the subtraction can't be
        # skewed by rows whose price is unknown. `totals["cost_usd"]` deliberately
        # does NOT appear here: it spans a superset of these rows, and using it
        # would let one unpriced request erase a real saving.
        pair = cr.premium_equivalent_cost(since_ts=since, user=user)
        if pair is not None:
            premium, actual = pair
            savings = max(0.0, premium - actual)

    return OverviewFlow(
        requests=totals["requests"],
        cost_usd=totals["cost_usd"],
        prompt_tokens=totals["prompt_tokens"],
        completion_tokens=totals["completion_tokens"],
        errors=errors,
        cheap_requests=cheap,
        # Never negative: the counts come from different queries, so guard rather
        # than assume the two are exactly complementary.
        escalated_requests=max(0, priced - cheap),
        premium_equivalent_usd=premium,
        savings_usd=savings,
    )


@api_router.get("/overview", response_model=OverviewResponse)
def overview(request: Request, days: int = 30):
    """Everything the dashboard's first screen shows, in one round trip.

    The page used to assemble its own numbers from /api/models and /api/usage.
    That forced two sequential fetches before anything could render, and none of
    the cross-cutting figures -- the cheap-vs-escalated split, the premium
    baseline, the caller's rank -- could be computed at all, because they need
    both halves at once.

    Scoping: `system_flow` is always every user, because "how busy is this router"
    is the deployment's number and the page shows it to everyone. `mine` is always
    the caller alone -- including for an admin, whose own row is a real row with
    its own rank among everyone else's. An open (no-key) install has caller "",
    which is exactly how its usage rows are written, so it scopes correctly too.
    """
    cr = _router_instance(request)
    caller = getattr(request.state, "user", "") or ""

    span_days = max(1, min(days, 365))
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=span_days)).isoformat()

    system = _system_shape(cr)
    rows = cr.overview_flows(since_ts=since)["by_user"]
    mine_row = next((r for r in rows if r["key"] == caller), None)
    # Tenure is the one figure that must NOT be windowed. Every other number here
    # answers "what happened in these N days", but this answers "how long have I
    # been using this" — and reading it off the windowed rollup would make every
    # returning user look brand new the moment the window is shorter than their
    # history. The unbounded scan is a full table walk, so it runs only for the
    # caller's own row rather than for the whole user base.
    lifetime = cr.overview_flows(since_ts="")["by_user"]
    mine_all_time = next((r for r in lifetime if r["key"] == caller), None)

    system_usage = cr.usage_summary(user=None, since_ts=since)
    mine_usage = cr.usage_summary(user=caller, since_ts=since)
    system_flow = _flow(
        cr,
        since=since,
        user=None,
        usage=system_usage,
        errors=sum(r["errors"] for r in rows),
    )
    mine_flow = _flow(
        cr,
        since=since,
        user=caller,
        usage=mine_usage,
        errors=mine_row["errors"] if mine_row else 0,
    )

    # Rank is by spend over the window, across users who actually sent something.
    # Computed from the same per-user rows the caller's own block is built from,
    # so the two can never disagree about what the caller spent. Keyed off the
    # lifetime row as well as the windowed one, so a user whose traffic predates
    # the window is still ranked rather than silently showing no standing.
    ranked = sorted(
        (r for r in rows if r["requests"] > 0), key=lambda r: -r["cost_usd"]
    )
    rank = (
        next((i + 1 for i, r in enumerate(ranked) if r["key"] == caller), None)
        if (mine_row or mine_all_time)
        else None
    )

    # "Days since first request", read from unbounded history so it cannot be
    # capped at span_days — see the lifetime rollup above.
    days_since = None
    if mine_all_time and mine_all_time["first_ts"]:
        try:
            first = datetime.fromisoformat(mine_all_time["first_ts"])
            if first.tzinfo is None:
                first = first.replace(tzinfo=timezone.utc)
            days_since = max(0, (now - first).days)
        except ValueError:
            # A timestamp this store cannot parse is not worth failing the page
            # over; every other figure in the block is still correct without it.
            days_since = None

    oh_cost = system_usage["overhead"]["totals"]["cost_usd"]
    bill = oh_cost + system_flow.cost_usd
    requests = mine_flow.requests

    unavailable = ""
    if not system_flow.requests:
        unavailable = "no traffic recorded yet"
    elif system_flow.savings_usd is None:
        unavailable = "catalog prices unknown for the models used"

    return OverviewResponse(
        window_days=span_days,
        modalities=mine_usage["by_modality"],
        system=system,
        system_flow=system_flow,
        mine=OverviewMine(
            **mine_flow.model_dump(),
            days_since_first=days_since,
            rank=rank,
            users_ranked=len(ranked),
            cheap_share=(mine_flow.cheap_requests / requests) if requests else 0.0,
            avg_cost_per_request=(mine_flow.cost_usd / requests) if requests else 0.0,
            top_models=sorted(mine_usage["by_model"], key=lambda r: -r["cost_usd"])[:5],
            active_days=mine_all_time["active_days"] if mine_all_time else 0,
        ),
        overhead_cost_usd=oh_cost,
        overhead_share=(oh_cost / bill) if bill else 0.0,
        classifier_mix=mine_usage["by_classifier"],
        savings_unavailable=unavailable,
        # The operator-declared address, if any. Empty means unset, and the page
        # falls back to the reader's own origin — right for a plain local install,
        # wrong for everyone else, which is why an operator can override it.
        public_base_url=_settings.get_str("public_base_url").strip(),
    )


# ── Providers ─────────────────────────────────────────────────────────────────


@api_router.get("/providers", response_model=list[ProviderResponse])
def list_providers(request: Request):
    # Provider configs include API keys — admin only.
    _require_admin(request)
    cr = _router_instance(request)
    return [_to_provider_response(p) for p in cr.all_providers()]


@api_router.get("/providers/{name}", response_model=ProviderResponse)
def get_provider(name: str, request: Request):
    _require_admin(request)
    cr = _router_instance(request)
    cfg = cr.get_provider(name)
    if cfg is None:
        raise HTTPException(status_code=404, detail=f"Provider {name!r} not found")
    return _to_provider_response(cfg)


@api_router.put("/providers/{name}", response_model=ProviderResponse)
def upsert_provider(name: str, body: ProviderRequest, request: Request):
    _require_admin(request)
    if name != body.name:
        raise HTTPException(
            status_code=422,
            detail="URL name and body name must match",
        )
    cr = _router_instance(request)
    cfg = ProviderConfig(
        name=body.name,
        kind=body.kind,
        enabled=body.enabled,
        api_key=body.api_key,
        base_url=body.base_url,
        timeout=body.timeout,
    )
    cr.upsert_provider(cfg)
    return _to_provider_response(cfg)


@api_router.delete("/providers/{name}", status_code=204)
def delete_provider(name: str, request: Request):
    _require_admin(request)
    cr = _router_instance(request)
    found = cr.delete_provider(name)
    if not found:
        raise HTTPException(status_code=404, detail=f"Provider {name!r} not found")


# ── Settings (UI-managed runtime config) ────────────────────────────────────────


def _settings_with_advisories(request: Request) -> list[SettingResponse]:
    """Effective settings, each annotated with any advisory about its value.

    Type validation already happens on write. This is the other half: values that
    are well-formed but won't work in *this* deployment — a classifier model that
    was never pulled, or one whose catalog row says it thinks. Those fail silently
    at runtime by design (profiling degrades, the request still succeeds), so the
    Settings page is the one place an operator can be told before it costs them.
    """
    from smart_ai_router.llm_classifier import classifier_advisory

    cr = _router_instance(request)
    try:
        advisories = {"classifier_model": classifier_advisory(cr.all_models())}
    except Exception:  # noqa: BLE001 — an advisory must never break the page
        advisories = {}
    # Self-serve signup can be switched on and still refuse every request — most
    # importantly on a deployment with no admin key, where allowing it would lock
    # the operator out. Silent refusal reads as a broken button, so say it here.
    try:
        if _settings.get_bool("self_signup_enabled"):
            advisories["self_signup_enabled"] = _signup.lockout_reason(cr)
    except Exception:  # noqa: BLE001
        pass
    return [
        SettingResponse(**s, warning=advisories.get(s["key"], ""))
        for s in _settings.effective()
    ]


@api_router.get("/voice-subscription")
def voice_subscription(request: Request):
    """Read account-wide credit usage; never generate audio or change billing."""
    _require_admin(request)
    import httpx

    annual = float(_settings.get("elevenlabs_annual_cost_usd"))
    result = {"annual_cost_usd": annual, "monthly_cost_usd": round(annual / 12, 2)}
    key = _settings.get_str("elevenlabs_api_key").strip()
    if not key:
        return {
            **result,
            "available": False,
            "message": "Add your ElevenLabs key in Settings → Voice.",
        }
    try:
        with httpx.Client(timeout=10.0) as client:
            response = client.get(
                "https://api.elevenlabs.io/v1/user/subscription",
                headers={"xi-api-key": key},
            )
        if response.status_code != 200:
            return {
                **result,
                "available": False,
                "message": f"ElevenLabs subscription unavailable (HTTP {response.status_code}). Check key permissions.",
            }
        data = response.json()
        used, limit = data.get("character_count"), data.get("character_limit")
        return {
            **result,
            "available": True,
            "tier": data.get("tier"),
            "credits_used": used,
            "credit_limit": limit,
            "credits_remaining": max(0, limit - used)
            if isinstance(used, int) and isinstance(limit, int)
            else None,
            "reset_unix": data.get("next_character_count_reset_unix"),
            "current_overage": data.get("current_overage"),
        }
    except (httpx.HTTPError, ValueError, TypeError):
        return {
            **result,
            "available": False,
            "message": "Could not read ElevenLabs subscription. Try refreshing.",
        }


@api_router.get("/settings", response_model=SettingsResponse)
def get_settings(request: Request):
    """Effective runtime settings + metadata for the Settings page.

    Admin-gated (same rule as key management): these change application behavior
    for everyone, and a per-user key must not read/alter deployment policy.
    """
    _require_admin(request)
    return SettingsResponse(settings=_settings_with_advisories(request))


@api_router.put("/settings", response_model=SettingsResponse)
def update_settings(body: SettingsUpdateRequest, request: Request):
    """Persist a batch of setting changes; applied live (no restart).

    Values are validated/coerced per each setting's type; an unknown key or a
    value that doesn't fit its type is a 422.
    """
    _require_admin(request)
    try:
        _settings.apply(body.updates)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return SettingsResponse(settings=_settings_with_advisories(request))


# ── API keys (per-user auth) ────────────────────────────────────────────────────


@api_router.get("/keys", response_model=list[ApiKeyResponse])
def list_api_keys(request: Request):
    _require_admin(request)
    cr = _router_instance(request)
    return [_to_api_key_response(k) for k in cr.all_api_keys()]


@api_router.post("/keys", response_model=ApiKeyCreatedResponse, status_code=201)
def create_api_key(body: ApiKeyCreateRequest, request: Request):
    _require_admin(request)
    if not body.user.strip():
        raise HTTPException(status_code=422, detail="user must not be empty")
    cr = _router_instance(request)
    plaintext = generate_key()
    record = ApiKey(
        key_hash=hash_key(plaintext),
        user=body.user.strip(),
        key_prefix=display_prefix(plaintext),
        enabled=True,
        scope_models=body.scope_models,
        max_tier=body.max_tier,
        rl_window_s=body.rl_window_s,
        rl_max_req=body.rl_max_req,
        rl_max_tokens=body.rl_max_tokens,
        is_admin=body.is_admin,
        max_output_tokens=body.max_output_tokens,
        default_max_tokens=body.default_max_tokens,
        failover_attempts=body.failover_attempts,
    )
    created = cr.create_api_key(record)
    # Only place the plaintext key is ever exposed — the caller must save it now.
    return ApiKeyCreatedResponse(
        key=plaintext, **_to_api_key_response(created).model_dump()
    )


@api_router.put("/keys/{key_prefix}/enabled", response_model=ApiKeyResponse)
def set_api_key_enabled(key_prefix: str, body: ApiKeyEnabledRequest, request: Request):
    _require_admin(request)
    cr = _router_instance(request)
    if not cr.set_api_key_enabled(key_prefix, body.enabled):
        raise HTTPException(status_code=404, detail=f"Key {key_prefix!r} not found")
    match = next((k for k in cr.all_api_keys() if k.key_prefix == key_prefix), None)
    return _to_api_key_response(match)


@api_router.put("/keys/{key_prefix}/limits", response_model=ApiKeyResponse)
def set_api_key_limits(key_prefix: str, body: ApiKeyLimitsRequest, request: Request):
    """Change a key's limit profile in place; only the fields sent change.

    How each tool gets its own ceilings: give it its own key, then loosen or
    tighten that key here without touching anyone else's, or the settings.
    """
    _require_admin(request)
    cr = _router_instance(request)
    changes = body.model_dump(exclude_none=True)
    updated = cr.update_api_key_limits(key_prefix, **changes)
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Key {key_prefix!r} not found")
    return _to_api_key_response(updated)


@api_router.get("/limits")
def limits_report(request: Request, days: int = 30):
    """How often requests ran into limits, per key and model, over `days`.

    Cut-off replies and lowered output ceilings come from the usage log; provider
    refusals (context too long, rate limits, out of credit) from model failures.
    Admin-only: it names every key's traffic.
    """
    _require_admin(request)
    cr = _router_instance(request)
    days = min(max(1, days), 365)
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    report = cr.limits_report(since)
    return {"days": days, "since": since, **report}


@api_router.delete("/keys/{key_prefix}", status_code=204)
def delete_api_key(key_prefix: str, request: Request):
    _require_admin(request)
    cr = _router_instance(request)
    if not cr.delete_api_key(key_prefix):
        raise HTTPException(status_code=404, detail=f"Key {key_prefix!r} not found")


@api_router.post("/keys/{key_prefix}/recreate", response_model=ApiKeyCreatedResponse)
def recreate_api_key(key_prefix: str, request: Request):
    """Rotate a key's secret in place, keeping its user/scope/limits/enabled.

    Mints a fresh plaintext key, replaces the stored hash + prefix, and returns
    the new plaintext ONCE (same as creation). The old secret immediately stops
    working — the recovery path for a lost or leaked key, without ever storing
    plaintext.
    """
    _require_admin(request)
    cr = _router_instance(request)
    plaintext = generate_key()
    updated = cr.recreate_api_key(
        key_prefix, new_hash=hash_key(plaintext), new_prefix=display_prefix(plaintext)
    )
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Key {key_prefix!r} not found")
    return ApiKeyCreatedResponse(
        key=plaintext, **_to_api_key_response(updated).model_dump()
    )


# ── Updates ───────────────────────────────────────────────────────────────────


@api_router.get("/updates", response_model=UpdateStatusResponse)
def get_update_status(request: Request, fetch: bool = True):
    # Applying an update restarts the router — admin only.
    _require_admin(request)
    from smart_ai_router import updates

    return updates.source_update_status(fetch=fetch)


@api_router.post("/updates/apply", response_model=ApplyUpdateResponse)
def apply_update(request: Request):
    _require_admin(request)
    from smart_ai_router import updates

    return updates.apply_source_update()


def _to_api_key_response(k) -> ApiKeyResponse:
    return ApiKeyResponse(
        user=k.user,
        key_prefix=k.key_prefix,
        enabled=k.enabled,
        scope_models=k.scope_models,
        max_tier=k.max_tier,
        rl_window_s=k.rl_window_s,
        rl_max_req=k.rl_max_req,
        rl_max_tokens=k.rl_max_tokens,
        is_admin=bool(getattr(k, "is_admin", False)),
        max_output_tokens=int(getattr(k, "max_output_tokens", 0) or 0),
        default_max_tokens=int(getattr(k, "default_max_tokens", 0) or 0),
        failover_attempts=int(getattr(k, "failover_attempts", -1)),
        created_at=k.created_at,
        last_used_at=k.last_used_at,
    )


def _to_provider_response(cfg) -> ProviderResponse:
    return ProviderResponse(
        name=cfg.name,
        kind=cfg.kind,
        enabled=cfg.enabled,
        api_key=cfg.api_key,
        base_url=cfg.base_url,
        timeout=cfg.timeout,
    )


def _to_response(spec) -> ModelSpecResponse:
    return ModelSpecResponse(
        value=spec.value,
        provider=spec.provider,
        cost=spec.cost,
        ctx_k=spec.ctx_k,
        tools=spec.tools,
        vision=spec.vision,
        structured_outputs=spec.structured_outputs,
        reasoning=spec.reasoning,
        reliability=spec.reliability,
        cost_input=spec.cost_input,
        cost_output=spec.cost_output,
        agentic=spec.agentic,
        observed_tps=spec.observed_tps,
        observed_tool_health=spec.observed_tool_health,
        competence=spec.competence,
        profile=spec.profile,
        description=spec.description,
        profile_ratings=spec.profile_ratings,
        profile_note=spec.profile_note,
    )
