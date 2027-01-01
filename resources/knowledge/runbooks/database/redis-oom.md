---
id: redis-oom
title: "Redis Out of Memory (maxmemory exceeded)"
domain: database
service: redis
symptom_class:
  - oom
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags:
  - redis
  - oom
  - maxmemory
  - eviction
  - fragmentation
  - bigkeys
difficulty: intermediate
---

# Redis Out of Memory (maxmemory exceeded)

## Symptom Recognition

- Write commands return the error string `OOM command not allowed when used memory > 'maxmemory'.` to clients; reads (`GET`, `SMEMBERS`, etc.) continue to succeed. Redis raises it when the memory it has allocated (`used_memory`, less the replica and AOF buffers) is above `maxmemory` and no key can be evicted.
- Application logs surface elevated cache-write failure rates, cache-miss-driven database load, and `redis.exceptions.OutOfMemoryError` (or equivalent in the client library).
- `INFO memory` shows `used_memory` at or just below `maxmemory`, with `evicted_keys` in `INFO stats` either climbing rapidly (eviction policy active) or flat at zero (`noeviction`).
- A second form, with no `OOM command not allowed` error: the host runs out of RAM. `used_memory_rss` is far above `used_memory` (`mem_fragmentation_ratio` above 1.5 with a large `mem_fragmentation_bytes`), `redis-server` has pages in swap, or `dmesg` shows `Out of memory: Killed process <pid> (redis-server)`. Redis does not compare RSS with `maxmemory`, so this form points at an unset or oversized `maxmemory`, allocator fragmentation, fork copy-on-write or replica output buffers.
- Redis server log contains entries such as `Background saving terminated by signal 9`, `Can't save in background: fork: Cannot allocate memory`, `WARNING overcommit_memory is set to 0!` (6.0; from 6.2 the line is `WARNING Memory overcommit must be enabled!`), or `Asynchronous AOF fsync is taking too long (disk is busy?)` correlated with the memory pressure. After a failed RDB save Redis by default rejects writes with an error that starts with `MISCONF`, not with `OOM`.

## Applicability

- Redis Open Source 6.0+ (commands and metrics referenced below are stable through 7.x; `MEMORY USAGE`, `MEMORY STATS`, `MEMORY DOCTOR`, and `UNLINK` require 4.0+).
- Requires `redis-cli` access (TCP or Unix socket) with permissions for `INFO`, `CONFIG GET/SET`, `MEMORY USAGE`, `MEMORY STATS`, `MEMORY DOCTOR`, `CLIENT LIST`, `SLOWLOG`, and `--bigkeys`. If Redis ACLs are enabled (6.0+), the diagnostic user needs `+@admin +@slow +@connection +@read` and a key pattern covering the keyspace (`~*`), or equivalent: `--bigkeys` calls `TYPE` and Step 8 calls `TTL`, both `@fast` commands outside the first three categories. The Interventions also need the write commands they run (`EXPIRE`, `UNLINK`, `LTRIM`).
- Host shell access on the Redis node is required for `dmesg`, `/proc/<pid>/smaps`, `vmstat`, and `sysctl vm.overcommit_memory`.
- Persistence-related diagnostics assume RDB and/or AOF is enabled; skip Step 7 for cache-only deployments with `save ""` and `appendonly no`.
- Managed Redis services (AWS ElastiCache, GCP Memorystore, Azure Cache for Redis) restrict `CONFIG SET` and `DEBUG` commands — use the cloud console to change `maxmemory`/`maxmemory-policy` and a parameter group restart for any setting flagged "modifiable: false at runtime".

## Diagnostic Steps

### Step 1: Confirm the OOM error and current memory pressure

```bash
redis-cli INFO memory | grep -E '^(used_memory|used_memory_human|used_memory_rss_human|used_memory_peak_human|total_system_memory_human|maxmemory_human|maxmemory_policy|mem_fragmentation_ratio|mem_fragmentation_bytes|allocator_frag_ratio|mem_not_counted_for_evict|mem_allocator):'
```

Expected output: one line per field. Compare `used_memory_human` against `maxmemory_human`; a ratio above 0.95 means the instance is at or against the ceiling. `maxmemory_policy` shows the active eviction policy (one of `noeviction`, `allkeys-lru`, `allkeys-lfu`, `allkeys-random`, `volatile-lru`, `volatile-lfu`, `volatile-random`, `volatile-ttl`). `mem_not_counted_for_evict` (replica and AOF buffers, bytes) is subtracted from `used_memory` before the comparison with `maxmemory`. `allocator_frag_ratio` is the true fragmentation metric; `mem_fragmentation_ratio` is RSS over `used_memory`, and a high value with only a few MiB of `mem_fragmentation_bytes` is not a problem.

### Step 2: Check eviction and rejection metrics

```bash
redis-cli INFO stats | grep -E '^(evicted_keys|expired_keys|keyspace_hits|keyspace_misses|rejected_connections):'
```

