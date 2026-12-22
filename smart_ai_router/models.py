"""Data containers for the smart-ai-router."""

from __future__ import annotations
import secrets
from dataclasses import dataclass, field


def generate_conversation_id() -> str:
    """Opaque conversation id, e.g. 'conv-9f3a...' (mirrors files.generate_file_id)."""
    return f"conv-{secrets.token_hex(16)}"


@dataclass
class ProviderConfig:
    name: str  # "openrouter" | "ollama" | user-defined slug
    kind: str  # "openrouter" | "ollama"  (driver selector)
    enabled: bool = True
    api_key: str = ""  # bearer token; empty for local providers
    base_url: str = ""  # e.g. "http://localhost:11434" for Ollama
    timeout: int = 15


@dataclass
class ModelSpec:
    value: str  # e.g. "openrouter/meta-llama/llama-3.3-70b-instruct"
    provider: str = ""  # "openrouter" | "ollama" | "bedrock" | ...
    cost: int = 0  # relative tier for router sorting (0=local, 1=free-tier, 2+=paid)
    ctx_k: int = 0  # context window in K tokens
    max_output: int = 0
    # Most tokens this model can emit in one reply, 0 = unknown. Distinct from
    # ctx_k: the catalog's output limits range from 2048 to 1.8M while context
    # windows are uniformly large, so context tells you nothing about whether a
    # story will fit. Stored because it is the only ceiling we cannot raise — and
    # because asking for more than it allows is not harmless: several providers
    # reject the request outright, turning a long answer into no answer.
    # OpenRouter reports it (top_provider.max_completion_tokens) for 411 of 417
    # models; local models leave it unknown, which is safe, since Ollama treats
    # max_tokens as num_predict and simply stops there.
    tools: bool = False  # supports tool/function calling
    vision: bool = False  # supports image inputs
    structured_outputs: bool = False
    # Honors `response_format: {"type": "json_schema"}` — a *schema*, not merely
    # valid JSON. The distinction is the whole reason this is stored: a model that
    # accepts `json_object` but ignores the schema answers the prompt instead of
    # filling in the requested shape, which parses as nothing and fails silently.
    # The router's own helper calls (prompt refinement, model profiling) depend on
    # schema-constrained replies, so this is a hard filter for them.
    reasoning: bool = False
    # Emits thinking tokens before the answer. Not a quality signal in either
    # direction — it is a *shape* signal: a thinking model handed a small output
    # budget spends it reasoning and returns an empty message, which is why the
    # prompt classifier wants a model without it. Stored rather than re-derived so
    # a profiler change can be re-applied without re-fetching every catalog, the
    # same reason `description` is stored.
    reliability: float = 1.0  # 0.0–1.0; models below threshold skipped by router
    cost_input: float = 0.0  # $/M input tokens (0 = unknown or free)
    cost_output: float = 0.0  # $/M output tokens (0 = unknown or free)
    agentic: float = 0.0
    # Measured ability to hold a multi-step tool loop together (profiler.
    # agentic_level). Deliberately NOT a taxonomy field: it is not knowledge about
    # a subject, and folding it into one made an agentic benchmark half of the
    # legacy `general` column. **0.0 means never measured, not incapable** — only
    # ~a third of the OpenRouter catalog carries the index and no local model
    # does, so the router treats 0.0 as exempt rather than disqualifying.
    observed_tps: float = 0.0
    # Completion tokens per second this model has actually delivered *here*, as an
    # exponential moving average over real traffic (sqlite_store.record_usage).
    # **0.0 means never measured**, same convention as `agentic` — the router
    # exempts it rather than treating it as infinitely slow, which is what keeps an
    # unmeasured model reachable long enough to be measured at all.
    #
    # Measured rather than imported because throughput is not a property of the
    # model alone: the same local weights run at whatever speed *this* host
    # manages, and a hosted model's figure moves with the provider's load. No
    # catalog can tell us this, which is why it was the one axis the router was
    # structurally unable to see.
    observed_tps_at: str = ""
    # ISO-8601 UTC of the last measurement, "" = never / unknown age.
    #
    # Needed because the floor that reads `observed_tps` is one-way on its own: an
    # excluded model gets no traffic, so it cannot re-measure itself, so a bad
    # afternoon — or a machine it used to run on — would condemn it forever. A
    # measurement therefore expires (router: tps_staleness_days), and the model
    # goes back to being unmeasured-and-exempt until real traffic says otherwise.
    # This is also why a hardware upgrade needs no detection: the figures it
    # invalidated time out and re-form on their own.
    observed_tool_health: float = 0.0
    # Share of tool-bearing turns this model answered *with something*, as an EWMA
    # over real traffic. 1.0 = it has never stalled; low = handed tools, it returns
    # neither a tool call nor a real reply. **0.0 means never measured**, the same
    # convention as `agentic` and `observed_tps`.
    #
    # Deliberately a separate column from `agentic` rather than an update to it.
    # `agentic` is the profiler's benchmark index and AGENTIC_FLOOR compares
    # against *that* scale; folding a live
    # compliance ratio into it would silently redefine every threshold that reads
    # it. Two numbers that mean different things stay two columns.
    #
    # It measures stalls, not tool-call rate, because answering in prose while
    # tools merely happen to be available is correct behavior — penalizing it would
    # punish models for being asked a question instead of given a task. Only a
    # reply that is neither a call nor an answer is unambiguously a failure.
    observed_tool_health_at: str = ""
    # ISO-8601 UTC of the last measurement, "" = never / unknown age. Same reason
    # as `observed_tps_at`: a floor reading this is one-way on its own, so a
    # measurement has to expire for an excluded model to ever be redeemed.
    tool_probe: str = field(default="", compare=False)
    # What happened when the router handed this model a trivial tool task itself
    # (tool_probe.py): "" never probed | "ok" structured tool call | "text" wrote
    # the call as prose (<function=…>, <|tool_call>…) | "none" answered without
    # calling | "unsupported" the provider has no tool endpoint for it. "text" and
    # "unsupported" are excluded from tool-bearing routing. compare=False so a
    # probe verdict never makes sync report the row as changed — the catalog
    # cannot know it, and sync must not reset it.
    tool_probe_note: str = field(default="", compare=False)
    # The reply text behind a non-"ok" verdict, i.e. the model's leak format.
    tool_probe_at: str = field(default="", compare=False)
    competence: dict[str, float] = field(default_factory=dict)
    # competence keys: "coding" | "docs" | "reasoning" | "general"  → 0.0–1.0
    # Legacy summary of `profile`, derived by profiler.legacy_competence() so the
    # two can never disagree. Still read by the /route API and the matrix UI.
    profile: dict[str, float] = field(default_factory=dict)
    # Per-field depth scores keyed by smart_ai_router.taxonomy.FIELDS → 0.0–1.0.
    # This is what route() matches a PromptProfile against. Empty for rows written
    # before profiling existed; router falls back to `competence` in that case.
    #
    # This is the *effective* profile: when LLM ratings exist the store composes
    # them onto the rules baseline on read, so the router never has to know
    # enrichment happened and pays nothing per request for it.
    description: str = ""
    # Provider-supplied blurb ("flagship-level Agentic Coding model"). Kept
    # because it is the input the profiler reads specialization from — storing it
    # means a profiler change can be re-applied without re-fetching every catalog.
    profile_rules: dict[str, float] = field(default_factory=dict)
    # The deterministic profile before LLM ratings were applied.
    #
    # Invariant: populated *only* when an overlay actually changed `profile`.
    # Empty therefore means "`profile` IS the baseline", which keeps un-enriched
    # rows round-tripping byte-identical to what sync wrote. Read it through
    # profiler.baseline_profile() rather than directly.
    profile_ratings: dict[str, str] = field(default_factory=dict)
    # field → one of profiler.RATING_KEYS, as judged by the enrichment pass.
    # Stored rather than the composed numbers so a re-sync with fresh benchmarks
    # re-levels the profile without a second LLM call: the LLM owns the shape, the
    # benchmarks own the level.
    profile_note: str = ""
    # One line from the rater explaining the shape it chose. Shown in the models
    # UI — an enrichment nobody can inspect is an enrichment nobody should trust.


