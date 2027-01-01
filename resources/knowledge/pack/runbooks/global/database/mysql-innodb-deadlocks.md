---
id: "mysql-innodb-deadlocks"
title: "MySQL InnoDB Deadlocks"
domain: database
service: mysql
symptom_class: [latency, timeout]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [innodb, deadlock, locking, transactions, isolation-level]
difficulty: intermediate
---

## Symptom Recognition

- Application receives MySQL error 1213: `Deadlock found when trying to get lock; try restarting transaction`
- Transaction retry rates increase in application metrics; write throughput drops
- Elevated query latency on write-heavy tables during peak traffic
- `SHOW ENGINE INNODB STATUS` shows a non-empty `LATEST DETECTED DEADLOCK` section
- The deadlock counter is incrementing: `lock_deadlocks` in `INFORMATION_SCHEMA.INNODB_METRICS` on MySQL (MySQL has no `Innodb_deadlocks` status variable), the `Innodb_deadlocks` status counter on MariaDB 10.5+
- Error log entries with `RECORD LOCKS ... lock_mode X ... waiting` (when `innodb_print_all_deadlocks = ON`), and the headings `HOLDS THE LOCK(S)` / `WAITING FOR THIS LOCK TO BE GRANTED` when `log_error_verbosity = 3` as well
- Connection pool exhaustion or client timeouts caused by retried transactions backing up

## Applicability

Applies to MySQL 8.0+ (self-managed), Amazon RDS for MySQL, Amazon Aurora MySQL, Google Cloud SQL for MySQL, and MariaDB 10.3+ using the InnoDB storage engine. The commands are written for MySQL 8.0+.

On MariaDB:

- Steps 3 and 4 do not run as written, because MariaDB's Performance Schema has no `data_locks` or `data_lock_waits` table. Use `information_schema.INNODB_LOCK_WAITS` (`REQUESTING_TRX_ID`, `BLOCKING_TRX_ID`) joined to `INNODB_TRX`, and `information_schema.INNODB_LOCKS` (`LOCK_TRX_ID`, `LOCK_MODE`, `LOCK_TYPE`, `LOCK_TABLE`, `LOCK_INDEX`).
- The isolation variable of Step 5 and of Cause B's `SET GLOBAL` is `tx_isolation` before MariaDB 11.1.1.
- The `Innodb_deadlocks` status counter exists from MariaDB 10.5.0.
- The lock strings quoted in the Causes are those of MySQL 8.0's output.

On managed services the administrative account does not hold every privilege below: change server variables through the provider's parameter group (Amazon) or instance flags (Cloud SQL) instead of `SET GLOBAL` and `my.cnf`, read the error log through the provider's console or CLI, and on Amazon RDS end a session with `CALL mysql.rds_kill(<thread_id>);`.

Required access: MySQL account with `PROCESS` (for `SHOW ENGINE INNODB STATUS`, `INNODB_TRX` and `INNODB_METRICS`), `SELECT` on `performance_schema.data_locks` and `data_lock_waits`, `SYSTEM_VARIABLES_ADMIN` (or the deprecated `SUPER`) to set global variables, and `CONNECTION_ADMIN` (or `SUPER`) to `KILL` another account's thread. Read access to the MySQL error log is required for Step 2.

Tools needed: `mysql` CLI client with its credentials in an option file or login path (never a password on the command line), access to the application source or ORM query log.

## Diagnostic Steps

### Step 1: Capture the latest deadlock

Capture the most recent deadlock in full detail.

```bash
mysql -e "SHOW ENGINE INNODB STATUS\G" | awk '/^LATEST DETECTED DEADLOCK/{f=1} /^TRANSACTIONS$/{f=0} f'
```

