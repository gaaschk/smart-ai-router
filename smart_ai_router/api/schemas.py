"""Pydantic request/response models for the REST API."""

from __future__ import annotations

from pydantic import BaseModel, Field


class DomainNeedRequest(BaseModel):
    """One field the prompt reaches into, and how deep it goes."""

    field: str = Field(..., description="a key of taxonomy.FIELDS")
    depth: str = Field(
        "practitioner", description="surface | practitioner | specialist | frontier"
    )


class RouteRequest(BaseModel):
    """Either shape works: a full profile (preferred) or the legacy label pair.

    `domains` is what route() actually matches on — it names the fields the
    prompt needs and how deep into each, and a model must clear the bar on every
    one. `domain`/`complexity` remain for callers that only speak the old
    vocabulary; they are adapted to a single-field profile. When both are sent,
    the profile wins.
    """

    domain: str = Field("", description="coding | docs | reasoning | general (legacy)")
    complexity: str = Field(
        "", description="trivial | moderate | hard | expert (legacy)"
    )
    domains: list[DomainNeedRequest] = Field(default_factory=list)
    demands: list[str] = Field(
        default_factory=list,
        description="factual_precision | quantitative | long_synthesis | agentic",
    )
    stakes: str = Field("low", description="low | medium | high")
    needs_tools: bool = False
    needs_vision: bool = False
    est_tokens: int = 0
    exclude: list[str] = Field(default_factory=list)


class RouteResponse(BaseModel):
    """The pick, plus enough of the reasoning to audit it.

    `qualified` is False when nothing available cleared every bar and the pick is
    the closest miss — callers should treat such an answer's specifics as
    unverified rather than assume competence.
    """

    model: str
    profile: str = Field(
        "", description="human-readable demand, e.g. 'Law @ specialist'"
    )
    requirements: dict[str, float] = Field(default_factory=dict)
    scores: dict[str, float] = Field(
        default_factory=dict, description="the chosen model's score per required field"
    )
    qualified: bool = True
    why: str = ""
    domain: str = ""
    complexity: str = ""


class ModelSpecResponse(BaseModel):
    value: str
    provider: str
    cost: int
    ctx_k: int
    tools: bool
    vision: bool
    structured_outputs: bool = Field(
        default=False,
        description=(
            "honors a response_format json_schema, so a reply can be constrained "
            "to a shape; required for the router's own helper calls"
        ),
    )
    reasoning: bool = Field(
        default=False,
        description="emits thinking tokens before the answer",
    )
    reliability: float
    cost_input: float
    cost_output: float
    agentic: float = Field(
        default=0.0,
        description=(
            "measured tool-loop stamina, 0-1; 0 = never measured (most of the "
            "catalog), which the router treats as exempt rather than incapable"
        ),
    )
    observed_tps: float = Field(
        default=0.0,
        description=(
            "completion tokens/sec this model has actually delivered on this "
            "deployment, as a moving average over real traffic; 0 = never "
            "measured, which the router treats as exempt"
        ),
    )
    observed_tool_health: float = Field(
        default=0.0,
        description=(
            "share of tool-bearing turns this model answered with either a tool "
            "call or a real reply, as a moving average over this deployment's own "
            "traffic; 0 = never measured, which the router treats as exempt. "
            "Distinct from `agentic`: that is a benchmark someone else ran, this is "
            "what happened here"
        ),
    )
    competence: dict[str, float]
    profile: dict[str, float] = Field(
        default_factory=dict, description="per-taxonomy-field capability scores"
    )
    description: str = ""
    profile_ratings: dict[str, str] = Field(
        default_factory=dict,
        description="LLM-judged relative strengths per field; empty = rules only",
    )
    profile_note: str = Field(
        default="", description="one-line rationale from the profile rater"
    )


class ProfileRefineRequest(BaseModel):
    """Ask an LLM to refine model profiles (admin, Models page → Refine)."""

    limit: int = Field(
        default=0, description="max models to profile; 0 = the configured default"
    )
    only_missing: bool = Field(
        default=True, description="skip models that already carry LLM ratings"
    )
    dry_run: bool = Field(
        default=False,
        description="compute and report changes without writing anything",
    )
    model: str | None = Field(
        default=None,
        description="pin the rater for this run instead of routing to it",
    )
    audit_days: int = Field(
        default=30,
        description="window of routed traffic to replay when auditing the change",
    )


