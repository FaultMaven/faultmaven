---
id: "aws-iam-role-assumption-failure"
title: "AWS IAM Role Assumption Failure"
domain: security
service: aws-iam
symptom_class: [auth_failure]
severity: high
scope: global
version: "2.1.2"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [sts, assume-role, trust-policy, external-id, cross-account, role-chaining, irsa, scp]
difficulty: intermediate
---

## Symptom Recognition

`sts:AssumeRole` calls fail with one of the messages below. AWS's pages print only the first form (with a reason appended, such as `because no role trust policy allows the sts:AssumeRole action` or `with an explicit deny in a service control policy`) and the `RegionDisabled` error; the other wordings are as observed, may differ by CLI or SDK version (the error code in particular) and are a rule of thumb. Decide the Cause from the Diagnostic Steps, not from the wording alone:

```text
An error occurred (AccessDenied) when calling the AssumeRole operation:
User: arn:aws:iam::111111111111:user/deployer is not authorized to perform: sts:AssumeRole
on resource: arn:aws:iam::222222222222:role/TargetRole
```

```text
An error occurred (AccessDenied) when calling the AssumeRole operation:
The requested DurationSeconds exceeds the MaxSessionDuration set for this role.
```

```text
An error occurred (AccessDenied) when calling the AssumeRole operation:
Not authorized to assume role with MFA
```

```text
An error occurred (RegionDisabled) when calling the AssumeRole operation:
AWS STS is not activated in the requested region
```

Role chaining failures produce:

```text
An error occurred (AccessDenied) when calling the AssumeRole operation:
Role chaining is limited to a maximum of one hour
```

Applications receive `ExpiredTokenException` or `InvalidClientTokenId` when STS temporary credentials are not refreshed after a session expires. CloudTrail shows `AssumeRole` events with `errorCode: AccessDenied` and `errorMessage` fields that identify the specific gate that rejected the call.

## Applicability

AWS CLI v2+, all AWS SDKs, EKS IRSA (EKS Pod Identity is a different mechanism with no OIDC provider: Step 8 and Causes G and I do not apply to it), EC2 instance profiles using chained roles, GitHub Actions OIDC federation, and any AWS service (Lambda, ECS task role, CodeBuild) that calls `sts:AssumeRole` or `sts:AssumeRoleWithWebIdentity`. Requires IAM read permissions (`iam:GetRole`, `iam:SimulatePrincipalPolicy`) in the caller's account, `iam:ListOpenIDConnectProviders` and `iam:GetOpenIDConnectProvider` in whichever account hosts the OIDC provider (see Step 8 — under role chaining that is the caller's own account), and CloudTrail Management Events enabled in both source and target accounts. AWS Organizations SCP analysis requires `organizations:ListPoliciesForTarget` access.

## Diagnostic Steps

### Step 1: Confirm active caller identity

```bash
aws sts get-caller-identity
```

Expected output: JSON with `Account`, `UserId`, and `Arn`. For an IAM user the `Arn` is the user's ARN. For a role session it has the form `arn:aws:sts::111111111111:assumed-role/CallerRole/<session-name>`, while a trust policy names the role as `arn:aws:iam::111111111111:role/CallerRole` (or names the account): compare the account and the role name, not the whole string. An `assumed-role` ARN also means that any further `AssumeRole` is role chaining (Cause H).

### Step 2: Retrieve the target role's trust policy

```bash
aws iam get-role --role-name TargetRole \
  --query 'Role.AssumeRolePolicyDocument' \
  --output json | python3 -m json.tool
```

Expected output: a JSON policy with `Statement` entries. Check that `Principal` includes the caller ARN or account, and that any `Condition` blocks (`sts:ExternalId`, `aws:MultiFactorAuthPresent`, date ranges, IP ranges) match what the caller is providing.

### Step 3: Check the role's MaxSessionDuration

```bash
aws iam get-role --role-name TargetRole \
  --query 'Role.[MaxSessionDuration,RoleId]' \
  --output json
```

Expected output: `[3600, "AROA..."]`. Default is 3600 s (1 h). Role chaining caps at 3600 s regardless of this value. If the caller's `DurationSeconds` exceeds the returned value the call fails.

