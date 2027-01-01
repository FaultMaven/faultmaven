---
id: "k8s-statefulset-stuck"
title: "Kubernetes StatefulSet Stuck During Rolling Update"
domain: compute
service: kubernetes
symptom_class: [deployment_failure]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [statefulset, rolling-update, pvc, partition, orderedready]
difficulty: advanced
---

## Symptom Recognition

- `kubectl rollout status statefulset/<name>` hangs at `Waiting for 1 pods to be ready...` without completing
- One or more pods stuck in `CrashLoopBackOff`, `Pending`, `Terminating`, or `Init:Error` with the highest ordinal(s) affected first
- `kubectl get statefulset <name> -o jsonpath='{.status.updatedReplicas}/{.status.replicas}'` shows fewer updated than total replicas for longer than the rollout normally takes (10–15 minutes as a rule of thumb)
- `currentRevision` and `updateRevision` differ in StatefulSet status, indicating an incomplete rollout
- Pods with lower ordinals remain on the old image/config; the update has not progressed past the failing pod
- `kubectl rollout status` prints `partitioned roll out complete` and exits, yet lower-ordinal pods still run the old revision
- Alert: `StatefulSetUpdateStalled` — `kube_statefulset_status_replicas_updated != kube_statefulset_replicas` and `changes(kube_statefulset_status_replicas_updated[15m]) == 0` for 15+ minutes

## Applicability

Kubernetes 1.24+ on any distribution (self-managed, EKS, GKE, AKS). Requires `kubectl` access with `get`, `describe`, `patch`, `delete`, and `logs` permissions on StatefulSets, pods, PVCs, and ControllerRevisions in the target namespace. PersistentVolumes, VolumeAttachments, and Nodes are cluster-scoped: reading them needs cluster-level access, and deleting a Node needs a cluster administrator. Cause F checks a node's power state with the `aws` or `gcloud` CLI. The `jq` CLI is assumed available for JSON extraction.

## Diagnostic Steps

### Step 1: Check overall StatefulSet rollout state

```bash
kubectl get statefulset <name> -n <namespace> \
  -o json | jq '.status | {replicas, readyReplicas, updatedReplicas, currentRevision, updateRevision}'
```

Expected output: JSON object. If `updatedReplicas < replicas` and `currentRevision != updateRevision`, a rollout is in progress or stuck.

### Step 2: Check partition setting

```bash
kubectl get statefulset <name> -n <namespace> \
  -o jsonpath='{.spec.updateStrategy.type}{"\t"}{.spec.updateStrategy.rollingUpdate.partition}{"\n"}'
```

Expected output: `RollingUpdate` and a number (default `0`). A value greater than `0` means only pods with ordinal >= partition receive the update. Write the value down before changing it. With type `OnDelete` the controller updates a pod only after someone deletes it.

### Step 3: Identify the stuck pod

```bash
kubectl get pods -n <namespace> -l <statefulset-selector>
kubectl get pods -n <namespace> -l <statefulset-selector> \
  -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.status.phase}{"\t"}{.status.conditions[?(@.type=="Ready")].status}{"\t"}{.metadata.deletionTimestamp}{"\n"}{end}'
```

Expected output: The first command shows the STATUS column (`Init:Error`, `CrashLoopBackOff`, `Terminating`). The second shows one row per pod: phase, readiness and, for a pod being deleted, its deletion timestamp (empty otherwise). `Terminating` is a STATUS, never a phase. The stuck pod is the unready one with the highest ordinal.

### Step 4: Describe the stuck pod for failure reason

```bash
kubectl describe pod <stuck-pod> -n <namespace>
# For a pod in Terminating: its node and its finalizers
kubectl get pod <stuck-pod> -n <namespace> \
  -o jsonpath='{.spec.nodeName}{"\t"}{.metadata.finalizers}{"\n"}'
kubectl get node <node-name>
```

Expected output: `Events:` section at the bottom shows the specific failure: `Back-off restarting failed container`, `Readiness probe failed`, `FailedScheduling`, `FailedMount`, or a `Failed` event for the image pull. The other commands show the pod's node, any finalizers, and whether the node is `Ready`.

### Step 5: Check container and init-container logs

