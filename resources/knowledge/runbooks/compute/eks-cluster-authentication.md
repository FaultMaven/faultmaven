---
id: "eks-cluster-authentication"
title: "AWS EKS Cluster Authentication Failures"
domain: compute
service: aws-eks
symptom_class: [auth_failure]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [aws, eks, kubernetes, iam, aws-auth, oidc, kubectl, access-entries, irsa]
difficulty: intermediate
---

## Symptom Recognition

`kubectl` commands fail with one of the following errors:

```text
error: You must be logged in to the server (Unauthorized)
```

```text
error: the server doesn't have a resource type "svc"
```

Or kubectl reports `could not get token`, with the reason `AccessDenied: Access denied`.

Worker nodes do not join the cluster, and their kubelet logs show:

```text
Unable to register node "ip-10-40-175-122.ec2.internal" with API server: Unauthorized
Container runtime network not ready: NetworkReady=false reason:NetworkPluginNotReady
```

Pods using IAM Roles for Service Accounts (IRSA) cannot authenticate to AWS because `AssumeRoleWithWebIdentity` is refused, for example with `InvalidIdentityToken` or `AccessDenied`.

Calls that assume a role (an IRSA pod, or a kubeconfig with `--role-arn`) are refused with an error that names `RegionDisabled`, or the cluster's health issues list a disabled STS Regional endpoint.

The following error is a different, documented case: an IRSA pod in a China AWS Region without `AWS_DEFAULT_REGION` in its spec. It is fixed by setting that variable, not by any Cause below:

```text
An error occurred (InvalidClientTokenId) when calling the GetCallerIdentity operation: The security token included in the request is invalid
```

## Applicability

Applies to Amazon EKS clusters in any AWS region running Kubernetes 1.23 or later. Tools: AWS CLI v2 (2.12.3 or later), `kubectl` within one minor version of the cluster, and `eksctl` 0.215.0 or later to read the `aws-auth` ConfigMap. Access entries exist on Kubernetes 1.28 from platform version `eks.6`, 1.29 from `eks.1`, 1.30 from `eks.2`, and every platform version of later Kubernetes versions.

The diagnosis only reads. It needs `eks:DescribeCluster`; for access entries `eks:ListAccessEntries`, `eks:DescribeAccessEntry` and `eks:ListAssociatedAccessPolicies`; for nodes `iam:GetInstanceProfile`; for IRSA `iam:ListOpenIDConnectProviders`; for a role's full ARN and trust policy `iam:GetRole`; for Cause H `ec2:DescribeRegions`. `aws sts get-caller-identity` needs no permission. Reading `aws-auth` needs access to the cluster itself, which the person who gets `Unauthorized` does not have. A diagnostic command that is refused says only that the reader lacks that right; it is no reason to ask for wider rights. Give the error and the number of the step to the owner of the cluster's access configuration, who can run the rest.

Every fix for a missing mapping changes who may do what in the cluster. This runbook gives no command that changes an `aws-auth` mapping, an access entry, an access policy, the authentication mode, an IAM OIDC provider or the account's STS Regions: it finds what is missing and says what to ask for, and the owner of the cluster's access configuration (for the last two, the administrator of the AWS account) decides and applies it.

## Diagnostic Steps

### Step 1: Verify current AWS identity

```bash
aws sts get-caller-identity
```

Expected output: JSON with `UserId`, `Account`, and `Arn`. For an IAM user the `Arn` is `arn:aws:iam::ACCOUNT:user/NAME`. For a role it is the session ARN `arn:aws:sts::ACCOUNT:assumed-role/ROLE-NAME/SESSION-NAME`; the principal to look for in Steps 5 and 6 is then the role `ROLE-NAME` (`arn:aws:iam::ACCOUNT:role/ROLE-NAME`), never the session ARN. The session ARN does not show a role's path; `aws iam get-role --role-name ROLE-NAME --query 'Role.Arn'` prints the full role ARN (needs `iam:GetRole`). If `get-caller-identity` itself fails, the local credential chain is broken (the call needs no IAM permission).

### Step 2: Check kubeconfig exec configuration

```bash
kubectl config current-context
kubectl config view --minify
```

Expected output: The `users[].user.exec` section should use `aws eks get-token` with `--cluster-name` and `--region` matching the target cluster. If `--role-arn` is present, kubectl authenticates as that role and not as the identity of Step 1, which must be allowed to assume it. An `env` entry with `AWS_PROFILE` selects the profile kubectl uses.

### Step 3: Test token generation

```bash
# Add the --role-arn of Step 2 if the kubeconfig has one
aws eks get-token --cluster-name my-cluster --region us-east-1 --output json \
  | grep -o '"expirationTimestamp": *"[^"]*"'
```

