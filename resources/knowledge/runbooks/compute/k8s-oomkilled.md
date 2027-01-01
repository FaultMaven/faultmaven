---
id: k8s-oomkilled
title: "Kubernetes Container OOMKilled"
domain: compute
service: kubernetes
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
  - kubernetes
  - oom
  - memory
  - cgroup
  - jvm
  - nodejs
difficulty: intermediate
---

# Kubernetes Container OOMKilled

## Symptom Recognition

- Pod status shows `Reason: OOMKilled` and `Exit Code: 137` in `kubectl describe pod` output (the `State` or `Last State` block of a container).
- Container exits with code 137, which is `128 + 9` (SIGKILL delivered by the kernel OOM killer).
- `kubectl get pods` shows climbing `RESTARTS` counter; with `restartPolicy: Always` the pod eventually enters `CrashLoopBackOff` if the cause is persistent.
- Kernel log on the node contains an entry such as `Memory cgroup out of memory: Killed process <pid> (<comm>) total-vm:<kb>kB, anon-rss:<kb>kB, file-rss:<kb>kB, shmem-rss:<kb>kB, …` (a container limit was reached), or the same line beginning `Out of memory: Killed process` (the node itself ran out).
- The Node (not the pod) may have events: `SystemOOM` from the kubelet for a node-level OOM, and `OOMKilling` where node-problem-detector runs. A container-limit kill need not leave any event on the pod.
- `container_memory_working_set_bytes` approaches `container_spec_memory_limit_bytes` before termination (a fast spike can fall between two samples).
- For pods evicted by node memory pressure (not container-limit OOM), pod phase becomes `Failed` with `Reason: Evicted` and message `The node was low on resource: memory`.

## Applicability

- Kubernetes 1.24 or newer on any distribution (vanilla, EKS, GKE, AKS, OpenShift).
- Linux nodes using cgroup v1 or v2 with the memory controller enabled. Windows nodes are out of scope; their OOM semantics differ.
- Diagnostic Steps need `get` and `list` on pods, nodes, events and deployments, plus `pods/log`, and `pods/exec` for Steps 8 and 10. Step 7 creates a pod and deletes it. The Interventions need `patch` on deployments and, for Cause F, on nodes, plus `create` on `pods/eviction`; the heap dumps of Cause B need `pods/exec`.
- `kubectl top` requires the `metrics-server` add-on to be installed and healthy.
- Step 7 uses `kubectl debug node/<node>` with `--profile=sysadmin` (`kubectl` 1.30 or later), which creates a privileged pod on the node; with an older client run `dmesg` over SSH.
- Historical memory analysis benefits from Prometheus with cAdvisor metrics (`container_memory_working_set_bytes`, `container_spec_memory_limit_bytes`).
- JVM heap-dump capture requires `jcmd` in the container image, that is a JDK, not just a JRE.

## Diagnostic Steps

### Step 1: Confirm OOMKilled termination reason and exit code

```bash
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{range .status.containerStatuses[*]}{.name}{"  exitCode="}{.lastState.terminated.exitCode}{"  reason="}{.lastState.terminated.reason}{"\n"}{end}'
# Init containers and native sidecars have their own list
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{range .status.initContainerStatuses[*]}{.name}{"  exitCode="}{.lastState.terminated.exitCode}{"  reason="}{.lastState.terminated.reason}{"\n"}{end}'
```

Expected output: a line per container with `exitCode=137  reason=OOMKilled` for the killed container. If `lastState` is empty, query `.state.terminated` instead for a currently-terminated container. Note which container was killed: the application, or a sidecar or init container.

### Step 2: Read pod description for limits, restart count, and events

```bash
kubectl describe pod <pod-name> -n <namespace>
```

Expected output: `State` / `Last State` block with `Reason: OOMKilled` and `Exit Code: 137`; `Limits` and `Requests` per container; `Restart Count`; `QoS Class`; `Node`. An evicted pod shows `Status: Failed` and `Reason: Evicted` instead. The absence of an OOM event at the bottom proves nothing: the `Last State` block is the evidence.