```bash
kubectl logs <stuck-pod> -n <namespace> --previous 2>/dev/null || \
  kubectl logs <stuck-pod> -n <namespace>
kubectl logs <stuck-pod> -n <namespace> -c <init-container-name> 2>/dev/null
```

Expected output: Application error messages, stack traces, or migration failure output in the init container.

### Step 6: Check PVC binding status

```bash
kubectl get pvc -n <namespace> | grep -E 'NAME|Pending|Lost'
kubectl describe pvc <pvc-name> -n <namespace>
```

Expected output: PVCs in `Bound` status are healthy. `Pending` means the claim is not bound yet: no matching PV exists, provisioning has not finished or has failed, or the StorageClass uses `WaitForFirstConsumer` and the pod is not scheduled yet (the Events of `kubectl describe pvc` say which). `Lost` means the PV the claim was bound to no longer exists.

### Step 7: Check the PersistentVolumes and which claim each one names

```bash
kubectl get pv -o custom-columns='NAME:.metadata.name,PHASE:.status.phase,POLICY:.spec.persistentVolumeReclaimPolicy,CLASS:.spec.storageClassName,CLAIM_NS:.spec.claimRef.namespace,CLAIM:.spec.claimRef.name'
kubectl get volumeattachments
```

Expected output: One row per PV. `Released` means the claim it was bound to has been deleted and the volume, still holding that claim's data, has not been reclaimed. A StatefulSet pod's claim is named `<template-name>-<statefulset-name>-<ordinal>`. The second command lists which PV is attached to which node.

### Step 8: Check headless Service DNS

```bash
kubectl get svc <headless-svc-name> -n <namespace> \
  -o jsonpath='{.spec.clusterIP}'
kubectl run dns-test --rm -it --restart=Never --image=busybox:1.36 -- \
  nslookup <ready-pod-name>.<headless-svc-name>.<namespace>.svc.cluster.local
```

Expected output: `clusterIP` must be `None`. Look up a pod of the StatefulSet that is Ready: it must return that pod's IP. A pod that is not Ready (the stuck pod included) has no record unless the Service sets `publishNotReadyAddresses: true`, so a failed lookup of the stuck pod says nothing about the Service.

## Causes

### Cause A: Application crash or readiness probe failure in the new image

**Statement:** The updated container image crashes on startup or fails its readiness probe, preventing the pod from reaching Ready state and blocking the ordered rollout.

**Chain:**
- root: New image has a bug, misconfigured env var, or a readiness probe that fails with the new version.
- s1: The updated pod never transitions to Ready (it crashes on startup or its readiness probe keeps failing).
- s2: Under `OrderedReady` (the default) the controller waits for this pod to be Ready before it touches any other, and keeps waiting even after the template is corrected.
- D: The rolling update is stuck and `kubectl rollout status` hangs (see Symptom Recognition).

**Indicators:**
- root: [Step 5] Container logs show application exception, panic, or non-zero exit on startup.
- s1: [Step 4] Events show `Back-off restarting failed container` or `Readiness probe failed: ...`.

**Interventions:**
- **remediation** (root): Fix the image or readiness probe, then delete the broken pod so it is recreated from the fixed template.

  ```bash
  kubectl set image statefulset/<name> <container>=<registry>/<image>:<fixed-tag> -n <namespace>
  # Or, if the probe starts too early, set its delay (containers/0 is the first container)
  kubectl patch statefulset <name> -n <namespace> --type='json' \
    -p='[{"op":"add","path":"/spec/template/spec/containers/0/readinessProbe/initialDelaySeconds","value":60}]'
  # Normal graceful delete, of the stuck pod only
  kubectl delete pod <stuck-pod> -n <namespace>
  kubectl rollout status statefulset/<name> -n <namespace> --timeout=600s
  ```

  **Risk:** The rollout resumes and restarts the remaining pods one by one. Deleting the pod loses its logs and `emptyDir` data (save Step 5 output first); its PVC is kept. Undo: the rollback below. **Verification:** `kubectl rollout status` exits 0 with `partitioned roll out complete: <n> new pods have been updated...` (the wording even when `partition` is 0), and every pod is Ready.