Expected output: cumulative counters since last restart. A non-zero and rapidly increasing `evicted_keys` means the policy is actively reclaiming. A flat `evicted_keys=0` while clients see OOM means the policy is `noeviction` or `volatile-*` with no TTL keys to evict. Re-run after 60 seconds to compute the delta rate.

### Step 3: Capture Redis's own memory advisory

```bash
redis-cli MEMORY DOCTOR
```

Expected output: a free-form advisory string. The header `Sam, I detected a few issues in this Redis instance memory implants:` is emitted when at least one issue is detected, followed by one bullet per issue: `High total RSS`, `High allocator fragmentation`, `High allocator RSS overhead`, `High process RSS overhead`, `Big replica buffers`, `Big client buffers`, `Many scripts`, or `Peak memory: In the past this instance used more than 150% the memory that is currently using`. `Hi Sam, I can't find any memory issue in your instance.` is the clean result; `Hi Sam, this instance is empty or is using very little memory` means less than 5 MiB is allocated and the check did not run.

### Step 4: Identify the largest keys per data type

```bash
redis-cli --bigkeys
```

Expected output: a scan summary listing the biggest key found for each Redis data type (string, hash, list, set, sorted set, stream) along with size in bytes or element count. Keys whose `MEMORY USAGE` exceeds 1 MiB, hashes/sets/zsets with more than ~10,000 elements, or lists with more than ~10,000 entries are candidates for restructuring.

### Step 5: Probe specific suspect keys for byte-level usage

```bash
redis-cli MEMORY USAGE <key-name> SAMPLES 0
redis-cli MEMORY STATS | head -40
```

Expected output: `MEMORY USAGE` returns the total number of bytes the key and its value occupy (sampling all elements when `SAMPLES 0`). `MEMORY STATS` reports `dataset.bytes`, `overhead.total`, `keys.count`, `clients.normal`, `clients.slaves`, `aof.buffer`, and `lua.caches`. If `overhead.total` is a large fraction of `used_memory`, the issue is non-dataset memory (client output buffers, replication backlog, AOF buffer) rather than user data.

### Step 6: Inspect client output buffers for slow consumers

```bash
redis-cli CLIENT LIST | awk -F'[ =]' '{omem=0; addr=""; fl=""; for(i=1;i<=NF;i++){if($i=="addr")addr=$(i+1); if($i=="flags")fl=$(i+1); if($i=="omem")omem=$(i+1)} if(omem+0 > 1048576) print "addr="addr"  flags="fl"  omem="omem}'
```

Expected output: zero lines on a healthy system. Any client with `omem` (output buffer memory) over 1 MiB is a slow consumer; pub/sub subscribers and replicas that lag are the usual culprits. `flags` containing `S` marks a replica connection. In `MEMORY STATS`, `clients.normal` covers normal and pub/sub clients and `clients.slaves` covers replicas (both also include query buffers and connection overhead). On Redis 7.0+ replica buffers share memory with the replication backlog, so `clients.slaves` is 0 until they outgrow it.

### Step 7: Check persistence (fork / copy-on-write) overhead

```bash
redis-cli INFO persistence | grep -E '^(rdb_bgsave_in_progress|rdb_last_bgsave_status|aof_rewrite_in_progress|aof_last_rewrite_time_sec|aof_current_size|aof_base_size|rdb_last_cow_size|aof_last_cow_size):'
redis-cli INFO stats | grep -E '^latest_fork_usec:'
```

Expected output: `rdb_bgsave_in_progress=1` or `aof_rewrite_in_progress=1` means a child process forked from `redis-server` is currently active; copy-on-write can take the memory used on the host up to 2× the normal amount under heavy write load. `rdb_last_cow_size` and `aof_last_cow_size` are the bytes copied during the last save and the last AOF rewrite. `aof_current_size` and `aof_base_size` appear only when AOF is on. `latest_fork_usec` (in microseconds) over `~250000` per GB of dataset indicates fork is itself slow and amplifies the COW window.

### Step 8: Sample keys for missing TTLs

```bash
redis-cli --no-raw EVAL "local n=0; local s=0; for i=1,200 do local k=redis.call('RANDOMKEY'); if k then s=s+1; if redis.call('TTL',k)==-1 then n=n+1 end end end; return {s,n}" 0
```

Expected output: a two-element array `[sampled, no_ttl]`. If `no_ttl / sampled > 0.5` on a cache-style deployment, half or more of sampled keys never expire — the keyspace will grow unbounded until `maxmemory` is hit regardless of policy.

### Step 9: Check Linux memory overcommit configuration

```bash
cat /proc/sys/vm/overcommit_memory
grep -i swap /proc/$(pgrep -of redis-server)/smaps_rollup 2>/dev/null || awk '/^Swap:/{s+=$2} END{print "Swap: "s" kB"}' /proc/$(pgrep -of redis-server)/smaps
```

