---
id: "k8s-rbac-forbidden"
title: "Kubernetes RBAC 403 Forbidden"
domain: security
service: kubernetes
symptom_class: [auth_failure]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [rbac, forbidden, clusterrole, rolebinding, serviceaccount, authorization, impersonation]
difficulty: intermediate
---

## Symptom Recognition

The API server returns HTTP 403 with a message of the form:

```text
Error from server (Forbidden): pods is forbidden: User "system:serviceaccount:default:my-app"
cannot list resource "pods" in API group "" in the namespace "production"
```

```text
Error from server (Forbidden): clusterroles.rbac.authorization.k8s.io is forbidden:
User "developer@example.com" cannot create resource "clusterroles" in API group
"rbac.authorization.k8s.io" at the cluster scope
```

For a resource request the message encodes the authenticated identity (`User`), the denied verb, the resource (and subresource), the API group, and the namespace or cluster scope; for a non-resource URL it reads `User "..." cannot get path "/..."`. A denied impersonation reads `cannot impersonate resource "users"` (or `groups`, `serviceaccounts`). Pods that call the Kubernetes API internally surface the same error in container logs, or as a non-zero exit code from `kubectl` (from `curl` only with `--fail`). Kubernetes audit logs record the event with `responseStatus.code = 403`.

## Applicability

