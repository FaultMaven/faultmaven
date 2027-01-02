# Evidence Processing Job Scheduling

**Date:** 2026-02-11
**Context:** Phase 7 - Failure Mode Handling & Retry Infrastructure
**Status:** Implementation Complete

---

## Overview

This document describes the scheduling configuration for evidence processing background jobs, including storage cleanup, retry monitoring, and metrics collection.

These jobs support the failure mode handling infrastructure documented in:
- `docs/architecture/data-processing/evidence-failure-modes.md`

---

## Job Definitions

### 1. Storage Cleanup Job

**Purpose:** Delete orphaned files >24h old that **no `uploaded_files` row
references** and whose sidecar says `linked: false`.

**Implementation:** `faultmaven/modules/agent/jobs/storage_cleanup.py`

**Both signals must agree before anything is deleted (#1232).** The sidecar is
a cache of the database's linkage state, written once at upload and never
revisited, and it goes stale in *both* directions:

- stale `linked: false` beside a live row (a failed best-effort `mark_linked`)
  — the sweep used to delete a file the case still referenced. The DB
  cross-check makes that impossible; the rescue is counted as
  `skipped_db_referenced` and logged with the file's key. The drift is then
  self-healing: the object is protected exactly while its `uploaded_files` row exists. A case delete removes every object under the case's key prefix before the row (#1016), so it leaves nothing behind; a row removed any other way (`uploaded_files.case_id` is `ON DELETE CASCADE`, enforced on both backends — SQLite runs with `PRAGMA foreign_keys=ON`) leaves an ordinary unreferenced orphan the sweep reclaims normally.
- stale `linked: true` with no row behind it. On a measured production corpus
  of 850 candidates, 160 had no row and **every one of them** said
  `linked: true`. So the tidier-sounding inverse — "the DB is the authority,
  delete what it does not reference" — is a data-loss change wearing a
  data-safety label: it destroys all 160 on its first armed run.

**An archived case's files are passed over**, and counted as
`skipped_archived_case` (#3576): once such a case is trimmed, no
`uploaded_files` row names its uploads, but its archive does. So are those of a
case that is live again and whose archive the undo kept. The run asks once which
of the orphans it found belong to a case that is archived or has a row in
`case_archives`, before it deletes any.

**Fail-closed refusals.** The run deletes nothing and reports
`status="failed"` when it cannot ask the authority (no DI container, no case
repository, or a query raised, for the references or for the archived cases →
`reason="reference_authority_unavailable"`),
and when the authority's answer shares NOTHING with the sweep candidates
(`reason="reference_set_disjoint"`) — under which every candidate would be
deleted.

The disjoint test is the **overlap**, not emptiness. A *non-empty* reference
set that overlaps nothing passes an emptiness check and then deletes
everything, and that shape is reachable: a changed `STORAGE_BACKEND` or key
prefix leaves every row naming a key the backend does not hold. An RLS-scoped
session produces the empty instance.

The authority-unreachable refusal covers dry runs too — a classification
computed without the authority is a fiction someone might act on. The
**disjoint** refusal does not: a dry run deletes nothing, its counters are how
you diagnose which of the three causes you have, and refusing it would make
the mandatory pre-arming canary impossible (seeding one orphan on an otherwise
empty staging install *is* a disjoint reference set). A live run refuses
unless `--allow-disjoint-reference-set` is passed, which exists so a
deployment that genuinely references nothing is not deadlocked — it still
needs its orphans reclaimed. An archived case's files count in this test like any
other: where every stored file belongs to a trimmed case, no row names one, so a
live run is refused, and with the flag it passes over them all.

`"failed"` rather than `"skipped"` is deliberate, and the split is worth
knowing:

| refusal | `status` | exit code | why |
|---|---|---|---|
| `orphan_cleanup_disabled` | `skipped` | 0 | the deployment ASKED for it; expected every night on the shipped defaults |
| `reference_authority_unavailable` | `failed` | 1 | the job wanted to run and could not decide |
| `reference_set_disjoint` | `failed` | 1 | no candidate is referenced; likeliest causes are a misprovisioned DB role or a keyspace mismatch. Not applied to dry runs; overridable with `--allow-disjoint-reference-set` |

`faultmaven.jobs.run.main()` maps `completed`/`skipped` to exit 0, so a
refusal reported as `skipped` would be invisible for as long as it lasted —
"a CronJob that refuses at boot looks like a CronJob with nothing to do",
which is the shape that hid #1232. On Kubernetes the non-zero exit fails the
Job and `FaultMavenCronJobRunFailed` fires.

**`case_cleanup` carries the same guard.** It is the other reference-set
sweep — ChromaDB case collections weighed against the `cases` id set — and it
had the identical hazard: an empty or non-overlapping id set made
`expected_collections` empty inside `cleanup_orphaned_collections`, so every
collection became an orphan, and the per-candidate `case_exists` re-check
reads the same scoped repository and would answer "no" too. Both jobs now call
`faultmaven.jobs.reference_set.assess_reference_set`, report the same
`reference_set_disjoint` reason, and take the same
`--allow-disjoint-reference-set` acknowledgment. `case_cleanup` has no
dry-run mode, so for it every run is a live one. Its missing-dependency exits
were also `skipped` (exit 0) and are now `failed`, for the same reason the
storage sweep's are.

**Tenant scope: `cross_tenant`.** A storage key carries no tenant the backend
enforces, so "unreferenced" is only decidable against the `storage_ref` set of
ALL organizations. Under `TENANT_PROVIDER=multi` this job runs only on the
audited maintenance path (`--cross-tenant-maintenance` + the
`faultmaven_maintenance` BYPASSRLS role) — see [Tenant Scope](#tenant-scope-multi-tenant--cloud)
below. In single-tenant deployments the scope is a runtime no-op and the flag
is refused.

**Run-summary counters.** Beyond `found`/`deleted`, each run reports
`skipped_db_referenced` (files the cross-check saved — non-zero means sidecar
drift is live) and an `authority:` block with `referenced_refs`,
`referenced_by_db` and `unreferenced_by_db`. The last two classify every
candidate against the database regardless of which branch it lands in, so the
referenced fraction of the stored corpus is a standing nightly report rather
than a one-off probe.

**Execution:**
```bash
# Manual execution — settings decide dry-run and TTL
python -m faultmaven.jobs.run storage_cleanup

# With debug logging (what the deployed CronJob passes)
python -m faultmaven.jobs.run storage_cleanup --verbose

# Per-invocation overrides (this run only)
python -m faultmaven.jobs.run storage_cleanup --dry-run
python -m faultmaven.jobs.run storage_cleanup --no-dry-run
python -m faultmaven.jobs.run storage_cleanup --ttl-hours 72
```

The runner's flags are the positional job name plus `--list`, `--verbose`/`-v`,
`--organization-id` and `--cross-tenant-maintenance`, which apply to whatever
job is named, plus two that belong to **this job only**: `--dry-run` /
`--no-dry-run` and `--ttl-hours` (`faultmaven/jobs/run.py`, #923). Passing
either to another job is refused rather than silently ignored. The same two
behaviours are configured deployment-wide by environment variable
(`faultmaven/config/settings.py`, `EvidenceStorageSettings`):

| Variable | Default | Effect | Per-run override |
|----------|---------|--------|------------------|
| `ORPHAN_CLEANUP_ENABLED` | `false` | Must be `true` before the job will delete anything | none — deliberately |
| `ORPHAN_CLEANUP_DRY_RUN` | `true` | Logs `[DRY RUN] would delete …` instead of deleting | `--dry-run` / `--no-dry-run` |
| `ORPHAN_FILE_TTL_HOURS` | `24` (min 1, max 720) | Age threshold; younger files are never deleted | `--ttl-hours` (same range; out-of-range exits 2) |

**Omitting a flag is not the same as passing the setting's current value.** An
omitted flag means "defer to settings", so the deployed `storage_cleanup
--verbose` behaves exactly as it did before these flags existed.

**`--no-dry-run` is a lever, not an enabler.** The gate in `run()` is
`ORPHAN_CLEANUP_ENABLED=true` **or** an effective dry-run (the flag if given,
else `ORPHAN_CLEANUP_DRY_RUN`); `--no-dry-run`
satisfies neither while cleanup is disabled, so the run returns
`status="skipped"` and touches nothing. Enabling reclamation is a config
change, and no CLI invocation substitutes for it.

**The M1 canary protocol needs no flag, because dry-run is the default
posture.** With both defaults in place the job enumerates and logs only. Run it
that way, read the `[DRY RUN] would delete` lines, then set
`ORPHAN_CLEANUP_ENABLED=true` and `ORPHAN_CLEANUP_DRY_RUN=false`. `--dry-run`
covers the case the defaults do not: forcing a single dry-run pass on a
deployment that has already gone live, without editing the CronJob's
environment for that run.

> **"Clean for 48h" is not the criterion — `found ≥ 1` is.** A sweep that
> reports `found=0` every night has not rehearsed deletion; it has only shown
> that nothing errored. On-prem ran three consecutive nights at
> `scanned=119, found=0, deleted=0, errors=0`, which satisfies the letter of a
> 48-hour clean run while the branch that decides *what to delete* never
> executed. Before flipping `ORPHAN_CLEANUP_DRY_RUN=false`, seed one known
> orphan (store a file, leave it unlinked, age its sidecar past the TTL) and
> confirm a dry run reports `found=1` against an object you can identify. That
> watches the selection path while deletion is still inert.

**Schedule:** Daily at 3:00 AM UTC. Deliberately **after** case-cleanup at
2:00 AM: a case deleted by that sweep has had its files unlinked by the time
this one runs, so the two do not race over the same evidence.

**Configuration:**

Cron:

```cron
0 3 * * * cd /app && python -m faultmaven.jobs.run storage_cleanup
```

Kubernetes CronJob: see [Kubernetes CronJob Configuration](#kubernetes-cronjob-configuration)
below — that section carries the single annotated illustration of the deployed
manifest. It is not repeated here, so there is only one copy to keep true.

**Metrics:**

Declared in `faultmaven/infrastructure/observability/evidence_metrics.py` and emitted by the job
(canonical reference: [`docs/operations/monitoring/evidence-metrics.md`](monitoring/evidence-metrics.md)):

- `faultmaven_evidence_orphan_files_found_total` (counter)
- `faultmaven_evidence_orphan_files_deleted_total` (counter)

There is no per-file deletion-failure counter; failures are logged
(`Failed to delete orphan …`) but not currently emitted as a metric.

> **⚠ These two counters are not scrapable from a CronJob run.** They are
> incremented inside the short-lived `python -m faultmaven.jobs.run` process,
> which starts no HTTP exporter and pushes to no Pushgateway. The Prometheus
> `/metrics` endpoint is mounted by `faultmaven/main.py` on the FastAPI app
> only, and only when `METRICS_EXPORTER=prometheus_http` — the CronJob never
> builds that app. So the counters rise and die with the pod, and any alert
> expression over them **cannot fire from the scheduled sweep**. Detect orphan
> problems from the job's logs instead (below). Making the counters alertable
> would take either a Pushgateway (nothing pushes to one) or moving the sweep
> into a scraped long-lived process.

**Detection that does work (log-based):**

Every run ends with one summary line at INFO, whatever the outcome:

```text
Storage cleanup DRY RUN — scanned=N, found=N, deleted=N,
skipped_db_referenced=N, skipped_linked=N, skipped_within_ttl=N,
skipped_no_sidecar=N, stray_sidecars=N, errors=N | authority:
referenced_refs_count=N, referenced_by_db=N, unreferenced_by_db=N
```

Alert on these lines via the log pipeline (Loki queries below):

| Signal | Level | Meaning |
|--------|-------|---------|
| `found=` high in the summary line | INFO | Systematic link/store failure upstream |
| `skipped_db_referenced=` non-zero | INFO (+ a WARNING per file) | **The cross-check saved a live file.** Sidecar drift is happening — the pre-#1232 sweep would have deleted referenced evidence here. Investigate the `mark_linked` path |
| `Sidecar drift: … NOT deleting` | WARNING | The same event, naming the object. A log line names a stored object by its key up to the generated id (`<enterprise>/<case>/<date>/<12 hex>`), never by the uploaded file's name (#3614): list the store by that prefix to find it |
| `referenced_by_db=0` with `scanned` non-zero | INFO | The authority is answering, but references nothing it enumerated — on a live deployment this usually means an RLS-scoped view, not the truth. (A total zero refuses the run outright; this is the partial case, which cannot be distinguished automatically) |
| `Storage cleanup REFUSED: …` | ERROR | Zero referenced refs beside live candidates — nothing deleted, exit 1 |
| `Failed to delete orphan …` | ERROR | Storage backend rejecting deletes |
| `Unreadable sidecar for … — skipping` | WARNING | Corrupt or unreachable sidecar |
| `sidecar(s) have no corresponding file` | WARNING | Stray sidecars nothing will ever sweep |
| No summary line at all for a scheduled run | — | Job never reached the sweep (see boot gates) |

The two refusals also exit **non-zero**, so on Kubernetes they surface without
the log pipeline at all: the Job fails and `FaultMavenCronJobRunFailed` fires.
That is the only sweep signal today that reaches alerting without a log query.

[`docs/operations/monitoring/evidence-metrics.md`](monitoring/evidence-metrics.md)
remains the canonical home for the metric and alert *definitions*; its
`evidence_orphan_file_rate_high` rule is subject to the same scrape gap
described above, so treat it as the intended rule rather than a live one.

**Expected Behavior:**
- Typical run: 0-5 orphaned files (transient failures)
- Normal orphaned rate: <1% of total uploads
- High orphaned rate (>10 files): Investigate LLM timeout/DB failure rates

---

### 1b. KB Authored-Orphan Sweep (`kb_seed` and the KB bootstrap, #1982)

**Purpose:** Find authored KB vectors whose `knowledge_items` row is gone and,
once an operator arms it, delete them. No writer deletes vectors in-process
(#2397) but a content update's or pack replacement's delete of the generation it
replaced, once its commit has landed (#2388), and a document delete's own (#3566):
a failed ingest, or a write that raced a delete, leaves them. No KB door serves a chunk whose
row is gone, so they are inert garbage until this sweep, once armed, removes them. The sweep runs inside every KB
bootstrap pass: at web startup under a single-tenant provider, and in `kb_seed`,
which is the only path under `TENANT_PROVIDER=multi`, where CD runs it after
every deploy. Design: [ingestion step 6](../architecture/knowledge-and-ai/kb-ingestion-architecture.md#algorithm).

**Report-only unless armed.** The gate is `storage_cleanup`'s, exactly:

| `KB_ORPHAN_SWEEP_ENABLED` | effective dry run | what the sweep does |
|---|---|---|
| `false` (default) | `true` (default) | reports what an armed run would delete; deletes nothing |
| `true` | `true` | the same |
| `true` | `false` | **deletes** |
| `false` | `false` | off (nothing listed) |

The effective dry run is `kb_seed --dry-run` / `--no-dry-run` when given, else
`KB_ORPHAN_SWEEP_DRY_RUN`. For `kb_seed` the flag governs only its sweeps (this
one, the incomplete-ingest sweep and the generation sweep, each against its own
settings): seeding always runs. `--no-dry-run` asks for deletion but cannot grant it.

> **⛔ Hard precondition for arming: one ChromaDB per database.** The
> `faultmaven_kb` collection is not deployment-scoped. If two databases (a
> staging and a production namespace, or a restore beside the original) share
> one ChromaDB, each sees the other's chunks:
> - chunks stamped with the Standalone enterprise, which every database has;
> - chunks stamped with an enterprise it does not list, or none.
>
> It cannot see the other database's rows, so the other database's **live**
> documents read as orphans. Neither the reference-set check nor the cap can
> tell them apart. Measured: database A's armed run deleted 10 of B's live
> chunks. A report-only run is harmless there, and its would-delete list is how
> you notice.

**What an armed run deletes, and what it never does.** An armed run deletes an
authored chunk only when all of these hold:
- it is stamped with an enterprise from `enterprises`;
- its parent has **no row in any enterprise**;
- the row read is proven complete by **both** guards:
  - `NOT row_security_active('knowledge_items')`;
  - the read runs under `SET LOCAL row_security = off`, so a policy-filtered
    read errors instead of filtering;
- that enterprise passes the reference-set check;
- the run's total is within `KB_REPAIR_MAX_ROWS`, all or nothing.

The guards hold under the maintenance role, the table owner and a superuser,
and never under the app role. It never deletes built-ins, never deletes a SQL
row, and never deletes a mis-stamped chunk of a live document.

**Canary protocol (before arming).**
1. Run on the defaults, so the sweep is report-only. Read the counts on the
   `BootstrapResult(...)` line and the per-enterprise
   `would_delete_documents` in the `kb_seed` result.
2. Confirm the database has its own ChromaDB.
3. Watch the selection path the way storage cleanup's canary does: a run that
   reports `authored_orphans_would_delete=0` has rehearsed nothing. On a
   non-production install:
   - author TWO throwaway personal runbooks in the same enterprise;
   - delete only one of their `knowledge_items` rows, as the table owner,
     leaving its vectors;
   - confirm the next report lists that id under its enterprise. With only one
     authored runbook in the enterprise, deleting its row leaves no overlap for
     the reference-set check, so the enterprise reads `disjoint` and its
     orphan is not listed (nothing is deleted either way).
4. Then set `KB_ORPHAN_SWEEP_ENABLED=true` and `KB_ORPHAN_SWEEP_DRY_RUN=false`.
   For a single run, keep the settings and pass `kb_seed --no-dry-run` with
   `KB_ORPHAN_SWEEP_ENABLED=true`.

**Disjoint enterprises are acknowledged one at a time.** An enterprise none of
whose authored vectors has a row is skipped, and counted as
`authored_orphans_disjoint`. That shape is also what a partial read, a
keyspace change or a shared ChromaDB produces. The seeding still completes and
the other enterprises are still swept. After a report-only run has listed that
enterprise's documents and you have confirmed they were all deleted, run:

```bash
python -m faultmaven.jobs.run kb_seed --cross-tenant-maintenance \
  --no-dry-run --allow-disjoint-enterprise <enterprise_id>
```

Under single-tenant, drop `--cross-tenant-maintenance`. Repeat the flag for
each enterprise. `unattributed` names the bucket of chunks whose stamp names no
listed enterprise. `kb_seed` refuses `--allow-disjoint-reference-set`: one flag
acknowledging every bucket at once is how a shared-ChromaDB probe lost another
database's chunks.

**Signals.** These sit on the `BootstrapResult(...)` line, which CD keeps, and
in the `kb_seed` result's `authored_orphans`.

| Key | Meaning |
|-----|---------|
| `authored_orphans_mode` | `report_only` (default), `armed` or `off` |
| `authored_orphans_would_delete` | documents an armed run deletes, given this run's decisions |
| `authored_orphans_deleted` | documents whose chunks this run deleted (armed only) |
| `authored_orphans_unproven` | documents left unclassified: the row read is filtered by RLS. Expected under the app role (single-tenant PostgreSQL); a pass as the owner or under the maintenance role classifies them |
| `authored_orphans_disjoint` | documents in an enterprise none of whose authored vectors has a row (WARNING names it) |
| `authored_orphans_capped` | above `KB_REPAIR_MAX_ROWS` in total; nothing deleted (ERROR) |
| `authored_orphans_misstamped` | documents with chunks stamped one enterprise while the document lives in another; kept (WARNING) |
| `authored_orphans_unremoved` | a delete raised; retried next pass. Not `…failed`: CD's gate reads the line's last `failed=` |

The job's status stays `completed` for every sweep outcome. The seeding
succeeded, and these counts are the report.

**The incomplete-ingest sweep (#2394)** runs in the same pass. It removes a
`knowledge_items` row whose authored ingest never completed (no reader lists
it and the repair never re-embeds it, but its chunks stay retrievable until it
goes), with its vectors, once the row is older than
`KB_INCOMPLETE_INGEST_MAX_AGE_HOURS` (default 24). The web startup deletes. In
`kb_seed` the gate above applies with its own settings,
`KB_INCOMPLETE_INGEST_SWEEP_ENABLED` (default `false`) and
`KB_INCOMPLETE_INGEST_SWEEP_DRY_RUN` (default `true`), and the same
`--dry-run` / `--no-dry-run`. Under the maintenance role it deletes through
the role's `DELETE ON knowledge_items` grant and issues no UPDATE. It runs
first in the pass, before the pack is loaded. It rides the
`BootstrapResult(...)` line as `incomplete_ingests_mode` / `_would_delete` /
`_deleted` / `_unremoved` / `_spared` (rows that completed or went since the
read) / `_skipped` (`disabled`, `no_vector_store` or `error` when it did not
run), and the `kb_seed` result as `incomplete_ingests` (with
`would_delete_documents`). Design:
[ingestion step 6](../architecture/knowledge-and-ai/kb-ingestion-architecture.md#algorithm).

**The generation sweep (#2388)** runs in the same pass, right after it. It
removes KB chunks of a generation no row serves, once older than
`KB_INCOMPLETE_INGEST_MAX_AGE_HOURS`: what a content update's or pack
replacement's own delete of the replaced generation did not remove (that delete
is best effort), a failed write's chunks, and every chunk written before
migration 022. The standalone web startup deletes on a local ChromaDB
(`PersistentClient`) and only reports under an external `CHROMADB_URL`. In
`kb_seed` the gate above applies with its own settings,
`KB_GENERATION_SWEEP_ENABLED` (default `false`) and `KB_GENERATION_SWEEP_DRY_RUN`
(default `true`), and the same `--dry-run` / `--no-dry-run`; arming the
incomplete-ingest sweep does not arm it. **The same hard precondition as the
authored-orphan sweep applies: one ChromaDB per database** (another database's
built-ins carry other generations under the same ids). It rides the
`BootstrapResult(...)` line as `generation_sweep_mode` / `_would_delete` /
`_deleted` / `_unremoved` / `_skipped` (chunks), and the `kb_seed` result as
`generation_sweep`.

### 1c. KB Vector Enterprise Backfill (`kb_vector_enterprise_backfill`, #1777)

**Purpose:** Stamp every KB chunk whose parent has a `knowledge_items` row with
that row's `enterprise_id`. Chunks written before #1780 carry no stamp, or a
stamp that disagrees with their row. The job changes no read path. It lists
chunks ids-only, once per enterprise stamp and once for chunks no enterprise's
stamp names, then reads the rows with the sweep's proof (§1b). It rewrites the
stamp with a metadata merge, one document at a time, and only on chunks that
still carried the stamp they were listed under at an id-only read just before
the write. Chunks whose parent has no row are never written.

**What it means for reads (#1775):** every KB read conjuncts `enterprise_id`
onto each arm of its scope, so a chunk with a wrong stamp is hidden from its own
tenant, and this job's `mismatched: 0` is what rules that out. A chunk written
before #1780 also predates revision 022 (#2388): it carries no
`vector_generation`, and admission never serves it. Restamping it changes
nothing for reads. A Standalone install holding such chunks needs no run of this
job to serve its rows: the KB bootstrap's repair (re-embedding an unserved row)
and the pack re-ingest write fresh chunks that carry both.

**A dry run unless `--no-dry-run`.** Run the dry run first and read the counts:

```bash
python -m faultmaven.jobs.run kb_vector_enterprise_backfill
python -m faultmaven.jobs.run kb_vector_enterprise_backfill --no-dry-run
```

**Standalone (in-process ChromaDB):** stop the API first (`./faultmaven.sh stop` or
`./scripts/faultmaven-dev.sh stop`) and start it again after the run. The job
opens its own `PersistentClient` on the vector store the running API holds,
and ChromaDB does not support two processes on one persistent directory. In
the Docker setup, run it in the API's image with the same `./data` mount:
`docker compose run --rm api python -m faultmaven.jobs.run kb_vector_enterprise_backfill`
(stop the `api` service first).

**Multi-tenant (`TENANT_PROVIDER=multi`):** add `--cross-tenant-maintenance`
and run it as the maintenance role, as a one-off Job (see
[One-off operator run](#one-off-operator-run)). That Job's pod needs ChromaDB
reach, which the cluster's network policy grants only to named workloads: set
`app.kubernetes.io/name: faultmaven-kb-vector-backfill` on its pod template,
the identity `allow-chromadb-auth-proxy-ingress` admits for this job (infra#509;
see the ChromaDB note under
[Sourcing the maintenance DSN](#sourcing-the-maintenance-dsn)). Do not borrow
another workload's label.

A row read that is not proven unfiltered writes nothing and fails the run.

| Key | Meaning |
|-----|---------|
| `status` | `completed`; `failed` (exit 1) when the row read is not proven or a write raised, and with `error` set on any other error (a listing error); `skipped` with `reason` (`no_vector_store`, `no_enterprises`) when nothing was examined, and then every count is `null`. A ChromaDB unreachable at start fails the runner before the job runs: exit code 1, and no result. |
| `dry_run` | `true` unless `--no-dry-run` was passed |
| `proven` | the row read was proven unfiltered; `false` fails the run (`reason` says why) |
| `items` | `knowledge_items` rows read |
| `chunks` | listed chunks whose parent has a row |
| `already_correct` | of those, chunks already stamped with their row's enterprise |
| `unstamped` | of those, chunks with no enterprise's stamp, before the run. Includes a stamp no enterprise holds: an id-only listing cannot tell it from a missing key |
| `mismatched` | of those, chunks stamped with another enterprise, before the run |
| `stamped` / `corrected` | `unstamped` / `mismatched` chunks that carry their row's enterprise after this run's writes, read back from the store; `0` on a dry run |
| `unattributable` | chunks with no enterprise's stamp whose parent has no row; never written (see below) |
| `failed` | chunks of documents whose write raised; some of them may have landed. The run exits 1, and the next run counts them again |

Every count except `items` is in chunks.

**The check:** after the real run, a dry run reports
`status: completed`, `proven: true`, `chunks > 0`, `already_correct == chunks`,
`unstamped: 0` and `mismatched: 0`. It was #1775's gate: it is what says no
chunk with a row carries another enterprise's stamp, which would hide it from
its own tenant.

**Reaching `unattributable: 0`** (the check above does not require it). After
the backfill, the §1b sweep's `unattributed` bucket holds only orphans, so the
sweep finds it disjoint and skips it. An armed `kb_seed` deletes those chunks
only when run with `--allow-disjoint-enterprise unattributed`, and only while
the run's total stays within `KB_REPAIR_MAX_ROWS`. Chunks of a built-in
(`kb_<12 hex>`) parent with no row are not the sweep's: the KB bootstrap's
reconcile removes them, at web startup (single-tenant) or in `kb_seed`.

### 1d. Case Archiving (`fm-archive-cases`, #3576)

**Purpose:** Remove what an undo left, archive the finished cases whose 90 days
have passed, trim those archived 60 days ago, and check the archives there are.
Hosted service only
(`DEPLOYMENT_MODE=cloud`). What a run does:
[Case Archiving](../architecture/data-and-storage/case-archiving.md#the-job).
Nothing in this repository schedules it.

**How to run it:** once a day, with the API's image, settings and database role.
It is a command, not a job of `faultmaven.jobs.run`, and needs no maintenance
role: it goes through the enterprises one at a time under row security, and refuses
a role that row security does not bind.

| Switch | Effect |
|--------|--------|
| `CASE_ARCHIVING_START_DATE` | No case is archived before this day, or without it. Nothing is trimmed then either. The clean-up after an undo, the checks and, with `--trim`, the clearing of trimmed cases run all the same |
| `--limit`, `--minutes` | At most so many cases archived (300), and none begun after so many minutes (30) |
| `--trim` | Remove the live data of each case archived 60 days ago that is equal to its archive. Without it, such a case is only named |
| `--case`, `--accept-missing-uploads` | By hand: one case alone, and also when its uploads are lost |

| Exit | Meaning |
|------|---------|
| 0 | The run ended. Due or archived cases in use, or left by a limit, wait for the next one |
| 1 | It refused to run, a store failed, a signal ended it, or something needs you: a case that was refused or failed, one more than 14 days late, an archive that was not good or was not checked for 7 days, a store that was not cleared of a trimmed case, what an undo left that was not removed, also because the case was in use or the time had ended. The output names the cases, except when a signal ended the run. When a store ended it, the output says so first, its counts are of what the run had seen until then, and it does not name the cases that still wait |
| 2 | Wrong arguments |

> **A deployment has to alert on the time of the last successful run**, and not
> only on a run that failed. A run that never started has no exit code and prints
> nothing, and neither the API nor `GET /admin/config/status` shows that it is
> missing. Alert when the last run that exited 0 is more than two days old.

**The order of switching it on:**

1. The mark, the job, the undo and the trim are released, and the API contract no
   longer says that no case is archived.
2. Released clients know `CASE_ARCHIVED` and `CASE_ARCHIVE_IN_PROGRESS` and show an
   archived case, and the published privacy text agrees with what is kept.
3. `fm-finish-deletes` ([Case deletion](./case-deletion.md#the-order-of-a-delete-3566))
   and this job are scheduled, and the alert was seen firing. Without the first, an
   archive that lands after a case's delete stays. The storage keeps no old versions
   of removed objects.
4. A rehearsal: mark a case, undo it (`fm-undo-case-archiving`), mark it again.
5. The start date, at least 14 days ahead, so that every case shows its notice first.
6. The trim, last: after runs that only reported what it would do and found no
   difference, and with every backup kept for less than 60 days.

---

### 2. Retry Queue Monitoring (Future)

**Purpose:** Monitor retry queue depth and success rates

**Implementation:** TBD - depends on job queue backend (Celery, Redis Queue, APScheduler)

**Schedule:** Every 5 minutes (monitoring only)

**Metrics to Track:**
- `evidence.retry_queue_depth` (gauge)
- `evidence.retry_queue_age_max` (gauge) - Oldest job in queue
- `evidence.retry_processing_time` (histogram)

**Alerts:**
- Queue depth >100: Warning (retries backing up)
- Oldest job >1 hour: Warning (retries stalled)

---

### 3. Metrics Aggregation (Optional)

**Purpose:** Pre-calculate metrics for dashboards (if using Prometheus)

**Implementation:** N/A - Prometheus handles this automatically

**Alternative (if not using Prometheus):**
- Calculate hourly/daily aggregates
- Store in TimeSeries database (InfluxDB, TimescaleDB)
- Schedule: Hourly

---

## Tenant Scope (Multi-Tenant / Cloud)

The CLI runner (`faultmaven.jobs.run`) enforces a declared tenant scope per job
(ADR-010 P3). Each job module declares `JOB_TENANT_SCOPE`:

| Scope | Meaning | Under `TENANT_PROVIDER=multi` |
|-------|---------|-------------------------------|
| `tenant_neutral` | No tenanted DB access | Runs as-is |
| `org` | Operates on one organization's rows | Requires explicit `--organization-id`; the runner binds it to the tenant context so all DB access is RLS-scoped to that org |
| `cross_tenant` | Touches all organizations' data (e.g. `case_cleanup`, which diffs the DB case-id set against non-partitioned ChromaDB collections; `storage_cleanup`, which diffs the DB `uploaded_files.storage_ref` set against stored objects whose keys carry no tenant the backend enforces, #1232; `kb_seed`, which writes the org-free global KB tier served to every tenant, #770, and classifies — and, once armed, deletes — every enterprise's authored KB vectors whose row is gone, #1982) | **Refused by default** — RLS scopes every DB transaction to the single org bound in the tenant context; a partial view would delete other tenants' data. Runs ONLY on the audited maintenance path below |

The runner also runs the same boot gates as the API lifespan: the deployment
coherence gate, and (under multi) the RLS role guard — a CronJob with a
misprovisioned RLS-exempt DB role refuses to run. The in-process scheduler
(`RUN_SCHEDULER=true`) likewise refuses to start the case-cleanup task under
multi (it runs inside the API process, which holds app-role credentials).
Single-tenant (standalone) behavior is unchanged.

### Audited maintenance path (cross-tenant jobs under multi)

A `cross_tenant` job runs under multi only when **both** of these hold:

1. The invocation passes `--cross-tenant-maintenance` — the operator's (or the
   CronJob manifest's) explicit acknowledgment.
2. The process connects as the **dedicated maintenance DB role**
   (`faultmaven_maintenance`, provisioned by `faultmaven-enterprise-infra`):
   `BYPASSRLS` + non-superuser + non-owner, SELECT-only grants plus a single
   explicit write surface — `INSERT, DELETE ON knowledge_items` for `kb_seed`
   (#770). `kb_seed`'s authored-orphan sweep (#1982) writes no SQL: it reads
   `enterprises` and `knowledge_items` and, once armed, deletes only ChromaDB
   vectors, because this role's read is proven unfiltered (both guards: see
   [1b](#1b-kb-authored-orphan-sweep-kb_seed-and-the-kb-bootstrap-1982)).
   The runner probe-verifies the role and refuses anything else —
   including the regular app role, whose RLS-scoped *partial* view is exactly
   the delete-other-tenants hazard.

#### Sourcing the maintenance DSN

> **Prerequisite — the `MAINTENANCE_DATABASE_URL` *key*, not the Secret.** The
> infra#123 split has landed (infra PR #153), and
> `scripts/apps/bootstrap-faultmaven-secrets.sh` in `faultmaven-enterprise-infra`
> now creates `faultmaven-db-privileged` **unconditionally** — it always carries
> `MIGRATION_DATABASE_URL`. What is conditional is the maintenance key: the
> script adds `MAINTENANCE_DATABASE_URL` only when
> `faultmaven-postgresql-credentials` already holds a `maintenance-password`,
> which `scripts/apps/provision-maintenance-role.sh` is what writes. So the
> Secret existing proves nothing; check for the key:
>
> ```bash
> kubectl -n faultmaven get secret faultmaven-db-privileged \
>   -o jsonpath='{.data.MAINTENANCE_DATABASE_URL}'
> ```
>
> Empty output means the maintenance role has not been provisioned. The only
> DB DSN then usable is `faultmaven-secrets` / `DATABASE_URL`, the limited app
> role — the one the runner's role probe refuses for cross-tenant work. See
> [If the maintenance role has not been provisioned yet](#one-off-operator-run)
> below for the two scripts, in order.

The maintenance DSN lives in the **`faultmaven-db-privileged`** Secret, under the
key `MAINTENANCE_DATABASE_URL`. That Secret is deliberately mounted by *nothing*
via `envFrom` (infra#123): it also carries the owner/migrator DSN, and `envFrom`
is blanket — it would put both RLS-defeating credentials into the environment of
every container that mounted it. **It is therefore NOT present as an environment
variable in the API pod**, so a stale `DATABASE_URL="$MAINTENANCE_DATABASE_URL"`
expands to the empty string.

An empty `DATABASE_URL` fails closed, before any database engine is built: the
runner (`faultmaven/jobs/run.py`) runs the same boot gates as the API lifespan
*ahead of* container initialization. Under `DEPLOYMENT_MODE=cloud` the deployment
coherence gate names the variable directly and exits 1:

```text
CRITICAL - Refusing to run job: deployment configuration is incoherent
Error: DEPLOYMENT_MODE=cloud is incoherent with the running configuration:
  - DATABASE_URL must be PostgreSQL for cloud (got a non-postgresql URL — likely the SQLite default). SQLite is single-writer and standalone-only.
```

There is no silent SQLite fallback and no connection attempt. The diagnosis is
already top-level, so no wrapper script is needed to interpret it.

Consume the DSN with a key-scoped `secretKeyRef`, the same way the schema-migration
Job consumes `MIGRATION_DATABASE_URL`. In a Job or CronJob spec:

```yaml
      containers:
        - name: kb-seed
          image: ghcr.io/faultmaven/faultmaven:<pinned-sha>
          command: ["python", "-m", "faultmaven.jobs.run", "kb_seed", "--cross-tenant-maintenance"]
          env:
            # env[0]/env[1] = PROFILE/ENVIRONMENT, in that order, matching every
            # deployed CronJob (base/cronjobs/*.yaml). Neither key is in
            # faultmaven-config, so envFrom does not supply them.
            - name: PROFILE
              value: "enterprise"
            - name: ENVIRONMENT
              value: "production"

            # The vector-store selector, at its default. Sessions and cases
            # have no selector: they use the Redis that REDIS_URL/REDIS_HOST
            # names and the database that DATABASE_URL names (#2269).
            - name: VECTOR_STORAGE_TYPE
              value: "chromadb"

            # The BYPASSRLS maintenance role, read key-by-key. Deliberately NOT
            # `optional: true`: a missing Secret or key must fail the pod with
            # CreateContainerConfigError rather than silently leaving the job on
            # whatever DATABASE_URL the envFrom Secret supplies (the LIMITED app
            # role, whose partial RLS-scoped view is the delete-other-tenants
            # hazard the runner's role probe exists to refuse).
            - name: DATABASE_URL
              valueFrom:
                secretKeyRef:
                  name: faultmaven-db-privileged
                  key: MAINTENANCE_DATABASE_URL
          envFrom:
            - configMapRef:
                name: faultmaven-config
            - secretRef:
                name: faultmaven-secrets
                optional: true
```

> **A Job reaches ChromaDB by its pod's name label.** ChromaDB is reached
> through the auth proxy: `allow-chromadb-ingress` admits port 8000 only from
> the auth-proxy pods, and `allow-chromadb-auth-proxy-ingress` admits the proxy
> only from five first-party workloads, by `app.kubernetes.io/name` —
> `faultmaven-api`, `faultmaven-case-cleanup`, `faultmaven-kb-seed` (infra#150),
> `faultmaven-storage-cleanup` (infra#212) and `faultmaven-kb-vector-backfill`
> (infra#509). The name-scoping is deliberate (GHSA-f4j7-r4q5-qw2c blast-radius
> minimisation, infra#138; [vulnerability-exceptions.md](security/vulnerability-exceptions.md)
> states the containment). Under `TENANT_PROVIDER=multi` the web-startup KB
> bootstrap is skipped, so a `kb_seed` Job is the *only* global-KB seeding path:
> set `app.kubernetes.io/name: faultmaven-kb-seed` on its pod template, and it
> reaches ChromaDB through the proxy under that policy. Do not borrow
> `faultmaven-case-cleanup`'s name label instead — that label means a different
> workload, and the deliberate narrowness is the point.

#### One-off operator run

**Where this runs:** a workstation with `kubectl` and a kubecontext for the
cluster. Every command below is `kubectl` only.

**Not from inside the API pod.** The application image is `python:3.11-slim` plus
build tooling — it carries no `kubectl` — and the API pod's ServiceAccount has no
Secret-read RBAC, so reading the DSN from in-pod is not possible either. The
maintenance credential is never in that pod by design (that is the whole point of
infra#123); the way to use it is to start a pod that mounts it.

**Do not derive the Job from the scheduled CronJob.** `kubectl create job
--from=cronjob/faultmaven-case-cleanup` looks like the shortcut, but that CronJob
takes its DSN from the `faultmaven-secrets` `envFrom` mount — the limited app role
— and its `command` carries no `--cross-tenant-maintenance`. The derived Job would
be refused by the runner's role probe. Create the Job explicitly instead.

**Read this before you run it — two labels, two different jobs.** `part-of:
faultmaven` is what `allow-postgresql-primary-ingress` and
`allow-minio-ingress` admit, so it *is* load-bearing for the database and object
store. It is **not** what admits anything to ChromaDB: the vector store is
reached through the auth proxy, and `allow-chromadb-auth-proxy-ingress` is
name-scoped to the five `app.kubernetes.io/name` values in the ChromaDB note
above and nothing else, on purpose (GHSA-f4j7-r4q5-qw2c, infra#138). This matters because `case_cleanup` diffs the
DB case-id set against ChromaDB collections and `kb_seed` writes chunks there —
a Job that cannot reach the vector store cannot do either job.

- **`case_cleanup`:** set `app.kubernetes.io/name: faultmaven-case-cleanup` on
  the **pod template** (done below). That is the identity the policy already
  admits for exactly this workload — same image, same code path, same ChromaDB
  operations as the scheduled CronJob — so net exposure is unchanged. Without
  it the sweep reads Postgres fine and is firewalled from the collections it is
  supposed to reconcile: a half-completed cross-tenant sweep.
- **`kb_seed`:** set `app.kubernetes.io/name: faultmaven-kb-seed` on the pod
  template, its own admitted identity (infra#150). Borrowing case-cleanup's
  name label would misrepresent a different workload.

```bash
kubectl -n faultmaven create -f - <<'EOF'
apiVersion: batch/v1
kind: Job
metadata:
  generateName: faultmaven-case-cleanup-maint-
  labels:
    app.kubernetes.io/part-of: faultmaven
    app.kubernetes.io/component: maintenance
spec:
  # A partially-completed cross-tenant sweep should be inspected, not retried.
  backoffLimit: 0
  ttlSecondsAfterFinished: 3600
  template:
    metadata:
      labels:
        # part-of=faultmaven is what allow-postgresql-primary-ingress and
        # allow-minio-ingress admit.
        app.kubernetes.io/part-of: faultmaven
        # name=faultmaven-case-cleanup is what allow-chromadb-auth-proxy-ingress
        # admits. part-of does NOT reach ChromaDB — that policy is name-scoped.
        # Drop this label and the sweep silently cannot see the collections it
        # diffs against. Correct ONLY for case_cleanup (kb_seed sets
        # faultmaven-kb-seed); see the note above.
        app.kubernetes.io/name: faultmaven-case-cleanup
        app.kubernetes.io/component: maintenance
    spec:
      restartPolicy: Never
      containers:
        - name: case-cleanup
          image: ghcr.io/faultmaven/faultmaven:<pinned-sha>
          command:
            - python
            - -m
            - faultmaven.jobs.run
            - case_cleanup
            - --cross-tenant-maintenance
            - --verbose
          env:
            # env[0]/env[1] = PROFILE/ENVIRONMENT, then the vector-store
            # selector at its default — copied from
            # base/cronjobs/case-cleanup.yaml. Sessions and cases have no
            # selector: they use the Redis that REDIS_URL/REDIS_HOST names and
            # the database that DATABASE_URL names (#2269).
            - name: PROFILE
              value: "enterprise"
            - name: ENVIRONMENT
              value: "production"
            - name: VECTOR_STORAGE_TYPE
              value: "chromadb"
            - name: DATABASE_URL
              valueFrom:
                secretKeyRef:
                  name: faultmaven-db-privileged
                  key: MAINTENANCE_DATABASE_URL
          envFrom:
            - configMapRef:
                name: faultmaven-config
            - secretRef:
                name: faultmaven-secrets
                optional: true
          # Same sizing as the scheduled CronJob (base/cronjobs/case-cleanup.yaml):
          # the jobs bootstrap loads the BGE-M3 model (~1.3Gi) during DI init.
          # Declaring no requests would make this pod BestEffort — first to be
          # evicted — and with backoffLimit: 0 an eviction mid-sweep leaves a
          # PARTIAL cross-tenant delete that is never retried.
          resources:
            requests:
              memory: "1Gi"
              cpu: "250m"
            limits:
              memory: "2Gi"
              cpu: "1000m"
EOF
```

To seed or refresh the platform KB pack instead (the multi-tenant replacement
for the single-tenant web-startup KB bootstrap, which is skipped under multi),
swap `case_cleanup` for `kb_seed`, and the pod's `app.kubernetes.io/name` label
for `faultmaven-kb-seed`: that is the identity `allow-chromadb-auth-proxy-ingress`
admits for it (the ChromaDB note above). Follow the run with:

```bash
kubectl -n faultmaven get jobs -l app.kubernetes.io/component=maintenance
kubectl -n faultmaven logs -l app.kubernetes.io/component=maintenance --tail=-1
```

**If the maintenance role has not been provisioned yet**, the Secret has no
`MAINTENANCE_DATABASE_URL` key, the kubelet cannot build the container, and the
pod sits in `CreateContainerConfigError` without ever starting — the loud, correct
failure (this is why the `secretKeyRef` is deliberately not `optional: true`). It
takes **both** of these, in order, in `faultmaven-enterprise-infra`:

```bash
./scripts/apps/provision-maintenance-role.sh    # creates the faultmaven_maintenance role
                                                # + the maintenance-password component key
./scripts/apps/bootstrap-faultmaven-secrets.sh  # derives MAINTENANCE_DATABASE_URL from that
                                                # password into faultmaven-db-privileged
```

`provision-maintenance-role.sh` on its own does **not** populate the Secret key —
it writes `maintenance-password` into `faultmaven-postgresql-credentials`, and the
bootstrap script is what turns that into the DSN. Running only the first script
leaves the Job failing exactly as before.

Every maintenance run emits a WARNING-level `AUDIT` log line (job, arguments,
posture), so cross-tenant sweeps are always attributable in the job logs; the
dedicated role also makes them attributable in PostgreSQL. The flag is
fail-closed everywhere it does not apply: on `org`/`tenant_neutral` jobs (the
maintenance role must never run tenant-scoped work) and in single-tenant
deployments (where it indicates a manifest copied from cloud). See
`docs/operations/rls-app-role.md` in `faultmaven-enterprise-infra` for role
provisioning.

---

## Cron Configuration

### Development (Local Machine)

Add to crontab:
```bash
# Edit crontab
crontab -e

# Add job (adjust path to your installation). 03:00 matches the deployed
# CronJob's schedule, which sits after case-cleanup's 02:00 sweep.
0 3 * * * cd /path/to/faultmaven && /path/to/.venv/bin/python -m faultmaven.jobs.run storage_cleanup >> /var/log/faultmaven/storage_cleanup.log 2>&1
```

### Production (systemd timers)

**Service Unit:** `/etc/systemd/system/faultmaven-storage-cleanup.service`
```ini
[Unit]
Description=FaultMaven Storage Cleanup Job
After=network.target

[Service]
Type=oneshot
User=faultmaven
WorkingDirectory=/opt/faultmaven
Environment=PYTHONPATH=/opt/faultmaven
ExecStart=/opt/faultmaven/.venv/bin/python -m faultmaven.jobs.run storage_cleanup
StandardOutput=journal
StandardError=journal
SyslogIdentifier=faultmaven-storage-cleanup
```

**Timer Unit:** `/etc/systemd/system/faultmaven-storage-cleanup.timer`
```ini
[Unit]
Description=FaultMaven Storage Cleanup Timer
Requires=faultmaven-storage-cleanup.service

[Timer]
OnCalendar=daily
# 03:00 to match the deployed CronJob (after case-cleanup at 02:00)
OnCalendar=03:00
Persistent=true

[Install]
WantedBy=timers.target
```

**Enable and Start:**
```bash
sudo systemctl daemon-reload
sudo systemctl enable faultmaven-storage-cleanup.timer
sudo systemctl start faultmaven-storage-cleanup.timer

# Check status
sudo systemctl status faultmaven-storage-cleanup.timer
sudo systemctl list-timers faultmaven-storage-cleanup.timer
```

---

## Kubernetes CronJob Configuration

**Deployed manifest:** `kubernetes/apps/faultmaven/base/cronjobs/storage-cleanup.yaml`
in the **`faultmaven-enterprise-infra`** repository — that file is authoritative.
The block below is an annotated illustration of it; label selectors and mount
names match, but check the real manifest before editing anything in-cluster.

```yaml
apiVersion: batch/v1
kind: CronJob
metadata:
  name: faultmaven-storage-cleanup
  namespace: faultmaven
  labels:
    app: faultmaven-storage-cleanup
    app.kubernetes.io/name: faultmaven-storage-cleanup
    app.kubernetes.io/component: cronjob
    app.kubernetes.io/part-of: faultmaven
spec:
  # 03:00 UTC, deliberately AFTER case-cleanup's 02:00 sweep: a case deleted
  # there is already unlinked when this runs, so the two do not race.
  schedule: "0 3 * * *"
  concurrencyPolicy: Forbid  # Don't run if previous job still running
  successfulJobsHistoryLimit: 3
  failedJobsHistoryLimit: 3
  jobTemplate:
    metadata:
      labels:
        app: faultmaven-storage-cleanup
        app.kubernetes.io/name: faultmaven-storage-cleanup
        app.kubernetes.io/component: cronjob
        app.kubernetes.io/part-of: faultmaven
    spec:
      backoffLimit: 2  # Retry up to 2 times on failure
      activeDeadlineSeconds: 1800  # 30 minute timeout
      template:
        metadata:
          labels:
            app: faultmaven-storage-cleanup
            app.kubernetes.io/name: faultmaven-storage-cleanup
            app.kubernetes.io/component: cronjob
            # part-of=faultmaven is load-bearing, not decorative: it is what
            # allow-minio-ingress and allow-postgresql-primary-ingress admit.
            # It does NOT admit the pod to ChromaDB — that policy is
            # name-scoped, and admits this pod by the name label above (infra#212).
            app.kubernetes.io/part-of: faultmaven
        spec:
          restartPolicy: OnFailure

          # No serviceAccountName: the job runs as the namespace `default`
          # ServiceAccount. It needs no Kubernetes API access — storage
          # credentials arrive as environment variables from the Secret below,
          # not from RBAC.

          containers:
          - name: storage-cleanup
            # The base pins `latest` + Always; the overlays repin the tag to
            # `sha-<commit>` via kustomize `images:`, so a deployed CronJob
            # shows a digest-pinned tag, not `latest`.
            image: ghcr.io/faultmaven/faultmaven:latest
            imagePullPolicy: Always

            command:
              - python
              - -m
              - faultmaven.jobs.run
              - storage_cleanup
              - --verbose

            env:
              # ORDER IS LOAD-BEARING: env[0]=PROFILE, env[1]=ENVIRONMENT. The
              # onprem and staging overlays patch
              # /spec/jobTemplate/spec/template/spec/containers/0/env/1/value
              # by JSON-pointer INDEX for every part-of=faultmaven CronJob.
              # Reorder or drop an entry and `kubectl apply -k overlays/onprem`
              # either fails or patches the wrong variable.
              - name: PROFILE
                value: "enterprise"
              - name: ENVIRONMENT
                value: "production"

            envFrom:
              # Everything else comes from the two application mounts, which is
              # the ONLY supported wiring — do not hand-roll `secretKeyRef`
              # entries per variable. `faultmaven-config` supplies the DB/Redis
              # hosts and the storage settings (STORAGE_BACKEND, S3_BUCKET_NAME,
              # S3_REGION, S3_ENDPOINT_URL, S3_KEY_PREFIX); `faultmaven-secrets`
              # supplies DATABASE_URL (the limited app role), REDIS_PASSWORD and
              # AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY. Both are created by
              # `scripts/apps/bootstrap-faultmaven-secrets.sh` in
              # `faultmaven-enterprise-infra`; that script is the authority on
              # the key names.
              - configMapRef:
                  name: faultmaven-config
              - secretRef:
                  name: faultmaven-secrets
                  optional: true

            # Sized for the jobs bootstrap, which currently loads the BGE-M3
            # model (~1.3Gi) during DI init (infra#131). Anything smaller is
            # OOMKilled before the sweep starts.
            resources:
              requests:
                memory: "1Gi"
                cpu: "250m"
              limits:
                memory: "2Gi"
                cpu: "1000m"
```

> **⚠ Under `TENANT_PROVIDER=multi` the base invocation above fails closed.**
> Since #1232 `storage_cleanup` declares `JOB_TENANT_SCOPE="cross_tenant"`, so
> the runner refuses it unless the run also carries `--cross-tenant-maintenance`
> and connects as the `faultmaven_maintenance` role. That is supplied by the
> overlay patch `overlays/onprem/storage-cleanup-maintenance.yaml`
> (`faultmaven-enterprise-infra`), the exact mirror of the case-cleanup patch
> beside it, and it must be applied **in the same change** as the image that
> carries the new scope — either ordering leaves the nightly job failing and
> `FaultMavenCronJobRunFailed` firing. Nothing is deleted in the failure window
> (both refusals are pre-sweep), but it is a page.

**Deploy:** the CronJobs are part of the `faultmaven` kustomize base and are
applied by the CD pipeline, not by hand. To apply from a workstation, run this
from a `faultmaven-enterprise-infra` checkout:

```bash
kubectl apply -k kubernetes/apps/faultmaven/overlays/staging   # or onprem / flip-rehearsal

# Check status
kubectl get cronjobs -n faultmaven
kubectl get jobs -n faultmaven

# View logs
kubectl logs -n faultmaven job/faultmaven-storage-cleanup-<timestamp>
```

---

## Docker Compose Configuration

For local development with Docker Compose:

**File to create:** `docker-compose.jobs.yml` — not shipped in this repository;
the committed compose files are `docker-compose.yml` plus the `*-build.yml`
layers. Create it yourself from the template below if you want a compose-driven
job runner.

```yaml
version: '3.8'

services:
  storage-cleanup:
    image: ghcr.io/faultmaven/faultmaven:latest
    command: python -m faultmaven.jobs.run storage_cleanup
    environment:
      - DATABASE_URL=${DATABASE_URL}
      - REDIS_URL=${REDIS_URL}
      - STORAGE_BACKEND=filesystem
    volumes:
      - ./data:/app/data
    depends_on:
      - redis
    restart: "no"  # Run once, don't restart

# Use external scheduler (cron, Windows Task Scheduler) to trigger:
# docker-compose -f docker-compose.jobs.yml up storage-cleanup
```

**Schedule with cron:**
```bash
0 3 * * * cd /path/to/faultmaven && docker-compose -f docker-compose.jobs.yml up storage-cleanup
```

---

## Monitoring and Alerting

### Prometheus Scrape Configuration

Example `prometheus.yml` — this repository ships no Prometheus configuration; the
deployed scrape config is owned by the monitoring stack in
`faultmaven-enterprise-infra`.

```yaml
global:
  scrape_interval: 30s
  evaluation_interval: 30s

rule_files:
  - "evidence_alerts.yml"

scrape_configs:
  # The API app is the only process that exposes /metrics, and only when
  # METRICS_EXPORTER=prometheus_http (set in the API Deployment). In-cluster it
  # listens on 8000; the local dev/compose port is 8090.
  - job_name: 'faultmaven'
    static_configs:
      - targets: ['faultmaven-api.faultmaven.svc.cluster.local:8000']
```

**This scrape target cannot see the CronJob counters.** The jobs run as separate
short-lived processes that expose no endpoint — see the metrics note under
[Storage Cleanup Job](#1-storage-cleanup-job). Only metrics emitted inside the
API process are scrapable.

### Alert Rules

Alert rules are defined in the infrastructure monitoring layer.

> **Canonical alert definitions:** [`docs/operations/monitoring/evidence-metrics.md`](monitoring/evidence-metrics.md).
> Metric *definitions* live in `faultmaven/infrastructure/observability/evidence_metrics.py`
> (Prometheus `Counter`/`Histogram` objects, all `faultmaven_`-prefixed); write
> alert expressions against the names it declares. Alert *rules* are not in this
> repository (there is no `evidence_alerts.yml` here) — they live in the
> Grafana/Prometheus config maintained by the infrastructure team.

### Grafana Dashboard

No dashboard JSON is shipped in this repository — there is no
`evidence_dashboard.json` to import. Build the dashboard in Grafana against the
metric names declared in `evidence_metrics.py`, or import one exported from an
existing environment.

**Panels worth having:**
- Evidence creation success rate
- LLM timeout/error rates
- DB insert failures
- Retry attempts and successes
- Permanent failures (critical)
- Category fallback (schema drift)
- Orphaned files
- Retry success percentage

---

## Alert Destinations

### Slack Integration

**Alertmanager Configuration:**

```yaml
route:
  group_by: ['alertname', 'severity']
  group_wait: 10s
  group_interval: 5m
  repeat_interval: 3h
  receiver: 'slack-critical'

  routes:
    - match:
        severity: critical
      receiver: 'slack-critical'
      continue: true

    - match:
        severity: critical
        page: 'true'
      receiver: 'pagerduty'

    - match:
        severity: warning
      receiver: 'slack-warnings'

receivers:
  - name: 'slack-critical'
    slack_configs:
      - api_url: 'https://hooks.slack.com/services/XXX/YYY/ZZZ'
        channel: '#faultmaven-alerts'
        title: '🔥 {{ .GroupLabels.alertname }}'
        text: '{{ range .Alerts }}{{ .Annotations.description }}{{ end }}'

  - name: 'slack-warnings'
    slack_configs:
      - api_url: 'https://hooks.slack.com/services/XXX/YYY/ZZZ'
        channel: '#faultmaven-warnings'
        title: '⚠️  {{ .GroupLabels.alertname }}'
        text: '{{ range .Alerts }}{{ .Annotations.description }}{{ end }}'

  - name: 'pagerduty'
    pagerduty_configs:
      - service_key: '<pagerduty-integration-key>'
```

---

## Job Execution Logs

### Log Locations

**Local Development:**
- Console output (stdout/stderr)
- Optional: `./logs/jobs/storage_cleanup.log`

**Production (systemd):**
```bash
# View logs
sudo journalctl -u faultmaven-storage-cleanup.service

# Follow logs
sudo journalctl -u faultmaven-storage-cleanup.service -f

# Last 100 lines
sudo journalctl -u faultmaven-storage-cleanup.service -n 100
```

**Kubernetes:**
```bash
# List jobs
kubectl get jobs -n faultmaven

# View logs
kubectl logs -n faultmaven job/faultmaven-storage-cleanup-<timestamp>

# Stream logs
kubectl logs -n faultmaven job/faultmaven-storage-cleanup-<timestamp> -f
```

**Docker Compose:**
```bash
# View logs
docker-compose -f docker-compose.jobs.yml logs storage-cleanup

# Follow logs
docker-compose -f docker-compose.jobs.yml logs -f storage-cleanup
```

### Log Aggregation

**ELK Stack:**
```yaml
filebeat:
  inputs:
    - type: log
      paths:
        - /var/log/faultmaven/storage_cleanup.log
      fields:
        job: storage_cleanup
        app: faultmaven
      fields_under_root: true
```

**Loki (Kubernetes):**
```text
# Loki automatically scrapes pod logs.
# Query in Grafana Explore — `app` is the pod label set by the CronJob's
# jobTemplate (faultmaven-storage-cleanup), NOT a bare "faultmaven":
{namespace="faultmaven", app="faultmaven-storage-cleanup"}

# The case-cleanup sweep, same pattern:
{namespace="faultmaven", app="faultmaven-case-cleanup"}
```

---

## Troubleshooting

### High Orphaned File Rate

**Symptoms:** detected from the job's logs, not from Prometheus — the orphan
counters are incremented in the CronJob process and never scraped (see the
metrics note under [Storage Cleanup Job](#1-storage-cleanup-job)):

- The run's summary line reports a high `found=` (Loki: `{namespace="faultmaven", app="faultmaven-storage-cleanup"} |= "Storage cleanup"`)
- Or `found=` stays well above `deleted=` across consecutive runs

**Investigation:**
1. Review the job's own logs for `Failed to delete orphan` lines (see Loki queries above)
2. Check storage backend health (MinIO/S3 reachability, credentials, bucket policy)
3. Check database connectivity from the job pod

> LLM-timeout and DB-insert-failure rates are the usual upstream causes, but no
> Prometheus counters for them exist yet — `evidence_metrics.py` declares no such
> metrics. Investigate those via application logs until they are instrumented.

**Resolution:**
- If LLM timeouts high: Increase timeout threshold or switch provider
- If DB failures high: Check database health, connection pool
- If storage issues: Check S3 permissions, disk space

### Sidecar Drift (`skipped_db_referenced` non-zero)

**Symptoms:** the summary line reports `skipped_db_referenced=N` with `N > 0`,
and one `Sidecar drift: <key> … NOT deleting` WARNING per file, `<key>` being the
storage key up to its generated id.

**What it means:** the cross-check saved a live file. Its `uploaded_files` row
exists and the case references it, but its sidecar still says `linked: false`
past the TTL — so `mark_linked` failed for that upload, timed out, or never
ran: it runs after the turn's one commit, best effort, each call bounded by
`MARK_LINKED_TIMEOUT_SECONDS` (#1882), and a failure there is counted on
`faultmaven_evidence_mark_linked_failures_total` rather than failing the committed turn.
Before #1232 the sweep
would have **deleted** it. Nothing is wrong with the sweep; something is wrong
upstream.

**Investigation:**
1. `faultmaven_evidence_mark_linked_failures_total{outcome}` on the **API**
   pod (that one IS scraped) — `returned_false` means the sidecar was missing
   when the flip was attempted; `raised` means the storage backend errored.
2. The API logs for `mark_linked returned False for <key>` / `mark_linked
   failed for <key>` around that upload's time.
3. Storage backend health at that moment (the flip is a small write; a
   transient 5xx is enough).

**Resolution:** fix the upstream storage flakiness. Nothing needs doing to the
affected objects themselves — the object is protected exactly while its `uploaded_files` row exists. A case delete removes every object under the case's key prefix before the row (#1016), so it leaves nothing behind; a row removed any other way (`uploaded_files.case_id` is `ON DELETE CASCADE`, enforced on both backends — SQLite runs with `PRAGMA foreign_keys=ON`) leaves an ordinary unreferenced orphan the sweep reclaims normally. There is no leak and no loss to
clean up; the urgency is entirely about the backend write that failed.

### Sweep Refused (`status="failed"`, exit 1)

**Symptoms:** the Job fails, `FaultMavenCronJobRunFailed` fires, and the logs
carry `reason=reference_authority_unavailable` or a
`Storage cleanup REFUSED: … ZERO referenced storage refs` ERROR.

**What it means:** the sweep could not decide safely and deleted nothing. This
is the designed behaviour, not a bug — but it also means orphan reclamation is
not happening, so it needs fixing rather than silencing.

**Investigation:**
1. `reference_authority_unavailable` — the DI container had no case
   repository, or the query raised. Check DB reachability from the job pod and
   the container-init logs above the refusal.
2. `reference_set_disjoint` — the DB answered, but no candidate was in its
   answer. First check whether the reference set is *empty* or merely
   *non-overlapping*: the run summary's `referenced_refs_count` distinguishes
   them, and they have different causes. A non-zero count with zero overlap
   points at a keyspace mismatch: a changed `STORAGE_BACKEND` or key prefix.
   (KB conversion-source rows hold no key at all, so they are not in the
   count.) A zero count under
   `TENANT_PROVIDER=multi` overwhelmingly means the run is **not** on the
   maintenance DB role:
   `uploaded_files` is RLS-tenanted and fail-closed, so an app-role session
   with no org bound sees zero rows. Confirm the CronJob carries
   `--cross-tenant-maintenance` **and** the `MAINTENANCE_DATABASE_URL`
   override (`overlays/onprem/storage-cleanup-maintenance.yaml` in
   `faultmaven-enterprise-infra`).
3. Only if both are ruled out: the deployment genuinely references no stored
   objects, which on a live install means something deleted the rows.

### Cleanup Job Failures

**Symptoms:**
- Job exits with error
- No orphaned files deleted despite high count

**Investigation:**
1. View job logs: `journalctl -u faultmaven-storage-cleanup.service`
2. Check storage backend permissions
3. Verify database connectivity
4. Check for disk space issues

**Common Issues:**
- S3 permissions: Ensure IAM role has `s3:ListBucket`, `s3:DeleteObject`
- Database connection: Verify `DATABASE_URL` environment variable
- Disk space: Check filesystem storage path has space

### Retry Queue Backup (not yet applicable)

> **There is no retry queue to inspect.** The async-turn-retry plan is deferred
> (see [Retry Queue Monitoring](#2-retry-queue-monitoring-future) above and the
> "scaffolded only, no emit sites" rows in
> [`docs/operations/monitoring/evidence-metrics.md`](monitoring/evidence-metrics.md)):
> no queue backend is wired, no `job:retry_queue` Redis key exists, and the
> runner registers exactly three jobs — `case_cleanup`, `kb_seed`,
> `storage_cleanup` (`AVAILABLE_JOBS` in `faultmaven/jobs/run.py`). This section
> is a placeholder for when that lands; do not follow it as a procedure, and do
> not treat the key name above as real.

---

## Operational Runbooks

### Daily Health Check

**Morning checklist:**
1. Check overnight storage cleanup job: `journalctl -u faultmaven-storage-cleanup.service | tail -50`
2. Verify orphaned file count reasonable (`found=` <5 in the run summary line)
3. Steps 3–4 below are not yet actionable — the turn-retry metrics are
   scaffolded with no emit sites, so there are no permanent-failure alerts and
   no retry success rate to read:
   - Check for permanent failure alerts (critical)
   - Review retry success rate (should be >50%)

### Weekly Review

**Weekly tasks:**
1. Review evidence creation trends (Grafana dashboard)
2. Check for category fallback spikes (schema drift)
3. Review retry configuration (adjust if needed)
4. Validate alert rules are firing correctly

### Incident Response

**Permanent DB Failure Alert** (no such alert exists yet — the turn-retry
counters have no emit sites; keep this as the intended procedure):
1. Page received: "Evidence DB insert failed permanently"
2. Check logs for case_id and content_ref
3. Verify database health: `psql -c "SELECT 1"`
4. Review LLM result in logs (may need manual evidence creation)
5. If database recovered, re-run retry job with preserved LLM result

**High LLM Timeout Rate:**
1. Check LLM provider status page
2. Switch to fallback provider if needed
3. Increase timeout threshold temporarily
4. Review recent LLM API changes

---

## Configuration Summary

| Job | Schedule | Executor | Log Location | Detection |
|-----|----------|----------|--------------|-----------|
| case_cleanup | Daily 2 AM UTC | k8s CronJob | kubectl logs / Loki | log-based |
| storage_cleanup | Daily 3 AM UTC (after case_cleanup) | cron/systemd/k8s | journalctl / kubectl logs / Loki | log-based — `found=`, `skipped_db_referenced=` and the `authority:` block in the run summary; counters are not scrapable from a CronJob |
| `fm-archive-cases` | Daily; not scheduled yet | fm-* command, as a k8s CronJob | kubectl logs / Loki | exit code, and the age of the last successful run ([§1d](#1d-case-archiving-fm-archive-cases-3576)) |
| retry_monitoring | Every 5min | (future) | journalctl / kubectl logs | (future) |

---

**Implementation Status:** Complete
**Next Steps:** Wait for Phase 4 (evidence classification) to integrate error handling in the `faultmaven/core/investigation/milestone_engine/` package
