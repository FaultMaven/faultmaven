---
id: "redis-high-latency"
title: "Redis High Latency"
domain: database
service: redis
symptom_class: [latency]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [slowlog, latency-monitor, persistence, transparent-huge-pages, swap, big-keys, aof, rdb]
difficulty: intermediate
---

## Symptom Recognition

- Application p95/p99 latency spikes on endpoints backed by Redis (caching, session, rate limiting, pub/sub).
- Client-side timeout errors such as `ETIMEDOUT`, `redis.exceptions.TimeoutError`, or `connection reset by peer`.
- `SLOWLOG GET` entries with durations above 10,000 µs (10 ms).
- `LATENCY LATEST` reporting `command` or `fork` events above 100 ms (only where the latency monitor is on; it is off by default).
- `redis-cli --latency` showing average round-trip above 1 ms on a local or same-AZ instance.
- System monitoring showing Redis process swap pages (the sum of the `Swap:` rows in `/proc/<pid>/smaps` well above a few kB).
- Latency spikes correlating with scheduled RDB snapshots or AOF rewrites.

## Applicability

- Redis 6.0 and later. Every command and setting used exists in 6.0, except `disable-thp` (6.2+).
- Requires `redis-cli` with admin privileges: `SLOWLOG`, `LATENCY`, `INFO`, `CONFIG GET/SET/REWRITE`, `MEMORY USAGE`, `ACL LIST/SETUSER`.
- ACL restrictions (Redis 6+) may block some commands; confirm with `ACL WHOAMI` and `ACL LIST`.
- `--intrinsic-latency` must be run on the Redis server host, not remotely.
- Root-level OS access needed for `/proc/<pid>/smaps`, `vmstat`, and `sysctl` commands.

## Diagnostic Steps

### Step 1: Capture recent slow commands from SLOWLOG

```bash
redis-cli SLOWLOG GET 25
```

Each entry returns: `[id, timestamp, duration_microseconds, [command args], client-addr, client-name]` (Redis 8.10 adds a seventh value, the number of arguments). Duration above 10,000 µs (10 ms) is problematic. Note command names for pattern analysis (`KEYS`, `SORT`, `SMEMBERS`, `HGETALL`, `LRANGE 0 -1`).

Check the current threshold and lower it for deeper investigation:

```bash
redis-cli CONFIG GET slowlog-log-slower-than
redis-cli CONFIG SET slowlog-log-slower-than 1000
```

Expected output: `slowlog-log-slower-than` currently `10000`. After the `SET`, re-run `SLOWLOG GET 25` to capture sub-10ms commands. When done, and before any `CONFIG REWRITE`, set the threshold back to the value read above. SLOWLOG times the execution only, not the network or the time a command waited.

### Step 2: Run LATENCY DOCTOR and check event history

```bash
redis-cli LATENCY LATEST
redis-cli LATENCY HISTORY fork
redis-cli LATENCY HISTORY command
redis-cli LATENCY HISTORY expire-cycle
redis-cli LATENCY DOCTOR
```

`LATENCY LATEST` returns rows of `[event, timestamp, last_ms, max_ms]`; `max_ms` is the maximum since the server started or `LATENCY RESET`, so an old spike stays in it. A `fork` event above 200 ms signals persistence overhead. A `command` event above 100 ms signals slow command execution. `LATENCY DOCTOR` produces a human-readable paragraph diagnosing the dominant cause.

The latency monitor is off by default (`latency-monitor-threshold 0`): while it is off, no event is recorded and the commands above show none, which rules out no Cause. Check with `redis-cli CONFIG GET latency-monitor-threshold`; if it is `0`, enable it, wait for the next spike and re-run the commands above (`CONFIG SET` is lost at restart):

```bash
redis-cli CONFIG SET latency-monitor-threshold 100
```

### Step 3: Check for swap usage on the Redis process

```bash
# The PID of this instance (`pgrep` can return another instance or a Sentinel)
REDIS_PID=$(redis-cli INFO server | grep '^process_id:' | cut -d: -f2 | tr -d '\r')
awk '/^Swap:/ {sum+=$2} END {print sum " kB"}' /proc/${REDIS_PID}/smaps
```

