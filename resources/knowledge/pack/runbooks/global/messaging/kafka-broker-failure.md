---
id: "kafka-broker-failure"
title: "Kafka Broker Failure and Partition Unavailability"
domain: messaging
service: kafka
symptom_class: [service_unavailable]
severity: critical
scope: global
version: "2.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [kafka, broker, under-replicated-partitions, leader-election, isr, kraft, zookeeper]
difficulty: advanced
---

## Symptom Recognition

- `UnderReplicatedPartitions` JMX metric (`kafka.server:type=ReplicaManager,name=UnderReplicatedPartitions`) is non-zero on surviving brokers
- `OfflinePartitionsCount` JMX metric (`kafka.controller:type=KafkaController,name=OfflinePartitionsCount`) is non-zero on the active controller
- `ActiveControllerCount` (`kafka.controller:type=KafkaController,name=ActiveControllerCount`) briefly drops to 0 during controller re-election
- Producers receive `NotLeaderOrFollowerException`, `NetworkException`, or `TimeoutException` for partitions whose leader was on the failed broker
- Consumers see `The coordinator is loading and hence can't process requests.` (`COORDINATOR_LOAD_IN_PROGRESS`) or `This is not the correct coordinator.` (`NOT_COORDINATOR`) when the failed broker hosted the group coordinator
- `IsrShrinksPerSec` (`kafka.server:type=ReplicaManager,name=IsrShrinksPerSec`) spikes then returns to 0 as the cluster re-stabilises
- Broker process absent from `jps` output; systemd status shows `inactive (dead)` or `failed`
- `KafkaStorageException` or `IOException` appearing in the broker's `server.log` before process exit

## Applicability

Applies to Apache Kafka 2.8+ in ZooKeeper mode (Kafka up to 3.9) and in KRaft mode, and to Confluent Platform 6.0+. Requires SSH access to broker hosts and Kafka CLI tools (`kafka-topics.sh`, `kafka-broker-api-versions.sh`, `kafka-log-dirs.sh`, `kafka-leader-election.sh`, `kafka-reassign-partitions.sh`, `kafka-configs.sh`). ZooKeeper-mode clusters also need `zookeeper-shell.sh`; KRaft clusters `kafka-metadata-quorum.sh` (Kafka 3.3+). Log strings quoted below are those of Kafka 3.x. Paths (`/var/log/kafka`, `/var/kafka-logs`) and the unit name `kafka` are examples: use your installation's. JMX access or a Prometheus/Grafana stack is needed for metric-based Causes.

## Diagnostic Steps

### Step 1: Identify the failed broker

```bash
# Brokers that answer now, either mode; one line each: host:port (id: N rack: R) -> (
kafka-broker-api-versions.sh \
  --bootstrap-server kafka1:9092,kafka2:9092,kafka3:9092 2>&1 \
  | grep -E "\(id: [0-9]+ rack:"

# KRaft mode (3.3+): controller quorum, its leader, voters and observers (brokers are observers)
kafka-metadata-quorum.sh --bootstrap-server kafka1:9092 describe --status

# Check process and service state on the suspected host
systemctl status kafka
jps | grep Kafka
```

Expected output: the failed broker ID is absent from the registered-broker list; `systemctl status kafka` shows `inactive (dead)` or `failed`; `jps` returns no Kafka process.

### Step 2: Check under-replicated and offline partitions

```bash
# Under-replicated partitions (leader alive, follower missing)
kafka-topics.sh --bootstrap-server kafka1:9092 \
  --describe --under-replicated-partitions

# Offline partitions (no leader available)
kafka-topics.sh --bootstrap-server kafka1:9092 \
  --describe --unavailable-partitions

# Leader distribution across brokers
kafka-topics.sh --bootstrap-server kafka1:9092 --describe \
  | grep -oP 'Leader: \K[0-9]+' | sort | uniq -c | sort -rn
```

Expected output: under-replicated lines list the failed broker ID in `Replicas` but not in `Isr`; offline partition lines show `Leader: none`; leader distribution shows the failed broker absent.