### Step 3: Measure current memory usage versus configured limit

```bash
kubectl top pod <pod-name> -n <namespace> --containers
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{range .spec.containers[*]}{.name}{"  limit="}{.resources.limits.memory}{"  request="}{.resources.requests.memory}{"\n"}{end}'
```

Expected output: actual `MEMORY(bytes)` per container from `kubectl top`, plus the configured `limit` and `request` strings. Compute `usage / limit` for the killed container. `kubectl top` shows the container running now: read it under load, not just after a restart.

### Step 4: Verify memory limit is declared on every container in the pod

```bash
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{range .spec.containers[*]}{.name}{"  limits.memory="}{.resources.limits.memory}{"\n"}{end}'
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{range .spec.initContainers[*]}{.name}{"  limits.memory="}{.resources.limits.memory}{"\n"}{end}'
```

Expected output: one line per container, injected sidecars included. An empty value means the container has no memory limit: it can use memory until the node runs out.

### Step 5: Check node-level memory pressure and eviction signals

```bash
kubectl describe node <node-name> | sed -n '/Conditions:/,/Addresses:/p'
kubectl top node <node-name>
# Events of the Node; kept for 1 hour by default
kubectl get events -A --field-selector involvedObject.kind=Node,involvedObject.name=<node-name> --sort-by='.lastTimestamp'
```

Expected output: the `MemoryPressure` row under `Conditions` (`Status: True` means the kubelet is reclaiming memory and may evict pods), the node-wide memory usage percentage, and any `SystemOOM` or `EvictionThresholdMet` event.

### Step 6: Read application logs from the previous (killed) container instance

```bash
kubectl logs <pod-name> -n <namespace> -c <killed-container> --previous --tail=200
```

Expected output: application stdout/stderr from the terminated container. Look for `OutOfMemoryError`, `FATAL ERROR: Reached heap limit Allocation failed`, `MemoryError`, GC overhead warnings, or large-allocation log lines in the seconds before the kill.

### Step 7: Inspect kernel OOM-killer log entries on the node

```bash
kubectl debug node/<node-name> -it --image=busybox --profile=sysadmin -- chroot /host sh -c "dmesg -T | grep -iE 'oom|out of memory|killed process' | tail -40"
# This leaves a pod node-debugger-<node-name>-<suffix> in the current namespace; delete that pod, and only that one, when finished:
kubectl delete pod <node-debugger-pod-name>
```

Expected output: a line `Memory cgroup out of memory: Killed process <pid> (<comm>) total-vm:<kb>kB, anon-rss:<kb>kB, file-rss:<kb>kB, shmem-rss:<kb>kB, …` for a kill at a container limit, or the same line beginning `Out of memory: Killed process` for a kill because the node ran out. Without `--profile=sysadmin` the debug pod is not privileged and `chroot` or `dmesg` can fail; an empty result then proves nothing.

### Step 8: Inventory memory-backed emptyDir volumes in the pod and their use

```bash
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{range .spec.volumes[*]}{.name}{"  medium="}{.emptyDir.medium}{"  sizeLimit="}{.emptyDir.sizeLimit}{"\n"}{end}'
# What the tmpfs mounts hold now (needs df in the image)
kubectl exec <pod-name> -n <namespace> -c <container> -- df -h
```

Expected output: one line per volume. `medium=Memory` indicates a tmpfs volume that consumes RAM and counts toward the memory limit of the container that writes to it; an empty `sizeLimit` means the volume can grow to the pod's memory limit (to the node's allocatable memory if a container has none). `df` shows the size and use of each `tmpfs` mount.

### Step 9: Plot working-set memory over time (leak versus spike)

```bash
kubectl port-forward -n monitoring svc/prometheus 9090:9090 &
# Then query: container_memory_working_set_bytes{namespace="<ns>",pod="<pod>",container!="POD"}
# Compare against: container_spec_memory_limit_bytes{namespace="<ns>",pod="<pod>",container!="POD"}
```