Expected output: A block with `*** (1) TRANSACTION:` and `*** (2) TRANSACTION:` sections, each followed by `*** (N) HOLDS THE LOCK(S):` and `*** (N) WAITING FOR THIS LOCK TO BE GRANTED:`, listing the SQL statements, the index and table of each lock, the lock description, and the `*** WE ROLL BACK TRANSACTION (N)` line identifying the victim. The lock description is `lock_mode X` or `lock mode S` followed by nothing (next-key lock), `locks gap before rec` or `locks rec but not gap`, then `insert intention` and `waiting` where they apply. The strings `X,GAP` and `S,GAP` belong to `performance_schema.data_locks` (Step 4), not to this output. No output means no deadlock has been recorded since the server started.

### Step 2: Log and count deadlock events

Read the current settings, enable logging of all deadlock events, and count the events logged.

```bash
mysql -e "SELECT @@GLOBAL.innodb_print_all_deadlocks, @@GLOBAL.log_error_verbosity, @@GLOBAL.log_error;"
mysql -e "SET GLOBAL innodb_print_all_deadlocks = ON;"
grep -c "Transactions deadlock detected" /var/log/mysql/error.log   # use the path shown by @@log_error
```

Expected output: The number of deadlocks logged since the setting was turned on (one heading line per deadlock). The heading and the `*** (N)` titles are written with INFORMATION priority, so they reach the log only when `log_error_verbosity` is 3. At the default, 2, the count stays 0 even while deadlocks occur and the log holds only the transaction and `RECORD LOCKS` lines; use the counter of Step 8 to count. `SET GLOBAL` does not survive a restart. Every deadlock adds lines to the log: set the variable back to the value read first when finished (default `OFF`).

### Step 3: Inspect the lock-wait graph

Inspect the current lock-wait graph to identify blocking transactions.

```bash
mysql -e "
SELECT
  r.trx_id AS waiting_trx,
  r.trx_mysql_thread_id AS waiting_thread,
  r.trx_query AS waiting_query,
  b.trx_id AS blocking_trx,
  b.trx_mysql_thread_id AS blocking_thread,
  b.trx_query AS blocking_query,
  TIMESTAMPDIFF(SECOND, r.trx_wait_started, NOW()) AS wait_sec
FROM performance_schema.data_lock_waits w
JOIN information_schema.innodb_trx b ON b.trx_id = w.BLOCKING_ENGINE_TRANSACTION_ID
JOIN information_schema.innodb_trx r ON r.trx_id = w.REQUESTING_ENGINE_TRANSACTION_ID;
"
```

Expected output: Rows pairing each waiting transaction with its blocker, including the SQL text and wait duration in seconds. Empty result means no current lock waits.

### Step 4: List granted InnoDB locks

List all granted InnoDB locks to identify gap locks and excessive lock scope.

```bash
mysql -e "
SELECT engine_transaction_id, lock_type, lock_mode, object_schema, object_name, index_name
FROM performance_schema.data_locks
WHERE lock_status = 'GRANTED'
ORDER BY engine_transaction_id, object_name;
"
```

Expected output: TABLE-level intent locks (IS, IX) plus RECORD-level row locks. Rows showing `lock_mode` values of `X,GAP` or `S,GAP` are gap locks; a plain `X` or `S` on a RECORD row is a next-key lock, which also covers the gap; `X,REC_NOT_GAP` / `S,REC_NOT_GAP` lock the record only. Gap locks are taken for searches and scans under `REPEATABLE READ` (and `SERIALIZABLE`); under `READ COMMITTED` only for foreign-key and duplicate-key checks.

### Step 5: Check the isolation level

Check the transaction isolation level in effect.

```bash
mysql -e "SELECT @@GLOBAL.transaction_isolation, @@SESSION.transaction_isolation;"
```

Expected output: Both values typically `REPEATABLE-READ`. The session value is that of this new `mysql` connection, so it equals the global one; an application session can differ (it can set its own level). If the level is `READ-COMMITTED`, gap locking is already disabled for searches and scans in the sessions that use it.

### Step 6: Find long-running transactions

Identify long-running transactions holding locks.

