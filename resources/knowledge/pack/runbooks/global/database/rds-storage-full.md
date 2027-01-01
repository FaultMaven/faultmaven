---
id: "rds-storage-full"
title: "Amazon RDS instance reaches allocated storage (storage-full)"
domain: database
service: aws-rds
symptom_class: [disk_full, service_unavailable]
severity: critical
scope: global
version: "1.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [storage-full, free-storage-space, rds-event-0089, binlog, wal, temporary-tablespace, ibtmp1, autoscaling]
difficulty: advanced
---

## Symptom Recognition

- DB instance status in the RDS console / API shows `storage-full`; the instance is unreachable and cannot be restarted.
- RDS event notifications:
  - `RDS-EVENT-0007` — "Allocated storage has been exhausted. Allocate additional storage to resolve." (storage consumed).
  - `RDS-EVENT-0089` — "The free storage capacity for DB instance: <name> is low at X% of the provisioned storage ..." (more than 90% of allocated storage consumed).
  - Category `availability`: `RDS-EVENT-0222` (RDS for MySQL only: free storage low, shutdown threshold named) and `RDS-EVENT-0221` — "DB instance has reached the storage-full threshold, and the database has been shut down."
- CloudWatch `AWS/RDS` metric `FreeStorageSpace` (bytes) drops toward 0; instance using > 90% of allocated storage.
- Application errors from the engine when tablespaces can no longer extend:
  - MySQL/MariaDB: `ERROR 1114 (HY000): The table '<x>' is full` and `OS errno 28 - No space left on device`.
  - PostgreSQL: `ERROR: could not extend file ...: No space left on device` (DiskFull / `53100`).

## Applicability

- Engines: RDS for MySQL, MariaDB, PostgreSQL (Single-AZ or Multi-AZ DB instance). Not Aurora (decoupled storage).
- Versions: Cause C applies to MySQL 8.0.16 and later (8.0, 8.4, 9.7), not to MariaDB or to MySQL 5.7, which RDS runs only under Extended Support. Cause E is mainly MariaDB. `max_slot_wal_keep_size` (Cause D, Prevention) exists from PostgreSQL 13.
- Access required:
  - IAM: `rds:DescribeDBInstances`, `rds:ModifyDBInstance`, `rds:DescribeEvents`, `rds:DescribeDBParameters` (Cause D), `rds:RebootDBInstance` (Cause E), `cloudwatch:GetMetricStatistics`.
  - A DB master/admin login for the in-engine SQL diagnostics and the `mysql.rds_*` stored procedures.
- Tools: AWS CLI v2 configured for the instance's region; a `mysql` or `psql` client with network reachability to the instance (note: when fully `storage-full`, you cannot connect — scale storage first, then diagnose).

## Diagnostic Steps

### Step 1: Confirm storage state and allocated vs. autoscale ceiling

```bash
aws rds describe-db-instances --db-instance-identifier <db-id> \
  --query 'DBInstances[0].{Status:DBInstanceStatus,Allocated:AllocatedStorage,MaxAlloc:MaxAllocatedStorage,Type:StorageType,Iops:Iops,Engine:Engine,Version:EngineVersion}' \
  --output table
```

Expected output: a row showing `Status` (e.g. `storage-full` or `available`), `Allocated` (GiB), and `MaxAlloc` (the autoscaling ceiling, or empty/null if autoscaling is off; a value equal to `Allocated` also means off).

### Step 2: Read the free-storage trend from CloudWatch

```bash
aws cloudwatch get-metric-statistics --namespace AWS/RDS \
  --metric-name FreeStorageSpace \
  --dimensions Name=DBInstanceIdentifier,Value=<db-id> \
  --start-time "$(date -u -d '6 hours ago' +%Y-%m-%dT%H:%M:%SZ)" \
  --end-time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --period 300 --statistics Minimum \
  --query 'sort_by(Datapoints,&Timestamp)[].[Timestamp,Minimum]' --output table
```

Expected output: `Minimum` `FreeStorageSpace` values in bytes over the last 6h, oldest first; a steep monotonic decline toward 0 indicates active growth (logs/temp), a flat-near-0 line indicates a steady-state overflow. The `date -d` form is GNU date (Linux); on macOS/BSD use `date -u -v-6H +%Y-%m-%dT%H:%M:%SZ`.

