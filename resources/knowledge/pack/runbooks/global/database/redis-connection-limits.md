---
id: "redis-connection-limits"
title: "Redis Connection Limit Reached"
domain: database
service: redis
symptom_class: [connection_refused]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [redis, maxclients, connection-pooling, client-list, file-descriptors, pubsub]
difficulty: intermediate
---

## Symptom Recognition

Clients receive the error `ERR max number of clients reached` when attempting to connect (on a cluster node: `ERR max number of clients + cluster connections reached`; over TLS the connection is just dropped, with no error text). Applications dependent on Redis show elevated error rates, cache misses, and request failures. Dashboards show `rejected_connections` counter increasing in `INFO stats`. Connection timeouts surface in application logs before the explicit Redis error message appears. Load balancers may report backend unhealthy if Redis is used for session validation. In Kubernetes environments, liveness probes that connect to Redis begin failing.

## Applicability

Applies to Redis 6.0 and later. Three things differ by version and are marked where used: `maxclients` in `INFO clients` (6.2+), the `laddr` field of `CLIENT LIST` (6.2+), and `pubsub_clients` in `INFO clients` (7.4+).

Redis keeps no reserved connection for administrators: while the limit is reached, `redis-cli` is refused with the same error as any client. Retry until a slot frees, or use a session that is already connected.

Requires `redis-cli` access with administrative privileges; the ACL system (Redis 6+) may restrict `CLIENT LIST`, `CLIENT KILL`, and `CONFIG SET` — the diagnostic user needs the `@admin` ACL category plus `INFO` and `PUBSUB`, which are not in it. Operating system access (or Kubernetes `exec`) is required for Step 5 to inspect file descriptors. Cloud-managed Redis (ElastiCache, Cloud Memorystore) may not expose `CONFIG SET` or process-level `/proc` paths — use the cloud console for parameter changes.

## Diagnostic Steps

### Step 1: Confirm connection count against the limit

```bash
redis-cli INFO clients && redis-cli INFO stats | grep rejected_connections
```

Expected output: `connected_clients` value, `maxclients` value (in `INFO clients` from Redis 6.2; on 6.0 read it with `redis-cli CONFIG GET maxclients`), and `rejected_connections` count. `connected_clients` does not count replicas, which also use slots. If `connected_clients` is at or near `maxclients` and `rejected_connections` is non-zero, the limit has been hit.

### Step 2: Identify top connection holders by source IP

```bash
redis-cli CLIENT LIST | grep -oP '(?<![a-z])addr=\K[^:]+' | sort | uniq -c | sort -rn | head -20
```

Expected output: a ranked list of client IPs with connection counts. A single host holding hundreds or thousands of connections points to a connection leak (Cause B) or leaked subscribers (Cause C). The pattern skips `laddr=`, the server's own address, which Redis 6.2+ prints on every line. The IP can be a NAT gateway or proxy that several clients share.

### Step 3: Find long-idle connections

```bash
redis-cli CLIENT LIST TYPE normal | awk -F'[ =]' '{id=""; idle=0; addr=""; for(i=1;i<=NF;i++){if($i=="id")id=$(i+1); if($i=="idle")idle=$(i+1); if($i=="addr")addr=$(i+1)}} idle+0>300{print idle, addr, id}' | sort -rn | head -20
```

Expected output: idle seconds, address and id of each connection idle for more than 300 seconds. `TYPE normal` leaves out Pub/Sub clients and replicas. Pools keep some idle connections; as a rule of thumb, hundreds of them from one host are a leak. A client waiting in a blocking command such as `BLPOP` (`b` among its `flags`) is idle by design.

### Step 4: Count pub/sub connections consuming slots

```bash
redis-cli CLIENT LIST TYPE pubsub | grep -c '^id='   # clients in Pub/Sub mode, every version
redis-cli INFO clients | grep pubsub_clients         # the same count, Redis 7.4+ only
redis-cli PUBSUB CHANNELS | xargs -r redis-cli PUBSUB NUMSUB   # channel name, then its subscriber count
redis-cli PUBSUB NUMPAT                              # distinct patterns subscribed to, not a count of clients
```

Expected output: the number of Pub/Sub clients, then each active channel with its number of subscribers. `PUBSUB NUMSUB` leaves out clients subscribed to patterns, and returns nothing when called without channel names. One client subscribed to several channels is counted once per channel. Channel names with spaces break the pipe. A Pub/Sub client count far above the subscribers the application should have indicates a subscriber leak.