Expected output: a working-set time series. As a rule of thumb, an upward slope across hours or days that does not fall with traffic suggests a leak; a near-vertical spike just before termination suggests a burst of allocation; a flat line near the limit suggests a limit too small for normal operation. Stop the port-forward when done (`kill %1`).

### Step 10: Read the runtime's heap ceiling (JVM and Node.js)

```bash
# Heap options in the pod spec (nothing else of the environment is printed)
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{.spec.containers[?(@.name=="<container>")]}' \
  | grep -oE -- '-Xmx[0-9]+[a-zA-Z]?|-XX:MaxHeapSize=[0-9a-zA-Z]+|-XX:MaxRAMPercentage=[0-9.]+|--max-old-space-size=[0-9]+'
# Java, effective value in bytes (needs a JDK in the image; assumes java is PID 1)
kubectl exec <pod-name> -n <namespace> -c <container> -- jcmd 1 VM.flags | tr ' ' '\n' | grep -E 'MaxHeapSize|MaxRAMPercentage'
# Node.js, in bytes, with the container's NODE_OPTIONS
kubectl exec <pod-name> -n <namespace> -c <container> -- node -e "console.log(require('v8').getHeapStatistics().heap_size_limit)"
```

Expected output: the maximum heap. Compare it with the container's `limits.memory` from Step 3. No option in the spec does not exclude one set in the image's entrypoint or a ConfigMap; the `jcmd` line shows the value in force. The `node -e` line starts a new process, so it does not show a flag given on the application's own command line.

## Causes

### Cause A: Memory limit set below the application's normal working set

**Statement:** The application container's `resources.limits.memory` is below its steady-state working-set size, so normal operation exceeds the limit and the kernel kills the container.

**Chain:**
- root: `resources.limits.memory` is sized below the application's steady-state working set.
- s1: that undersized limit becomes the container's cgroup limit, `memory.max` (v2) or `memory.limit_in_bytes` (v1).
- s2: memory use under normal load reaches the cgroup limit and the kernel cannot reclaim enough.
- s3: the cgroup OOM killer sends SIGKILL to a process of the container (from Kubernetes 1.28 on cgroup v2, to all of them); the status shows OOMKilled, exit code 137.
- s4: the working set is structural, so each restart is killed again (CrashLoopBackOff).
- D: container is OOMKilled (points at Symptom Recognition).

**Indicators:**
- root: [Step 9] the working set climbs to a level near the limit soon after each start and stays flat there under normal load
- s2: [Step 3] `kubectl top` shows the killed application container close to its `limits.memory` during normal load
- s4: [Symptom] restart counter climbs steadily without correlation to traffic spikes

**Interventions:**
- **remediation** (root): size the limit from the peak observed over 7 days plus 25-30% headroom (rule of thumb). A container that is being killed never shows its true peak: raise the limit first (mitigation), then measure.

  ```bash
  # PromQL: max_over_time(container_memory_working_set_bytes{pod=~"<deployment>-.*",namespace="<namespace>",container="<container>"}[7d])
  # Without -c the values go to EVERY container of the template, init containers and sidecars included
  kubectl set resources deployment/<deployment-name> -n <namespace> -c=<container> \
    --limits=memory=<peak-times-1.25> --requests=memory=<peak>
  ```

  **Risk:** Replaces every pod of the Deployment by a rolling update; a request that fits on no node leaves the new pods `Pending`. Undo with `kubectl rollout undo deployment/<deployment-name> -n <namespace>`. **Verification:** over 30 minutes of normal load, Step 3 shows the working set at least 20% below the new limit, and the new pods keep `RESTARTS=0`.
- **mitigation** (s1): raise the limit now to stop the kills while the right size is being confirmed.

  ```bash
  # Read the present values first (Step 3)
  kubectl set resources deployment/<deployment-name> -n <namespace> -c=<container> \
    --limits=memory=<new-limit> --requests=memory=<new-request>
  ```

  **Risk:** Same rollout and undo as above. A limit far above the request can starve other pods on the node, and it hides a leak for longer. **Duration:** Until the limit is sized from the observed peak. **Verification:** re-run Step 3; `usage / limit` for the container stays below 0.8 under normal load.

