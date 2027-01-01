---
id: "pg-vacuum-bloat"
title: "PostgreSQL Table Bloat from Autovacuum Failure"
domain: database
service: postgresql
symptom_class: [disk_full, latency]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [autovacuum, vacuum, dead-tuples, bloat, mvcc, wraparound, pg-repack]
difficulty: intermediate
---

## Symptom Recognition

- Tables grow continuously despite stable or declining row counts; `pg_total_relation_size()` increases while `n_live_tup` does not
- `n_dead_tup` in `pg_stat_user_tables` exceeds 20% of total tuples; `last_autovacuum` is NULL or more than 30 minutes old for high-churn tables
- Sequential scan latency on large tables rises as dead tuples inflate heap pages
- Disk usage alerts fire without a corresponding write workload spike
- PostgreSQL log emits wraparound warnings (the count starts near 11 million in PostgreSQL 10–13, 40 million in 14–18, 100 million in 19; the HINT varies by version, through 16 it reads `To avoid a database shutdown, execute a database-wide VACUUM in that database.`):

  ```text
  WARNING: database "mydb" must be vacuumed within 39985967 transactions
  HINT: To avoid XID assignment failures, execute a database-wide VACUUM in that database.
  ```

- At the stop limit: `ERROR: database is not accepting commands that assign new transaction IDs to avoid wraparound data loss in database "mydb"` (PostgreSQL 17+; through 16: `ERROR: database is not accepting commands to avoid wraparound data loss in database "mydb"`)

## Applicability

- PostgreSQL 10 and later (all editions including AWS RDS, Google Cloud SQL, Azure Database for PostgreSQL)
- `pg_monitor` (or `pg_read_all_stats`) or superuser to see other sessions' rows in full in `pg_stat_activity` and `pg_stat_progress_vacuum`; `pg_signal_backend` or superuser to terminate a session; superuser for `ALTER SYSTEM`
- `ALTER SYSTEM` or access to `postgresql.conf` required for persistent autovacuum tuning; on a managed service that does not allow either, or gives no superuser, make the same change in the provider's parameter settings
- `pg_repack` (Prevention only) is a separate extension that must be installed first

## Diagnostic Steps

### Step 1: Identify tables with highest dead-tuple accumulation

Connect to the affected database: the table statistics of Steps 1 and 6 cover only the database you are connected to.

```bash
psql -h <primary-host> -U <user> -d <affected_database>
```

```sql
SELECT
  schemaname,
  relname AS table_name,
  n_live_tup,
  n_dead_tup,
  round(100.0 * n_dead_tup / NULLIF(n_live_tup + n_dead_tup, 0), 1) AS dead_pct,
  last_autovacuum,
  pg_size_pretty(pg_total_relation_size(relid)) AS total_size
FROM pg_stat_user_tables
WHERE n_dead_tup > 1000
ORDER BY n_dead_tup DESC
LIMIT 20;
```

Expected output: `dead_pct` below 10% for healthy tables. Values above 20% indicate significant bloat. NULL `last_autovacuum` means autovacuum has not processed the table since the statistics were last reset.

### Step 2: Check active autovacuum workers and progress

```sql
SELECT
  pid,
  datname,
  relid::regclass AS table_name,
  phase,
  heap_blks_total,
  heap_blks_scanned,
  heap_blks_vacuumed,
  index_vacuum_count
  -- dead-tuple counter by version: num_dead_tuples (10–16), num_dead_item_ids (17+)
FROM pg_stat_progress_vacuum;
```

Expected output: One row per active vacuum. Empty result means no vacuum is running. As a rule of thumb, a worker that stays in one phase for a long time is on a large table or index, or is throttled (Cause D).

### Step 3: Find what holds back the vacuum horizon

