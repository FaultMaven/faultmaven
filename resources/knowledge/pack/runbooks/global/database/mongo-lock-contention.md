---
id: "mongo-lock-contention"
title: "MongoDB Lock Contention and Slow Operations"
domain: database
service: mongodb
symptom_class: [latency, timeout]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [mongodb, wiredtiger, lock-contention, slow-queries, profiling, current-op, tickets]
difficulty: intermediate
---

## Symptom Recognition

- p99 query latency spikes while throughput holds steady or drops
- `db.currentOp()` returns operations with `"waitingForLock": true`
- `serverStatus().globalLock.currentQueue.total` stays high
- Application connection pool exhaustion caused by slow upstream responses
- `mongotop` shows high read or write time concentrated on one or more collections
- MongoDB log entries: `Slow query` warnings for operations exceeding `slowms` (default 100 ms)
- MongoDB 6.0 and earlier: `serverStatus().wiredTiger.concurrentTransactions.read.available` or `.write.available` at `0` for a prolonged period
- `serverStatus().locks.<type>.timeAcquiringMicros` grows rapidly between polls
- Multi-document transaction errors: `Transaction ... has been aborted.` (`NoSuchTransaction`; the transaction number stands between the words) or `operation was interrupted because the transaction exceeded the configured 'transactionLifetimeLimitSeconds'`

## Applicability

Applies to MongoDB 4.4–8.x using the WiredTiger storage engine (standalone, replica set, and sharded cluster topologies, including Atlas M10+). Requires `mongosh` access with privileges to run `db.serverStatus()`, `db.adminCommand()`, `db.currentOp()`, `db.setProfilingLevel()`, and `db.killOp()`. Access to `mongod.log` is required for slow-query log analysis. Atlas free/flex-tier clusters restrict some `serverStatus` fields.

Current `mongosh` releases are documented for MongoDB 7.0 and later: for an older server use a `mongosh` release that supports it.

Run every command against the `mongod` where the operations queue, usually the primary (on a sharded cluster, the primary of the affected shard): without `--host`, `mongosh` connects to the local instance. With access control, add `--host <HOST:PORT> --username <USER> --authenticationDatabase admin` and put `--password` last with no value, so that `mongosh` prompts for it; never type the password on the command line. Seeing other users' operations needs the `inprog` privilege action, ending them `killop`, ending their sessions `killAnySession`; who holds them is decided by the owner of the database's access control.

## Diagnostic Steps

### Step 1: Check global lock queue depth

```bash
mongosh --eval '
  const s = db.serverStatus();
  printjson({
    currentQueue: s.globalLock.currentQueue,
    activeClients: s.globalLock.activeClients
  });
'
```

Expected output: `currentQueue.readers` and `currentQueue.writers` both `0` when idle. A consistently small queue of short operations is normal; a queue that stays high means many requests are waiting for a lock.

### Step 2: Identify operations waiting for locks

```bash
mongosh --eval '
  db.currentOp({ "waitingForLock": true }).inprog.forEach(function(op) {
    printjson({
      opid: op.opid,
      op: op.op,
      ns: op.ns,
      secs_running: op.secs_running,
      desc: op.desc
    });
  });
'
```

Expected output: List of blocked operations with namespace and wait duration. Multiple operations sharing the same `ns` identifies the contention hotspot collection.

### Step 3: Identify active slow operations and their query plans

```bash
mongosh --eval '
  db.currentOp({ "active": true, "secs_running": { "$gt": 5 } }).inprog.forEach(function(op) {
    printjson({
      opid: op.opid,
      op: op.op,
      ns: op.ns,
      secs_running: op.secs_running,
      waitingForLock: op.waitingForLock,
      writeConflicts: op.writeConflicts,
      planSummary: op.planSummary,
      command: op.command
    });
  });
'
```

Expected output: Long-running operations with `planSummary` field. `"COLLSCAN"` means the operation scans the whole collection. `waitingForLock` tells an operation that is itself waiting from one that runs; `writeConflicts` counts conflicts with other writes on the same document.

### Step 4: Check WiredTiger concurrency ticket availability

```bash
mongosh --eval '
  const s = db.serverStatus();
  const ct = (s.queues && s.queues.execution) ? s.queues.execution : s.wiredTiger.concurrentTransactions;
  printjson({ read: ct.read, write: ct.write });
'
```

