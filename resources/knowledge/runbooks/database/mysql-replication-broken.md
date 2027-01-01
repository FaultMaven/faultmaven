---
id: mysql-replication-broken
title: "MySQL Replication Broken"
domain: database
service: mysql
symptom_class:
  - replication_lag
  - service_unavailable
severity: critical
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags:
  - mysql
  - replication
  - gtid
  - relay-log
  - innodb
difficulty: advanced
---

## Symptom Recognition

One or both replication threads on the replica stop:

```text
Replica_IO_Running: No
Replica_SQL_Running: No
```

Or the receiver (IO) thread is running but receives nothing new: `Replica_IO_Running: Connecting`, or `Yes` with `Replica_IO_State: Waiting for disk space`.

`Seconds_Behind_Source` returns `NULL` (the applier is not running, or it has applied everything received and the receiver is not running) or a value that is growing without bound rather than catching up. A value of 0 does not prove the replica is current: it is also shown when the receiver has stalled and the applier has nothing left to apply. Application reads from the replica return stale or inconsistent data, and alerts on replication lag fire. Additional indicators in the MySQL error log include:

```text
Got fatal error 1236 from source when reading data from binary log: 'Cannot replicate
because the source purged required binary logs. Replicate the missing transactions from
elsewhere, or provision a new replica from backup. ...'
```

```text
Got fatal error 1236 from source when reading data from binary log: 'Replica has more GTIDs
than the source has, using the source's SERVER_UUID. ...'
```

```text
Duplicate entry '123' for key 'PRIMARY'
```

```text
Relay log read failure: Could not parse relay log event entry.
```

```text
Disk is full writing '<relay log file>' ... Waiting for someone to free space...
```

The source's `SHOW PROCESSLIST` shows no `Binlog Dump` thread for the replica when the IO thread is down.

## Applicability

- MySQL 8.0.26 and later (8.0 and 8.4) on self-managed instances, replicating through the binary log. The statements and names used here do not exist before: `SHOW|START|STOP REPLICA` and the `Replica_*`/`Source_*` fields from 8.0.22 (`SHOW SLAVE STATUS`, `Slave_*`/`Master_*` before), `replica_net_timeout` and `sql_replica_skip_counter` from 8.0.26 (`slave_net_timeout`, `sql_slave_skip_counter` before). In 8.4 `SHOW MASTER STATUS` is `SHOW BINARY LOG STATUS`. Up to 8.0.32 the messages quoted here say "master" and "slave" where later versions say "source" and "replica".
- On Amazon RDS for MySQL and Google Cloud SQL for MySQL the diagnostic queries and indicators apply, but there is no shell on the host and the administrative account lacks some privileges: use the provider's parameter group or flags in place of `SET GLOBAL` and `my.cnf`, and its replication procedures (on RDS, `mysql.rds_stop_replication` and `mysql.rds_start_replication`).
- Aurora Replicas inside one Aurora MySQL cluster share the cluster's storage volume and do not use the binary log: this runbook does not apply to them. It applies to Aurora MySQL only where binary log replication to or from the cluster was set up.
- `REPLICATION CLIENT` on both servers, `SELECT` on `performance_schema`, and on the replica `REPLICATION_SLAVE_ADMIN` and `SYSTEM_VARIABLES_ADMIN` (or the deprecated `SUPER`).
- Read access to the MySQL error log on the replica (typically `/var/log/mysql/error.log` or `/var/log/mysqld.log`; `SELECT @@log_error;` gives the path).
- Tools: MySQL client (`mysql`, `mysqlbinlog`), optional Percona Toolkit (`pt-table-checksum`, `pt-table-sync`; checked against 3.7.2, older releases name `--sync-to-source` `--sync-to-master`). Keep credentials in an option file or login path, or let the tool prompt (`-p`, `--ask-pass`); never type a password on a command line.
- Commands without `-h` run on the replica; `SOURCE_HOST` is the `Source_Host` shown by Step 1. With several replication channels, add `FOR CHANNEL '<channel>'` to every `START|STOP REPLICA`.

## Diagnostic Steps

### Step 1: Check replication thread status

```bash
mysql -e "SHOW REPLICA STATUS\G"
```

