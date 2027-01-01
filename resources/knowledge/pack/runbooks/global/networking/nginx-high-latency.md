---
id: nginx-high-latency
title: "NGINX Request Latency Spikes"
domain: networking
service: nginx
symptom_class:
  - latency
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags:
  - nginx
  - latency
  - slow-requests
  - upstream
  - reverse-proxy
  - keepalive
  - tls
  - buffering
difficulty: intermediate
---

# NGINX Request Latency Spikes

## Symptom Recognition

- NGINX access log shows `$request_time` (`rt=`) values well above the historical p50/p95 baseline while HTTP status codes remain 2xx/3xx — the requests complete successfully but slowly.
- Per-stage timing in the access log shows one of `$upstream_connect_time` (`uct=`), `$upstream_header_time` (`uht=`), `$upstream_response_time` (`urt=`), or, on NGINX Plus only, `$upstream_queue_time` (`uqt=`) dominating `$request_time`.
- Clients see slow requests while `$request_time` stays normal: that timer starts when NGINX reads the first bytes of the request, so time spent in the kernel's accept queue, on dropped and retransmitted `SYN`s and in the TLS handshake is not in it.
- Downstream signals: load balancer reports HTTP 504, browser/SDK clients raise read or socket timeouts, and APM dashboards show p95/p99 spikes localised to routes that traverse NGINX.
- NGINX error log emits `upstream timed out (110: Connection timed out) while reading response header from upstream`, `upstream timed out ... while reading upstream`, or `an upstream response is buffered to a temporary file` (warn level).
- `stub_status` shows `Active connections` rising without a corresponding throughput increase, or `handled` falling behind `accepts` (connections closed at a limit: errors beside the latency).
- TLS-terminating servers show elevated time-to-first-byte on new connections while reused (keep-alive) connections remain fast — a fingerprint of handshake-dominated latency.
- On the host: `ss -tln 'sport = :443'` reports a non-zero `Recv-Q` on the listen socket (accept-queue backlog), or the error log has `accept4() failed (24: Too many open files)`.

## Applicability

- NGINX OSS 1.18+ or NGINX Plus R25+ on Linux, acting as a reverse proxy or load balancer via `proxy_pass`, `fastcgi_pass`, `uwsgi_pass`, or `grpc_pass`. The upstream queue (`queue`, `$upstream_queue_time`: Step 8, Cause F) exists in NGINX Plus only.
- Read access to the NGINX configuration tree (default `/etc/nginx/`), access log (default `/var/log/nginx/access.log`), and error log (default `/var/log/nginx/error.log`).
- Privilege to reload NGINX (`nginx -s reload` or `systemctl reload nginx`) after configuration changes, and root to read `/proc/<pid>/fd` of the workers.
- `curl`, `ss`, `nstat`, `iostat`, GNU awk (`gawk`), and (for the TLS resumption test) `openssl s_client` available on the proxy host.
- `stub_status` module compiled in (`nginx -V 2>&1 | tr ' ' '\n' | grep stub_status`) and enabled on an internal listener, or NGINX Plus `/api/` endpoint exposed for metrics scraping.
- Access log format must include `$request_time`, `$upstream_connect_time`, `$upstream_header_time`, `$upstream_response_time`; this runbook's first step adds them if missing.
- For Kubernetes ingress-nginx deployments: `kubectl` with `get`, `logs`, and `exec` rights on the ingress-controller namespace.

## Diagnostic Steps

### Step 1: Confirm latency and add timing variables if missing

```bash
nginx -T 2>/dev/null | grep -nE -A4 "log_format|access_log"
tail -n 5 /var/log/nginx/access.log
```

Expected output: at least one `log_format` definition containing the tokens `$request_time`, `$upstream_connect_time`, `$upstream_header_time`, and `$upstream_response_time`, and an `access_log` line that names that format. If those variables are absent, keep a copy of `nginx.conf` (the undo), add the format to the `http` block ABOVE the first `access_log` line that will name it, and put the name `timing` on the `access_log` lines that exist:

```nginx
# /etc/nginx/nginx.conf - http block
log_format timing '$remote_addr - $remote_user [$time_local] '
                  '"$request" $status $body_bytes_sent '
                  'rt=$request_time uct="$upstream_connect_time" '
                  'uht="$upstream_header_time" urt="$upstream_response_time" '
                  'ua="$upstream_addr"';
# the access_log line that is already there, with its format name changed:
access_log /var/log/nginx/access.log timing;
# NGINX Plus only: add 'uqt="$upstream_queue_time" ' before the 'ua=' part. NGINX Open Source has no
# such variable and `nginx -t` fails with: unknown "upstream_queue_time" variable
```

```bash
# If the test fails, put the copy back: a file that fails the test also stops the next restart of NGINX
nginx -t && nginx -s reload
```

Do not add a second `access_log` for the same file: several on one level all write, so each request is logged twice. A `server` or `location` with its own `access_log` ignores the one in `http`: change that line too. A format defined below the line that names it fails the test with `unknown log format "timing"`. Tools that parse the access log see a new line shape; tell their owner.

### Step 2: Compute p50/p95/p99 of $request_time

```bash
tail -n 5000 /var/log/nginx/access.log \
  | grep -oE 'rt=[0-9.]+' | cut -d= -f2 | sort -n \
  | awk 'BEGIN{c=0} {a[c++]=$1} END{
      if(c==0){print "no_rt"; exit}
      printf "count=%d p50=%.3f p95=%.3f p99=%.3f max=%.3f\n",
        c, a[int(c*0.50)], a[int(c*0.95)], a[int(c*0.99)], a[c-1]}'
```

