---
id: "java-jvm-oom"
title: "Java JVM OutOfMemoryError"
domain: application
service: java
symptom_class: [oom]
severity: critical
scope: global
version: "2.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [jvm, heap, metaspace, gc, memory-leak, hotspot]
difficulty: advanced
---

## Symptom Recognition

- `java.lang.OutOfMemoryError: Java heap space` in application logs or stderr
- `java.lang.OutOfMemoryError: GC overhead limit exceeded` — JVM spending 98%+ of time in GC, recovering less than 2% of heap over the last 5 consecutive garbage collections
- `java.lang.OutOfMemoryError: Metaspace` — class metadata exhausted in native memory
- `java.lang.OutOfMemoryError: Direct buffer memory` (Java 11) or `java.lang.OutOfMemoryError: Cannot reserve <n> bytes of direct buffer memory (allocated: <n>, limit: <n>)` (Java 17 and later) — off-heap NIO buffer limit reached
- `java.lang.OutOfMemoryError: unable to create native thread: possibly out of memory or process/resource limits reached` (Java 11 and later; Java 8 printed `unable to create new native thread`) — a thread limit or native memory is exhausted
- `java.lang.OutOfMemoryError: Compressed class space` — compressed class pointer space exhausted
- In Kubernetes: container terminated with reason `OOMKilled` and exit code 137 (137 alone is any SIGKILL, not proof), and no Java-level OOM message in logs: the kernel's kill at the container's memory limit, not the JVM's own error
- Application becomes unresponsive with CPU near 100% (GC thrash) before crashing
- Frequent full GC events visible in GC logs with old generation not recovering

## Applicability

Applies to Java 11+ (HotSpot JVM) on Linux. Requires access to the JVM process via `jcmd`, `jmap`, and `jstat`. For Kubernetes, `kubectl exec` access to the running pod is required. Eclipse MAT or JDK Mission Control (JMC) is needed for heap dump analysis. `jcmd`, `jmap` and `jstat` ship with a JDK, not a JRE; `jcmd` must run on the same machine as the JVM (for a container: inside it, with `kubectl exec`) and as the same effective user and group that launched it. Native Memory Tracking (NMT) requires a JVM restart with `-XX:NativeMemoryTracking=summary` (or `detail`) set at startup.

## Diagnostic Steps

### Step 1: Identify the OOM error variant

Identify the OOM error variant from application logs to determine which memory region is exhausted.

```bash
grep -i "OutOfMemoryError" /var/log/app/application.log | tail -20
```

For Kubernetes pods:

```bash
kubectl logs <pod-name> -n <namespace> --previous | grep -i "OutOfMemoryError"
kubectl describe pod <pod-name> -n <namespace> | grep -A5 "Last State"
```

Expected output: One of `Java heap space`, `GC overhead limit exceeded`, `Metaspace`, `Compressed class space`, `Direct buffer memory` (from Java 17: `Cannot reserve <n> bytes of direct buffer memory (allocated: <n>, limit: <n>)`), or `unable to create native thread: possibly out of memory or process/resource limits reached`. For Kubernetes OOMKilled, `describe pod` shows `Reason: OOMKilled`.

### Step 2: Check JVM memory configuration and heap utilization

Check JVM memory configuration and current heap utilization to determine whether the heap is undersized or genuinely leaking.

```bash
jps -v | grep -v Jps
jcmd <pid> VM.flags | tr ' ' '\n' | grep -E "MaxHeapSize|InitialHeapSize|MaxMetaspaceSize|MaxDirectMemorySize|MaxRAMPercentage"
jcmd <pid> GC.heap_info
# Kubernetes: the memory limit of each container, to compare with MaxHeapSize
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{range .spec.containers[*]}{.name}{"  limits.memory="}{.resources.limits.memory}{"\n"}{end}'
```