Expected output: one row per replication channel. Key fields: `Replica_IO_State` (what the receiver is doing); `Replica_IO_Running` and `Replica_SQL_Running` (both should be `Yes`); `Last_IO_Errno` / `Last_IO_Error` and `Last_SQL_Errno` / `Last_SQL_Error` (should be 0 and empty); `Source_Log_File` and `Read_Source_Log_Pos` (should advance between two runs while the source is written to); `Seconds_Behind_Source` (0 under steady state); `Auto_Position` (1 if GTID-based); `Retrieved_Gtid_Set` and `Executed_Gtid_Set` (replica's GTID state). On a multithreaded applier (the default from 8.0.27) `Last_SQL_Error` only says that a worker failed; the worker's own message is in Step 7.

### Step 2: Read the replica error log

```bash
tail -200 /var/log/mysql/error.log | grep -iE "slave|replica|relay|gtid|error|disk is full"
```

Expected output: timestamped log entries naming the replication threads, the relay log, or specific error codes. Repeated errors on the same GTID indicate a persistent data conflict.

### Step 3: Verify source binary logs are available

```bash
mysql -h SOURCE_HOST -e "SHOW BINARY LOGS;"
mysql -h SOURCE_HOST -e "SHOW MASTER STATUS\G"   # MySQL 8.4 and later: SHOW BINARY LOG STATUS\G
```

Expected output: a list of binary log files and sizes, plus the current log file and position. On a replica with `Auto_Position: 0`, the binary log file it needs (from `SHOW REPLICA STATUS` field `Source_Log_File`) must appear in this list. A nonzero `Position` confirms binary logging is active.

### Step 4: Compare the GTID sets of the two servers

Read the replica first, then the source, then compare the two sets. Skip this step when `gtid_mode` is `OFF`.

```bash
mysql -e "SELECT @@GLOBAL.gtid_mode, @@GLOBAL.server_uuid, @@GLOBAL.gtid_executed\G"
mysql -h SOURCE_HOST -e "SELECT @@GLOBAL.server_uuid, @@GLOBAL.gtid_executed, @@GLOBAL.gtid_purged, @@GLOBAL.sync_binlog\G"
mysql -e "SELECT GTID_SUBTRACT('<replica gtid_executed>', '<source gtid_executed>') AS only_on_replica,
  GTID_SUBSET('<source gtid_purged>', '<replica gtid_executed>') AS replica_has_all_purged\G"
```

Expected output: GTID sets in UUID:interval notation. Under healthy operation `only_on_replica` is empty and `replica_has_all_purged` is 1. GTIDs in `only_on_replica` under the replica's own `server_uuid` are errant transactions: writes committed on the replica itself. They do not stop replication by themselves, but the data may have drifted and a failover to or from this replica can fail. GTIDs in `only_on_replica` under the source's `server_uuid` are transactions the source no longer has.

### Step 5: Confirm unique server IDs and network connectivity

```bash
mysql -e "SELECT @@server_id AS replica_server_id;"
mysql -h SOURCE_HOST -e "SELECT @@server_id AS source_server_id;"
mysql -h SOURCE_HOST -u repl_user -p -e "SELECT 1;"   # run on the replica host; prompts for the password
```

Expected output: two distinct non-zero `server_id` values, and a successful `SELECT 1` returning `1`. Identical or zero server IDs prevent replication from functioning. `Can't connect` or a timeout means a network or firewall problem, or a source that is down; `Access denied` means the server was reached and the replication account is the problem.

### Step 6: Check disk space on the replica

```bash
mysql -e "SELECT @@GLOBAL.datadir, @@GLOBAL.relay_log_basename, @@GLOBAL.relay_log_space_limit, @@GLOBAL.relay_log_purge;"
df -h /var/lib/mysql   # and the directory of relay_log_basename, if it is elsewhere
# default relay log names are <host_name>-relay-bin.NNNNNN
du -ch /var/lib/mysql/*-relay-bin.* | tail -1
```

Expected output: filesystem usage well below 100 %, and a relay log footprint proportional to current replication lag. `relay_log_space_limit` 0 means no limit; `relay_log_purge` should be 1.

### Step 7: Examine Performance Schema for worker errors (MTS)

```bash
mysql -e "
SELECT CHANNEL_NAME, SERVICE_STATE, LAST_ERROR_NUMBER, LAST_ERROR_MESSAGE
FROM performance_schema.replication_connection_status;
"
mysql -e "
SELECT CHANNEL_NAME, WORKER_ID, SERVICE_STATE, LAST_ERROR_NUMBER, LAST_ERROR_MESSAGE, APPLYING_TRANSACTION
FROM performance_schema.replication_applier_status_by_worker
WHERE LAST_ERROR_NUMBER != 0;
"
```

Expected output: `SERVICE_STATE = ON` for the connection, and zero rows from the worker query under healthy operation. For multithreaded replication (MTS), this shows which specific worker failed, its full error message, and which transaction it stopped on — more precise than `SHOW REPLICA STATUS` alone.

## Causes

### Cause A: Duplicate key error on replica (data drift)

**Statement:** A row inserted directly on the replica conflicts with an incoming replication event, causing the SQL thread to stop with error 1062.
**Chain:**
- root: A direct write to the replica (no `super_read_only`) created a row that also exists on the source.
- s1: The source later replicates the original INSERT/UPDATE for that row.
- s2: InnoDB finds a primary/unique key conflict and the SQL thread stops with error 1062.
- D: The SQL thread is stopped and all subsequent source events are blocked (Symptom).
**Indicators:**
- root: [Step 4] `only_on_replica` lists GTIDs under the replica's own server UUID, evidence of a local write.
- s2: [Step 1] `Last_SQL_Errno: 1062`; `Duplicate entry` is in `Last_SQL_Error` or, on a multithreaded applier, in `LAST_ERROR_MESSAGE` of [Step 7].
- D: [Step 1] `Replica_SQL_Running: No`, `Replica_IO_Running: Yes`.
**Interventions:**
- **remediation** (root): block direct writes now; reconcile the data once the applier runs again (`pt-table-checksum` waits while a replica is stopped).

  ```bash
  # Only if clients must not write here. Note the current values: they are the rollback.
  mysql -e "SELECT @@GLOBAL.read_only, @@GLOBAL.super_read_only;"
  mysql -e "SET GLOBAL super_read_only = ON;"
  # Once both threads are Yes: compare the table, then print the repair
  pt-table-checksum --replicate=percona.checksums --tables=<db.table> --ask-pass h=SOURCE_HOST
  pt-table-sync --replicate=percona.checksums --tables=<db.table> --sync-to-source --print --ask-pass h=REPLICA_HOST
  ```

  Repair: the last command with `--execute` for `--print`, only with a verified backup and the data owner's agreement to the printout. **Risk:** it writes on the source, so on every replica, and deletes rows only this replica has; undo is the backup. `super_read_only` waits for open transactions (new ones queue), then client writes here fail; persist it in `my.cnf`. **Verification:** a second checksum shows no differences; Step 1 shows both threads `Yes`.
- **mitigation** (s2): the owner of the replication setup decides whether to skip the failing transaction. This runbook gives no command that skips one. Collect the evidence (read-only):

  ```bash
  mysql -e "SELECT WORKER_ID, LAST_ERROR_NUMBER, LAST_ERROR_MESSAGE, APPLYING_TRANSACTION FROM performance_schema.replication_applier_status_by_worker WHERE LAST_ERROR_NUMBER != 0;"
  ```

  Compare the row named in the message on both servers. The change: skip that one transaction here (with `gtid_mode=ON`, by an empty transaction with its GTID; `sql_replica_skip_counter` cannot be set then). **Risk:** High, and not undone: nothing the source did in that transaction reaches the replica. Skip only if every row it changes already matches the source; if that cannot be compared, do not. **Duration:** Until the next conflicting row; drift remains until reconciled. **Verification:** Step 1 shows `Replica_SQL_Running: Yes` and no new 1062.

### Cause B: Missing row error on replica (error 1032)

**Statement:** A row deleted or modified directly on the replica is later targeted by a source UPDATE/DELETE, causing the SQL thread to stop with error 1032.
**Chain:**
- root: A direct delete/update on the replica removed a row the source expects to exist.
- s1: The source replicates a DELETE/UPDATE targeting that missing row.
- s2: The SQL thread cannot find the row and stops with error 1032 (`Can't find record`).
- D: The SQL thread is stopped and the gap persists until skipped or resynced (Symptom).
**Indicators:**
- root: [Step 4] `only_on_replica` lists GTIDs under the replica's own server UUID, evidence of a local write.
- s2: [Step 1] `Last_SQL_Errno: 1032`; `Can't find record` is in `Last_SQL_Error` or, on a multithreaded applier, in `LAST_ERROR_MESSAGE` of [Step 7].
- D: [Step 1] `Replica_SQL_Running: No`, `Replica_IO_Running: Yes`.
**Interventions:**
- **remediation** (root): block direct writes now; reconcile the data once the applier runs again (`pt-table-checksum` waits while a replica is stopped).

  ```bash
  # Only if clients must not write here. Note the current values: they are the rollback.
  mysql -e "SELECT @@GLOBAL.read_only, @@GLOBAL.super_read_only;"
  mysql -e "SET GLOBAL super_read_only = ON;"
  # Once both threads are Yes: compare the table, then print the repair
  pt-table-checksum --replicate=percona.checksums --tables=<db.table> --ask-pass h=SOURCE_HOST
  pt-table-sync --replicate=percona.checksums --tables=<db.table> --sync-to-source --print --ask-pass h=REPLICA_HOST
  ```

  Repair: the last command with `--execute` for `--print`, only with a verified backup and the data owner's agreement to the printout. **Risk:** it writes on the source, so on every replica, and deletes rows only this replica has; undo is the backup. `super_read_only` waits for open transactions (new ones queue), then client writes here fail; persist it in `my.cnf`. **Verification:** a second checksum shows no differences; Step 1 shows both threads `Yes`.
- **mitigation** (s2): the owner of the replication setup decides whether to skip the failing transaction. This runbook gives no command that skips one. Collect the evidence (read-only):

  ```bash
  mysql -e "SELECT WORKER_ID, LAST_ERROR_NUMBER, LAST_ERROR_MESSAGE, APPLYING_TRANSACTION FROM performance_schema.replication_applier_status_by_worker WHERE LAST_ERROR_NUMBER != 0;"
  ```

  Look for the targeted row on both servers. The change: skip that one transaction here (with `gtid_mode=ON`, by an empty transaction with its GTID; `sql_replica_skip_counter` cannot be set then). **Risk:** High, and not undone: every change in that transaction is lost on the replica, not only the one on the missing row. Skip only if the transaction holds nothing but a DELETE of the row that is already gone. **Duration:** Until the next missing row; drift remains until reconciled. **Verification:** Step 1 shows `Replica_SQL_Running: Yes` and no new 1032.

### Cause C: GTID gap — source purged required binary logs (error 1236)

**Statement:** The source purged binary logs containing transactions the replica has not yet received, so it refuses the connection with `purged required binary logs` and the replica cannot catch up from it.
**Chain:**
- root: The replica was offline/paused/lagging longer than the source's `binlog_expire_logs_seconds` retention.
- s1: The source automatically purged the old binary logs before the replica could fetch them.
- s2: The IO thread reconnects with `SOURCE_AUTO_POSITION=1` and the source finds the needed GTIDs are gone.
- s3: The source returns error 1236 and the IO thread stops — there is no binary log to fetch.
- D: Replication is broken and the replica cannot catch up (Symptom).
**Indicators:**
- s3: [Step 1] `Last_IO_Error` contains `Got fatal error 1236` and `purged required binary logs` (`Last_IO_Errno` is 13114; 1236 is inside the message, and other failures carry it too, so the text decides).
- s1: [Step 4] `replica_has_all_purged` is 0. With `Auto_Position: 0`, [Step 3] the file in `Source_Log_File` is absent from the source's list and the error text is `Could not find first log file name in binary log index file`.
**Interventions:**
- **remediation** (root): the replica has to get the missing transactions from another server that still holds them, or be replaced by a new replica made from a more recent backup. A rebuild overwrites every table on the replica and resets its replication configuration and GTID history; it is decided and done by the owner of the replication setup, with their own provisioning procedure. This runbook gives no command that resets, restores or re-points a replica. Give the owner the output of Steps 1 and 4; the source's error log also lists the missing GTIDs. Do not re-point the replica with `SOURCE_AUTO_POSITION=0` to get it running: the purged transactions are then lost on it.

  **Verification:** After the owner's change, Step 1 shows both threads `Yes`; in Step 4 `replica_has_all_purged` is 1. Watch `Seconds_Behind_Source` until it falls.
- **defensive_fix** (s1): keep binary logs on the source longer than any replica may be stopped or lagging.

  ```sql
  -- On the source. Note the value: it is the rollback. Default 2592000 (30 days).
  SELECT @@GLOBAL.binlog_expire_logs_seconds;
  -- Only if the value read is lower than <seconds>; lowering it purges logs other replicas may need:
  SET GLOBAL binlog_expire_logs_seconds = <seconds>;
  ```

  Persist the same value in `my.cnf` under `[mysqld]`: `SET GLOBAL` does not survive a restart. **Risk:** Longer retention uses more disk on the source: check its free space first. It does not bring back purged logs. **Verification:** the `SELECT` returns the value set.

### Cause D: Source lost transactions the replica already has

**Statement:** After a crash the source no longer has transactions it had already sent, so the replica holds GTIDs under the source's own UUID that the source has no record of; the source refuses it with `more GTIDs than the source has`.
**Chain:**
- root: The source had a power failure or operating system crash while `sync_binlog` was not 1, and lost committed transactions not yet synchronized to its binary log.
- s1: The replica had already received them, so its GTID set contains GTIDs with the source's UUID that are missing from the source.
- s2: On reconnect with auto-positioning the source detects this and returns the error instead of sending events.
- D: The IO thread stops and replication does not start (Symptom).
**Indicators:**
- s2: [Step 1] `Replica_IO_Running: No` and `Last_IO_Error` contains `Got fatal error 1236` and `more GTIDs than the source has` (`the master has` up to 8.0.32). The text `purged required binary logs` is a different cause.
- s1: [Step 4] `only_on_replica` lists GTIDs under the source's `server_uuid` (the replica's own do not cause this error). It can be empty if the source reused the GTIDs, or if they are only in `Retrieved_Gtid_Set`.
- root: [Step 4] `sync_binlog` on the source is not 1.
**Interventions:**
- **mitigation** (s1): the replica may hold the only copy of these transactions. Leave it stopped and reset neither server. The owner of the replication setup decides; this runbook gives no command that injects a transaction, resets a server or changes its role. Collect the evidence (read-only, on the replica):

  ```bash
  mysql -e "SHOW BINARY LOGS;"
  # what they changed (encrypted logs: add --read-from-remote-server)
  mysqlbinlog --base64-output=DECODE-ROWS -vv --include-gtids='<only_on_replica>' <binlog_file>
  ```

  Also ask whether the source crashed, was restored or had its GTID history reset, and whether clients have written to it since. The vendor's routes: if the source only misses transactions, make it a replica of a server that has them, let it catch up, then make it the source again; if one GTID now stands for different transactions, resolve that by hand or remove one server from the topology. **Risk:** High. Choosing the wrong server as the reference discards committed transactions for good. **Duration:** Reads from this replica stay stale until the owner decides. **Verification:** Step 4 shows `only_on_replica` empty of source-UUID GTIDs, Step 1 both threads `Yes`.