```sql
-- Sessions on this server
SELECT
  pid,
  datname,
  usename,
  application_name,
  backend_type,
  state,
  backend_xid,
  backend_xmin,
  greatest(age(backend_xmin), age(backend_xid)) AS oldest_age,
  now() - xact_start AS xact_duration,
  left(query, 120) AS query
FROM pg_stat_activity
WHERE backend_xmin IS NOT NULL OR backend_xid IS NOT NULL
ORDER BY greatest(age(backend_xmin), age(backend_xid)) DESC
LIMIT 10;

-- Prepared transactions
SELECT gid, owner, database, prepared, age(transaction) AS xid_age
FROM pg_prepared_xacts
ORDER BY age(transaction) DESC;

-- Replication slots
SELECT slot_name, slot_type, active, age(xmin) AS xmin_age, age(catalog_xmin) AS catalog_xmin_age
FROM pg_replication_slots
ORDER BY greatest(age(xmin), age(catalog_xmin)) DESC NULLS LAST;

-- Standbys that use no slot
SELECT application_name, state, age(backend_xmin) AS xmin_age
FROM pg_stat_replication
ORDER BY age(backend_xmin) DESC NULLS LAST;
```

Expected output: small ages everywhere. The oldest entry of the four queries holds back dead-tuple cleanup. In the first one `state = 'idle in transaction'` is the most common culprit (Cause B); a `walsender` row belongs to a standby (never terminate it), and an old slot or standby is Cause E. An old prepared transaction has no session to terminate: its owner commits it or rolls it back.

### Step 4: Check transaction ID age and wraparound proximity

```sql
SELECT
  datname,
  age(datfrozenxid) AS xid_age,
  2147483647 - age(datfrozenxid) AS xids_left,
  current_setting('autovacuum_freeze_max_age')::bigint AS freeze_max_age
FROM pg_database
ORDER BY xid_age DESC;
```

Expected output: `xid_age` up to about `freeze_max_age` (default 200 million) is normal: that is the age at which autovacuum is forced on a table, not a limit on writes. An `xid_age` that keeps climbing far past `freeze_max_age` means the forced vacuum is not completing (Cause F). PostgreSQL logs warnings when `xids_left` falls to 11 million in 10–13, 40 million in 14–18, 100 million in 19, and refuses to assign new transaction IDs below 3 million (1 million in 10–13).

### Step 5: Review autovacuum configuration

```sql
SELECT name, setting, unit, short_desc
FROM pg_settings
WHERE name LIKE 'autovacuum%' OR name = 'vacuum_cost_limit'
ORDER BY name;
```

Expected output: Key defaults to watch — `autovacuum_vacuum_scale_factor = 0.2` (triggers only after 20% of table is dead), `autovacuum_max_workers = 3`, `autovacuum_vacuum_cost_delay = 2` (milliseconds, PostgreSQL 12+; 20 in 10 and 11; controls I/O throttling). Overly high scale factors or low worker counts indicate misconfiguration.

### Step 6: Estimate physical bloat by size vs live rows

```sql
SELECT
  schemaname,
  relname AS table_name,
  pg_size_pretty(pg_total_relation_size(relid)) AS total_size,
  pg_size_pretty(pg_relation_size(relid)) AS heap_size,
  pg_size_pretty(pg_indexes_size(relid)) AS index_size,
  n_live_tup,
  n_dead_tup
FROM pg_stat_user_tables
ORDER BY pg_total_relation_size(relid) DESC
LIMIT 20;
```

Expected output: Cross-reference total size against `n_live_tup`. A table with 500k live rows consuming 10 GB is bloated; the same table at 200 MB is healthy. High `index_size` relative to `heap_size` often indicates index bloat from dead tuple references.

## Causes

### Cause A: Autovacuum Thresholds Too Conservative for High-Churn Tables

**Statement:** Autovacuum runs too rarely on large high-churn tables: with the default 20% scale factor it waits for millions of dead rows, so they pile up between runs although nothing holds back or slows the vacuum itself.