Expected output: `vm.overcommit_memory` should be `1`. A value of `0` causes `fork()` for BGSAVE/AOF rewrite to fail, with `Can't save in background: fork: Cannot allocate memory` in the Redis log, unless there is as much free RAM as a full copy of the parent would need. The `Swap: 0 kB` line should remain zero — any swap usage by `redis-server` directly translates to multi-millisecond latency per page touch.

## Causes

### Cause A: maxmemory unset or oversized for host RAM headroom

**Statement:** `maxmemory` is `0` (no limit) or sized too close to physical RAM, so memory growth plus fork/COW exceeds host headroom and trips the kernel OOM killer or pushes RSS into swap.

**Chain:**
- root: `maxmemory` is unset (`0`) or sized too close to physical RAM, leaving no headroom for fork/COW and allocator overhead.
- s1: resident memory grows with every write because no internal ceiling is enforced in time.
- s2: a BGSAVE/AOF fork plus copy-on-write briefly drives RSS toward physical RAM.
- s3: memory use exceeds physical RAM; the kernel OOM-kills `redis-server` or the fork fails with `ENOMEM`.
- D: the instance crashes or the host starves (points at Symptom Recognition: `dmesg` OOM-kill / fork-failure log).

**Indicators:**
- root: [Step 1] `maxmemory_human:0B`, or `maxmemory` greater than `(physical_RAM - other_processes) * 0.7`.
- s2: [Step 9] `/proc/<pid>/smaps` shows non-zero `Swap:` for the `redis-server` process.
- D: [Symptom] kernel `dmesg` contains `Out of memory: Killed process` referencing `redis-server`, OR Redis log contains `Can't save in background: fork: Cannot allocate memory`.

**Interventions:**
- **remediation** (root): size `maxmemory` to leave at least 30% of physical RAM for fork/COW, allocator overhead, and OS page cache.

  ```bash
  # Example for a 16 GiB host: ~10 GiB (60% of RAM). Below current used_memory it acts at once (writes fail or keys are evicted).
  redis-cli CONFIG SET maxmemory 10gb
  # DELETES keys for good at the ceiling, durable ones too. Uncomment only if every key is a rebuildable cache entry:
  # redis-cli CONFIG SET maxmemory-policy allkeys-lru
  redis-cli CONFIG REWRITE
  ```

  **Risk:** the limit can be raised again, evicted keys cannot be restored. With data that is not a cache keep `noeviction` (writes fail at the ceiling, nothing is deleted). **Verification:** after 5 minutes of representative traffic, `used_memory_human` stays at least 20% below `maxmemory_human`, and the `evicted_keys` delta is bounded.
- **mitigation** (root): on the Redis host, derive a ceiling from live `/proc/meminfo` and install it now.

  ```bash
  # If used_memory is already above 60% of RAM, writes fail or keys are evicted at once: check Step 1 first.
  redis-cli CONFIG SET maxmemory $(( $(awk '/MemTotal/{print $2}' /proc/meminfo) * 1024 * 60 / 100 ))
  ```

  **Risk:** sizing too low triggers `OOM command not allowed`, or permanent deletion of keys if an eviction policy is set. Undo: set the old `maxmemory`. **Duration:** until sized from observed peak. **Verification:** `redis-cli INFO memory | grep maxmemory_human` reflects the new non-zero ceiling.

### Cause B: Eviction policy noeviction (or volatile-* with no TTL keys)

**Statement:** The active `maxmemory-policy` is `noeviction`, or a `volatile-*` policy with no TTL-bearing keys to evict, so reaching `maxmemory` rejects every write with `OOM command not allowed when used memory > 'maxmemory'`.

**Chain:**
- root: `maxmemory-policy` is `noeviction`, or a `volatile-*` policy while the keyspace holds no keys with TTLs.
- s1: `used_memory` reaches `maxmemory` and no key is eligible for reclamation.
- s2: every allocating write is rejected immediately while reads (no allocation) keep succeeding.
- D: clients see `OOM command not allowed` on writes (points at Symptom Recognition).

**Indicators:**
- root: [Step 1] `maxmemory_policy:noeviction`.
- s1: [Step 2] `evicted_keys` is exactly `0` and not increasing despite `used_memory` at the ceiling.
- D: [Symptom] client error logs contain `OOM command not allowed when used memory > 'maxmemory'`.

**Interventions:**
- **remediation** (root): set an eviction policy that matches the workload so the ceiling self-regulates.

  ```bash
  # Run ONE of these. Each deletes keys for good at the ceiling; a policy can be set back, evicted keys cannot.
  # Cache only (may evict ANY key, with or without a TTL), by recency:
  redis-cli CONFIG SET maxmemory-policy allkeys-lru
  # Or the same by access frequency:
  redis-cli CONFIG SET maxmemory-policy allkeys-lfu
  # Or mixed cache + durable data: evicts only keys that have a TTL
  redis-cli CONFIG SET maxmemory-policy volatile-lru
  redis-cli CONFIG REWRITE
  ```

  **Verification:** write a probe key (`redis-cli SET fm_oom_probe ok EX 60`) and observe `OK`; after 5 minutes `redis-cli INFO stats | grep evicted_keys` shows a non-zero, bounded delta.
