---
id: k8s-pvc-pending
title: "Kubernetes PersistentVolumeClaim Stuck in Pending"
domain: storage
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
  - pvc
  - persistent-volume
  - storage-class
  - csi
  - dynamic-provisioning
  - wait-for-first-consumer
  - ebs-csi
difficulty: intermediate
---

# Kubernetes PersistentVolumeClaim Stuck in Pending

## Symptom Recognition

- `kubectl get pvc -n <ns>` shows the claim with `STATUS=Pending`, an empty `VOLUME` column, and a non-zero `AGE`; the claim never transitions to `Bound`.
- Pods that reference the claim are themselves stuck `Pending`; `kubectl describe pod` shows the scheduler event `FailedScheduling` with message `pod has unbound immediate PersistentVolumeClaims` or `0/N nodes are available: N pod has unbound immediate PersistentVolumeClaims`.
- `kubectl describe pvc <name>` reports one of these events: `ProvisioningFailed` with `storageclass.storage.k8s.io "<class>" not found`; `ProvisioningFailed` with `rpc error: code = <X> desc = <Y>` (older external-provisioner releases prefix it with `failed to provision volume with StorageClass "<class>":`); `WaitForFirstConsumer` with `waiting for first consumer to be created before binding`; `WaitForPodScheduled` with `waiting for pod <pod> to be scheduled`; `ExternalProvisioning` with `waiting for a volume to be created, either by external provisioner "<driver>" or manually created by system administrator` (up to 1.27) or `Waiting for a volume to be created either by the external provisioner '<driver>' or manually by the system administrator` (from 1.28); `VolumeMismatch` or `FailedBinding` when the claim names a PV.
- The message of a CSI driver's `ProvisioningFailed` event carries the cloud error, for example `VolumeLimitExceeded`, `MaxIOPSLimitExceeded`, `InsufficientVolumeCapacity`, `InvalidParameterValue`, `UnauthorizedOperation`, `QUOTA_EXCEEDED`, or `DeadlineExceeded desc = context deadline exceeded`.
- Metrics: `kube_persistentvolumeclaim_status_phase{phase="Pending"} == 1` for the claim; `csi_sidecar_operations_seconds_count{method_name=~".*CreateVolume",grpc_status_code!="OK"}` increases; the cloud provider's audit log (CloudTrail `CreateVolume` events for EBS) shows the same error at the same time.

## Applicability

- Kubernetes 1.20+ clusters using dynamic provisioning via a StorageClass with either an in-tree provisioner or a CSI driver (`ebs.csi.aws.com`, `disk.csi.azure.com`, `pd.csi.storage.gke.io`, `driver.longhorn.io`, `rook-ceph.rbd.csi.ceph.com`, `cephfs.csi.ceph.com`, `vsphere.csi.vmware.com`, etc.).
- Diagnostic permissions required: `kubectl get/describe` on `persistentvolumeclaims`, `persistentvolumes`, `storageclasses`, `csidrivers`, `csistoragecapacities`, `events`, `pods`, `nodes`; `kubectl logs` on the CSI controller namespace (commonly `kube-system`, `longhorn-system`, `rook-ceph`); read access to the cloud provider's volume API (`ec2:DescribeVolumes`, `compute.disks.list`, `Microsoft.Compute/disks/read`).
- Required client tooling: `kubectl` v1.20+, `jq`, optional `aws`/`gcloud`/`az` CLI to inspect cloud-provider state and quotas.
- In-tree AWS EBS and GCE PD StorageClasses (`kubernetes.io/aws-ebs`, `kubernetes.io/gce-pd`) are served by the matching CSI driver by default from 1.23, so that driver must be installed.
- Out of scope: statically pre-provisioned PVs where dynamic provisioning is intentionally disabled by `storageClassName: ""` — those follow a different troubleshooting path documented under static binding.

## Diagnostic Steps

### Step 1: Capture the PVC events and message

```bash
kubectl describe pvc <pvc-name> -n <namespace> | sed -n '/Events:/,$p'
```

Expected output: an `Events` table from `kube-controller-manager` or `external-provisioner`. The Reason column should contain one of `WaitForPodScheduled`, `WaitForFirstConsumer`, `ExternalProvisioning`, `ProvisioningFailed`, `Provisioning`, or `ProvisioningSucceeded`. The Message column carries the verbatim error text used to pin the cause — capture the most recent `ProvisioningFailed` or `WaitForFirstConsumer` line exactly.

### Step 2: Inspect the PVC spec for the StorageClass and access modes

```bash
kubectl get pvc <pvc-name> -n <namespace> -o jsonpath='{"storageClassName="}{.spec.storageClassName}{"\naccessModes="}{.spec.accessModes}{"\nrequestedStorage="}{.spec.resources.requests.storage}{"\nvolumeName="}{.spec.volumeName}{"\nvolumeMode="}{.spec.volumeMode}{"\n"}'
```

Expected output: five labelled lines. `storageClassName` is either a named class or blank; blank means either the empty string `""` (which disables dynamic provisioning) or no key at all (which uses the default class), and `kubectl get pvc <pvc-name> -n <namespace> -o yaml` shows which. `accessModes` is one of `["ReadWriteOnce"]`, `["ReadOnlyMany"]`, `["ReadWriteMany"]`, `["ReadWriteOncePod"]`. A non-empty `volumeName` means the claim is pre-bound to a named PV; the binding then depends on that PV's state, not on dynamic provisioning.

### Step 3: Confirm the StorageClass exists and identify its provisioner