### Cause B: Application memory leak driving unbounded growth

**Statement:** Application code retains references (or fails to free native allocations), so the application container's working set grows steadily until it crosses the container limit.

**Chain:**
- root: application code retains references (unbounded caches, accumulating listeners, stuck pools) or fails to free native allocations.
- s1: memory grows with every request or background tick and GC cannot reclaim it.
- s2: the working set rises until it reaches `limits.memory`.
- s3: the cgroup OOM killer sends SIGKILL; the container exits 137, restarts with a fresh heap and the cycle repeats on a similar time scale.
- D: container is OOMKilled (points at Symptom Recognition).

**Indicators:**
- s2: [Step 9] the working set slopes upward over hours or days and does not fall when traffic does
- s1: [Step 6] application logs may show `GC overhead limit exceeded`, `Mark-sweep` lines or `OutOfMemoryError` shortly before termination
- s3: [Symptom] restart interval is roughly constant for a constant workload

**Interventions:**
- **remediation** (root): take a heap dump of the leaking process while it is large, find the retention path, fix the code, ship a new image.

  ```bash
  # Java: dump the LIVE heap first; any env change replaces the pod and the evidence. Needs a JDK, and tar for cp
  kubectl exec <pod-name> -n <namespace> -c <container> -- jcmd 1 GC.heap_dump /tmp/live.hprof
  kubectl cp <namespace>/<pod-name>:/tmp/live.hprof ./live.hprof -c <container>
  ```

  ```bash
  # Node.js: arm a signal handler (this rolls the Deployment), let the heap grow again, then signal it.
  # It replaces an existing NODE_OPTIONS: include the old value (kubectl set env ... --list)
  kubectl set env deployment/<deployment-name> -n <namespace> -c=<container> NODE_OPTIONS="--heapsnapshot-signal=SIGUSR2"
  kubectl exec <pod-name> -n <namespace> -c <container> -- kill -USR2 1   # only if node is PID 1
  # Writes Heap.<date>...heapsnapshot in the working directory
  kubectl cp <namespace>/<pod-name>:<workdir>/<file> ./heap.heapsnapshot -c <container>
  ```

  **Risk:** Both pause the application. The Java dump file grows with the heap and needs that room in `/tmp`. A Node.js snapshot needs about twice the heap in memory and can itself trigger the kill: take it on one replica, early in the growth. Dumps hold whatever was in memory, secrets included. Undo the env change with `kubectl rollout undo`. **Verification:** with the fixed image, Step 9 shows a plateau for 24 hours.
- **mitigation** (s2): restart the Deployment before the working set reaches the limit.

  ```bash
  kubectl rollout restart deployment/<deployment-name> -n <namespace>
  ```

  **Risk:** Replaces every pod; in-memory state and the evidence of the leak are lost for good. **Duration:** Until the leak has filled the limit again. **Verification:** Step 9 shows the working set back at its baseline.

### Cause C: Runtime heap sized larger than the container memory limit

**Statement:** A managed runtime's maximum heap (`-Xmx`, `--max-old-space-size`) is close to or above the container memory limit, leaving no room for non-heap memory.

**Chain:**
- root: the runtime's maximum heap (`-Xmx`, `--max-old-space-size`, or `MaxRAMPercentage` near 100) is at or near the container limit.
- s1: process memory = heap + off-heap (thread stacks, metaspace, code cache, native libraries, direct buffers).
- s2: a heap still within its maximum drives the total past `limits.memory`.
- s3: the cgroup OOM killer sends SIGKILL; the runtime logs no `OutOfMemoryError`, because from its view the heap was not full.
- D: container is OOMKilled (points at Symptom Recognition).

**Indicators:**
- root: [Step 10] the heap ceiling is above about 80% of the container's `limits.memory`
- s3: [Step 6] application logs show no `OutOfMemoryError` or GC overhead warning despite the OOMKilled status
- s2: [Step 3] `kubectl top` shows the container close to its limit