### Step 3: Inspect broker logs for the failure trigger

```bash
# Last 100 lines of the Kafka server log on the failed host
tail -100 /var/log/kafka/server.log

# Search for fatal signals
grep -E "FATAL|OutOfMemoryError|KafkaStorageException|IOException|Too many open files|Stopping serving logs|Shutdown broker|Halting broker|Session expired|Unable to send (a|broker) heartbeat" \
  /var/log/kafka/server.log | tail -30

# Check for OOM-kill in kernel ring buffer
dmesg | grep -i "oom\|killed process" | tail -10
journalctl -k --since "1 hour ago" | grep -i "oom\|killed"

# GC pauses (kafka-server-start.sh writes the GC log as kafkaServer-gc.log in the log directory)
grep "Pause" /var/log/kafka/kafkaServer-gc.log | tail -20
```

Expected output: `java.lang.OutOfMemoryError` in server.log means the JVM itself ran out of memory; `KafkaStorageException` with `Stopping serving logs in dir` a failed log directory, and `Shutdown broker because all log dirs in ... have failed` the halt that follows when none is left; `dmesg` shows `Out of memory: Killed process <pid> (java)` when the kernel's OOM killer ended the process (which leaves nothing in server.log). GC pause lines end with the pause time in ms.

### Step 4: Assess disk health on the failed broker

```bash
# Filesystem utilisation on Kafka log directories
df -h /var/kafka-logs

# Kernel-level disk errors
dmesg | grep -iE "error|fault|failed" | grep -iE "sd|nvme|disk" | tail -10

# I/O saturation
iostat -xz 1 3

# Per-log-directory state, for a broker that still runs (JBOD with one directory offline)
kafka-log-dirs.sh \
  --bootstrap-server kafka1:9092 \
  --broker-list <broker-id> --describe 2>&1 \
  | grep -o '"error":[^,}]*' | sort | uniq -c
```

Expected output: `df -h` shows available space; `%util` in `iostat` below 90%; no disk errors in `dmesg`; `kafka-log-dirs.sh` prints one JSON document in which each log directory has `"error":null` when healthy and the class name of an exception (for example `org.apache.kafka.common.errors.KafkaStorageException`) when offline. For a broker that is down the tool answers `ERROR: The given brokers do not exist from --broker-list`.

### Step 5: Check controller status and ISR metrics

```bash
# Active controller (ZooKeeper mode): the /controller znode names the broker id
zookeeper-shell.sh zookeeper1:2181 get /controller

# Active controller (KRaft mode, 3.3+): LeaderId
kafka-metadata-quorum.sh --bootstrap-server kafka1:9092 describe --status

# Poll ISR shrink/expand and offline partition counters (JMX via curl+jolokia or jmxterm)
# kafka.server:type=ReplicaManager,name=IsrShrinksPerSec
# kafka.server:type=ReplicaManager,name=IsrExpandsPerSec
# kafka.controller:type=KafkaController,name=OfflinePartitionsCount
```

Expected output: exactly one broker reports as active controller; `IsrShrinksPerSec` spikes then returns to 0 as the cluster stabilises; `OfflinePartitionsCount` returns to 0 once leader election completes for all partitions.

### Step 6: Count partitions per broker to assess overload risk

```bash
# Total partition replicas assigned to each broker
kafka-topics.sh --bootstrap-server kafka1:9092 --describe \
  | grep -oP 'Replicas: \K[0-9,]+' \
  | tr ',' '\n' | sort | uniq -c | sort -rn

# Check file-descriptor limit vs open files. The backslash in the pattern keeps pgrep
# from matching the remote shell that runs this very command line
ssh <failed-broker-host> "grep 'open files' /proc/\$(pgrep -of 'kafka\.Kafka')/limits"
ssh <failed-broker-host> "ls /proc/\$(pgrep -of 'kafka\.Kafka')/fd | wc -l"
```

