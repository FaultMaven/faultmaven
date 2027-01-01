---
id: "aks-upgrade-failure"
title: "AKS cluster/node-pool upgrade fails: PDB eviction, quota, subnet, or allocation"
domain: compute
service: azure-aks
symptom_class: [deployment_failure]
severity: high
scope: global
version: "1.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [upgrade-failed, pod-drain-failure, quota-exceeded, subnet-is-full, allocation-failed, max-surge]
difficulty: advanced
---

## Symptom Recognition

An `az aks upgrade` or `az aks nodepool upgrade` operation fails and the cluster/node pool enters a `Failed` provisioning state. The operation surfaces one of these error strings:

- `(UpgradeFailed) Drain node aks-<nodepool-name>-xxxxxxxx-vmssxxxxxx failed when evicting pod <pod-name> failed with Too Many Requests error. This error is often caused by a restrictive Pod Disruption Budget (PDB) policy. ... Original error: Cannot evict pod as it would violate the pod's disruption budget.. PDB debug info: <namespace>/<pod-name> blocked by pdb <pdb-name> with 0 unready pods.`
- `Code: QuotaExceeded Message: Operation could not be completed as it results in exceeding approved standardDSv3Family Cores quota. ... Current Limit: 1500, Current Usage: 1500, Additional Required: 16, (Minimum) New Limit Required: 1516.`
- `Code: ErrCode_InsufficientVCPUQuota Message: Insufficient vcpu quota requested 48, remaining 32 for family standardDSv5Family for region qatarcentral`
- `Error: VMSSAgentPoolReconciler retry failed: Code='SubnetIsFull' Message='<SUBNET NAME> with address prefix <PREFIX> doesn't have enough capacity for IP addresses.'`
- `Code: ZonalAllocationFailed Message: Allocation failed. We do not have sufficient capacity for the requested VM size in this zone.`
- `Code: AllocationFailed Message: The VM allocation failed due to an internal error. Please retry later or try deploying to a different location.`
- `Code: OverconstrainedAllocationRequest Message: Create or update VMSS failed. Allocation failed. VM(s) with the following constraints cannot be allocated, because the condition is too restrictive.`
- `OutboundConnFailVMExtensionError` (exit code 50: a node cannot reach a required outbound endpoint such as `mcr.microsoft.com`), `K8SAPIServerConnFailVMExtensionError` (51: a node cannot connect to the API server), `K8SAPIServerDNSLookupFailVMExtensionError` (52: a node cannot resolve the API server name)

Kubernetes events on the cluster show: `Warning Drain node/aks-... Eviction blocked by Too Many Requests (usually a pdb): <pod-name>`.

## Applicability

- Azure Kubernetes Service (AKS) clusters and node pools, any supported Kubernetes version, using VMSS-backed node pools.
- Azure CLI 2.67.0 or later for the PDB drain workflow, 2.86.0 or later for the allocation workflow; the vendor's NSG page asks for the latest version. Check with `az --version`.
- Required access: `Microsoft.ContainerService/managedClusters/agentPools/write` on the cluster, plus read on the node resource group (`MC_<rg>_<cluster>_<region>`), the VNet/subnet, and subscription quota. `kubectl` configured against the target cluster (`az aks get-credentials`).
- Tools: `az`, `kubectl`.

## Diagnostic Steps

### Step 1: Read the failed upgrade's provisioning state and error message

```bash
az aks show \
  --resource-group <ResourceGroupName> \
  --name <AKSClusterName> \
  --query "{provisioningState:provisioningState, k8sVersion:kubernetesVersion}" -o table
```

Expected output: `provisioningState` is `Succeeded` when healthy. A failed upgrade shows `Failed`. Capture the full error from the original `az aks upgrade` output or from `az aks nodepool show ... --query provisioningState`.

### Step 2: Inspect PodDisruptionBudgets and their allowed disruptions

```bash
kubectl get pdb --all-namespaces
kubectl get events --all-namespaces | grep -i drain
```

Expected output: a table of PDBs with columns `MIN AVAILABLE`, `MAX UNAVAILABLE`, and `ALLOWED DISRUPTIONS`. A PDB with `ALLOWED DISRUPTIONS` of `0` blocks eviction. The events grep shows `Eviction blocked by Too Many Requests (usually a pdb)` when a PDB stalled the drain.

### Step 3: Compare current vCPU usage against the regional and family quota