Expected output: `VM.flags` prints each flag in force as `-XX:<Name>=<value>`: the maximum heap is `-XX:MaxHeapSize=<bytes>`, whether it came from `-Xmx`, from `MaxRAMPercentage` or from the default; a flag that is not listed (`MaxMetaspaceSize`, `MaxDirectMemorySize`) was never set. `jps -v` shows `-Xmx` only when it was passed as an argument. `GC.heap_info` prints the collector's summary of the heap (total and used) and of Metaspace. As rules of thumb, a healthy application uses 40–70% of max heap at steady state, and used heap above 85% of max heap after a full GC indicates imminent OOM.

### Step 3: Monitor GC behavior in real time

Monitor GC behavior in real time to determine whether GC is keeping up with allocation or thrashing.

```bash
jstat -gcutil <pid> 5000 20
```

Expected output: Columns `S0`, `S1` (survivor spaces), `E` (Eden), `O` (old generation), `M` (Metaspace), `YGC`, `FGC`, `GCT`. Old generation (`O`, a percentage of the space's current capacity, which can still grow up to the maximum heap) above 90% and `FGC` incrementing every few seconds indicates GC thrash. As a rule of thumb, `GCT` above 5% of uptime degrades application throughput.

### Step 4: Capture a heap dump for offline analysis

Capture a heap dump for offline analysis to identify which objects are consuming memory and why they cannot be collected.

**The dump pauses the JVM and holds its memory.** It requests a full GC and stops the application for a time that grows with the heap; a JVM behind a liveness probe or a load-balancer check can be restarted or ejected in mid-dump. The file holds whatever was in memory: passwords, tokens, customer data. On a serving instance the owner of the service or its on-call decides, and one instance is enough.

```bash
# <dump-dir>: absolute path as the JVM sees it, readable by the service user only, with room for the used heap
# (in a container /tmp may be small, or memory-backed and counted against the memory limit)
df -h <dump-dir>
jcmd <pid> GC.heap_dump <dump-dir>/heapdump_$(date +%s).hprof
```

Expected output: A `.hprof` file approximately equal to used heap size; as a rule of thumb, roughly 2 seconds of pause per GB of used heap. Capture it before any restart or kill: it is the most valuable diagnostic artifact and it is gone afterwards. In a container, copy it out before the container is replaced. Move it only over an encrypted channel, to people cleared for that data, and delete every copy after analysis.

### Step 5: Analyze the heap dump for retained objects

Analyze the heap dump with Eclipse MAT or JDK Mission Control to identify the largest retained objects and reference chains preventing garbage collection.

```bash
# Requests a full GC first, so it pauses the JVM too; it prints class names and counts, no values
jcmd <pid> GC.class_histogram > /tmp/histogram.txt
```

In Eclipse MAT: open the `.hprof` file, run Leak Suspects Report, then examine the Dominator Tree for objects retaining the most heap by retained size.

Expected output: The class histogram shows instance counts and byte totals per class. The Leak Suspects Report identifies 1–3 objects holding disproportionate heap. Right-click → Path to GC Roots → exclude weak references to trace back to the holding GC root (static field = cache, Thread = ThreadLocal, ClassLoader = classloader leak).

### Step 6: Check class loading statistics

Check class loading statistics when the OOM variant is `Metaspace` or `Compressed class space`.

```bash
jcmd <pid> VM.classloader_stats
jstat -gcmetacapacity <pid> 5000 10
```

Expected output: `VM.classloader_stats` prints statistics for every class loader, its number of classes among them. A growing number of loaders or classes over successive polls indicates a classloader leak. `gcmetacapacity` shows the Metaspace capacities `MCMN` (minimum), `MCMX` (maximum) and `MC` (committed), in KB, and `CCSMN`/`CCSMX` for the compressed class space; it has no used column. `MC` near `MaxMetaspaceSize` (Step 2; not listed there means no cap) confirms exhaustion.

### Step 7: Check thread count

Check thread count when the OOM variant is `unable to create native thread`.

```bash
jcmd <pid> Thread.print | grep -c "tid="
cat /proc/<pid>/status | grep Threads
grep "Max processes" /proc/<pid>/limits
cat /proc/sys/kernel/threads-max
```

Expected output: As a rule of thumb, a thread count above 5,000 is abnormal for most applications. Each thread reserves a native stack (`-Xss`; default 1024 KB on Linux/x64, 2048 KB on Linux/AArch64). `Max processes` is the limit of the JVM's own process (`ulimit -u` shows the shell's); it counts every thread of the same user in all processes and is not enforced for root. `threads-max` is the system-wide limit. In a container or a systemd unit the cgroup's `pids.max` can be lower than both. At any of these limits the OS refuses to create more threads.

