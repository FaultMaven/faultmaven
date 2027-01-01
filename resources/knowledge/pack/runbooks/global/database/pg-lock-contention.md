---
id: pg-lock-contention
title: "PostgreSQL Lock Contention and Deadlocks"
domain: database
service: postgresql
symptom_class:
  - latency
  - timeout
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags:
  - postgresql
  - locks
  - deadlocks
  - pg-locks
  - blocking-queries
  - idle-in-transaction
  - ddl
difficulty: intermediate
---

## Symptom Recognition

Application requests hang for seconds to minutes and then surface as upstream timeouts (HTTP 5xx, gRPC `DEADLINE_EXCEEDED`, JDBC `Query timed out`). PostgreSQL server log emits explicit deadlock messages:

```text
ERROR:  deadlock detected
DETAIL: Process 12345 waits for ShareLock on transaction 67890; blocked by process 54321.
Process 54321 waits for ShareLock on transaction 12345; blocked by process 12345.
HINT:  See server log for query details.
```

`pg_stat_activity` shows multiple `client backend` rows with `wait_event_type = 'Lock'` and rising `query_start` age. `pg_locks` contains rows with `granted = false`. `pg_stat_database.deadlocks` is non-zero and increasing for the affected database. When DDL is the trigger, a single session holding or waiting for `AccessExclusiveLock` blocks every read and write against the target relation, queueing application traffic behind it; a plain `CREATE INDEX` or `REINDEX` blocks writes to the table but not plain reads.

## Applicability