Run the same call with `--metric-name BinLogDiskUsage` (MySQL/MariaDB: bytes used by binary logs) or `--metric-name TransactionLogsDiskUsage` (PostgreSQL: bytes used by transaction logs), and `Maximum` in place of `Minimum` in both places. Neither needs a database login, so they can be read while the instance is full.

### Step 3: Check recent RDS storage events

```bash
aws rds describe-events --source-identifier <db-id> --source-type db-instance \
  --duration 1440 --query 'Events[].{Time:Date,Msg:Message}' --output table
```

Expected output: event rows; look for the low-storage message texts listed in Symptom Recognition (the output carries the message, not the `RDS-EVENT-` number).

### Step 4: Measure binlog, table, and temp-tablespace consumption (MySQL/MariaDB)

```sql
-- binary logs and their sizes, and the configured retention
SHOW BINARY LOGS;
CALL mysql.rds_show_configuration;
-- largest tables (GiB)
SELECT table_schema, table_name,
       ROUND((data_length+index_length)/1024/1024/1024, 2) AS size_gb
  FROM information_schema.tables
 ORDER BY (data_length+index_length) DESC LIMIT 10;
-- global temporary tablespace (ibtmp1) size, MySQL
SELECT file_name, total_extents, extent_size,
       ROUND(total_extents*extent_size/1024/1024/1024, 2) AS size_gb
  FROM information_schema.files
 WHERE file_name LIKE '%ibtmp%';
```

```sql
-- MariaDB 10.6 and later: ibtmp1 size (information_schema.files has no InnoDB rows there)
SELECT filename, ROUND(file_size/1024/1024/1024, 2) AS size_gb
  FROM information_schema.innodb_sys_tablespaces
 WHERE filename LIKE '%ibtmp%';
```

```sql
-- MySQL 8.0 and later only: temporary tablespaces held by open sessions
SELECT t.id, p.user, p.host, p.command, p.time,
       ROUND(t.size/1024/1024/1024, 2) AS size_gb, t.purpose
  FROM information_schema.innodb_session_temp_tablespaces t
  LEFT JOIN information_schema.processlist p ON p.id = t.id
 WHERE t.state = 'ACTIVE' ORDER BY t.size DESC LIMIT 10;
```

Expected output: a binary-log list (many large files signal binlog growth) with the `binlog retention hours` value, the top tables by size, the `ibtmp1` file size (Cause E), and on MySQL 8.0 and later the sessions that hold large temporary tablespaces (Cause C; needs `PROCESS`). `purpose` is `INTRINSIC` for the optimizer's own temporary tables, `USER` for `CREATE TEMPORARY TABLE`, and `SLAVE` for those of replication. Temporary tablespaces are emptied when the session ends or the engine stops, so after a shutdown this list shows nothing: use the Step 2 history.

### Step 5: Measure WAL retention, replication slots, and temp usage (PostgreSQL)

```sql
-- inactive slots pinning WAL
SELECT slot_name, active,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) AS retained_wal
  FROM pg_replication_slots ORDER BY 2;
-- temp file churn per database
SELECT datname, temp_files, pg_size_pretty(temp_bytes) AS temp_bytes
  FROM pg_stat_database WHERE temp_bytes > 0 ORDER BY temp_bytes DESC;
-- largest relations
SELECT relname, pg_size_pretty(pg_total_relation_size(relid)) AS sz
  FROM pg_catalog.pg_statio_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 10;
```

Expected output: any slot with `active = f` and large `retained_wal` is pinning WAL; high `temp_bytes` (a total since the statistics were last reset, not space in use now) signals spill-to-disk queries; the relation list flags bloated tables.

## Causes

### Cause A: Storage autoscaling is off (or its max ceiling was reached) while data grew
**Statement:** The instance has no headroom because `MaxAllocatedStorage` is unset (autoscaling off) or equal to `AllocatedStorage`, so normal data growth consumes all provisioned storage.
**Chain:**
- root: autoscaling disabled or capped at the current allocated size
- s1: organic data growth has no automatic storage expansion
- s2: free storage decays to ~0 and tablespaces cannot extend
- D: instance enters storage-full (Symptom Recognition)
**Indicators:**
- root: [Step 1] `MaxAlloc` is empty/null or equal to `Allocated`
- s1: [Step 2] `FreeStorageSpace` declines steadily over hours without a step-up
- s2: [Symptom] `RDS-EVENT-0089` low-storage notification fired (true of every Cause here; it does not separate this one)
**Interventions:**
- **remediation** (root): enable autoscaling by setting a maximum storage threshold (`--max-allocated-storage`, in GiB). It must be at least 10% above the current allocated storage or the call fails (`Invalid max storage size`); AWS recommends at least 26% above.

  ```bash
  aws rds modify-db-instance --db-instance-identifier <db-id> \
    --max-allocated-storage <ceiling-GiB>
  ```

  **Verification:** re-run Step 1; `MaxAlloc` now exceeds `Allocated`. The setting applies at once, whatever the apply-immediately setting, with no downtime. RDS then scales when free space is at or below 10% of allocated storage for at least five minutes, and only once the previous storage optimization has completed and fewer than four storage modifications were made in the past 24 hours, so not straight after the manual increase below. It grows by the greatest of 10 GiB, 10% of allocated, or predicted 7h growth; the added storage is billed and cannot be reduced afterwards. Not available on magnetic storage (Step 1 `Type`).
