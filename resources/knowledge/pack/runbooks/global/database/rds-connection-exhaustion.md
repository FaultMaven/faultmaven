---
id: "rds-connection-exhaustion"
title: "AWS RDS Connection Exhaustion: max_connections Reached"
domain: database
service: aws-rds
symptom_class: [connection_refused, latency]
severity: high
scope: global
version: "1.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [too-many-connections, error-1040, max-connections, rds-proxy, database-connections]
difficulty: intermediate
---

## Symptom Recognition

- MySQL/MariaDB clients fail with: `ERROR 1040 (HY000): Too many connections`
- PostgreSQL clients fail with: `FATAL: remaining connection slots are reserved for non-replication superuser connections` (PostgreSQL 15 and earlier), or `FATAL: remaining connection slots are reserved for roles with the SUPERUSER attribute` or `... for roles with privileges of the "pg_use_reserved_connections" role` (PostgreSQL 16 and later)
- PostgreSQL clients may also see: `FATAL: sorry, too many clients already`
- New connections are refused while existing sessions keep working (intermittent connect failures under load).
- CloudWatch `DatabaseConnections` for the instance is flat at, or oscillating just below, the instance `max_connections` value.
- Application-side: spiking p99 query latency and connection-pool checkout timeouts immediately before connections start being refused.

## Applicability

- Engines: Amazon RDS for MySQL 8.0 and RDS for PostgreSQL 13 and later (the refused-connection message changed in PostgreSQL 16). The pattern also holds for RDS for MariaDB and Aurora, but their default `max_connections` formulas differ, an Aurora cluster is registered with `--db-cluster-identifiers`, and the SQL here was checked against the MySQL 8.0 and PostgreSQL manuals only.
- Required AWS access: `rds:DescribeDBInstances`, `rds:DescribeDBParameters`, `cloudwatch:GetMetricStatistics`, `pi:GetResourceMetrics` (if Performance Insights is enabled), and `rds:CreateDBProxy` / `rds:RegisterDBProxyTargets` / `rds:ModifyDBProxyTargetGroup` for the RDS Proxy remediation, `rds:ModifyDBInstance` and `rds:ModifyDBParameterGroup` for Cause C.
- Required DB access: an admin DB user (MySQL needs `PROCESS`; PostgreSQL needs a role that sees every session in `pg_stat_activity`, such as a member of `rds_superuser`). MySQL keeps one extra connection for accounts with `CONNECTION_ADMIN`, but the privileges AWS lists for the RDS master user do not include it, so do not count on that slot. If no session can be opened, start with Steps 1 and 3, which need no database login.
- Tools: AWS CLI v2 (`aws rds`, `aws cloudwatch`, `aws pi`), and `mysql` or `psql` clients. The `date -u -d '1 hour ago'` forms are GNU `date` (Linux); on macOS/BSD compute the start time another way.

## Diagnostic Steps

### Step 1: Read the configured connection limit and live connection count

```bash
# max_connections as set in the instance's parameter group (a formula by default)
aws rds describe-db-parameters \
  --db-parameter-group-name <your-parameter-group> \
  --query "Parameters[?ParameterName=='max_connections'].[ParameterName,ParameterValue]" \
  --output table

# Live DatabaseConnections over the last hour (Maximum per 60s)
aws cloudwatch get-metric-statistics \
  --namespace AWS/RDS \
  --metric-name DatabaseConnections \
  --dimensions Name=DBInstanceIdentifier,Value=<db-instance-id> \
  --start-time "$(date -u -d '1 hour ago' +%Y-%m-%dT%H:%M:%SZ)" \
  --end-time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --period 60 --statistics Maximum \
  --query 'sort_by(Datapoints,&Timestamp)[].[Timestamp,Maximum]' --output table
```

Expected output: the parameter group's `max_connections` setting, which is the formula text (for example `{DBInstanceClassMemory/12582880}`) unless someone set a number, and a time series of peak connection counts. Read the effective number from the database: `SHOW GLOBAL VARIABLES LIKE 'max_connections';` on MySQL, the `pg_settings` query of Step 2 on PostgreSQL. When exhausted, the `Maximum` series sits at (or just under) the effective limit.

