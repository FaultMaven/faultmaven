---
id: "mongo-replicaset-election"
title: "MongoDB Replica-Set Election Storms Disrupting Writes"
domain: database
service: mongodb
symptom_class: [service_unavailable, replication_lag]
severity: high
scope: global
version: "1.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [replica-set, election-timeout, oplog-lag, step-down, network-partition]
difficulty: advanced
---

## Symptom Recognition

- Drivers throw `MongoServerError: not primary` / `not master` and retry writes against a node that just stepped down.
- Writes intermittently fail with `NotWritablePrimary` or `PrimarySteppedDown` (code 189) during write bursts.
- `mongod` log lines on members repeatedly show election activity, e.g.:
  - `Starting an election, since we've seen no PRIMARY in election timeout period` (JSON logs, 4.4+; older text logs: `... no PRIMARY in the past <electionTimeoutMillis>ms`)
  - `Replica set state transition` with `newState: PRIMARY` (JSON logs; older text logs: `transition to PRIMARY from SECONDARY`) followed shortly by `Stepping down from primary, because a new term has begun` or `Stepping down from primary in response to heartbeat`
  - `Can't see a majority of the set, relinquishing primary`
  - `Scheduling priority takeover` (a member with a higher priority than the primary is about to call an election) or `Scheduling catchup takeover` (a member with newer data than a primary that is still catching up)
- `rs.status()` shows the `PRIMARY` role oscillating between members and members flipping to `health: 0` / `stateStr: "(not reachable/healthy)"`.
- Replication lag climbs (`rs.printSecondaryReplicationInfo()` shows secondaries seconds-to-minutes behind), making them ineligible to quickly become primary.

## Applicability

- MongoDB replica sets running replication protocol version 1 (`pv1`), MongoDB 4.0+ (commands valid through 8.x). The log lines quoted are those of 4.4 to 8.0; Step 7 needs 4.2.1+. Current `mongosh` releases are documented for MongoDB 7.0 and later: for an older server use a `mongosh` release that supports it.
- Requires a `mongosh` session connected to the set with the `clusterMonitor` role (read diagnostics) and `clusterManager` / `clusterAdmin` for `rs.reconfig()`; who holds them is decided by the owner of the database's access control.
- Without `--host`, `mongosh` connects to the `mongod` on the local host: each step says which member to ask. With access control, add `--username <USER> --authenticationDatabase admin` and put `--password` last with no value, so that `mongosh` prompts for it; never type the password on the command line.
- OS-level access to each node for `mongod` logs (`/var/log/mongodb/mongod.log` below; otherwise the `systemLog.path` of `mongod.conf`), `ping`, and `mongostat`.
- Tools: `mongosh`, `mongostat`, `mongod` log access, network reachability tooling (`ping`, `mtr`).

## Diagnostic Steps

### Step 1: Capture current replica-set membership and election state

```bash
mongosh --quiet --eval 'rs.status().members.forEach(m => print(
  m.name, "| state="+m.stateStr, "| health="+m.health, "| uptimeSecs="+m.uptime,
  "| pingMs="+(m.pingMs ?? "-"), "| lastHeartbeat="+(m.lastHeartbeat ?? "-")))'
```

Expected output: one line per member. A stable set shows exactly one `state=PRIMARY`, the rest `state=SECONDARY`, all `health=1`. Storm symptoms: members with `health=0`, `state=(not reachable/healthy)`, or a `PRIMARY` that differs from a sample taken seconds earlier. Take several samples, on more than one member: each member reports what it sees itself. For another member, `uptimeSecs` is how long it has been in continuous contact: a value that keeps falling back shows a member that drops out and returns.

### Step 2: Inspect election history and step-down events in the mongod log

```bash
grep -E "election|Stepping down|relinquishing|takeover|state transition|Too stale|heartbeat" /var/log/mongodb/mongod.log | tail -n 40
```

Run it on every member. Expected output: clustered timestamps showing repeated `Starting an election, since we've seen no PRIMARY`, `Stepping down from primary`, or `Scheduling priority takeover` within a short window indicates a storm. A healthy set shows at most an isolated election after a planned restart.

