---
id: "cassandra-read-write-timeout"
title: "Cassandra read/write timeouts: tombstones, compaction, wide partitions, or GC"
domain: database
service: cassandra
symptom_class: [timeout, latency]
severity: high
scope: global
version: "1.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [readtimeoutexception, tombstone-overwhelming, compaction-backlog, wide-partition, gc-pause]
difficulty: advanced
---

## Symptom Recognition

- Client driver raises `ReadTimeoutException`/`WriteTimeoutException`, e.g. `Cassandra timeout during read query at consistency QUORUM (2 responses were required but only 1 replica responded)`.
- `cqlsh` reports `ReadTimeout`/`WriteTimeout` (the coordinator's timeout) or `OperationTimedOut` (the client-side request timeout of `cqlsh` itself, which can fire before the server's) on a `SELECT`/`INSERT`.
- Server `system.log` tombstone warning: `Read 5000 live rows and 100000 tombstone cells for query SELECT ... (see tombstone_warn_threshold)`.
- Server aborts query: `org.apache.cassandra.db.filter.TombstoneOverwhelmingException: Scanned over 100001 tombstones during query`.
- `GCInspector.java` log line: `ParNew GC in 256ms.` or `G1 Young Generation GC in 1392ms.` followed by the heap pools before and after (logged at INFO above `gc_log_threshold`, default 200 ms; at WARN above `gc_warn_threshold`, default 1000 ms; both names end in `_in_ms` before 4.1).
- `system.log` warning (3.x, 4.x): `Writing large partition <keyspace>/<table>:<key> (<size, e.g. 1.2GiB>) to sstable <file>`. Cassandra 5.0 prints no such line by default; with `partition_size_warn_threshold` set it warns `Partition <keyspace>.<table>:<key> on sstable <file> has size ..., this exceeds the warning threshold of ...`.
- `nodetool tpstats` shows a rising dropped count for `READ`/`MUTATION` (3.x) or `READ_REQ`/`MUTATION_REQ` (4.x, 5.x) messages.

## Applicability

- Apache Cassandra 3.x, 4.x, 5.x (single node or multi-DC cluster).
- Requires shell access to a cluster node and permission to run `nodetool` (JMX) and `cqlsh`. Type no secret on a command line: where JMX authentication is on, use the `-pwf` option of `nodetool`, which reads a file, and let `cqlsh` read its credentials from a file (from 4.1 the credentials file; before, the `[authentication]` section of `cqlshrc`).
- Read access to `system.log`/`debug.log` (default `/var/log/cassandra/`).
- Tools: `nodetool`, `cqlsh`, `grep`, `sstablemetadata` (ships with Cassandra tools).

## Diagnostic Steps

### Step 1: Check cluster/replica availability for the coordinator
```bash
nodetool status <keyspace>
```
Expected output: every node line begins with `UN` (Up/Normal). `DN` or `DL` lines indicate a replica shortfall: fewer replicas are left to answer in time (at replication factor 3 and QUORUM, both of the two left). Each node judges up/down for itself, so run it on more than one node. Fewer Up replicas than the consistency level requires gives `UnavailableException`, not a timeout.

### Step 2: Find dropped requests and GC/compaction pressure
```bash
nodetool tpstats
```
Expected output: a thread-pool table, then a `Message type` / `Dropped` table. The counts are cumulative since the process started: run it twice a minute apart; a `READ`/`MUTATION` row (3.x) or `READ_REQ`/`MUTATION_REQ` row (4.x, 5.x) whose count RISES means the node is shedding load now. `CompactionExecutor`/`MutationStage` pending tasks show backlog.

### Step 3: Inspect compaction backlog
```bash
nodetool compactionstats -H
```
Expected output: `pending tasks: 0` when healthy. A large, persistently rising `pending tasks` count plus active compactions stuck at low `%` indicate a compaction backlog.

### Step 4: Inspect per-table partition size and SSTables-per-read
```bash
nodetool tablehistograms <keyspace> <table>
```
Expected output: a percentile table. A `99%` `Partition Size` in the hundreds of MB, or `99%` `SSTables` per read well above 1, indicates wide partitions or read amplification.

