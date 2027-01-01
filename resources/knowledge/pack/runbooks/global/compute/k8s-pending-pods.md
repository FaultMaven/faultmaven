---
id: k8s-pending-pods
title: "Kubernetes Pods Stuck in Pending State"
domain: compute
service: kubernetes
symptom_class:
  - scheduling_failure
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
  - scheduler
  - pending
  - scheduling
  - taints
  - affinity
  - pvc
  - quota
difficulty: intermediate
---

# Kubernetes Pods Stuck in Pending State

## Symptom Recognition

- `kubectl get pods` reports `STATUS: Pending` and `READY: 0/N` for the affected pod, with `AGE` increasing while the pod never transitions to `ContainerCreating` or `Running` (e.g. `my-app-abc123-xyz   0/1   Pending   0   15m`).
- `kubectl describe pod` shows a `FailedScheduling` event from `default-scheduler` (or the named scheduler in use) under the `Events` table, with a `Message` beginning `0/N nodes are available:` followed by a comma-separated list of predicate failures.
- Common scheduler message tails include `Insufficient cpu`, `Insufficient memory`, `Insufficient ephemeral-storage`, `node(s) didn't match Pod's node affinity/selector`, `node(s) had untolerated taint`, `node(s) were unschedulable` (cordoned), `pod has unbound immediate PersistentVolumeClaims`, `node(s) exceed max volume count`, `node(s) didn't match pod anti-affinity rules`, `node(s) didn't satisfy existing pods anti-affinity rules`, `node(s) didn't match pod topology spread constraints`, and `node(s) didn't have free ports for the requested pod ports`.
- For ResourceQuota rejection the pod is never created in the first place: the controller (Deployment/ReplicaSet/StatefulSet) records a `FailedCreate` event with message `pods "<name>" is forbidden: exceeded quota: <quota-name>, requested: ..., used: ..., limited: ...`, and `kubectl get pods -n <namespace>` shows fewer replicas than desired with no Pending pod at all.
- For scheduling gates the pod status is the literal string `SchedulingGated`, not `Pending`, and the scheduler emits no `FailedScheduling` event because the pod has not yet entered the scheduling queue.
- The pod's `.status.conditions[?(@.type=="PodScheduled")].status` is `False` with `reason: Unschedulable` for genuine scheduler failures, or `reason: SchedulingGated` for gated pods.

## Applicability

- Kubernetes 1.24 or newer on any distribution (vanilla, EKS, GKE, AKS, OpenShift, k3s). Scheduling gates exist from 1.26 (alpha, feature gate `PodSchedulingReadiness` off by default), are on by default from 1.27 (beta) and GA from 1.30; Cause H does not apply to 1.24–1.25.
- Requires `kubectl` access with `get` and `list` verbs on `pods`, `nodes`, `persistentvolumeclaims`, `persistentvolumes`, `storageclasses`, `resourcequotas`, `limitranges`, and `events` in the target namespace, plus cluster-wide `get` on `nodes` and `storageclasses`.
- `kubectl top nodes` and `kubectl top pods` require the `metrics-server` add-on to be installed and healthy in `kube-system`.
- Inspection of the scheduler itself (`kubectl logs -n kube-system -l component=kube-scheduler`) requires access to the `kube-system` namespace and assumes a self-hosted scheduler; on managed services (EKS, GKE, AKS) the scheduler is hidden and only its events are visible.
- Modifying node labels, taints, or cordoning needs write access to `nodes` (typically a cluster-admin or platform-operator role). Restarting a static-Pod scheduler needs root on the control-plane node.

## Diagnostic Steps

### Step 1: Confirm pod is Pending and capture age

```bash
kubectl get pod <pod-name> -n <namespace> -o wide
```

Expected output: a row showing `STATUS: Pending` (or `SchedulingGated`) with `READY: 0/N`, no `NODE` assigned (`<none>`), and an `AGE` value. A pod Pending for more than 1-2 minutes is not transient — it has a structural scheduling constraint.

### Step 2: Read FailedScheduling event message verbatim

```bash
kubectl describe pod <pod-name> -n <namespace>
```

Expected output: an `Events` table at the bottom of the description containing one or more `Warning  FailedScheduling  default-scheduler  ...` lines. The Message field is the scheduler's verdict and is the single most important diagnostic; it begins `0/N nodes are available:` and lists every failing predicate (e.g. `0/5 nodes are available: 2 Insufficient cpu, 3 node(s) had untolerated taint {dedicated: gpu}`). Record the full message string.

### Step 3: Capture the scheduling condition in structured form

```bash
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{range .status.conditions[*]}{.type}{"  "}{.status}{"  "}{.reason}{"  "}{.message}{"\n"}{end}'
```

Expected output: one line per condition. The `PodScheduled  False  Unschedulable  <message>` line confirms the scheduler rejected the pod and repeats the predicate-failure list machine-readably. `PodScheduled  False  SchedulingGated` indicates `.spec.schedulingGates` is non-empty.

### Step 4: List node allocatable vs requested resources

```bash
kubectl describe nodes | grep -E "^Name:|Allocated resources|cpu  |memory  " -A 1
kubectl top nodes
```