Expected output: the `expirationTimestamp` of a new token. The `grep` leaves the token itself out: until it expires (about 15 minutes) anyone who has it can use the cluster as this identity, so do not paste the full output anywhere. The token is a request signed locally with the current credentials; with `--role-arn` the CLI first assumes that role, and `AccessDenied` then means the current identity may not assume it (`sts:AssumeRole`). A token is also produced for an identity the cluster does not know: if this succeeds but kubectl still returns `Unauthorized`, the cluster rejected the identity (no Kubernetes mapping, Causes B–D, or the wrong identity, Cause A).

### Step 4: Determine cluster authentication mode

```bash
aws eks describe-cluster --name my-cluster \
  --query 'cluster.accessConfig.authenticationMode' --output text
```

Expected output: One of `CONFIG_MAP`, `API`, or `API_AND_CONFIG_MAP`. `CONFIG_MAP` means only Step 5 applies. `API` means only Step 6 applies. `API_AND_CONFIG_MAP` means either method can grant access — check both; where the same principal is in both, the access entry wins.

### Step 5: Inspect aws-auth ConfigMap

```bash
eksctl get iamidentitymapping --cluster my-cluster
```

Expected output: A table listing every mapped IAM ARN with its Kubernetes username and groups. `eksctl` reads the ConfigMap through the Kubernetes API, so run this as a principal that already has cluster access: for a caller the cluster rejects it fails with the same `Unauthorized` and says nothing about the ConfigMap. If it fails for a principal that does have access, the ConfigMap may be missing. If the caller's ARN does not appear, they have no cluster access via this method. Role ARNs must not contain a path (e.g., `arn:aws:iam::111122223333:role/MyRole` not `arn:aws:iam::111122223333:role/path/MyRole`). Applies to `CONFIG_MAP` or `API_AND_CONFIG_MAP` clusters.

### Step 6: Inspect EKS access entries

```bash
aws eks list-access-entries --cluster-name my-cluster --output text
aws eks describe-access-entry --cluster-name my-cluster \
  --principal-arn arn:aws:iam::111122223333:role/MyRole
aws eks list-associated-access-policies --cluster-name my-cluster \
  --principal-arn arn:aws:iam::111122223333:role/MyRole
```

Expected output: `list-access-entries` returns all principal ARNs with access entries. `describe-access-entry` shows the entry type, username, Kubernetes groups and `createdAt`; `list-associated-access-policies` shows the access policies attached to it and their scope. If the caller's role ARN is absent, they have no API-based access. Here, unlike in `aws-auth`, a role ARN includes the role's path. An entry stays when its IAM principal is deleted, but it does not work for a principal re-created under the same ARN. Applies to `API` or `API_AND_CONFIG_MAP` clusters.

### Step 7: Check node IAM role mapping

```bash
# For nodes in error state, get the node IAM role ARN from AWS console or:
aws iam get-instance-profile --instance-profile-name MyNodeInstanceProfile \
  --query 'InstanceProfile.Roles[0].Arn' --output text
```

Expected output: a role ARN such as `arn:aws:iam::111122223333:role/MyNodeRole`. Confirm this role (the role ARN, not the instance profile ARN) appears in the ConfigMap (`system:bootstrappers`, `system:nodes` groups) or as an `EC2_LINUX` type access entry (`EC2_WINDOWS` for Windows nodes). If the printed ARN has a path (`role/some/path/MyNodeRole`), the ConfigMap entry must name it without the path (`role/MyNodeRole`).

### Step 8: Verify OIDC provider for IRSA

```bash
OIDC_URL=$(aws eks describe-cluster --name my-cluster \
  --query 'cluster.identity.oidc.issuer' --output text)
echo "Cluster OIDC: $OIDC_URL"
aws iam list-open-id-connect-providers \
  --query 'OpenIDConnectProviderList[*].Arn' --output text
```

Expected output: The cluster OIDC issuer URL (e.g., `https://oidc.eks.us-east-1.amazonaws.com/id/ABCDEF`) should correspond to one of the listed IAM OIDC provider ARNs (same text after `https://`). If no matching provider exists, all service accounts that reference IAM roles of this account via annotations will fail to authenticate to AWS APIs. If the annotated role belongs to another account, the provider must exist in that account: run the second command there.

### Step 9: Check verbose kubectl response code

```bash
kubectl get pods -v=6 2>&1 | grep -oE '401 Unauthorized|403 Forbidden' | sort | uniq -c
```