Expected output: JSON with `totalTickets`, `available`, and `out` for read and write (`wiredTiger.concurrentTransactions` through MongoDB 7.x, `queues.execution` from 8.0). Through MongoDB 6.0 the default is 128 tickets of each type, and `available: 0` for a prolonged period likely indicates an overload. From 7.0 the server adjusts the number of tickets itself, up to 128, and `available: 0` does not by itself indicate an overload: judge by a queue in Step 1 that persists.

### Step 5: Check lock acquisition wait times by lock type

```bash
mongosh --eval '
  const locks = db.serverStatus().locks;
  for (const [type, stats] of Object.entries(locks)) {
    if (stats.acquireWaitCount && Object.values(stats.acquireWaitCount).some(v => v > 0)) {
      printjson({ lockType: type, acquireWaitCount: stats.acquireWaitCount, timeAcquiringMicros: stats.timeAcquiringMicros });
    }
  }
'
```

Expected output: Lock types with non-zero wait counts. High `timeAcquiringMicros` under `Global` indicates server-wide bottleneck; under `Collection` indicates a specific collection hotspot.

### Step 6: Enable profiler and capture slow operations

```bash
mongosh --eval 'printjson(db.getSiblingDB("<DB>").setProfilingLevel(1, { slowms: 100 }))'
```

Replace `<DB>` with the database of the hot namespace from Steps 2–3: the profiler is enabled per database and writes to that database's `system.profile`. Run it on a `mongod` (profiling is not available on `mongos`). Profiling can degrade performance and uses disk, and `slowms` also sets the threshold of the slow-query log. The output shows the previous settings: note `was` and `slowms`. After 2–5 minutes of production traffic, query profiled operations:

```bash
mongosh --eval '
  db.getSiblingDB("<DB>").system.profile.find({ millis: { $gt: 100 } })
    .sort({ ts: -1 }).limit(20)
    .forEach(function(doc) {
      printjson({
        op: doc.op, ns: doc.ns, millis: doc.millis,
        planSummary: doc.planSummary,
        docsExamined: doc.docsExamined, nreturned: doc.nreturned,
        keysExamined: doc.keysExamined
      });
    });
'
```

Expected output: Slow operations with per-query efficiency metrics. As a rule of thumb, a `docsExamined / nreturned` ratio above 10 suggests a missing or wrong index.

Then restore the settings noted above (`was` is `0` if the profiler was off):

```bash
mongosh --eval 'printjson(db.getSiblingDB("<DB>").setProfilingLevel(<WAS>, { slowms: <PREVIOUS_SLOWMS> }))'
```

### Step 7: Examine index coverage on the hot collection

Replace `<DB>` and `<COLLECTION>` with the namespace from Steps 2–3:

```bash
mongosh --eval '
  db.getSiblingDB("<DB>").<COLLECTION>.aggregate([{ $indexStats: {} }])
    .forEach(function(s) { printjson({ name: s.name, ops: s.accesses.ops, since: s.accesses.since }); });
'
```

Expected output: Index names with access counts by user requests, for the node you are connected to only, since its last restart (or since the index was created or modified). `ops: 0` means no user request used the index on this node; internal uses such as TTL deletions are not counted. Missing compound index for the hot query pattern appears as a `COLLSCAN` in profiler.

### Step 8: Check WiredTiger cache pressure

```bash
mongosh --eval '
  const c = db.serverStatus().wiredTiger.cache;
  printjson({
    used_bytes: c["bytes currently in the cache"],
    max_bytes: c["maximum bytes configured"],
    app_evictions: c["pages evicted by application threads"],
    dirty_bytes: c["tracked dirty bytes in the cache"]
  });
'
```

Expected output: Cache occupancy values. Rising `pages evicted by application threads` means application threads are doing eviction work, adding latency to every operation.

### Step 9: List open multi-document transactions