- **remediation** (root): make the source synchronize its binary log at every commit.

  ```sql
  -- On the source. Note the values: they are the rollback.
  SELECT @@GLOBAL.sync_binlog, @@GLOBAL.innodb_flush_log_at_trx_commit;
  SET GLOBAL sync_binlog = 1;
  SET GLOBAL innodb_flush_log_at_trx_commit = 1;
  ```

  Persist both in `my.cnf`. **Risk:** More disk writes, slower commits. Protects only against the next crash. **Verification:** the `SELECT` returns 1 and 1.

### Cause E: Relay log corruption

**Statement:** Relay log files on the replica are damaged after an unclean shutdown or disk failure, preventing the SQL thread from reading and applying events.
**Chain:**
- root: An unclean shutdown or disk failure truncated a relay log file or left an incomplete event block / checksum mismatch.
- s1: The SQL thread reads sequentially and hits the damaged event block.
- s2: The SQL thread raises a relay log read failure and stops at the corrupt file.
- D: The SQL thread cannot advance past the corrupt relay log and replication stalls (Symptom).
**Indicators:**
- s2: [Step 2] error log contains `Relay log read failure` or `Could not parse relay log event entry`.
- D: [Step 1] `Replica_SQL_Running: No`, `Last_SQL_Error` contains `Relay log read failure`. The same message covers a damaged source binary log and a network problem: the `mysqlbinlog` check below tells them apart.
**Interventions:**
- **mitigation** (s2): find out which file is damaged (read-only).

  ```bash
  mysql -e "SHOW REPLICA STATUS\G" | grep -E "Auto_Position|Relay_Log_File|Relay_Log_Pos|Relay_Source_Log_File|Exec_Source_Log_Pos"
  # An error here: the relay log is damaged. None: look at the source's binary log.
  # (binlog_encryption = ON: the file cannot be read this way, so an error proves nothing)
  mysqlbinlog --verify-binlog-checksum /var/lib/mysql/<Relay_Log_File> > /dev/null
  ```

  This runbook gives no command that resets a replica: `RESET REPLICA` deletes every relay log and forgets the source position. Use the restart below. **Risk:** None, reads only. **Duration:** Replication stays stopped until the restart. **Verification:** the damaged file is named.