Expected output: per-node `Allocated resources` block showing `Requests` and `Limits` totals as both absolute values and percentages of allocatable. `kubectl top nodes` shows actual live usage. A node with `cpu  Requests: 95%` or `memory  Requests: 100%` cannot fit additional CPU/memory requests; live usage from `kubectl top` is informational only — the scheduler decides on requests, not usage.

### Step 5: List node taints

```bash
kubectl get nodes -o custom-columns=NAME:.metadata.name,TAINTS:.spec.taints,READY:.status.conditions[?\(@.type==\"Ready\"\)].status
```

Expected output: each node's name, its taints array (key/value/effect tuples or `<none>`), and Ready status. Well-known taints to recognize: `node.kubernetes.io/not-ready:NoSchedule`, `node.kubernetes.io/unschedulable:NoSchedule` (cordoned), `node.kubernetes.io/disk-pressure:NoSchedule`, `node.kubernetes.io/memory-pressure:NoSchedule`, `node.kubernetes.io/pid-pressure:NoSchedule`, `node-role.kubernetes.io/control-plane:NoSchedule`.

### Step 6: List node labels and the pod's affinity/nodeSelector requirements

```bash
kubectl get nodes --show-labels
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{"nodeSelector="}{.spec.nodeSelector}{"\nnodeAffinity="}{.spec.affinity.nodeAffinity}{"\ntopologySpreadConstraints="}{.spec.topologySpreadConstraints}{"\n"}'
```

Expected output: per-node label map, followed by the pod's `nodeSelector`, `nodeAffinity` (with `requiredDuringSchedulingIgnoredDuringExecution` and `preferredDuringSchedulingIgnoredDuringExecution` arrays), and `topologySpreadConstraints`. Cross-check: does at least one node satisfy every key/operator/value in `requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms`?

### Step 7: List PVCs referenced by the pod and their bind status

```bash
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{range .spec.volumes[?(@.persistentVolumeClaim)]}{.persistentVolumeClaim.claimName}{"\n"}{end}'
kubectl get pvc -n <namespace>
kubectl describe pvc <pvc-name> -n <namespace>
```

Expected output: list of PVC names referenced by the pod, then the PVC table showing `STATUS` (`Bound`, `Pending`, or `Lost`) and `STORAGECLASS`, then a detailed description with `Events` showing `ProvisioningFailed`, `WaitForFirstConsumer`, `FailedBinding`, or `Successfully provisioned volume`.

### Step 8: Check ResourceQuota and LimitRange in the namespace

```bash
kubectl describe resourcequota -n <namespace>
kubectl describe limitrange -n <namespace>
kubectl get events -n <namespace> --field-selector reason=FailedCreate --sort-by='.lastTimestamp' | tail -20
```

Expected output: per-quota `Used` vs `Hard` columns for `requests.cpu`, `requests.memory`, `limits.cpu`, `limits.memory`, `pods`, `count/*`, etc. Any row where `Used` equals or would exceed `Hard` blocks new pods. The `FailedCreate` events from controllers carry the exact admission error string `pods "<name>" is forbidden: exceeded quota: <quota>, requested: ..., used: ..., limited: ...`.

### Step 9: Verify the kube-scheduler is running and processing the pod

```bash
kubectl get pods -n kube-system -l component=kube-scheduler
kubectl get lease kube-scheduler -n kube-system -o jsonpath='{.spec.holderIdentity}{"  "}{.spec.renewTime}{"\n"}'
kubectl logs -n kube-system -l component=kube-scheduler --tail=100 | grep -i "<pod-name>\|FailedScheduling\|error"
kubectl get events --all-namespaces --field-selector source=default-scheduler --sort-by='.lastTimestamp' | tail -20
```

Expected output: the scheduler pod row should show `Running` with `READY: 1/1` (every replica, in an HA control plane). The lease names the active scheduler and when it last renewed: a live leader renews every few seconds. The logs should contain a recent line referencing the pending pod. No scheduler events cluster-wide for any recent pod points at the scheduler itself. On managed services (EKS, GKE, AKS) the scheduler pod is not visible; rely on the lease and the events query instead.

### Step 10: Check hostPort conflicts and volume-attachment limits

```bash
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{range .spec.containers[*].ports[*]}{.hostPort}{"  "}{.protocol}{"\n"}{end}'
kubectl get pods --all-namespaces -o jsonpath='{range .items[*].spec.containers[*].ports[?(@.hostPort)]}{.hostPort}{"  "}{end}' | tr ' ' '\n' | sort | uniq -c | sort -rn | head -20
```