**Interventions:**
- **remediation** (root): give the heap a share of the limit, so that it follows the limit and leaves room for off-heap memory.

  ```bash
  # Java 11+. First remove any -Xmx or -XX:MaxHeapSize from the command, args, image or other variables:
  # MaxRAMPercentage is ignored while one is set. This replaces an existing JAVA_TOOL_OPTIONS:
  # include its old value (kubectl set env ... --list)
  kubectl set env deployment/<deployment-name> -n <namespace> -c=<container> \
    JAVA_TOOL_OPTIONS="-XX:MaxRAMPercentage=75.0"
  ```

  ```bash
  # Node.js: in MiB, about 75% of the limit (768 for 1Gi). Replaces an existing NODE_OPTIONS
  kubectl set env deployment/<deployment-name> -n <namespace> -c=<container> \
    NODE_OPTIONS="--max-old-space-size=768"
  ```

  **Risk:** Replaces every pod of the Deployment. A heap that is too small ends in `OutOfMemoryError` instead: start near 75% and tune from GC logs. Undo with `kubectl rollout undo deployment/<deployment-name> -n <namespace>`. **Verification:** Step 10 on a new pod shows a ceiling at or below 80% of `limits.memory`.
- **mitigation** (s2): raise the container limit above the present heap ceiling plus off-heap memory until the flags are changed.

  ```bash
  kubectl set resources deployment/<deployment-name> -n <namespace> -c=<container> \
    --limits=memory=<heap-ceiling-times-1.33> --requests=memory=<new-request>
  ```

  **Risk:** Replaces every pod; uses more node memory, and a request that fits on no node leaves pods `Pending`. Of no use while `MaxRAMPercentage` is near 100: the heap grows with the limit. Undo with `kubectl rollout undo`. **Duration:** Until the heap is sized. **Verification:** re-run Step 3 under load; usage stays below the limit.

### Cause D: Memory-backed emptyDir or tmpfs volume consuming RAM against the limit

**Statement:** A `medium: Memory` `emptyDir` volume (or other tmpfs mount inside the container) holds files in RAM, and that memory counts toward the container's cgroup limit although it is not part of the application's heap.

**Chain:**
- root: a `medium: Memory` `emptyDir` is present with no `sizeLimit`, or one too large for the container limit.
- s1: files written to the tmpfs take RAM charged to the cgroup of the container that writes them.
- s2: the cgroup's use rises toward `memory.max` even though the application heap is small.
- s3: it reaches the limit and the kernel kills a process of the container, typically the application; killing it does not free the files.
- D: container is OOMKilled (points at Symptom Recognition).

**Indicators:**
- root: [Step 8] the pod spec contains an `emptyDir` volume with `medium=Memory` and no `sizeLimit`, or one near the container limit
- s1: [Step 8] `df` shows that mount holding a large part of the container's `limits.memory`
- s2: [Step 7] supporting evidence only: the `Memory cgroup out of memory: Killed process` line shows `anon-rss` far below the limit. A container with several processes shows the same

**Interventions:**
- **remediation** (root): bound the tmpfs volume with `sizeLimit`, or move the files to disk-backed `emptyDir`.

  ```yaml
  # In the Deployment's pod template. Choose ONE form
  volumes:
    - name: scratch
      emptyDir:
        medium: Memory
        sizeLimit: 256Mi   # well below the container's memory limit
    # or, on the node's disk:
    # - name: scratch
    #   emptyDir: {}
  ```

  **Risk:** Applying it replaces every pod, and the files in the volume are lost. When the tmpfs is full, writes fail with `ENOSPC`: the application must handle that. The disk form is slower, writes the files to the node's disk (do not use it for secrets) and counts toward `ephemeral-storage` limits. Undo with `kubectl rollout undo`. **Verification:** Step 8 on a new pod shows the size limit, and Step 3 stays below `limits.memory` under sustained writes.