```bash
mysql -e "
SELECT trx_id, trx_state,
  TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS duration_sec,
  trx_rows_locked, trx_rows_modified, trx_query
FROM information_schema.innodb_trx
WHERE trx_state = 'RUNNING'
ORDER BY trx_started ASC;
"
```

Expected output: Running transactions with their age, locked row counts, and current SQL. Rows with `trx_query = NULL` and high `duration_sec` indicate idle-in-transaction connections holding locks without executing statements.

### Step 7: Examine the query execution plan

Examine the execution plan of the queries from Step 1 to detect full-table-scan locking.

```bash
mysql -e "EXPLAIN <query_from_step1_deadlock_output>\G"
```

Replace `<query_from_step1_deadlock_output>` with the actual SQL from the deadlock output. Expected output: The `type` column shows `ALL` (full table scan), `range`, `ref`, or `eq_ref`. The `rows` column shows the estimated number of rows examined, a fair guide to the number locked.

### Step 8: Sample deadlock counter growth

Sample deadlock counter growth rate to quantify severity.

```bash
# MySQL:
mysql -e "SELECT * FROM INFORMATION_SCHEMA.INNODB_METRICS WHERE NAME = 'lock_deadlocks'\G"
# MariaDB 10.5+:
mysql -e "SHOW GLOBAL STATUS LIKE 'Innodb_deadlocks';"
# Both:
mysql -e "SHOW GLOBAL STATUS LIKE 'Innodb_row_lock_waits';"
mysql -e "SHOW GLOBAL STATUS LIKE 'Innodb_row_lock_time_avg';"
```

Expected output: Cumulative counters. Record these values and re-run after 5 minutes. A rising deadlock count (the `COUNT` column of `lock_deadlocks` on MySQL, `Innodb_deadlocks` on MariaDB 10.5+) confirms ongoing deadlocks. On MySQL, `SHOW GLOBAL STATUS LIKE 'Innodb_deadlocks'` returns an empty result, which does not mean there are no deadlocks. As a rule of thumb, `Innodb_row_lock_time_avg` (milliseconds) above 1000 indicates long lock contention even between deadlock events.

## Causes

### Cause A: Inconsistent Lock Acquisition Order

**Statement:** Two or more transactions acquire locks on the same rows or tables in opposite order, creating a circular wait that InnoDB resolves by rolling back a victim.
**Chain:**
- root: Application code paths write to the same rows/tables in uncoordinated, opposite orders.
- s1: Transaction A locks row 1 then waits for row 2 while Transaction B holds row 2 and waits for row 1.
- s2: A circular lock-wait cycle forms that neither transaction can break.
- D: InnoDB detects the cycle and rolls back the victim, surfacing error 1213 (Symptom Recognition).
**Indicators:**
- s1: [Step 1] Deadlock output shows Transaction 1 holding a lock on table/index X and waiting on table/index Y, while Transaction 2 holds on Y and waits on X.
- root: [Step 1] The two SQL statements access the same set of tables in a different sequence.
- s2: [Step 1] Deadlock output reports the circular hold/wait relationship (true of every deadlock: it confirms s2 and does not by itself separate this Cause from the others; the root indicator does).
**Interventions:**
- **remediation** (root): Ensure all code paths that write to multiple rows or tables do so in the same deterministic order (e.g., alphabetical by table, ascending by PK). Use stored procedures to enforce ordering when multiple code paths share the same data.

  **Verification:** Monitor the deadlock counter (Step 8: `lock_deadlocks` in `INNODB_METRICS`) for 1 hour after deployment. It should stop incrementing or grow significantly slower.
- **mitigation** (root): Enforce a deterministic write order within each transaction (lower PK first, then higher PK) as a code change ahead of full rollout.

  ```sql
  -- Enforce alphabetical table order and ascending PK order within each table
  BEGIN;
  UPDATE accounts SET balance = balance - 100 WHERE id = 1;  -- lower PK first
  UPDATE accounts SET balance = balance + 100 WHERE id = 2;  -- higher PK second
  COMMIT;
  ```

  **Risk:** None — this is a code change only; no production data is affected until the new code is deployed. **Duration:** Permanent after application deployment; no server restart required. **Verification:** Monitor the deadlock counter (Step 8: `lock_deadlocks` in `INNODB_METRICS`) after deploy; it should stop incrementing for this access pattern.