- **mitigation** (s2): Roll back to the previous revision, then delete the broken pod. Reverting the template alone does not unblock the rollout.

  ```bash
  kubectl rollout undo statefulset/<name> -n <namespace>
  # Normal graceful delete, of the stuck pod only
  kubectl delete pod <stuck-pod> -n <namespace>
  kubectl rollout status statefulset/<name> -n <namespace> --timeout=300s
  ```

  **Risk:** Updated pods return to the previous revision; first check that it can read any data or schema the new version has written, which the rollback does not revert. The deleted pod's logs and `emptyDir` data are lost; its PVC is kept. **Duration:** Until the fixed image is ready. **Verification:** `kubectl rollout status` exits 0 and every pod is Ready on the previous image.

---

### Cause B: PVC stuck in Pending — no matching PersistentVolume

**Statement:** The stuck pod's PersistentVolumeClaim stays Pending because nothing can supply a volume for it: no PersistentVolume matches its StorageClass, capacity, and access mode, none can be provisioned, and no Released volume carries this claim's name.

**Chain:**
- root: The StorageClass does not exist, its provisioner is failing or out of capacity, or no available volume fits the claim's size and access mode.
- s1: The pod's PVC stays `Pending` because no matching PV can be bound.
- s2: The pod cannot be scheduled with its volume and remains `Pending`, blocking the rollout.
- D: The rolling update is stuck and does not progress (see Symptom Recognition).

**Indicators:**
- s1: [Step 6] `kubectl get pvc` shows a PVC in `Pending` state for the stuck pod.
- root: [Step 6] `kubectl describe pvc <pvc>` Events show `no persistent volumes available for this claim`, a `ProvisioningFailed` event, or a StorageClass that is not found; and [Step 7] no `Released` PV names this claim.

**Interventions:**
- **remediation** (root): Restore a source for the volume: bring back the StorageClass or its provisioner, add storage capacity, or, with static provisioning, create a PV that matches the claim.

  ```bash
  # Read-only: what the claim asks for, and what the class offers
  kubectl describe pvc <pvc-name> -n <namespace>
  kubectl get storageclass
  kubectl describe storageclass <sc-name>
  kubectl rollout status statefulset/<name> -n <namespace> --timeout=600s
  ```

  Do not free capacity by deleting PVCs that look unused: where the PV's reclaim policy is `Delete`, that destroys the volume and its data. If the partition was raised as a hold, set it back to the value recorded in Step 2.

  **Verification:** `kubectl get pvc -n <namespace>` shows the claim `Bound`; the pod starts and the rollout resumes.
- **mitigation** (s2): Hold lower-ordinal pods on the old revision, so that the rollout does not resume by itself once storage is back.

  ```bash
  # ONLY if the partition read in Step 2 is lower than the stuck pod's ordinal
  kubectl patch statefulset <name> -n <namespace> \
    -p '{"spec":{"updateStrategy":{"rollingUpdate":{"partition":<stuck-pod-ordinal>}}}}'
  ```

  **Risk:** Low if the partition is raised; lowering it releases the update to more pods. The stuck pod is not changed and its PVC stays `Pending`. Undo: patch the recorded value back; left in place, it keeps the rollout partial. **Duration:** Until storage is restored. **Verification:** Pods below the partition stay Ready on the old revision.

---

### Cause C: Claim was deleted and its data volume is left in Released state

**Statement:** The stuck pod's PersistentVolumeClaim was deleted and recreated, and the new claim stays Pending while the PersistentVolume with the pod's data sits in Released state (reclaim policy Retain), still tied to the deleted claim.

**Chain:**
- root: Someone or some automation deleted the pod's PVC. While the pod ran, the claim only showed `Terminating`; it disappeared when the rolling update removed the pod.
- s1: The PV's policy is `Retain`, so it keeps the data and becomes `Released`, its `claimRef` still holding the deleted claim's UID.
- s2: The controller recreates a claim with the same name. It cannot bind to the `Released` PV and no other volume can be supplied, so the pod stays `Pending`.
- D: The rolling update is stuck and does not progress (see Symptom Recognition).