### Step 4: Simulate the caller's identity-based policy

```bash
aws iam simulate-principal-policy \
  --policy-source-arn arn:aws:iam::111111111111:role/CallerRole \
  --action-names sts:AssumeRole \
  --resource-arns arn:aws:iam::222222222222:role/TargetRole \
  --query 'EvaluationResults[].{Action:EvalActionName,Decision:EvalDecision,AllowedByOrganizations:OrganizationsDecisionDetail.AllowedByOrganizations}'
```

Expected output: `"Decision": "allowed"`. `implicitDeny` means no simulated policy allows the action; `explicitDeny` means a `Deny` statement matched, in an identity policy, a permissions boundary or an SCP. `AllowedByOrganizations` is `false` when an SCP does not allow the call. `--policy-source-arn` takes the role's ARN, not the `assumed-role` session ARN of Step 1. The simulator does not read the target role's trust policy and its result can differ from the live decision: it shows the caller's side only. The call needs `iam:SimulatePrincipalPolicy`.

### Step 5: Look up the failed AssumeRole event in CloudTrail

```bash
aws cloudtrail lookup-events \
  --lookup-attributes AttributeKey=EventName,AttributeValue=AssumeRole \
  --start-time "$(date -u -d '1 hour ago' +%Y-%m-%dT%H:%M:%SZ)" \
  --query 'Events[?contains(CloudTrailEvent,`errorCode`)].{Time:EventTime,Msg:CloudTrailEvent}' \
  --output json | python3 -c "import sys,json; [print(e.get('errorCode'), '|', e.get('errorMessage')) for e in (json.loads(r['Msg']) for r in json.load(sys.stdin))]"
```

Expected output: the `errorCode` and `errorMessage` of each failed call. `lookup-events` reads one Region (the one of the STS endpoint the caller used; add `--region`) and the last 90 days of management events; an empty result in one Region or account is not proof that no call failed. `date -d` is GNU date (Linux).

### Step 6: Check caller's identity policy grants AssumeRole

```bash
aws iam list-attached-role-policies --role-name CallerRole
aws iam list-role-policies --role-name CallerRole
```

Expected output: policy names only. Read each one (`aws iam get-role-policy --role-name CallerRole --policy-name <name>` for an inline policy; `aws iam get-policy` and `aws iam get-policy-version` for a managed one) and look for an `Allow` of `sts:AssumeRole` on `arn:aws:iam::222222222222:role/TargetRole` or on a wildcard `Resource`. The target role's trust policy must allow the caller in every case; a caller in another account needs this identity policy as well.

### Step 7: Check for SCP restrictions in both accounts

```bash
# Source account OU
aws organizations list-policies-for-target \
  --target-id ou-xxxx-sourceid \
  --filter SERVICE_CONTROL_POLICY \
  --query 'Policies[].{Name:Name,Id:Id}'

# Target account OU
aws organizations list-policies-for-target \
  --target-id ou-xxxx-targetid \
  --filter SERVICE_CONTROL_POLICY \
  --query 'Policies[].{Name:Name,Id:Id}'
```

Expected output: policy names. The call lists only the policies attached **directly** to the ID given: repeat it for the account ID itself, each parent OU and the root, and do not read one empty list as proof. It can be called only from the management account or a delegated administrator account. Retrieve each policy with `aws organizations describe-policy --policy-id <id>` and inspect for `Deny` on `sts:AssumeRole`. An SCP limits the users and roles of the accounts it applies to: for a cross-account call, the SCPs over the **caller's** account are the ones that can deny it.

### Step 8: Validate OIDC provider for federated assumption

The provider must exist in the account that owns the role the
`AssumeRoleWithWebIdentity` call **itself** targets — which is not always the
account the failing `AssumeRole` names. Re-run the Step 5 lookup with
`AttributeValue=AssumeRoleWithWebIdentity` to find that call, read its
`requestParameters.roleArn`, and run the commands below with credentials for
that role's account:

- **Role chaining** — the pod assumes a role in its own account via IRSA, and
  that role then calls `sts:AssumeRole` cross-account: the web-identity call
  targets the *caller's* account, so the provider is in `111111111111`.