### Step 8: Use Native Memory Tracking to diagnose native growth

Use Native Memory Tracking (NMT) to diagnose native heap growth when Java-level OOM is absent but process RSS grows continuously. Requires JVM to be started with NMT enabled.

```bash
jcmd <pid> VM.native_memory baseline
# let the growth continue (minutes to hours), then compare with the baseline:
jcmd <pid> VM.native_memory summary.diff
```

Expected output: `baseline` answers `Baseline succeeded` (Java 11) or `Baseline taken` (Java 21). Without a baseline the diff answers `No baseline for comparison`; a JVM started without `-XX:NativeMemoryTracking` answers `Native memory tracking is not enabled`. The diff shows reserved and committed memory and their change per category (Java Heap, Class, Thread, Code, GC, Internal, Other and more). Growing `Class` or `Thread` committed memory indicates classloader or thread leaks respectively; direct `ByteBuffer` memory is counted under `Other`. NMT does not track memory allocated by non-JVM code (JNI and other native libraries).

## Causes

### Cause A: Unbounded in-memory cache or collection

**Statement:** A collection (`HashMap`, `ConcurrentHashMap`, `ArrayList`, or equivalent) reachable from a static field or long-lived scope grows without eviction until it exhausts the heap.

**Chain:**
- root: a static or application-scoped field holds a collection with no eviction or expiry policy
- s1: each new entry adds a strong reference, so GC cannot reclaim entries and the retained set grows monotonically across GC cycles
- s2: the old generation fills continuously; full GC cannot reclaim these live objects
- D: heap is exhausted and `Java heap space` / `GC overhead limit exceeded` is thrown (points at Symptom Recognition)

**Indicators:**
- root: [Step 5] Dominator Tree shows `HashMap$Node[]` or `ArrayList` reachable from a static field retaining the majority of heap
- s2: [Step 3] Old generation (`O`) climbs to 90%+ and does not drop after full GC
- D: [Step 1] Log shows `Java heap space` or `GC overhead limit exceeded`

**Interventions:**
- **remediation** (root): Replace the unbounded collection with a bounded cache in application code, then redeploy.

  ```bash
  # Replace unbounded Map with a Caffeine bounded cache in application code:
  # Cache<Key, Value> cache = Caffeine.newBuilder()
  #     .maximumSize(10_000)
  #     .expireAfterWrite(Duration.ofMinutes(30))
  #     .build();
  # Redeploy after code change. Cluster-wide; requires application redeployment.
  # Rollback: kubectl rollout undo deployment/<name> -n <namespace>
  ```

  **Verification:** After fix, run `jstat -gcutil <pid> 10000` for 1 hour. Old generation (`O`) must stabilize below 80% and not trend upward under stable load. `FGC` count increments no more than once per 10 minutes.
- **mitigation** (s2): Restart the process to clear the accumulated cache and buy time for the durable fix.

  ```bash
  # See what the restart will hit first
  systemctl status myapp
  sudo systemctl restart myapp
  # Kubernetes (every pod of the Deployment is replaced):
  kubectl get deployment/<name> -n <namespace> -o wide
  kubectl rollout restart deployment/<name> -n <namespace>
  ```

  **Risk:** Restarting drops requests in flight and clears the cache, causing a cold-start load spike on downstream services; the heap evidence is lost (take the Step 4 dump first; it pauses the JVM and holds secrets) and the cache fills again. The owner of the service or its on-call decides. **Duration:** 1–5 minutes; monitor heap post-restart. **Verification:** `jcmd <pid> GC.heap_info` shows used heap back at steady-state baseline immediately after restart.