```bash
mongosh --eval '
  db.getSiblingDB("admin").aggregate([
    { $currentOp: { allUsers: true, idleSessions: true } },
    { $match: { "transaction.timeOpenMicros": { $exists: true } } },
    { $sort: { "transaction.timeOpenMicros": -1 } }
  ]).forEach(function(op) {
    printjson({
      type: op.type, lsid: op.lsid, client: op.client, appName: op.appName,
      timeOpenMicros: op.transaction.timeOpenMicros,
      timeInactiveMicros: op.transaction.timeInactiveMicros,
      expiryTime: op.transaction.expiryTime
    });
  });
'
```

Expected output: One document per open transaction, oldest first. `type: "idleSession"` is a transaction that is idle between statements but still holds its locks; `db.currentOp()` with `active: true` (Step 3) does not show it. `expiryTime` is when the server will time it out.

## Causes

### Cause A: Missing index causing full collection scan

**Statement:** A frequently executed query lacks a supporting index, so each run reads the whole collection and uses a storage-engine read ticket for much longer than an indexed query would.

**Chain:**
- root: A frequently executed query has no supporting index for its filter.
- s1: The query falls back to a COLLSCAN, reading every document in the collection.
- s2: On large collections each scan keeps using a read ticket for seconds.
- s3: Concurrent unindexed queries use up the tickets; new operations queue.
- D: p99 latency spikes and operations queue for lock/ticket access (Symptom).

**Indicators:**
- s1: [Step 3] `planSummary` contains `"COLLSCAN"` on the hot namespace
- s1: [Step 6] `docsExamined` greatly exceeds `nreturned` in profiler output

**Interventions:**
- **remediation** (root): create a compound index following the equality-sort-range (ESR) guideline for the hot query pattern. Run it on the primary.

  ```bash
  mongosh --eval '
    db.getSiblingDB("<DB>").<COLLECTION>.createIndex(
      { "<EQ_FIELD>": 1, "<SORT_FIELD>": -1, "<RANGE_FIELD>": 1 },
      { name: "idx_compound_esr" }
    );
  '
  ```

  **Risk:** as for the single-field index below; every later write also maintains the index. **Verification:** Re-run `explain("executionStats")` on the slow query; confirm the winning plan has an `IXSCAN` stage and `executionStats.totalDocsExamined` is close to `executionStats.nReturned`. Rollback: `dropIndex("idx_compound_esr")` on the same collection (it removes only the index this step created).
- **mitigation** (s1): build a single-field index to relieve the COLLSCAN while the ESR index is designed.

  ```bash
  mongosh --eval '
    db.getSiblingDB("<DB>").<COLLECTION>.createIndex(
      { "<FIELD>": 1 },
      { name: "idx_<FIELD>" }
    );
  '
  ```

  **Risk:** An index build (MongoDB 4.2+) holds an exclusive lock on the collection briefly at its beginning and end and yields to reads and writes in between. It waits behind a transaction open on that collection, and new operations queue behind it: start it when Step 9 lists no long-open transaction. On a replica set it runs on all data-bearing members at once. It uses extra disk and memory. Do not stop a build on a replica set or sharded cluster with `killOp`: use `dropIndex("idx_<FIELD>")`, which is also the rollback. **Duration:** Index build time depends on collection size. **Verification:** Re-run Step 6; confirm the query's `docsExamined`/`nreturned` ratio drops.

### Cause B: DDL operation holding exclusive collection lock

**Statement:** A DDL operation (`dropIndex`, `dropCollection`, `renameCollection`, or `reIndex`) holds an exclusive collection-level lock, blocking all concurrent reads and writes to that namespace.

**Chain:**
- root: A DDL command (dropIndex/dropCollection/renameCollection/reIndex) is running.
- s1: It holds an exclusive (W) lock on the collection; reIndex holds it until it completes.
- s2: All reads and writes against that namespace queue behind the W lock.
- D: p99 latency spikes and operations queue for lock access (Symptom).

**Indicators:**
- root: [Step 3] a DDL command (`command.dropIndexes`, `drop`, `renameCollection`, `reIndex`) with high `secs_running` and `waitingForLock: false`; if it is itself `waitingForLock: true`, look for an open transaction in Step 9
- s2: [Step 2] Multiple operations with `waitingForLock: true` targeting the same `ns`
- s1: [Step 5] `Collection` lock type shows high `timeAcquiringMicros`