- **Direct cross-account web identity** — the pod presents its token to the
  far-side role directly: the provider is in `222222222222`.

```bash
# Derive the cluster's issuer, then list the providers registered in that account
aws eks describe-cluster --name my-cluster \
  --query 'cluster.identity.oidc.issuer' --output text

aws iam list-open-id-connect-providers \
  --query 'OpenIDConnectProviderList[*].Arn' --output text

# Inspect the provider whose ARN path matches the issuer
aws iam get-open-id-connect-provider \
  --open-id-connect-provider-arn arn:aws:iam::<provider-account>:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/ABCDEF1234 \
  --query '{URL:Url,Audiences:ClientIDList,Thumbprints:ThumbprintList}'
```

Expected output: the issuer URL returned by `describe-cluster` corresponds to one of the listed provider ARNs. For that provider, `URL` matches the issuer and `Audiences` contains `sts.amazonaws.com`. AWS verifies the issuer's certificate against its own trusted root CAs and uses `Thumbprints` only when the certificate is not signed by one of them, so a thumbprint that differs from the served certificate is a finding only for such an issuer. An empty list — or a list with no matching issuer — is only a finding once the account is confirmed correct, because querying the wrong account returns exactly the same empty result.

## Causes

### Cause A: Caller principal not in trust policy

**Statement:** The calling IAM principal (user, role, or service) is absent from the `Principal` element of the target role's trust policy.

**Chain:**
- root: the caller's ARN or account is missing from the target role's trust-policy `Principal` element (or its prior unique-ID was invalidated by principal delete/re-create).
- s1: AWS evaluates the trust policy (resource-based) first and finds no matching `Principal`, so `AssumeRole` is denied before any identity policy is consulted.
- D: `sts:AssumeRole` returns `AccessDenied` (points at Symptom Recognition).

**Indicators:**
- root: [Step 2] no `Allow` statement's `Principal` names the caller's account, user ARN or role ARN (for a role session: `arn:aws:iam::<account>:role/<role-name>` built from the Step 1 `assumed-role` ARN); a role principal shown as an ID starting `AROA` instead of an ARN means the role it named was deleted
- s1: [Step 5] `errorMessage` ends with `because no role trust policy allows the sts:AssumeRole action` (where the message carries a reason; `is not authorized to perform: sts:AssumeRole` alone also fits Causes B, D and E)