### Step 5: Scan logs for tombstone, GC, and large-partition signatures
```bash
grep -E "tombstone cells for query|TombstoneOverwhelmingException|GCInspector|Writing large partition|exceeds the warning threshold" /var/log/cassandra/system.log
```
Expected output: no matches when healthy. Tombstone, GC, or large-partition lines pinpoint which root cause is active.

### Step 6: Measure coordinator vs local read latency
```bash
nodetool proxyhistograms
```
Expected output: coordinator-side `Read Latency` percentiles in microseconds. A `99%` read latency near or above the configured `read_request_timeout_in_ms` (named `read_request_timeout` from 4.1; default 5000 ms) confirms reads are timing out at the coordinator.

## Causes

### Cause A: Tombstone overload from high-delete / TTL / null-write workload
**Statement:** A delete-heavy, TTL-expiring, or null-writing access pattern accumulates tombstones in a queried partition faster than `gc_grace_seconds`/compaction can purge them, so a single read scans tombstones past `tombstone_warn_threshold` (1000) or `tombstone_failure_threshold` (100000).
**Chain:**
- root: workload generates excess tombstones in a hot partition
- s1: a single read scans tens of thousands of tombstone cells
- s2: coordinator exceeds `read_request_timeout_in_ms` (or aborts the query)
- D: client sees ReadTimeoutException / TombstoneOverwhelmingException
**Indicators:**
- s1: [Step 5] log line `Read 5000 live rows and 100000 tombstone cells for query SELECT ... (see tombstone_warn_threshold)`
- s2: [Step 5] abort line `TombstoneOverwhelmingException: Scanned over 100001 tombstones during query`
- D: [Symptom] driver raises ReadTimeoutException / `OperationTimedOut` on the SELECT
**Interventions:**
- **remediation** (root): redesign the query/model to avoid scanning deleted ranges (e.g. add a time bucket to the partition key so reads target a live bucket), then force a major compaction of the table. It drops only tombstones older than the table's `gc_grace_seconds` (default 864000 s, 10 days); younger ones stay and the warning can continue until they age out. **Risk:** a major compaction rewrites every SSTable of the table on this node (with SizeTieredCompactionStrategy into two large SSTables per data directory), with heavy disk I/O and temporary extra disk space while it runs; run it in a low-traffic window, one node at a time. It removes no live data.

  ```bash
  nodetool compact <keyspace> <table>
  ```
  **Verification:** re-run Step 5; no new `tombstone cells for query` warning appears for that table after the compaction finished.
- **defensive_fix** (s1): a shorter `gc_grace_seconds` lets compaction drop tombstones sooner, but it is also the time a down or unrepaired replica has to learn of a delete: after it, deleted data is repaired back and reappears, and that cannot be undone. This runbook gives no command that changes `gc_grace_seconds`. The owner of the table's data and of the cluster's repair schedule decides it, and only if every node completes a repair of the table within the new value and no node stays down longer than it. Collect the evidence (read-only):

  ```sql
  DESCRIBE TABLE <keyspace>.<table>;
  ```
  ```bash
  sstablemetadata --gc_grace_seconds <candidate_seconds> <path-to-Data.db> | grep "Estimated droppable tombstones"
  ```
  **Verification:** the table's current `gc_grace_seconds` and the droppable-tombstone estimate are recorded for the owner; nothing was changed.

### Cause B: Compaction backlog driven by under-provisioned compaction throughput
**Statement:** Write/flush rate sustainably exceeds the node's compaction rate (throughput cap too low or too few `concurrent_compactors`), so SSTables accumulate, read amplification rises, and reads exceed `read_request_timeout_in_ms`.
**Chain:**
- root: compaction throughput is below the sustained flush rate
- s1: pending compactions and SSTable count climb without recovering
- s2: each read merges many SSTables, raising read latency
- D: reads exceed timeout → ReadTimeoutException
**Indicators:**
- s1: [Step 3] `nodetool compactionstats` shows a large, non-decreasing `pending tasks` count
- s2: [Step 4] `tablehistograms` `99%` `SSTables` per read is well above 1
- D: [Step 6] `proxyhistograms` `99%` Read Latency approaches `read_request_timeout_in_ms`
**Interventions:**
- **remediation** (root): raise compaction throughput so it keeps pace with writes. Read the running cap first with `nodetool getcompactionthroughput` (`0` means unthrottled: then throughput is not the limit, do not set a value). Set `<MiB_per_s>` higher than the value read; the command changes the running node only and is lost at restart, so also set `compaction_throughput` (named `compaction_throughput_mb_per_sec` before 4.1; default 16 in 3.11, 64 MiB/s from 4.0) and, where needed, `concurrent_compactors` in `cassandra.yaml`.

  ```bash
  nodetool setcompactionthroughput <MiB_per_s>
  ```
  **Risk:** compaction then takes more disk I/O from reads; undo by setting the value read before. **Verification:** re-run Step 3; `pending tasks` trends down to a steady low value and Step 4 SSTables-per-read falls toward 1.