### Step 5: Check OS file descriptor limit against maxclients

```bash
# The PID of this instance (`pgrep` can return another instance or a Sentinel)
REDIS_PID=$(redis-cli INFO server | grep '^process_id:' | cut -d: -f2 | tr -d '\r')
cat /proc/${REDIS_PID}/limits | grep "Max open files"
ls /proc/${REDIS_PID}/fd | wc -l
redis-cli CONFIG GET maxclients
```

Run it on the Redis host, as root or as the Redis user. Expected output: the soft and hard fd limits, current fd usage, and the `maxclients` in effect. At startup Redis tries to raise its own fd limit to `maxclients + 32`; when the OS refuses, it lowers `maxclients` to the limit minus 32, and `CONFIG GET maxclients` then returns that lowered value, not the one in `redis.conf`. Compare it with the `maxclients` line of `redis.conf` (10000 when there is none): a smaller value in effect means the OS limit is the binding constraint.

### Step 6: Check for slow commands blocking the event loop

```bash
redis-cli SLOWLOG GET 20
redis-cli SLOWLOG LEN
```

Expected output: slow log entries with execution times in microseconds. Commands exceeding 10,000 µs (10 ms, the default `slowlog-log-slower-than`) block all waiting clients during execution; clients that time out and reconnect meanwhile add connections. No Cause below rests on this step: use it to explain a sudden rise in Step 1, then see the `redis-high-latency` runbook.

## Causes

### Cause A: Connection pool oversized relative to maxclients

**Statement:** Application connection pools are configured with a per-instance size that, multiplied by the number of running instances, exceeds the Redis `maxclients` limit.

**Chain:**
- root: aggregate pool capacity (`pool_size × instance_count`) is configured above `maxclients`
- s1: many instances each open and hold their full pool of persistent TCP connections
- s2: total connected clients approaches or reaches `maxclients` (default 10000)
- D: Redis rejects new connections with `ERR max number of clients reached` (Symptom)

**Indicators:**
- root: [Step 2] multiple source IPs each holding large connection counts (50+) with no single dominant host
- s2: [Step 1] `connected_clients` at or near `maxclients` with `rejected_connections` incrementing

**Interventions:**
- **remediation** (root): right-size pools so `pool_size × instance_count < 0.8 × maxclients`, then roll out.

  ```python
  # Python redis-py: target pool_size * instance_count < 0.8 * maxclients
  import redis
  pool = redis.ConnectionPool(
      host='redis-host', port=6379,
      max_connections=10,        # per instance; adjust based on instance count
      socket_timeout=5,
      socket_connect_timeout=5,
  )
  client = redis.Redis(connection_pool=pool)
  ```

  **Risk:** low — with redis-py's `ConnectionPool`, a request that finds all `max_connections` in use fails with `Too many connections` instead of waiting (`BlockingConnectionPool` waits): size the pool for the instance's real concurrency. **Verification:** after pool resize and rolling redeploy, re-run Step 1; `connected_clients` is well below 80% of `maxclients` and `rejected_connections` stops incrementing.
- **mitigation** (s2): temporarily raise `maxclients` to stop rejections while pools are corrected.

  ```bash
  # Note the current value first: it is the undo. 20000 is an example; never set a lower value than the current one.
  redis-cli CONFIG GET maxclients
  redis-cli CONFIG SET maxclients 20000
  ```

  **Risk:** low to medium — each extra client takes a file descriptor and buffer memory on the server. Redis refuses the change ("The operating system is not able to handle the specified number of clients") when the process fd limit is below the new value plus 32: raise that limit first (`sudo prlimit --pid <pid> --nofile=<n>:<n>`). Undo with `CONFIG SET maxclients <previous value>`. **Duration:** until the next restart (do not run `CONFIG REWRITE`, which would make it permanent); the permanent fix is the pool resize. **Verification:** re-run Step 1; `rejected_connections` stops incrementing.

### Cause B: Connection leak — connections opened but never returned to pool

**Statement:** Application code opens Redis connections without returning them to the pool, so one host's count of idle normal (not Pub/Sub) connections grows until `maxclients` is reached.