class ProfileRefineResponse(BaseModel):
    """What a refine run did, and what it would change about routing."""

    enrich: dict
    audit: dict


class SyncRequest(BaseModel):
    openrouter_key: str | None = None
    ollama_base_url: str | None = None
    timeout: int = 15
    profile: bool | None = Field(
        default=None,
        description="profile newly added models with an LLM; None follows the "
        "'Profile new models on sync' setting",
    )


class SyncResponse(BaseModel):
    added: int
    updated: int
    unchanged: int
    removed: int
    total: int
    errors: list[str]
    # Present only when a sync-triggered profiling pass actually ran. Same shape
    # as the Refine endpoint's response, so the UI renders it with one function.
    profiled: ProfileRefineResponse | None = None
    # Models that warranted profiling but fell outside this run's ceiling. Never
    # silently dropped: a bounded run that says nothing reads as "all done".
    profile_pending: int = 0


class CapabilitiesResponse(BaseModel):
    vision: bool
    tools: bool
    max_context_k: int
    model_count: int
    providers: list[str]


class CostRequest(BaseModel):
    model: str
    prompt_tokens: int
    completion_tokens: int


class CostResponse(BaseModel):
    model: str
    cost_usd: float | None


# ── Usage summary (dashboard) ─────────────────────────────────────────────────


class UsageBucket(BaseModel):
    """Aggregated counters, shared by the totals block and every group-by row."""

    requests: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    estimated_rows: int = 0  # rows whose tokens were locally estimated


class UsageGroupRow(UsageBucket):
    """One group-by row: `key` is the model / date / user / dom/complexity."""

    key: str = ""


class RejectRow(BaseModel):
    """Re-ask counts for one model in one request-type bucket."""

    model: str
    bucket: str
    n: int
    rejects: int
    moved_on: int
    reject_rate: float
    smoothed_rate: float
    explored_n: int = 0
    explored_rejects: int = 0


class UsageOverhead(BaseModel):
    """The router's own spend: prompt classification, the refine pass, model
    profiling. Separate from the user-traffic aggregates because it is not user
    traffic — nobody requested these calls — but it is on the same bill, and it
    used to be missing from this response entirely."""

    totals: UsageBucket = Field(default_factory=UsageBucket)
    by_kind: list[UsageGroupRow] = Field(default_factory=list)
    by_model: list[UsageGroupRow] = Field(default_factory=list)


class UsageSummaryResponse(BaseModel):
    """Dashboard rollup. `by_user` is present only for the admin (all-users)
    view; a per-user request omits it. Every field except `overhead` covers
    proxied user requests only."""

    totals: UsageBucket
    by_model: list[UsageGroupRow] = Field(default_factory=list)
    by_day: list[UsageGroupRow] = Field(default_factory=list)
    by_domain: list[UsageGroupRow] = Field(default_factory=list)
    by_classifier: list[UsageGroupRow] = Field(
        default_factory=list,
        description=(
            "which classifier profiled each request — llm | llm-free | "
            'llm-refined | keyword | default, or "" for rows logged before the '
            "column existed. A keyword-heavy mix means the configured model is "
            "not answering"
        ),
    )
    by_user: list[UsageGroupRow] | None = None
    by_key: list[UsageGroupRow] = Field(
        default_factory=list,
        description=(
            'per-API-key spend, keyed as "{user} · {key_prefix}". Unlike '
            "by_user this is always present and already scoped: an admin sees "
            "every key, a per-user caller sees only their own key(s) -- useful "
            "when one identity holds several keys (e.g. one per device/"
            "integration) and needs to tell them apart."
        ),
    )
    by_reject: list[RejectRow] = Field(
        default_factory=list,
        description="re-ask (reject) rate per model and request-type bucket",
    )
    overhead: UsageOverhead = Field(default_factory=UsageOverhead)


# ── Dashboard overview ────────────────────────────────────────────────────────