### Cause B: Gap Locks Under REPEATABLE READ

**Statement:** InnoDB's default REPEATABLE READ isolation uses next-key locks (record + gap) that conflict with concurrent inserts into the same index range, producing deadlocks.
**Chain:**
- root: The instance runs under REPEATABLE READ, so range reads take next-key (record + gap) locks.
- s1: A `SELECT ... FOR UPDATE` or ranged `UPDATE` holds gap locks across the scanned index range.
- s2: A concurrent `INSERT` into that gap needs an insert-intention lock that conflicts with the held gap lock.
- s3: Two transactions each hold gap locks the other's insert requires, forming a circular wait.
- D: InnoDB detects the cycle and raises error 1213 (Symptom Recognition).
**Indicators:**
- s1: [Step 4] `lock_mode` values of `X,GAP` or `S,GAP` appear in `performance_schema.data_locks`.
- root: [Step 5] `@@GLOBAL.transaction_isolation` is `REPEATABLE-READ`.
- s2: [Step 1] One transaction waits for a lock printed `lock_mode X locks gap before rec insert intention waiting`; the lock it waits behind is printed with `locks gap before rec`, or as plain `lock_mode X` / `lock mode S` (next-key, covers the gap). Only this indicator separates this Cause: s1 and root hold on any instance at the default isolation level.
**Interventions:**
- **remediation** (root): Persist `READ COMMITTED` in the server config so gap and next-key locks are not taken on range reads. Try the mitigation below first: its precondition (`binlog_format`) and its Risk apply here too.

  ```ini
  # /etc/mysql/my.cnf or /etc/my.cnf
  [mysqld]
  transaction-isolation = READ-COMMITTED
  ```

  **Verification:** After the restart, re-run Step 4: no `X,GAP` / `S,GAP` entries for non-FK range queries. (Instance-wide; the file is read at a MySQL restart, which interrupts service. Rollback: restore the previous line and restart.)
- **mitigation** (root): Switch the runtime global isolation level to `READ COMMITTED` without a restart.

  ```bash
  # Record both values. Do not switch while binlog_format is STATEMENT.
  mysql -e "SELECT @@GLOBAL.transaction_isolation, @@GLOBAL.binlog_format;"
  mysql -e "SET GLOBAL transaction_isolation = 'READ-COMMITTED';"
  ```

  **Risk:** Moderate — phantom and non-repeatable reads become possible; test application correctness first. Only row-based binary logging works with this level: under `STATEMENT`, InnoDB writes fail. Gap locks remain for foreign-key and duplicate-key checks. **Duration:** Connections opened after the change; existing sessions keep their level until they reconnect. Lost at restart unless persisted. **Verification:** Re-run Step 4 as above. Rollback: set `transaction_isolation` back to the recorded value (default `REPEATABLE-READ`).

### Cause C: Missing or Suboptimal Index Causes Excessive Row Locking

