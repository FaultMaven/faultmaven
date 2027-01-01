---
id: "k8s-evicted-pods"
title: "Kubernetes Pod Eviction Due to Node Resource Pressure"
domain: compute
service: kubernetes
symptom_class: [oom, disk_full]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [eviction, resource-pressure, disk, memory, ephemeral-storage, qos, priority-class]
difficulty: intermediate
---

## Symptom Recognition

- Pods show `STATUS: Evicted` with `READY: 0/1` when running `kubectl get pods`.
- `kubectl describe pod <name>` shows `Status: Failed`, `Reason: Evicted`, and a `Message` field naming the starved resource, for example `The node was low on resource: memory. Threshold quantity: 100Mi, available: 56Mi.`, or a limit of the pod itself, for example `Usage of EmptyDir volume "cache" exceeds the limit "1Gi".`
- Node conditions report `True` for `MemoryPressure`, `DiskPressure`, or `PIDPressure` in `kubectl describe node`.
- Kubelet logs contain lines such as `Eviction manager: attempting to reclaim` (with `resourceName="memory"`) or `Eviction manager: must evict pod(s) to reclaim`; the node has an `EvictionThresholdMet` event.
- A Prometheus alert on `kube_pod_status_reason{reason="Evicted"} > 0` fires.
- Several pods on the same node fail within a short time; their controllers create replacements on other nodes, or the replacements stay `Pending`.

## Applicability

Applies to Kubernetes 1.24+ on any distribution (self-managed, EKS, GKE, AKS). Requires `kubectl` access with `get` and `describe` permissions on pods and nodes. Step 3 requires `metrics-server` for `kubectl top`. Steps 4 and 6 need a root shell on the node: SSH with `sudo`, or `kubectl debug node` with the `sysadmin` profile (`kubectl` 1.30 or later). Linux nodes only. Changing kubelet settings and creating PriorityClasses need the cluster administrator.

## Diagnostic Steps

### Step 1: Identify evicted pods and read the eviction message

```bash
kubectl get pods --all-namespaces --field-selector=status.phase=Failed | grep Evicted
kubectl describe pod <evicted-pod-name> -n <namespace>
```

Expected output: For a node-pressure eviction the `Message:` line names the starved resource — `memory`, `ephemeral-storage` (every disk-space signal), `inodes`, or `pids` — and, when known, the threshold and the available quantity. For a pod over its own ephemeral-storage limit or an emptyDir `sizeLimit`, the line names that limit instead.

### Step 2: Check node pressure conditions

```bash
kubectl get pod <evicted-pod-name> -n <namespace> -o jsonpath='{.spec.nodeName}'
kubectl describe node <node-name> | grep -A 15 "Conditions:"
```

Expected output: `MemoryPressure`, `DiskPressure`, and `PIDPressure` entries each showing `True` or `False` with the last transition time.

### Step 3: Check node resource allocation and actual usage

```bash
kubectl describe node <node-name> | grep -A 20 "Allocated resources:"
kubectl top node <node-name>
kubectl top pods --all-namespaces --sort-by=memory | head -20
```

Expected output: Allocation percentages for CPU and memory versus capacity, and per-pod memory usage ranked highest first.

### Step 4: Check disk usage on the node

```bash
# Root shell on the node; the files below are readable by root only
kubectl debug node/<node-name> -it --image=ubuntu --profile=sysadmin -- chroot /host
# then, on the node
df -h
df -hi
du -sh /var/log/pods/* 2>/dev/null | sort -rh | head -10
du -sh /var/lib/containerd/* 2>/dev/null | sort -rh | head -10
du -sh /var/lib/kubelet/pods/* 2>/dev/null | sort -rh | head -10
```

Expected output: Filesystem usage percentages per mount point and the top directories by size. By default the kubelet evicts when `nodefs` has less than 10% free (above 90% used), `imagefs` less than 15% free (above 85% used), or either has less than 5% of its inodes free. `kubectl debug` starts a privileged pod and leaves it behind: when the steps on the node are done, delete that `node-debugger-...` pod, and only that one. Under disk pressure the debug pod may itself be refused or evicted; use SSH then.

### Step 5: Check pod QoS class and ephemeral storage limits

