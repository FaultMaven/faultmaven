---
id: "gcs-access-denied"
title: "GCS 403 access denied — IAM, legacy ACL, public access prevention, signed-URL, and VPC-SC causes"
domain: storage
service: gcs
symptom_class: [auth_failure]
severity: high
scope: global
version: "1.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [gcs-403, access-denied, iam, uniform-bucket-level-access, signed-url, vpc-service-controls]
difficulty: intermediate
---

## Symptom Recognition

- API/CLI error: `<identity> does not have storage.objects.get access to the Google Cloud Storage object` (HTTP 403).
- API/CLI error: `<identity> does not have storage.objects.list access to the Google Cloud Storage bucket` (e.g. on bulk delete / list).
- HTTP responses: `403 Forbidden`, `403 Permission Denied`, JSON `reason: "forbidden"`.
- Anonymous web access: `Anonymous caller does not have storage.objects.get access ...` / `AccessDenied`.
- Signed-URL request returns 403 with XML `<Code>SignatureDoesNotMatch</Code>` or `<Code>AccessDenied</Code>`. (A URL past its validity period returns 400 `ExpiredToken`, not a 403.)
- HTTP 403 `Request violates VPC Service Controls.` (JSON `reason: "vpcServiceControls"`); gcloud adds a unique ID for the error, and the audit record reads `Request is prohibited by organization's policy. vpcServiceControlsUniqueIdentifier: <UID>`.

## Applicability

- Service: Google Cloud Storage (JSON/XML API, `gcloud storage`, `gsutil`, client libraries, browser/signed-URL access).
- Access: `roles/storage.objectViewer`/`objectAdmin` for object ops; `roles/storage.admin` or `resourcemanager.*` to read IAM policy; `roles/accesscontextmanager.policyReader` to inspect VPC-SC perimeters.
- Tools: `gcloud` CLI (authenticated via `gcloud auth login` / ADC), `gsutil`, `curl`.
- The Cloud Storage JSON API (`storage.googleapis.com`) must be enabled in the project.

## Diagnostic Steps

### Step 1: Reproduce the access and capture the exact identity + permission in the error

```bash
gcloud storage objects describe gs://BUCKET_NAME/OBJECT_PATH
```

Expected output: on failure, a 403 whose message names the acting identity and the missing permission, e.g. `caller@example.com does not have storage.objects.get access to the Google Cloud Storage object`. Note the email — it may differ from the identity you expected (`gcloud auth list` shows the active account).

### Step 2: Check the caller's IAM bindings on the bucket

```bash
gcloud storage buckets get-iam-policy gs://BUCKET_NAME \
  --format="json(bindings)"
# Project-level bindings (inherited) for the same identity:
gcloud projects get-iam-policy PROJECT_ID \
  --flatten="bindings[].members" \
  --filter="bindings.members:CALLER_EMAIL" \
  --format="value(bindings.role)"
```

Expected output: the roles granting the missing permission (e.g. `roles/storage.objectViewer` grants `storage.objects.get`) appear for `CALLER_EMAIL`. An empty result means no grant to this email at bucket or project level; a role held through a group is listed under the group, and one inherited from a folder or the organization is in neither output.

### Step 3: Check whether uniform bucket-level access (UBLA) is enabled

```bash
gcloud storage buckets describe gs://BUCKET_NAME \
  --format="default(uniform_bucket_level_access, public_access_prevention)"
```

Expected output: e.g. `uniform_bucket_level_access: true`. When `true`, object/bucket ACLs are disabled and only IAM grants access; `public_access_prevention: enforced` overrides every `allUsers`/`allAuthenticatedUsers` grant, and `inherited` does the same when the organization policy `storage.publicAccessPrevention` is enforced above the bucket.

### Step 4: Inspect legacy ACLs on the object (only meaningful when UBLA is false)

```bash
gcloud storage objects describe gs://BUCKET_NAME/OBJECT_PATH \
  --format="default(acl)"
```

Expected output: with UBLA disabled, the per-object ACL entity/role list. With UBLA enabled this list is empty and ACL get/set calls return `400 Bad Request` — IAM is authoritative.

### Step 5: Request the object without credentials, and with the signed URL

```bash
# Without credentials: prints only the HTTP status
curl -s -o /dev/null -w "%{http_code}\n" "https://storage.googleapis.com/BUCKET_NAME/OBJECT_PATH"
# With the signed URL exactly as it was issued: status on screen, response body in a file
curl -s -o signed_url_response.txt -w "%{http_code}\n" "SIGNED_URL"
head -c 600 signed_url_response.txt
```