**Interventions:**
- **remediation** (root): the fix adds the caller to the target role's trust policy. That is a change of who may assume the role, and the owner of the role being assumed decides it. This runbook gives no command that writes a trust policy. Save the current document as evidence (read-only; it lists every principal the change touches):

  ```bash
  aws iam get-role --role-name TargetRole \
    --query 'Role.AssumeRolePolicyDocument' --output json > trust-before.json
  ```

  Hand the owner that file, the caller identity from Step 1 (for a role session the role's ARN, `arn:aws:iam::111111111111:role/CallerRole`, not the `assumed-role` session ARN) and the Step 5 `errorMessage`.

  The change, in words: one `Allow` statement for `sts:AssumeRole` naming that one principal is added to the statements already there. **Risk:** `update-assume-role-policy` takes one whole document; a document holding only the new statement removes every other trusted principal, service principals and OIDC providers included, and they lose the role at once. Naming the account (`arn:aws:iam::111111111111:root`) instead of the principal lets any principal of that account that its own policies allow assume the role; it is not needed to restore one caller, also not as a stopgap. A caller in another account also needs Cause D's identity policy.

  **Verification:** after the owner's change, `aws sts assume-role --role-arn arn:aws:iam::222222222222:role/TargetRole --role-session-name verify` returns `Credentials.AccessKeyId` with no error.

### Cause B: Missing or incorrect ExternalId

**Statement:** The target role's trust policy requires an `sts:ExternalId` condition but the caller's `AssumeRole` request omits it or supplies the wrong value.

**Chain:**
- root: the trust policy's `Condition` block requires `StringEquals: {sts:ExternalId: "expected-id"}` for confused-deputy protection.
- s1: the caller omits `--external-id` or passes a different string, so AWS evaluates the condition and it fails even though the `Principal` matches.
- D: `sts:AssumeRole` is denied with `AccessDenied` (points at Symptom Recognition).

**Indicators:**
- root: [Step 2] Trust policy `Condition` block contains `"sts:ExternalId"` key
- s1: [Step 5] `errorMessage` contains `is not authorized to perform: sts:AssumeRole` while Step 2 confirms the `sts:ExternalId` condition is present

**Interventions:**
- **remediation** (root): update all callers to pass the correct external ID on every `AssumeRole` call.

  ```bash
  aws sts assume-role \
    --role-arn arn:aws:iam::222222222222:role/TargetRole \
    --role-session-name test-session \
    --external-id "your-external-id-value"
  ```

  **Verification:** Run `aws sts assume-role --role-arn ... --external-id correct-external-id --role-session-name verify` and confirm temporary credentials are returned.

  Changing or removing the `sts:ExternalId` condition is not a stopgap: it weakens the confused-deputy protection the condition exists for and changes who may assume the role. The owner of the role being assumed decides it; this runbook gives no command that writes a trust policy. **Risk:** a new trust policy must carry every existing statement (`update-assume-role-policy` takes one whole document, and what is left out is no longer trusted).

### Cause C: Session duration exceeds MaxSessionDuration

**Statement:** The `DurationSeconds` value requested by the caller exceeds the `MaxSessionDuration` configured on the target role.

**Chain:**
- root: the caller requests a `DurationSeconds` larger than the role's `MaxSessionDuration` (the role setting can be 3600–43200 s, default 3600 s; a request can be 900 s up to that value).
- s1: AWS validates `DurationSeconds` against `MaxSessionDuration` during parameter validation, before trust-policy evaluation, and rejects the call.
- D: `sts:AssumeRole` fails on its `DurationSeconds` (points at Symptom Recognition).

**Indicators:**
- root: [Step 3] `MaxSessionDuration` value is less than the `DurationSeconds` the caller requests, and the caller's Step 1 `Arn` does not contain `assumed-role` (a role session asking for more than 3600 s is Cause H, whatever this value is)
- s1: [Step 5] the `errorMessage` says the requested duration is over the role's maximum (rule of thumb: no AWS page prints the wording, and Cause H returns the same kind of message; Steps 1 and 3 decide)

**Interventions:**
- **remediation** (root): raise the role's `MaxSessionDuration` to the duration the caller needs (3600–43200 s). Read the current value first (Step 3) and set a value **above** it: the command sets exactly the number given, so a smaller one shortens the limit for every caller of the role. The role's owner decides: every principal that can assume the role can then hold credentials that long. It does not help a role-chaining caller (Cause H).

  ```bash
  aws iam update-role --role-name TargetRole --max-session-duration <seconds-needed>
  ```

  **Verification:** Run `aws sts assume-role ... --duration-seconds <new-value>` and confirm `Credentials.Expiration` reflects the requested duration.
- **mitigation** (root): reduce the caller's requested duration below the current `MaxSessionDuration` to unblock immediately.

  ```bash
  aws sts assume-role \
    --role-arn arn:aws:iam::222222222222:role/TargetRole \
    --role-session-name test-session \
    --duration-seconds 3600
  ```

  **Risk:** None to security; the caller simply gets a shorter session and must refresh sooner. **Duration:** Immediate; verify this unblocks the caller, then decide whether to increase MaxSessionDuration. **Verification:** Confirm credentials are returned with the requested shorter duration.

### Cause D: Caller's identity policy does not grant AssumeRole

**Statement:** For cross-account assumption the caller has no identity-based policy granting `sts:AssumeRole` on the target role ARN, and the trust policy alone is insufficient.

**Chain:**
- root: for cross-account assumption, BOTH the target trust policy must trust the caller AND the caller must have an identity policy granting `sts:AssumeRole` on the target ARN; the identity grant is missing.
- s1: with no identity policy granting the action, IAM evaluates the request as an implicit deny even when the trust policy is correct.
- D: `sts:AssumeRole` returns `AccessDenied` (points at Symptom Recognition).

**Indicators:**
- root: [Step 6] No attached or inline policy grants `sts:AssumeRole` on the target role ARN
- s1: [Step 4] `EvalDecision` is `implicitDeny`

**Interventions:**
- **remediation** (root): the fix gives the caller an identity policy that allows `sts:AssumeRole` on the target role's ARN. That is a grant, and the owner of the caller's role (or of its policies) decides it. This runbook gives no command that writes or attaches an IAM policy. Hand the owner the Step 6 listing, the Step 4 result and the Step 5 `errorMessage`.

  The change, in words: one `Allow` of `sts:AssumeRole` with `Resource` set to `arn:aws:iam::222222222222:role/TargetRole` and nothing wider. **Risk:** an inline policy written under a name the role already uses replaces that policy; a `Resource` of `*` lets the caller assume every role that trusts its account.

  **Verification:** after the owner's change, `aws sts assume-role` succeeds; Step 4 then shows `EvalDecision` `allowed` for the caller's side.

### Cause E: Service Control Policy blocks AssumeRole

**Statement:** An SCP that applies to the caller's account (attached to it, to an OU above it or to the root) explicitly denies `sts:AssumeRole`, overriding any identity-based or trust-policy allow.

**Chain:**
- root: an SCP with `Effect: Deny` on `sts:AssumeRole` is attached to the caller's account, or to an OU or the root above it.
- s1: in AWS Organizations an explicit SCP deny takes precedence over all identity-based and resource-based allows in the affected account.
- D: `sts:AssumeRole` is denied with `explicit deny in a service control policy` (points at Symptom Recognition).

**Indicators:**
- root: [Step 4] `EvalDecision` is `explicitDeny` and `AllowedByOrganizations` is `false` (`explicitDeny` alone also fits a `Deny` in the caller's own policies or boundary)
- s1: [Step 5] `errorMessage` contains `explicit deny in a service control policy`

**Interventions:**
- **remediation** (root): the fix is a change to the SCP, or a move of the account it binds to another OU. Either changes what every principal of that account may do, and the organization's administrators decide it. This runbook gives no command that edits or detaches an SCP or moves an account. Hand them the Step 5 `errorMessage` (it names the policy type and may carry the policy ARN) and the policy content from the read-only command below.

  The change, in words: an exception for this caller in the `Deny` statement of the SCP that binds the **caller's** account (an SCP limits only the users and roles of the accounts it applies to; one on the target role's account does not stop a caller from another account). **Risk:** an SCP edit reaches every account under the root or OU it is attached to; moving an account replaces all the policies it inherits, which can allow what was denied and deny what worked.

  **Verification:** after their change, `aws sts assume-role` succeeds; re-run Step 4 as well.

- **mitigation** (root): read-only — identify the blocking SCP so the admin can act; this does not unblock by itself.

  ```bash
  aws organizations describe-policy --policy-id p-xxxxxxxxxxxx \
    --query 'Policy.Content' --output text | python3 -m json.tool
  ```

  **Risk:** None — read-only inspection; any actual SCP change affects every account attached to that OU and needs the Organizations admin. **Duration:** Read-only; escalate to the Organizations admin to modify or detach the SCP. **Verification:** Confirm the dumped policy content shows the `Deny` on `sts:AssumeRole`.

### Cause F: STS not activated in the target region

**Statement:** The `sts:AssumeRole` call is made against an STS endpoint in an AWS region where STS is not activated for the account.

**Chain:**
- root: the caller or SDK is configured to use a regional STS endpoint (`sts.<region>.amazonaws.com`) in a region not activated for the account.
- s1: STS rejects the regional request because that endpoint is inactive for the account, returning `RegionDisabled` (HTTP 403) rather than `AccessDenied`.
- D: the `AssumeRole` call fails with `STS is not activated in the requested region` (points at Symptom Recognition).

**Indicators:**
- root: [Step 5] `errorCode` is `RegionDisabled` or error message contains `STS is not activated in the requested region`
- s1: [Symptom] Error class is `RegionDisabled` (HTTP 403), not `AccessDenied`

**Interventions:**
- **remediation** (root): AWS STS must be active in that Region for the account that **owns the role being assumed**, and that account's administrator does it. For a Region that is enabled by default: IAM console -> Account settings -> Security Token Service (STS) -> Endpoints -> set the Region to Active. For an opt-in Region, STS becomes active when the account enables the Region and cannot be activated while the Region is disabled. No CLI command here activates a Regional endpoint: `aws iam set-security-token-service-preferences --global-endpoint-token-version` only sets which token version the **global** endpoint issues, account-wide (see the mitigation). Then check, with the caller's usual Region configuration:

  ```bash
  aws sts assume-role \
    --role-arn arn:aws:iam::222222222222:role/TargetRole \
    --role-session-name verify
  ```

  **Verification:** the call returns credentials with no `--endpoint-url` override.
- **mitigation** (root): redirect the call to the global STS endpoint until the regional endpoint is activated.

  ```bash
  aws sts assume-role \
    --role-arn arn:aws:iam::222222222222:role/TargetRole \
    --role-session-name test-session \
    --endpoint-url https://sts.amazonaws.com
  ```

  **Risk:** the global endpoint is hosted in one Region with no automatic failover, and by default its session tokens are valid only in Regions that are enabled by default: in an opt-in Region they are refused unless the account sets the global endpoint's token version to `v2Token` (`aws iam set-security-token-service-preferences`; account-wide, longer tokens for every caller of the global endpoint, the account owner's decision). **Duration:** Immediate; use the global endpoint until the regional endpoint is activated. **Verification:** Confirm `aws sts assume-role` against the global endpoint returns credentials.

