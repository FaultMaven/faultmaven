---
id: "argocd-sync-failure"
title: "ArgoCD Application Sync Failure"
domain: application
service: argocd
symptom_class: [deployment_failure]
severity: high
scope: global
version: "2.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [argocd, gitops, kubernetes, sync-waves, resource-hooks]
difficulty: intermediate
---

## Symptom Recognition

- Application status shows `SyncFailed` with message `one or more synchronization tasks are not valid` or `one or more synchronization tasks completed unsuccessfully`
- ArgoCD UI or CLI reports `OutOfSync` state that persists after manual sync attempts
- Sync operation log displays `ComparisonError` or `resource not found` during diff detection
- Resource hooks (PreSync, Sync, PostSync) stuck in `Running` or transitioned to `Failed`
- A sync wave blocks indefinitely waiting for a health check that never passes
- Error messages include `the server could not find the requested resource`, `the object has been modified; please apply your changes to the latest version and try again`, or `failed to load target state: ... unable to unmarshal`
- Application reports `OutOfSync` despite no visible diff between live state and desired state (phantom drift)
- A `SharedResourceWarning` condition (`<Kind>/<name> is part of applications <a> and <b>`) when multiple Applications manage overlapping resources

## Applicability

- ArgoCD v2.6 through v2.14, with label-based resource tracking (the 2.x default). From 3.0 the default tracking method is the `argocd.argoproj.io/tracking-id` annotation: the `app.kubernetes.io/instance` label of Cause G and of the `-l app.kubernetes.io/instance=` selectors is then set only where `application.resourceTrackingMethod` is `label` or `annotation+label`
- Requires `argocd` CLI authenticated against the ArgoCD API server
- Requires `kubectl` access to the cluster running ArgoCD (read access to application namespace; cluster-admin or equivalent RBAC to inspect events and hook jobs)
- Read access to the Git repository configured as the application source
- Tools: `argocd`, `kubectl`, `jq`; optionally `helm` or `kustomize` for manifest generation validation

## Diagnostic Steps

### Step 1: Confirm application sync status and operation error

Confirm current sync and health status of the failing application. This reveals the top-level sync result and last operation error.

```bash
argocd app get <APP_NAME> --output json | jq '{syncStatus: .status.sync.status, healthStatus: .status.health.status, operationState: .status.operationState}'
```

Expected output: `operationState.phase` is `Failed` with a `message` field identifying the failure. If `phase` is `Running` and has not progressed for several minutes, a hook or health check is blocking.

### Step 2: Identify failing resources in the sync operation

List all resources in the last sync operation with non-Synced status. This pinpoints which specific resource(s) caused the failure.

```bash
argocd app get <APP_NAME> --output json | jq '.status.operationState.syncResult.resources[] | select(.status != "Synced" or ((.hookPhase // "Succeeded") != "Succeeded")) | {namespace, name, kind, status, hookType, hookPhase, message}'
```

Expected output: Each entry with `status` of `SyncFailed` includes a `message` with the Kubernetes API error — admission webhook denial, immutable field change, or resource quota violation.

### Step 3: Inspect resource hook execution

Inspect resource hook execution. Hooks run as Jobs annotated with `argocd.argoproj.io/hook`; a failed hook blocks the entire sync.

```bash
kubectl get jobs -n <APP_NAMESPACE> --sort-by=.metadata.creationTimestamp
```

Then inspect the most recent hook job:

```bash
kubectl describe job <HOOK_JOB_NAME> -n <APP_NAMESPACE>
kubectl logs job/<HOOK_JOB_NAME> -n <APP_NAMESPACE> --tail=100
```

Expected output: Job shows `Complete` if successful. `BackoffLimitExceeded` or pods in `CrashLoopBackOff` confirm the hook script is failing. A job still `Running` beyond expected duration indicates a hung external dependency.

### Step 4: Verify sync wave ordering

Verify sync wave ordering in the application manifests.

```bash
argocd app manifests <APP_NAME> | grep -B5 'argocd.argoproj.io/sync-wave'
```

Or inspect source manifests directly:

```bash
grep -rn 'sync-wave' <PATH_TO_APP_MANIFESTS>/ | sort -t'"' -k2 -n
```