**Indicators:**
- s1: [Step 7] A PV with phase `Released` and policy `Retain` names the stuck pod's own claim and namespace.
- s2: [Step 6] The stuck pod's PVC is `Pending` and is newer than the StatefulSet's other claims (AGE column).

**Interventions:**
- **mitigation** (s2): Confirm the cause, save the evidence, and take the rebinding to the cluster administrator and the owner of the data. This runbook gives no command that edits a `claimRef`.

  ```bash
  # Different UIDs confirm it: the PV is tied to the deleted claim, not to the recreated one
  kubectl get pv <pv-name> -o jsonpath='{.spec.claimRef.uid}{"\n"}'
  kubectl get pvc <pvc-name> -n <namespace> -o jsonpath='{.metadata.uid}{"\n"}'
  # Keep both objects: the PV records which disk holds the data
  kubectl get pv <pv-name> -o yaml > <pv-name>.yaml
  kubectl get pvc <pvc-name> -n <namespace> -o yaml > <pvc-name>.yaml
  ```

  **Risk:** None: the commands only read. The change that is needed is to reserve the `Released` PV for the recreated claim. Its risk is high: the pod starts on the old data and writes to it, and only a storage snapshot taken first undoes that. The data's owner decides whether this PV holds what this ordinal must have (several `Released` PVs can name one claim, and the other members may have moved on without it); the cluster administrator makes the change. Until then delete neither the PV nor its disk, and do not clear the whole `claimRef`: any matching claim could then take the volume with the old data on it. **Duration:** Until the PV is rebound. **Verification:** `kubectl get pvc <pvc-name> -n <namespace> -o jsonpath='{.status.phase}{" "}{.spec.volumeName}'` prints `Bound <pv-name>`, and the pod becomes Ready with its data.

If the new claim is already `Bound` to another volume, the pod started without its old data. Leave the `Released` PV as it is and treat the case as a data restore.

---

### Cause D: Init container failure (database migration or dependency check)

**Statement:** An init container performing database migration, schema validation, or peer-dependency checking fails on the new pod, preventing the main container from starting.

**Chain:**
- root: A new image version changes the migration logic, requires a schema that does not yet exist, or checks for a peer pod that is not yet updated.
- s1: The init container exits with a non-zero code; the pod shows `Init:Error` or `Init:CrashLoopBackOff`.
- s2: The main container never starts and the pod is never Ready.
- D: The rolling update halts (see Symptom Recognition).

**Indicators:**
- root: [Step 5] Init container logs show migration failure, connection refused to peer, or schema mismatch.
- s1: [Step 3] `kubectl get pods` shows STATUS `Init:CrashLoopBackOff` or `Init:Error`; [Step 4] the init container is `Terminated` with a non-zero exit code.

**Interventions:**
- **remediation** (root): Fix the init container image or command, then delete the broken pod so it is recreated from the fixed template. Under `OrderedReady` the controller does not replace it by itself.

  ```bash
  # initContainers/0 is the first init container; change the index for another one
  kubectl patch statefulset <name> -n <namespace> --type='json' \
    -p='[{"op":"replace","path":"/spec/template/spec/initContainers/0/image","value":"<fixed-init-image>"}]'
  # Normal graceful delete, of the stuck pod only
  kubectl delete pod <stuck-pod> -n <namespace>
  kubectl rollout status statefulset/<name> -n <namespace> --timeout=600s
  ```

  **Precondition:** No migration is running in the pod (Step 5 logs); deleting it mid-migration can leave the schema half changed. **Risk:** The migration runs again, so it must be safe to repeat. The pod's logs are lost; its PVC is kept. **Verification:** `kubectl describe pod <stuck-pod>` shows every init container `Terminated` with reason `Completed`, and the pod becomes Ready.
- **mitigation** (s2): Roll back to the previous revision, then delete the broken pod. Reverting the template alone does not unblock the rollout.

  ```bash
  kubectl rollout undo statefulset/<name> -n <namespace>
  # Normal graceful delete, of the stuck pod only; same precondition as above
  kubectl delete pod <stuck-pod> -n <namespace>
  ```

  **Risk:** Medium. A rollback does not undo schema changes already made: first confirm that the previous version works with the data as it is now. **Duration:** Until the fixed init container is ready. **Verification:** `kubectl rollout status statefulset/<name> -n <namespace>` exits 0 and every pod is Ready on the previous revision.