- **mitigation** (s1): once the cap is raised, force a major compaction of the one hot table, so that its reads merge fewer SSTables.

  ```bash
  nodetool compact <keyspace> <table>
  ```
  **Risk:** it rewrites every SSTable of the table on this node under the same throughput cap, so it competes with the backlog; expect heavy I/O and temporary disk use of about the table's size (check free space first). With SizeTieredCompactionStrategy it leaves two large SSTables per data directory; that cannot be undone, but no live data is lost. **Duration:** run it in a low-traffic window, one node at a time. **Verification:** Step 4 SSTables-per-read falls for that table and Step 6 read latency falls below the timeout.

### Cause C: Wide partition exceeding safe size
**Statement:** A partition-key design that concentrates unbounded rows into one partition produces a partition large enough that reading/merging it blows past `read_request_timeout_in_ms` and triggers large-partition warnings.
**Chain:**
- root: partition key admits unbounded rows into a single partition
- s1: that partition grows to hundreds of MB across many SSTables
- s2: a read of the partition cannot complete within the read timeout
- D: client sees ReadTimeoutException
**Indicators:**
- s1: [Step 5] log line `Writing large partition <keyspace>/<table>:<key> (<size>) to sstable <file>` (3.x, 4.x; in 5.0 only when `partition_size_warn_threshold` is set, and worded `Partition ... has size ..., this exceeds the warning threshold`, so rely on Step 4 there)
- s1: [Step 4] `tablehistograms` `99%` `Partition Size` in the hundreds of MB
- D: [Step 6] `proxyhistograms` `99%` Read Latency near/above the read timeout
**Interventions:**
- **remediation** (root): re-model the schema to bound partition size by adding a bucketing component (e.g. a date/hash) to the partition key, then backfill into the new table.

  ```sql
  CREATE TABLE <keyspace>.<table>_v2 (
    pk_id text, bucket int, ck timestamp, val text,
    PRIMARY KEY ((pk_id, bucket), ck)
  );
  ```
  **Verification:** re-run Step 4 on the new table; `99%` `Partition Size` is well under 100 MB and Step 5 emits no `Writing large partition` lines.
- **mitigation** (s1): page the large read with a small fetch size / `LIMIT` so each request returns before the timeout while re-modeling is pending.

  ```sql
  SELECT * FROM <keyspace>.<table> WHERE pk_id = ? LIMIT 1000;
  ```
  **Risk:** callers must handle paging and may see partial views; does not shrink the partition. **Duration:** until the schema migration ships. **Verification:** the bounded query returns without `OperationTimedOut`.

### Cause D: Replica shortfall vs requested consistency level
**Statement:** One or more replicas for the queried token range are down or overloaded, so the coordinator cannot collect enough responses to satisfy the requested consistency level (e.g. QUORUM) within `read_request_timeout_in_ms`.
**Chain:**
- root: a replica owning the queried range is DOWN or shedding load
- s1: coordinator gathers fewer responses than the CL requires
- s2: coordinator waits out the read/write timeout
- D: client sees ReadTimeoutException / WriteTimeoutException naming the CL
**Indicators:**
- root: [Step 1] `nodetool status` shows a `DN` (Down/Normal) node owning the range, so fewer replicas are left to answer in time (at replication factor 3 and QUORUM, both of the two left). (If fewer replicas are up than the consistency level requires, the coordinator rejects the query at once with `UnavailableException` "Cannot achieve consistency level ..."; that is not a timeout.)
- s1: [Step 2] `nodetool tpstats` shows a rising dropped count for read or mutation messages on a live replica
- D: [Symptom] driver message `... at consistency QUORUM (2 responses were required but only 1 replica responded)`
**Interventions:**
- **remediation** (root): bring the down replica back (start its Cassandra service and fix what stopped it), wait until Step 1 shows it `UN`, then run repair ON THAT NODE, without `-pr`, so that every range it replicates is repaired (`-pr` covers only its primary ranges). **Precondition:** it was down for less than the smallest `gc_grace_seconds` of its tables (default 10 days; `DESCRIBE TABLE` shows it). After longer, or if you cannot tell, do not start it: data deleted meanwhile is repaired back and reappears, which cannot be undone; the owner of the cluster decides how to replace it.

  ```bash
  nodetool repair <keyspace>
  ```
  **Risk:** repair reads and streams data and adds validation compaction, so it loads replicas that are already timing out; run it once the timeouts have stopped, not during them. **Verification:** re-run Step 1; all replicas show `UN` and the consistency-level timeout no longer occurs.