### Cause G: OIDC provider mismatch for federated assumption

**Statement:** No OIDC provider is registered in the account owning the web-identity target role, or its issuer URL or thumbprint does not match the token the federated caller presents, rejecting `AssumeRoleWithWebIdentity`.

**Chain:**
- root: no provider is registered in the account owning the role the web-identity call targets, or its URL, thumbprint, or the trust policy `sub` condition does not match the token the federated caller presents.
- s1: AWS validates the token against that account's provider *before* the target role's trust policy is consulted, so a correct-looking far-side trust policy does not exonerate the provider.
- D: `AssumeRoleWithWebIdentity` is denied with `AccessDenied` or `InvalidIdentityToken` (points at Symptom Recognition).

**Indicators:**
- root: [Step 8] no provider in that account has a `URL` matching the token issuer (a thumbprint counts only for an issuer no AWS-trusted CA signed); an audience mismatch is Cause I
- s1: [Step 2] Trust policy `Condition` `StringEquals` subject values differ from what the provider token contains

**Interventions:**
- **remediation** (root): the fix changes which external tokens the account trusts, so the owner of the account's identity providers decides it. This runbook gives no command that creates, deletes or changes an OIDC provider. Hand the owner the Step 8 output (issuer, provider ARNs, `URL`, `Audiences`, `Thumbprints`) and the failing call's `roleArn`.

  The change, in words: register a provider for the exact issuer URL, with audience `sts.amazonaws.com`, where none matches; where the trust policy's `sub` value is what differs (Step 2), that role's owner corrects it. **Risk:** deleting a provider does not update the roles that name it in their trust policies; every assumption through it fails until a provider with the same ARN exists, so the owner lists those roles first. A thumbprint update replaces the whole list, and AWS reads thumbprints only when the issuer's certificate is not signed by one of its trusted CAs: only for such an issuer can a changed thumbprint be the cause.

  **Verification:** after the owner's change, `aws sts assume-role-with-web-identity --role-arn ... --web-identity-token file://token.jwt --role-session-name verify` returns credentials; for EKS, the pod obtains credentials.