### Step 3: Measure heartbeat round-trip and inter-node reachability

```bash
mongosh --quiet --eval 'rs.status().members.forEach(m => print(
  m.name, "pingMs="+(m.pingMs ?? "self"),
  "lastHeartbeatRecv="+(m.lastHeartbeatRecv ?? "-")))'
```

Run it on every member: both values are as seen from the member you ask. Expected output: `pingMs` per member. Replica members heartbeat every 2s and mark a peer inaccessible if no response within ~10s. Healthy intra-DC `pingMs` is single/low-double digits. As a rule of thumb, values of hundreds-to-thousands of ms, or `lastHeartbeatRecv` stale by >10s, indicate a network partition or saturation.

### Step 4: Measure replication lag against the primary

```bash
mongosh --quiet --eval 'rs.printSecondaryReplicationInfo()'
```

Run it on the primary. Expected output: per-secondary `syncedTo` timestamp and "N secs (M hrs) behind the primary". Near-zero is healthy. Tens of seconds or more means a secondary cannot keep up; lagged secondaries are ineligible to quickly become primary. A delayed member lags by design.

### Step 5: Inspect election/priority/votes configuration and timeouts

```bash
mongosh --quiet --eval 'const c=rs.conf();
  print("electionTimeoutMillis="+c.settings.electionTimeoutMillis,
        "heartbeatTimeoutSecs="+c.settings.heartbeatTimeoutSecs,
        "catchUpTimeoutMillis="+c.settings.catchUpTimeoutMillis,
        "catchUpTakeoverDelayMillis="+c.settings.catchUpTakeoverDelayMillis);
  c.members.forEach(m=>print(m.host,"priority="+m.priority,"votes="+m.votes))'
```

Expected output: cluster-wide timeouts plus `priority`/`votes` per member. Default `electionTimeoutMillis` is 10000. Every member has `priority=1` and `votes=1` by default, and equal priorities cause no takeover; a member whose priority is higher than the current primary's calls an election to replace it.

### Step 6: Check oplog window and replication throughput

```bash
mongosh --quiet --eval 'printjson(db.getReplicationInfo())'
mongostat --rowcount 5
```

Expected output: `db.getReplicationInfo()` returns `timeDiff`/`timeDiffHours` (the oplog window) and `tFirst`/`tLast`. Run both on the primary. A secondary that is down or behind for longer than this window falls off the oplog and requires a resync (rule of thumb: keep at least 24h, often 72h). `mongostat` columns (`insert/query/update`, `dirty`, `used`, `repl`) reveal write bursts and cache pressure on the primary.

### Step 7: Read why elections were called

```bash
mongosh --quiet --eval 'const e=db.serverStatus().electionMetrics;
  printjson({ electionTimeout: e.electionTimeout, priorityTakeover: e.priorityTakeover,
    catchUpTakeover: e.catchUpTakeover, stepUpCmd: e.stepUpCmd, numCatchUps: e.numCatchUps,
    numStepDownsCausedByHigherTerm: e.numStepDownsCausedByHigherTerm })'
```

Run it on every member, twice, some minutes apart, and compare. Expected output: counters of the elections this member called (`called`, `successful`), by reason: `electionTimeout` (it could not reach the primary), `priorityTakeover` (its priority is higher than the primary's), `catchUpTakeover` (its data is newer than the primary's), `stepUpCmd` (handed over by a primary that stepped down). `numCatchUps` counts elections after which this member had to catch up first.

## Causes