Expected output: the pod's declared `hostPort` values (if any), then a frequency table of hostPort usage across the cluster. A hostPort claimed on every eligible node will surface as `node(s) didn't have free ports for the requested pod ports` in the Step 2 scheduler message.

## Causes

### Cause A: No node has enough unallocated CPU or memory for the pod's requests

**Statement:** The pod's aggregate `resources.requests.cpu` or `resources.requests.memory` exceeds the remaining unallocated capacity on every node, so the scheduler's `NodeResourcesFit` filter eliminates all candidates.

**Chain:**
- root: the pod's CPU/memory requests exceed remaining unallocated headroom on every node
- s1: the `NodeResourcesFit` predicate rejects each node (request > node allocatable minus already-bound requests)
- s2: zero candidate nodes survive filtering, so the scheduler emits `FailedScheduling` with `Insufficient cpu`/`Insufficient memory`
- D: the pod stays Pending and is never bound to a node (Symptom Recognition)

**Indicators:**
- s2: [Step 2] scheduler event message contains `Insufficient cpu` or `Insufficient memory`
- root: [Step 4] on every node, allocatable minus the CPU or memory requests already allocated is less than the pod's request (the scheduler decides on requests, not `kubectl top` live usage)

**Interventions:**
- **remediation** (root): add capacity, or right-size requests from observed usage so the pod fits within some node's headroom.

  ```bash
  # Option 1: add a node, by hand or through the Cluster Autoscaler. Is one running, and why has it not scaled up?
  kubectl get pods -A | grep -i cluster-autoscaler
  kubectl logs -n <autoscaler-namespace> <cluster-autoscaler-pod> --tail=50 | grep -i "scale up\|unschedulable"
  # Option 2: right-size the named container from observed usage (Prometheus / kubectl top history)
  kubectl set resources deployment/<deployment-name> -n <namespace> -c <container-name> \
    --requests=cpu=<right-sized-cpu>,memory=<right-sized-mem>
  kubectl rollout status deployment/<deployment-name> -n <namespace>
  ```

  **Risk:** Option 2 changes the pod template, so every pod of the Deployment is replaced by a rolling update; undo with `kubectl rollout undo deployment/<deployment-name> -n <namespace>`. **Verification:** re-run Step 1; the pod is assigned a `NODE` and reaches `Running`.
- **mitigation** (s1): lower the requests of the named container so the pod fits an existing node's headroom for now.

  ```bash
  kubectl set resources deployment/<deployment-name> -n <namespace> -c <container-name> \
    --requests=cpu=<lower-cpu>,memory=<lower-mem>
  ```

  **Risk:** Every pod of the Deployment is replaced by a rolling update; without `-c` every container, sidecars included, gets these requests. With requests below real use the pod gets less CPU time under contention, and is among the first candidates for eviction under node memory pressure. Undo with `kubectl rollout undo`. **Duration:** Until capacity is added; permanent only if sized from observed peak usage with headroom. **Verification:** re-run Step 1; the pod reaches `Running`.

### Cause B: No node carries labels that satisfy the pod's nodeSelector or required node affinity

**Statement:** The pod's `spec.nodeSelector` or `nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution` specifies label keys/values that no node in the cluster has, so the scheduler filters every node out before scoring.

**Chain:**
- root: the pod's `nodeSelector`/required `nodeAffinity` names label keys/values that no node carries
- s1: both are hard predicates, so every node lacking a matching label/value is filtered out
- s2: zero nodes pass, so the scheduler emits `node(s) didn't match Pod's node affinity/selector` (the same string for both)
- D: the pod stays Pending and is never bound to a node (Symptom Recognition)

**Indicators:**
- s2: [Step 2] scheduler event message contains `node(s) didn't match Pod's node affinity/selector`
- root: [Step 6] no node in `kubectl get nodes --show-labels` satisfies every key/value pair in the pod's `nodeSelector` and any one of its required `nodeSelectorTerms` (common shapes: `nodepool=gpu` with no GPU pool, a drained zone, or a selector on a deprecated label such as `beta.kubernetes.io/arch`)

**Interventions:**
- **remediation** (root): correct a wrong key or value, provision a matching node pool, or relax the affinity from required to preferred.

  ```bash
  kubectl edit deployment <deployment-name> -n <namespace>
  # To relax: move each term of requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms into
  # preferredDuringSchedulingIgnoredDuringExecution as a list item:
  #   - weight: 100
  #     preference: {matchExpressions: [...]}
  # The two fields have different shapes; a plain rename is not valid
  kubectl rollout status deployment/<deployment-name> -n <namespace>
  ```

  **Risk:** Every pod of the Deployment is replaced by a rolling update. A preferred rule lets the pod run on a node without the property: do not relax a rule that protects hardware needs, data locality, or isolation. Undo with `kubectl rollout undo deployment/<deployment-name> -n <namespace>`. **Verification:** re-run Step 1; the pod is assigned a `NODE`.
- **mitigation** (root): label an existing node so it satisfies the pod's selector.

  ```bash
  # ONLY if the node really has the property the label stands for
  kubectl label node <node-name> <key>=<value>
  ```

  **Risk:** Every other workload that selects this label can now run there too, and a label on a node without the property (e.g. `nodepool=gpu` on a non-GPU node) lets scheduling succeed and the workload fail at runtime. Get the node owner's agreement. Undo with `kubectl label node <node-name> <key>-`; pods already placed stay. **Duration:** Until the node is replaced: a new node does not carry the label. **Verification:** re-run Step 1; the pod is assigned that `NODE`.

### Cause C: Every candidate node has a NoSchedule taint the pod does not tolerate

**Statement:** All nodes that would otherwise be feasible carry a `NoSchedule` or `NoExecute` taint (or are cordoned), and the pod's `tolerations` do not match that taint's key, value and effect.

**Chain:**
- root: every otherwise-feasible node carries a `NoSchedule`/`NoExecute` taint the pod's `tolerations` do not match, or is cordoned
- s1: the `TaintToleration` (or `NodeUnschedulable`) predicate filters out each such node
- s2: zero nodes survive, so the scheduler emits `untolerated taint`, or `node(s) were unschedulable` for cordoned nodes
- D: the pod stays Pending and is never bound to a node (Symptom Recognition)

**Indicators:**
- s2: [Step 2] scheduler event message contains `untolerated taint`, or `node(s) were unschedulable` (cordoned)
- root: [Step 5] every node listed shows at least one `NoSchedule`/`NoExecute` taint that the pod's `tolerations` do not match (dedicated pools, control-plane-only nodes, pressure taints, cordons)

**Interventions:**
- **remediation** (root): add a toleration for the taint, if its owner agrees that this workload may run on those nodes.

  ```bash
  # Read the current tolerations first
  kubectl get deployment <deployment-name> -n <namespace> -o jsonpath='{.spec.template.spec.tolerations}'
  # Append one that matches the taint from Step 5
  kubectl patch deployment <deployment-name> -n <namespace> --type=json \
    -p='[{"op":"add","path":"/spec/template/spec/tolerations/-","value":{"key":"<taint-key>","operator":"Equal","value":"<taint-value>","effect":"<taint-effect>"}}]'
  ```

  If the Deployment has no `tolerations`, the append is rejected: use the path `/spec/template/spec/tolerations` with `"value":[{...}]`. On an existing list that form replaces every toleration.

  **Risk:** Every pod is replaced by a rolling update; undo with `kubectl rollout undo deployment/<deployment-name> -n <namespace>`. Do not tolerate pressure or `not-ready` taints: they mark an unhealthy node. **Verification:** re-run Step 1; the pod is assigned a `NODE`.
- **mitigation** (root): reopen one node: uncordon it, or remove a taint that was only a stopgap.

  ```bash
  # Cordoned node, ONLY once its maintenance is finished
  kubectl uncordon <node-name>
  # Leftover custom taint, ONLY with its owner's agreement
  kubectl taint nodes <node-name> <key>=<value>:<taint-effect>-
  ```

  **Risk:** The node opens to every pod the taint kept away. Pressure and `not-ready` taints are set by the control plane from the node's condition: repair the node instead. Undo with `kubectl cordon <node-name>` or the same taint command without the final `-`; pods placed meanwhile stay, unless the effect is `NoExecute`. **Duration:** Until the workload's placement is settled. **Verification:** re-run Step 1; the pod is assigned a `NODE`.

### Cause D: PersistentVolumeClaim referenced by the pod is unbound under Immediate binding mode

**Statement:** The pod mounts a PVC that is stuck `Pending` (no matching PV, provisioner failure, or no StorageClass) and the claim is not of a `WaitForFirstConsumer` class, so the scheduler refuses to place the pod.

**Chain:**
- root: an `Immediate`-mode PVC the pod mounts fails to bind (no matching PV, no StorageClass, or `ProvisioningFailed`)
- s1: the PVC stays `Pending` although Immediate binding tries to bind it as soon as it is created
- s2: the scheduler's `VolumeBinding` predicate fails any pod referencing that PVC with `pod has unbound immediate PersistentVolumeClaims`
- D: the pod stays Pending and is never bound to a node (Symptom Recognition)

**Indicators:**
- s2: [Step 2] scheduler event message contains `pod has unbound immediate PersistentVolumeClaims`
- s1: [Step 7] one or more PVCs referenced by the pod show `STATUS: Pending` in `kubectl get pvc`
- root: [Step 7] PVC events contain `ProvisioningFailed`, `no persistent volumes available for this claim and no storage class is set`, or `waiting for a volume to be created` (any capitalisation) repeating for minutes

**Interventions:**
- **remediation** (root): fix what the PVC's events name. Switching the class to `WaitForFirstConsumer` does not repair a claim that cannot be provisioned.

  ```bash
  # ProvisioningFailed, or waiting for minutes: why does the provisioner not create the volume?
  # (driver pod not Ready, cloud permission missing, quota reached)
  kubectl get pods -A | grep -E 'csi|provisioner'
  kubectl logs -n <csi-namespace> <csi-controller-pod> -c <csi-provisioner> --tail=100

  # Class missing or misnamed: recreate the claim with a class that exists
  kubectl get storageclass
  kubectl get pvc <pvc-name> -n <namespace> -o yaml > /tmp/pvc.yaml
  # set spec.storageClassName in /tmp/pvc.yaml. Check: this must print "Pending" and no volume name, or STOP
  kubectl get pvc <pvc-name> -n <namespace> -o jsonpath='{.status.phase} {.spec.volumeName}{"\n"}'
  kubectl delete pvc <pvc-name> -n <namespace>
  kubectl apply -f /tmp/pvc.yaml
  ```

  **Risk:** Deleting a claim that never bound loses nothing. Deleting a Bound claim whose volume has reclaim policy `Delete` destroys the volume and its data: never skip the check. A StatefulSet can recreate a claim of its `volumeClaimTemplates` with the template's class: leave that claim to the StatefulSet's owner. **Verification:** re-run Step 7; the PVC is `Bound`, and the pod leaves Pending.
- **mitigation** (s1): while the provisioner is down, point the recreated claim at another working StorageClass, with the same commands and the same precondition. Only for a workload that can start on an empty volume.

  **Risk:** The volume stays on that class: moving it back later needs a data copy. **Duration:** Until the provisioner is fixed. **Verification:** re-run Step 7; the PVC is `Bound` with the other class.

### Cause E: Namespace ResourceQuota blocks the controller from creating the pod

**Statement:** The namespace's ResourceQuota is exhausted, so the API server's quota admission plugin returns 403 on pod creation and the controlling ReplicaSet or StatefulSet cannot materialize the pod at all.

**Chain:**
- root: the namespace ResourceQuota is exhausted (`Used` plus the new pod's request exceeds `Hard`)
- s1: quota admission runs on pod-create and rejects the request with `exceeded quota`
- s2: the pod is never created, so the controlling ReplicaSet/StatefulSet records a `FailedCreate` event and replicas stay below desired
- D: the workload never reaches its desired replica count; no Pending pod even appears (Symptom Recognition)

**Indicators:**
- s1: [Step 8] `FailedCreate` events contain `is forbidden` together with `exceeded quota`
- root: [Step 8] `kubectl describe resourcequota` shows a row where `Used` plus the new pod's request exceeds `Hard`

**Interventions:**
- **remediation** (root): reduce per-pod requests to what the workload uses, or have the quota raised.

  ```bash
  # Option 1: lower the requests of the named container
  kubectl set resources deployment/<deployment-name> -n <namespace> -c <container-name> \
    --requests=cpu=<lower>,memory=<lower>
  # Option 2: raise the exhausted row; whoever owns the cluster's capacity must approve it
  kubectl get resourcequota <quota-name> -n <namespace> -o yaml > /tmp/quota-before.yaml
  kubectl edit resourcequota <quota-name> -n <namespace>
  ```

  If the `FailedCreate` message says instead that the pod must specify a request or limit, the quota is not exhausted: set them on the container, or add a LimitRange with defaults (it then applies to every new container in the namespace that sets none).

  **Risk:** Option 1 replaces every pod of the Deployment by a rolling update, and requests below real use expose the pods to eviction; undo with `kubectl rollout undo`. Option 2 lets this namespace take capacity from others; undo by editing the saved value back. **Verification:** re-run Step 8; no new `FailedCreate` event appears and `kubectl get deployment <deployment-name> -n <namespace>` reaches its desired replicas.
- **mitigation** (s1): only when the exhausted row is `count/pods`: delete finished pods that nobody needs. They do not count against `pods`, `requests.*` or `limits.*`, so this frees nothing there.

  ```bash
  kubectl get pods -n <namespace> --field-selector=status.phase=Succeeded
  kubectl get pods -n <namespace> --field-selector=status.phase=Failed
  # One pod at a time, by name, after saving its logs
  kubectl delete pod <finished-pod> -n <namespace>
  ```

  **Risk:** The pod's logs and final status are lost for good. Deleting a running pod instead interrupts its service. **Duration:** Until the namespace fills again. **Verification:** re-run Step 8; the `count/pods` row drops below `Hard`.

### Cause F: Pod requests a hostPort already taken on every eligible node

**Statement:** The pod declares a `hostPort` and every node in the cluster already has another pod bound to the same `(hostPort, protocol, hostIP)` tuple, so the `NodePorts` predicate eliminates all candidates.

**Chain:**
- root: the pod declares a `hostPort` whose `(hostPort, protocol, hostIP)` tuple is already claimed on every node
- s1: the `NodePorts` predicate filters out each node where the tuple is in use (only one pod per node may claim it)
- s2: zero nodes survive, so the scheduler emits `node(s) didn't have free ports for the requested pod ports`
- D: the pod stays Pending and is never bound to a node (Symptom Recognition)