- **mitigation** (s1): put a `sizeLimit` on the existing volume, by name.

  ```bash
  # <volume-name> from Step 8; every other volume stays as it is
  kubectl patch deployment <deployment-name> -n <namespace> --type=strategic \
    -p='{"spec":{"template":{"spec":{"volumes":[{"name":"<volume-name>","emptyDir":{"medium":"Memory","sizeLimit":"256Mi"}}]}}}}'
  ```

  **Risk:** Same as above: a rolling update, the volume's files are lost, writes beyond the limit fail with `ENOSPC`. Undo with `kubectl rollout undo`. **Duration:** Until the application's use of the volume is sized. **Verification:** Step 8 on a new pod reports the `sizeLimit`.

### Cause E: Sidecar or init container killed at its own memory limit

**Statement:** A sidecar or init container (service-mesh proxy, logging agent, secrets injector) is itself OOMKilled because its own memory limit is too small for its load, while the application container stays below its limit.

**Chain:**
- root: the sidecar's or init container's limit (from the pod template, the injector's default or a `LimitRange` default) is below what it needs.
- s1: limits are enforced per container; the application's unused memory does not help the sidecar.
- s2: the sidecar's use grows with its load (connections, routes, log volume) to its own limit.
- s3: the kernel kills it there, and its own status shows `OOMKilled`; a pod whose init container is killed never starts.
- D: container is OOMKilled (points at Symptom Recognition).

**Indicators:**
- s3: [Step 1] the line with `reason=OOMKilled` names the sidecar or init container, not the application container
- root: [Step 4] that container has a small `limits.memory`, often one that is not in your manifest
- s2: [Step 3] its usage is close to its own limit while the application is below its limit

**Interventions:**
- **remediation** (root): set a limit sized from the sidecar's observed peak where that container is defined.

  ```yaml
  # Injected istio-proxy: add this container to the Deployment's pod template; image "auto" keeps the injected image.
  # A sidecar of your own template: change its resources there.
  spec:
    template:
      spec:
        containers:
          - name: istio-proxy
            image: auto
            resources:
              requests: {cpu: "<present-cpu-request>", memory: "<peak>"}
              limits: {cpu: "<present-cpu-limit>", memory: "<peak-times-1.25>"}
  ```

  **Risk:** Applying it replaces every pod of the Deployment. Too low a limit kills the proxy and cuts the pod's mesh traffic. Undo with `kubectl rollout undo`. The mesh-wide default (`global.proxy.resources` in Istio's install values) changes every injected pod: only the mesh's owner should change it. **Verification:** Step 4 on a new pod shows the new limit, and Step 1 no new kill.
- **mitigation** (s2): raise that container's limit now.

  ```bash
  # Container in the Deployment's own template
  kubectl set resources deployment/<deployment-name> -n <namespace> -c=<sidecar> \
    --limits=memory=<new-limit> --requests=memory=<new-request>
  # Injected istio-proxy: not in the template, so use annotations. Set both, above the values in Step 4
  kubectl patch deployment <deployment-name> -n <namespace> --type=merge \
    -p='{"spec":{"template":{"metadata":{"annotations":{"sidecar.istio.io/proxyMemory":"<new-request>","sidecar.istio.io/proxyMemoryLimit":"<new-limit>"}}}}}'
  ```

  **Risk:** Either command replaces every pod of the Deployment and uses more node memory. Undo with `kubectl rollout undo`. **Duration:** Until the limit is set in the manifest. **Verification:** re-run Steps 1 and 4 on a new pod.

### Cause F: Node out of memory, pod evicted or killed below its own limit

**Statement:** The node itself runs out of memory: the kubelet evicts the pod, or the kernel's node-level OOM killer kills a container first, although that container was below its own limit.

**Chain:**
- root: pods on the node use more memory than they requested (containers without limits, sidecars included), so the node is overcommitted.
- s1: `memory.available` crosses the kubelet's hard threshold (default 100Mi) and `MemoryPressure` becomes `True`.
- s2: the kubelet evicts pods: those over their requests first, by Priority, then by how far usage exceeds the request.
- s3: if memory runs out before it can, the kernel kills the container with the highest `oom_score`; on cgroup v2 that container too can show `OOMKilled`.
- D: container is killed, or its pod evicted (points at Symptom Recognition).