- **mitigation** (root): read-only — retrieve the actual EKS OIDC issuer to compare against the registered provider before changing anything.

  ```bash
  aws eks describe-cluster --name my-cluster \
    --query 'cluster.identity.oidc.issuer' --output text
  ```

  **Risk:** None — read-only; later updates to trust policy `Condition` values may block other federated callers relying on the old value. **Duration:** Diagnostic only; the output goes to the owner. **Verification:** Confirm the returned issuer matches (or reveals the mismatch with) the `URL` from Step 8.

### Cause I: OIDC provider audience does not match the token's `aud` claim

**Statement:** The OIDC provider is registered with the correct issuer URL, but its `ClientIDList` does not contain the value the presented token carries in `aud`, so AWS rejects the token before the target role's trust policy is consulted.

**Chain:**
- root: the provider's registered audience is something other than the value the token actually carries — most often a partition-qualified `sts.amazonaws.com.cn` where the token says `sts.amazonaws.com`.
- s1: for IRSA the `aud` claim names the token's RECIPIENT — the STS service — not a regional endpoint, so it is `sts.amazonaws.com` in every partition, AWS China (`aws-cn`) included, where the EKS identity webhook stamps that same value.
- D: `AssumeRoleWithWebIdentity` is rejected with `InvalidIdentityToken: Incorrect token audience` (points at Symptom Recognition).

