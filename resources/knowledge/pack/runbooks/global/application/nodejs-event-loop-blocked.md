---
id: "nodejs-event-loop-blocked"
title: "Node.js Event Loop Blocked"
domain: application
service: nodejs
symptom_class: [latency]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [nodejs, event-loop, latency, performance, cpu, worker-threads, clinic]
difficulty: intermediate
---

## Symptom Recognition

- HTTP response times spike from single-digit milliseconds to seconds under normal load.
- Event loop lag metric (prom-client: `nodejs_eventloop_lag_p99_seconds`) is more than 100 ms above its baseline.
- Health check endpoints stop responding, triggering Kubernetes liveness probe failures or load balancer health-check timeouts.
- WebSocket connections drop due to missed heartbeats.
- Monitoring shows CPU usage pinned at 100% on a single thread while other threads are idle, or, in a container with a CPU limit, CPU usage flat at that limit with throttling (`container_cpu_cfs_throttled_periods_total` rising).
- Application logs show no errors; throughput simply drops.
- Periodic lag spikes occurring at a fixed interval (e.g., every 30 s) suggest a scheduled task or GC cycle as the trigger.

## Applicability

Applies to Node.js 18 LTS and later running on Linux, on a host or in a container. Requires process-level access for profiling (`--inspect` flag or `SIGUSR1` signal). Chrome DevTools on a developer machine must reach the process's inspector port, which by default listens on the loopback address only (`127.0.0.1:9229`; Step 4 checks it before the port is opened): use an SSH tunnel (`ssh -L 9221:localhost:9229 <user>@<host>`, then DevTools connects to `localhost:9221`) or, for a pod, `kubectl port-forward pod/<pod> 9221:9229 -n <namespace>` without `--address` (it then listens on your machine's localhost only), never a public address and never `--inspect=0.0.0.0`. Access to application logs and, optionally, Prometheus metrics is required. For containers: `kubectl` with `get` and `exec` on the namespace.

## Diagnostic Steps

### Step 1: Measure the application's event loop lag

If the application exposes Prometheus metrics (prom-client names them `nodejs_eventloop_lag_seconds` and `nodejs_eventloop_lag_p99_seconds`), read them; the port is the application's own:

```bash
curl -s http://localhost:<metrics-port>/metrics | grep -i "eventloop_lag"
```

If it does not, add this to the application and deploy it. It must run INSIDE the application: a separate `node -e` process would measure its own idle loop.

```javascript
const { monitorEventLoopDelay } = require('node:perf_hooks');
const RESOLUTION_MS = 20;
const h = monitorEventLoopDelay({ resolution: RESOLUTION_MS });
h.enable();
setInterval(() => {
  const lag = (ns) => (ns / 1e6 - RESOLUTION_MS).toFixed(1);
  console.log('event loop lag ms p50:', lag(h.percentile(50)),
              'p99:', lag(h.percentile(99)), 'max:', lag(h.max));
  h.reset();
}, 5000).unref();
```

Expected output: each sample is the time between two firings of a timer set to `resolution` ms, so an idle loop reads about the resolution, not 0; the snippet subtracts it, prom-client does not. Rule of thumb: a p99 more than 100 ms above the resolution means the loop is being blocked. High request latency with lag at its baseline is another problem (see Step 6).

### Step 2: Profile CPU usage on the main thread

```bash
pgrep -af node          # read the application's PID from the list (-f matches any command line containing "node")
top -H -p <PID>
```

Or for a per-thread breakdown:

```bash
pidstat -p <PID> -t 1 10
```

Expected output: One thread pinned near 100% CPU for sustained periods indicates the main thread is CPU-bound. Low CPU with high lag suggests synchronous I/O waiting (e.g., `fs.readFileSync` on a slow filesystem) or, in a container, throttling (Step 8).

### Step 3: Search codebase for known blocking patterns