Expected output: CRDs and namespaces at wave `-1` or lower; services and configmaps at wave `0`; deployments and statefulsets at wave `1` or higher. A Deployment in a lower wave than its ConfigMap confirms ordering misconfiguration.

### Step 5: Diagnose diff detection and phantom drift

Diagnose diff detection and phantom drift. Phantom drift occurs when ArgoCD reports `OutOfSync` but no meaningful change exists.

```bash
argocd app diff <APP_NAME>
```

Then check existing ignoreDifferences configuration:

```bash
argocd app get <APP_NAME> --output json | jq '.spec.ignoreDifferences'
```

Expected output: `argocd app diff` showing only server-side defaulted fields (e.g., `metadata.managedFields`, `spec.replicas` managed by HPA) with `ignoreDifferences` returning `null` or `[]` confirms phantom drift from missing diff normalization.

### Step 6: Check ArgoCD application controller logs

Check ArgoCD application controller logs for internal errors such as manifest generation failures, Helm template errors, or Kustomize build problems.

```bash
kubectl logs -n argocd statefulset/argocd-application-controller --tail=200 | grep -i -E "error|fail|<APP_NAME>"
```

Expected output: `ComparisonError` indicates the desired manifest cannot be parsed or a CRD is missing. `context deadline exceeded` suggests the API server is overloaded or the Git repository is unreachable. `Failed to load target state` points to Helm/Kustomize generation failure.

### Step 7: Validate Git repository connectivity and manifest generation

Validate Git repository connectivity and manifest generation.

```bash
argocd repo get <REPO_URL> --output json | jq '{connectionState: .connectionState}'
```

For Helm or Kustomize sources, test manifest generation independently:

```bash
helm template <RELEASE_NAME> <CHART_PATH> --values <VALUES_FILE> --namespace <NAMESPACE>
```

```bash
kustomize build <KUSTOMIZE_PATH>
```

Expected output: `connectionState.status` of `Successful` confirms repo access. A non-zero exit from `helm template` or `kustomize build` points to the source manifests rather than ArgoCD itself. The local tool version and options can differ from the repo-server's: `argocd app manifests <APP_NAME> --revision <REVISION>` is the render Argo CD itself makes.

## Causes

### Cause A: Resource Hook Failure

**Statement:** A PreSync, Sync, or PostSync hook Job failed or timed out, blocking the entire sync operation from completing.

**Chain:**
- root: A hook Job (annotated `argocd.argoproj.io/hook`) fails its script or hangs on an unavailable external dependency, exceeding its `backoffLimit`.
- s1: The hook Job transitions to `BackoffLimitExceeded` (or stays `Running` indefinitely), so its sync phase never completes.
- D: ArgoCD marks the sync operation `Failed` and the application does not reach `Synced` (see Symptom Recognition).

**Indicators:**
- root: [Step 3] `kubectl describe job` shows `BackoffLimitExceeded` or pods in `CrashLoopBackOff`
- s1: [Step 1] `operationState.phase` is `Failed` and `message` references a hook resource name

**Interventions:**
- **remediation** (root): Fix the underlying hook script or add a readiness check. If the hook depends on a service not yet available, add an init container or retry loop within the Job, or restructure the hook to a higher sync wave after its dependency. In Git, leave the hook's `argocd.argoproj.io/hook-delete-policy` unset (the default is `BeforeHookCreation`) or include `BeforeHookCreation` in it: a named hook with `HookSucceeded` alone is not re-created after a failure. Argo CD reads the policy from the manifest in Git, not from the live Job; check what it renders:

  ```bash
  argocd app manifests <APP_NAME> | grep -B8 'argocd.argoproj.io/hook'
  ```

  **Verification:** Run `argocd app sync <APP_NAME>` and confirm `argocd app get <APP_NAME> | grep "Sync Status"` returns `Synced`. Verify hook jobs complete: `kubectl get jobs -n <APP_NAMESPACE> -l app.kubernetes.io/instance=<APP_NAME> -o custom-columns=NAME:.metadata.name,STATUS:.status.conditions[0].type` shows `Complete`.
