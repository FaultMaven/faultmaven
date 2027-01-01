---
id: "golang-goroutine-leak"
title: "Go goroutine and memory leaks: pprof and runtime diagnosis"
domain: application
service: golang
symptom_class: [oom, latency]
severity: high
scope: global
version: "1.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [goroutine-leak, pprof, heap-profile, oom, blocked-channel]
difficulty: advanced
---

## Symptom Recognition

- Process RSS grows monotonically and never returns to baseline after load subsides; eventually `fatal error: runtime: out of memory` or OOM-killed by the kernel/cgroup (`dmesg` shows `Killed process ... (<binary>) total-vm ... anon-rss`).
- `/debug/pprof/goroutine?debug=1` header `goroutine profile: total N` keeps climbing across scrapes and never plateaus.
- `GODEBUG=gctrace=1` lines show the live-heap term (`#->#-># MB`) trending up each GC, e.g. `gc 412 @980s 3%: ... 1801->1810->1805 MB, ...`.
- Request latency (p99) rises as GC works harder against a growing live set; GC CPU percentage in gctrace climbs.
- Expvar/Prometheus gauge for `runtime.NumGoroutine()` shows an upward ramp with no decay.

## Applicability

- Go 1.21+ services that import `net/http/pprof` (or register `runtime/pprof` profiles) and serve them on a debug HTTP listener.
- Required access: the pprof endpoint (commonly `localhost:6060`), shell access to run `go tool pprof` / `go tool trace`, and permission to read kernel logs (`dmesg`) or container OOM events.
- The pprof handlers ask for no login. Whoever reaches them can read the process's stacks, function names and command line (`/debug/pprof/cmdline`, with any secret passed as a flag) and can slow or pause the process. Read them over loopback, as every command below does. Binding the listener to another address is a decision for the service's security owner, and this runbook gives no command for it.
- Tools: the Go toolchain (`go tool pprof`, `go tool trace`), `curl`, `graphviz` (for `-svg`/`web` output).
- Assumes the binary was built with symbols (default) so pprof can resolve stack frames.

## Diagnostic Steps

### Step 1: Confirm goroutine count is growing
Scrape the goroutine profile header twice with a delay and compare totals.

```bash
curl -s "http://localhost:6060/debug/pprof/goroutine?debug=1" | head -1
sleep 60
curl -s "http://localhost:6060/debug/pprof/goroutine?debug=1" | head -1
```

Expected output: two lines like `goroutine profile: total 5821` and `goroutine profile: total 6240` (a healthy service holds roughly steady; a rising total indicates leaking goroutines). Without `head -1` the output lists the program's stacks: treat it as internal data.

### Step 2: Group leaked goroutines by their blocking call site
Aggregate goroutine stacks to find the dominant blocked location.

```bash
go tool pprof -top -cum -lines "http://localhost:6060/debug/pprof/goroutine"
```

Expected output: a list ranked by `cum`, the number of goroutines with that frame anywhere in their stack. `runtime.gopark` is near the top in every service, because every parked goroutine is in it. What matters is which application, `net/http` or `database/sql` line below it holds the bulk of the goroutines. The profile names the program's functions and source files: treat it as internal data.

### Step 3: Read full stacks and wait state of blocked goroutines
Dump human-readable stacks with the wait reason and how long each goroutine has been blocked. `debug=2` stops the world while every stack is formatted (the pause grows with the goroutine count) and the dump is cut off at 64 MB: with a very large `total` in Step 1, rely on Step 2 and take this dump once.

```bash
curl -s "http://localhost:6060/debug/pprof/goroutine?debug=2" | grep -A1 -E "^goroutine [0-9]+ \[(chan receive|chan send|select|semacquire|IO wait|sync\.)" | head -40
```

Expected output: blocks like `goroutine 4827 [chan receive, 32 minutes]:` followed by the innermost frame outside the runtime: the application's own function for a channel wait, a library frame such as `net/http.(*persistConn).roundTrip` for an HTTP call. Long waits alone are normal for idle workers; many goroutines with the same frame, and more of them each time, are the leak. The dump shows the program's stacks and raw argument words: treat it as internal data.

### Step 4: Identify what holds the live heap
Collect a heap profile (live, in-use bytes) and rank allocation sites. `gc=1` runs a full garbage collection first, which costs CPU and can slow the process.

```bash
go tool pprof -inuse_space -top "http://localhost:6060/debug/pprof/heap?gc=1"
```