**Indicators:**
- root: [Step 8] the provider's `Audiences` list does not contain `sts.amazonaws.com`
- s1: [Symptom] the error names the audience (as observed, `Incorrect token audience`; no AWS page prints the wording, so the root indicator decides)

**Interventions:**
- **remediation** (root): the fix adds the audience the token carries to the existing provider (not a re-registration). That changes which external tokens the account trusts, so the owner of the account's identity providers decides it; this runbook gives no command that changes an OIDC provider. Hand the owner the Step 8 `Audiences` list and the decoded `aud` from the mitigation below. **Risk:** every role that trusts this provider without an `aud` condition in its trust policy then accepts tokens issued for the added audience.

  **Verification:** after the owner's change, re-run the `get-open-id-connect-provider` query from Step 8 and confirm `Audiences` contains `sts.amazonaws.com`, then confirm the pod obtains credentials.

- **mitigation** (root): read-only — decode the presented token to see the `aud` it actually carries for the owner.

  ```bash
  kubectl exec -n <ns> <pod> -- \
    cat /var/run/secrets/eks.amazonaws.com/serviceaccount/token \
    | cut -d. -f2 | base64 -d 2>/dev/null
  ```

  **Risk:** None — read-only, but the token is a live credential: do not persist or share the decoded output. **Duration:** Diagnostic only. **Verification:** Compare the decoded `aud` against the `Audiences` list from Step 8; they must match exactly.

### Cause H: Role chaining session hard-capped at one hour

**Statement:** An assumed-role session is attempting to assume another role (role chaining), but the `DurationSeconds` parameter exceeds the AWS-enforced one-hour limit for chained sessions.

**Chain:**
- root: the caller is already operating with temporary credentials (its `Arn` contains `assumed-role`) and requests a chained session longer than 3600 s.
- s1: AWS imposes a hard 3600 s ceiling on role chaining regardless of the target role's `MaxSessionDuration`, to limit the blast radius of compromised chained credentials.
- D: the chained `AssumeRole` fails on its `DurationSeconds` (points at Symptom Recognition).

**Indicators:**
- root: [Step 1] Caller `Arn` contains `assumed-role` (i.e., already a temporary credential session)
- s1: [Step 5] the call fails on its duration (no AWS page prints the wording) although Step 3 shows `MaxSessionDuration` >= the requested duration, and the request asks for more than 3600 s

**Interventions:**
- **remediation** (root): request a chained session of at most 3600 s; the one-hour limit is non-configurable.

  ```bash
  aws sts assume-role \
    --role-arn arn:aws:iam::222222222222:role/TargetRole \
    --role-session-name chained-session \
    --duration-seconds 3600
  ```

  **Verification:** Confirm `Credentials.Expiration` is approximately one hour from now and no error is returned.

### Cause Z: Unidentified