```bash
az vm list-usage --location <your-region> \
  --query "[].{Code:name.value, Name:localName, CurrentValue:currentValue, Limit:limit}" \
  --output table | grep -Ei "Total Regional vCPUs|<FamilyNameFromError>"
```

Expected output: `CurrentValue` and `Limit` columns per quota; `Code` holds the family as the error spells it (for example `standardDSv3Family`), `Name` the display name. If no family row prints, run the command without the `grep` and find the family by its display name. When `CurrentValue` equals (or is within `maxSurge` nodes of) `Limit`, the surge nodes cannot be allocated. The error text also names the family (e.g. `standardDSv3Family`) and the `(Minimum) New Limit Required`.

### Step 4: Check available IP addresses in the node subnet

```bash
az network vnet subnet show \
  --resource-group <VNetResourceGroup> \
  --vnet-name <VNetName> \
  --name <SubnetName> \
  --query '{prefix:addressPrefix, prefixes:addressPrefixes, ipConfigs:length(ipConfigurations || `[]`)}' -o json
```

Expected output: the subnet's `addressPrefix` or `addressPrefixes` (e.g. `10.240.0.0/24` = 251 usable IPs) and the count of IP configurations in it. Take the count as a minimum of what is consumed: it is not shown here that every service placed in the subnet appears in it, and Azure reserves five more addresses in every subnet (the 251 already leaves them out). When consumed IPs plus `(maxSurge nodes) × (1 + maxPods)` exceeds the prefix capacity, surge nodes fail to provision. The `(1 + maxPods)` factor is for Azure CNI with pod addresses from the node subnet; with Azure CNI Overlay pods take addresses from the separate pod CIDR and each surge node takes one subnet address.

### Step 5: Read the node pool's max-surge / max-unavailable upgrade settings

```bash
az aks nodepool show \
  --resource-group <ResourceGroupName> \
  --cluster-name <AKSClusterName> \
  --name <NodePoolName> \
  --query "upgradeSettings" -o json
```

Expected output: a JSON object with `maxSurge` (default `"1"`) and optionally `maxUnavailable`. A high `maxSurge` (e.g. `33%`/`50%`) increases the surge-node count, which multiplies the vCPU quota and subnet-IP demand from Steps 3 and 4.

### Step 6: Confirm the target SKU is available in the cluster's region and zones

```bash
az vm list-skus \
  --location <your-region> \
  --size <VMSize> \
  --all \
  --output table
```

Expected output: rows for the VM size with a `Restrictions` column. An entry of `NotAvailableForSubscription` or a zone listed under restrictions means the subscription cannot use the SKU in that zone/region. `None` does not show that capacity is free: an allocation error can still occur with no restriction listed.

### Step 7: List the network security groups that apply to the nodes and their outbound rules

```bash
NODE_RG=$(az aks show --resource-group <ResourceGroupName> --name <AKSClusterName> --query nodeResourceGroup --output tsv)
az network nsg list --resource-group "$NODE_RG" --output table
SUBNET_ID=$(az aks nodepool show --resource-group <ResourceGroupName> --cluster-name <AKSClusterName> --name <NodePoolName> --query vnetSubnetId --output tsv)
az network vnet subnet show --ids "$SUBNET_ID" --query networkSecurityGroup.id --output tsv
az network nsg rule list --resource-group <NsgResourceGroup> --nsg-name <NsgName> --include-default --output table
```

Expected output: the AKS-managed NSG in the node resource group (applied to the node network interfaces); the id of the NSG on the node subnet when the pool uses your own virtual network (`SUBNET_ID` is empty when it does not; skip that command); then the rules of each NSG, default rules included. Run the last command once per NSG. Read the outbound rules: lower priority numbers are evaluated first, and when NSGs are associated at both levels, both must allow the traffic.

## Causes