Expected output: a single line with `count=`, `p50=`, `p95=`, `p99=`, `max=`. As a rule of thumb, treat any sustained `p95 > 1.0` (1 s) or `p99 > 5.0` for a reverse-proxy workload as elevated; compare against the historical baseline if recorded. Normal values here while clients report latency point at connection set-up (Steps 4, 7, 9 and 10).

### Step 3: Decompose request_time into per-stage components

```bash
# Needs GNU awk: the array argument of match() is a gawk extension and other awks reject it
tail -n 5000 /var/log/nginx/access.log \
  | gawk 'match($0,/rt=([0-9.]+).*uct="([0-9.-]+)".*uht="([0-9.-]+)".*urt="([0-9.-]+)"/,m){
      n++; rt+=m[1]+0;
      uc += (m[2]=="-")?0:m[2]+0;
      uh += (m[3]=="-")?0:m[3]+0;
      ur += (m[4]=="-")?0:m[4]+0
    } END{
      if(!n){print "no_samples"; exit}
      printf "avg_rt=%.3f avg_uct=%.3f avg_uht=%.3f avg_urt=%.3f client_overhead=%.3f\n",
        rt/n, uc/n, uh/n, ur/n, (rt-ur)/n}'
```

Expected output: per-stage averages. The three upstream times are cumulative, all counted from the moment NGINX turns to the upstream server, so read the differences: `avg_uct` is the upstream connect, `avg_uht - avg_uct` the wait for the first byte of the response, `avg_urt - avg_uht` the rest of the body, and `client_overhead = avg_rt - avg_urt` the time spent reading from and writing to the client or in NGINX itself (a slow client raises it too). A request that tried several servers logs several times separated by commas or colons and is left out of these averages.

### Step 4: Inspect connection counters, worker file descriptors and the accept queue

```bash
curl -sS http://127.0.0.1/nginx_status     # the path is that of the location holding `stub_status`
ss -tln '( sport = :80 or sport = :443 )'
ss -s | head -5
for pid in $(pgrep -f "nginx: worker process"); do
  echo "$pid open=$(ls /proc/$pid/fd | wc -l) $(grep 'Max open files' /proc/$pid/limits)"
done
grep -E "Too many open files|worker_connections are not enough" /var/log/nginx/error.log | tail -20
```

Expected output: from `stub_status`, `Active connections: N`, the totals `accepts handled requests`, and `Waiting: W`. `Waiting` counts idle keep-alive client connections: a worker short of connections closes those first (`worker_connections are not enough, reusing connections`, warn), so a high `Waiting` alone is not saturation. `handled` below `accepts` means a limit such as `worker_connections` was reached and connections were closed, which clients see as errors, not as waiting. From `ss -tln`, `Recv-Q` on the listen socket is the number of connections waiting to be accepted and should be 0, and `Send-Q` is the queue's size in force. Per worker, `open=` is the number of open files, to compare with the soft limit (the first number after `Max open files`).

### Step 5: Check upstream keepalive configuration and reuse ratio

```bash
nginx -v
nginx -T 2>/dev/null | grep -E "upstream |keepalive|proxy_http_version|proxy_set_header.*Connection"
ss -tnp state established 'dport = :<upstream-port>' | wc -l
```

Expected output: on NGINX before 1.29.7, an `upstream` block containing a `keepalive <N>;` line, plus `proxy_http_version 1.1;` and `proxy_set_header Connection "";` at http/server/location scope; if any of the three is missing, every upstream request opens a new TCP (and TLS) connection. From 1.29.7 on, `keepalive 32 local;` and HTTP/1.1 are the defaults and only an explicit `keepalive 0;` or `proxy_http_version 1.0;` turns reuse off.

### Step 6: Check whether responses are spilling to disk

```bash
nginx -T 2>/dev/null | grep error_log
grep -E "an upstream response is buffered to a temporary file" /var/log/nginx/error.log | tail -20
nginx -T 2>/dev/null | grep -E "proxy_buffering|proxy_buffers|proxy_buffer_size|proxy_temp_path|proxy_max_temp_file_size"
df /var/log/nginx /var/cache/nginx 2>/dev/null
iostat -xz 1 3 2>/dev/null | tail -20
```

Expected output: `an upstream response is buffered to a temporary file` warnings indicate that the response did not fit `proxy_buffer_size` plus `proxy_buffers`, so NGINX wrote part of it to `proxy_temp_path` on disk before delivery. The line is logged at `warn`: with `error_log` at its default level (`error`) it is never written, so read the `error_log` lines before taking its absence as a negative. Listing `proxy_temp_path` shows nothing either way: each such temp file is unlinked as it is created. `df` names the device behind the log and the temp files; as a rule of thumb, `iostat` `%util` >70% or `await` >20 ms on that device means disk I/O is delaying requests (`%util` near 100 alone does not prove saturation on SSD, NVMe or RAID).

### Step 7: Measure TLS handshake cost on new vs reused connections

```bash
HOST=<your-fqdn>
# One invocation, two transfers: the second reuses the connection of the first (connects=0)
curl -sS -o /dev/null -o /dev/null \
  -w "connects=%{num_connects} dns=%{time_namelookup}s connect=%{time_connect}s ssl=%{time_appconnect}s ttfb=%{time_starttransfer}s total=%{time_total}s\n" \
  https://$HOST/ https://$HOST/
# Session resumption: one connection, then 5 reconnects with the same TLS 1.2 session
openssl s_client -connect $HOST:443 -servername $HOST -tls1_2 -reconnect </dev/null 2>/dev/null | grep -E '^(New|Reused),'
nginx -T 2>/dev/null | grep -E "ssl_session_cache|ssl_session_tickets|ssl_session_timeout|ssl_protocols"
```