**Chain:**
- root: code checks out connections via explicit `get_connection()` without a paired release (no context manager / `finally`)
- s1: the leaked connections stay open, outside the pool, and still occupy slots on the Redis server
- s2: a single leaking host accumulates hundreds to thousands of long-idle connections over time
- s3: the leak fills all available connection slots up to `maxclients`
- D: Redis rejects new connections with `ERR max number of clients reached` (Symptom)

**Indicators:**
- s2: [Step 2] a single host holding a very large count (hundreds to thousands) of connections
- s2: [Step 3] many normal connections from that host idle for thousands of seconds (leaked subscribers do not show in Step 3: Cause C)

**Interventions:**
- **remediation** (root): guarantee connection return via context managers, or release in `finally`.

  ```python
  with client.pipeline() as pipe:
      pipe.get('key')
      result = pipe.execute()

  # Direct pool usage: always release in finally
  conn = pool.get_connection('GET')
  try:
      conn.send_command('GET', 'key')
      result = conn.read_response()
  finally:
      pool.release(conn)
  ```

  **Verification:** after the redeploy, `redis-cli CLIENT LIST | grep -c ' addr=<host_ip>:'` stays stable over 30 minutes (a growing count means the leak persists).
- **mitigation** (s2): close only the leaking host's connections that have been idle for more than 1 hour.

  ```bash
  # 1) Read-only: write one CLIENT KILL line per matching connection. Replace 10.0.1.50 with the host from Step 2.
  redis-cli CLIENT LIST TYPE normal | grep -F ' addr=10.0.1.50:' | grep -v ' flags=[^ ]*b' \
    | awk '{for(i=1;i<=NF;i++){split($i,k,"=");v[k[1]]=k[2]} if(v["idle"]+0>3600)print "CLIENT KILL ID " v["id"]}' > /tmp/redis-kill.txt
  wc -l /tmp/redis-kill.txt
  # 2) Close them, once that count is plausible: no more than this host's count in Step 2
  redis-cli < /tmp/redis-kill.txt
  ```

  **Risk:** medium — a closed connection cannot be restored: its client gets a network error at its next command and must reconnect. First confirm that the IP is the leaking application host, not a NAT or proxy address other clients share. `TYPE normal` spares replicas, the master link and Pub/Sub clients. Do not use `CLIENT KILL MAXAGE <n>` (Redis 7.4+) instead: it selects by connection age, not idle time, and alone it closes every older client of the server, replication included. **Duration:** immediate, but the leak recurs until the code is fixed. **Verification:** re-run Step 2; that host's connection count drops.

### Cause C: Pub/Sub subscriber accumulation without lifecycle cleanup

**Statement:** Pub/Sub subscriber connections accumulate because the application opens new subscribers without closing the old ones, and Redis never closes an idle subscriber by itself, so they hold slots until `maxclients` is reached.

**Chain:**
- root: the application creates new subscribers on events without tearing down old ones
- s1: each leaked subscriber keeps its connection open in Pub/Sub mode
- s2: the number of Pub/Sub clients grows; `timeout` does not apply to them, and the output buffer limit cuts only subscribers that read too slowly, not idle ones
- s3: accumulated Pub/Sub connections consume connection slots up to `maxclients`
- D: Redis rejects new connections with `ERR max number of clients reached` (Symptom)

**Indicators:**
- s2: [Step 4] the number of Pub/Sub clients (`CLIENT LIST TYPE pubsub`, or `pubsub_clients` on Redis 7.4+) is a large share of `connected_clients` and far above the subscribers the application should have
- s2: [Step 4] `PUBSUB NUMSUB`, called with the channel names, shows a channel with many more subscribers than there are application instances

**Interventions:**
- **remediation** (root): close every subscriber in the application when its work ends; no server setting removes idle subscribers.

  ```python
  # redis-py: leaving the `with` block drops the subscriptions and closes the connection
  with client.pubsub() as p:
      p.subscribe('events')
      for message in p.listen():
          handle(message)
  ```

  Keep the default `client-output-buffer-limit` for pubsub (`32mb 8mb 60`): raising it does not remove leaked subscribers. **Verification:** after the redeploy, re-run Step 4 over several hours; the Pub/Sub client count stays at the expected number of subscribers.