### Cause A: Network partition / packet loss isolates the primary from the voting majority
**Statement:** Intermittent network loss or latency keeps the primary from a majority of voting members, or a secondary from the primary, for longer than `electionTimeoutMillis`, so the primary steps down or a cut-off member calls a competing election, again and again.
**Chain:**
- root: lossy/high-latency link drops heartbeats between the primary and ≥1 voting member
- s1: for `electionTimeoutMillis` the primary cannot see a majority of voting nodes, or a secondary cannot see the primary
- s2: the primary steps down to SECONDARY, or an eligible member starts an election
- D: writes fail (`not primary` / `PrimarySteppedDown`) as primacy oscillates
**Indicators:**
- root: [Step 3] `pingMs` in the hundreds-to-thousands of ms or `lastHeartbeatRecv` stale beyond ~10s for at least one member
- s1: [Step 1] run on the primary, `rs.status()` shows a voting member with `health=0` / `state=(not reachable/healthy)` in some samples and `health=1` in others, while its `mongod` keeps running (a member down in every sample is Cause D)
- s2: [Step 7] `electionTimeout.called` rises and `priorityTakeover.called` does not; or [Step 2] the old primary logs `Can't see a majority of the set, relinquishing primary`
- D: [Symptom] drivers report `not primary` / code 189 during the partition window
**Interventions:**
- **remediation** (root): Restore the network path between members (route, MTU, saturated link, firewall) and confirm it in both directions, from each member's host. This runbook gives no command that changes a firewall: the owner of the network decides that.

  ```bash
  mtr --report --report-cycles 20 <PEER_MEMBER_HOST>
  mongosh --quiet --eval 'rs.status().members.forEach(m=>print(m.name,"pingMs="+(m.pingMs ?? "self")))'
  ```

  **Verification:** Re-run Step 3 — all `pingMs` back to single/low-double digits and no member stuck `health=0`; Step 2 shows no new election lines.
- **defensive_fix** (s1): If transient cross-DC latency is expected, raise `electionTimeoutMillis` so brief blips no longer trigger failover. Run it on the primary, in a maintenance window; it never lowers the value.

  ```bash
  mongosh --host <PRIMARY_HOST:PORT> --quiet --eval 'const c=rs.conf(); const old=c.settings.electionTimeoutMillis;
    if (old < 20000) { print("previous value: "+old); c.settings.electionTimeoutMillis=20000; printjson(rs.reconfig(c)) }
    else { print("already "+old+", not changed") }'
  ```

  **Risk:** a higher value makes failover slower when the primary really fails, and `rs.reconfig()` can itself make the primary step down: writes fail until a new one is elected. **Undo:** set the printed previous value the same way. **Verification:** `rs.conf().settings.electionTimeoutMillis` returns the new value and Step 2 shows no new elections over a sustained window.

### Cause B: Replication lag turns one failover into a long or repeated one
**Statement:** The secondaries are far behind when the primary is lost or steps down: the member elected accepts no writes until it has caught up, and a member with newer data can call another election to take over from it, so one failover becomes a long write outage or several elections.
**Chain:**
- root: secondaries apply writes more slowly than the primary accepts them (bulk load, slow disk, network)
- s1: their lag grows; one that falls off the oplog goes to `RECOVERING` and cannot become primary
- s2: the primary is lost or steps down, and a member that is behind another reachable member is elected
- s3: it catches up before it accepts writes (`catchUpTimeoutMillis`, no limit by default); if it is still catching up after `catchUpTakeoverDelayMillis` (default 30 s), a member that is ahead calls a catchup takeover
- D: writes fail through the catch-up and through each further election
**Indicators:**
- s1: [Step 4] a secondary tens of seconds or more behind (rule of thumb), or [Step 1] a member that stays in `RECOVERING`, with `Too stale to catch up` in its log
- s3: [Step 7] `numCatchUps` or `catchUpTakeover.called` rises with the elections, or [Step 2] shows `Scheduling catchup takeover`
- root: [Step 6] large insert/update rates with high `dirty`/`used` on the primary
**Interventions:**
- **remediation** (root): remove the bottleneck on the lagging secondary: its disk, its cache, or the link to its sync source. MongoDB does not document that lag alone starts an election, so also find what took the primary away (Steps 1, 3 and 7). Run on the lagging secondary's host:

  ```bash
  iostat -x 5 3
  ping -c 20 <PRIMARY_HOST>
  ```

  Give secondaries the same disk and cache as the primary. **Verification:** Re-run Step 4 during the next write burst — every secondary stays near 0 secs behind.
