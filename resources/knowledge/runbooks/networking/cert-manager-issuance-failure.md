---
id: cert-manager-issuance-failure
title: "cert-manager Certificate Issuance Failure"
domain: networking
service: cert-manager
symptom_class:
  - auth_failure
  - timeout
severity: high
scope: global
version: "2.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags:
  - cert-manager
  - acme
  - lets-encrypt
  - tls
  - http-01
  - dns-01
  - rate-limit
  - clusterissuer
  - challenge
difficulty: intermediate
---

# cert-manager Certificate Issuance Failure

## Symptom Recognition

- `kubectl get certificate -n <ns>` shows `READY=False` for one or more Certificate resources; `kubectl describe certificate <name>` lists a Condition with `Status: False` and a Message such as `Issuing certificate as Secret does not exist`, `Waiting on certificate issuance from order <name>: "pending"`, or `The certificate request has failed to complete and will be retried`.
- The dependent workload serves an expired or stale certificate, or the ingress controller's default certificate — the application has not been changed, only the certificate failed to renew.
- A child `CertificateRequest`, `Order`, or `Challenge` resource exists with `status.state` of `pending`, `errored`, `invalid`, or `expired`; `kubectl describe challenge <name>` carries a `Reason` such as `Waiting for HTTP-01 challenge propagation: failed to perform self check GET request`, `Waiting for DNS-01 challenge propagation: NS <ns> returned REFUSED for _acme-challenge.<domain>`, or an ACME error URN.
- cert-manager controller log (`kubectl logs -n cert-manager deploy/cert-manager`) emits ACME-protocol error strings: `429 urn:ietf:params:acme:error:rateLimited` with a detail such as `too many certificates (50) already issued for "<registered-domain>" in the last 168h0m0s, retry after <time>` or `too many failed authorizations (5) for "<domain>" in the last 1h0m0s, retry after <time>`, `403 urn:ietf:params:acme:error:unauthorized: <address>: Invalid response from http://<domain>/.well-known/acme-challenge/<token>: <status>`, `context deadline exceeded`, `propagation check failed: NS <ns> returned REFUSED`, or `Failed to update ACME account: 400 urn:ietf:params:acme:error:invalidEmail`.
- `kubectl get clusterissuer` (or `kubectl get issuer -n <ns>`) shows `READY=False`; describe output reports `Failed to register ACME account`, `Failed to verify ACME account` or `Failed to update ACME account` (reasons `ErrRegisterACMEAccount`, `ErrVerifyACMEAccount`, `ErrUpdateACMEAccount`).
- `kubectl get pods -n cert-manager` shows the `cert-manager` controller, `cert-manager-webhook`, or `cert-manager-cainjector` pod in `CrashLoopBackOff`, `OOMKilled`, or `0/1 Running` with not-ready status; `kubectl apply` of a Certificate manifest fails with `failed calling webhook "webhook.cert-manager.io": ... connection refused` or `... context deadline exceeded`.
- ACME responses carry a 4xx status and a `urn:ietf:params:acme:error:*` URN; a rate-limit refusal is `429` with a `Retry-After` header and the words `retry after <time>`. A `503 Service Unavailable` with `Retry-After` means too many requests per second from one IP address, not an issuance limit.

## Applicability

- cert-manager v1 installed in the `cert-manager` namespace (the log strings, flags and Helm values quoted here were read at v1.17.0 only; on another release a string may differ, so match on its key words), using ACME `Issuer` or `ClusterIssuer` resources backed by Let's Encrypt (production `https://acme-v02.api.letsencrypt.org/directory` or staging `https://acme-staging-v02.api.letsencrypt.org/directory`).
- `kubectl` configured with read access to `Certificate`, `CertificateRequest`, `Order`, `Challenge`, `Issuer`, `ClusterIssuer`, `Secret`, and `Pod` resources cluster-wide; write access in the affected workload namespace and in `cert-manager`.
- `cmctl` (cert-manager CLI) on the operator's host, matching the controller minor version.
- For HTTP-01 diagnosis: external reachability of the cluster on TCP/80 from the public internet, and `dig`, `curl`, or equivalent.
- For DNS-01 diagnosis: read access to the DNS-provider secret (`Secret` referenced by `solvers[].dns01.<provider>.<credentialField>`), credentials or console access to the DNS provider for record verification, and `dig +short TXT _acme-challenge.<domain> @<resolver>`.
- For webhook diagnosis: ability to `kubectl exec` into the `cert-manager-webhook` pod and (in private clusters) inspect node-to-API-server firewall rules on the webhook port.

## Diagnostic Steps

### Step 1: Determine which Certificate is failing and which Condition message is set

```bash
kubectl get certificate -A -o wide
kubectl describe certificate -n <ns> <cert-name>
cmctl status certificate -n <ns> <cert-name>
```

Expected output: `READY=True` with a non-empty `Not After` date for a healthy certificate. A failing Certificate prints `Ready: False` with a Condition `Reason` (`Issuing`, `Failed`, or `DoesNotExist`) and a Message that names the next resource in the chain. `cmctl status certificate` prints the full chain (Certificate → CertificateRequest → Order → Challenge) in one view; record the exact Message string verbatim — it selects the Cause below.

### Step 2: Walk the issuance chain to the failing child resource

```bash
kubectl get certificaterequest -n <ns> --sort-by=.metadata.creationTimestamp
kubectl describe certificaterequest -n <ns> <cr-name>
kubectl get order -n <ns>
kubectl describe order -n <ns> <order-name>
kubectl get challenge -n <ns>
kubectl describe challenge -n <ns> <challenge-name>
```

Expected output: each parent resource references its child by name. The terminal child carries the operative error in its `status.reason` / `status.state` (Challenge: `pending`, `valid`, `invalid`, `expired`; Order: `pending`, `ready`, `processing`, `valid`, `invalid`, `errored`; CertificateRequest: a Condition with `Reason: Failed` and `Message` containing the ACME error URN). When no Challenge exists, the failure is at the Order layer (rate-limit, invalid email, account registration); when a Challenge exists in `invalid` state, the failure is at the validation layer (HTTP-01 self-check, DNS-01 propagation).