**Indicators:**
- s2: [Step 2] scheduler event message contains `node(s) didn't have free ports for the requested pod ports`
- root: [Step 10] the pod declares one or more `hostPort` values in `.spec.containers[*].ports[*].hostPort`
- s1: [Step 10] the same hostPort is already claimed on every node (e.g. by a DaemonSet, by another replica, or two exporters contending on `:9100`)

**Interventions:**
- **remediation** (root): give clients a Service, move them to it, then remove the `hostPort` from the pod template. The Service alone leaves the pod Pending. If one pod per node is genuinely required, use a DaemonSet instead.

  ```bash
  # 1. A Service reachable inside the cluster (ClusterIP)
  kubectl expose deployment/<deployment-name> -n <namespace> --port=<pod-port> --target-port=<pod-port>
  # 2. Remove the hostPort. The "test" stops the patch if container 0, port 0 is not the one meant
  kubectl patch deployment <deployment-name> -n <namespace> --type=json \
    -p='[{"op":"test","path":"/spec/template/spec/containers/0/ports/0/hostPort","value":<host-port>},{"op":"remove","path":"/spec/template/spec/containers/0/ports/0/hostPort"}]'
  ```

  **Risk:** Clients that reach the pod through a node's IP and port lose it at step 2; find them first. `--type=NodePort` would serve clients outside the cluster, but opens a port on every node: have that exposure approved. With `hostNetwork: true` the port is on the host in any case and the patch does not help. Step 2 replaces every pod by a rolling update; undo with `kubectl rollout undo deployment/<deployment-name> -n <namespace>`. **Verification:** re-run Step 1; all replicas are scheduled and the clients reach the Service.