**Statement:** A write query without a selective index performs a full or broad table scan, locking far more rows than the operation requires and raising deadlock collision probability.
**Chain:**
- root: A write query's `WHERE` clause has no selective index to satisfy it.
- s1: InnoDB executes the query as a full or broad table scan (`type: ALL`).
- s2: Every examined row is locked with an X or next-key lock, massively expanding the lock footprint.
- s3: A concurrent transaction is now likely to need one of the over-locked rows, forming a circular wait.
- D: InnoDB detects the cycle and raises error 1213 (Symptom Recognition).
**Indicators:**
- s1: [Step 7] `EXPLAIN` shows `type: ALL` or `type: index` for the query from the deadlock output.
- s2: [Step 7] `rows` estimate is a large fraction of the total table row count.
**Interventions:**
- **remediation** (root): Add a selective index on the filtered column so the query stops scanning (and locking) the whole table. Run Step 6 first and do not start the `ALTER` while a long-running or idle transaction is open.

  ```bash
  mysql -e "SET SESSION lock_wait_timeout = 10; ALTER TABLE <table> ADD INDEX <index_name> (<column>), ALGORITHM=INPLACE, LOCK=NONE;"
  ```

  **Risk:** Low to moderate — reads and writes continue while the index is built, but the `ALTER` needs a brief exclusive metadata lock: a transaction that has used the table makes it wait, and while it waits every new transaction on the table queues behind it. `lock_wait_timeout` (here 10 s, default one year) bounds that wait; the `ALTER` then fails and changes nothing. It also fails, rather than falls back, where `LOCK=NONE` is not possible (`FULLTEXT`, `SPATIAL`). The index adds write overhead and disk use. Rollback: `ALTER TABLE <table> DROP INDEX <index_name>;`.
  **Verification:** Re-run `EXPLAIN <query>` from Step 7. `type` should change to `ref`, `eq_ref` or `range` and `rows` should drop to about the matching rows. Monitor the deadlock counter (Step 8: `lock_deadlocks` in `INNODB_METRICS`) over the next hour.

### Cause D: Long-Running or Idle-in-Transaction Sessions Holding Locks

**Statement:** A transaction that holds locks for an extended period — running a slow query or sitting idle — blocks other transactions long enough to create deadlock cycles.
**Chain:**
- root: A transaction holds row locks for an extended period (slow query, or idle-in-transaction awaiting external I/O or user input).
- s1: Concurrent transactions needing those rows wait for the long-held locks instead of completing.
- s2: Two such transactions each hold a lock the other needs, and neither times out.
- D: InnoDB detects the cycle and raises error 1213 (Symptom Recognition).
**Indicators:**
- root: [Step 6] Rows show `duration_sec` above 5 seconds with non-zero `trx_rows_locked`.
- root: [Step 6] Rows show `trx_query = NULL` (idle-in-transaction) with high `duration_sec`.
- s1: [Step 3] `blocking_query` is NULL for the blocking thread (idle-in-transaction).
**Interventions:**
- **remediation** (root): Commit or roll back before any wait for external I/O or user input (application change), and let the server close connections left idle.

  ```sql
  -- Record first: these values are the rollback
  SELECT @@GLOBAL.wait_timeout, @@GLOBAL.interactive_timeout;
  -- Closes EVERY connection idle for 60 s, in a transaction or not
  -- (MySQL has no idle-in-transaction timeout):
  SET GLOBAL wait_timeout = 60;
  SET GLOBAL interactive_timeout = 60;
  ```

  **Risk:** Instance-wide. Idle pooled connections are closed too, and a closed session's open transaction is rolled back: set the pool's idle timeout below this value first. Lost at restart unless set with `SET PERSIST` or in `my.cnf`. Rollback: the recorded values (default 28800 each). **Verification:** Applies to sessions opened after the change; once the application has reconnected, re-run Step 6: rows with `trx_query = NULL` should not outlast `wait_timeout` after their last statement. A transaction that keeps issuing statements is not closed. The deadlock counter (Step 8) should stop incrementing.
- **mitigation** (root): Kill the one blocking thread named by Step 3.

  ```bash
  # Who is it, and how much would be rolled back (trx_rows_modified in Step 6)?
  mysql -e "SELECT * FROM information_schema.PROCESSLIST WHERE ID = <blocking_thread_id>\G"
  mysql -e "KILL <blocking_thread_id>;"
  ```

  **Risk:** Moderate — the transaction is rolled back and its uncommitted work is lost; the client gets a connection error and must reconnect and redo it. Do not kill a `system user` thread (replication) or a session whose owner you cannot identify. **Duration:** Locks are released when the rollback ends, which takes longer the more rows were modified. **Verification:** Re-run Step 3; the blocking thread no longer appears and the waiting transactions proceed.