### Step 3: Grep cert-manager controller logs for the ACME error string

```bash
kubectl logs -n cert-manager -l app.kubernetes.io/name=cert-manager --tail=400 \
  | grep -iE "error|rateLimited|urn:ietf:params:acme|propagation|self check|failed|invalidEmail|unauthorized"
kubectl logs -n cert-manager -l app.kubernetes.io/name=cert-manager --since=1h --tail=-1 \
  | grep -E "<cert-name>|<order-name>|<challenge-name>"
```

Expected output: steady-state logs print `Found relevant CertificateRequest resource for Certificate` and `Issuing certificate as Secret does not exist` (one-time, during initial issuance) without `error`. A failing reconcile prints one of the canonical ACME strings — `429 urn:ietf:params:acme:error:rateLimited`, `urn:ietf:params:acme:error:invalidEmail`, `urn:ietf:params:acme:error:unauthorized`, `urn:ietf:params:acme:error:dns`, `failed to perform self check GET request`, or `context deadline exceeded` — each maps directly to one Cause below.

### Step 4: Verify Issuer / ClusterIssuer is Ready and the ACME account is registered

```bash
kubectl get clusterissuer -o wide
kubectl get issuer -A -o wide
kubectl describe clusterissuer <issuer-name>
kubectl get clusterissuer <issuer-name> -o jsonpath='{.spec.acme.server}{"\n"}{.status.acme.uri}{"\n"}'
kubectl get secret -n cert-manager <privateKeySecretRef-name> -o jsonpath='{.metadata.name}{"\t"}{.metadata.creationTimestamp}{"\n"}'
```

Expected output: `READY=True`; `status.acme.uri` is a non-empty URL such as `https://acme-v02.api.letsencrypt.org/acme/acct/<id>`; the private-key Secret exists in the `cert-manager` namespace (for `ClusterIssuer`) or in the issuer's namespace (for `Issuer`). A Ready=False issuer with Message `Failed to register ACME account: 400 urn:ietf:params:acme:error:invalidEmail` or `Failed to verify ACME account` blocks every Certificate that references it.

### Step 5: Diagnose HTTP-01 self-check failure

```bash
# Solver resources cert-manager creates during HTTP-01 validation:
kubectl get pods,svc,ingress -n <ns> -l acme.cert-manager.io/http01-solver=true
kubectl get ingress -n <ns> -l acme.cert-manager.io/http01-solver=true \
  -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.spec.ingressClassName}{"\t"}{.status.loadBalancer.ingress[*].ip}{"\n"}{end}'

# Solver Ingress class vs cluster ingress controller:
kubectl get ingressclass
kubectl get clusterissuer <issuer-name> -o jsonpath='{.spec.acme.solvers}' | jq .

# Reach the challenge URL exactly as the ACME server would, from the public internet:
TOKEN=$(kubectl get challenge -n <ns> <challenge-name> -o jsonpath='{.spec.token}')
curl -v -H "Host: <domain>" "http://<domain>/.well-known/acme-challenge/${TOKEN}"
curl -sI "http://<domain>/.well-known/acme-challenge/test" | head -3
dig +short A <domain>
```

Expected output: solver Pod is `Running`, solver Service has endpoints, solver Ingress is admitted with an `ADDRESS` and an `ingressClassName` that matches one of the cluster's `IngressClass` resources. The `curl` GET returns `HTTP/1.1 200 OK` and a body equal to the challenge key authorization. `connection refused` or a timeout with the right IP from `dig` points at Cause B; a `404 Not Found` at Cause C; an IP from `dig` that is not the cluster's external load balancer at Cause D. A redirect alone is not a failure: Let's Encrypt follows up to 10 redirects, to `http:` or `https:`.

### Step 6: Diagnose DNS-01 challenge propagation and provider credentials

```bash
# What TXT does cert-manager think it published?
kubectl get challenge -n <ns> <challenge-name> -o jsonpath='{.spec.token}{"\n"}{.status.presented}{"\n"}{.status.reason}{"\n"}'

# What does authoritative DNS actually answer right now?
dig +short TXT _acme-challenge.<domain>
dig +short TXT _acme-challenge.<domain> @8.8.8.8
dig +short TXT _acme-challenge.<domain> @1.1.1.1
dig +trace TXT _acme-challenge.<domain> | tail -20

# DNS-provider credential and zone configuration:
kubectl get clusterissuer <issuer-name> -o jsonpath='{.spec.acme.solvers}' | jq '.[] | select(.dns01)'
kubectl get secret -n cert-manager <dns-provider-secret> -o jsonpath='{.data}' | jq 'keys'

# Provider-specific zone sanity (Route53 example):
aws route53 list-hosted-zones --query "HostedZones[?Name=='<domain>.']"
aws route53 list-resource-record-sets --hosted-zone-id <zone-id> \
  --query "ResourceRecordSets[?Name=='_acme-challenge.<domain>.']"
```

Expected output: `status.presented=true` indicates cert-manager successfully called the DNS provider API; `dig` returns the same TXT value from multiple public resolvers within the propagation-check timeout. An empty `dig` answer with `status.reason: NS <ns> returned REFUSED` or `propagation check failed` indicates the record was never created or the cluster's recursive nameservers cannot see it. A `403 AccessDenied`, `401 Unauthorized`, or provider-specific permission error in controller logs indicates wrong credentials or missing IAM permissions.

### Step 7: Check Let's Encrypt rate-limit headroom

