"""SqliteStore — default self-contained SQLite implementation of MatrixStore."""

from __future__ import annotations
import json
import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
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
from smart_ai_router.profiler import apply_ratings, baseline_profile
from smart_ai_router.routing_performance import (
    PerformanceSample,
    PerformanceSummary,
    summarize_performance,
)
from smart_ai_router.store.base import MatrixStore

_logger = logging.getLogger(__name__)


def _utcnow_iso() -> str:
    """UTC timestamp in ISO-8601, used for key/usage bookkeeping."""
    return datetime.now(timezone.utc).isoformat()


# Local alias: `baseline_profile` reads better at its definition than at the two
# call sites here, where the point is just "write the deterministic one".
_baseline = baseline_profile

# The one UsageRecord.kind that means "a user asked for this". Everything else is
# the router spending on its own behalf (classification, model profiling), and the
# SQL below uses COALESCE(kind, ...) rather than a bare comparison so a row
# somehow written without a kind still counts as user traffic — which is what it
# would have been before the column existed.
_PROXY_KIND = "proxy"
_IS_PROXY = f"COALESCE(kind, '{_PROXY_KIND}') = '{_PROXY_KIND}'"
_IS_OVERHEAD = f"COALESCE(kind, '{_PROXY_KIND}') != '{_PROXY_KIND}'"
# The same test, qualified for queries that alias usage_log as `u` (the overview
# aggregates below, which join it to `models`). Kept beside the unqualified pair
# so the two can never drift apart on what counts as user traffic.
_IS_PROXY_U = f"COALESCE(u.kind, '{_PROXY_KIND}') = '{_PROXY_KIND}'"
# "This request has a price we can compare" — true for a metered model, and for a
# local one too, which is genuinely $0 rather than unknown. The distinction matters:
# a hosted model with both rates 0 means the catalog has no price for it, and
# including it would invent a baseline comparison out of an unknown.
_IS_PRICED_U = "(m.cost_input > 0 OR m.cost_output > 0 OR m.provider = 'ollama')"

# How fast ModelSpec.observed_tps forgets. 0.2 → the last ~5 calls dominate.
_TPS_ALPHA = 0.2
# Below this many completion tokens a call is mostly time-to-first-token, so its
# tokens/sec says more about queueing than about how fast the model generates.
_TPS_MIN_TOKENS = 32