```bash
kubectl get pod <evicted-pod-name> -n <namespace> -o jsonpath='{.status.qosClass}'
kubectl get pod <evicted-pod-name> -n <namespace> \
  -o jsonpath='{range .spec.containers[*]}{.name}{"\t"}{.resources}{"\n"}{end}'
kubectl get pod <evicted-pod-name> -n <namespace> \
  -o jsonpath='{.spec.volumes[*].emptyDir}'
```

Expected output: QoS class of `BestEffort`, `Burstable`, or `Guaranteed`, each container's name with its memory, CPU and ephemeral-storage requests and limits (`{}` if none), and the `sizeLimit` of any emptyDir volume that sets one.

### Step 6: Check kubelet eviction thresholds and eviction log

```bash
sudo cat /var/lib/kubelet/config.yaml | grep -A 10 eviction
sudo journalctl -u kubelet --since "1 hour ago" --no-pager | grep -i evict | tail -40
```

Expected output: `evictionHard` and `evictionSoft` keys with their threshold values if the operator set them (no output from the first command means the defaults apply: `memory.available<100Mi`, `nodefs.available<10%`, `nodefs.inodesFree<5%`, `imagefs.available<15%`, `imagefs.inodesFree<5%`; `evictionSoft` and `pid.available` have none), plus log lines listing the resource that triggered each eviction and the pod names.

### Step 7: Check pod priority class

```bash
kubectl get priorityclass
kubectl get pod <evicted-pod-name> -n <namespace> \
  -o jsonpath='{.spec.priorityClassName}'
# Priority of the pods on the same node
kubectl get pods --all-namespaces --field-selector spec.nodeName=<node-name> \
  -o custom-columns=NS:.metadata.namespace,NAME:.metadata.name,PRIORITY:.spec.priority,PHASE:.status.phase
```

Expected output: A list of PriorityClass objects with their numeric values, the priority class name of the evicted pod (empty string if none), and the numeric priority of every pod on the node.

## Causes

### Cause A: Node memory exhausted by Burstable or BestEffort pods

**Statement:** Pods that use more memory than they request (no request at all, or a limit far above the request) push the node below the kubelet's `memory.available` threshold; the kubelet evicts pods over their requests first, by Priority, then by how far usage exceeds the request.

**Chain:**
- root: Pods run as BestEffort or under-requested Burstable, so their actual memory use is not reserved against node capacity.
- s1: Unreserved working set grows and node `memory.available` falls below the kubelet hard threshold (default 100Mi).
- s2: The kubelet raises `MemoryPressure` and ranks the pods. Guaranteed pods and Burstable pods under their requests come last; QoS class only estimates this order.
- D: The selected pods are evicted with a `low on resource: memory` message (points at Symptom Recognition).

**Indicators:**
- root: [Step 5] the memory request is absent or well below the usage Step 3 shows.
- s1: [Step 3] node memory usage is near capacity.
- s2: [Step 2] `MemoryPressure` condition is `True`.
- D: [Step 1] `Message` contains `low on resource: memory`.

**Interventions:**
- **remediation** (root): Right-size the memory request and limit of each container that runs over its request, from the peak usage observed over days.

  ```bash
  # Without -c the values go to EVERY container of the pod template, sidecars included
  kubectl set resources deployment/<deployment-name> -n <namespace> -c=<container-name> \
    --requests=memory=<observed-peak> --limits=memory=<peak-plus-headroom>
  ```

  **Risk:** Replaces every pod of the Deployment by a rolling update. A limit below real use gets the container OOM-killed; a request no node can hold leaves pods `Pending`. Undo with `kubectl rollout undo deployment/<deployment-name> -n <namespace>`. **Verification:** `MemoryPressure` returns to `False` and no new `Evicted` pods appear.
- **mitigation** (root): Give the evicted workload a memory request that covers its present usage, so it is no longer over its request and ranked first.

  ```bash
  # Read the present values first (Step 5) and do not set lower ones
  kubectl patch deployment <deployment-name> -n <namespace> --type=strategic \
    -p='{"spec":{"template":{"spec":{"containers":[{"name":"<container-name>","resources":{"requests":{"memory":"<request>"},"limits":{"memory":"<limit>"}}}]}}}}'
  ```

  **Risk:** Starts a rolling update at once, on a cluster short of memory: new pods may stay `Pending`. Other pods on the node are then evicted instead. Undo with `kubectl rollout undo`. **Duration:** Until the node's workloads are right-sized. **Verification:** the new pods are `Running` and Step 5 shows the request.