Applies to Kubernetes v1.8+ (the `rbac.authorization.k8s.io/v1` API) on clusters whose API server runs the RBAC authorizer (`--authorization-mode` includes `RBAC`, or the `--authorization-config` file lists it). Diagnosis needs rights of its own, and the person who gets the 403 often lacks them: `get` and `list` on `pods`, `serviceaccounts`, `roles` and `rolebindings` in the namespaces involved (Step 5 and Causes B and E list RoleBindings in all namespaces), `get` and `list` on `clusterroles` and `clusterrolebindings` at the cluster scope, the `impersonate` verb for every command with `--as`, and for Step 7 read access to the audit log (a shell on a control-plane node, or the right to call `FilterLogEvents` on the cluster's CloudWatch log group). Cause Z's commands also read cluster state and pod logs in the current and `kube-system` namespaces. A diagnostic command that is itself refused says only that the reader lacks that right: it is not the cause of the original 403, and it is no reason to ask for wider rights. Take the error text of the original request and the number of the step that was refused to the owner of the cluster's RBAC, who can run the rest. Every fix for a missing permission changes who may do what, so this runbook gives no command that creates or changes a role, a binding or an aggregation label. It finds the exact missing permission and says what to ask for. The owner of the cluster's RBAC (for one namespace, whoever administers access to it) decides and applies the change. The API server also refuses a grant of permissions that the person applying it does not hold, unless they have the `escalate` or `bind` verb. Covers both human users (via kubeconfig) and ServiceAccounts (pods making Kubernetes API calls).

## Diagnostic Steps

### Step 1: Identify subject, verb, resource, and namespace

Run the failing command and capture the exact error text. If the error originates from inside a pod, retrieve the pod's ServiceAccount before proceeding.

```bash
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{.spec.serviceAccountName}'
```

Expected output: the ServiceAccount name (e.g., `my-app`). Output of `default` means the pod uses the namespace's default ServiceAccount, which the default RBAC policy grants nothing beyond API discovery.

### Step 2: Confirm the denial with auth can-i

```bash
kubectl auth can-i <verb> <resource> -n <namespace> \
  --as=system:serviceaccount:<sa-namespace>:<sa-name>
```

Expected output: `no` when the permission is missing, `yes` when it is granted. Write a resource outside the core group as `<resource>.<group>` (e.g. `deployments.apps`) and a subresource with `--subresource=<name>`. For a human user, use `--as=<user>` and one `--as-group=<group>` per group. For a denial `at the cluster scope`, replace `-n <namespace>` by `--all-namespaces`. To check your own 403, leave out `--as`; the default `system:basic-user` binding allows that check to every authenticated user. Every `--as` needs the `impersonate` verb: if this command itself answers `cannot impersonate resource ...` with you as the `User`, you lack that right, and that is not the cause of the original 403 (Cause F is only for an original request that itself used impersonation). Then ask the owner of the cluster's RBAC to run this step.

```bash
kubectl auth can-i --list \
  --as=system:serviceaccount:<sa-namespace>:<sa-name> \
  -n <namespace>
```

Expected output: a table listing all permitted verb/resource/API-group combinations for the subject in that namespace.

### Step 3: Find bindings for the subject

```bash
kubectl get rolebindings -n <namespace> -o json | \
  python3 -c "
import json, sys
data = json.load(sys.stdin)
for rb in data['items']:
    for s in rb.get('subjects') or []:
        k, n = s.get('kind'), s.get('name')
        if (k == 'ServiceAccount' and n == '<sa-name>' and s.get('namespace') == '<sa-namespace>') \
           or (k == 'User' and n == 'system:serviceaccount:<sa-namespace>:<sa-name>') \
           or (k == 'Group' and n in ('system:serviceaccounts', 'system:serviceaccounts:<sa-namespace>', 'system:authenticated')):
            print(rb['metadata']['name'], '->', rb['roleRef']['kind'], rb['roleRef']['name'])
"
```

Expected output: one line per binding that names the ServiceAccount or one of the groups every ServiceAccount belongs to. No output means no RoleBinding in this namespace grants it anything. For a human user, replace the condition by the user's name (`kind` `User`) and the user's groups (`kind` `Group`); group membership comes from the authenticator and is not visible in RBAC objects.

```bash
kubectl get clusterrolebindings -o json | \
  python3 -c "
import json, sys
data = json.load(sys.stdin)
for crb in data['items']:
    for s in crb.get('subjects') or []:
        k, n = s.get('kind'), s.get('name')
        if (k == 'ServiceAccount' and n == '<sa-name>' and s.get('namespace') == '<sa-namespace>') \
           or (k == 'User' and n == 'system:serviceaccount:<sa-namespace>:<sa-name>') \
           or (k == 'Group' and n in ('system:serviceaccounts', 'system:serviceaccounts:<sa-namespace>', 'system:authenticated')):
            print(crb['metadata']['name'], '->', crb['roleRef']['kind'], crb['roleRef']['name'])
"
```

Expected output: one line per cluster-scoped binding that names the ServiceAccount or one of its groups. Every cluster has default ClusterRoleBindings for these groups (such as `system:basic-user`, `system:discovery`, `system:public-info-viewer` and `system:service-account-issuer-discovery`); they allow only API discovery and self-checks and do not count as a grant for the denied request.

### Step 4: Inspect the Role or ClusterRole rules

```bash
kubectl get role <role-name> -n <namespace> -o yaml
```

```bash
kubectl get clusterrole <clusterrole-name> -o yaml
```

Expected output: a `rules` list. Confirm the relevant API group, resource, and verb are all present in the same rule entry. A missing verb, a missing resource, or a wrong API group each independently causes the 403.

### Step 5: Verify the binding namespace matches the request

```bash
kubectl get rolebindings -A -o json | \
  python3 -c "
import json, sys
data = json.load(sys.stdin)
for rb in data['items']:
    for s in rb.get('subjects') or []:
        if s.get('kind') == 'ServiceAccount' and s.get('name') == '<sa-name>' and s.get('namespace') == '<sa-namespace>':
            print('ns:', rb['metadata']['namespace'], '->', rb['roleRef']['kind'], rb['roleRef']['name'])
"
```

Expected output: one line per RoleBinding that names this ServiceAccount (`<sa-namespace>:<sa-name>`, not one of the same name in another namespace). A line for the namespace in the 403 error means a binding exists there (go to Step 4). Lines only for other namespaces mean the grant exists in the wrong namespace.

### Step 6: Check for a broken aggregated ClusterRole

```bash
kubectl get clusterrole <role-name> -o jsonpath='{.aggregationRule}'
```

Expected output: empty when no aggregation is used. Non-empty output means the ClusterRole inherits rules from child ClusterRoles selected by a label selector.

```bash
kubectl get clusterroles -l <aggregation-label-key>=<aggregation-label-value>
```

Expected output: the list of child ClusterRoles whose rules are merged into the parent. Empty output means no children match the selector, so the parent has no rules.

### Step 7: Check API server audit logs

```bash
# Self-managed cluster (control-plane node). The file is the one named by the API server's
# --audit-log-path; this is the path of the Kubernetes example. Needs Python 3.8+.
grep '"code":403' /var/log/kubernetes/audit/audit.log | tail -20 | python3 -m json.tool --json-lines | grep -E 'user|verb|resource|namespace|message|authorization.k8s.io'
```

```bash
# EKS (only if the "audit" control plane log type is enabled; it is off by default):
aws logs filter-log-events \
  --log-group-name /aws/eks/<cluster-name>/cluster \
  --start-time "$(date -u -d '30 minutes ago' +%s)000" \
  --filter-pattern '{ $.responseStatus.code = 403 }'
```

Expected output: audit records with the full user identity, impersonated user (if any), verb, resource, and namespace. The annotations `authorization.k8s.io/decision` and `authorization.k8s.io/reason` hold the decision and its reason. No output proves nothing unless audit logging is on: without an audit policy and a log path the API server writes no records.

## Causes

### Cause A: Missing RoleBinding or ClusterRoleBinding

**Statement:** The subject has no binding that connects it to a Role or ClusterRole granting the required permission.

**Chain:**
- root: No RoleBinding or ClusterRoleBinding links the subject to any Role or ClusterRole covering the requested verb, resource, and API group.
- s1: RBAC denies by default, so with no binding the subject holds no grant for the request regardless of whether a suitable Role exists.
- D: The API server returns HTTP 403 Forbidden (see Symptom Recognition).

**Indicators:**
- root: [Step 3] Neither query lists a binding apart from the default discovery ones, and [Step 5] no other namespace has one either; the subject is a user or a ServiceAccount of its own, not the namespace's `default` one.
- s1: [Step 2] `kubectl auth can-i` returns `no`.

**Interventions:**
- **remediation** (root): collect the exact missing permission and ask the owner of the cluster's RBAC for a grant of it.

  ```bash
  # Each must answer "no" for the verb and resource quoted in the 403 message
  kubectl auth can-i <verb> <resource>.<api-group> -n <namespace> \
    --as=system:serviceaccount:<sa-namespace>:<sa-name>
  kubectl auth can-i <verb> <resource> --subresource=<subresource> -n <namespace> \
    --as=system:serviceaccount:<sa-namespace>:<sa-name>
  # Does a Role made for this workload exist already, only without a binding?
  kubectl get roles,rolebindings -n <namespace> -o wide
  ```

  Ask for a Role in `<namespace>` with one rule (the API group, resource or `<resource>/<subresource>`, and verb of the message) and a RoleBinding to this subject alone. If the message says `at the cluster scope`, a Role cannot grant it. For a namespaced resource, first check whether the client can ask for one namespace instead of all. For a cluster-scoped resource (such as `nodes`), or when all namespaces are really needed, the request is a ClusterRole with that one rule and a ClusterRoleBinding to this subject alone; that holds in every namespace, and the owner weighs it as such.

  **Risk:** the commands only read. The grant itself widens access: read access to `secrets`, or `create` on `pods`, gives much more than it seems, and the built-in `view` ClusterRole reads most objects in the namespace, so it is no substitute for one missing verb. This runbook gives no command that grants access; the owner of the RBAC decides whether the subject should have it at all. **Verification:** after the owner's change, re-run Step 2; `kubectl auth can-i` returns `yes`, and the failing request succeeds.

### Cause B: Role missing required verb or subresource

**Statement:** A binding exists but the referenced Role or ClusterRole does not include the specific verb or subresource needed by the request.

**Chain:**
- root: The bound Role or ClusterRole has no rule entry pairing the requested verb/subresource with the requested resource and API group in the same rule.
- s1: RBAC matches the triple (API group, resource/subresource, verb) per rule, so any one omission leaves the request ungranted (e.g. `pods` get/list does not grant `pods/log` or `watch`).
- D: The API server returns HTTP 403 Forbidden for that exact combination (see Symptom Recognition).

**Indicators:**
- root: [Step 4] The `rules` section does not contain the required verb, or lists the resource without the required subresource.
- s1: [Step 2] `kubectl auth can-i` returns `no` for the specific verb/subresource.

**Interventions:**
- **remediation** (root): show which verb or subresource the role lacks and who else is bound to it, and ask the owner of the cluster's RBAC for the change.

  ```bash
  kubectl describe role <role-name> -n <namespace>          # or: kubectl describe clusterrole <name>
  # Everyone who would gain the permission if this role were widened:
  kubectl get rolebindings -A -o wide
  kubectl get clusterrolebindings -o wide
  # Not empty: an aggregated ClusterRole, whose rules the control plane overwrites
  kubectl get clusterrole <name> -o jsonpath='{.aggregationRule}'
  ```

  Name in the request the API group, the resource as the message writes it (for example `pods/log`) and the verb (for example `get`), and nothing else. If other subjects are bound to the role and only this one needs the permission, ask for a separate Role and RoleBinding for it.

  **Risk:** the commands only read. Widening a role takes effect at once for every subject bound to it, and for a ClusterRole in every namespace where it is bound; an edit to the rules of an aggregated ClusterRole (the built-in `admin`, `edit` and `view` are) does not last. This runbook gives no command that changes a role; the owner of the RBAC decides. **Verification:** after the owner's change, re-run Step 2 with the same verb and subresource; it returns `yes`.

### Cause C: RoleBinding exists in the wrong namespace

**Statement:** The subject has a RoleBinding granting the required permission, but that binding is in a different namespace from the one targeted by the request.

**Chain:**
- root: The RoleBinding that grants the permission resides in a namespace other than the one named in the 403 error.
- s1: A RoleBinding is namespace-scoped and does not propagate, so the grant applies only in the binding's own namespace (e.g. `staging` does not reach `production`).
- s2: `kubectl auth can-i` returns `yes` in the source namespace and `no` in the target namespace — an asymmetric denial.
- D: The API server returns HTTP 403 Forbidden in the target namespace (see Symptom Recognition).

**Indicators:**
- root: [Step 5] A binding for this very ServiceAccount is found, but only in namespaces other than the one in the 403 error.
- s2: [Step 2] `kubectl auth can-i` returns `yes` in one namespace and `no` in another.

**Interventions:**
- **remediation** (root): first make sure the request goes to the intended namespace; a client configured with the wrong one needs its own configuration corrected, not a grant. If the namespace is right, collect what the existing binding gives and ask for its counterpart.

  ```bash
  kubectl get rolebinding <binding-name> -n <other-namespace> -o yaml
  # What its role allows (use the kind shown under roleRef):
  kubectl describe role <role-name> -n <other-namespace>    # or: kubectl describe clusterrole <name>
  kubectl get roles,rolebindings -n <target-namespace> -o wide
  ```

  Ask the owner of access to `<target-namespace>` for a RoleBinding there. A binding that references a ClusterRole can be repeated as it is; a Role exists only in its own namespace, so an equivalent Role is needed in the target namespace too.

  **Risk:** the commands only read. The binding gives the subject everything in the referenced role in the target namespace, which can be more than the denied request, and the separation of the namespaces may be deliberate. This runbook gives no command that creates the binding; the owner of access to the target namespace decides. **Verification:** after the owner's change, re-run Step 2 with `-n <target-namespace>`; it returns `yes`.

### Cause D: Pod is using the default ServiceAccount

**Statement:** The pod was deployed without an explicit `serviceAccountName` and uses the `default` ServiceAccount, which has no RBAC permissions beyond the cluster baseline.

**Chain:**
- root: The Pod spec omits `spec.serviceAccountName`, so Kubernetes assigns the namespace `default` ServiceAccount.
- s1: The `default` ServiceAccount has no binding for the request (granting it one would give it to every pod that uses it), so the pod's API calls carry no grant.
- D: The API server returns HTTP 403 Forbidden for the pod's request (see Symptom Recognition).

**Indicators:**
- root: [Step 1] `kubectl get pod ... -o jsonpath='{.spec.serviceAccountName}'` returns `default`.
- s1: [Step 3] No bindings found for the `default` ServiceAccount that cover the required permission.

**Interventions:**
- **remediation** (root): show which workload needs which permission, and ask for a ServiceAccount of its own.

  ```bash
  # Every pod listed with "default" would gain any right given to that ServiceAccount
  kubectl get pods -n <namespace> \
    -o custom-columns=NAME:.metadata.name,SERVICEACCOUNT:.spec.serviceAccountName
  # Was one made for this workload and then not used?
  kubectl get serviceaccounts,rolebindings -n <namespace> -o wide
  kubectl get serviceaccount default -n <namespace> -o jsonpath='{.imagePullSecrets}'
  ```

  Ask for a ServiceAccount for this workload alone, a Role with only the verbs and resource of the 403 message, and a RoleBinding between them; then `serviceAccountName` in the workload's pod template names it. Do not ask for a grant to `default`.

  **Risk:** the commands only read. The change gives the workload new rights, and the new `serviceAccountName` starts a rollout that replaces every pod (the ServiceAccount of a running pod cannot be changed). `imagePullSecrets` set on `default` do not carry over and must be set on the new one first, or new pods may fail to pull their image. This runbook gives no command that grants or assigns the rights; the owner of the namespace's RBAC decides. **Verification:** after the change, Step 1 shows the new name, Step 2 returns `yes` for it, and the pod's log has no new `forbidden` lines.

### Cause E: Aggregated ClusterRole has no matching child ClusterRoles

**Statement:** The ClusterRole uses an `aggregationRule` label selector that does not match any child ClusterRoles, leaving the parent with an empty rule set.

**Chain:**
- root: No child ClusterRole carries a label matched by the parent's `aggregationRule.clusterRoleSelectors` (label never present or since removed).
- s1: Aggregated ClusterRoles merge rules only from label-matching children, so with no match the parent's merged rule set is empty.
- s2: The empty-ruled parent grants nothing, so the subject bound to it holds no permission.
- D: The API server returns HTTP 403 Forbidden for every request under that ClusterRole (see Symptom Recognition).

**Indicators:**
- root: [Step 6] `.aggregationRule` is not empty, and `kubectl get clusterroles -l <selector>` returns no resources.
- s1: [Step 4] the `rules` of the parent ClusterRole are empty.

**Interventions:**
- **remediation** (root): find the ClusterRole that was meant to feed the parent and the label it lacks, and ask the owner of the cluster's RBAC to restore it.

  ```bash
  # The labels the parent selects on, and its (empty) rules
  kubectl get clusterrole <parent-clusterrole-name> -o yaml
  # The labels every ClusterRole has now
  kubectl get clusterroles --show-labels
  # What the intended child would add to the parent
  kubectl describe clusterrole <child-clusterrole-name>
  kubectl get rolebindings,clusterrolebindings -A -o wide | grep <parent-clusterrole-name>
  ```

  The change is one label on one ClusterRole: the key and value from `aggregationRule.clusterRoleSelectors`. If no suitable child exists (for example because an add-on that brought it was removed), its owner has to supply it.

  **Risk:** the commands only read. Once the label is set, every rule of the child reaches every subject bound to the parent, wherever it is bound. This runbook gives no command that sets the label; the owner of the cluster's RBAC decides, after reading the child's rules. **Verification:** after the owner's change, Step 4 shows the merged rules in the parent and Step 2 returns `yes`.

### Cause F: Impersonation denied

**Statement:** The caller is attempting to impersonate another user, group, or ServiceAccount but does not have the `impersonate` verb on the target resource type.

**Chain:**
- root: The caller's Role or ClusterRole lacks the `impersonate` verb on the `users`, `groups`, or `serviceaccounts` resource being impersonated.
- s1: Impersonation (`--as` / `Impersonate-User` header) requires that explicit grant, so the API server rejects the attempt before evaluating the impersonated identity's permissions.
- D: The API server returns HTTP 403 Forbidden referencing impersonation (see Symptom Recognition).

**Indicators:**
- root: [Symptom] The error reads `cannot impersonate resource "users"` (or `groups`, `serviceaccounts`), and its `User` is the caller, not the identity named in `--as`.
- s1: [Step 7] The denied audit record's `responseStatus.message` holds the same text; its `verb` is that of the original request (for example `list`), not `impersonate`.

**Interventions:**
- **remediation** (root): first do without impersonation: drop `--as` (or the `Impersonate-*` headers) and use the caller's own rights, or let the owner of the cluster's RBAC run the check. If the caller really needs it, show what is missing:

  ```bash
  # ClusterRoles that hold the impersonate verb now, by name or by the wildcard verb "*"
  kubectl get clusterroles -o json | \
    jq -r '.items[] | select(any(.rules[]?; .verbs | (index("impersonate") or index("*")))) | .metadata.name'
  kubectl get clusterrolebindings -o wide
  ```

  Put in the request the caller (the `User` of the error), the resource (`users`, `groups` or `serviceaccounts`) and the one name in the error. The rule can be limited to that name by `resourceNames`; for a ServiceAccount, a Role in its namespace is enough.

  **Risk:** the commands only read. A grant of the `impersonate` verb cannot be limited to certain actions (only the `ConstrainedImpersonation` feature gate, where enabled, adds a limited form): the caller can then do everything the named identity can, in every namespace. Without `resourceNames` the caller can become anyone, and impersonating the group `system:masters` is the same as `cluster-admin`. This runbook gives no command that grants it; the owner of the cluster's RBAC decides, and should refuse an identity with more rights than the caller ought to have. **Verification:** after the owner's change, a request the target may make succeeds with `--as=<target>`, and the same request with `--as=<another-user>` is still refused.

### Cause Z: Unidentified

**Statement:** The 403 cannot be attributed to any known RBAC cause and requires deeper, cluster-level investigation (e.g. a non-RBAC authorizer or admission webhook).

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot and escalate to the cluster administrator (SME).

  ```bash
  kubectl cluster-info dump | grep authorization-mode
  kubectl logs -n kube-system kube-apiserver-<node-name> | grep -i "denied\|forbidden" | tail -30
  kubectl auth can-i --list --as=<subject>
  ```

  **Risk:** Read-only, no cluster state change. `kubectl cluster-info dump` also prints the logs of the pods in the current and `kube-system` namespaces, so do not share its output unreviewed. The `authorization-mode` line and the `kube-apiserver-<node-name>` pod are visible only where the API server runs as a pod (not on managed control planes), and a cluster configured with `--authorization-config` shows no `authorization-mode`. **Duration:** Until the SME identifies and addresses the non-RBAC authorizer rule. **Verification:** the cluster administrator confirms the responsible authorizer and the request no longer returns 403.

## Prevention

1. Define RBAC manifests (Role, RoleBinding, ServiceAccount) in version control alongside the application's Deployment or Helm chart. Apply them together, each grant reviewed by the owner of the cluster's RBAC like any other, so RBAC permissions are never missing at pod startup.

2. Run `kubectl auth can-i <verb> <resource> -n <namespace> --as=system:serviceaccount:<sa-namespace>:<sa-name>` in CI pipelines for each permission the workload needs, after deploying RBAC changes and before it starts. `--as` needs the `impersonate` verb; if the pipeline has no such right, run the check without `--as` under the ServiceAccount itself rather than widen the pipeline's rights.

3. Apply the principle of least privilege: grant only the specific verbs and resources the workload needs. Avoid wildcard verbs (`"*"`) and wildcard resources.

4. Prefer namespace-scoped `Role` and `RoleBinding` over cluster-scoped `ClusterRole` and `ClusterRoleBinding` unless the workload genuinely needs cross-namespace access.

5. Set `automountServiceAccountToken: false` on ServiceAccounts and individual Pods that do not need to call the Kubernetes API. This eliminates the attack surface for token misuse.

6. Alert on sustained 403 rates in API server metrics:

   ```yaml
   # Prometheus alert rule
   - alert: KubernetesRBACForbiddenSpike
     # 0.5 per second is a starting point, not a documented limit: set it from this cluster's usual 403 rate
     expr: rate(apiserver_request_total{code="403"}[5m]) > 0.5
     for: 2m
     labels:
       severity: warning
     annotations:
       summary: "Kubernetes API 403 rate elevated — possible RBAC misconfiguration"
   ```

7. Run periodic RBAC audits using `rbac-lookup` or `kubectl-who-can` to detect overly permissive bindings and stale ServiceAccount permissions.

## Sources

- [Using RBAC Authorization — Kubernetes Documentation](https://kubernetes.io/docs/reference/access-authn-authz/rbac/) — primary reference for Role, ClusterRole, RoleBinding, ClusterRoleBinding structure and aggregation rules (Priority 1)
- [Authorization Overview — Kubernetes Documentation](https://kubernetes.io/docs/reference/access-authn-authz/authorization/) — authorization modes, request attributes, and `kubectl auth can-i` usage (Priority 1)
- [User Impersonation — Kubernetes Documentation](https://kubernetes.io/docs/reference/access-authn-authz/user-impersonation/) — the `impersonate` verb, restriction by `resourceNames`, namespace scope for ServiceAccounts (Priority 1)
- [Auditing — Kubernetes Documentation](https://kubernetes.io/docs/tasks/debug/debug-cluster/audit/) — audit policy, log backend, JSON Lines format (Priority 1)
- [RBAC Good Practices — Kubernetes Documentation](https://kubernetes.io/docs/concepts/security/rbac-good-practices/) — least-privilege guidance, impersonation design, high-risk permissions, and prevention recommendations (Priority 1)
- [Configure Service Accounts for Pods — Kubernetes Documentation](https://kubernetes.io/docs/tasks/configure-pod-container/configure-service-account/) — `serviceAccountName` fixed at pod creation, `imagePullSecrets` on a ServiceAccount, the default binding of `system:service-account-issuer-discovery` (Priority 1)
- [kubectl auth can-i — Kubernetes Documentation](https://kubernetes.io/docs/reference/kubectl/generated/kubectl_auth/kubectl_auth_can-i/) — `--as` needs impersonation, `--subresource`, `--list`, `--all-namespaces` (Priority 1)