class OverviewSystem(BaseModel):
    """What this *deployment* is: the catalog it can route to, and who shares it.

    Identical for every caller. Nothing here is derived from the requesting
    user's rows, so a per-user key sees the same system picture an admin does --
    which is the point: they need to know the router they are talking to is real
    and how it is wired, not just how much their own prompts cost.
    """

    models: int = 0
    providers: list[str] = Field(default_factory=list)
    providers_enabled: int = 0
    # Capability coverage across the catalog. These are the four flags a client
    # can actually negotiate on (/api/capabilities), so they are what "how much
    # can this router do" means concretely.
    tool_capable: int = 0
    vision_capable: int = 0
    reasoning: int = 0
    free_or_local: int = 0
    # Cost tiers present, as {tier_index: model_count}. Sparse by nature -- a
    # catalog with no tier-5 models omits 5 rather than reporting 0 models there.
    cost_tiers: dict[str, int] = Field(default_factory=dict)
    # Widest context window and largest output ceiling in the catalog, in tokens.
    # Both answer "what is the biggest thing I can ask this?" which the per-model
    # table makes you go hunting for.
    max_context: int = 0
    max_output: int = 0
    active_keys: int = 0
    total_keys: int = 0


class OverviewFlow(BaseModel):
    """One routing outcome, aggregated across the window.

    `system` is the deployment's aggregate; `yours` is the caller's own share of
    the same window. `yours` is null for an admin who is *also* counted inside
    the system total only when they have no rows of their own -- it is always
    present, and simply zero, for an ordinary per-user key.
    """

    requests: int = 0
    cost_usd: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    errors: int = 0
    # How this traffic was split between "a cheaper model cleared the quality
    # bar" and "nothing cheaper qualified, so it went to the strongest model".
    # The ratio is the router's actual value claim, stated as a measurement
    # rather than an assertion.
    cheap_requests: int = 0
    escalated_requests: int = 0
    # Cheapest-vs-actual spend: what the same tokens would have cost at the
    # catalog's priciest blended rate, and the difference. This is the headline
    # saving, and it is only ever reported when every row's model is still in the
    # catalog with a known price -- otherwise `savings_usd` is null rather than a
    # made-up number (see routes.py for why that matters).
    premium_equivalent_usd: float | None = None
    savings_usd: float | None = None


class OverviewMine(OverviewFlow):
    """The caller's own traffic, plus the standing a router has earned them.

    `days_since_first` and `rank` are null when there is nothing to rank (no rows
    at all, or a single active user, where "1st of 1" would be noise).
    """

    days_since_first: int | None = None
    rank: int | None = Field(
        default=None,
        description="1 = highest spender in the window, among users with rows",
    )
    users_ranked: int = 0
    # Fraction of requests answered by a model at or below cost tier 2. The
    # per-user reading of "how often am I being kept off the expensive tier".
    cheap_share: float = 0.0
    avg_cost_per_request: float = 0.0
    top_models: list[UsageGroupRow] = Field(default_factory=list)
    # Active days in the window, and the days covered. Used for an activity
    # sparkline; equal means "every single day", which reads differently from
    # "sporadic".
    active_days: int = 0


class OverviewResponse(BaseModel):
    """Everything the dashboard's first screen needs, in one round trip.

    The page previously assembled its own numbers from /api/models and /api/usage,
    which meant three sequential fetches before anything could render and no way
    to compute the cross-cutting figures (cheapest-vs-actual savings, rank) that
    need both halves at once.
    """

    window_days: int = 30
    modalities: list[UsageGroupRow] = Field(default_factory=list)
    system: OverviewSystem = Field(default_factory=OverviewSystem)
    system_flow: OverviewFlow = Field(default_factory=OverviewFlow)
    mine: OverviewMine = Field(default_factory=OverviewMine)
    overhead_cost_usd: float = 0.0
    overhead_share: float = Field(
        default=0.0,
        description="overhead / (overhead + user traffic) — what share of the "
        "deployment's bill is the router working, not serving",
    )
    classifier_mix: list[UsageGroupRow] = Field(default_factory=list)
    # Set only when the saving could not be computed from catalog prices, with
    # the reason. Surfaced in the UI rather than silently dropping the figure.
    savings_unavailable: str = ""
    # Where a client should point, for the Connect-a-client block. From the
    # `public_base_url` setting, which an operator sets when the router is reached
    # by a hostname or tunnel; empty means "unset", and the UI falls back to the
    # address in the reader's own browser bar. Deliberately readable by every
    # signed-in identity rather than admin-only: it is the one setting a non-admin
    # needs, since it is the answer to "how do I use this from my editor".
    public_base_url: str = ""