**Chain:**
- root: the default `autovacuum_vacuum_scale_factor` (0.2) sets the dead-tuple trigger to 50 + 20% of the table's row count (`pg_class.reltuples`; capped at 100 million by `autovacuum_vacuum_max_threshold` from PostgreSQL 18), far too high for high-churn tables
- s1: on a large table the trigger sits at millions of dead tuples, so autovacuum fires rarely
- s2: dead tuples accumulate until the threshold is crossed, and the heap has already grown by then
- D: heap pages inflate with uncollected dead tuples, growing table size and raising scan latency (Symptom)

**Indicators:**
- root: [Step 5] `autovacuum_vacuum_scale_factor` is 0.2 and `autovacuum_vacuum_threshold` is 50 (the defaults: not Cause A without s1)
- s1: [Step 1] on a table with many millions of live rows `n_dead_tup` is in the millions, `last_autovacuum` is old or NULL, and `dead_pct` is still below about 17% (20% of the rows), so autovacuum is not yet due. Well above 17% it is overdue: look for what stops or slows it (Causes B to E)

**Interventions:**
- **remediation** (root): lower the per-table scale factor so vacuum triggers early, then vacuum the dead rows.

  ```sql
  -- Per-table tuning (no restart). Overwrites per-table values already set: note them first (\d+ table).
  ALTER TABLE high_churn_table SET (
    autovacuum_vacuum_threshold = 100,
    autovacuum_vacuum_scale_factor = 0.02,
    autovacuum_analyze_threshold = 100,
    autovacuum_analyze_scale_factor = 0.02
  );
  -- Manual vacuum: removes dead rows so their space is reused. It does not shrink
  -- the files: the table normally keeps its size. I/O-heavy on a large table.
  VACUUM (VERBOSE, ANALYZE) high_churn_table;
  ```

  **Risk:** as for the mitigation below. **Verification:** Re-run Step 1 after the VACUUM. `dead_pct` for the tuned table should drop below 10% and `last_autovacuum` should refresh more frequently.
- **mitigation** (root): immediately tighten the per-table thresholds so the next autovacuum cycle picks up the table.

  ```sql
  ALTER TABLE high_churn_table SET (
    autovacuum_vacuum_threshold = 100,
    autovacuum_vacuum_scale_factor = 0.02,
    autovacuum_analyze_threshold = 100,
    autovacuum_analyze_scale_factor = 0.02
  );
  ```

  **Risk:** Lower thresholds cause more frequent autovacuums, increasing I/O load during normal operations. Monitor for I/O saturation after applying. Undo: `ALTER TABLE high_churn_table RESET (<parameter>, ...);`. **Duration:** Permanent (per-table storage parameter, survives restarts); applies on the next autovacuum cycle. **Verification:** Re-run Step 1; `dead_pct` declines and `last_autovacuum` refreshes.

---

### Cause B: Idle-in-Transaction Sessions Blocking the Vacuum Horizon

**Statement:** A long-running or abandoned `idle in transaction` session keeps an old transaction open, which prevents autovacuum from removing dead tuples that transaction might still see.

**Chain:**
- root: a session opened a transaction and went `idle in transaction`, so its `backend_xid` or `backend_xmin` stays old
- s1: MVCC requires retaining dead tuples visible to that open transaction, so the cleanup horizon (`xmin`) cannot advance
- s2: the horizon is blocked for every table of that session's database, so dead tuples accumulate regardless of autovacuum tuning
- D: bloat grows on many tables at once, inflating size and scan latency (Symptom)

**Indicators:**
- root: [Step 3] the oldest row of the sessions query has `state = 'idle in transaction'` and `xact_duration` exceeding several minutes
- s2: [Step 1] many tables of one database showing rising `dead_pct` simultaneously (a blocked horizon, not a per-table tuning issue)