@dataclass
class ApiKey:
    """A per-user API key. The plaintext key is never stored — only its SHA-256
    hash. `key_prefix` is a short, non-secret slice kept for display/identification.

    Scope and rate-limit fields are persisted now (Phase 1) but only enforced in
    later phases; 0 / "" mean "unset / no restriction".
    """

    key_hash: str  # SHA-256 hex of the plaintext key
    user: str  # identity label this key belongs to
    key_prefix: str = ""  # first chars of the key, safe to display
    enabled: bool = True  # revoke = flip to False (no redeploy)
    scope_models: str = ""  # Phase 2: JSON allow/deny for models/providers
    max_tier: int = 0  # Phase 2: max cost tier (0 = no ceiling)
    rl_window_s: int = 0  # Phase 3: rate-limit window seconds (0 = off)
    rl_max_req: int = 0  # Phase 3: max requests / window
    rl_max_tokens: int = 0  # Phase 3: max tokens / window
    # A database key the operator marked as admin: it authenticates as the admin
    # identity, exactly like an SMART_ROUTER_API_KEYS key, but has its own prefix
    # in the usage log and its own limits below. This is what lets each of the
    # operator's tools (crews, an editor, an agent) run on its own key without
    # losing admin access, and lets the usage log tell those tools apart.
    is_admin: bool = False
    # Per-key output ceiling: a caller's max_tokens (or the router's default) is
    # lowered to this. 0 = no key ceiling, the model's own limit still applies.
    max_output_tokens: int = 0
    # Per-key output default, used in place of the default_max_tokens setting
    # when a request names no max_tokens. 0 = use the setting.
    default_max_tokens: int = 0
    # Per-key failover attempts, in place of the failover_attempts setting.
    # -1 = use the setting; 0 turns failover off for this key.
    failover_attempts: int = -1
    id: int = 0
    created_at: str = ""
    last_used_at: str = ""