Expected output: from `curl`, one line per transfer. Each time counts from the start of the transfer, so the handshake costs `ssl - connect` on the first line (`connects=1`); the second line (`connects=0`) pays none. From `openssl`, one `New,` line followed by `Reused,` lines when the server resumes sessions, and `New,` on every line when it does not. If the server accepts TLS 1.3 only, save a session with `-sess_out <file>` and load it in a second run with `-sess_in <file>` instead. `ssl_session_tickets` is `on` by default, so the absence of the `ssl_session_*` directives does not mean that resumption is off.

### Step 8: Check upstream queue saturation and max_conns (NGINX Plus)

```bash
tail -n 5000 /var/log/nginx/access.log \
  | grep -oE 'uqt="[0-9.-]+"' | cut -d'"' -f2 \
  | awk '{if($1!="-" && $1+0>0){n++; s+=$1; if($1+0>m)m=$1}} END{printf "queue_samples=%d avg=%.3f max=%.3f\n", n+0, (n?s/n:0), m+0}'
nginx -T 2>/dev/null | grep -E "max_conns|queue "
```

Expected output (NGINX Plus only: the `queue` directive and `$upstream_queue_time` do not exist in NGINX Open Source, whose log has no `uqt=` field, so there this step always prints `queue_samples=0`): `queue_samples=0` means no requests waited in the upstream queue. Non-zero `avg` or `max` is the time requests spent in it. The `queue` directive entry (`queue <N> timeout=<t>;`) gives its bounds. On NGINX Open Source a `max_conns` that every server has reached shows as 502 with `no live upstreams` in the error log, not as waiting.

### Step 9: Check host network path and conntrack saturation

```bash
ss -ti state established '( sport = :443 or sport = :80 )' | head -20
ss -tnp state time-wait | wc -l
nstat -az TcpRetransSegs TcpExtListenDrops TcpExtListenOverflows 2>/dev/null \
  || cat /proc/net/netstat | awk '/TcpExt/{for(i=1;i<=NF;i++)h[i]=$i; getline; for(i=1;i<=NF;i++)print h[i]"="$i}' | grep -E "ListenDrop|ListenOverflow|TCPSynRetrans"
sysctl net.netfilter.nf_conntrack_count net.netfilter.nf_conntrack_max 2>/dev/null
dmesg | grep "nf_conntrack: table full" | tail -5
```

Expected output: the counters are totals since boot; run the step twice and compare. `TcpExtListenOverflows` and `TcpExtListenDrops` increasing during the latency window mean that an accept queue on this host is overflowing and `SYN`s are dropped. `nf_conntrack_count` at `nf_conntrack_max` means that packets of new connections are dropped (`nf_conntrack: table full, dropping packet`); no output from `sysctl` means that connection tracking is not loaded. `ss -ti` shows per-connection `rtt`/`retrans` values; `retrans:` rising on many connections indicates packet loss on the path.

### Step 10: Profile a single slow request end-to-end

```bash
HOST=<your-fqdn>
URL_PATH=/<slow-route>
curl -o /dev/null -sS -w "dns=%{time_namelookup}s connect=%{time_connect}s ssl=%{time_appconnect}s pretransfer=%{time_pretransfer}s ttfb=%{time_starttransfer}s total=%{time_total}s\n" "https://$HOST$URL_PATH"
tail -n 100 /var/log/nginx/access.log | awk -v p="$URL_PATH" '$0 ~ p'
```

Expected output: client-side timing from `curl` paired with the NGINX-side access log entry for the same request. `curl` counts every time from the start, so compare `ttfb - pretransfer` with `$upstream_header_time`: a small gap means that the upstream is responsible, a large one that the time goes to the network or to NGINX. A large `connect - dns` is the TCP connection (a dropped `SYN` adds about 1 s or more), and a large `ssl - connect` is the wait to be accepted plus the TLS handshake; neither appears in the log entry's `rt=`.

## Causes

### Cause A: Missing upstream keepalive forces a fresh handshake per request

**Statement:** NGINX opens a new TCP connection to the upstream for every request because upstream keepalive is not in effect (before NGINX 1.29.7 it is off unless configured), which inflates `$upstream_connect_time` on every request.

**Chain:**
- root: before NGINX 1.29.7, the upstream block or location lacks `keepalive`, `proxy_http_version 1.1;` or `proxy_set_header Connection "";` (from 1.29.7 on: `keepalive 0;` or `proxy_http_version 1.0;` is set), so the upstream socket is closed after each response.
- s1: every subsequent request pays a fresh TCP three-way handshake (plus a TLS handshake on `proxy_pass https://`) before any application work begins.
- s2: under steady load the upstream RTT (and several extra RTTs for TLS) is added to every request's `$upstream_connect_time`.
- D: `$request_time` is inflated on every request while status stays 2xx/3xx (Symptom Recognition).

**Indicators:**
- root: [Step 5] NGINX is older than 1.29.7 and one of the three directives is missing, or a newer one has `keepalive 0;` or `proxy_http_version 1.0;`.
- s2: [Step 3] decomposition shows `avg_uct` is the dominant term in `$request_time` (rule of thumb: `uct >= 0.50 * rt`).

**Interventions:**
- **remediation** (root): add upstream keepalive and HTTP/1.1 with cleared Connection header.

  ```nginx
  # /etc/nginx/conf.d/<route>.conf - example values
  upstream app_backend {
      server backend-1.internal:8080;
      server backend-2.internal:8080;
      keepalive 32;              # idle connections kept per worker
      keepalive_requests 1000;
      keepalive_timeout 60s;
  }

  server {
      location / {
          proxy_pass http://app_backend;
          proxy_http_version 1.1;
          # A proxy_set_header here switches off the inherited ones: repeat Host etc. beside it
          proxy_set_header Connection "";
      }
  }
  ```

  ```bash
  nginx -t && nginx -s reload
  ```

  **Verification:** Repeat Step 3; `avg_uct` drops to near zero. `ss -tnp state established 'dport = :<upstream-port>' | wc -l` stays stable instead of sockets churning through `TIME-WAIT`.