- **mitigation** (root): switch to `allkeys-lru` immediately to start reclaiming under pressure.

  ```bash
  # Deletes keys at once, durable ones included, and they cannot be restored. Cache-only instances.
  redis-cli CONFIG SET maxmemory-policy allkeys-lru
  ```

  **Risk:** `allkeys-lru` immediately evicts application data, including keys assumed durable; use `volatile-lru` if any keys must never be evicted and the rest reliably carry TTLs. **Duration:** permanent for cache workloads; for mixed deployments switch to `volatile-lru` and audit TTL coverage with Step 8. **Verification:** a probe write returns `OK` and `evicted_keys` begins to climb.

### Cause C: Unbounded key growth from missing TTLs

**Statement:** The application stores cache-style data with no `EX`/`PX`/`EXPIRE`, so the keyspace grows monotonically and eventually fills `maxmemory` regardless of eviction policy.

**Chain:**
- root: cache-style writes (`SET`/`HSET`/`LPUSH`/`SADD`) omit `EX`/`PX`/`EXPIRE`, so keys are created with `TTL = -1`.
- s1: no-TTL keys are never eligible for expiry and (under `volatile-*`) never eligible for eviction either.
- s2: the keyspace grows monotonically until `used_memory` pins at `maxmemory`, holding constant eviction pressure.
- D: eviction churns, or with nothing evictable (`noeviction`, `volatile-*` without TTLs) writes return `OOM command not allowed` (points at Symptom Recognition).

**Indicators:**
- root: [Symptom] code review shows `SET`/`HSET`/`LPUSH` calls without `EX`/`EXPIRE` for entries intended as cache.
- s1: [Step 8] sampled TTL distribution shows more than 50% of randomly sampled keys returning `TTL = -1`.
- s2: [Step 2] `evicted_keys` is high and growing alongside `keyspace_misses`, indicating eviction is removing keys applications still want.

**Interventions:**
- **remediation** (root): declare a TTL on every cache-style write in application code, with a server-side safety net.

  ```python
  # redis-py example; apply the equivalent in all client codebases
  import redis
  r = redis.Redis(host="redis", port=6379)

  # Every cache write declares a TTL
  r.set("cache:user:123", payload, ex=3600)              # 1 hour
  r.hset("session:abc", mapping=session_data)
  r.expire("session:abc", 1800)                          # 30 minutes
  ```

  ```bash
  # Safety net once the app sets TTLs reliably. At the ceiling it deletes keys that have a TTL, for good;
  # with no TTL keys it acts like noeviction and writes fail.
  redis-cli CONFIG SET maxmemory-policy volatile-lru
  redis-cli CONFIG REWRITE
  ```

  **Verification:** after deploying the fix, re-run Step 8 hourly for 24 hours; the no-TTL fraction trends toward 0 and `used_memory_human` stabilizes below `maxmemory_human`.
- **mitigation** (s1): assign a TTL to existing no-TTL keys of a known cache prefix by scanning the keyspace.

  ```bash
  # <cache-prefix> MUST be a prefix whose keys are all safe to lose (rebuilt from a source of truth).
  # Never run this without --pattern: every key it touches is deleted one hour later.
  redis-cli --scan --pattern '<cache-prefix>:*' -i 0.01 | while read -r k; do
    [ "$(redis-cli TTL "$k")" = "-1" ] && redis-cli EXPIRE "$k" 3600
  done
  ```

  **Risk:** destructive — each key given a TTL is deleted when it expires; only `PERSIST <key>` before then undoes it. Confirm with the data owner that every key under the prefix is disposable. The sweep adds load (`-i 0.01` slows the scan). **Duration:** stopgap; without the code fix, new keys again lack TTLs. **Verification:** re-run Step 8; the no-TTL fraction drops after the sweep.

### Cause D: Large keys (big keys) consuming disproportionate memory

**Statement:** A small number of individual keys — large strings, oversized hashes, lists, sets, or sorted sets — account for a large fraction of `used_memory`, so deleting or restructuring them frees substantial headroom.

**Chain:**
- root: one or a few keys carry an outsized payload (large string, or a collection above the listpack thresholds, or a multi-million-entry list).
- s1: those keys occupy a large fraction of `used_memory` (collections above thresholds also pay doubled per-element overhead after promotion to hashtable/skiplist).
- s2: total `used_memory` reaches `maxmemory` driven mostly by this small set of keys.
- D: writes are rejected or eviction churns even though the rest of the keyspace is healthy (points at Symptom Recognition).

