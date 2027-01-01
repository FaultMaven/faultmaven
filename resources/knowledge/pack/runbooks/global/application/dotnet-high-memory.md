---
id: "dotnet-high-memory"
title: ".NET High Memory and GC Pressure: Managed Leaks, LOH Fragmentation, Excessive Gen2 GC"
domain: application
service: dotnet
symptom_class: [oom, latency]
severity: high
scope: global
version: "1.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [oom-killed, gc-pressure, loh-fragmentation, gen2-collections, managed-leak, dotnet-counters]
difficulty: advanced
---

## Symptom Recognition

- `System.OutOfMemoryException` thrown in application logs, often during a large allocation.
- Container OOM-killed: `OOMKilled` reason on the pod (exit code 137 alone is any SIGKILL), kernel log `Memory cgroup out of memory: Killed process <pid> (dotnet)` when the container's limit was hit, `Out of memory: Killed process` when the whole node ran out.
- `dotnet.process.memory.working_set` climbs continuously and never returns to baseline after load subsides (the `dotnet.*` metric names exist from .NET 9).
- `dotnet.gc.last_collection.heap.size` gen2 and/or loh buckets grow monotonically across collections.
- Request latency spikes correlated with frequent gen2 GCs; `dotnet.gc.pause.time` climbs fast.
- `dotnet.gc.collections` gen2 count increments rapidly relative to gen0/gen1.

## Applicability

- .NET Core 3.1 or later for `dotnet-dump` and `dotnet-gcdump`; the current `dotnet-counters` reads counters from .NET 5 or later. The `dotnet.gc.*` and `dotnet.process.*` names used below exist from .NET 9: on .NET 8 and earlier `dotnet-counters` shows the older `System.Runtime` counters instead (Step 1 gives their names). `DOTNET_*` environment variables are read from .NET 6; earlier runtimes use the `COMPlus_` prefix.
- Required tools (install as .NET global tools): `dotnet-counters`, `dotnet-dump` (bundles the SOS debugging extension), `dotnet-gcdump`. `dotnet tool install` needs the .NET SDK; in an image without it, use the direct downloads on each tool's Microsoft page.
- Access: ability to run the diagnostic tool as the same OS user as the target process (or root); on Linux/macOS the tool and target must share the same `TMPDIR`.
- For collection in containers: run the tool in the target container, or from a sidecar or the host that shares the process namespace and the target's `/tmp` (the diagnostic socket is there), or point `--diagnostic-port` at that socket. `dotnet-dump` also needs `ptrace` to be permitted in the container and fails with a permission error where it is not; allowing it is a change of the container's security settings, which their owner decides (this runbook gives no command for it). Leave headroom: gcdump's event buffer in the target can grow to 256 MB, and a full dump can page in enough memory to reach the container limit.
- Dumps expose data: a process dump can hold the full memory of the process, secrets and customer data included.

## Diagnostic Steps

### Step 1: Confirm managed memory growth with live counters

```bash
dotnet tool install --global dotnet-counters
dotnet-counters ps
dotnet-counters monitor --refresh-interval 1 -p <PID>
```

Expected output: a live table including `dotnet.process.memory.working_set (By)`, `dotnet.gc.last_collection.heap.size (By)` broken into gen0/gen1/gen2/loh/poh, `dotnet.gc.last_collection.heap.fragmentation.size (By)`, `dotnet.gc.last_collection.memory.committed_size (By)`, `dotnet.gc.heap.total_allocated (By)`, `dotnet.gc.pause.time (s)` and `dotnet.gc.collections` gen0/gen1/gen2 counts. Watch the heap size and working set over time under load. The `last_collection` values change only when a GC runs, and the gen2 and loh buckets shrink only after a gen2 collection: compare them from one gen2 collection to the next. On .NET 8 and earlier the table shows instead `Working Set (MB)`, `GC Heap Size (MB)`, `Gen 2 Size (B)`, `LOH Size (B)`, `Gen 0 GC Count`/`Gen 1 GC Count`/`Gen 2 GC Count` (per interval), `Allocation Rate`, `% Time in GC since last GC (%)`, `GC Fragmentation (%)`, from .NET 6 `GC Committed Bytes` and from .NET 8 `Time paused by GC`. `GC Fragmentation (%)` is a single figure for the whole heap: before .NET 9 there is no fragmentation per generation, so read Cause B's `s1` from the `Free` rows of Step 3.