### Cause A: A restrictive PodDisruptionBudget blocks pod eviction during node drain
**Statement:** A PodDisruptionBudget on a workload sets `ALLOWED DISRUPTIONS` to 0 (minAvailable equals running replicas, or maxUnavailable is 0), so AKS cannot evict the protected pod and the node drain phase of the upgrade fails after repeated retries.
**Chain:**
- root: PDB allows 0 disruptions for a workload on a node being upgraded
- s1: the API server refuses the eviction request with 429 Too Many Requests
- s2: AKS retries the drain, exhausts attempts, and marks the node pool `Failed`
- D: the upgrade operation fails with UpgradeFailed / PodDrainFailure
**Indicators:**
- root: [Step 2] a PDB shows `ALLOWED DISRUPTIONS` of `0`
- s1: [Step 2] events contain "Eviction blocked by Too Many Requests (usually a pdb)"
- s2: [Symptom] error contains "Cannot evict pod as it would violate the pod's disruption budget"
- D: [Step 1] provisioningState is `Failed`
**Interventions:**
- **remediation** (root): Raise the workload's replica count or relax the PDB so `ALLOWED DISRUPTIONS` is at least 1, then re-run the upgrade, which reconciles the failed cluster. The workload's owner decides: the drain may then take down one more replica at a time. A PDB holds only one of `minAvailable` and `maxUnavailable`. The patch is for a PDB that sets `maxUnavailable: 0`; where the first command shows `minAvailable`, do not run it: lower `minAvailable` below the replica count, or scale the workload up.

  ```bash
  kubectl get pdb <pdb-name> -n <pdb-namespace>
  kubectl get pdb <pdb-name> -n <pdb-namespace> -o yaml > pdb-before.yaml
  kubectl patch pdb <pdb-name> -n <pdb-namespace> \
    --type merge -p '{"spec":{"maxUnavailable":1}}'
  az aks upgrade --name <AKSClusterName> --resource-group <ResourceGroupName>
  ```

  **Undo:** patch the field back to the value in `pdb-before.yaml`. **Verification:** `kubectl get pdb <pdb-name> -n <pdb-namespace>` shows `ALLOWED DISRUPTIONS` >= 1, and Step 1 returns `provisioningState: Succeeded`.
- **mitigation** (s1): If the PDB cannot be edited, back up then delete the blocking PDB, re-run the upgrade, and re-apply the PDB when the upgrade has finished. Only the named PDB is deleted; its pods keep running. The workload's owner agrees first. Do not delete unless the backup file holds the PDB (`cat pdb-name-backup.yaml`): it is the only copy.

  ```bash
  kubectl get pdb <pdb-name> -n <pdb-namespace> -o yaml > pdb-name-backup.yaml
  kubectl delete pdb <pdb-name> -n <pdb-namespace>
  az aks upgrade --name <AKSClusterName> --resource-group <ResourceGroupName>
  kubectl apply -f pdb-name-backup.yaml
  ```

  **Risk:** the workload loses disruption protection while the PDB is absent; a concurrent node failure could take all replicas down. **Duration:** only for the length of the upgrade; re-apply immediately after. **Verification:** `kubectl get pdb <pdb-name> -n <pdb-namespace>` shows the PDB restored after `kubectl apply`.

### Cause B: Surge nodes exceed the subscription's VM vCPU quota
**Statement:** The VM-family or regional vCPU quota has no headroom for the temporary surge nodes the upgrade creates (current nodes + surge nodes exceed the limit), so Azure Compute refuses to allocate them and the upgrade fails with QuotaExceeded / InsufficientVCPUQuota.
**Chain:**
- root: VM-family or regional vCPU quota is at/near its limit for current + surge nodes
- s1: Azure Resource Manager rejects the surge-node VMSS scale request as quota-exceeding
- s2: the node pool cannot create surge capacity and enters `Failed`
- D: the upgrade operation fails with QuotaExceeded / ErrCode_InsufficientVCPUQuota
**Indicators:**
- root: [Step 3] `az vm list-usage` shows `CurrentValue` at/near `Limit` for the node's VM family or Total Regional vCPUs
- s1: [Symptom] error contains "exceeding approved" cores quota or "Insufficient vcpu quota"
- s2: [Step 5] a high `maxSurge` increases the surge-node vCPU demand
- D: [Symptom] error code is `QuotaExceeded` or `ErrCode_InsufficientVCPUQuota`
**Interventions:**
- **remediation** (root): Request a VM-family or regional vCPU quota increase to cover current + surge nodes, then re-run the upgrade.

  ```bash
  # Request via Azure portal: Subscriptions > Usage + quotas > request increase
  # for the family/region from the error (Minimum New Limit Required), then:
  az aks upgrade --name <AKSClusterName> --resource-group <ResourceGroupName>
  ```

  **Verification:** `az vm list-usage --location <your-region> -o table` shows `Limit` raised above `CurrentValue + surge`, and Step 1 returns `provisioningState: Succeeded`.