- **mitigation** (s1): if only some replicas are Pending, run no more replicas than there are nodes with the port free.

  ```bash
  kubectl scale deployment/<deployment-name> -n <namespace> --replicas=<number-that-fits>
  ```

  **Risk:** Less capacity and redundancy than planned; it gives nothing when no replica runs. Undo by scaling back to the former number. **Duration:** Until the `hostPort` is removed. **Verification:** no replica is Pending.

### Cause G: Pod topology spread constraint with DoNotSchedule cannot be satisfied

**Statement:** The pod's own `topologySpreadConstraints` with `DoNotSchedule`, or required pod anti-affinity between it and running pods, rules out every node that is otherwise eligible.

**Chain:**
- root: a `DoNotSchedule` spread constraint (or required pod anti-affinity) demands a placement no node can meet
- s1: the scheduler rejects any node whose use would breach `maxSkew` (a depleted zone has no eligible node) or put the pod beside one it must avoid
- s2: zero nodes survive, so the scheduler emits one of the three messages below
- D: the pod stays Pending and is never bound to a node (Symptom Recognition)

**Indicators:**
- s2: [Step 2] message contains `node(s) didn't match pod topology spread constraints` (spread)
- s2: [Step 2] message contains `node(s) didn't match pod anti-affinity rules` (the pending pod's own rule) or `node(s) didn't satisfy existing pods anti-affinity rules` (a running pod's rule excludes it)
- root: [Step 6] for spread, the pod spec contains `topologySpreadConstraints` with `whenUnsatisfiable: DoNotSchedule`

**Interventions:**
- **remediation** (root): add capacity in the depleted topology domain. This is the one fix here that serves all three messages; for anti-affinity the new node must be in a domain without a conflicting pod.

  ```bash
  kubectl get nodes -L topology.kubernetes.io/zone
  # A cordoned node in that domain, ONLY once its maintenance is finished; otherwise add a node there
  kubectl uncordon <node-name>
  ```

  **Risk:** Low. Other pending pods may take the node first. Undo with `kubectl cordon <node-name>`. **Verification:** re-run Step 1; the pod is assigned a node in that domain.
- **mitigation** (root): spread message only: loosen the constraint, by a larger `maxSkew` or by `ScheduleAnyway`.

  ```bash
  # Which constraint? The patches change number 0, the first
  kubectl get deployment <deployment-name> -n <namespace> -o jsonpath='{.spec.template.spec.topologySpreadConstraints}'
  kubectl patch deployment <deployment-name> -n <namespace> --type=json \
    -p='[{"op":"replace","path":"/spec/template/spec/topologySpreadConstraints/0/maxSkew","value":<larger-skew>}]'
  # Or, if no skew is small enough to keep:
  kubectl patch deployment <deployment-name> -n <namespace> --type=json \
    -p='[{"op":"replace","path":"/spec/template/spec/topologySpreadConstraints/0/whenUnsatisfiable","value":"ScheduleAnyway"}]'
  ```

  **Risk:** Replicas can gather in one zone, so that one zone's outage takes more of them down, or all. Every pod is replaced by a rolling update. Undo with `kubectl rollout undo deployment/<deployment-name> -n <namespace>`. **Duration:** Until the depleted domain has capacity again; then revert. **Verification:** re-run Step 1; the pod reaches `Running`.

### Cause H: Pod has scheduling gates that have not been cleared

**Statement:** The pod's `.spec.schedulingGates` array is non-empty, so the scheduler does not even queue the pod for evaluation and the pod stays in `STATUS: SchedulingGated` indefinitely until a controller (or operator) removes the gates.

**Chain:**
- root: the controller that owns a gate in the pod's `.spec.schedulingGates` has not removed it (gates are set only when the pod is created, by its template or at admission)
- s1: the scheduler skips any gated pod entirely and emits no `FailedScheduling` event
- s2: the pod sits in `STATUS: SchedulingGated` with `PodScheduled False SchedulingGated` until every gate is removed
- D: the pod is never queued or bound to a node (Symptom Recognition)

**Indicators:**
- s2: [Step 1] pod `STATUS` is the literal string `SchedulingGated`
- s2: [Step 3] `PodScheduled  False  SchedulingGated` appears in the conditions output
- s1: [Step 2] the Events table contains NO `FailedScheduling` event (the scheduler never considered the pod)

**Interventions:**
- **remediation** (root): find the controller that owns the gate and fix what stops it from clearing it.

  ```bash
  # Gate names are often namespaced and name their owner, e.g. example.com/quota-check
  kubectl get pod <pod-name> -n <namespace> -o jsonpath='{.spec.schedulingGates[*].name}'
  kubectl get pods --all-namespaces -l <controller-selector>
  kubectl logs -n <controller-ns> <controller-pod> --tail=200
  # ONLY if that controller was retired on purpose and the gate is in the template (a gate
  # injected by an admission webhook is not): remove spec.template.spec.schedulingGates
  kubectl edit deployment <deployment-name> -n <namespace>
  ```

  **Risk:** The first three commands only read. The edit replaces every pod by a rolling update and ends the check the gate stood for; undo with `kubectl rollout undo deployment/<deployment-name> -n <namespace>`. **Verification:** re-run Step 1; the pod leaves `SchedulingGated` and reaches `Running`.
- **mitigation** (s2): remove one named gate from this pod by hand.

  ```bash
  # ONLY after the gate's owner confirms that what it waits for is satisfied
  # The "test" stops the patch if the first gate is not the one named
  kubectl patch pod <pod-name> -n <namespace> --type=json \
    -p='[{"op":"test","path":"/spec/schedulingGates/0/name","value":"<gate-name>"},{"op":"remove","path":"/spec/schedulingGates/0"}]'
  ```

  **Risk:** Cannot be undone on this pod: a gate cannot be added again. It bypasses the controller, so a pod held for a quota or policy check may run in violation of it. **Duration:** This pod only; new pods carry the gate until the controller is fixed. **Verification:** re-run Step 1; with no gate left, the pod leaves `SchedulingGated`.

### Cause I: kube-scheduler is down or partitioned from the API server

**Statement:** No active kube-scheduler instance is processing pods cluster-wide, so every newly-created pod accumulates in Pending without any `FailedScheduling` event because no scheduler is generating events.

**Chain:**
- root: no active kube-scheduler leader is processing pods (it crashed, or cannot reach the API server to renew its lease)
- s1: newly-created pods are never evaluated and the scheduler generates no events
- s2: every recently-created pod across the cluster sits in Pending, often with empty `Events`
- D: the pod (and all peers) stay Pending and are never bound to a node (Symptom Recognition)

**Indicators:**
- root: [Step 9] where scheduler pods are visible, none is Running and Ready; or the `kube-scheduler` lease's `renewTime` is more than a minute old (a rule of thumb: the lease lasts 15s by default)
- s1: [Step 9] no recent events from `default-scheduler` despite recently-created pods
- s2: [Symptom] every recently-created pod across the cluster is Pending, not just the one being investigated

**Interventions:**
- **remediation** (root): find why the scheduler fails and fix that (bad flag or kubeconfig, expired certificate, API server unreachable). On managed services (EKS/GKE/AKS) open a support ticket.

  ```bash
  kubectl logs -n kube-system <kube-scheduler-pod> --tail=200 --previous
  kubectl logs -n kube-system <kube-scheduler-pod> --tail=200
  # kubeadm: the flags are in this file on each control-plane node
  sudo cat /etc/kubernetes/manifests/kube-scheduler.yaml
  ```

  **Verification:** re-run Step 9; the lease is being renewed, and pods that were Pending get a `NODE`.
- **mitigation** (root): restart a hung scheduler, one instance at a time, after saving its logs. On kubeadm it is a static Pod: `kubectl delete pod` removes only its mirror in the API and restarts nothing.

  ```bash
  # kubeadm, on ONE control-plane node: the kubelet stops the Pod when its file leaves the directory
  sudo mv /etc/kubernetes/manifests/kube-scheduler.yaml /root/kube-scheduler.yaml
  sleep 20; sudo crictl ps | grep kube-scheduler    # repeat until nothing is listed
  sudo mv /root/kube-scheduler.yaml /etc/kubernetes/manifests/kube-scheduler.yaml

  # Scheduler run by a Deployment or DaemonSet: delete the one hung pod
  kubectl delete pod <kube-scheduler-pod> -n kube-system
  ```

  **Risk:** Running pods are not touched, but nothing new is scheduled until an instance holds the lease. Until the file is back this node has no scheduler: do not stop halfway, and do not edit the file. **Duration:** A minute or two; it does not cure a configuration fault. **Verification:** Step 9 shows a fresh `renewTime`, and a Pending pod gets a `NODE`.

### Cause Z: Unidentified

**Statement:** The pod is stuck in Pending (or `SchedulingGated`) but no indicator from Causes A through I matches the gathered evidence.

**Chain:**
- root: the scheduler is failing to place the pod (or the pod is not queued) for a reason outside Causes A-I
- s1: the collected event, node ledger, taints, labels, PVC state, quota, hostPort, topology, gates, and scheduler health point to no standard failure mode (e.g. custom `schedulerName`, a bound volume in another zone, blocked preemption, autoscaler with no matching template, custom PreFilter plugin)
- D: the pod stays Pending or `SchedulingGated` and is never bound to a node (Symptom Recognition)

**Indicators:**
- root: [Default] Pod confirmed `Pending` or `SchedulingGated` ([Step 1], [Step 3]) but Causes A-I indicators do not match the gathered evidence

**Interventions:**
- **mitigation** (D): test whether a bare pod can be scheduled, capture a full diagnostic snapshot and escalate to the SME.

  ```bash
  # If this fails because a pod named probe already exists, that pod is not yours: stop, do not delete it
  kubectl run probe --image=registry.k8s.io/pause:3.9 --restart=Never -n <namespace>
  kubectl get pod probe -n <namespace> -o wide
  kubectl delete pod probe -n <namespace>
  ```

  Capture the artefacts from Steps 1-10 (pod description, scheduler event verbatim, structured conditions, node resource ledger, node taints/labels, pod affinity/topology spec, PVC inventory, quota state, scheduler health, hostPort frequency table) plus the pod's `.spec.schedulerName` and any custom scheduler logs, and escalate to the platform on-call or cluster operator with the failure-mode summary. **Risk:** The probe pod counts against the namespace's quota and may run on a node the workload's rules avoid; delete it after the check. **Duration:** Single probe cycle. **Verification:** hand-off acknowledged by the receiving engineer; an incident ticket is opened with the captured artefacts attached and a follow-up owner assigned.

## Prevention

- Set both `requests` and `limits` for CPU and memory on every container, and enforce defaults cluster-wide via a `LimitRange` per namespace so workloads cannot be deployed without sizing.
- Run Cluster Autoscaler (or its managed equivalent: Karpenter on EKS, GKE node auto-provisioning, AKS cluster autoscaler) with node-pool templates matching every workload profile in the cluster (GPU, large-memory, zone-pinned).
- Alert on `kube_pod_status_phase{phase="Pending"}` lasting more than 10 minutes with a Prometheus rule so Pending pods surface before users notice. A complementary alert on `scheduler_pending_pods{queue="gated"} > 0` catches stuck scheduling gates.
- Use `WaitForFirstConsumer` as the StorageClass `volumeBindingMode` for any topology-aware storage (EBS, Persistent Disk, Azure Disk) so PVC binding follows pod scheduling instead of pre-committing to a zone.
- Audit ResourceQuota headroom monthly: page when `Used / Hard` exceeds 80% on any quota row so capacity can be adjusted before pods fail to create.
- Avoid `hostPort` for workloads with more than one replica per node — use a `Service` (ClusterIP or NodePort) instead, or pin the workload to a `DaemonSet` if one-per-node is genuinely required.
- Treat node taints as policy artefacts: tag every custom taint with an owner and a sunset date, and remove cordons / maintenance taints promptly once the operation completes.
- Pin scheduler configuration in version control: a misconfigured scheduler profile (custom PreFilter plugin, wrong leader-election lease) is hard to spot without a known-good baseline to diff against.
- Validate workload constraints in CI: kustomize/helm rendering should fail the pipeline when a manifest references a `nodeSelector` key with no matching node in the target cluster's known label set.

## Sources

- [Kubernetes - Debug Pods](https://kubernetes.io/docs/tasks/debug/debug-application/debug-pods/) - Priority 1. Pending-pod diagnostic flow, the role of `kubectl describe pod`, common scheduling-failure causes (insufficient resources, hostPort).
- [Kubernetes - kube-scheduler](https://kubernetes.io/docs/concepts/scheduling-eviction/kube-scheduler/) - Priority 1. Scheduling lifecycle (filtering then scoring).
- [Kubernetes source - scheduler plugins](https://github.com/kubernetes/kubernetes/tree/master/pkg/scheduler/framework/plugins) - Priority 1. The message strings in the `FailedScheduling` event, read at v1.24.0 and on master.
- [Kubernetes - Taints and Tolerations](https://kubernetes.io/docs/concepts/scheduling-eviction/taint-and-toleration/) - Priority 1. `NoSchedule` vs `NoExecute` vs `PreferNoSchedule`, toleration matching, taints set by the control plane from node conditions.
- [Kubernetes - Well-Known Labels, Annotations and Taints](https://kubernetes.io/docs/reference/labels-annotations-taints/) - Priority 1. `node-role.kubernetes.io/control-plane` and the deprecated `beta.kubernetes.io/arch`.
- [Kubernetes - Assigning Pods to Nodes](https://kubernetes.io/docs/concepts/scheduling-eviction/assign-pod-node/) - Priority 1. nodeSelector vs node affinity, required vs preferred rules and their different shapes, pod anti-affinity.
- [Kubernetes - Pod Topology Spread Constraints](https://kubernetes.io/docs/concepts/scheduling-eviction/topology-spread-constraints/) - Priority 1. `maxSkew`, `whenUnsatisfiable`, and the documented ways to loosen a constraint.
- [Kubernetes - Persistent Volumes](https://kubernetes.io/docs/concepts/storage/persistent-volumes/) - Priority 1. PVC binding lifecycle and what deleting a claim does under each reclaim policy.
- [Kubernetes - Storage Classes](https://kubernetes.io/docs/concepts/storage/storage-classes/) - Priority 1. `volumeBindingMode: Immediate` vs `WaitForFirstConsumer`.
- [Kubernetes - Resource Quotas](https://kubernetes.io/docs/concepts/policy/resource-quotas/) - Priority 1. Quota rejection with `403 Forbidden`, which pods each quota row counts.
- [Kubernetes - Limit Ranges](https://kubernetes.io/docs/concepts/policy/limit-range/) - Priority 1. Default requests and limits, applied only when a pod is admitted.
- [Kubernetes - Pod Scheduling Readiness](https://kubernetes.io/docs/concepts/scheduling-eviction/pod-scheduling-readiness/) - Priority 1. Scheduling gates, the `SchedulingGated` pod status, `scheduler_pending_pods{queue="gated"}` metric, gate creation/removal rules.
- [Kubernetes - Create static Pods](https://kubernetes.io/docs/tasks/configure-pod-container/static-pod/) - Priority 1. Deleting a mirror Pod does not stop a static Pod; moving its manifest out of the directory and back does.