### Cause B: Database queries returning unbounded result sets

**Statement:** A query fetches all rows from a large table without pagination, loading the full result set into heap as entity objects.

**Chain:**
- root: a `findAll()`-style query (or equivalent Spring Data method) runs without pagination against a large, growing table
- s1: every matching row is materialized into heap as a list of ORM entity objects, producing a large allocation spike per call
- s2: as the table grows the spike exhausts the old generation; GC cannot reclaim these massive allocations fast enough
- D: heap is exhausted and `Java heap space` / `GC overhead limit exceeded` is thrown (points at Symptom Recognition)

**Indicators:**
- root: [Step 1] OOM coincides with specific API endpoints (visible in access logs) or scheduled jobs
- s1: [Step 5] Heap histogram shows large counts of JPA entity classes (`com.example.*Entity`) or `Object[]` arrays
- s1: [Step 4] Heap dump Leak Suspects path traces through `List` to ORM-managed collections
- D: [Step 1] Log shows `Java heap space`

**Interventions:**
- **remediation** (root): Implement pagination or streaming in the data-access layer, then redeploy.

  ```bash
  # Implement pagination in Spring Data (keyset or offset):
  # Page<Entity> findAll(Pageable pageable);
  # repository.findAll(PageRequest.of(0, 500));
  # Or use streaming: Stream<Entity> streamAll();  (close the stream after use: try-with-resources)
  # Redeploy after code change.
  ```

  **Verification:** Monitor heap with `jcmd <pid> GC.heap_info` before and after the endpoint call. Used heap should return to pre-call baseline after GC, not grow each call.
- **mitigation** (s2): Replace the affected pod to clear the allocated result set immediately.

  ```bash
  # See what will be deleted, and that a controller owns it (prints e.g. ReplicaSet)
  kubectl get pod <pod-name> -n <namespace> -o wide
  kubectl get pod <pod-name> -n <namespace> -o jsonpath='{.metadata.ownerReferences[*].kind}'
  kubectl delete pod <pod-name> -n <namespace>
  ```

  **Risk:** Deleting the pod drops its requests in flight and its in-memory state, and the heap evidence with it (take the Step 4 dump first; it pauses the JVM and holds secrets). Only a pod owned by a controller is replaced, under a new name: do not delete a pod for which the second command above prints nothing. The next call of the same query fills the heap again. The owner of the service or its on-call decides. **Duration:** ~30 seconds for pod replacement. **Verification:** `kubectl get pods -n <namespace>` shows the replacement pod Running, and `jcmd <pid> GC.heap_info` inside it shows used heap at baseline.

### Cause C: ThreadLocal values not cleaned in thread pools

**Statement:** `ThreadLocal` values set during request processing are never removed, so each pooled thread keeps the last value set, and every request object it references, reachable for the whole life of the thread.

**Chain:**
- root: request-processing code sets a `ThreadLocal` but never calls `ThreadLocal.remove()`, on threads owned by a long-lived thread pool
- s1: pool threads are reused across requests and stay alive as GC roots, so each thread's `ThreadLocalMap` keeps the last value set for each `ThreadLocal`, and all that it references, until it is overwritten or removed
- s2: the aggregate retained set grows proportionally to thread count times request object size, filling the old generation
- D: heap is exhausted and `Java heap space` is thrown (points at Symptom Recognition)

**Indicators:**
- root: [Step 5] Path to GC Roots for retained objects ends at `Thread` → `ThreadLocalMap` → `Entry`
- s1: [Step 7] Thread count is stable (not exploding); retained heap scales with the number of pool threads, and keeps growing only where the stored value itself accumulates (a list or map per thread)
- s2: [Step 3] Old generation grows gradually under load and does not return to baseline after GC