### Cause E: Foreign Key Constraint Checks Acquiring Parent-Table Locks

**Statement:** InnoDB takes shared locks on parent-table rows during foreign key validation, which can conflict with concurrent exclusive locks on those same parent rows.
**Chain:**
- root: A child-row insert/update triggers FK validation that reads the referenced parent row.
- s1: InnoDB acquires a shared (S) lock on the parent row to verify the constraint.
- s2: A second transaction inserting a child of the same parent takes the same S lock: two S locks on one row do not conflict.
- s3: The transactions also write the parent row (for example a counter on it) after the child row, so each waits for the X lock while the other holds the S lock: a circular wait.
- D: InnoDB detects the cycle and raises error 1213 (Symptom Recognition).
**Indicators:**
- s1: [Step 1] Deadlock output shows one transaction holding or waiting for a shared lock (printed `lock mode S`, with a space) on a parent-table row while the other holds or waits for an exclusive lock (`lock_mode X`) on the same row.
- s2: [Step 4] A transaction that has so far written only the child table holds a granted shared `RECORD` lock (`S` or `S,REC_NOT_GAP`) on the parent table. (`IX` is a table-level intention lock any writer takes; it is not the evidence.)
**Interventions:**
- **remediation** (root): In every transaction that writes a child row and also its parent, take the exclusive lock on the parent row first. They then queue on that row instead of holding S locks and waiting for X. (Ordering the inserts is no fix: MySQL checks foreign keys immediately, so child-before-parent already fails.)

  ```sql
  BEGIN;
  SELECT id FROM parent_table WHERE id = 42 FOR UPDATE;       -- exclusive lock first
  INSERT INTO child_table (parent_id, ...) VALUES (42, ...);
  UPDATE parent_table SET child_count = child_count + 1 WHERE id = 42;
  COMMIT;
  ```

  **Risk:** Low — a code change. Writers of one parent row run one after the other: keep the transaction short, and add no `FOR UPDATE` where the parent is never written. **Verification:** Monitor the deadlock counter (Step 8: `lock_deadlocks` in `INNODB_METRICS`) for 1 hour after deployment.
- **defensive_fix** (s1): For a bulk load only, of data already known to satisfy the constraint, skip the check in the loading session.

  ```sql
  SET SESSION foreign_key_checks = 0;   -- this session only; never SET GLOBAL
  -- <bulk insert child rows>
  SET SESSION foreign_key_checks = 1;
  -- Must return no row:
  SELECT c.parent_id FROM child_table c LEFT JOIN parent_table p ON p.id = c.parent_id
  WHERE c.parent_id IS NOT NULL AND p.id IS NULL;
  ```

  **Risk:** Turning the check back on does NOT verify the rows loaded meanwhile: orphan child rows stay, silently, hence the last query. Run no `DROP TABLE` or `DROP SCHEMA` in the session meanwhile: referenced tables would be dropped. **Verification:** The last query returns no row.

### Cause F: Bulk DML Operations Competing With Concurrent Transactions

**Statement:** A single large INSERT, UPDATE, or DELETE holds row locks across a wide range for the full transaction, colliding with concurrent transactions that need any of those rows.
**Chain:**
- root: A bulk INSERT/UPDATE/DELETE affecting thousands of rows runs as a single transaction.
- s1: It acquires and holds all its row locks until commit, across a wide range for seconds to minutes.
- s2: During that window a concurrent transaction acquires a subset of the same locks in a different order.
- s3: The two transactions form a circular wait over the overlapping locked rows.
- D: InnoDB detects the cycle and raises error 1213 (Symptom Recognition).
**Indicators:**
- s1: [Step 6] A transaction shows very high `trx_rows_modified` (thousands or more) and elevated `duration_sec`.
- root: [Step 1] Deadlock output involves a query with no `WHERE` clause or a very broad range predicate.
**Interventions:**
- **remediation** (root): Break bulk operations into 500–1000 row transactions with COMMIT between batches to release locks and allow interleaving.

  **Verification:** Run Step 6 during the next bulk operation. `trx_rows_modified` for any single transaction should stay at or below the batch size. Confirm the deadlock counter (Step 8: `lock_deadlocks` in `INNODB_METRICS`) does not spike during bulk jobs.
