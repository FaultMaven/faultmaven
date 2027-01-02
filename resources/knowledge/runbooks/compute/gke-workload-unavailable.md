---
id: "gke-workload-unavailable"
title: "GKE Workloads Not Running: Pods Unschedulable or Crashing"
domain: compute
service: gcp-gke
symptom_class: [scheduling_failure, service_unavailable]
severity: high
scope: global
version: "1.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [failed-scheduling, pod-unschedulable, crash-loop-back-off, no-scale-up, autopilot, insufficient-cpu]
difficulty: intermediate
---

## Symptom Recognition

- Pods stuck in `Pending`, `kubectl get pods` STATUS column shows `Pending` or reason `PodUnschedulable`.
- Pod event (reason `FailedScheduling`): `0/N nodes are available: Insufficient cpu` (or `Insufficient memory`).
- Pod event: `No nodes are available that match all of the predicates: Insufficient cpu (2)`.
- Pod event: `0/1 nodes are available: 1 node(s) didn't have free ports for the requested pod ports`.
- Pods stuck in `CrashLoopBackOff` or `ImagePullBackOff`/`ErrImagePull`; container last state `Terminated` with `Reason: OOMKilled` and exit code `137`.
- Cluster-autoscaler visibility log message id `no.scale.up.nap.pod.zonal.resources.exceeded` or `scale.up.error.quota.exceeded`.
- Autopilot admission webhook event: `Total ephemeral-storage requested by containers for workload '' is higher than the Autopilot maximum of '10Gi'.`
- Workload event: `Does not have minimum availability`.

## Applicability

- GKE Standard and Autopilot clusters (Kubernetes 1.27+); GKE control-plane and node-pool autoscaling.
- Required access: `roles/container.viewer` (read), `roles/container.developer` (change workloads and other Kubernetes API objects) and, for the `gcloud container clusters update` and `resize` steps, `roles/container.clusterAdmin`; `kubectl` configured against the cluster.
- Tools: `gcloud` CLI (with the GKE auth plugin `gke-gcloud-auth-plugin`), `kubectl`, project access to Cloud Logging.
- Obtain credentials first:

```bash
gcloud container clusters get-credentials CLUSTER_NAME --location LOCATION --project PROJECT_ID
```

## Diagnostic Steps

### Step 1: List workload pods and their status

```bash
kubectl get pods -n NAMESPACE -o wide
```

Expected output: a table with STATUS and NODE columns. `Pending` with no NODE indicates a scheduling failure; `CrashLoopBackOff`/`ImagePullBackOff` indicates a runtime failure.

### Step 2: Inspect the failing pod's events and container state

```bash
kubectl describe pod POD_NAME -n NAMESPACE
```

Expected output: the `Events:` section lists scheduler/kubelet messages (reason `FailedScheduling`, `BackOff`, `Failed`); the `Last State:` field under each container shows `Terminated` with an exit `Reason` and `Exit Code`.

### Step 3: Read crashing container logs (current and previous attempt)

```bash
kubectl logs POD_NAME -n NAMESPACE --previous
```

Expected output: stdout/stderr of the last terminated container. An application stack trace or `Get "https://example.com/healthy": EOF` (failed probe) points to a runtime cause. Exit code `137` points to OOM only together with `Reason: OOMKilled` in Step 2; containers also exit with 137 for other reasons (the vendor lists it for applications that fail after a TLS cipher-suite change).

### Step 4: Check node resource availability and taints

```bash
kubectl describe nodes | grep -A6 "Allocated resources"
kubectl get nodes -o custom-columns='NAME:.metadata.name,CPU:.status.allocatable.cpu,MEMORY:.status.allocatable.memory,TAINTS:.spec.taints[*].key,EFFECTS:.spec.taints[*].effect,UNSCHEDULABLE:.spec.unschedulable'
kubectl get nodes --show-labels
```