**Interventions:**
- **remediation** (root): auto-terminate idle-in-transaction sessions cluster-wide to stop recurrence.

  ```sql
  -- Ends ANY session idle in a transaction longer than this, interactive and migration
  -- ones too; their uncommitted work is lost.
  ALTER SYSTEM SET idle_in_transaction_session_timeout = '5min';
  SELECT pg_reload_conf();
  ```

  Cluster-wide; takes effect on reload, no restart. Undo: `ALTER SYSTEM RESET idle_in_transaction_session_timeout; SELECT pg_reload_conf();` (back to the `postgresql.conf` value; the default 0 disables it). **Verification:** Re-run Step 3; no row shows `idle in transaction` above 5 minutes. Re-run Step 1 after one autovacuum cycle; `dead_pct` on previously blocked tables declines.
- **mitigation** (root): terminate the specific blocking session identified in Step 3 to release the horizon now.

  ```sql
  -- The one client session from Step 3; its uncommitted work is lost for good:
  SELECT pg_terminate_backend(<pid>);
  -- Verify horizon advanced:
  SELECT max(age(backend_xmin)) AS xmin_age, max(age(backend_xid)) AS xid_age
  FROM pg_stat_activity;
  ```

  **Risk:** Low-Medium. The session's open transaction is rolled back and its application receives a connection error; apps with poor reconnect logic may surface errors to users. Terminate only the one pid from Step 3 (not a replication, autovacuum or your own session) and identify the application owner first. Needs `pg_signal_backend`, or superuser if the session is a superuser's. **Duration:** Immediate — vacuum can remove the dead tuples once the blocking session exits. **Verification:** the `max(age(...))` query returns smaller ages than before.

---

### Cause C: Insufficient Autovacuum Workers for Database Size

**Statement:** The default three autovacuum workers cannot keep pace with the number and churn rate of tables in the database.

**Chain:**
- root: `autovacuum_max_workers` is 3 (default), too few for a database with hundreds of moderate-to-high-churn tables
- s1: the launcher cannot service every queued table within the naptime window, and large tables monopolise workers for many minutes
- s2: smaller high-churn tables are queued but starved of a worker, so their dead tuples are never collected in time
- D: multiple tables bloat simultaneously, inflating size and scan latency (Symptom)

**Indicators:**
- root: [Step 5] `autovacuum_max_workers` equals 3 (the default: not Cause C without s1)
- s1: [Step 2] all three (or configured maximum) vacuum worker slots are occupied on every sample over many minutes (rule of thumb)
- s2: [Step 1] multiple tables simultaneously showing high `dead_pct` without a single obvious large-volume offender, and [Step 3] shows nothing old (else Causes B, E)

**Interventions:**
- **remediation** (root): raise the worker count so more tables are serviced concurrently.

  ```sql
  ALTER SYSTEM SET autovacuum_max_workers = 6;
  -- PostgreSQL 10–17: takes effect only after a server restart; a reload does not apply it.
  -- PostgreSQL 18+: SELECT pg_reload_conf(); applies it, up to autovacuum_worker_slots.
  ```

  Cluster-wide; apply only if Step 5 shows fewer than 6. Through PostgreSQL 17 the parameter can only be set at server start, so plan a restart; from 18 a reload is enough, up to `autovacuum_worker_slots` (default typically 16, itself restart-only). More workers do not raise total vacuum I/O: the cost limit is shared among the running workers, so each one gets slower unless the limit is raised too (Cause D). Rollback: `ALTER SYSTEM RESET autovacuum_max_workers;` and the same restart or reload (this removes the entry; set an earlier `ALTER SYSTEM` value again if there was one). **Verification:** Re-run Step 5; the setting shows 6. Re-run Step 2 over the next 5 minutes; more concurrent vacuum rows appear. Re-run Step 1 after 30 minutes; `dead_pct` declines across previously bloated tables.

---

### Cause D: Autovacuum I/O Throttling Too Aggressive

**Statement:** The autovacuum cost-delay throttle is set so high that vacuum workers cannot process dead tuples fast enough to keep up with the write workload.