---

### Cause B: Pod exceeds its ephemeral-storage limit

**Statement:** A container's writable layer and logs, or the pod's emptyDir volumes, grow past an `ephemeral-storage` limit or an emptyDir `sizeLimit`, and the kubelet evicts that pod at its next measurement although the node itself has free disk.

**Chain:**
- root: A container's ephemeral writes (writable layer, emptyDir, log files) grow past the declared limit.
- s1: The kubelet, scanning per-pod usage, finds the pod over its limit.
- D: The kubelet evicts the entire pod (all containers) with a message naming the limit that was exceeded (points at Symptom Recognition).

**Indicators:**
- root: [Step 5] a `limits.ephemeral-storage` or an emptyDir `sizeLimit` is set.
- s1: [Step 2] `DiskPressure` may be `False`: this is a per-pod limit, not a node signal.
- D: [Step 1] `Message` names a limit: `Pod ephemeral local storage usage exceeds the total limit of containers ...`, `Container <name> exceeded its local ephemeral storage limit ...` or `Usage of EmptyDir volume "<name>" exceeds the limit ...`. `The node was low on resource: ephemeral-storage` means node disk pressure instead.

**Interventions:**
- **remediation** (root): Find what consumes the storage and bound it in the application: rotate or delete its temporary files, write less to stdout, or move lasting data to a PersistentVolume.

  ```bash
  # On a running replica, before it is evicted
  kubectl exec -n <namespace> <running-pod-name> -c <container-name> -- du -sh /tmp /var/log /data
  # Then fix the image or the manifest, and roll it out
  kubectl edit deployment <deployment-name> -n <namespace>
  ```

  **Risk:** A change to the pod template replaces every pod of the Deployment; `emptyDir` contents of the replaced pods are lost. Undo with `kubectl rollout undo`. **Verification:** usage stays below the limit over the time the pod used to take to reach it, and no new eviction follows.
- **mitigation** (root): Raise the limit named in the message.

  ```bash
  # Container limit; <new-limit> is above the value Step 5 shows
  kubectl patch deployment <deployment-name> -n <namespace> --type=strategic \
    -p='{"spec":{"template":{"spec":{"containers":[{"name":"<container-name>","resources":{"limits":{"ephemeral-storage":"<new-limit>"}}}]}}}}'
  # If the message names an EmptyDir volume, raise that volume's emptyDir.sizeLimit with kubectl edit instead
  ```

  **Risk:** The pod can take more of the node's disk and bring the whole node under DiskPressure. Starts a rolling update at once; `emptyDir` contents are lost. Undo with `kubectl rollout undo`. **Duration:** Until the writer is fixed. **Verification:** the new pod runs without eviction.

---

### Cause C: Node filesystem full (DiskPressure from container logs or images)

**Statement:** Container logs, images, writable layers or emptyDir data fill the node filesystem past the kubelet's hard eviction threshold (default `nodefs.available<10%`, `imagefs.available<15%`), and the node reports DiskPressure and evicts several pods.

**Chain:**
- root: Logs, images, writable layers or emptyDir data grow faster than the kubelet cleans up.
- s1: `nodefs.available` (default 10%) or `imagefs.available` (default 15%) falls below its threshold.
- s2: The kubelet reports `DiskPressure`, removes dead containers and unused images, then evicts pods.
- D: Pods over their `ephemeral-storage` request go first, then by Priority, with a `low on resource: ephemeral-storage` message (points at Symptom Recognition).

**Indicators:**
- root: [Step 4] the filesystem holding `/var/lib/containerd`, `/var/lib/kubelet` or `/var/log/pods` is above 85-90% full, in bytes.
- s2: [Step 2] `DiskPressure` condition is `True`.
- D: [Step 1] `Message` begins `The node was low on resource: ephemeral-storage.` (the same text for `nodefs` and `imagefs`).