**Interventions:**
- **remediation** (root): run DDL only in low-traffic maintenance windows. `reIndex` is deprecated since MongoDB 6.0 and from 5.0 runs only on a standalone; on 4.4 avoid it on a replica set. The command below is the form of a planned index drop; do not run it during the incident.

  ```bash
  mongosh --eval '
    db.getSiblingDB("<DB>").<COLLECTION>.dropIndex("<INDEX_NAME>");
  '
  ```

  **Precondition:** Step 7 shows `ops: 0` for that index on every member that serves reads, and it is not a unique or TTL index. First hide it with `hideIndex("<INDEX_NAME>")` and watch for plans turning into `COLLSCAN`; `unhideIndex` restores it at once. If this cannot be shown, do not drop the index. **Risk:** the drop takes an exclusive collection lock and removes the index for every query; only building it again undoes it. **Verification:** Step 1 queues stay low during the window.
- **mitigation** (root): stop the one DDL that blocks the collection. List the candidates, then kill a single `opid`.

  ```bash
  mongosh --eval '
    db.currentOp({ "active": true, "op": "command" }).inprog
      .filter(o => o.command && (o.command.dropIndexes || o.command.drop ||
        o.command.renameCollection || o.command.reIndex))
      .forEach(o => printjson({ opid: o.opid, ns: o.ns, client: o.client, secs_running: o.secs_running, command: o.command }));
  '
  mongosh --eval 'printjson(db.killOp(<OPID>))'
  ```

  **Risk:** Kill only a DDL that a client started and whose owner agrees, never an internal database operation. The command fails on its client and must be issued again in a window; check the indexes afterwards with `getIndexes()`. Never kill an index build (`createIndexes`) this way on a replica set or sharded cluster: `dropIndexes` stops a build. **Duration:** Immediate. **Verification:** Re-run Step 1; the queue drains.

### Cause C: WiredTiger ticket pool exhausted

**Statement:** Long-running operations use up the storage engine's concurrent-transaction tickets, so new reads or writes queue even though no conflicting lock is held.

**Chain:**
- root: Long-running operations use up the tickets of one type.
- s1: The storage engine caps simultaneous transactions (through 6.0, 128 read and 128 write by default; from 7.0 a number the server adjusts, at most 128).
- s2: With no ticket available, new operations of that type queue.
- D: p99 latency spikes and operations queue regardless of lock availability (Symptom).

**Indicators:**
- s2: [Step 4] MongoDB 6.0 and earlier: `read.available: 0` or `write.available: 0` for a prolonged period. From 7.0 the server adjusts the tickets itself and `available: 0` does not by itself indicate an overload
- s2: [Step 1] `currentQueue.readers` or `currentQueue.writers` stays high (on 7.0 and later this is the sign to use), while Step 3 shows many long-running operations and no DDL holding the collection

**Interventions:**
- **remediation** (root): shorten the long-running operations Step 3 lists: index the scans, bound the aggregations, batch the bulk writes. This is the fix on every version, and the only one here for 7.0 and later: the vendor states that modifying the ticket count can cause performance issues or errors and that turning the dynamic algorithm off is decided with MongoDB Support. This runbook gives no command that sets a fixed ticket count on 7.0 and later.

  **Verification:** Re-run Steps 1 and 3 under peak load; the queue stays low.
- **mitigation** (s1): MongoDB 6.0 and earlier only: raise the ticket count at runtime, on the affected `mongod`. `<N>` must be above the `totalTickets` Step 4 shows; note that value first.

  ```bash
  mongosh --eval '
    db.adminCommand({
      setParameter: 1,
      wiredTigerConcurrentReadTransactions: <N>,
      wiredTigerConcurrentWriteTransactions: <N>
    });
  '
  ```

  The parameters were renamed `storageEngineConcurrentReadTransactions` / `storageEngineConcurrentWriteTransactions`: use the name your version's manual gives. **Risk:** More tickets raise CPU and I/O pressure; if the real bottleneck is I/O throughput, latency gets worse. Test the value in staging first. **Undo:** set the `totalTickets` values noted from Step 4 the same way. **Duration:** Immediate; lost at the next restart unless the same names are added under `setParameter` in `mongod.conf`. **Verification:** Re-run Step 4; `available` stays above `0` under load and the Step 1 queue falls.

### Cause D: Long-running aggregation pipeline consuming tickets