Expected output: a `flat/cum` table sorted by in-use bytes; a single allocation site (often a map/slice append or a cache `Set`) dominating `inuse_space` points at retained memory. The profile holds function names and sizes, not the values stored: treat it as internal data.

### Step 5: Confirm heap is retained across GC (true leak vs. churn)
Compare the live heap after a GC at two moments. Without a restart, read it from the heap endpoint (`gc=1` runs a collection first, so `HeapAlloc` is what survived it); run it twice, some minutes apart: a `HeapAlloc` that is higher each time is the same finding as a rising live term. The gctrace lines exist only if the process was started with `GODEBUG=gctrace=1` (a restart, which resets the leak and is the service owner's decision); they go to its standard error, so read them from the service's log.

```bash
curl -s "http://localhost:6060/debug/pprof/heap?gc=1&debug=1" | grep -E "^# (HeapAlloc|HeapInuse|NumGC) ="
# if the service already runs with GODEBUG=gctrace=1, from its stderr log:
grep -oE "[0-9]+->[0-9]+->[0-9]+ MB" <service-stderr-log> | tail -5
```

Expected output: `# HeapAlloc = <bytes>`, or from gctrace the third number in `start->end->live MB` (the live set), increasing from one reading to the next (e.g. `... 1805 MB` then `... 1860 MB`); a flat value means the growth is transient allocation, not a leak.

## Causes

### Cause A: Goroutines blocked forever on an unbuffered/unread channel
**Statement:** Producer goroutines send on (or receive from) a channel whose counterpart never runs — the receiver returned early or was never started — so each goroutine parks permanently and its captured stack/closure memory is never freed.
**Chain:**
- root: a channel operation has no live counterpart (send with no receiver, or receive with no sender/close)
- s1: each affected goroutine parks in `chanrecv`/`chansend` (or `selectgo`, for a `select` over channels) and is never rescheduled
- s2: parked goroutines and everything their stacks/closures reference are pinned, so live heap and goroutine count grow with traffic
- D: RSS climbs until OOM and p99 latency rises (Symptom Recognition)
**Indicators:**
- root: [Step 3] stacks read `[chan receive, ...]`, `[chan send, ...]` or, for a `select` over channels, `[select, ...]`, with multi-minute durations, and the first frame under the header is the same application function each time, not `net/http.(*persistConn).roundTrip` or `database/sql.(*DB).conn` (those are Cause B)
- s1: [Step 2] one application line that waits on a channel (through `runtime.chanrecv`, `runtime.chansend` or `runtime.selectgo`) dominates the aggregated goroutine profile
- s2: [Step 1] goroutine `total` rises across the two scrapes
**Interventions:**
- **remediation** (root): Make the channel's lifecycle complete — buffer it adequately, guarantee a receiver, or have the producer honor a cancellation channel so the send/receive can never block forever.

  ```go
  // Producer obeys cancellation instead of blocking forever on send:
  select {
  case ch <- v:
  case <-ctx.Done():
      return ctx.Err()
  }
  ```
  **Verification:** Re-run Step 1; the goroutine `total` plateaus, and Step 3 no longer shows long-duration `chan receive`/`chan send`/`select` waits at that frame.
- **defensive_fix** (s1): Give every long-lived goroutine a `context.Context` with a deadline or cancel, and have each blocking channel operation `select` on `ctx.Done()` as in the remediation above; a context the goroutine never reads unblocks nothing.

  ```go
  ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
  defer cancel()
  ```
  **Verification:** Trigger the missing-counterpart condition under test; goroutines exit within the timeout and `runtime.NumGoroutine()` returns to baseline.

### Cause B: HTTP/RPC requests issued without a timeout or context cancellation
**Statement:** Outbound calls (HTTP, RPC or database) are made with no client timeout and no cancellable context, so when a dependency stalls each calling goroutine waits for a reply indefinitely and stuck goroutines accumulate, at least one per stalled call.
**Chain:**
- root: a call is made with no timeout and no cancellable context (e.g. `&http.Client{}` with zero `Timeout`)
- s1: when the peer hangs, the caller waits for its answer and never returns
- s2: under sustained traffic, blocked goroutines and their request buffers pile up, inflating goroutine count and heap
- D: RSS climbs until OOM and p99 latency rises (Symptom Recognition)
**Indicators:**
- root: [Step 2] the profile concentrates in `net/http.(*persistConn).roundTrip` (HTTP/2: `(*http2ClientConn).RoundTrip` or `roundTrip`) or `database/sql.(*DB).conn` (waiting for a pooled connection)
- s1: [Step 3] those callers read `[select, ...]` with growing durations (a database query already sent may read `[IO wait, ...]` in its driver). `[IO wait, ...]` under `persistConn.readLoop` alone can be an idle keep-alive connection; `[select, ...]` directly in application code is Cause A
- s2: [Step 1] goroutine `total` climbs in step with request rate
**Interventions:**
- **remediation** (root): Set a client timeout and pass a request-scoped context to every outbound call (`QueryContext` for `database/sql`).

  ```go
  client := &http.Client{Timeout: 5 * time.Second}
  req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
  if err != nil { return err }
  resp, err := client.Do(req)
  if err != nil { return err }
  defer resp.Body.Close()
  ```
  **Verification:** Under a slow or blackholed dependency, Step 1's `total` stays flat.
- **mitigation** (s2): Restart the process: while the peer hangs, nothing else frees the goroutines already stuck. Save Step 3's output first.

  ```bash
  kubectl get deployment/<app> -n <namespace> -o wide   # what will be restarted
  kubectl rollout restart deployment/<app> -n <namespace>
  ```
  **Risk:** Replaces every pod; drops requests in flight and in-memory state. The service's owner or on-call decides. **Duration:** The count climbs again while the dependency hangs. **Verification:** Step 1 is back at baseline.
- **mitigation** (s1): Until every call is fixed, ship one bound, set in `main` before the first request. It binds every client with no `Transport` of its own: `&http.Client{}`, `http.Get`, libraries.

  ```go
  if t, ok := http.DefaultTransport.(*http.Transport); ok {
      t.ResponseHeaderTimeout = 10 * time.Second // example: above your slowest valid reply
  }
  ```
  **Risk:** Replies whose headers take longer (long polls too) fail with `timeout awaiting response headers`. Not covered: a body that stalls, custom transports, `database/sql`. **Duration:** Until the remediation ships. **Verification:** Step 3 shows no `roundTrip` wait above the bound.

### Cause C: Unbounded in-memory cache or map that is only ever written
**Statement:** A package-level map or cache is populated on every request/key but has no eviction, TTL, or size cap, so live entries accumulate forever and dominate the heap independent of goroutine count.
**Chain:**
- root: a long-lived map/cache grows without any eviction or size bound
- s1: every distinct key adds a permanently-retained entry the GC cannot reclaim (still reachable)
- s2: `inuse_space` for that allocation site grows linearly with unique keys/traffic
- D: live heap climbs until OOM and GC pressure raises p99 latency (Symptom Recognition)
**Indicators:**
- root: [Step 4] one allocation site (the map insert / cache `Set`) dominates `inuse_space` in the heap top
- s1: [Step 5] `HeapAlloc` after a GC (or the live-heap term in gctrace) rises from one reading to the next while goroutine count stays flat
- s2: [Step 1] goroutine `total` is roughly stable (distinguishes this from a goroutine leak)
**Interventions:**
- **remediation** (root): Bound the cache — add an LRU with a max size or a per-entry TTL so retained memory is capped regardless of key cardinality.

  ```go
  // github.com/hashicorp/golang-lru/v2 (third-party); at the cap the least recently used entry is evicted:
  cache, err := lru.New[string, []byte](10_000) // hard cap on the number of entries, not on bytes
  if err != nil { return err }
  cache.Add(key, val)
  ```
  **Verification:** Re-run Step 4 after sustained traffic; the cache allocation site's `inuse_space` plateaus at the cap, and Step 5's `HeapAlloc` flattens.
- **mitigation** (s1): Restart the process on a rolling schedule to reclaim the unbounded heap before it reaches the OOM threshold. Save the profile of Step 4 first, and look at what the restart will hit: it replaces every pod of the Deployment. The owner of the service or its on-call decides.

  ```bash
  kubectl get deployment/<app> -n <namespace> -o wide
  kubectl rollout restart deployment/<app> -n <namespace>
  ```
  **Risk:** Drops in-flight work and only resets the clock; the cache starts empty, refills and grows again. **Duration:** One growth cycle (e.g. until next restart window). **Verification:** RSS drops to baseline post-restart; Step 4 in-use bytes reset, then resume climbing without the code fix.

### Cause Z: Unidentified
**Statement:** The goroutine/heap growth does not match any known leak signature above (channel block, call without a timeout, or unbounded cache), so the root cause is not yet identified and a full diagnostic snapshot is needed for SME review.
**Indicators:**
- [Default] None of the Cause A–C indicators match: no dominant blocking channel frame, no pile-up of calls waiting for a reply, and no single allocation site dominating `inuse_space`.
**Interventions:**
- **mitigation** (D): Capture a complete diagnostic bundle (full goroutine dump, heap profile, allocs profile, and an execution trace) and escalate to the service owner / Go SME.

  ```bash
  curl -s "http://localhost:6060/debug/pprof/goroutine?debug=2" > goroutine_full.txt
  curl -s "http://localhost:6060/debug/pprof/heap?gc=1"        > heap.pprof
  curl -s "http://localhost:6060/debug/pprof/allocs"           > allocs.pprof
  curl -s "http://localhost:6060/debug/pprof/trace?seconds=5"  > trace.out
  go tool trace trace.out  # inspect goroutine creation/blocking timeline
  ```
  **Risk:** The `debug=2` dump stops the world while it formats every goroutine's stack, so the pause grows with the goroutine count, and the dump is cut off at 64 MB; `gc=1` forces a full collection; the trace and the profiles cost CPU while they run. The files show the program's functions, stacks and argument words, and any log text the code writes into the trace: share them with the SME only, over an encrypted channel, and delete them after the analysis. None of it stops the leak; if OOM is imminent, the owner of the service decides on a restart after the bundle is taken. **Duration:** Until SME completes analysis. **Verification:** Bundle opens cleanly in `go tool pprof`/`go tool trace` and is handed to the SME with the Step 1–5 outputs.

## Prevention

- Add a `runtime.NumGoroutine()` gauge and a `HeapInuse` gauge (from `runtime.ReadMemStats(&m)`, which stops the world on each call: sample it at the scrape interval, not per request) to your metrics, with an alert on sustained upward slope (e.g. NumGoroutine up >20% over 30m with no traffic increase).
- Enforce a non-zero `Timeout` on every `http.Client` and require `http.NewRequestWithContext` / context-aware DB calls via lint rules; never construct `&http.Client{}` with a zero timeout.
- Bound every long-lived cache/map with an LRU size cap or TTL; ban package-level maps that are only ever written.
- Keep `net/http/pprof` on an internal-only listener so profiles are always one `go tool pprof` away in production. The import registers its handlers on `http.DefaultServeMux`: a public server that serves the default mux serves `/debug/pprof/` too, with no login, and shows stacks and the command line to anyone. Give the public server its own mux, or register the pprof handlers on a separate mux bound to loopback or an admin network.
- Run `GODEBUG=gctrace=1` in staging load tests and fail the test if the live-heap term grows monotonically under steady load.
- Add goroutine-leak detection to integration tests (snapshot `runtime.NumGoroutine()` before/after each test and assert it returns to baseline).

## Sources

- [Go Diagnostics](https://go.dev/doc/diagnostics) — profiling vs. tracing overview, heap profile semantics (`inuse_space`), `runtime.ReadMemStats` / `MemStats` fields (HeapAlloc, HeapInuse, HeapObjects, NumGC), `runtime.NumGoroutine()` for leak detection, and what `GODEBUG=gctrace=1` prints (the format of the line is in the `runtime` package documentation, https://pkg.go.dev/runtime).
- [net/http/pprof](https://pkg.go.dev/net/http/pprof) — exact pprof HTTP endpoints (`/debug/pprof/goroutine`, `/debug/pprof/heap`, `/debug/pprof/allocs`, `/debug/pprof/trace`, `/debug/pprof/cmdline`), handler registration (`import _ "net/http/pprof"`, `localhost:6060`), and the `debug=1`/`debug=2` and `gc=`/`seconds=` query parameters used in the diagnostic steps.
- [runtime/pprof](https://pkg.go.dev/runtime/pprof) — runtime/pprof goroutine and heap profile types; its `goroutineleak` profile (leaked goroutines) is an experiment from Go 1.26 and is not used by this runbook.
- [Profiling Go Programs](https://go.dev/blog/pprof) — `go tool pprof` `top`/`list` usage and heap profile interpretation referenced in Steps 2 and 4.
- [net/http](https://pkg.go.dev/net/http) — `Client.Timeout` (zero means no timeout), `DefaultTransport` (used by a client with no `Transport`) and `Transport.ResponseHeaderTimeout`, used in Cause B.
- [Go Concurrency Patterns: Pipelines and cancellation](https://go.dev/blog/pipelines) — goroutines "are not garbage collected; they must exit on their own", used in Causes A and B.