**Chain:**
- root: `autovacuum_vacuum_cost_delay` (2ms+) with cost limit -1 (inheriting `vacuum_cost_limit = 200`) throttles vacuum I/O aggressively, even on fast SSD/NVMe storage
- s1: each vacuum worker pauses when its cumulative I/O cost hits the limit, capping vacuum throughput well below the write rate
- s2: autovacuum runs often on the table but never finishes before new dead tuples arrive, so dead tuples are never fully cleared
- D: bloat grows even while autovacuum appears to run regularly, inflating size and scan latency (Symptom)

**Indicators:**
- root: [Step 5] `autovacuum_vacuum_cost_delay` is 2 or higher and `autovacuum_vacuum_cost_limit` is -1 (the defaults: not Cause D without s1 and s2)
- s1: [Step 2] autovacuum worker for a table shows `heap_blks_scanned` advancing very slowly relative to `heap_blks_total`
- s2: [Step 1] `last_autovacuum` is recent (autovacuum runs often) but `dead_pct` remains high, and [Step 3] shows no old transaction, slot or standby (else Causes B, E)

**Interventions:**
- **remediation** (root): relax global throttling for SSD-backed instances and override per-table for the busiest tables.

  ```sql
  -- SSD-backed instances. 2ms is the default from PostgreSQL 12 (20ms in 10, 11).
  -- Apply a line only if Step 5 shows a slower value (cost_limit -1 means vacuum_cost_limit).
  ALTER SYSTEM SET autovacuum_vacuum_cost_delay = '2ms';
  ALTER SYSTEM SET autovacuum_vacuum_cost_limit = 400;
  SELECT pg_reload_conf();
  -- Per-table override for the most critical tables:
  ALTER TABLE high_churn_table SET (
    autovacuum_vacuum_cost_delay = 0,
    autovacuum_vacuum_cost_limit = 1000
  );
  ```

  **Risk:** more vacuum I/O, as below. Undo: `ALTER SYSTEM RESET <name>;` and a reload. **Verification:** Re-run Step 2 during the next autovacuum cycle; `heap_blks_vacuumed` advances faster. After 30 minutes Step 1's `dead_pct` declines.
- **mitigation** (root): lift the throttle on specific high-churn tables only, avoiding global I/O impact.

  ```sql
  ALTER TABLE high_churn_table SET (
    autovacuum_vacuum_cost_delay = 0,
    autovacuum_vacuum_cost_limit = 800
  );
  ```

  **Risk:** Reducing cost delay increases vacuum disk I/O; on spinning-disk storage this may impact query latency. A per-table delay of 0 turns the throttle off for that table, which is then left out of the balancing among workers. Start with modest changes. Undo: `ALTER TABLE high_churn_table RESET (autovacuum_vacuum_cost_delay, autovacuum_vacuum_cost_limit);` **Duration:** Permanent per-table setting; apply immediately. **Verification:** Re-run Step 2; `heap_blks_vacuumed` advances faster, and Step 1 `dead_pct` declines after 30 minutes.

---

### Cause E: Replication Slot or Hot Standby Feedback Blocking Vacuum

**Statement:** A replication slot whose consumer is gone or stuck, or a standby that reports its long queries through `hot_standby_feedback`, holds an old `xmin` on the primary, so VACUUM cannot remove dead rows although no client session on the primary is old.