@dataclass
class FileRecord:
    """An uploaded file. Bytes live on disk (path); this row is only metadata.

    Follows the OpenAI Files API shape (id like "file-...", purpose, bytes,
    filename) so OpenAI-compatible clients work unchanged. `extracted_text` holds
    server-side-extracted text for documents (PDF/text/code); empty for images,
    which are inlined as base64 at request time instead.
    """

    id: str  # "file-<token>" — OpenAI-style identifier
    user: str = ""  # owner identity (per-user scoping)
    filename: str = ""  # original client filename
    purpose: str = "assistants"  # OpenAI purpose label
    mime: str = "application/octet-stream"
    bytes: int = 0  # size on disk
    path: str = ""  # absolute path to the stored blob
    extracted_text: str = ""  # server-extracted text (documents only)
    created_at: str = ""


@dataclass
class Conversation:
    """A saved chat thread, owned by a user, so history survives reloads and
    restarts. Messages live in ChatMessage rows keyed on `id`.

    `title` is a short human label (auto-derived from the first user message,
    editable). `created_at`/`updated_at` are ISO-8601 UTC; `updated_at` bumps
    whenever a message is appended, so the conversation list can sort by recency.

    `tags` are the owner's own labels for grouping threads in the sidebar. A
    thread can carry several (they live in a conversation_tags join table), so
    grouping is a filter rather than a folder a chat can only be in one of.

    `shared` is whether the admin identity may see this thread. It defaults to
    True — the admin runs the service and pays for it — but the owner can turn it
    off per thread, and a thread with shared=False is invisible to everyone but
    its owner: absent from admin's list, from the owner picker, and a 404 by id.
    """

    id: str  # "conv-<token>" — opaque identifier
    user: str = ""  # owner identity (per-user scoping)
    title: str = "New chat"  # short display label
    created_at: str = ""
    updated_at: str = ""
    tags: list[str] = field(default_factory=list)  # lowercase, deduped labels
    shared: bool = True  # visible to admin? owner-controlled


@dataclass
class ChatMessage:
    """One turn in a Conversation, in OpenAI shape. `content` is stored as text;
    when a turn carries structured content (content-parts array with file/image
    refs) the API layer JSON-encodes it and sets `content_json=True` so it can
    round-trip back to the same shape the client sent.
    """

    conversation_id: str  # FK → Conversation.id
    role: str = "user"  # "user" | "assistant" | "system"
    content: str = ""  # message text (or JSON when content_json)
    content_json: bool = False  # True → `content` is a JSON-encoded parts array
    id: int = 0  # autoincrement
    ordinal: int = 0  # per-conversation sequence (stable ordering)
    ts: str = ""
    # The provider stopped this reply at the output ceiling (finish_reason
    # "length") rather than finishing its thought. Stored, not just shown live,
    # because otherwise reopening the thread turns "we cut this off" into "the
    # model wrote one paragraph" — the reader is left diagnosing the wrong
    # problem, and the text on screen gives them no way to tell.
    truncated: bool = False


@dataclass
class Report:
    """A user's account of a bad reply, filed with the conversation it happened in.

    The transcript is a JSON *snapshot*, not a pointer at chat_messages rows: the
    reported thread stays editable and deletable by its owner, and a chat that was
    never saved (or an anonymous visitor's) has no rows to point at. Evidence that
    can change after it is filed isn't evidence.

    `meta_json` carries the routing decision for the reported turn — routed model,
    prompt profile, classifier — because none of that is stored per message and the
    report is the only place it would otherwise be lost.
    """

    description: str = ""  # what the user says went wrong
    user: str = ""  # reporter identity (may be an anon handle)
    conversation_id: str = ""  # "" when the thread was never persisted
    transcript_json: str = "[]"  # JSON array of {role, content} turns
    meta_json: str = "{}"  # routing metadata from the reported turn
    issue_url: str = ""  # the GitHub issue it was mirrored to, if any
    github_error: str = ""  # why it wasn't, so the failure isn't silent
    id: int = 0  # autoincrement
    ts: str = ""