- **mitigation** (s2): immediately raise allocated storage by at least 10% to exit storage-full and restore connectivity. On `gp3`, `io1` or `io2` storage add `--iops` with the current value from Step 1.

  ```bash
  aws rds modify-db-instance --db-instance-identifier <db-id> \
    --allocated-storage <current+10pct> --apply-immediately
  ```

  **Risk:** allocated storage can never be reduced afterwards, and it is billed. `--apply-immediately` also applies any other pending modification of the instance: read `PendingModifiedValues` in the full Step 1 output first. After the increase the status is `storage-optimization`, which can take several hours; no further storage modification is possible until it completes, and at most four within any 24 hours. **Duration:** until root growth is addressed. **Verification:** re-run Step 1; `Status` leaves `storage-full` (`modifying`, then `storage-optimization`, then `available`) and `Allocated` shows the new size.

### Cause B: MySQL/MariaDB binary logs are retained and accumulating
**Statement:** `binlog retention hours` is set high enough (up to the 168h / 7-day maximum on MySQL) that RDS keeps many binary logs on the volume, and they grow faster than they expire.
**Chain:**
- root: binlog retention configured to keep logs (e.g. 168 hours)
- s1: binary log files (`SHOW BINARY LOGS`) accumulate and are not purged
- s2: binlogs consume a large share of allocated storage
- D: instance reaches storage-full (Symptom Recognition)
**Indicators:**
- root: [Step 4] `binlog retention hours` is set, and `SHOW BINARY LOGS` returns many large files
- s1: [Step 2] `BinLogDiskUsage` climbs while `FreeStorageSpace` falls by about as much
**Interventions:**
- **remediation** (root): read the configured retention and the logs it keeps; the change is the replication owner's decision.

  ```sql
  CALL mysql.rds_show_configuration;
  SHOW BINARY LOGS;
  ```

  The change is lowering `binlog retention hours` with `mysql.rds_set_configuration` (NULL, the default, means binary logs are not retained), after which RDS purges the binary logs older than the new window. **Risk:** a replica external to RDS, a CDC task or a `mysqlbinlog` download that has not yet read a purged log cannot continue and has to be re-seeded; the instance does not show which disconnected consumers still need the logs. A value above the current one keeps more logs, not fewer. **Who decides:** the owner of the replication setup. This runbook gives no command that changes binlog retention. **Verification:** after the owner's change, `mysql.rds_show_configuration` shows the new value; `BinLogDiskUsage` (Step 2) falls.
- **mitigation** (s1): none by command. Deleting binary logs by hand (`PURGE BINARY LOGS`) carries the same risk, needs the `BINLOG_ADMIN` privilege, which AWS does not list for the RDS master user, and is the decision of the owner of the replication setup. This runbook gives no command that purges binary logs. To restore service first, raise allocated storage (Cause A mitigation). **Risk:** none, nothing is changed. **Duration:** N/A. **Verification:** N/A.