Expected output: replica counts per broker, to compare the brokers with each other; Kafka's documentation gives no fixed per-broker limit. A broker needs at least (partitions × segments per partition) file descriptors plus its connections, and the documentation recommends allowing at least 100000. The two `/proc` commands work only while the process runs, and listing `fd` needs root or the broker's own user (otherwise an error and a count of 0); an open-file count near `Max open files` indicates file-descriptor exhaustion.

## Causes

### Cause A: Broker Out of Memory (JVM Heap or Kernel OOM Kill)

**Statement:** The broker process ended for lack of memory: either the JVM ran out of heap and threw `OutOfMemoryError`, or the Linux kernel's OOM killer killed the process because the host or its cgroup ran out of memory.

**Chain:**
- root: the heap (`KAFKA_HEAP_OPTS`; `kafka-server-start.sh` defaults to `-Xmx1G -Xms1G`) is too small for the broker's load, or the host or cgroup has too little memory for the heap plus everything else
- s1: heap case: collections cannot free enough and the JVM throws `java.lang.OutOfMemoryError: Java heap space`
- s2: kernel case: the kernel's OOM killer sends SIGKILL; the broker writes nothing to its own log
- D: broker offline; partitions it led get new leaders or go offline, the others are under-replicated (Symptom Recognition)

**Indicators:**
- s1: [Step 3] `java.lang.OutOfMemoryError` in `server.log` before the process ended
- s2: [Step 3] `dmesg` shows `Out of memory: Killed process <pid> (java)` for the Kafka PID, and `server.log` ends with no shutdown message
- root: [Step 6] the broker carries many more partition replicas than its peers, or runs with the default 1 GB heap

**Interventions:**
- **mitigation** (s1): heap case only: raise the heap and start the broker.

  ```bash
  # What the unit sets now (note it: it is the undo)
  systemctl show kafka -p Environment
  # Add a drop-in with `systemctl edit kafka`, under [Service]:
  #   Environment="KAFKA_HEAP_OPTS=-Xms6g -Xmx6g"
  systemctl daemon-reload
  systemctl start kafka
  ```

  **Risk:** the heap must fit in the host's or container's memory with room left for the page cache that Kafka reads and writes through; a heap raised past that turns a Java OOM into a kernel OOM kill. After the start the followers catch up and replication traffic rises. Undo: remove the drop-in and restart. **Duration:** the start takes seconds to minutes; catching up minutes to hours, by lag. **Verification:** the broker is listed again (Step 1) and `UnderReplicatedPartitions` falls to 0 (Step 2).
- **remediation** (root): size memory for the load. Kafka's documentation gives `-Xmx6g -Xms6g` with G1 as typical arguments for a busy cluster, and the start script already selects G1. In the kernel case a larger heap makes it worse: find what else uses the host's memory (`ps aux --sort=-rss | head`), then give the host or container more memory or lower the heap; the host's or the cluster's owner decides.

  **Verification:** no new `OutOfMemoryError` in `server.log` and no new `Killed process` line in `dmesg` over the following days; `UnderReplicatedPartitions` stays 0 (Step 2).

### Cause B: Disk Full or I/O Error on Log Directory

**Statement:** The broker's Kafka log directory filesystem reached 100% utilisation or a hardware-level I/O error made the directory unwritable, causing `KafkaStorageException`.

**Chain:**
- root: the Kafka log directory filesystem fills to 100% or the disk returns hardware I/O errors
- s1: segment-file appends fail and the broker raises `KafkaStorageException`
- s2: the broker marks the affected log directory offline (JBOD) or shuts down entirely (single log directory)
- D: partitions hosted on that directory become unavailable; survivors report under-replicated/offline partitions (Symptom Recognition)

**Indicators:**
- root: [Step 4] `df -h` shows 100% utilisation on `/var/kafka-logs`, or `dmesg` contains disk error strings (`I/O error`, `failed command`)
- s1: [Step 3] `KafkaStorageException` and `Stopping serving logs in dir` in `/var/log/kafka/server.log`, with no `Too many open files` before them
- s2: [Step 4] `kafka-log-dirs.sh` shows an exception class instead of `null` as the directory's `error`, or [Step 3] `Shutdown broker because all log dirs in ... have failed`