Expected output: per-node `Requests` for cpu/memory as a share of allocatable; then each node's allocatable cpu and memory, the keys and effects of its taints and whether it is cordoned; then each node's labels. A node with `true` under UNSCHEDULABLE is cordoned and takes no new pods; no Cause below covers it, and the node's owner decides whether it is uncordoned. If cpu/memory is near 100% requested across all nodes, the cluster lacks capacity for new pods.

### Step 5: Inspect cluster autoscaler status and node-pool limits

```bash
kubectl describe configmap cluster-autoscaler-status -n kube-system
```

Expected output: the autoscaler's own status for the cluster and for each node group (the layout differs by version), with its events below. A `Warning` event with reason `ClusterUnhealthy` means the autoscaler has halted all scaling. Then confirm the node pool's max size:

```bash
gcloud container node-pools describe NODE_POOL --cluster CLUSTER_NAME --location LOCATION --format="value(autoscaling.maxNodeCount)"
```

Expected output: the configured maximum node count for the pool, per zone: in a pool that spans three zones a value of 3 allows 9 nodes. Count the pool's nodes with `kubectl get nodes -l cloud.google.com/gke-nodepool=NODE_POOL`.

### Step 6: Query cluster-autoscaler scale-up decisions in Cloud Logging

```bash
gcloud logging read 'resource.type="k8s_cluster" AND resource.labels.cluster_name="CLUSTER_NAME" AND log_id("container.googleapis.com/cluster-autoscaler-visibility") AND jsonPayload.noDecisionStatus.noScaleUp:*' --project PROJECT_ID --limit 5 --format="json(timestamp,jsonPayload.noDecisionStatus.noScaleUp)"
gcloud logging read 'resource.type="k8s_cluster" AND resource.labels.cluster_name="CLUSTER_NAME" AND log_id("container.googleapis.com/cluster-autoscaler-visibility") AND jsonPayload.resultInfo.results.errorMsg.messageId:*' --project PROJECT_ID --limit 5 --format="json(timestamp,jsonPayload.resultInfo)"
```

Expected output: the first command prints `noScaleUp` events. Read the `messageId` and `parameters` in each place: `reason` (for example `no.scale.up.in.backoff`), `napFailureReason`, `skippedMigs[].reason` (`no.scale.up.mig.skipped`, with a parameter such as `max cluster cpu limit reached`), and per pod group `unhandledPodGroups[].rejectedMigs[].reason` (`no.scale.up.mig.failing.predicate`, with the predicate and its reason, such as `NodeResourcesFit`, `Insufficient memory`) and `unhandledPodGroups[].napFailureReasons[]` (`no.scale.up.nap.pod.zonal.resources.exceeded`). The second command prints failed scale-ups with ids such as `scale.up.error.quota.exceeded`. No rows does not clear the autoscaler: `noScaleUp` events are best-effort and throttled, and `gcloud logging read` looks back a limited time (widen with `--freshness`).

### Step 7: Read the workload controller's events

```bash
kubectl describe CONTROLLER_TYPE/CONTROLLER_NAME -n NAMESPACE
```

Expected output: the controller's `Events:` (use the type and name of the stuck workload's controller, for example `replicaset/NAME` or `job/NAME`). When an admission webhook refuses the controller's pods, the refusal is here and no pod exists to describe; on Autopilot it reads `denied by autogke-pod-limit-constraints`.

## Causes