Expected output: `200` where the access is granted. Without credentials, `401` or `403` means no public grant applies. For a signed URL, `403` with `<Code>SignatureDoesNotMatch</Code>` is a request that differs from what was signed, `400` with `<Code>ExpiredToken</Code>` a URL past its validity period, and `403` with `<Code>AccessDenied</Code>` a signing account without permission on the object. A signed URL that still works gives its access to anyone who has it: keep it out of tickets and chat.

## Causes

### Cause A: Caller is missing the required IAM permission
**Statement:** The acting identity (user or service account) has no IAM binding — at bucket or any inherited level — granting the specific `storage.*` permission named in the 403, so Cloud Storage rejects the request.
**Chain:**
- root: identity lacks an IAM role granting the named `storage.objects.*` permission
- s1: the authorization check finds no allow binding for the resource
- D: 403 `does not have <permission> access` (Symptom Recognition)
**Indicators:**
- root: [Step 2] `CALLER_EMAIL` has no role (e.g. `roles/storage.objectViewer`) granting the permission at bucket or project level.
- s1: [Step 1] the 403 message names this permission and the acting identity.
**Interventions:**
- **remediation** (root): first confirm that the identity named in the 403 is the one intended (`gcloud auth list`); an unexpected email or `Anonymous caller` means the request does not use the credentials you meant, and that is fixed on the client. Otherwise that identity needs the narrowest role that includes the permission named in the 403 (`roles/storage.objectViewer` for `storage.objects.get`), on the bucket. This runbook gives no command that grants a role: a role on the bucket covers every object in it, so the bucket's owner decides and makes the grant, with the 403 text and Step 2's output as the evidence. **Verification:** Step 2 lists the role for `CALLER_EMAIL`, and Step 1 returns the object's metadata, not a 403.

### Cause B: Uniform bucket-level access makes a relied-upon ACL grant ineffective
**Statement:** Uniform bucket-level access is enabled on the bucket, which disables every bucket and object ACL, so an identity whose access came only from an ACL entry, with no IAM binding, is now denied.
**Chain:**
- root: uniform bucket-level access enabled while the identity's access came only from an ACL grant
- s1: the ACL entry no longer counts and no IAM binding covers the identity
- s2: the authorization check finds no grant
- D: 403 access denied for an identity that "used to work" (Symptom Recognition)
**Indicators:**
- root: [Step 3] `uniform_bucket_level_access: true` on the bucket.
- s1: [Step 4] the object's ACL list is empty (ACL requests return `400 Bad Request`), and [Step 2] shows no IAM role for the identity.
**Interventions:**
- **remediation** (root): the identity needs an IAM role on the bucket that gives what its ACL entry gave (for reading objects, `roles/storage.objectViewer`). This runbook gives no command that grants a role: a bucket-level role covers every object in the bucket, where the ACL may have covered one, so the bucket's owner decides and makes the grant, with the output of Steps 2 to 4 as the evidence. **Verification:** Step 2 lists the role and Step 1 returns the object's metadata, with uniform bucket-level access still enabled.
- **mitigation** (s1): this runbook gives no command that disables uniform bucket-level access. In words: `gcloud storage buckets update --no-uniform-bucket-level-access`, possible only while the feature has been enabled for less than 90 consecutive days, with no IAM Conditions in the bucket's policy, no managed folders, and no organization policy that requires it. **Risk:** objects regain their saved ACLs, so every earlier ACL grant works again, not only the one that is missed, and objects added since get the bucket's default object ACLs. The bucket's owner and the owner of the security policy decide. **Duration:** until the IAM grants are in place and the owners enable it again. **Verification:** Step 3 shows `uniform_bucket_level_access: false` and the caller's request succeeds.

### Cause C: Public access prevention blocks an allUsers/allAuthenticatedUsers grant
**Statement:** Public access prevention applies to the bucket, set on the bucket or inherited from the organization policy `storage.publicAccessPrevention`, so grants to `allUsers` and `allAuthenticatedUsers` are overridden and unauthenticated requests are refused.
**Chain:**
- root: public access prevention applies: `enforced` on the bucket, or `inherited` with the organization policy constraint enforced above it
- s1: existing `allUsers` / `allAuthenticatedUsers` grants stay in the policy but are overridden
- D: requests that rely on those grants fail with HTTP 401 or 403 (Symptom Recognition)
**Indicators:**
- root: [Step 3] `public_access_prevention: enforced`; or `inherited` and the command below shows the constraint enforced for the project.
- s1: [Step 2] the bucket's policy has an `allUsers` or `allAuthenticatedUsers` binding, and [Step 5] the request without credentials still gets 401 or 403. Without such a binding the anonymous caller simply has no grant.
**Interventions:**
- **remediation** (root): give the client access without making the bucket public: a signed URL for the object, issued by an account that may read it.

  ```bash
  # Read-only: does the organization policy enforce prevention for this project?
  gcloud resource-manager org-policies describe storage.publicAccessPrevention \
    --project=PROJECT_ID --effective
  # A URL for one object, valid 15 minutes
  gcloud storage sign-url gs://BUCKET_NAME/OBJECT_PATH \
    --impersonate-service-account=SIGNER_SA_EMAIL --http-verb=GET --duration=15m
  ```

  Whoever holds the URL can read the object until it expires, while the bucket stays closed to the public: the owner of the data agrees to whom it goes, and it is handed to that client only. **Verification:** Step 5 with the new URL returns `200`.