- **mitigation** (s1): Delete the failed hook Job so the next sync creates it again. This is needed only for a hook with a fixed name whose delete policy omits `BeforeHookCreation`; under the default policy Argo CD deletes the old hook itself.

  ```bash
  kubectl get job <HOOK_JOB_NAME> -n <APP_NAMESPACE> -o wide
  kubectl logs job/<HOOK_JOB_NAME> -n <APP_NAMESPACE> > hook-job.log
  kubectl delete job <HOOK_JOB_NAME> -n <APP_NAMESPACE>
  argocd app sync <APP_NAME>
  ```

  **Risk:** The delete removes this one Job and its pods, with their logs, for good: save the logs first. It skips nothing: the hook RUNS AGAIN on the next sync, so a migration that half-applied runs a second time. The sync deploys the target revision (`argocd app diff <APP_NAME>` shows what changes). The application's owner decides; do not delete without that agreement. **Duration:** One-time. **Verification:** Re-run Step 3; the new hook Job reaches `Complete` and the sync proceeds.

---

### Cause B: Sync Wave Ordering Misconfiguration

**Statement:** A resource is applied before a prerequisite resource because sync wave annotations are missing or incorrectly ordered.

**Chain:**
- root: Sync-wave annotations assign a dependent resource (e.g. a Deployment, or a CustomResource) a lower wave than the resource it requires (its ConfigMap/Secret, or its CRD).
- s1: ArgoCD applies the dependent resource before its prerequisite exists, so it cannot mount the volume / read the env var, or the API type is not yet registered (`the server could not find the requested resource`).
- D: The wave never becomes healthy and the sync operation fails (see Symptom Recognition).

**Indicators:**
- root: [Step 4] A resource's wave number is higher than that of a resource that depends on it (within one wave Argo CD orders by kind: namespaces first, custom resources last)
- s1: [Step 2] `message` contains `the server could not find the requested resource` for a custom resource kind AND Step 4 shows its CRD in a later wave. If the CRD is not among the Application's manifests (a controller creates it), this Cause does not apply: see `SkipDryRunOnMissingResource=true` in the Sync Options source

**Interventions:**
- **remediation** (root): Update the manifests in Git to assign correct wave annotations — CRDs and Namespaces at wave `-1` or lower, Services and ConfigMaps at wave `0`, Deployments and StatefulSets at wave `1` or higher. Commit the corrected annotations and let ArgoCD sync the updated revision. Rollback: revert the wave annotation commits in Git and trigger a sync.

  ```bash
  # CRDs and Namespaces: wave -1 or lower
  # Services and ConfigMaps: wave 0
  # Deployments and StatefulSets: wave 1 or higher
  grep -rn 'sync-wave' <PATH_TO_APP_MANIFESTS>/ | sort -t'"' -k2 -n
  ```

  **Verification:** Run `argocd app manifests <APP_NAME> | grep -B5 'sync-wave'` and confirm ordering. Trigger a clean sync: `argocd app sync <APP_NAME>` and confirm `Sync Status: Synced`.
- **mitigation** (s1): Manually apply the missing prerequisite (e.g. the CRD) out of band so the dependent resource finds its API type, then re-sync.

  ```bash
  # Move CRD to wave -1 in the manifest, then commit and push to Git
  # Immediate workaround: manually apply the CRD first
  kubectl apply -f <CRD_MANIFEST_FILE>
  argocd app sync <APP_NAME>
  ```

  **Risk:** `kubectl apply` changes a cluster-wide CRD outside the sync. Apply the file of the Application's target revision only, after `kubectl apply --dry-run=server -f <CRD_MANIFEST_FILE>`; the cluster's owner agrees first. The sync then deploys the target revision: read `argocd app diff <APP_NAME>` before it. **Duration:** Until the corrected wave annotations are merged and synced from Git. **Verification:** Re-run Step 2; the `the server could not find the requested resource` error is gone and the resource syncs.

---

### Cause C: Phantom Drift from Server-Side Field Mutations

**Statement:** ArgoCD continuously reports `OutOfSync` because server-side controllers mutate fields that ArgoCD treats as owned by Git, even though no actual configuration drift exists.

**Chain:**
- root: A server-side controller (HPA on `spec.replicas`, Istio injecting sidecars, Kubernetes adding `metadata.managedFields` / defaulting `imagePullPolicy`) writes fields back to the live resource after ArgoCD applies it, and no `ignoreDifferences` rule excludes them.
- s1: On the next reconciliation ArgoCD detects a diff between the Git-desired state and the mutated live state and marks the application `OutOfSync`.
- D: The Application stays `OutOfSync`; with automated sync and `selfHeal` each reconciliation re-attempts a sync that never converges (see Symptom Recognition phantom drift).