- **mitigation** (s1): temporarily lower the read consistency level for affected queries (e.g. QUORUM → LOCAL_ONE) so the coordinator can answer from the available replicas. The command below changes only that `cqlsh` session; an application sets its consistency level in its driver configuration or per statement, and the change is made and reverted there.

  ```sql
  CONSISTENCY LOCAL_ONE;
  ```
  **Risk:** weaker consistency may return stale data and break read-your-writes guarantees. **Duration:** only until the down replica is restored. **Verification:** the query returns without timeout; revert to QUORUM after Step 1 shows all `UN`.

### Cause E: Long stop-the-world GC pauses
**Statement:** Heap pressure (often from large reads, wide partitions, or an undersized/mis-tuned heap) drives stop-the-world GC pauses long enough that in-flight read/write requests exceed their timeout while the JVM is paused.
**Chain:**
- root: JVM heap pressure forces long stop-the-world GC pauses
- s1: the node is unresponsive for hundreds of ms to seconds per pause
- s2: in-flight requests on that node exceed their timeout and are dropped
- D: client sees Read/WriteTimeoutException
**Indicators:**
- s1: [Step 5] `GCInspector.java` line `ParNew GC in 256ms.` or `G1 Young Generation GC in 1392ms.`, repeated, with durations of hundreds of ms or more
- s2: [Step 2] `nodetool tpstats` shows the dropped count for read or mutation messages rising with the pauses
- D: [Symptom] intermittent Read/WriteTimeoutException with no single down replica
**Interventions:**
- **remediation** (root): relieve heap pressure at the source — fix the wide-partition/large-read driver (Causes C/A) and right-size/retune the JVM heap and collector in `jvm.options` (3.x) or the `jvm*-server.options` files (4.x, 5.x), e.g. G1 with an adequate `-Xmx`, then restart the node. Restart ONE node at a time, and only when Step 1 shows every other node `UN`: `drain` makes the node stop accepting writes and flush, and until it is back its replicas are missing, so a second replica down at the same time turns timeouts into failed queries.

  ```bash
  nodetool drain && sudo systemctl restart cassandra
  ```
  **Risk:** the node serves nothing from `drain` until it has restarted; no data is lost (drain flushes all tables). **Verification:** Step 1 shows the node `UN` again; re-run Step 5; GC pause lines drop below ~200 ms and Step 2 shows no new dropped messages.
- **mitigation** (s1): reduce per-node read concurrency (`concurrent_reads`, default 32) or cap page sizes on heavy clients until the heap is retuned. From Cassandra 4.0 the read stage is resized live: record the current value with `nodetool getconcurrency ReadStage`, then set `<n>` lower than it. Cassandra 3.x has no `setconcurrency`: there, lower `concurrent_reads` in `cassandra.yaml` and restart the node.

  ```bash
  nodetool setconcurrency ReadStage <n>
  ```
  **Risk:** lower concurrency reduces read throughput and can queue reads until they time out; the value is not written to `cassandra.yaml` and is lost at restart; undo with `nodetool setconcurrency ReadStage <recorded value>`. **Duration:** until heap/collector is retuned and the node restarted. **Verification:** Step 5 shows shorter GC pauses and the Step 2 dropped-message count stops climbing.