### Step 2: Capture a managed heap dump

```bash
dotnet tool install --global dotnet-dump
dotnet-dump collect -p <PID>
```

Expected output: `Writing full to <path>/core_<timestamp>` (older versions: `Writing minidump with heap to ...`) followed by `Complete`. The default is a full dump, about the size of the process's memory: check the free disk first, and in a container at its memory limit the collection itself can get the container OOM-killed. The path is on the target process's file system. It needs the target's user (or root) and `ptrace` permitted. The file holds the process's memory, secrets included: keep it readable by the service user only, move it over an encrypted channel, delete it after analysis. For leak confirmation, collect a second dump a few minutes later so the two can be compared.

### Step 3: Analyze object statistics with SOS

```bash
dotnet-dump analyze ./core_<timestamp>
# then type at the tool's own `>` prompt (not in the shell):
#   dumpheap -stat
#   dumpheap -mt <MethodTable>
#   gcroot <ObjectAddress>
```

Expected output: `dumpheap -stat` prints a `Count / TotalSize / Class Name` table sorted ascending; the heaviest rows name the dominating types. `gcroot` prints the full reference chain from a GC root down to the leaked instance. The dump exposes the process's data: analyze it only on a machine cleared to hold that data.

### Step 4: Capture a GC object graph for root analysis

```bash
dotnet tool install --global dotnet-gcdump
dotnet-gcdump collect -p <PID>
dotnet-gcdump report ./<timestamp>_<PID>.gcdump
```

Expected output: `Writing gcdump to './<timestamp>_<PID>.gcdump'... Finished writing N bytes.` and a `report` heap-statistics table (`Size (Bytes) / Count / Type`). Note: `collect` forces a full gen2 GC that can suspend the runtime for a long time, so avoid it on large heaps in latency-sensitive paths. It gives up after 30 seconds unless `-t <seconds>` says otherwise. The file describes the objects in the process's memory: handle it like a dump.

### Step 5: Inspect the runtime GC configuration

```bash
cat <app>.runtimeconfig.json
tr '\0' '\n' < /proc/<PID>/environ | grep -iE '^(DOTNET|COMPlus)_gc'
# memory limit in bytes, run inside the container (cgroup v2, else v1)
cat /sys/fs/cgroup/memory.max 2>/dev/null || cat /sys/fs/cgroup/memory/memory.limit_in_bytes
```

Expected output: the `configProperties` block (e.g. `System.GC.Server`, `System.GC.HeapHardLimit`, `System.GC.HeapHardLimitPercent`), the GC variables the process was started with (`env` in your own shell shows your shell's, not the process's), and the memory limit (`max`, or a huge number on v1, means none). If both files are missing, the shell is at the root of the cgroup tree: read `memory.max` in the directory under `/sys/fs/cgroup` that the `0::` line of `/proc/<PID>/cgroup` names. Reading `/proc/<PID>/environ` needs the process's user or root. Before .NET 6 the prefix is `COMPlus_`, which later versions still read. Numbers in these variables are hexadecimal (`DOTNET_GCHeapHardLimit=C800000` is 200 MiB); in `runtimeconfig.json` they are decimal. No variable and no `System.GC.*` key means the defaults: in a container with a memory limit, a heap hard limit of 75% of that limit.

## Causes