```bash
kubectl logs -n cert-manager -l app.kubernetes.io/name=cert-manager --since=24h --tail=-1 \
  | grep -iE "rateLimited|too many certificates|too many failed authorizations|503 Service Unavailable|Retry-After"
kubectl get order -A -o jsonpath='{range .items[*]}{.metadata.namespace}{"\t"}{.metadata.name}{"\t"}{.status.state}{"\t"}{.status.reason}{"\n"}{end}' \
  | grep -E "errored|invalid"

# Independent ledger of recent issuance for this domain (Certificate Transparency):
curl -s "https://crt.sh/?q=<domain>&output=json" | jq '[.[] | select(.entry_timestamp > "'$(date -d '7 days ago' -Iseconds)'")] | length'
```

Expected output: no `rateLimited` lines in the last 24 hours; CT-log query returns a number well below 50 (the per-registered-domain weekly cap) and below 5 for any duplicate identifier set. The crt.sh count is only an indication; the figure that counts, and the time to retry, are in the refusal itself. A `rateLimited` error whose detail contains `too many certificates (` indicates Cause F; one that contains `too many failed authorizations (` indicates Cause G. Both end in `retry after <date and time> UTC`.

### Step 8: Inspect cert-manager controller, webhook, and cainjector health

```bash
kubectl get pods -n cert-manager -o wide
kubectl get deploy -n cert-manager
kubectl logs -n cert-manager -l app.kubernetes.io/component=controller --tail=100
kubectl logs -n cert-manager -l app.kubernetes.io/component=webhook --tail=100
kubectl logs -n cert-manager -l app.kubernetes.io/component=cainjector --tail=100
kubectl get endpoints -n cert-manager cert-manager-webhook
kubectl describe deploy -n cert-manager cert-manager | sed -n '/Containers:/,/Conditions:/p'
```

Expected output: all three Deployments report `READY n/n` matching desired; pods have status `Running` with `RESTARTS=0` (or stable, non-growing); `kubectl get endpoints cert-manager-webhook` lists at least one `<ip>:<port>` pair. A CrashLoopBackOff, `OOMKilled`, missing endpoints, or `failed calling webhook "webhook.cert-manager.io": ... connection refused` / `... i/o timeout` / `x509: certificate signed by unknown authority` during `kubectl apply` indicates Cause H.

### Step 9: Verify the produced TLS Secret and certificate chain

```bash
SECRET_NAME=$(kubectl get certificate -n <ns> <cert-name> -o jsonpath='{.spec.secretName}')
kubectl get secret -n <ns> "$SECRET_NAME"
kubectl get secret -n <ns> "$SECRET_NAME" -o jsonpath='{.data.tls\.crt}' \
  | base64 -d | openssl x509 -noout -subject -issuer -dates -ext subjectAltName
echo | openssl s_client -connect <domain>:443 -servername <domain> 2>/dev/null \
  | openssl x509 -noout -subject -issuer -dates
```

Expected output: the Secret exists with non-empty `tls.crt` / `tls.key`; `openssl x509` prints the expected `subject`, an issuer with `O = Let's Encrypt` and the name of a current intermediate, a `notAfter` in the future, and a `subjectAltName` that contains every `spec.dnsNames` entry from the Certificate. A missing Secret, an issuer whose name begins with `(STAGING)` when production was intended, or an SAN list that doesn't include the requested name confirms the issuance never completed against the intended ACME server.

## Causes

### Cause A: ACME account registration failed (contact email rejected)

**Statement:** The `(Cluster)Issuer` cannot register or update its ACME account with Let's Encrypt because the server rejects the contact address in `spec.acme.email` (malformed, or on a domain the server forbids such as `example.com`).

**Chain:**
- root: The configured `spec.acme.email` is malformed or on a forbidden domain, so the ACME server rejects the account request.
- s1: The server returns `400 urn:ietf:params:acme:error:invalidEmail` (`invalidContact` on newer servers); the Issuer is `Ready=False` with reason `ErrRegisterACMEAccount` or `ErrUpdateACMEAccount`.
- s2: While the issuer is not Ready, cert-manager creates no Order for a Certificate that references it.
- D: Every dependent Certificate stays `Ready=False` with no Order (Symptom Recognition).

**Indicators:**
- root: [Step 4] `kubectl describe clusterissuer` shows `Ready: False` and a Message containing `urn:ietf:params:acme:error:invalidEmail` or `invalidContact`
- s1: [Step 3] controller logs contain `Failed to register ACME account` or `Failed to update ACME account`
- s2: [Step 4] `status.acme.uri` is empty when the account was never registered

**Interventions:**
- **remediation** (root): Set a contact address the ACME server accepts: a real mailbox on a domain you own. The first command shows the address set now and the issuer's message; the merge patch changes only `spec.acme.email`, and cert-manager then retries the registration by itself. For a namespaced Issuer use `issuer -n <ns>`.

  ```bash
  kubectl get clusterissuer <issuer-name> -o jsonpath='{.spec.acme.email}{"\n"}{.status.conditions[*].message}{"\n"}'
  kubectl patch clusterissuer <issuer-name> --type merge -p \
    '{"spec":{"acme":{"email":"<team-mailbox>@<your-domain>"}}}'
  ```

  Do not delete the account-key Secret (`privateKeySecretRef`) to force a new registration: it is the account's identity, and once it is lost the certificates issued with that account can no longer be revoked. Do not point a shared issuer at the staging server either: every Certificate renewed through it would get an untrusted chain. **Undo:** the same patch with the address read before. **Verification:** `kubectl get clusterissuer <issuer-name>` reports `READY=True`; `kubectl get clusterissuer <issuer-name> -o jsonpath='{.status.acme.uri}'` prints a non-empty URL; a waiting Certificate then gets an Order.

### Cause B: HTTP-01 self-check fails — solver endpoint unreachable from the public internet

**Statement:** The challenge URL `http://<domain>/.well-known/acme-challenge/<token>` cannot be reached although DNS points at the cluster: TCP/80 is blocked on the way to the ingress, so neither cert-manager's self check nor Let's Encrypt gets an answer.

