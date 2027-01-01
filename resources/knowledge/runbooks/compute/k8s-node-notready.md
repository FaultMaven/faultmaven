---
id: "k8s-node-notready"
title: "Kubernetes Node NotReady"
domain: compute
service: kubernetes
symptom_class: [node_failure]
severity: critical
scope: global
version: "2.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [kubernetes, nodes, kubelet, resource-pressure, containerd, certificates]
difficulty: intermediate
---

## Symptom Recognition

Node reports `NotReady` status in `kubectl get nodes` output. The `Ready` condition is either `Unknown`: no kubelet heartbeat for `node-monitor-grace-period` (default 50 seconds from Kubernetes 1.32, 40 seconds up to 1.31), and the node is tainted `node.kubernetes.io/unreachable`; or `False`: the kubelet still reports but is unhealthy (for example its container runtime is down), and the taint is `node.kubernetes.io/not-ready`. After the toleration period (default 300 seconds) the pods on the node are evicted: Deployment pods are replaced on other nodes, StatefulSet pods are not replaced while the old pod object exists. Specific observable signals:

- `kubectl get nodes` shows `STATUS: NotReady` for one or more nodes.
- `kubectl describe node <name>` shows `Ready: Unknown` with reason `NodeStatusUnknown` and message `Kubelet stopped posting node status.`
- Or it shows `Ready: False` with reason `KubeletNotReady` and a message such as `container runtime is down` or `PLEG is not healthy`.
- Pods on the node may show `Terminating` without progressing.
- Alertmanager fires `KubernetesNodeNotReady` alert (if configured).

## Applicability

Applies to Kubernetes 1.24+ clusters on any distribution (kubeadm, EKS, GKE, AKS, k3s, self-managed). The file paths in Steps 7–8 (`/etc/kubernetes/kubelet.conf`, `/var/lib/kubelet/pki/`, `/etc/kubernetes/pki/ca.crt`), the kubelet config path `/var/lib/kubelet/config.yaml` and the certificate fix in Cause F are kubeadm's; on other distributions read the kubelet's paths from its command line (`--kubeconfig`, `--config`), and on managed node groups replace the node. Steps 1–3 require only `kubectl` access with `get`/`describe` rights on `nodes` and `pods`. Steps 4–8 require SSH access to the affected node and root or sudo privileges. Tools needed: `kubectl`, `systemctl`, `journalctl`, `openssl`, `crictl`, `df`, `free`, `ps`, `curl`.

## Diagnostic Steps

### Step 1: Identify NotReady nodes and review conditions

```bash
kubectl get nodes -o wide
kubectl describe node <node-name>
```

Expected output: `STATUS` column shows `NotReady`. The `Conditions` block in `describe` shows `Ready: Unknown` (kubelet silent) or `Ready: False` (kubelet reporting but unhealthy). Note the last heartbeat timestamp, the message of the `Ready` condition and which pressure conditions are `True`. When the kubelet is silent every condition reads `Unknown`, so an `Unknown` pressure condition is not a sign of pressure.

### Step 2: Inspect node events and applied taints

```bash
kubectl get events --field-selector involvedObject.kind=Node,involvedObject.name=<node-name> --sort-by='.lastTimestamp'
kubectl get node <node-name> -o jsonpath='{.spec.taints}' | python3 -m json.tool
```

Expected output: Events such as `"Node <name> status is now: NodeNotReady"`. Taints include `node.kubernetes.io/unreachable:NoExecute` when `Ready` is `Unknown`, or `node.kubernetes.io/not-ready:NoExecute` when it is `False`.

### Step 3: Check pod impact on the affected node

```bash
kubectl get pods --all-namespaces --field-selector spec.nodeName=<node-name> -o wide
kubectl get pods --all-namespaces --field-selector spec.nodeName=<node-name> | grep -E 'Terminating|Unknown'
```

