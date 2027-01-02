---
id: "haproxy-503-no-server"
title: "HAProxy 503 Service Unavailable: No backend server available"
domain: networking
service: haproxy
symptom_class: [service_unavailable, connection_refused]
severity: high
scope: global
version: "1.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [http-503, no-server-available, health-check, maxconn-queue, timeout-connect]
difficulty: intermediate
---

## Symptom Recognition

- HTTP response: `HTTP/1.1 503 Service Unavailable`
- Default HAProxy error body: `503 Service Unavailable` / `No server is available to handle this request.`
- haproxy log termination state codes seen on the failing requests:
  - `SC` — the server, or equipment between it and HAProxy, refused the TCP connection. With the server name `<NOSRV>` no server was reached at all.
  - `sC` — `timeout connect` expired before the connection to the server completed.
  - `sQ` — the request spent too long in the queue and was expired (`timeout queue`).
  - Not this runbook: `sH` is `timeout server` expiring before the response headers; HAProxy answers that with 504, not 503.
- `show stat` reports backend servers with status `DOWN`, `MAINT`, or `NOLB`; backend `status` column is `DOWN`.
- Health-check alert lines such as: `Server be_app/srv1 is DOWN, reason: Layer4 connection problem` or `Layer7 wrong status, code: 503`.
- Stats page / metrics: backend `qcur` (queued requests) rising; server `scur` pinned at `slim` (server `maxconn`).

## Applicability

- HAProxy 2.0+ (community `docs.haproxy.org`) and HAProxy Enterprise; log/state semantics identical.
- Requires read access to the haproxy log destination (syslog target, e.g. `/var/log/haproxy.log`).
- Requires access to the Runtime API stats socket (`stats socket /run/haproxy/admin.sock`) and `socat` installed. The `show` commands work at any level; `set server`, `set maxconn server` and `disable health` need the socket configured with `level admin`.
- Requires permission to read `haproxy.cfg`, to check it (`haproxy -c -f /etc/haproxy/haproxy.cfg`) and to reload haproxy (`systemctl reload haproxy`).

## Diagnostic Steps

### Step 1: Confirm the 503 and capture the termination state from the access log

```bash
grep -E ' 503 | (SC|sC|sQ)[A-Z-]{2} ' /var/log/haproxy.log | tail -n 20
```

Expected output: log lines whose status field is `503` and whose 4-char termination state begins with `SC`, `sC`, or `sQ`, e.g. `... be_app/<NOSRV> 0/-1/-1/-1/0 503 212 - - SC-- 5/5/0/0/3 0/0 ...` (a literal `<NOSRV>` server name means no server was selected).

### Step 2: List backend/server health status via the Runtime API

```bash
echo "show stat" | socat stdio unix-connect:/run/haproxy/admin.sock | \
  awk -F, '{print $1","$2","$18","$5","$6","$7","$3}'
```

Expected output: CSV with `# pxname,svname,status,scur,smax,slim,qcur`. Healthy servers show `status=UP`; an outage shows backend rows and servers with `status` of `DOWN`, `MAINT`, `DRAIN`, or `NOLB`.

### Step 3: Dump full server operational and admin state

```bash
echo "show servers state" | socat stdio unix-connect:/run/haproxy/admin.sock
```

Expected output: one line per server. Field `srv_op_state` (column 6): `0`=stopped (down), `1`=starting (up but throttled), `2`=running (fully up), `3`=stopping (up but soft-stopping). Field `srv_admin_state` (column 7) is a mask printed in decimal: `0`=ready, `1`=forced maintenance, `2`=maintenance inherited from a tracked server, `4`=the configuration has `disabled` on the server (set together with `1`, so such a server shows `5`; `4` alone, once the server was enabled at runtime, is a server in service), `8`=forced drain, `16`=drain inherited from a tracked server, `32`=maintenance because the server's address did not resolve. A backend with every server at `srv_op_state=0` cannot serve requests.