### Cause C: MySQL 8.0+ on-disk temporary tables held by open sessions
**Statement:** On MySQL 8.0 and later, a session's large on-disk temporary tables fill its session temporary tablespaces, which keep their size until that session disconnects, so long-lived or pooled connections hold the space.
**Chain:**
- root: queries (large sort, group, join) or `CREATE TEMPORARY TABLE` write large on-disk temporary tables in a session that stays connected
- s1: that session's tablespace files (`#innodb_temp/temp_N.ibt`) grow and are not truncated while it is connected
- s2: the files held by open sessions take the remaining free storage
- D: free storage exhausted → storage-full (Symptom Recognition)
**Indicators:**
- root: [Step 4] `innodb_session_temp_tablespaces` shows one or a few sessions with a large `size_gb`; `purpose` tells optimizer tables (`INTRINSIC`) from user-created ones (`USER`)
- s1: [Step 2] `FreeStorageSpace` drops in bursts with query load and jumps back when sessions end or the engine restarts, while `BinLogDiskUsage` stays flat
**Interventions:**
- **remediation** (root): find the statement (slow query log; `EXPLAIN` shows `Using temporary`) and rewrite it or index the sorted/grouped column so it no longer builds a large temporary table.

  ```sql
  EXPLAIN <statement>;
  -- once storage has been raised: building an index needs free disk itself
  CREATE INDEX <index_name> ON <schema>.<table> (<col>);
  ```

  **Risk:** on a large table the build takes long and can need temporary space equal to the table's data plus its indexes; do not run it on a nearly full volume. Undo: `DROP INDEX`. **Verification:** re-run Step 4 under the same workload; no session holds a large tablespace.
- **mitigation** (s1): end the one session that holds the space, by the `id` from Step 4.

  ```sql
  CALL mysql.rds_kill(<id>);
  ```

  **Risk:** its open transaction is rolled back and its temporary tables are lost; neither can be recovered. Read its user and statement first (`SHOW FULL PROCESSLIST`) and run it only with that workload's owner's agreement, never on a `SLAVE` row: it holds the temporary tables that replication created on this replica, and with statement-based replication it is emptied only when the engine stops (the reboot in Cause E). **Duration:** until the query runs again. **Verification:** the `id` is gone from Step 4 and `FreeStorageSpace` (Step 2) rises.
- **defensive_fix** (s1): set a maximum connection lifetime in the application's pool so sessions are recycled and their space returned. **Verification:** in Step 4 no session stays listed longer than that lifetime.

On an instance class with a local instance store and RDS Optimized Reads, internal temporary files and internal on-disk temporary tables are on that store: for them watch `FreeLocalStorage`, not `FreeStorageSpace`.

### Cause D: PostgreSQL WAL pinned by an inactive replication slot
**Statement:** An inactive logical/physical replication slot (e.g. an orphaned DMS CDC task or a dead subscriber) has no consumer, so PostgreSQL retains all WAL since the slot's `restart_lsn`, filling `pg_wal`.
**Chain:**
- root: an inactive replication slot with no consumer pins WAL from its restart_lsn
- s1: WAL segments accumulate in `pg_wal` and are not recycled
- s2: transaction-log disk usage rises and free storage falls
- D: DiskFull / storage-full (Symptom Recognition)
**Indicators:**
- root: [Step 5] `pg_replication_slots` shows a slot with `active = f` and large `retained_wal`
- s1: [Step 2] `TransactionLogsDiskUsage` climbs while `FreeStorageSpace` falls by about as much
**Interventions:**
- **remediation** (root): confirm which slot holds the WAL and hand the decision to the owner of the replication setup. If its consumer is only stopped, restarting it loses nothing and the WAL is released as it catches up. To restore service first, raise allocated storage (Cause A mitigation).

  ```sql
  SELECT slot_name, slot_type, database, active,
         pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) AS retained_wal
    FROM pg_replication_slots WHERE NOT active;
  ```

  The change is dropping the slot (`pg_drop_replication_slot`), after which PostgreSQL can remove the WAL the slot held. **Risk:** it cannot be undone. `active = f` shows only that the consumer is not connected now, so it also fits a subscriber, DMS task or replica that is only stopped; once the slot is dropped, that consumer cannot resume: a standby must be rebuilt, a logical subscriber re-synchronised. **Who decides:** the owner of the replication setup. This runbook gives no command that drops a replication slot. **Verification:** after the owner's change, re-run Step 5 — the slot is gone; `FreeStorageSpace` (Step 2) rises as WAL is recycled.
- **defensive_fix** (s1): bound WAL retention per slot with `max_slot_wal_keep_size` (PostgreSQL 13+; in MB, `-1`, the default, is unlimited) in the instance's custom parameter group. Read the current state first:

  ```bash
  aws rds describe-db-parameters --db-parameter-group-name <your-parameter-group> \
    --query "Parameters[?ParameterName=='max_slot_wal_keep_size'].[ParameterValue,ApplyType,IsModifiable]"
  ```

  **Risk:** a cap below a slot's `retained_wal` (Step 5) acts as a drop: the slot is invalidated and its consumer rebuilt. The setting reaches every instance that uses the group, so the replication owner picks a cap above every live slot's normal lag. This runbook gives no command that sets it. **Verification:** `SHOW max_slot_wal_keep_size;` shows the cap; Step 5 lists no slot above it.