**Indicators:**
- root: [Step 5] `ignoreDifferences` returns `null` or `[]`
- s1: [Step 5] `argocd app diff` shows only server-defaulted fields such as `spec.replicas`, `metadata.managedFields`, or injected sidecar containers

**Interventions:**
- **remediation** (root): Define `ignoreDifferences` declaratively in the Application manifest in Git so the rules are version-controlled. For HPA-managed replicas also enable `RespectIgnoreDifferences`. Rollback: remove the `ignoreDifferences` entries from the Application manifest and re-sync.

  ```yaml
  spec:
    ignoreDifferences:
      - group: apps
        kind: Deployment
        jsonPointers:
          - /spec/replicas
      - group: "*"
        kind: "*"
        managedFieldsManagers:
          - kube-controller-manager
  ```

  Then enable the sync option:

  ```bash
  argocd app set <APP_NAME> --sync-option RespectIgnoreDifferences=true
  ```

  **Verification:** Run `argocd app diff <APP_NAME>` — expected: no output (zero diff). Confirm `argocd app get <APP_NAME> | grep "Sync Status"` returns `Synced`.
- **mitigation** (s1): Suppress the noisy field on the live Application while the declarative rule is prepared. `argocd app set` has no flag for it; patch the Application. A merge patch replaces the whole `ignoreDifferences` list: use it only when Step 5 returned `null` or `[]`.

  ```bash
  argocd app patch <APP_NAME> --type merge \
    --patch '{"spec":{"ignoreDifferences":[{"group":"apps","kind":"Deployment","jsonPointers":["/spec/replicas"]}]}}'
  argocd app get <APP_NAME> --refresh
  ```

  **Risk:** Genuine changes to an ignored field are ignored too; keep the rule narrow. Do not sync to "clear" the drift: without `RespectIgnoreDifferences=true` a sync applies Git's value of the field as-is (for `spec.replicas`, over the HPA's count). **Duration:** Until the Git-declared rules replace it. **Verification:** Re-run Step 5; `argocd app diff` no longer reports the field.

---

### Cause D: Resource Version Conflict from Concurrent Controllers

**Statement:** ArgoCD's sync fails with a `resourceVersion` conflict because another controller modified the resource between ArgoCD's read and its write.

**Chain:**
- root: A competing controller (HPA, VPA, Istio, or a manual `kubectl edit`) writes to a resource that ArgoCD also manages, between ArgoCD's read of `resourceVersion` and a write that carries it.
- s1: The API server rejects the stale write with `409 Conflict`: `the object has been modified; please apply your changes to the latest version and try again`. (`metadata.resourceVersion: Invalid value ... must be specified for an update` is not this Cause: that update carried no `resourceVersion`.)
- D: The sync operation fails — transiently or persistently depending on how frequently the competing controller writes (see Symptom Recognition).

**Indicators:**
- root: [Step 1] `operationState.phase` is `Failed` and the failing resource is also managed by HPA or another controller
- s1: [Step 2] `message` contains `the object has been modified; please apply your changes to the latest version and try again`

**Interventions:**
- **remediation** (root): Enable server-side apply so the API server uses field ownership instead of `resourceVersion` for conflict resolution. Argo CD applies with `--force-conflicts`: a field in Git that another manager owns is overwritten and becomes Argo CD's. Rollback: `argocd app set <APP_NAME> --sync-option ServerSideApply=false` and re-sync returns later syncs to client-side apply; it does not hand that ownership back.

  ```bash
  argocd app set <APP_NAME> --sync-option ServerSideApply=true
  argocd app sync <APP_NAME>
  ```

  Or declare it in the Application spec:

  ```yaml
  spec:
    syncPolicy:
      syncOptions:
        - ServerSideApply=true
  ```

  **Verification:** Trigger sync: `argocd app sync <APP_NAME>`. Confirm `argocd app get <APP_NAME> | grep "Sync Status"` returns `Synced` without `resourceVersion` errors in subsequent syncs over 15 minutes.