- **mitigation** (s2): restart the leaking application instance, which closes its subscribers; if that is not possible, close that one host's Pub/Sub connections.

  ```bash
  # 1) Read-only: Pub/Sub clients per host
  redis-cli CLIENT LIST TYPE pubsub | grep -oP '(?<![a-z])addr=\K[^:]+' | sort | uniq -c | sort -rn
  # 2) Read-only: one CLIENT KILL line per Pub/Sub client of that host (replace 10.0.1.50)
  redis-cli CLIENT LIST TYPE pubsub | grep -F ' addr=10.0.1.50:' | sed -E 's/^id=([0-9]+) .*/CLIENT KILL ID \1/' > /tmp/redis-kill.txt
  wc -l /tmp/redis-kill.txt
  # 3) Close them
  redis-cli < /tmp/redis-kill.txt
  ```

  **Risk:** medium — this closes the host's legitimate subscribers too. Each must reconnect and subscribe again, and the messages published meanwhile are lost for it for good (Pub/Sub is at-most-once). Do not use `CLIENT KILL TYPE pubsub` alone: it closes every subscriber of the server. **Duration:** immediate; the leak recurs until the application is fixed. **Verification:** re-run Step 4; the Pub/Sub client count drops.

### Cause D: OS file descriptor limit lower than maxclients

**Statement:** The file descriptor limit of the Redis process is too low for the `maxclients` in `redis.conf`, so Redis lowered `maxclients` at startup and rejects clients well below the configured number.

**Chain:**
- root: Redis was started with an fd limit (`LimitNOFILE`, `ulimit -n`) below `maxclients + 32` and may not raise it
- s1: at startup Redis lowers `maxclients` to the fd limit minus 32 and logs it
- s2: `connected_clients` reaches that lowered value
- D: Redis rejects new connections with `ERR max number of clients reached` (Symptom)

**Indicators:**
- s1: [Step 5] `CONFIG GET maxclients` returns less than the `maxclients` in `redis.conf` (10000 when unset) and equals `Max open files` minus 32; the startup log has `maxclients has been reduced to <n> to compensate for low ulimit`
- s2: [Step 1] `connected_clients` is at or near that lowered value

**Interventions:**
- **remediation** (root): raise the limit in the service definition, then restart Redis in a maintenance window.

  ```bash
  # At least maxclients + 32, and not below the current `Max open files`: use more than 65536 if either needs it.
  # The unit may have another name: `systemctl status <pid>` shows it. Not under systemd: set the limit where Redis is started.
  sudo mkdir -p /etc/systemd/system/redis.service.d
  printf '[Service]\nLimitNOFILE=65536\n' | sudo tee /etc/systemd/system/redis.service.d/zz-nofile.conf
  sudo systemctl daemon-reload
  # Checks before the restart: is the dataset saved? (status must be ok)
  redis-cli CONFIG GET save
  redis-cli CONFIG GET appendonly
  redis-cli INFO persistence | grep last_bgsave_status
  ```

  ```bash
  # NOT if `save` is empty and `appendonly` is "no", nor if the checks could not be made
  sudo systemctl restart redis
  ```

  **Risk:** high — the restart closes every client, and nothing is served until the dataset is loaded. An instance with no save point and AOF off comes back EMPTY, and its replicas then copy the empty dataset; this cannot be undone. Use the mitigation there and leave the restart to the data's owner. Undo: delete `zz-nofile.conf`, `daemon-reload`, restart. **Verification:** re-run Step 5; `CONFIG GET maxclients` matches `redis.conf`.
- **mitigation** (s1): raise the limit of the running process, then set `maxclients` back; no restart.

  ```bash
  REDIS_PID=$(redis-cli INFO server | grep '^process_id:' | cut -d: -f2 | tr -d '\r')
  sudo prlimit --pid "$REDIS_PID" --nofile=65536:65536
  # Redis keeps its lowered value until it is set again: give the one redis.conf asks for (10000 is the default)
  redis-cli CONFIG SET maxclients 10000
  ```

  **Risk:** low — existing connections are not touched. Redis refuses the value if the limit is below it plus 32. Undo: set the lowered value again. **Duration:** until Redis restarts. **Verification:** re-run Steps 5 and 1; `rejected_connections` stops incrementing.

### Cause E: Monitoring or sidecar processes opening unshared connections

**Statement:** Monitoring agents, health-check scripts, or sidecar processes open a new Redis connection on each invocation without pooling or reuse, consuming connection slots at high frequency.

