"""MatrixStore — interface for persisting the capability matrix and provider config."""

from __future__ import annotations
from abc import ABC, abstractmethod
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


class MatrixStore(ABC):
    @abstractmethod
    def all_models(self) -> list[ModelSpec]: ...

    @abstractmethod
    def upsert_model(self, spec: ModelSpec) -> None: ...

    @abstractmethod
    def get(self, value: str) -> ModelSpec | None: ...

    @abstractmethod
    def delete_model(self, value: str) -> bool:
        """Remove a model by value. Returns False if nothing matched."""

    # ── Provider config ───────────────────────────────────────────────────────

    @abstractmethod
    def all_providers(self) -> list[ProviderConfig]: ...

    @abstractmethod
    def get_provider(self, name: str) -> ProviderConfig | None: ...

    @abstractmethod
    def upsert_provider(self, cfg: ProviderConfig) -> None: ...

    @abstractmethod
    def delete_provider(self, name: str) -> bool: ...

    # ── Settings (UI-managed runtime config) ────────────────────────────────────

    @abstractmethod
    def get_setting(self, key: str) -> str | None:
        """Raw stored value for a setting key, or None if unset."""

    @abstractmethod
    def set_setting(self, key: str, value: str) -> None:
        """Persist a setting value (upsert)."""

    @abstractmethod
    def all_settings(self) -> dict[str, str]:
        """All persisted settings as a key→value map."""

    # ── API keys (per-user auth) ────────────────────────────────────────────────

    @abstractmethod
    def all_api_keys(self) -> list[ApiKey]: ...

    @abstractmethod
    def create_api_key(self, key: ApiKey) -> ApiKey: ...

    @abstractmethod
    def get_api_key_by_hash(self, key_hash: str) -> ApiKey | None: ...

    @abstractmethod
    def touch_api_key(self, key_hash: str) -> None:
        """Record that a key was just used (updates last_used_at)."""

    @abstractmethod
    def set_api_key_enabled(self, key_prefix: str, enabled: bool) -> bool:
        """Enable/disable a key by prefix. Returns False if no key matched."""

    @abstractmethod
    def delete_api_key(self, key_prefix: str) -> bool: ...

    @abstractmethod
    def recreate_api_key(
        self, key_prefix: str, *, new_hash: str, new_prefix: str
    ) -> ApiKey | None:
        """Rotate the secret of an existing key, keyed by its current prefix.

        Replaces key_hash + key_prefix with the new values and resets
        last_used_at, preserving user/scope/limits/enabled. Returns the updated
        record, or None if no key matched. The old secret stops working.
        """

    # ── Usage log ────────────────────────────────────────────────────────────

    @abstractmethod
    def record_usage(self, usage: UsageRecord) -> None: ...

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
        """Record whether the user re-asked ("reject") or continued ("moved_on")
        after a model's answer. Optional, like failures."""

    def reject_counts(self, bucket: str, since_ts: str) -> dict[str, tuple[int, int]]:
        """model -> (rejects, n) for one bucket since since_ts."""
        return {}

    def set_tool_probe(self, model: str, verdict: str, note: str = "") -> None:
        """Store the verdict of a tool-call probe. Optional, like failures."""

    def record_model_failure(
        self,
        model: str,
        *,
        status: int,
        detail: str,
        user: str = "",
        failed_over_to: str = "",
        retry_after_s: int = 0,
        key_prefix: str = "",
    ) -> None:
        """Remember that a dispatch to `model` failed, and why. Optional: a store
        that keeps nothing simply never cools a model down."""

    def recent_model_failures(self, since_ts: str, limit: int = 200) -> list[dict]:
        """Failures at/after an ISO timestamp, newest first."""
        return []

    def limits_report(self, since_ts: str) -> dict:
        """Limit trouble (cut-off replies, lowered ceilings, provider refusals)
        per key and model since an ISO timestamp. Optional: a store that keeps
        nothing reports nothing."""
        return {"usage": [], "failures": []}

    def update_api_key_limits(self, key_prefix: str, **limits) -> ApiKey | None:
        """Change a key's limit profile in place. Returns the updated key, or
        None when no key has that prefix. Optional for stores without keys."""
        return None

    @abstractmethod
    def recent_usage(self, user: str, since_ts: str) -> list[UsageRecord]:
        """Usage rows for a user at/after an ISO timestamp (for quota checks)."""

    @abstractmethod
    def spend_since(self, *, user_prefix: str, since_ts: str) -> float:
        """Total $ charged to users whose name starts with `user_prefix`.

        Unlike every other aggregate here this counts **overhead rows too**: a
        classification the visitor's prompt triggered is money spent on their
        behalf, and a spend cap that ignored it would understate the bill it
        exists to cap. Prefix-matched because anonymous visitors are many users
        ("anon:<session>") sharing one budget.
        """

    @abstractmethod
    def spend_for_user(self, *, user: str, since_ts: str) -> float:
        """Total $ charged to exactly one user, counting overhead rows.

        The exact-match sibling of `spend_since`, and a separate method rather
        than a flag because a per-account cap cannot use LIKE at all: one account
        label can be a prefix of another, so a prefix match would bill one account
        for a stranger's spend. Overhead is included for the same reason as
        `spend_since` — it is money this user's prompts caused.
        """

    @abstractmethod
    def usage_summary(self, *, user: str | None = None, since_ts: str = "") -> dict:
        """Aggregated usage for the dashboard (totals + group-bys).

        user=None aggregates all users and includes a by_user breakdown;
        a specific user scopes to their rows and omits by_user. since_ts
        ("" = unbounded) bounds the window.
        """

    def performance_summaries(self):
        """Recent completed provider performance, if this store measures it."""
        return {}

    @abstractmethod
    def usage_profiles(self, *, since_ts: str = "", limit: int = 200) -> list[dict]:
        """Distinct prompt profiles actually routed, most frequent first.

        Each entry is {"profile": <normalize_profile-shaped dict>,
        "routed_model": str, "requests": int}. Rows with no recorded profile
        (pre-migration, or the legacy domain/complexity path) are omitted, so an
        empty list means "no profile traffic yet", not "no traffic".
        """

    def profile_coverage(self) -> dict:
        """How much of the catalog's profile *shape* has actually been judged.

        Routing quality rests on model profiles: benchmarks own the level, but
        the shape (which fields a model is strong or weak in) comes from the cue
        table unless the LLM rater has judged the model. Until now there was no
        number answering "how good are the profiles right now" — this is it.

        Returns {"models": total, "rated": n, "rules_only": n, "flat": n}.
        `rated` counts models carrying an LLM shape judgment; `flat` counts
        models whose deterministic profile is (near-)identical across every
        field — the signature of a blurb that matched no cue, the exact case
        profile routing exists to eliminate. `rules_only` is the rest: shaped
        by the cue table, never judged. The three buckets partition `models`.
        Concrete stores override this; the default returns an empty report
        rather than pretending.
        """
        return {"models": 0, "rated": 0, "rules_only": 0, "flat": 0}

    @abstractmethod
    def overview_flows(self, *, since_ts: str) -> dict:
        """Per-user aggregates for the dashboard overview: {"by_user": [...]}.

        Unlike usage_summary this is not scoped to one user -- it returns one row
        per user since `since_ts`, and the caller picks the caller's own row and
        ranks against the rest. Each entry carries requests/cost/tokens plus
        errors, first/last timestamps and active_days, which the windowed summary
        has no column for.
        """

    @abstractmethod
    def cheap_model_requests(self, *, since_ts: str, user: str | None) -> int:
        """User requests served at cost tier <= 2, per the live model catalog.

        user=None counts all users. Models no longer in the catalog count as
        neither cheap nor escalated.
        """

    @abstractmethod
    def priced_model_requests(self, *, since_ts: str, user: str | None) -> int:
        """User requests whose model still has a known price. Savings denominator.

        0 means the saving is genuinely not computable, which the UI reports as
        unavailable rather than as a zero saving.
        """

    @abstractmethod
    def premium_equivalent_cost(
        self, *, since_ts: str, user: str | None
    ) -> tuple[float, float] | None:
        """(premium, actual) for this traffic's priced subset; None if none priced.

        Both halves describe the same rows on purpose — see SqliteStore for why
        comparing a subset's baseline against a superset's spend can go negative.
        """

    # ── Files (uploads) ────────────────────────────────────────────────────────

    @abstractmethod
    def create_file(self, rec: FileRecord) -> FileRecord:
        """Persist file metadata (bytes are written to disk separately)."""

    @abstractmethod
    def get_file(self, file_id: str) -> FileRecord | None: ...

    @abstractmethod
    def list_files(self, user: str | None = None) -> list[FileRecord]:
        """All file metadata, optionally filtered to one owner."""

    @abstractmethod
    def delete_file(self, file_id: str) -> bool:
        """Delete file metadata by id. Returns False if nothing matched."""

    # ── Chat history (conversations) ─────────────────────────────────────────────

    @abstractmethod
    def create_conversation(self, conv: Conversation) -> Conversation:
        """Persist a new conversation (fills created_at/updated_at if empty)."""

    @abstractmethod
    def get_conversation(self, conversation_id: str) -> Conversation | None: ...

    @abstractmethod
    def list_conversations(
        self,
        user: str | None = None,
        *,
        tag: str | None = None,
        caller: str | None = None,
    ) -> list[Conversation]:
        """Conversations, newest-updated first, optionally filtered to one owner
        (`user`) and/or one grouping label (`tag`). Each record carries its tags.

        `caller` is the identity asking, and it gates privacy: a thread with
        shared=False is returned only to its own owner. caller=None yields shared
        threads only — the fail-safe direction, losing rows rather than leaking."""

    @abstractmethod
    def list_conversation_users(self, *, caller: str | None = None) -> list[str]:
        """Every distinct owner with at least one conversation the caller may see,
        sorted. Backs the admin's owner filter, so it lists who actually has visible
        chat history — an owner whose every thread is private is omitted, since
        appearing here would itself report that they exist."""

    @abstractmethod
    def update_conversation(
        self,
        conversation_id: str,
        *,
        title: str | None = None,
        tags: list[str] | None = None,
        shared: bool | None = None,
    ) -> bool:
        """Rename, replace the tag set, and/or set admin visibility. Fields left
        None are untouched; `tags=[]` clears them. False if nothing matched."""

    @abstractmethod
    def reassign_conversations(self, *, from_user: str, to_user: str) -> int:
        """Move every conversation owned by `from_user` to `to_user`; count moved.

        What makes signing up non-destructive. A visitor who has been chatting
        anonymously and then creates an account is the same person one second
        later, but they are a different `user` string — so without this, the moment
        they commit to the service is the moment their whole history disappears."""

    @abstractmethod
    def delete_conversation(self, conversation_id: str) -> bool:
        """Delete a conversation, its messages, and its tags. False if nothing
        matched."""

    @abstractmethod
    def add_chat_message(self, msg: ChatMessage) -> ChatMessage:
        """Append a message to a conversation (assigns ordinal + ts, bumps the
        conversation's updated_at)."""

    @abstractmethod
    def list_chat_messages(self, conversation_id: str) -> list[ChatMessage]:
        """All messages in a conversation, in send order (by ordinal)."""

    # ── Bad-response reports ─────────────────────────────────────────────────────

    @abstractmethod
    def create_report(self, rec: Report) -> Report:
        """File a report (fills ts if empty, assigns the id)."""

    @abstractmethod
    def list_reports(self, limit: int = 100) -> list[Report]:
        """Reports newest first, capped at `limit`. Each carries its transcript."""

    @abstractmethod
    def set_report_issue(self, report_id: int, issue_url: str, error: str) -> None:
        """Record where the report was mirrored to on GitHub, or why it wasn't."""

    @abstractmethod
    def delete_report(self, report_id: int) -> bool:
        """Delete one report. False if nothing matched."""

    # Responses state is independent of web UI conversations, private to its owner.
    @abstractmethod
    def save_response(
        self,
        owner: str,
        response: dict,
        input_items: list[dict],
        *,
        create: bool = False,
    ) -> None: ...

    @abstractmethod
    def get_response(self, response_id: str, owner: str) -> dict | None: ...

    @abstractmethod
    def delete_response(self, response_id: str, owner: str) -> bool: ...