**Interventions:**
- **remediation** (root): give the broker more disk: grow the volume and its filesystem, or add a directory on a new disk to `log.dirs` in `server.properties` and restart the broker; replace a disk that returns I/O errors. Moving replicas to other brokers with `kafka-reassign-partitions.sh` also frees space and is a planned change for the cluster's owner.

  **Verification:** `df -h /var/kafka-logs` shows free space (Step 4); `kafka-log-dirs.sh` shows `"error":null` for every directory; `UnderReplicatedPartitions` returns to 0 (Step 2).
- **mitigation** (root): show what fills the directory, and hand the decision about deleting data to the owner of the topics. This runbook gives no command that lowers a topic's retention or deletes log segments.

  ```bash
  df -h /var/kafka-logs
  # Largest partition directories
  du -sh /var/kafka-logs/*/ | sort -rh | head -20
  # A topic's retention overrides (add --all for the values in effect)
  kafka-configs.sh --bootstrap-server kafka1:9092 \
    --entity-type topics --entity-name <topic-name> --describe
  ```

  Lowering `retention.ms` or `retention.bytes` on a topic makes every broker discard, for good, the closed segments beyond the new limit: consumers that have not read that data lose it, and setting the old value back returns nothing. A broker that is down frees nothing until it runs again. With I/O errors in `dmesg` the disk is failing and no retention change helps. **Risk:** none from the three read-only commands. **Duration:** until the owner decides. **Verification:** the owner has the largest topics and their retention settings.

### Cause C: Network Partition Isolating the Broker

**Statement:** A network failure severed the broker's connectivity to other brokers and to ZooKeeper (or the KRaft quorum), causing the cluster to evict it even though the process was still running.

**Chain:**
- root: a switch failure, NIC bonding misconfiguration, or firewall change severs the broker's network path to peers and ZooKeeper/KRaft
- s1: the broker's session lapses: in ZooKeeper mode after `zookeeper.session.timeout.ms` (default 18000) without contact, in KRaft mode after `broker.session.timeout.ms` (default 9000) without a heartbeat reaching the controller
- s2: the cluster removes the broker from ISR and triggers leader election without the broker actually crashing
- D: producers/consumers fail for the affected partitions; survivors report under-replicated partitions (Symptom Recognition)

**Indicators:**
- root: [Step 1] broker process is running (`jps` shows the PID, `systemctl status kafka` active) but absent from the registered broker list; a broker that was just started and still recovers its logs looks the same, so first rule out `Recovering ... logs` lines at the end of `server.log` [Step 3]
- s1: [Step 3] `server.log` has `Session expired.` from `ZooKeeperClient` (ZooKeeper mode) or repeated `Unable to send a heartbeat because the RPC got timed out before it could be sent.` or `Unable to send broker heartbeat` lines (KRaft), and the GC log shows no pause near the session timeout at that time

**Interventions:**
- **remediation** (root): the network's owner restores the path (switch, NIC, firewall rule). This runbook gives no command that changes a firewall rule or a route. No restart is needed: once the broker reaches ZooKeeper or the controllers again it opens a new session and registers by itself.

  ```bash
  kafka-broker-api-versions.sh --bootstrap-server kafka1:9092 2>&1 | grep "<broker-hostname>"
  ```

  Records the broker accepted as a leader from producers with `acks` below `all`, and had not replicated when it was cut off, are lost.

  **Verification:** the broker is listed again (Step 1); `UnderReplicatedPartitions` returns to 0 as it rejoins the ISR of its partitions (Step 2).
- **mitigation** (s1): confirm the break from the isolated broker, so the right network fault is fixed.

  ```bash
  # From the isolated broker: a peer, then ZooKeeper (KRaft: a controller's host and port)
  nc -zv kafka2 9092
  nc -zv zookeeper1 2181
  # Packet loss on the path
  ping -c 20 kafka2
  ```

  **Risk:** none: the three commands only read. **Duration:** minutes. **Verification:** the failing hop is identified and handed to the network's owner.