Expected output: `0 kB` or a few kB. Redis's guide calls sporadic 4 kB entries normal and a very small swapped amount harmless; suspect swap only when a non-trivial part of the process is swapped and `vmstat` (below) shows ongoing `si`/`so`.

Also check system-level swap activity:

```bash
vmstat 1 5
```

Expected output: `si` and `so` columns both `0` across all rows.

### Step 4: Identify large keys with --bigkeys and MEMORY USAGE

```bash
redis-cli --bigkeys
```

Reports the largest key per data type. As a rule of thumb, a string above 1 MiB or a collection above about 10,000 elements is slow to read whole, transfer and delete. For a targeted check on a suspect key:

```bash
redis-cli MEMORY USAGE <key_name>
```

Expected output: size in bytes. Values above 1,048,576 (1 MiB) are candidates for optimization.

### Step 5: Inspect persistence configuration and last fork duration

```bash
redis-cli INFO persistence
```

Key fields to check:

- `rdb_last_bgsave_time_sec` — last RDB snapshot wall-clock duration, in the child process. A long save means a long copy-on-write exposure, not a blocked server.
- `aof_last_rewrite_time_sec` — last AOF rewrite duration, read the same way.
- `aof_rewrite_in_progress` — `1` means a rewrite is active right now.
- `rdb_last_bgsave_status` — should be `ok`; any other value indicates a failed save.

Check fork time from INFO stats:

```bash
redis-cli INFO stats | grep latest_fork_usec
```

Expected output: `latest_fork_usec:N`, the time Redis served nobody while it forked. As a rule of thumb, above 200,000 µs clients notice it, and above 250,000 µs per GB of dataset the platform itself forks slowly.

### Step 6: Inspect memory fragmentation and maxmemory headroom

```bash
redis-cli INFO memory
```

Key fields:

- `mem_fragmentation_ratio` — RSS ÷ used_memory. Above 1.5 with hundreds of MiB of `mem_fragmentation_bytes` suggests fragmentation; on a small instance a high ratio alone is not a problem. Below 1.0 = part of the memory is swapped.
- `allocator_frag_ratio` — the true fragmentation metric; `mem_fragmentation_ratio` also counts other process overhead.
- `used_memory_human` vs `maxmemory_human` — once used_memory reaches maxmemory, Redis evicts keys according to the policy (or refuses writes under `noeviction`).
- `maxmemory_policy` — eviction policy. `noeviction` causes write errors when limit is hit; `allkeys-lru` silently drops keys.

### Step 7: Measure network round-trip and intrinsic system latency

```bash
redis-cli --latency -h <redis-host> -p 6379
```

Expected output: `min: X, max: Y, avg: Z (N samples)`, in milliseconds. As a rule of thumb, an average above 1 ms on a same-AZ connection deserves the comparison below.

On the Redis server host only:

```bash
redis-cli --intrinsic-latency 30
```

Expected output: lines `Max latency so far: N microseconds.`; as a rule of thumb the maximum stays below 1,000 µs on bare metal and below 10,000 µs on VMs. This test does not connect to Redis: it measures only the delay the kernel or hypervisor adds on this host, and it keeps one CPU core busy while it runs. To test the network, run `redis-cli --latency` on the server host (`-h 127.0.0.1`) and again from the client host: a low local average with a high remote one points to the network.

## Causes

### Cause A: Blocking O(N) command against large keyspace

**Statement:** A command with O(N) complexity (`KEYS`, `SMEMBERS`, `HGETALL`, `SORT`, `LRANGE 0 -1`) ran against a large dataset and blocked Redis's single-threaded event loop for its full duration.

**Chain:**
- root: an O(N) command (`KEYS`, `SMEMBERS`, `HGETALL`, `SORT`, `LRANGE 0 -1`) executes against a keyspace or collection with thousands of entries.
- s1: the single-threaded event loop is held for the full scan, queuing every other client request behind it.
- D: clients backed by Redis see p95/p99 latency spikes and timeout errors (Symptom Recognition).