### Step 2: Enumerate live sessions and identify who holds the connections

```sql
-- MySQL / MariaDB (MySQL 8.0 deprecates INFORMATION_SCHEMA.PROCESSLIST in favour of performance_schema.processlist; it still works in 8.0)
SHOW STATUS LIKE 'Threads_connected';
SHOW STATUS LIKE 'Max_used_connections';
SELECT USER, SUBSTRING_INDEX(HOST, ':', 1) AS client_host, DB, COMMAND, STATE,
       COUNT(*) AS conns, MAX(TIME) AS max_time
FROM information_schema.PROCESSLIST
GROUP BY USER, SUBSTRING_INDEX(HOST, ':', 1), DB, COMMAND, STATE
ORDER BY conns DESC;
```

```sql
-- PostgreSQL
SELECT setting::int AS max_connections FROM pg_settings WHERE name = 'max_connections';
SELECT count(*) AS total,
       count(*) FILTER (WHERE state = 'idle') AS idle,
       count(*) FILTER (WHERE state = 'idle in transaction') AS idle_in_txn,
       count(*) FILTER (WHERE wait_event_type = 'Lock') AS waiting_on_lock
FROM pg_stat_activity
WHERE backend_type = 'client backend';
SELECT usename, application_name, client_addr, state, count(*) AS conns,
       max(now() - state_change) AS longest_in_state
FROM pg_stat_activity
WHERE backend_type = 'client backend'
GROUP BY usename, application_name, client_addr, state
ORDER BY conns DESC;
```

Expected output: total session count near the limit, plus a breakdown by user/host/state. A large `idle` or `idle in transaction` count points at a pool/leak; a spread across many distinct app hosts points at fleet growth. On MySQL an idle session shows `COMMAND` = `Sleep`, and `max_time` is in seconds; the list does not say whether an idle session has a transaction open.

### Step 3: Decompose database load by wait event (Performance Insights)

```bash
# metric-queries.json:
#   [{"Metric": "db.load.avg", "GroupBy": {"Group": "db.wait_event"}}]
aws pi get-resource-metrics \
  --service-type RDS \
  --identifier <DbiResourceId> \
  --metric-queries '[{"Metric":"db.load.avg","GroupBy":{"Group":"db.wait_event"}}]' \
  --start-time "$(date -u -d '1 hour ago' +%s)" \
  --end-time "$(date -u +%s)" \
  --period-in-seconds 300 \
  --output json
```

Expected output: average active sessions (AAS) split by wait event. `Client:ClientRead` (PostgreSQL) dominating means sessions are connected but waiting on the application, not the DB. A `Lock:`/`LWLock:` wait event (PostgreSQL) dominating means blocking is holding sessions open. MySQL wait events have other names (for example `wait/synch/mutex/innodb/lock_wait_mutex`), so the absence of `Lock:` clears nothing there. Get `<DbiResourceId>` from `aws rds describe-db-instances --db-instance-identifier <db-instance-id> --query 'DBInstances[0].DbiResourceId' --output text`.

## Causes