### Step 4: Inspect the active config for health-check, maxconn, and timeout settings

```bash
haproxy -c -f /etc/haproxy/haproxy.cfg && \
  grep -nE 'maxconn|timeout (connect|queue|server)|option httpchk|server .* check|inter |rise |fall ' /etc/haproxy/haproxy.cfg
```

Expected output: the check exits 0 and prints no error (older versions also print `Configuration file is valid`; current ones print it only with `-V`), followed by the effective `maxconn`, `timeout connect|queue|server`, `option httpchk`, and per-server `check inter <ms> rise <n> fall <n>` directives.

### Step 5: Reproduce the health check from the HAProxy host

```bash
curl -sS -o /dev/null -w 'http=%{http_code} connect=%{time_connect}s total=%{time_total}s\n' \
  --max-time 5 http://<backend_ip>:<backend_port>/<check_uri>
```

Expected output: a 2xx/3xx `http=` and sub-second `connect=` if the backend is healthy; `connect` timeout, refused connection, or a 5xx `http=` reproduces the reason HAProxy marks the server DOWN.

## Causes

### Cause A: Backend servers failing health checks and marked DOWN
**Statement:** The backend application or its health-check endpoint is unhealthy (not listening, returning a non-expected status, or unreachable on the network), so HAProxy fails the configured `check` and marks every server DOWN, leaving no server to route to.
**Chain:**
- root: backend health-check endpoint fails (connection refused or non-2xx response)
- s1: HAProxy records `fall` consecutive failed checks and sets the server `srv_op_state` to DOWN
- s2: all servers in the backend are DOWN, so request selection finds no usable server (`<NOSRV>`)
- D: client receives 503 Service Unavailable
**Indicators:**
- root: [Step 5] direct probe to the backend returns refused/timeout/non-2xx
- s1: [Step 2] `show stat` shows server `status` `DOWN`
- s2: [Step 1] access log shows `SC--` with server name `<NOSRV>`
- D: [Symptom] response is `503 Service Unavailable`
**Interventions:**
- **remediation** (root): restore the backend so that the health-check URI returns the expected status. The application's owner decides the repair or restart (a restart ends the requests that instance is serving); this runbook gives no command for it. **Verification:** Re-run Step 2; the server `status` is `UP` and Step 1 shows new requests logging `200 ... ----` instead of `SC--`.
- **defensive_fix** (s1): make the check test real readiness with an explicit health URI and expected status. `inter 2s fall 3 rise 2` are HAProxy's defaults.

  ```haproxy
  backend be_app
      option httpchk GET /healthz
      http-check expect status 200
      default-server check inter 2s fall 3 rise 2
      server srv1 10.0.0.11:8080 check
  ```

  **Verification:** Reload haproxy, then Step 4 shows the new `option httpchk`/`http-check expect`; Step 2 shows the server returning to `UP` within `inter * rise`.
- **mitigation** (s2): only when Step 5 against one server returns the expected status (the application answers; the check is what fails, e.g. a wrong check URI): stop that server's health check, then set its health up (stopping the check alone leaves a `DOWN` server down). The first command shows it first: its status must be `DOWN`, not `MAINT`.

  ```bash
  echo "show stat" | socat stdio unix-connect:/run/haproxy/admin.sock | awk -F, '$1=="be_app" && $2=="srv1" {print $1","$2","$18","$37}'
  echo "disable health be_app/srv1" | socat stdio unix-connect:/run/haproxy/admin.sock
  echo "set server be_app/srv1 health up" | socat stdio unix-connect:/run/haproxy/admin.sock
  ```

  **Risk:** the server stays UP whatever happens to it and takes the backend's traffic; do not run this if Step 5 fails for it. The service's owner decides. **Undo:** `enable health be_app/srv1` the same way; a server that still fails its checks then goes `DOWN` again. **Duration:** until the check or the backend is fixed. **Verification:** Step 2 shows `srv1` as `no check`; Step 1 shows requests reaching `srv1` with 2xx instead of `<NOSRV>`/`SC--`.