**Interventions:**
- **remediation** (root): Call `ThreadLocal.remove()` in a `finally` block after each request, or replace `ThreadLocal` with request-scoped beans, then redeploy.

  ```bash
  # Ensure ThreadLocal.remove() is called in a finally block after each request:
  # try {
  #     threadLocal.set(value);
  #     processRequest();
  # } finally {
  #     threadLocal.remove();
  # }
  # Or replace ThreadLocal with request-scoped Spring beans.
  ```

  **Verification:** After fix, `jstat -gcutil <pid> 10000` under steady load shows old generation (`O`) stable or declining between full GC cycles, not monotonically increasing.
- **mitigation** (s2): Restart the application to clear all accumulated thread-local state.

  ```bash
  # See what the restart will replace first
  kubectl get deployment/<name> -n <namespace> -o wide
  kubectl get pods -n <namespace>
  kubectl rollout restart deployment/<name> -n <namespace>
  ```

  **Risk:** Replaces every pod by a rolling update; requests in flight on a stopping pod and all in-memory state are lost, the heap evidence too (take the Step 4 dump first; it pauses the JVM and holds secrets), and the retention starts again from zero. The owner of the service or its on-call decides. **Duration:** 2–5 minutes. **Verification:** `jstat -gcutil <pid> 10000` post-restart shows old generation back at baseline and growing only slowly under load.

### Cause D: Classloader leak in hot-redeployment environment

**Statement:** A surviving object (framework, library, static field, JDBC driver, or thread context) holds a reference to a class loaded by an old classloader, so the old classloader and all its loaded classes cannot be garbage collected.

**Chain:**
- root: after undeployment, a surviving object still references a class loaded by the old deployment's classloader (static field, thread context, JDBC driver, or logging framework)
- s1: the referenced class pins the entire old classloader graph — all its loaded classes and static state — so the classloader cannot be GC'd and stays resident in Metaspace
- s2: each hot-redeploy creates a new classloader while the old ones leak, so retained Metaspace grows with every redeployment until it approaches `MaxMetaspaceSize`
- D: Metaspace is exhausted and `Metaspace` OOM is thrown (points at Symptom Recognition)

**Indicators:**
- root: [Step 6] `VM.classloader_stats` shows a growing number of classloaders with each redeployment
- s2: [Step 6] `jstat -gcmetacapacity` shows Metaspace committed (`MC`) approaching `MaxMetaspaceSize`, or growing without end where no cap is set
- D: [Step 1] OOM variant is `Metaspace` or `Compressed class space`

**Interventions:**
- **remediation** (root): Fix the leaking reference so the old classloader becomes collectible (deregister JDBC drivers, flush offending ThreadLocals).

  ```bash
  # Investigate and fix the classloader reference:
  #   - Deregister JDBC drivers in ServletContextListener.contextDestroyed()
  #   - Flush ThreadLocal values referencing application classes
  #   - Use jmap -clstats to identify which classloader holds the most classes
  # Optional cap, so that a leak fails early instead of growing the process. Read the committed
  # size (MC in Step 6, in KB) and any cap already set (Step 2) first; set a value well ABOVE normal use:
  # Add to JVM flags: -XX:MaxMetaspaceSize=<above-steady-state>   # too low: OutOfMemoryError: Metaspace
  ```

  **Verification:** After fix and redeployment, `jstat -gcmetacapacity <pid> 5000` shows Metaspace committed stable across multiple deployments, not growing with each cycle.
- **mitigation** (s2): Capture the classloader state, then restart the JVM to release all leaked classloaders.

  ```bash
  jcmd <pid> VM.classloader_stats > /tmp/classloader_before.txt
  systemctl status myapp   # what the restart will hit
  sudo systemctl restart myapp
  ```

  **Risk:** Full JVM restart required: requests in flight and in-memory state are lost. The owner of the service or its on-call decides. **Duration:** Full restart, 1–5 minutes. **Verification:** `jstat -gcmetacapacity <pid> 5000` after restart shows Metaspace committed back at baseline.