# ── Provider config ───────────────────────────────────────────────────────────


class ProviderRequest(BaseModel):
    name: str
    kind: str = Field(..., description="openrouter | ollama")
    enabled: bool = True
    api_key: str = ""
    base_url: str = ""
    timeout: int = 15


class ProviderResponse(BaseModel):
    name: str
    kind: str
    enabled: bool
    api_key: str
    base_url: str
    timeout: int


# ── Settings (UI-managed runtime config) ────────────────────────────────────────


class SettingResponse(BaseModel):
    secret: bool = False
    configured: bool = False
    key: str
    label: str
    group: str
    help: str = ""
    type: str = Field(..., description="str | int | bool")
    value: object = Field(..., description="Current effective value (typed)")
    default: object
    env: str = Field(..., description="Env var that serves as the fallback")
    source: str = Field(..., description="db | env | default — where value came from")
    sensitive: bool = False
    warning: str = Field(
        "",
        description=(
            "Advisory about the current value, checked against live deployment "
            "state rather than its type — e.g. a classifier model that isn't in "
            "the catalog. Empty when the value looks usable."
        ),
    )


class SettingsResponse(BaseModel):
    settings: list[SettingResponse]


class SettingsUpdateRequest(BaseModel):
    updates: dict[str, object] = Field(
        ..., description="Map of setting key → new value (typed per its spec)"
    )


# ── API keys (per-user auth) ────────────────────────────────────────────────────


class ApiKeyCreateRequest(BaseModel):
    user: str = Field(..., description="Identity label this key belongs to")
    # Scope/limit fields persist now but are enforced in later phases.
    scope_models: str = Field("", description="Phase 2: allow/deny for models")
    max_tier: int = Field(0, description="Phase 2: max cost tier (0 = no ceiling)")
    rl_window_s: int = Field(0, description="Phase 3: rate-limit window seconds")
    rl_max_req: int = Field(0, description="Phase 3: max requests / window")
    rl_max_tokens: int = Field(0, description="Phase 3: max tokens / window")
    is_admin: bool = Field(
        False, description="Authenticate as admin, with this key's own limits"
    )
    max_output_tokens: int = Field(
        0, ge=0, description="Output ceiling for this key (0 = no key ceiling)"
    )
    default_max_tokens: int = Field(
        0, ge=0, description="Output default when a request names none (0 = setting)"
    )
    failover_attempts: int = Field(
        -1, ge=-1, description="Failover attempts for this key (-1 = setting)"
    )


class ApiKeyLimitsRequest(BaseModel):
    """Change a key's limit profile. Only the fields sent are changed."""

    is_admin: bool | None = None
    scope_models: str | None = None
    max_tier: int | None = Field(None, ge=0)
    rl_window_s: int | None = Field(None, ge=0)
    rl_max_req: int | None = Field(None, ge=0)
    rl_max_tokens: int | None = Field(None, ge=0)
    max_output_tokens: int | None = Field(None, ge=0)
    default_max_tokens: int | None = Field(None, ge=0)
    failover_attempts: int | None = Field(None, ge=-1)


class ApiKeyResponse(BaseModel):
    """A key's metadata. Never includes the secret (only the display prefix)."""

    user: str
    key_prefix: str
    enabled: bool
    scope_models: str = ""
    max_tier: int = 0
    rl_window_s: int = 0
    rl_max_req: int = 0
    rl_max_tokens: int = 0
    is_admin: bool = False
    max_output_tokens: int = 0
    default_max_tokens: int = 0
    failover_attempts: int = -1
    created_at: str = ""
    last_used_at: str = ""


class ApiKeyCreatedResponse(ApiKeyResponse):
    """Returned once, at creation — the ONLY time the plaintext key is exposed."""

    key: str = Field(..., description="Plaintext key — shown once; store it now")


class ApiKeyEnabledRequest(BaseModel):
    enabled: bool