### Cause E: Shared temporary tablespace (ibtmp1) grown by user-created temporary tables
**Statement:** Workloads that fill large `CREATE TEMPORARY TABLE` tables have grown the shared InnoDB temporary tablespace `ibtmp1`, which extends automatically and by default does not shrink until the engine restarts.
**Chain:**
- root: sessions load or change large user-created InnoDB temporary tables (on MariaDB `ibtmp1` stores the rows; on MySQL 8.0+ only their rollback segments)
- s1: `ibtmp1` auto-extends and keeps its size after the tables are dropped
- s2: `ibtmp1` occupies a large fixed share of allocated storage
- D: free storage exhausted → storage-full (Symptom Recognition)
**Indicators:**
- root: [Step 2] `FreeStorageSpace` drops during the batch or report that builds the temporary tables and does not recover when it ends
- s1: [Step 4] the `ibtmp1` query for the engine shows a large `size_gb` (the default initial size is about 12 MB)
**Interventions:**
- **remediation** (root): change the workload to load and change fewer rows in temporary tables: filter before loading, work in smaller batches, and drop each table when done.

  ```sql
  -- MariaDB 10.6+: re-measure after the changed workload has run (MySQL: Step 4)
  SELECT filename, ROUND(file_size/1024/1024/1024, 2) AS size_gb
    FROM information_schema.innodb_sys_tablespaces WHERE filename LIKE '%ibtmp%';
  ```

  **Verification:** after the next restart `size_gb` stays small under the same workload.
- **mitigation** (s1): reboot the instance to reclaim the space (the tablespace is recreated at its initial size on restart).

  ```bash
  aws rds reboot-db-instance --db-instance-identifier <db-id>
  ```

  **Risk:** a brief outage: every session is cut, open transactions roll back and temporary tables are lost; agree the moment with the service's owner. On a Multi-AZ DB instance this command does not fail over (that needs `--force-failover`). **Precondition:** the instance must be in the `available` state, so one already in `storage-full` cannot be rebooted — raise allocated storage first (Cause A mitigation). **Duration:** until the workload refills `ibtmp1`. **Verification:** re-run Step 4; `ibtmp1` `size_gb` is back at its small initial value.

### Cause Z: Unidentified
**Statement:** The storage-full condition does not match any known cause above (autoscaling, binlogs, session or shared temporary tablespaces, or pinned WAL); the consuming object is unknown.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the database SME.

  ```bash
  aws rds describe-db-instances --db-instance-identifier <db-id> > rds-desc.json
  aws rds describe-events --source-identifier <db-id> --source-type db-instance \
    --duration 1440 > rds-events.json
  aws cloudwatch get-metric-statistics --namespace AWS/RDS \
    --metric-name FreeStorageSpace \
    --dimensions Name=DBInstanceIdentifier,Value=<db-id> \
    --start-time "$(date -u -d '24 hours ago' +%Y-%m-%dT%H:%M:%SZ)" \
    --end-time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    --period 300 --statistics Minimum > freestorage.json
  ```

  **Risk:** none (read-only capture). **Duration:** N/A. **Verification:** the three JSON artifacts exist and are attached to the escalation ticket for SME review.

## Prevention

- Enable storage autoscaling with a sensible ceiling: `aws rds modify-db-instance --db-instance-identifier <db-id> --max-allocated-storage <N>` (at least 10% above allocated storage). Autoscaling fires when free space stays at or below 10% of allocated storage for five minutes and grows by the greatest of 10 GiB, 10% of allocated, or predicted 7h growth.
- Create two CloudWatch alarms on `AWS/RDS` `FreeStorageSpace` (dimension `DBInstanceIdentifier`): a warning at ~25 GB and a critical at ~10 GB.
- Subscribe to RDS event notifications for the `low storage` category to receive `RDS-EVENT-0007` and `RDS-EVENT-0089`, and for `availability` to receive `RDS-EVENT-0221` / `RDS-EVENT-0222`.
- MySQL/MariaDB: keep `binlog retention hours` as low as your replication needs allow (NULL to purge ASAP; max 168h on MySQL); the owner of the replication setup sets it, because a consumer that has not read a purged log cannot continue. Alarm on `BinLogDiskUsage`.
- MySQL 8.0+: reduce on-disk internal temporary tables by indexing sort/group keys, watch `Created_tmp_disk_tables`, and give pooled connections a maximum lifetime. MariaDB: keep user-created temporary tables small (Cause E).
- PostgreSQL: alert on inactive replication slots and on `TransactionLogsDiskUsage`, and have the replication owner set `max_slot_wal_keep_size` (PostgreSQL 13+) above every live slot's normal lag, since a slot past the cap is lost; run regular `VACUUM` to control table bloat and set `temp_file_limit` to cap runaway temp spill.