```bash
grep -rn "Sync(" --include="*.js" --include="*.ts" src/
grep -rn "JSON\.parse\|JSON\.stringify" --include="*.js" --include="*.ts" src/
grep -rn "crypto\.\(pbkdf2Sync\|randomFillSync\|scryptSync\)" --include="*.js" --include="*.ts" src/
grep -rn "execSync\|spawnSync\|inflateSync\|deflateSync" --include="*.js" --include="*.ts" src/
```

Expected output: List of files and line numbers containing synchronous operations. Any `*Sync` call in a request handler path is a blocking risk.

### Step 4: Capture a CPU flame graph with V8 inspector

For a running process without restart, Node.js opens its inspector when the process receives `SIGUSR1`. That changes who may run code in the process: anyone who can connect to the inspector's port can, every local user of the host included (in a container: everything in the same network namespace), and Node.js documents no signal that closes it again: it stays open until the application calls `inspector.close()` or the process ends. The owner of the service decides it and sends the signal; this runbook gives no command that opens the inspector on a running process. A process that is not Node.js is terminated by `SIGUSR1` (its default action), so the signal goes to the one PID checked below and never to the output of `pgrep`. What the owner needs first, and the check afterwards:

```bash
# Read only. List every match first: -f matches the whole command line, so "node" also matches
# node_exporter, a kubelet started with --node-ip, npm, and other tools
pgrep -af node
ps -o pid,user,lstart,cmd -p <PID>   # the ONE PID read from that list: is it the Node.js application?
# Where the inspector would listen. No line printed = the default, 127.0.0.1:9229. It must NOT be opened
# if --inspect-port or --inspect names a host other than 127.0.0.1, localhost or ::1 (0.0.0.0, ::, an
# interface address); with --disable-sigusr1 (Node.js 22.14+) the signal does not open it
tr '\000' '\n' < /proc/<PID>/cmdline | grep -e '--inspect' -e '--disable-sigusr1'
tr '\000' '\n' < /proc/<PID>/environ | grep '^NODE_OPTIONS='
# After the owner opened it (as root, in the process's network namespace): the address must be 127.0.0.1 or [::1]
ss -ltnp | grep 'pid=<PID>,'
```

The inspector listens on `127.0.0.1:9229` unless the process was started with `--inspect-port=<host>:<port>`, which the signal then uses: on the default it is reachable only from the same host (in a container: the same network namespace). If `ss` shows any other address, tell the service's owner at once: the port is open to the network. Then connect Chrome DevTools to the inspector URL (`ws://127.0.0.1:9229/<id>`) that the process prints to its own stderr; through the tunnel of Applicability the address on your machine is `localhost:9221`. Tell the owner when the recording is done: the inspector is still open. Navigate to Performance > Record, reproduce the load spike, then stop.

For command-line profiling without DevTools, on a test instance under representative load (each of these flags starts a NEW process; on the service itself they need a restart, which its owner decides):

```bash
node --prof app.js
node --prof-process isolate-*.log > profile.txt      # one isolate log at a time
grep -A25 "Bottom up (heavy) profile" profile.txt
```

Expected output: The widest flame bar or highest tick-count entry in `profile.txt` identifies the blocking function.

### Step 5: Check V8 garbage collection pause durations

```bash
# Starts a second copy of the application with GC tracing: use a test instance, or have the service's
# owner restart it with the flag
node --trace-gc app.js 2>&1 | grep -E "Mark-sweep|Mark-Compact|Scavenge" | head -20
```

Expected output: one line per collection, for example `Mark-sweep 130.6 (147.8) -> 130.5 (147.8) MB, 27.4 / 0.0 ms`: heap used (and total) before and after, then the pause in ms (the figure before `/`). The full (old-space) collection is named `Mark-sweep` by Node.js 18 and `Mark-Compact` by Node.js 20 and later. Rule of thumb: Scavenge (young generation) pauses under 5 ms and full-GC pauses under 50 ms are healthy; full-GC pauses above 100 ms contribute to event loop lag.

### Step 6: Rule out libuv thread pool saturation (slow requests without event loop lag)