- PostgreSQL 10 or later (all currently supported majors). `transaction_timeout` requires PostgreSQL 17+; `idle_session_timeout` requires PostgreSQL 14+; `REINDEX ... CONCURRENTLY` requires PostgreSQL 12+; `pg_stat_statements.mean_exec_time` is `mean_time` on PostgreSQL 12 and earlier.
- Read access to `pg_locks`, `pg_stat_activity`, `pg_stat_database` (`pg_monitor` role, `pg_read_all_stats` role, or superuser).
- `pg_terminate_backend` / `pg_cancel_backend` privilege (superuser or `pg_signal_backend` role; only a superuser can signal a superuser's session).
- Shell access to the database host for server log inspection, or managed-service log export (RDS CloudWatch Logs, Cloud SQL Logs Explorer, Azure Log Analytics).
- Tools: `psql`, access to `postgresql.conf` or the managed-service parameter group for durable fixes.

## Diagnostic Steps

### Step 1: Confirm active lock waits

```sql
SELECT count(*) AS waiting_locks
FROM pg_locks
WHERE NOT granted;
```

Expected output: `0` under healthy conditions. Any non-zero count means at least one session is blocked waiting for a conflicting lock to be released.

### Step 2: Identify blocked and blocking sessions

```sql
SELECT blocked.pid                                  AS blocked_pid,
       blocked.usename                              AS blocked_user,
       blocked.application_name                     AS blocked_app,
       now() - blocked.query_start                  AS blocked_duration,
       blocked.wait_event_type, blocked.wait_event,
       blocking.pid                                 AS blocking_pid,
       blocking.usename                             AS blocking_user,
       blocking.state                               AS blocking_state,
       now() - blocking.xact_start                  AS blocking_xact_age,
       left(blocked.query, 120)                     AS blocked_query,
       left(blocking.query, 120)                    AS blocking_query
FROM pg_stat_activity blocked
JOIN pg_stat_activity blocking
  ON blocking.pid = ANY (pg_blocking_pids(blocked.pid))
WHERE blocked.wait_event_type = 'Lock'
ORDER BY blocked_duration DESC;
```

Expected output: zero rows under healthy operation. `pg_blocking_pids()` encodes the lock-mode conflict matrix and is more reliable than self-joining `pg_locks`. Note the `blocking_state` — `idle in transaction` means the blocker is no longer doing work but still holds locks.

### Step 3: Break down lock modes currently in use

```sql
SELECT mode,
       granted,
       count(*) AS lock_count
FROM pg_locks
WHERE locktype = 'relation'
GROUP BY mode, granted
ORDER BY granted, lock_count DESC;
```

Expected output: predominantly `granted = true` with `AccessShareLock`/`RowExclusiveLock`/`RowShareLock` from normal traffic. Presence of `AccessExclusiveLock` (especially `granted = true` alongside a queue of `granted = false` entries) indicates that a DDL or maintenance operation, or an explicit `LOCK TABLE`, is blocking everything else. `ShareLock` on a relation points to a plain `CREATE INDEX` or `REINDEX`, which blocks writes only. Row locks do not show here: a session waiting for a row appears in Step 2.

### Step 4: Find tables that are contention hotspots

```sql
SELECT c.relname        AS relation,
       l.mode,
       l.granted,
       count(*)         AS lock_count
FROM pg_locks l
JOIN pg_class c ON l.relation = c.oid
WHERE l.locktype = 'relation'
  AND c.relkind IN ('r', 'p', 'i')
GROUP BY c.relname, l.mode, l.granted
ORDER BY lock_count DESC
LIMIT 20;
```

Expected output: distributed across application tables proportional to write load. A single relation accumulating ungranted locks is the contention hotspot — its name identifies the schema/index/code path that needs the fix.

### Step 5: Inspect deadlock counters

```sql
SELECT datname,
       deadlocks,
       stats_reset,
       now() - stats_reset AS counters_age
FROM pg_stat_database
WHERE datname = current_database();
```

Expected output: `deadlocks = 0` under healthy operation. A non-zero, increasing value means deadlock detection has fired since `stats_reset`. Re-run after 5–10 minutes; if the value grows, deadlocks are recurring and an application-side lock-ordering fix is required (not just a one-off kill).

### Step 6: Pull deadlock detail from the server log

```bash
# Self-managed PostgreSQL
sudo grep -A 8 -E "deadlock detected|process .* still waiting for" \
  /var/log/postgresql/postgresql-*.log | tail -80

# AWS RDS (via CLI)
aws rds describe-db-log-files --db-instance-identifier <id>
aws rds download-db-log-file-portion \
  --db-instance-identifier <id> --log-file-name error/postgresql.log.<date>
```

Expected output (`still waiting for` lines appear only with `log_lock_waits` on): one or more `ERROR: deadlock detected` blocks, each followed by `DETAIL:` lines naming the two processes, the conflicting lock modes, and the queries each was running. These query texts pinpoint the application code paths that acquire locks in inconsistent order.

### Step 7: Find long-running and idle-in-transaction sessions holding locks

```sql
SELECT pid,
       usename,
       application_name,
       state,
       now() - xact_start    AS xact_duration,
       now() - state_change  AS state_age,
       wait_event_type, wait_event,
       left(query, 200)      AS last_query
FROM pg_stat_activity
WHERE xact_start IS NOT NULL
  AND now() - xact_start > interval '1 minute'
  AND backend_type = 'client backend'
ORDER BY xact_duration DESC;
```

Expected output: zero rows under healthy operation. Rows with `state = 'idle in transaction'` and `state_age` greater than a minute are probably abandoned transactions, still holding their locks. Rows with `state = 'active'` and long `xact_duration` are long-running statements or transactions; for one that blocks others, Step 9 tells a missing index from a bulk write.

### Step 8: Look for active DDL or maintenance operations

```sql
SELECT pid,
       usename,
       application_name,
       state,
       now() - query_start AS query_duration,
       left(query, 300)    AS query
FROM pg_stat_activity
WHERE backend_type = 'client backend'
  AND state = 'active'
  AND query ~* '\m(alter table|create (unique )?index|drop|reindex|cluster|vacuum full|refresh materialized view|truncate)\M'
ORDER BY query_start;
```

Expected output: zero rows during normal traffic. A row with an `ALTER TABLE` rewrite, `CLUSTER`, `VACUUM FULL`, or `REFRESH MATERIALIZED VIEW` (without `CONCURRENTLY`) holds `AccessExclusiveLock` and blocks all reads and writes on the target. A row with `CREATE INDEX` (without `CONCURRENTLY`) or `REINDEX` holds `ShareLock` on the table: writes block, reads do not (`REINDEX` also holds `AccessExclusiveLock` on the index itself, which blocks reads that use it).

### Step 9: Read the plan of a blocking write

Use this when Step 2 shows `blocking_state = 'active'` and the blocker is an `UPDATE`, `DELETE` or `SELECT ... FOR UPDATE`.

```sql
-- Full text of the blocker's statement (blocking_pid from Step 2):
SELECT query FROM pg_stat_activity WHERE pid = <blocking_pid>;

-- Plan only. Never add ANALYZE here: it would execute the write.
EXPLAIN <the blocking statement>;
```

Expected output: read the estimated `rows` of the scan below the `Update`, `Delete` or `LockRows` node. A `Seq Scan` with a `Filter` that returns few rows means a missing index: the statement is slow to find the few rows it locks. A very large `rows` means a bulk write: the statement really targets, and locks, that many rows, and an index does not change that. `rows` is an estimate from table statistics. The query text is cut at `track_activity_query_size` (default 1024 bytes); replace `$1`-style parameters with literal values, or use `EXPLAIN (GENERIC_PLAN)` on PostgreSQL 16+.

## Causes

### Cause A: Idle-in-transaction session holds locks indefinitely

**Statement:** A session has issued `BEGIN` and acquired row or table locks, but the code path between the lock and the matching `COMMIT`/`ROLLBACK` never executes, so the locks persist and block conflicting transactions.
**Chain:**
- root: A session opens a transaction, acquires locks, then stalls in `idle in transaction` — an external API call inside the txn, an unhandled exception that skips the commit, or waiting on user input.
- s1: The acquired locks (row-level `FOR UPDATE`, table-level `RowExclusiveLock`, etc.) stay held until the client disconnects or `idle_in_transaction_session_timeout` fires.
- s2: Other sessions waiting on those locks accumulate in the lock queue.
- D: Queued sessions surface as application latency and upstream timeouts (see Symptom Recognition).
**Indicators:**
- root: [Step 7] one or more rows with `state = 'idle in transaction'` and `state_age` exceeding a few minutes.
- s1: [Step 2] `blocking_state = 'idle in transaction'` for the dominant blocker.
**Interventions:**
- **mitigation** (s1): terminate the idle-in-transaction blocker that Step 2 names, one pid at a time.

  ```sql
  -- <blocking_pid> from Step 2, where blocking_state = 'idle in transaction':
  SELECT pg_terminate_backend(<blocking_pid>);
  ```

  **Risk:** Medium. The session is closed and its open transaction rolled back: uncommitted work is lost and the client gets a connection error and must reconnect and retry. Read `blocking_user` and `blocking_query` first — a migration or an operator's session can be idle by design. **Duration:** Locks release within seconds. **Verification:** re-run Step 2; that pid no longer blocks.
- **defensive_fix** (s1): bound idle transactions server-wide so abandoned ones self-terminate.

  ```sql
  ALTER SYSTEM SET idle_in_transaction_session_timeout = '5min';
  ALTER SYSTEM SET log_lock_waits = on;
  SELECT pg_reload_conf();
  ```

  **Risk:** Every session idle in a transaction for 5 minutes is terminated and its transaction rolled back, batch jobs and operators included. `ALTER SYSTEM` (superuser) writes `postgresql.auto.conf`, so the values survive a restart; undo with `ALTER SYSTEM RESET <name>` and a reload. **Verification:** `SHOW idle_in_transaction_session_timeout` returns `5min`; ten minutes after reload Step 7 shows no `idle in transaction` row with `state_age` above the timeout.
- **remediation** (root): patch the offending service — wrap every `BEGIN` in a scope guard (Python `with`, Java try-with-resources, Go `defer tx.Rollback()`, Node `try/finally`) so every code path reaches `COMMIT`/`ROLLBACK`, and move external API calls and long computations outside the transaction boundary.

  ```text
  Application code change: deploy the scope-guarded transaction handling.
  ```

  **Verification:** after deploy, Step 7 shows no abandoned idle-in-transaction sessions during the same workload; lock-wait latency returns to baseline.

### Cause B: DDL holds AccessExclusiveLock while online traffic queues

**Statement:** A migration or maintenance command (table-rewriting `ALTER TABLE`, `CLUSTER`, `VACUUM FULL`, non-concurrent `REFRESH MATERIALIZED VIEW`) takes `AccessExclusiveLock` on a hot table and stalls every read and write; a plain `CREATE INDEX` or `REINDEX` takes `ShareLock` on it and stalls writes.
**Chain:**
- root: A DDL/maintenance command requests `AccessExclusiveLock` (an index build: `ShareLock`) on a hot table.
- s1: `AccessExclusiveLock` conflicts with every mode, even a plain `SELECT`'s `AccessShareLock`; `ShareLock` conflicts with writes. The DDL may itself wait on an older transaction holding a weaker lock.
- s2: Sessions queue in arrival order, so traffic that conflicts with the DDL piles up behind it even while it waits.
- D: Reads and/or writes on the relation stall and surface as latency/timeouts (see Symptom Recognition).
**Indicators:**
- root: [Step 8] an `active` row running one of these commands without `CONCURRENTLY`.
- s2: [Step 3] `AccessExclusiveLock` (index build: `ShareLock`), granted or waiting, with a non-trivial count of `granted = false` rows.
**Interventions:**
- **mitigation** (s1): cancel (then terminate, if needed) the DDL session.

  ```sql
  -- The one DDL pid from Step 8; ask its owner first:
  SELECT pg_cancel_backend(<ddl_pid>);
  -- Only if the cancel is ignored after 10 seconds:
  SELECT pg_terminate_backend(<ddl_pid>);
  ```

  **Risk:** Medium. The statement fails in its client and its transaction rolls back, so the migration must be run again (terminate also closes the session); a cancelled `CONCURRENTLY` build leaves an INVALID index to drop. **Duration:** Locks release within seconds. **Verification:** re-run Step 8; no long-running DDL, queue drained.
- **remediation** (root): run schema changes in non-blocking forms and fail fast on lock acquisition.

  ```sql
  -- Not in a transaction block. A failed build leaves an INVALID index: DROP INDEX CONCURRENTLY it.
  CREATE INDEX CONCURRENTLY idx_orders_customer ON orders (customer_id);
  REINDEX INDEX CONCURRENTLY idx_orders_customer;   -- PostgreSQL 12+

  -- Set only after the concurrent builds (it would fail their waits). From here on,
  -- fail fast instead of heading the lock queue; retry later:
  SET lock_timeout = '2s';
  -- No table rewrite on PG 11+ (before 11 this rewrites the table):
  ALTER TABLE orders ADD COLUMN created_at timestamptz DEFAULT now();
  -- NOT VALID, then VALIDATE in a separate transaction:
  ALTER TABLE orders ADD CONSTRAINT chk_amount CHECK (amount > 0) NOT VALID;
  ALTER TABLE orders VALIDATE CONSTRAINT chk_amount;   -- SHARE UPDATE EXCLUSIVE
  ```

  Undo: drop the new index or constraint, or the column (its data is lost). Run any other `AccessExclusiveLock` DDL in a maintenance window. **Verification:** during the next migration Step 2 shows no queue behind it.

### Cause C: Long-running query holds locks past application timeouts

**Statement:** An `UPDATE`, `DELETE` or `SELECT ... FOR UPDATE` runs long in `active` state because no index supports its predicate, and the locks it holds meanwhile accumulate enough waiters to saturate the application's connection pool and surface as timeouts.
**Chain:**
- root: No index supports the statement's predicate, so it reads the whole table to find the few rows it needs.
- s1: The query holds its row-level locks (and `RowExclusiveLock`/`RowShareLock` on the relation) until its transaction ends, so a long scan keeps them that long.
- s2: Transactions that write the same rows queue with `wait_event_type = 'Lock'`; the blocker is `active`, so `idle_in_transaction_session_timeout` does not help, `statement_timeout` does.
- D: Waiters saturate the connection pool and surface as timeouts (see Symptom Recognition).
**Indicators:**
- root: [Step 9] the blocker's plan shows a `Seq Scan` with a `Filter` that returns few estimated rows (a very large row count is a bulk write, not this cause).
- s2: [Step 2] `blocking_state = 'active'` for the dominant blocker, with rising `blocked_duration`; [Step 7] shows its long `xact_duration`.
**Interventions:**
- **mitigation** (s2): read, then cancel, the one blocking query to drain the queue.

  ```sql
  -- <blocking_pid> from Step 2:
  SELECT usename, application_name, now() - xact_start AS xact_age, query
  FROM pg_stat_activity WHERE pid = <blocking_pid>;
  SELECT pg_cancel_backend(<blocking_pid>);
  -- Only if the cancel is ignored after ~10s:
  SELECT pg_terminate_backend(<blocking_pid>);
  ```

  **Risk:** Medium. The query fails with an error in its client and its transaction rolls back (terminate also closes the session); confirm first it is not a legitimate long batch. **Duration:** Immediate. **Verification:** after 30 seconds Step 2 shows no waiters behind it.
- **remediation** (root): add the missing supporting index and bound query duration per role.

  ```sql
  -- Index the predicate seen in Step 9. Not in a transaction block; does not block writes.
  -- A failed build leaves an INVALID index. Undo, or clean up: DROP INDEX CONCURRENTLY <name>;
  CREATE INDEX CONCURRENTLY idx_orders_status_created
    ON orders (status, created_at);

  -- Aborts ANY longer statement of the role, migrations included, from its next session on.
  -- Undo: ALTER ROLE <role> RESET statement_timeout;
  ALTER ROLE app_user       SET statement_timeout = '30s';
  ALTER ROLE reporting_user SET statement_timeout = '5min';
  ```

  **Verification:** Step 9's plan uses the index; where the `pg_stat_statements` extension is loaded, `mean_exec_time` (`mean_time` on PostgreSQL 12 and earlier) of the statement falls; Step 2 shows no queue behind it.

### Cause D: Recurring deadlocks from inconsistent lock-acquisition order

**Statement:** Two or more application code paths modify the same tables or rows but acquire locks in different orders, so under concurrency they deadlock and PostgreSQL aborts one transaction with `ERROR: deadlock detected`.
**Chain:**
- root: Multiple code paths touch the same objects but acquire their locks in different orders (T1 locks R1 in A then wants R2 in B; T2 locks R2 in B then wants R1 in A).
- s1: Under concurrency each transaction waits on a lock the other holds, forming a cycle.
- s2: The deadlock detector wakes after `deadlock_timeout` (default 1s), spots the cycle, and aborts one of the transactions (which one is not predictable) with `ERROR: deadlock detected`; application retry hits the next concurrent collision and recurs.
- D: Recurring aborts and retries surface as elevated error rates and latency (see Symptom Recognition).
**Indicators:**
- s2: [Symptom] server log contains `ERROR: deadlock detected` lines.
- s2: [Step 5] `pg_stat_database.deadlocks` is non-zero and growing across successive checks.
- root: [Step 6] log `DETAIL:` lines show the same pair of queries / tables involved.
**Interventions:**
- **mitigation** (s2): read the detector's timeout; rely on application retry-with-backoff to absorb individual aborts.

  ```sql
  -- The deadlock check runs after a lock wait of deadlock_timeout (default 1s):
  SHOW deadlock_timeout;
  ```

  **Risk:** Low, read-only. The detector resolves each deadlock by aborting one side; retry-with-backoff catches the abort, but each abort wastes the losing transaction's work. **Duration:** Until the application-side fix is deployed — changing `deadlock_timeout` changes detection speed, not the deadlock, so this runbook does not change it. **Verification:** `SHOW deadlock_timeout` returns the configured value; aborts continue to self-resolve while the durable fix is deployed.
- **remediation** (root): make every multi-object code path acquire locks in one canonical order; enforce it in code review.

  ```sql
  -- Example: always lock account rows in ascending account_id order before transfer.
  BEGIN;
  SELECT * FROM accounts
  WHERE id IN (:src, :dst)
  ORDER BY id
  FOR UPDATE;

  UPDATE accounts SET balance = balance - :amount WHERE id = :src;
  UPDATE accounts SET balance = balance + :amount WHERE id = :dst;
  COMMIT;
  ```

  For queue-like workloads, replace explicit `LOCK TABLE` and `SELECT ... FOR UPDATE` with `FOR UPDATE SKIP LOCKED` so workers do not contend on the same head-of-queue row. **Verification:** server log stops emitting `deadlock detected` lines for the patched path; `pg_stat_database.deadlocks` plateaus within one traffic cycle.

### Cause E: Explicit LOCK TABLE in application code serialises traffic

**Statement:** Application code issues `LOCK TABLE ... IN ACCESS EXCLUSIVE MODE` (or `EXCLUSIVE`/`SHARE`) to coordinate work, but the lock blocks every concurrent writer of the table (and, with `ACCESS EXCLUSIVE`, every reader) until the holding transaction ends.
**Chain:**
- root: Application code uses `LOCK TABLE` (`ACCESS EXCLUSIVE`/`EXCLUSIVE`/`SHARE ROW EXCLUSIVE`) for application-level coordination (singleton job, leader election, cache rebuild) — the wrong tool for the job.
- s1: The strong table lock conflicts with other table-level locks (`ACCESS EXCLUSIVE` even conflicts with the `AccessShareLock` of a plain `SELECT`; weaker explicit modes still conflict with `RowExclusiveLock`).
- s2: While the lock is held, conflicting statements on the table queue until the transaction ends.
- D: Serialised traffic surfaces as latency and timeouts (see Symptom Recognition).
**Indicators:**
- s1: [Step 3] `AccessExclusiveLock`, `ExclusiveLock` or `ShareRowExclusiveLock` granted; [Step 2] the blocker is an application session.
- root: [Step 8] no DDL statement is active, yet a long-running session holds the strong table lock.
**Interventions:**
- **mitigation** (s2): cancel the lock-holding session to release the table (the application must be safe to retry).

  ```sql
  -- Identify the holder from Step 2 (blocking_pid, blocking_state), then:
  SELECT pg_cancel_backend(<pid>);
  -- Cancel only stops a running query. If blocking_state is 'idle in transaction':
  SELECT pg_terminate_backend(<pid>);
  ```

  **Risk:** Medium. The holder's transaction is rolled back and its client gets an error (terminate also closes the session); the application must be safe to retry. **Duration:** Immediate. **Verification:** re-run Step 3 — the strong `relation` lock from the application backend is gone; re-run Step 2 — no blocked sessions from the coordination path.
- **remediation** (root): replace `LOCK TABLE` with a targeted coordination primitive.

  ```sql
  -- (1) Application-level singleton: use a transaction-scoped advisory lock.
  BEGIN;
  SELECT pg_advisory_xact_lock(4711);   -- 4711: a bigint key the application reserves for this job
  -- ... do coordinated work, no other session can take the same key ...
  COMMIT;   -- lock auto-released

  -- (2) Queue / worker pattern: row-level lock that skips contended rows.
  SELECT id, payload
  FROM task_queue
  WHERE status = 'pending'
  ORDER BY created_at
  LIMIT 1
  FOR UPDATE SKIP LOCKED;

  -- (3) Per-row coordination: row-level FOR UPDATE on a sentinel row.
  SELECT * FROM job_leader WHERE name = 'cache-rebuild' FOR UPDATE;
  ```

  Advisory locks live in the same `pg_locks` view (`locktype = 'advisory'`) but never conflict with DML on real tables. **Verification:** re-run Step 3 — no more `ExclusiveLock`/`AccessExclusiveLock` from application backends; application throughput for the affected endpoint rises as parallelism is restored.

### Cause F: Bulk write locks a wide set of rows until it commits

**Statement:** One transaction updates, deletes or locks a very large number of rows at once; every row it touches stays locked until it ends, so each concurrent write to any of those rows waits for the whole bulk operation.
**Chain:**
- root: A backfill, purge or batch job changes many rows in one transaction instead of in small batches.
- s1: Each row changed is row-locked and stays locked until the transaction ends, so the locked set keeps growing during the run.
- s2: Transactions that update, delete or lock one of those rows wait for the bulk transaction to end, usually with `wait_event = 'transactionid'`; plain `SELECT`s are not blocked.
- D: The waiting writes surface as latency/timeouts (see Symptom Recognition).
**Indicators:**
- root: [Step 9] the blocker's plan shows a very large estimated `rows` below its `Update`/`Delete`/`LockRows` node (few rows from a `Seq Scan` with a `Filter` is a missing index, not this cause).
- s2: [Step 2] one `active` `blocking_pid` running that statement blocks several sessions that write the same table.
**Interventions:**
- **mitigation** (s1): ask the job's owner whether it can finish soon; if not, cancel it.

  ```sql
  -- <blocking_pid> from Step 2; check whose job it is and how long it has run:
  SELECT usename, application_name, now() - xact_start AS xact_age, query
  FROM pg_stat_activity WHERE pid = <blocking_pid>;
  SELECT pg_cancel_backend(<blocking_pid>);
  ```

  **Risk:** Medium. The statement fails with an error in the job's client and the whole transaction rolls back: everything it changed so far is lost and the job starts again from zero. **Duration:** Immediate, until the job is run again. **Verification:** re-run Step 2; nothing waits behind that pid.
- **remediation** (root): run the change in small batches, each its own transaction.

  ```sql
  -- Run outside BEGIN and repeat until it reports UPDATE 0. The WHERE must exclude rows already
  -- changed (here: status), or the loop never ends. id is the primary key.
  WITH batch AS (
    SELECT id FROM orders
    WHERE status = 'pending' AND order_date < DATE '2026-12-01'
    ORDER BY id
    LIMIT 5000
    FOR UPDATE
  )
  UPDATE orders SET status = 'shipped'
  FROM batch WHERE orders.id = batch.id;
  ```

  **Risk:** Each batch is final once committed: stopping midway leaves the change half applied, and there is no rollback. Confirm the application tolerates that, and save the ids and old values first if it may have to be reverted. **Verification:** during the run Step 2 shows at most short waits; Step 9 on the batch shows no more than 5000 rows.

### Cause G: Foreign-key checks wait on a locked parent row

**Statement:** An `UPDATE`/`INSERT` on a child table triggers a foreign-key check that acquires `FOR KEY SHARE` on the referenced parent row; while another transaction holds that row `FOR UPDATE`, every child write that references it waits.
**Chain:**
- root: A long parent-side transaction holds a `FOR UPDATE` row lock on a hot parent row (`SELECT ... FOR UPDATE`, a `DELETE`, or an `UPDATE` of a key column).
- s1: Each child INSERT/FK-column UPDATE acquires `FOR KEY SHARE` on the referenced parent row to prevent the key changing mid-transaction.
- s2: `FOR KEY SHARE` conflicts only with `FOR UPDATE`, not with the `FOR NO KEY UPDATE` of an ordinary `UPDATE`, so every concurrent child write blocks until the parent transaction ends.
- D: The serialised child writes surface as latency/timeouts (see Symptom Recognition).
**Indicators:**
- s2: [Step 2] blocked sessions are running INSERT/UPDATE on a child table; the blocker holds a lock on the parent.
- s1: [Step 4] the `RowShareLock` count is elevated on the parent relation.
**Interventions:**
- **mitigation** (root): find and cancel the long parent-side `FOR UPDATE` transaction; do not drop the FK as a panic measure.

  ```sql
  -- The parent-side blocker is blocking_pid in Step 2. Cancel its running query:
  SELECT pg_cancel_backend(<pid>);
  -- Cancel only stops a running query. If blocking_state is 'idle in transaction':
  SELECT pg_terminate_backend(<pid>);
  ```

  **Risk:** Medium. The parent-side transaction is rolled back and its client gets an error (terminate also closes the session). Do not drop the FK instead: that removes the integrity guarantee. **Duration:** Immediate. **Verification:** re-run Step 2 — child INSERT/UPDATE no longer blocks on the parent lock.
- **remediation** (root): keep the parent-side transaction short; where it does not change the key or delete the row, lock it with `SELECT ... FOR NO KEY UPDATE`, which does not block `FOR KEY SHARE`. Otherwise make the FK deferred where integrity at commit is enough.

  ```sql
  -- Make the FK deferred so the check runs at COMMIT rather than at statement time.
  -- The wait for a locked parent row moves to COMMIT; it is not removed.
  SET lock_timeout = '2s';
  ALTER TABLE order_items
    ALTER CONSTRAINT order_items_order_id_fkey DEFERRABLE INITIALLY DEFERRED;
  ```

  Deferred FKs still enforce integrity at commit time but report violations at `COMMIT` — application error handling must catch FK violations there, not just on the offending statement. `ALTER CONSTRAINT` changes the constraint in place (no drop, no re-validation) but takes a table lock on the child (assume `ACCESS EXCLUSIVE`), hence the `lock_timeout`. Undo: `ALTER CONSTRAINT ... NOT DEFERRABLE`. **Verification:** re-run Step 2 during the same workload — child INSERT/UPDATE statements no longer wait mid-transaction on parent locks.

### Cause Z: Unidentified

**Statement:** Diagnostic steps do not produce a clear signal — no obvious blocker in `pg_stat_activity`, no DDL in flight, no recurring deadlocks, no slow or bulk write in the way — yet the application reports query timeouts and lock-related latency.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the database SME/DBA on call.

  ```sql
  -- Snapshot the full lock and activity state for offline analysis:
  \copy (SELECT now() AS captured_at, * FROM pg_stat_activity) TO '/tmp/pg_stat_activity.csv' CSV HEADER
  \copy (SELECT now() AS captured_at, * FROM pg_locks)         TO '/tmp/pg_locks.csv' CSV HEADER

  -- Capture wait events over a short window to spot LWLock / IO contention:
  SELECT wait_event_type, wait_event, count(*)
  FROM pg_stat_activity
  WHERE backend_type = 'client backend'
    AND state = 'active'
  GROUP BY wait_event_type, wait_event
  ORDER BY count DESC;

  -- Inspect autovacuum activity (may hold ShareUpdateExclusiveLock):
  SELECT pid, now() - query_start AS dur, query
  FROM pg_stat_activity
  WHERE backend_type = 'autovacuum worker';
  ```

  Escalate to the database SRE/DBA on call with the snapshots above, the time window of the application incident, and the dominant `wait_event_type` / `wait_event` pair observed; add a follow-up runbook for the new failure mode once root cause is identified. **Risk:** Diagnostic only — no system-state change; the files hold query text, which can contain personal data. **Duration:** Read-only; safe to leave running. **Verification:** escalation acknowledged with snapshots attached; an incident review captures the new pattern.

## Prevention

1. **Set `idle_in_transaction_session_timeout` server-wide.** Configure to `5min` via `ALTER SYSTEM`. Automatically terminates abandoned transactions before they can pile up lock waiters; it ends any session idle in a transaction that long, operators and batch jobs included.
2. **Set `lock_timeout` on DDL sessions and migration tooling.** A 2–5 second `SET lock_timeout` in every migration script means a stuck migration fails fast instead of head-of-queueing every reader on the table. Do not apply it to `CREATE INDEX CONCURRENTLY` or `REINDEX ... CONCURRENTLY`, whose waits for older transactions would then fail the build and leave an INVALID index.
3. **Set `statement_timeout` per role.** `ALTER ROLE app_user SET statement_timeout = '30s'`; `ALTER ROLE reporting_user SET statement_timeout = '5min'`. Caps the blast radius of a single runaway query; applies from the role's next session and aborts any longer statement.
4. **Enable `log_lock_waits = on`.** Logs one line per lock wait exceeding `deadlock_timeout` (default 1 s). Cheap, low-volume, and indispensable for post-incident analysis.
5. **Enforce consistent lock-acquisition order in code review.** Document the canonical order (e.g., "always lock accounts in ascending `id` order before transfer"); require all multi-row update paths to use `ORDER BY ... FOR UPDATE`.
6. **Use `CREATE INDEX CONCURRENTLY` and `REINDEX CONCURRENTLY` for online schema changes (`REINDEX CONCURRENTLY` needs PostgreSQL 12+).** They take significantly longer than the plain forms but keep readers and writers unblocked.
7. **Prefer `ADD CONSTRAINT ... NOT VALID` followed by `VALIDATE CONSTRAINT`.** Splits a single `AccessExclusiveLock` operation into a quick metadata-only catalog change plus a longer `SHARE UPDATE EXCLUSIVE` scan that does not block DML.
8. **Replace `LOCK TABLE` with advisory locks or `FOR UPDATE SKIP LOCKED`.** Application-level coordination should never reach for table-wide locks.
9. **Alert on lock waits.** Fire when `count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND now() - query_start > interval '10 seconds'` is non-zero for more than two consecutive minutes.
10. **Monitor `pg_stat_database.deadlocks`.** Any non-zero increment is worth a post-hoc review; sustained growth is an open bug in application lock ordering.
11. **Run bulk `UPDATE`/`DELETE` in small batches.** Commit each batch (a few thousand rows) so that row locks are released between them.

## Sources

- [PostgreSQL Documentation: Explicit Locking](https://www.postgresql.org/docs/current/explicit-locking.html) — Priority 1. Authoritative for the table-level lock conflict matrix (`AccessShareLock` through `AccessExclusiveLock`), row-level lock modes, advisory locks, and the consistent-ordering recommendation for deadlock prevention.
- [PostgreSQL Documentation: pg_locks View](https://www.postgresql.org/docs/current/view-pg-locks.html) — Priority 1. Authoritative for `pg_locks` columns (`locktype`, `mode`, `granted`, `pid`, `waitstart`) and the recommended use of `pg_blocking_pids()` over manual `pg_locks` self-joins.
- [PostgreSQL Documentation: The Cumulative Statistics System](https://www.postgresql.org/docs/current/monitoring-stats.html) — Priority 1. Authoritative for `pg_stat_activity` columns (`state`, `wait_event_type`, `wait_event`, `xact_start`, `state_change`, `backend_type`) and `pg_stat_database.deadlocks`.
- [PostgreSQL Documentation: Lock Management Configuration](https://www.postgresql.org/docs/current/runtime-config-locks.html) — Priority 1. Authoritative for `deadlock_timeout` (default 1 s), `max_locks_per_transaction` (default 64 through PostgreSQL 18, 128 on the current page), and `log_lock_waits` interaction with `deadlock_timeout`.
- [PostgreSQL Documentation: Client Connection Defaults](https://www.postgresql.org/docs/current/runtime-config-client.html) — Priority 1. Authoritative for `lock_timeout`, `statement_timeout`, `idle_in_transaction_session_timeout`, `idle_session_timeout` (PG 14+), and `transaction_timeout` (PG 17+) semantics, defaults, and interaction rules.
- [PostgreSQL Documentation: ALTER TABLE](https://www.postgresql.org/docs/current/sql-altertable.html) — Priority 1. Authoritative for which `ALTER TABLE` clauses take `AccessExclusiveLock` vs `SHARE UPDATE EXCLUSIVE` vs `SHARE ROW EXCLUSIVE`, the `ADD COLUMN ... DEFAULT` metadata-only fast path, and `ADD CONSTRAINT ... NOT VALID` / `VALIDATE CONSTRAINT` split.
- [PostgreSQL Documentation: CREATE INDEX](https://www.postgresql.org/docs/current/sql-createindex.html) — Priority 1. Authoritative for `CONCURRENTLY`, its waits, and the INVALID index a failed build leaves.
- [PostgreSQL Documentation: UPDATE](https://www.postgresql.org/docs/current/sql-update.html) — Priority 1. Authoritative for the lock contention caused by updates of many rows and for the batch pattern (CTE with `LIMIT` and `FOR UPDATE`).
- [PostgreSQL Documentation: EXPLAIN](https://www.postgresql.org/docs/current/sql-explain.html) — Priority 1. Authoritative for plan output without executing the statement, and for `GENERIC_PLAN` (PG 16+).
- [PostgreSQL Wiki: Lock Monitoring](https://wiki.postgresql.org/wiki/Lock_Monitoring) — Priority 2 (community wiki, not vendor documentation; no claim in this runbook rests on it). Community-maintained collection of lock-monitoring queries, including the `pg_blocking_pids()` join used in Step 2 and notes on log-based detection via `log_lock_waits`.