- **mitigation** (s1): before that reload, check that the workers have room for the idle sockets they will hold.

  ```bash
  nginx -T 2>/dev/null | grep -E "worker_processes|worker_connections|worker_rlimit_nofile"
  ```

  **Risk:** None: the command only reads. Keepalive raises the number of long-lived sockets on both sides, up to `keepalive` times the workers per upstream; the upstream must accept that many. **Duration:** Before the change only. **Verification:** `worker_rlimit_nofile` is at least `2 * worker_connections`.

### Cause B: Upstream application is slow to send response headers

**Statement:** The backend takes a long time to compute the response, so the wait between `$upstream_connect_time` and `$upstream_header_time` (or the response body after it) dominates `$request_time` while NGINX itself is idle.

**Chain:**
- root: a slow database query, blocking external API call, or CPU-bound handler keeps the upstream silent past normal latency targets.
- s1: NGINX waits within `proxy_read_timeout` (default 60 s) for each read, so the request stays open and completes with a 2xx status.
- s2: the wait surfaces as elevated `$upstream_header_time`/`$upstream_response_time`; the latency is real but originates in the application, not NGINX.
- D: `$request_time` is elevated on routes traversing NGINX while NGINX counters are nominal (Symptom Recognition).

**Indicators:**
- root: [Symptom] upstream-side APM/tracing shows handler p95 elevated; NGINX CPU and connection counters are nominal.
- s2: [Step 3] `avg_uht - avg_uct` or `avg_urt - avg_uht` is the dominant term in `$request_time`.
- s2: [Step 10] `ttfb - pretransfer` matches the access log's high `$upstream_header_time`.

**Interventions:**
- **remediation** (root): fix the slow handler on the upstream tier, not on NGINX — optimise the query/dependency call, add a cache layer, or move synchronous work to a job queue and return 202.

  ```bash
  # Only once a fix is deployed and needs a restart to load (a restart alone fixes nothing).
  # It replaces every pod of the deployment shown; the service owner decides
  kubectl get deployment/<upstream-deployment> -n <namespace> -o wide
  kubectl rollout restart deployment/<upstream-deployment> -n <namespace>
  ```

  **Verification:** Re-run Step 3 after the upstream change; `avg_uht`/`avg_urt` returns to baseline.
- **mitigation** (s1): tighten `proxy_read_timeout` on the slow route so that it fails fast instead of holding clients.

  ```nginx
  # In the slow route's own location only; 30s is an example
  location /reports/ {
      proxy_pass http://app_backend;
      proxy_read_timeout 30s;
  }
  ```

  ```bash
  nginx -t && nginx -s reload
  ```

  **Risk:** Requests that were slow but successful become 504. By default a timed-out GET is also passed to the next server, which repeats the slow work, and each timeout counts toward `max_fails`: once every server of a group is marked unavailable, all its routes answer 502 `no live upstreams`. Undo: the old value and a reload. **Duration:** Until the upstream is fixed. **Verification:** slow requests on the route return 504 after the new timeout, and the error log shows no `no live upstreams`.

### Cause C: Workers out of file descriptors stop accepting, connections wait in the accept queue

**Statement:** Workers have reached their open-file limit, so they log `accept4() failed (24: Too many open files)` and pause accepting; new connections wait in the kernel's accept queue, which clients see as slow connection set-up while `$request_time` stays normal.

**Chain:**
- root: the client, upstream and file descriptors a worker holds reach its `Max open files` soft limit under load.
- s1: `accept()` fails and the worker stops accepting for `accept_mutex_delay` (500 ms by default) after each failure.
- s2: the kernel holds the new connections in the accept queue until a worker takes them; if the queue fills, it drops `SYN`s and clients retry after about 1 s or more.
- D: new connections are slow before any application work (Symptom Recognition); requests that need a new upstream socket fail with 500 at the same limit.

**Indicators:**
- root: [Step 4] a worker's `open=` count is close to its `Max open files` soft limit.
- s1: [Step 4] the error log has `accept4() failed (24: Too many open files)`. `worker_connections are not enough` is another limit: there NGINX closes the new connection at once, an error and not a wait.
- s2: [Step 4] `ss -tln` shows `Recv-Q > 0` on the NGINX listen socket.

**Interventions:**
- **remediation** (root): raise the workers' file limit; a reload applies it.

  ```nginx
  # nginx.conf, top level. Example: above the limit Step 4 printed, at least 2 * worker_connections
  worker_rlimit_nofile 65535;
  ```

  ```bash
  nginx -t && nginx -s reload
  grep "setrlimit(RLIMIT_NOFILE" /var/log/nginx/error.log | tail -5
  ```

  If the `grep` prints a failure dated after this reload, the service itself may not go that high: its `LimitNOFILE` (systemd) or container limit must be raised first, and that takes a restart, which drops every open connection; the service owner decides when. Undo: the old value and a reload.

  **Verification:** Step 4 shows the new limit on the new workers, `Recv-Q` at 0 under load, and no new `Too many open files` lines.
- **mitigation** (s1): lift the limit on the running workers, without a reload.

  ```bash
  # Note the limits printed (the undo: run the loop again with them); set only a higher value
  for pid in $(pgrep -f "nginx: worker process"); do
    prlimit --nofile --pid "$pid"
    prlimit --nofile=65535:65535 --pid "$pid"
  done
  ```

  **Risk:** No request is interrupted; more open connections use more memory. **Duration:** Until a reload or restart, which starts workers without it. **Verification:** the error log stops logging `Too many open files` and `Recv-Q` returns to 0.