- **remediation** (root): restart the replica with relay log recovery, which ignores the existing relay logs and fetches again from the applier's position.

  ```ini
  # my.cnf on the replica; relay_log_recovery cannot be set at runtime
  [mysqld]
  relay_log_recovery = ON
  sync_relay_log = 1
  ```

  Precondition: the source still has what the applier needs: `replica_has_all_purged` is 1 in Step 4 (`Auto_Position: 1`), or `Relay_Source_Log_File` is listed in Step 3 (`Auto_Position: 0`). If not, or if it cannot be checked, do not restart: the relay logs may be the only copy left. With `Auto_Position: 0` and `@@GLOBAL.replica_parallel_workers` above 0, recovery first needs the old relay logs to fill gaps the workers left; if it cannot, replication does not start (error log: `automatic recovery failed`), nothing is deleted, and the replication setup's owner decides. Then run `STOP REPLICA;` and restart `mysqld`. **Risk:** The restart interrupts reads here and drops the unapplied relay logs for good. `sync_relay_log = 1` is the slowest setting. Rollback of the settings: restore the previous lines and restart. **Verification:** `SELECT @@GLOBAL.relay_log_recovery, @@GLOBAL.sync_relay_log;` returns 1 and 1; Step 1 shows both threads `Yes`; no new relay log error in Step 2.