Expected output: `401 Unauthorized` confirms authentication failure (IAM identity not recognized). `403 Forbidden` confirms authentication succeeded but the mapped Kubernetes user lacks permissions — the identity is mapped, and what is missing is a Kubernetes group binding or an access policy. That is not a Cause of this runbook; continue with the runbook "Kubernetes RBAC 403 Forbidden". Neither line means the API server gave neither answer; if no token could be obtained, go to Step 3.

### Step 10: Check cluster health issues

```bash
aws eks describe-cluster --name my-cluster --region us-east-1 \
  --query 'cluster.health.issues'
```

Expected output: `[]`, or a list of issues with `code`, `message` and `resourceIds`. A disabled STS Regional endpoint has the code `StsRegionalEndpointDisabled` in the API and CLI reference and `STS_REGIONAL_ENDPOINT_DISABLED` in the EKS user guide. EKS can take 3 hours to detect an issue or its resolution, so an empty list does not rule out a recent change. The command needs no access to the Kubernetes API.

## Causes

### Cause A: Wrong IAM identity active in local credential chain

**Statement:** The AWS CLI resolves credentials from the wrong profile, environment variable, or instance metadata endpoint, so the token is generated for an identity that has no cluster access.

**Chain:**
- root: the resolved IAM identity differs from the one mapped in the cluster (wrong profile/env var/instance metadata)
- s1: `aws eks get-token` mints a cryptographically valid token bound to that wrong identity
- s2: the API server's IAM Authenticator finds no mapping for that identity
- D: kubectl is rejected with `Unauthorized`

**Indicators:**
- root: [Step 1] the role or user behind `Arn` in `get-caller-identity` output (for `arn:aws:sts::ACCOUNT:assumed-role/ROLE-NAME/SESSION-NAME`, the role `ROLE-NAME`) is not the identity the engineer meant to use, and the intended identity does appear in Step 5 or Step 6
- s1: [Step 2] kubeconfig `exec` section contains no `--role-arn` argument and ambient credentials are wrong, or its `--role-arn` or `AWS_PROFILE` names another identity
- D: [Symptom] kubectl returns `You must be logged in to the server (Unauthorized)`

**Interventions:**
- **remediation** (root): use the intended identity, one that is mapped already and that the engineer may use, and write it into the kubeconfig.

  ```bash
  # Which source the credentials come from. Type "env": the variables
  # AWS_ACCESS_KEY_ID etc. override the profile; unset them in this shell first
  aws configure list
  export AWS_PROFILE=my-intended-profile    # this shell only
  aws sts get-caller-identity               # must now show the intended identity

  # Print the new kubeconfig without writing it, keep a copy of the old one, then write
  aws eks update-kubeconfig --name my-cluster --region us-east-1 --dry-run
  cp -i ~/.kube/config ~/.kube/config.before-eks
  aws eks update-kubeconfig --name my-cluster --region us-east-1
  ```

  To authenticate as a role, add `--role-arn arn:aws:iam::111122223333:role/MyMappedRole` to both `update-kubeconfig` calls. If assuming it is refused, the owner of that role decides who may assume it.

  **Risk:** `update-kubeconfig` overwrites the existing entry for this cluster, hand edits included, and makes it the current context, so the next `kubectl` command goes to this cluster. It writes the first file in `KUBECONFIG` if that is set, else `~/.kube/config`: copy that file. Undo: put the copy back. Nothing changes in the cluster. **Verification:** re-run Step 1 and `kubectl auth whoami`; the returned Kubernetes username/groups must match an authorized mapping. If the cluster is too old for `whoami`, the kubectl command that failed now succeeds.

### Cause B: IAM principal missing from aws-auth ConfigMap

**Statement:** On a cluster that reads only the `aws-auth` ConfigMap, the caller's IAM role or user has no entry in it, in any spelling, so the token cannot be mapped to a Kubernetes identity and every request is answered `Unauthorized`.

**Chain:**
- root: no `mapRoles`/`mapUsers` entry in the `aws-auth` ConfigMap names the caller's role or user
- s1: the IAM Authenticator identifies the caller from the valid token but finds no Kubernetes identity for it
- D: kubectl is denied with `Unauthorized`

**Indicators:**
- root: [Step 4] authentication mode is `CONFIG_MAP` (with `API_AND_CONFIG_MAP` and no entry in either place, see Cause C)
- root: [Step 5] run by a principal with access, the table lists the caller's role or user neither without a path nor with one (with a path: Cause D)
- s1: [Step 3] token generation succeeds but kubectl returns `Unauthorized`