```bash
# The pool size the RUNNING application was started with (as the same user or root; no line = the default, 4)
pgrep -af node                      # read the application's PID from the list
tr '\000' '\n' < /proc/<PID>/environ | grep '^UV_THREADPOOL_SIZE='
# What is pending inside the application: this line must run IN the application (a temporary
# log line, deployed), a new `node -e` process would report only its own, empty state.
#   setInterval(() => console.log(process.getActiveResourcesInfo()), 2000).unref();
```

Expected output: `process.getActiveResourcesInfo()` (Node.js 17.3+, experimental) returns the types of the resources now active. No Node.js API reports the length of the pool's queue; as a rule of thumb, more pending `fs`, `dns.lookup()`, `crypto` and `zlib` requests than `UV_THREADPOOL_SIZE` (default 4) over several samples means those operations queue behind each other.

That delays the requests that wait for them; it does not block the event loop, and Step 1's lag stays near its baseline. It is therefore not one of the Causes below. Its fix: start the process with a larger `UV_THREADPOOL_SIZE` than the one read above (maximum 1024; it takes a restart), or take work off the pool, for example `dns.resolve4()` instead of `dns.lookup()`. Unlike `dns.lookup()`, `dns.resolve4()` always queries DNS and does not read `/etc/hosts`, so a name that exists only there stops resolving.

### Step 7: Audit regular expressions for catastrophic backtracking

```bash
# List the regular expression literals and RegExp constructors to audit
grep -rnE "new RegExp\(|\.(match|test|replace|split|exec)\(/" --include="*.js" --include="*.ts" src/ | head -50
```

Then check each one with `safe-regex`, installed locally in a scratch directory (a package installed with `-g` is not found by `require()`); replace the three example patterns with the ones listed:

```bash
mkdir -p /tmp/regex-audit && cd /tmp/regex-audit && npm install safe-regex
node -e "
const safe = require('safe-regex');
const patterns = [/(\/.+)+$/, /(a+)+/, /(a|a)*/];
patterns.forEach(p => console.log(p, safe(p) ? 'SAFE' : 'VULNERABLE'));
"
```

Expected output: Any pattern printed as `VULNERABLE` is a possible ReDoS risk when applied to untrusted user input. `safe-regex` only limits star height to 1 and has both false positives and false negatives: it prints `SAFE` for overlapping alternations such as `/(a|a)*/`, so `SAFE` clears nothing.

### Step 8: Check for CPU throttling by the container's limit

```bash
# Read-only. Run it twice, about 30 s apart, while the lag is present
# cgroup v2:
kubectl exec <pod> -n <namespace> -c <container> -- cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.stat
# cgroup v1:
kubectl exec <pod> -n <namespace> -c <container> -- cat /sys/fs/cgroup/cpu/cpu.cfs_quota_us /sys/fs/cgroup/cpu/cpu.cfs_period_us /sys/fs/cgroup/cpu/cpu.stat
# On the host (Docker, systemd; cgroup v2): the process's cgroup is the path after "0::"
cat /proc/<PID>/cgroup
cat /sys/fs/cgroup<cgroup-path>/cpu.max /sys/fs/cgroup<cgroup-path>/cpu.stat
```

Expected output: the limit as quota and period in microseconds (`200000 100000` is 2 CPUs; `max`, or `-1` on v1, is no limit), then `nr_periods`, `nr_throttled` and the time throttled (`throttled_usec` on v2, `throttled_time` in nanoseconds on v1). The counters only ever grow: what matters is how much `nr_throttled` rises against `nr_periods` between the two reads. The same in Prometheus (cAdvisor): `rate(container_cpu_cfs_throttled_periods_total[5m]) / rate(container_cpu_cfs_periods_total[5m])`.

## Causes

### Cause A: Synchronous blocking API in a request handler

**Statement:** A `*Sync` method (`fs.readFileSync`, `crypto.pbkdf2Sync`, `zlib.deflateSync`, `child_process.execSync`) is called inside a request handler, monopolizing the single main thread for the duration of each call.