**Interventions:**
- **remediation** (root): Where container logs fill the disk, lower the kubelet's rotation limits. Set `ephemeral-storage` limits on pods that fill it otherwise.

  ```bash
  # On ONE node at a time. Defaults: containerLogMaxSize "10Mi", containerLogMaxFiles 5
  grep -i containerLog /var/lib/kubelet/config.yaml
  sudo cp /var/lib/kubelet/config.yaml /var/lib/kubelet/config.yaml.bak
  # Set values LOWER than the present ones, e.g. containerLogMaxFiles: 3
  sudoedit /var/lib/kubelet/config.yaml && sudo systemctl restart kubelet
  ```

  **Risk:** Less log history is kept. Pods run on through a kubelet restart, but a bad file stops the kubelet: restore the `.bak` and restart. `kubeadm upgrade` and managed node pools overwrite the file: change their source too. **Verification:** the node is `Ready`, `DiskPressure` is `False`.
- **mitigation** (s1): Stop new pods landing on the node, then remove the largest consumer that Step 4 shows.

  ```bash
  kubectl cordon <node-name>
  # Large journal: deletes its oldest archived files; copy them first if needed
  sudo journalctl --vacuum-size=500M
  # Large pod (its /var/log/pods directory is <namespace>_<pod>_<uid>)
  # No controller printed: do not delete the pod. Also prints its emptyDir volumes
  kubectl get pod <pod-name> -n <namespace> -o jsonpath='{.metadata.ownerReferences[*].kind} {.spec.volumes[*].emptyDir}'
  kubectl delete pod <pod-name> -n <namespace>
  kubectl uncordon <node-name>   # once DiskPressure is False
  ```

  **Risk:** Deleting a pod loses its logs and `emptyDir` data; neither deletion can be undone. Leave images and exited containers to the kubelet. **Duration:** Until the disk fills again; `DiskPressure` stays `True` for 5 minutes (default) after space recovers. **Verification:** `df -h` shows free space above the threshold.

---

### Cause D: Inode exhaustion on node filesystem

**Statement:** A workload that creates a very large number of small files exhausts the filesystem's inode table, triggering `nodefs.inodesFree` eviction even though disk space in bytes appears available.

**Chain:**
- root: A workload creates very many small files, consuming the filesystem's fixed inode table.
- s1: Free inodes run out while free bytes remain.
- s2: The kubelet detects `nodefs.inodesFree` below the threshold (default 5%) and raises `DiskPressure`.
- D: The kubelet evicts pods, lowest Priority first, with an `inodes` message (points at Symptom Recognition).

**Indicators:**
- s1: [Step 4] `df -hi` shows inode usage at or above 95% while `df -h` shows available space.
- s2: [Step 2] `DiskPressure` condition is `True`.
- D: [Step 1] `Message` contains `low on resource: inodes`.

**Interventions:**
- **remediation** (root): Find the pod that produces the files and change it to write fewer, or to delete them (common culprits: one log file per request, unmanaged temporary directories).

  ```bash
  # On the node: directories with the most files; the path holds the pod's UID
  sudo find /var/lib/kubelet/pods -xdev -printf '%h\n' | sort | uniq -c | sort -rn | head -10
  # Name of that pod
  kubectl get pods --all-namespaces --field-selector spec.nodeName=<node-name> \
    -o custom-columns=UID:.metadata.uid,NS:.metadata.namespace,NAME:.metadata.name | grep <uid>
  ```

  **Risk:** The commands only read. Rolling out the fixed application replaces its pods. **Verification:** `df -hi` stays level under load, and `DiskPressure` is `False`.
- **mitigation** (s1): Free inodes by deleting the pod that owns the files.

  ```bash
  # Files under /var/lib/kubelet/pods belong to a pod: never delete them by hand
  # No controller printed: do not delete the pod. Also prints its emptyDir volumes
  kubectl get pod <pod-name> -n <namespace> -o jsonpath='{.metadata.ownerReferences[*].kind} {.spec.volumes[*].emptyDir}'
  kubectl delete pod <pod-name> -n <namespace>
  # Files elsewhere, for example under /tmp on the node: list them only
  sudo find /tmp -xdev -type f -printf '%u %h\n' | sort | uniq -c | sort -rn | head -10
  ```

  Files that belong to no pod: the last command shows their user and directory. That owner decides what may go; this runbook gives no command that deletes them, because nothing on the node shows whether they are still needed.

  **Risk:** The pod's logs and `emptyDir` data are lost for good. **Duration:** Until the workload fills the table again. The kubelet checks every 10 seconds but keeps `DiskPressure` `True` for 5 minutes (default) after the inodes are back. **Verification:** `df -hi` shows inode usage well below 95%.