---

### Cause E: Partition set too high — intentional or accidental canary freeze

**Statement:** Every pod is healthy, but only the highest ordinals run the new version: the rolling update is held by a partition above 0, set on purpose or by accident, so lower-ordinal pods never receive the update.

**Chain:**
- root: `partition` was set for a staged/canary rollout (or set accidentally) and never lowered back to 0.
- s1: The controller updates only pods with ordinal >= partition; lower-ordinal pods retain the old spec.
- s2: `updatedReplicas` equals `replicas - partition`, never reaching `replicas`.
- D: The rollout appears stuck: `currentRevision` never equals `updateRevision`. `kubectl rollout status` does not hang here; it prints `partitioned roll out complete: <n> new pods have been updated...` and exits.

**Indicators:**
- root: [Step 2] The partition is greater than 0.
- s2: [Step 1] `updatedReplicas` equals `replicas - partition`, and `readyReplicas` equals `replicas`.

**Interventions:**
- **remediation** (root): Lower `partition` to 0 to release the remaining pods for update.

  ```bash
  kubectl patch statefulset <name> -n <namespace> \
    -p '{"spec":{"updateStrategy":{"rollingUpdate":{"partition":0}}}}'
  ```

  **Precondition:** Whoever set the partition confirms that the canary is finished and healthy. **Risk:** Medium. Every remaining pod is restarted on the new version, one at a time. Raising the partition again stops further updates but does not return updated pods to the old version; that needs `kubectl rollout undo statefulset/<name> -n <namespace>`. **Verification:** Step 1 shows `updatedReplicas` equal to `replicas` and `currentRevision` equal to `updateRevision`.

---

### Cause F: Pod stuck in Terminating due to node failure or finalizer

**Statement:** The old pod stays in Terminating because its node no longer responds or a finalizer blocks its deletion, so the controller cannot create the updated pod with the same name.

**Chain:**
- root: The node hosting the old pod is down or cut off, or a finalizer on the pod is never removed.
- s1: The old pod stays `Terminating`: the kubelet cannot confirm that it stopped, or the finalizer holds the object.
- s2: At most one pod may hold each identity, so no replacement is created.
- D: The rolling update is stuck (see Symptom Recognition).

**Indicators:**
- s1: [Step 3] The pod's STATUS is `Terminating` and its `deletionTimestamp` is long past.
- root: [Step 4] The pod's node is `NotReady`; or the node is `Ready` and the pod's `finalizers` list is not empty.

**Interventions:**
- **remediation** (root): Node down: bring it back, and the kubelet completes the deletion. If it cannot, delete its Node object, but only once the machine is confirmed off.

  ```bash
  # The instance ID is the last part of providerID
  kubectl get node <node-name> -o jsonpath='{.spec.providerID}{"\n"}'
  # AWS: must print stopped or terminated
  aws ec2 describe-instances --region <region> --instance-ids <instance-id> \
    --query 'Reservations[].Instances[].State.Name' --output text
  # GCP: must print TERMINATED
  gcloud compute instances describe <instance> --zone=<zone> --format='value(status)'
  # ONLY after that answer, while the machine stays off
  kubectl delete node <node-name>
  ```

  **Precondition:** `NotReady` is not proof: a cut-off node may still run the pod. If the check prints anything else or fails, do not delete: fix the network or wait. Azure, bare metal, elsewhere: this runbook gives no check; whoever runs the machines confirms the power-off and decides the delete. **Risk:** Cannot be undone: all the node's pods are removed from the API. If the machine still runs, two pods hold one identity (split brain, data loss). Force-deleting the pod has the same danger; this runbook gives no command for it. **Verification:** `kubectl get pods -n <namespace>` shows the replacement on another node; its volume can take about 6 minutes to detach from the dead node.