- **mitigation** (s1): Read what the sync will apply, then retry it a bounded number of times, without force.

  ```bash
  argocd app diff <APP_NAME>
  argocd app sync <APP_NAME> --retry-limit 3
  ```

  **Risk:** A sync deploys the target revision: read the diff first. The retries end after 3 and do not help while the other writer keeps writing. This runbook gives no command that force-syncs or replaces (`--force`, `--replace`): a force sync deletes and re-creates the resources it touches, an outage for a workload and the loss of what a PersistentVolumeClaim, Namespace or CRD holds. The application's owner decides on one. **Duration:** Minutes; not a permanent fix. **Verification:** Re-run Step 2; the conflict message is gone and the resource reaches `Synced`.

---

### Cause E: Manifest Generation Failure (Helm or Kustomize)

**Statement:** ArgoCD cannot render the application manifests because a Helm template error or Kustomize build failure prevents loading the desired state from Git.

**Chain:**
- root: The Git target revision contains a manifest-generation defect — missing/incompatible Helm values, a Kustomize patch targeting a non-existent resource, or an unavailable dependency chart.
- s1: ArgoCD's `helm template` / `kustomize build` render step fails, so the desired state cannot be produced and the controller logs `Failed to load target state` / `ComparisonError`.
- D: ArgoCD cannot diff or apply resources and the sync fails (see Symptom Recognition).

**Indicators:**
- root: [Step 7] `helm template` or `kustomize build` exits non-zero locally
- s1: [Step 6] Controller logs contain `Failed to load target state` (2.14 and later) or the Application carries a `ComparisonError` condition (`argocd app get <APP_NAME>`, all versions)

**Interventions:**
- **remediation** (root): Fix the manifest errors in Git, validate locally, and push a corrected revision. ArgoCD auto-detects the new revision; trigger an explicit sync if auto-sync is disabled. Rollback: revert the broken commit in Git.

  ```bash
  # Validate locally before pushing
  helm template <RELEASE_NAME> <CHART_PATH> --values <VALUES_FILE> --namespace <NAMESPACE>
  kustomize build <KUSTOMIZE_PATH>
  ```

  After pushing the fix:

  ```bash
  argocd app sync <APP_NAME>
  ```

  **Verification:** `argocd app get <APP_NAME> --output json | jq '.status.operationState.phase'` returns `Succeeded`. Controller logs (`kubectl logs -n argocd statefulset/argocd-application-controller --tail=50`) show no `ComparisonError`.
- **mitigation** (s1): Roll back the Application to the last known-good revision so a working desired state can render while the broken commit is fixed. Argo CD rejects a rollback while automated sync is enabled: check first.

  ```bash
  argocd app get <APP_NAME> --output json | jq '.spec.syncPolicy.automated'
  argocd app history <APP_NAME>
  argocd app rollback <APP_NAME> <LAST_GOOD_HISTORY_ID>
  ```

  **Risk:** A rollback is a deployment: it re-applies every manifest of that history entry, so every change deployed since, unrelated fixes included, is reverted in the cluster. If the first command prints anything but `null`, automated sync is configured and the rollback is refused; turning it off is the application owner's decision, not a step of this mitigation. **Duration:** Until the broken manifests are fixed in Git. **Verification:** Re-run Step 6; the `Failed to load target state` / `ComparisonError` entries are gone and the sync renders.

---

### Cause F: Git Repository Unreachable or Credentials Expired

**Statement:** ArgoCD cannot fetch manifests because the configured repository credentials are expired, invalid, or the network path to the Git host is broken.

**Chain:**
- root: Repository access breaks — SSH keys rotated, HTTPS tokens expired, or network policy blocks egress to the Git host.
- s1: The repo-server can no longer clone or fetch the repository, and `connectionState` reflects the failure (controller logs show `rpc error` / `context deadline exceeded`).
- D: All Applications sourced from that repository enter a degraded state and cannot sync (see Symptom Recognition).

**Indicators:**
- root: [Step 7] `connectionState.status` is not `Successful`
- s1: [Step 6] Controller logs contain `rpc error` or `context deadline exceeded` when referencing the repository