### Cause D: Proxy response buffers undersized, NGINX spills to disk

**Statement:** `proxy_buffers` capacity is smaller than the upstream response payload, so NGINX writes responses to `proxy_temp_path` on the local disk and serves them from disk, adding I/O latency to every large response.

**Chain:**
- root: with `proxy_buffering on` (default), `proxy_buffers <count> <size>` is sized below the response payload for the affected route.
- s1: once the response no longer fits into the buffers set by `proxy_buffer_size` and `proxy_buffers`, NGINX writes the rest to a temp file under `proxy_temp_path` and logs `an upstream response is buffered to a temporary file` (warn).
- s2: each overflowing request pays an extra disk write and read; on slow or contended storage this adds latency.
- D: large responses carry extra I/O latency, inflating `client_overhead` in `$request_time` (Symptom Recognition).

**Indicators:**
- s1: [Step 6] error log contains `an upstream response is buffered to a temporary file`.
- s1: [Step 6] the warnings' timestamps fall inside the latency window. (`ls` of `proxy_temp_path` proves nothing either way: NGINX unlinks each such temp file as soon as it creates it.)
- s2: [Step 3] `client_overhead = avg_rt - avg_urt` is significant (rule of thumb: >50 ms) while `avg_uct`/`avg_uht`/`avg_urt` are nominal.

**Interventions:**
- **remediation** (root): size `proxy_buffers` against the route's 95th-percentile payload and forbid disk spill at the location scope.

  ```nginx
  # /etc/nginx/conf.d/<route>.conf - example values, above those in force (Step 6)
  location /api/ {
      proxy_pass http://app_backend;
      proxy_buffering on;
      proxy_buffer_size 16k;
      proxy_buffers 32 16k;         # up to 512k of memory per connection
      proxy_busy_buffers_size 64k;
      proxy_max_temp_file_size 0;   # no temp files: a slow client now holds the upstream connection longer
  }
  ```

  ```bash
  nginx -t && nginx -s reload
  ```

  **Verification:** Repeat Step 6; no new `an upstream response is buffered to a temporary file` lines appear under representative load. Step 3 shows `client_overhead` back at baseline.
- **defensive_fix** (s1): raise the buffers for all routes so that overflow mostly stops spilling while route-level sizing is finalised.

  ```bash
  # `cat >` replaces a file of this name: if `ls /etc/nginx/conf.d/` shows one, edit it instead.
  # Undo: take the file out and reload. Do the same if the test fails (`directive is duplicate`:
  # the http block sets them already, so edit those lines instead)
  cat >/etc/nginx/conf.d/proxy-buffers.conf <<'EOF'
  proxy_buffer_size 16k;
  proxy_buffers 16 16k;
  proxy_busy_buffers_size 32k;
  EOF
  nginx -t && nginx -s reload
  ```

  **Verification:** Step 6 shows the temp-file warnings stop under representative load, and the host's memory stays within budget (up to 256k per proxied connection).

### Cause E: TLS handshake cost on every new client connection

**Statement:** Clients pay a full TLS handshake on every new connection because the server resumes no sessions: tickets are turned off and no session cache is set. New connections are slow and reused ones fast, while `$request_time` stays normal.

**Chain:**
- root: `ssl_session_tickets off` together with `ssl_session_cache none` (its default) offers no session resumption, so every client negotiates a full handshake on every connection.
- s1: a full TLS 1.2 handshake adds 2 RTTs plus asymmetric crypto (TLS 1.3: 1 RTT); short-lived clients pay it on every request.
- s2: the handshake dominates time-to-first-byte on new connections, while reused keepalive connections are unaffected.
- D: latency p99 spikes on new-connection events (mobile roams, LB fail-over, scraper bursts) (Symptom Recognition).

**Indicators:**
- root: [Step 7] config shows `ssl_session_tickets off;` and no `ssl_session_cache shared:...` (or `builtin`). A config that names neither directive still resumes sessions by ticket: `ssl_session_tickets` defaults to `on`.
- root: [Step 7] `openssl s_client -reconnect` prints `New,` on every line and never `Reused,`.
- s2: [Step 7] `ssl - connect` is large on the new connection (rule of thumb: >100 ms) and the reused one is fast. With `Reused,` lines present, look at the network round trip and the CPU instead.

**Interventions:**
- **remediation** (root): give the servers a shared session cache, so that returning clients resume their session.

  ```nginx
  # http block, or the server blocks that set their own ssl_session_* lines (change those lines;
  # a second one on the same level fails `nginx -t`)
  ssl_session_cache shared:SSL:50m;     # ~200k sessions
  ssl_session_timeout 1h;               # default 5m
  ```

  ```bash
  nginx -t && nginx -s reload
  ```

  `ssl_session_tickets off` may be a deliberate security choice; whoever owns the TLS policy decides whether to turn tickets on again. The cache resumes sessions without them. Undo: remove the lines and reload.

  **Verification:** Repeat Step 7: `openssl s_client -reconnect` prints `Reused,` lines after the first.

### Cause F: NGINX Plus upstream queue: every server at max_conns, requests wait

**Statement:** NGINX Plus only (`queue` directive): every upstream server is at its `max_conns` cap, so further requests wait in the upstream queue and `$upstream_queue_time` becomes non-zero. NGINX Open Source has no queue: it answers 502 `no live upstreams` at once.