**Chain:**
- root: a `*Sync` API call lives on a request-handler code path
- s1: each invocation runs synchronously on the single JavaScript thread, blocking all event loop phases until it returns
- s2: timers, health checks, and other request handlers cannot run while the call is in progress (a `fs.readFileSync` on a network mount can take very long)
- D: response times spike and the event loop lags (Symptom Recognition)

**Indicators:**
- root: [Step 3] `grep` output lists one or more `*Sync(` calls inside `src/` handler files
- s2: [Step 4] flame graph shows a wide bar for a `fs`, `crypto`, or `zlib` synchronous call originating from a route handler

**Interventions:**
- **remediation** (root): replace the synchronous call with its async equivalent so the handler no longer blocks the thread.

  ```javascript
  // Replace synchronous file reads with async equivalents
  // BEFORE
  const data = fs.readFileSync('/path/to/file', 'utf8');

  // AFTER (promise-based)
  const data = await fs.promises.readFile('/path/to/file', 'utf8');

  // AFTER (streams for large files)
  const stream = fs.createReadStream('/path/to/file');
  stream.pipe(res);
  ```

  **Verification:** Re-run Step 1 after deploying the fix: the application's own p99 event loop lag should return to its baseline, and Step 3 grep should return no `*Sync` calls in request handler paths.
- **mitigation** (root): enumerate all `*Sync` call sites with file + line to scope the replacement (no temporary runtime mitigation exists without a code change).

  ```bash
  # Identify all Sync call sites with file + line for targeted replacement
  grep -rn "Sync(" --include="*.js" --include="*.ts" src/ > /tmp/sync-calls.txt
  cat /tmp/sync-calls.txt
  ```

  **Risk:** None — this is read-only enumeration. **Duration:** The list stays valid until the code changes. **Verification:** confirm `/tmp/sync-calls.txt` lists every site flagged in Step 3.

---

### Cause B: Large JSON serialization or deserialization on the main thread

**Statement:** `JSON.parse()` or `JSON.stringify()` runs on payloads larger than approximately 10 MB inside a request handler, blocking the main thread for hundreds of milliseconds to over a second.

**Chain:**
- root: a request handler calls `JSON.parse()`/`JSON.stringify()` on a large (>~10 MB) payload, with no size limit or one raised far above Express's default of 100kb
- s1: the synchronous V8 JSON parser/serializer runs on the main thread (a 50 MB string: ~0.7 s to stringify, ~1.3 s to parse)
- s2: any client can send a large body on demand, blocking all other callbacks for the duration of each call
- D: response times spike and the event loop lags (Symptom Recognition)

**Indicators:**
- root: [Step 3] `grep` finds `JSON.parse` or `JSON.stringify` inside a request handler
- s1: [Step 4] flame graph shows a wide `JSON.parse` or `JSON.stringify` bar
- s2: [Symptom] lag spikes correlate with large-payload requests visible in access logs

**Interventions:**
- **remediation** (root): cap request body size, and stream-parse payloads that legitimately exceed the cap.

  ```javascript
  // express.json() already rejects bodies over its default '100kb' with 413. Find the
  // registration that raised the limit and lower it (this line RAISES a default one):
  app.use(express.json({ limit: '1mb' }));

  // For payloads that must exceed 1 MB, use streaming JSON parsers
  // (stream-json 1.x paths; 2.x: 'stream-json/streamers/stream-array.js'):
  const { parser } = require('stream-json');
  const { streamArray } = require('stream-json/streamers/StreamArray');

  const pipeline = fs.createReadStream('large.json')
    .pipe(parser())
    .pipe(streamArray());

  pipeline.on('data', ({ value }) => processItem(value));
  ```

  **Verification:** Re-run Step 1 under load with a payload at or below the new limit. The application's p99 lag should stay at its baseline, and oversized payloads should return 413.