### Cause A: Insufficient cluster capacity with autoscaling at its ceiling
**Statement:** Existing nodes lack free cpu/memory for the pod's requests, and the responsible node pool is already at its `maxNodeCount`, so the cluster autoscaler cannot add a node and the pod stays unschedulable.
**Chain:**
- root: node pool is at its autoscaling maximum while all nodes are fully requested
- s1: cluster autoscaler declines to add a node for the unschedulable pod
- s2: scheduler finds no node with sufficient cpu/memory
- D: pod stays Pending / PodUnschedulable
**Indicators:**
- root: [Step 5] `maxNodeCount` times the pool's zones equals the pool's current node count; Step 6 may also list the pool in `skippedMigs`
- s1: [Step 6] scale-up log shows a noScaleUp reason for the pool
- s2: [Step 2] FailedScheduling event reports `Insufficient cpu` or `Insufficient memory`
- D: [Symptom] pod STATUS is `Pending` with reason `PodUnschedulable`
**Interventions:**
- **remediation** (root): raise the node pool's autoscaling maximum so the autoscaler can provision capacity. Read the pool's current limits first and note them. `CURRENT_MIN` is the `minNodeCount` the first command prints, so the minimum does not change; `NEW_MAX` is above the `maxNodeCount` it prints. Both count nodes per zone. A pool that shows `totalMaxNodeCount` is limited by `--total-max-nodes`; raise that flag there.

  ```bash
  gcloud container node-pools describe NODE_POOL --cluster CLUSTER_NAME --location LOCATION \
    --format="yaml(autoscaling)"
  gcloud container clusters update CLUSTER_NAME --location LOCATION \
    --node-pool NODE_POOL --enable-autoscaling --min-nodes CURRENT_MIN --max-nodes NEW_MAX
  ```

  **Risk:** the pool can grow to the new maximum in every zone, at that cost. **Undo:** the same command with the maximum noted. **Verification:** re-run Step 1; the pod transitions from `Pending` to `Running` once a new node joins, and Step 5 shows current nodes below the new max.
- **mitigation** (s2): for a node pool with autoscaling disabled, resize the pool to a larger size. Count the pool's nodes first. `NEW_SIZE` is the number of nodes per zone and must be above the current per-zone count: a lower number drains and removes nodes, chosen at random, and their pods are terminated. Do not run it when the current count cannot be read.

  ```bash
  kubectl get nodes -l cloud.google.com/gke-nodepool=NODE_POOL
  gcloud container clusters resize CLUSTER_NAME --location LOCATION \
    --node-pool NODE_POOL --num-nodes NEW_SIZE
  ```

  **Risk:** added nodes incur cost; in a pool that spans several zones the total grows by the increase times the number of zones. **Undo:** a resize back to the old size removes nodes at random, not the ones added; the cluster's owner decides it. **Duration:** until the workload's steady-state demand is sized correctly. **Verification:** `kubectl get nodes` shows additional Ready nodes and the pod schedules.

### Cause B: Pod resource requests exceed any single eligible node
**Statement:** The pod requests more cpu, memory, or ephemeral storage than the largest machine type in any eligible node pool can provide, so no node fits it and GKE does not trigger a scale-up.
**Chain:**
- root: pod resource requests exceed the allocatable capacity of the largest eligible node
- s1: scheduler predicate fails on every node and autoscaler will not add a node that still would not fit
- D: pod stays Pending / PodUnschedulable
**Indicators:**
- root: [Step 4] every node's allocatable cpu/memory is smaller than the pod's request shown in Step 2
- s1: [Step 6] every eligible pool is in `rejectedMigs` with `no.scale.up.mig.failing.predicate` and parameters `NodeResourcesFit`, `Insufficient cpu` or `Insufficient memory` (a new node of that pool would not fit the pod either)
- D: [Step 2] FailedScheduling event: `No nodes are available that match all of the predicates: Insufficient cpu`
**Interventions:**
- **remediation** (root): lower the container's resource requests below the node's allocatable capacity. The workload's owner decides the values: a request below what the application needs moves the failure to runtime. Read the current requests first. Without `-c` the command changes every container in the Deployment. It starts a rollout of the Deployment.

  ```bash
  kubectl get deployment DEPLOYMENT_NAME -n NAMESPACE \
    -o jsonpath='{range .spec.template.spec.containers[*]}{.name}{"\t"}{.resources}{"\n"}{end}'
  kubectl set resources deployment DEPLOYMENT_NAME -n NAMESPACE \
    -c CONTAINER_NAME --requests=cpu=CPU_REQUEST,memory=MEMORY_REQUEST
  ```

  **Undo:** `kubectl rollout undo deployment DEPLOYMENT_NAME -n NAMESPACE`. **Verification:** re-run Step 2; the new pod has no FailedScheduling event and is assigned a node.