**Chain:**
- root: `max_conns=<N>` on each `server` of the `upstream` block caps its simultaneous active connections, and all servers are at their cap.
- s1: no server can be selected at once, so NGINX Plus places the request into the queue declared by `queue <N> timeout=<t>;` and reports the time spent there as `$upstream_queue_time`.
- s2: the request has not reached the application yet; if the queue is full, or no server frees up within `timeout` (default 60 s), the client gets 502.
- D: queued requests complete slowly, with their waiting time in `$request_time` (Symptom Recognition).

**Indicators:**
- root: [Step 8] the upstream block has `max_conns=` on its servers and a `queue` directive.
- s1: [Step 8] `queue_samples > 0`, with `avg`/`max` queue times that account for the added latency.
- s2: [Symptom] some requests of the same upstream answer 502 in the same window (queue full or timed out).

**Interventions:**
- **remediation** (root): raise the cap to the concurrency the upstream is tested to take, or add servers.

  ```nginx
  # NGINX Plus only: NGINX Open Source rejects `queue` at `nginx -t`. Example values
  upstream app_backend {
      zone app_backend 64k;      # without a zone, max_conns counts per worker, not per server
      server backend-1.internal:8080 max_conns=200;
      server backend-2.internal:8080 max_conns=200;
      # or keep max_conns as it is and add one `server` line per new backend
      queue 100 timeout=70s;     # keep the line in use: without it the excess gets 502 at once
  }
  ```

  ```bash
  nginx -t && nginx -s reload
  ```

  Precondition: the upstream's owner confirms the headroom; a cap above what the application can take moves the overload into it. Undo: the old values and a reload.

  **Verification:** Step 8 reports `queue_samples=0` (or baseline) for requests logged after the reload under representative load, with no rise in upstream errors.
- **mitigation** (s1): shorten the queue timeout so that requests fail fast instead of waiting up to a minute.

  ```nginx
  queue 100 timeout=5s;          # the existing queue line, its length kept; 5s is an example
  ```

  ```bash
  nginx -t && nginx -s reload
  ```

  **Risk:** Requests that would have been served after a longer wait get 502 instead. Undo: the old timeout and a reload. **Duration:** Until the capacity is raised. **Verification:** Step 8 shows `max` at or below the new timeout.

### Cause G: Kernel conntrack table saturated, new connections stall

**Statement:** The kernel's connection-tracking table is full, so packets that open new connections to or from NGINX are dropped and the kernel logs `nf_conntrack: table full, dropping packet`; clients and NGINX connect only after retransmitting, which adds a second or more.

**Chain:**
- root: every tracked connection consumes one `nf_conntrack` entry, and `nf_conntrack_count` has reached `nf_conntrack_max`.
- s1: for a new connection the kernel tries to evict an entry that has not yet seen traffic both ways; when it finds none it drops the packet and logs the table-full line.
- s2: the dropped `SYN` is retransmitted after about 1 s, then later, surfacing as multi-second connection establishment.
- D: new connections are slow to establish while established ones are fast (Symptom Recognition).

**Indicators:**
- root: [Step 9] `nf_conntrack_count` is at or close to `nf_conntrack_max`.
- s1: [Step 9] `dmesg` shows `nf_conntrack: table full, dropping packet` inside the latency window.
- s2: [Step 3] some requests show a `uct` of about 1 s or more while the rest are normal, or [Step 10] the client's `connect - dns` does.

**Interventions:**
- **mitigation** (s1): raise the ceiling live and shorten TIME-WAIT tracking.

  ```bash
  # Note the values printed (the undo: write them back). Set only a higher max; 1048576 is an example
  sysctl net.netfilter.nf_conntrack_max net.netfilter.nf_conntrack_tcp_timeout_time_wait
  sysctl -w net.netfilter.nf_conntrack_max=1048576
  sysctl -w net.netfilter.nf_conntrack_tcp_timeout_time_wait=30   # default 120
  ```

  **Risk:** More entries use more kernel memory (rule of thumb: ~300 bytes each); check free RAM first. **Duration:** Until reboot. **Verification:** `nf_conntrack_count` stays below the new maximum and `dmesg` shows no new table-full lines.
- **remediation** (root): persist the values and size the hash table to match.

  ```bash
  cat >/etc/sysctl.d/99-nginx-conntrack.conf <<'EOF'
  net.netfilter.nf_conntrack_max=1048576
  net.netfilter.nf_conntrack_tcp_timeout_time_wait=30
  EOF
  sysctl -p /etc/sysctl.d/99-nginx-conntrack.conf   # this file only
  # Hash buckets: read first, never write a smaller number (undo: the old one; lost at reboot)
  sysctl net.netfilter.nf_conntrack_buckets
  sysctl -w net.netfilter.nf_conntrack_buckets=262144   # only if it printed less
  ```

  The file takes effect at boot only if the `nf_conntrack` module is loaded by then. `nf_conntrack_tcp_timeout_established` (default 5 days) is left alone: shortening it touches every tracked connection of the host and is the firewall owner's decision. Undo: remove the file and write the old values back.

  **Verification:** Step 9 reports `nf_conntrack_count` well below `nf_conntrack_max` under the same load.

### Cause H: Logging I/O blocks worker processes

**Statement:** Unbuffered `access_log` writes to slow or contended storage hold up the worker processes, adding latency that follows the log disk's write time to every request, whatever the route or upstream.

**Chain:**
- root: without `buffer=` NGINX writes each access-log line from the worker that handled the request, and `/var/log/nginx/` is on slow or contended storage.
- s1: the worker stalls while waiting for each log write to complete (high `await` in `iostat`).
- s2: a stalled worker holds up all the requests it serves, independent of upstream latency.
- D: every request carries latency that follows disk write time (Symptom Recognition).

