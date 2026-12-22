"""
CapabilityRouter — main façade wiring store + router + sync + pricing together.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from smart_ai_router.capabilities import Capabilities, compute_capabilities
from smart_ai_router.models import (
    ApiKey,
    ChatMessage,
    Conversation,
    FileRecord,
    ModelSpec,
    ProviderConfig,
    Report,
    UsageRecord,
)
from smart_ai_router.scope import ModelScope
from smart_ai_router.store.base import MatrixStore
from smart_ai_router.store.sqlite_store import SqliteStore
from smart_ai_router import router as _router
from smart_ai_router import settings as _settings
from smart_ai_router import pricing as _pricing
from smart_ai_router.router import RouteDecision
from smart_ai_router.sync import SyncResult, sync_from_providers
from smart_ai_router.taxonomy import PromptProfile


class CapabilityRouter:
    def __init__(
        self,
        store: MatrixStore | None = None,
        thresholds: dict | None = None,
    ):
        from smart_ai_router.circuit_breaker import ProviderCircuits

        self.provider_circuits = ProviderCircuits()
        self._store = store or SqliteStore()
        self._thresholds = thresholds  # None → use DEFAULT_THRESHOLDS

    # ── Routing ───────────────────────────────────────────────────────────────

    def route(
        self,
        domain: str,
        complexity: str,
        *,
        needs_tools: bool = False,
        needs_vision: bool = False,
        est_tokens: int = 0,
        exclude: set[str] | None = None,
        scope: ModelScope | None = None,
        agent_mode: bool = False,
        profile: PromptProfile | None = None,
    ) -> str:
        """Return the optimal model string for the given hints.

        Raises RuntimeError if the matrix is empty (run sync() first).
        """
        return _router.route(
            self._store,
            domain=domain,
            complexity=complexity,
            needs_tools=needs_tools,
            needs_vision=needs_vision,
            est_tokens=est_tokens,
            exclude=exclude,
            scope=scope,
            thresholds=self._thresholds,
            agent_mode=agent_mode,
            profile=profile,
        )

    def select(
        self,
        profile: PromptProfile,
        *,
        needs_tools: bool = False,
        needs_vision: bool = False,
        needs_structured: bool = False,
        est_tokens: int = 0,
        exclude: set[str] | None = None,
        scope: ModelScope | None = None,
        agent_mode: bool = False,
        rejects: dict[str, tuple[int, int]] | None = None,
        explore: bool = False,
        max_bump: float | None = None,
        requested_output: int = 0,
    ) -> RouteDecision:
        """Route on a full prompt profile, returning the decision *and why*.

        Prefer this over route() anywhere the reason matters — the proxy surfaces
        the binding constraint in its headers and its escalation note, and can
        only be honest about a pick that cleared no bar if it knows that.
        """
        return _router.select(
            self._store,
            profile=profile,
            needs_tools=needs_tools,
            needs_vision=needs_vision,
            needs_structured=needs_structured,
            est_tokens=est_tokens,
            exclude=exclude,
            scope=scope,
            thresholds=self._thresholds,
            agent_mode=agent_mode,
            rejects=rejects,
            explore=explore,
            max_bump=max_bump,
            requested_output=requested_output,
        )

    def select_from(
        self,
        models: list[ModelSpec],
        profile: PromptProfile,
        *,
        needs_tools: bool = False,
        needs_vision: bool = False,
        needs_structured: bool = False,
        est_tokens: int = 0,
        exclude: set[str] | None = None,
        scope: ModelScope | None = None,
        agent_mode: bool = False,
        allow_explicit_only: bool = False,
        rejects: dict[str, tuple[int, int]] | None = None,
        explore: bool = False,
        max_bump: float | None = None,
        requested_output: int = 0,
    ) -> RouteDecision:
        """select() over an explicit candidate pool instead of the whole store.

        For callers that must constrain *which* models are considered at all,
        separately from what the prompt needs: orchestrator mode narrows the pool
        to Claude and then routes on the profile like any other request. Passing a
        pool rather than an `exclude` set keeps the decision's counts meaningful —
        "2 of 6 qualified" describes the pool the caller actually offered.
        """
        return _router.select_from(
            models,
            profile=profile,
            needs_tools=needs_tools,
            needs_vision=needs_vision,
            needs_structured=needs_structured,
            est_tokens=est_tokens,
            exclude=exclude,
            scope=scope,
            thresholds=self._thresholds,
            agent_mode=agent_mode,
            allow_explicit_only=allow_explicit_only,
            rejects=rejects,
            explore=explore,
            max_bump=max_bump,
            requested_output=requested_output,
            performance=(
                self._store.performance_summaries()
                if _settings.get_bool("weighted_model_routing")
                else None
            ),
        )

    # ── Capabilities ───────────────────────────────────────────────────────────

    def capabilities(self, *, scope: ModelScope | None = None) -> Capabilities:
        """What this deployment can do right now (vision/tools/context), derived
        live from the reachable model matrix and optionally narrowed by scope."""
        return compute_capabilities(self._store.all_models(), scope=scope)

    # ── Sync ─────────────────────────────────────────────────────────────────

    def sync(
        self,
        *,
        openrouter_key: str | None = None,
        ollama_base_url: str | None = None,
        bedrock_key: str | None = None,
        timeout: int = 15,
    ) -> SyncResult:
        """Fetch live model catalogs and upsert into the store.

        When called with no explicit credentials, falls back to enabled
        providers stored in the database.
        """
        explicit = openrouter_key or ollama_base_url or bedrock_key
        if explicit:
            return sync_from_providers(
                self._store,
                openrouter_key=openrouter_key,
                ollama_base_url=ollama_base_url,
                bedrock_key=bedrock_key,
                timeout=timeout,
            )

        # Use stored provider configs
        result = SyncResult()
        for cfg in self._store.all_providers():
            if not cfg.enabled:
                continue
            partial = sync_from_providers(
                self._store,
                openrouter_key=cfg.api_key if cfg.kind == "openrouter" else None,
                ollama_base_url=cfg.base_url if cfg.kind == "ollama" else None,
                bedrock_key=cfg.api_key if cfg.kind == "bedrock" else None,
                timeout=cfg.timeout,
            )
            result.added += partial.added
            result.updated += partial.updated
            result.unchanged += partial.unchanged
            result.removed += partial.removed
            result.errors.extend(partial.errors)
            result.needs_profiling.extend(partial.needs_profiling)
        return result

    def profile_coverage(self) -> dict:
        """How much of the catalog's profile *shape* has actually been judged.

        The single highest-value visibility number this router was missing:
        routing quality is a function of how much of the catalog the shape
        judgment covers, and until now nothing reported that. See
        MatrixStore.profile_coverage for the bucket definitions.
        """
        return self._store.profile_coverage()

    # ── Model profile refinement ───────────────────────────────────────────────

    async def refine_model_profiles(
        self,
        *,
        base_url: str,
        api_key: str = "",
        model: str = "",
        rater_why: str = "",
        only_missing: bool = True,
        only_values: set[str] | None = None,
        limit: int = 0,
        dry_run: bool = False,
        audit_since: str = "",
        audit_limit: int = 200,
        user: str = "",
    ) -> dict:
        """Ask an LLM to refine model profiles, and report what it changes.

        Returns {"enrich": ..., "audit": ...}. The audit replays the prompt
        profiles this deployment has actually routed against the proposed model
        set, so the answer to "should I keep this?" is a list of real routing
        flips rather than a diff of floats. It runs for a real run too, against a
        snapshot taken before the writes, so the record of what a run did survives
        the run itself.

        `only_values` narrows which models get *rated* (a sync passes the models
        it just added) without narrowing the audit: a rating is only meaningful
        against the whole matrix it competes in, so both sides of the replay
        always carry every model.

        Every rating call is logged to the usage log as overhead, attributed to
        `user` (whoever pressed Refine or triggered the sync) — including on a
        dry run, which writes no model rows but spends exactly the same money.
        """
        from smart_ai_router import llm_profiler as _llm_profiler
        from smart_ai_router import overhead as _overhead
        from smart_ai_router import profile_audit as _profile_audit

        before = self._store.all_models()
        pool = (
            [spec for spec in before if spec.value in only_values]
            if only_values is not None
            else before
        )
        with _overhead.collect() as overhead_calls:
            result = await _llm_profiler.enrich_models(
                self._store,
                pool,
                base_url=base_url,
                api_key=api_key,
                model=model,
                rater_why=rater_why,
                only_missing=only_missing,
                limit=limit,
                dry_run=dry_run,
            )
        _overhead.record(self, overhead_calls, user=user)

        rated = {spec.value: spec for spec in result.rated_specs}
        after = [rated.get(spec.value, spec) for spec in before]
        audit = _profile_audit.audit_profiles(
            recorded=self._store.usage_profiles(
                since_ts=audit_since, limit=audit_limit
            ),
            before=before,
            after=after,
        )
        return {"enrich": result.as_dict(), "audit": audit.as_dict()}

    # ── Provider config ───────────────────────────────────────────────────────

    def all_providers(self) -> list[ProviderConfig]:
        return self._store.all_providers()

    def get_provider(self, name: str) -> ProviderConfig | None:
        return self._store.get_provider(name)

    def upsert_provider(self, cfg: ProviderConfig) -> None:
        self._store.upsert_provider(cfg)

    def delete_provider(self, name: str) -> bool:
        return self._store.delete_provider(name)

    # ── Settings (UI-managed runtime config) ────────────────────────────────────

    def get_setting(self, key: str) -> str | None:
        return self._store.get_setting(key)

    def set_setting(self, key: str, value: str) -> None:
        self._store.set_setting(key, value)

    def all_settings(self) -> dict[str, str]:
        return self._store.all_settings()

    # ── API keys (per-user auth) ────────────────────────────────────────────────

    def all_api_keys(self) -> list[ApiKey]:
        return self._store.all_api_keys()

    def create_api_key(self, key: ApiKey) -> ApiKey:
        return self._store.create_api_key(key)

    def get_api_key_by_hash(self, key_hash: str) -> ApiKey | None:
        return self._store.get_api_key_by_hash(key_hash)

    def touch_api_key(self, key_hash: str) -> None:
        self._store.touch_api_key(key_hash)

    def set_api_key_enabled(self, key_prefix: str, enabled: bool) -> bool:
        return self._store.set_api_key_enabled(key_prefix, enabled)

    def delete_api_key(self, key_prefix: str) -> bool:
        return self._store.delete_api_key(key_prefix)

    def update_api_key_limits(self, key_prefix: str, **limits) -> ApiKey | None:
        return self._store.update_api_key_limits(key_prefix, **limits)

    def limits_report(self, since_ts: str) -> dict:
        return self._store.limits_report(since_ts)

    def recreate_api_key(
        self, key_prefix: str, *, new_hash: str, new_prefix: str
    ) -> ApiKey | None:
        return self._store.recreate_api_key(
            key_prefix, new_hash=new_hash, new_prefix=new_prefix
        )

    # ── Usage log ────────────────────────────────────────────────────────────

    def set_tool_probe(self, model: str, verdict: str, note: str = "") -> None:
        self._store.set_tool_probe(model, verdict, note)

    def record_model_failure(self, model: str, **kw) -> None:
        self._store.record_model_failure(model, **kw)

    def recent_model_failures(self, since_ts: str, limit: int = 200) -> list[dict]:
        return self._store.recent_model_failures(since_ts, limit)

    def cooling_models(self, *, window_s: int, min_failures: int) -> set[str]:
        """Models that failed `min_failures`+ times in the last `window_s` seconds.

        Routing skips these so a broken model costs one request's latency, not one
        per request until somebody notices. Time-boxed rather than permanent: a
        provider outage or a rate limit heals itself, and a permanent mark would
        need a human to undo it.
        """
        if window_s <= 0 or min_failures <= 0:
            return set()
        if _settings.get_bool("typed_failure_cooldowns"):
            # Rest depends on why it failed: out of credit, rate limited, or
            # anything else (this method's old rule). See failure_cooldown.py.
            from smart_ai_router import failure_cooldown as _cooldown

            now = datetime.now(timezone.utc)
            since = (
                now - timedelta(seconds=_cooldown.ESCALATION_LOOKBACK_S)
            ).isoformat()
            rows = self._store.recent_model_failures(since, 5000)
            return set(
                _cooldown.benched_until(
                    rows,
                    other_window_s=window_s,
                    other_trip_after=min_failures,
                    now=now,
                )
            )
        since = (datetime.now(timezone.utc) - timedelta(seconds=window_s)).isoformat()
        counts: dict[str, int] = {}
        for row in self._store.recent_model_failures(since, 1000):
            counts[row["model"]] = counts.get(row["model"], 0) + 1
        return {m for m, n in counts.items() if n >= min_failures}

    def record_usage(self, usage: UsageRecord) -> None:
        self._store.record_usage(usage)

    def record_turn_outcome(
        self,
        *,
        user: str,
        model: str,
        bucket: str,
        stakes: str,
        outcome: str,
        source: str,
        explored: bool = False,
    ) -> None:
        self._store.record_turn_outcome(
            user=user,
            model=model,
            bucket=bucket,
            stakes=stakes,
            outcome=outcome,
            source=source,
            explored=explored,
        )

    def reject_counts(self, bucket: str, since_ts: str) -> dict[str, tuple[int, int]]:
        return self._store.reject_counts(bucket, since_ts)

    def recent_usage(self, user: str, since_ts: str) -> list[UsageRecord]:
        return self._store.recent_usage(user, since_ts)

    def spend_since(self, *, user_prefix: str, since_ts: str) -> float:
        return self._store.spend_since(user_prefix=user_prefix, since_ts=since_ts)

    def spend_for_user(self, *, user: str, since_ts: str) -> float:
        return self._store.spend_for_user(user=user, since_ts=since_ts)

    def usage_profiles(self, *, since_ts: str = "", limit: int = 200) -> list[dict]:
        """Distinct prompt profiles actually routed, most frequent first — the
        replay set for profile_audit."""
        return self._store.usage_profiles(since_ts=since_ts, limit=limit)

    def usage_summary(self, *, user: str | None = None, since_ts: str = "") -> dict:
        """Aggregated usage for the dashboard. user=None → all users (admin);
        a value → that user's rows only. since_ts ("" = unbounded) bounds it."""
        return self._store.usage_summary(user=user, since_ts=since_ts)

    def overview_flows(self, *, since_ts: str) -> dict:
        """Per-user aggregates for the dashboard overview. Not scoped — the
        caller picks its own row and ranks against the rest. See MatrixStore."""
        return self._store.overview_flows(since_ts=since_ts)

    def cheap_model_requests(self, *, since_ts: str, user: str | None) -> int:
        """User requests served at cost tier <= 2 per the live catalog."""
        return self._store.cheap_model_requests(since_ts=since_ts, user=user)

    def priced_model_requests(self, *, since_ts: str, user: str | None) -> int:
        """User requests whose model still has a known price."""
        return self._store.priced_model_requests(since_ts=since_ts, user=user)

    def premium_equivalent_cost(
        self, *, since_ts: str, user: str | None
    ) -> tuple[float, float] | None:
        """(premium, actual) for the priced subset of this traffic."""
        return self._store.premium_equivalent_cost(since_ts=since_ts, user=user)

    # ── Files (uploads) ──────────────────────────────────────────────────────

    def upload_file(
        self,
        data: bytes,
        *,
        filename: str = "",
        mime: str = "application/octet-stream",
        purpose: str = "assistants",
        user: str = "",
    ) -> FileRecord:
        """Store an uploaded file: enforce size, write bytes to disk, extract
        text (documents only), and persist metadata. Returns the FileRecord.

        Raises ValueError if the payload exceeds the configured size limit.
        """
        from smart_ai_router import extract as _extract
        from smart_ai_router import files as _files

        limit = _files.max_file_bytes()
        if len(data) > limit:
            raise ValueError(
                f"file exceeds maximum size of {limit} bytes ({len(data)} given)"
            )

        file_id = _files.generate_file_id()
        path = _files.write_blob(file_id, data)
        text = _extract.extract_text(data, mime, filename=filename)
        rec = FileRecord(
            id=file_id,
            user=user,
            filename=filename,
            purpose=purpose,
            mime=mime,
            bytes=len(data),
            path=str(path),
            extracted_text=text,
        )
        return self._store.create_file(rec)

    def get_file(self, file_id: str) -> FileRecord | None:
        return self._store.get_file(file_id)

    def list_files(self, user: str | None = None) -> list[FileRecord]:
        return self._store.list_files(user)

    def read_file_bytes(self, file_id: str) -> bytes:
        """Return the raw stored bytes for a file (raises if id invalid/missing)."""
        from smart_ai_router import files as _files

        return _files.read_blob(file_id)

    def delete_file(self, file_id: str) -> bool:
        """Delete both the stored bytes and the metadata record."""
        from smart_ai_router import files as _files

        rec = self._store.get_file(file_id)
        if rec is None:
            return False
        _files.delete_blob(file_id)
        return self._store.delete_file(file_id)

    # ── Chat history (conversations) ─────────────────────────────────────────────

    def create_conversation(self, conv: Conversation) -> Conversation:
        return self._store.create_conversation(conv)

    def get_conversation(self, conversation_id: str) -> Conversation | None:
        return self._store.get_conversation(conversation_id)

    def list_conversations(
        self,
        user: str | None = None,
        *,
        tag: str | None = None,
        caller: str | None = None,
    ) -> list[Conversation]:
        return self._store.list_conversations(user, tag=tag, caller=caller)

    def list_conversation_users(self, *, caller: str | None = None) -> list[str]:
        return self._store.list_conversation_users(caller=caller)

    def update_conversation(
        self,
        conversation_id: str,
        *,
        title: str | None = None,
        tags: list[str] | None = None,
        shared: bool | None = None,
    ) -> bool:
        return self._store.update_conversation(
            conversation_id, title=title, tags=tags, shared=shared
        )

    def reassign_conversations(self, *, from_user: str, to_user: str) -> int:
        return self._store.reassign_conversations(from_user=from_user, to_user=to_user)

    def delete_conversation(self, conversation_id: str) -> bool:
        return self._store.delete_conversation(conversation_id)

    def add_chat_message(self, msg: ChatMessage) -> ChatMessage:
        return self._store.add_chat_message(msg)

    def list_chat_messages(self, conversation_id: str) -> list[ChatMessage]:
        return self._store.list_chat_messages(conversation_id)

    def save_response(
        self,
        owner: str,
        response: dict,
        input_items: list[dict],
        *,
        create: bool = False,
    ) -> None:
        self._store.save_response(owner, response, input_items, create=create)

    def get_response(self, response_id: str, owner: str) -> dict | None:
        return self._store.get_response(response_id, owner)

    def delete_response(self, response_id: str, owner: str) -> bool:
        return self._store.delete_response(response_id, owner)

    # ── Bad-response reports ─────────────────────────────────────────────────────

    def create_report(self, rec: Report) -> Report:
        return self._store.create_report(rec)

    def list_reports(self, limit: int = 100) -> list[Report]:
        return self._store.list_reports(limit)

    def set_report_issue(self, report_id: int, issue_url: str, error: str) -> None:
        self._store.set_report_issue(report_id, issue_url, error)

    def delete_report(self, report_id: int) -> bool:
        return self._store.delete_report(report_id)

    # ── Pricing ───────────────────────────────────────────────────────────────

    def cost_for(
        self,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> float | None:
        """Return USD cost estimate for a completed call, or None if unknown."""
        spec = self._store.get(model)
        if spec is None:
            return None
        return _pricing.cost_for(spec, prompt_tokens, completion_tokens)

    # ── Store access ─────────────────────────────────────────────────────────

    def all_models(self) -> list[ModelSpec]:
        return self._store.all_models()

    def get_model(self, value: str) -> ModelSpec | None:
        return self._store.get(value)

    def upsert_model(self, spec: ModelSpec) -> None:
        self._store.upsert_model(spec)

    def delete_model(self, value: str) -> bool:
        return self._store.delete_model(value)