**Indicators:**
- root: [Step 4] `--bigkeys` reports at least one key whose size dominates the type's total.
- s1: [Step 5] `MEMORY USAGE <key> SAMPLES 0` returns a value greater than 1048576 (1 MiB) for individual keys.
- s2: [Step 5] the `MEMORY USAGE` values of the keys from Step 4 sum to a large fraction of `used_memory` (`total.allocated` in `MEMORY STATS`).

**Interventions:**
- **remediation** (root): cap collection growth at the application level so keys cannot grow without bound.

  ```bash
  # Lists: trim after each push. LTRIM deletes every older entry for good: agree the length with the data owner
  redis-cli LPUSH events:user:123 "$payload"
  redis-cli LTRIM events:user:123 0 999          # keep most-recent 1000 entries

  # Hashes/sets/zsets: shard by hashing the logical id into buckets
  # e.g. instead of one 10M-field hash 'users', use 256 hashes 'users:{0..255}' keyed by id mod 256

  # Strings: store large blobs in object storage (S3/GCS); keep only the URL or hash in Redis
  ```

  **Verification:** after the fix deploys, `redis-cli --bigkeys` no longer reports any single key over 1 MiB (or the team's agreed threshold), and `used_memory_human` drops by the prior big-key footprint.
- **mitigation** (s1): free the offending key(s) non-blockingly with `UNLINK`.

  ```bash
  # DELETES the key and its data for good; confirm with its owner first
  redis-cli UNLINK <large-key-name>
  # Or every key matching a pattern: list them first, all must be disposable
  redis-cli --scan --pattern 'scratch:*' | xargs -L 100 redis-cli UNLINK
  ```

  **Risk:** `UNLINK` deletes the key permanently: run it only once the owner confirms the key is disposable or can be rebuilt. Memory is reclaimed asynchronously, so `used_memory` may not drop for seconds on multi-GiB keys; never use blocking `DEL` on a hot instance. **Duration:** immediate relief; without a data-model fix the same keys will be re-created. **Verification:** `redis-cli INFO memory | grep used_memory_human` drops by the reported big-key footprint within 30 seconds of `UNLINK` completion.

### Cause E: Memory fragmentation inflates RSS far above logical usage

**Statement:** Allocator fragmentation has driven RSS well above `used_memory`, so the host runs short of RAM (swap, kernel OOM kill of `redis-server`, failed fork) while `used_memory` is still below `maxmemory`; Redis itself does not reject writes for this reason.

**Chain:**
- root: long-lived churn (many writes plus many deletes/expirations) leaves the jemalloc allocator holding pages it cannot return to the OS.
- s1: `used_memory_rss` climbs far above `used_memory`; `maxmemory` is compared with allocated bytes, not RSS, so no eviction starts.
- s2: RSS approaches physical RAM and starves forks and other processes.
- D: the host swaps, OOM-kills `redis-server` or refuses a fork (points at Symptom Recognition).

**Indicators:**
- root: [Step 1] `mem_allocator:jemalloc-*` and `allocator_frag_ratio` above about 1.1.
- s1: [Step 1] `mem_fragmentation_ratio` is greater than `1.5` and `mem_fragmentation_bytes` is large (hundreds of MiB or more); on a small instance a high ratio alone is not a problem.
- s1: [Step 3] `MEMORY DOCTOR` advisory contains `High allocator fragmentation`.
- D: [Symptom] swap or an OOM kill with `used_memory` below `maxmemory`; an `OOM command not allowed` error has another cause.

**Interventions:**
- **remediation** (root): make active defragmentation permanent so the allocator compacts pages continuously.

  ```bash
  redis-cli CONFIG SET activedefrag yes
  redis-cli CONFIG REWRITE
  # Ratio above 2.0 and defrag cannot keep up: the instance needs a restart on a clean heap through a planned
  # failover. That is outside this runbook: hand it to the owner of the replication setup.
  ```

  **Risk:** active defragmentation uses CPU on the main thread and can add latency; no data is lost. Undo: `CONFIG SET activedefrag no`, then `CONFIG REWRITE`. **Verification:** over an hour `mem_fragmentation_ratio` trends to `1.0`-`1.3`, and `MEMORY DOCTOR` no longer reports `High allocator fragmentation`.
- **mitigation** (s1): enable active defrag at runtime with the default effort bounds.

  ```bash
  redis-cli CONFIG SET activedefrag yes
  redis-cli CONFIG SET active-defrag-cycle-min 1
  redis-cli CONFIG SET active-defrag-cycle-max 25
  ```

  **Risk:** uses CPU on the main thread and can add latency; no data is lost. Undo: `activedefrag no`. **Duration:** continuous. **Verification:** `mem_fragmentation_ratio` falls over the next hour.

### Cause F: Client output buffers consume memory (slow consumers)

**Statement:** One or more normal or pub/sub clients (typically slow subscribers) read replies too slowly and accumulate large output buffers; that memory counts toward `maxmemory`, leaving less room for the dataset.

**Chain:**
- root: a normal or pub/sub client cannot drain replies fast enough.
- s1: Redis queues unsent replies in that client's output buffer, which grows to hundreds of MiB.
- s2: these buffers count in the total compared with `maxmemory` (only replica and AOF buffers are left out), so the instance reaches the ceiling with a small logical dataset.
- D: writes are rejected or eviction churns despite a small dataset (points at Symptom Recognition).

**Indicators:**
- root: [Symptom] Redis log contains `Client ... scheduled to be closed ASAP for overcoming of output buffer limits` for a client whose `flags` do not contain `S` (`S` is a replica).
- s1: [Step 6] `CLIENT LIST` shows at least one client without the `S` flag with `omem` greater than 1048576 (1 MiB).
- s2: [Step 5] `MEMORY STATS` shows `clients.normal` (normal plus pub/sub clients) is a large fraction of `used_memory`.

**Interventions:**
- **defensive_fix** (s1): bound output buffers so a single slow consumer cannot starve the instance.

  ```bash
  # Current limits, to be able to undo. <class> <hard> <soft> <soft-seconds>, 0 = no limit.
  # Shipped defaults: normal 0 0 0 (unlimited), pubsub 32mb 8mb 60.
  redis-cli CONFIG GET client-output-buffer-limit
  # A client over a limit is disconnected and loses its queued replies or messages.
  # Only if the pubsub limit was raised or set to 0 (else this changes nothing):
  redis-cli CONFIG SET client-output-buffer-limit "pubsub 32mb 8mb 60"
  # Only if Step 6 showed a normal client holding the memory, with limits above its largest legitimate reply:
  redis-cli CONFIG SET client-output-buffer-limit "normal <hard> <soft> <soft-seconds>"
  redis-cli CONFIG REWRITE
  ```

  **Verification:** re-run Step 6 after 5 minutes; no client without `S` reports `omem > 1048576`, and `clients.normal` stays well below 10% of `used_memory`.
- **mitigation** (s1): kill the worst offender(s) to release buffered memory now.

  ```bash
  # Closes one connection (address from Step 6); its unread replies are lost
  redis-cli CLIENT KILL ADDR <ip>:<port>
  # Or close EVERY pub/sub subscriber (no filter on buffer size exists); all must reconnect and resubscribe
  redis-cli CLIENT KILL TYPE pubsub
  ```

  **Risk:** a killed pub/sub subscriber permanently misses the messages sent until it resubscribes (at-most-once). **Duration:** immediate; the buffer grows again if the consumer stays slow. **Verification:** re-run Step 6; the offending client's `omem` is gone and `used_memory` drops.

### Cause G: BGSAVE / AOF rewrite copy-on-write exhausts host memory

**Statement:** During an RDB save or AOF rewrite the kernel copies every page the parent writes, so host memory use rises toward 2× the dataset; the child or `redis-server` is OOM-killed, or the fork is refused, although `used_memory` stays below `maxmemory`.

**Chain:**
- root: a `BGSAVE` or AOF rewrite forks `redis-server` during write-heavy load (or `vm.overcommit_memory=0` refuses the fork).
- s1: copy-on-write duplicates each page the parent modifies while the child runs.
- s2: parent and child together approach 2× the dataset, more than the host has; `maxmemory` does not count the copies.
- D: the kernel kills the child or `redis-server`, or the fork fails; after a failed RDB save writes get `MISCONF` by default (points at Symptom Recognition).

**Indicators:**
- root: [Step 7] `rdb_bgsave_in_progress:1` or `aof_rewrite_in_progress:1` when symptoms appeared.
- s1: [Step 7] `rdb_last_cow_size` or `aof_last_cow_size` is a large share of `used_memory`; as a rule of thumb, `latest_fork_usec` above 250000 per GiB is a slow fork.
- D: [Symptom] Redis log contains `Can't save in background: fork: Cannot allocate memory` OR `Background saving terminated by signal 9`.

**Interventions:**
- **remediation** (root): enable overcommit and right-size `maxmemory` so fork/COW has headroom.

  ```bash
  # 1) Host-wide setting. Undo: set the old value and delete the file.
  sudo sysctl -w vm.overcommit_memory=1
  echo 'vm.overcommit_memory = 1' | sudo tee /etc/sysctl.d/99-redis.conf
  # 2) ~50% of RAM if write-heavy with persistence, ~70% if read-heavy.
  #    Below current used_memory it evicts keys for good or fails writes at once.
  redis-cli CONFIG SET maxmemory <bytes>
  redis-cli CONFIG REWRITE
  ```

  Keep snapshots or AOF on the primary: with persistence off, a primary that restarts comes back empty and its replicas copy the empty dataset. **Verification:** off-peak, `redis-cli BGSAVE` (forks again); host memory stays below physical RAM and `rdb_last_bgsave_status` is `ok`.

### Cause H: Replication buffers grow for a lagging or resyncing replica

**Statement:** A lagging or resyncing replica makes the primary hold a large replica output buffer that Redis leaves out of the `maxmemory` check, so process memory outgrows what the host was sized for and it runs short of RAM, without eviction or write errors from that buffer.

**Chain:**
- root: a replica lags, or disconnects until its offset falls out of the replication backlog and it needs a full resync.
- s1: for a resync the primary forks to produce an RDB (on disk, or streamed when diskless) and meanwhile buffers every new write for that replica in memory.
- s2: heavy writes plus a slow link grow that buffer to multi-GiB; only the backlog itself, up to `repl-backlog-size`, counts toward `maxmemory`.
- D: the host swaps or OOM-kills `redis-server` (points at Symptom Recognition).

**Indicators:**
- root: [Symptom] `INFO replication` shows a replica with `lag` greater than 10 seconds OR `state=wait_bgsave` / `state=send_bulk` (full resync in progress).
- s2: [Step 1] `mem_not_counted_for_evict` is large (it also holds AOF buffers), or [Step 5] `clients.slaves` is a large fraction of `used_memory`.
- s2: [Step 6] `CLIENT LIST` shows a client with `flags` containing `S` (replica) and large `omem`.

**Interventions:**
- **remediation** (root): fix the slow link and right-size the backlog.

  ```bash
  # 1) Measure the link to the replica; keep replicas on the primary's low-latency network
  redis-cli --latency -h <replica-host> -p 6379
  # 2) Backlog of ~60s of writes (rate: INFO stats, instantaneous_input_kbps). It counts toward maxmemory:
  #    raised on a full instance it evicts keys for good or fails writes. Undo: set the old value.
  #    Before 7.0 each change EMPTIES the backlog: a replica that reconnects before it refills needs a full resync.
  redis-cli CONFIG GET repl-backlog-size
  redis-cli CONFIG SET repl-backlog-size 256mb
  # 3) Keep a non-zero replica limit (default 256mb 64mb 60), not below the backlog; do not raise it now
  redis-cli CONFIG GET client-output-buffer-limit
  redis-cli CONFIG REWRITE
  ```

  **Verification:** each replica shows `state=online` with `lag` in low single digits, and `clients.slaves` falls.
- **mitigation** (s2): lower the per-replica buffer ceiling to release memory now.

  ```bash
  # Disconnects each replica over the limit. Undo: set the old value. On 7.0+ a limit below
  # repl-backlog-size is ignored and the backlog size is used.
  redis-cli CONFIG SET client-output-buffer-limit "replica 128mb 32mb 60"
  ```

  **Risk:** a dropped replica goes stale and may need a full resync, which forks the primary again and can loop; do it in a quiet period. No data is lost on the primary. **Duration:** until the link is fixed or the replica is removed. **Verification:** `mem_not_counted_for_evict` drops once the replica is disconnected.

### Cause Z: Unidentified

**Statement:** Symptoms confirm memory exhaustion (`OOM command not allowed` errors, `used_memory` at `maxmemory`, or the host out of RAM because of Redis), but Steps 1-9 do not match the indicators for Causes A-H.

**Chain:**
- root: memory has crossed `maxmemory` or the host's RAM from a growth driver the gathered evidence does not isolate (ambiguous moderate signals, an uncommon pattern such as a large Lua local table or module-allocated memory untracked by `MEMORY STATS`, or a Redis bug/regression).
- D: OOM is confirmed but unattributed to Causes A-H (points at Symptom Recognition).

**Indicators:**
- root: [Default] OOM is confirmed via Step 1 (`used_memory` at `maxmemory`, or RSS near physical RAM) or Step 2 (`evicted_keys` climbing) but no Cause A-H indicator matches the gathered evidence.

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot, then hand off to the Redis owner / platform on-call.

  ```bash
  # Capture full diagnostic bundle before any destructive action
  redis-cli INFO ALL > /tmp/redis-info-$(date +%s).txt
  redis-cli MEMORY STATS >> /tmp/redis-info-$(date +%s).txt
  redis-cli MEMORY DOCTOR >> /tmp/redis-info-$(date +%s).txt
  redis-cli CLIENT LIST >> /tmp/redis-info-$(date +%s).txt
  redis-cli SLOWLOG GET 100 >> /tmp/redis-info-$(date +%s).txt
  ```

  **Risk:** a blind `FLUSHDB`/`FLUSHALL` destroys live data and a restart causes a brief outage plus replica full resync — capture the bundle before any destructive action; reference upstream Redis support (`https://github.com/redis/redis/issues`) if the pattern resembles a known bug. **Duration:** capture immediately; engage the Redis owner with the bundle. **Verification:** hand-off acknowledged; an incident ticket is opened with the captured artefacts attached and a follow-up owner assigned.

## Prevention

- Always set `maxmemory` and `maxmemory-policy` explicitly in `redis.conf`; never run production with `maxmemory=0`. Size `maxmemory` at 50-70% of physical RAM to leave headroom for fork/COW, allocator fragmentation, OS page cache, and other host processes.
- Default `maxmemory-policy` to `allkeys-lru` for cache-only deployments or `volatile-lru` when the keyspace mixes durable data with TTL'd cache entries. Treat `noeviction` as opt-in for use cases that genuinely require write-failure-over-data-loss semantics.
- Enforce TTLs on every cache-style write in application code. Add a CI check that flags `SET`/`HSET`/`LPUSH`/`SADD` calls without an accompanying `EX`/`EXPIRE`.
- Enable `activedefrag yes` where fragmentation is a recurring problem (it is off by default and works only with the bundled jemalloc, the default allocator on Linux builds). Combine with monitoring on `mem_fragmentation_ratio` to alert when defrag is not keeping up.
- Set `vm.overcommit_memory=1` on the host (`/etc/sysctl.d/99-redis.conf`) and disable transparent huge pages (`echo never > /sys/kernel/mm/transparent_hugepage/enabled`) to keep `fork()` cheap during BGSAVE and AOF rewrite.
- Cap `client-output-buffer-limit` for `replica` and `pubsub` clients with non-zero hard limits so a single slow consumer cannot exhaust the buffer budget.
- Alert when `used_memory / maxmemory > 0.85` for 5 minutes, when `evicted_keys` rate-of-change exceeds the baseline by 5x, or when `mem_fragmentation_ratio > 1.5` with hundreds of MiB of `mem_fragmentation_bytes`. Alert on host RAM and swap as well: fragmentation, fork copy-on-write and replica buffers are not limited by `maxmemory`. Sample `MEMORY USAGE` on top-N keys weekly and alert when any key crosses 1 MiB.
- Periodically run `redis-cli --bigkeys` (off-peak; it scans the keyspace) and review against the data-model owners. Reject collections expected to exceed ~10,000 elements in code review.
- After incident response, first revert the temporary `CONFIG SET` changes, then run `CONFIG REWRITE` so the changes you keep survive the next restart. Track config drift between running Redis and the source-controlled `redis.conf` in CI.

## Sources

- [Redis Memory Optimization](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/) — Priority 1, official. `maxmemory` semantics, allocator behavior, peak-memory provisioning, fragmentation ratio formula, `noeviction` write-error guarantee.
- [Redis Key Eviction Policies](https://redis.io/docs/latest/develop/reference/eviction/) — Priority 1, official. Exhaustive list of `maxmemory-policy` values (`noeviction`, `allkeys-lru`, `allkeys-lfu`, `allkeys-random`, `volatile-lru`, `volatile-lfu`, `volatile-random`, `volatile-ttl`), trigger semantics, `evicted_keys` metric, `volatile-*` fallback-to-`noeviction` behavior when no TTL keys exist, `maxmemory-samples` tuning.
- [Redis Latency Diagnosis](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/) — Priority 1, official. Fork/COW measurement, transparent-huge-page disablement, `/proc/<pid>/smaps` swap inspection, `latency-monitor-threshold`, AOF fsync impact, intrinsic-latency benchmarking.
- [Redis INFO Command Reference](https://redis.io/docs/latest/commands/info/) — Priority 1, official. Field definitions for `INFO memory` (`used_memory`, `used_memory_rss`, `used_memory_peak`, `used_memory_overhead`, `used_memory_dataset`, `maxmemory`, `maxmemory_policy`, `mem_fragmentation_ratio`, `mem_fragmentation_bytes`, `allocator_frag_ratio`, `mem_not_counted_for_evict`, `mem_allocator`), `INFO persistence` (`rdb_last_cow_size`, `aof_last_cow_size`) and `INFO stats` (`evicted_keys`, `expired_keys`, `keyspace_hits`, `keyspace_misses`, `rejected_connections`, `latest_fork_usec`).
- [Redis Troubleshooting Guide](https://redis.io/docs/latest/operate/oss_and_stack/management/troubleshooting/) — Priority 1, official. RAM testing with `redis-server --test-memory`, debugging entrypoints, references to latency and crash sub-guides.
- [Redis Replication](https://redis.io/docs/latest/operate/oss_and_stack/management/replication/) — Priority 1, official. Full resync, and the danger of a primary with persistence turned off.
- [Redis Administration](https://redis.io/docs/latest/operate/oss_and_stack/management/admin/) and [CLIENT PAUSE](https://redis.io/docs/latest/commands/client-pause/) — Priority 1, official. Overcommit, copy-on-write sizing, and moving clients to a promoted replica.
- [Self-documented redis.conf, 7.2](https://raw.githubusercontent.com/redis/redis/7.2/redis.conf) — Priority 1, official. Defaults of `client-output-buffer-limit`, `repl-backlog-size`, `activedefrag` and `stop-writes-on-bgsave-error`.
- [Redis source, 7.2 evict.c](https://raw.githubusercontent.com/redis/redis/7.2/src/evict.c) — Priority 1, official. What is subtracted from used memory before the comparison with `maxmemory`.