**Statement:** The `AssumeRole` call fails but none of the preceding causes are confirmed by diagnostic output.

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot (full CloudTrail event with the exact `errorMessage`) and escalate to the IAM SME.

  ```bash
  aws cloudtrail lookup-events \
    --lookup-attributes AttributeKey=EventName,AttributeValue=AssumeRole \
    --start-time "$(date -u -d '15 minutes ago' +%Y-%m-%dT%H:%M:%SZ)" \
    --query 'Events[].CloudTrailEvent' \
    --output json | python3 -c "import sys,json; [print(json.dumps(json.loads(e), indent=2)) for e in json.load(sys.stdin)]"
  ```

  **Risk:** Read-only snapshot capture; no resource change. Broadening the trust policy to test a condition block must be done only by the SME under change control. **Duration:** Read-only; escalate based on the `errorMessage` content. **Verification:** After targeted SME remediation, verify `aws sts assume-role` returns `Credentials` with no error.

## Prevention

1. **Use specific principal ARNs in trust policies.** Prefer `arn:aws:iam::111111111111:role/SpecificRole` over `arn:aws:iam::111111111111:root`. Wildcard-account principals grant assumption to any future role in that account.

2. **Always require ExternalId for cross-account third-party roles.** Generate a UUID per trust relationship and add `"Condition": {"StringEquals": {"sts:ExternalId": "<uuid>"}}` to every cross-account trust policy where a vendor or partner assumes your role.

3. **Set MaxSessionDuration to the minimum required.** Default 3600 s is appropriate for CI/CD automation. Only increase for interactive human sessions (consult/break-glass scenarios up to 43200 s).

4. **Monitor AssumeRole failures with a CloudWatch Metric Filter:**

   ```bash
   aws logs put-metric-filter \
     --log-group-name CloudTrail/ManagementEvents \
     --filter-name AssumeRoleFailures \
     --filter-pattern '{ $.eventName = "AssumeRole" && $.errorCode = "AccessDenied" }' \
     --metric-transformations \
       metricName=AssumeRoleAccessDenied,metricNamespace=Security,metricValue=1
   ```

5. **Version-control trust policies in IaC.** Store trust policy documents in Terraform or CloudFormation to track changes and enable rollback. Enable IAM Access Analyzer to flag overly permissive trust policies (roles reachable from outside your organization).

6. **For EKS IRSA, validate the OIDC provider after cluster changes.** Run Step 8 after a cluster is created or re-created: a new cluster has a new issuer URL, and a role whose trust policy names the old provider stops working.

7. **Avoid role chaining where possible.** Role chaining imposes a hard one-hour session ceiling. If a workload needs sessions longer than one hour, make the final role the first role it gets (the role of its instance profile, its task role, or the role its federated sign-in assumes) rather than a role assumed from another role's session: an instance profile's or task role's credentials are already a role session, so an `AssumeRole` made with them is role chaining.

## Sources

- [Troubleshoot IAM roles — AWS IAM User Guide](https://docs.aws.amazon.com/IAM/latest/UserGuide/troubleshoot_roles.html) — primary troubleshooting reference; used for all "I can't assume a role" causes and role chaining limit
- [AssumeRole API Reference — AWS STS](https://docs.aws.amazon.com/STS/latest/APIReference/API_AssumeRole.html) — DurationSeconds constraints, ExternalId parameter, error codes (ExpiredToken, MalformedPolicyDocument, PackedPolicyTooLarge, RegionDisabled), request/response structure
- [The confused deputy problem — AWS IAM User Guide](https://docs.aws.amazon.com/IAM/latest/UserGuide/confused-deputy.html) — ExternalId design rationale, cross-account and cross-service confused deputy prevention patterns
- [Access to AWS accounts owned by third parties — AWS IAM User Guide](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_common-scenarios_third-party.html) — ExternalId best practices, multi-tenant external ID uniqueness, when to require ExternalId
- [IAM roles for service accounts (IRSA) — AWS EKS User Guide](https://docs.aws.amazon.com/eks/latest/userguide/iam-roles-for-service-accounts.html) — OIDC provider setup, ServiceAccount annotation, trust policy condition keys for EKS
- [Create an IAM OIDC provider for your cluster — AWS China EKS User Guide](https://docs.amazonaws.cn/en_us/eks/latest/userguide/enable-iam-roles-for-service-accounts.html) — the `aws-cn` partition's own EKS guide instructs the same `sts.amazonaws.com` audience as the commercial partition; grounds Step 8's partition-invariance note