**Statement:** An unbounded aggregation pipeline reads a whole collection for minutes, using read tickets that concurrent operations need.

**Chain:**
- root: An aggregation pipeline runs without an early `$match` or `$limit` stage.
- s1: The pipeline scans every document in the source collection before transforming.
- s2: On large collections each run keeps using a read ticket for as long as it scans.
- s3: Concurrent analytical queries stack up until reads queue.
- D: p99 latency spikes and read-side operations queue (Symptom).

**Indicators:**
- root: [Step 3] `op: "command"` with `command.aggregate` present and a high `secs_running` (rule of thumb: above 30)
- s3: [Step 4] MongoDB 6.0 and earlier: read tickets (`read.available`) trending toward `0` during batch/reporting windows (from 7.0 use the read queue of Step 1 instead)

**Interventions:**
- **remediation** (root): add `$match` as the first stage, ensure a supporting index exists for that filter, and bound the run with `maxTimeMS`. Add `$limit` only where the report needs no more rows: it changes the result.

  ```bash
  mongosh --eval '
    db.getSiblingDB("<DB>").<COLLECTION>.aggregate([
      { $match: { "<FILTER_FIELD>": { "$gte": "<VALUE>" } } },
      /* ... remaining stages ... */
    ], { maxTimeMS: 30000, allowDiskUse: true });
  '
  ```

  **Verification:** Re-run Step 3 after optimization; the aggregation no longer appears, or with a much lower `secs_running`. Check the read queue in Step 1 during peak reporting windows.