- **defensive_fix** (s2): reject oversized requests with a 413 before any parse occurs.

  ```bash
  # For Express: find where the limit was raised above the default '100kb' and lower it
  grep -rn "express.json\|bodyParser.json" --include="*.js" --include="*.ts" src/
  ```

  Clients that legitimately send more than the new limit start to get 413: check the sizes in the access log first. **Verification:** confirm 413 responses for oversized payloads and that the grep locates the body-parser registration point.

---

### Cause C: CPU-bound computation in a request handler (O(n²) or heavy transform)

**Statement:** A request handler performs a CPU-intensive synchronous computation — sorting, encryption, hashing, data transformation, or nested iteration — that takes more than 5 ms per call and monopolizes the main thread.

**Chain:**
- root: a request handler runs a pure-JavaScript CPU-intensive algorithm (O(n²) nested loops, heavy crypto/transform) taking >5 ms per call
- s1: the synchronous computation occupies the single main thread, preventing the event loop from advancing for its full duration
- s2: under request volume the main thread CPU pins near 100% during the computation window
- D: response times spike and the event loop lags (Symptom Recognition)

**Indicators:**
- s2: [Step 2] main thread CPU stays near 100% during lag spikes
- root: [Step 4] flame graph shows a wide bar for an application function (not a Node core function)
- s1: [Step 1] p99 lag spikes correlate with request volume, not a fixed interval

**Interventions:**
- **remediation** (root): offload the CPU-intensive work to a Worker Thread pool so it no longer runs on the main thread.

  ```javascript
  // Offload CPU-intensive work to a worker thread pool using piscina
  const Piscina = require('piscina');
  // maxThreads: an example; no more than the CPUs the process may use
  const pool = new Piscina({ filename: require('path').resolve(__dirname, 'worker.js'), maxThreads: 4 });

  // In request handler — now non-blocking
  app.post('/compute', async (req, res) => {
    const result = await pool.run(req.body);
    res.json(result);
  });

  // worker.js — runs in separate thread
  module.exports = ({ data }) => {
    // CPU-intensive work here — does NOT block the event loop
    return expensiveTransform(data);
  };
  ```

  **Verification:** Re-run Step 1 and Step 2 under load after deploying the worker pool. The main thread is no longer pinned, and the application's p99 lag should return to its baseline.
- **mitigation** (s2): scale horizontally to absorb load while the worker-pool fix is prepared.

  ```bash
  pm2 scale app +2
  # Or for Kubernetes: --replicas is an absolute count, a lower one scales DOWN.
  # Read the current count and add to it:
  kubectl get deployment <name> -n <namespace>
  kubectl scale deployment <name> -n <namespace> --current-replicas=<current> --replicas=<current+2>
  ```

  **Risk:** Low when the count goes up (never set one below the current); each blocked worker still stalls its own requests. Undo: scale back to the count read. **Duration:** Temporary stopgap until the Worker Thread remediation ships. **Verification:** confirm added replicas are Ready and per-pod p99 lag eases under the same load.

---

### Cause D: ReDoS — catastrophic regular expression backtracking

**Statement:** A regular expression with nested quantifiers or overlapping alternations is applied to untrusted user input, causing exponential backtracking that blocks the main thread indefinitely.

**Chain:**
- root: a vulnerable regex (`/(a+)+/`, `/(\/.+)+$/`, `/(a|a)*/`) with nested quantifiers or overlapping alternatives is applied to untrusted user input
- s1: a crafted input (e.g., 100 forward slashes followed by a newline) drives the V8 regex engine into exponential backtracking, exploring exponentially many match paths
- s2: the regex evaluation pins the single main thread — a denial-of-service vector exploitable by any client
- D: response times spike and the event loop lags (Symptom Recognition)

**Indicators:**
- root: [Step 7] `safe-regex` reports `VULNERABLE` for a pattern in the codebase (`SAFE` does not clear one: the tool has false negatives)
- s2: [Step 4] flame graph shows a wide `RegExp.exec` or `String.match` bar
- s1: [Symptom] lag spikes occur only on specific input shapes, not uniformly under load