- **defensive_fix** (s2): Upgrade in place using existing capacity (no surge nodes) by setting max-surge to 0 and max-unavailable to 1. Not for a system node pool: max unavailable cannot be set on one. Risk: no extra node is created, so one node at a time is cordoned and its pods are evicted to the other nodes of the pool; pods that do not fit stay unscheduled, and PDB drain failures become more likely. Check first that the pool can carry its pods with one node less. The setting stays on the pool after the upgrade.

  ```bash
  az aks nodepool show \
    --resource-group <ResourceGroupName> \
    --cluster-name <AKSClusterName> \
    --name <NodePoolName> \
    --query "{mode:mode, upgradeSettings:upgradeSettings}" -o json
  az aks nodepool update \
    --resource-group <ResourceGroupName> \
    --cluster-name <AKSClusterName> \
    --name <NodePoolName> \
    --max-surge 0 \
    --max-unavailable 1
  ```

  **Undo:** after the upgrade, the same update command with the `maxSurge` value the first command showed and `--max-unavailable 0`. **Verification:** `az aks nodepool show ... --query upgradeSettings` shows `maxSurge: "0"` / `maxUnavailable: "1"`; re-running the upgrade no longer requests surge vCPUs.

### Cause C: The node subnet has insufficient IP addresses for surge nodes
**Statement:** The node pool's subnet does not have enough free IP addresses to host the surge nodes (and their pods) that the upgrade provisions, so VMSS reconciliation fails with SubnetIsFull.
**Chain:**
- root: node subnet free IP count is less than (surge nodes) × (1 + maxPods)
- s1: the surge-node VMSS cannot obtain IP configurations from the subnet
- s2: VMSSAgentPoolReconciler retries and fails the node-pool scale
- D: the upgrade operation fails with SubnetIsFull
**Indicators:**
- root: [Step 4] consumed IPs leave fewer than the surge requirement free in the subnet prefix
- s1: [Symptom] error contains "doesn't have enough capacity for IP addresses"
- s2: [Symptom] error contains "VMSSAgentPoolReconciler retry failed"
- D: [Symptom] error code is `SubnetIsFull`
**Interventions:**
- **remediation** (root): Free IP addresses by reducing the node count, or, when that is not possible and the virtual network has room, add a new user node pool on a larger subnet (command below), scale it up and scale the original pool down; or have the network's owner expand the subnet's address space (for example `/24` to `/22`). Then re-run the upgrade. For an Azure CNI Overlay cluster whose pod CIDR is the range that is full, a larger node subnet does not help: the pod CIDR is expanded instead, by the vendor's procedure.

  ```bash
  az aks nodepool add \
    --resource-group <ResourceGroupName> \
    --cluster-name <AKSClusterName> \
    --name <NewNodePoolName> \
    --vnet-subnet-id <LargerSubnetResourceId> \
    --mode User
  ```

  **Verification:** `az network vnet subnet show ... --query addressPrefix` on the new subnet confirms ample IPs; re-running the upgrade against the relocated workload succeeds (Step 1 `Succeeded`).
- **defensive_fix** (s1): Reduce surge-node IP demand by lowering max surge on the node pool, so the upgrade creates fewer extra nodes at a time. This helps only when Step 5 shows a `maxSurge` above one node; the upgrade takes longer. Max pods per node cannot be changed on an existing pool with this command: it is set when a pool is created (`az aks nodepool add --max-pods`), so a lower value belongs on the new pool of the remediation above.

  ```bash
  az aks nodepool update \
    --resource-group <ResourceGroupName> \
    --cluster-name <AKSClusterName> \
    --name <NodePoolName> \
    --max-surge 1
  ```

  **Undo:** the same command with the `maxSurge` value Step 5 showed before the change. **Verification:** Step 5 shows `maxSurge: "1"`; recompute `(maxSurge nodes) × (1 + maxPods)` against the subnet's free IPs from Step 4; the value now fits, and the upgrade no longer returns SubnetIsFull.