Expected output: List of pods. Pods on an unreachable node show `Terminating` or `Unknown` after the toleration period and stay in the API until the kubelet responds again, the Node object is deleted, or they are force-deleted. Deployment pods are replaced on other nodes; a StatefulSet pod is not replaced while the old pod object exists.

Do not force-delete a StatefulSet pod while its node may still be running: the old container can keep running beside its replacement with the same identity, which can lose data and cannot be undone. If the node is confirmed dead (powered off or permanently disconnected), delete the Node object instead; if it is only partitioned, restore the network.

### Step 4: Check kubelet service status on the node

```bash
sudo systemctl status kubelet
sudo journalctl -u kubelet -n 200 --no-pager
```

Expected output: `Active: active (running)` when healthy. Stopped kubelet shows `inactive (dead)` or `failed`. Journal reveals the last error: certificate expiry (`x509: certificate has expired` or `Unauthorized`), API server unreachable (`connection refused`, `context deadline exceeded`), PLEG unhealthy (`PLEG is not healthy`), or container runtime failure (`failed to connect to containerd`).

### Step 5: Check container runtime health

```bash
sudo systemctl status containerd
sudo journalctl -u containerd -n 100 --no-pager
sudo crictl ps
sudo crictl info
```

Expected output: `Active: active (running)` for containerd. `crictl ps` lists running containers. A failed runtime shows errors such as `failed to connect to containerd.sock` or `CRI v1 runtime API is not implemented`. If containerd is down, the kubelet cannot manage pods and reports NotReady.

### Step 6: Check node resource usage

```bash
df -h
df -hi
free -h
cat /proc/loadavg
cat /proc/sys/kernel/pid_max /proc/sys/kernel/threads-max
uptime
dmesg | tail -30
```

Expected output: `df -h` shows filesystem utilization percentages; with the default thresholds DiskPressure is set when the kubelet's filesystem (usually holding `/var/lib/kubelet`) has less than 10% of its space or 5% of its inodes free, or the image filesystem less than 15% of its space. `free -h` shows available memory; MemoryPressure is set by default below 100Mi available. In `/proc/loadavg` the number after the slash in the fourth field is the count of processes and threads that exist now; compare it with the lower of `pid_max` and `threads-max`. `dmesg` may reveal OOM kills or hardware errors.

### Step 7: Test network connectivity from the node to the API server

```bash
grep server /etc/kubernetes/kubelet.conf
nslookup <api-server-host>    # only if the server: line holds a name, not an IP
curl -k https://<api-server-ip>:6443/livez
ping -c 3 <api-server-ip>
ip route show
```

Expected output: `curl` returns `ok` (any HTTP answer, even 401 or 403, proves the path is open), `nslookup` resolves, `ping` succeeds. Failures indicate a network partition, firewall rule, or routing change between the node and the control plane. A successful ping with a failed `curl` suggests a firewall or TLS issue on port 6443.

### Step 8: Check kubelet certificate validity

```bash
sudo openssl x509 -in /var/lib/kubelet/pki/kubelet-client-current.pem -noout -dates
sudo openssl x509 -in /var/lib/kubelet/pki/kubelet.crt -noout -dates 2>/dev/null
sudo openssl x509 -in /etc/kubernetes/pki/ca.crt -noout -dates
```

Expected output: `notAfter` dates in the future for healthy certs. If `notAfter` is in the past, the certificate has expired and the kubelet cannot authenticate to the API server. The kube-apiserver log then contains `x509: certificate has expired or is not yet valid`.

## Causes

### Cause A: Kubelet process stopped or crashed

**Statement:** The kubelet systemd service exited or was killed, so the node stopped sending heartbeats to the API server.

**Chain:**
- root: The kubelet systemd service exited (panic, config error, or failed upgrade) and did not come back.
- s1: The kubelet stops posting Node status and renewing its kube-node-lease Lease, which it normally does every 10 seconds.
- s2: After `node-monitor-grace-period` (default 50s from Kubernetes 1.32, 40s up to 1.31) the node controller marks `Ready: Unknown` and taints the node.
- D: The node reports NotReady (Symptom).

