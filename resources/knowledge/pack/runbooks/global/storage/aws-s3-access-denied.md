---
id: aws-s3-access-denied
title: "AWS S3 403 Access Denied"
domain: storage
service: aws-s3
symptom_class:
  - auth_failure
severity: high
scope: global
version: "2.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags:
  - aws
  - s3
  - "403"
  - access-denied
  - bucket-policy
  - iam
  - kms
  - block-public-access
  - vpc-endpoint
difficulty: intermediate
---

# AWS S3 403 Access Denied

## Symptom Recognition

- AWS SDK or CLI returns `An error occurred (AccessDenied) when calling the <Operation> operation: Access Denied` (HTTP status `403 Forbidden`); the operation name is one of `GetObject`, `PutObject`, `ListObjectsV2`, `CopyObject`, `DeleteObject`, `HeadObject`, or `PutBucketPolicy`.
- Same-account or same-organization callers receive enhanced messages with the format `User <user-arn> is not authorized to perform: <action> on resource: "<resource-arn>" because <context>`; the `<context>` clause names the policy type that denied the request (for example `with an explicit deny in a resource-based policy`, `because no identity-based policy allows the s3:GetObject action`, `with an explicit deny in a VPC endpoint policy`).
- Common context strings that pinpoint the policy layer: `because no identity-based policy allows`, `because no resource-based policy allows`, `because no VPC endpoint policy allows`, `because no permissions boundary allows`, `because no service control policy allows`, `with an explicit deny in a resource-based policy`, `with an explicit deny in a service control policy`, `with an explicit deny in a resource control policy`, `with an explicit deny in a VPC endpoint policy`, `with an explicit deny in a permissions boundary`, `with an explicit deny in a session policy`, `because public ACLs are prevented by the BlockPublicAcls setting in S3 Block Public Access`, `because public policies are prevented by the BlockPublicPolicy setting in S3 Block Public Access`.
- Callers outside both the bucket owner's account and its organization receive a generic `Access Denied` with no context. So do all requests to directory buckets and, for a cross-account caller inside the organization, denials by a VPC endpoint policy.
- CloudTrail records the failed call with `eventSource=s3.amazonaws.com`, `errorCode=AccessDenied`, and `errorMessage` containing `Access Denied`; for SSE-KMS denials a paired KMS event appears with `eventSource=kms.amazonaws.com`, `eventName=Decrypt` or `GenerateDataKey`, and `errorCode=AccessDenied`.
- For SSE-KMS encrypted objects the S3 error is the same `AccessDenied`; the KMS side shows in CloudTrail as a failed `Decrypt` or `GenerateDataKey` event from `kms.amazonaws.com` (KMS calls are management events, logged in the caller's account and in the key owner's).
- Requester Pays buckets reject any unsigned/unparameterised request from non-owner principals with `Access Denied (403)`; the caller has not set `--request-payer requester` or the `x-amz-request-payer: requester` header.

## Applicability

- AWS S3 general purpose buckets in any commercial or GovCloud region. Directory buckets (names ending `--<zone-id>--x-s3`) are outside this runbook: their operations are authorized with `s3express:` permissions, and they return only a generic `Access Denied`.
- AWS CLI v2, AWS SDK v2/v3 (any language), and S3-compatible tools (`s3cmd`, `rclone`) that surface the standard `AccessDenied` error code.
- Diagnostic permissions required on the caller or an investigator: `s3:GetBucketPolicy`, `s3:GetBucketAcl`, `s3:GetObject` (for `head-object`), `s3:GetObjectAcl`, `s3:GetBucketPublicAccessBlock`, `s3:GetBucketOwnershipControls`, `s3:GetEncryptionConfiguration`, `s3:GetAccessPointPolicy`, `iam:SimulatePrincipalPolicy`, `iam:GetPolicy`, `kms:GetKeyPolicy`, `kms:ListGrants`, `cloudtrail:LookupEvents`, `ec2:DescribeVpcEndpoints`, `organizations:ListPolicies` (only if SCP/RCP is suspected). The bucket policy and the Requester Pays setting can be read only from the bucket owner's account, a key policy only from the key owner's.
- Tooling: `aws` CLI (v2.x), `jq` for JSON parsing, `python3` for pretty-printing, network reachability to the relevant control-plane endpoints.

## Diagnostic Steps

### Step 1: Capture the exact error message and CloudTrail entry

```bash
# Re-run the failing call and save the full error
aws s3api get-object --bucket <bucket> --key <key> /tmp/out 2>&1 | tee /tmp/s3-error.txt
# Object calls (GetObject, PutObject, ...) are CloudTrail data events: lookup-events and the
# Event history never show them. Read them from a trail or event data store that logs S3 data
# events, if the account has one. lookup-events does show management events of the last 90 days
# in the Region called, such as a failed KMS Decrypt (date -d is GNU date):
aws cloudtrail lookup-events \
  --lookup-attributes AttributeKey=EventName,AttributeValue=Decrypt \
  --start-time "$(date -u -d '15 minutes ago' +%Y-%m-%dT%H:%M:%SZ)" \
  --max-items 50 \
  --query 'Events[?contains(CloudTrailEvent, `errorCode`)].CloudTrailEvent' \
  --output text | head -200
```