### Cause F: Disk full on replica stalls the IO thread

**Statement:** The filesystem holding the replica's relay logs is full, so the receiver waits for space instead of writing: `Replica_IO_State` shows `Waiting for disk space` while `Replica_IO_Running` can still say `Yes`.
**Chain:**
- root: The filesystem holding the relay logs on the replica reached 100 % (or its quota), often because a stopped or slow applier left relay logs that cannot be purged yet.
- s1: The IO thread's relay log write finds no space; the server keeps the thread, retries every 60 seconds and logs a warning every 10 minutes.
- s2: No new event is received, and the replica falls further behind the source.
- D: The replica stops advancing although no thread reports an error (Symptom).
**Indicators:**
- s1: [Step 1] `Replica_IO_State: Waiting for disk space`, and `Read_Source_Log_Pos` does not change between two runs while the source's position does.
- s1: [Step 2] `Disk is full writing '<relay log file>' ... Waiting for someone to free space`.
- root: [Step 6] `df -h` shows the filesystem at or near 100 % used.
**Interventions:**
- **mitigation** (s1): free space or extend the volume. The IO thread then resumes by itself within about a minute; no restart is needed.

  ```bash
  # Read-only: what uses the space
  du -xah /var/lib/mysql | sort -rh | head -20
  mysql -e "SELECT @@GLOBAL.relay_log_purge;"   # 1: the server removes relay logs once applied
  mysql -e "SHOW BINARY LOGS;"                  # the replica's own binary logs
  ```

  Extend the volume, or remove identified files that are not MySQL's (old dumps, rotated text logs). If the applier is stopped (`Last_SQL_Error` in Step 1), fix that too: relay logs are purged only once applied. **Risk:** Low for those two. Never delete relay logs, binary logs or InnoDB files by hand: that loses transactions. Purging the replica's own binary logs is for the owner of the replication setup to decide. Do not run `STOP REPLICA` or kill the IO thread while it waits: aborting it during a relay log rotation might corrupt the relay logs. `FLUSH RELAY LOGS` frees nothing. **Duration:** Until the volume fills again. **Verification:** Step 6 shows free space; in Step 1 `Read_Source_Log_Pos` advances.