**Interventions:**
- **remediation** (root): Update the repository credentials and verify connectivity. Rollback: re-add old credentials if the new ones are incorrect.

  ```bash
  # For SSH repos
  argocd repo add git@github.com:<ORG>/<REPO>.git \
    --ssh-private-key-path ~/.ssh/argocd_deploy_key --upsert

  # For HTTPS repos: given only --username, the CLI prompts for the token
  argocd repo add https://github.com/<ORG>/<REPO>.git \
    --username <USERNAME> --upsert

  # Verify connection
  argocd repo get <REPO_URL> --output json | jq '.connectionState'
  ```

  **Verification:** `argocd repo get <REPO_URL> --output json | jq '.connectionState.status'` returns `"Successful"`. Trigger a sync: `argocd app sync <APP_NAME>` completes without repository errors.
- **mitigation** (root): Upsert the rotated credential immediately to restore fetch while the proper secret rotation propagates.

  ```bash
  argocd repo add <REPO_URL> --ssh-private-key-path <KEY_PATH> --upsert
  ```

  **Risk:** `--upsert` overrides the stored repository entry with what this command gives: read the entry first (`argocd repo get <REPO_URL> --output json`) and repeat every option it had (`--project`, `--name`, `--proxy`, `--enable-lfs`). Use a credential of the same identity and scope as the one it replaces; a wider one is an access change that the repository's owner decides. **Duration:** Immediate upon successful credential update. **Verification:** Re-run Step 7; `connectionState.status` returns to `Successful`.

---

### Cause G: Overlapping Resource Ownership Between Applications

**Statement:** Two ArgoCD Applications manage the same Kubernetes resource, so each sync takes it over and the other Application turns `OutOfSync`.

**Chain:**
- root: Two Applications include the same Kubernetes resource (e.g. a shared ConfigMap or Namespace) in their managed set.
- s1: Each sync overwrites the resource's `app.kubernetes.io/instance` label with its own Application name, so the other Application reports the resource `OutOfSync` on the next reconciliation.
- D: A flip-flop loop forms where neither Application reaches a stable `Synced` state (see Symptom Recognition).

**Indicators:**
- root: [Step 2] Two Applications list the same resource (same kind, namespace and name) in their sync results
- s1: [Step 1] The Application carries a `SharedResourceWarning` condition, `<Kind>/<name> is part of applications <a> and <b>` (`argocd app get <APP_NAME> --output json | jq '.status.conditions'`). The sync itself fails only where the `FailOnSharedResource=true` sync option is set

**Interventions:**
- **remediation** (root): Give each Kubernetes resource one owning Application: in Git, keep a shared resource in one Application and remove it from the others. With `prune: true` an Application deletes a live resource that it tracks and no longer finds in Git, a Namespace with all in it. First add the annotation `argocd.argoproj.io/sync-options: Prune=false` to every copy of the resource in Git and sync those Applications: Argo CD reads it on the live resource, and a sync from a copy without it removes it.

  ```bash
  # Verify which Applications claim the resource
  kubectl get <KIND> <NAME> -n <NAMESPACE> \
    -o jsonpath='{.metadata.labels.app\.kubernetes\.io/instance}'
  ```

  **Verification:** `argocd app get <APP_NAME> | grep "Sync Status"` returns `Synced` for all involved Applications, and the label check above shows one Application name that no longer changes.
- **mitigation** (s1): Turn automated sync off on ONE of the two Applications, the one that should not own the resource, so that it stops re-applying its label. Read its settings first: if `automated` is `null`, this changes nothing.

  ```bash
  argocd app get <APP_NAME> --output json | jq '{conditions: .status.conditions, automated: .spec.syncPolicy.automated}'
  argocd app set <APP_NAME> --sync-policy none
  ```

  **Risk:** That Application stops deploying every change from Git, not only the shared resource: the owners of both Applications decide. Undo: `argocd app set <APP_NAME> --sync-policy automated`, with `--auto-prune`, `--self-heal` and `--allow-empty` only where the settings read first had `prune`, `selfHeal` or `allowEmpty`. If the Application is itself declared in Git, make the change there. **Duration:** Until the ownership split is merged in Git. **Verification:** The first command shows `automated` as `null`, and the remediation's label check keeps showing the other Application's name.

---

### Cause Z: Unidentified

**Statement:** The ArgoCD sync failure cause cannot be determined from the available diagnostic output produced by Steps 1–7.

**Indicators:**
- [Default] Steps 1–7 did not reveal a matching error pattern. Sync failures can be triggered by cluster-level constraints (API server throttling, admission webhook misconfiguration, RBAC denials) or environmental conditions (network partitions, corrupt etcd entries) that do not surface a distinctive error string.

