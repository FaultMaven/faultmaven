# Environment Variables Guide

> **For deployment mode / preset philosophy**, see [Principle 1: Deployment Agnostic Architecture](../architecture/core-architecture/architectural-design-principles.md#1-deployment-agnostic-architecture) in the canonical principles doc.
> **This document** is the per-variable reference.

## Where are environment variables set?

Environment variables are defined in **`.env` file** in the project root directory.

### File Structure

```
FaultMaven/
├── .env                    # Active configuration (gitignored - never commit!)
├── .env.example            # Template with all available variables and defaults
├── .env.backup             # Backup (if exists)
└── faultmaven/
    └── config/
        └── settings.py     # Loads and validates environment variables
```

### Files Explained

1. **`.env`** - Your actual configuration
   - Contains real API keys, passwords, settings
   - **GITIGNORED** - Never committed to version control
   - Created by copying `.env.example` and filling in values

2. **`.env.example`** - Template and documentation
   - Shows all available environment variables
   - Includes comments explaining each variable
   - Safe to commit (contains no secrets)
   - Used by new developers to create their `.env`

## When are they loaded?

Environment variables are loaded **at application startup** in this sequence:

### 1. Startup Sequence

```
Application Start
    ↓
get_settings() called (first time)
    ↓
load_settings_dotenv()  ← Loads ./.env into the environment (never over a set variable, in any case)
    ↓
Preset defaults applied (CONFIG_PRESET, or the zero-config `local` preset; none under CONFIG_PRESET=none)
    ↓
FaultMavenSettings.__init__() ← Pydantic reads env vars
    ↓
Validation & Type Checking
    ↓
Settings instance created (singleton)
    ↓
Application continues with loaded settings
```

### 2. Code Location

**File**: `faultmaven/config/settings.py`

```python
def get_settings() -> FaultMavenSettings:
    """Get global settings instance (singleton pattern)"""
    global _settings_instance
    if _settings_instance is None:
        # Load ./.env BEFORE creating settings, without overriding
        load_settings_dotenv()  # ← HERE: .env loaded

        # Create settings instance (reads env vars)
        _settings_instance = FaultMavenSettings()  # ← HERE: Env vars read

    return _settings_instance
```

`.env` is read from the **working directory** only: no parent directory is
searched, so start the process in the directory that holds it, as every
launcher in this repository does. `faultmaven/main.py`, `faultmaven/jobs/run.py`
and `alembic/env.py` call the same loader. Under `FAULTMAVEN_SKIP_DOTENV` no
`.env` is read at all.

### 3. Singleton Pattern

Settings are loaded **once** when first accessed, then reused:

```python
# First call - loads .env and creates settings
settings = get_settings()  # Loads .env, reads env vars

# Subsequent calls - returns same instance
settings = get_settings()  # No reload, returns cached instance
```

**Important**: Changes to `.env` require application restart to take effect.

## How Pydantic Loads Environment Variables

### Automatic Loading

Pydantic's `BaseSettings` automatically:
1. Looks for environment variables matching field names
2. Uses `validation_alias="VARIABLE_NAME"` to map non-standard names
3. Applies type validation (int, float, bool, str)
4. Uses defaults if env var not set

### Example

```python
class ModelContextSettings(BaseSettings):
    prompt_target_tokens: int = Field(
        default=32000, ge=2000, le=1_000_000, validation_alias="PROMPT_TARGET_TOKENS"
    )
```

**Loading sequence**:
1. Check for `PROMPT_TARGET_TOKENS` env var
2. If found: validate it's an int in range, use it
3. If not found: use default value (32000)
4. If invalid: startup fails with a validation error

## Configuration Priority

Settings are loaded in this priority order (highest to lowest):

1. **System environment** (OS-level env vars set before the process starts)
2. **`.env` file** (never replaces 1, whatever the letter case of either name)
3. **Preset defaults** (`CONFIG_PRESET`, or the zero-config `local` preset; none under `CONFIG_PRESET=none`)
4. **Default values** (in `settings.py`)

### `CONFIG_PRESET`

A preset fills in variables that neither the environment nor the `.env` sets. It never overrides a value either of them sets.

| Value | Effect |
|-------|--------|
| `local` (alias `minimal`) | Development defaults: `LOG_LEVEL=DEBUG`, a local LLM, a local Chroma, `SANITIZE_PII` off |
| `standard` | Single-server production: Redis sessions, ChromaDB |
| `enterprise` | Production server settings with `WORKERS=4`, vectors in ChromaDB, OpenAI for chat, PII sanitized, and `DEPLOYMENT_MODE=cloud`: a cloud deployment, which startup refuses until the cloud settings are in place, each refusal naming what is missing (see the [deployment coherence gate](../architecture/specifications/llm-configuration-design.md#deployment-coherence-gate-fail-fast-at-boot)). For a self-hosted install, set `DEPLOYMENT_MODE=standalone`, which overrides only that value. The preset names no service: set `DATABASE_URL`, `REDIS_HOST` and `CHROMADB_URL`. It sets `ENVIRONMENT=production`, where the shipped wildcard extension origins in `CORS_ALLOW_ORIGINS` are refused, so set your extension's own origins too. With more than one worker, startup refuses the in-process Redis stand-in and a local Chroma, which each worker would hold alone, and a SQLite `DATABASE_URL` (several workers need PostgreSQL) |
| `none` (any letter case) | No preset. None is applied, and the zero-config `local` preset is not detected either. Every setting is the environment's, the `.env`'s or the default in `settings.py` |
| unset | The zero-config `local` preset is applied when nothing configures an LLM provider, a Redis server (`REDIS_URL` or `REDIS_HOST`), a ChromaDB server (`CHROMADB_URL`) or an `ENVIRONMENT` other than `development`. A blank value configures nothing. Otherwise no preset is applied |

`none` is the operator's opt-out from zero-config detection: a deployment that wants exactly what it configured, and nothing a preset would add. Test Cloud's test steps set it (#2243).

No preset chooses where cases and users are kept: under every one they are in the database `DATABASE_URL` names (the SQLite file by default). Sessions are in Redis, the server `REDIS_URL` or `REDIS_HOST` names, or the in-process stand-in on standalone when neither names one. A Redis or ChromaDB server that is named and cannot be used at startup stops the start, one the `standard` preset names included, and so does a `REDIS_URL` or `CHROMADB_URL` that cannot be read as a server's address and options, such as `chroma.internal:8001` (write `redis://host:port/db` and `http://host:port`), or, with `REDIS_URL` blank, a `REDIS_HOST` that is not a host name or an IP address alone, unless `SKIP_SERVICE_CHECKS=true`, which connects to neither. `GET /admin/config/status` reports which stores the running process built.

## Setting Up Your Environment

### For Development (First Time)

```bash
# 1. Copy example to create your .env
cp .env.example .env

# 2. Edit .env with your values
nano .env  # or vim, code, etc.

# 3. Choose your LLM provider and add its API key
CHAT_PROVIDER=openai
OPENAI_API_KEY=sk-...

# 4. Start application
./faultmaven.sh start
```

### For Production

Set the variables in the environment (Docker/K8s). They win over the `.env`:

```yaml
# docker-compose.yml or k8s deployment
environment:
  - CHAT_PROVIDER=openai
  - OPENAI_API_KEY=${OPENAI_API_KEY}  # From secrets
```

## Validation and Type Safety

### Type Validation

Pydantic validates types automatically:

```bash
# In .env
PROMPT_TARGET_TOKENS=abc  # Invalid!
```

```text
# Startup error:
1 validation error for ModelContextSettings
PROMPT_TARGET_TOKENS
  Input should be a valid integer, unable to parse string as an integer
```

### Range Validation

Some fields have bounds, as `PROMPT_TARGET_TOKENS` above does.

**If you set**: `PROMPT_TARGET_TOKENS=1500`

**Error**: `Input should be greater than or equal to 2000`

## Runtime Changes

### Can I change env vars at runtime?

**No** - Settings are loaded once at startup (singleton pattern).

**To apply changes**:
1. Edit `.env` file
2. Restart application

```bash
# Edit .env
vim .env

# Restart
./faultmaven.sh restart
```

### For development hot-reload

Set `RELOAD=true` (the `local` preset and a zero-config start already do):

```bash
RELOAD=true python -m faultmaven.server
# Changes to .env require manual restart even with reload
```

## Troubleshooting

### Problem: Changes to .env not taking effect

**Cause**: Application not restarted

**Fix**:
```bash
./faultmaven.sh restart
```

### Problem: "No usable LLM credential" error on startup

**Cause**: The chat provider's API key is missing from `.env`

**Fix**: Add the variable the error names

```bash
OPENAI_API_KEY=sk-your-key-here
```

### Problem: Using wrong defaults

**Cause**: Variable in `.env` but typo in name

**Example**:
```bash
# In .env
LOGLEVEL=DEBUG  # Typo! Should be LOG_LEVEL
```

**Result**: The name is ignored without an error, and the default (`INFO`) stays

**Fix**: Check the spelling against the setting's name on this page or in settings.py

### Problem: Boolean values not working

**Cause**: The value is not one Pydantic reads as a boolean

`true`, `yes`, `on` and `1` are true; `false`, `no`, `off` and `0` are false, in
any letter case. Any other value fails startup.

## Environment Variable Naming Convention

FaultMaven follows these conventions:

1. **ALL_CAPS** - Environment variable names
2. **SNAKE_CASE** - Multiple words separated by underscores
3. **Prefixes** - Group related variables
   - `OPENAI_*` - OpenAI settings
   - `REDIS_*` - Redis settings
   - `ENABLE_*` - Feature flags
   - `MAX_*` - Limit thresholds

## Security Best Practices

### ❌ Never commit .env

```bash
# .gitignore should have:
.env
.env.local
.env.*.local
```

### ✅ Use .env.example

```bash
# Document all variables (without secrets)
# Commit .env.example to repo
git add .env.example
git commit -m "Update env template"
```

### ✅ Rotate secrets regularly

```bash
# Change API keys periodically
# Update .env with new keys
# Restart application
```

### ✅ Use different secrets per environment

```bash
# Development
OPENAI_API_KEY=sk-dev-key-...

# Production
OPENAI_API_KEY=sk-prod-key-...  # Different key!
```

## LLM Usage Ledger Retention

How long the LLM usage ledger keeps its rows (#640). Both are
`ObservabilitySettings` fields (`settings.observability`), and both are pruned
by the `llm_usage_retention` job; see
[LLM cost observability](../operations/monitoring/llm-cost-observability.md#the-usage-ledger)
for when that job runs.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `LLM_USAGE_DAILY_RETENTION_DAYS` | int (1–36500) | 400 | Days of `llm_usage_daily` rows kept; a row goes when its UTC `usage_date` is older than today minus this |
| `LLM_USAGE_TURN_RETENTION_DAYS` | int (1–36500) | 90 | Days of `llm_turn_spend` rows kept; a row goes when its `occurred_at` is older than now minus this |

## Deletion Records

Where the record of a delete is written (ADR-022). A single-tenant deployment
keeps it in its own database and reads none of these. Under
`TENANT_PROVIDER=multi` it goes to an S3-compatible object store outside the
deployment, and the API refuses to start, naming each one, while a required
variable is unset or a value cannot work. A blank value counts as unset. Jobs and
`fm-*` commands are not refused for this, except `fm-finish-deletes`, which reads the records.
The object store must refuse a `PUT` with `If-None-Match: *` when the object
exists (HTTP 412, code `PreconditionFailed`), and must return the SHA-256 checksum
sent with a `PUT`: without it, a first write is reported as not confirmed although
the store kept it.
`GET /admin/config/status` reports the store as `deletion_records`.

| Variable | Under `multi` | Notes |
|---|---|---|
| `DELETION_RECORDS_ENDPOINT` | required | The store's `http` or `https` URL, with no query or fragment; objects are addressed path-style |
| `DELETION_RECORDS_BUCKET` | required | One bucket and one key pair for each running copy of a deployment. A copy made to rehearse a restore must not have the live bucket or its keys: a `completed` in the bucket deletes the live row it names ([after a restore](../operations/case-deletion.md#after-a-restore-3566)) |
| `DELETION_RECORDS_REGION` | default `us-east-1` | |
| `DELETION_RECORDS_ACCESS_KEY_ID`, `DELETION_RECORDS_SECRET_ACCESS_KEY` | required | The writing key; it needs only to create an object |
| `DELETION_RECORDS_LIST_ACCESS_KEY_ID`, `DELETION_RECORDS_LIST_SECRET_ACCESS_KEY` | optional | A second key; it needs to list the bucket and to read its objects. Without it the records cannot be listed. For `fm-finish-deletes` alone, not the API |
| `DELETION_REPLAY_SKIP_UNTIL`, `DELETION_REPLAY_SKIP_REASON` | optional | An operator's order to start without replaying the completed deletes: a time with its UTC offset, at most 24 hours ahead, and why. Set both or neither. Only `fm-finish-deletes --before-start` acts on it, or refuses a wrong one ([after a restore](../operations/case-deletion.md#after-a-restore-3566)) |

## Database Pool and Timeouts

`DatabaseSettings` fields (`settings.database`). The pool and the PostgreSQL
bounds apply when `DATABASE_URL` names PostgreSQL (`postgresql+asyncpg://`);
SQLite opens a connection per checkout and none of them applies there. The
revocation-read deadline applies to the database revocation store on either
backend. The bounds in force are reported under `database_timeouts` on
`GET /api/v1/admin/config/status`.

Why the bounds exist (#2280): a PostgreSQL that stops answering once a
connection is open used to hold every request that read it. Past the command
timeout the client aborts the connection instead of sending a CancelRequest,
which a silent server never answers, and the pool discards it. Design and the
private asyncpg hook it relies on: `faultmaven/infrastructure/persistence/pg_connection.py`.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `DATABASE_POOL_SIZE` | int | 5 | Connections the pool keeps open |
| `DATABASE_MAX_OVERFLOW` | int | 10 | Connections opened beyond the pool size under load, closed when returned |
| `DATABASE_POOL_TIMEOUT` | int | 30 | Seconds a caller waits for a free connection once all `POOL_SIZE + MAX_OVERFLOW` are checked out |
| `DATABASE_POOL_RECYCLE` | int | 1800 | Seconds after which a pooled connection is replaced on its next checkout |
| `DATABASE_COMMAND_TIMEOUT_SECONDS` | float (>= 0) | 30.0 | Seconds one PostgreSQL command may take before the client aborts its connection; `0` disables it, for an operator command with a legitimately long statement |
| `DATABASE_CONNECT_TIMEOUT_SECONDS` | float (>= 0) | 10.0 | Seconds a new PostgreSQL connection may take to open; `0` disables it |
| `DATABASE_STATEMENT_TIMEOUT_MARGIN_SECONDS` | float (>= 0) | 2.0 | The server's `statement_timeout` is the command timeout less this, set per transaction, so a live but slow server cancels its own statement and the connection survives. Must be less than the command timeout (startup refuses otherwise); with the command timeout at `0` no `statement_timeout` is set. It overrides a `statement_timeout` configured on the role or database for that transaction |
| `DATABASE_CLIENT_CONNECTION_CHECK_INTERVAL_SECONDS` | float (>= 0) | 0.0 | PostgreSQL 14+ `client_connection_check_interval`, set per transaction: how often the server checks, during a long query, that the client is still there. `0` sets nothing; a server older than 14 refuses any other value on every transaction |
| `REVOCATION_READ_TIMEOUT_SECONDS` | float (>= 0) | 5.0 | Deadline on the token-revocation read every authenticated request makes. Past it the request fails closed with 503 `REVOCATION_STATE_UNKNOWN` (#1478); `0` disables it |

Bounds that follow, at the defaults, measured against a paused `postgres:16`:
an authenticated request against a silent PostgreSQL answers 503 in 5.0 s. A
read with no deadline of its own fails in 30 s when it draws a stale pooled
connection (its pre-ping meets the command timeout) and in 10 s when the
connection has to be reopened (the connect timeout); allow 40 s for both. The
16th concurrent caller can wait the 30 s pool timeout first. A turn whose commit meets a database that stops
answering mid-commit is answered 500 `TURN_OUTCOME_UNKNOWN`: a retry under the
same `Idempotency-Key` is answered from the turn receipt, an unkeyed retry may
save the turn twice. Alembic is outside these bounds: it runs on the sync driver in
a subprocess bounded at 60 s.

On PostgreSQL connections over TCP the engine also sets keepalive (30 s idle,
3 probes 10 s apart) and `TCP_USER_TIMEOUT` (30 s), so a connection whose
packets are lost while it sits idle in the pool is found dead. These are fixed,
not settings. They do nothing for a frozen server or behind a pooler such as
PgBouncer; the command timeout covers those.

## KB Incomplete-Ingest Sweep

`DatabaseSettings` fields (`settings.database`), read by the KB bootstrap
(`faultmaven/bootstrap/kb_incomplete_sweep.py`, #2394). An authored runbook's
`knowledge_items` row is incomplete from its INSERT until its vectors are
written; one left incomplete by a failed ingest is never listed or re-embedded,
and the sweep removes it with its vectors once it is older than the bound. The
web-startup bootstrap always deletes; `kb_seed` applies the two gate settings,
like the authored-orphan sweep, and `--dry-run` / `--no-dry-run` override the
dry run for one run. The counts are on the `BootstrapResult(...)` line
(`incomplete_ingests_*`) and in the `kb_seed` result's `incomplete_ingests`.

The max age is also the youngest chunk any KB collector may delete, the
generation sweep's included (below).

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `KB_INCOMPLETE_INGEST_MAX_AGE_HOURS` | int (>= 1) | 24 | Hours after its `created_at` before an incomplete row is removed. A younger one may be an ingest still running; a slower ingest whose row is removed fails, and its vectors stay unadmitted. Also the age of the youngest chunk any KB collector may delete (the reconcile's no-row and unpublished built-in chunks, the generation sweep): a younger one may be a pack ingest's or an update's, written before its row |
| `KB_INCOMPLETE_INGEST_SWEEP_ENABLED` | bool | false | `kb_seed` deletes only when this is true and the run is not a dry run |
| `KB_INCOMPLETE_INGEST_SWEEP_DRY_RUN` | bool | true | `kb_seed` reports the rows an armed run would delete and deletes nothing |

## KB Generation Sweep

`DatabaseSettings` fields (`settings.database`), read by `kb_seed`
(`faultmaven/bootstrap/kb_generation_sweep.py`, #2388). Every KB chunk carries
its row's `vector_generation`, and a door serves only the row's generation. The
writer that switches a row's generation (a content update, a pack replacement)
deletes the generation it replaced once its commit has landed, best effort.
This sweep removes the rest once older than `KB_INCOMPLETE_INGEST_MAX_AGE_HOURS`:
a writer's delete that failed, a failed write's chunks, the generation a racing
update overwrote, and every chunk written before migration 022. The standalone
web startup deletes only when the store is a local `PersistentClient`, and only
reports under an external `CHROMADB_URL`; these settings do not change that.
`kb_seed` deletes only when armed here, whatever the incomplete-ingest sweep's
settings say, and `--dry-run` / `--no-dry-run` override the dry run for one run.
Arm it only with one ChromaDB per database. The counts are
`generation_sweep_*` on the `BootstrapResult(...)` line and the `kb_seed`
result's `generation_sweep`.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `KB_GENERATION_SWEEP_ENABLED` | bool | false | `kb_seed` deletes superseded chunks only when this is true and the run is not a dry run |
| `KB_GENERATION_SWEEP_DRY_RUN` | bool | true | `kb_seed` reports the superseded chunks an armed run would delete and deletes nothing |

## API Server Keep-Alive

`ServerSettings.timeout_keep_alive` (`settings.server`), passed to `uvicorn.run`
(which does not read `UVICORN_TIMEOUT_KEEP_ALIVE`).

How the server is launched, and what `run_server` fixes: [Logging policy, launching the server](../operations/monitoring/logging-policy.md#launching-the-server).

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `TIMEOUT_KEEP_ALIVE` | int (>= 1) | 75 | Seconds uvicorn holds an idle keep-alive connection. Keep it above the fronting proxy's upstream keep-alive (ingress-nginx `upstream-keepalive-timeout`, 60 s) and every client's idle expiry (slack-agent httpx `keepalive_expiry`, 5 s), so a POST is never sent on a connection the API just closed |

## Sessions

`SessionSettings` (`settings.session`). A session lives in Redis (FakeRedis on
standalone) under one clock: the session store is built with
`SESSION_TIMEOUT_MINUTES` and every session write (creation, resumption, a
heartbeat, an update) sets it as the key's TTL, so a session lapses that long
after its last write. Its `expires_at` is that instant, and
`POST /api/v1/sessions` answers it with `timeout_minutes`. There is no separate
inactivity timeout, no absolute lifetime and no server-side heartbeat interval:
clients pace their own heartbeats (the Copilot pings every 10 minutes,
`VITE_HEARTBEAT_INTERVAL_MS`), so keep the timeout at least twice their
interval. `GET /admin/config/status` reports the TTL the running store applies
as `session_ttl_seconds`.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `SESSION_TIMEOUT_MINUTES` | int (1–1440) | 30 | Minutes a session lives past its last write. A preset fills it in when it is unset: `local` sets 60, `standard` and `enterprise` set 30. A preset applies when `CONFIG_PRESET` names it, and `local` also applies by itself to a deployment that configures nothing (no LLM provider, Redis or ChromaDB server) |
| `SESSION_MAX_SESSIONS_PER_USER` | int (>= 1) | 10 | Live sessions one user may hold; a new session evicts the least recently active beyond it |

## Case Archiving

`CaseSettings.archiving_start_date` (`settings.case`). Finished cases are
archived in the hosted service only
([Case Archiving](../architecture/data-and-storage/case-archiving.md#the-mark)).
With a date set, a case shows from 14 days before when it will be archived. From
that date on, `fm-archive-cases` archives the cases that are due, and with `--trim`
removes the live data of those archived 60 days ago. With or without a date it
checks the archives there are. Nothing
schedules the command yet, and an archived case cannot be taken back yet: the
undo is not built. `GET /admin/config/status` reports the date as
`case_archiving_start_date`.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `CASE_ARCHIVING_START_DATE` | date (`YYYY-MM-DD`) | empty | The day, from 00:00 UTC, on which cases can first be archived. Empty: no case is archived and none shows a date. `fm-archive-cases` does the archiving; before this day it archives none and counts the cases that are due. Anything but a date fails startup, and so does a value without `DEPLOYMENT_MODE=cloud`, in the server, the jobs and every `fm-*` command that reads the settings |

## Knowledge Base Indexing

`KnowledgeSettings.index_request_window_seconds` (`settings.knowledge`). KB
upload, update (`PUT /knowledge/documents/{id}` with `content`) and draft
verify index the document inside the request (#2055), so behind a proxy whose
read timeout is shorter than the indexing a document needs, the client is cut
off after all the work. With a window set, such a document is refused before
anything is written: **413** `KNOWLEDGE_DOCUMENT_TOO_LARGE` when it alone
cannot fit, **503** `KNOWLEDGE_INDEXING_BUSY` + `Retry-After` when the indexing
already queued on the server leaves no room for it, and `verify-batch` returns
the drafts the rest of its window cannot fit as `deferred`. The estimate is the
document's BGE-M3 tokens at 25 core-ms a token, divided by the CPU quota (at
most 4 cores), plus 30 s for the encode worker's model load. Each chunk is
priced by its length (#2920): a chunk of up to 4,096 tokens counts its tokens;
above that the rate rises linearly to 40 core-ms at the 8,192-token cap, where
BGE-M3's attention costs more a token (measured 36 core-ms), and such a chunk
is encoded alone. Each indexing encode, KB or case evidence, runs in a worker
process of its own, which loads BGE-M3 first (#2851, #2905): every KB write and
every evidence vectorization takes at least about 20 s.
For a document of chunks of up to 4,096 tokens the most tokens one request
can index is `M = (window − 32) × cores / 0.025`, 2 s allowed for the token
count (at 2 cores, 2,240 at the 60 s floor and 45,440 at 600 s); a document
is refused when its priced tokens pass `M`, and the 413 then names
`tokens × M / priced`, the most of text like it. `verify-batch` fits about
`window / (30 + estimate)` drafts in one request. Encodes run one at a time
per container, KB indexing and case evidence alike: in each serving process
they share one queue, run in the order they were submitted, and each takes the
container's host lock (#2920). A pending evidence encode counts as queue ahead of
a KB write, charged at its UTF-8 bytes plus 2 a text at the same 25 core-ms
(never priced by length), an upper bound of about 2-3x its tokens, plus the
worker's 30 s load, so a `Retry-After` given beside one is an upper estimate. The queue counts this process's encodes only: an encode
in another serving process is waited for on the host lock, so an evidence
encode behind it waits within its own time bound alone. Every encode is
killed at its time bound and reaped before its slot frees, so one that never
returns holds the host lock no longer than that bound; until then the other
processes' queued writes can be answered `KNOWLEDGE_EMBEDDER_TIMEOUT` and their
new ones 503 once no room is left (`waiting_for_host_lock` shows it). A reactive
vectorization queued behind a longer KB encode gives up for that turn and
never runs. The token count runs first, in a worker, and its
time is spent from the window: on an empty queue a document is admitted or
answered 413 unless its count waited for a slot or ran past its 2 s
allowance (then it can be answered 503); a count that finds no slot within its wait is answered
`KNOWLEDGE_EMBEDDER_TIMEOUT`. While an encode is past its time bound every document is
answered 503. The
window, the queue, the running encode's age and the host lock's state are
reported under `knowledge_indexing` on `GET /api/v1/admin/config/status`.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `INVESTIGATION_RUNBOOKS_DEFAULT` | bool | `true` | Whether a new case's investigation may search runbooks, unless its creator saved a preference. Read when a case is created: each case keeps its own value, so a change reaches no case that exists |
| `INVESTIGATION_BUILTIN_RUNBOOKS_DEFAULT` | bool | `false` | Whether that search includes the built-in runbooks. Off, the safer default: they were checked against vendor documentation, but their commands were not run. Also read when a case is created, and also second to a saved preference |
| `INDEX_REQUEST_WINDOW_SECONDS` | int (0, or 60–3600) | 0 | Seconds a KB write may spend indexing its document. `0` refuses nothing up front; the embedding guard (180 s for a model load plus twice the estimate) still bounds the embed. Set it below the fronting proxy's read timeout, less the rest of the request: for example 600 under an ingress `proxy-read-timeout` of 660 s |

## Entity Registry

`PreprocessingSettings.entity_registry_enabled` (`settings.preprocessing`).
Intake runs no entity extraction (#2644), so nothing populates `case_entities`;
the registry is retired by ruling, and this flag goes with it (#1708).
`FAULTMAVEN_ENTITY_REGISTRY_CAP` is removed; a value still set is ignored.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `FAULTMAVEN_ENTITY_REGISTRY` | bool | false | Registers the `find_entity` / `list_top_entities` tools and fetches the entity highlights block. Both read an empty table |

## Metrics

`METRICS_EXPORTER` is a `settings.py` field. `ENABLE_METRICS` is not: the
metrics shim (`faultmaven/infrastructure/shims/metrics.py`) reads it from the
environment when each collector is created, at the import of the module that
defines it, so a change takes effect at the next start. `.env` sets it too,
because the settings' dotenv loader fills the environment before any such
module is imported. Both are needed to scrape.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `ENABLE_METRICS` | bool | false | `true` (any letter case) makes every first-party collector record, when `prometheus_client` is installed. Otherwise each collector is a no-op and nothing is registered. It is the only variable that switches recording |
| `METRICS_EXPORTER` | `none` \| `prometheus_http` | `none` | `prometheus_http` mounts `/metrics` on the API. It switches no collector |

## LLM Trace Content

`ObservabilitySettings.opik_capture_content` (`settings.observability`). Spans
carry model, provider, usage, timing, their owner tags and a failed call's
error class, and no prompt, response or exception text (#2616 K0).

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `OPIK_CAPTURE_CONTENT` | bool | false | Spans carry prompts and responses. `true` stops the API, every `fm-*` command and every job at startup until a retention bound for the trace store is verified (#2616). `GET /admin/config/status` reports it as `trace_backend.capture_content` |

## LLM Trace SDK (Opik)

The Opik SDK reads these straight from the environment, so they are not
`settings.py` fields. `faultmaven/infrastructure/observability/opik_sdk.py`, the
one module that imports the SDK, loads `.env` into the environment before it
does, so a value in either reaches the SDK; the environment wins over `.env`.
Each is read once, when the process starts.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `OPIK_SENTRY_ENABLE` | bool | false | The SDK's crash reporting to Comet's Sentry. The SDK's own default is on; FaultMaven sets `false` unless you set it (#2585). `GET /admin/config/status` reports the effect as `trace_backend.sentry_reporting` |
| `OPIK_TRACK_DISABLE` | bool | false | Suppresses every span while a backend stays configured (`docs/operations/monitoring/configuration.md`) |

## TLS Root Set

Every TLS client verifies the peer against one set: the OS CA bundle, plus this
setting's certificates ([Principle 13.4](../architecture/core-architecture/architectural-design-principles.md#13-one-owner-per-fact)).
It is read from the environment or `.env`, in any letter case, once, at the
start of the API, each `fm-*` command, the jobs runner, the migration process
and the demo seeder, so a change takes effect at the next start.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `TLS_EXTRA_CA_FILE` | path | unset | A PEM file of CA certificates added to the OS bundle, for a private CA (a Postgres or S3 endpoint, an LLM gateway). Only its `CERTIFICATE` blocks are used; a file with none, or with an `X509` or `TRUSTED CERTIFICATE` block, refuses the start. A relative path is read from the working directory; `data/extra-ca.pem` works in both run modes |

FaultMaven sets `SSL_CERT_FILE`, `SSL_CERT_DIR`, `REQUESTS_CA_BUNDLE`,
`CURL_CA_BUNDLE`, `AWS_CA_BUNDLE`, `GRPC_DEFAULT_SSL_ROOTS_FILE_PATH` and
`PGSSLROOTCERT` itself. The OS bundle is, in order: on native Windows, the
certificate store's server-auth roots when it yields any; else OpenSSL's default
file or a distribution bundle file; else the certificates in OpenSSL's
certificate directory. Unset, the file variables name the OS bundle file; when
the bundle comes from the Windows store or OpenSSL's directory, they name the
written file below even with the setting unset. Set, they name
`<tmp>/faultmaven-tls-<uid>/<sha256>.pem` (under `TMPDIR`, in a directory only
that user can write): the OS bundle, then the setting's certificates; one file
per content, never deleted.

A file variable already set is accepted, in either case, only when its real
path is the file FaultMaven names, or its bytes are exactly the bytes FaultMaven
would write; every file variable then names FaultMaven's own file. No inherited
file's certificates are compared (ruled 2026-11-12): a Nix or conda bundle with
the same roots in other bytes refuses the start, so unset its `SSL_CERT_FILE`, or
put its CA in `TLS_EXTRA_CA_FILE`. An already-set `SSL_CERT_DIR`, read as a
`:`-separated list (`;` on Windows), is accepted only when no element holds a
hashed entry (`<8 hex>.<n>`, a dangling link included). Anything else refuses
the start: unset it, or put its CA in `TLS_EXTRA_CA_FILE`. A refused file in a
`faultmaven-tls-<uid>` directory is a set file from an earlier FaultMaven start
that is missing, altered or not this start's set: restart that process, or
unset the variable.

A host that ages `/tmp` (systemd-tmpfiles' 10-day rule, for example) can remove
the written file under a long-idle process. The next start, command or child
that applies the set re-writes it. To avoid the gap, set `TMPDIR` to a directory
that is not aged, or restart the process. With no usable temporary directory,
the start is refused naming `TMPDIR`.

With `PGSSLROOTCERT` set, Postgres `sslmode=require` (SQLAlchemy's
`?ssl=require`) verifies the server's chain. Under libpq's default
`sslmode=prefer` (the migration process), libpq verifies against the set and,
when that fails, connects in plaintext: put the server's CA in
`TLS_EXTRA_CA_FILE`, or set `sslmode=require` or `verify-full` in
`DATABASE_URL` to fail closed. The API's asyncpg path under `prefer` is
unaffected.

The Postgres drivers also load roots from a CRL input and a service file, so
each of these refuses the start, named, with no part of the URL shown:
`PGSSLCRL`, `PGSSLCRLDIR` or `PGSERVICE` set to any value, empty included; a
`DATABASE_URL` whose query names `sslcrl`, `sslcrldir`, `service` or `dsn`,
or holds a key that is not a plain option name (lowercase letters, digits and
`_`: a key like `?+sslcrl=` can smuggle one of them to libpq);
and a `root.crl` file in `.postgresql` under your home directory (`HOME`, or the
password database's home; on Windows the `USERPROFILE` home, and libpq's
`%APPDATA%\postgresql`), which refuses a Standalone SQLite start too. Unset the
variable, remove the key or the file, and put a private CA in
`TLS_EXTRA_CA_FILE`. Postgres CRL checking is not supported under the set.
FaultMaven sets `PGGSSENCMODE=disable` unless you set it, so libpq uses no
GSSAPI encryption in place of TLS unless the URL's `gssencmode` or the
environment names a mode.

## LLM Model Spec File

| Variable | Default | Effect |
|----------|---------|--------|
| `LLM_MODEL_SPEC_FILE` | unset | An operator file merged over the packaged model spec: `docs/architecture/specifications/llm-configuration-design.md` §"The model spec file" |

## Related Documentation

- [Token Estimation Guide](./token-estimation.md)
- [PII Sanitization Configuration](../operations/security/pii-sanitization-configuration.md)
