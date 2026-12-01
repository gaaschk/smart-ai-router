# GBrain deployment (Mac Mini)

GBrain runs alongside smart-ai-router on `kevins-mac-mini.local`, giving the
router a persistent knowledge store for retrieval-augmented chat. This is the
current, as-deployed state — see [Configuration](configuration.md) and
[Service management](operations.md) for the router side.

## What GBrain is

GBrain is a personal knowledge-management CLI (`gbrain`, installed via Bun
from `github:garrytan/gbrain`) with no HTTP server of its own. It ships:

- `gbrain call <tool> '<json-args>'` — one-shot CLI invocations (~40 tools,
  see `gbrain --tools-json`).
- `gbrain serve` — a stdio-only MCP server for editor/agent integrations.

Neither listens on a port. `smart_ai_router/gbrain_client.py` talks to GBrain
by shelling out to the CLI per request — there's nothing to "start" beyond
having `gbrain` on `PATH`.

## Current configuration

- **Engine:** PostgreSQL 16 (Homebrew), database `gbrain`, with `pgvector`
  built from source against `postgresql@16` — Homebrew's `pgvector` bottle
  only ships for pg17/pg18:
  ```bash
  cd /tmp && git clone --branch v0.8.0 https://github.com/pgvector/pgvector.git pgvector-build
  cd pgvector-build
  make PG_CONFIG=/opt/homebrew/opt/postgresql@16/bin/pg_config
  make install PG_CONFIG=/opt/homebrew/opt/postgresql@16/bin/pg_config
  psql -d gbrain -c "CREATE EXTENSION vector;"
  ```
  Postgres was chosen over GBrain's default embedded PGLite because PGLite
  takes an exclusive file lock per CLI invocation (single-writer/
  single-reader) — a second concurrent `gbrain` call blocks until the first
  finishes and eventually times out. Postgres removes that limitation.
- **Embeddings:** OpenRouter (`openrouter:openai/text-embedding-3-small`,
  1536 dims), reusing the same `OPENROUTER_API_KEY` the router already uses
  for chat — no separate OpenAI/Voyage key needed. Persisted in
  `~/.gbrain/config.json` (`openrouter_api_key`), not an env var.
- **Gateway:** GBrain's own LLM calls (synthesis, enrichment) are routed
  through smart-ai-router rather than a direct provider, via
  `~/.gbrain/config.json`:
  ```json
  {
    "models": {
      "gateway": {
        "baseUrl": "http://localhost:8001/v1",
        "provider": "openai-compatible",
        "apiKey": ""
      },
      "chat": "auto-route",
      "rerank": "auto-route"
    }
  }
  ```
- **PATH:** `~/.bun/bin` (where `bun install -g` puts the `gbrain` binary)
  is exported in both `~/.zshenv` (all shells, including non-interactive
  SSH/launchd) and `~/.zshrc`. The system LaunchDaemon that runs the router
  (`/Library/LaunchDaemons/com.kevingaasch.smart-ai-router.plist`) needed its
  own `PATH` entry added separately, since daemons don't inherit shell
  profiles. `gbrain_client.py` also has a fallback: if `gbrain` isn't on
  `PATH`, it looks in `~/.bun/bin` directly, and if `bun` itself isn't on
  `PATH` either, it invokes `bun ~/.bun/bin/gbrain ...` explicitly so a
  stale daemon environment can't break it.

## Pages vs. facts — which one RAG actually reads

`gbrain import <dir>` writes to the `pages`/`content_chunks` tables. This is
what `gbrain query`/`search` — and therefore the router's RAG path — reads.

`gbrain remember "..."` writes to a **separate** `facts` table that `query`/
`search` do **not** read (`gbrain recall` reads facts instead). Use `import`
(or an equivalent page-authoring flow) for anything that should be
retrievable via chat RAG; `remember` is for quick, ad hoc facts surfaced
elsewhere — including the chat save-back below.

## Per-user isolation (sources)

GBrain's multi-tenancy primitive is the **source** (`gbrain sources add`):
every page and fact carries a `source_id`, a default search only sees the
`default` source, and passing `--source <id>` to `search`/`query`/`recall`/
`list_pages`/`get_page`/`put_page`/`remember` scopes that call to one
source exclusively. Sources are otherwise fully independent — nothing in a
non-federated source shows up in an unscoped or differently-scoped call, and
vice versa. Confirmed against a live instance: a page/fact written with
`--source test-user-abc` was invisible to unscoped `list_pages`/`recall` and
only appeared when the same `--source` flag was passed back. `get_stats`,
`get_health`, `list_skills`, and the integrations/jobs surface are **not**
source-scoped — there is one brain score and one job queue regardless of
caller.

`smart_ai_router/gbrain_client.source_id_for_user(user)` maps
`request.state.user` onto a source id:

- `"admin"` and the empty/open-mode identity → `""`, which resolves to the
  brain's `default` source — the one holding this deployment's imported
  project docs (see "How the router uses GBrain" below). This keeps
  pre-isolation behavior for the identity most likely to be testing the
  Memory tab; a second, empty, per-admin source would otherwise silently
  break RAG-over-project-docs for the operator's own account.
- Every other identity (a per-user API key, `anon:<session>`, a self-serve
  `u:<hex>` account) gets its own slug, deterministically derived from the
  raw identity string (lowercased, non-`[a-z0-9-]` runs collapsed to `-`,
  truncated with a hash suffix past 32 chars). Same input always produces
  the same source id — there's no separate mapping table to keep in sync.
- The source is created lazily, on first write (`ensure_source`, which calls
  `sources_add --federated false` and treats "already registered" as
  success) — nothing is provisioned just because a user exists.

This means two different API keys — or a signed-in user vs. an anonymous
visitor — never see each other's remembered chat context or Memory-tab
pages, and a per-user source's contents don't leak into the shared,
admin-visible default brain (or vice versa).

## How the router uses GBrain (RAG)

`smart_ai_router/api/proxy.py` calls into GBrain on every chat request,
scoped to the caller's own source (see above):

1. The user's latest message is queried against GBrain's hybrid search
   (`gbrain_client.hybrid_query(..., source_id=...)`).
2. Any retrieved context is injected as a system message ahead of the user's
   messages.
3. After a whole (non-partial) response finishes, the Q&A exchange is
   asynchronously saved back via `remember(..., source_id=...)` —
   fire-and-forget, so a save-back failure never affects the reply already
   sent to the client. Skipped for empty exchanges and for the shared
   default source (`source_id == ""`): auto-saving every admin/open-mode
   chat turn into the same space that holds curated project docs would
   pollute retrieval for everyone reading that source, unlike a per-user
   source where the exchange only ever surfaces back to its own owner.

This means every client of the router (built-in web UI, or any external
OpenAI-compatible client) automatically benefits from GBrain's knowledge
base — scoped to its own identity — with no client-side changes. The
built-in web UI's **Memory** and **Skills** tabs (`http://localhost:8001/`)
call `/api/gbrain/*` (`smart_ai_router/api/gbrain_routes.py`), which applies
the same per-caller source scoping to search, page browsing, and remember;
stats/health/integrations/jobs stay brain-wide (unscoped) since GBrain
itself doesn't scope those. There is no separate dashboard app.

## Troubleshooting

**`gbrain: command not found`** — add `~/.bun/bin` to `PATH` and restart the
shell (or the daemon, if it's a launchd process — see PATH note above).

**`GBRAIN_DB_ACCESS <reason>`** — GBrain can't reach the database: run
`gbrain db-repair`.

**Vector search unavailable (`missing_env`)** — no embedding provider
configured. Point it at OpenRouter (reusing the router's existing key):
```bash
gbrain config set openrouter_api_key "$OPENROUTER_API_KEY"
gbrain init --force --url "$GBRAIN_DATABASE_URL" \
  --embedding-model openrouter:openai/text-embedding-3-small \
  --embedding-dimensions 1536
gbrain embed --stale
```

**`extension "vector" is not available`** — the Homebrew `pgvector` bottle
targets pg17/pg18; build it from source against pg16 headers (see above).

**`GBrain: Timed out waiting for PGLite lock.`** — another `gbrain` process
is holding the exclusive PGLite lock. Only relevant if still on PGLite;
switching to Postgres (as this deployment does) removes the limitation.

**Query/search returns nothing despite `remember` calls succeeding** — see
"Pages vs. facts" above; `remember` doesn't populate what `query`/`search`
read. Use `gbrain import`.

**`Missing required parameter: provenance`** — `remember`'s `provenance`
field (free text describing where the fact came from) is required by the
tool, not optional with a server-side default. `gbrain_client.py`'s
`remember()` always sends one (`"smart-ai-router chat (<user>)"` for the
save-back path); pass a custom string if calling the tool directly.

**A GBrain CLI flag placed before the JSON payload is ignored or rejected**
— for `gbrain call <tool> '<json>'`, flags like `--source <id>` must come
*after* the JSON argument, not before it (unlike `gbrain sources add`, which
takes its flags in the usual position). `gbrain_client.py`'s `_call()`
always appends `--source` last for this reason.

### Skip GBrain for an individual API call

Send `X-Smart-Router-Memory: off` to skip both GBrain retrieval and GBrain
save-back for the request. If omitted, GBrain keeps its normal behavior.
Successful responses echo the effective mode in the same header. This changes
GBrain only; it does not disable routing, usage accounting, provider retention,
or Responses API storage. `agent: false` disables router-managed tools, not GBrain.