- **mitigation** (s1): this runbook gives no command that turns public access prevention off or grants a role to `allUsers`. In words: the bucket's setting goes to `inherited` (`gcloud storage buckets update --no-public-access-prevention`) and the organization policy must not enforce the constraint for the project. **Risk:** once prevention no longer applies, every existing `allUsers` and `allAuthenticatedUsers` grant on the bucket and its objects takes effect and the data is readable by anyone on the internet. The owner of the data and the owner of the organization's security policy decide and make the change. **Duration:** as long as those owners keep the bucket public. **Verification:** Step 3 shows the setting they chose, and Step 5 without credentials returns what they intended.

### Cause D: Signed URL signature does not match the request
**Statement:** The request made with the signed URL differs from the request that was signed (HTTP method, a signed header's value, or the encoding of the object path), or the signing key is no longer active, so the signature Cloud Storage calculates does not match the one in the URL.
**Chain:**
- root: the method, a signed header's value or the resource path differs from what was signed, or the signing key was deleted or disabled
- s1: the signature Cloud Storage calculates differs from the signature in the URL
- D: 403 with `SignatureDoesNotMatch` on the signed URL (Symptom Recognition)
**Indicators:**
- root: [Step 5] the client sends another method than the one signed (a `GET` on a URL signed for `PUT`), a proxy or library changes a signed header's value (`Host`, `Content-Type`), or the object name is percent-encoded differently than when it was signed.
- s1: [Step 5] the 403 body contains `<Code>SignatureDoesNotMatch</Code>`. `ExpiredToken` (HTTP 400) is a URL past its validity period, and `AccessDenied` on a signed URL is a signing account without permission on the object: check that account with Step 2.
**Interventions:**
- **remediation** (root): make the client send exactly what was signed, or issue a new URL for the request the client really sends (its method, and only the headers it sends).

  ```bash
  gcloud storage sign-url gs://BUCKET_NAME/OBJECT_PATH \
    --impersonate-service-account=SIGNER_SA_EMAIL \
    --http-verb=GET --duration=15m
  ```

  Whoever holds the URL has the signed access until it expires, so hand it to the intended client only; with an impersonated account the longest duration is 12 hours. If the command fails because the caller may not impersonate the signing account, this runbook gives no command that grants a role: the owner of that service account decides who may sign as it. **Verification:** Step 5 against the new URL returns `200` and no `SignatureDoesNotMatch`.
- **defensive_fix** (s1): sign only the headers the client sends, keep proxies between the client and Cloud Storage from rewriting `Host` and `Content-Type`, and percent-encode object names the same way when signing and when requesting. **Verification:** a URL issued for the client's real request returns `200` through the same proxy path.

### Cause E: VPC Service Controls perimeter blocks the request
**Statement:** The Cloud Storage request crosses a VPC Service Controls perimeter that does not admit it: the caller's network, identity or project is outside the perimeter and no access level or ingress rule matches, so the request is denied although IAM allows it.
**Chain:**
- root: the request violates a VPC Service Controls perimeter (no access level or ingress rule admits the caller)
- s1: the perimeter denies the API call whatever the IAM policy says
- D: 403 `Request violates VPC Service Controls.` (Symptom Recognition)
**Indicators:**
- root: [Step 1] the 403 reads `Request violates VPC Service Controls.` (JSON `reason: vpcServiceControls`); gcloud adds a unique ID for the error.
- s1: [Step 2] the identity has the required IAM role, and the query below returns an audit record for the request with a `violationReason`.
**Interventions:**
- **remediation** (root): find the denial in the audit log of the project inside the perimeter (read-only), and take the record and the unique ID to the owner of the perimeter.

  ```bash
  gcloud logging read \
    'protoPayload.metadata.@type:"type.googleapis.com/google.cloud.audit.VpcServiceControlAuditMetadata" AND protoPayload.serviceName="storage.googleapis.com"' \
    --project=PERIMETER_PROJECT_ID --freshness=1d --limit=20 \
    --format="value(timestamp, protoPayload.authenticationInfo.principalEmail, protoPayload.metadata.violationReason, protoPayload.metadata.vpcServiceControlsUniqueId)"
  ```

  The change, in words: an access level or an ingress rule on the perimeter that admits this caller, or the caller's project placed inside the perimeter. Any of them widens who can reach every service the perimeter protects, not only this bucket. The owner of the organization's VPC Service Controls policy decides and makes the change. This runbook gives no command that changes a perimeter, an access level or an ingress rule. **Verification:** Step 1 returns the object's metadata, and the query shows no new record for the caller.

### Cause Z: Unidentified
**Statement:** The 403 is not explained by a missing IAM role, uniform bucket-level access, public access prevention, a signed-URL signature or a VPC Service Controls perimeter after the diagnostic steps; the root cause is not yet identified.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the storage/security SME.

  ```bash
  {
    gcloud auth list
    gcloud storage buckets describe gs://BUCKET_NAME \
      --format="default(uniform_bucket_level_access, public_access_prevention)"
    gcloud storage buckets get-iam-policy gs://BUCKET_NAME --format=json
    gcloud storage objects describe gs://BUCKET_NAME/OBJECT_PATH 2>&1
    # Deny policies attached to the project (needs roles/iam.denyReviewer)
    gcloud iam policies list \
      --attachment-point=cloudresourcemanager.googleapis.com/projects/PROJECT_ID \
      --kind=denypolicies 2>&1
  } > gcs_403_snapshot.txt
  ```

  A 403 for an identity that holds the role can also come from an IAM deny policy (on the project, a folder or the organization) or from bucket IP filtering: name both in the escalation. **Risk:** none (read-only capture). **Duration:** n/a. **Verification:** `gcs_403_snapshot.txt` contains the active identity, bucket access config, IAM policy, the 403 message and the project's deny policies; attach it to the escalation.

## Prevention

- Manage access exclusively through IAM with uniform bucket-level access enabled; treat legacy ACLs as deprecated and migrate any ACL-only grants to IAM bindings.
- Grant least-privilege predefined roles (`roles/storage.objectViewer` / `objectAdmin`) to workload service accounts, not broad `roles/storage.admin` or project-wide owner.
- Keep `public_access_prevention` enforced and serve external/anonymous access via short-lived signed URLs rather than `allUsers` grants.
- Generate signed URLs with the minimum adequate `--duration`, sign via `iam.serviceAccountTokenCreator` impersonation (no exported keys), and include only headers the client will actually send.
- For VPC Service Controls, keep access levels and ingress/egress rules in Terraform, enable VPC-SC audit logging, and route the 403 unique identifier to the perimeter's owner.

## Sources

- [Troubleshooting](https://docs.cloud.google.com/storage/docs/troubleshooting) — primary 403 troubleshooting page: exact error strings (`does not have storage.objects.get access`, `Anonymous caller`, `403 Forbidden`), IAM permission/identity checks, IAM deny policies and bucket IP filtering.
- [Uniform bucket level access](https://docs.cloud.google.com/storage/docs/uniform-bucket-level-access) — UBLA disables ACLs; ACL get/set returns 400 and only IAM grants access when enabled.
- [Using uniform bucket level access](https://docs.cloud.google.com/storage/docs/using-uniform-bucket-level-access) — exact `gcloud storage buckets describe --format="default(uniform_bucket_level_access)"` check and enable/disable update commands.
- [Lists](https://docs.cloud.google.com/storage/docs/access-control/lists) — legacy ACL model and its interaction with IAM/UBLA.
- [Signed urls](https://docs.cloud.google.com/storage/docs/access-control/signed-urls) — signed URL structure, `X-Goog-Expires`, and `SignatureDoesNotMatch` from mismatched canonical requests (e.g. spaces after header colons).
- [Public access prevention](https://docs.cloud.google.com/storage/docs/public-access-prevention) — behaviour when enforced (401 or 403, existing public grants overridden), inheritance from `storage.publicAccessPrevention`, what takes effect when it is disabled.
- [HTTP status and error codes for the XML API](https://docs.cloud.google.com/storage/docs/xml-api/reference-status) — `ExpiredToken` under 400, `AccessDenied` and `SignatureDoesNotMatch` under 403.
- [gcloud storage sign-url](https://docs.cloud.google.com/sdk/gcloud/reference/storage/sign-url) — `--impersonate-service-account`, `--http-verb`, `--duration` and its 12-hour limit.
- [Troubleshooting](https://docs.cloud.google.com/vpc-service-controls/docs/troubleshooting) — 403 `Request is prohibited by organization's policy` with `vpcServiceControlsUniqueIdentifier`; using the UID to find audit-log violations.
- [Retrieve troubleshoot errors](https://docs.cloud.google.com/vpc-service-controls/docs/retrieve-troubleshoot-errors) — retrieving VPC-SC violation details (`VpcServiceControlAuditMetadata`) from Cloud Audit Logs.