- **defensive_fix** (s1): on a Standard cluster, create a node pool whose machine type fits the pod, or enable node auto-provisioning so GKE creates such pools itself. The cluster's owner decides: from then on the autoscaler creates node pools, and their cost, on its own. `MAX_CPU` (cores) and `MAX_MEMORY` (GiB) are limits on the whole cluster, summed over all new and existing node pools, manually created ones included; set them above what the cluster runs now, or nothing more is provisioned.

  ```bash
  gcloud container clusters update CLUSTER_NAME --location LOCATION \
    --enable-autoprovisioning --max-cpu MAX_CPU --max-memory MAX_MEMORY
  ```

  **Undo:** the same command with `--no-enable-autoprovisioning`; node pools already created stay. **Verification:** Step 6 no longer reports a `no.scale.up.nap.*` reason for the pod; the autoscaler provisions a node sized for the pod.

### Cause C: Pod node affinity/selector or taint tolerations exclude all nodes
**Statement:** The pod's `nodeSelector`/`nodeAffinity` matches no node labels, or every candidate node carries a `NoSchedule` taint the pod does not tolerate, so the scheduler rejects all nodes.
**Chain:**
- root: pod selector/affinity or missing toleration excludes every node in the cluster
- s1: scheduler predicate `MatchNodeSelector` / `PodToleratesNodeTaints` fails on all nodes
- D: pod stays Pending / PodUnschedulable
**Indicators:**
- root: [Step 4] no node carries the label the pod selects, or candidate nodes show a taint with effect `NoSchedule`
- s1: [Step 2] FailedScheduling event references `MatchNodeSelector` / `node(s) didn't match Pod's node affinity/selector`, or `PodToleratesNodeTaints` / `node(s) had untolerated taint`
- D: [Symptom] pod STATUS is `Pending` with reason `PodUnschedulable`
**Interventions:**
- **remediation** (root): where the pod's `nodeSelector` is right and a node is meant to run it, label that node. Every pod that selects the label can then be placed there. **Undo:** `kubectl label nodes NODE_NAME LABEL_KEY-`. Where the selector itself is wrong, the workload's owner corrects the manifest.

  ```bash
  kubectl get pod POD_NAME -n NAMESPACE -o jsonpath='{.spec.nodeSelector}{"\n"}'
  kubectl label nodes NODE_NAME LABEL_KEY=LABEL_VALUE
  ```

  **Verification:** re-run Step 2; the `MatchNodeSelector` predicate no longer fails and the pod schedules.
- **defensive_fix** (s1): add a matching toleration to the pod spec, or remove the blocking taint from the one node. A taint is usually there on purpose (a dedicated or special-hardware pool): without it every pod may be scheduled on the node, so the owner of the node pool decides. Read the taint first; `TAINT_KEY` is its key. A taint set on the node pool is on each node the pool creates.

  ```bash
  kubectl describe nodes NODE_NAME | grep -A3 Taints
  kubectl taint nodes NODE_NAME TAINT_KEY:NoSchedule-
  ```

  **Undo:** `kubectl taint nodes NODE_NAME TAINT_KEY=TAINT_VALUE:NoSchedule` with the key and value read first. **Verification:** `kubectl describe nodes NODE_NAME` no longer lists the taint and the pod binds to that node.