### Cause D: Azure cannot allocate the surge node's VM SKU in the target zone or region
**Statement:** The requested VM SKU has insufficient capacity in the cluster's zone/region (or is over-constrained), so the surge-node VMSS allocation fails with ZonalAllocationFailed / AllocationFailed / OverconstrainedAllocationRequest.
**Chain:**
- root: target VM SKU lacks allocatable capacity (or is over-constrained) in the cluster's zone/region
- s1: the surge-node VMSS allocation request is rejected by Azure Compute
- s2: AKS cannot create surge capacity and the node pool enters `Failed`
- D: the upgrade operation fails with an allocation error code
**Indicators:**
- root: [Symptom] the allocation error names the zone or the constraints; [Step 6] may also show the size restricted (e.g. `NotAvailableForSubscription`) or zone-restricted, but no restriction does not rule this Cause out
- s1: [Symptom] error contains "We do not have sufficient capacity for the requested VM size in this zone"
- s2: [Step 1] provisioningState is `Failed`
- D: [Symptom] error code is `ZonalAllocationFailed`, `AllocationFailed`, or `OverconstrainedAllocationRequest`
**Interventions:**
- **remediation** (root): Create a new node pool that uses a different SKU or zone (for `OverconstrainedAllocationRequest`, one not associated with a proximity placement group), then move the workload to it. The cluster's owner decides what happens to the old pool; this runbook gives no command that deletes a node pool.

  ```bash
  az aks nodepool add \
    --resource-group <ResourceGroupName> \
    --cluster-name <AKSClusterName> \
    --name <NewNodePoolName> \
    --node-vm-size <AvailableVMSize> \
    --zones <AvailableZone> \
    --mode User
  ```

  **Verification:** `az vm list-skus --location <region> --size <AvailableVMSize> -o table` shows no blocking restriction; the new pool reaches `provisioningState: Succeeded` and the upgrade completes.
- **defensive_fix** (s1): Upgrade in place without surge nodes so no new SKU allocation is needed. Not for a system node pool: max unavailable cannot be set on one. Note the `maxSurge` value Step 5 shows first. Risk: one node at a time is cordoned and its pods are evicted to the other nodes of the pool; pods that do not fit stay unscheduled, and PDB drain failures become more likely. The setting stays on the pool after the upgrade.

  ```bash
  az aks nodepool update \
    --resource-group <ResourceGroupName> \
    --cluster-name <AKSClusterName> \
    --name <NodePoolName> \
    --max-surge 0 \
    --max-unavailable 1
  ```

  **Undo:** after the upgrade, the same command with the `maxSurge` value noted and `--max-unavailable 0`. **Verification:** `az aks nodepool show ... --query upgradeSettings` shows `maxSurge: "0"`; re-running the upgrade cordons and drains existing nodes one at a time with no surge allocation.

### Cause E: A network security group rule blocks outbound traffic that new nodes need to bootstrap
**Statement:** A network security group rule on the node subnet or the node network interfaces denies outbound traffic a surge or reimaged node needs to bootstrap (DNS, the API server, required endpoints such as mcr.microsoft.com), so the node never joins the cluster and the upgrade fails.
**Chain:**
- root: an outbound NSG rule denies DNS, API-server or required-endpoint traffic from the nodes
- s1: the node's bootstrap (Custom Script Extension) fails with exit code 50, 51 or 52 and the node does not join the cluster
- s2: AKS marks the node pool upgrade `Failed`
- D: the upgrade fails with an `...VMExtensionError` code for outbound connectivity, the API server or DNS
**Indicators:**
- root: [Step 7] an outbound `Deny` rule matches the `Internet` tag or `*` on TCP 443, the API server address on TCP 443, or the DNS servers on port 53, with a lower priority number than the rules that allow it
- s1: [Symptom] error code is `OutboundConnFailVMExtensionError`, `K8SAPIServerConnFailVMExtensionError` or `K8SAPIServerDNSLookupFailVMExtensionError`
- D: [Step 1] provisioningState is `Failed`
**Interventions:**
- **remediation** (root): Confirm the blocking rule with Step 7, have the rule changed, then reconcile. The three error codes do not prove an NSG: a firewall or network virtual appliance, a proxy, a user-defined route, a custom DNS server or API server authorized IP ranges block the same traffic, so rule those out when Step 7 shows no matching `Deny` rule. The change, in words: in the NSG on your own node subnet, remove or change the rule that blocks required traffic, or add a higher-priority `Allow` rule for the required destinations and ports. Risk: it opens outbound paths from every node on that subnet. The owner of the virtual network's security rules decides and makes the change. Rules AKS created in the AKS-managed NSG of the node resource group are not changed or deleted. This runbook gives no command that adds, changes or removes an NSG rule. After the change, reconcile the cluster; run the upgrade again only if the cluster is then not on the target version.

  ```bash
  az aks update --resource-group <ResourceGroupName> --name <AKSClusterName>
  az aks nodepool list --resource-group <ResourceGroupName> --cluster-name <AKSClusterName> \
    --query "[].{name:name, state:provisioningState, version:currentOrchestratorVersion}" -o table
  ```

  **Verification:** Step 7 no longer shows an outbound `Deny` rule ahead of the required traffic, and the cluster and every node pool show `Succeeded` on the expected version.