**Indicators:**
- root: [Step 1] `SLOWLOG GET` shows `KEYS` or `SORT`, or `SMEMBERS`, `HGETALL` or `LRANGE 0 -1` on many different keys, with duration above 10,000 µs (always the same large key: Cause E).
- s1: [Step 2] `LATENCY HISTORY command` shows spikes correlated with the timestamps of those SLOWLOG entries.

**Interventions:**
- **remediation** (root): replace O(N) commands with cursor-based or paginated equivalents in application code.

  ```bash
  # Replace KEYS with cursor-based SCAN
  redis-cli SCAN 0 MATCH "pattern:*" COUNT 100

  # Replace SMEMBERS with SSCAN
  redis-cli SSCAN myset 0 COUNT 100

  # Replace HGETALL with HSCAN
  redis-cli HSCAN myhash 0 COUNT 100

  # Replace LRANGE 0 -1 with paginated reads
  redis-cli LRANGE mylist 0 99

  # Where the code deletes a large key anyway, call UNLINK instead of DEL (async, Redis 4.0+)
  ```

  **Verification:** After the code change deploys, `SLOWLOG GET 25` has no O(N) command with a timestamp newer than the deploy, and `LATENCY HISTORY command` no newer entry (both keep the old ones).
- **mitigation** (root): block the offending commands for the application's user until the code ships.

  ```bash
  # Note the user's current rules first (the output holds password hashes: do not share it).
  # The user must be in the list: ACL SETUSER creates a missing one, with no privileges.
  redis-cli ACL LIST
  # Remove by name only the commands seen in SLOWLOG that the application can do without, for example:
  redis-cli ACL SETUSER <app-user> -keys -sort
  ```

  **Risk:** medium — every call the application makes to a removed command then fails with a permission error, so its owner agrees first. The category `-@dangerous` is the wrong tool: it also removes `INFO`, `CLIENT` and `CONFIG`, and does not contain `SMEMBERS`, `HGETALL` or `LRANGE`. The change is lost at restart unless saved (`ACL SAVE` with an `aclfile`, else `CONFIG REWRITE`). Undo: add back (`+keys +sort`) only what `ACL LIST` showed the user had. **Duration:** until the code fix ships. **Verification:** re-run Step 1; SLOWLOG has no new entry of the removed commands.

---

### Cause B: Fork latency from RDB snapshot or AOF rewrite

**Statement:** A `BGSAVE` or `BGREWRITEAOF` forked the Redis process, which serves nobody while its page table is copied, and copy-on-write then slowed writes until the child finished.