**Interventions:**
- **remediation** (root): eliminate the vulnerable pattern — replace with a simple string method or a linear-time RE2 engine.

  ```javascript
  // Option 1: Replace with simple string methods
  if (filePath.indexOf('/') !== -1) { /* safe */ }

  // Option 2: Use Google RE2 (linear-time engine); check each pattern for regressions
  const RE2 = require('re2');
  const safePattern = new RE2(/complex-but-valid-pattern/);
  if (safePattern.test(userInput)) { /* safe */ }
  ```

  **Verification:** Replay the input that triggered the stall; response time should stay under 100 ms. Re-run Step 7 as a second check only: `SAFE` from `safe-regex` is not proof.
- **mitigation** (root): swap the simplest path checks to `String.indexOf` and stage `re2` for untrusted-input patterns.

  ```bash
  # Replace simple path checks with indexOf to eliminate regex exposure immediately
  # VULNERABLE: if (input.match(/(\/.+)+$/)) { ... }
  # SAFE:       if (input.indexOf('/') !== -1) { ... }
  npm install re2
  ```

  **Risk:** A code change to test: `re2` lacks backreferences and lookahead and is not 100% compatible with V8's regexps, and `indexOf('/')` matches more than `/(\/.+)+$/` did. Check each swapped pattern for regressions. **Duration:** Permanent code change; safe to leave in place once tested. **Verification:** replay the input that triggered the stall against the touched code; it returns at once.

---

### Cause E: Container CPU limit throttles the process

**Statement:** The container's threads together use up its CPU limit, so the kernel stops them, the main thread included, until the next scheduling period; the event loop lags although no single callback is slow and the host still has idle CPU.