### Cause Z: Unidentified
**Statement:** The upgrade fails for a reason this runbook does not cover (for example a control-plane reconciliation defect, a transient platform incident, or an addon/extension failure).
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot and escalate to the AKS SME / Azure Support.

  ```bash
  az aks show -g <ResourceGroupName> -n <AKSClusterName> -o json > aks-snapshot.json
  az aks nodepool list -g <ResourceGroupName> --cluster-name <AKSClusterName> -o json > nodepools-snapshot.json
  kubectl get nodes -o wide > nodes.txt
  kubectl get events --all-namespaces --sort-by=.lastTimestamp > events.txt
  kubectl get pdb --all-namespaces -o yaml > pdbs.yaml
  ```

  **Risk:** snapshot may contain cluster metadata; share only over an approved support channel. **Duration:** until the SME responds. **Verification:** snapshot files exist and are attached to the escalation ticket.

## Prevention

- Set realistic PDBs: ensure every workload's PDB leaves `ALLOWED DISRUPTIONS` >= 1 (minAvailable below replica count, or maxUnavailable >= 1). Audit with `kubectl get pdb --all-namespaces` before every upgrade.
- Pre-flight capacity: before upgrading, confirm `az vm list-usage --location <region> -o table` has headroom for current + surge nodes, and verify subnet free IPs against `(maxSurge nodes) × (1 + maxPods)`.
- Tune upgrade settings to the cluster: keep `maxSurge=1` (default) for cost-constrained clusters, `maxSurge=33%` for production speed/cost balance; use `--max-surge 0 --max-unavailable 1` when quota/SKU capacity is tight.
- Use Planned Maintenance windows and schedule upgrades during off-peak hours so surge SKUs are more likely to allocate.
- Add monitoring alerts on AKS `provisioningState=Failed` and on regional/family vCPU usage approaching quota limits.

## Sources

- [Troubleshoot UpgradeFailed errors due to eviction failures caused by PDBs (PodDrainFailure)](https://learn.microsoft.com/en-us/troubleshoot/azure/azure-kubernetes/create-upgrade-delete/error-code-poddrainfailure) — exact PDB drain error strings, `kubectl get pdb` / events workflow, and the three solutions (adjust PDB, back up/delete/redeploy, scale to zero).
- [QuotaExceeded or InsufficientVCPUQuota error during creation or upgrade](https://learn.microsoft.com/en-us/troubleshoot/azure/azure-kubernetes/create-upgrade-delete/quota-exceeded-during-creation-upgrade) — exact family/regional quota error strings and quota-increase resolution.
- [Capacity and cost planning for AKS upgrades](https://learn.microsoft.com/en-us/azure/aks/upgrade-capacity-cost-planning) — surge-node behavior, maxSurge defaults, `az vm list-usage`, IP formula, and `az aks nodepool update --max-surge/--max-unavailable` commands (its `--max-pods` example on `update` is not used: the CLI reference has that flag on `nodepool add` only).
- [Troubleshoot a SubnetIsFull error code during an AKS cluster upgrade](https://learn.microsoft.com/en-us/troubleshoot/azure/azure-kubernetes/create-upgrade-delete/error-code-subnetisfull-upgrade) — exact SubnetIsFull error string and the larger-subnet node-pool remediation.
- [Troubleshoot ZonalAllocationFailed, AllocationFailed, or OverconstrainedAllocationRequest](https://learn.microsoft.com/en-us/troubleshoot/azure/azure-kubernetes/error-codes/zonalallocation-allocationfailed-error) — exact allocation error strings, SKU/zone causes, and maxUnavailable / different-SKU resolutions.
- [AKS cluster upgrade fails because of NSG rules](https://learn.microsoft.com/en-us/troubleshoot/azure/azure-kubernetes/create-upgrade-delete/upgrade-fails-because-of-nsg-rules) — NSG-rule cause and the `az network nsg list` / `az network nsg rule list` resolution.