**Chain:**
- root: a slot's `xmin` (for a standby without a slot, its `backend_xmin` in `pg_stat_replication`) stays at an old transaction, because a standby with feedback on runs a long query or a slot's consumer is gone
- s1: VACUUM on the primary may not remove rows deleted after that transaction (a slot's `catalog_xmin` holds back system catalogs only)
- s2: autovacuum runs but leaves those rows, whatever its tuning
- D: dead tuples accumulate on the primary, inflating size and scan latency (Symptom)

**Indicators:**
- root: [Step 3] the slots query shows a large `xmin_age` (or `catalog_xmin_age`, if the bloat is in system catalogs), or the standbys query does
- s2: [Step 3] no client session or prepared transaction is that old, while [Step 1] `dead_pct` stays high after a recent `last_autovacuum`

**Interventions:**
- **remediation** (root): for a connected standby, end or shorten the long queries it reports; turn feedback off only if they must stay long.

  ```sql
  -- On the STANDBY. Read-only: its oldest queries
  SELECT pid, usename, now() - xact_start AS xact_duration, left(query, 120) AS query
  FROM pg_stat_activity
  WHERE backend_xmin IS NOT NULL
  ORDER BY xact_start
  LIMIT 5;
  SHOW hot_standby_feedback;
  -- On the STANDBY, only if its owner accepts cancelled queries there:
  ALTER SYSTEM SET hot_standby_feedback = off;
  SELECT pg_reload_conf();
  ```

  **Risk:** Medium — with feedback off, cleanup on the primary cancels conflicting standby queries, and replay can wait up to `max_standby_streaming_delay` for them. Undo: the same with `on`. `max_slot_wal_keep_size` is no fix here: it caps the WAL a slot retains, not the `xmin` it holds. **Verification:** Re-run Step 3 on the primary; `xmin_age` falls. After the next autovacuum Step 1's `dead_pct` decreases.
- **mitigation** (root): for a slot with no live consumer, collect the evidence; the owner of the replication setup decides.

  ```sql
  -- On the primary, read-only:
  SELECT slot_name, slot_type, active, age(xmin) AS xmin_age, age(catalog_xmin) AS catalog_xmin_age
  FROM pg_replication_slots;
  ```

  This runbook gives no command that drops or invalidates a replication slot. Dropping one (`pg_drop_replication_slot`) cannot be undone: a consumer that still exists cannot resume and may need to be rebuilt. `active = f` shows only that it is not connected now. **Risk:** None from the query. **Duration:** Until the consumer is back and caught up, or its owner drops the slot. **Verification:** `xmin_age` falls or the slot is gone.

---

### Cause F: Transaction ID Wraparound Emergency

**Statement:** `age(datfrozenxid)` of a database has climbed to near 2 billion because no VACUUM could advance `datfrozenxid`; the server logs `must be vacuumed within N transactions`, then refuses every command that needs a new transaction ID.

**Chain:**
- root: the vacuum that should advance `datfrozenxid` cannot finish, or cannot move past an old XID held by an open transaction, a prepared transaction or a replication slot
- s1: `age(datfrozenxid)` passes `autovacuum_freeze_max_age` (default 200 million), where autovacuum is forced, and keeps climbing
- s2: fewer than 3 million XIDs remain (1 million in PostgreSQL 10–13) and the server stops assigning them
- D: writes fail database-wide with `ERROR: database is not accepting commands` (Symptom)

**Indicators:**
- s1: [Step 4] `xid_age` above 1.5 billion (rule of thumb) or the `must be vacuumed within` warning; an age near 200 million is normal
- root: [Step 3] an entry of any of the four queries is about as old, or [Step 2] a vacuum runs without finishing
- D: [Symptom] `ERROR: database is not accepting commands` ... `to avoid wraparound data loss in database`

**Interventions:**
- **mitigation** (s2): release the oldest XID, then run a plain VACUUM in the affected database.

  ```sql
  -- Only if Step 3's oldest entry is a client session (never a walsender or autovacuum
  -- worker). That one pid; its uncommitted work is lost for good:
  SELECT pg_terminate_backend(<pid>);
  -- As superuser, in the affected database. Not FULL (needs an XID), not FREEZE (more work):
  VACUUM;
  ```

  If the oldest entry is a prepared transaction, a slot or a standby, its owner must release it first; this runbook gives no command for that. PostgreSQL 14+ needs no single-user mode, whatever the HINT says. On 10–13, VACUUM works this way only before the `ERROR`; after it the documented recovery is VACUUM in single-user mode, server stopped: no commands here, escalate to the DBA. **Risk:** Medium — the client gets a connection error; VACUUM is I/O-heavy. **Duration:** Hours on a large database; watch Step 2. **Verification:** Step 4's `xid_age` falls and writes resume.
- **remediation** (root): once writes work, find the tables left behind and whether their vacuums finish.

  ```sql
  -- In the affected database, read-only:
  SELECT c.oid::regclass AS table_name,
         greatest(age(c.relfrozenxid), age(t.relfrozenxid)) AS xid_age
  FROM pg_class c LEFT JOIN pg_class t ON c.reltoastrelid = t.oid
  WHERE c.relkind IN ('r', 'm')
  ORDER BY 2 DESC LIMIT 20;
  -- Log every autovacuum run. Undo: ALTER SYSTEM RESET log_autovacuum_min_duration; reload.
  ALTER SYSTEM SET log_autovacuum_min_duration = 0;
  SELECT pg_reload_conf();
  ```

  Then remove what recurs: `idle_in_transaction_session_timeout` for sessions, a higher `autovacuum_vacuum_cost_limit` for vacuums that never finish. **Verification:** Step 4's `xid_age` stays near or below `freeze_max_age`.

---

### Cause Z: Unidentified Bloat Source

**Statement:** Table bloat is growing but none of the above causes match the observed diagnostic signals.

**Chain:**
- root: an uncommon mechanism (system-catalog bloat from DDL-heavy workloads, TOAST or partial-index bloat, or bloat spread over many partitions) is driving growth
- D: bloat continues despite healthy autovacuum and no blocking sessions (Symptom)

**Indicators:**
- root: [Default] all standard causes ruled out; bloat continues despite healthy autovacuum and no blocking sessions

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot — catalog bloat and partitioned/child tables — then escalate to the database engineering SME.

  ```sql
  -- Check system catalog and TOAST bloat (neither is in pg_stat_user_tables):
  SELECT relname, n_dead_tup, pg_size_pretty(pg_total_relation_size(relid))
  FROM pg_stat_sys_tables
  WHERE n_dead_tup > 10000
  ORDER BY n_dead_tup DESC
  LIMIT 20;
  -- List all tables including partitions:
  SELECT parent.relname AS parent, child.relname AS child,
         s.n_dead_tup, s.last_autovacuum
  FROM pg_inherits
  JOIN pg_class parent ON pg_inherits.inhparent = parent.oid
  JOIN pg_class child  ON pg_inherits.inhrelid  = child.oid
  LEFT JOIN pg_stat_user_tables s ON s.relid = child.oid
  ORDER BY s.n_dead_tup DESC NULLS LAST
  LIMIT 20;
  ```

  **Risk:** Investigation only — no risk. **Duration:** Investigation only; escalate findings to database engineering with PostgreSQL version, workload type, and autovacuum log excerpts. **Verification:** Escalation ticket opened with complete diagnostic output; monitor `n_dead_tup` trend in Step 1 for stabilisation after escalation actions.

## Prevention

1. **Tune autovacuum per high-churn table** — Apply `autovacuum_vacuum_scale_factor = 0.02` and `autovacuum_analyze_scale_factor = 0.02` to any table receiving more than 100k updates or deletes per day. Do not rely on the global default of 0.2 for high-write tables.

2. **Set `idle_in_transaction_session_timeout`** — Configure to `5min` globally, after checking that no legitimate session idles longer inside a transaction. Prevents abandoned application sessions from holding back the vacuum horizon indefinitely.

3. **Alert on dead tuple ratio** — Fire a warning alert when any `pg_stat_user_tables` row shows `n_dead_tup / (n_live_tup + n_dead_tup) > 0.15` (15%). Page at 25%.

4. **Alert on transaction ID age** — An age up to about `autovacuum_freeze_max_age` (default 200 million) is normal. As a rule of thumb, warn when `age(datfrozenxid)` exceeds 500 million and page above 1 billion: the forced vacuum is then not completing, and there is still time before the limit near 2 billion.

5. **Increase `autovacuum_max_workers`** — For databases with more than 50 active tables, raise to 5–8 (rule of thumb) if all workers are constantly busy. It needs a server restart through PostgreSQL 17, and the workers share one cost limit, so raise `autovacuum_vacuum_cost_limit` with it.

6. **Tune cost-based delay on SSD-backed instances** — Set `autovacuum_vacuum_cost_delay = '2ms'` (the default from PostgreSQL 12) and `autovacuum_vacuum_cost_limit = 400` globally, unless a faster value is already set; set `autovacuum_vacuum_cost_delay = 0` per-table for the busiest tables (a storage parameter takes a bare number of milliseconds, no unit; 0 turns the throttle off for that table).

7. **Monitor replication slot lag** — Alert when any slot's `restart_lsn` (or, for a logical slot, `confirmed_flush_lsn`) falls more than 1 GB behind `pg_current_wal_lsn()`, and when `age(xmin)` or `age(catalog_xmin)` of a slot grows. `max_slot_wal_keep_size` (PostgreSQL 13+) bounds the WAL a slot retains, which protects the disk, not the vacuum horizon; a slot past it is invalidated and its consumer must be rebuilt.

8. **Schedule periodic `pg_repack`** — Run monthly on tables that accumulate index bloat despite regular vacuuming; it rebuilds tables and indexes online, holding an ACCESS EXCLUSIVE lock only briefly at the start and at the final swap; it needs a primary key or a not-null unique key and free disk space of about twice the table.

9. **Enable `log_autovacuum_min_duration = 0`** in staging and during incident investigation — logs every autovacuum run with duration, pages scanned, and dead tuples reclaimed.

## Sources

- [PostgreSQL Documentation: Routine Vacuuming](https://www.postgresql.org/docs/current/routine-vacuuming.html) — Priority 1. VACUUM mechanics, MVCC dead tuple retention, the forced-vacuum age, the wraparound warning and stop limits, the recovery steps, and the autovacuum threshold formula. The limits differ by version: see the same page for your major ([13](https://www.postgresql.org/docs/13/routine-vacuuming.html), [16](https://www.postgresql.org/docs/16/routine-vacuuming.html), [18](https://www.postgresql.org/docs/18/routine-vacuuming.html)). Primary reference for Causes A, B, F.
- [PostgreSQL Documentation: Vacuuming (autovacuum parameters)](https://www.postgresql.org/docs/current/runtime-config-vacuum.html) — Priority 1. All autovacuum GUC parameters with exact defaults: `autovacuum_max_workers=3`, `autovacuum_vacuum_scale_factor=0.2`, `autovacuum_vacuum_cost_delay=2ms`, `autovacuum_freeze_max_age=200M`. Used in Step 5 and Causes A, C, D.
- [PostgreSQL Documentation: Monitoring Statistics](https://www.postgresql.org/docs/current/monitoring-stats.html) — Priority 1. `pg_stat_user_tables` column definitions (`n_dead_tup`, `n_live_tup`, `last_autovacuum`), `pg_stat_activity` and `pg_stat_replication.backend_xmin`. Used in Steps 1 and 3.
- [PostgreSQL Documentation: Progress Reporting](https://www.postgresql.org/docs/current/progress-reporting.html) — Priority 1. `pg_stat_progress_vacuum` columns. Used in Step 2.
- [PostgreSQL Documentation: pg_replication_slots](https://www.postgresql.org/docs/current/view-pg-replication-slots.html) — Priority 1. What a slot's `xmin` and `catalog_xmin` hold back. Used in Step 3 and Cause E.
- [PostgreSQL Documentation: Replication Configuration Parameters](https://www.postgresql.org/docs/current/runtime-config-replication.html) — Priority 1. `hot_standby_feedback`, `max_standby_streaming_delay`, `max_slot_wal_keep_size`. Used in Cause E.
- [pg_repack Documentation](https://reorg.github.io/pg_repack/) — Priority 2. Online table and index compaction, its brief ACCESS EXCLUSIVE locks, key and disk-space needs. Referenced in Prevention.