### Cause A: Application connection pools oversized for the instance limit
**Statement:** The sum of `pool_max` across all running application instances exceeds the instance `max_connections`, so connection demand at peak fan-out overruns the server's hard slot limit.
**Chain:**
- root: aggregate app pool capacity (instances × pool_max) > server max_connections
- s1: at peak fan-out, app instances simultaneously open their full pools
- s2: server reaches max_connections and rejects further connects
- D: clients get `Too many connections` / `remaining connection slots are reserved`
**Indicators:**
- root: [Step 1] `DatabaseConnections` Maximum reaches the effective `max_connections` (true of every Cause) and running app instances × `pool_max` exceeds it
- s1: [Step 2] sessions are spread across many application hosts, each near its `pool_max`, and most are `idle` (MySQL `Sleep`): not `active` (Cause C), long `idle in transaction` (B) or `waiting_on_lock` (D). `Sleep` also fits B; B's `s2` climb separates them
- D: [Symptom] the refused-connection errors of Symptom Recognition
**Interventions:**
- **remediation** (root): Front the database with RDS Proxy so many client connections multiplex onto a bounded server-side pool, then point the applications at the proxy endpoint (only connections through it are pooled). Use `--engine-family MYSQL` for MySQL or MariaDB.

  ```bash
  aws rds create-db-proxy \
    --db-proxy-name <proxy-name> \
    --engine-family POSTGRESQL \
    --auth AuthScheme=SECRETS,SecretArn=<secret-arn>,IAMAuth=DISABLED \
    --role-arn <iam-role-arn> \
    --vpc-subnet-ids <subnet-1> <subnet-2>

  aws rds register-db-proxy-targets \
    --db-proxy-name <proxy-name> \
    --db-instance-identifiers <db-instance-id>

  # Example; AWS: at least 30% above the highest recently monitored usage
  aws rds modify-db-proxy-target-group \
    --db-proxy-name <proxy-name> \
    --target-group-name default \
    --connection-pool-config MaxConnectionsPercent=70,MaxIdleConnectionsPercent=50
  ```

  **Risk:** the proxy is billed per vCPU-hour and adds an endpoint to the database; pinned sessions are not multiplexed. Its security group must admit the applications and reach the database: that is its owner's decision, and no command is given here. Undo: point the applications back at the instance. **Verification:** Re-run Step 1; `DatabaseConnections` stays below `max_connections` at peak.