- **remediation** (root): size the volume for the longest applier stop, and cap the relay logs so they cannot fill it.

  ```ini
  # my.cnf on the replica (example: 10 GB); not dynamic, so it needs a restart
  [mysqld]
  relay_log_space_limit = 10737418240
  ```

  Keep it at least twice `max_relay_log_size` (or `max_binlog_size` if that is 0). Note the current value (Step 6; 0 = no limit): it is the rollback. **Risk:** The restart interrupts reads on this replica; free the space first. At the limit the IO thread waits for the applier, so a stopped applier then stalls it, and the source must keep its binary logs for longer. **Verification:** after the restart `SELECT @@GLOBAL.relay_log_space_limit;` returns the value.

### Cause G: Network interruption disconnected IO thread

**Statement:** A transient or persistent network failure between the replica and source dropped the IO thread's connection, stopping binary log retrieval.
**Chain:**
- root: A network failure (firewall change, VPC/security-group reconfig, DNS failure) dropped the IO thread's TCP session to the source.
- s1: The IO thread treats the connection as broken after `replica_net_timeout` (default 60 s) without data or a heartbeat, then attempts to reconnect.
- s2: While the network issue lasts the IO thread retries and shows `Connecting`, by default every 60 s (`SOURCE_CONNECT_RETRY`) for 60 days in 8.0 (`SOURCE_RETRY_COUNT=86400`) but only 10 minutes in 8.4 (`=10`); it shows `No` once the retries are used up or the thread was stopped.
- D: Binary log retrieval halts and the replica stops fetching events (Symptom).
**Indicators:**
- root: [Step 5] connectivity test `mysql -h SOURCE_HOST -u repl_user -p -e "SELECT 1"` from the replica host times out or fails with `Can't connect`. `Access denied` is an account problem, not this cause.
- s2: [Step 1] `Replica_IO_Running: Connecting` or `No`, `Last_IO_Error` contains `Lost connection` or `Can't connect`.
**Interventions:**
- **remediation** (root): restore the network path. A firewall or security-group rule is changed by the owner of the network's security policy; this runbook gives no command that opens one. Give the owner the replica's address, `Source_Host` and `Source_Port` from Step 1, and the time of the first error:

  ```bash
  mysql -e "SHOW REPLICA STATUS\G" | grep -E "Source_Host|Source_Port|Replica_IO_Running|Last_IO_Error"
  getent hosts SOURCE_HOST   # name resolution, from the replica host
  ```

  **Verification:** Step 5 succeeds; `Replica_IO_Running` returns to `Yes` at the next retry, or, if it shows `No` (retries used up: 10 minutes by default in 8.4), after the reconnect below; it is still `Yes` after an hour.