### Cause Z: Unidentified
**Statement:** Timeouts persist but none of the above roots are confirmed by the diagnostics.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the Cassandra SME.

  ```bash
  nodetool status > /tmp/cass-status.txt; \
  nodetool tpstats > /tmp/cass-tpstats.txt; \
  nodetool compactionstats -H > /tmp/cass-compaction.txt; \
  nodetool proxyhistograms > /tmp/cass-proxy.txt; \
  tail -n 2000 /var/log/cassandra/system.log > /tmp/cass-system.log
  ```
  **Risk:** none (read-only capture). **Duration:** n/a. **Verification:** snapshot files are non-empty and attached to the escalation ticket.

## Prevention

- Alert on log lines `tombstone cells for query`, `TombstoneOverwhelmingException`, and `Writing large partition` (5.0: `exceeds the warning threshold`); treat any occurrence as actionable.
- Keep partitions under 100 MB. The large-partition warning is on at 100 MB by default in 3.x and 4.x (`compaction_large_partition_warning_threshold_mb`, renamed `compaction_large_partition_warning_threshold` in 4.1); in 5.0 it is off until `partition_size_warn_threshold: 100MiB` is set. Design partition keys with explicit bucketing.
- Monitor the rate of `nodetool tpstats` dropped `READ`/`MUTATION` (4.x, 5.x: `READ_REQ`/`MUTATION_REQ`) and `nodetool compactionstats` `pending tasks`; page when pending compactions stay high.
- Avoid high-volume deletes/null writes and overly long TTLs on read paths. Repair every node well within `gc_grace_seconds` (at least every 7 days for the default of 10), and bring no node back that was down for longer than it.
- Alert on GCInspector pauses > 200 ms; right-size the heap and prefer G1 for large heaps.
- Track coordinator `nodetool proxyhistograms` `99%` read latency against `read_request_timeout_in_ms` and alert before it approaches the timeout.

## Sources

- [Troubleshooting](https://cassandra.apache.org/doc/latest/cassandra/troubleshooting/index.html) — troubleshooting section index (finding nodes, reading logs, using nodetool/tools).
- [Use nodetool](https://cassandra.apache.org/doc/latest/cassandra/troubleshooting/use_nodetool.html) — `nodetool status`, `tpstats` (dropped messages), `proxyhistograms`, `tablehistograms`, `compactionstats` syntax and output.
- [Reading logs](https://cassandra.apache.org/doc/latest/cassandra/troubleshooting/reading_logs.html) — GCInspector pause lines, CompactionTask/flush log entries.
- [Operating](https://cassandra.apache.org/doc/latest/cassandra/managing/operating/index.html) — operating index (compaction, tombstone/repair, logging, monitoring metrics).
- [cassandra.yaml (4.1)](https://github.com/apache/cassandra/blob/cassandra-4.1/conf/cassandra.yaml) — `tombstone_warn_threshold` (1000) / `tombstone_failure_threshold` (100000), timeouts, compaction throughput and large-partition threshold defaults.
- [CASSANDRA-8870](https://issues.apache.org/jira/browse/CASSANDRA-8870) — `TombstoneOverwhelmingException: Scanned over N tombstones during query` exact string.
- [Java driver ReadTimeoutException](https://github.com/apache/cassandra-java-driver/blob/4.x/core/src/main/java/com/datastax/oss/driver/api/core/servererrors/ReadTimeoutException.java) — exact `ReadTimeoutException` consistency-level/replica wording.
- [BigTableWriter.java (4.1)](https://github.com/apache/cassandra/blob/cassandra-4.1/src/java/org/apache/cassandra/io/sstable/format/big/BigTableWriter.java) — `Writing large partition` warning; [NEWS.txt (5.0)](https://github.com/apache/cassandra/blob/cassandra-5.0/NEWS.txt) — its replacement by `partition_size_warn_threshold`.
- [Repair](https://cassandra.apache.org/doc/4.1/cassandra/operating/repair.html) — which ranges `nodetool repair` covers with and without `-pr`; repairing within the gc grace period.
- [Compaction](https://cassandra.apache.org/doc/4.1/cassandra/operating/compaction/index.html) — `gc_grace_seconds`, when a tombstone is dropped, deleted data that reappears.
- [nodetool setconcurrency](https://cassandra.apache.org/doc/4.1/cassandra/tools/nodetool/setconcurrency.html) — resizing the read stage at run time.