### Cause E: Container memory limit below JVM total memory footprint

**Statement:** The Kubernetes container memory limit is set at or below the JVM's total memory footprint (heap + Metaspace + thread stacks + direct buffers + JIT code cache), so the cgroup OOM killer terminates the JVM before any Java-level OutOfMemoryError is thrown.

**Chain:**
- root: the container memory limit is close to or equal to the maximum heap (`-Xmx`, or `MaxRAMPercentage` near 100), leaving no headroom for non-heap regions (Metaspace, ~1 MB/thread stacks, JIT code cache up to 240 MB, direct buffers — typically 300 MB–1 GB on top of heap)
- s1: under normal operation total JVM RSS exceeds the container memory limit because `-Xmx` controls only heap, not the non-heap regions
- s2: the cgroup OOM killer sends SIGKILL to the JVM (exit code 137) with no Java-level OOM log entry produced
- D: the pod terminates as OOMKilled (points at Symptom Recognition)

**Indicators:**
- root: [Step 2] the maximum heap (`MaxHeapSize`) is above about 80% of the container's `limits.memory`
- s2: [Step 1] `kubectl describe pod` shows `Last State: Terminated, Reason: OOMKilled, Exit Code: 137`
- s2: [Step 1] No `OutOfMemoryError` in application logs
- D: [Step 1] `kubectl describe pod` shows `OOMKilled`

**Interventions:**
- **remediation** (root): Use percentage-based heap sizing and size the container limit to ~1.3x heap so non-heap regions have headroom.

  ```bash
  # JVM flag: -XX:MaxRAMPercentage=75.0, and REMOVE -Xmx / -XX:MaxHeapSize:
  # the percentage is ignored while either is set. The maximum heap is then 75% of container
  # memory, leaving 25% for non-heap regions (a starting point, not a rule).
  # Container limit: limits.memory = desired_heap / 0.75, above the present memory use
  ```

  **Risk:** Replaces every pod of the Deployment. A heap that is too small ends in `OutOfMemoryError` instead. Undo with `kubectl rollout undo deployment/<name> -n <namespace>`. **Verification:** no restarts over 24 hours; `kubectl top pod <pod-name>` stays well below the limit.
- **mitigation** (s1): Raise the container memory limit to give the existing JVM footprint headroom.

  ```bash
  # Read the present limit first (Step 2) and set a higher one; -c names the JVM's container
  kubectl get deployment/<name> -n <namespace> -o wide   # what will be rolled: every pod of it
  kubectl set resources deployment/<name> -n <namespace> -c=<container> --limits=memory=<NEW_LIMIT>
  ```

  **Risk:** Replaces every pod of the Deployment by a rolling update. Uses more node memory. Of no use while `MaxRAMPercentage` is near 100: the heap grows with the limit. The owner of the service decides. Undo with `kubectl rollout undo deployment/<name> -n <namespace>`. **Duration:** Until the heap is sized. **Verification:** no further `OOMKilled`; `kubectl top pod <pod-name>` stays below the new limit.

### Cause F: NIO direct buffer exhaustion

**Statement:** Off-heap `ByteBuffer.allocateDirect()` buffers accumulate because they are still referenced or GC does not collect them promptly, exhausting the limit on direct memory (`-XX:MaxDirectMemorySize`; by default the maximum heap size).

**Chain:**
- root: code (often Netty or an NIO framework) takes direct buffers faster than it lets them go: references are kept, or Netty buffers are dropped without `release()`
- s1: a direct buffer's native memory is only released when its `DirectByteBuffer` Java object is GC'd, but full GC runs infrequently in heap-light applications, so native direct-buffer usage grows while heap stays low
- s2: direct buffer usage reaches that limit
- D: no more direct memory can be reserved and the direct-buffer OOM is thrown (points at Symptom Recognition)