**Indicators:**
- s2: [Step 2] pod-level `Reason: Evicted` with message `The node was low on resource: memory`
- s3: [Step 7] the kernel line begins `Out of memory: Killed process`, without `Memory cgroup`; the Node has a `SystemOOM` event (Step 5)
- root: [Step 3] the container's working set was well below its own limit, or it has none

**Interventions:**
- **remediation** (root): make requests match real use, so that the scheduler stops overfilling nodes; add nodes if the cluster is then full.

  ```bash
  # Memory requested on the node, then its largest users
  kubectl describe node <node-name> | grep -A 12 "Allocated resources:"
  kubectl top pods -A --sort-by=memory | head -20
  # For each container that runs over its request
  kubectl set resources deployment/<deployment-name> -n <namespace> -c=<container> \
    --requests=memory=<observed-peak> --limits=memory=<peak-times-1.25>
  ```

  **Risk:** Replaces every pod of that Deployment; pods stay `Pending` where no node has room for the request. Undo with `kubectl rollout undo`. **Verification:** Step 5 shows `MemoryPressure=False`, and no new `Evicted` pods or `SystemOOM` events appear.
- **mitigation** (s1): move pods off the node. Only if other nodes have room for them.

  ```bash
  kubectl top node   # other nodes need room, else do not drain
  kubectl cordon <node-name>
  # Evicts EVERY pod except DaemonSet and mirror pods. See the list first
  kubectl drain <node-name> --ignore-daemonsets --dry-run=server
  kubectl drain <node-name> --ignore-daemonsets
  kubectl uncordon <node-name>   # once the cause is fixed
  ```

  **Risk:** Drain honours PodDisruptionBudgets and can wait on one. It stops at pods with `emptyDir` volumes: add `--delete-emptydir-data` only when that data may be lost for good. It stops at pods without a controller too: do not force it, they are not recreated. The moved pods can overload other nodes. `uncordon` undoes the cordon, not the evictions. **Duration:** Until requests or capacity are fixed. **Verification:** Step 5 shows `MemoryPressure` `False` (after 5 minutes by default).

### Cause Z: Unidentified

**Statement:** Diagnostic steps did not converge on a specific cause; the OOMKill cannot be attributed to a known pattern from Causes A–F.

**Chain:**
- root: the available evidence (limits, working-set trend, heap settings, volumes, node pressure, logs) does not isolate which path drove memory across the threshold.
- s1: the kernel killed the container with SIGKILL, but the driving path is unknown.
- D: container is OOMKilled (points at Symptom Recognition).

**Indicators:**
- root: [Default] OOMKilled is confirmed (Step 1, Step 2) but Causes A–F indicators do not match the gathered evidence

**Interventions:**
- **mitigation** (D): save the evidence and escalate to the application owner or the platform on-call. Do this before any restart: a new pod no longer has the killed container's status and logs.

  ```bash
  kubectl describe pod <pod-name> -n <namespace> > pod-describe.txt
  kubectl logs <pod-name> -n <namespace> -c <killed-container> --previous > previous.log
  kubectl get events -n <namespace> --sort-by='.lastTimestamp' -o wide > events.txt
  # SystemOOM (kubelet) and OOMKilling (node-problem-detector, if installed) are events of the Node
  kubectl get events -A --field-selector involvedObject.kind=Node,involvedObject.name=<node-name> -o wide > node-events.txt
  ```

  **Risk:** None to the workload: the commands only read. Logs can hold sensitive data. **Duration:** Evidence collection only; the container can be killed again meanwhile. **Verification:** the files above, the kernel line from Step 7 and the graph from Step 9 are attached to the incident, and the receiving engineer has acknowledged it.

## Prevention