- **mitigation** (root): stop one long-running aggregation. List the candidates, then kill a single `opid`.

  ```bash
  mongosh --eval '
    db.currentOp({ "active": true, "op": "command", "secs_running": { "$gt": 30 } })
      .inprog.filter(o => o.command && o.command.aggregate)
      .forEach(o => printjson({ opid: o.opid, ns: o.ns, client: o.client, desc: o.desc, secs_running: o.secs_running, command: o.command }));
  '
  mongosh --eval 'printjson(db.killOp(<OPID>))'
  ```

  **Risk:** `<OPID>` is the ONE listed operation that is a client's reporting query, confirmed with its owner: never an internal database operation (the vendor's warning for `killOp`). Its work is lost: the consumer (reporting job, BI connector session) receives `operation was interrupted` and must run it again. **Duration:** Immediate; use `maxTimeMS` on analytical queries to prevent recurrence. **Verification:** Re-run Step 1; the read queue drains (and, on MongoDB 6.0 and earlier, Step 4's read tickets recover).

### Cause E: Large bulk write monopolizing write tickets

**Statement:** Bulk loads submitting thousands of documents per batch keep using write tickets for long periods, so concurrent writes queue during data-load windows.

**Chain:**
- root: A bulk write submits thousands of documents in one ordered batch, often from several loaders at once.
- s1: `insertMany`/`bulkWrite` with `ordered: true` processes documents serially.
- s2: Large batches keep using write tickets for many seconds on a loaded server.
- s3: Concurrent write operations queue.
- D: p99 latency spikes and writes queue during data-load windows (Symptom).

**Indicators:**
- s2: [Step 3] `insert` or `update` operations of the load with a high `secs_running` (rule of thumb: above 10)
- s3: [Step 1] `currentQueue.writers` stays high only while the load runs, and Step 3 shows no DDL on the collection (inserts and updates take compatible intent locks, so they do not lock each other out of a collection)
- s2: [Step 4] MongoDB 6.0 and earlier: write tickets trending to `0` during known data-load windows (from 7.0 use the write queue of Step 1 instead)

**Interventions:**
- **remediation** (root): send smaller batches (rule of thumb: 500–1000 documents) in unordered mode, with a small pause between batches and fewer parallel loaders (application-side change).

  ```javascript
  // Application pseudocode — implement in your driver
  // for each batch of 1000 documents:
  //   db.collection.insertMany(batch, { ordered: false })
  //   await sleep(10)  // 10ms pause between batches
  ```

  Use `ordered: false` only where the order of the writes does not matter. **Verification:** During the next data load the write queue in Step 1 stays low.
- **mitigation** (s2): pause the loader; if it cannot be paused, stop one of its operations. List the candidates, then kill a single `opid`.

  ```bash
  mongosh --eval '
    db.currentOp({ "active": true, "secs_running": { "$gt": 10 } }).inprog
      .filter(o => o.op === "insert" || (o.command && o.command.insert))
      .forEach(o => printjson({ opid: o.opid, ns: o.ns, client: o.client, desc: o.desc, secs_running: o.secs_running }));
  '
  mongosh --eval 'printjson(db.killOp(<OPID>))'
  ```

  **Risk:** `<OPID>` is the ONE listed operation that is the client's bulk load, confirmed with its owner: never an internal database operation (the vendor's warning for `killOp`). The client gets an error. Expect part of the batch to be written: outside a transaction nothing takes it back, so the loader must retry without inserting those documents twice. **Duration:** Immediate. **Verification:** Re-run Step 1; the write queue drains (and, on MongoDB 6.0 and earlier, Step 4's write tickets recover).

### Cause F: Multi-document transaction held open too long

**Statement:** An application leaves a multi-document transaction open, often idle between statements. It keeps its locks until it ends or the server expires it (`transactionLifetimeLimitSeconds`, default 60 s), so writes to the same documents and DDL on the same collections wait behind it.

**Chain:**
- root: The application leaves a transaction open: a remote call between statements, or no abort after an error.
- s1: The transaction keeps its locks until it commits, aborts or expires.
- s2: Outside writes to documents it changed wait for it to end; DDL on its collections waits too, and new operations queue behind that DDL.
- D: Operations queue; past the limit the transaction is aborted and its client gets an error (Symptom).

**Indicators:**
- root: [Step 9] a large `timeOpenMicros`, most of it `timeInactiveMicros`
- s2: [Step 3] active writes with rising `writeConflicts`, or a DDL command that is itself `waitingForLock: true`
- D: [Symptom] `Transaction ... has been aborted` (`NoSuchTransaction`) or `the transaction exceeded the configured 'transactionLifetimeLimitSeconds'`

**Interventions:**
- **remediation** (root): in the application, make no remote call inside a transaction, abort it on every error path, and keep reads that need no transaction outside. **Verification:** Step 9 under normal load lists no long-open transaction.
- **defensive_fix** (s1): lower the limit so the server aborts abandoned transactions sooner.

  ```bash
  mongosh --eval '
    const p = "transactionLifetimeLimitSeconds";
    const old = db.adminCommand({ getParameter: 1, [p]: 1 })[p];
    print("previous value: " + old);
    if (old > 30) printjson(db.adminCommand({ setParameter: 1, [p]: 30 }));
  '
  ```

  **Risk:** longer legitimate transactions are aborted too. It changes one `mongod` until its restart: run it on every member (of every shard) and persist it in `mongod.conf`. **Undo:** set the printed previous value. **Verification:** Step 9 shows none far older than the limit.
- **mitigation** (s1): abort one transaction, on a replica set's primary (not a shard's). `<UUID>` is its `lsid.id` in Step 9.

  ```bash
  mongosh --eval '
    const s = db.getSiblingDB("admin").aggregate([
      { $currentOp: { allUsers: true, idleSessions: true } },
      { $match: { "lsid.id": UUID("<UUID>"), "transaction.timeOpenMicros": { $exists: true } } }
    ]).toArray();
    if (s.length === 1) printjson(db.adminCommand({ killAllSessionsByPattern: [{ lsid: s[0].lsid }] }));
    else print("no single match, nothing killed");
  '
  ```

  **Risk:** run it only if the application's owner agrees; if `expiryTime` is near, wait. The transaction's changes are discarded, its cursors close, and the client's next statement fails (`NoSuchTransaction`): it must retry. Never pass an empty list: that kills all sessions. Prepared transactions are ignored. **Duration:** immediate. **Verification:** Step 9 no longer lists it.

### Cause G: WiredTiger cache pressure causing application-thread eviction

**Statement:** The WiredTiger internal cache is undersized relative to the active working set, forcing application threads to evict pages before they can complete their operations.

**Chain:**
- root: The WiredTiger cache is undersized relative to the active working set.
- s1: Cache use passes the eviction target (WiredTiger default 80%, or 5% for dirty data) and background eviction threads work to bring it down.
- s2: Cache use reaches the eviction trigger (WiredTiger default 95%, or 20% for dirty data), co-opting application threads to evict.
- s3: Operations pay the eviction latency.
- D: p99 latency spikes across all operations (Symptom).