### Cause B: Server maxconn reached and the queue overflowed (timeout queue)
**Statement:** Per-server `maxconn` is set too low for the offered load, so new requests queue at the backend and exceed `timeout queue` before a connection slot frees, causing HAProxy to abort them with a 503.
**Chain:**
- root: per-server `maxconn` is smaller than sustained concurrent demand
- s1: server connection slots saturate (`scur` == `slim`) and excess requests enter the backend queue
- s2: queued requests wait longer than `timeout queue` and are dequeued as failures
- D: client receives 503 Service Unavailable
**Indicators:**
- root: [Step 4] config sets a per-`server`/`default-server` `maxconn` (without one there is no queue), and the servers answer at normal speed while `scur` sits at `slim`; if they are slow or saturated, the limit is doing its job and the backend is what to fix
- s1: [Step 2] `scur` equals `slim` and `qcur` is non-zero
- s2: [Step 1] access log shows `sQ--` termination state
- D: [Symptom] response is `503 Service Unavailable`
**Interventions:**
- **remediation** (root): raise per-server `maxconn` to what the servers were measured to carry, no further: the limit keeps a fragile server from going down under load. If the servers are the bottleneck, add servers instead. The values are examples.

  ```haproxy
  backend be_app
      server srv1 10.0.0.11:8080 check maxconn 200
      server srv2 10.0.0.12:8080 check maxconn 200
  ```

  **Verification:** Reload haproxy; under load Step 2 shows `scur` below `slim` and `qcur` returning to 0, and Step 1 no longer logs `sQ--`.
- **defensive_fix** (s2): set `timeout queue` explicitly so brief bursts drain instead of 503-ing, while keeping it bounded so callers are not held indefinitely. When it is not set, HAProxy uses the value of `timeout connect`.

  ```haproxy
  defaults
      timeout queue 10s
  ```

  **Verification:** Step 4 shows the new `timeout queue`; during a burst, queued requests complete with 2xx instead of `sQ--` 503s.
- **mitigation** (s1): raise one server's connection limit through the Runtime API, without a reload. The first command shows that server's queue, sessions and current limit (`qcur,scur,slim`); write the `slim` value down, it is the undo.

  ```bash
  echo "show stat" | socat stdio unix-connect:/run/haproxy/admin.sock | awk -F, '$1=="be_app" && $2=="srv1" {print $1","$2","$3","$5","$7}'
  echo "set maxconn server be_app/srv1 200" | socat stdio unix-connect:/run/haproxy/admin.sock
  ```

  **Risk:** more concurrent requests reach a server that may be at its limit; it can slow down or fail, and users then get timeouts (`sH`, 504). Run it only where the backend has spare capacity; the service's owner decides. `200` is an example. **Undo:** the same command with the `slim` noted before. **Duration:** until the next reload (the runtime change is not persisted). **Verification:** Step 2 shows `slim` increased and `qcur` draining toward 0.

### Cause C: timeout connect too short for backend latency
**Statement:** `timeout connect` is shorter than the time the backend needs to accept a TCP connection under current network/load conditions, so HAProxy gives up establishing the connection and returns a 503.
**Chain:**
- root: `timeout connect` is set below actual backend connect latency
- s1: HAProxy abandons the connection attempt before the backend accepts it
- s2: with `retries` exhausted, no server connection can be established for the request
- D: client receives 503 Service Unavailable
**Indicators:**
- root: [Step 4] config shows a very small `timeout connect`
- s1: [Step 1] access log shows `sC--` with a real server name (not `<NOSRV>`), while [Step 2] shows that server `UP`
- s2: [Step 5] direct probe shows `connect=` time exceeding the configured `timeout connect`
- D: [Symptom] response is `503 Service Unavailable`
**Interventions:**
- **remediation** (root): set `timeout connect` above the observed backend connect latency. On a LAN a connection takes a few milliseconds, and the manual advises a value slightly above a multiple of 3 seconds (4 or 5 seconds) so that a lost TCP packet is covered. A connect time far above that is a network or backend fault to fix, not a timeout to raise.

  ```haproxy
  defaults
      timeout connect 5s
  ```

  **Verification:** Reload haproxy; Step 4 shows the new `timeout connect`, and Step 1 no longer logs `sC--` for the backend under the same load.