- **mitigation** (s1): Node `Ready`, finalizer present: find what should remove it. This runbook gives no command that removes a finalizer.

  ```bash
  kubectl get pod <stuck-pod> -n <namespace> -o jsonpath='{.metadata.finalizers}{"\n"}'
  # A webhook on pod UPDATE can block the removal
  kubectl get validatingwebhookconfigurations,mutatingwebhookconfigurations -o yaml
  ```

  **Risk:** None: the commands only read. Removing a finalizer by hand skips the cleanup it guards and cannot be undone: the owner of the controller that set it decides; a blocking webhook is its owner's to fix. **Duration:** Until that controller or webhook works again. **Verification:** The old pod is gone and a replacement is created.

---

### Cause G: Headless Service missing or misconfigured

**Statement:** The StatefulSet's headless Service does not exist, selects the wrong pods, or has a real cluster IP, so even Ready pods have no DNS name of their own and members that look up their peers at startup fail.

**Chain:**
- root: The headless Service is absent, has a real ClusterIP instead of `None`, or has a selector that does not match the StatefulSet pods.
- s1: The stable DNS names `<pod>.<svc>.<ns>.svc.cluster.local` do not resolve, even for Ready pods.
- s2: Applications that validate peer connectivity during startup fail readiness probes or crash.
- D: The pod never becomes Ready and the rolling update is blocked (see Symptom Recognition).

**Indicators:**
- root: [Step 8] `kubectl get svc <svc-name>` returns `NotFound`, or `clusterIP` is not `None`.
- s1: [Step 8] `nslookup` of a pod that is Ready fails or returns no address. (A failed lookup of a pod that is not Ready is not evidence for this Cause: it has no record unless the Service sets `publishNotReadyAddresses: true`.)

**Interventions:**
- **remediation** (root): Create the missing headless Service, or correct its selector. Its name must equal the StatefulSet's `spec.serviceName`.

  ```bash
  # Save the current Service, if there is one
  kubectl get svc <headless-svc-name> -n <namespace> -o yaml > svc-before.yaml
  kubectl apply -f - <<EOF
  apiVersion: v1
  kind: Service
  metadata:
    name: <headless-svc-name>
    namespace: <namespace>
  spec:
    clusterIP: None
    selector:
      <statefulset-label-key>: <statefulset-label-value>
    ports:
      - port: <app-port>
  EOF
  ```

  **Risk:** Low for a missing Service. On an existing one, list every port it already has, and expect clients to follow the new selector; undo with the saved file. `clusterIP` cannot be changed on an existing Service: if it has a real cluster IP, the apply is rejected (`may not change once set`) and the Service must be deleted and created again, which interrupts its clients. Plan that as a separate change. **Verification:** Step 8 returns the IP of a Ready pod, and the stuck pod passes its readiness probe after its next restart.

---

### Cause Z: Unidentified

**Statement:** The StatefulSet rollout is stuck for a reason not matched by the diagnostic steps above (e.g., admission webhook rejections, conflicting custom controllers, resource quota exhaustion, an `OnDelete` update strategy, or image registry connectivity issues).

**Chain:**
- root: An unidentified condition not covered by Causes A–G is blocking the rollout.
- D: The rolling update is stuck and no specific cause indicator matches (see Symptom Recognition).

**Indicators:**
- root: [Default] None of the specific cause indicators match after completing all diagnostic steps.

**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot, hold the rollout at the stuck ordinal, and escalate to the SME.

  ```bash
  # Collect diagnostics for escalation (read-only)
  kubectl describe statefulset <name> -n <namespace> > statefulset-describe.txt
  kubectl get events -n <namespace> --sort-by=.metadata.creationTimestamp >> statefulset-describe.txt
  # ONLY if the partition read in Step 2 is lower than the stuck pod's ordinal
  kubectl patch statefulset <name> -n <namespace> \
    -p '{"spec":{"updateStrategy":{"rollingUpdate":{"partition":<stuck-pod-ordinal>}}}}'
  ```

  **Risk:** Low if the partition is raised: lower-ordinal pods stay on the old revision and running pods are not restarted. Lowering it would release the update to more pods. Undo: patch back the value recorded in Step 2. **Duration:** Until root cause is identified and resolved. **Verification:** Pods below the partition stay Ready on the old revision; once the fix is applied and the partition is restored, the rollout completes.

## Prevention