### Cause D: GC Pause Longer Than the Broker's Session Timeout

**Statement:** A stop-the-world garbage collection pause longer than the session timeout made the cluster treat a live broker as gone: its session expired, its partitions got new leaders, and it rejoined when the pause ended.

**Chain:**
- root: the JVM pauses all threads for many seconds (a heap far too large or too small for the load, or the default GC settings replaced)
- s1: during the pause nothing is sent: in ZooKeeper mode past `zookeeper.session.timeout.ms` (default 18000), in KRaft mode past `broker.session.timeout.ms` (default 9000)
- s2: the session expires, the controller moves leadership away and the broker drops out of every ISR
- s3: after the pause the broker opens a new session and registers again; it does not shut down
- D: a burst of leader elections and under-replicated partitions while the broker process keeps running (Symptom Recognition)

**Indicators:**
- s1: [Step 3] the GC log shows a pause longer than the session timeout at the time of the eviction
- s2: [Step 3] right after it `server.log` has `Session expired.` from `ZooKeeperClient` (ZooKeeper mode) or `Unable to send a heartbeat because the RPC got timed out before it could be sent.` or `Unable to send broker heartbeat` lines (KRaft)

**Interventions:**
- **remediation** (root): bring the pauses down, then restart the broker.

  ```bash
  # Longest pauses (JDK 9+ GC log)
  grep -oP 'Pause.* \K[0-9]+\.[0-9]+(?=ms)' /var/log/kafka/kafkaServer-gc.log | sort -n | tail -5
  # Heap and GC flags the process runs with
  ps -o args= -p "$(pgrep -of kafka.Kafka)" | tr ' ' '\n' | grep -E '^-X'
  # After the environment is corrected (see below): restart only when Step 2 lists no under-replicated partition
  systemctl restart kafka
  ```

  Kafka's start script already selects G1 (`-XX:+UseG1GC -XX:MaxGCPauseMillis=20 -XX:InitiatingHeapOccupancyPercent=35`) unless `KAFKA_JVM_PERFORMANCE_OPTS` replaces it: remove such a replacement and size the heap (`KAFKA_HEAP_OPTS`) for the load. The restart moves this broker's leaderships away and back. Undo: put the previous environment back and restart.

  **Verification:** over 24 h the GC log shows no pause near the session timeout and `server.log` no new `Session expired.` (Step 3).
- **defensive_fix** (s1): in ZooKeeper mode, raise `zookeeper.session.timeout.ms` in `server.properties` above the longest pause seen and restart the broker. In KRaft the setting is `broker.session.timeout.ms` and the controllers apply it, not the broker: it is changed in the controllers' configuration and takes a restart of each controller, one at a time. A longer timeout delays by as much the detection of a broker that is really dead, so it is a stopgap while the pauses are fixed; the cluster's owner decides.

  **Verification:** no session expiry recurs for pauses below the new timeout (Step 3).

### Cause E: Partition Count Overload and File-Descriptor Exhaustion

**Statement:** The broker hosted too many partition replicas relative to its OS file-descriptor limit, causing it to fail when it could not open new log segment files.

**Chain:**
- root: the broker needs more open files than its `nofile` limit allows: at least partitions × segments per partition for the logs, plus its connections
- s1: the broker cannot open new segment files or accept connections and logs `Too many open files`
- s2: the failed file operation counts as an I/O error on the log directory, which goes offline; with no directory left the broker halts
- D: broker offline; survivors report under-replicated/offline partitions (Symptom Recognition)

**Indicators:**
- root: [Step 6] the open-file count of a running broker is near `Max open files`, and it carries many partition replicas
- s1: [Step 3] `server.log` contains `Too many open files`