**Indicators:**
- root: [Step 4] `systemctl status kubelet` shows `Active: failed` or `Active: inactive (dead)`; journal shows `kubelet.service: Main process exited`; [Step 6] `dmesg` shows no OOM kill of the kubelet (if it does, the cause is memory exhaustion).
- s2: [Step 1] `Ready: Unknown` with reason `NodeStatusUnknown`.

**Interventions:**
- **mitigation** (root): restart the kubelet to restore heartbeats.

  ```bash
  sudo systemctl restart kubelet
  sudo systemctl status kubelet
  ```

  **Risk:** Low. Nothing is deleted, and containers keep running under the container runtime while the kubelet restarts; the kubelet exits again if its config is still broken. **Duration:** Usually about a minute until the node is Ready. **Verification:** `kubectl get node <node-name>` shows `Ready` and stays so.
- **remediation** (root): find and fix the underlying exit cause so the kubelet stays up.

  ```bash
  # The kubelet has no dry-run or validate flag; the journal names the error or the rejected config field
  sudo journalctl -u kubelet -n 500 --no-pager | grep -iE "error|panic|fatal|failed to|invalid"
  # If a config field is rejected: keep a copy, correct the field (or restore the previous file), restart
  sudo cp -a /var/lib/kubelet/config.yaml /var/lib/kubelet/config.yaml.bak
  sudo systemctl restart kubelet
  ```

  **Risk:** Low. Undo a config edit by restoring the `.bak` copy and restarting the kubelet. **Verification:** `kubectl get node <node-name>` shows `Ready`; `kubectl get lease <node-name> -n kube-node-lease -o jsonpath='{.spec.renewTime}'` is within the last 15 seconds.

---

### Cause B: Container runtime (containerd) crashed or is unresponsive

**Statement:** The containerd runtime crashed or hung, so the kubelet, itself still running, lost the CRI connection and reports the node as not ready.

**Chain:**
- root: containerd crashed or became unresponsive on the node.
- s1: The kubelet loses the CRI socket and cannot list pods, create containers, or get PLEG events.
- s2: The kubelet reports `Ready: False` (`container runtime is down` or `PLEG is not healthy`), and the node gets the `not-ready` taint.
- D: The node reports NotReady (Symptom).

**Indicators:**
- root: [Step 5] `systemctl status containerd` shows `Active: failed` or `Active: inactive`, or `crictl ps` fails or hangs.
- s2: [Step 1] `Ready: False` with reason `KubeletNotReady` and a message naming the container runtime or PLEG; [Step 4] kubelet journal shows the same.