- **mitigation** (root): pause or pace the bulk load, with its owner: have the loader request `w: "majority"` acknowledgement after every 100 or 1,000 writes, so that the secondaries can catch up. Watch the lag on the primary:

  ```bash
  mongosh --host <PRIMARY_HOST:PORT> --quiet --eval 'rs.printSecondaryReplicationInfo()'
  ```

  **Risk:** the load takes longer, and its writes wait for the secondaries; the command only reads. **Duration:** until the bottleneck is removed. **Verification:** the lag falls; Step 7 shows no new `catchUpTakeover`.

A member that is too stale to catch up must be resynced, which deletes its data files and copies everything again. This runbook gives no command for it: the owner of the replica set decides, one member at a time, following MongoDB's tutorial on resyncing a member.

### Cause C: Unstable highest-priority member keeps taking the primary role back
**Statement:** The member with the highest `priority` keeps dropping out and returning (restarts, host or link trouble): a lower-priority member is elected each time, and once the returning member has caught up it calls an election to take the role back, so every outage costs two elections.
**Chain:**
- root: the member with the highest `priority` repeatedly becomes unavailable and comes back
- s1: while it is away, a lower-priority member is elected primary
- s2: once back and caught up, it schedules a priority takeover and wins; the lower-priority primary steps down
- D: writes fail during each of the two elections
**Indicators:**
- root: [Step 5] one member has a higher `priority` than the others (equal priorities, the default, cause no takeover), and [Step 1] its `uptimeSecs` seen from another member keeps falling back
- s2: [Step 7] `priorityTakeover.called` rises on that member, or [Step 2] its log shows `Scheduling priority takeover`
- s1: [Step 7] `electionTimeout.called` (or `stepUpCmd.called`, when the primary handed over as it stepped down) rises on a lower-priority member
**Interventions:**
- **remediation** (root): find out why that member drops out (crash, out of memory, host restart, link) and repair it. Read-only, on its own host:

  ```bash
  systemctl status mongod --no-pager
  journalctl --unit=mongod --since="2 hours ago" --no-pager | tail -n 50
  ```

  **Verification:** Step 1 shows its `uptimeSecs` growing without a break; Step 7 shows no new `priorityTakeover`.
- **mitigation** (s2): until it is repaired, lower that one member's priority to the highest of the others, so that it no longer takes the role back. Run it on the primary, while Step 1 shows a stable `PRIMARY`:

  ```bash
  mongosh --host <PRIMARY_HOST:PORT> --quiet --eval 'const c=rs.conf();
    const m=c.members.find(x=>x.host==="<MEMBER_HOST:PORT>");
    const top=Math.max(...c.members.filter(x=>x!==m).map(x=>x.priority));
    if (!m || top<=0 || m.priority<=top) { print("nothing changed: check the host and Step 5") }
    else { print("previous priority: "+m.priority); m.priority=top; printjson(rs.reconfig(c)) }'
  ```

  **Risk:** changing a priority triggers one or more elections, and the primary may step down and close client connections: writes fail until a primary is elected, and writes not yet replicated can be rolled back. The owner of the replica set decides whether to accept that now or wait for a maintenance window. **Undo:** once the member is stable, set the printed priority the same way. **Duration:** until the member is repaired; the setting stays until changed back. **Verification:** Step 5 shows the new priority; Step 7 shows no new `priorityTakeover`.