class WhoAmIResponse(BaseModel):
    """The identity behind the current request's key, for the UI to display.

    Never includes the secret — only a display label and the safe key prefix.
    """

    authenticated: bool  # False in open (no-auth) and anonymous mode
    kind: str  # "admin" | "user" | "open" | "anon"
    user: str = ""  # "admin", the per-user label, or "" in open mode
    key_prefix: str = ""  # short non-secret prefix for a per-user key
    is_admin: bool = False  # may manage keys (root/env key or first-run)
    # Anonymous (public chat) mode. `degraded` says the daily spend cap has been
    # reached and answers now come from free/local models, which is worth telling
    # a visitor. The dollar figures behind it are deliberately not exposed — how
    # much budget an operator has left is nobody else's business.
    anon: bool = False
    degraded: bool = False
    agent_available: bool = True  # False for anon: filesystem tools are off
    # A key the holder minted for themselves rather than one the operator issued.
    # Reported so the UI can say the account is capped and, more importantly, that
    # nobody can recover it — there is no email on file to recover it *to*.
    self_serve: bool = False
    # Feedback filed here becomes an issue on a public tracker, and whether the
    # conversation rides along with it. Both are told to the user *before* they
    # write anything, because "this is public" is not a thing to find out after.
    reports_public: bool = False
    reports_public_transcript: bool = False


# ── Anonymous identity recovery ────────────────────────────────────────────────


class AnonSessionResponse(BaseModel):
    """The signed token behind an anonymous visitor's own session cookie.

    A bearer credential for that visitor's chat history — see anon_routes.py for
    why handing it to the page is nonetheless the right call.
    """

    token: str = Field(..., description="Signed cookie value; treat as a secret")
    session_id: str = Field(
        ..., description="Identity behind it, without the anon: prefix"
    )


class AnonClaimRequest(BaseModel):
    token: str = Field(..., description="A token from GET /api/anon/session")


class AnonClaimResponse(BaseModel):
    """Confirmation of whose history the caller now holds.

    `token` is the re-stamped cookie value, so a client mirroring it can store the
    fresh one rather than the expiring copy it presented.
    """

    ok: bool = True
    user: str = ""
    session_id: str = ""
    token: str = ""


# ── Self-serve accounts ────────────────────────────────────────────────────────


class SignupResponse(BaseModel):
    """A freshly minted self-issued key. Returned once and never recoverable.

    There is no request body to go with this: the whole point is that nothing is
    collected. `user` is a random handle, not a name the caller chose — see
    self_signup.py.
    """

    key: str = Field(..., description="Plaintext key — shown once; store it now")
    user: str = Field(..., description="Generated account handle, e.g. u:9f3a2b17")
    key_prefix: str = Field("", description="Short non-secret prefix for display")
    carried_over: int = Field(
        0,
        description=(
            "conversations moved from the caller's anonymous session onto the new "
            "account, so signing up doesn't discard the chats that led to it"
        ),
    )


class SignupStatusResponse(BaseModel):
    """Whether the UI should offer a 'create an account' button, and why not.

    `reason` is safe to show: it says the deployment is full or misconfigured, not
    anything about its budget or its other users.
    """

    available: bool = False
    reason: str = ""


# ── Files (uploads) ────────────────────────────────────────────────────────────


class FileResponse(BaseModel):
    """OpenAI-compatible file object.

    Mirrors the shape returned by OpenAI's Files API so OpenAI-compatible
    clients (and claudish downstream) can consume it unchanged. `created_at`
    is a Unix timestamp (seconds), per the OpenAI convention.
    """

    id: str
    object: str = "file"
    bytes: int = 0
    created_at: int = 0
    filename: str = ""
    purpose: str = "assistants"


class FileListResponse(BaseModel):
    object: str = "list"
    data: list[FileResponse] = Field(default_factory=list)


class FileDeletedResponse(BaseModel):
    id: str
    object: str = "file"
    deleted: bool = True


# ── Chat history (conversations) ─────────────────────────────────────────────────


class ConversationResponse(BaseModel):
    """A saved chat thread's metadata (no messages)."""

    id: str
    title: str = "New chat"
    created_at: str = ""
    updated_at: str = ""
    tags: list[str] = Field(default_factory=list, description="Grouping labels")
    # The owner, so the admin's list can say whose thread each one is. A per-user
    # key only ever sees its own conversations, so this tells it nothing new.
    user: str = ""
    shared: bool = Field(
        True, description="Whether the admin identity may see this thread"
    )