---

### Cause E: PID exhaustion from process-leaking workload

**Statement:** A container that leaks processes or threads uses up the node's process IDs; the kubelet evicts pods on its `pid.available` threshold, where one is configured, and new processes fail to start on the node.

**Chain:**
- root: A container starts processes or threads without ending or reaping them, and no per-pod PID limit stops it.
- s1: The node's task count nears the lower of `pid_max` and `threads-max`, and `pid.available` falls below its threshold (none by default: it must be set in `evictionHard` or `evictionSoft`).
- s2: The kubelet raises `PIDPressure`; fork calls begin to fail with EAGAIN.
- D: The kubelet evicts pods, lowest Priority first, with a `low on resource: pids` message (points at Symptom Recognition).

**Indicators:**
- D: [Step 1] `Message` contains `low on resource: pids`.
- s2: [Step 2] `PIDPressure` condition is `True`.

**Interventions:**
- **remediation** (root): Fix the application so that it reaps its children, and cap the PIDs of every pod with the kubelet's `podPidsLimit` (default -1, no limit). The cluster administrator decides; a `LimitRange` cannot set it.

  ```bash
  # PIDs of one container (cgroup v2); stay well above the sum for the busiest pod
  kubectl exec <pod-name> -n <namespace> -- cat /sys/fs/cgroup/pids.current
  # kubeadm clusters: under data.kubelet add, for example, podPidsLimit: 4096
  kubectl edit configmap kubelet-config -n kube-system
  # Then on ONE node at a time. This overwrites config.yaml, local edits included
  sudo cp /var/lib/kubelet/config.yaml /var/lib/kubelet/config.yaml.bak
  sudo kubeadm upgrade node phase kubelet-config
  sudo systemctl restart kubelet
  ```

  **Risk:** A pod that needs more PIDs than the limit can no longer start processes. Undo: remove the key and repeat, or restore the `.bak` and restart the kubelet. Running pods continue through the restart uncapped; only pods created after it get the limit. Managed node pools: use the provider's node configuration. **Verification:** the node is `Ready` and its `config.yaml` holds the value.
- **mitigation** (s1): Find the leaking pod and delete it to release its PIDs.

  ```bash
  # On the node: most threads, then parents of zombie children
  ps -eo pid,ppid,nlwp,user,cmd --sort=-nlwp | head -10
  ps -eo ppid,stat | grep ' Z' | sort | uniq -c | sort -rn | head -5
  cat /proc/<pid>/cgroup   # the path normally holds the pod's UID
  # No controller printed: do not delete the pod. Also prints its emptyDir volumes
  kubectl get pod <offending-pod-name> -n <namespace> -o jsonpath='{.metadata.ownerReferences[*].kind} {.spec.volumes[*].emptyDir}'
  kubectl delete pod <offending-pod-name> -n <namespace>
  ```

  **Risk:** The pod's logs and `emptyDir` data are lost for good. **Duration:** Until its replacement has leaked as much. **Verification:** the task count (`/proc/loadavg`, after the slash) falls; `PIDPressure` returns to `False` about 5 minutes later.

---

### Cause F: Low-priority pod evicted due to PriorityClass assignment

**Statement:** When a node is under resource pressure, a pod with a low or absent PriorityClass is evicted before higher-priority pods of the same group: among pods whose usage exceeds their requests (memory, disk), or among all pods (inodes, PIDs).

**Chain:**
- root: The pod has a low or absent PriorityClass (absent means priority 0, unless a class with `globalDefault: true` exists).
- s1: The node comes under pressure and the kubelet ranks pods: first by whether usage exceeds requests, then by Priority, then by usage over requests (for inodes and PIDs, by Priority first).
- s2: Within its group this pod ranks ahead of pods with a higher Priority.
- D: The low-priority pod is evicted (points at Symptom Recognition).