**Chain:**
- root: an RDB save or AOF rewrite calls `fork()`, whose time grows with the dataset (9–13 ms/GB on physical machines, 239–424 ms/GB on old Xen VMs in Redis's table).
- s1: while the child writes, each page the parent changes is copied first; Transparent Huge Pages (THP) make each copy 2 MB instead of 4 KB.
- D: latency spikes appear on a schedule matching persistence triggers (Symptom Recognition).

**Indicators:**
- root: [Step 5] `latest_fork_usec` above 200,000 µs (rule of thumb); the `*_time_sec` fields time the child, not the blocked server.
- root: [Step 2] `LATENCY HISTORY fork` shows values above 200 ms.
- D: [Symptom] latency spikes match the RDB `save` triggers or the AOF rewrites.

**Interventions:**
- **remediation** (root): fork and sync less often, and turn THP off.

  ```bash
  # Note the current values: they are the undo
  redis-cli CONFIG GET save
  redis-cli CONFIG GET appendonly
  redis-cli CONFIG GET appendfsync
  redis-cli CONFIG GET no-appendfsync-on-rewrite
  cat /sys/kernel/mm/transparent_hugepage/enabled
  # Run only what applies; each loses more writes in a crash, so the data's owner agrees first.
  # Only if save points fire more often; replaces ALL of them, more is lost between saves:
  redis-cli CONFIG SET save "3600 1 300 1000"
  # Only if it is "always"; up to about 1 s of writes can then be lost:
  redis-cli CONFIG SET appendfsync everysec
  # Up to 30 s of writes can be lost in a crash during a save:
  redis-cli CONFIG SET no-appendfsync-on-rewrite yes
  redis-cli CONFIG REWRITE
  # THP: lost at reboot (persist it with a systemd unit); Redis must be restarted to profit
  echo never | sudo tee /sys/kernel/mm/transparent_hugepage/enabled
  ```

  **Risk:** high — as in the comments. A restart closes every client, and an instance with an empty `save` and `appendonly no` comes back EMPTY and empties its replicas: never restart that one. From Redis 6.2 no restart is needed for THP while `disable-thp` is `yes` (the default). Undo: write back the values noted. **Verification:** over two save cycles `LATENCY HISTORY fork` has no new entry above 200 ms.
- **mitigation** (root): with AOF on, stop automatic AOF rewrites for the incident. This runbook gives no command that turns snapshots or AOF off: a restart would then lose the data.

  ```bash
  # Note the value: it is the undo (default 100)
  redis-cli CONFIG GET auto-aof-rewrite-percentage
  redis-cli CONFIG SET auto-aof-rewrite-percentage 0
  ```

  **Risk:** low — no write is lost; the AOF grows until the value is set back: watch the free disk. Set it back before any `CONFIG REWRITE`, which would keep `0`. RDB saves still fork. **Duration:** hours. **Verification:** new `fork` spikes at RDB saves only.

---

### Cause C: Redis process swapping to disk

**Statement:** A non-trivial part of the Redis process has been swapped to disk, so commands touching a swapped page wait for disk I/O instead of RAM.

**Chain:**
- root: physical RAM runs low (often because `maxmemory` is unset and the dataset grew unconstrained), so the kernel swaps Redis pages to disk.
- s1: because Redis executes commands on one thread, one swapped page blocks the whole event loop until it is read back from disk.
- D: once a non-trivial part of the process is swapped, clients see latency spikes (Symptom Recognition).

**Indicators:**
- root: [Step 3] the `Swap:` sum of `/proc/<pid>/smaps` is non-trivial (more than a few kB; sporadic 4 kB entries are normal).
- s1: [Step 3] `vmstat 1` shows non-zero `si` (swap-in) or `so` (swap-out) columns.
- s1: [Step 6] `mem_fragmentation_ratio` below 1.0.

**Interventions:**
- **remediation** (root): set `maxmemory` with headroom so the dataset never exceeds physical RAM.

  ```bash
  # Note the current values first: they are the undo
  redis-cli CONFIG GET maxmemory
  redis-cli CONFIG GET maxmemory-policy
  redis-cli INFO memory | grep -E '^(used_memory|maxmemory|total_system_memory):'
  # <bytes>: ABOVE used_memory and at least 30% below physical RAM. No such value? Do not run it:
  # add RAM, or move other memory-hungry processes off the host.
  redis-cli CONFIG SET maxmemory <bytes>
  # DELETES keys for good at the limit. Uncomment only if every key is a rebuildable cache entry:
  # redis-cli CONFIG SET maxmemory-policy allkeys-lru
  redis-cli CONFIG REWRITE
  ```

  **Risk:** high — a `maxmemory` below `used_memory` makes Redis evict keys at once (deleted for good) or, under `noeviction`, refuse writes. Undo: set both back to the values noted (`0` = no limit), then `CONFIG REWRITE`; evicted keys do not come back. **Verification:** re-run Step 3; `si`/`so` at `0` and the smaps swap sum no longer growing.
- **mitigation** (s1): reduce swappiness, and hand the decision about swap to the host's owner. This runbook gives no command that turns swap off.

  ```bash
  # Read-only evidence for the host's owner: free RAM, and swap activity
  free -h
  vmstat 1 5
  # Host-wide setting. Note the current value first: it is the undo (kernel default 60)
  sysctl vm.swappiness
  sudo sysctl vm.swappiness=1
  ```

  **Risk:** low for the `sysctl`. Redis's guidance is to keep swap enabled: without it, a Redis that outgrows RAM can crash or be killed by the kernel's OOM killer. Turning swap off is the host owner's decision, after memory is freed. **Duration:** the `sysctl` change is immediate but lost at reboot. **Verification:** re-run Step 3; `si`/`so` at `0` and the smaps swap sum no longer growing.

---

### Cause D: High memory fragmentation

**Statement:** Redis's allocator has fragmented physical memory so that RSS is much larger than logical used_memory, wasting RAM and bringing the host closer to swapping.

**Chain:**
- root: workloads with highly variable key sizes or frequent delete/re-insert prevent jemalloc from reusing freed blocks efficiently.
- s1: the fragmentation ratio (RSS ÷ used_memory) climbs above 1.5, so Redis consumes 50%+ more RAM than the data requires.
- s2: the wasted RAM raises memory pressure on the host and may slow allocation.
- D: client latency may rise (Symptom Recognition). Redis's latency guide does not list fragmentation as a cause, so first rule out slow commands, fork and swap.

**Indicators:**
- s1: [Step 6] `mem_fragmentation_ratio` above 1.5 with a large `mem_fragmentation_bytes` (hundreds of MiB or more), and `allocator_frag_ratio` above about 1.1.
- s1: [Step 6] `used_memory_rss_human` significantly larger than `used_memory_human`.

**Interventions:**
- **remediation** (root): make active defragmentation permanent so the allocator compacts freed blocks online.

  ```bash
  redis-cli CONFIG SET activedefrag yes
  redis-cli CONFIG REWRITE
  ```

  **Risk:** active defragmentation uses CPU on the main thread and can itself add latency (`active-defrag-cycle` in `LATENCY LATEST`); no data is lost. Refused on a Redis built without its bundled jemalloc. Undo: `CONFIG SET activedefrag no`, then `CONFIG REWRITE`. **Verification:** over an hour `mem_fragmentation_ratio` trends toward 1.0–1.3 and `used_memory_rss_human` converges toward `used_memory_human`.
- **mitigation** (s1): enable active defragmentation at runtime only, with the default effort bounds.

  ```bash
  redis-cli CONFIG SET activedefrag yes
  redis-cli CONFIG SET active-defrag-cycle-min 1
  redis-cli CONFIG SET active-defrag-cycle-max 25
  ```

  **Risk:** active defragmentation consumes CPU cycles and can itself add latency; it works only on a Redis built with its bundled jemalloc (otherwise `CONFIG SET activedefrag yes` is refused). Undo: `CONFIG SET activedefrag no`. **Duration:** continuous, until the next restart. **Verification:** re-run Step 6; `mem_fragmentation_ratio` trends downward.

---

### Cause E: Large key causing serialization and transfer overhead

**Statement:** One or more Redis keys hold values too large (as a rule of thumb, strings above 1 MiB or collections above 10,000 elements) for efficient single-command serialization, network transfer, and client deserialization.

**Chain:**
- root: a key holds an oversized value — a string above 1 MiB or a collection above 10,000 elements (rule of thumb).
- s1: reading/writing it forces Redis to build and send the whole value; large-collection ops (`HGETALL`, `SMEMBERS`) block the loop for the full enumeration, and `DEL` blocks while freeing memory.
- D: each operation on the key adds execution and transfer time that grows with its size, surfacing as client latency spikes (Symptom Recognition).

**Indicators:**
- root: [Step 4] `redis-cli --bigkeys` reports a string above 1 MiB or a collection above 10,000 elements.
- root: [Step 4] `redis-cli MEMORY USAGE <key>` returns a value above 1,048,576 (1 MiB).
- s1: [Step 1] SLOWLOG shows `HGETALL`, `SMEMBERS`, `DEL` or another whole-value command on the very key Step 4 reported; under Cause A the slow commands are `KEYS`/`SORT` or hit many different keys. (SLOWLOG times execution only, not the transfer to the client: a large string read by `GET` may not appear.)

**Interventions:**
- **remediation** (root): refactor oversized values via compression, bucketed sub-hashes, and paginated access.

  ```bash
  # Refactor string keys: compress values before storing
  # Application-side: use msgpack/zstd compression

  # Refactor large hashes into bucketed sub-hashes
  # Instead of: HSET user:1:data field1 val ... field100000 val
  # Use: HSET user:1:data:0 field1 val ... field999 val
  #      HSET user:1:data:1 field1000 val ... field1999 val

  # Refactor large sets/lists: use paginated access patterns
  redis-cli SSCAN myset 0 COUNT 100
  redis-cli LRANGE mylist 0 99
  ```

  **Risk:** splitting a key is an application change; readers see partial data unless the switch to the new keys is handled in the code. **Verification:** `redis-cli --bigkeys` no longer reports strings above 1 MiB or collections above 10,000 elements; `SLOWLOG GET 25` shows no new HGETALL/SMEMBERS above 10,000 µs.
- **mitigation** (s1): confirm which key it is and hand the decision to the owner of its data. This runbook gives no command that deletes a key.

  ```bash
  # Read-only evidence for the key's owner: its size, and the slow commands that touch it
  redis-cli MEMORY USAGE <large_key_name>
  redis-cli SLOWLOG GET 25
  ```

  **Risk:** deleting the key (`UNLINK`, or `DEL`) removes its data for good; `UNLINK` only moves the memory reclaim to another thread (Redis 4.0+). Whether the data can be lost or rebuilt is the decision of the application's owner, who deletes it if so. **Duration:** until the owner decides. **Verification:** after the owner's change, re-run Step 4; the large key no longer appears in `--bigkeys`.

---

### Cause F: Mass key expiration blocking the event loop

**Statement:** A large number of keys share the same or near-identical TTL, so the active expiration cycle scans and deletes many keys at once, blocking the event loop.

**Chain:**
- root: thousands of keys are created with the same TTL (e.g. all sessions set to expire at the top of the hour).
- s1: at the expiry moment the active expiration cycle (10×/sec, samples 20 keys per loop, repeats while more than 10% of the sample is expired at the default effort) keeps repeating.
- s2: those repeat loops take CPU time on the main thread, and commands wait meanwhile.
- D: brief latency spikes appear at the predictable TTL boundary (Symptom Recognition).

**Indicators:**
- s1: [Step 2] `LATENCY LATEST` shows `expire-cycle` events above 100 ms.
- s1: [Step 2] `LATENCY HISTORY expire-cycle` shows spikes at predictable intervals (hourly, at session TTL boundaries).
- D: [Symptom] latency spikes are brief (seconds) and correlate with traffic patterns or deployment times.

**Interventions:**
- **remediation** (root): add random TTL jitter in application code so expiries spread across the window.

  ```bash
  # Application-side: add random jitter when setting TTL
  # Instead of: EXPIRE key 3600
  # Use: EXPIRE key $((3600 + RANDOM % 600))  # up to 10 minutes later
  # In Python: redis.expire(key, 3600 + random.randint(0, 600))
  ```

  **Verification:** `LATENCY HISTORY expire-cycle` shows no new events above 100 ms; spikes at the previous expiry boundary no longer occur over two full TTL cycles.
- **mitigation** (s1): keep the expire cycle at its lowest effort until jitter ships (Redis 6.0+).

  ```bash
  # The expire cycle's effort is 1-10; 1 (the default) is the lowest. Read it, and lower it if it was raised:
  redis-cli CONFIG GET active-expire-effort
  redis-cli CONFIG SET active-expire-effort 1
  ```

  **Risk:** low — if the value was already `1` this changes nothing and the spikes stay until jitter ships; lowering a raised effort leaves expired keys in memory longer. `CONFIG SET` is lost at restart. **Duration:** until jitter is deployed; then set back the value read. **Verification:** re-run Step 2; no new `expire-cycle` events above 100 ms in `LATENCY HISTORY expire-cycle`.

---

### Cause G: Network round-trip or client connection overhead

**Statement:** The dominant latency component is network round-trip time between client and server, or per-command connection overhead from non-pooled connections.

**Chain:**
- root: commands cross a slow path — across AZs/regions (1–10 ms RTT each) or over non-pooled connections that pay TCP handshake (~200 µs–1 ms) per command.
- s1: applications issuing many sequential commands without pipelining multiply this per-command cost.
- D: all commands are uniformly slow (not just specific types), surfacing as elevated client latency (Symptom Recognition).

**Indicators:**
- root: [Step 7] `redis-cli --latency` from the client host averages well above the same command run on the server host against `127.0.0.1`.
- root: [Step 1] SLOWLOG shows no slow command and [Step 2] the latency monitor, once on, no event while latency is high (a blocked server slows `--latency` too, so a high figure alone also fits Causes A–F).
- D: [Symptom] all commands are slow all the time, not in spikes.

**Interventions:**
- **remediation** (root): shorten the path (same zone, or a Unix domain socket on the same host) and reuse connections.

  ```bash
  # Client-side: enable connection pooling
  # Python (redis-py): ConnectionPool(max_connections=50)
  # Keep pool size x application instances below 80% of Redis's `maxclients`

  # Unix domain socket: `unixsocket <path>` and `unixsocketperm <mode>` in redis.conf (requires restart).
  # The mode decides which local users can connect (redis.conf's example: 700, the server's user only).
  # This runbook gives no value that opens the socket to every local user; the host's security owner decides the mode.
  # Before the restart, is the dataset saved? If `save` is empty and `appendonly` is "no", do not restart.
  redis-cli CONFIG GET save
  redis-cli CONFIG GET appendonly
  ```

  **Risk:** the restart (socket only) closes every client until the dataset is loaded; an instance with no save point and AOF off comes back EMPTY, and its replicas then copy the empty dataset. **Verification:** `redis-cli --latency` from the client host comes close to the figure measured on the server host; application p99 on Redis-backed endpoints returns to pre-incident levels.
- **defensive_fix** (s1): batch sequential commands via pipelining so many commands share one round-trip.

  ```bash
  # Pipelining is done in the client library: queue the commands, send them in one write, read the replies once.
  # (`redis-cli --pipe` is for bulk loading a file of Redis protocol from stdin; it is not a throughput test.)

  # Where a Unix domain socket is configured, check that it answers
  redis-cli -s /var/run/redis/redis.sock PING
  ```

  **Verification:** the application's time for a batch of commands drops toward one round-trip; Step 7 does not change, since it times single `PING`s. (Note: pipelining changes error handling — errors return per-command in the pipeline response.)

---

### Cause Z: Unidentified

**Statement:** The latency source does not match any pattern identified by SLOWLOG, LATENCY DOCTOR, swap checks, bigkeys, persistence metrics, or network measurement.

**Chain:**
- root: a platform-specific cause not covered by standard diagnostics — kernel bug, hypervisor scheduling jitter (Xen VMs), NTP clock adjustment, CPU frequency scaling (C-states/P-states), or NUMA topology.
- D: latency spikes persist with no matching diagnostic signal (Symptom Recognition).

**Indicators:**
- [Default] none of Causes A–G match findings from Steps 1–7.

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the SME; the software watchdog is the last resort.

  ```bash
  # On the server: scheduling jitter of the host (100 seconds; keeps one CPU core busy)
  redis-cli --intrinsic-latency 100

  # Check for CPU frequency scaling on the server
  cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor
  ```

  ```bash
  # Last resort, after a backup: log a stack trace whenever the server is blocked for more than 500 ms.
  # Turn it off when done: redis-cli CONFIG SET watchdog-period 0
  redis-cli CONFIG SET watchdog-period 500
  ```

  **Risk:** the software watchdog is an experimental, last-resort debugging feature: Redis's guide says to back up the database before enabling it, because it may interact unexpectedly with the running server. Minimum period 200 ms. **Duration:** run the watchdog only until it has logged a few events, then turn it off with `CONFIG SET watchdog-period 0`. **Verification:** escalation engaged with `LATENCY DOCTOR` output, `--intrinsic-latency 100` results, `dmesg` from the latency window, Redis logs (`/var/log/redis/redis-server.log`), and OS/hypervisor versions; any watchdog log lines identify the exact blocking subsystem.

## Prevention

1. **Disable Transparent Huge Pages system-wide** — THP causes copy-on-write cost spikes after fork. Disable with `echo never > /sys/kernel/mm/transparent_hugepage/enabled`, persist via a systemd unit, and start Redis after it. From Redis 6.2 the default `disable-thp yes` turns them off for the Redis process itself.

2. **Set maxmemory with at least 30% headroom** — Configure `maxmemory` so Redis never approaches available physical RAM. Leave headroom for fork copy-on-write, output buffers, and OS overhead. Use `allkeys-lru` only where every key is a rebuildable cache entry; eviction deletes keys for good.

3. **Enable the latency monitor** — Set `latency-monitor-threshold 100` in `redis.conf`. It is off by default. It records every event above 100 ms, and `LATENCY LATEST` shows them for fast triage.

4. **Configure SLOWLOG with a meaningful threshold** — Set `slowlog-log-slower-than 10000` (10 ms) in production. Review `SLOWLOG GET 25` in runbooks and post-incident reviews.

5. **Replace all O(N) keyspace commands** — Ban `KEYS`, `SMEMBERS` (on large sets), `HGETALL` (on large hashes), and `SORT` in application code. Enforce with CI linting, or with Redis ACLs that remove the commands by name (the category `@dangerous` also contains `INFO` and does not contain `SMEMBERS` or `HGETALL`).

6. **Use `UNLINK` instead of `DEL` for large keys** — `UNLINK` performs asynchronous deletion (Redis 4.0+), preventing the event loop from blocking on memory reclaim.

7. **Enable active defragmentation where fragmentation recurs** — `activedefrag yes` reduces it without a restart. It is off by default, needs the bundled jemalloc, and uses CPU on the main thread: do not enable it on an instance without fragmentation.

8. **Add TTL jitter for bulk-created keys** — When creating many keys with the same lifetime, add random jitter (Cause F's example: up to 10 minutes on a one-hour TTL) to distribute expiry load across the expiration window.

9. **Co-locate Redis and application servers** — Deploy Redis in the same availability zone and, when latency is critical, use Unix domain sockets for same-host communication to eliminate TCP overhead.

10. **Monitor `mem_fragmentation_ratio` and swap** — Alert when `mem_fragmentation_ratio` exceeds 1.5 with hundreds of MiB of `mem_fragmentation_bytes`, or when the `/proc/<pid>/smaps` swap sum grows beyond a few kB. Both conditions are early warnings of escalating latency.

## Sources

- [Redis Latency Diagnosis Guide](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/) — Primary reference: causes table, fork timing benchmarks by platform, THP impact, AOF fsync options, intrinsic latency measurement, SLOWLOG and LATENCY commands. Priority 1.
- [Redis Latency Monitor Reference](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency-monitor/) — Complete LATENCY subcommand reference, monitored event types, time series data structure, configuration. Priority 1.
- [Redis Troubleshooting Overview](https://redis.io/docs/latest/operate/oss_and_stack/management/troubleshooting/) — Diagnostic tool index, crash vs latency triage split, RAM testing guidance. Priority 1.
- [Redis SLOWLOG GET command](https://redis.io/docs/latest/commands/slowlog-get/) — What an entry holds, and that only the execution time is counted. Priority 1.
- [Redis INFO command](https://redis.io/docs/latest/commands/info/) — `latest_fork_usec`, `mem_fragmentation_ratio`, `mem_fragmentation_bytes`, `allocator_frag_ratio`, persistence fields. Priority 1.
- [Redis ACL](https://redis.io/docs/latest/operate/oss_and_stack/management/security/acl/) — Command rules, the members of `@dangerous`, and how ACL changes are saved. Priority 1.
- [Redis persistence](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/) and [Redis replication](https://redis.io/docs/latest/operate/oss_and_stack/management/replication/) — Durability of the fsync policies, and why a primary that restarts without persistence empties its replicas. Priority 1.
- [Redis administration](https://redis.io/docs/latest/operate/oss_and_stack/management/admin/) — Keep swap enabled, set `maxmemory` with headroom. Priority 1.
- [redis-cli](https://redis.io/docs/latest/develop/tools/cli/) — `--latency`, `--intrinsic-latency`, `--bigkeys`, `--pipe`. Priority 1.
- [Self-documented redis.conf, 7.2](https://raw.githubusercontent.com/redis/redis/7.2/redis.conf) — Defaults and risks of `save`, `appendfsync`, `no-appendfsync-on-rewrite`, `auto-aof-rewrite-percentage`, `maxmemory-policy`, `active-expire-effort`, `activedefrag`, `disable-thp`, `unixsocketperm`. Priority 1.