- **mitigation** (s2): once Step 5 succeeds, reconnect now instead of waiting for the next retry.

  ```bash
  mysql -e "STOP REPLICA IO_THREAD; START REPLICA IO_THREAD;"
  ```

  **Risk:** Low. The receiver resumes from where it left off and the applier keeps running. Not while `Replica_IO_State` is `Waiting for disk space`. **Duration:** Until the next interruption. **Verification:** Re-run Step 1 and confirm `Replica_IO_Running: Yes`.
- **defensive_fix** (s1): on a slow link that drops out briefly, lengthen the timeout.

  ```bash
  mysql -e "SELECT @@GLOBAL.replica_net_timeout;"       # note it: it is the rollback
  mysql -e "SET GLOBAL replica_net_timeout = 120;"      # only if the value read is lower
  ```

  **Risk:** Fewer reconnects, but a dead connection is noticed later. Applies from the next `START REPLICA`, not at once; persist it in `my.cnf`. **Verification:** the `SELECT` returns 120.

### Cause Z: Unidentified

**Statement:** Diagnostic steps do not point to any single cause above, or the error does not match known patterns, and a confident root cause cannot be assigned.
**Chain:**
- root: The replication failure is driven by an interaction not covered by Causes A–G (e.g., binlog format mismatch, `max_allowed_packet` mismatch, MTS gaps with `replica_preserve_commit_order` off, out-of-order schema changes, third-party GTID tooling).
- D: Replication is broken with no matching signal, so any targeted fix risks masking the actual driver (Symptom).
**Indicators:**
- root: [Default]
**Interventions:**
- **mitigation** (D): collect a full diagnostic snapshot and escalate to the SME.

  ```bash
  # Collect full replication state for offline analysis (the file can hold row data: keep it private)
  umask 077; OUT=$(mktemp /tmp/replica_status.XXXXXX)
  mysql -e "SHOW REPLICA STATUS\G" > "$OUT"
  mysql -e "SHOW GLOBAL VARIABLES LIKE '%replica%';" >> "$OUT"
  mysql -e "SHOW GLOBAL VARIABLES LIKE '%slave%';" >> "$OUT"
  mysql -e "SELECT * FROM performance_schema.replication_connection_status\G" >> "$OUT"
  mysql -e "SELECT * FROM performance_schema.replication_applier_status_by_worker\G" >> "$OUT"
  tail -500 /var/log/mysql/error.log >> "$OUT"
  echo "$OUT"
  ```

  Escalate to the database SRE/DBA on call with the diagnostic bundle above, the MySQL version (`SELECT VERSION();` on both servers), and the exact error messages from Steps 1 and 2.

  **Risk:** Diagnostic only — does not change replication state. **Duration:** Diagnostic only — does not change replication state. **Verification:** Escalation acknowledged with diagnostic bundle attached; a follow-up runbook or incident review is opened to capture the new failure mode.

## Prevention

1. **Set `super_read_only = ON` on all replicas that clients must not write to.** It prevents the direct writes that cause data drift (Causes A and B) and errant transactions. Enabling it waits for running statements and commits to end, and new transactions wait meanwhile.

   ```bash
   mysql -e "SET GLOBAL super_read_only = ON;"
   ```

   Persist in `my.cnf`:

   ```ini
   [mysqld]
   super_read_only = ON
   ```

2. **Enable GTID-based replication.** GTIDs provide automatic positioning, simplify failover, and make errant transaction detection straightforward. It needs `gtid_mode = ON` and `enforce_gtid_consistency = ON` on all servers; on a running topology follow the vendor's step-by-step procedure.

3. **Retain binary logs longer than any replica may be down.** The default `binlog_expire_logs_seconds` is 2592000 (30 days); do not set it lower than the longest outage or lag a replica must survive, so the source does not purge logs a replica still needs.