**Indicators:**
- s2: [Step 8] `pages evicted by application threads` is non-zero and increasing between polls
- s2: [Step 8] `used_bytes / max_bytes` near 0.95, or `dirty_bytes / max_bytes` near 0.20

**Interventions:**
- **remediation** (root): compare `max_bytes` from Step 8 with the default cache size, the larger of 50% of (RAM − 1 GB) and 0.256 GB. If the cache was configured below the default, or the process runs in a container whose memory limit was not accounted for, set `cacheSizeGB` to the default for the host or container. The vendor advises against a cache above the default: beyond it, add RAM or reduce the working set (index the scans, bound the aggregations).

  ```yaml
  storage:
    wiredTiger:
      engineConfig:
        cacheSizeGB: <GB>   # 0.5 * (RAM in GB - 1) for this host
  ```

  **Precondition:** note the current `cacheSizeGB` (or that the line is absent). Do not set less than the current value, unless that value exceeds the container's memory limit. **Risk:** it needs a `mongod` restart. On a replica set restart one member at a time, secondaries first, the next only when the last is `SECONDARY` again; when the primary goes down, writes fail until a new one is elected. **Undo:** restore the noted line and restart the same way. **Verification:** Re-run Step 8 under normal load; `pages evicted by application threads` stops rising.
- **mitigation** (s2): reduce what goes through the cache: pause the batch jobs, bulk loads and reports that the command below lists, with their owners.

  ```bash
  mongosh --eval '
    db.currentOp({ "active": true, "secs_running": { "$gt": 5 } }).inprog
      .forEach(o => printjson({ opid: o.opid, op: o.op, ns: o.ns, client: o.client, secs_running: o.secs_running, planSummary: o.planSummary }));
  '
  ```

  This runbook gives no command that resizes the cache at runtime: the vendor reserves that parameter (`wiredTigerEngineRuntimeConfig`) for changes directed by MongoDB engineers. **Risk:** the paused work is delayed; the command itself only reads. **Duration:** as long as the jobs stay paused. **Verification:** Re-run Step 8; the application-thread evictions rise more slowly or stop.

### Cause Z: Unidentified lock contention source

**Statement:** Lock contention or ticket exhaustion is confirmed but none of the specific causes above match the diagnostic output.

**Chain:**
- root: Contention is confirmed but matches no specific cause above (schema anti-patterns, write-skew, shard-key hotspots, time-series bucket locking).
- D: p99 latency spikes and operations queue for lock/ticket access (Symptom).

**Indicators:**
- root: [Default] Steps 1–9 confirm contention but no cause above matches the specific symptom pattern

**Interventions:**
- **mitigation** (D): escalate to MongoDB support (on Atlas, open a support case) with the FTDC files, `mongod.log` covering the incident window and the snapshot below. The FTDC files are the `diagnostic.data` directory under the `mongod`'s `dbPath`, which the server writes at periodic intervals: copy that directory.

  ```bash
  mongosh --quiet --eval '
    printjson(db.serverStatus());
    printjson(db.currentOp(true));
  ' > mongo_contention_snapshot.txt
  ```

  **Risk:** Diagnostic only; the commands read. The snapshot and the log can contain query values: review them before sending. **Duration:** Take the snapshot while the contention lasts. **Verification:** The file holds both documents, and the copied directory covers the incident window.

## Prevention

1. **Index all production query patterns.** Run `explain("executionStats")` on every frequently executed query during development. Alert when `system.profile` shows `planSummary: COLLSCAN` on collections exceeding 100,000 documents.

2. **Monitor queued operations and tickets.** On every version alert on a `globalLock.currentQueue.total` that stays high. On MongoDB 6.0 and earlier also alert when `wiredTiger.concurrentTransactions.read.available` or `write.available` stays near `0` (as a rule of thumb, below 10% of `totalTickets`). From 7.0 the server adjusts the tickets itself and zero available tickets does not by itself indicate an overload.

3. **Keep transactions short and focused.** Limit multi-document transactions to the minimum writes required. Move non-transactional reads outside transaction boundaries. Alert on transactions that stay open (Step 9). Consider a `transactionLifetimeLimitSeconds` below the default 60 only after checking the longest legitimate transaction.