Expected output: the error string from `aws s3api` (for a request from the bucket owner's account or organization it names the policy type that denied access), then any failed KMS `Decrypt` events of the last 15 minutes in this Region. An empty list does not show that nothing was denied: S3 object calls are never in it and `--max-items` cuts it short. Where a trail logs S3 data events, the event of the failed call carries the `errorCode`, the same message, the request parameters and, for a call through a VPC endpoint, `vpcEndpointId`. The lookup needs `cloudtrail:LookupEvents`.

### Step 2: Confirm the caller identity and target ARN

```bash
aws sts get-caller-identity
echo "Target: arn:aws:s3:::<bucket>/<key>"
```

Expected output: `Account`, `UserId`, and `Arn` of the caller. The `Arn` must match the principal that the diagnostic policies/conditions in subsequent steps will reference; a stale shell, wrong `AWS_PROFILE`, or assumed-role session pointing at the wrong account is the most common false start.

### Step 3: Read the bucket policy and look for explicit denies

```bash
aws s3api get-bucket-policy --bucket <bucket> --query 'Policy' --output text \
  | python3 -m json.tool > /tmp/bucket-policy.json
grep -nE '"Effect"\s*:\s*"Deny"|aws:SourceIp|aws:SourceVpce|aws:MultiFactorAuthPresent|aws:SecureTransport|aws:PrincipalOrgID|s3:x-amz-server-side-encryption' /tmp/bucket-policy.json || echo "no_deny_or_condition_match"
```

Expected output: the parsed policy JSON in `/tmp/bucket-policy.json` and a grep listing of any `"Effect": "Deny"` statements or restrictive conditions. `NoSuchBucketPolicy` from the first command means no bucket policy exists and access depends entirely on identity-based policies and ACLs. A `Deny` whose `Condition` matches the caller's source IP, source VPC endpoint, MFA state, transport, or organization is the smoking gun for Cause B.

### Step 4: Simulate the IAM identity-based policy against the action

```bash
# --policy-source-arn takes the ARN of the user or role itself
# (arn:aws:iam::<account>:role/<name>), not the assumed-role session ARN of Step 2.
Q='EvaluationResults[].{Action:EvalActionName,Decision:EvalDecision,MatchedStatements:MatchedStatements[].SourcePolicyId,Org:OrganizationsDecisionDetail.AllowedByOrganizations,Boundary:PermissionsBoundaryDecisionDetail.AllowedByPermissionsBoundary}'
aws iam simulate-principal-policy \
  --policy-source-arn <caller-user-or-role-arn> \
  --action-names s3:GetObject s3:PutObject \
  --resource-arns "arn:aws:s3:::<bucket>/<key>" \
  --query "$Q" --output json
aws iam simulate-principal-policy \
  --policy-source-arn <caller-user-or-role-arn> \
  --action-names s3:ListBucket \
  --resource-arns "arn:aws:s3:::<bucket>" \
  --query "$Q" --output json
```

Expected output: a JSON array with one entry per action. The simulator returns one result per action, the most restrictive over all the resources passed, which is why the object actions and `s3:ListBucket` are simulated separately. `Decision=allowed` means the caller's identity-based policies would permit the action; it is not the live decision, because the simulator does not read the bucket policy, a VPC endpoint policy or a resource control policy and uses no real request context. `Decision=implicitDeny` means no identity-based Allow matches. `Decision=explicitDeny` means a Deny applies; `MatchedStatements` names it when it is in an identity-based policy and never names an SCP statement. `Org: false` or `Boundary: false` means an SCP or the permissions boundary does not allow the action (Cause G), whatever `Decision` reads; both are `null` where they do not apply. The call needs `iam:SimulatePrincipalPolicy`; a refusal of this call is not the S3 denial under investigation.

### Step 5: Check Block Public Access settings at account and bucket level

```bash
aws s3control get-public-access-block --account-id "$(aws sts get-caller-identity --query Account --output text)" \
  --query 'PublicAccessBlockConfiguration'
aws s3api get-public-access-block --bucket <bucket> --query 'PublicAccessBlockConfiguration' 2>&1
```

Expected output: a JSON object with the four boolean settings `BlockPublicAcls`, `IgnorePublicAcls`, `BlockPublicPolicy`, `RestrictPublicBuckets`; S3 applies the most restrictive combination of the account and bucket settings. `IgnorePublicAcls` makes S3 ignore public ACLs (the denial is implicit: `because no resource-based policy allows`); `RestrictPublicBuckets` limits a bucket whose policy is public to the bucket owner's account and AWS service principals (the denial is explicit: `with an explicit deny in a resource-based policy`). The messages naming `BlockPublicAcls` or `BlockPublicPolicy` appear only on a write that sets a public ACL or on `PutBucketPolicy` with a public policy. An error on the bucket call saying no configuration exists means no bucket-level block; the account-level block still applies.

### Step 6: Check the bucket encryption configuration and object KMS key

```bash
aws s3api get-bucket-encryption --bucket <bucket> --query 'ServerSideEncryptionConfiguration.Rules' 2>&1
aws s3api head-object --bucket <bucket> --key <key> \
  --query '{SSE:ServerSideEncryption, KMSKey:SSEKMSKeyId, BucketKey:BucketKeyEnabled}' 2>&1
```

Expected output: the bucket's default encryption rules (look for `SSEAlgorithm: aws:kms` plus `KMSMasterKeyID`), and the object's encryption headers. If `SSE=aws:kms` and `KMSKey` is populated, the caller needs `kms:Decrypt` (for GET) or `kms:GenerateDataKey` (for PUT) on that key. `head-object` needs `s3:GetObject` and no KMS permission (outside checksum mode), so run it as a principal that can read the object. A `403` from `head-object` carries no reason (HEAD errors are generic) and fits every Cause in this runbook; for a key that does not exist S3 also answers 403 instead of 404 when the caller lacks `s3:ListBucket`. `get-bucket-encryption` needs `s3:GetEncryptionConfiguration`.

### Step 7: Inspect the KMS key policy and grants for the encrypting key

```bash
KEY_ID="<kms-key-arn-from-step-6>"
aws kms get-key-policy --key-id "$KEY_ID" --policy-name default --query Policy --output text \
  | python3 -m json.tool > /tmp/kms-policy.json
aws kms list-grants --key-id "$KEY_ID" --query 'Grants[].{Grantee:GranteePrincipal,Ops:Operations}'
grep -nE '"kms:Decrypt"|"kms:GenerateDataKey"|"kms:\*"|"Principal"' /tmp/kms-policy.json
```

Expected output: the full KMS key policy, the list of active grants, and a grep showing which statements mention `kms:Decrypt`, `kms:GenerateDataKey`, or wildcard. If the caller's account/role does not appear as a Principal in any Allow statement (and no grant covers it), KMS denies the cryptographic operation and S3 surfaces it as `AccessDenied`.

### Step 8: Inspect VPC endpoint policy when the caller is inside a VPC

```bash
aws ec2 describe-vpc-endpoints \
  --filters Name=service-name,Values=com.amazonaws.<region>.s3 \
  --query 'VpcEndpoints[].{Id:VpcEndpointId,Type:VpcEndpointType,Policy:PolicyDocument}' \
  --output json > /tmp/vpce.json
grep -nE '"Effect"\s*:\s*"Deny"|"Action"' /tmp/vpce.json || echo "no_explicit_deny"
```

Expected output: each S3 Gateway/Interface endpoint in the region, including its policy document. The default policy is `Action: "*"` on `Resource: "*"`; a custom policy that omits the bucket from `Resource` (implicit deny) or includes a `Deny` for the action (explicit deny) blocks any S3 call routed through the endpoint. The CloudTrail `vpcEndpointId` field on the failing event confirms which endpoint handled the request.

### Step 9: Check object ownership and ACLs when cross-account uploads are suspected

```bash
aws s3api get-bucket-ownership-controls --bucket <bucket> \
  --query 'OwnershipControls.Rules[].ObjectOwnership' 2>&1
aws s3api get-object-acl --bucket <bucket> --key <key> \
  --query '{Owner:Owner,Grants:Grants[].{Grantee:Grantee.ID,Perm:Permission}}' 2>&1
```

Expected output: the ownership setting (`BucketOwnerEnforced`, `BucketOwnerPreferred`, or `ObjectWriter`) and the object's ACL. If ownership is `BucketOwnerEnforced`, ACLs are disabled and only policies apply (ACLs cannot be the cause). If ownership is `ObjectWriter` or `BucketOwnerPreferred` and the `Owner` of the object is a different canonical ID than the bucket owner's, the bucket owner has no implicit access — the object was uploaded by another account without `bucket-owner-full-control`. `get-object-acl` needs `s3:GetObjectAcl` or `READ_ACP` on the object, so the bucket owner may be refused on exactly such an object; the object's owner can run it. A bucket that never had the setting applied returns an error from the first command instead of a value.

### Step 10: Check for Requester Pays on the bucket

```bash
aws s3api get-bucket-request-payment --bucket <bucket> --query 'Payer'
```

Expected output: `BucketOwner` (default) or `Requester`. Only the bucket's owner can run this command; for any other caller it is refused, and that refusal says nothing about Requester Pays. When `Requester`, every non-owner caller must pass `--request-payer requester` (CLI) or set the `x-amz-request-payer: requester` header (SDK); without it S3 rejects the request as `Access Denied`. A caller who cannot reach the owner tests this Cause by repeating the failing call once with `--request-payer requester`, which charges the caller for that request.

## Causes

### Cause A: Caller's identity-based policy does not allow the S3 action

**Statement:** No identity-based policy attached to the calling IAM user, role, or session grants the S3 action on the target bucket or object, so AWS implicitly denies the request.

**Chain:**
- root: no Allow statement in any of the caller's identity-based policies (managed, inline, group, role) matches the action and resource ARN.
- s1: IAM is deny-by-default, so the absence of any matching Allow is an implicit deny for the action.
- D: S3 returns `403 AccessDenied` with context `because no identity-based policy allows the <action> action`.

**Indicators:**
- root: [Step 4] `simulate-principal-policy` returns `Decision: implicitDeny` for the action, with neither `Org` nor `Boundary` reading `false`
- D: [Step 1] error message contains `because no identity-based policy allows`

**Interventions:**
- **remediation** (root): the fix is an identity-based Allow for the failing S3 actions on this bucket, on the caller's role or user. That is a change of who may do what; the owner of the role (or of the user's policies) decides it and makes it. This runbook gives no command that writes or attaches an IAM policy. Hand the owner this evidence:
  - the Step 1 message, the caller ARN from Step 2 and the Step 4 result for the action;
  - what the role holds now:

  ```bash
  aws iam list-role-policies --role-name <caller-role-name>
  aws iam list-attached-role-policies --role-name <caller-role-name>
  ```

  The change, in words: an Allow for only the failing actions, for example `s3:GetObject` on `arn:aws:s3:::<bucket>/<prefix>/*` and `s3:ListBucket` on `arn:aws:s3:::<bucket>`. **Risk:** everyone who can assume the role gains the access; an inline policy written under a name the role already uses replaces that policy; a broad managed policy such as `AmazonS3ReadOnlyAccess` (`s3:Get*` and `s3:List*` on every resource) reads every bucket the account can reach and is not a stopgap for one bucket. A caller in another account needs the bucket policy to allow it as well, which the bucket's owner decides.

  **Verification:** after the owner's change, the failing call from Step 1 succeeds. Step 4 then reads `Decision: allowed`, which shows the identity policy only, not the live decision.