### Cause D: Container OOMKilled because memory limit is below working-set demand
**Statement:** The container's memory limit is set below its actual working-set usage, so the kernel OOM-kills it on every start, producing exit code `137` and a CrashLoopBackOff.
**Chain:**
- root: container memory limit is lower than the application's real memory demand
- s1: kernel OOM-kills the container shortly after start (exit code 137)
- s2: kubelet restarts the container repeatedly with exponential backoff
- D: pod reports CrashLoopBackOff and is not serving traffic
**Indicators:**
- root: [Step 2] container `Last State: Terminated`, `Reason: OOMKilled`, `Exit Code: 137`
- s1: [Step 2] exit code is `137`
- s2: [Step 1] pod STATUS is `CrashLoopBackOff` with a rising restart count
- D: [Symptom] workload event `Does not have minimum availability`
**Interventions:**
- **remediation** (root): raise the memory limit of the container that was OOM-killed above its peak usage, and set its request to a realistic value. Read the current values first; `MEMORY_LIMIT` must be above the limit shown. Without `-c` the command changes every container in the Deployment. It starts a rollout, and a higher request needs a node with that much free memory.

  ```bash
  kubectl get deployment DEPLOYMENT_NAME -n NAMESPACE \
    -o jsonpath='{range .spec.template.spec.containers[*]}{.name}{"\t"}{.resources}{"\n"}{end}'
  kubectl set resources deployment DEPLOYMENT_NAME -n NAMESPACE \
    -c CONTAINER_NAME --requests=memory=MEMORY_REQUEST --limits=memory=MEMORY_LIMIT
  ```

  **Undo:** `kubectl rollout undo deployment DEPLOYMENT_NAME -n NAMESPACE`. **Verification:** re-run Step 1; restart count stops increasing and the pod reaches `Running`/`Ready`; Step 2 shows no new `OOMKilled` state.
- **mitigation** (s2): where memory grows with traffic, add replicas to spread the load while the limit is tuned. It does not help a container that is killed at start. Read the current count first; `NEW_REPLICAS` must be above it, since a lower number removes pods. Where the second command lists a HorizontalPodAutoscaler for the Deployment, it sets the count, so do not scale by hand.

  ```bash
  kubectl get deployment DEPLOYMENT_NAME -n NAMESPACE
  kubectl get hpa -n NAMESPACE
  kubectl scale deployment DEPLOYMENT_NAME -n NAMESPACE --replicas=NEW_REPLICAS
  ```

  **Risk:** extra replicas consume more cluster capacity and each may still OOM until limits are fixed. **Undo:** the same command with the count read first. **Duration:** until the memory limit is corrected. **Verification:** `kubectl get deployment DEPLOYMENT_NAME -n NAMESPACE` shows at least one Available replica.

### Cause E: Autopilot rejects the workload for violating a resource constraint
**Statement:** On an Autopilot cluster the workload violates an Autopilot resource constraint (for example ephemeral-storage above the 10Gi maximum), so the admission webhook blocks the pod and the controller cannot create a running replica.
**Chain:**
- root: workload spec violates an Autopilot resource constraint
- s1: Autopilot admission webhook rejects the pod template
- s2: the workload controller cannot create a schedulable pod
- D: workload has no running pods / shows minimum-availability failure
**Indicators:**
- root: [Step 7] the controller's `Events:` show `denied by autogke-pod-limit-constraints` with `is higher than the Autopilot maximum of '10Gi'`
- s2: [Step 1] the Deployment/Job has zero pods listed in the namespace
- D: [Symptom] workload event `Does not have minimum availability`
**Interventions:**
- **remediation** (root): lower the ephemeral-storage requests so that the total over all containers of the Pod, containers that webhooks inject included, is at or below 10Gi. Read the current requests first and choose a value per container; the workload's owner decides them. Without `-c` the command sets the same value on every container, which can leave the total above the maximum.

  ```bash
  kubectl get deployment DEPLOYMENT_NAME -n NAMESPACE \
    -o jsonpath='{range .spec.template.spec.containers[*]}{.name}{"\t"}{.resources}{"\n"}{end}'
  kubectl set resources deployment DEPLOYMENT_NAME -n NAMESPACE \
    -c CONTAINER_NAME --requests=ephemeral-storage=STORAGE_REQUEST --limits=ephemeral-storage=STORAGE_REQUEST
  ```

  **Undo:** `kubectl rollout undo deployment DEPLOYMENT_NAME -n NAMESPACE`. **Verification:** re-run Step 7; the denial no longer appears and the controller creates a pod that schedules.