**Interventions:**
- **mitigation** (root): restart containerd, then the kubelet, to re-establish the CRI connection.

  ```bash
  systemctl show containerd -p KillMode    # expect KillMode=process
  sudo systemctl restart containerd
  sudo systemctl restart kubelet
  ```

  **Risk:** Low to medium. With `KillMode=process` (containerd's documented unit setting) running containers stay up; with any other value the restart can kill every container on the node. No container can be started or inspected until containerd is back. **Duration:** Usually a few minutes until the node is Ready. **Verification:** `sudo crictl ps` lists running containers; the node is `Ready`.
- **remediation** (root): if containerd repeatedly fails to start, leave its data directory alone, take the node out of service and rebuild or replace it.

  ```bash
  sudo journalctl -u containerd -n 500 --no-pager > containerd-journal.txt
  kubectl cordon <node-name>
  # Evicts EVERY pod except DaemonSet and mirror pods. See the list first
  kubectl drain <node-name> --ignore-daemonsets --dry-run=server
  kubectl drain <node-name> --ignore-daemonsets --timeout=120s
  ```

  **Risk:** High for data kept on the node. Drain stops at pods with `emptyDir` volumes; a rebuild loses that data and everything else on the node's disks (`hostPath`, local volumes) for good. The owners of those pods decide and copy what matters first; only with their agreement add `--delete-emptydir-data`. Drain waits for pods to stop, which a dead runtime may not confirm, so it can time out; then power the node off. Whoever runs the machines confirms that it is off and decides the delete; only then `kubectl delete node <node-name>`. It cannot be undone: all the node's pods are removed from the API, and if the machine still runs, two pods hold one identity (split brain, data loss). `kubectl uncordon` undoes the cordon only. Never delete or edit files under `/var/lib/containerd`, `meta.db` included: containerd warns against tampering with it. **Verification:** workloads run on other nodes; the new node is `Ready`.

---

### Cause C: Node disk pressure (filesystem full or near-full)

**Statement:** The node's root or data filesystem reached the kubelet eviction threshold, triggering DiskPressure and eventually preventing kubelet from writing state files.

**Chain:**
- root: A node filesystem filled toward capacity (logs, images, ephemeral data).
- s1: `nodefs.available` falls below its threshold (default 10%) or `imagefs.available` below its own (15%); the kubelet sets `DiskPressure: True`, deletes unused images and evicts pods.
- s2: At 100% full, kubelet cannot write its own state files or container logs and becomes unresponsive.
- D: The node transitions to NotReady (Symptom).

**Indicators:**
- s1: [Step 1] `kubectl describe node` shows `DiskPressure: True`.
- root: [Step 6] `df -h` shows 90%+ used on the kubelet's filesystem or 85%+ on the one holding images, or `df -hi` shows 95%+ of inodes used.

**Interventions:**
- **mitigation** (root): find what filled the disk, then free space by pruning unused images and old journal files.

  ```bash
  sudo sh -c 'du -xsh /var/log/* /var/lib/containerd /var/lib/kubelet' | sort -rh | head -10
  sudo crictl rmi --prune
  # Deletes the oldest archived journal files for good; copy out what the investigation needs first
  sudo journalctl --vacuum-size=500M
  ```

  **Risk:** Medium. Pruned images are pulled again at next use, so one no longer in its registry is lost. Vacuumed journals cannot be recovered. Do not remove exited containers by hand: that destroys the logs of crashed containers, and Kubernetes advises against external garbage collection (the kubelet does it every minute). Never delete files under `/var/lib/containerd` or `/var/lib/kubelet`. **Duration:** DiskPressure clears up to 5 minutes after space is freed (`evictionPressureTransitionPeriod` default). **Verification:** `df -h` shows usage below the eviction threshold and `DiskPressure` is `False`.
- **remediation** (root): bound what grew: container logs in the kubelet config, pod scratch space with limits.

  ```yaml
  # /var/lib/kubelet/config.yaml; defaults are 10Mi and 5 files, about 50Mi per container
  containerLogMaxSize: "10Mi"
  containerLogMaxFiles: 3
  ```

  Values above the defaults raise the cap. For `emptyDir` and writable-layer growth set `resources.limits.ephemeral-storage` on the workload; the kubelet evicts a pod that exceeds it.

  **Risk:** Low. Needs `sudo systemctl restart kubelet`; rotated-out log lines are gone, so ship logs off the node first. Undo by restoring the old values and restarting. **Verification:** `kubectl describe node <node-name> | grep DiskPressure` shows `False` and disk usage stays level.

---

### Cause D: Node memory pressure (OOM or MemoryPressure eviction)

**Statement:** The node exhausted available memory, causing the Linux OOM killer to terminate kubelet or containerd, or triggering the kubelet's MemoryPressure eviction path.

**Chain:**
- root: A workload or process drove node memory toward exhaustion.
- s1: `memory.available` falls below its threshold (default 100Mi); the kubelet sets `MemoryPressure: True` and evicts pods, first those using more than their requests, then by priority.
- s2: If the kernel OOM killer fires first, it kills the kubelet or containerd process, immediately stopping heartbeats.
- D: The node transitions to NotReady (Symptom), bypassing the eviction path if OOM-killed.

**Indicators:**
- s1: [Step 1] `kubectl describe node` shows `MemoryPressure: True` (`Unknown` only means the kubelet is silent).
- s2: [Step 6] `dmesg | grep -i "oom"` shows `oom-kill` entries naming `kubelet` or `containerd`; `free -h` shows near-zero `available`.

**Interventions:**
- **mitigation** (s2): restart the OOM-killed processes, runtime first, and identify the memory consumer.

  ```bash
  sudo systemctl restart containerd
  sudo systemctl restart kubelet
  kubectl top pods --all-namespaces --sort-by=memory | head -20
  ```

  **Risk:** Low to medium. Running containers survive the containerd restart only if its unit has `KillMode=process` (`systemctl show containerd -p KillMode`). The OOM cycle repeats while the consumer runs. **Duration:** Minutes, until the consumer grows again. **Verification:** `free -h` shows healthy `available` memory; node returns `Ready`.
- **remediation** (root): bound workload memory and reserve memory for node daemons.

  ```bash
  # Size from the observed peak; the values are examples
  kubectl set resources deployment/<name> -n <namespace> -c=<container> --limits=memory=512Mi --requests=memory=256Mi
  ```

  ```yaml
  # /var/lib/kubelet/config.yaml, then restart the kubelet. List every evictionHard signal:
  # once one is set, those left out become 0 (never evict) instead of keeping their default
  systemReserved:
    memory: "256Mi"
  kubeReserved:
    memory: "256Mi"
  evictionHard:
    memory.available: "200Mi"
    nodefs.available: "10%"
    nodefs.inodesFree: "5%"
    imagefs.available: "15%"
    imagefs.inodesFree: "5%"
  ```

  **Risk:** Medium. `set resources` restarts the Deployment's pods, and a limit below real use gets them OOM-killed; undo with `kubectl rollout undo`. Reservations shrink allocatable memory: change one node at a time; undo by restoring the old file and restarting the kubelet. **Verification:** `MemoryPressure` is `False`; `dmesg | grep -i oom` shows no new entries.

---

### Cause E: Network partition between node and API server

**Statement:** A firewall rule change, routing failure, or physical network fault severed connectivity between the node and the Kubernetes API server, blocking kubelet heartbeats.

**Chain:**
- root: A firewall, routing, or physical fault severed the node-to-API-server TCP path (HTTPS port 6443).
- s1: The running kubelet cannot renew its Lease or post status; it retries with backoff but cannot reach the server.
- s2: The node controller receives no heartbeat and marks `Ready: Unknown` after the grace period; local containers keep running.
- D: The node reports NotReady (Symptom).

**Indicators:**
- root: [Step 7] `curl -k https://<api-server-ip>:6443/livez` from the node times out or is refused, while the API server answers from elsewhere; `ping` may fail or show high loss.
- s1: [Step 4] the kubelet is `active (running)` and its journal contains `connection refused`, `i/o timeout` or `context deadline exceeded` contacting the API server.

**Interventions:**
- **mitigation** (root): inspect node firewall and routing to locate the blocked path.

  ```bash
  sudo iptables -S | grep -E '6443|DROP|REJECT'
  ip route show
  traceroute <api-server-ip>
  ```

  **Risk:** None; these commands only read. Do not force-delete the node's pods meanwhile: their containers may still be running. **Duration:** Until the path is found. **Verification:** the blocking rule, route or hop is identified.
- **remediation** (root): take the blocking rule, route or hop to the network owner; this runbook gives no command that opens a firewall or changes a route.

  ```bash
  # Read only: the evidence the network owner needs
  sudo iptables -S | grep -E '6443|DROP|REJECT'
  ip route show
  ```

  **Risk:** None: the commands only read. Removing a firewall rule can open traffic that someone blocked on purpose, and a wrong route can cut off the node, an SSH session included: the network owner decides and makes the change, in the firewall or network configuration so that it survives a reboot. **Verification:** after that change, `curl -k https://<api-server-ip>:6443/livez` returns `ok`; the node becomes `Ready`.

---

### Cause F: Expired kubelet client certificate

**Statement:** The kubelet's TLS client certificate expired, so it cannot authenticate to the API server even though it is running and the network is reachable.

**Chain:**
- root: Client certificate rotation is disabled or its CSRs are not approved, so the kubelet client cert passed its expiry date.
- s1: The API server rejects the kubelet's calls, logging `x509: certificate has expired or is not yet valid`.
- s2: Heartbeats stop reaching the control plane even though the kubelet process keeps running.
- D: The node reports NotReady (Symptom).

**Indicators:**
- root: [Step 8] `kubelet-client-current.pem` shows `notAfter` in the past.
- s1: [Step 4] kubelet journal shows `Unauthorized` or certificate-expired errors, while [Step 7] `curl` reaches the API server.

**Interventions:**
- **mitigation** (root): on kubeadm, issue the node a new kubelet kubeconfig. `kubeadm certs renew all` does not renew this certificate.

  ```bash
  # 1. Failed node: back up, then (only if the copy worked) remove the old credentials
  sudo sh -c 'mkdir -p -m 700 /root/kubelet-old && cp -a /etc/kubernetes/kubelet.conf /var/lib/kubelet/pki/kubelet-client* /root/kubelet-old/ && rm /etc/kubernetes/kubelet.conf /var/lib/kubelet/pki/kubelet-client*'
  # 2. Control-plane node holding /etc/kubernetes/pki/ca.key:
  sudo kubeadm kubeconfig user --org system:nodes --client-name system:node:<node-name> > kubelet.conf
  # 3. Correct the cluster name and server in it, copy it to /etc/kubernetes/kubelet.conf on the failed node, then there:
  sudo systemctl restart kubelet
  # 4. When kubelet-client-current.pem exists again, replace client-certificate-data and client-key-data in kubelet.conf by
  #    client-certificate: /var/lib/kubelet/pki/kubelet-client-current.pem
  #    client-key: /var/lib/kubelet/pki/kubelet-client-current.pem
  sudo systemctl restart kubelet
  ```

  **Risk:** Medium. Step 1 removes the node's credentials (undo from `/root/kubelet-old`). The new file holds a private key: copy it securely and delete other copies. On EKS, GKE or AKS replace the node instead. **Duration:** Permanent if rotation works. **Verification:** Step 8 shows `notAfter` in the future; the node is `Ready`.
- **remediation** (root): make rotation work so the certificate renews itself.

  ```bash
  sudo grep rotateCertificates /var/lib/kubelet/config.yaml    # must be true; restart the kubelet after a change
  kubectl get csr --sort-by='.metadata.creationTimestamp' | tail -5
  ```

  **Risk:** Low. Approve a `Pending` CSR by hand only if its requestor is this `system:node:<node-name>`: approval grants that identity. **Verification:** new `kubernetes.io/kube-apiserver-client-kubelet` CSRs show `Approved,Issued` (kube-controller-manager approves them when `system:nodes` is bound to the `selfnodeclient` ClusterRole).

---

### Cause G: Node PID pressure (process ID exhaustion)

**Statement:** The number of processes and threads on the node approached the kernel limit (`pid_max`), triggering PIDPressure or preventing new process creation.

**Chain:**
- root: A PID leak (zombie processes, runaway forking or thread growth in a workload) drove the task count toward `pid_max`.
- s1: If an `evictionHard` `pid.available` threshold is configured (none is by default), the kubelet sets `PIDPressure: True` below it and evicts pods.
- s2: At exhaustion the kubelet and runtime cannot create processes or threads, stall, and heartbeats stop.
- D: The node transitions to NotReady (Symptom).

**Indicators:**
- s1: [Step 1] `kubectl describe node` shows `PIDPressure: True` (only where a threshold is configured).
- root: [Step 6] the task count in `/proc/loadavg` is within 10% of the lower of `pid_max` and `threads-max`.

**Interventions:**
- **mitigation** (root): find the process that leaks tasks and stop it.

  ```bash
  # Processes with the most threads, then zombies with their parent PID
  ps -eo pid,ppid,nlwp,user,comm --sort=-nlwp | head -10
  ps -eo pid,ppid,stat,comm | awk '$3 ~ /^Z/'
  # Identify the process before stopping it
  ps -o pid,ppid,user,args -p <pid>
  sudo kill <pid>
  ```

  **Risk:** Medium. The process loses its in-memory state; this cannot be undone. A zombie cannot be killed: stop its parent, and init then reaps it. Stop only a workload's own process, never PID 1, `kubelet`, `containerd` or a `containerd-shim`. Use `kill -9` only if it ignores plain `kill`: it gets no chance to clean up. Deleting the leaking pod is safer where the API still works. **Duration:** Until the workload leaks again; PIDPressure clears up to 5 minutes after the count falls. **Verification:** the task count is well below the limit.
- **remediation** (root): cap PIDs per pod and reserve PIDs for system processes.

  ```yaml
  # /var/lib/kubelet/config.yaml, then restart the kubelet. Numbers are examples.
  podPidsLimit: 4096    # default -1: no per-pod limit
  systemReserved:
    pid: "1000"
  # List every evictionHard signal: once one is set, those left out become 0 (never evict)
  evictionHard:
    pid.available: "500"
    memory.available: "100Mi"
    nodefs.available: "10%"
    nodefs.inodesFree: "5%"
    imagefs.available: "15%"
    imagefs.inodesFree: "5%"
  ```

  **Risk:** Medium. A pod that needs more than `podPidsLimit` fails to create processes: check the largest workload first and change one node at a time. Undo by restoring the old file and restarting the kubelet. **Verification:** the task count stays level; `PIDPressure` is `False`.

---

### Cause Z: Unidentified

**Statement:** The node is NotReady but the cause does not match any specific pattern in this runbook.

**Chain:**
- root: An out-of-runbook condition (kernel panic, hardware fault, cloud instance health failure, severe clock skew, or an NPD-detected kernel bug) is degrading the node.
- D: The node reports NotReady (Symptom).

**Indicators:**
- root: [Default] None of the above Cause A–G indicators match.

**Interventions:**
- **mitigation** (D): capture a diagnostic snapshot, stop new pods landing on the node, then drain it and escalate to the infrastructure SME.

  ```bash
  # On the node, if it still answers
  sudo dmesg | tail -100
  sudo journalctl -k -n 200
  # From a workstation
  kubectl cluster-info dump --namespaces kube-system > kube-system-dump.txt
  kubectl cordon <node-name>
  # Evicts EVERY pod except DaemonSet and mirror pods. See the list first
  kubectl drain <node-name> --ignore-daemonsets --dry-run=server
  kubectl drain <node-name> --ignore-daemonsets --timeout=120s
  ```

  **Risk:** Medium. Drain evicts the node's pods. It stops at pods with `emptyDir` volumes: the owners of those pods decide, and only with their agreement add `--delete-emptydir-data`, which deletes that data for good. It stops at pods without a controller too: do not force it, they are not recreated. `kubectl uncordon <node-name>` makes the node schedulable again but brings no pod back. If the kubelet is unreachable, drain cannot confirm that pods stopped: they stay `Terminating`, may still be running, and the command times out. **Duration:** Minutes, depending on pod count and grace periods. **Verification:** workloads run on other nodes; the node is investigated or replaced before uncordoning. Also gather the cloud provider's instance status page for the SME.

## Prevention

Configure Prometheus alerts to catch node health degradation before it becomes NotReady:

```yaml
groups:
  - name: kubernetes-node-health
    rules:
      - alert: KubernetesNodeNotReady
        expr: kube_node_status_condition{condition="Ready",status="true"} == 0
        for: 2m
        labels:
          severity: critical
        annotations:
          summary: "Node {{ $labels.node }} is NotReady"
      - alert: KubernetesNodeDiskPressure
        expr: kube_node_status_condition{condition="DiskPressure",status="true"} == 1
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "Node {{ $labels.node }} has DiskPressure"
      - alert: KubernetesNodeMemoryPressure
        expr: kube_node_status_condition{condition="MemoryPressure",status="true"} == 1
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "Node {{ $labels.node }} has MemoryPressure"
      - alert: KubernetesNodeDiskUsageHigh
        expr: (node_filesystem_size_bytes{mountpoint="/"} - node_filesystem_avail_bytes{mountpoint="/"}) / node_filesystem_size_bytes{mountpoint="/"} > 0.85
        for: 10m
        labels:
          severity: warning
        annotations:
          summary: "Node {{ $labels.node }} disk usage above 85%"
```

Reserve system resources in kubelet configuration to prevent workloads from starving node daemons. List every `evictionHard` signal: once one is set, those left out become 0 (never evict). Change one node at a time and keep the old file. On kubeadm also change the `kubelet-config` ConfigMap: `kubeadm upgrade` overwrites the local file from it. The amounts are examples:

```yaml
# /var/lib/kubelet/config.yaml
systemReserved:
  cpu: "100m"
  memory: "256Mi"
  ephemeral-storage: "1Gi"
  pid: "1000"
kubeReserved:
  cpu: "100m"
  memory: "256Mi"
  ephemeral-storage: "1Gi"
evictionHard:
  memory.available: "200Mi"
  nodefs.available: "10%"
  nodefs.inodesFree: "5%"
  imagefs.available: "15%"
  imagefs.inodesFree: "5%"
  pid.available: "500"
rotateCertificates: true
containerLogMaxSize: "10Mi"
containerLogMaxFiles: 3
```

Deploy Node Problem Detector to surface hardware and kernel issues proactively. The example manifest is a privileged DaemonSet pinned to an old image (`v0.1`): set a current release before applying it:

```bash
curl -fLo node-problem-detector.yaml https://k8s.io/examples/debug/node-problem-detector.yaml
kubectl apply -f node-problem-detector.yaml
```

Use PodDisruptionBudgets and topology spread constraints to ensure single-node failures do not cause service outages:

```yaml
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: app-pdb
spec:
  minAvailable: 2
  selector:
    matchLabels:
      app: my-app
```

## Sources

- [Kubernetes: Troubleshooting Clusters](https://kubernetes.io/docs/tasks/debug/debug-cluster/) — Priority 1. Official diagnostic guide for node and cluster issues; node SSH steps, kubelet checks.
- [Kubernetes: Node Status](https://kubernetes.io/docs/reference/node/node-status/) — Priority 1. Official reference for node condition types, heartbeat intervals, lease objects, and grace period timings.
- [Kubernetes: Nodes](https://kubernetes.io/docs/concepts/architecture/nodes/) — Priority 1. Node architecture, taint application on NotReady, eviction rate controls, capacity vs allocatable resources.
- [Kubernetes: Troubleshooting kubeadm](https://kubernetes.io/docs/setup/production-environment/tools/kubeadm/troubleshooting-kubeadm/) — Priority 1. Recovery from a failed kubelet client certificate rotation (`kubeadm kubeconfig user`).
- [Kubernetes: Node-pressure Eviction](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/) — Priority 1. Eviction signals, default hard thresholds, eviction order, and what happens to signals left out of `evictionHard`.
- [Kubernetes: Force Delete StatefulSet Pods](https://kubernetes.io/docs/tasks/run-application/force-delete-stateful-set-pod/) — Priority 1. Pods on unreachable nodes and the risk of force deletion.
- [Kubernetes: Process ID Limits and Reservations](https://kubernetes.io/docs/concepts/policy/pid-limiting/) — Priority 1. `podPidsLimit` and PID reservations.
- [containerd: Operations Guide](https://github.com/containerd/containerd/blob/main/docs/ops.md) — Priority 1. `KillMode=process`, and the warning against tampering with containerd's root and state directories.