### Cause B: Bucket policy contains an explicit Deny matching the request

**Statement:** A `Deny` statement in the bucket policy (or access-point policy) matches the caller, action, or request context and overrides any Allow elsewhere, blocking the request even when identity-based policies permit it.

**Chain:**
- root: the bucket (resource-based) policy contains a `Deny` whose Action and Resource match the failing call, often gated by a Condition.
- s1: the Condition (`aws:SourceIp`, `aws:SourceVpce`, `aws:MultiFactorAuthPresent`, `aws:SecureTransport`, `aws:PrincipalOrgID`, or `s3:x-amz-server-side-encryption`) evaluates true for this request, excluding the caller.
- s2: an explicit `Deny` always wins over any explicit `Allow`, regardless of where the Allow lives.
- D: S3 returns `403 AccessDenied` with context naming the offending resource-based policy.

**Indicators:**
- root: [Step 3] bucket policy contains an `"Effect": "Deny"` statement whose Action and Resource match the failing call
- s1: [Step 3] policy Conditions reference `aws:SourceIp`, `aws:SourceVpce`, `aws:MultiFactorAuthPresent`, `aws:SecureTransport`, or `aws:PrincipalOrgID` that exclude the caller
- D: [Step 1] error message contains `with an explicit deny in a resource-based policy`