- **defensive_fix** (s1): explicitly set requests for every container so Autopilot does not apply defaults that breach a constraint, and compare them with the documented Autopilot minimums and maximums before deploy. A server-side dry run changes nothing and shows what is refused when the workload object itself is admitted. It is not proof: a denial made only when the controller creates the Pods does not show in it.

  ```bash
  kubectl apply --dry-run=server -f workload.yaml
  ```

  **Verification:** the dry run returns no admission error, and after the deploy Step 7 shows no denial and Step 1 lists the workload's pods.

### Cause Z: Unidentified
**Statement:** The available diagnostics do not match any known cause above; the unavailability mechanism is not yet identified.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the SME.

  ```bash
  kubectl get pods -n NAMESPACE -o wide > snapshot.txt
  kubectl describe pod POD_NAME -n NAMESPACE >> snapshot.txt
  kubectl logs POD_NAME -n NAMESPACE --previous >> snapshot.txt 2>&1
  kubectl describe configmap cluster-autoscaler-status -n kube-system >> snapshot.txt
  kubectl get events -n NAMESPACE --sort-by=.lastTimestamp >> snapshot.txt
  ```

  **Risk:** snapshot may contain environment-specific data; review before sharing. **Duration:** until the SME responds. **Verification:** snapshot.txt is non-empty and attached to the escalation ticket.

## Prevention

- Set explicit, right-sized `requests` and `limits` on every container; reserve headroom so a single pod never needs more than a node's allocatable capacity.
- Configure node-pool autoscaling with realistic `--max-nodes`, or enable node auto-provisioning (`--enable-autoprovisioning`) so capacity scales before pods queue.
- Add a Cloud Monitoring alert on the `kubernetes.io/container/restart_count` metric and on the count of `Pending`/unschedulable pods.
- Alert on cluster-autoscaler visibility logs filtered to `no.scale.up.*` and `scale.up.error.*` message ids so scale-up failures surface proactively.
- For Autopilot, validate workloads against documented resource minimums/maximums and run `kubectl apply --dry-run=server` in CI before deploy.
- Keep node-pool taints and pod tolerations/selectors documented together so affinity drift does not silently strand pods.

## Sources

- [Troubleshooting](https://docs.cloud.google.com/kubernetes-engine/docs/troubleshooting) — top-level GKE troubleshooting index; confirmed symptom taxonomy (PodUnschedulable, CrashLoopBackOff, ImagePullBackOff, OOM).
- [Deployed workloads](https://docs.cloud.google.com/kubernetes-engine/docs/troubleshooting/deployed-workloads) — verbatim kubectl commands and event strings (`Insufficient cpu (2)`, `MatchNodeSelector`, `PodToleratesNodeTaints`, `Does not have minimum availability`, exit code `137`, taint/label/uncordon commands).
- [Cluster autoscaler scale up](https://docs.cloud.google.com/kubernetes-engine/docs/troubleshooting/cluster-autoscaler-scale-up) — `no.scale.up.*` and `scale.up.error.*` reason ids, `kubectl describe configmap cluster-autoscaler-status`, Cloud Logging visibility query, single-node/max-size scale-up behavior.
- [Autopilot clusters](https://docs.cloud.google.com/kubernetes-engine/docs/troubleshooting/autopilot-clusters) — Autopilot admission messages (`is higher than the Autopilot maximum of '10Gi'`) and resource-constraint rejection behavior.
- [Crashloopbackoff events](https://docs.cloud.google.com/kubernetes-engine/docs/troubleshooting/crashloopbackoff-events) — CrashLoopBackOff exit-code interpretation (0 vs non-zero) and `kubectl logs --previous` / `kubectl describe pod` workflow.