**Chain:**
- root: the threads of the container (main thread, V8's GC threads, the libuv pool, worker threads, other cluster workers) need more CPU time per period than the limit allows
- s1: once the quota is used up the kernel throttles the threads until the next period (100 ms by default) replenishes it, and `nr_throttled` rises
- s2: a throttled main thread runs nothing, so timers, health checks and handlers wait, again in every period in which the quota runs out
- D: response times spike and the event loop lags (Symptom Recognition)

**Indicators:**
- s1: [Step 8] a quota is set and `nr_throttled` rises between two reads taken while the lag is present
- root: [Step 2] the CPU of all the container's threads adds up to about the limit (200% for 2 CPUs)
- s2: [Step 4] the profile names no function that holds the thread for long. If it does name one (a `*Sync` call, JSON, a regex, a computation), fix that code first: the limit only makes it worse

**Interventions:**
- **remediation** (root): raise the CPU limit above what the process needs at peak.

  ```bash
  # Read the present values and the nodes' free CPU first; set only a higher limit
  kubectl get deployment/<name> -n <namespace> -o wide
  kubectl get deployment/<name> -n <namespace> -o jsonpath='{range .spec.template.spec.containers[*]}{.name}{"\t"}{.resources}{"\n"}{end}'
  kubectl top node
  # Without -c the value goes to EVERY container of the template
  kubectl set resources deployment/<name> -n <namespace> -c=<container> --limits=cpu=<higher-limit>
  ```

  This replaces every pod of the Deployment by a rolling update, and the container can take more CPU from its neighbours; where it sets no CPU request, the limit is also its request, and a new pod can stay Pending on full nodes: the service's owner decides. Undo: `kubectl rollout undo deployment/<name> -n <namespace>`. For plain Docker (`--cpus`) or systemd (`CPUQuota=`) the same quota is raised there.

  **Verification:** Step 8 on a new pod shows the higher quota and `nr_throttled` hardly rising under the same load; Step 1's lag returns to its baseline.
- **defensive_fix** (s1): run no more CPU-bound threads than the limit pays for.

  ```javascript
  // os.cpus().length is not the parallelism the process may use: set the number explicitly
  const workers = Number(process.env.APP_WORKERS || 1);   // limit of 2 CPUs: 2
  for (let i = 0; i < workers; i++) cluster.fork();
  // The same for Piscina's maxThreads and `pm2 start app.js -i <n>`
  ```

  **Verification:** Step 8 shows `nr_throttled` hardly rising under the same load.

---

### Cause F: V8 garbage collection pauses on oversized heap

**Statement:** V8 full-GC pauses exceed 100 ms because the application heap has grown too large or the allocation rate is too high, causing periodic event loop stalls.

**Chain:**
- root: high object allocation rate or large in-memory caches keep the old-generation heap large
- s1: V8 must pause the JavaScript thread for part of each full GC, and with a large heap the pause exceeds 100 ms
- s2: these stalls recur as GC cycles fire, often at a fairly regular interval and independent of any one request
- D: response times spike and the event loop lags (Symptom Recognition)

**Indicators:**
- s1: [Step 5] `--trace-gc` output shows `Mark-Compact` (`Mark-sweep` on Node.js 18) lines with pauses above 100 ms (in a container rule out Step 8 first: a throttled thread cannot finish its collection until the next period)
- root: [Step 5] in the same lines the heap stays large after the collection (the figure after `->`), close to the one before it
- s2: [Step 1] lag spikes line up with the times of those lines rather than with particular requests

**Interventions:**
- **remediation** (root): lower the allocation rate by reusing objects and capping in-memory caches with LRU eviction.

  ```javascript
  // Reduce allocation rate by reusing objects and capping in-memory caches
  const { LRUCache } = require('lru-cache');  // v9+: named export only
  const cache = new LRUCache({ max: 500, ttl: 1000 * 60 * 5 });  // 500 items, 5-min TTL

  // Avoid patterns that create many short-lived large objects in hot paths
  // BEFORE (new array each request)
  const sorted = [...largeArray].sort(compareFn);

  // AFTER (reuse a pre-allocated buffer when possible)
  largeArray.sort(compareFn);  // in-place if mutation is acceptable
  ```

  **Verification:** Re-run Step 5 after applying changes. Full-GC pauses should drop below 50 ms, and Step 1 periodic lag spikes should disappear.
- **mitigation** (s1): raise `--max-old-space-size` when the heap is near its limit, so that V8 collects less often.

  ```bash
  # 4096 (MiB) is an example. Read the value in force first; set above it and
  # below about 75% of the container memory limit
  ps -o pid,user,lstart,cmd -p <PID>    # what the restart hits, and its flags
  tr '\000' '\n' < /proc/<PID>/environ | grep NODE_OPTIONS
  # In the service's start command, then a restart; typed in a shell it starts a second copy
  node --max-old-space-size=<MiB> app.js
  ```

  **Risk:** A restart drops requests in flight and in-memory state: the service's owner decides. A value below the current one ends in a heap out-of-memory crash; one above the container limit in an OOM kill. It helps only while the heap is near its limit, and a larger heap means longer full-GC pauses. **Duration:** From the restart until the allocation-rate remediation ships. **Verification:** re-run Step 5; full collections are less frequent and pauses stay bounded.

---

### Cause Z: Unidentified event loop blocking

**Statement:** Event loop lag is confirmed but the root cause cannot be identified from the diagnostic steps above.

**Chain:**
- root: lag is real but Steps 1–8 surface no specific blocking call, vulnerable pattern, CPU throttling, or GC cause
- D: response times spike and the event loop lags (Symptom Recognition)

**Indicators:**
- root: [Default] Steps 1–8 show elevated lag but no specific pattern, blocking call, CPU throttling, or GC cause is identified

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot with Clinic.js on a test instance and escalate the report to the SME.

  ```bash
  npx clinic doctor -- node app.js
  # Generate representative load, then Ctrl+C
  npx clinic flame -- node app.js
  # Generate load, then Ctrl+C
  ```

  Escalate with the Clinic Doctor HTML report, the flame graph and the Step 4 profile to the application team for deeper investigation — out of runbook scope.

  **Risk:** `clinic doctor -- node app.js` starts a NEW copy of the application under a profiler: run it on a test instance or a host taken out of rotation, not beside the live process (same port, same downstream systems). Clinic.js is no longer actively maintained and its README warns the results may be inaccurate on current Node.js: treat the report as a hint. **Duration:** Profile session (typically 60–120 s of load); no application changes required. **Verification:** the report and the flame graph are attached to an incident ticket with a follow-up owner; a class of problem named by the report is confirmed with the matching step above before it is acted on.

## Prevention

- Enforce the `n/no-sync` ESLint rule (`eslint-plugin-n`) across all source files; allow `*Sync` calls only in startup/initialization paths via inline `// eslint-disable-next-line` comments with a justification comment.
- Export event loop lag as a Prometheus metric using `monitorEventLoopDelay` from `perf_hooks`. Alert when p99 stays more than 50 ms above the sampling resolution for 5 consecutive minutes (rule of thumb).
- Keep request body size limits small (`express.json()` defaults to 100kb); require explicit justification for larger limits documented in code review.
- Run a ReDoS checker in CI (the `safe-regex` library from a script, or `recheck`) against all regular expression literals touching untrusted input; `safe-regex` has false negatives, so a pass is not proof.
- Size a container's CPU limit from its peak use and alert on the throttled share of periods (`container_cpu_cfs_throttled_periods_total` over `container_cpu_cfs_periods_total`); set the number of cluster workers and worker threads from that limit, not from the host's CPU count.
- Raise `UV_THREADPOOL_SIZE` for services with heavy DNS, file I/O, or crypto usage to keep those requests from queuing (this does not change event loop lag); the default is 4; read the current value before changing it.
- Establish a convention that any synchronous operation expected to exceed 5 ms must be offloaded to a worker pool (`piscina` or `workerpool`); enforce via code-review checklist.
- Run all Node.js services in cluster mode or with multiple replicas (`pm2 start app.js -i max` on a host without a CPU limit, or Kubernetes with at least 2 pods) so a single blocked worker does not take down all request handling.
- Cap all in-memory caches with LRU eviction and TTLs to control heap growth and reduce GC pause frequency.

## Sources

- [Node.js — Don't Block the Event Loop](https://nodejs.org/learn/asynchronous-work/dont-block-the-event-loop) — Event Loop and Worker Pool as separate threads, synchronous APIs to avoid, JSON timings (0.7 s / 1.3 s at 50 MB), ReDoS patterns, offloading; Priority 1
- [Node.js — Performance Hooks: monitorEventLoopDelay](https://nodejs.org/api/perf_hooks.html) — Official API reference for `IntervalHistogram`, resolution parameter, percentile access, values in nanoseconds; Priority 1
- [Node.js — Profiling Node.js Applications](https://nodejs.org/learn/getting-started/profiling) — `--prof` and `--prof-process` workflow and how to read the bottom-up profile; Priority 1
- [Node.js — Debugging](https://nodejs.org/learn/getting-started/debugging) — the inspector's loopback default, what reaching its port allows, the SSH tunnel; Priority 1
- [Node.js — Command-line API](https://nodejs.org/api/cli.html) — `--inspect`, `--max-old-space-size`, `UV_THREADPOOL_SIZE` and the APIs that use libuv's threadpool; Priority 1
- [Node.js — Tracing garbage collection](https://nodejs.org/learn/diagnostics/memory/using-gc-traces) — `--trace-gc` output and its fields; Priority 1
- [libuv — Thread pool work scheduling](https://docs.libuv.org/en/v1.x/threadpool.html) — default size 4, maximum 1024; Priority 1
- [Linux kernel — CFS bandwidth control](https://docs.kernel.org/scheduler/sched-bwc.html) and [cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html) — quota and period, throttling until the next period, `cpu.max`, `cpu.stat`; Priority 1
- [Kubernetes — Resource management for pods and containers](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/) — CPU limits are enforced by throttling; Priority 1
- [Clinic.js](https://github.com/clinicjs/node-clinic) — Doctor and Flame, and the notice that the tool is no longer actively maintained; Priority 2