### Cause D: Lost voting majority (member down or non-voting misconfiguration) prevents a stable primary
**Statement:** The set cannot hold a majority of votes, because voting members stay down or a needed member is set to `votes: 0`, so no node can sustain primacy and the set stays without a writable primary.
**Chain:**
- root: voting members are down, or a needed member has `votes: 0`, so the reachable voting members are not a majority
- s1: the primary no longer sees a majority and steps down
- s2: no remaining member can be elected; the set serves reads at most
- D: writes fail because there is no writable primary
**Indicators:**
- root: [Step 1] the same voting members show `health=0` / `state=(not reachable/healthy)` in every sample, and the members still reachable are not a majority of the voting members (2 of 3, 3 of 5); no member shows `state=PRIMARY`
- root: [Step 5] `rs.conf()` shows a member that should vote with `votes=0`
- s2: [Step 2] repeated `Not starting an election, since we are not electable`, with `I cannot see a majority` in its reason
**Interventions:**
- **remediation** (root): First bring the down voting member back, on that member's own host. Read why it stopped; do not start it if it was stopped on purpose (maintenance, resync, restore).

  ```bash
  systemctl status mongod --no-pager
  tail -n 50 /var/log/mongodb/mongod.log
  ```

  Only when the reason is known and repaired:

  ```bash
  systemctl start mongod
  ```

  **Risk:** if it was primary when it went down, writes it never replicated are rolled back when it rejoins. This runbook gives no command that forces a reconfiguration (`force: true`) on a set with no primary: that can roll back majority-committed writes. The owner of the replica set decides it, following MongoDB's tutorial "Reconfigure a Replica Set with Unavailable Members". **Verification:** Re-run Step 1 — all voting members `health=1`, exactly one stable `PRIMARY`; Step 2 shows no new elections.
- **remediation** (root): only when Step 1 shows a `PRIMARY` again (`rs.reconfig()` runs only there) and Step 5 shows a member that should vote with `votes=0`, and Step 1 shows that member with `health=1`: give that one member its vote, one member per `rs.reconfig()`, at most 7 voting members. A vote given to an unreachable member raises the majority needed and adds nothing to reach it.

  ```bash
  mongosh --host <PRIMARY_HOST:PORT> --quiet --eval 'const c=rs.conf();
    const m=c.members.find(x=>x.host==="<MEMBER_HOST:PORT>");
    if (!m || m.votes!==0) { print("nothing changed: check the host and Step 5") }
    else { m.votes=1; printjson(rs.reconfig(c)) }'
  ```

  **Risk:** `rs.reconfig()` can make the primary step down; writes fail until a primary is elected. The member's `priority` stays 0: it votes but cannot become primary. **Undo:** set `votes` back to 0 the same way. **Verification:** Step 5 shows `votes=1`.

### Cause Z: Unidentified
**Statement:** The election storm does not match any cause above; an unknown trigger (driver retry storm, clock skew, WiredTiger stall, or undiagnosed kernel/network behavior) is destabilizing primacy.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot from every member and escalate to the database SME with the bundle.

  ```bash
  mongosh --quiet --eval 'printjson(rs.status()); printjson(rs.conf()); printjson(db.serverStatus().repl); printjson(db.serverStatus().electionMetrics); rs.printSecondaryReplicationInfo()' > "$HOME/mongo_election_snapshot.txt"
  tail -n 500 /var/log/mongodb/mongod.log >> "$HOME/mongo_election_snapshot.txt"
  ```

  **Risk:** The commands only read; they do not stop the storm. The file holds host names and may hold query values from the log: review it before sharing. **Duration:** N/A — run immediately and escalate. **Verification:** `mongo_election_snapshot.txt` contains `rs.status`, `rs.conf`, the `repl` and `electionMetrics` server status, and recent logs; attach to the SME ticket.

## Prevention

- Deploy an odd number of voting members (3, 5, or 7) so a majority is always well-defined; avoid even voting counts, which can end in tied elections.
- Equal priorities (the default) cause no takeovers. Give a member a higher `priority` only if it is the most reliable one and should take the primary role back after every outage. Set backup/analytics members to `priority: 0`; `votes: 0` also needs `priority: 0`.
- Size the oplog to cover the longest expected secondary downtime — rule of thumb ≥24h, commonly 72h — so brief outages resync via the oplog instead of full resync. Monitor `db.getReplicationInfo().timeDiffHours`.
- Alert on replication lag (`rs.printSecondaryReplicationInfo()` / monitoring) when any secondary exceeds a threshold (e.g., 10s) and on election frequency (`Starting an election` in logs, `electionMetrics` in `serverStatus`).
- Tune `electionTimeoutMillis` to the network: keep the default 10000ms within a low-latency DC; raise it for cross-DC links to tolerate transient latency without failover. With defaults, the median time to elect a new primary should not typically exceed 12s.
- Provision secondaries with disk/cache parity to the primary so they can keep up under write bursts; pace bulk loads.
- Monitor inter-node `pingMs` and packet loss; place voting members on reliable, low-latency links.