### Cause A: Managed object leak via a long-lived reference (rooted cache/collection/event handler)
**Statement:** A long-lived root (a static collection, singleton cache, or undetached event handler) keeps accumulating object references so the GC can never reclaim them, growing gen2 without bound.
**Chain:**
- root: a long-lived root holds an ever-growing set of references (e.g. items added to a static `List`/`Dictionary`/cache and never evicted)
- s1: reachable gen2 object count and total size grow on every request
- s2: working set and committed heap rise monotonically; gen2 GCs reclaim nothing
- D: working set hits the container/process limit and OutOfMemoryException / OOMKilled occurs
**Indicators:**
- root: [Step 3] `gcroot` traces the leaked instance up through a static field or cache/collection root (e.g. `CustomerCache -> List<Customer> -> Customer`)
- s1: [Step 3] `dumpheap -stat` shows one or few application types with an enormous `Count` and `TotalSize`, higher again in the second dump
- s2: [Step 1] the gen2 bucket of `dotnet.gc.last_collection.heap.size` is higher after each gen2 collection than after the one before
- D: [Symptom] `OutOfMemoryException` or `OOMKilled`
**Interventions:**
- **remediation** (root): remove the unbounded retention — drop the static reference, detach the event handler, or bound the cache (e.g. `MemoryCache` with `SizeLimit` + per-entry `Size`/`SlidingExpiration`). Two gcdumps of the fixed build, taken apart under load, show whether the type still grows.

  ```bash
  dotnet-gcdump collect -p <PID> -o ./first.gcdump
  # ... keep the load on for some minutes ...
  dotnet-gcdump collect -p <PID> -o ./second.gcdump
  ```

  **Risk:** each collection triggers a full gen2 GC that can suspend a large heap for a long time; handle the files like dumps (they describe the process's memory). **Verification:** the type's `Count` in `dotnet-gcdump report ./first.gcdump` and `./second.gcdump` is flat (Visual Studio/PerfView open them on Windows only), and in Step 1 gen2 stays level from one gen2 collection to the next.
- **mitigation** (s2): restart the process to reclaim the leaked heap. Take the dump of Step 2 first: the restart destroys the evidence. Look at what it will hit; the owner of the service (its on-call) decides.

  ```bash
  kubectl get deployment/<app> -n <namespace> -o wide        # what will be restarted (or: systemctl status <app>)
  kubectl rollout restart deployment/<app> -n <namespace>    # or: systemctl restart <app>
  ```

  **Risk:** `rollout restart` replaces every pod of the Deployment; `systemctl restart` stops the one process. Requests in flight and in-memory state are lost, and the leak recurs. **Duration:** until the leak has filled the heap again. **Verification:** Step 1 shows working set back at startup baseline.

### Cause B: Large Object Heap fragmentation from churning large (>= 85 KB) buffers
**Statement:** The application repeatedly allocates and frees large objects (>= 85,000 bytes) in a process with no container memory limit and no heap hard limit, where the LOH is swept but not compacted by default, so free gaps accumulate and the committed LOH stays large even though live data is small.
**Chain:**
- root: frequent transient large-object allocations (>= 85 KB byte/char arrays) churn the LOH, which is not compacted by default
- s1: LOH free-space fragmentation accumulates; committed LOH size stays high while live large-object bytes are low
- s2: the GC cannot place a new large allocation in any contiguous free gap, forcing heap growth
- D: working set grows and/or a large allocation throws OutOfMemoryException despite apparent free space
**Indicators:**
- root: [Step 3] `dumpheap -stat` shows large `System.Byte[]` / `System.Char[]` / `System.Object[]` rows and a high `Free` count, and [Step 5] shows no container memory limit and no heap hard limit (with either one the GC compacts the LOH by itself, so look at Causes A and D first)
- s1: [Step 1] `dotnet.gc.last_collection.heap.fragmentation.size` loh bucket is large relative to the loh `heap.size`
- s2: [Step 1] loh `heap.size` stays high after load ends although most of it is fragmentation (`heap.size` includes the fragmentation)
- D: [Symptom] `OutOfMemoryException` raised on a large allocation
**Interventions:**
- **remediation** (root): stop churning the LOH — pool and reuse large buffers (`ArrayPool<T>.Shared`) or stream data instead of allocating multi-hundred-KB arrays per request, so large objects are long-lived and stable rather than transient.

  ```bash
  # code change: replace `new byte[bigSize]` per call with ArrayPool<byte>.Shared rent/return
  dotnet-counters monitor --refresh-interval 1 -p <PID>
  ```

  **Verification:** re-run Step 1 and confirm the loh `heap.fragmentation.size` and loh `heap.size` stay flat under sustained load.
- **mitigation** (s1): force a one-time compacting gen2 collection to reclaim the fragmented LOH gaps.

  ```bash
  # in-process (e.g. an admin endpoint):
  # GCSettings.LargeObjectHeapCompactionMode = GCLargeObjectHeapCompactionMode.CompactOnce;
  # GC.Collect();
  # No shell command does this: the application has to expose it itself, behind authentication
  # (whoever can call it can pause the service). A background gen2 GC does not compact the LOH;
  # the parameterless GC.Collect() above is blocking, so it does.
  ```

  **Risk:** LOH compaction is an expensive blocking full GC that pauses the app; the owner of the service decides. **Duration:** the gaps come back while the churn goes on; do not run it on a hot loop. **Verification:** Step 1 shows loh `heap.fragmentation.size` drops sharply right after the compaction.

### Cause C: Excessive Gen2 collections from a high mid-lifetime allocation rate (latency)
**Statement:** A high sustained allocation rate of objects that survive gen0/gen1 promotes too much into gen2, so the runtime runs frequent gen2 collections whose pauses dominate request latency.
**Chain:**
- root: code allocates heavily on the hot path and the objects live just long enough to be promoted into gen2
- s1: gen2 occupancy grows quickly, triggering frequent gen2 (full) collections
- s2: each gen2 collection pauses the application's threads, for its whole length when it blocks and for less when it runs in the background (the default)
- D: request latency spikes line up with GC pauses (p99 tail latency degraded)
**Indicators:**
- root: [Step 1] `dotnet.gc.heap.total_allocated` climbs fast under load while the gen2 bucket of `heap.size` does not grow from one gen2 collection to the next (one that keeps growing is Cause A). A gcdump cannot show this: it holds only the objects still alive after the full GC it triggers
- s1: [Step 1] `dotnet.gc.collections` gen2 count increments rapidly relative to gen0/gen1, with `memory.committed_size` well under any limit (close to it the GC collects harder because memory is short: Cause A or D) and a small loh bucket (short-lived objects of 85,000 bytes or more also trigger gen2: pool them, as in Cause B)
- s2: [Step 1] `dotnet.gc.pause.time` (a running total, in seconds) jumps each time the gen2 count increments
- D: [Symptom] request latency spikes at the moments `dotnet.gc.pause.time` jumps
**Interventions:**
- **remediation** (root): cut hot-path allocations — reuse buffers via `ArrayPool<T>`, prefer `struct`/`Span<T>`/`stackalloc` for transient data, and avoid per-request boxing/LINQ closures.

  **Verification:** in Step 1, under the same load, the gen2 count and `dotnet.gc.pause.time` grow more slowly.
- **defensive_fix** (s2): turn on background or Server GC where it is off: Step 5 shows `System.GC.Concurrent` false, or the app is not ASP.NET Core and nothing sets `System.GC.Server`. Otherwise both are already the default and this changes nothing; with a single CPU the runtime uses Workstation GC whatever is set.

  ```bash
  # in the service's own environment (Deployment env, systemd Environment=), not in your shell
  # .NET 6 and later; earlier runtimes read COMPlus_gcServer and COMPlus_gcConcurrent
  DOTNET_gcConcurrent=1
  DOTNET_gcServer=1
  # or in runtimeconfig.json: "System.GC.Concurrent": true, "System.GC.Server": true
  ```

  **Risk:** read only at process start, so it needs a restart that drops requests in flight; the owner of the service decides. Server GC can use several times the memory of Workstation GC and, near a memory limit, bring on an OutOfMemoryException or OOM kill. Undo: remove the setting, restart. **Verification:** Step 1 shows less `dotnet.gc.pause.time` per gen2 collection.

### Cause D: GC heap hard limit set too low for the container memory budget
**Statement:** `System.GC.HeapHardLimit` (or its percent variant / container default of 75%) caps the managed heap below the live data the application really needs, so the GC refuses to grow the heap and throws OutOfMemoryException while the container still has RAM.
**Chain:**
- root: the configured GC heap hard limit (explicit or the container-derived default) is below the app's legitimate live-heap requirement
- s1: the GC reaches the hard limit and cannot commit more heap even though live data is genuinely needed
- D: OutOfMemoryException is thrown despite available container memory
**Indicators:**
- root: [Step 5] `runtimeconfig.json` or the process environment sets `System.GC.HeapHardLimit` / `GCHeapHardLimit` (or the percent form), or the process runs under a container memory limit (then 75% of it applies unless set)
- s1: [Step 1] `dotnet.gc.last_collection.memory.committed_size` stays just under the limit in force before the failure, and [Step 3] two dumps taken minutes apart show no type whose `Count` keeps growing. A type that keeps growing is Cause A: a leak ends at the same limit with the same exception, and a higher limit only postpones it
- D: [Symptom] `OutOfMemoryException` with the working set under the container memory limit (Cause A can show this too; `s1` decides)
**Interventions:**
- **remediation** (root): raise the limit to match real demand — raise the container memory limit and/or `System.GC.HeapHardLimitPercent`, or remove an over-tight explicit `HeapHardLimit` (while it is set, the percent is ignored). Read the present values first and set above them: a memory limit below the current use gets the container OOM-killed. `80` and `<new-limit>` are examples; what the percent leaves must hold the process's non-GC memory.

  ```bash
  # "configProperties": { "System.GC.HeapHardLimitPercent": 80 }  in the project's runtimeconfig.template.json
  # (a build overwrites the app's runtimeconfig.json)
  # present limit of each container (set above it; without -c the value goes to EVERY container):
  kubectl get deployment/<app> -n <namespace> -o jsonpath='{range .spec.template.spec.containers[*]}{.name}{"  limits.memory="}{.resources.limits.memory}{"\n"}{end}'
  kubectl set resources deployment/<app> -n <namespace> -c=<container> --limits=memory=<new-limit>
  ```

  **Risk:** `kubectl set resources` replaces every pod of the Deployment by a rolling update, and the percent takes effect only when the process restarts: requests in flight are dropped, and the owner of the service decides. A limit far above the memory request can starve other pods on the node. Undo with `kubectl rollout undo deployment/<app> -n <namespace>`. **Verification:** re-run Step 1 under peak load and confirm `memory.committed_size` levels off below the new ceiling with no OutOfMemoryException.

### Cause Z: Unidentified
**Statement:** Memory growth or GC pressure is confirmed but none of the known roots above is established by the diagnostics gathered.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot (two spaced heap dumps + two gcdumps + a counter trace) and escalate to the .NET runtime/SME on call.

  ```bash
  # in a second terminal: it records until you press Q, after the last dump; an existing file is overwritten
  dotnet-counters collect --refresh-interval 1 -p <PID> -o ./counters.csv
  ```

  ```bash
  dotnet-dump collect -p <PID> -o ./snap1.dmp
  dotnet-gcdump collect -p <PID> -o ./snap1.gcdump
  sleep 180
  dotnet-dump collect -p <PID> -o ./snap2.dmp
  dotnet-gcdump collect -p <PID> -o ./snap2.gcdump
  ```

  **Risk:** each `dotnet-gcdump collect` triggers a full gen2 GC that can suspend the runtime for a long time on a large heap, and its event buffer inside the target can grow to 256 MB. `dotnet-dump collect` writes a full dump, about the size of the process's memory (check the free disk), and can page in enough memory to get a container at its limit OOM-killed. Behind a liveness probe a long pause can end in a restart. The files hold the process's memory, secrets included: keep them readable by the service user only, move them over an encrypted channel, delete them after analysis. The owner of the service decides. **Duration:** one-off during the incident window. **Verification:** confirm both dump pairs and the counter CSV are written, then hand off for diff analysis.

## Prevention

- Add always-on alerts on `dotnet.gc.last_collection.heap.size` (gen2 + loh) trend and `dotnet.process.memory.working_set` slope; page when the post-collection heap fails to return to baseline.
- Alert on `dotnet.gc.pause.time` and gen2 collection rate to catch GC-pressure latency regressions before they breach SLOs.
- Pool large buffers (`ArrayPool<T>`) and stream large payloads to keep allocations off the LOH; treat any per-request allocation >= 85 KB as a code-review flag.
- Bound every cache with a size/TTL eviction policy; never use unbounded static collections as caches.
- Set `System.GC.Server=true` for throughput services that have the memory for it (ASP.NET Core apps use it by default, and it needs more memory than Workstation GC), and size `System.GC.HeapHardLimitPercent` deliberately against the container memory limit (the default is 75%); load-test at the configured ceiling.
- Run a periodic gcdump diff in CI/staging soak tests to catch leaks (flat-vs-growing type counts) before production.

## Sources

- [.NET diagnostics tools overview](https://learn.microsoft.com/en-us/dotnet/core/diagnostics/) — tool inventory (dotnet-counters/dump/gcdump/trace) and which tool fits memory-leak diagnosis.
- [Tutorial: Debug a memory leak in .NET](https://learn.microsoft.com/en-us/dotnet/core/diagnostics/debug-memory-leak) — exact `dotnet-counters monitor`, `dotnet-dump collect`/`analyze`, and SOS `dumpheap -stat` / `dumpheap -mt` / `gcroot` commands and outputs.
- [dotnet-gcdump diagnostic tool](https://learn.microsoft.com/en-us/dotnet/core/diagnostics/dotnet-gcdump) — `dotnet-gcdump collect`/`report`/`ps` syntax, gen2-GC warning, 256 MB buffer caveat, heapstat report format.
- [dotnet-dump](https://learn.microsoft.com/en-us/dotnet/core/diagnostics/dotnet-dump) and [Dumps](https://learn.microsoft.com/en-us/dotnet/core/diagnostics/dumps) — default full dump, memory paged in during collection, `ptrace` requirement, sensitive data in dumps.
- [Collect diagnostics in Linux containers](https://learn.microsoft.com/en-us/dotnet/core/diagnostics/diagnostics-in-containers) — shared process namespace, `/tmp` and `--diagnostic-port`.
- [Large object heap (LOH)](https://learn.microsoft.com/en-us/dotnet/standard/garbage-collection/large-object-heap) — 85,000-byte LOH threshold, the sweep-not-compact fragmentation behavior, gen2 collections triggered by large objects.
- [Fundamentals of garbage collection](https://learn.microsoft.com/en-us/dotnet/standard/garbage-collection/fundamentals) — promotion between generations; the LOH is compacted automatically under a container memory limit or a heap hard limit.
- [GCLargeObjectHeapCompactionMode / LargeObjectHeapCompactionMode](https://learn.microsoft.com/en-us/dotnet/api/system.runtime.gcsettings.largeobjectheapcompactionmode) — `CompactOnce` one-time LOH compaction semantics.
- [Garbage collector config settings](https://learn.microsoft.com/en-us/dotnet/core/runtime-config/garbage-collector) — `System.GC.Server`, `System.GC.Concurrent`, `System.GC.HeapHardLimit`/`HeapHardLimitPercent`, the 75% container default, `DOTNET_`/`COMPlus_` prefixes and hexadecimal values.
- [Memory management and GC in ASP.NET Core](https://learn.microsoft.com/en-us/aspnet/core/performance/memory) — Server GC as the default and its memory cost against Workstation GC.
- [.NET runtime metrics](https://learn.microsoft.com/en-us/dotnet/core/diagnostics/built-in-metrics-runtime) and [available counters](https://learn.microsoft.com/en-us/dotnet/core/diagnostics/available-counters) — `dotnet.gc.*` metrics from .NET 9 and the older `System.Runtime` counter names.
