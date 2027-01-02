# FaultMaven Database Migrations

This guide covers the database migration system for FaultMaven, powered by [Alembic](https://alembic.sqlalchemy.org/).

## Table of Contents

- [Overview](#overview)
- [Quick Start](#quick-start)
- [Configuration](#configuration)
- [Creating Migrations](#creating-migrations)
- [SQLite and PostgreSQL](#sqlite-and-postgresql)
- [Applying Migrations](#applying-migrations)
- [Rolling Back Migrations](#rolling-back-migrations)
- [A Database at Head Missing Tables](#a-database-at-head-missing-tables)
- [Re-provisioning a Database](#re-provisioning-a-database)
- [Best Practices](#best-practices)
- [Troubleshooting](#troubleshooting)

## Overview

### One database, one chain

FaultMaven keeps every table in **one** database: the one `DATABASE_URL` names.
Standalone defaults to SQLite (`sqlite+aiosqlite:///./data/faultmaven.db`); a
Cloud deployment points it at PostgreSQL. There is one Alembic chain in
`alembic/versions/`, and every table has its SQLAlchemy model in
`faultmaven/infrastructure/persistence/models.py`, which is the metadata
`alembic/env.py` hands to autogenerate.

The chain is a baseline (`001_enterprise_baseline`, ADR-017) plus additive
revisions on top of it. The baseline creates the schema it was written with and
its `downgrade()` drops all of it; each additive revision adds to that schema,
and its `downgrade()` removes only what it added — see
[Migration History](#migration-history).

A revision does not change once it is on `main`. Alembic records which
revisions a database has applied by id, not by content, so a change to a
revision some database already applied never reaches that database: `alembic
upgrade head` finds nothing to do, and the stamp then claims a schema the
database does not have. A schema change is a new revision.
`tests/unit/architecture/test_applied_revisions_unchanged.py` holds the line: it
fingerprints each revision's code (comments, docstrings and formatting left
out) against `alembic/revision_fingerprints.txt` and fails when one moves. Only
an edit that cannot change the schema any database ends with — a fix to a
statement that could not run at all, or logging added beside a refusal that
raises as before — records a new fingerprint, and its PR says why no database
is affected.

### Who runs the migrations

| Deployment | Runs `alembic upgrade head` |
|------------|-----------------------------|
| Standalone (Docker or a local process) | The app, at startup, in a subprocess, against the database the app itself opens. Skipped when `DATABASE_URL` configures no persistent database (empty, or in-memory SQLite). |
| Kubernetes | A migration Job. The app connects as a non-owner role that cannot run DDL, so `RUN_STARTUP_MIGRATIONS=false` turns the startup run off. |

`RUN_STARTUP_MIGRATIONS` defaults to `true`. With `ALEMBIC_CONFIG` unset (the
default), startup first reads `alembic_version` and skips the subprocess when the
database already holds exactly the scripts' heads. That read is given 10 seconds
(`AT_HEAD_CHECK_TIMEOUT_SECONDS`) and no more: the boot stops waiting at the bound
even when the driver is still waiting, for a SQLite lock (`?timeout=30`) or for
a PostgreSQL that stopped answering (#2266). Any other answer, including a
timeout, runs the subprocess. The subprocess is given 60 seconds; past that it
logs `Alembic migration timed out after 60 seconds` and raises `RuntimeError`,
and the app does not start. A failed migration stops the boot the same way.

With several workers (`WORKERS` above 1, which needs PostgreSQL), the launcher
(`python -m faultmaven.server`) runs this same check and migration once, before
uvicorn starts the workers, so they do not race on a first boot; each worker's
own startup run then finds the schema at head. Under `ALEMBIC_CONFIG` the check
does not apply, so each worker also runs `alembic upgrade head`, which finds
nothing to do.

### PostgreSQL: no one but the schema's owner creates in `public`

On PostgreSQL, `PUBLIC` must not hold `CREATE` on schema `public`. A role that
may create there can define a function or operator that another session —
one running with the owner's or a maintenance role's rights, with `public` on
its `search_path` — resolves in preference to PostgreSQL's own (see
[Migration History](#migration-history) for why). A database created by
PostgreSQL 15 or later starts that way; one whose cluster was initialised by 14
or earlier grants `CREATE` on `public` to every role, and keeps that grant
through `pg_upgrade` or a dump and restore onto a newer server.

Revision `005_definer_search_path_without_public` revokes it when the migrating
role can — a superuser, or a role that holds the privileges of the schema's
owner. When it cannot, the migration still succeeds and prints a `WARNING` in
the `alembic upgrade` output (the server logs it too); the schema's owner or a
superuser then runs:

```sql
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
```

To check a database: `SELECT has_schema_privilege('public', 'public', 'CREATE');`
returns `false` once it holds. The migrating role keeps its own `CREATE` on
`public` through ownership; the runtime role never needs it.

## Quick Start

Run Alembic from the repository root, where `alembic.ini` lives.

### 1. Point at a database

Use the same URL the app uses; `alembic/env.py` swaps the async driver for a
sync one itself, so one `DATABASE_URL` serves both the app and Alembic.

`alembic/env.py` reads the variable as the app's settings do, in any case. Unset,
it migrates `data/faultmaven.db` under the project root. Set to an empty or
non-persistent value (`:memory:`, an in-memory SQLite URL, a value that does not
parse), `alembic upgrade head` refuses with the app's message and exits 1
(#1704), rather than migrating a database that vanishes with the process.
`--sql` opens no database, so it only takes the dialect from the URL: a value
that parses is not refused, even a non-persistent one (an in-memory SQLite
URL); an empty or blank one takes the default file's; and a value that does not
parse (`:memory:` included) names no dialect and is refused, exit 1 (#2754). Alembic reads only the URL: other database settings are not validated
there.

```bash
# Standalone default (the same file the app opens when run from the repo root)
mkdir -p data    # SQLite creates the file, not its directory
export DATABASE_URL=sqlite+aiosqlite:///./data/faultmaven.db
# OR PostgreSQL:
# export DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/faultmaven
```

### 2. Apply all migrations

```bash
# Using the helper script
./scripts/db_migrate.sh upgrade

# Or using Alembic directly
alembic upgrade head
```

### 3. Check migration status

```bash
./scripts/db_migrate.sh status   # runs `alembic current`
alembic heads                    # the head revision on disk
```

## Configuration

### Which database Alembic migrates

`alembic/env.py` loads the `.env` in the working directory, as the app does
(so run Alembic from the repository root; nothing is loaded under
`FAULTMAVEN_SKIP_DOTENV`), without overriding variables already set in the
environment, and then resolves the URL:

1. `DATABASE_URL`, if set. An async driver is swapped for its sync
   counterpart, because Alembic runs synchronously: `postgresql+asyncpg://`
   becomes `postgresql://` (psycopg2, installed from `requirements/cloud.txt`)
   and `sqlite+aiosqlite://` becomes `sqlite://`. The app's own URL can
   therefore be used unchanged.
2. Otherwise `<repository root>/data/faultmaven.db` (SQLite).

| Variable | Description | Example |
|----------|-------------|---------|
| `DATABASE_URL` | The one database the app opens and Alembic migrates | `sqlite+aiosqlite:///./data/faultmaven.db` |
| `RUN_STARTUP_MIGRATIONS` | Run `alembic upgrade head` at app startup (default `true`) | `false` when a migration Job owns the schema |

### Database support

| Database | Used by | What the schema carries there |
|----------|---------|-------------------------------|
| PostgreSQL | Cloud / Kubernetes | Everything: tables, CHECKs, partial indexes, row-level security policies keyed on the session's enterprise, the append-only and immutability triggers on the operator-access tables, the last-admin constraint trigger, `JSONB`, `VARCHAR(50)[]` tags |
| SQLite | Standalone (default) | The tables, CHECKs, partial indexes and SQLite spellings of the append-only/immutability triggers. No RLS (standalone is single-tenant, and SQLite has none) and no last-admin trigger |

## Creating Migrations

### Auto-generate

Edit the models in `faultmaven/infrastructure/persistence/models.py` first, then:

```bash
alembic revision --autogenerate -m "description"
```

Autogenerate diffs the models against the database `DATABASE_URL` points at, so
that database must already be at head — otherwise Alembic stops with
`Target database is not up to date.` Review the generated file before applying
it: autogenerate does not write seed data or dialect-specific DDL (RLS policies,
triggers), and it can mistake a model-state mismatch for a table to drop.

`alembic check` compares the models with a migrated database and fails when they
disagree, which is a quick way to confirm a new migration captured the whole
model change.

### Manual migration

```bash
# Create an empty migration
./scripts/db_migrate.sh create add_user_preferences

# Or using Alembic directly
alembic revision -m "add_user_preferences"
```

The file lands in `alembic/versions/` named by the `file_template` in
`alembic.ini`:

```
YYYYMMDD_HHMM_<revision>_add_user_preferences.py
```

### After creating a migration

- **Chain onto the real head.** `down_revision` must be what `alembic heads`
  prints. Do not copy a revision id from a document: prose goes stale, and a
  migration parented onto a revision read from it parents onto one that may no
  longer be the head (#1246).
- **Move the test pins.** `tests/integration/test_alembic_migrations.py` pins
  `HEAD_REVISION` and `EXPECTED_TABLES`. It fails when the chain has more than
  one head, when a migration lands without `HEAD_REVISION` moving, and when the
  migrated table set differs from `EXPECTED_TABLES`.
- **Record its fingerprint.** Append the line
  `tests/unit/architecture/test_applied_revisions_unchanged.py` prints for the
  new revision to `alembic/revision_fingerprints.txt`. Revise the migration
  freely until it merges, re-recording the line; after that it does not change
  (see [Overview](#one-database-one-chain)).
- **Regenerate the ER diagram** when tables or columns change:
  `python scripts/generate_er_diagram.py --update`.

### Migration template

Generated files follow `alembic/script.py.mako`. A migration with a
PostgreSQL-specific column type branches on the dialect (the `preferences`
column is an illustration, not an existing one):

```python
"""add_user_preferences

Revision ID: abc123def456
Revises: <output of `alembic heads`>
Create Date: 2026-01-15 10:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "abc123def456"
down_revision: Union[str, Sequence[str], None] = "<output of `alembic heads`>"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    if op.get_context().dialect.name == "postgresql":
        column_type = postgresql.JSONB()
    else:
        column_type = sa.Text()
    op.add_column("users", sa.Column("preferences", column_type, nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("users", "preferences")
```

## SQLite and PostgreSQL

Every migration runs on **both** dialects. CI checks both: the test suites
migrate a SQLite file (`tests/integration/test_alembic_migrations.py`),
and the *Test PostgreSQL Integration* job applies `alembic upgrade head` to a
PostgreSQL 16 service before running the tests marked `postgres`. A second
job, *Test PostgreSQL Integration (FIPS, PostgreSQL 18)*, does the same on
PostgreSQL 18 with OpenSSL in FIPS mode (#2463); both gate the merge.

- **Use no digest FIPS mode refuses.** A FIPS-mode server (the Bitnami image
  and Helm chart's default) raises `could not compute MD5 hash: unsupported`
  on `md5()`. pgcrypto's `digest(…, 'md5')` raises too, and so does
  `crypt()` with an MD5 salt (`gen_salt('md5')` itself only makes the salt).
  For a random fill, use `sha256()` (built in since PostgreSQL 11) or
  `gen_random_uuid()` (since 13); revision 022 had to be rewritten for this
  (#2462).

- **Guard PostgreSQL-only DDL on the dialect.** The baseline reads
  `op.get_context().dialect.name` and branches: RLS
  (`ALTER TABLE … ENABLE ROW LEVEL SECURITY`, `CREATE POLICY`), PL/pgSQL
  trigger functions and `NOW()` run on PostgreSQL only; SQLite gets its own
  trigger spellings and `CURRENT_TIMESTAMP`.
- **Keep column types cross-dialect.** The models use `JsonBlob`
  (`Text` with a `JSONB` variant on PostgreSQL) for JSON-shaped data and
  `TagsArray` (`VARCHAR(50)[]` on PostgreSQL, comma-separated `TEXT` on SQLite)
  for tags. A migration declares the same type the model does — the baseline's
  `_TAGS_ARRAY` is `sa.Text().with_variant(postgresql.ARRAY(sa.String(length=50)), "postgresql")`.
- **State partial indexes for both dialects**: pass `sqlite_where=` *and*
  `postgresql_where=`, as the baseline does.
- **Alter columns in batch mode.** SQLite has no `ALTER COLUMN`, so
  `op.alter_column` fails there with a syntax error. `op.batch_alter_table(...)`
  rebuilds the table on SQLite (create `_alembic_tmp_<table>`, copy, drop,
  rename) and emits a plain `ALTER TABLE` on PostgreSQL. `op.add_column`, and
  `op.drop_column` of a column no index, constraint or trigger uses, need no
  rebuild.
- **Drop an indexed column inside a batch, index first.** A plain
  `op.drop_column` of an indexed column fails on SQLite, and so does a batch
  that drops only the column: it stops with `no such column` and leaves
  `_alembic_tmp_<table>` behind. Drop the index in the same batch, before the
  column:

  ```python
  with op.batch_alter_table("cases") as batch_op:
      batch_op.drop_index("ix_cases_example")
      batch_op.drop_column("example")
  ```
- **A SQLite rebuild does not carry triggers.** The baseline gives SQLite
  triggers to `operator_access_audit`, `operator_access_grants` and
  `team_members`, and `015_case_creator_restrict` gives `users` the
  `users_delete_refuses_case_creator` trigger and `cases` the
  `cases_creator_never_nulled` trigger (an account that created cases cannot be
  deleted, #1923). Rebuilding one of those tables drops its triggers
  *silently* — the append-only, immutability and creator guards vanish and the
  migration still succeeds. Rebuilding `users` or `teams` fails outright at the
  rename, because the `team_members` triggers read them, and so does rebuilding
  `cases`, which the `users` trigger reads. A batch migration on any of these
  tables drops the affected SQLite triggers first and re-creates them
  afterwards.
- **A case being deleted refuses writes, a migration's included.** Revision
  027 (`027_deletion_mark`) puts triggers named `deleting_<table>_…` on `cases`,
  `knowledge_items` and the tables that hold their rows, on both dialects: a row
  of a case whose `deleting_since` is set cannot be inserted or updated (#3566).
  - A later revision that updates one of these tables disables its triggers
    within itself (PostgreSQL: `ALTER TABLE … DISABLE TRIGGER <name>`, then
    `ENABLE`; SQLite: drop and re-create), or it fails on a database that holds
    a marked case.
  - One that adds a column to one of them re-creates its update trigger with the
    column named, and one that adds a table of case rows gives it the triggers;
    `tests/integration/test_deletion_mark_triggers.py` fails until it does.
  - The SQLite rebuild rule above holds for them too: rebuilding a table drops
    its own silently, and rebuilding `cases`, `knowledge_items`, `causal_nodes`,
    `evidence_needs` or `hypotheses` fails at the rename, because other tables'
    triggers read them.
- **A trimmed case refuses them too.** Revision 031 (`031_trimmed_case`) puts
  triggers named `trimmed_<table>_insert` on the tables whose `case_id` goes with
  the case, and `trimmed_cases_update` on `cases` (#3576). The rules above hold
  for them: a revision that writes such rows or columns leaves trimmed cases out
  or disables the triggers within itself, one that adds a table of case rows or a
  column of `cases` that an archive holds gives it the trigger
  (`tests/integration/test_trimmed_case_3576.py` fails until it does), and a
  SQLite rebuild of `case_archives` fails at the rename. PostgreSQL does not
  change the type of a column that a trigger names: drop its triggers first and
  create them again.
- **New content of a case has to deal with the archived cases.** An archived
  case's rows are removed 60 days after its archive was written, if they equal it
  by the archive's own list of tables and columns (#3576). A migration that fills
  a new column puts content beside that list: for a case archived before, it goes
  with the row, no archive has it, and nothing reports that. Such a migration says
  either that the value may be lost for a case with `archived_at` set, or how
  those cases get a new archive before they are trimmed. A new table that is added
  to the code's list (`archiving/content_list.py`) gives each of them a new
  archive by itself, and so does a migration that rewrites a listed column. A
  trimmed case has neither the rows nor the content to fill anything from
  ([Case Archiving](../architecture/data-and-storage/case-archiving.md#the-trim)).
- **A new column must not reach a query that is already running.** A migration
  is applied beside servers that still serve, and their pooled connections keep
  statements prepared. When a table gains a column, PostgreSQL refuses a prepared
  `SELECT *` on it (`InvalidCachedStatementError`), once on each server. A query
  on a table that PostgreSQL runs names its columns. Two queries read a SQL
  function with `SELECT *` (`admin_case_metadata_page`, `deletion_marks_older_than`):
  a new table column does not reach them, but a revision that changes what the
  function returns has that one failed read.
- **A new tenant-scoped table follows the baseline's pattern**: an
  `enterprise_id` column, `NOT NULL`, with a foreign key to `enterprises`, and
  on PostgreSQL RLS enabled with a policy keyed on
  `current_setting('app.current_enterprise_id', true)`.

## Applying Migrations

### Apply all pending migrations

```bash
# Using the helper script
./scripts/db_migrate.sh upgrade

# Using Alembic directly
alembic upgrade head
```

### Apply to a specific revision

```bash
alembic upgrade abc123def456   # to a revision
alembic upgrade +2             # by relative count
```

### Generate SQL without executing

Offline SQL is a **PostgreSQL** tool. Point `DATABASE_URL` at a PostgreSQL URL
(only its dialect is read):

```bash
DATABASE_URL=postgresql://offline@localhost/offline ./scripts/db_migrate.sh upgrade --sql

# Or
DATABASE_URL=postgresql://offline@localhost/offline alembic upgrade head --sql
```

SQLite (standalone) migrates **online**, from the application root — the app's
own startup run does. On SQLite, `upgrade head --sql` prints the SQL up to the
revision before the runbook-drafts backfill (#1950) and then exits non-zero:
that revision reads each draft's file under `data/knowledge/`, which a script
cannot do, so it refuses to render rather than hand over a script that would
discard every standalone draft. Its PostgreSQL script opens with a SQL-comment
warning that it discards every live draft whose text is not already in the
database.

The revision after it rewrites verified runbooks' frontmatter `verified_by`
(#1948), which means parsing each runbook, so a script cannot do it: it renders
a SQL-comment warning in place of the rewrite on both dialects. Its upgrade is
idempotent, so it can be applied later, online, on its own: `alembic stamp` to
its parent, `alembic upgrade` to it, then `alembic stamp head` — stamping, so no
later revision's `downgrade()` runs. The comment names both revisions.

Offline mode cannot render a batch operation on SQLite: batch mode reflects the
live table, so `--sql` stops with `This operation cannot proceed in --sql mode`
unless the migration passes a complete `Table` as `copy_from=`.

## Rolling Back Migrations

```bash
./scripts/db_migrate.sh downgrade   # runs `alembic downgrade -1`
alembic downgrade abc123def456      # to a revision
alembic downgrade base              # everything
```

> ⚠️ `alembic downgrade -1` steps back over the newest revision only, and an
> additive revision's `downgrade()` drops the tables it added — with their rows.
> Stepping back past the baseline (`alembic downgrade base`, or `-1` from the
> baseline itself) drops every table and leaves only `alembic_version`. Back up
> first.

## A Database at Head Missing Tables

Startup refuses a database stamped at the scripts' head that lacks a table or
column the models declare. No migration run will create it: the database has
applied every revision there is, by id. Either a revision it had already
applied gained the object afterwards — the baseline was amended in place while
it was the only migration — or the object was dropped by hand.

**Keeping the data: create what is missing from the revision that declares it.**

1. Find the revision: `grep -l '"<table>"' alembic/versions/*.py`.
2. Render its DDL without a database. With `DATABASE_URL` naming a PostgreSQL
   URL (offline mode connects to nothing), `alembic upgrade <revision> --sql`
   for the baseline, `alembic upgrade <down_revision>:<revision> --sql` for any
   other. Take the statements that create the missing objects: the table, its
   indexes, and any row-level security, policy, trigger or grant the revision
   attaches to it. Leave out the rendered `BEGIN;` and `COMMIT;`, and the
   `alembic_version` statement: the stamp is already right, and a `COMMIT;`
   copied into the transaction below ends it early, and the role with it.
3. Apply them in one transaction **as the role that owns the schema** (the
   migration Job's role). `ALTER DEFAULT PRIVILEGES FOR ROLE <owner>` is what
   grants the app's runtime role access to a new table, and it applies only to
   tables that role creates; a table a superuser creates is owned by the
   superuser and grants the runtime role nothing. Connected as a superuser,
   `SET LOCAL ROLE <owner>` first:

   ```sql
   BEGIN;
   SET LOCAL ROLE <owner>;
   -- the rendered CREATE TABLE / CREATE INDEX statements, schema-qualified
   COMMIT;
   ```

4. Restart. The check reads names only, so when the revision attaches more than
   tables and columns, compare the repaired schema with a fresh one:
   `pg_dump --schema-only` of the repaired database and of a scratch database
   migrated from empty to the same head, diffed.

**Or re-provision**, below, which discards the data.

## Re-provisioning a Database

A deployment on the current baseline receives each additive revision through
its normal migration run (`alembic upgrade head`, or the migration Job); nothing
is re-provisioned for those. Re-provisioning is the answer for one case only: a
database stamped at the baseline's revision **before the baseline was amended
in place** (it was, while it was the only migration). Alembic considers such a
database up to date on the baseline, so no run ever delivers the amendment, and
the revisions stacked on top would apply to a schema they were not written
against. Re-provision it instead (or, to keep the data,
[repair it](#a-database-at-head-missing-tables)):

- **PostgreSQL**: drop and re-create the database, then re-run the migration
  Job. `fm-wipe-deployment --wipe` clears the surfaces a `DROP DATABASE` does
  not reach (vectors, object storage, Redis). Follow
  [deployment-wipe.md](../operations/deployment-wipe.md) exactly — it also
  covers the role grants that `DROP DATABASE` destroys.
- **SQLite (standalone)**: with the API stopped, delete `data/faultmaven.db`
  and run `alembic upgrade head` (or start the app, which runs it).

## Best Practices

### 1. Always review auto-generated migrations

- Review every migration before applying it
- Check for unintended changes, above all proposed table drops
- Add what autogenerate cannot write: seed rows, RLS policies, triggers

### 2. Test rollback before deploying

```bash
# Apply migration
alembic upgrade head

# Test rollback
alembic downgrade -1

# Re-apply
alembic upgrade head
```

### 3. Never edit applied migrations

Once a migration has been applied to any environment, fix it with a new
migration rather than by editing the file: a database already stamped at that
revision never sees the edit. The ADR-017 baseline is the exception that proves
the rule — it has been amended in place, and every database stamped before an
amendment has to be re-provisioned
([Re-provisioning a Database](#re-provisioning-a-database)).

### 4. Use descriptive migration messages

Good:
```bash
./scripts/db_migrate.sh create add_user_preferences_jsonb_column
./scripts/db_migrate.sh create create_audit_log_table
./scripts/db_migrate.sh create add_index_on_cases_status
```

Bad:
```bash
./scripts/db_migrate.sh create fix
./scripts/db_migrate.sh create update
```

### 5. Include data migrations when needed

When a schema change affects existing rows, migrate the data in the same
migration. Batch mode keeps the `NOT NULL` step working on SQLite (the
`review_state` column is an illustration, not an existing one):

```python
def upgrade() -> None:
    # 1. Add the new column as nullable
    op.add_column("cases", sa.Column("review_state", sa.String(20), nullable=True))

    # 2. Migrate existing data
    conn = op.get_bind()
    conn.execute(sa.text("UPDATE cases SET review_state = 'closed' WHERE closed_at IS NOT NULL"))
    conn.execute(sa.text("UPDATE cases SET review_state = 'open' WHERE closed_at IS NULL"))

    # 3. Make the column non-nullable
    with op.batch_alter_table("cases") as batch_op:
        batch_op.alter_column("review_state", existing_type=sa.String(20), nullable=False)
```

Pods on the previous image keep reading and writing after a revision has run:
the API rolls, and Alembic never runs a revision again. So prefer adding a key
to changing the shape of a stored value. Where a value must change, the old
write must fail loudly and be retried, as `007`'s CHECK does.

### 6. Back up before production migrations

```bash
# PostgreSQL backup
pg_dump -h host -U user -d dbname > backup_$(date +%Y%m%d_%H%M%S).sql

# Apply migration
alembic upgrade head
```

## Troubleshooting

### "Table Already Exists" Error

**Cause**: Migration was partially applied or a table was created manually.

**Solution**: rebuild the database from empty. Do not `alembic stamp` past the
failure: stamping marks the revision applied, and whatever it had not yet
created (tables, triggers, RLS policies, seed rows) is simply missing — for the
baseline, that is the whole schema.

- **SQLite**: with the API stopped, delete `data/faultmaven.db` and run
  `alembic upgrade head`.
- **PostgreSQL**: drop and re-create the database, then re-run the migration Job
  ([Re-provisioning a Database](#re-provisioning-a-database)).

### "Multiple Heads" Error

**Cause**: Two migrations were parented onto the same revision (usually
concurrent development). `tests/integration/test_alembic_migrations.py` fails on
this too.

**Solution**:
```bash
# View current heads
alembic heads

# Create merge migration
alembic merge heads -m "merge_branches"
```

### "Can't Locate Revision" Error

**Cause**: The database's `alembic_version` names a revision that is not in
`alembic/versions/` — a missing file, or a database provisioned on the chain the
ADR-017 baseline replaced. Alembic has no path from a revision it does not know,
so `alembic upgrade head` fails with `Can't locate revision identified by '<id>'`.

**Solution**:
```bash
# View full history
alembic history --verbose

# Which revision is the database stamped with?
psql -d faultmaven -c "SELECT version_num FROM alembic_version;"
```

A database stamped on the retired chain is re-provisioned, not upgraded — see
[Re-provisioning a Database](#re-provisioning-a-database).

### PostgreSQL vs SQLite Differences

**Symptom**: Migration works locally (SQLite) but fails on PostgreSQL, or the
other way round.

**Common Differences**:

| Feature | PostgreSQL | SQLite |
|---------|-----------|--------|
| JSON | `JSONB` | `TEXT` |
| Arrays | `VARCHAR(50)[]` | comma-separated `TEXT` |
| GIN indexes (`postgresql_using="gin"`) | Supported | Created as a plain index |
| Row-level security | Supported | Not supported |
| Triggers | PL/pgSQL functions | SQLite trigger syntax; dropped by a batch rebuild |
| `ALTER COLUMN` | Supported | Needs batch mode |

**Solution**: Test against PostgreSQL before pushing (CI's PostgreSQL jobs run
`postgres:16` and, in the FIPS job, `bitnami/postgresql` with
`OPENSSL_FIPS=yes`; the digest is in `.github/workflows/ci-cd.yml`):

```bash
# Use Docker for local PostgreSQL testing
docker run -d --name faultmaven-pg \
  -e POSTGRES_PASSWORD=test \
  -e POSTGRES_DB=faultmaven \
  -p 5432:5432 \
  postgres:16

export DATABASE_URL=postgresql+asyncpg://postgres:test@localhost:5432/faultmaven
alembic upgrade head

# The FIPS job's server: md5() and other non-approved digests raise here
docker run -d --name faultmaven-pg-fips \
  -e POSTGRES_USER=postgres \
  -e POSTGRES_PASSWORD=test \
  -e POSTGRES_DB=faultmaven \
  -e OPENSSL_FIPS=yes \
  -p 5433:5432 \
  docker.io/bitnami/postgresql@<the digest in ci-cd.yml>

export DATABASE_URL=postgresql+asyncpg://postgres:test@localhost:5433/faultmaven
alembic upgrade head
```

### Migration Fails Mid-Execution

**Cause**: Syntax error or constraint violation during migration.

**Solution**:
1. Check the error message for the specific issue
2. Fix the migration file
3. On PostgreSQL the upgrade runs in one transaction, so a failure rolls it back
   and the database stays at its previous revision. On SQLite (Alembic logs
   `Will assume non-transactional DDL.`) statements that ran before the failure
   stay applied, including the `_alembic_tmp_<table>` copy of a failed batch
   operation — until it is dropped, the next batch on that table fails with
   `table _alembic_tmp_<table> already exists`. For a development database, the
   simplest recovery is to delete the file and run `alembic upgrade head`
   again. To inspect or repair the recorded revision by hand:

```sql
-- Check current state
SELECT * FROM alembic_version;

-- Manually fix state if needed (CAUTION)
DELETE FROM alembic_version;
INSERT INTO alembic_version (version_num) VALUES ('last_successful_revision');
```

### Connection Errors

**Cause**: The database is unreachable, or `DATABASE_URL` names the wrong one.

**Solution**:
```bash
# Check database connectivity
psql -h host -U user -d dbname -c "SELECT 1"

# Confirm which database Alembic is migrating
alembic current --verbose
```

## Migration History

The chain starts at `001_enterprise_baseline`
(`alembic/versions/20260906_1200_a1e0c17bd001_001_enterprise_baseline.py`),
which creates the tables it was written with, the RLS policies, the append-only
operator triggers, the last-admin constraint trigger and the seed rows. It
replaced the 001–053 chain outright because the isolation key moved a tier
(ADR-017): every tenant-scoped table, every policy and both SSO lookup tables
changed at once, and the system was pre-user — no backward compatibility, no
data preservation. A deployment from before the baseline was re-provisioned on
it, not migrated: the database dropped and re-created and the migration Job
re-run, with `fm-wipe-deployment --wipe` clearing the surfaces a `DROP DATABASE`
does not reach (vectors, object storage, Redis) — see
[Re-provisioning a Database](#re-provisioning-a-database). The baseline's
`downgrade()` drops everything, and its docstring carries the reasoning per
table group.

Since then new tables arrive as **additive revisions** (ruled 2026-09-28 for
#640); once one exists, amending the baseline in place would also miss every
database stamped at a later revision. Each revision parents onto the head before
it, adds its tables with their RLS enrolment on PostgreSQL, and its
`downgrade()` drops only what it added. The first is `002_llm_usage_ledger`
(`llm_usage_daily`, `llm_turn_spend`). A tenant-scoped table added this way is
enrolled in RLS by its own revision — the baseline's table list does not reach
it.

A database stamped at head but missing a table or a column the models declare
— the shape an in-place amendment leaves behind, since Alembic finds nothing to
apply — is refused at startup, on every deployment, whether the app ran the
migration, skipped it at head, or left it to the migration Job (#1514): the boot
stops with `Database schema is behind the models: missing tables <names>;
missing columns <table.column> (schema <name>); the database is stamped
<revision> but those were never created`, before any request is served. A
database with no stamp at all is refused as never migrated, with `alembic
upgrade head` as the remedy. Table and column names are the floor of that
check; a missing index or constraint, or a changed column type, is not
detected. The read is held to the same 10 seconds as the at-head check, and
past them the boot is refused, not skipped. The remedy for a stamped database
turns on where the stamp sits in the scripts. Behind their head, run the
migration Job (`alembic upgrade head`); the refusal names the head, and what to
do if the names are still missing once there. At head, that run applies nothing
and reports success, so the refusal says so and points to
[A Database at Head Missing Tables](#a-database-at-head-missing-tables). A
stamp the scripts do not contain (an image rolled back across a migration, so
the database is newer than it) is named as such: no migration run from that
image can proceed, and the remedy is an image whose migrations include it.

A revision can add database objects other than tables: `003_admin_case_metadata`
creates two PostgreSQL `SECURITY DEFINER` functions for the cross-enterprise
operator case list, revokes `EXECUTE` from `PUBLIC` and grants it to the runtime
role `faultmaven_app` when that role exists, and is a no-op on SQLite
([break-glass-content-access.md](../architecture/security/break-glass-content-access.md#the-cross-enterprise-list-bounded-by-its-result-type-and-its-grant)).
A deployment whose runtime role has another name grants `EXECUTE` on both
functions itself, and on `028_deletion_marks_count`'s
`deletion_marks_older_than(interval)`, which `GET /admin/config/status` reads
its `deletion_records` counts from.

A `SECURITY DEFINER` function runs with its owner's rights, so every one is
written the same way:

- `SET search_path = pg_catalog, pg_temp` — no other schema, `public`
  included. PostgreSQL resolves a function or operator name by argument types
  before search-path position: an exact match in any schema on the path wins
  over a `pg_catalog` candidate that needs an implicit cast, wherever
  `pg_catalog` sits. A body that compares a `character varying` column with
  `text`, or with another `character varying`, matches no `pg_catalog`
  operator exactly, so with `public` on the path a role that may create in
  `public` could define that `=` there and have the body run it with the
  owner's rights. The same holds for an aggregate: `pg_catalog` has only a
  polymorphic `array_agg`, so `public.array_agg(text)` would win. A cluster
  initialised by PostgreSQL 15 or later grants no one but the database owner
  `CREATE` on `public`; one initialised by 14 or earlier grants it to every
  role, and keeps that grant through `pg_upgrade` or a dump and restore onto a
  newer server ([who may create in `public`](#postgresql-no-one-but-the-schemas-owner-creates-in-public)).
- `pg_temp` listed, **last**. PostgreSQL searches the temporary schema for
  relation **and type** names, and when it is not listed it searches it
  **first** — before `pg_catalog`. With the relations qualified, it is the type
  names it still guards: `::text`, `'{}'::integer[]` and a plpgsql
  `DECLARE … text` are unqualified, and with `pg_temp` unlisted a caller's
  `CREATE DOMAIN pg_temp.text AS integer` would stand in for `text` inside the
  body. Listed last, it is searched after `pg_catalog`. It is never searched
  for functions or operators. It is not redundant: do not drop it.
- Every relation schema-qualified (`public.cases`, `public.users`, …). With
  `public` off the path an unqualified name does not resolve, or resolves to a
  caller's temporary table.
- `SET row_security = off` — the bodies rely on the owner's exemption from
  row-level security, and `off` turns a lost exemption into an error instead of
  a silently filtered read.

`005_definer_search_path_without_public` re-creates the chain's four definer
functions — the baseline's trigger guards
(`organization_members_last_admin_guard`, `team_members_same_enterprise_guard`)
and 003's operator reads — this way, with `CREATE OR REPLACE`, which keeps each
function's owner, grants, comment and triggers. It refuses to run unless all
four exist in `public` (on a missing one `CREATE OR REPLACE` would create it,
executable by `PUBLIC`), re-states 003's grants, and takes `CREATE` on `public`
away from `PUBLIC` where it can.
`tests/integration/test_rls_tenant_isolation.py` asserts both settings of every
definer function in the database, in any schema, so a new one is held to them
without being listed; `tests/integration/security/test_definer_functions_postgres.py`
plants operators and aggregates in `public` and shows that no definer body runs
them.

Run `alembic heads` for the current head. Do not copy a revision id from prose:
a lane that parents a new migration onto a revision read from a document
parents onto one that may no longer be the head (#1246).
`tests/integration/test_alembic_migrations.py` pins `HEAD_REVISION` and the
expected table set, and fails when a migration lands without them moving.

## Related Documentation

- [System Architecture](../architecture/architecture-overview.md)
- [Case Schema](../architecture/data-and-storage/schemas/case-schema.md)
- [User Schema](../architecture/data-and-storage/schemas/user-schema.md)
- [ER Diagram](../architecture/data-and-storage/er-diagram.md)
- [Deployment Wipe](../operations/deployment-wipe.md)