**Indicators:**
- root: [Step 1] the `access_log` lines have no `buffer=` or `gzip` parameter, and [Step 6] `df` puts `/var/log/nginx` on the busy device.
- s1: [Step 6] `iostat -xz 1` shows that device with `await` far above its baseline during the latency window (rule of thumb: > 20 ms).
- s2: [Step 3] `client_overhead = avg_rt - avg_urt` is elevated on all routes; no `buffered to a temporary file` warnings (those point at response buffering instead).

**Interventions:**
- **defensive_fix** (s1): buffer the access log so that many lines share one write.

  ```bash
  # Add `buffer=64k flush=5s` to the access_log lines that exist; do not add another access_log for the
  # same file (logs on one level all write: each request twice). All lines naming one file need the same values
  nginx -T 2>/dev/null | grep -n access_log
  # e.g.  access_log /var/log/nginx/access.log timing buffer=64k flush=5s;
  nginx -t && nginx -s reload
  ```

  Lines reach the file up to 5 s late, and the buffered ones are lost if a worker crashes. Undo: take the two parameters out and reload.

  **Verification:** Step 6 shows `await` and the write rate of the log device falling under the same load, and Step 3 shows `client_overhead` back at baseline.
- **remediation** (root): move the access log to storage that is not contended.

  ```bash
  df /var/log/nginx                 # the device in use now
  # Edit the access_log lines to a path on the other device (its directory must exist), e.g.
  # access_log /<fast-volume>/nginx/access.log timing buffer=64k flush=5s;
  nginx -t && nginx -s reload
  ```

  Log rotation and log shipping must be pointed at the new path. The old files stay where they are. Undo: the old path and a reload.

  **Verification:** Step 3 reports `client_overhead` at baseline, and `iostat` shows the log writes on the new device.

### Cause I: Listen backlog too small for connection bursts

**Statement:** Bursts of new connections overflow the accept queue, which NGINX sizes at 511 unless told otherwise, so the kernel drops `SYN`s and clients connect about a second or more late; `$request_time` stays normal and the error log shows no file-descriptor errors.

**Chain:**
- root: the `listen` directive has no `backlog=` (511 on Linux), or `net.core.somaxconn` caps it lower, and bursts bring more connections than the queue holds before the workers take them.
- s1: the accept queue is full, so the kernel drops the `SYN` and increments `TcpExtListenOverflows`.
- s2: the client retransmits the `SYN` after about 1 s, then at longer intervals.
- D: some new connections take a second or more to open, before any application work (Symptom Recognition).