**Indicators:**
- root: [Step 8] NMT shows committed memory growing in `Other` while heap, class and thread stay flat
- s1: [Step 2] Heap usage is low (below 50%) while the OOM occurs
- D: [Step 1] OOM message is `Direct buffer memory` (Java 11) or `Cannot reserve ... bytes of direct buffer memory` (Java 17+)

**Interventions:**
- **remediation** (root): Ensure direct buffers are released, use Netty leak detection to find allocate-without-release sites, and raise `MaxDirectMemorySize` as a short-term cushion.

  ```bash
  # ByteBuffer: drop the references, or reuse the buffers. From Java 22, memory from a confined or
  # shared java.lang.foreign Arena is freed when the arena is closed. Do not free by hand: sun.nio.ch.DirectBuffer is not
  # exported, and sun.misc.Unsafe.invokeCleaner is deprecated for removal since Java 23.
  #
  # Netty: find buffers dropped without release() on one test or canary instance (high overhead;
  # PARANOID is for testing only):
  # -Dio.netty.leakDetection.level=ADVANCED
  #
  # Cushion (needs a restart). Read the limit in force first (Step 2, MaxDirectMemorySize; not listed =
  # the maximum heap size) and set a value ABOVE it; a lower one brings the error sooner. This memory is
  # outside the heap and counts against a container's memory limit:
  # -XX:MaxDirectMemorySize=<above-current>
  ```

  **Verification:** After fix, with NMT on, `jcmd <pid> VM.native_memory summary` shows the `Other` category (direct buffers) stable under load. No further direct-buffer OOM events in logs.
- **mitigation** (s1): Force a GC to collect phantom-reachable direct buffer objects and release their native memory.

  ```bash
  jcmd <pid> GC.run
  ```

  **Risk:** A full GC pauses the application for a time that grows with the heap. No effect with `-XX:+DisableExplicitGC`; the JVM itself calls `System.gc()` before it throws this error, so it helps only before the limit is reached. **Duration:** one GC pause. **Verification:** with NMT on, `jcmd <pid> VM.native_memory summary` shows `Other` committed memory lower after the GC.

### Cause Z: Unidentified

**Statement:** The JVM OutOfMemoryError cannot be attributed to any of the documented causes with available diagnostic data.

**Indicators:**
- [Default] None of the documented cause indicators match the collected diagnostics

**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot (heap dump, thread dump, NMT output), restart the service, and escalate to a JVM specialist.

  ```bash
  # The dump pauses the JVM and holds its memory, secrets and customer data included.
  # <dump-dir>: absolute path, readable by the service user only, with room for the used heap
  df -h <dump-dir>
  jcmd <pid> GC.heap_dump <dump-dir>/heapdump_$(date +%s).hprof
  jcmd <pid> Thread.print > /tmp/threaddump_$(date +%s).txt   # thread names and stacks, no heap contents: internal data
  jcmd <pid> VM.native_memory summary > /tmp/nmt_$(date +%s).txt   # figures only if NMT was enabled at startup
  # See what the restart will hit: the unit, and that <pid> is its JVM
  systemctl status myapp
  ps -o pid,user,lstart,cmd -p <pid>
  sudo systemctl restart myapp   # SIGTERM first; systemd sends SIGKILL only after the unit's stop timeout
  ```

  **Risk:** The heap dump requests a full GC and pauses the JVM for a time that grows with the heap (a liveness probe can restart it in mid-dump); the file is about as large as the used heap: share it only with people cleared for that data and delete it after analysis. The restart drops requests in flight and all in-memory state, and after a SIGKILL no shutdown hook runs. Capture before restarting: the evidence is gone afterwards. The owner of the service or its on-call decides both. **Duration:** 5–15 minutes for artifact capture and restart. Escalate to a JVM specialist with heap dump, thread dump, NMT output, and the GC log if it was enabled at startup (`-Xlog:gc*:file=/tmp/gc.log:time,uptime,level,tags:filecount=5,filesize=50m`). **Verification:** Application restarts and responds to health checks: `curl -s http://localhost:8080/health` returns HTTP 200.