- **mitigation** (s1): Batch the bulk DML in chunks of 1000 rows with an explicit COMMIT between batches.

  ```sql
  -- Example: a purge job that already deletes these rows in one transaction.
  -- First count what matches. The data's owner decides: without their agreement to
  -- delete exactly these rows, do not create or call the procedure.
  SELECT COUNT(*) FROM <large_table> WHERE status = 'expired';
  -- WHILE is valid only inside a stored program: run the loop from a procedure
  -- (as here) or write the same loop in the application or job script.
  DELIMITER //
  CREATE PROCEDURE purge_expired()
  BEGIN
    DECLARE deleted INT DEFAULT 1;
    WHILE deleted > 0 DO
      DELETE FROM <large_table> WHERE status = 'expired' LIMIT 1000;
      SET deleted = ROW_COUNT();
      COMMIT;
    END WHILE;
  END//
  DELIMITER ;
  CALL purge_expired();   -- not inside an open transaction: it commits
  ```

  **Risk:** The rows are deleted for good: each batch is committed and cannot be rolled back, only restored from a backup. The job is no longer one transaction: if it fails part-way the earlier batches stay applied, and other sessions see the intermediate state. Use it only for a job that can safely be re-run to the end. **Duration:** Permanent after application or script change; no server configuration needed. **Verification:** Run Step 6 during the batched job; `trx_rows_modified` per transaction should stay at or below the batch size (1000).

### Cause Z: Unidentified Deadlock Pattern

**Statement:** The deadlock cannot be attributed to a known lock ordering, isolation level, index, session lifetime, foreign key, or bulk operation pattern.
**Chain:**
- root: The deadlock output matches none of the documented patterns (Causes A–F).
- D: An unclassified circular wait surfaces as error 1213 (Symptom Recognition) and requires SME escalation.
**Indicators:**
- root: [Default] None of Causes A–F patterns match the deadlock output from Step 1.
**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot and add application-level retry, then escalate to a DBA or MySQL support.

  ```python
  # Implement error-1213 retry with exponential backoff in the application:
  import time
  MAX_RETRIES = 3
  for attempt in range(MAX_RETRIES):
      try:
          conn.begin()
          # execute transaction statements
          conn.commit()
          break
      except Exception as e:
          conn.rollback()
          if getattr(e, 'errno', None) == 1213 and attempt < MAX_RETRIES - 1:
              time.sleep(0.1 * (2 ** attempt))
              continue
          raise
  ```

  **Risk:** Low — InnoDB has rolled the victim's whole transaction back, so the whole transaction can be issued again; keep calls with effects outside the database (payments, e-mails) out of the retried block, or they are repeated. **Duration:** Immediate after application deployment; covers all deadlock patterns regardless of root cause. **Verification:** Confirm application error logs no longer surface unhandled error 1213 exceptions; escalate with the full `SHOW ENGINE INNODB STATUS` output, the application query log, and `performance_schema.data_locks` snapshots from the deadlock window.

## Prevention

1. **Enforce consistent lock ordering** — Establish a coding convention that all transactions access tables and rows in the same deterministic order (e.g., alphabetical by table name, ascending by primary key). Enforce in code review and stored procedures.

2. **Keep transactions as short as possible** — Commit immediately after completing related changes. Move external API calls, file I/O, and user interaction outside transaction boundaries. Never hold an open transaction while waiting for user input.

3. **Implement retry logic for all database clients** — All client code must catch error 1213 and retry with exponential backoff (100 ms, 200 ms, 400 ms). This is mandatory regardless of other prevention measures, as some deadlock rate is unavoidable in concurrent systems.