**Indicators:**
- root: [Step 4] `ss -tln` shows `Send-Q` (the queue's size in force) at 511 or lower on the NGINX listen socket.
- s1: [Step 9] `TcpExtListenOverflows` increases during the latency window. The counter covers every listening socket of the host: `Recv-Q` on the NGINX socket (Step 4) ties it to NGINX.
- s1: [Step 4] no `accept4() failed (24: Too many open files)`, and the workers' `open=` counts are well below their limit.
- s2: [Step 10] `connect - dns` is about 1 s or more on some attempts while `rt=` is normal.

**Interventions:**
- **remediation** (root): enlarge the listen queue.

  ```bash
  # The kernel caps the queue at somaxconn (4096 by default since Linux 5.4, 128 before), set per
  # network namespace: read it where NGINX runs (for a container, inside it)
  sysctl net.core.somaxconn
  # Only if it printed less than 4096 (undo: remove the file and write the printed value back):
  sysctl -w net.core.somaxconn=4096
  echo 'net.core.somaxconn=4096' >/etc/sysctl.d/99-nginx-somaxconn.conf
  ```

  ```nginx
  # On ONE listen directive per address:port; a second one fails `nginx -t`
  server {
      listen 443 ssl backlog=4096;
  }
  ```

  ```bash
  # After the sysctl. A reload calls listen() again only if the backlog= value changed: check Send-Q
  nginx -t && nginx -s reload
  ss -tln 'sport = :443'
  ```

  No connection is dropped. Undo: take `backlog=` out and reload. A longer queue absorbs bursts only: if `Recv-Q` stays high, the workers are too slow to accept (file limit, CPU, blocking disk I/O) and that is the cause to fix.

  **Verification:** `Send-Q` shows the new size, and `TcpExtListenOverflows` (Step 9) stops increasing under the same load.

### Cause Z: Unidentified

**Statement:** Diagnostic steps confirmed elevated latency through NGINX but did not match the indicators for Causes A through I.

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the proxy owner / platform on-call.

  ```bash
  # Snapshot active config, recent error log, connection state, and the slow requests
  nginx -T > /tmp/nginx-conf.dump 2>&1
  tail -n 1000 /var/log/nginx/error.log > /tmp/nginx-error.tail
  ss -tnp state established | head -100 > /tmp/nginx-ss.snap
  tail -n 5000 /var/log/nginx/access.log | awk '/rt=[5-9]\.|rt=[0-9][0-9]+\./' > /tmp/nginx-slow.access
  ```

  **Risk:** The commands only read, but a full configuration dump can expose sensitive values, so keep it out of public tickets. Enabling `error_log ... debug;` on a busy proxy fills disk rapidly; prefer `error_log memory:32m debug;` (a memory ring buffer) on hot hosts; either needs a binary built `--with-debug` (`nginx -V 2>&1 | grep -- '--with-debug'`). **Duration:** Minutes — collect, hand off, then revert any temporary debug logging. **Verification:** Package the captured artefacts plus the Step 3 timing summary and escalate with the affected route, latency window, and upstream identifier; hand-off acknowledged and an incident ticket opened with a follow-up owner assigned.

## Prevention

- Standardise the access-log format on `rt=$request_time uct=$upstream_connect_time uht=$upstream_header_time urt=$upstream_response_time ua=$upstream_addr` (on NGINX Plus also `uqt=$upstream_queue_time`; NGINX Open Source rejects that variable) so every incident starts with usable timing data.
- On NGINX before 1.29.7, set `keepalive 32;` in every `upstream` block and `proxy_http_version 1.1;` with `proxy_set_header Connection "";` in the proxying location; from 1.29.7 on it is the default.
- Set `worker_processes auto;`, `worker_rlimit_nofile` to at least `2 * worker_connections`, and pin `LimitNOFILE` in the systemd unit drop-in so file-descriptor exhaustion cannot re-emerge after restart.
- Tune the listen queue: `backlog=4096` on one `listen` directive per address:port (default 511 on Linux) and `net.core.somaxconn` at least as high (it caps the backlog; do not lower a larger current value). Alert when `TcpExtListenOverflows` keeps increasing.
- Size `proxy_buffers` against the 95th-percentile response payload for each location; set `proxy_max_temp_file_size 0` on low-latency APIs to forbid disk spill (apply backpressure to upstream instead).
- Keep TLS session resumption on: `ssl_session_cache shared:SSL:50m; ssl_session_timeout 1h;`. With a shared cache, NGINX 1.23.2+ also rotates the ticket keys itself unless `ssl_session_ticket_key` is set.
- Use buffered access logs (`buffer=64k flush=5s`) on production proxies and place `/var/log/nginx/` on a dedicated volume with monitored `%util`/`await`.
- Page on p95 latency against a recorded baseline over 10 minutes, from a histogram of `$request_time` and one of `$upstream_response_time` per upstream derived from the access log.
- Measure connection set-up from outside as well (a synthetic probe's connect and TLS times): accept-queue waits, dropped `SYN`s and handshakes never show in `$request_time`.
- Warn when `nf_conntrack_count` passes 80% of `nf_conntrack_max` and page at 95% (rules of thumb).
- On NGINX Plus, give every `upstream` with `max_conns` a `queue` with a short `timeout`; on NGINX Open Source a group at `max_conns` answers 502, so size the cap with headroom.
- Add `health_check` (NGINX Plus) or Kubernetes readiness probes on every upstream so unhealthy backends are pulled out of rotation.
- Validate every config change with `nginx -t` in CI and roll out via a canary host or canary deployment: config that passes `nginx -t` can still degrade p95 (e.g., buffer sizing).

## Sources

- [NGINX — ngx_http_proxy_module reference](https://nginx.org/en/docs/http/ngx_http_proxy_module.html) — Priority 1. Buffering and temp-file directives, `proxy_read_timeout`, `proxy_next_upstream`, `proxy_http_version`, inheritance of `proxy_set_header`.
- [NGINX — ngx_http_upstream_module reference](https://nginx.org/en/docs/http/ngx_http_upstream_module.html) — Priority 1. `keepalive` (default `32 local` since 1.29.7), `keepalive_requests`, `keepalive_timeout`, `server max_conns`, `zone`, `queue` (commercial subscription) and the `$upstream_*_time` variables.
- [NGINX — core functionality](https://nginx.org/en/docs/ngx_core_module.html) — Priority 1. `worker_connections`, `worker_rlimit_nofile`, `accept_mutex`, `accept_mutex_delay`, `error_log` levels and their default.
- [NGINX — ngx_http_core_module reference](https://nginx.org/en/docs/http/ngx_http_core_module.html) — Priority 1. `listen ... backlog=` (default 511 on Linux, once per address:port).
- [NGINX — ngx_http_log_module reference](https://nginx.org/en/docs/http/ngx_http_log_module.html) — Priority 1. `access_log`, `buffer`, `flush`, `$request_time`.
- [NGINX — ngx_http_stub_status_module reference](https://nginx.org/en/docs/http/ngx_http_stub_status_module.html) — Priority 1. The counters' meanings.
- [NGINX — ngx_http_ssl_module reference](https://nginx.org/en/docs/http/ngx_http_ssl_module.html) — Priority 1. `ssl_session_cache`, `ssl_session_timeout`, `ssl_session_tickets` and their defaults; ticket key rotation.
- [NGINX source — ngx_event_accept.c](https://raw.githubusercontent.com/nginx/nginx/master/src/event/ngx_event_accept.c), [ngx_connection.c](https://raw.githubusercontent.com/nginx/nginx/master/src/core/ngx_connection.c) and [ngx_http_upstream.c](https://raw.githubusercontent.com/nginx/nginx/master/src/http/ngx_http_upstream.c) — Priority 1. Behaviour at the file and connection limits; the upstream timers and variables.
- [NGINX Plus Admin Guide — HTTP load balancing](https://docs.f5.com/nginx/admin-guide/load-balancer/http-load-balancer/) — Priority 1. `max_conns` with `queue`.
- [NGINX Admin Guide — Debugging](https://docs.f5.com/nginx/admin-guide/monitoring/debugging/) — Priority 1. Debug log, memory buffer.
- [curl — write-out variables](https://curl.se/docs/manpage.html) — Priority 1. `num_connects`, `time_*`.
- [OpenSSL — s_client](https://docs.openssl.org/3.0/man1/openssl-s_client/) — Priority 1. `-reconnect`, `-sess_out`, `-sess_in`.
- [Linux kernel — IP sysctls](https://docs.kernel.org/networking/ip-sysctl.html) — Priority 1. `somaxconn` and its defaults, the initial `SYN` retransmission timeout.
- [Linux kernel — SNMP counters](https://docs.kernel.org/networking/snmp_counter.html) — Priority 1. `TcpExtListenOverflows`, `TcpExtListenDrops`.
- [Linux kernel — nf_conntrack sysctls](https://docs.kernel.org/networking/nf_conntrack-sysctl.html) — Priority 1. `nf_conntrack_max`, `nf_conntrack_buckets`, the TCP timeouts.