4. **Set `maxTimeMS` on all application queries.** Configure a default operation timeout in the application driver (recommended: 5000–30000 ms depending on SLA) to prevent unbounded queries from consuming tickets indefinitely.

5. **Schedule DDL during maintenance windows.** Collection drops, index drops and `reIndex` (deprecated since 6.0; standalone only from 5.0) acquire exclusive collection locks; an index build holds one only briefly at its beginning and end but still increases write overhead. Any of them waits behind an open transaction, and new operations queue behind it. Plan them for low-traffic periods.

6. **Route analytics reads to secondaries.** Configure `readPreference: "secondaryPreferred"` for reporting and aggregation queries to offload read ticket pressure from the primary, where the report tolerates stale data.

7. **Right-size the WiredTiger cache.** Keep `cacheSizeGB` at its default, the larger of 50% of (RAM − 1 GB) and 0.256 GB; the vendor advises against raising it above the default. Monitor `pages evicted by application threads` and add RAM or reduce the working set if it keeps rising under sustained load.

8. **Shard write-heavy collections proactively.** Choose a shard key with high cardinality that distributes writes evenly (e.g., hashed `_id`). Shard before the single-primary bottleneck emerges, not after.

9. **Limit bulk write batch sizes.** Cap `insertMany` and `bulkWrite` batches (rule of thumb: 500–1000 documents). Use `ordered: false` for idempotent inserts to allow server-side parallelism.

10. **Disable the profiler after investigation.** The profiler writes to `system.profile` for every operation it captures. Restore the previous level and `slowms` on the same database (Step 6) immediately after capturing the data needed for diagnosis.

## Sources

- [MongoDB Manual — Analyzing MongoDB Performance](https://www.mongodb.com/docs/manual/administration/analyzing-mongodb-performance/) — lock contention metrics, globalLock, WiredTiger tickets, connection monitoring
- [MongoDB Manual — FAQ: Concurrency](https://www.mongodb.com/docs/manual/faq/concurrency/) — multi-granularity locking, DDL exclusive locks, intent lock types, lock-free reads (5.0+), sharding concurrency
- [MongoDB Manual — Manage the Database Profiler](https://www.mongodb.com/docs/manual/tutorial/manage-the-database-profiler/) — profiling levels, slowms, system.profile field reference, docsExamined/nreturned interpretation
- [MongoDB Manual — Production Considerations for Transactions](https://www.mongodb.com/docs/manual/core/transactions-production-consideration/) — lifetime limit, locks kept until commit or abort, DDL waiting behind a transaction
- [MongoDB Manual — $currentOp](https://www.mongodb.com/docs/manual/reference/operator/aggregation/currentOp/) — inactive sessions holding locks, `timeOpenMicros`, `expiryTime`
- [MongoDB Manual — killAllSessionsByPattern](https://www.mongodb.com/docs/manual/reference/command/killAllSessionsByPattern/) — ending one session by `lsid`, required privilege, prepared transactions
- [MongoDB Manual — db.killOp()](https://www.mongodb.com/docs/manual/reference/method/db.killOp/) — only client operations, never internal ones
- [MongoDB Manual — serverStatus](https://www.mongodb.com/docs/manual/reference/command/serverStatus/) — queues, tickets by version, cache counters
- [MongoDB Manual — Server Parameters](https://www.mongodb.com/docs/manual/reference/parameters/) — ticket parameters, `transactionLifetimeLimitSeconds`, `wiredTigerEngineRuntimeConfig` warning, FTDC directory
- [MongoDB Manual — Configuration File Options](https://www.mongodb.com/docs/manual/reference/configuration-options/) — default and limits of `cacheSizeGB`
- [MongoDB Manual — Index Builds on Populated Collections](https://www.mongodb.com/docs/manual/core/index-creation/) — locks at the start and end of a build, stopping a build
- [MongoDB Manual — hideIndex()](https://www.mongodb.com/docs/manual/reference/method/db.collection.hideIndex/) — testing the effect of a drop
- [WiredTiger — Cache and eviction tuning](https://source.wiredtiger.com/develop/tune_cache.html) — eviction targets and triggers