4. **Index the columns locking statements filter on** — Every `SELECT ... FOR UPDATE`, `UPDATE`, and `DELETE` should find its rows through a selective index. Run `EXPLAIN` on all write queries regularly and add indexes where `type: ALL` appears.

5. **Use READ COMMITTED unless REPEATABLE READ is required** — `READ COMMITTED` removes gap and next-key locks for searches and index scans (they remain for foreign-key and duplicate-key checks) and requires row-based binary logging. Only switch to `REPEATABLE READ` when the application genuinely needs repeatable reads or phantom-row prevention.

6. **Batch large write operations** — Break any INSERT/UPDATE/DELETE affecting more than 1000 rows into smaller transactions with explicit COMMIT between batches (500–1000 rows per batch).

7. **Set idle-connection timeouts** — MySQL has no idle-in-transaction timeout. `wait_timeout` and `interactive_timeout` (for example 60–120 seconds; the connection pool's own idle timeout must be lower) close every connection that stays idle that long, which also ends sessions that opened a transaction and went idle.

8. **Monitor deadlock rate continuously** — Track `lock_deadlocks` from `INFORMATION_SCHEMA.INNODB_METRICS` (`Innodb_deadlocks` on MariaDB 10.5+) and `Innodb_row_lock_time_avg` in Prometheus (`mysqld_exporter`) or CloudWatch. Alert on a deadlock rate above your historical baseline.

9. **Enable slow query log proactively** — Slow queries hold locks longer and increase deadlock probability (defaults `OFF` and 10 seconds; `SET GLOBAL` is lost at restart, the new `long_query_time` reaches only connections opened afterwards, and the log grows on disk):

   ```bash
   mysql -e "SET GLOBAL slow_query_log = ON; SET GLOBAL long_query_time = 1;"
   ```

10. **Stress-test write-heavy workloads before deployment** — Use `sysbench` or `mysqlslap` to simulate realistic concurrency levels and expose deadlock-prone access patterns in staging.

## Sources

- [MySQL 8.0 Reference Manual — InnoDB Deadlocks](https://dev.mysql.com/doc/refman/8.0/en/innodb-deadlocks.html) — deadlock detection mechanism, `innodb_deadlock_detect`, `innodb_print_all_deadlocks`, `innodb_lock_wait_timeout`; priority 1
- [MySQL 8.0 Reference Manual — How to Minimize and Handle Deadlocks](https://dev.mysql.com/doc/refman/8.0/en/innodb-deadlocks-handling.html) — retry logic recommendation, consistent lock ordering, transaction size, isolation level, index guidance; priority 1
- [MySQL 8.0 Reference Manual — InnoDB Locking](https://dev.mysql.com/doc/refman/8.0/en/innodb-locking.html) — shared/exclusive locks, gap locks, next-key locks, insert-intention locks, lock compatibility matrix, isolation-level comparison; priority 1
- [MySQL 8.0 Reference Manual — An InnoDB Deadlock Example](https://dev.mysql.com/doc/refman/8.0/en/innodb-deadlock-example.html) — the deadlock output, the error log output and the `lock_deadlocks` counter; priority 1
- [MySQL 8.0 Reference Manual — Online DDL Performance and Concurrency](https://dev.mysql.com/doc/refman/8.0/en/innodb-online-ddl-performance.html) — metadata locks taken by an online `ALTER TABLE`; priority 1
- [MySQL 8.0 Reference Manual — FOREIGN KEY Constraint Differences](https://dev.mysql.com/doc/refman/8.0/en/ansi-diff-foreign-keys.html) — shared locks taken by foreign-key checks, and that checks are immediate; priority 1
- [MySQL 8.0 Reference Manual — Locking Reads](https://dev.mysql.com/doc/refman/8.0/en/innodb-locking-reads.html) — a shared lock followed by an update of the same row deadlocks; take `FOR UPDATE` first; priority 1