**Indicators:**
- root: [Step 7] the evicted pod has no PriorityClass, or a lower value than others.
- s2: [Step 7] pods that stayed on the node have higher PriorityClass values.
- D: [Step 1] the message names the starved node resource. This Cause explains only why this pod was chosen; the shortage of that resource has its own cause, to be worked as well.

**Interventions:**
- **remediation** (root): Define PriorityClasses and assign them on purpose, so that batch work is evicted before production services. The cluster administrator creates them: they are cluster-wide.

  ```yaml
  # priority-classes.yaml; compare the values with `kubectl get priorityclass` first
  apiVersion: scheduling.k8s.io/v1
  kind: PriorityClass
  metadata:
    name: service-critical
  value: 1000
  globalDefault: false
  description: "Production-facing services"
  ---
  apiVersion: scheduling.k8s.io/v1
  kind: PriorityClass
  metadata:
    name: batch-low
  value: 100
  globalDefault: false
  description: "Background batch jobs, evicted first"
  ```

  ```bash
  kubectl apply -f priority-classes.yaml
  ```

  **Risk:** Creating a class changes no running pod. Pods that use it may preempt (evict) lower-priority pods anywhere in the cluster when they do not fit; `preemptionPolicy: Never` prevents that. Undo: take the class off the workloads, then delete it. **Verification:** new pods show the expected `.spec.priorityClassName`.
- **mitigation** (root): Give the workload a higher, existing PriorityClass.

  ```bash
  # The class must exist (kubectl get priorityclass): with a missing class every new pod is rejected
  kubectl patch deployment <deployment-name> -n <namespace> --type=strategic \
    -p='{"spec":{"template":{"spec":{"priorityClassName":"<existing-class>"}}}}'
  ```

  **Risk:** Starts a rolling update at once; the new pods may preempt lower-priority ones, and other pods are evicted instead. Undo with `kubectl rollout undo`. **Duration:** Until the node shortage is fixed. **Verification:** Step 7 on a new pod shows the class.

---

### Cause Z: Unidentified

**Statement:** The eviction trigger cannot be conclusively identified from available diagnostic data.

**Chain:**
- root: The eviction message is missing (pod deleted before inspection) or the triggering signal resolved before diagnostics ran, so no cause can be confirmed.
- D: An eviction is observed without a matching resource signal or node condition (points at Symptom Recognition).

**Indicators:**
- root: [Default] None of the above causes match the observed eviction message or node conditions.

**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot — kubelet logs, eviction events, and node describe output — and escalate to the infrastructure SME.

  ```bash
  # On the node: kubelet log from the time of the eviction
  sudo journalctl -u kubelet --since "2 hours ago" --no-pager > /tmp/kubelet-$(hostname).log
  # From your workstation. Events expire (1 hour by default), so save them first
  kubectl get events --all-namespaces --sort-by='.lastTimestamp' | grep -i evict > evict-events.txt
  kubectl describe node <node-name> > node-describe-<node-name>.txt
  ```

  **Risk:** None to the workload: the commands only read, and write local files. **Duration:** Diagnostic collection only; no runtime changes. **Verification:** Escalation ticket created with log artifacts attached; monitor the node for 30 minutes for recurrence of eviction events.

## Prevention

Set memory and CPU requests and limits on every container. Use `Guaranteed` QoS (requests equal limits) for production services to minimize eviction risk. A `LimitRange` sets defaults for the containers of one namespace that declare none; it applies to pods created after it. Choose values that fit the namespace's workloads: a default memory limit that is too low gets containers OOM-killed.

```yaml
apiVersion: v1
kind: LimitRange
metadata:
  name: default-limits
  namespace: <namespace>
spec:
  limits:
  - type: Container
    defaultRequest:
      cpu: "100m"
      memory: "128Mi"
    default:
      cpu: "500m"
      memory: "512Mi"
```

Set `ephemeral-storage` requests and limits for pods writing temporary data:

```yaml
resources:
  requests:
    ephemeral-storage: "500Mi"
  limits:
    ephemeral-storage: "2Gi"
```

Reserve system resources in the kubelet configuration, so that the scheduler does not hand all of a node's capacity to pods. The values are examples; they lower the node's allocatable capacity:

```yaml
systemReserved:
  cpu: "100m"
  memory: "256Mi"
  ephemeral-storage: "1Gi"
kubeReserved:
  cpu: "100m"
  memory: "256Mi"
  ephemeral-storage: "1Gi"
```