**Interventions:**
- **remediation** (root): move partitions off the broker so that what it carries fits its limits.

  ```bash
  # topics.json: {"topics":[{"topic":"<topic>"}],"version":1}
  # Prints the current assignment, then the proposed one
  kafka-reassign-partitions.sh --bootstrap-server kafka1:9092 \
    --topics-to-move-json-file topics.json \
    --broker-list "<target-broker-ids>" --generate | tee generate.out
  # Save the JSON under "Current partition replica assignment" as current.json (the rollback)
  # and the JSON under "Proposed partition reassignment configuration" as proposed.json
  kafka-reassign-partitions.sh --bootstrap-server kafka1:9092 \
    --reassignment-json-file proposed.json --execute --throttle 50000000
  kafka-reassign-partitions.sh --bootstrap-server kafka1:9092 \
    --reassignment-json-file proposed.json --verify
  ```

  Every partition of the listed topics is reassigned, not only those on this broker: read `proposed.json` before `--execute`. The copying loads source and target brokers; `--throttle` (bytes per second) limits it, and the throttle stays until `--verify` is run after completion. Undo: `--execute` with `current.json`. The cluster's owner agrees to the move.

  **Verification:** Step 6 shows fewer replicas on the broker and its open-file count well below the limit.
- **mitigation** (s1): raise the process's open-file limit and start the broker.

  ```bash
  # The limit in force (note it: it is the undo)
  systemctl show kafka -p LimitNOFILE
  # Add a drop-in with `systemctl edit kafka`, under [Service]:
  #   LimitNOFILE=<above the value in force>
  systemctl daemon-reload && systemctl restart kafka
  ```

  **Risk:** a new limit applies only to a newly started process, so this restarts the broker; if it was still up, its leaderships move. Kafka's documentation recommends at least 100000. Undo: remove the drop-in and restart. **Duration:** the restart. **Verification:** `grep 'open files' /proc/<pid>/limits` shows the new limit and the broker stays up (Step 1).

### Cause F: Unclean Shutdown or Corrupted Log Segment During Rolling Upgrade

**Statement:** The broker was stopped without a clean shutdown (kill, power loss, failed rolling restart), so on start it must check and rebuild its unflushed log segments before it serves, and it stays out of the cluster for that time.

**Chain:**
- root: the process ended without a controlled shutdown, so no clean-shutdown marker was written
- s1: on start the broker recovers its logs: for segments not known to be flushed it checks each message's CRC and rebuilds the index files
- s2: with many partitions or large segments this takes long; invalid data found at the end of a segment is truncated
- D: the process runs but the broker is not yet registered; its partitions stay under-replicated or offline until recovery ends (Symptom Recognition)

**Indicators:**
- root: [Step 3] `server.log` of the current start has `Recovering <n> logs from <dir> since no clean shutdown file was found`
- s1: [Step 3] a run of `Recovering unflushed segment <offset>. <x>/<y> recovered for <topic-partition>.` lines with rising counters
- s2: [Step 3] `Found a corrupted index file` or `Corruption found in segment` warnings, after which recovery goes on

**Interventions:**
- **mitigation** (s1): let recovery finish. Do not kill the broker while it recovers: that is one more unclean stop.

  ```bash
  journalctl -u kafka -f | grep -iE "Recovering|Corruption|corrupted|Loading"
  ```

  **Risk:** none from watching. This runbook gives no command that deletes or edits a segment file: a hand edit of a log directory can lose data that no other replica holds, and the cluster's owner decides it. **Duration:** minutes to much longer, by the amount of unflushed data and `num.recovery.threads.per.data.dir` (default 1). **Verification:** the recovery lines stop, the broker is listed (Step 1) and `UnderReplicatedPartitions` falls (Step 2).
- **remediation** (root): stop brokers with a controlled shutdown (SIGTERM through the service manager; `controlled.shutdown.enable=true` is the default), and in a rolling restart wait until no partition is under-replicated before stopping the next broker.

  ```bash
  # Prints nothing when no partition is under-replicated
  kafka-topics.sh --bootstrap-server kafka1:9092 --describe --under-replicated-partitions
  ```

  A higher `num.recovery.threads.per.data.dir` shortens recovery after a crash at the price of more disk load during the start.

  **Verification:** after a planned restart `server.log` has `Skipping recovery of <n> logs from <dir> since clean shutdown file was found`.