- **mitigation** (s1): HAProxy already retries a failed connection attempt on the same server (`retries`; `retry-on conn-failure` is the default). When only some servers are slow to accept, let the retries move to another server:

  ```haproxy
  backend be_app
      option redispatch 1
  ```

  **Risk:** a redispatched request goes to another server than the one its cookie or hash names, so persistence is broken for it; on a backend whose servers hold per-user state, its owner decides. It does not help when every server is slow to accept. **Undo:** remove the line and reload. **Duration:** can stay as a standing setting where persistence does not matter. **Verification:** after a reload, Step 1 shows requests that failed on one server answered by another with 2xx instead of `sC--` 503s.

### Cause D: All servers administratively disabled (MAINT/DRAIN)
**Statement:** Every server in the backend is in a forced maintenance or drain administrative state (left over from a deploy, a `disable server` Runtime API call, or a `server ... disabled` directive), so no server is eligible even though the application is healthy.
**Chain:**
- root: all backend servers carry a forced admin state (FMAINT or FDRAIN)
- s1: HAProxy excludes every server from load-balancing selection
- s2: request selection finds no eligible server in the backend
- D: client receives 503 Service Unavailable
**Indicators:**
- root: [Step 3] `show servers state` shows on every server a `srv_admin_state` with bit `1` (forced maintenance; `5` with `disabled` in the configuration) or `8` (forced drain); `4` alone is a server in service. Bit `32` (`MAINT (resolution)` in Step 2) is a DNS failure and bit `2` or `16` follows a tracked server: neither is this cause
- s1: [Step 2] `show stat` shows server `status` `MAINT` or `DRAIN`
- s2: [Step 1] access log shows `SC--` with `<NOSRV>` despite the app being reachable in Step 5
- D: [Symptom] response is `503 Service Unavailable`
**Interventions:**
- **remediation** (root): put the servers back into normal mode, one by one. A server is in maintenance or drain because a person or a deploy put it there: find out who and why first (a half-finished deploy, a host under repair), and let the service's owner decide. The first command lists the backend's servers with their state; the second changes only the server it names and needs a stats socket at `level admin`.

  ```bash
  echo "show servers state be_app" | socat stdio unix-connect:/run/haproxy/admin.sock
  echo "set server be_app/srv1 state ready" | socat stdio unix-connect:/run/haproxy/admin.sock
  ```

  **Risk:** live traffic goes at once to a server that may not be ready for it. **Undo:** `set server be_app/srv1 state maint` (or `state drain`), the value Step 3 showed before. Also remove a stray `disabled` keyword from the server line in the config, or the next reload puts the server back into maintenance. **Verification:** Re-run Step 2; server `status` is `UP` (not `MAINT`/`DRAIN`) and Step 1 shows traffic routing to the server.
- **defensive_fix** (s1): make the state a reload starts with a deliberate one. Without a state file a reload returns every server to what the config says; with one, HAProxy applies the saved state at startup, maintenance and drain included. HAProxy does not write the file: the reload procedure must save it each time, just before reloading, and a file saved while servers were in maintenance keeps them there.

  ```haproxy
  global
      server-state-file /run/haproxy/state-global
  defaults
      load-server-state-from-file global
  ```

  **Verification:** Save state with `echo "show servers state" | socat stdio unix-connect:/run/haproxy/admin.sock > /run/haproxy/state-global`, reload, then Step 3 shows the intended `srv_admin_state` preserved.