**Chain:**
- root: monitoring/health-check/sidecar tooling opens a new connection per invocation without pooling or reuse
- s1: at high polling frequency (every 5–10s per host) across many hosts these short-lived connections multiply
- s2: under load or when Redis is slow, connections accumulate faster than they tear down
- s3: the aggregate of many low-count sources consumes connection slots up to `maxclients`
- D: Redis rejects new connections with `ERR max number of clients reached` (Symptom)

**Indicators:**
- s1: [Step 2] many different source IPs each with low connection counts (1–3) but collectively summing to a large total
- s2: [Step 2] in `CLIENT LIST`, the connections from non-application hosts (monitoring CIDR ranges, load balancer IPs) have a small `age` (seconds since the connection was made), and Step 3 shows no long-idle connections from them

**Interventions:**
- **remediation** (root): consolidate monitoring onto a single persistent pooled connection per tool, plus an idle timeout.

  ```bash
  # One long-lived monitoring process per Redis instance, not a script that connects per check. Example:
  # redis_exporter --redis.addr=redis://localhost:6379
  # Close orphaned idle connections. Note the current value first: it is the undo (default 0, no timeout)
  redis-cli CONFIG GET timeout
  redis-cli CONFIG SET timeout 300
  ```

  **Risk:** medium — `timeout` applies to every normal client, not only to monitoring: an application connection idle for longer is closed too, and a library that does not reconnect fails its next command. Lost at restart; to keep it, run `CONFIG REWRITE` once any temporary `maxclients` is set back. **Verification:** re-run Step 2; the number of source IPs falls as agents consolidate and `rejected_connections` stops incrementing.
- **mitigation** (s3): raise `maxclients` to provide headroom while monitoring is consolidated.

  ```bash
  # Note the current value first: it is the undo. 20000 is an example; never set a lower value than the current one.
  redis-cli CONFIG GET maxclients
  redis-cli CONFIG SET maxclients 20000
  ```

  **Risk:** low to medium — each extra client takes a file descriptor and buffer memory on the server. Redis refuses the change ("The operating system is not able to handle the specified number of clients") when the process fd limit is below the new value plus 32: raise that limit first (`sudo prlimit --pid <pid> --nofile=<n>:<n>`). Undo with `CONFIG SET maxclients <previous value>`. **Duration:** until the next restart (no `CONFIG REWRITE`); set the old value back once monitoring is corrected. **Verification:** re-run Step 1; `rejected_connections` stops incrementing.

### Cause Z: Unidentified connection saturation cause

**Statement:** Connection slots are exhausted but the source does not match known patterns of pool misconfiguration, leaks, pub/sub accumulation, fd limits, or monitoring agents.

**Chain:**
- root: connections saturate from a source not matched by Causes A–E (e.g. cluster bus connections, replica connections under high replication load, or a third-party library holding undocumented persistent connections)
- D: Redis rejects new connections with `ERR max number of clients reached` (Symptom)

**Indicators:**
- root: [Default] Steps 1–6 completed without matching any of Causes A–E

**Interventions:**
- **mitigation** (D): capture a full client-list snapshot, raise `maxclients` for headroom, and escalate to the SME.

  ```bash
  # Capture full client list snapshot for offline analysis (read-only)
  redis-cli CLIENT LIST > /tmp/redis-client-list-$(date +%s).txt
  # Note the current value first: it is the undo. 20000 is an example; never set a lower value than the current one.
  redis-cli CONFIG GET maxclients
  redis-cli CONFIG SET maxclients 20000
  ```

  **Risk:** low to medium — each extra client takes a file descriptor and buffer memory on the server. Redis refuses the change ("The operating system is not able to handle the specified number of clients") when the process fd limit is below the new value plus 32: raise that limit first (`sudo prlimit --pid <pid> --nofile=<n>:<n>`). Undo with `CONFIG SET maxclients <previous value>`. It does not resolve the root cause, and it is lost at restart. **Duration:** short-term; escalate to the application team with the captured `/tmp/redis-client-list-*.txt` snapshot for analysis of connection origins. **Verification:** escalation acknowledged and owning team engaged; re-run Step 1, `rejected_connections` not incrementing after the raise confirms headroom restored.

## Prevention