Configure readiness and startup probes with sufficient timeouts for the application's actual startup time:

```yaml
readinessProbe:
  httpGet:
    path: /ready
    port: 8080
  initialDelaySeconds: 30
  periodSeconds: 10
  failureThreshold: 6
  timeoutSeconds: 5
startupProbe:
  httpGet:
    path: /ready
    port: 8080
  failureThreshold: 30
  periodSeconds: 10
```

Use partition for canary deployments before rolling out to all replicas:

```bash
# Set the partition BEFORE changing the template: only the highest-ordinal pod is updated
REPLICAS=$(kubectl get statefulset <name> -n <namespace> -o jsonpath='{.spec.replicas}')
kubectl patch statefulset <name> -n <namespace> \
  -p "{\"spec\":{\"updateStrategy\":{\"rollingUpdate\":{\"partition\":$((REPLICAS-1))}}}}"
# After the canary validates, complete the rollout (restarts every remaining pod, one at a time)
kubectl patch statefulset <name> -n <namespace> \
  -p '{"spec":{"updateStrategy":{"rollingUpdate":{"partition":0}}}}'
```

Set up a Prometheus alert for stalled rollouts:

```yaml
- alert: StatefulSetUpdateStalled
  expr: |
    (kube_statefulset_status_replicas_updated != kube_statefulset_replicas)
    and
    (changes(kube_statefulset_status_replicas_updated[15m]) == 0)
  for: 15m
  labels:
    severity: warning
  annotations:
    summary: "StatefulSet {{ $labels.namespace }}/{{ $labels.statefulset }} update stalled"
```

The alert also fires while a partition is deliberately held above 0.

Verify StorageClass provisioner health and available capacity before initiating an update:

```bash
kubectl get storageclass
kubectl get pv --sort-by=.spec.capacity.storage | grep Available
```

Delete a StatefulSet pod's PVC only when its data is no longer needed. A claim deleted while the pod runs stays `Terminating` and disappears only when the pod is replaced, which can be the next rolling update.

Keep revision history so that a rollback is possible (10 is the default; 0 disables rollback):

```yaml
spec:
  revisionHistoryLimit: 10
```

## Sources

- [Kubernetes: StatefulSets](https://kubernetes.io/docs/concepts/workloads/controllers/statefulset/) — Rolling update mechanics, partition semantics, pod management policies, and the forced-rollback procedure (revert the template, then delete the broken pods). Priority 1.
- [Kubernetes: Debug a StatefulSet](https://kubernetes.io/docs/tasks/debug/debug-application/debug-statefulset/) — Official debugging workflow for pods in Unknown and Terminating states. Priority 1.
- [Kubernetes: Force Delete StatefulSet Pods](https://kubernetes.io/docs/tasks/run-application/force-delete-stateful-set-pod/) — At-most-one semantics, force deletion risks, and deleting the Node object of a node confirmed dead. Priority 1.
- [Kubernetes: Node Shutdowns](https://kubernetes.io/docs/concepts/cluster-administration/node-shutdown/) — A StatefulSet pod on a shut-down node, and the forced volume detach after 6 minutes. Priority 1.
- [Kubernetes: Finalizers](https://kubernetes.io/docs/concepts/overview/working-with-objects/finalizers/) — Why a finalizer is not removed by hand. Priority 1.
- [AWS: EC2 instance lifecycle](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-instance-lifecycle.html) — `stopped` and `terminated` instances are shut down. Priority 1.
- [Google Cloud: Compute Engine instance lifecycle](https://docs.cloud.google.com/compute/docs/instances/instance-lifecycle) — `TERMINATED` means the stop has completed. Priority 1.
- [Kubernetes: Debug Pods](https://kubernetes.io/docs/tasks/debug/debug-application/debug-pods/) — General pod debugging commands applicable to StatefulSet pods. Priority 1.
- [Kubernetes: Persistent Volumes](https://kubernetes.io/docs/concepts/storage/persistent-volumes/) — `Released` phase, `Retain` policy, in-use protection, and reserving a PV through `claimRef`. Priority 1.
- [Kubernetes: DNS for Services and Pods](https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/) — A pod needs to be Ready to have a record. Priority 1.