- **defensive_fix** (s1): Reduce per-instance `pool_max` so `instances × pool_max + admin_overhead < max_connections` (set in the app's pool config, e.g. HikariCP `maximumPoolSize`, SQLAlchemy `pool_size`), then roll the fleet.

  ```bash
  # Example (Kubernetes): with the smaller pool size in the Deployment's config, restart its pods
  kubectl rollout restart deployment/<app-deployment>
  ```

  **Risk:** every pod is replaced; old and new pods can hold connections at once. **Verification:** Re-run Step 2; the session count at peak stays below the limit.

### Cause B: Leaked / idle-in-transaction connections never returned to the pool
**Statement:** Application code paths open connections (or begin transactions) without reliably closing/committing them, so sessions accumulate in an idle state and permanently consume slots until the limit is hit.
**Chain:**
- root: connections/transactions opened without a guaranteed close/commit (leak)
- s1: sessions accumulate in `idle` / `idle in transaction` state and are never reclaimed
- s2: live slot count climbs monotonically until it reaches max_connections
- D: new connects are refused with the too-many-connections error
**Indicators:**
- root: [Step 2] high `idle in transaction` count with a large `longest_in_state` (MySQL: many `Sleep` sessions with a large `max_time`)
- s1: [Step 2] `idle` (MySQL: `Sleep`) connection count is a large fraction of total and grows over time without matching query activity
- s2: [Step 1] `DatabaseConnections` trends upward monotonically (saw-toothless climb) rather than tracking traffic
**Interventions:**
- **remediation** (root): Fix the leak at the source — wrap acquisition in try/finally (or context managers / RAII) so every connection is closed and every transaction is committed or rolled back; add pool leak detection (e.g. HikariCP `leakDetectionThreshold`).

  ```bash
  # With the patched image or config in the Deployment, restart its pods
  kubectl rollout restart deployment/<app-deployment>
  ```

  **Risk:** every pod is replaced; old and new pods can hold connections at once. **Verification:** Re-run Step 2 after the next peak; `idle in transaction` count stays near zero and total connections track real traffic.
- **mitigation** (s1): List the sessions that have sat idle inside an open transaction, then terminate the leaked ones by pid to free slots while the fix ships (PostgreSQL; the caller must be a member of the session's role or have `pg_signal_backend`). **Risk:** the session's uncommitted work is rolled back and cannot be recovered. A listed session can be a person's or a paused migration: terminate only those of the leaking application, with its owner's agreement. **Duration:** one-shot; it is not a fix, leaks return. **Verification:** Re-run Step 1; `DatabaseConnections` drops.

  ```sql
  -- read-only: sessions idle in transaction > 10 min
  SELECT pid, usename, application_name, client_addr, now() - state_change AS idle_for, query
  FROM pg_stat_activity
  WHERE state IN ('idle in transaction', 'idle in transaction (aborted)')
    AND now() - state_change > interval '10 minutes'
  ORDER BY idle_for DESC;
  -- one leaked session from that list:
  -- SELECT pg_terminate_backend(<pid>);
  ```

  On MySQL, `SELECT ID, USER, HOST, DB, TIME FROM information_schema.PROCESSLIST WHERE COMMAND = 'Sleep' ORDER BY TIME DESC;` lists idle sessions (read-only; it does not show an open transaction), and `CALL mysql.rds_kill(<ID>);` ends one leaked session from that list, under the same conditions.

### Cause C: Instance memory too small, capping max_connections below real demand
**Statement:** The DB instance class has too little memory, and because RDS derives `max_connections` from `DBInstanceClassMemory`, the formula-computed limit is genuinely below the workload's legitimate concurrent-connection need.
**Chain:**
- root: instance class memory is undersized for the workload's concurrency
- s1: the RDS formula yields a low max_connections (PostgreSQL `LEAST({DBInstanceClassMemory/9531392}, 5000)`; MySQL `{DBInstanceClassMemory/12582880}`)
- s2: legitimate peak demand exceeds that computed ceiling
- D: connects are refused at the limit even with healthy pools and no leaks
**Indicators:**
- root: [Step 1] configured `max_connections` is the default formula value (not a hand-raised override) and is low relative to demand
- s1: [Step 2] sessions are predominantly `active` and few are `waiting_on_lock` (a PostgreSQL session blocked on a lock also shows `active`) — demand is legitimate
- D: [Symptom] error occurs at peak load with pools correctly sized
**Interventions:**
- **remediation** (root): Scale the instance up to a class with more memory than its current one; this raises the formula-derived `max_connections` automatically (AWS best practice: scale up before raising the parameter). **Risk:** an outage occurs while the class changes, and the bill changes. `--apply-immediately` starts it now and also applies any pending modifications; without it the change waits for the next maintenance window. Read both first: the command also accepts a smaller class.

  ```bash
  aws rds describe-db-instances --db-instance-identifier <db-instance-id> \
    --query 'DBInstances[0].[DBInstanceClass,PendingModifiedValues]'

  aws rds modify-db-instance \
    --db-instance-identifier <db-instance-id> \
    --db-instance-class <larger-instance-class> \
    --apply-immediately
  ```

  **Verification:** After the modify completes, re-run Step 1; the formula-derived `max_connections` is higher and `DatabaseConnections` peak now sits below it.
- **mitigation** (s1): Raise `max_connections` in the instance's custom parameter group as a stopgap (a default group cannot be changed). **Risk:** AWS warns against exceeding the default value: each connection consumes memory and a low-memory instance can crash. Every instance that uses the group gets the change. On MySQL `ApplyMethod=immediate` applies it without a reboot; on PostgreSQL the parameter is static: use `pending-reboot`, and it takes effect only after a reboot (an outage). Undo: set the old value back. **Duration:** until the scale-up. **Verification:** Re-run Step 1; CloudWatch `FreeableMemory` stays well above zero.

  ```bash
  aws rds modify-db-parameter-group \
    --db-parameter-group-name <your-parameter-group> \
    --parameters "ParameterName=max_connections,ParameterValue=<higher-value>,ApplyMethod=<immediate|pending-reboot>"
  ```

### Cause D: Sessions pinned open by long-running queries or lock contention
**Statement:** A blocking lock or a set of long-running queries holds backend sessions open far longer than normal, so connection turnover collapses and the live slot count climbs to the ceiling even though request volume is normal.
**Chain:**
- root: a blocking transaction / long-running query holds locks and pins sessions
- s1: blocked sessions stack up waiting, each consuming a connection slot
- s2: connection turnover stalls and live slot count rises to max_connections
- D: new connects are refused while blocked sessions occupy the slots
**Indicators:**
- root: [Step 3] Performance Insights `db.load.avg` is dominated by a `Lock:`/`LWLock:` wait event (RDS for PostgreSQL names, for example `Lock:transactionid`, `Lock:Relation`; MySQL names start with `wait/`, so use `s1` there)
- s1: [Step 2] `waiting_on_lock` is high (PostgreSQL), or many sessions share one `STATE` with `COMMAND` other than `Sleep` and a large `max_time` (MySQL)
- s2: [Step 1] `DatabaseConnections` climbs during the lock window while traffic is flat
**Interventions:**
- **remediation** (root): Eliminate the blocking pattern — add the missing index, shorten the transaction, or remove the long-held lock in application code; deploy the fix.

  ```bash
  # With the fixed image or config in the Deployment, restart its pods
  kubectl rollout restart deployment/<app-deployment>
  ```

  **Risk:** every pod is replaced; old and new pods can hold connections at once. **Verification:** Re-run Step 3; the `Lock:`/`LWLock:` wait event no longer dominates `db.load.avg` and Step 1 connection count tracks traffic again.
- **mitigation** (s1): Terminate the specific blocking session to release its locks and let queued sessions drain (PostgreSQL shown; the caller must be a member of the session's role or have `pg_signal_backend`). **Risk:** rolls back the blocker's transaction; the work is lost and cannot be recovered. Read who it is and what it runs first: a migration or a batch job is stopped only with its owner's agreement. **Duration:** one-shot. **Verification:** Re-run Step 2; blocked sessions clear and connection count falls.

  ```sql
  -- PostgreSQL: find then terminate the blocking backend
  SELECT blocked.pid AS blocked_pid, blocking.pid AS blocking_pid,
         blocking.usename, blocking.application_name, blocking.state, blocking.query
  FROM pg_stat_activity blocked
  JOIN pg_stat_activity blocking
    ON blocking.pid = ANY(pg_blocking_pids(blocked.pid));
  -- SELECT pg_terminate_backend(<blocking_pid>);
  ```

  On MySQL 8.0, `SELECT waiting_pid, blocking_pid, blocking_trx_started, blocking_query FROM sys.innodb_lock_waits;` lists the blockers (`blocking_query` is `NULL` when the blocker is idle), and `CALL mysql.rds_kill(<blocking_pid>);` ends one, under the same conditions.

### Cause Z: Unidentified
**Statement:** The connection exhaustion does not match any known root cause above, or the available signals are insufficient to isolate a single root.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot and escalate to the database SME. **Risk:** none (read-only capture). **Duration:** N/A. **Verification:** snapshot artifacts attached to the incident.

  ```bash
  TS=$(date -u +%Y%m%dT%H%M%SZ)
  aws rds describe-db-instances --db-instance-identifier <db-instance-id> > rds-instance-$TS.json
  aws rds describe-db-parameters --db-parameter-group-name <your-parameter-group> > rds-params-$TS.json
  aws cloudwatch get-metric-statistics --namespace AWS/RDS \
    --metric-name DatabaseConnections \
    --dimensions Name=DBInstanceIdentifier,Value=<db-instance-id> \
    --start-time "$(date -u -d '3 hours ago' +%Y-%m-%dT%H:%M:%SZ)" \
    --end-time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    --period 60 --statistics Maximum Average > rds-connections-$TS.json
  aws pi get-resource-metrics --service-type RDS --identifier <DbiResourceId> \
    --metric-queries '[{"Metric":"db.load.avg","GroupBy":{"Group":"db.wait_event"}}]' \
    --start-time "$(date -u -d '3 hours ago' +%s)" --end-time "$(date -u +%s)" \
    --period-in-seconds 300 > rds-pi-$TS.json
  ```

## Prevention

- Front high-fan-out workloads with RDS Proxy and bound the pool via `MaxConnectionsPercent`, set at least 30% above the highest recently monitored connection usage (AWS's headroom for redistribution across proxy nodes).
- Size application pools by budget: `Σ(instances × pool_max) + admin_overhead < max_connections`; re-check whenever the fleet autoscales.
- CloudWatch alarm on `DatabaseConnections` at ~80% of `max_connections` (and on RDS Proxy `DatabaseConnectionsBorrowLatency`).
- Set `idle_in_transaction_session_timeout` (PostgreSQL) and tune `wait_timeout`/`interactive_timeout` (MySQL) so leaked/idle sessions are reaped automatically. They end any session that waits that long, a person's or a migration's too: on PostgreSQL set the timeout per application role, and on MySQL keep it above the pool's own idle lifetime.
- Enable Performance Insights so `db.load.avg` by wait event is already available when an incident starts.
- Scale instance memory up before manually raising `max_connections`; do not exceed the default formula value on memory-constrained classes.

## Sources

- [Troubleshooting for Amazon RDS](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/CHAP_Troubleshooting.html) — RDS connection troubleshooting context.
- [Using Amazon RDS Performance Insights](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights.html) — DBLoad / average active sessions, wait-event dimension.
- [Increase max connections of my RDS for MySQL or PostgreSQL instance (re:Post)](https://repost.aws/knowledge-center/rds-mysql-max-connections) — `max_connections` formulas (MySQL `DBInstanceClassMemory/12582880`, PostgreSQL `LEAST({DBInstanceClassMemory/9531392}, 5000)`), scale-before-raise guidance.
- [Resolve the Too Many Connections error in a MySQL DB instance (re:Post)](https://www.repost.aws/knowledge-center/rds-mysql-too-many-connections) — `ERROR 1040` semantics, `DatabaseConnections` symptom, `SHOW PROCESSLIST`, timeout params.
- [MySQL B.3.2.5 Too many connections](https://dev.mysql.com/doc/refman/8.0/en/too-many-connections.html) — `max_connections + 1` admin reservation, `CONNECTION_ADMIN`, `SHOW PROCESSLIST` for diagnosis.
- [Master user account privileges](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/UsingWithRDS.MasterAccounts.html) — what the RDS master user holds.
- [MySQL sys.innodb_lock_waits](https://dev.mysql.com/doc/refman/8.0/en/sys-innodb-lock-waits.html) and [RDS for MySQL: ending a session or query](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/mysql-stored-proc-ending.html) — finding and ending a blocker in Cause D, `mysql.rds_kill`.
- [Quotas and constraints for Amazon RDS](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/CHAP_Limits.html) — default `max_connections` per engine and how to read the effective value.
- [modify-db-instance](https://docs.aws.amazon.com/cli/latest/reference/rds/modify-db-instance.html) and [modify-db-parameter-group](https://docs.aws.amazon.com/cli/latest/reference/rds/modify-db-parameter-group.html) (AWS CLI Reference) — outage on a class change, `--apply-immediately`, `ApplyMethod`.
- [PostgreSQL: connection settings](https://www.postgresql.org/docs/current/runtime-config-connection.html), [pg_stat_activity](https://www.postgresql.org/docs/current/monitoring-stats.html) and [pg_terminate_backend](https://www.postgresql.org/docs/current/functions-admin.html) — `max_connections` is set at server start only; session states, lock waits and who may end a session.
- [Amazon RDS Proxy pricing](https://aws.amazon.com/rds/proxy/pricing/) — billed per vCPU per hour.
- [RDS Proxy connection considerations](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-proxy-connections.html) — `MaxConnectionsPercent`/`MaxIdleConnectionsPercent`, the 30%-above-usage guidance, pinning.
- [Monitoring RDS Proxy metrics with CloudWatch](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-proxy.monitoring.html) — `DatabaseConnections` vs `MaxDatabaseConnectionsAllowed`, `DatabaseConnectionsBorrowLatency`.
- [create-db-proxy (AWS CLI Reference)](https://docs.aws.amazon.com/cli/latest/reference/rds/create-db-proxy.html) — `--engine-family`, `--auth`, `--role-arn`, `--vpc-subnet-ids` syntax.
- [Creating a proxy for Amazon RDS](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-proxy-creating.html) — `register-db-proxy-targets` association step.
- [get-resource-metrics (AWS CLI Reference)](https://docs.aws.amazon.com/cli/latest/reference/pi/get-resource-metrics.html) and [AWS CLI examples for Performance Insights](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights.API.Examples.html) — `aws pi get-resource-metrics` with `db.load.avg` grouped by `db.wait_event`, `DbiResourceId` identifier.