Configure kubelet log rotation to prevent log accumulation from triggering DiskPressure:

```yaml
# defaults are "10Mi" and 5; choose values that fit the node's disk
containerLogMaxSize: "10Mi"
containerLogMaxFiles: 3
```

Cap the processes of each pod with the kubelet's `podPidsLimit`. If you set any `evictionHard` value, for example `pid.available`, list every signal you rely on: changing one value sets the unlisted ones to zero instead of their defaults.

Define a PriorityClass hierarchy so low-value batch workloads are evicted before production services. Cluster Autoscaler adds nodes when pods cannot be scheduled for lack of requested resources; it does not react to usage or to node pressure, so it helps only where requests match real use.

Monitor with Prometheus alerts:

```yaml
- alert: PodEvicted
  expr: kube_pod_status_reason{reason="Evicted"} > 0
  for: 1m
  labels:
    severity: warning
  annotations:
    summary: "Pod {{ $labels.namespace }}/{{ $labels.pod }} was evicted"

- alert: NodeMemoryPressure
  expr: kube_node_status_condition{condition="MemoryPressure",status="true"} == 1
  for: 5m
  labels:
    severity: warning
  annotations:
    summary: "Node {{ $labels.node }} has memory pressure"

- alert: NodeDiskPressure
  expr: kube_node_status_condition{condition="DiskPressure",status="true"} == 1
  for: 5m
  labels:
    severity: warning
  annotations:
    summary: "Node {{ $labels.node }} has disk pressure"
```

Delete evicted pod objects once their messages have been read, one namespace at a time. Deletion is permanent and erases the eviction message, so save the list first:

```bash
kubectl get pods -n <namespace> --field-selector=status.phase=Failed -o json | \
  jq -r '.items[] | select(.status.reason=="Evicted") | [.metadata.name, .spec.nodeName, .status.message] | @tsv' \
  > evicted-<namespace>.tsv
cut -f1 evicted-<namespace>.tsv | while read -r name; do kubectl delete pod "$name" -n <namespace>; done
```

## Sources

- [Kubernetes: Node-pressure Eviction](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/) — Priority 1. Eviction signals, hard and soft thresholds, pod selection order, kubelet configuration, filesystem topology (nodefs/imagefs/containerfs), memory.available calculation, PID pressure.
- [Kubernetes: Pod Quality of Service Classes](https://kubernetes.io/docs/concepts/workloads/pods/pod-qos/) — Priority 1. QoS class criteria (Guaranteed, Burstable, BestEffort). Its eviction order is a simplification; the node-pressure page gives the kubelet's rule.
- [Kubernetes: Manage Resources for Containers](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/) — Priority 1. Ephemeral-storage requests and limits, emptyDir sizeLimit, pod eviction on ephemeral-storage limit breach, memory-backed emptyDir volumes.
- [Kubernetes: Process ID Limits And Reservations](https://kubernetes.io/docs/concepts/policy/pid-limiting/) — Priority 1. `podPidsLimit`, PID-based eviction, no `pids` in `LimitRange`.
- [Kubernetes: Pod Priority and Preemption](https://kubernetes.io/docs/concepts/scheduling-eviction/pod-priority-preemption/) — Priority 1. PriorityClass values, missing classes, `preemptionPolicy`.
- [Kubernetes: Logging Architecture](https://kubernetes.io/docs/concepts/cluster-administration/logging/) — Priority 1. `containerLogMaxSize`, `containerLogMaxFiles`, log rotation by the kubelet.
- [Kubernetes: Garbage Collection](https://kubernetes.io/docs/concepts/architecture/garbage-collection/) — Priority 1. Image and container clean-up by the kubelet; warning against external tools.
- [Kubernetes: Reconfiguring a kubeadm cluster](https://kubernetes.io/docs/tasks/administer-cluster/kubeadm/kubeadm-reconfigure/) — Priority 1. Changing the kubelet configuration on every node.
- [Kubernetes source: kubelet eviction helpers](https://github.com/kubernetes/kubernetes/blob/master/pkg/kubelet/eviction/helpers.go) — Priority 1. Eviction message strings and the resource named for each signal.