**Interventions:**
- **remediation** (root): the fix is a new `aws-auth` mapping for the caller's role. That is a change of who may do what in the cluster, and the owner of the cluster's access configuration decides it. This runbook gives no command that adds or changes an `aws-auth` mapping. Hand the owner this evidence:

  ```bash
  # As the caller: the role (without any path) or user that needs access
  aws sts get-caller-identity --query Arn --output text
  aws eks describe-cluster --name my-cluster \
    --query 'cluster.accessConfig.authenticationMode' --output text
  # As a principal that already has access: the mappings, and the groups that are bound
  eksctl get iamidentitymapping --cluster my-cluster
  kubectl get rolebindings -A -o wide
  kubectl get clusterrolebindings -o wide
  ```

  The change, in words: map the role to a Kubernetes group that an existing RoleBinding or ClusterRoleBinding gives the least permissions the work needs.

  **Risk:** the commands only read. The mapping gives cluster access to everyone who can assume the role; `system:masters` is full cluster administrator and is not needed to restore ordinary access, also not as a stopgap; an improperly formatted `aws-auth` ConfigMap can lose access to the cluster for users and nodes; the ConfigMap is deprecated in favour of access entries. **Verification:** after the owner's change, re-run Step 5 — the ARN appears with the intended group — and the kubectl command that failed now succeeds.

### Cause C: IAM principal missing from EKS access entries

**Statement:** On a cluster that uses access entries, the caller's IAM principal has no working access entry and no `aws-auth` entry either, so the token is mapped to no Kubernetes identity and every request is answered `Unauthorized`.

**Chain:**
- root: the caller's principal has no access entry that works (and, on `API_AND_CONFIG_MAP`, no ConfigMap entry)
- s1: identity resolution via access entries finds no match
- D: the API server rejects kubectl with `Unauthorized`

**Indicators:**
- root: [Step 4] authentication mode is `API` or `API_AND_CONFIG_MAP`
- root: [Step 6] caller's role or user ARN absent from `aws eks list-access-entries` output, or its entry is older (`createdAt`) than the role itself, which was deleted and re-created; on `API_AND_CONFIG_MAP`, [Step 5] does not list it either
- s1: [Step 3] token generation succeeds but kubectl returns `Unauthorized`