## Sources

- [CHAP Troubleshooting](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/CHAP_Troubleshooting.html) — RDS troubleshooting overview; storage-full state behavior and that the instance is unreachable when full.
- [Rds out of storage](https://repost.aws/knowledge-center/rds-out-of-storage) — resolving RDS out-of-storage; increase allocated storage by ≥10%, use autoscaling.
- [Storage full rds cloudwatch alarm](https://repost.aws/knowledge-center/storage-full-rds-cloudwatch-alarm) — FreeStorageSpace CloudWatch alarms; 25 GB / 10 GB thresholds.
- [Rds mysql storage full issues](https://repost.aws/knowledge-center/rds-mysql-storage-full-issues) — MySQL storage-full: SHOW BINARY LOGS, information_schema.tables, ibtmp1 query.
- [Mysql stored proc configuring](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/mysql-stored-proc-configuring.html) — `mysql.rds_set_configuration('binlog retention hours', N)` (max 168), `mysql.rds_show_configuration`, NULL = purge ASAP.
- [USER PIOPS.Autoscaling](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PIOPS.Autoscaling.html) — autoscaling via `--max-allocated-storage`; the 10% / 26% threshold rule; growth = max(10 GiB, 10%, predicted 7h).
- [USER PIOPS.ModifyingExisting.ScalingUp](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PIOPS.ModifyingExisting.ScalingUp.html) — scaling up allocated storage with `modify-db-instance`; no reduction, `storage-optimization`, four modifications in 24 hours.
- [modify-db-instance — AWS CLI Reference](https://docs.aws.amazon.com/cli/latest/reference/rds/modify-db-instance.html) — `--apply-immediately` and pending modifications, `--iops` with a storage increase.
- [Amazon RDS metrics](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-metrics.html) — `FreeStorageSpace`, `BinLogDiskUsage`, `TransactionLogsDiskUsage`.
- [Rebooting a DB instance](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_RebootInstance.html) — the `available` state, outage and failover in Cause E.
- [MySQL: InnoDB temporary tablespaces](https://dev.mysql.com/doc/refman/8.4/en/innodb-temporary-tablespace.html) and [INNODB_SESSION_TEMP_TABLESPACES](https://dev.mysql.com/doc/refman/8.4/en/information-schema-innodb-session-temp-tablespaces-table.html) — session and global temporary tablespaces, when each is emptied (Causes C and E).
- [MariaDB: InnoDB temporary tablespaces](https://mariadb.com/docs/server/server-usage/storage-engines/innodb/innodb-tablespaces/innodb-temporary-tablespaces) — user-created temporary tables in `ibtmp1`, shrunk by a restart (Cause E); [INNODB_SYS_TABLESPACES](https://mariadb.com/docs/server/reference/system-tables/information-schema/information-schema-tables/information-schema-innodb-tables/information-schema-innodb_sys_tablespaces-table) — its size.
- [RDS for MySQL: ending a session or query](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/mysql-stored-proc-ending.html) — `mysql.rds_kill` in Cause C.
- [RDS Optimized Reads for MySQL](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-optimized-reads.html) — temporary tables on the instance store, `FreeLocalStorage`.
- [MySQL: PURGE BINARY LOGS](https://dev.mysql.com/doc/refman/8.0/en/purge-binary-logs.html) and [PostgreSQL: logical decoding concepts](https://www.postgresql.org/docs/current/logicaldecoding-explanation.html) — what a consumer loses when a log is purged or a slot dropped.
- [Diskfull error rds postgresql](https://repost.aws/knowledge-center/diskfull-error-rds-postgresql) — PostgreSQL DiskFull; WAL pinned by inactive replication slots; pg_replication_slots query; max_slot_wal_keep_size; VACUUM for bloat.
- [USER Events.Messages](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_Events.Messages.html) — RDS event categories and exact low-storage event messages (RDS-EVENT-0007, 0089, 0221, 0222).