**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot and escalate to the SME rather than force-syncing blindly.

  ```bash
  # Collect full application state for escalation
  argocd app get <APP_NAME> --output json > /tmp/argocd-app-state.json
  kubectl logs -n argocd statefulset/argocd-application-controller --tail=500 \
    > /tmp/argocd-controller.log
  kubectl logs -n argocd deployment/argocd-repo-server --tail=200 \
    > /tmp/argocd-repo-server.log
  ```

  Escalate with the collected diagnostic bundle to the ArgoCD operator or open an issue at [github.com/argoproj/argo-cd/issues](https://github.com/argoproj/argo-cd/issues) with the application state JSON and controller logs. Redact them before they leave the organisation: the JSON holds the repository URL, the Helm parameters and values of the Application and its resource names, and the logs hold cluster and resource names.

  **Risk:** Collecting additional diagnostic data is low-risk. Avoid force-syncing without understanding the root cause. **Duration:** Diagnostic only; no change applied. **Verification:** N/A — escalation required.

## Prevention

- **Pin CRDs to sync-wave -1 or lower.** All CustomResourceDefinitions and Namespace resources must sync before any resources that depend on them. Enforce with a CI lint check on ArgoCD annotations.

- **Set hook deletion policies.** Keep `BeforeHookCreation` (the default when `argocd.argoproj.io/hook-delete-policy` is unset) on every named hook, alone or with `HookSucceeded`, so that a failed hook is deleted and created again at the next sync.

- **Enable Server-Side Apply for multi-controller applications.** Applications with HPA, VPA, or Istio injection benefit from `ServerSideApply=true` to avoid `resourceVersion` conflicts from field ownership contention.

- **Define ignoreDifferences declaratively in Git.** Version-control diff suppression rules rather than applying them ad-hoc so they are reviewed and audited.

- **Validate manifests in CI before merge.** Run `helm template`, `kustomize build`, and `kubeconform` or `kubeval` in the CI pipeline to catch template errors and schema violations before they reach ArgoCD.

- **Configure sync retries and timeouts.** Set `spec.syncPolicy.retry` with a `limit` and exponential `backoff` to handle transient failures automatically:

  ```yaml
  spec:
    syncPolicy:
      retry:
        limit: 3
        backoff:
          duration: 10s
          factor: 2
          maxDuration: 3m
  ```

- **Enforce single resource ownership.** Each Kubernetes resource must be managed by exactly one ArgoCD Application. The `FailOnSharedResource=true` sync option makes a sync fail when it meets a resource another Application already applied.

- **Monitor sync status with alerts.** Configure Prometheus alerts on `argocd_app_info{sync_status="OutOfSync"}` and `argocd_app_sync_total{phase="Failed"}` to detect failures promptly.

## Sources

- [ArgoCD Operator Manual — Troubleshooting](https://argo-cd.readthedocs.io/en/stable/operator-manual/troubleshooting/) — Priority 2 (official OSS docs). Operator-level diagnosis of sync failures, controller errors, and repository connectivity.
- [ArgoCD User Guide — Sync Options](https://argo-cd.readthedocs.io/en/stable/user-guide/sync-options/) — Priority 1 (official docs). ServerSideApply, CreateNamespace, PrunePropagationPolicy, RespectIgnoreDifferences, and other sync option effects.
- [ArgoCD User Guide — Resource Hooks](https://argo-cd.readthedocs.io/en/stable/user-guide/resource_hooks/) — Priority 1 (official docs). Hook types, lifecycle, deletion policies, and failure handling.
- [ArgoCD User Guide — Sync Waves and Phases](https://argo-cd.readthedocs.io/en/stable/user-guide/sync-waves/) — Priority 1 (official docs). Wave ordering, health checks between waves, and hook execution sequence.
- [ArgoCD User Guide — Diffing Customization](https://argo-cd.readthedocs.io/en/stable/user-guide/diffing/) — Priority 1 (official docs). ignoreDifferences configuration, system-level diff settings, and managedFields exclusion.
- [Kubernetes Server-Side Apply](https://kubernetes.io/docs/reference/using-api/server-side-apply/) — Priority 1 (official docs). Field ownership semantics and conflict resolution used by ArgoCD ServerSideApply sync option.