```bash
kubectl get storageclass
kubectl get storageclass <class-name> -o jsonpath='{"provisioner="}{.provisioner}{"\nvolumeBindingMode="}{.volumeBindingMode}{"\nreclaimPolicy="}{.reclaimPolicy}{"\nallowedTopologies="}{.allowedTopologies}{"\nparameters="}{.parameters}{"\n"}' 2>&1
```

Expected output: the list of all StorageClasses (the one with annotation `storageclass.kubernetes.io/is-default-class: "true"` is the default), followed by five labelled lines for the referenced class. A `NotFound` error from the second command means the class referenced in Step 2 does not exist. `provisioner` names the controller responsible for `CreateVolume` (for example `ebs.csi.aws.com`, `kubernetes.io/no-provisioner` for purely-static classes). `volumeBindingMode` is either `Immediate` (the default; the PVC is bound as soon as it is created) or `WaitForFirstConsumer` (binding deferred until a pod that references the PVC is scheduled).

### Step 4: Verify the CSI controller and node pods are Running

```bash
PROVISIONER=$(kubectl get storageclass <class-name> -o jsonpath='{.provisioner}')
echo "Provisioner: $PROVISIONER"
# Common controller deployments per provisioner:
kubectl get pods -A -l 'app in (ebs-csi-controller,ebs-csi-node,csi-azuredisk-controller,csi-azuredisk-node,csi-gce-pd-controller,csi-gce-pd-node,longhorn-csi-plugin,csi-rbdplugin,csi-cephfsplugin,vsphere-csi-controller,vsphere-csi-node)' -o wide
kubectl get csidrivers
# AWS EBS: the cloud identity linked to the controller's ServiceAccount (IRSA)
kubectl get serviceaccount ebs-csi-controller-sa -n kube-system -o jsonpath='{.metadata.annotations}{"\n"}'
```