- Set both `requests.memory` and `limits.memory` on every container — including sidecars and init containers. A `LimitRange` in each namespace gives containers without limits a default; choose the default with care, since injected sidecars and init containers receive it too.
- Use Guaranteed QoS (requests equal limits, CPU and memory, on every container) for tier-1 services. Avoid `BestEffort` (no requests, no limits) in production: any usage exceeds their zero requests, so they are among the first evicted under node memory pressure and carry the highest `oom_score_adj` (1000).
- For managed runtimes, tie the heap to the limit. Java 11+: `-XX:MaxRAMPercentage=75.0` and no `-Xmx` (container support is on by default). Node.js: `--max-old-space-size=<about 75% of the limit, in MiB>`. About 25% for non-heap memory is a starting point, not a rule.
- Size limits from observed peak, not from guesses. Take `max_over_time(container_memory_working_set_bytes{container="<container>"}[7d])` and add about 25%. The Vertical Pod Autoscaler in `updateMode: "Off"` can produce recommendations without changing pods.
- Alert before kill: fire a Prometheus alert when `container_memory_working_set_bytes` exceeds 85% of `container_spec_memory_limit_bytes` for 5m. Leave out containers whose limit metric is 0: they have no limit.
- Bound memory-backed volumes. Every `emptyDir` with `medium: Memory` must declare `sizeLimit`. Prefer disk-backed `emptyDir` for non-latency-critical scratch space.
- Cap each namespace's total with `ResourceQuota` (`limits.memory` and `requests.memory`), so that one team cannot claim the whole cluster's memory. A quota is per namespace, not per node.
- Track the `MemoryPressure` node condition in dashboards and page on transition to `True`. Cluster Autoscaler adds nodes for pods that cannot be scheduled, not for memory pressure, so it helps only where requests match real use.

## Sources

- [Kubernetes — Manage Resources for Containers](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/) — Priority 1. Per-container cgroup memory limits, `OOMKilled` with exit code 137, memory-backed `emptyDir` accounting.
- [Kubernetes — Assign Memory Resources to Containers and Pods](https://kubernetes.io/docs/tasks/configure-pod-container/assign-memory-resource/) — Priority 1. Detecting OOMKilled via `kubectl describe pod`, right-sizing requests and limits.
- [Kubernetes — Pod Lifecycle](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/) — Priority 1. Container states, restartPolicy, CrashLoopBackOff.
- [Kubernetes — Pod Quality of Service Classes](https://kubernetes.io/docs/concepts/workloads/pods/pod-qos/) — Priority 1. Guaranteed/Burstable/BestEffort criteria. Its eviction order is a simplification of the node-pressure page's rule.
- [Kubernetes — Node-Pressure Eviction](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/) — Priority 1. MemoryPressure condition, `memory.available` signal, hard/soft eviction thresholds, eviction order by usage over requests and Priority, node OOM behaviour and `oom_score_adj`.
- [Kubernetes — Debug Running Pods](https://kubernetes.io/docs/tasks/debug/debug-application/debug-running-pod/) — Priority 1. `kubectl debug` for pods and nodes, the `sysadmin` profile, cleaning up the debug pod.
- [Kubernetes — Debug Pods](https://kubernetes.io/docs/tasks/debug/debug-application/debug-pods/) — Priority 1. `kubectl describe pod` and the order of checks on a failing pod.
- [OpenJDK — the `java` command](https://docs.oracle.com/en/java/javase/17/docs/specs/man/java.html) — Priority 1 (vendor). `UseContainerSupport` (on by default), `MaxRAMPercentage`.
- [OpenJDK — the `jcmd` command](https://docs.oracle.com/en/java/javase/17/docs/specs/man/jcmd.html) — Priority 1 (vendor). `VM.flags`, `GC.heap_dump`.
- [Node.js — Command-line API](https://nodejs.org/api/cli.html) — Priority 1 (vendor). `--max-old-space-size`, `--heapsnapshot-signal`, `NODE_OPTIONS`.
- [Node.js — V8 API](https://nodejs.org/api/v8.html) — Priority 1 (vendor). `heap_size_limit`, the memory a heap snapshot needs.
- [Istio — Installing the Sidecar](https://istio.io/latest/docs/setup/additional-setup/sidecar-injection/) — Priority 1 (vendor). Injection at pod creation, `istio-proxy` with `image: auto`, proxy resource annotations.
- [Linux kernel — cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html) — Priority 1 (vendor). `memory.max`, `memory.oom.group`, `shmem` accounting of tmpfs.