1. **Set a client idle timeout** — Configure `timeout 300` in `redis.conf` to auto-disconnect idle clients. It protects against leaked idle normal connections; it does not apply to Pub/Sub clients, and it also closes healthy idle pool connections, which the client library must reopen.

2. **Right-size connection pools** — Target `pool_size × instance_count < 0.8 × maxclients`. For a Redis with `maxclients 10000` and 50 application instances, each pool should be at most 160 connections.

3. **Alert on connected_clients ratio** — Fire a warning alert when `connected_clients / maxclients > 0.8` and a critical alert at `> 0.95`. Source: `redis-cli INFO clients`.

4. **Alert on rejected_connections delta** — Any non-zero delta in `rejected_connections` between scrape intervals is a critical event. The counter only increases between restarts and `CONFIG RESETSTAT` calls (both set it back to 0); a positive delta means connections are actively being refused.

5. **Set OS file descriptor limits at deploy time** — Include `LimitNOFILE` of at least `maxclients + 32` in the Redis systemd unit and verify with `redis-cli CONFIG GET maxclients` (it must return the value in `redis.conf`, not a lowered one). Automate this check in infrastructure-as-code.

6. **Keep the pub/sub output buffer limit** — The default `client-output-buffer-limit pubsub 32mb 8mb 60` disconnects subscribers that read too slowly; do not raise it without a reason. It does not disconnect idle subscribers, and `timeout` does not apply to Pub/Sub clients: the application has to unsubscribe and close them.

7. **Persist the CONFIG SET changes that are meant to stay** — `CONFIG SET` is lost at restart; `CONFIG REWRITE` writes the running configuration into `redis.conf` (it fails when the server was started without a configuration file). Set temporary values back first: it writes those too.

8. **Keep `tcp-keepalive` on (default 300 since Redis 3.2)** — OS-level keepalive probes let the kernel reclaim connections from crashed clients without waiting for the application idle timeout.

## Sources

- [Redis CLIENT LIST command](https://redis.io/docs/latest/commands/client-list/) — Official reference for client connection fields (addr, fd, id, age, idle, flags, sub, psub, omem, tot-mem). Priority 1.
- [Redis CLIENT KILL command](https://redis.io/docs/latest/commands/client-kill/) — Official reference for terminating connections by ID, ADDR (one exact `ip:port`), TYPE, USER, and MAXAGE (connection age, not idle time). Priority 1.
- [Redis INFO command](https://redis.io/docs/latest/commands/info/) — Official reference for connected_clients, maxclients, rejected_connections, pubsub_clients, and blocked_clients fields. Priority 1.
- [Redis troubleshooting guide](https://redis.io/docs/latest/operate/oss_and_stack/management/troubleshooting/) — Official Redis operations troubleshooting landing page. Priority 1.
- [Redis server configuration (redis.conf)](https://redis.io/docs/latest/operate/oss_and_stack/management/config/) — Official reference for maxclients, timeout, tcp-keepalive, client-output-buffer-limit, and CONFIG REWRITE. Priority 1.
- [Redis client handling](https://redis.io/docs/latest/develop/reference/clients/) — Official reference for the `maxclients` limit and the file descriptors behind it, output buffer limits, and `timeout`, which does not apply to Pub/Sub clients. Priority 1.
- [Redis PUBSUB NUMSUB command](https://redis.io/docs/latest/commands/pubsub-numsub/) — Official reference for subscriber counts per channel; an empty list without channel names. Priority 1.
- [Redis SHUTDOWN command](https://redis.io/docs/latest/commands/shutdown/) and [Redis replication](https://redis.io/docs/latest/operate/oss_and_stack/management/replication/) — What a restart saves, and why a primary without persistence empties its replicas. Priority 1.
- [Self-documented redis.conf, 7.2](https://raw.githubusercontent.com/redis/redis/7.2/redis.conf) — Defaults of `maxclients`, `timeout`, `tcp-keepalive` and `client-output-buffer-limit`. Priority 1.
- [Redis source, 7.2 server.c](https://raw.githubusercontent.com/redis/redis/7.2/src/server.c) — How `maxclients` is lowered to the file descriptor limit at startup, and the log line. Priority 1.
- [prlimit(1)](https://man7.org/linux/man-pages/man1/prlimit.1.html) — Changing the limits of a running process. Priority 1.