## Prevention

- Enable crash diagnostics: `-XX:+HeapDumpOnOutOfMemoryError -XX:HeapDumpPath=/var/dumps/ -XX:+ExitOnOutOfMemoryError`. `ExitOnOutOfMemoryError` makes the JVM exit at the first such error, so that the orchestrator restarts it. The dump delays that exit by a time that grows with the heap, and the file holds the process's memory, secrets and customer data included: keep the directory readable by the service user only, give it room for a full heap on storage that outlives the container, and delete dumps after analysis. Both flags act on heap, GC-overhead and Metaspace errors; they do nothing for direct-buffer or thread-creation errors, nor when the kernel kills the container.
- Use percentage-based heap sizing in containers: `-XX:MaxRAMPercentage=75.0` and no `-Xmx` (the percentage is ignored while `-Xmx` is set). This adapts automatically when container memory limits change and leaves room for non-heap regions; about 25% is a starting point, not a rule.
- Enable GC logging: `-Xlog:gc*:file=/var/log/app/gc.log:time,uptime,level,tags:filecount=5,filesize=50m`. GC logs are the first artifact examined in any OOM post-mortem.
- Alert before OOM occurs: use Micrometer or Prometheus JVM metrics and alert when `jvm_memory_used_bytes{area="heap"} / jvm_memory_max_bytes{area="heap"} > 0.85` for 10 consecutive minutes.
- Use bounded caches exclusively: replace raw `HashMap` or `ConcurrentHashMap` used as caches with Caffeine or Guava caches configured with `maximumSize` and `expireAfterWrite`.
- Paginate all database queries: never call `findAll()` on tables with unbounded row counts. Use `Pageable` with Spring Data or keyset pagination for large result sets.
- Always call `ThreadLocal.remove()` in a `finally` block after request processing. In Spring, prefer request-scoped beans over `ThreadLocal`.
- Enable NMT in summary mode in production: `-XX:NativeMemoryTracking=summary`. Oracle's guide puts the overhead of enabling NMT at 5% to 10%; in exchange it enables baseline diffing during incidents (Step 8).

## Sources

- [Oracle — Troubleshoot Memory Leaks, Java SE 21](https://docs.oracle.com/en/java/javase/21/troubleshoot/troubleshooting-memory-leaks.html) — Official diagnostic commands (jcmd, jmap, NMT, JFR), heap dump analysis workflow, OOM variant table with JVM flags. Priority 1.
- [Oracle — Troubleshoot Memory Leaks, Java SE 11](https://docs.oracle.com/en/java/javase/11/troubleshoot/troubleshooting-memory-leaks.html) — Description of the OOM variants and resolution approaches for the oldest stated version. Priority 1.
- [Oracle — the `jcmd` command, Java SE 21](https://docs.oracle.com/en/java/javase/21/docs/specs/man/jcmd.html) — `GC.heap_dump`, `GC.class_histogram`, `VM.flags`, `VM.native_memory`, their impact and the user they need. Priority 1.
- [OpenJDK source — `os.hpp`, `Bits.java`, `universe.cpp`, `metaspace.cpp`](https://github.com/openjdk/jdk21u/tree/master/src) — The exact message strings each version throws. Priority 1.
- [JEP 471 — Deprecate the Memory-Access Methods in sun.misc.Unsafe for Removal](https://openjdk.org/jeps/471) and [JEP 454 — Foreign Function & Memory API](https://openjdk.org/jeps/454) — Freeing off-heap memory on demand. Priority 1.
- [Oracle — Diagnostic Tools for Java SE 21](https://docs.oracle.com/en/java/javase/21/troubleshoot/diagnostic-tools.html) — Full reference for jcmd, jmap, jstat, jstack, NMT, and JFR with expected output examples. Priority 1.