## Sources

- [Replica Set Elections — MongoDB Manual](https://www.mongodb.com/docs/manual/core/replica-set-elections/) — heartbeat interval (2s) / 10s inaccessibility, `electionTimeoutMillis` (10s default) trigger, network partition → primary step-down, priority best-effort takeover.
- [Self-Managed Replica Set Configuration — MongoDB Manual](https://www.mongodb.com/docs/manual/reference/replica-configuration/) — `priority`, `votes`, `settings.electionTimeoutMillis`, `heartbeatTimeoutSecs`, `catchUpTimeoutMillis`, `catchUpTakeoverDelayMillis` semantics and constraints.
- [Troubleshoot Replica Sets — MongoDB Manual](https://www.mongodb.com/docs/manual/tutorial/troubleshoot-replica-sets/) — checking replication lag and member status; secondary catch-up failure causes (slow disk flush, cache eviction contention, bulk writes).
- [rs.printSecondaryReplicationInfo() — MongoDB Manual](https://www.mongodb.com/docs/manual/reference/method/rs.printSecondaryReplicationInfo) — `syncedTo` and "secs behind the primary" output; delayed/negative value caveats.
- [rs.status() / replSetGetStatus — MongoDB Manual](https://www.mongodb.com/docs/manual/reference/method/rs.status) — `stateStr`, `health`, `optimeDate`, `lastHeartbeat`, `lastHeartbeatRecv`, `pingMs` field meanings.
- [Replica Set Oplog — MongoDB Manual](https://www.mongodb.com/docs/manual/core/replica-set-oplog/) — oplog size and window, and what happens when a secondary falls outside it. The 24h/72h targets in this runbook are a rule of thumb, not from this page.
- [Analyze MongoDB Performance — MongoDB Manual](https://www.mongodb.com/docs/manual/administration/analyzing-mongodb-performance/) — replication-lag definition and impact on primary eligibility; performance/lock analysis context.
- [MongoDB Diagnostics FAQ — MongoDB Manual](https://www.mongodb.com/docs/manual/faq/diagnostics/) — diagnostic command landscape (`serverStatus`, replication metrics, `mongostat`).
- [serverStatus — MongoDB Manual](https://www.mongodb.com/docs/manual/reference/command/serverStatus/) — `electionMetrics` counters and what each election reason means.
- [rs.reconfig() — MongoDB Manual](https://www.mongodb.com/docs/manual/reference/method/rs.reconfig/) — runs on the primary, can make it step down, one voting member at a time, risk of `force`.
- [Adjust Priority for a Replica Set Member — MongoDB Manual](https://www.mongodb.com/docs/manual/tutorial/adjust-replica-set-member-priority/) — effect of a priority change, maintenance window.
- [Rollbacks During Replica Set Failover — MongoDB Manual](https://www.mongodb.com/docs/manual/core/replica-set-rollbacks/) — when unreplicated writes are rolled back.
- [Replica Set Member States — MongoDB Manual](https://www.mongodb.com/docs/manual/reference/replica-states/) — `RECOVERING` and the member that has fallen too far behind.
- [Resync a Member of a Replica Set — MongoDB Manual](https://www.mongodb.com/docs/manual/tutorial/resync-replica-set-member/) — stale member, what a resync deletes, one member at a time.
- [Reconfigure a Replica Set with Unavailable Members — MongoDB Manual](https://www.mongodb.com/docs/manual/tutorial/reconfigure-replica-set-with-unavailable-members/) — forced reconfiguration, named but not given here.
- [MongoDB server source, `topology_coordinator.cpp` (v7.0)](https://github.com/mongodb/mongo/blob/v7.0/src/mongo/db/repl/topology_coordinator.cpp) — when a priority or catchup takeover is scheduled. The log messages quoted are in this file and beside it in `replication_coordinator_impl_heartbeat.cpp`, `replication_coordinator_impl.cpp` and `bgsync.cpp`.