### Cause Z: Unidentified
**Statement:** HAProxy returns 503 and the diagnostic steps show neither servers down on health checks, nor a full queue, nor connect timeouts, nor servers in maintenance or drain; the root cause is not yet identified and must be escalated with a full snapshot.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a complete diagnostic snapshot (config, runtime state, recent 503 log slice) and escalate to the HAProxy/SRE on-call.

  ```bash
  umask 077; ts=$(date +%s); d=/tmp/haproxy-503-$ts; mkdir "$d" && {
  cp /etc/haproxy/haproxy.cfg "$d/"
  for c in "show info" "show stat" "show servers state" "show errors"; do \
    echo "== $c =="; echo "$c" | socat stdio unix-connect:/run/haproxy/admin.sock; \
  done > "$d/runtime.txt" 2>&1
  grep -E ' 503 | (SC|sC|sQ)[A-Z-]{2} ' /var/log/haproxy.log | tail -n 200 > "$d/503.log"
  tar czf "$d.tgz" -C /tmp "haproxy-503-$ts"; echo "snapshot: $d.tgz"; }
  ```

  **Risk:** the snapshot holds the whole `haproxy.cfg`, with any `stats auth` and `userlist` passwords in it, and `show errors` holds captured requests with their headers (cookies, tokens); the files are readable by your user only. Remove those before the archive leaves the host, and delete `$d` and `$d.tgz` when the ticket has it. **Duration:** one-shot capture. **Verification:** `$d.tgz` exists and contains `haproxy.cfg`, `runtime.txt`, and `503.log`; attach it to the escalation ticket.

## Prevention

- Always define an explicit health check that matches real readiness: `option httpchk GET /healthz` + `http-check expect status 200`, with `check inter 2s fall 3 rise 2` so a single blip does not down the pool but a real outage is caught fast.
- Size per-server `maxconn` from measured backend capacity and set a bounded `timeout queue` (e.g. 10s) so bursts queue briefly instead of 503-ing.
- Set `timeout connect` explicitly (4 or 5 seconds covers a lost TCP packet) and leave `retry-on` at its default, `conn-failure`: any other value replays requests, which the manual calls very dangerous unless the application is protected against replays.
- Alert on backend health, not just on 503 rate: page when `show stat` reports backend `status=DOWN` or active servers `< 1`, and when `qcur > 0` is sustained or `scur` reaches `slim`.
- If reloads must keep runtime state, use a `server-state-file` with `load-server-state-from-file global` and save `show servers state` into it before every reload. Remember that it keeps MAINT and DRAIN too: check for servers left in maintenance after each deploy.

## Sources

- [Haproxy configuration manual](https://www.haproxy.com/documentation/haproxy-configuration-manual/latest/) — directive syntax for `maxconn`, `timeout connect|server|queue`, `option httpchk`, `check`/`inter`/`rise`/`fall`, and the section 8.5 "Session state at disconnection" termination-state model.
- [docs.haproxy.org](https://docs.haproxy.org/) — canonical community Configuration Manual; termination state first/second-character semantics (S/P/R, C/Q/H) and health-check parameters.
- [HAProxy Management Guide](https://docs.haproxy.org/3.0/management.html) — Runtime API commands (`show stat`, `show servers state`, `set server ... state`, `set server ... health`, `set maxconn server`, `disable health` / `enable health`), the CSV column order of `show stat`, and the `-c` / `-V` command-line options.
- [Show servers state](https://www.haproxy.com/documentation/haproxy-runtime-api/reference/show-servers-state/) — `show servers state` purpose and exact `socat stdio unix-connect:<sock>` invocation; server IP/weight/drain/maint state preservation.
- [Show stat](https://www.haproxy.com/documentation/haproxy-runtime-api/reference/show-stat/) — `show stat` invocation and CSV column meanings (`scur`, `smax`, `slim`, `qcur`, `status`) and filtering by server state (up/no-maint).