**Interventions:**
- **remediation** (root): the fix edits the bucket policy so that the Deny no longer matches this caller. Taking out a Deny or loosening its Condition widens access exactly as an Allow does; the bucket's owner, with whoever set the Deny, decides it and makes it. This runbook gives no command that writes a bucket policy. Hand the owner this evidence:
  - the Step 1 message, the caller ARN from Step 2 and the request context the Condition tests (source IP, VPC endpoint, MFA, TLS, organization);
  - the Deny statement found in Step 3 and a copy of the live policy (refused outside the bucket owner's account):

  ```bash
  aws s3api get-bucket-policy --bucket <bucket> --query 'Policy' --output text > /tmp/bucket-policy.backup.json
  ```

  The change, in words: an exception for this caller and nothing else inside the existing Deny; the Deny is removed only if its owner says it is obsolete. **Risk:** the Deny keeps networks or principals out on purpose, and a wide exception lets them back in. A bucket has one policy document: the owner edits the saved copy and writes the whole document back, and a statement left out is lost.

  **Verification:** after the owner's change, the failing call succeeds and `aws s3api get-bucket-policy --bucket <bucket>` shows the changed statement. Rollback: the owner writes the saved document back.

### Cause C: S3 Block Public Access strips a grant the bucket policy or ACL relied on

**Statement:** Account- or bucket-level S3 Block Public Access strips the public Allow grant (bucket policy or ACL) before evaluation, so callers relying on it are denied.

**Chain:**
- root: the access path depends on a public grant — a wildcard-principal Allow (`"Principal": "*"`) in the bucket policy or a public ACL.
- s1: a Block Public Access setting (`IgnorePublicAcls` for ACLs, `RestrictPublicBuckets` for policies) is `true` at account/bucket scope.
- s2: S3 strips the public grant before evaluation, leaving no Allow for the caller.
- D: S3 returns `403 AccessDenied`: a resource-policy deny under `RestrictPublicBuckets`, or no resource-based Allow under `IgnorePublicAcls`.

**Indicators:**
- root: [Step 3] the bucket policy contains `"Principal": "*"` or `"Principal": {"AWS": "*"}` Allow statements
- s1: [Step 5] account or bucket Block Public Access shows `IgnorePublicAcls` or `RestrictPublicBuckets` `true` (the other two only reject writes)
- D: [Step 1] error message contains `with an explicit deny in a resource-based policy` while Step 3 shows no matching Deny statement (`RestrictPublicBuckets`), or `because no resource-based policy allows` where the access came from a public ACL (`IgnorePublicAcls`)

**Interventions:**
- **remediation** (root): the fix replaces the public grant with a grant to the named principal, so that the bucket policy no longer counts as public. That is an edit of who may read the bucket; the bucket's owner decides it and makes it. This runbook gives no command that writes a bucket policy or turns a Block Public Access setting off. Hand the owner this evidence:
  - the Step 3 statement with `"Principal": "*"` (or the public ACL), the Step 5 settings at account and bucket level, the caller's ARN and account from Step 2.

  The change, in words: the wildcard principal replaced by the consumer's account or role ARN, every other statement kept. Once no statement is public, `RestrictPublicBuckets` no longer applies and the named cross-account principal is admitted with all four settings left on. **Risk:** everyone who came in through the public grant (anonymous readers, other accounts) loses access, so the owner must know who they are. Turning a setting off instead makes whatever public policy or ACL exists public again; `BlockPublicPolicy` only rejects new public policies, so turning it off restores no read.

  **Verification:** after the owner's change, Step 5 still shows the settings `true`, the intended caller succeeds, and `aws accessanalyzer validate-policy --policy-type RESOURCE_POLICY --policy-document file://<policy>.json` reports no `ERROR` or `SECURITY_WARNING`.

### Cause D: Caller lacks KMS permissions for an SSE-KMS encrypted object

**Statement:** The object is SSE-KMS encrypted and S3 permits the call, but the caller lacks `kms:Decrypt` (reads) or `kms:GenerateDataKey` (writes) on the KMS key.

**Chain:**
- root: neither the KMS key policy nor any IAM policy or grant allows the caller's crypto action (`kms:Decrypt`/`kms:GenerateDataKey`) on the encrypting key.
- s1: S3 asks KMS to unwrap the per-object data key; KMS evaluates its key policy, IAM, and grants.
- s2: KMS returns `AccessDenied` for the crypto operation, so S3 cannot fulfil the request.
- D: the SDK surfaces `403 AccessDenied` on the S3 op, with a paired KMS `AccessDenied` event in CloudTrail.

**Indicators:**
- root: [Step 7] the KMS key policy has no `kms:Decrypt`/`kms:GenerateDataKey` Allow whose Principal includes the caller (where it names the account root, the caller also has no IAM Allow for the key), and `list-grants` shows no covering grant
- s1: [Step 6] `head-object` reports `ServerSideEncryption: aws:kms` and a `SSEKMSKeyId`
- s2: [Step 1] CloudTrail shows a `kms.amazonaws.com` event with `errorCode=AccessDenied` and `eventName=Decrypt`/`GenerateDataKey` correlated with the S3 403

**Interventions:**
- **remediation** (root): the fix lets the caller use the key: a statement in the key policy (or a grant) for `kms:Decrypt` (reads) or `kms:GenerateDataKey` (writes), and, where the key policy leaves the decision to IAM through its account-root statement or the caller is in another account, an IAM policy on the caller as well. Both change who may use the key: the key's owner decides the key policy, the role's owner the IAM policy. This runbook gives no command that writes a key policy, creates a grant or writes an IAM policy. Hand the owners this evidence:
  - the key ARN and the object's encryption from Step 6, the key policy and grants from Step 7, the caller ARN from Step 2;
  - who uses the key now (management events of the last 90 days, in the key's Region):

  ```bash
  aws cloudtrail lookup-events --max-items 20 \
    --lookup-attributes AttributeKey=ResourceName,AttributeValue=<key-arn> \
    --query 'Events[].{User:Username,Event:EventName,Time:EventTime}'
  ```

  The change, in words: one statement naming the caller's role ARN with only the actions it needs, added to the existing key policy. **Risk:** a key has one policy (`default`) and a write replaces it whole, so a document that leaves out the key administrators' or other users' statements takes the key away from them and can leave it unmanageable; a broad principal lets more callers decrypt everything under the key. The AWS managed key `aws/s3` cannot be shared with another account.

  **Verification:** after the owners' change, the failing S3 call succeeds.

### Cause E: Object owned by a different account than the bucket and no policy grants the bucket owner access

**Statement:** An external account uploaded the object into a bucket with `ObjectWriter`/`BucketOwnerPreferred` ownership without `bucket-owner-full-control`, so the bucket owner cannot read it.

**Chain:**
- root: an external account uploaded the object without `--acl bucket-owner-full-control` into a bucket whose Object Ownership is `ObjectWriter` or `BucketOwnerPreferred`.
- s1: the uploader's account retains object ownership, so the object's `Owner.ID` differs from the bucket owner's canonical ID.
- s2: bucket-policy Allow statements apply only to bucket-owned objects, so the bucket owner has no grant on this object despite full S3 bucket permissions.
- D: the bucket owner's call returns `403 AccessDenied` even though IAM simulation shows `allowed`.

**Indicators:**
- root: [Step 9] `get-bucket-ownership-controls` returns `ObjectWriter` or `BucketOwnerPreferred`
- s1: [Step 9] `get-object-acl` shows the `Owner.ID` is a different canonical ID than the bucket owner's canonical ID
- D: [Step 1] the bucket owner's call on this object returns `AccessDenied` while the same call on an object the bucket owner owns succeeds (a Step 4 result of `allowed` does not separate this Cause: the simulator reads neither ACLs nor the bucket policy)

**Interventions:**
- **remediation** (root): there are two possible changes, and both are decisions of the bucket's owner. This runbook gives no command that changes Object Ownership, writes a bucket policy or sets an object ACL. Hand the owner the Step 9 output (the ownership setting, the object's `Owner.ID` against the bucket owner's) and the bucket ACL:

  ```bash
  aws s3api get-bucket-acl --bucket <bucket>
  ```

  1. Per object: the object's owner uploads the object again with the `bucket-owner-full-control` canned ACL. Only the object's owner can do it; it costs a PUT and writes the object anew (a new version where versioning is on).
  2. Bucket-wide: Object Ownership set to `BucketOwnerEnforced`. The bucket owner then owns every object and ACLs stop counting. **Risk:** every grant made by a bucket or object ACL stops working at once and uploads that send any other ACL are refused; AWS says to review the bucket and object ACLs and move their grants into the bucket policy first, and the call fails with `InvalidBucketAclWithObjectOwnership` while the bucket ACL grants access outside the account. ACLs can be enabled again and the old ones come back.

  **Verification:** after the owner's change, the bucket owner's GET of the object succeeds (for 2, Step 9 shows `BucketOwnerEnforced`).

### Cause F: VPC endpoint policy implicitly or explicitly denies the request

**Statement:** The request is routed through a VPC endpoint whose policy does not allow the bucket or action, so S3 rejects the call with a VPC endpoint-policy denial.

**Chain:**
- root: the S3 VPC endpoint's policy is non-default and either omits the bucket from `Resource` (implicit deny) or contains a `Deny` matching the action.
- s1: the caller's request is routed through that endpoint (CloudTrail `vpcEndpointId` identifies it), so the endpoint policy applies.
- D: S3 returns `403 AccessDenied` regardless of IAM or bucket-policy state, with context `because no VPC endpoint policy allows` or `with an explicit deny in a VPC endpoint policy`.

**Indicators:**
- root: [Step 8] the active endpoint's `PolicyDocument` is non-default and either omits the bucket from `Resource` or contains a `Deny` matching the action
- s1: [Step 8] the failing CloudTrail event includes a `vpcEndpointId` field that maps to a custom-policy endpoint
- D: [Step 1] error message contains `VPC endpoint policy`

**Interventions:**
- **remediation** (root): the fix edits the endpoint policy so that it allows the action on this bucket. An endpoint has a single policy and it applies to every principal and every S3 request that leaves the VPC through the endpoint; the owner of the VPC's network policy decides the change and makes it. This runbook gives no command that writes or resets an endpoint policy. Hand the owner this evidence:
  - the Step 1 message (it names the endpoint policy only for a caller in the bucket owner's account), the endpoint ID and policy from Step 8;
  - a copy of the live policy, which also shows every bucket the endpoint serves now:

  ```bash
  aws ec2 describe-vpc-endpoints --vpc-endpoint-ids <vpce-id> \
    --query 'VpcEndpoints[0].PolicyDocument' --output text > /tmp/vpce-policy.backup.json
  ```

  The change, in words: the bucket's ARNs (`arn:aws:s3:::<bucket>` and `arn:aws:s3:::<bucket>/*`) and the needed actions added to the existing policy, every other statement kept. **Risk:** a document that holds only this bucket cuts off every other bucket the VPC's workloads reach through the endpoint; the default full-access policy removes the restriction for the whole VPC. A change can take a few minutes to take effect.

  **Verification:** after the owner's change, `aws ec2 describe-vpc-endpoints --vpc-endpoint-ids <vpce-id> --query 'VpcEndpoints[0].PolicyDocument'` shows it and the S3 call from the VPC succeeds. Rollback: the owner writes the saved document back.

### Cause G: AWS Organizations SCP/RCP or permissions boundary denies the action

**Statement:** An SCP, RCP, or IAM permissions boundary upstream of the caller's account or principal denies the S3 action regardless of what local IAM and bucket policies allow.

**Chain:**
- root: an upstream control (SCP, RCP, permissions boundary, or session policy) is missing the Allow or contains a Deny for the S3 action.
- s1: every applicable SCP and RCP must allow the action, and a permissions boundary or session policy caps identity-based grants (exception: a same-account resource-based policy naming the user or role session itself is not capped by a boundary's or session policy's implicit deny).
- D: S3 returns `403 AccessDenied` naming the upstream layer (`because no service control policy allows`, or `with an explicit deny in a service control policy / resource control policy / permissions boundary / session policy`).

**Indicators:**
- root: [Step 4] `simulate-principal-policy` returns `Org: false` (`OrganizationsDecisionDetail.AllowedByOrganizations`) or `Boundary: false` (`PermissionsBoundaryDecisionDetail.AllowedByPermissionsBoundary`) for the action; the simulator names no SCP statement and does not evaluate resource control policies or session policies, for which the Step 1 message is the only indicator
- D: [Step 1] error message contains `service control policy`, `resource control policy`, `permissions boundary` or `session policy` (for an explicit deny, with the policy's ARN)

**Interventions:**
- **remediation** (root): the fix is a change to an SCP, an RCP, a permissions boundary or a session policy. An SCP or RCP is decided and changed by the organization's administrators (the call is refused outside the management account or a delegated administrator), a boundary by the owner of the role's or user's boundary, a session policy by whoever issues the session. This runbook gives no command that updates an Organizations policy or sets or removes a permissions boundary. Hand the owner this evidence:
  - the Step 1 message (the policy type and, for an explicit deny, the policy's ARN) and the Step 4 `Org` and `Boundary` fields;
  - the SCPs attached to the caller's account and the RCPs attached to the bucket owner's:

  ```bash
  aws organizations list-policies-for-target --target-id <account-id> --filter SERVICE_CONTROL_POLICY
  aws organizations list-policies-for-target --target-id <account-id> --filter RESOURCE_CONTROL_POLICY
  ```

  These list only the policies attached directly to the account, not those it inherits from its OUs or the root (runbook `aws-iam-access-denied`, Step 6, walks up to the root), and can be called only from the management account or a delegated administrator; from elsewhere, pass on the policy ARN from the message.

  **Risk:** an SCP or RCP change reaches every principal or resource in every account under its target. **Verification:** after the owner's change, the original S3 call succeeds.

### Cause H: Requester Pays bucket called without the requester-pays request parameter

**Statement:** The bucket is configured for Requester Pays but the caller did not pass `--request-payer requester` (CLI) or the `x-amz-request-payer: requester` header (SDK), so S3 rejects the unparameterised request.

**Chain:**
- root: the bucket's Requester Pays is enabled (`Payer=Requester`), requiring every non-owner request to signal cost acceptance.
- s1: the caller's request omits the `x-amz-request-payer: requester` header / `--request-payer requester` flag, so S3 sees no acceptance of charges.
- D: S3 returns `403 AccessDenied` for the unparameterised non-owner request.

**Indicators:**
- root: [Step 10] `get-bucket-request-payment` returns `Requester`
- s1: [Step 1] the failing call has no `x-amz-request-payer` request header (visible in CloudTrail `requestParameters`, or absent in the CLI invocation)
- D: [Step 2] the caller's account differs from the bucket owner's account

**Interventions:**
- **remediation** (s1): always pass the requester-pays parameter on every call to this bucket; the caller's account then pays for the requests and the data transfer.

  ```bash
  # AWS CLI: add the flag to every command
  aws s3 cp s3://<bucket>/<key> /local/path --request-payer requester
  # AWS SDK (boto3): set request payer on the client call
  python3 -c "import boto3; boto3.client('s3').get_object(Bucket='<bucket>', Key='<key>', RequestPayer='requester')"
  ```

  **Verification:** the CLI/SDK call returns HTTP 200 and the object payload; CloudTrail `requestParameters.x-amz-request-payer` is `requester` on the successful event.
- **mitigation** (s1): pass `--request-payer requester` on the single failing call to unblock immediately.

  ```bash
  aws s3api get-object --bucket <bucket> --key <key> --request-payer requester /tmp/out
  ```

  **Risk:** passing `--request-payer requester` accepts charges on every call; verify cost expectations with the bucket owner before bulk operations. **Duration:** indefinite — this is the correct calling pattern; dropping the flag reverts to failing (the safe, no-surprise-charges default). **Verification:** the single call returns HTTP 200 with the object payload.

### Cause Z: Unidentified

**Statement:** A 403 Access Denied is confirmed but no indicator of Causes A through H matches the evidence (e.g. a missing key requested without `s3:ListBucket`: 403, not 404; Object Lock; Access Point network origin; expired presigned URL; CloudFront OAC/OAI; a generic cross-organization denial).

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the SME / AWS Support.

  ```bash
  # Capture full request/response context
  aws s3api get-object --bucket <bucket> --key <key> /tmp/out --debug 2> /tmp/aws-debug.log
  # Snapshot all relevant configuration in one bundle
  aws s3api get-bucket-policy --bucket <bucket> > /tmp/diag-bucket-policy.json 2>&1
  aws s3api get-bucket-acl --bucket <bucket> > /tmp/diag-bucket-acl.json 2>&1
  aws s3api get-public-access-block --bucket <bucket> > /tmp/diag-bpa.json 2>&1
  aws s3api get-bucket-ownership-controls --bucket <bucket> > /tmp/diag-ownership.json 2>&1
  aws s3api get-bucket-encryption --bucket <bucket> > /tmp/diag-encryption.json 2>&1
  aws s3api get-bucket-versioning --bucket <bucket> > /tmp/diag-versioning.json 2>&1
  aws s3api get-object-lock-configuration --bucket <bucket> > /tmp/diag-objlock.json 2>&1
  # Retrieve the S3 request ID from the failing call for AWS Support
  aws s3api get-object --bucket <bucket> --key <key> /tmp/out --debug 2>&1 \
    | grep -E "x-amz-request-id|x-amz-id-2" | head -10
  ```

  **Risk:** read-only. Read `/tmp/aws-debug.log` before sharing it: it records the full request, headers included; enabling S3 server-access logging or CloudTrail data events may incur small storage costs. **Duration:** minutes — bundle the `/tmp/diag-*.json` files, `aws-debug.log`, the CloudTrail event JSON, and both `x-amz-request-id`/`x-amz-id-2` values, then open an AWS Support case (Premium Support for production) or escalate to the bucket owner's security team with the bucket ARN, caller ARN, action, and request IDs. **Verification:** handoff acknowledged with a ticket number and an owner assigned; AWS Support replies referencing the request IDs to confirm receipt.

## Prevention

- Enable account-level S3 Block Public Access for every account that does not host explicitly-public assets: `aws s3control put-public-access-block --account-id <account> --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true`. The setting applies to every bucket and access point the account owns: public websites stop serving, and a bucket whose policy is public loses all cross-account access (except AWS service principals). Read the current setting first (Step 5's `aws s3control get-public-access-block`) and the Access Analyzer findings for public and cross-account buckets; the account's owner decides. Block Public Access is on by default for buckets created since April 2023; verify legacy buckets explicitly.
- Set `ObjectOwnership: BucketOwnerEnforced` on every new bucket. This disables ACLs, eliminates the cross-account-uploader trap (Cause E), and removes one entire policy layer from the troubleshooting matrix.
- Use IAM Access Analyzer continuously: `aws accessanalyzer create-analyzer --analyzer-name account-analyzer --type ACCOUNT` flags buckets shared cross-account or publicly so the security team sees them before users hit 403s. Run `aws accessanalyzer validate-policy --policy-type RESOURCE_POLICY --policy-document file://policy.json` in CI before every bucket-policy change.
- Page on the S3 request metric `4xxErrors` (namespace `AWS/S3`, dimensions `BucketName` and `FilterId`; request metrics must be turned on per bucket and are billed as CloudWatch custom metrics) and on a CloudTrail metric filter for `{ ($.errorCode = "AccessDenied") && ($.eventSource = "s3.amazonaws.com") }` (object-level denials reach the trail only when it logs S3 data events, which is charged); a 5-minute sustained increase above baseline indicates a fresh denial-of-access regression.
- For SSE-KMS buckets, attach an inline IAM policy to every S3 consumer role that explicitly grants `kms:Decrypt` and `kms:GenerateDataKey` on the specific KMS key ARN, in addition to the S3 actions. Do not rely solely on the KMS key policy; defense in depth.
- Avoid AWS managed `aws/s3` for cross-account SSE-KMS — it is not shareable. Use a customer-managed KMS key with an explicit key policy listing every consumer account/role.
- Require all bucket policies to include a `Deny` on `aws:SecureTransport: false` so unencrypted requests fail closed; surface this requirement in policy validation in CI.
- When deploying SCPs/RCPs, document which S3 actions they restrict and notify owning teams before rollout. Test changes in a staging organization unit first.
- Lock down VPC endpoint policies to the minimum set of buckets the workloads in that VPC need, but include all required buckets explicitly to avoid surprise implicit denies.
- Periodically audit which principals have a permissions boundary attached and have its owner review stale ones (a boundary does not expire).
- Configure server access logging or S3 Access Logs into a separate logging bucket (encrypted with SSE-S3, not SSE-KMS, since the log delivery service cannot use customer-managed KMS keys) so every 403 is captured for post-hoc analysis.

## Sources

- [Troubleshoot access denied (403 Forbidden) errors in Amazon S3](https://docs.aws.amazon.com/AmazonS3/latest/userguide/troubleshoot-403-errors.html) - Priority 1. Enhanced-context error message formats for identity-based / resource-based / VPC endpoint / SCP / RCP / permissions boundary / session policy denials, including verbatim error strings; BlockPublicAcls / IgnorePublicAcls / BlockPublicPolicy / RestrictPublicBuckets behaviour; Requester Pays parameterisation; Object Ownership and ACL precedence; S3 Object Lock retention/legal-hold denial paths.
- [How Amazon S3 works with IAM](https://docs.aws.amazon.com/AmazonS3/latest/userguide/security_iam_service-with-iam.html) - Priority 1. S3 action-to-API-operation mapping (one-to-one, one-to-many, many-to-one), bucket vs object ARN formats (object ARN requires the forward slash after the bucket name), Access Point ARN format with `/object/` suffix, identity-based vs resource-based policy semantics, principal element rules.
- [Using server-side encryption with AWS KMS keys (SSE-KMS)](https://docs.aws.amazon.com/AmazonS3/latest/userguide/UsingKMSEncryption.html) - Priority 1. `kms:GenerateDataKey` / `kms:Decrypt` requirements for PUT/GET/multipart, cross-account constraint preventing the AWS managed `aws/s3` key from being shared, encryption context default of `aws:s3:arn`, SSE-KMS request signing requirements (TLS, SigV4).
- [AWS IAM access denied troubleshooting](https://docs.aws.amazon.com/IAM/latest/UserGuide/troubleshoot_access-denied.html) - Priority 1. The wording of access denied messages by policy type (explicit and implicit denial), organisation policy types.
- [Testing IAM policies with the IAM policy simulator](https://docs.aws.amazon.com/IAM/latest/UserGuide/access_policies_testing-policies.html) - Priority 1. What `simulate-principal-policy` evaluates and what it leaves out (resource policies unless supplied, RCPs, real context values).