@dataclass
class UsageRecord:
    """One billable LLM call, attributed to a user for logging/quota accounting.

    Usually a proxied request, but not always — see `kind`.
    """

    # What this call *was*, since not every call the router bills for is a user
    # request. The router spends money on its own behalf too: it profiles every
    # prompt, sometimes escalates that to a stronger model, and rates catalog
    # models after a sync. That spend was previously invisible, which made the
    # usage page understate the real bill.
    #
    #   proxy           — a user request forwarded to the routed model
    #   classify        — prompt profiling (the two-speed classifier's triage)
    #   classify-refine — the second-pass profiler on a consequential prompt
    #   profile         — one model-shape rating during a Refine/sync pass
    #
    # Only `proxy` rows are user traffic, so the dashboard aggregates and the
    # rate limiter count those alone and report the rest as overhead.
    kind: str = "proxy"
    modality: str = ""  # text, sound, image; empty means historical/unclassified
    user: str = ""
    key_prefix: str = ""
    routed_model: str = ""
    requested_model: str = ""
    escalated: bool = False
    domain: str = ""
    complexity: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    status: int = 200
    # True when tokens were estimated locally (char/4) rather than reported by
    # the provider — e.g. a streamed response whose backend ignored
    # stream_options.include_usage. Lets the dashboard flag approximate figures.
    tokens_estimated: bool = False
    # The full prompt profile behind this routing decision, in
    # taxonomy.normalize_profile() shape. `domain`/`complexity` above are the
    # lossy legacy summary; this is what actually chose the model, so it is the
    # only thing that lets a later profiler change be *judged* — replay these and
    # see which real decisions would flip. Empty for rows written before
    # profiles, and for the legacy (domain, complexity) route() path.
    profile: dict | None = None
    # Which classifier produced that profile: "llm", "llm-free", "llm-refined",
    # "keyword", or "default" (an empty prompt). Already reported per-request in
    # the X-Classifier header; stored because the interesting number is the
    # *rate*, not the individual value.
    #
    # This is the deployment's early warning that prompt profiling is quietly
    # broken. Every failure in the chain is by design a silent fall-through to a
    # cheaper judgment — a pinned model that isn't installed, a thinking model
    # that never emits JSON inside the classifier's token budget, an Ollama that
    # isn't running — and the request still succeeds, so nothing surfaces. A
    # deployment that believes it is profiling with an LLM while every row says
    # `keyword` is the failure this column exists to make visible.
    classifier: str = ""
    # Wall-clock milliseconds spent on the upstream provider call — the dispatch
    # only, not classification or routing, so dividing completion_tokens by it
    # yields the model's delivered tokens/sec rather than the router's overhead.
    # 0 means unmeasured (every row written before the column, and any call that
    # failed before dispatch).
    #
    # Stored per row rather than only as the running average on ModelSpec because
    # the average cannot answer "was it slow *then*": a provider having a bad hour
    # and a model that is simply slow look identical once collapsed into one
    # number, and only one of them is worth routing around.
    latency_ms: int = 0
    provider_attempt_ms: int = 0  # only complete, successful provider attempts
    # Prompt tokens the provider served from its prompt cache (billed at ~10%).
    # Persisted so cache hit rates can be measured per model and per session
    # rather than only printed to stderr; 0 for rows written before the column
    # and for providers that don't report it.
    cached_tokens: int = 0
    # Whether this call offered the model tools, and whether it stalled on them —
    # returned neither a tool call nor a substantive reply. Together they are the
    # sample that feeds ModelSpec.observed_tool_health; a call with no tools tells
    # us nothing about tool health and is not counted.
    #
    # Observed rather than inferred: both proxy paths already reassemble tool calls
    # for turn capture (the streaming scanner has to, since forwarded bytes are
    # never buffered), so this costs nothing beyond keeping a boolean that was
    # previously discarded whenever capture sampling didn't fire.
    tools_offered: bool = False
    tool_stalled: bool = False
    # True when this call was an exploration pick (reject-rate routing sampling a
    # model it has little data on) rather than the normal choice.
    explored: bool = False
    # Why the reply stopped, as the provider reported it: "stop", "length" (cut
    # off at the output ceiling), "tool_calls", "content_filter", "error", or ""
    # when unknown (older rows, failed dispatches, providers that don't say).
    # Recorded because a cut-off reply is a 200: without this column the usage
    # log cannot tell "the model finished" from "the model was stopped".
    finish_reason: str = ""
    # The output ceiling the caller asked for (0 = named none) and the one the
    # router actually sent, plus why they differ: "model_ceiling" (the routed
    # model can't emit that much), "context" (prompt + output didn't fit the
    # window), "key_cap" (this key's max_output_tokens), "public_cap" (anonymous
    # or self-serve ceiling). Empty when nothing was lowered. Together they show
    # whether a cut-off was the caller's own limit or one the router imposed.
    requested_max_tokens: int = 0
    sent_max_tokens: int = 0
    clamp_reason: str = ""
    id: int = 0
    ts: str = ""