**Chain:**
- root: TCP/80 to the ingress is blocked (ISP, firewall, security group, or a load balancer with no port-80 listener) while the public A record is correct.
- s1: cert-manager's in-cluster self check GET against the challenge URL never returns a 200 with the key authorization.
- s2: The Challenge stays `pending` with `Waiting for HTTP-01 challenge propagation`.
- D: Validation never completes, so the Certificate stays `Ready=False` (Symptom Recognition).

**Indicators:**
- s1: [Step 3] controller log contains `failed to perform self check GET request`
- s2: [Step 2] Challenge `status.reason` contains `Waiting for HTTP-01 challenge propagation`
- root: [Step 5] `curl -v http://<domain>/.well-known/acme-challenge/<token>` ends in `connection refused` or a timeout (not a 404)
- root: [Step 5] `dig +short A <domain>` returns the cluster's ingress external IP

**Interventions:**
- **remediation** (root): Find the layer that drops TCP/80, have it opened, then re-issue. These commands only read; `ingress-nginx` and the AWS call are examples (port 80 is open where a `tcp` rule's range contains 80 or the protocol is `-1`):

  ```bash
  kubectl get svc -n ingress-nginx ingress-nginx-controller -o jsonpath='{.status.loadBalancer.ingress[0]}{"\n"}{.spec.ports[*].port}{"\n"}'
  dig +short A <domain>
  aws ec2 describe-security-groups --group-ids <ingress-sg> --query "SecurityGroups[].IpPermissions"
  ```

  Allowing inbound TCP/80 from the internet (security group, network ACL, cloud or host firewall, load-balancer listener) changes who can reach the cluster: the network's owner decides and makes it. This runbook gives no command that opens a port. HTTP-01 is validated on port 80 only. Afterwards run `cmctl renew -n <ns> <cert-name>` once.

  **Verification:** `curl -v http://<domain>/.well-known/acme-challenge/test` reaches the ingress (200/404 with `server: nginx`, not refused/timeout); a fresh Challenge moves `pending`→`valid` within 2 minutes.
- **mitigation** (s2): Have cert-manager put a temporary self-signed certificate in the Secret while the real one is pending. It acts only when the Secret does not exist yet or holds no valid certificate and key; a valid one is left alone. Undo: the same command with `cert-manager.io/issue-temporary-certificate-`.

  ```bash
  kubectl annotate certificate -n <ns> <cert-name> cert-manager.io/issue-temporary-certificate="true" --overwrite
  ```

  **Risk:** Clients temporarily see a self-signed chain until production issuance lands. **Duration:** Until reachability is restored. **Verification:** after the fix, `cmctl renew` lands a production chain.

### Cause C: HTTP-01 solver Ingress uses the wrong ingress class

**Statement:** The HTTP-01 solver Ingress is admitted with an `ingressClassName` that no controller in the cluster claims, so the temporary `/.well-known/acme-challenge/<token>` path never gets served and the self check (and Let's Encrypt) receive a `404 Not Found`.

**Chain:**
- root: The HTTP-01 solver omits `ingressClassName` or names a class that no ingress controller claims, so no controller picks up the solver Ingress.
- s1: Requests to `/.well-known/acme-challenge/<token>` fall through to the cluster's default backend, which returns `404 Not Found`.
- s2: cert-manager's self check fails with `wrong status code '404', expected '200'` and the Challenge stays `pending`.
- D: Validation never completes, so the Certificate stays `Ready=False` (Symptom Recognition).

**Indicators:**
- root: [Step 5] solver Ingress is present (`acme.cert-manager.io/http01-solver=true`) but its `ingressClassName` is empty or names an IngressClass that does not exist in `kubectl get ingressclass`
- s1: [Step 5] `curl -v http://<domain>/.well-known/acme-challenge/<token>` returns `HTTP/1.1 404 Not Found` from the cluster ingress controller
- s2: [Step 2] Challenge `status.reason` contains `wrong status code '404', expected '200'`

**Interventions:**
- **remediation** (root): Set the solver's `ingressClassName` to a class that a controller in the cluster serves, then re-issue. The first two commands only read: the classes that exist, and the issuer's solvers in order with their HTTP-01 settings. Replace `<i>` with the position (counted from 0) of the solver to change and `<class>` with a name from the first list.

  ```bash
  kubectl get ingressclass -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.spec.controller}{"\n"}{end}'
  kubectl get clusterissuer <issuer-name> -o jsonpath='{range .spec.acme.solvers[*]}{.http01.ingress}{"\n"}{end}'
  kubectl patch clusterissuer <issuer-name> --type=json \
    -p='[{"op":"add","path":"/spec/acme/solvers/<i>/http01/ingress/ingressClassName","value":"<class>"}]'
  cmctl renew -n <ns> <cert-name>
  ```

  `add` sets the field whether or not it exists. If the listing shows the older `class` field, change that field instead. **Risk:** a ClusterIssuer is shared: every Certificate that uses this solver gets the new class at its next challenge, and a wrong class breaks them all; the issuer's owner decides. **Undo:** the same patch with the value read before, or `"op":"remove"` on the path if there was none. **Verification:** Newly created solver Ingresses show `kubectl get ingress -n <ns> -l acme.cert-manager.io/http01-solver=true -o wide` with a non-empty `ADDRESS` and the corrected class; the curl from Step 5 returns 200; the Challenge moves to `valid`.

### Cause D: DNS A/CNAME records point away from the cluster (CDN, proxy, or stale record)

**Statement:** The domain's public A or CNAME records resolve to an address that is not the cluster's ingress load balancer — typically a CDN edge or a previous environment — so HTTP-01 validation reaches that intermediate instead of the cluster and never sees the challenge token.

**Chain:**
- root: Public A/CNAME records resolve to a CDN edge (proxy mode) or a pre-migration IP, not the cluster ingress load balancer.
- s1: Let's Encrypt connects to that intermediate, which terminates the connection and serves its own 404/503 — the challenge token is never reached.
- s2: The Challenge ends `invalid` with `403 urn:ietf:params:acme:error:unauthorized` and `Invalid response from http://<domain>/.well-known/acme-challenge/<token>` (in-cluster self check may still pass, masking the public failure).
- D: Validation fails, so the Certificate stays `Ready=False` (Symptom Recognition).

**Indicators:**
- s2: [Step 2] the `invalid` Challenge's reason, or [Step 3] the controller log, contains `Invalid response from http://<domain>/.well-known/acme-challenge/<token>`
- root: [Step 5] `dig +short A <domain>` returns an address that is not the cluster ingress external IP
- root: [Step 5] `curl -sI http://<domain>/.well-known/acme-challenge/test` returns a `server:` header that does not match the cluster's ingress controller (e.g., `server: cloudflare`, `server: AmazonS3`)

**Interventions:**
- **remediation** (root): Point the domain at the cluster ingress (or set the CDN edge to DNS-only mode), confirm propagation, then renew.

  ```bash
  # 1) Point the domain at the cluster ingress, or set the CDN edge to DNS-only mode
  #    (Cloudflare: orange cloud → grey; Route53 alias: target the cluster NLB/ALB hostname).

  # 2) Confirm propagation, then renew.
  dig +short A <domain> @1.1.1.1
  dig +short A <domain> @8.8.8.8
  cmctl renew -n <ns> <cert-name>
  ```

  **Verification:** `dig +short A <domain> @8.8.8.8` returns the cluster ingress IP; `curl -sI http://<domain>/.well-known/acme-challenge/test` returns the cluster ingress `server:` header; a fresh Challenge reaches `valid` within 2 minutes.
- **mitigation** (root): Switch the Certificate to a DNS-01 solver to remove the dependency on public HTTP reachability.

  ```bash
  kubectl get certificate -n <ns> <cert-name> -o jsonpath='{.spec.issuerRef}{"\n"}'
  kubectl patch certificate -n <ns> <cert-name> --type merge -p \
    '{"spec":{"issuerRef":{"name":"<dns01-clusterissuer>","kind":"ClusterIssuer"}}}'
  ```

  **Risk:** Requires an existing, Ready issuer with a DNS-01 solver for this zone; the change starts a new issuance at once. **Undo:** the same patch with the `issuerRef` read before. **Duration:** Until DNS routing is corrected; consider keeping DNS-01 long-term. **Verification:** the DNS-01 Challenge reaches `valid` and the Certificate becomes `Ready=True` independent of the misrouted A record.

### Cause E: DNS-01 challenge fails — provider credentials, zone, or propagation

**Statement:** cert-manager could not create the `_acme-challenge.<domain>` TXT record (auth or zone-id failure), or created it but it is not visible to Let's Encrypt within the propagation timeout.

**Chain:**
- root: DNS-provider credentials are wrong/under-permissioned, the wrong zone is targeted, OR the record is published but not yet visible.
- s1: cert-manager fails to create the TXT record (`403 AccessDenied`), publishes to a wrong zone, OR resolvers still return NXDOMAIN/REFUSED past the timeout.
- s2: The propagation check fails — logs `propagation check failed` or `NS <ns> returned REFUSED` and the Challenge stays `pending`/`invalid`.
- D: Validation never completes, so the Certificate stays `Ready=False` (Symptom Recognition).

**Indicators:**
- s1: [Step 6] `status.presented` is `false` and `status.reason` (event `Error presenting challenge:`) carries the DNS provider's refusal
- s2: [Step 3] controller log contains `propagation check failed` or `NS <ns> returned REFUSED`
- s2: [Step 6] `dig +short TXT _acme-challenge.<domain> @8.8.8.8` is empty while the authoritative dig returns the value
- s2: [Step 6] `dig` is empty against every public resolver yet `status.presented` claims `true`

**Interventions:**
- **remediation** (root): Correct what the DNS provider refuses, then renew. Step 6 prints the DNS-01 solvers in order. More rights for the credential, or a new key, come from the owner of the DNS account, who also stores it in the Secret (from a file, never on a command line); this runbook gives no command for that. Route53 needs `route53:GetChange`, `ChangeResourceRecordSets`, `ListResourceRecordSets`, and `ListHostedZonesByName` unless `hostedZoneID` is set.

  ```bash
  # Pin the zone on solver <i> (position from 0 in Step 6), then renew.
  kubectl patch clusterissuer <issuer-name> --type=json \
    -p='[{"op":"add","path":"/spec/acme/solvers/<i>/dns01/route53/hostedZoneID","value":"<zone-id>"}]'
  cmctl renew -n <ns> <cert-name>
  ```

  **Risk:** the issuer is shared: a wrong zone stops the DNS-01 challenges of every Certificate on this solver; its owner decides. **Undo:** `"op":"remove"` on the same path. **Verification:** `dig +short TXT _acme-challenge.<domain> @8.8.8.8` returns the published value; the Challenge reaches `valid`.
- **defensive_fix** (s2): Have cert-manager check propagation through public recursive nameservers only: add `--dns01-recursive-nameservers-only` and `--dns01-recursive-nameservers=8.8.8.8:53,1.1.1.1:53` to the controller's arguments in its Helm values (`extraArgs`). **Risk:** applies to every DNS-01 challenge and restarts the controller; on split-horizon DNS every check then fails. The owner of the install decides. **Undo:** remove the flags. **Verification:** `kubectl get deploy cert-manager -n cert-manager -o jsonpath='{.spec.template.spec.containers[0].args}'` shows both flags; the Challenge reaches `valid`.

### Cause F: Let's Encrypt rate limit — Certificates per Registered Domain or Duplicate Certificate

**Statement:** Let's Encrypt rejects the new order with HTTP 429 and `urn:ietf:params:acme:error:rateLimited`: the registered domain has had 50 certificates issued within 7 days, or the exact same set of names has had 5 within 7 days.

**Chain:**
- root: A CI loop (or per-deploy Helm/Kustomize bundle) recreates the Certificate, pushing the registered domain past 50 certs/7 days or the identifier set past 5 duplicates/7 days.
- s1: The ACME new-order endpoint returns HTTP 429 with `Retry-After` and `rateLimited`, detail `too many certificates (<n>) already issued for ...`.
- s2: cert-manager retries after a growing delay (1 to 32 hours by default); orders are refused until the `retry after` time.
- D: The Certificate stays `Ready=False` (Symptom Recognition).

**Indicators:**
- s1: [Step 3] controller log contains `urn:ietf:params:acme:error:rateLimited`
- s1: [Step 3] the detail reads `too many certificates (<n>) already issued for` the registered domain or `this exact set of identifiers`
- root: [Step 7] the refusal names the limit (`for "<registered-domain>"`: 50 in 7 days; `for this exact set of identifiers`: 5 in 7 days); the crt.sh count is an indication only

**Interventions:**
- **remediation** (root): Stop the loop recreating the Certificate, wait for the 7-day window, then re-issue from production.

  ```bash
  # 1) Identify and stop what's recreating the Certificate (often a Helm/Kustomize overlay
  #    that deletes-and-recreates per deploy — pin Certificates outside the per-deploy bundle).
  kubectl get events -A --field-selector involvedObject.kind=Certificate \
    --sort-by=.lastTimestamp | tail -20

  # 2) Wait until the time after "retry after" in the error, then re-issue once. Nothing resets a limit sooner;
  #    it refills by 1 certificate per 202 minutes (registered domain) or per 34 hours (exact set of names).

  # 3) An override exists for the registered-domain limit only, and takes weeks:
  #    https://isrg.formstack.com/forms/rate_limit_adjustment_request
  ```

  **Verification:** a test Certificate against the production issuer reaches `Ready=True` without `rateLimited`.
- **mitigation** (root): Switch the Certificate to the staging issuer for non-production hostnames while the window clears. Note the issuer it has now first (the undo): `kubectl get certificate -n <ns> <cert-name> -o jsonpath='{.spec.issuerRef}'`.

  ```bash
  kubectl patch certificate -n <ns> <cert-name> --type merge -p \
    '{"spec":{"issuerRef":{"name":"<letsencrypt-staging-issuer>","kind":"ClusterIssuer"}}}'
  ```

  **Risk:** Staging produces an untrusted chain, and the new issuance replaces at once the certificate now in the Secret, even a valid one — use only on non-production hostnames. **Undo:** the same patch with the `issuerRef` noted before. **Duration:** Up to 7 days. **Verification:** the Certificate issues against staging (`Ready=True`).

### Cause G: Let's Encrypt rate limit — too many failed authorizations recently

**Statement:** Let's Encrypt is rejecting new authorization attempts because the account has exceeded 5 failed validation attempts per identifier per hour, so even a fixed configuration cannot proceed until the hourly window clears.

**Chain:**
- root: Repeated `invalid` Challenges for an identifier (an HTTP-01 or DNS-01 validation failure left unfixed) use up the per-`(account, identifier)` failed-authorization limit: 5 per hour, refilling 1 per 12 minutes.
- s1: Every new Order for that identifier on the same account is refused with `urn:ietf:params:acme:error:rateLimited`, detail `too many failed authorizations (5) for "<domain>" in the last 1h0m0s, retry after <time>`.
- s2: Even after the underlying issue is fixed, the account stays locked out of that identifier for up to an hour.
- D: The Certificate stays `Ready=False` until the hourly window clears (Symptom Recognition).

**Indicators:**
- s1: [Step 3] controller log contains `too many failed authorizations (`
- root: [Step 2] the latest attempt's Challenge or Order for that name is `invalid` with the validation failure as its reason; earlier failed attempts need not still be listed

**Interventions:**
- **remediation** (root): Fix the validation failure first, then wait for the time Let's Encrypt names and renew once.

  ```bash
  # 1) The refusal ends in "retry after <time>" (the log search of Step 7 prints it).
  # 2) See when the last validations failed:
  kubectl get challenge -A --sort-by=.metadata.creationTimestamp | grep invalid | tail -5
  # 3) After that time, and only with the validation failure fixed:
  cmctl renew -n <ns> <cert-name>
  ```

  After a failed issuance cert-manager waits by itself, 1 hour and then longer up to 32 hours, before the next attempt; what uses up the limit is renewing by hand before the time given. **Verification:** After that time, with the cause fixed, the next Order's Challenge becomes `valid`; the controller log has no new `too many failed authorizations`.
- **loop_break** (s2): Switch to the staging server so the underlying fix can be validated against a fresh authorization counter without re-tripping production. Note the current issuer first (the undo): `kubectl get certificate -n <ns> <cert-name> -o jsonpath='{.spec.issuerRef}'`.

  ```bash
  kubectl patch certificate -n <ns> <cert-name> --type merge -p \
    '{"spec":{"issuerRef":{"name":"<letsencrypt-staging-issuer>","kind":"ClusterIssuer"}}}'
  ```

  **Risk:** Staging certs are untrusted and replace at once the certificate now in the Secret, even a valid one; keep the swap until 1 hour after the last failed validation. **Undo:** the same patch with the `issuerRef` noted before. **Duration:** 1-2 hours until the failed-authorization counter refills. **Verification:** the fix validates green against staging; after the hour, flipping back to production yields a `valid` Challenge without re-tripping the limit.

### Cause H: cert-manager controller, webhook, or cainjector pod is unhealthy

**Statement:** A cert-manager control-plane component (`cert-manager`, `cert-manager-webhook`, or `cert-manager-cainjector`) is unhealthy, halting reconciliation cluster-wide or rejecting every cert-manager CRD apply.

**Chain:**
- root: A control-plane pod fails (evicted, OOMKilled, crash loop), or a firewall blocks the API server's way to the webhook port.
- s1: A down controller silently halts reconciliation; a down/unreachable webhook fails every CRD apply (`failed calling webhook "webhook.cert-manager.io"`, `x509: certificate signed by unknown authority`).
- s2: Issuance stops cluster-wide, or no new Certificate manifests can be admitted.
- D: Certificates fail to issue or renew (Symptom Recognition).

**Indicators:**
- root: [Step 8] `kubectl get pods -n cert-manager` shows a cert-manager Pod `CrashLoopBackOff`/`Pending`/`OOMKilled`/not Ready
- s1: [Step 8] `kubectl get endpoints -n cert-manager cert-manager-webhook` returns no `<ip>:<port>` pair
- s1: [Step 8] `kubectl apply` of a Certificate returns `failed calling webhook "webhook.cert-manager.io"` or `x509: certificate signed by unknown authority`

**Interventions:**
- **remediation** (root): Restore the failed component. This command only reads: why the pod last stopped.

  ```bash
  kubectl describe pod -n cert-manager <failing-pod> | sed -n '/Last State/,/Ready:/p;/^Events/,$p'
  ```

  If the pod was `OOMKilled`, raise its memory limit in the Helm values cert-manager is installed from. If the webhook has endpoints and the API server still gets `i/o timeout` or `context deadline exceeded`, the control plane cannot reach the webhook port (`webhook.securePort`, default 10250). Allowing that traffic or moving the webhook to the host network (`webhook.hostNetwork=true` with `webhook.securePort=10260`) changes who can reach what: the cluster's network owner decides and makes it; this runbook gives no command for it. For a crash loop, the pod's log (Step 8) names the reason. For the `x509` error, `cmctl check api` says whether the webhook's CA bundle is injected (cainjector does that).

  **Verification:** all three Deployments are ready and restarts have stopped; webhook endpoints are ready; a test `kubectl apply` succeeds and the Certificate reaches `Ready=True`.
- **mitigation** (root): Scale up the webhook and controller to ride out a single pod failure. It helps only where pods can start; `kubectl get deploy -n cert-manager` shows the counts now (the undo).

  ```bash
  kubectl scale deploy -n cert-manager cert-manager-webhook --replicas=2
  kubectl scale deploy -n cert-manager cert-manager --replicas=2
  kubectl rollout status -n cert-manager deploy/cert-manager-webhook
  ```

  **Risk:** Generally safe (leader election), but on resource-tight clusters new pods may sit Pending. **Duration:** Hours, until the persistent fix lands. **Verification:** webhook endpoints become ready and CRD applies succeed.

### Cause I: ClusterIssuer/Issuer points at the wrong ACME server or solver scope is too narrow

**Statement:** The issuer references the wrong ACME server (staging where production trust is required, or vice versa), or its `solvers[].selector` excludes the failing Certificate's dnsName/namespace, so no solver matches and issuance stalls.

**Chain:**
- root: The issuer's `spec.acme.server` targets the wrong environment, OR its `solvers[].selector` excludes the failing Certificate's namespace/dnsNames.
- s1: With no matching solver, the Certificate stays `Ready: False` with `no configured challenge solvers can be used`; with the wrong server, issuance succeeds against the wrong (untrusted) endpoint.
- s2: Either no Challenge is created for the Certificate, or it serves a certificate whose issuer name begins with `(STAGING)` and clients hit `x509: certificate signed by unknown authority`.
- D: The Certificate is operationally broken even when it looks "fine" at the resource level (Symptom Recognition).

**Indicators:**
- root: [Step 4] `spec.acme.server` does not match the intended environment
- s1: [Step 2] CertificateRequest / Order condition contains `no configured challenge solvers can be used`
- s2: [Step 9] `openssl x509 ... -issuer` prints a name beginning with `(STAGING)` when production was intended

**Interventions:**
- **remediation** (root): Correct the issuer's server or solver selector, then re-issue. Read first the server and account-key Secret in use and the Certificates that depend on the issuer.

  ```bash
  kubectl get clusterissuer <issuer-name> -o jsonpath='{.spec.acme.server}{"\n"}{.spec.acme.privateKeySecretRef.name}{"\n"}'
  kubectl get certificate -A -o jsonpath='{range .items[?(@.spec.issuerRef.name=="<issuer-name>")]}{.metadata.namespace}/{.metadata.name}{"\n"}{end}'
  # Wrong server (only these two fields change):
  kubectl patch clusterissuer <issuer-name> --type merge -p \
    '{"spec":{"acme":{"server":"https://acme-v02.api.letsencrypt.org/directory","privateKeySecretRef":{"name":"letsencrypt-prod-account-key"}}}}'
  # Selector too narrow: widen it in place.
  kubectl edit clusterissuer <issuer-name>
  cmctl renew -n <ns> <cert-name>
  ```

  **Risk:** every Certificate listed is issued from the new server at its next renewal; the issuer's owner decides. **Undo:** the same patch with the old values. **Verification:** the issuer is `READY=True`; a renewed Certificate's `-issuer` prints `O = Let's Encrypt` with no `(STAGING)`.
- **mitigation** (root): Survey every ClusterIssuer's server URL and readiness before patching.

  ```bash
  kubectl get clusterissuer -o custom-columns=NAME:.metadata.name,SERVER:.spec.acme.server,READY:.status.conditions[0].status
  ```

  **Risk:** Patching the server URL re-registers the ACME account on next reconcile (per-IP quota: 10 per 3 hours) — don't flip back and forth. **Duration:** Diagnostic only. **Verification:** the column output confirms the issuer's server URL before any change.

### Cause Z: Unidentified

**Statement:** The Certificate is not Ready but the gathered evidence matches none of the causes this runbook describes.

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): Capture a diagnostic snapshot (chain state, controller logs, issuer manifests) and escalate to the platform/security SME.

  ```bash
  umask 077; d=$(mktemp -d)
  kubectl logs -n cert-manager -l app.kubernetes.io/name=cert-manager --tail=2000 > "$d/cert-manager.log"
  cmctl status certificate -n <ns> <cert-name> > "$d/cmctl-status.txt"
  kubectl get certificate,certificaterequest,order,challenge -n <ns> -o yaml > "$d/chain.yaml"
  kubectl get clusterissuer,issuer -A -o yaml > "$d/issuers.yaml"
  echo "$d"
  ```

  **Risk:** Read-only; nothing in the cluster changes. The files name domains, issuers and the ACME account and hold current challenge tokens, but no private key; only you can read them. Raising the controller's log level would restart it, so this capture does not. **Duration:** one capture. **Verification:** the artefact set is packaged and an incident ticket is opened with a follow-up owner assigned; escalate to platform/security on-call or open a cert-manager issue at https://github.com/cert-manager/cert-manager/issues.

## Prevention

- Use `ClusterIssuer` (not per-namespace `Issuer`) for shared Let's Encrypt configuration so the ACME server URL, account email, and solver definitions live in one auditable place; pin the server URL and `privateKeySecretRef` in git.
- Always validate new issuer or solver configuration against `https://acme-staging-v02.api.letsencrypt.org/directory` first; only promote to production once a staging Certificate reaches `Ready=True` end-to-end. Staging's limits are far higher (for example 200 failed authorizations per identifier per hour against 5), and its accounts are separate from production's.
- Keep Certificate resources out of per-deploy Helm releases or Kustomize overlays — wrap them in a long-lived bundle so CI does not delete-and-recreate the resource on every push (the dominant trigger for the Duplicate-Certificate rate-limit).
- For DNS-01, set the controller flags `--dns01-recursive-nameservers-only --dns01-recursive-nameservers=8.8.8.8:53,1.1.1.1:53` so propagation checks see the same view Let's Encrypt does (skip on clusters that rely on split-horizon DNS for `_acme-challenge.*`).
- Scope the DNS provider's credential to the hosted zone; for Route53 the vendor's policy allows `route53:GetChange`, and `route53:ChangeResourceRecordSets` with `route53:ListResourceRecordSets` on that zone (TXT records only), plus `route53:ListHostedZonesByName` unless `hostedZoneID` is set in the solver.
- Run cert-manager with at least two `cert-manager-webhook` replicas (`replicaCount: 2` in the Helm values) on different nodes so a single eviction does not cause `failed calling webhook` errors during issuance.
- Alert on `certmanager_certificate_ready_status{condition="True"} == 0` per Certificate, sustained for 15 minutes; alert on `certmanager_certificate_expiration_timestamp_seconds - time() < 1209600` (14 days) for renewal-stall detection. Both metrics are exposed on the controller pod's `:9402/metrics`.
- Alert on `rate(certmanager_acme_client_request_count{status=~"4..|5.."}[5m]) > 0` to catch ACME-error bursts before they exhaust the failed-authorization budget.
- Pre-create production Certificates well before go-live; per-Registered-Domain rate limits are first-come-first-served, and reserving issuance early avoids competing with a launch-day burst.
- Subscribe an on-call rotation to https://letsencrypt.status.io/ and route the alerts to the same channel as cert-manager renewal failures, so provider-side incidents are immediately disambiguated from cluster-side regressions.
- Run `cmctl check api` and `cmctl status certificate` in a scheduled CI job (e.g., daily) and surface failures as a non-page warning; the cmctl output catches webhook x509 chain drift and stalled Certificates before they cause a service outage.

## Sources

- [cert-manager Troubleshooting](https://cert-manager.io/docs/troubleshooting/) — Priority 1. Diagnostic resource chain (Certificate → CertificateRequest → Order → Challenge), `kubectl describe` over controller logs, common Condition Messages including `Issuing certificate as Secret does not exist` and `Waiting on certificate issuance from order ... pending`.
- [cert-manager ACME Troubleshooting](https://cert-manager.io/docs/troubleshooting/acme/) — Priority 1. HTTP-01 self-check failures (`failed to perform self check GET request`), DNS-01 propagation/SOA issues, `cert-manager.io/issue-temporary-certificate` and `acme.cert-manager.io/http01-edit-in-place` annotations, exact ACME error URNs including `urn:ietf:params:acme:error:invalidEmail`.
- [cert-manager Webhook Troubleshooting](https://cert-manager.io/docs/troubleshooting/webhook/) — Priority 1. Webhook failure modes (`failed calling webhook ... connection refused`, `i/o timeout`, `x509: certificate signed by unknown authority`, `no endpoints available for service`), GKE/EKS private-cluster firewall requirements, cainjector failure surface.
- [cert-manager ACME Configuration](https://cert-manager.io/docs/configuration/acme/) — Priority 1. Issuer fields (`email`, `server`, `privateKeySecretRef`, `solvers`), HTTP-01 (`ingressClassName`) and DNS-01 (Route53/Cloudflare/Google/Akamai/RFC2136/Webhook) solver shapes, External Account Binding, profile selection.
- [Let's Encrypt Rate Limits](https://letsencrypt.org/docs/rate-limits/) — Priority 1. Exact thresholds: 50 certs per Registered Domain per 7 days, 5 Duplicate Certificates per 7 days, 5 Failed Validations per identifier per hour, 300 New Orders per 3 hours, 10 new accounts per IP per 3 hours; a `Retry-After` header and the words `retry after <time>` on every rate-limit error (503 only for the per-IP overall request limits); refill rates; staging environment for troubleshooting.
- [Let's Encrypt Challenge Types](https://letsencrypt.org/docs/challenge-types/) — Priority 1. HTTP-01 mechanics (port 80, `/.well-known/acme-challenge/<TOKEN>`, 10-redirect follow), DNS-01 mechanics (`_acme-challenge.<domain>` TXT, ~1h propagation), TLS-ALPN-01 surface, wildcard restriction to DNS-01.