class SqliteStore(MatrixStore):
    def __init__(self, path: str | Path = "~/.smart_ai_router.db"):
        self._path = Path(path).expanduser()
        self._performance_cache: tuple[float, dict[str, PerformanceSummary]] | None = (
            None
        )
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._migrate()
        with self._lock:
            columns = {r[1] for r in self._conn.execute("PRAGMA table_info(usage_log)")}
            if "provider_attempt_ms" not in columns:
                self._conn.execute(
                    "ALTER TABLE usage_log ADD COLUMN provider_attempt_ms INTEGER NOT NULL DEFAULT 0"
                )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_usage_performance_ts ON usage_log(ts) "
                "WHERE provider_attempt_ms > 0"
            )
            self._conn.commit()

    def _migrate(self) -> None:
        with self._lock:
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS models (
                    value         TEXT PRIMARY KEY,
                    provider      TEXT DEFAULT '',
                    cost          INTEGER DEFAULT 0,
                    ctx_k         INTEGER DEFAULT 0,
                    tools         INTEGER DEFAULT 0,
                    vision        INTEGER DEFAULT 0,
                    reliability   REAL DEFAULT 1.0,
                    cost_input    REAL DEFAULT 0.0,
                    cost_output   REAL DEFAULT 0.0,
                    competence_coding     REAL DEFAULT 0.0,
                    competence_docs       REAL DEFAULT 0.0,
                    competence_reasoning  REAL DEFAULT 0.0,
                    competence_general    REAL DEFAULT 0.0
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS providers (
                    name     TEXT PRIMARY KEY,
                    kind     TEXT NOT NULL,
                    enabled  INTEGER DEFAULT 1,
                    api_key  TEXT DEFAULT '',
                    base_url TEXT DEFAULT '',
                    timeout  INTEGER DEFAULT 15
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS api_keys (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    key_hash      TEXT UNIQUE NOT NULL,
                    user          TEXT NOT NULL,
                    key_prefix    TEXT DEFAULT '',
                    enabled       INTEGER DEFAULT 1,
                    scope_models  TEXT DEFAULT '',
                    max_tier      INTEGER DEFAULT 0,
                    rl_window_s   INTEGER DEFAULT 0,
                    rl_max_req    INTEGER DEFAULT 0,
                    rl_max_tokens INTEGER DEFAULT 0,
                    created_at    TEXT DEFAULT '',
                    last_used_at  TEXT DEFAULT ''
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS usage_log (
                    id                INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts                TEXT DEFAULT '',
                    user              TEXT DEFAULT '',
                    key_prefix        TEXT DEFAULT '',
                    routed_model      TEXT DEFAULT '',
                    domain            TEXT DEFAULT '',
                    complexity        TEXT DEFAULT '',
                    prompt_tokens     INTEGER DEFAULT 0,
                    completion_tokens INTEGER DEFAULT 0,
                    cost_usd          REAL DEFAULT 0.0,
                    status            INTEGER DEFAULT 200
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_usage_user_ts ON usage_log (user, ts)"
            )
            # One row per answered turn: did the user re-ask (reject) or move on.
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS turn_outcome (
                    id      INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts      TEXT DEFAULT '',
                    user    TEXT DEFAULT '',
                    model   TEXT DEFAULT '',
                    bucket  TEXT DEFAULT '',
                    stakes  TEXT DEFAULT '',
                    outcome TEXT DEFAULT '',
                    source  TEXT DEFAULT '',
                    explored INTEGER DEFAULT 0
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_turn_outcome_bucket_ts "
                "ON turn_outcome (bucket, ts)"
            )
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS model_failures (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts             TEXT DEFAULT '',
                    model          TEXT DEFAULT '',
                    status         INTEGER DEFAULT 0,
                    detail         TEXT DEFAULT '',
                    user           TEXT DEFAULT '',
                    failed_over_to TEXT DEFAULT ''
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_model_failures_ts ON model_failures (ts)"
            )
            failure_columns = {
                r[1] for r in self._conn.execute("PRAGMA table_info(model_failures)")
            }
            if "retry_after_s" not in failure_columns:
                self._conn.execute(
                    "ALTER TABLE model_failures ADD COLUMN retry_after_s INTEGER DEFAULT 0"
                )
            if "key_prefix" not in failure_columns:
                # Which key the failed request came in on, so failures can be
                # counted per tool once each tool has its own key.
                self._conn.execute(
                    "ALTER TABLE model_failures ADD COLUMN key_prefix TEXT DEFAULT ''"
                )
            key_columns = {
                r[1] for r in self._conn.execute("PRAGMA table_info(api_keys)")
            }
            # Additive migration: per-key limit profile (see models.ApiKey). The
            # defaults reproduce today's behavior exactly: not admin, no key
            # ceilings, failover from the setting.
            for name, sql_type in (
                ("is_admin", "INTEGER DEFAULT 0"),
                ("max_output_tokens", "INTEGER DEFAULT 0"),
                ("default_max_tokens", "INTEGER DEFAULT 0"),
                ("failover_attempts", "INTEGER DEFAULT -1"),
            ):
                if name not in key_columns:
                    self._conn.execute(
                        f"ALTER TABLE api_keys ADD COLUMN {name} {sql_type}"
                    )
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS files (
                    id             TEXT PRIMARY KEY,
                    user           TEXT DEFAULT '',
                    filename       TEXT DEFAULT '',
                    purpose        TEXT DEFAULT 'assistants',
                    mime           TEXT DEFAULT 'application/octet-stream',
                    bytes          INTEGER DEFAULT 0,
                    path           TEXT DEFAULT '',
                    extracted_text TEXT DEFAULT '',
                    created_at     TEXT DEFAULT ''
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_files_user ON files (user)"
            )
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS conversations (
                    id         TEXT PRIMARY KEY,
                    user       TEXT DEFAULT '',
                    title      TEXT DEFAULT 'New chat',
                    created_at TEXT DEFAULT '',
                    updated_at TEXT DEFAULT '',
                    shared     INTEGER DEFAULT 1
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversations_user "
                "ON conversations (user, updated_at)"
            )
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    ordinal         INTEGER DEFAULT 0,
                    role            TEXT DEFAULT 'user',
                    content         TEXT DEFAULT '',
                    content_json    INTEGER DEFAULT 0,
                    ts              TEXT DEFAULT ''
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chat_messages_conv "
                "ON chat_messages (conversation_id, ordinal)"
            )
            # A conversation's grouping labels. Many-to-many on purpose: a thread
            # can sit in more than one group, so this is a join table rather than
            # a column on conversations.
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS conversation_tags (
                    conversation_id TEXT NOT NULL,
                    tag             TEXT NOT NULL,
                    PRIMARY KEY (conversation_id, tag)
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversation_tags_tag "
                "ON conversation_tags (tag)"
            )
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key   TEXT PRIMARY KEY,
                    value TEXT DEFAULT ''
                )
            """)
            # Bad-response reports. `transcript_json` is a snapshot rather than a
            # join back to chat_messages: the reporter can delete the thread the
            # next minute, and an unsaved chat has no rows to join to.
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS reports (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts              TEXT DEFAULT '',
                    user            TEXT DEFAULT '',
                    conversation_id TEXT DEFAULT '',
                    description     TEXT DEFAULT '',
                    transcript_json TEXT DEFAULT '[]',
                    meta_json       TEXT DEFAULT '{}',
                    issue_url       TEXT DEFAULT '',
                    github_error    TEXT DEFAULT ''
                )
            """)
            # Additive migration: where the report was mirrored to, and why it
            # wasn't, for DBs created before reports could become GitHub issues.
            for column in ("issue_url", "github_error"):
                try:
                    self._conn.execute(
                        f"ALTER TABLE reports ADD COLUMN {column} TEXT DEFAULT ''"
                    )
                except sqlite3.OperationalError:
                    pass  # already exists
            # Additive migration: vision column added after initial release
            try:
                self._conn.execute(
                    "ALTER TABLE models ADD COLUMN vision INTEGER DEFAULT 0"
                )
            except sqlite3.OperationalError:
                pass  # already exists
            # Additive migration: flag rows whose tokens were estimated locally
            # (streamed responses without a provider usage block) vs measured.
            try:
                self._conn.execute(
                    "ALTER TABLE usage_log ADD COLUMN tokens_estimated INTEGER DEFAULT 0"
                )
            except sqlite3.OperationalError:
                pass  # already exists
            # Additive migration: per-field capability profile + the provider
            # description it was derived from. Stored as JSON rather than one
            # column per taxonomy field so the taxonomy can grow without a
            # schema change; an empty string means "not profiled yet", and the
            # router falls back to the four competence columns for those rows
            # until the next sync fills them in.
            #
            # profile_ratings_json / profile_note hold the optional LLM shape
            # judgment. Deliberately separate from profile_json rather than baked
            # into it: profile_json stays the deterministic sync output, so a
            # re-sync with fresh benchmarks re-levels the profile and the ratings
            # re-apply on read with no second LLM call.
            #
            # `agentic` is measured loop stamina, on its own column rather than in
            # profile_json because it is not a taxonomy field. DEFAULT 0.0 reads as
            # "never measured" everywhere, which is what a pre-migration row
            # honestly is — and what the router treats as exempt, not incapable.
            #
            # structured_outputs / reasoning are capability flags in the same family
            # as tools and vision, and get columns for the same reason: the router
            # filters on them. DEFAULT 0 makes a pre-migration row read as "does not
            # support schema-constrained replies", which is the safe direction — it
            # keeps that row out of helper duty until the next sync says otherwise,
            # rather than sending it a schema it would silently ignore.
            for column, decl in (
                ("profile_json", "TEXT DEFAULT ''"),
                ("description", "TEXT DEFAULT ''"),
                ("profile_ratings_json", "TEXT DEFAULT ''"),
                ("profile_note", "TEXT DEFAULT ''"),
                ("agentic", "REAL DEFAULT 0.0"),
                ("structured_outputs", "INTEGER DEFAULT 0"),
                ("reasoning", "INTEGER DEFAULT 0"),
                # Output ceiling the *model* imposes (ModelSpec.max_output).
                # DEFAULT 0 reads as "unknown", which is what a pre-migration row
                # honestly is, and is the safe direction: unknown means we send
                # the configured budget rather than a number derived from a guess
                # at the model's limit.
                ("max_output", "INTEGER DEFAULT 0"),
                # Measured completion tokens/sec (ModelSpec.observed_tps), an EWMA
                # over real traffic. DEFAULT 0.0 reads as "never measured", which
                # the router exempts rather than penalizing.
                #
                # Deliberately absent from upsert_model's DO UPDATE SET: this is
                # the one column the catalog does not own, and a sync must not
                # reset it. Omission is what preserves it — see record_usage.
                ("observed_tps", "REAL DEFAULT 0.0"),
                # When that measurement was last updated, so the router can tell a
                # current reading from a stale one. Same omission from
                # upsert_model, for the same reason.
                #
                # This is what keeps the throughput floor from being a one-way
                # ratchet: an excluded model is never called, so it can never
                # re-measure itself, and without an expiry a single bad afternoon
                # would demote it permanently. DEFAULT '' reads as "unknown age",
                # which is treated as stale — the safe direction, since it means a
                # model is re-measured rather than judged on a figure of unknown
                # vintage.
                ("observed_tps_at", "TEXT DEFAULT ''"),
                # Share of tool-bearing turns the model answered with *something*
                # (ModelSpec.observed_tool_health), same EWMA and the same "0.0 =
                # never measured, therefore exempt" convention. Also absent from
                # upsert_model's DO UPDATE SET, for the same reason: the catalog
                # cannot know how a model behaves against this deployment's
                # clients, so a sync must not reset it.
                ("observed_tool_health", "REAL DEFAULT 0.0"),
                # Age of that reading, and the same escape from the one-way ratchet
                # as observed_tps_at: a model the tool floor excludes stops getting
                # the tool-bearing traffic that would redeem it, so the measurement
                # has to expire on its own.
                ("observed_tool_health_at", "TEXT DEFAULT ''"),
                # Verdict of the router's own tool-call probe (ModelSpec.tool_probe).
                # Absent from upsert_model's DO UPDATE SET so a sync keeps it.
                ("tool_probe", "TEXT DEFAULT ''"),
                ("tool_probe_note", "TEXT DEFAULT ''"),
                ("tool_probe_at", "TEXT DEFAULT ''"),
            ):
                try:
                    self._conn.execute(f"ALTER TABLE models ADD COLUMN {column} {decl}")
                except sqlite3.OperationalError:
                    pass  # already exists
            try:
                self._conn.execute(
                    "ALTER TABLE usage_log ADD COLUMN modality TEXT DEFAULT ''"
                )
            except sqlite3.OperationalError:
                pass  # already exists; historical rows remain unclassified
            # Additive migration: the full prompt profile behind each routing
            # decision. domain/complexity are a lossy summary; this is what the
            # router actually matched on, and it is what makes a profiler change
            # auditable against real traffic instead of synthetic prompts.
            try:
                self._conn.execute(
                    "ALTER TABLE usage_log ADD COLUMN profile_json TEXT DEFAULT ''"
                )
            except sqlite3.OperationalError:
                pass  # already exists
            # Additive migration: what kind of call this row is (UsageRecord.kind).
            # The router bills for calls nobody requested — prompt classification,
            # the refine pass, model profiling — and those used to go unrecorded, so
            # the usage page understated the real spend. They are logged as rows of
            # their own now, and this column is what keeps them out of the user-traffic
            # aggregates. DEFAULT 'proxy' is correct for every pre-existing row: before
            # this column existed, a usage row could only be a proxied request.
            try:
                self._conn.execute(
                    "ALTER TABLE usage_log ADD COLUMN kind TEXT DEFAULT 'proxy'"
                )
            except sqlite3.OperationalError:
                pass  # already exists
            # Additive migration: which classifier produced the profile that routed
            # this request (UsageRecord.classifier). Every failure in the classifier
            # chain degrades silently to a cheaper judgment and still answers the
            # request, so a broken pin looks exactly like a working one from the
            # outside. '' for rows written before the column, which is honest —
            # those rows genuinely don't know.
            try:
                self._conn.execute(
                    "ALTER TABLE usage_log ADD COLUMN classifier TEXT DEFAULT ''"
                )
            except sqlite3.OperationalError:
                pass  # already exists
            # Additive migration: provider wall-clock for the dispatch, in ms
            # (UsageRecord.latency_ms). Throughput was the one routing axis nothing
            # could see — no catalog reports it, and it isn't a property of the
            # model alone, since local weights run at whatever speed this host
            # manages. 0 for rows written before the column, which is honest.
            try:
                self._conn.execute(
                    "ALTER TABLE usage_log ADD COLUMN latency_ms INTEGER DEFAULT 0"
                )
            except sqlite3.OperationalError:
                pass  # already exists
            # Additive migration: did this call offer tools, and did the model stall
            # on them (UsageRecord.tools_offered / tool_stalled). Kept per row for
            # the same reason latency_ms is: the model's running average cannot
            # answer "was it stalling *then*", so a provider having a bad hour and a
            # model that simply cannot hold a tool loop collapse into one number,
            # and only one of them is worth routing around. 0 for rows written
            # before the columns, which reads as "no tools offered" — honest, since
            # those rows genuinely never recorded it and so contribute no sample.
            for _usage_col, _usage_decl in (
                ("tools_offered", "INTEGER DEFAULT 0"),
                ("tool_stalled", "INTEGER DEFAULT 0"),
                ("explored", "INTEGER DEFAULT 0"),
                ("cached_tokens", "INTEGER DEFAULT 0"),
            ):
                try:
                    self._conn.execute(
                        f"ALTER TABLE usage_log ADD COLUMN {_usage_col} {_usage_decl}"
                    )
                except sqlite3.OperationalError:
                    pass  # already exists
            # Additive migration: was the answered turn an explored pick. 0 for
            # older rows, which predate exploration being recorded.
            try:
                self._conn.execute(
                    "ALTER TABLE turn_outcome ADD COLUMN explored INTEGER DEFAULT 0"
                )
            except sqlite3.OperationalError:
                pass  # already exists
            # Additive migration: whether the admin identity may see this thread.
            # DEFAULT 1 backfills every existing chat as shared, which is both the
            # product default and the only honest read of history written before the
            # choice existed — nobody who created those threads asked for privacy, so
            # silently hiding them would misreport what the admin used to be able to
            # see rather than protect anything.
            try:
                self._conn.execute(
                    "ALTER TABLE conversations ADD COLUMN shared INTEGER DEFAULT 1"
                )
            except sqlite3.OperationalError:
                pass  # already exists
            # Negative prices came from OpenRouter's -1 "variable price" sentinel
            # (see sync._sync_openrouter). Their usage rows summed to a negative
            # spend; zero is the honest "unknown". Idempotent: a no-op once clean.
            for stmt in (
                "UPDATE usage_log SET cost_usd=0 WHERE cost_usd<0",
                "UPDATE models SET cost_input=0, cost_output=0 "
                "WHERE cost_input<0 OR cost_output<0",
            ):
                try:
                    self._conn.execute(stmt)
                except sqlite3.OperationalError:
                    pass  # a column from a later migration isn't there yet: nothing to clean
            # Additive migration: this reply was cut off at the output ceiling.
            # DEFAULT 0 backfills history as untruncated, which is a claim we
            # can't verify — the flag wasn't recorded, so some old replies really
            # were cut off and will keep looking merely terse. Guessing from the
            # text would be worse: a reply that legitimately ends without
            # punctuation would get a warning it doesn't deserve, and a warning
            # that is sometimes wrong is worth less than no warning at all.
            try:
                self._conn.execute(
                    "ALTER TABLE chat_messages ADD COLUMN truncated INTEGER DEFAULT 0"
                )
            except sqlite3.OperationalError:
                pass  # already exists
            for name, sql_type in (
                ("requested_model", "TEXT DEFAULT ''"),
                ("escalated", "INTEGER DEFAULT 0"),
                # Why a reply stopped and what output ceiling it ran under. See
                # UsageRecord.finish_reason / requested_max_tokens. Empty / 0 for
                # older rows, which never recorded it.
                ("finish_reason", "TEXT DEFAULT ''"),
                ("requested_max_tokens", "INTEGER DEFAULT 0"),
                ("sent_max_tokens", "INTEGER DEFAULT 0"),
                ("clamp_reason", "TEXT DEFAULT ''"),
            ):
                try:
                    self._conn.execute(
                        f"ALTER TABLE usage_log ADD COLUMN {name} {sql_type}"
                    )
                except sqlite3.OperationalError:
                    pass  # already exists
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS responses (
                    id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    expires_at INTEGER NOT NULL,
                    response_json TEXT NOT NULL,
                    input_json TEXT NOT NULL
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS responses_expiry ON responses(expires_at)"
            )
            self._conn.execute(
                "DELETE FROM responses WHERE expires_at <= ?", (int(time.time()),)
            )
            self._conn.commit()

    def save_response(
        self,
        owner: str,
        response: dict,
        input_items: list[dict],
        *,
        create: bool = False,
    ) -> None:
        """30-day retention; updates never resurrect a deleted/expired response."""
        with self._lock:
            now = int(time.time())
            self._conn.execute("DELETE FROM responses WHERE expires_at <= ?", (now,))
            if create:
                self._conn.execute(
                    "INSERT INTO responses VALUES (?, ?, ?, ?, ?)",
                    (
                        response["id"],
                        owner,
                        now + 30 * 86400,
                        json.dumps(response),
                        json.dumps(input_items),
                    ),
                )
            else:
                self._conn.execute(
                    "UPDATE responses SET response_json = ? WHERE id = ? AND owner = ?",
                    (json.dumps(response), response["id"], owner),
                )
            self._conn.commit()

    def get_response(self, response_id: str, owner: str) -> dict | None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM responses WHERE expires_at <= ?", (int(time.time()),)
            )
            row = self._conn.execute(
                "SELECT response_json, input_json FROM responses WHERE id = ? AND owner = ?",
                (response_id, owner),
            ).fetchone()
            self._conn.commit()
        return (
            {"response": json.loads(row[0]), "input": json.loads(row[1])}
            if row
            else None
        )

    def delete_response(self, response_id: str, owner: str) -> bool:
        with self._lock:
            result = self._conn.execute(
                "DELETE FROM responses WHERE id = ? AND owner = ? AND expires_at > ?",
                (response_id, owner, int(time.time())),
            )
            self._conn.commit()
            return result.rowcount > 0

    def all_models(self) -> list[ModelSpec]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM models").fetchall()
        return [self._row_to_spec(r) for r in rows]

    def upsert_model(self, spec: ModelSpec) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO models (
                    value, provider, cost, ctx_k, tools, vision, reliability,
                    cost_input, cost_output,
                    competence_coding, competence_docs,
                    competence_reasoning, competence_general,
                    profile_json, description,
                    profile_ratings_json, profile_note, agentic,
                    structured_outputs, reasoning, max_output
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(value) DO UPDATE SET
                    provider=excluded.provider,
                    cost=excluded.cost,
                    ctx_k=excluded.ctx_k,
                    tools=excluded.tools,
                    vision=excluded.vision,
                    reliability=excluded.reliability,
                    cost_input=excluded.cost_input,
                    cost_output=excluded.cost_output,
                    competence_coding=excluded.competence_coding,
                    competence_docs=excluded.competence_docs,
                    competence_reasoning=excluded.competence_reasoning,
                    competence_general=excluded.competence_general,
                    profile_json=excluded.profile_json,
                    description=excluded.description,
                    profile_ratings_json=excluded.profile_ratings_json,
                    profile_note=excluded.profile_note,
                    agentic=excluded.agentic,
                    structured_outputs=excluded.structured_outputs,
                    reasoning=excluded.reasoning,
                    max_output=excluded.max_output
                """,
                (
                    spec.value,
                    spec.provider,
                    spec.cost,
                    spec.ctx_k,
                    1 if spec.tools else 0,
                    1 if spec.vision else 0,
                    float(max(0.0, min(1.0, spec.reliability))),
                    spec.cost_input,
                    spec.cost_output,
                    spec.competence.get("coding", 0.0),
                    spec.competence.get("docs", 0.0),
                    spec.competence.get("reasoning", 0.0),
                    spec.competence.get("general", 0.0),
                    # The *baseline* goes in profile_json, never the composed
                    # profile. `spec.profile` came back from a read with ratings
                    # already applied, so writing it would re-apply them on the
                    # next read and drift the scores further every round trip.
                    json.dumps(_baseline(spec), sort_keys=True)
                    if _baseline(spec)
                    else "",
                    spec.description,
                    json.dumps(spec.profile_ratings, sort_keys=True)
                    if spec.profile_ratings
                    else "",
                    spec.profile_note,
                    float(max(0.0, min(1.0, spec.agentic))),
                    1 if spec.structured_outputs else 0,
                    1 if spec.reasoning else 0,
                    max(0, int(spec.max_output or 0)),
                ),
            )
            self._conn.commit()

    def get(self, value: str) -> ModelSpec | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM models WHERE value=?", (value,)
            ).fetchone()
        return self._row_to_spec(row) if row else None

    def delete_model(self, value: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM models WHERE value=?", (value,))
            self._conn.commit()
        return cur.rowcount > 0

    # ── Provider config ───────────────────────────────────────────────────────

    def all_providers(self) -> list[ProviderConfig]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM providers").fetchall()
        return [self._row_to_provider(r) for r in rows]

    def get_provider(self, name: str) -> ProviderConfig | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM providers WHERE name=?", (name,)
            ).fetchone()
        return self._row_to_provider(row) if row else None

    def upsert_provider(self, cfg: ProviderConfig) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO providers (name, kind, enabled, api_key, base_url, timeout)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(name) DO UPDATE SET
                       kind=excluded.kind,
                       enabled=excluded.enabled,
                       api_key=excluded.api_key,
                       base_url=excluded.base_url,
                       timeout=excluded.timeout
                """,
                (
                    cfg.name,
                    cfg.kind,
                    1 if cfg.enabled else 0,
                    cfg.api_key,
                    cfg.base_url,
                    cfg.timeout,
                ),
            )
            self._conn.commit()

    def delete_provider(self, name: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM providers WHERE name=?", (name,))
            self._conn.commit()
        return cur.rowcount > 0

    # ── Settings (UI-managed runtime config) ────────────────────────────────────

    def get_setting(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key=?", (key,)
            ).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO settings (key, value) VALUES (?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (key, value),
            )
            self._conn.commit()

    def all_settings(self) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
        return {r["key"]: r["value"] for r in rows}

    # ── API keys ────────────────────────────────────────────────────────────

    def all_api_keys(self) -> list[ApiKey]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM api_keys ORDER BY id").fetchall()
        return [self._row_to_api_key(r) for r in rows]

    def create_api_key(self, key: ApiKey) -> ApiKey:
        created = key.created_at or _utcnow_iso()
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO api_keys (
                    key_hash, user, key_prefix, enabled, scope_models, max_tier,
                    rl_window_s, rl_max_req, rl_max_tokens, created_at, last_used_at,
                    is_admin, max_output_tokens, default_max_tokens, failover_attempts
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    key.key_hash,
                    key.user,
                    key.key_prefix,
                    1 if key.enabled else 0,
                    key.scope_models,
                    key.max_tier,
                    key.rl_window_s,
                    key.rl_max_req,
                    key.rl_max_tokens,
                    created,
                    key.last_used_at,
                    1 if key.is_admin else 0,
                    max(0, int(key.max_output_tokens or 0)),
                    max(0, int(key.default_max_tokens or 0)),
                    int(key.failover_attempts),
                ),
            )
            self._conn.commit()
            key.id = cur.lastrowid
        key.created_at = created
        return key

    def get_api_key_by_hash(self, key_hash: str) -> ApiKey | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM api_keys WHERE key_hash=?", (key_hash,)
            ).fetchone()
        return self._row_to_api_key(row) if row else None

    def touch_api_key(self, key_hash: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE api_keys SET last_used_at=? WHERE key_hash=?",
                (_utcnow_iso(), key_hash),
            )
            self._conn.commit()

    def set_api_key_enabled(self, key_prefix: str, enabled: bool) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE api_keys SET enabled=? WHERE key_prefix=?",
                (1 if enabled else 0, key_prefix),
            )
            self._conn.commit()
        return cur.rowcount > 0

    def delete_api_key(self, key_prefix: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM api_keys WHERE key_prefix=?", (key_prefix,)
            )
            self._conn.commit()
        return cur.rowcount > 0

    _LIMIT_FIELDS = (
        "is_admin",
        "scope_models",
        "max_tier",
        "rl_window_s",
        "rl_max_req",
        "rl_max_tokens",
        "max_output_tokens",
        "default_max_tokens",
        "failover_attempts",
    )

    def update_api_key_limits(self, key_prefix: str, **limits) -> ApiKey | None:
        unknown = set(limits) - set(self._LIMIT_FIELDS)
        if unknown:
            raise ValueError(f"unknown key limit(s): {', '.join(sorted(unknown))}")
        if limits:
            cols = ", ".join(f"{name}=?" for name in limits)
            values = [
                (1 if v else 0) if name == "is_admin" else v
                for name, v in limits.items()
            ]
            with self._lock:
                cur = self._conn.execute(
                    f"UPDATE api_keys SET {cols} WHERE key_prefix=?",  # nosec B608 - column names are from _LIMIT_FIELDS
                    (*values, key_prefix),
                )
                self._conn.commit()
            if cur.rowcount == 0:
                return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM api_keys WHERE key_prefix=?", (key_prefix,)
            ).fetchone()
        return self._row_to_api_key(row) if row else None

    def recreate_api_key(
        self, key_prefix: str, *, new_hash: str, new_prefix: str
    ) -> ApiKey | None:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE api_keys SET key_hash=?, key_prefix=?, last_used_at=? "
                "WHERE key_prefix=?",
                (new_hash, new_prefix, "", key_prefix),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM api_keys WHERE key_hash=?", (new_hash,)
            ).fetchone()
        return self._row_to_api_key(row) if row else None

    # ── Usage log ────────────────────────────────────────────────────────────

    def set_tool_probe(self, model: str, verdict: str, note: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE models SET tool_probe=?, tool_probe_note=?, tool_probe_at=? "
                "WHERE value=?",
                (verdict, note[:500], _utcnow_iso(), model),
            )
            self._conn.commit()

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
        with self._lock:
            self._conn.execute(
                "INSERT INTO model_failures (ts, model, status, detail, user, "
                "failed_over_to, retry_after_s, key_prefix) VALUES (?,?,?,?,?,?,?,?)",
                (
                    _utcnow_iso(),
                    model,
                    int(status),
                    detail[:2000],
                    user,
                    failed_over_to,
                    max(0, int(retry_after_s or 0)),
                    key_prefix,
                ),
            )
            self._conn.commit()

    def limits_report(self, since_ts: str) -> dict:
        """How often requests ran into a limit since `since_ts`, per key and model.

        Two sources, because the two kinds of limit leave different traces. A
        reply cut off at its output ceiling is a 200 and lives only in usage_log
        (finish_reason / clamp_reason); a provider refusing a request (context
        too long, rate limited, out of credit) is a model_failures row, kept
        whether or not failover then rescued the request.
        """
        with self._lock:
            usage = self._conn.execute(
                """SELECT user, key_prefix, routed_model,
                          COUNT(*) AS requests,
                          SUM(CASE WHEN finish_reason='length' THEN 1 ELSE 0 END)
                              AS cut_off,
                          SUM(CASE WHEN clamp_reason!='' THEN 1 ELSE 0 END)
                              AS lowered,
                          SUM(CASE WHEN clamp_reason='model_ceiling' THEN 1 ELSE 0 END)
                              AS lowered_model_ceiling,
                          SUM(CASE WHEN clamp_reason='context' THEN 1 ELSE 0 END)
                              AS lowered_context,
                          SUM(CASE WHEN clamp_reason='key_cap' THEN 1 ELSE 0 END)
                              AS lowered_key_cap,
                          SUM(CASE WHEN status>=400 THEN 1 ELSE 0 END) AS errors,
                          SUM(cost_usd) AS cost_usd
                   FROM usage_log
                   WHERE ts>=? AND (kind='proxy' OR kind='' OR kind IS NULL)
                   GROUP BY user, key_prefix, routed_model
                   ORDER BY cut_off DESC, errors DESC, requests DESC""",
                (since_ts,),
            ).fetchall()
            failures = self._conn.execute(
                """SELECT user, key_prefix, model, status, COUNT(*) AS failures,
                          SUM(CASE WHEN failed_over_to!='' THEN 1 ELSE 0 END)
                              AS rescued,
                          MAX(detail) AS sample_detail
                   FROM model_failures
                   WHERE ts>=?
                   GROUP BY user, key_prefix, model, status
                   ORDER BY failures DESC""",
                (since_ts,),
            ).fetchall()
        return {
            "usage": [dict(r) for r in usage],
            "failures": [dict(r) for r in failures],
        }

    def recent_model_failures(self, since_ts: str, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, model, status, detail, user, failed_over_to, "
                "retry_after_s FROM model_failures WHERE ts>=? ORDER BY ts DESC LIMIT ?",
                (since_ts, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def record_usage(self, usage: UsageRecord) -> None:
        ts = usage.ts or _utcnow_iso()
        cost_usd = usage.cost_usd
        if cost_usd < 0:
            _logger.warning(
                "Negative usage cost for model %s; recorded as $0 (price unavailable)",
                usage.routed_model,
            )
            cost_usd = 0.0
        with self._lock:
            self._conn.execute(
                """INSERT INTO usage_log (
                    ts, kind, user, key_prefix, routed_model, domain, complexity,
                    prompt_tokens, completion_tokens, cost_usd, status,
                    tokens_estimated, profile_json, classifier, latency_ms,
                    tools_offered, tool_stalled, modality, requested_model, escalated,
                    explored, provider_attempt_ms, cached_tokens,
                    finish_reason, requested_max_tokens, sent_max_tokens, clamp_reason
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ts,
                    usage.kind or _PROXY_KIND,
                    usage.user,
                    usage.key_prefix,
                    usage.routed_model,
                    usage.domain,
                    usage.complexity,
                    usage.prompt_tokens,
                    usage.completion_tokens,
                    cost_usd,
                    usage.status,
                    1 if usage.tokens_estimated else 0,
                    json.dumps(usage.profile, sort_keys=True) if usage.profile else "",
                    usage.classifier,
                    max(0, int(usage.latency_ms or 0)),
                    1 if usage.tools_offered else 0,
                    1 if usage.tool_stalled else 0,
                    usage.modality
                    if usage.modality in ("text", "sound", "image")
                    else "",
                    usage.requested_model,
                    1 if usage.escalated else 0,
                    1 if usage.explored else 0,
                    max(0, int(usage.provider_attempt_ms or 0)),
                    max(0, int(usage.cached_tokens or 0)),
                    (usage.finish_reason or "")[:32],
                    max(0, int(usage.requested_max_tokens or 0)),
                    max(0, int(usage.sent_max_tokens or 0)),
                    (usage.clamp_reason or "")[:32],
                ),
            )
            self._conn.commit()
        self._blend_throughput(usage)
        self._blend_tool_health(usage)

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
        if outcome not in ("reject", "moved_on"):
            raise ValueError(f"outcome must be 'reject' or 'moved_on', got {outcome!r}")
        with self._lock:
            self._conn.execute(
                "INSERT INTO turn_outcome "
                "(ts, user, model, bucket, stakes, outcome, source, explored) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    _utcnow_iso(),
                    user,
                    model,
                    bucket,
                    stakes,
                    outcome,
                    source,
                    1 if explored else 0,
                ),
            )
            self._conn.commit()

    def reject_counts(self, bucket: str, since_ts: str) -> dict[str, tuple[int, int]]:
        """model -> (rejects, n) for one bucket since since_ts."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT model, SUM(outcome='reject') AS rejects, COUNT(*) AS n "
                "FROM turn_outcome WHERE bucket=? AND ts>=? GROUP BY model",
                (bucket, since_ts or ""),
            ).fetchall()
        return {r["model"]: (int(r["rejects"] or 0), int(r["n"])) for r in rows}

    def performance_summaries(self) -> dict[str, PerformanceSummary]:
        with self._lock:
            now = time.monotonic()
            cached = self._performance_cache
            if cached is not None and now - cached[0] < 30:
                return cached[1]
            utc = datetime.now(timezone.utc)
            since = (utc - timedelta(days=7)).isoformat()
            rows = self._conn.execute(
                """SELECT ts, routed_model, provider_attempt_ms, completion_tokens, tokens_estimated
                   FROM usage_log
                   WHERE ts >= ? AND provider_attempt_ms > 0 AND status BETWEEN 200 AND 299
                     AND kind='proxy' AND modality='text'
                   ORDER BY ts DESC LIMIT 30000""",
                (since,),
            ).fetchall()

            def observations():
                for row in rows:
                    try:
                        timestamp = datetime.fromisoformat(row["ts"]).timestamp()
                    except (ValueError, TypeError):
                        continue
                    latency = row["provider_attempt_ms"]
                    tokens = row["completion_tokens"]
                    tps = (
                        tokens * 1000 / latency
                        if tokens >= 32 and not row["tokens_estimated"]
                        else None
                    )
                    yield PerformanceSample(
                        row["routed_model"], timestamp, latency, tps
                    )

            stats = summarize_performance(observations(), now=utc.timestamp())
            self._performance_cache = (now, stats)
            return stats

    def _blend_throughput(self, usage: UsageRecord) -> None:
        """Fold this call's delivered tokens/sec into the model's running average.

        Why an EWMA and not a mean over the usage log: the log is the audit trail
        and must not be re-scanned on every request, and a lifetime mean would take
        thousands of rows to forget a provider's bad afternoon. `_TPS_ALPHA` at 0.2
        means the last ~5 calls dominate, so a model that becomes slow is demoted
        within a handful of requests. Recovery is *not* symmetric — a model the
        floor excludes stops receiving the traffic that would redeem it — which is
        what `observed_tps_at` and the staleness window exist to fix.

        Skipped unless the call actually generated something over a real interval.
        A 3-token reply is all overhead and would read as absurdly slow; anything
        under `_TPS_MIN_TOKENS` says more about time-to-first-token than about
        throughput, and routing on it would punish models for being asked trivial
        questions.
        """
        if usage.status >= 400 or usage.latency_ms <= 0:
            return
        if usage.completion_tokens < _TPS_MIN_TOKENS or not usage.routed_model:
            return
        # Overhead rows are timed too (triage blocks every request, so its latency
        # is worth seeing) but they must not set the routing average. A classify
        # call emits a few dozen tokens of JSON under a 256-token cap, so it is
        # mostly load and time-to-first-token — the same distortion _TPS_MIN_TOKENS
        # guards against, just above the threshold.
        if (usage.kind or _PROXY_KIND) != _PROXY_KIND:
            return
        tps = usage.completion_tokens / (usage.latency_ms / 1000.0)
        with self._lock:
            # COALESCE handles the pre-migration NULL; the CASE is the EWMA, with
            # the first real measurement adopted outright rather than blended
            # against 0.0 — which would otherwise halve it and report every model
            # as slow until traffic washed the zero out.
            self._conn.execute(
                """UPDATE models SET observed_tps = CASE
                       WHEN COALESCE(observed_tps, 0.0) <= 0.0 THEN ?
                       ELSE (1 - ?) * observed_tps + ? * ?
                   END,
                   observed_tps_at = ?
                   WHERE value = ?""",
                (tps, _TPS_ALPHA, _TPS_ALPHA, tps, _utcnow_iso(), usage.routed_model),
            )
            self._conn.commit()

    def _blend_tool_health(self, usage: UsageRecord) -> None:
        """Fold this tool-bearing turn's outcome into the model's running average.

        The sample is one bit — did the model answer with *something* — so the EWMA
        settles toward the share of tool-bearing turns it did not stall on. Same
        alpha as throughput, so the same "last ~5 calls dominate" applies: a model
        that starts stalling is demoted within a handful of turns rather than after
        a statistically respectable number of them, which is the right trade when
        the alternative is spending two minutes per turn to find out.

        Only tool-bearing proxy calls count. A turn with no tools cannot stall on
        them, and counting it as a success would let ordinary chat traffic inflate
        a model's health until the number said nothing about tool loops at all —
        which for a local model serving mostly chat is exactly how it would earn a
        clean record it has not tested.

        Errors are excluded because a 500 from the provider is not the model
        failing to hold a loop, and attributing it to the model would route around
        a network problem by permanently demoting whatever was unlucky.
        """
        if not usage.tools_offered or usage.status >= 400 or not usage.routed_model:
            return
        if (usage.kind or _PROXY_KIND) != _PROXY_KIND:
            return
        health = 0.0 if usage.tool_stalled else 1.0
        with self._lock:
            # An unmeasured model blends from a prior of 1.0, not from 0.0, and
            # *not* by adopting the first sample outright the way throughput does.
            # Adopting it would be a trap here: this sample is one bit, so a model
            # that stalls on its very first turn would land on exactly 0.0 — which
            # this column defines as "never measured" — and every later stall would
            # re-adopt 0.0 and leave it there. A model that always stalls would stay
            # permanently exempt, which is precisely the case worth catching.
            #
            # The 1.0 prior also says the right thing: innocent until measured
            # otherwise, matching the exemption the router already grants. Because
            # the average only ever approaches zero asymptotically, any nonzero
            # value means "measured" and 0.0 keeps meaning "never touched". At this
            # alpha a consistently stalling model falls under 0.5 by its fourth
            # tool-bearing turn, and a healthy one blends 1.0 into 1.0 and stays.
            self._conn.execute(
                """UPDATE models SET observed_tool_health =
                       (1 - ?) * CASE
                           WHEN COALESCE(observed_tool_health, 0.0) <= 0.0 THEN 1.0
                           ELSE observed_tool_health
                       END + ? * ?,
                   observed_tool_health_at = ?
                   WHERE value = ?""",
                (_TPS_ALPHA, _TPS_ALPHA, health, _utcnow_iso(), usage.routed_model),
            )
            self._conn.commit()

    def recent_usage(self, user: str, since_ts: str) -> list[UsageRecord]:
        """A user's recent *requests* — the rate limiter's counter.

        Overhead rows are excluded on purpose. A key that sent one prompt made one
        request, even though the router also classified it and maybe re-profiled
        it; counting those against the key's own quota would spend its allowance on
        work it never asked for, and would shrink the allowance whenever an
        operator changed the classifier configuration.
        """
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM usage_log WHERE user=? AND ts>=? AND {_IS_PROXY} "
                "ORDER BY ts",
                (user, since_ts),
            ).fetchall()
        return [self._row_to_usage(r) for r in rows]

    def spend_since(self, *, user_prefix: str, since_ts: str) -> float:
        """Sum cost_usd for a family of users, counting overhead rows.

        See MatrixStore.spend_since for why overhead is included. `user_prefix`
        is matched with LIKE, so it is escaped: an unescaped '_' is a single-char
        wildcard in SQL and 'anon:' contains none today, but a caller passing a
        prefix with '_' would silently widen the budget to other users.
        """
        if not user_prefix:
            return 0.0
        escaped = (
            user_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) AS spend FROM usage_log "
                "WHERE user LIKE ? ESCAPE '\\' AND ts>=?",
                (f"{escaped}%", since_ts),
            ).fetchone()
        return float(row["spend"] or 0.0)

    def spend_for_user(self, *, user: str, since_ts: str) -> float:
        """Sum cost_usd for one exact user, counting overhead rows.

        Equality rather than LIKE: see MatrixStore.spend_for_user for why a
        per-account cap can't be a prefix match.
        """
        if not user:
            return 0.0
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) AS spend FROM usage_log "
                "WHERE user=? AND ts>=?",
                (user, since_ts),
            ).fetchone()
        return float(row["spend"] or 0.0)

    def profile_coverage(self) -> dict:
        """Gauge of profile *shape* coverage across the catalog.

        Returns a richer structure than the original 2026-09 release:

        {
            "models": <int>,
            "rated": <int>,
            "rules_only": <int>,
            "flat": <int>,
            "missing_desc": <int>,
            "fractions": {
                "rated": <float>,
                "rules_only": <float>,
                "flat": <float>,
                "missing_desc": <float>,
            },
        }

        Definitions of the buckets (identical to the original logic with two
        additions):

        - `rated`         — profile_ratings_json present → an LLM judged the shape.
        - `flat`          — no ratings *and* the deterministic baseline profile is
                             (near-)identical across every field (≤0.02 spread).
        - `rules_only`    — shaped by the cue table, never judged (`models ‑ rated ‑ flat`).
        - `missing_desc`  — provider blurb (`description`) is empty *or* only
                             whitespace. A stale or missing description deprives
                             the cue table and rater of signal, so we surface it
                             next to the shape buckets.

        The comparison for `flat` still uses the *baseline* profile
        (profile_json) so an LLM-rated model's composed spread can neither mask
        nor invent flatness. Fractions are simple ratios over `models`, rounded
        to two decimal places so the API stays compact and stable for tests.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT profile_json, profile_ratings_json, description FROM models"
            ).fetchall()

        total = rated = flat = missing_desc = 0
        for row in rows:
            total += 1
            desc = (row["description"] or "").strip()
            if not desc:
                missing_desc += 1

            if (row["profile_ratings_json"] or "").strip():
                rated += 1
                continue
            raw = (row["profile_json"] or "").strip()
            if not raw:
                continue  # pre-profiling row: neither flat nor shaped yet
            try:
                profile = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if not isinstance(profile, dict) or not profile:
                continue
            values = [v for v in profile.values() if isinstance(v, (int, float))]
            if len(values) >= 2 and (max(values) - min(values)) < 0.02:
                flat += 1

        def _frac(n: int) -> float:
            return round(n / total, 4) if total else 0.0

        report = {
            "models": total,
            "rated": rated,
            "rules_only": total - rated - flat,
            "flat": flat,
            "missing_desc": missing_desc,
            "fractions": {
                "rated": _frac(rated),
                "rules_only": _frac(total - rated - flat),
                "flat": _frac(flat),
                "missing_desc": _frac(missing_desc),
            },
        }
        return report

    def usage_profiles(self, *, since_ts: str = "", limit: int = 200) -> list[dict]:
        """Distinct prompt profiles this deployment has actually routed.

        Grouped by (profile, chosen model) with a count, so the profile audit
        replays *real* traffic rather than prompts someone invented to make a
        change look good — and weights each distinct profile by how often it
        shows up. Rows predating the profile column, and legacy
        (domain, complexity) routes, have no profile and are skipped.

        Ordered by count so a `limit` keeps the profiles that matter most.
        """
        with self._lock:
            rows = self._conn.execute(
                """SELECT profile_json, routed_model, COUNT(*) AS requests
                   FROM usage_log
                   WHERE ts >= ? AND profile_json != ''
                   GROUP BY profile_json, routed_model
                   ORDER BY requests DESC, profile_json
                   LIMIT ?""",
                (since_ts or "", max(1, limit)),
            ).fetchall()

        out: list[dict] = []
        for row in rows:
            try:
                decoded = json.loads(row["profile_json"])
            except (ValueError, TypeError):
                continue
            if not isinstance(decoded, dict):
                continue
            out.append(
                {
                    "profile": decoded,
                    "routed_model": row["routed_model"] or "",
                    "requests": row["requests"] or 0,
                }
            )
        return out

    def usage_summary(self, *, user: str | None = None, since_ts: str = "") -> dict:
        """Aggregate usage_log for the dashboard, computed in SQL (GROUP BY).

        user=None → all users (admin view, includes a by_user breakdown);
        a value → only that user's rows, and by_user is omitted. since_ts
        (ISO-8601) bounds the window; "" means no lower bound. Cost/token sums
        coalesce NULLs to 0 so an empty window returns zeroed totals, not None.

        Every aggregate here covers **user traffic only** (kind='proxy'), so the
        headline numbers keep meaning "what our users did" as they always have.
        The router's own calls — prompt classification, the refine pass, model
        profiling — are real money and are summarized separately under
        "overhead", broken out by kind and by model.
        """
        # WHERE clause shared by every aggregate query below.
        where = "WHERE ts >= ?"
        params: list = [since_ts or ""]
        if user is not None:
            where += " AND user = ?"
            params.append(user)

        def _agg(
            select: str, group_by: str = "", *, overhead: bool = False
        ) -> list[sqlite3.Row]:
            kind = _IS_OVERHEAD if overhead else _IS_PROXY
            sql = f"SELECT {select} FROM usage_log {where} AND {kind}"
            if group_by:
                sql += f" {group_by}"
            return self._conn.execute(sql, params).fetchall()

        _sums = (
            "COUNT(*) AS requests, "
            "COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
            "COALESCE(SUM(completion_tokens), 0) AS completion_tokens, "
            "COALESCE(SUM(cost_usd), 0.0) AS cost_usd, "
            "COALESCE(SUM(tokens_estimated), 0) AS estimated_rows"
        )

        with self._lock:
            total = _agg(_sums)[0]
            by_model = _agg(
                f"routed_model AS key, {_sums}",
                "GROUP BY routed_model ORDER BY cost_usd DESC, requests DESC",
            )
            by_day = _agg(
                f"substr(ts, 1, 10) AS key, {_sums}",
                "GROUP BY substr(ts, 1, 10) ORDER BY key",
            )
            by_modality = _agg(
                f"CASE WHEN modality IN ('text', 'sound', 'image') THEN modality "
                f"WHEN domain = 'voice' THEN 'sound' ELSE 'unclassified' END AS key, {_sums}",
                "GROUP BY key ORDER BY key",
            )
            by_domain = _agg(
                f"(domain || '/' || complexity) AS key, {_sums}",
                "GROUP BY key ORDER BY requests DESC",
            )
            # Which classifier decided each request. Ordered by request count
            # rather than cost because these rows all cost the same to route and
            # what matters is the *mix*: a deployment expecting `llm` and seeing
            # mostly `keyword` is silently routing on the fallback profiler.
            by_classifier = _agg(
                f"classifier AS key, {_sums}",
                "GROUP BY classifier ORDER BY requests DESC",
            )
            by_user = (
                _agg(
                    f"user AS key, {_sums}",
                    "GROUP BY user ORDER BY cost_usd DESC, requests DESC",
                )
                if user is None
                else None
            )
            # Per-API-key breakdown (distinct from by_user): a single user
            # identity can hold several keys (e.g. one per device/integration),
            # and key_prefix is what's actually authenticated on each request.
            # Grouped by (user, key_prefix) so the same prefix under different
            # users -- vanishingly unlikely given prefixes are random, but not
            # impossible -- doesn't get silently merged.
            by_key = _agg(
                f"(user || ' · ' || key_prefix) AS key, {_sums}",
                "GROUP BY user, key_prefix ORDER BY cost_usd DESC, requests DESC",
            )
            # `where` is fixed SQL ("WHERE ts >= ?" [+ " AND user = ?"]); values bind.
            by_reject_rows = self._conn.execute(
                "SELECT model, bucket, COUNT(*) AS n, "  # nosec B608
                "SUM(outcome='reject') AS rejects, "
                "SUM(explored) AS explored_n, "
                "SUM(explored AND outcome='reject') AS explored_rejects "
                "FROM turn_outcome "
                f"{where} GROUP BY model, bucket ORDER BY n DESC, model, bucket",
                params,
            ).fetchall()
            oh_total = _agg(_sums, overhead=True)[0]
            oh_by_kind = _agg(
                f"kind AS key, {_sums}",
                "GROUP BY kind ORDER BY cost_usd DESC, requests DESC",
                overhead=True,
            )
            oh_by_model = _agg(
                f"routed_model AS key, {_sums}",
                "GROUP BY routed_model ORDER BY cost_usd DESC, requests DESC",
                overhead=True,
            )

        def _row(r: sqlite3.Row) -> dict:
            return {
                "requests": r["requests"] or 0,
                "prompt_tokens": r["prompt_tokens"] or 0,
                "completion_tokens": r["completion_tokens"] or 0,
                "cost_usd": r["cost_usd"] or 0.0,
                "estimated_rows": r["estimated_rows"] or 0,
            }

        def _keyed(rows: list[sqlite3.Row]) -> list[dict]:
            return [{"key": r["key"] or "", **_row(r)} for r in rows]

        result = {
            "totals": _row(total),
            "by_model": _keyed(by_model),
            "by_day": _keyed(by_day),
            "by_domain": _keyed(by_domain),
            "by_modality": _keyed(by_modality),
            "by_classifier": _keyed(by_classifier),
            # Unlike by_user, by_key is safe to always include: the WHERE
            # clause above already scopes every aggregate to `user` when one
            # is given, so a per-user key only ever sees its own key(s) here.
            "by_key": _keyed(by_key),
            "by_reject": [
                {
                    "model": r["model"],
                    "bucket": r["bucket"],
                    "n": r["n"],
                    "rejects": r["rejects"] or 0,
                    "moved_on": r["n"] - (r["rejects"] or 0),
                    "reject_rate": (r["rejects"] or 0) / r["n"],
                    # Same prior as the router's tiebreak: (rejects+1)/(n+10).
                    "smoothed_rate": ((r["rejects"] or 0) + 1) / (r["n"] + 10),
                    # Turns answered by an explored pick, so exploration's own
                    # reject rate can be read apart from the normal picks'.
                    "explored_n": r["explored_n"] or 0,
                    "explored_rejects": r["explored_rejects"] or 0,
                }
                for r in by_reject_rows
            ],
            "overhead": {
                "totals": _row(oh_total),
                "by_kind": _keyed(oh_by_kind),
                "by_model": _keyed(oh_by_model),
            },
        }
        if by_user is not None:
            result["by_user"] = _keyed(by_user)
        return result

    def overview_flows(self, *, since_ts: str) -> dict:
        """Per-user aggregates for the dashboard overview, in one pass.

        Distinct from `usage_summary` in three ways, all of them because the
        overview needs answers a windowed all-users rollup cannot give:

        * it is **not** windowed on the reading side -- one row per user since
          `since_ts`, and the caller does the window math. The dashboard shows
          the *whole* standing of each user ("days since your first request",
          "you rank 3rd") alongside one window's traffic, and a summary that had
          already discarded older rows could not answer either.
        * it returns `errors`, which `usage_summary` has no column for. A 4xx/5xx
          is the one number that changes what an operator does next, and it can
          only be counted here.
        * it returns first-request and last-active timestamps per user, for the
          same "standing" questions.

        Every row is still `kind='proxy'` only: these are user traffic, not the
        router's own overhead, which `usage_summary` reports separately.
        """
        with self._lock:
            rows = self._conn.execute(
                f"""SELECT user AS key,
                           COUNT(*) AS requests,
                           COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                           COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                           COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                           COALESCE(SUM(tokens_estimated), 0) AS estimated_rows,
                           COALESCE(SUM(CASE WHEN status >= 400 THEN 1 ELSE 0 END), 0)
                               AS errors,
                           MIN(NULLIF(ts, '')) AS first_ts,
                           MAX(NULLIF(ts, '')) AS last_ts,
                           COUNT(DISTINCT substr(ts, 1, 10)) AS active_days
                    FROM usage_log
                    WHERE ts >= ? AND {_IS_PROXY}
                    GROUP BY user""",
                (since_ts,),
            ).fetchall()

        return {
            "by_user": [
                {
                    "key": r["key"] or "",
                    "requests": r["requests"] or 0,
                    "prompt_tokens": r["prompt_tokens"] or 0,
                    "completion_tokens": r["completion_tokens"] or 0,
                    "cost_usd": r["cost_usd"] or 0.0,
                    "estimated_rows": r["estimated_rows"] or 0,
                    "errors": r["errors"] or 0,
                    "first_ts": r["first_ts"] or "",
                    "last_ts": r["last_ts"] or "",
                    "active_days": r["active_days"] or 0,
                }
                for r in rows
            ]
        }

    def cheap_model_requests(self, *, since_ts: str, user: str | None) -> int:
        """Count user requests served at cost tier <= 2 (free, local, or cheap paid).

        "Cheap" is the router's own tier vocabulary (`ModelSpec.cost`: 0=local,
        1=free tier, 2+=paid), read from the live `models` table rather than
        re-decided here, so this stays correct after a sync reprices a model --
        a copy frozen into usage_log at request time would not.

        The LEFT JOIN is deliberate: a row whose model has since been deleted
        from the catalog gets `cost` NULL and is therefore counted as *neither*
        cheap nor escalated. Guessing it into the cheap bucket would flatter the
        headline, and into the escalated bucket would invent an escalation that
        never happened.
        """
        where = "u.ts >= ? AND " + _IS_PROXY_U
        params: list = [since_ts]
        if user is not None:
            where += " AND u.user = ?"
            params.append(user)
        with self._lock:
            row = self._conn.execute(
                f"""SELECT COUNT(*) AS n
                    FROM usage_log u
                    LEFT JOIN models m ON m.value = u.routed_model
                    WHERE {where} AND m.cost IS NOT NULL AND m.cost <= 2""",
                params,
            ).fetchone()
        return row["n"] or 0

    def priced_model_requests(self, *, since_ts: str, user: str | None) -> int:
        """Count user requests that can be priced against the premium baseline.

        The denominator for the savings figure: a request only participates if
        the comparison would be meaningful. That means its model is still in the
        catalog, and either it has a real rate **or it is a local model** — an
        Ollama request costs exactly $0 (`pricing.cost_for` returns 0.0 for the
        provider outright), so it is known-not-free against a metered baseline
        and counts. A hosted model with both rates 0 is *unknown*, and a local
        model is *known zero*; collapsing the two would drop every local route
        out of the saving, which is the case where the saving is largest.

        When this is 0 the caller reports the saving as unavailable rather
        than as 0, so "nothing to compare" never reads as "saved nothing".
        """
        where = "u.ts >= ? AND " + _IS_PROXY_U
        params: list = [since_ts]
        if user is not None:
            where += " AND u.user = ?"
            params.append(user)
        with self._lock:
            row = self._conn.execute(
                f"""SELECT COUNT(*) AS n
                    FROM usage_log u
                    JOIN models m ON m.value = u.routed_model
                    WHERE {where} AND {_IS_PRICED_U}""",
                params,
            ).fetchone()
        return row["n"] or 0

    def premium_equivalent_cost(
        self, *, since_ts: str, user: str | None
    ) -> tuple[float, float] | None:
        """(premium cost, actual cost) for this traffic's *priced* subset.

        Computed in SQL from the live catalog: every priced user request
        re-costed at the rates of the catalog's most expensive model. Returns
        `(premium, actual)`, or None when no request has a known price so a
        caller can distinguish "no saving to report" from "nothing to compare".

        Both halves come back because they have to describe the *same* rows. A
        caller that re-costed the whole window and compared against the total
        spend would mix a subset's baseline with a superset's actual, and the
        difference could come out negative — which reads as "you saved nothing"
        rather than "there isn't enough priced traffic to tell".

        This is the ceiling of the claim, not a typical case: it answers "if all
        of this had gone to the most expensive model available", which is the
        strongest honest comparison and the one that cannot be accused of picking
        a flattering baseline.

        The baseline is the single highest-*blended* model, not the max of each
        column taken independently -- MAX(input) and MAX(output) usually come from
        different models, and pairing them would invent a rate no model charges.
        Blending matters for the same reason `pricing.blended_rate` exists: output
        dominates real cost, so ranking on input alone would pick a model that is
        merely the worst on one axis.
        """
        where = "u.ts >= ? AND " + _IS_PROXY_U
        params: list = [since_ts]
        if user is not None:
            where += " AND u.user = ?"
            params.append(user)
        with self._lock:
            baseline = self._conn.execute(
                # Same 0.25/0.75 weights as pricing.blended_rate().
                """SELECT cost_input AS ci, cost_output AS co FROM models
                   WHERE cost_input > 0 OR cost_output > 0
                   ORDER BY (cost_input * 0.25 + cost_output * 0.75) DESC
                   LIMIT 1"""
            ).fetchone()
            if baseline is None:
                return None
            row = self._conn.execute(
                f"""SELECT COALESCE(SUM(
                        ? * u.prompt_tokens     / 1000000.0
                      + ? * u.completion_tokens / 1000000.0
                    ), 0.0) AS premium,
                    COALESCE(SUM(u.cost_usd), 0.0) AS actual
                    FROM usage_log u
                    JOIN models m ON m.value = u.routed_model
                    WHERE {where} AND {_IS_PRICED_U}""",
                [baseline["ci"], baseline["co"], *params],
            ).fetchone()
        # Re-cost at the baseline's own rates rather than the actual model's: the
        # token counts come from the request, the prices are the comparison's.
        # `m` is still needed for the JOIN, because a model that has left the
        # catalog no longer has a price to compare against at all.
        #
        # `actual` is the spend for *the same subset*, not the window total. The
        # two would otherwise disagree whenever some requests have no known price
        # (see `_IS_PRICED_U`), and subtracting a subset's baseline from a
        # superset's spend can go negative — which reads as "you saved nothing"
        # when the truth is "there isn't enough priced traffic to tell".
        return row["premium"] or 0.0, row["actual"] or 0.0

    # ── Files ──────────────────────────────────────────────────────────────────

    def create_file(self, rec: FileRecord) -> FileRecord:
        if not rec.created_at:
            rec.created_at = _utcnow_iso()
        with self._lock:
            self._conn.execute(
                """INSERT INTO files
                   (id, user, filename, purpose, mime, bytes, path, extracted_text, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    rec.id,
                    rec.user,
                    rec.filename,
                    rec.purpose,
                    rec.mime,
                    rec.bytes,
                    rec.path,
                    rec.extracted_text,
                    rec.created_at,
                ),
            )
            self._conn.commit()
        return rec

    def get_file(self, file_id: str) -> FileRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM files WHERE id=?", (file_id,)
            ).fetchone()
        return self._row_to_file(row) if row else None

    def list_files(self, user: str | None = None) -> list[FileRecord]:
        with self._lock:
            if user is None:
                rows = self._conn.execute(
                    "SELECT * FROM files ORDER BY created_at"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM files WHERE user=? ORDER BY created_at", (user,)
                ).fetchall()
        return [self._row_to_file(r) for r in rows]

    def delete_file(self, file_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM files WHERE id=?", (file_id,))
            self._conn.commit()
        return cur.rowcount > 0

    # ── Chat history ─────────────────────────────────────────────────────────────

    def create_conversation(self, conv: Conversation) -> Conversation:
        now = _utcnow_iso()
        if not conv.created_at:
            conv.created_at = now
        if not conv.updated_at:
            conv.updated_at = conv.created_at
        with self._lock:
            self._conn.execute(
                """INSERT INTO conversations
                       (id, user, title, created_at, updated_at, shared)
                   VALUES (?,?,?,?,?,?)""",
                (
                    conv.id,
                    conv.user,
                    conv.title,
                    conv.created_at,
                    conv.updated_at,
                    int(conv.shared),
                ),
            )
            if conv.tags:
                self._write_tags_locked(conv.id, conv.tags)
            self._conn.commit()
        return conv

    def get_conversation(self, conversation_id: str) -> Conversation | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM conversations WHERE id=?", (conversation_id,)
            ).fetchone()
            if row is None:
                return None
            conv = self._row_to_conversation(row)
            conv.tags = self._tags_locked([conv.id]).get(conv.id, [])
        return conv

    def list_conversations(
        self,
        user: str | None = None,
        *,
        tag: str | None = None,
        caller: str | None = None,
    ) -> list[Conversation]:
        """Conversations for a scope, newest first.

        `caller` is the identity doing the asking, and it governs privacy: a thread
        with shared=0 is returned only to its own owner. Passing caller=None means
        "shared threads only", which is the fail-safe direction — a caller that
        forgets to identify itself loses rows rather than leaking them.
        """
        with self._lock:
            where, params = [], []
            if user is not None:
                where.append("user=?")
                params.append(user)
            if caller is None:
                where.append("shared=1")
            else:
                where.append("(shared=1 OR user=?)")
                params.append(caller)
            if tag:
                where.append(
                    "id IN (SELECT conversation_id FROM conversation_tags WHERE tag=?)"
                )
                params.append(tag)
            sql = "SELECT * FROM conversations"
            if where:
                sql += " WHERE " + " AND ".join(where)
            rows = self._conn.execute(
                sql + " ORDER BY updated_at DESC", params
            ).fetchall()
            convs = [self._row_to_conversation(r) for r in rows]
            # One batched lookup for the whole page rather than a query per row.
            tags = self._tags_locked([c.id for c in convs])
            for c in convs:
                c.tags = tags.get(c.id, [])
        return convs

    def list_conversation_users(self, *, caller: str | None = None) -> list[str]:
        """Owners with at least one conversation the caller may see.

        Private threads don't count: an owner whose every thread is private must not
        surface here, or the picker itself would report that they exist.
        """
        with self._lock:
            sql = "SELECT DISTINCT user FROM conversations WHERE "
            if caller is None:
                rows = self._conn.execute(sql + "shared=1 ORDER BY user").fetchall()
            else:
                rows = self._conn.execute(
                    sql + "(shared=1 OR user=?) ORDER BY user", (caller,)
                ).fetchall()
        return [r["user"] or "" for r in rows]

    def update_conversation(
        self,
        conversation_id: str,
        *,
        title: str | None = None,
        tags: list[str] | None = None,
        shared: bool | None = None,
    ) -> bool:
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM conversations WHERE id=?", (conversation_id,)
            ).fetchone()
            if exists is None:
                return False
            if title is not None:
                self._conn.execute(
                    "UPDATE conversations SET title=?, updated_at=? WHERE id=?",
                    (title, _utcnow_iso(), conversation_id),
                )
            if shared is not None:
                # Like retagging, changing who can see a thread is not activity on
                # it, so `updated_at` stays put.
                self._conn.execute(
                    "UPDATE conversations SET shared=? WHERE id=?",
                    (int(shared), conversation_id),
                )
            if tags is not None:
                # Filing a thread under a label isn't activity, so `updated_at`
                # stays put — retagging must not reshuffle the sidebar's order.
                self._conn.execute(
                    "DELETE FROM conversation_tags WHERE conversation_id=?",
                    (conversation_id,),
                )
                self._write_tags_locked(conversation_id, tags)
            self._conn.commit()
        return True

    def reassign_conversations(self, *, from_user: str, to_user: str) -> int:
        """Hand one owner's threads to another. Messages and tags follow for free —
        both hang off the conversation id, which does not change."""
        if not from_user or not to_user or from_user == to_user:
            return 0
        with self._lock:
            cur = self._conn.execute(
                "UPDATE conversations SET user=? WHERE user=?", (to_user, from_user)
            )
            self._conn.commit()
        return cur.rowcount or 0

    def delete_conversation(self, conversation_id: str) -> bool:
        with self._lock:
            self._conn.execute(
                "DELETE FROM chat_messages WHERE conversation_id=?", (conversation_id,)
            )
            self._conn.execute(
                "DELETE FROM conversation_tags WHERE conversation_id=?",
                (conversation_id,),
            )
            cur = self._conn.execute(
                "DELETE FROM conversations WHERE id=?", (conversation_id,)
            )
            self._conn.commit()
        return cur.rowcount > 0

    # Both tag helpers assume self._lock is already held (it is a plain Lock, so
    # re-acquiring it from a nested call would deadlock).

    def _write_tags_locked(self, conversation_id: str, tags: list[str]) -> None:
        self._conn.executemany(
            "INSERT OR IGNORE INTO conversation_tags (conversation_id, tag) VALUES (?,?)",
            [(conversation_id, t) for t in tags],
        )

    def _tags_locked(self, ids: list[str]) -> dict[str, list[str]]:
        """Tags for many conversations at once, keyed by conversation id."""
        out: dict[str, list[str]] = {}
        # Chunked to stay well under SQLite's bound-parameter limit (999 on the
        # oldest builds we might run against).
        for start in range(0, len(ids), 500):
            batch = ids[start : start + 500]
            marks = ",".join("?" * len(batch))
            rows = self._conn.execute(
                "SELECT conversation_id, tag FROM conversation_tags "
                f"WHERE conversation_id IN ({marks}) ORDER BY tag",
                batch,
            ).fetchall()
            for r in rows:
                out.setdefault(r["conversation_id"], []).append(r["tag"])
        return out

    def add_chat_message(self, msg: ChatMessage) -> ChatMessage:
        ts = msg.ts or _utcnow_iso()
        with self._lock:
            # Next ordinal = current max + 1 (0 for the first message).
            row = self._conn.execute(
                "SELECT COALESCE(MAX(ordinal), -1) + 1 AS n FROM chat_messages "
                "WHERE conversation_id=?",
                (msg.conversation_id,),
            ).fetchone()
            ordinal = row["n"] if msg.ordinal == 0 else msg.ordinal
            cur = self._conn.execute(
                """INSERT INTO chat_messages
                   (conversation_id, ordinal, role, content, content_json, ts,
                    truncated)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    msg.conversation_id,
                    ordinal,
                    msg.role,
                    msg.content,
                    1 if msg.content_json else 0,
                    ts,
                    1 if msg.truncated else 0,
                ),
            )
            # Appending a message bumps the conversation's recency.
            self._conn.execute(
                "UPDATE conversations SET updated_at=? WHERE id=?",
                (ts, msg.conversation_id),
            )
            self._conn.commit()
            msg.id = cur.lastrowid
        msg.ordinal = ordinal
        msg.ts = ts
        return msg

    def list_chat_messages(self, conversation_id: str) -> list[ChatMessage]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM chat_messages WHERE conversation_id=? ORDER BY ordinal",
                (conversation_id,),
            ).fetchall()
        return [self._row_to_chat_message(r) for r in rows]

    # ── Bad-response reports ─────────────────────────────────────────────────────

    def create_report(self, rec: Report) -> Report:
        rec.ts = rec.ts or _utcnow_iso()
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO reports
                   (ts, user, conversation_id, description, transcript_json, meta_json)
                   VALUES (?,?,?,?,?,?)""",
                (
                    rec.ts,
                    rec.user,
                    rec.conversation_id,
                    rec.description,
                    rec.transcript_json,
                    rec.meta_json,
                ),
            )
            self._conn.commit()
            rec.id = cur.lastrowid
        return rec

    def list_reports(self, limit: int = 100) -> list[Report]:
        # ponytail: returns whole transcripts, so the operator's list view needs no
        # second fetch. Split into a summary list + get_report(id) if the table ever
        # grows past a page or two of reports.
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM reports ORDER BY id DESC LIMIT ?", (max(1, limit),)
            ).fetchall()
        return [self._row_to_report(r) for r in rows]

    def set_report_issue(self, report_id: int, issue_url: str, error: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE reports SET issue_url=?, github_error=? WHERE id=?",
                (issue_url, error, report_id),
            )
            self._conn.commit()

    def delete_report(self, report_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM reports WHERE id=?", (report_id,))
            self._conn.commit()
        return cur.rowcount > 0

    @staticmethod
    def _row_to_report(row: sqlite3.Row) -> Report:
        return Report(
            id=row["id"],
            ts=row["ts"] or "",
            user=row["user"] or "",
            conversation_id=row["conversation_id"] or "",
            description=row["description"] or "",
            transcript_json=row["transcript_json"] or "[]",
            meta_json=row["meta_json"] or "{}",
            issue_url=row["issue_url"] or "",
            github_error=row["github_error"] or "",
        )

    @staticmethod
    def _row_to_conversation(row: sqlite3.Row) -> Conversation:
        return Conversation(
            id=row["id"],
            user=row["user"] or "",
            title=row["title"] or "New chat",
            created_at=row["created_at"] or "",
            updated_at=row["updated_at"] or "",
            shared=bool(row["shared"]),
        )

    @staticmethod
    def _row_to_chat_message(row: sqlite3.Row) -> ChatMessage:
        return ChatMessage(
            id=row["id"],
            conversation_id=row["conversation_id"],
            ordinal=row["ordinal"] or 0,
            role=row["role"] or "user",
            content=row["content"] or "",
            content_json=bool(row["content_json"]),
            ts=row["ts"] or "",
            truncated=bool(row["truncated"]),
        )

    @staticmethod
    def _row_to_file(row: sqlite3.Row) -> FileRecord:
        return FileRecord(
            id=row["id"],
            user=row["user"] or "",
            filename=row["filename"] or "",
            purpose=row["purpose"] or "assistants",
            mime=row["mime"] or "application/octet-stream",
            bytes=row["bytes"] or 0,
            path=row["path"] or "",
            extracted_text=row["extracted_text"] or "",
            created_at=row["created_at"] or "",
        )

    @staticmethod
    def _row_to_api_key(row: sqlite3.Row) -> ApiKey:
        return ApiKey(
            id=row["id"],
            key_hash=row["key_hash"],
            user=row["user"],
            key_prefix=row["key_prefix"] or "",
            enabled=bool(row["enabled"]),
            scope_models=row["scope_models"] or "",
            max_tier=row["max_tier"] or 0,
            rl_window_s=row["rl_window_s"] or 0,
            rl_max_req=row["rl_max_req"] or 0,
            rl_max_tokens=row["rl_max_tokens"] or 0,
            is_admin=bool(row["is_admin"]) if "is_admin" in row.keys() else False,
            max_output_tokens=(
                row["max_output_tokens"] or 0
                if "max_output_tokens" in row.keys()
                else 0
            ),
            default_max_tokens=(
                row["default_max_tokens"] or 0
                if "default_max_tokens" in row.keys()
                else 0
            ),
            failover_attempts=(
                int(row["failover_attempts"])
                if "failover_attempts" in row.keys()
                and row["failover_attempts"] is not None
                else -1
            ),
            created_at=row["created_at"] or "",
            last_used_at=row["last_used_at"] or "",
        )

    @classmethod
    def _row_to_usage(cls, row: sqlite3.Row) -> UsageRecord:
        return UsageRecord(
            id=row["id"],
            ts=row["ts"] or "",
            modality=row["modality"] or "" if "modality" in row.keys() else "",
            requested_model=row["requested_model"] or "",
            escalated=bool(row["escalated"]),
            kind=(row["kind"] or _PROXY_KIND) if "kind" in row.keys() else _PROXY_KIND,
            user=row["user"] or "",
            key_prefix=row["key_prefix"] or "",
            routed_model=row["routed_model"] or "",
            domain=row["domain"] or "",
            complexity=row["complexity"] or "",
            prompt_tokens=row["prompt_tokens"] or 0,
            completion_tokens=row["completion_tokens"] or 0,
            cost_usd=row["cost_usd"] or 0.0,
            status=row["status"] or 200,
            tokens_estimated=bool(
                row["tokens_estimated"] if "tokens_estimated" in row.keys() else 0
            ),
            profile=cls._json_column(row, "profile_json"),
            classifier=(row["classifier"] or "") if "classifier" in row.keys() else "",
            latency_ms=int(cls._num_column(row, "latency_ms")),
            provider_attempt_ms=int(cls._num_column(row, "provider_attempt_ms")),
            tools_offered=cls._bool_column(row, "tools_offered"),
            tool_stalled=cls._bool_column(row, "tool_stalled"),
            explored=cls._bool_column(row, "explored"),
            cached_tokens=int(cls._num_column(row, "cached_tokens")),
            finish_reason=(
                row["finish_reason"] or "" if "finish_reason" in row.keys() else ""
            ),
            requested_max_tokens=int(cls._num_column(row, "requested_max_tokens")),
            sent_max_tokens=int(cls._num_column(row, "sent_max_tokens")),
            clamp_reason=(
                row["clamp_reason"] or "" if "clamp_reason" in row.keys() else ""
            ),
        )

    @staticmethod
    def _row_to_provider(row: sqlite3.Row) -> ProviderConfig:
        return ProviderConfig(
            name=row["name"],
            kind=row["kind"],
            enabled=bool(row["enabled"]),
            api_key=row["api_key"] or "",
            base_url=row["base_url"] or "",
            timeout=row["timeout"] or 15,
        )

    @staticmethod
    def _profile_from_row(row: sqlite3.Row) -> dict[str, float]:
        """Decode profile_json, tolerating rows written before it existed and
        any hand-edited value. A bad blob degrades to "not profiled" (so the
        router uses the legacy competence columns) rather than failing every
        read of the model matrix."""
        try:
            raw = row["profile_json"]
        except (IndexError, KeyError):
            return {}
        if not raw:
            return {}
        try:
            decoded = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        if not isinstance(decoded, dict):
            return {}
        out: dict[str, float] = {}
        for key, val in decoded.items():
            try:
                out[str(key)] = float(val)
            except (TypeError, ValueError):
                continue
        return out

    @staticmethod
    def _ratings_from_row(row: sqlite3.Row) -> dict[str, str]:
        """Decode profile_ratings_json. Same tolerance as _profile_from_row: a
        bad blob means "not rated", which routes on the deterministic profile
        rather than breaking every read."""
        try:
            raw = row["profile_ratings_json"]
        except (IndexError, KeyError):
            return {}
        if not raw:
            return {}
        try:
            decoded = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        if not isinstance(decoded, dict):
            return {}
        return {str(k): str(v) for k, v in decoded.items()}

    @staticmethod
    def _json_column(row: sqlite3.Row, name: str) -> dict | None:
        """Decode an optional JSON-object column, or None if absent/unusable."""
        try:
            raw = row[name]
        except (IndexError, KeyError):
            return None
        if not raw:
            return None
        try:
            decoded = json.loads(raw)
        except (ValueError, TypeError):
            return None
        return decoded if isinstance(decoded, dict) else None

    @staticmethod
    def _column(row: sqlite3.Row, name: str, default: str = "") -> str:
        """Read a column that may predate its migration."""
        try:
            return row[name] or default
        except (IndexError, KeyError):
            return default

    @staticmethod
    def _num_column(row: sqlite3.Row, name: str, default: float = 0.0) -> float:
        """_column for a numeric column: NULL and absent both mean the default."""
        try:
            val = row[name]
        except (IndexError, KeyError):
            return default
        return default if val is None else float(val)

    @staticmethod
    def _bool_column(row: sqlite3.Row, name: str, default: bool = False) -> bool:
        """_column for a flag column: NULL and absent both mean the default."""
        try:
            val = row[name]
        except (IndexError, KeyError):
            return default
        return default if val is None else bool(val)

    @classmethod
    def _row_to_spec(cls, row: sqlite3.Row) -> ModelSpec:
        # Compose the LLM shape onto the stored baseline here, once per read,
        # so `spec.profile` is always the profile the router should match on and
        # neither router.py nor any of its callers has to know enrichment is a
        # feature. `profile_rules` is set only when the overlay changed something,
        # which is the invariant profiler.baseline_profile() relies on.
        rules = cls._profile_from_row(row)
        ratings = cls._ratings_from_row(row)
        effective = apply_ratings(rules, ratings)
        return ModelSpec(
            value=row["value"],
            provider=row["provider"] or "",
            cost=row["cost"] or 0,
            ctx_k=row["ctx_k"] or 0,
            max_output=int(cls._num_column(row, "max_output")),
            tools=bool(row["tools"]),
            vision=bool(row["vision"]) if row["vision"] is not None else False,
            reliability=row["reliability"] if row["reliability"] is not None else 1.0,
            cost_input=row["cost_input"] or 0.0,
            cost_output=row["cost_output"] or 0.0,
            agentic=cls._num_column(row, "agentic"),
            observed_tps=cls._num_column(row, "observed_tps"),
            observed_tps_at=cls._column(row, "observed_tps_at"),
            observed_tool_health=cls._num_column(row, "observed_tool_health"),
            observed_tool_health_at=cls._column(row, "observed_tool_health_at"),
            tool_probe=cls._column(row, "tool_probe"),
            tool_probe_note=cls._column(row, "tool_probe_note"),
            tool_probe_at=cls._column(row, "tool_probe_at"),
            structured_outputs=cls._bool_column(row, "structured_outputs"),
            reasoning=cls._bool_column(row, "reasoning"),
            competence={
                "coding": row["competence_coding"] or 0.0,
                "docs": row["competence_docs"] or 0.0,
                "reasoning": row["competence_reasoning"] or 0.0,
                "general": row["competence_general"] or 0.0,
            },
            profile=effective,
            description=cls._column(row, "description"),
            profile_rules=rules if effective != rules else {},
            profile_ratings=ratings,
            profile_note=cls._column(row, "profile_note"),
        )