4. **Monitor replication continuously.** Alert on `Seconds_Behind_Source > 30` (a rule of thumb; the metric name in the exporter may differ), IO/SQL thread status changes, and error count increases. `Seconds_Behind_Source` can read 0 on a stalled receiver, so also compare the source's and the replica's GTID sets or positions, or use a heartbeat (`pt-heartbeat`).

5. **Make the source's binary log durable.** Keep `sync_binlog = 1` and `innodb_flush_log_at_trx_commit = 1` on the source (both are the defaults), so that a crash cannot lose transactions a replica already has (Cause D).

6. **Configure relay log durability.** Set `sync_relay_log = 1` and `relay_log_recovery = ON` in the replica's `my.cnf` so that it recovers from an unclean shutdown without using damaged relay logs. Every restart then ignores the relay logs not yet applied and fetches them again, so the source must still hold them (Prevention 3).

7. **Set `relay_log_space_limit`.** Cap relay log disk usage to prevent runaway growth when the SQL thread is slow or stopped, and alert at 80 % disk use (a rule of thumb).

8. **Set `replica_preserve_commit_order = ON` for MTS** (the default from 8.0.27). When multithreaded replication is enabled, this setting (with `replica_parallel_type = LOGICAL_CLOCK`) keeps transactions committing on the replica in the source's order, so no gaps form during parallel apply.

9. **Run `pt-table-checksum` weekly.** Schedule a weekly data consistency check to detect silent drift before it causes a replication break.

10. **Match `max_allowed_packet` across all servers.** Ensure source and replicas have identical `max_allowed_packet` settings to prevent large-event apply failures.

11. **Keep MySQL versions compatible.** Run replicas on the same version as the source or a newer one; replication from a newer source to an older replica is generally not supported. Test version upgrades on replicas before upgrading the source.

## Sources

- [MySQL 8.0 Reference Manual — Replication Troubleshooting](https://dev.mysql.com/doc/refman/8.0/en/replication-problems.html) — Priority 1. Diagnostic procedures.
- [MySQL 8.0 Reference Manual — Skipping Transactions](https://dev.mysql.com/doc/refman/8.0/en/replication-administration-skip.html) — Priority 1. What to check before a skip, with and without GTIDs.
- [MySQL 8.0 Reference Manual — SHOW REPLICA STATUS](https://dev.mysql.com/doc/refman/8.0/en/show-replica-status.html) — Priority 1. Complete field reference for `Replica_IO_State`, `Replica_IO_Running`, `Replica_SQL_Running`, `Last_IO_Errno`, `Last_SQL_Errno`, `Seconds_Behind_Source`, GTID sets, and `Auto_Position`.
- [MySQL 8.0 Reference Manual — GTID Auto-Positioning](https://dev.mysql.com/doc/refman/8.0/en/replication-gtids-auto-positioning.html) — Priority 1. When auto-positioning refuses to start (Causes C and D) and how to recover.
- [MySQL 8.0 Reference Manual — Handling an Unexpected Halt of a Replica](https://dev.mysql.com/doc/refman/8.0/en/replication-solutions-unexpected-replica-halt.html) — Priority 1. `relay_log_recovery` and `sync_relay_log`.
- [MySQL 8.0 Reference Manual — Replica Server Options and Variables](https://dev.mysql.com/doc/refman/8.0/en/replication-options-replica.html) — Priority 1. `relay_log_space_limit`, `relay_log_recovery`, `sync_relay_log`, `replica_net_timeout`, `sql_replica_skip_counter`.
- [MySQL 8.0 Reference Manual — Binary Logging Options and Variables](https://dev.mysql.com/doc/refman/8.0/en/replication-options-binary-log.html) — Priority 1. `binlog_expire_logs_seconds`, `sync_binlog`.
- [MySQL 8.0 Reference Manual — How MySQL Handles a Full Disk](https://dev.mysql.com/doc/refman/8.0/en/full-disk.html) and the server source, [my_write.cc](https://raw.githubusercontent.com/mysql/mysql-server/8.0/mysys/my_write.cc) and [binlog.cc](https://raw.githubusercontent.com/mysql/mysql-server/8.0/sql/binlog.cc) — Priority 1. The wait-and-retry on a full disk, and that relay logs are opened with it (Cause F).
- [Percona Toolkit — pt-table-checksum](https://docs.percona.com/percona-toolkit/pt-table-checksum.html), [pt-table-sync](https://docs.percona.com/percona-toolkit/pt-table-sync.html) — the tools' own manuals.