### Cause Z: Unidentified Broker Failure

**Statement:** The broker went offline for a reason not deterministically identified by the preceding diagnostic steps.

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): collect a diagnostic bundle (thread dump, logs, kernel messages), attempt one start, and escalate to the Kafka cluster owner with the bundle and the failure-window `server.log`.

  ```bash
  OUT=$(mktemp -d)
  # Thread dump, only if the process still runs: the JVM prints it to its stdout (the journal)
  kill -3 "$(pgrep -of kafka.Kafka)"
  journalctl -u kafka --since "2 hours ago" > "$OUT/journal.txt"
  cp /var/log/kafka/server.log "$OUT/"
  dmesg -T | tail -200 > "$OUT/dmesg.txt"
  echo "$OUT"
  # Then one start attempt, watching the log
  systemctl start kafka
  journalctl -u kafka -f
  ```

  **Risk:** the thread dump stops the JVM for the moment it is written. The files hold host names, topic names and configuration: keep the directory private. A broker whose failure is not understood may fail again on start. **Duration:** a few minutes to collect; the result of the start decides the next step. **Verification:** `UnderReplicatedPartitions` returns to 0 after the start and the failure does not recur; otherwise escalate to the Kafka cluster's owner with the collected directory.

## Prevention

- Set replication factor to 3 for all production topics to tolerate a single broker failure without data loss or partition unavailability.
- Set `min.insync.replicas=2` with `acks=all` (producers) so writes are acknowledged only after at least 2 replicas confirm, preventing silent data loss during ISR shrinkage.
- Keep `unclean.leader.election.enable=false` (the default) to prevent out-of-sync replicas from becoming leaders and causing data loss.
- Enable `controlled.shutdown.enable=true` (default) and confirm it is not overridden in environment-specific configs before any rolling maintenance.
- Alert on `UnderReplicatedPartitions > 0` for more than 5 minutes — any sustained non-zero value indicates a broker is absent from one or more ISR sets.
- Alert on `OfflinePartitionsCount > 0` on the active controller — offline partitions are immediately impacting producers and consumers.
- Alert on `ActiveControllerCount != 1` — a cluster without a controller cannot handle leader election.
- Size the broker heap for its load and leave the rest of the host's memory to the page cache; Kafka's documentation gives `-Xmx6g -Xms6g` with G1 (`-XX:MaxGCPauseMillis=20 -XX:InitiatingHeapOccupancyPercent=35`) as typical arguments.
- Allow at least 100000 open files for the broker process (`LimitNOFILE`), and watch `vm.max_map_count` as partition counts grow: each log segment uses two map areas.
- Monitor disk utilisation; alert at 70% and 85% on Kafka log directories. Use JBOD (`log.dirs` with multiple paths) so a single disk failure does not bring down the entire broker.
- Run `kafka-leader-election.sh --election-type PREFERRED --all-topic-partitions` after any broker restart to rebalance partition leaders.
- Enable SMART monitoring on broker disks and integrate alerts with your on-call system.

## Sources

- [Apache Kafka Documentation — Operations](https://kafka.apache.org/documentation/#operations) — broker recovery procedures, partition reassignment, preferred leader election, controlled shutdown configuration
- [Confluent Platform Monitoring Guide](https://docs.confluent.io/platform/current/kafka/monitoring.html) — JMX metric paths for UnderReplicatedPartitions, OfflinePartitionsCount, ActiveControllerCount, IsrShrinksPerSec, and alerting thresholds
- [Confluent Platform Post-Deployment Operations](https://docs.confluent.io/platform/current/kafka/post-deployment.html) — broker replacement procedures, ISR catch-up, partition reassignment throttling, JBOD configuration