Expected output: every controller and node-plugin pod in `Running` state with all containers Ready, and an entry in `csidrivers` whose name equals the StorageClass provisioner from Step 3. Pods in `CrashLoopBackOff`, `ImagePullBackOff`, or `Pending` mean the driver itself is broken — the PVC cannot be provisioned until the driver pods are healthy. An empty pod list proves nothing: the `app` label differs by driver and install method (the GCE PD driver's pods carry `app=gcp-compute-persistent-disk-csi-driver`), and a driver managed by the cloud provider may not show its controller. Rely on `kubectl get csidrivers` and look for the pods by name before concluding that the driver is missing.

### Step 5: Tail the CSI controller logs for the failing CreateVolume call

```bash
# Replace label/namespace per Step 4 output; for AWS EBS:
kubectl logs -n kube-system -l app=ebs-csi-controller -c csi-provisioner --tail=200 | grep -iE 'createvolume|failed|error|denied|limit'
kubectl logs -n kube-system -l app=ebs-csi-controller -c ebs-plugin --tail=200 | grep -iE 'createvolume|failed|error|denied|limit'
```

Expected output: the `csi-provisioner` sidecar log lines for the `CreateVolume` RPC and the driver-plugin container's response. A successful provision logs `successfully provisioned volume <id>`. Failures show the gRPC status code and the underlying cloud API error (`UnauthorizedOperation`, `VolumeLimitExceeded`, `InvalidParameterValue`, etc.). The exact error string is the strongest cause signal.

### Step 6: Check cloud-provider quota and capacity

```bash
# AWS EBS, in the cluster's region: GiB provisioned for one volume type, then the quotas with their codes
aws ec2 describe-volumes --region <region> --filters "Name=volume-type,Values=<volume-type>" --query 'sum(Volumes[].Size)'
aws service-quotas list-service-quotas --region <region> --service-code ebs --query 'Quotas[].[QuotaName,QuotaCode,Value]' --output table
# Alternative: GCP persistent disks (usage and limit), then the quota IDs
gcloud compute regions describe <region> --flatten='quotas[]' --format='table(quotas.metric,quotas.usage,quotas.limit)' | grep -i -E 'disk|ssd|hd[a-z]*_total'
gcloud quotas info list --service=compute.googleapis.com --project=<project> --format='value(quotaId)' | grep -i -E 'disk|ssd|hd[a-z]*-total'
# Alternative: Azure managed disks per region
az vm list-usage --location <region> --query "[?contains(name.value,'Disk')]" -o table
```

Expected output: the storage provisioned for the volume type and the region's quotas. EBS quotas are per region and per volume type, in TiB of storage (1 TiB = 1024 GiB) plus provisioned IOPS for io1/io2; no regional quota counts volumes. At the quota, a new `CreateVolume` returns `VolumeLimitExceeded` (`MaxIOPSLimitExceeded` for IOPS; `QUOTA_EXCEEDED` on GCP). `InsufficientVolumeCapacity` is different: the zone has no room for that type, whatever the quota.

### Step 7: Compare PVC topology requirements with available node zones

```bash
kubectl get nodes -o custom-columns=NAME:.metadata.name,ZONE:.metadata.labels.topology\\.kubernetes\\.io/zone,REGION:.metadata.labels.topology\\.kubernetes\\.io/region,UNSCHEDULABLE:.spec.unschedulable
kubectl get storageclass <class-name> -o jsonpath='{.allowedTopologies}'
# If a pod consumes the PVC, find its zone constraint:
kubectl get pod <consumer-pod> -n <namespace> -o jsonpath='{.spec.nodeSelector}{"\n"}{.spec.affinity.nodeAffinity}'
```

Expected output: every node's zone and region, the StorageClass `allowedTopologies` (a JSON object listing zones the provisioner may use, or `null`/missing for no constraint), and the consumer pod's node-affinity/nodeSelector. If `allowedTopologies` lists zones with no schedulable nodes, or the pod constrains itself to a zone not in `allowedTopologies`, the CSI driver cannot place the volume.

### Step 8: Check whether the consumer pod is scheduled (WaitForFirstConsumer case)

```bash
kubectl get pods -n <namespace> -o json | jq -r --arg pvc "<pvc-name>" '.items[] | select(.spec.volumes[]?.persistentVolumeClaim.claimName==$pvc) | {pod:.metadata.name,phase:.status.phase,node:.spec.nodeName,reason:(.status.conditions[]? | select(.type=="PodScheduled") | .reason)}'
```

Expected output: a JSON line per pod referencing the PVC. If the consumer pod has `phase: Pending` and `reason: Unschedulable`, the pod's own scheduling failure is what is blocking volume binding under `WaitForFirstConsumer`. If `phase: Pending` and `reason: SchedulingGated` or the consumer pod simply does not exist yet, the PVC will stay `Pending` until a referencing pod is created and is itself schedulable.

### Step 9: Check ResourceQuota for PVC and storage limits

```bash
kubectl describe resourcequota -n <namespace>
```

Expected output: `Resource`, `Used`, `Hard` columns. If `Used` equals `Hard` for `persistentvolumeclaims`, `requests.storage`, or `<storage-class>.storageclass.storage.k8s.io/persistentvolumeclaims`, the API server rejects new PVCs in the namespace at creation with `403 Forbidden`. A quota never leaves an existing PVC Pending, so this step explains a PVC that is missing, not one that is Pending.

### Step 10: Inspect a pre-bound PV when `volumeName` is set

```bash
PV=$(kubectl get pvc <pvc-name> -n <namespace> -o jsonpath='{.spec.volumeName}')
if [ -n "$PV" ]; then
  kubectl get pv "$PV" -o jsonpath='{"phase="}{.status.phase}{"\nstorageClassName="}{.spec.storageClassName}{"\naccessModes="}{.spec.accessModes}{"\ncapacity="}{.spec.capacity.storage}{"\nclaimRef.namespace/name="}{.spec.claimRef.namespace}{"/"}{.spec.claimRef.name}{"\n"}'
fi
```

Expected output: empty (no pre-binding — the PVC is using dynamic provisioning), or the named PV's `phase`, `storageClassName`, `accessModes`, `capacity`, and `claimRef`. If `phase` is `Released`, the PV holds a stale `claimRef` from a deleted PVC and the data that claim left; no claim can bind it until an administrator changes the `claimRef`.

## Causes

### Cause A: StorageClass does not exist or is not the cluster default

**Statement:** The PVC references a StorageClass name that is not present in the cluster, or omits `storageClassName` while no default StorageClass is configured, so the controller has no provisioner to invoke.

**Chain:**
- root: the PVC's referenced StorageClass is missing, or no default class exists when `storageClassName` is omitted.
- s1: the controller cannot resolve a provisioner — it either emits `ProvisioningFailed` `... not found` or finds no class and no volume for the claim.
- D: no `CreateVolume` is ever issued, so the PVC stays `Pending` (points at Symptom Recognition).

**Indicators:**
- root: [Step 2] the claim's YAML has no `storageClassName` key AND [Step 3] no StorageClass is marked `(default)`.
- s1: [Step 1] event message contains `storageclass.storage.k8s.io` and `not found`, or `no persistent volumes available for this claim and no storage class is set`.
- s1: [Step 3] `kubectl get storageclass <class-name>` returns `Error from server (NotFound)`.

**Interventions:**
- **remediation** (root): create the missing StorageClass, mark one existing class as default, or recreate the PVC with an existing class.

  ```bash
  # Option A: create the class the claim names (AWS EBS gp3 shown)
  kubectl apply -f - <<'EOF'
  apiVersion: storage.k8s.io/v1
  kind: StorageClass
  metadata:
    name: <class-name>
  provisioner: ebs.csi.aws.com
  volumeBindingMode: WaitForFirstConsumer
  reclaimPolicy: Delete   # deleting a claim deletes its volume; use Retain to keep data
  parameters:
    type: gp3
    csi.storage.k8s.io/fstype: ext4
  EOF

  # Option B: make an existing class the default (only if Step 3 shows none)
  kubectl patch storageclass <existing-class> \
    -p '{"metadata":{"annotations":{"storageclass.kubernetes.io/is-default-class":"true"}}}'

  # Option C: recreate the claim with an existing class
  # ONLY while it is Pending (`kubectl get pvc` shows no VOLUME): deleting a Bound claim
  # whose volume has reclaim policy Delete destroys the volume and its data
  kubectl get pvc <pvc-name> -n <namespace> -o yaml > /tmp/pvc.yaml
  # set spec.storageClassName in /tmp/pvc.yaml, then:
  kubectl delete pvc <pvc-name> -n <namespace>
  kubectl apply -f /tmp/pvc.yaml
  ```

  **Risk:** Option B changes the cluster for every later claim without a class; undo by setting the annotation to `"false"`. It fills in an existing claim only on Kubernetes 1.26+, and never one with `storageClassName: ""`; use Option C for those. Option C loses nothing while the claim is Pending. A StatefulSet can recreate a claim of its `volumeClaimTemplates` with the template's class: leave that claim to the StatefulSet's owner. **Verification:** the PVC becomes `Bound`, or, with `WaitForFirstConsumer`, becomes `Bound` once a pod that uses it is scheduled.

### Cause B: CSI controller pods are not Running

**Statement:** The CSI driver for the StorageClass is uninstalled, crashed, or has no Ready controller pod, so nothing answers the claim: it shows only `ExternalProvisioning` events and no `Provisioning` or `ProvisioningFailed` event from the driver.

**Chain:**
- root: the CSI controller deployment is uninstalled, `CrashLoopBackOff`, `ImagePullBackOff`, or `Pending`.
- s1: no live `external-provisioner` holds the lease, so no `CreateVolume` call reaches the driver plugin.
- D: the controller surfaces `ExternalProvisioning` indefinitely and the PVC stays `Pending` (points at Symptom Recognition).

**Indicators:**
- root: [Step 4] one or more CSI controller pods are `CrashLoopBackOff`, `ImagePullBackOff`, `Pending`, or `Error`.
- root: [Step 4] `kubectl get csidrivers` does not list the provisioner named in the StorageClass.
- s1: [Step 1] the event reason is `ExternalProvisioning`, repeating, and no `Provisioning` or `ProvisioningFailed` event follows it. (Every claim that waits for an external provisioner gets `ExternalProvisioning`; alone it proves nothing.)

**Interventions:**
- **remediation** (root): fix what stops the controller pod, or install the driver if it is not installed by any method.

  ```bash
  # 1) Installed but not Ready: find out why (AWS EBS shown)
  kubectl describe pods -n kube-system -l app=ebs-csi-controller
  kubectl logs -n kube-system -l app=ebs-csi-controller -c ebs-plugin --tail=200

  # 2) ONLY if `kubectl get csidrivers` lacks the driver and no cloud add-on or GitOps tool manages it
  helm repo add aws-ebs-csi-driver https://kubernetes-sigs.github.io/aws-ebs-csi-driver
  helm repo update
  helm upgrade --install aws-ebs-csi-driver aws-ebs-csi-driver/aws-ebs-csi-driver \
    --namespace kube-system
  ```

  **Risk:** Installing adds cluster-wide controllers and a DaemonSet, and needs a cluster administrator; a second copy beside a managed one leaves two owners for the same objects. Undo a fresh install with `helm uninstall aws-ebs-csi-driver -n kube-system`, before any volume uses it. **Verification:** `kubectl get pods -n kube-system -l app=ebs-csi-controller` shows all pods Ready; `kubectl describe pvc <pvc-name>` shows a `Provisioning` event followed by `ProvisioningSucceeded`.
- **mitigation** (s1): restart the controller deployment to recover a wedged but installed sidecar.

  ```bash
  kubectl rollout restart deployment -n kube-system ebs-csi-controller
  kubectl rollout status deployment -n kube-system ebs-csi-controller --timeout=120s
  ```

  **Risk:** While the pods are replaced, provisioning and attaching of volumes pause for the whole cluster; mounted volumes are not touched. Save the logs first. **Duration:** Minutes; if the pods fail again, the cause is still there. **Verification:** controller pods are Ready and a new `Provisioning` event appears on the PVC.

### Cause C: StorageClass uses WaitForFirstConsumer and no consumer pod is scheduled

**Statement:** The StorageClass waits for its first consumer, so no volume is created until a pod that uses the PVC is scheduled, and no such pod exists or the one that exists cannot be scheduled.

**Chain:**
- root: the StorageClass uses `volumeBindingMode: WaitForFirstConsumer`, deferring provisioning until a consumer pod schedules.
- s1: no referencing pod is schedulable (none exists, or every one is `Pending`/`Unschedulable`/`SchedulingGated`), so no node zone is selected.
- D: `CreateVolume` is never called and the PVC stays `Pending` (points at Symptom Recognition).

**Indicators:**
- root: [Step 3] `volumeBindingMode` is `WaitForFirstConsumer`.
- s1: [Step 1] PVC event reason is `WaitForFirstConsumer` with `waiting for first consumer to be created before binding` (no pod uses the claim), or `WaitForPodScheduled` with `waiting for pod <pod> to be scheduled`.
- s1: [Step 8] no pod references the PVC, or every referencing pod is `Pending` with `reason: Unschedulable` / `SchedulingGated`.

**Interventions:**
- **remediation** (s1): with no consumer pod, start the workload: the claim is healthy. With an unschedulable one, read its events and change only what they name.

  ```bash
  kubectl describe pod <consumer-pod> -n <namespace> | sed -n '/Events:/,$p'
  # Insufficient cpu/memory: lower the requests of the named container to what it really uses
  kubectl set resources deployment/<deployment> -n <namespace> -c <container> \
    --requests=cpu=<cpu>,memory=<memory>
  # Untolerated taint: read the current tolerations, then append one matching the taint
  kubectl get deployment/<deployment> -n <namespace> -o jsonpath='{.spec.template.spec.tolerations}'
  kubectl patch deployment/<deployment> -n <namespace> --type=json \
    -p='[{"op":"add","path":"/spec/template/spec/tolerations/-","value":{"key":"<key>","operator":"Equal","value":"<value>","effect":"<effect>"}}]'
  # Node affinity or nodeSelector that no node satisfies: correct it
  kubectl edit deployment/<deployment> -n <namespace>
  ```

  If the pod template has no `tolerations` list, the append is rejected: use the path `/spec/template/spec/tolerations` with `"value":[{...}]` (on an existing list that form replaces it).

  **Risk:** Each change rolls every pod of the Deployment; undo with `kubectl rollout undo deployment/<deployment> -n <namespace>`. Requests set too low expose the pod to eviction. Tolerate only a taint whose owner agrees that this workload may run there. Do not move the claim to an `Immediate` class instead: its volume may be created in a zone where the pod cannot run. **Verification:** the consumer pod reaches `Running` and `kubectl get pvc <pvc-name> -n <namespace>` shows `Bound`.

### Cause D: CSI driver lacks cloud-provider IAM permissions

**Statement:** The CSI controller's cloud identity has no permission to create volumes, so every `CreateVolume` is rejected with an authorization error and the PVC stays `Pending`.

**Chain:**
- root: the controller's bound identity (instance profile, IRSA, Pod Identity, service account key) lacks the required volume-API permissions.
- s1: each `CreateVolume` is rejected with `UnauthorizedOperation`/`AccessDenied`/`PERMISSION_DENIED`, logged by the controller plugin.
- s2: the `external-provisioner` surfaces it as `ProvisioningFailed` with the cloud error in the message.
- D: no volume is created and the PVC stays `Pending` (points at Symptom Recognition).

**Indicators:**
- root: [Step 4] on EKS with IRSA, the ServiceAccount `ebs-csi-controller-sa` has no `eks.amazonaws.com/role-arn` annotation. (Not conclusive alone: EKS Pod Identity and key-based credentials use no annotation.)
- s1: [Step 5] controller logs contain `UnauthorizedOperation`, or `Error 403` with a missing permission on GCP.
- s2: [Step 1] event message contains `UnauthorizedOperation`, `AccessDenied`, or `PERMISSION_DENIED`.

**Interventions:**
- **mitigation** (s1): confirm which permission or link is missing and take it to the owner of the cloud account's IAM. This runbook gives no command that grants access.

  ```bash
  # AWS EKS with IRSA: the role linked to the driver (empty: no link), then the policies on that role
  kubectl get serviceaccount ebs-csi-controller-sa -n kube-system \
    -o jsonpath='{.metadata.annotations.eks\.amazonaws\.com/role-arn}{"\n"}'
  aws iam list-attached-role-policies --role-name <ebs-csi-irsa-role>
  # The refused call, as evidence
  kubectl logs -n kube-system -l app=ebs-csi-controller -c ebs-plugin --tail=200 | grep -iE 'unauthorized|denied'

  # GCP, driver installed from its repository: the roles of the service account it was deployed with
  gcloud projects get-iam-policy <project> --flatten='bindings[].members[]' \
    --filter="bindings.members~'serviceAccount:<gsa>@<project>.iam.gserviceaccount.com'" --format='value(bindings.role)'
  ```

  **Risk:** None: the commands only read. The change to ask for widens access, so the IAM owner decides it: the driver's documented policy on the driver's own role and nothing wider (AWS with IRSA: `AmazonEBSCSIDriverPolicyV2`, which covers only volumes tagged `ebs.csi.aws.com/cluster=true`), or the missing role link on the ServiceAccount. The role must serve the CSI driver alone: anything else that can assume it gains the same rights. The older `AmazonEBSCSIDriverPolicy` reaches volumes the driver does not own, and `roles/compute.storageAdmin` on GCP covers every disk in the project. On GKE the managed driver is GKE's to configure. **Duration:** Until the IAM owner has made the change. **Verification:** Step 5 shows a new `CreateVolume` without `UnauthorizedOperation`; the PVC binds (`ProvisioningSucceeded`).

### Cause E: Cloud-provider quota or capacity is exhausted

**Statement:** The cloud provider refuses new volumes because the region's quota for that volume type (total storage or IOPS) is used up, or because the requested zone has no capacity left for it.

**Chain:**
- root: the volume type's regional quota is reached, or the zone lacks capacity.
- s1: each `CreateVolume` cloud-API call returns `VolumeLimitExceeded`/`MaxIOPSLimitExceeded`/`QUOTA_EXCEEDED`, or `InsufficientVolumeCapacity`.
- s2: the CSI driver surfaces `ProvisioningFailed` and the `external-provisioner` retries with backoff.
- D: no volume is created and the PVC stays `Pending` (points at Symptom Recognition).

**Indicators:**
- root: [Step 6] storage (or IOPS) provisioned for the volume type is at or near its quota. For a capacity shortage it is not.
- s1: [Step 1] event message contains `VolumeLimitExceeded`, `MaxIOPSLimitExceeded` or `QUOTA_EXCEEDED` (quota), or `InsufficientVolumeCapacity` (capacity). `RequestLimitExceeded` is API throttling, not this Cause.

**Interventions:**
- **remediation** (root): quota reached: request an increase of the quota that Step 6 shows as full. The provider reviews the request.

  ```bash
  # AWS: value is the new total, in the quota's own unit (TiB for storage)
  aws service-quotas request-service-quota-increase --region <region> \
    --service-code ebs --quota-code <quota-code> --desired-value <new-total>
  # GCP: quota ID from Step 6; value is the new total
  gcloud quotas preferences create --project=<project> --service=compute.googleapis.com \
    --quota-id=<quota-id> --dimensions=region=<region> --preferred-value=<new-total>
  ```

  Azure: portal, Quotas, My quotas; a non-adjustable quota needs a support request.

  Freeing storage instead: review `Released` PVs and unattached disks one at a time with the owner of the data. An unattached disk may hold data kept on purpose (policy `Retain`), and deleting it cannot be undone. Deleting only the PV frees no quota and loses the record of which disk it was.

  **Risk:** The request changes no volume; a higher quota allows more spending. **Verification:** Step 6 shows the new quota; the PVC binds at the next retry (at most about 5 minutes apart by default).
- **mitigation** (s1): recreate the claim with a class that uses another volume type or zone with room. A quota increase does not cure a capacity shortage.

  ```bash
  kubectl get pvc <pvc-name> -n <namespace> -o yaml > /tmp/pvc.yaml
  # set spec.storageClassName to the other class, then, ONLY while the claim is Pending (`kubectl get pvc` shows no VOLUME):
  kubectl delete pvc <pvc-name> -n <namespace>
  kubectl apply -f /tmp/pvc.yaml
  ```

  **Risk:** Nothing is lost while the claim is Pending; deleting a Bound claim whose volume has policy `Delete` destroys its data. Another type has other performance and cost. **Duration:** Until quota or capacity returns; moving back needs a data copy. **Verification:** the PVC binds.

### Cause F: PVC access mode is not supported by the provisioner

**Statement:** The PVC requests an access mode (typically `ReadWriteMany`) that the CSI driver behind the StorageClass does not support, so the driver rejects every attempt to create the volume.

**Chain:**
- root: the PVC requests `ReadWriteMany` against a block-storage driver that offers it only for raw block volumes or not at all.
- s1: the API server accepts the PVC, but `CreateVolume` is refused with an invalid-argument error about unsupported capabilities or access modes.
- D: no compatible volume can be created and the PVC stays `Pending` (points at Symptom Recognition).

**Indicators:**
- root: [Step 2] `accessModes` contains `ReadWriteMany` AND [Step 3] provisioner is a block-storage driver (`ebs.csi.aws.com`, `disk.csi.azure.com`, `pd.csi.storage.gke.io`).
- s1: [Step 1] event message contains `not supported` (for EBS: `Volume capabilities not supported`, code `InvalidArgument`).

**Interventions:**
- **remediation** (root): recreate the PVC against a shared-filesystem class that supports RWX, or with `ReadWriteOnce` if only one node ever mounts it.

  ```bash
  # Find a shared-filesystem class
  kubectl get storageclass
  # Keep the original manifest
  kubectl get pvc <pvc-name> -n <namespace> -o yaml > /tmp/pvc-orig.yaml
  cat > /tmp/pvc-rwx.yaml <<EOF
  apiVersion: v1
  kind: PersistentVolumeClaim
  metadata:
    name: <pvc-name>
    namespace: <namespace>
  spec:
    accessModes: ["ReadWriteMany"]
    storageClassName: <efs-or-equivalent-class>
    resources:
      requests:
        storage: <size>
  EOF
  # ONLY while the claim is Pending (`kubectl get pvc` shows no VOLUME): deleting a Bound claim
  # whose volume has reclaim policy Delete destroys the volume and its data
  kubectl delete pvc <pvc-name> -n <namespace>
  kubectl apply -f /tmp/pvc-rwx.yaml
  ```

  **Risk:** Nothing is lost while the claim is Pending; undo by applying `/tmp/pvc-orig.yaml` again after deleting the new claim, before data is written to it. A network filesystem behaves differently from a block device (latency, locking): check that the application supports it. **Verification:** `kubectl get pvc <pvc-name> -n <namespace>` shows `Bound` with the new class, and pods on different nodes can write to the volume.

### Cause G: PVC requests a size, type, or zone the provisioner cannot satisfy

**Statement:** The PVC asks for a size outside the volume type's limits, an invalid volume type, or a zone that the StorageClass's `allowedTopologies` excludes, so the volume is rejected with a validation or topology error.

**Chain:**
- root: the requested size is outside the volume type's limits, the type is invalid, or `allowedTopologies` excludes the zone.
- s1: `CreateVolume` is rejected with `InvalidParameterValue` or a topology mismatch.
- D: no volume is created and the PVC stays `Pending` (points at Symptom Recognition).

**Indicators:**
- root: [Step 2] `requestedStorage` is below the minimum of the volume type (EBS: 4 GiB for io1/io2, 125 GiB for st1/sc1; GCE: 200 GiB for a regional pd-standard). The EBS driver rounds sizes up to a whole GiB, so a small gp2/gp3 request is not rejected.
- root: [Step 7] StorageClass `allowedTopologies` excludes every zone where a candidate consumer node lives.
- s1: [Step 1] event message contains `InvalidParameterValue`, `topology`, or `accessibility requirements`.

**Interventions:**
- **remediation** (root): recreate the PVC with a valid size or class, or make the StorageClass and the consumer pod agree on a zone.

  ```bash
  # Size or type
  kubectl get pvc <pvc-name> -n <namespace> -o yaml > /tmp/pvc.yaml
  # correct spec.resources.requests.storage or spec.storageClassName, then, ONLY while the claim is
  # Pending (`kubectl get pvc` shows no VOLUME): deleting a Bound claim with reclaim policy Delete destroys its data
  kubectl delete pvc <pvc-name> -n <namespace>
  kubectl apply -f /tmp/pvc.yaml

  # Zone, option 1: add the missing zones to the class
  kubectl get storageclass <class> -o yaml > /tmp/sc-before.yaml
  kubectl edit storageclass <class>   # allowedTopologies
  # Zone, option 2: keep the pod in a zone the class covers
  kubectl patch deployment <deployment> -n <namespace> --type=strategic \
    -p '{"spec":{"template":{"spec":{"nodeSelector":{"topology.kubernetes.io/zone":"<allowed-zone>"}}}}}'
  ```

  **Risk:** A volume cannot be shrunk later, so do not oversize it. Option 1 affects every later claim of the class: its owner must confirm that the restriction was not deliberate; undo by restoring the saved zones. Option 2 rolls every pod of the Deployment and ties it to one zone; undo with `kubectl rollout undo deployment/<deployment> -n <namespace>`. **Verification:** `kubectl get pvc <pvc-name> -n <namespace>` reaches `Bound`; the consumer pod runs in a permitted zone and mounts the volume.

### Cause H: Pre-bound PV is missing or incompatible

**Statement:** The PVC names a specific PV in `spec.volumeName`, but that PV does not exist, is still tied to another or a deleted claim (`Released`), or differs in class, size, or access mode, so the PVC cannot bind to it.

**Chain:**
- root: `spec.volumeName` names a PV that is missing, `Released` (stale `claimRef`), or mismatched.
- s1: with `volumeName` set the controller skips dynamic provisioning, and binding to the named PV fails.
- D: the PVC stays `Pending` (points at Symptom Recognition).

**Indicators:**
- root: [Step 2] `volumeName` is set to a non-empty value.
- s1: [Step 10] the named PV is NotFound, is `Released`, or differs from the PVC.
- s1: [Step 1] the event is `VolumeMismatch` (`Cannot bind to requested volume`) or `FailedBinding` (`already bound to a different claim`); for a missing PV there is no event.

**Interventions:**
- **mitigation** (s1): Case 1, `Released` PV: save it and take it to the data's owner and the cluster administrator. This runbook gives no command that edits a `claimRef`.

  ```bash
  kubectl get pv <pv-name> -o yaml > /tmp/pv-before.yaml
  ```

  **Risk:** None: it only reads. Reserving the PV for this claim lets the pod read and overwrite the previous claimant's data; only a snapshot taken first undoes that. The data's owner decides. **Duration:** Until the PV is rebound. **Verification:** the PVC is `Bound` to `<pv-name>`.
- **remediation** (root): Case 2, missing PV (AWS EBS): recreate it for the disk that was provisioned under its name.

  ```bash
  # Must list exactly one disk, State available; gives its ID, zone and size
  aws ec2 describe-volumes --region <region> --filters "Name=tag:CSIVolumeName,Values=<pv-name>" \
    --query 'Volumes[].[VolumeId,State,AvailabilityZone,Size]' --output text
  # Must print nothing: no PV in this cluster names the disk
  kubectl get pv -o yaml | grep <volume-id>
  kubectl apply -f - <<EOF
  apiVersion: v1
  kind: PersistentVolume
  metadata:
    name: <pv-name>
  spec:
    capacity: {storage: <size>Gi}
    accessModes: ["ReadWriteOnce"]
    storageClassName: "<class-of-the-pvc>"
    persistentVolumeReclaimPolicy: Retain
    claimRef: {namespace: <namespace>, name: <pvc-name>}
    csi: {driver: ebs.csi.aws.com, fsType: <filesystem-on-the-disk>, volumeHandle: <volume-id>}
    nodeAffinity:
      required:
        nodeSelectorTerms:
          - matchExpressions:
              - {key: topology.kubernetes.io/zone, operator: In, values: [<zone-of-the-disk>]}
  EOF
  ```

  **Risk:** The claim gets the disk's data: its owner must agree. If a check answers otherwise or cannot be made, do not apply: the disk may be another workload's. Undo before use: delete the PV; `Retain` keeps the disk. **Verification:** the PVC is `Bound`.

Case 3, a PV that does not match: correct the claim to fit the PV. Recreating it without `volumeName` gives a new, empty volume: right only if the old data is not needed.

### Cause Z: Unidentified

**Statement:** The PVC is confirmed Pending with dynamic provisioning enabled, but none of the indicators for Causes A through H match the gathered evidence.

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the platform/CSI-driver SME or cloud provider.

  ```bash
  # Bundle all relevant state for handoff
  mkdir -p /tmp/pvc-diag
  kubectl describe pvc <pvc-name> -n <namespace> > /tmp/pvc-diag/pvc.txt
  kubectl get pvc <pvc-name> -n <namespace> -o yaml > /tmp/pvc-diag/pvc.yaml
  kubectl get storageclass <class> -o yaml > /tmp/pvc-diag/storageclass.yaml 2>&1
  kubectl get csidriver -o yaml > /tmp/pvc-diag/csidrivers.yaml
  kubectl get events -n <namespace> --sort-by=.lastTimestamp > /tmp/pvc-diag/events.txt
  kubectl logs -n kube-system -l app=ebs-csi-controller --all-containers=true --tail=500 > /tmp/pvc-diag/csi-controller.log 2>&1
  kubectl get pods -n <namespace> -o yaml > /tmp/pvc-diag/pods.yaml
  kubectl version > /tmp/pvc-diag/cluster-version.txt
  tar czf /tmp/pvc-diag.tar.gz -C /tmp pvc-diag
  ```

  **Risk:** Capturing context is read-only, but pod manifests and driver logs can hold secrets: redact before sharing externally. **Duration:** Minutes; hand the bundle to the platform team, CSI driver maintainers, or the cloud provider's support channel. **Verification:** the support case is acknowledged with a ticket ID; once a workaround is provided, re-test the original PVC and confirm transition to `Bound`.

## Prevention

- Enforce a default StorageClass in every cluster: set `storageclass.kubernetes.io/is-default-class: "true"` on exactly one class, and add a CI check that fails any cluster manifest where the count of default classes is not 1.
- Prefer `volumeBindingMode: WaitForFirstConsumer` for zone-aware provisioners (EBS, GCE PD, Azure Disk). This eliminates the entire class of "volume in zone A, pod scheduled to zone B" failures that haunt Immediate binding.
- Monitor CSI controller health: alert on `kube_deployment_status_replicas_available{deployment=~"<csi>-controller"} == 0` for 5 minutes and on `csi_sidecar_operations_seconds_count{method_name=~".*CreateVolume",grpc_status_code!="OK"}` increasing for 10 minutes. The label `method_name` holds the gRPC method.
- Track cloud-provider quota headroom: page when the storage provisioned for an EBS volume type exceeds 80% of that type's regional quota. Quota raises are reviewed and take time; do not wait for the saturation event.
- Set per-namespace `ResourceQuota` for `persistentvolumeclaims` and `requests.storage` so a runaway controller in one namespace cannot exhaust cluster-wide capacity. Add `<class>.storageclass.storage.k8s.io/persistentvolumeclaims` to scope by class for shared multi-tenant clusters.
- Keep disks that hold data worth keeping under reclaim policy `Retain`, and record the owner of every `Released` PV: it is the only record in the cluster of which disk held which claim's data.
- Pin a known-good CSI driver version in cluster bootstrap (Helm chart with explicit `image.tag`) and gate upgrades behind a canary cluster. Driver upgrades can introduce schema-incompatible changes that strand existing PVCs.
- Run `kubectl get pvc --all-namespaces -o jsonpath='{range .items[?(@.status.phase=="Pending")]}{.metadata.namespace}{"/"}{.metadata.name}{"\n"}{end}'` from a scheduled job and alert when any PVC stays Pending for more than 10 minutes (the external-provisioner retries at most every 5 minutes by default). Field selectors do not support a PVC's `status.phase`.
- Document the IAM/IRSA/Workload-Identity role required by the CSI driver in the cluster bootstrap Terraform/Pulumi module, and validate the binding on every cluster create. On AWS, `AmazonEBSCSIDriverPolicyV2` limits the driver to volumes it tagged and is the policy to use with IRSA; for new EKS clusters with EKS Pod Identity the driver recommends `AmazonEBSCSIDriverEKSClusterScopedPolicy`, which also isolates clusters from each other.
- Capture the bound PV name into Helm/Kustomize annotations on the consuming workload so post-mortem investigators can immediately correlate Pending PVCs with their consumer pods.
- For shared-filesystem use cases, standardize on a single RWX driver (EFS, Filestore, Azure Files) and a single StorageClass per cluster to avoid the Cause F drift where developers pick a block class by mistake.

## Sources

- [Persistent Volumes - Kubernetes Documentation](https://kubernetes.io/docs/concepts/storage/persistent-volumes/) — Priority 1. PVC lifecycle states (Pending/Bound/Released/Lost), dynamic vs static provisioning behavior, `DefaultStorageClass` admission controller requirement, capacity/access-mode matching rules, and the explicit-empty `storageClassName: ""` disable-dynamic semantic.
- [Storage Classes - Kubernetes Documentation](https://kubernetes.io/docs/concepts/storage/storage-classes/) — Priority 1. StorageClass fields used in diagnosis: `provisioner`, `volumeBindingMode` (Immediate vs WaitForFirstConsumer behavior), `allowedTopologies`, `reclaimPolicy`, `allowVolumeExpansion`, `parameters`, the `storageclass.kubernetes.io/is-default-class` annotation, and the multiple-default tiebreaker rule.
- [Dynamic Volume Provisioning - Kubernetes Documentation](https://kubernetes.io/docs/concepts/storage/dynamic-provisioning/) — Priority 1. End-to-end dynamic provisioning flow, controller responsibilities, and what triggers `ProvisioningFailed` versus `ProvisioningSucceeded` events.
- [CSI Volumes - Kubernetes Documentation](https://kubernetes.io/docs/concepts/storage/volumes/#csi) — Priority 1. CSI driver registration via the `CSIDriver` resource, controller/node-plugin split, and accessibility requirement (topology) plumbing through `CreateVolume`.
- [kube-scheduler volume binding plugin - Kubernetes source](https://github.com/kubernetes/kubernetes/blob/master/pkg/scheduler/framework/plugins/volumebinding/volume_binding.go) — Priority 1. The message `pod has unbound immediate PersistentVolumeClaims`.
- [PersistentVolume controller - Kubernetes source](https://github.com/kubernetes/kubernetes/blob/master/pkg/controller/volume/persistentvolume/pv_controller.go) — Priority 1. Event reasons and messages (`ExternalProvisioning`, `WaitForPodScheduled`, `VolumeMismatch`, `FailedBinding`) and how a PV reserved through `claimRef` binds.
- [Amazon EBS quotas - AWS Documentation](https://docs.aws.amazon.com/ebs/latest/userguide/ebs-resource-quotas.html) — Priority 1. Quotas are storage and IOPS per volume type and region.
- [Amazon EC2 API error codes - AWS Documentation](https://docs.aws.amazon.com/AWSEC2/latest/APIReference/errors-overview.html) — Priority 1. `VolumeLimitExceeded`, `MaxIOPSLimitExceeded`, `InsufficientVolumeCapacity`, `RequestLimitExceeded`, `UnauthorizedOperation`.
- [Cloud Quotas with gcloud - Google Cloud Documentation](https://cloud.google.com/docs/quotas/gcloud-cli-examples) — Priority 1. `gcloud quotas info list` and `gcloud quotas preferences create`.
- [Quotas overview - Azure Documentation](https://learn.microsoft.com/en-us/azure/quotas/quotas-overview) — Priority 1. Adjustable quotas through My quotas; others through a support request.
- [AWS EBS CSI Driver - GitHub repository](https://github.com/kubernetes-sigs/aws-ebs-csi-driver) — Priority 1. IAM policies and when to use each, IRSA wiring via the `eks.amazonaws.com/role-arn` annotation on `ebs-csi-controller-sa`, StorageClass parameters, the static-provisioning example, and the `CSIVolumeName` tag on every volume the driver creates.
- [CSI external-provisioner - GitHub repository](https://github.com/kubernetes-csi/external-provisioner) — Priority 1. What the sidecar does on a claim, leader election, retry/backoff logic (`csi-provisioner --retry-interval-start`, `--retry-interval-max`).