class ConversationListResponse(BaseModel):
    object: str = "list"
    data: list[ConversationResponse] = Field(default_factory=list)
    # Every owner with chat history, for the admin's owner filter. Empty for a
    # per-user key — it has nobody else to filter by.
    users: list[str] = Field(default_factory=list)


class ConversationCreateRequest(BaseModel):
    title: str = "New chat"
    tags: list[str] = Field(default_factory=list)
    # Defaults to shared: the admin runs and pays for the service, so visibility is
    # the norm and privacy is the deliberate choice, not the reverse.
    shared: bool = True


class ConversationUpdateRequest(BaseModel):
    """Rename, regroup, and/or change admin visibility. Every field is optional, but
    at least one must be present; `tags: []` clears a thread's labels."""

    title: str | None = Field(None, description="New title for the conversation")
    tags: list[str] | None = Field(
        None, description="Replacement tag set (order and case are normalized)"
    )
    shared: bool | None = Field(
        None, description="Let the admin see this thread (owner only)"
    )


class ChatMessageResponse(BaseModel):
    """One turn. `content` is a plain string, or a content-parts array/object
    when the original turn carried file/image refs."""

    role: str
    content: object = ""
    ts: str = ""
    truncated: bool = Field(
        False,
        description=(
            "this reply was stopped at the output-token ceiling, so the text is "
            "incomplete — reopening a thread would otherwise show it as merely short"
        ),
    )


class ChatMessageCreateRequest(BaseModel):
    role: str = Field(..., description="user | assistant | system")
    # A plain string, or an OpenAI content-parts array (text + file/image refs).
    content: object = ""
    truncated: bool = Field(
        False,
        description=(
            "set when the reply hit finish_reason=length, so the incompleteness "
            "survives a reload rather than living only in the tab that saw it"
        ),
    )


class ConversationDetailResponse(ConversationResponse):
    """A conversation plus its full message list (for loading into the UI)."""

    messages: list[ChatMessageResponse] = Field(default_factory=list)


class ConversationDeletedResponse(BaseModel):
    id: str
    object: str = "conversation"
    deleted: bool = True


# ── Bad-response reports ───────────────────────────────────────────────────────


class ReportCreateRequest(BaseModel):
    """File a report about a bad reply. The transcript comes from the client because
    it is the only party that has it in every case — an unsaved thread, an anonymous
    visitor's chat, or an API caller with no conversation at all."""

    description: str = Field(..., description="What was wrong with the interaction")
    conversation_id: str = Field("", description="The thread it happened in, if saved")
    transcript: list[object] = Field(
        default_factory=list, description="The conversation, as {role, content} turns"
    )
    meta: dict[str, object] = Field(
        default_factory=dict,
        description="Routing metadata for the reported turn (routed model, profile, "
        "classifier) — not stored per message anywhere else",
    )


class ReportResponse(BaseModel):
    id: int
    ts: str = ""
    user: str = ""
    conversation_id: str = ""
    description: str = ""
    transcript: list[object] = Field(default_factory=list)
    meta: dict[str, object] = Field(default_factory=dict)
    issue_url: str = ""  # the public issue it was mirrored to, if enabled
    github_error: str = ""  # why it wasn't — a token dies quietly otherwise


class ReportListResponse(BaseModel):
    object: str = "list"
    data: list[ReportResponse] = Field(default_factory=list)


class ReportDeletedResponse(BaseModel):
    id: int
    object: str = "report"
    deleted: bool = True


# ── Updates ───────────────────────────────────────────────────────────────────


class UpdateStatusResponse(BaseModel):
    ok: bool
    local: str = ""
    remote: str = ""
    behind: int = 0
    ahead: int = 0
    update_available: bool = False
    detail: str = ""
    state: str = Field(default="", description="what the updater last reported")
    instance: str = Field(
        default="",
        description=(
            "identity of the process answering, minted at startup; a changed "
            "value is how the UI proves the app restarted onto new code"
        ),
    )


class ApplyUpdateResponse(BaseModel):
    ok: bool
    detail: str
    # Both unused since updates became image installs; kept so the shape holds.
    hint: str = ""
    pulled: str = Field(default="", description="unused")
    instance: str = Field(
        default="",
        description="identity of the process that pulled, i.e. the one to outlive",
    )