**Interventions:**
- **remediation** (root): the fix is an access entry for the caller's role with an access policy (or Kubernetes group) attached. That is a change of who may do what in the cluster, and the owner of the cluster's access configuration decides it. This runbook gives no command that creates or deletes an access entry or associates an access policy. Hand the owner this evidence:

  ```bash
  aws sts get-caller-identity --query Arn --output text
  # The full role ARN, its path included, and when the role was created
  aws iam get-role --role-name MyRole --query 'Role.[Arn,CreateDate]' --output text
  aws eks list-access-entries --cluster-name my-cluster --output text
  ```

  The change, in words: create a `STANDARD` access entry for the role ARN (an STS session ARN cannot be an entry's principal) and associate the narrowest access policy that covers the work (for example `AmazonEKSViewPolicy` or `AmazonEKSEditPolicy`), scoped to the namespaces needed (`type=namespace` requires the `namespaces` list). An entry left from a deleted role of the same name is deleted first.

  **Risk:** the commands only read. The entry gives cluster access to everyone who can assume the role; `AmazonEKSClusterAdminPolicy` with cluster scope is administrator access to the whole cluster and is not needed to restore ordinary access. **Verification:** after the owner's change, which can take several seconds to take effect, re-run Step 6 — the ARN appears — and the kubectl command that failed now succeeds.

### Cause D: IAM role ARN contains a path segment unsupported by aws-auth

**Statement:** The aws-auth ConfigMap entry uses an IAM role ARN with a path (e.g., `/division/team/`) that the AWS IAM Authenticator does not support, causing identity lookup to fail silently.

**Chain:**
- root: the ConfigMap `mapRoles` entry carries a path-prefixed ARN (e.g., `role/ops/MyRole`)
- s1: the role ARN that the authenticator derives from the caller's session has no path, so it never equals the entry's ARN
- D: identity lookup fails silently and kubectl is denied with `Unauthorized`

**Indicators:**
- root: [Step 5] ConfigMap entry contains `rolearn` with a slash-separated path such as `arn:aws:iam::111122223333:role/ops/MyRole`, and [Step 4] the mode is `CONFIG_MAP` or `API_AND_CONFIG_MAP`
- s1: [Step 1] the role named in the caller's session ARN (`assumed-role/ROLE-NAME/...`) is the role at the end of the path-carrying `rolearn` (the session ARN itself shows no path)

**Interventions:**
- **remediation** (root): the fix replaces the path-carrying `aws-auth` mapping with one for the same role's ARN without the path. That is an edit of who may do what in the cluster, and the owner of the cluster's access configuration decides it. This runbook gives no command that deletes, adds or changes an `aws-auth` mapping. Hand the owner this evidence:

  ```bash
  # As the caller
  aws sts get-caller-identity --query Arn --output text
  # As a principal that already has access: the row with the path, its username and groups
  eksctl get iamidentitymapping --cluster my-cluster | grep MyRole
  ```

  The change, in words: remove the entry with the path and add the role as `arn:aws:iam::111122223333:role/MyRole` (everything between `role/` and the role name removed), with the **same** username and groups the old entry had.

  **Risk:** the commands only read. Do not widen the groups while re-adding (`system:masters` is full cluster administrator); the corrected entry makes the old entry's groups effective for the first time, so the owner checks that they are still right; an improperly formatted `aws-auth` ConfigMap can lose access to the cluster for users and nodes. **Verification:** after the owner's change, `eksctl get iamidentitymapping --cluster my-cluster | grep MyRole` shows no path segment in the `ARN` column, and the kubectl command that failed now succeeds.

### Cause E: Worker node IAM role not mapped — nodes cannot register

**Statement:** Worker nodes fail to join the cluster because the node IAM role ARN is not present in the aws-auth ConfigMap or as an EKS access entry, blocking kubelet registration.

**Chain:**
- root: the node IAM role has no `mapRoles` entry (or `EC2_LINUX` access entry) granting `system:bootstrappers`/`system:nodes`
- s1: the kubelet authenticates with the node IAM role, which resolves to no authorized node identity
- s2: the API server returns `Unauthorized` for node registration
- D: the node never transitions to `Ready`

**Indicators:**
- root: [Step 7] node IAM role absent from the ConfigMap `mapRoles` entries and from `aws eks list-access-entries`, or mapped with the instance profile ARN, with a path (ConfigMap) or with another entry type
- s2: [Symptom] kubelet logs show `Unable to register node ... with API server: Unauthorized`

**Interventions:**
- **remediation** (root): the fix is a mapping for the node IAM role. That is a change of who may do what in the cluster, and the owner of the cluster's access configuration decides it. This runbook gives no command that adds an `aws-auth` mapping or creates an access entry. Hand the owner this evidence:

  ```bash
  # The node role ARN (not the instance profile ARN)
  aws iam get-instance-profile --instance-profile-name MyNodeInstanceProfile \
    --query 'InstanceProfile.Roles[0].Arn' --output text
  aws eks describe-cluster --name my-cluster \
    --query 'cluster.accessConfig.authenticationMode' --output text
  eksctl get iamidentitymapping --cluster my-cluster      # as a principal with access
  aws eks list-access-entries --cluster-name my-cluster --output text
  # The kubelet's error, in a shell on the node: sudo journalctl -u kubelet
  aws ssm start-session --target INSTANCE_ID
  ```

  The change, in words: on a ConfigMap cluster, an `aws-auth` `mapRoles` entry for the node role, without any path, with groups `system:bootstrappers` and `system:nodes` and username `system:node:{{EC2PrivateDNSName}}`; or, where access entries are enabled, an access entry of type `EC2_LINUX` for the node role (EKS then grants the node permissions itself; no group or policy is attached). For managed node groups EKS creates the mapping with the group, so a missing one was removed or modified.

  **Risk:** the commands only read. Every instance that carries the role can join the cluster as a node; an improperly formatted `aws-auth` ConfigMap can lose access to the cluster for users and nodes. **Verification:** after the owner's change, `kubectl get nodes -o wide` shows the nodes `Ready`; a managed node group reports `NodeCreationFailure` when its nodes have not joined within 15 minutes. If a node stays `NotReady`, read its kubelet log again: another error is another cause.

### Cause F: Cluster creator IAM principal deleted with no other admin mapping

**Statement:** The original cluster-creator IAM identity has been deleted and no other admin mapping exists, leaving the cluster without any administrative kubectl access.

**Chain:**
- root: the cluster-creator principal (implicit admin under `CONFIG_MAP` mode) is deleted and no other admin mapping was ever added
- s1: no kubectl-accessible identity remains in the ConfigMap or access entries
- D: every kubectl command returns `Unauthorized` regardless of identity

**Indicators:**
- root: [Step 5] `eksctl get iamidentitymapping` is refused with `Unauthorized` for every identity the team can use, and the former cluster creator no longer exists (a refusal for one caller alone fits Causes A–D)
- root: [Step 6] `aws eks list-access-entries` returns no entry, or for each principal it returns `aws eks list-associated-access-policies` shows no admin policy or the team cannot assume the principal
- D: [Symptom] all kubectl commands return `Unauthorized` regardless of which IAM identity is used

**Interventions:**
- **remediation** (root): recovery goes through the EKS API and is decided by the owner of the AWS account and of the cluster's access configuration. This runbook gives no command that changes the cluster's authentication mode, creates an access entry or associates an access policy. Hand the owner this evidence:
  - the authentication mode from Step 4 and the access entries from Step 6;
  - that Step 5 and every kubectl command are refused with `Unauthorized` for each identity the team can use;
  - that the creator is gone, if its name is known (`aws iam get-role --role-name NAME` or `aws iam get-user --user-name NAME`).

  The change, in words: (1) if the mode is `CONFIG_MAP`, change it to `API_AND_CONFIG_MAP`; (2) create a `STANDARD` access entry for a recovery role and associate `AmazonEKSClusterAdminPolicy` with cluster scope; (3) use that role to restore the intended admin mappings, then delete the recovery entry.

  **Risk:** step (1) is one-way — the authentication mode cannot be changed back to a mode that removes the EKS API and access entries; step (2) gives administrator access to the whole cluster to everyone who can assume the recovery role, until the owner deletes the entry. **Verification:** after the owner's change, test the recovery role with a kubeconfig file of its own, which leaves the usual one as it is:

  ```bash
  aws eks update-kubeconfig --name my-cluster --region us-east-1 \
    --role-arn arn:aws:iam::111122223333:role/RecoveryRole --kubeconfig ./recovery.kubeconfig
  kubectl --kubeconfig ./recovery.kubeconfig get nodes
  ```

### Cause G: OIDC provider missing or mismatched — IRSA pods cannot authenticate

**Statement:** The EKS cluster's OIDC provider is not registered in IAM, so pods that use IAM Roles for Service Accounts cannot exchange service account tokens for AWS credentials.

**Chain:**
- root: no IAM OIDC provider matches the cluster's OIDC issuer URL
- s1: a pod's projected OIDC JWT cannot be validated by `AssumeRoleWithWebIdentity`
- s2: the STS credential exchange fails
- D: the pod's `AssumeRoleWithWebIdentity` call is refused (for example `InvalidIdentityToken` or `AccessDenied`) and the pod has no role credentials

**Indicators:**
- root: [Step 8] cluster OIDC issuer URL does not match any ARN in `aws iam list-open-id-connect-providers` output (if one matches, this is not the Cause; look at the role's trust policy)
- D: [Symptom] pods fail with `An error occurred (InvalidIdentityToken) when calling the AssumeRoleWithWebIdentity operation`, or the same with `AccessDenied`

**Interventions:**
- **remediation** (root): the fix is an IAM OIDC identity provider for the cluster's issuer URL. Creating one makes the AWS account trust the cluster as an identity provider: a change of who may do what in the account, which its administrator decides. This runbook gives no command that creates or deletes an IAM OIDC provider. Hand the administrator this evidence:

  ```bash
  # No output: no provider for this issuer in the account
  OIDC_ID=$(aws eks describe-cluster --name my-cluster \
    --query 'cluster.identity.oidc.issuer' --output text | cut -d/ -f5)
  aws iam list-open-id-connect-providers --output text | grep "${OIDC_ID:?no issuer}"
  # The role annotated on the pod's service account, and whom it trusts
  kubectl describe serviceaccount my-service-account -n my-namespace
  aws iam get-role --role-name my-role --query Role.AssumeRolePolicyDocument
  ```

  The change, in words: create the provider for this issuer URL (AWS page "Create an IAM OIDC provider for your cluster").

  **Risk:** the commands only read. The provider attaches no permission, but once it exists, service accounts of the cluster can assume every role whose trust policy names it and matches them, so the administrator reads those trust policies first. Deleting it later stops those roles working for pods. It serves only roles of its own account: a role in another account needs a provider there. **Verification:** after the administrator's change, re-run Step 8, then test from a new pod (choose a name that is not in use):

  ```bash
  kubectl run irsa-test -n my-namespace --image=amazon/aws-cli --restart=Never \
    --overrides='{"spec":{"serviceAccountName":"my-service-account"}}' \
    -- sts get-caller-identity
  kubectl logs irsa-test -n my-namespace
  kubectl delete pod irsa-test -n my-namespace    # only the test pod created above
  ```

  IRSA works if the output shows the IAM role associated with the service account, not the node instance role.

### Cause H: AWS STS deactivated in the cluster's Region

**Statement:** AWS STS is deactivated for the account in the cluster's Region: EKS reports a disabled STS Regional endpoint, new nodes do not join although their role is mapped, and calls that assume a role there are refused with `RegionDisabled`.

**Chain:**
- root: in the IAM account settings the STS endpoint of the cluster's Region is `Inactive` (possible only in Regions enabled by default; in an opt-in Region STS is always active)
- s1: STS issues no temporary credentials at that endpoint for roles of the account, and EKS cannot do its cluster management there
- D: new nodes fail to join, and IRSA pods or a kubeconfig with `--role-arn` get no role credentials

**Indicators:**
- root: [Step 10] the health issues contain `StsRegionalEndpointDisabled` (`STS_REGIONAL_ENDPOINT_DISABLED`)
- s1: [Symptom] the error of an `AssumeRole` or `AssumeRoleWithWebIdentity` call names `RegionDisabled`; for a kubeconfig with `--role-arn`, [Step 3] shows it
- D: [Step 7] nodes do not join although the node role is mapped (not mapped: Cause E). `Unauthorized` or `InvalidClientTokenId` alone does not point to this Cause

**Interventions:**
- **remediation** (root): confirm it and ask the administrator of the AWS account to activate STS in the Region. AWS documents this in the IAM console only, so this runbook gives no command for it.

  ```bash
  aws eks describe-cluster --name my-cluster --region us-east-1 \
    --query 'cluster.health.issues'
  # "opt-in-not-required": enabled by default, so STS can be inactive there.
  # "opted-in": STS is always active there, and this is not the Cause
  aws ec2 describe-regions --region-names us-east-1 \
    --query 'Regions[].OptInStatus' --output text
  ```

  The change, in words: IAM console, **Account settings**, section **Security Token Service (STS)**, **Endpoints**: find the Region and choose **Active**. For a `RegionDisabled` error it is the account that owns the role being assumed, which need not be the cluster's; in an opt-in Region that account must have enabled the Region, and then nothing is left to activate.

  **Risk:** the commands only read. Activation holds for the whole account: everyone who uses temporary credentials in it can then get them in that Region. It may have been switched off on purpose, so the administrator decides. It interrupts nothing and can be undone in the same place (**Inactive**). Do not run `aws iam set-security-token-service-preferences` for this: it does not activate a Region, it changes the tokens of the global endpoint for the whole account. **Verification:** the refused call succeeds and new nodes appear in `kubectl get nodes`; the health issue can take 3 hours to clear.

### Cause Z: Unidentified

**Statement:** The authentication failure does not match any of the above causes after completing all diagnostic steps.

**Chain:**
- root: an edge case across the credential chain, STS, IAM Authenticator, ConfigMap/access-entry resolution, or RBAC not covered above
- D: the authentication failure persists with no identified root cause

**Indicators:**
- root: [Default] all Steps 1–10 completed but root cause not identified

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the SME (AWS Support).

  ```bash
  # Cluster health issues, access mode and platform version
  aws eks describe-cluster --name my-cluster \
    --query 'cluster.{health:health.issues,access:accessConfig,version:version,platform:platformVersion}'

  # How the IAM authenticator judged the token. Only if the "authenticator" control plane
  # log type is enabled (off by default); needs logs:FilterLogEvents and GNU date
  aws logs filter-log-events --log-group-name /aws/eks/my-cluster/cluster \
    --log-stream-name-prefix authenticator \
    --start-time "$(date -u -d '30 minutes ago' +%s)000"

  # Node problems only: run on the affected node
  sudo bash /etc/eks/log-collector-script/eks-log-collector.sh

  # AWS-provided automation for nodes that do not join:
  # AWSSupport-TroubleshootEKSWorkerNode via the Systems Manager console
  ```

  **Risk:** Low — collecting diagnostic data changes nothing in the cluster. The logs and the bundle (written to `/var/log` on the node) contain identities and system details: review them before sharing, and never include a token. **Duration:** Escalate to AWS Support if no resolution within 30 minutes (rule of thumb). **Verification:** confirmed by AWS Support case resolution, or the command that failed succeeds after remediation. Escalate with the output of the commands above.

## Prevention

Use API-based access management on every cluster whose platform version supports access entries (Kubernetes 1.28 from `eks.6`, 1.29 from `eks.1`, 1.30 from `eks.2`; every platform version of later Kubernetes versions). API-based access entries are managed via IAM-auditable AWS APIs (CloudTrail), eliminate ConfigMap corruption risk, and support least-privilege namespace-scoped policies. On a cluster in `CONFIG_MAP` mode this means a change of the authentication mode, which is one-way: once access entries are enabled, the mode cannot be changed back to `CONFIG_MAP`. It is a planned change for the owner of the cluster's access configuration, not an incident step, and this runbook gives no command for it. To see the current mode:

```bash
aws eks describe-cluster --name my-cluster \
  --query 'cluster.[accessConfig.authenticationMode,version,platformVersion]' --output text
```

Always maintain at least two admin-level mappings — one for the operations team role and one for a break-glass emergency role — approved by the owner of the cluster's access configuration. Never rely on a single IAM principal for cluster administrative access, and before deleting an IAM role or user check that it is not the cluster's creator or its only administrator.

Map IAM roles, not IAM users. Roles can be assumed by multiple team members and use temporary credentials.

Audit access mappings quarterly and after any team changes:

```bash
eksctl get iamidentitymapping --cluster my-cluster
aws eks list-access-entries --cluster-name my-cluster
aws eks list-associated-access-policies --cluster-name my-cluster \
  --principal-arn arn:aws:iam::111122223333:role/MyRole    # for each principal listed
```

In CI/CD pipelines, always pin the kubeconfig to a specific IAM role using `--role-arn` so access does not depend on ambient credentials. Give the pipeline a role of its own with only the access it needs:

```bash
aws eks update-kubeconfig --name my-cluster --region us-east-1 \
  --role-arn arn:aws:iam::111122223333:role/CI-EKSRole
```

Enable CloudTrail logging for `eks:*` and `sts:AssumeRole` API calls, and the cluster's `authenticator` control plane log type (off by default; CloudWatch Logs charges apply), to enable retroactive diagnosis of future authentication failures.

Before STS is deactivated in a Region, check that no EKS cluster runs there: AWS documents that nodes then fail to join.

Check `aws eks describe-cluster --name my-cluster --query 'cluster.health.issues'` on a schedule and alert on any issue it returns; the troubleshooting guide lists `ASSUME_ROLE_ACCESS_DENIED` and `PERMISSION_ACCESS_DENIED` as the codes for a broken cluster IAM role and `STS_REGIONAL_ENDPOINT_DISABLED` for a disabled STS endpoint (match on the code your CLI version prints). AWS also sends an email and a Personal Health Dashboard notification when it detects a new cluster health issue; detection can take up to 3 hours.

## Sources

- [AWS EKS: Troubleshoot problems with Amazon EKS clusters and nodes](https://docs.aws.amazon.com/eks/latest/userguide/troubleshooting.html) — Official EKS troubleshooting guide covering `Unauthorized`/`AccessDenied` errors, node registration failures, a disabled STS endpoint, the `InvalidClientTokenId` case, and cluster health codes.
- [AWS EKS: Grant IAM users and roles access to Kubernetes APIs](https://docs.aws.amazon.com/eks/latest/userguide/grant-k8s-access.html) — Authentication mode reference (`CONFIG_MAP`, `API`, `API_AND_CONFIG_MAP`), access entries vs ConfigMap comparison, migration guidance.
- [AWS EKS: Grant IAM users access to Kubernetes with a ConfigMap](https://docs.aws.amazon.com/eks/latest/userguide/auth-configmap.html) — `aws-auth` deprecation, the invisible cluster creator, no path in role ARNs, loss of access through a malformed ConfigMap.
- [AWS EKS: Change authentication mode to use access entries](https://docs.aws.amazon.com/eks/latest/userguide/setting-up-access-entries.html) — The mode change is one-way; platform versions that support access entries.
- [AWS EKS: Create access entries](https://docs.aws.amazon.com/eks/latest/userguide/creating-access-entries.html) — Entry types, paths allowed in role ARNs, an entry does not work for a re-created principal.
- [AWS EKS: Troubleshooting IAM](https://docs.aws.amazon.com/eks/latest/userguide/security-iam-troubleshoot.html) — IAM-specific EKS troubleshooting: permissions for the EKS API and the path rule for `rolearn`.
- [AWS EKS: Create an IAM OIDC provider for your cluster](https://docs.aws.amazon.com/eks/latest/userguide/enable-iam-roles-for-service-accounts.html) — IRSA requires an IAM OIDC provider matching the cluster's OIDC issuer URL; grounds Step 8's issuer-to-provider correspondence check (`describe-cluster` issuer vs `aws iam list-open-id-connect-providers`) and is the procedure Cause G names for the account administrator.
- [AWS IAM: Manage AWS STS in an AWS Region](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_credentials_temp_enable-regions.html) — Activating STS in a Region (console), opt-in Regions, and what the global endpoint token version changes; grounds Cause H.
- [AWS STS: GetCallerIdentity API Reference](https://docs.aws.amazon.com/STS/latest/APIReference/API_GetCallerIdentity.html) — Shape of a role's session ARN; no permission needed.
- [AWS STS: AssumeRoleWithWebIdentity API Reference](https://docs.aws.amazon.com/STS/latest/APIReference/API_AssumeRoleWithWebIdentity.html) — STS validates the service account's web identity token against the registered provider before issuing credentials; its error list (`InvalidIdentityToken`, `RegionDisabled`) grounds Causes G and H.
- [AWS CLI: eks get-token](https://docs.aws.amazon.com/cli/latest/reference/eks/get-token.html) — Token output and the role assumption made with `--role-arn`.
