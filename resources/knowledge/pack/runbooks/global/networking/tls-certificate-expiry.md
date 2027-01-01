---
id: "tls-certificate-expiry"
title: "TLS Certificate Expiry Causing Service Outage"
domain: networking
service: general
symptom_class: [auth_failure, service_unavailable]
severity: critical
scope: global
version: "2.0.2"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [tls, ssl, certificates, x509, expiry, openssl, certbot, cert-manager, acme, lets-encrypt]
difficulty: intermediate
---

## Symptom Recognition

- `curl: (60) SSL certificate problem: certificate has expired` on any HTTPS endpoint
- Browser errors: `NET::ERR_CERT_DATE_INVALID`, `SEC_ERROR_EXPIRED_CERTIFICATE`, `SSL_ERROR_EXPIRED_CERT_ALERT`
- Application logs: `x509: certificate has expired or is not yet valid`, `TLS handshake error: remote error: tls: expired certificate`
- Java applications: `javax.net.ssl.SSLHandshakeException` with `PKIX path validation failed: ... validity check failed`, caused by `CertificateExpiredException: NotAfter: <date>`
- Kubernetes Ingress returning 502 or refusing TLS connections; `kubectl get certificates -A` shows `Ready=False`
- `openssl s_client` verify return code is non-zero (e.g., `Verify return code: 10 (certificate has expired)`)
- Service-mesh mTLS failures logged as `certificate verify failed` when either the client or server leaf cert has passed `notAfter`
- Monitoring alerts: `TLSCertificateExpiringSoon` or `probe_ssl_earliest_cert_expiry` metric below threshold

## Applicability

Applies to any service serving or validating X.509 TLS certificates: NGINX, Apache, HAProxy, Kubernetes Ingress controllers, AWS ALB/NLB, Istio/Envoy mTLS, and API gateways. Covers certificates from any CA: Let's Encrypt (90 days by default, 6 days for opt-in short-lived certificates), commercial and cloud CAs (ACM public certificates: 198 days), and private/internal CAs. Requires `openssl` CLI access and shell or `kubectl` access to the certificate-serving host or cluster. Emergency renewal requires credentials for the certificate authority or ACME client (certbot, cert-manager, ACM). Commands and output labels were checked against the documentation of OpenSSL 3.0, Certbot 5.x (4.0.0 changed when a certificate is due, see Cause A), cert-manager 1.22 with `cmctl`, kubectl 1.38, ingress-nginx 1.15 (object names in Cause G), AWS CLI 2, chrony 4.5 and systemd 263 (`timedatectl`); older releases can print different labels.

## Diagnostic Steps

### Step 1: Check certificate expiry on the live endpoint

```bash
openssl s_client -connect <host>:443 -servername <host> </dev/null 2>/dev/null | \
  openssl x509 -noout -dates
```

Expected output: `notBefore` in the past and `notAfter` in the future. If `notAfter` is in the past, the certificate is expired. To quantify:

```bash
openssl x509 -in /path/to/cert.pem -noout -checkend 86400
echo "Exit code: $?"
```

Exit code 0 = valid for at least 24 h. A non-zero exit code = expired or expiring within 24 h.

### Step 2: Inspect the full chain for expired intermediates

```bash
cd "$(mktemp -d)"    # an empty directory, so no existing file is touched
openssl s_client -connect <host>:443 -servername <host> -showcerts </dev/null 2>/dev/null | \
  awk '/BEGIN CERT/,/END CERT/{print}' | \
  csplit -z -f cert- - '/BEGIN CERT/' '{*}' 2>/dev/null
for f in cert-*; do
  echo "=== $f ==="
  openssl x509 -in "$f" -noout -subject -issuer -dates
done
```

Expected output: the first certificate is the leaf; each certificate after it shows `notAfter` in the future.

### Step 3: Confirm the certificate covers the hostname

```bash
openssl s_client -connect <host>:443 -servername <host> </dev/null 2>/dev/null | \
  openssl x509 -noout -subject -ext subjectAltName
```

Expected output: the target hostname appears in the `subjectAltName` list. Absence here indicates a hostname-scope mismatch rather than expiry.

### Step 4: Check system clock for NTP skew

```bash
date -u
timedatectl status
chronyc tracking 2>/dev/null || ntpq -p 2>/dev/null
```

Expected output: `timedatectl` shows `System clock synchronized: yes` and system time matches UTC within a few minutes. The `System time` line of `chronyc tracking` should be under 1 second.

### Step 5: Check automated renewal status

For certbot:

```bash
systemctl status certbot.timer
certbot certificates
certbot renew --dry-run
```

Expected output: `certbot.timer` is `active (waiting)` (where the package installs that timer; otherwise look for `certbot renew` in the crontab or `systemctl list-timers`) and `certbot certificates` shows `(VALID: N days)`. A failing `--dry-run` means renewal against the staging server does not work; its output names the reason.

For cert-manager:

```bash
kubectl get certificates -A -o wide
kubectl describe certificate <cert-name> -n <namespace>
kubectl get orders,challenges -A
kubectl logs -n cert-manager deploy/cert-manager --tail=100 | grep -iE "error|fail|renew"
```

Expected output: `READY=True` for all Certificate resources. Any `READY=False` row identifies the failing certificate; `describe` shows the reason.

For AWS ACM:

```bash
aws acm list-certificates \
  --query 'CertificateSummaryList[*].[DomainName,Status,NotAfter]' \
  --output table
aws acm describe-certificate --certificate-arn <arn> \
  --query 'Certificate.[Status,NotAfter,RenewalSummary]'
```

Expected output: `Status=ISSUED` and `RenewalStatus=SUCCESS` (or `PENDING_AUTO_RENEWAL`). `RenewalStatus` of `PENDING_VALIDATION` or `FAILED` means ACM could not validate a domain name during renewal. Run it in the Region of the load balancer that uses the certificate.

### Step 6: Compare on-disk certificate against live endpoint

```bash
echo "=== On disk ==="
openssl x509 -in /etc/letsencrypt/live/<domain>/fullchain.pem -noout -serial -dates 2>/dev/null

echo "=== Live endpoint ==="
openssl s_client -connect <host>:443 -servername <host> </dev/null 2>/dev/null | \
  openssl x509 -noout -serial -dates
```

Expected output: serial numbers match and both show the same future `notAfter`. Differing serials with the on-disk cert valid and the live cert expired means the web server was never reloaded after renewal.

For Kubernetes:

```bash
kubectl get secret <tls-secret> -n <namespace> \
  -o jsonpath='{.data.tls\.crt}' | base64 -d | openssl x509 -noout -serial -dates
```

### Step 7: Verify ACME challenge connectivity

```bash
# HTTP-01: port 80 must be reachable from the internet
curl -sv http://<host>/.well-known/acme-challenge/test 2>&1 | head -20

# Firewall rules
iptables -L INPUT -n | grep -E '(80|443)'
ss -tlnp | grep -E ':(80|443)\s'

# DNS-01: TXT record propagation
dig TXT _acme-challenge.<domain> @8.8.8.8
```

Expected output: HTTP-01 path returns any response (even 404) without connection refusal. DNS-01 shows the TXT record in the `ANSWER SECTION`. Any `Connection refused` on port 80 or missing TXT record blocks ACME validation.

## Causes

### Cause A: Leaf certificate passed notAfter and was not renewed

**Statement:** The X.509 leaf certificate served by the endpoint has passed its `notAfter` validity date and was never renewed, so all TLS clients reject the handshake.

**Chain:**
- root: the served leaf certificate's `notAfter` is in the past (renewal never ran)
- s1: every TLS client compares `notAfter` against the current time during the handshake and finds it expired
- s2: the client terminates the connection before any application data is exchanged; no TLS session is established
- D: the service is completely unreachable over HTTPS (points at Symptom Recognition)

**Indicators:**
- root: [Step 1] `notAfter` date is in the past, and [Step 6] the certificate on disk is the same expired one (same serial)
- s2: [Symptom] `certificate has expired` in client or server logs

**Interventions:**
- **remediation** (root): enable the scheduled `certbot renew` task and a deploy hook so renewals run automatically (Certbot 4.0.0 and later renews when less than 1/3 of the lifetime remains; earlier versions at a fixed 30 days).

  ```bash
  systemctl list-timers | grep -i certbot    # a timer may exist already; some packages use cron
  systemctl enable --now certbot.timer
  cat > /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh << 'HOOK'
  #!/bin/bash
  nginx -t && systemctl reload nginx
  HOOK
  chmod +x /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh
  certbot renew --dry-run
  ```

  **Risk:** Low. The `cat` line replaces an existing hook of that name: check first. Undo with `systemctl disable --now certbot.timer` and by removing the hook. The dry run uses the staging server and changes no certificate. **Verification:** `certbot renew --dry-run` succeeds without errors and the timer is listed.
- **mitigation** (root): renew the expired certificate now.

  ```bash
  certbot certificates                       # note the Certificate Name
  certbot renew --cert-name <cert-name>      # an expired certificate is due, so nothing needs forcing
  nginx -t && systemctl reload nginx
  ```

  **Risk:** Low. Certbot keeps the earlier certificate files beside the new ones. Do not use `certbot renew --force-renewal`: without `--cert-name` it renews every certificate on the host, and each counts against the CA's rate limits (Let's Encrypt: 5 certificates per identical set of names per 7 days), which can block the one you need. If renewal fails, fix what the error names before retrying. **Duration:** Usually minutes. **Verification:** re-run Step 1; `notAfter` is in the future.

---

### Cause B: Renewed certificate on disk but web server never reloaded

**Statement:** Automated renewal wrote a valid certificate to disk, but the web server was never sent a reload signal and keeps serving the old expired certificate from memory.

**Chain:**
- root: renewal wrote a new certificate to disk but no `SIGHUP`/`systemctl reload` was sent to the web server
- s1: the running web server still holds the old certificate cached in memory from its last start/reload
- s2: clients are served the cached expired certificate even though a valid replacement exists on disk
- D: TLS clients reject the expired served certificate and the service is unreachable (points at Symptom Recognition)

**Indicators:**
- s2: [Step 6] serial numbers differ — on-disk cert has a future `notAfter`, live endpoint serves a past `notAfter`

**Interventions:**
- **remediation** (root): add a deploy hook so future renewals automatically reload the web server.

  ```bash
  cat > /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh << 'HOOK'
  #!/bin/bash
  nginx -t && systemctl reload nginx
  HOOK
  chmod +x /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh
  ```

  **Risk:** Low. Replaces an existing hook of that name: check first; undo by removing the file. Certbot runs it only after a successful renewal, so it does not fix the running server: use the mitigation for that. **Verification:** after the next renewal re-run Step 6; on-disk and live endpoint show the same serial and a future `notAfter`.
- **mitigation** (s1): reload the running web server to pick up the on-disk certificate now.

  ```bash
  # NGINX
  nginx -t && systemctl reload nginx

  # HAProxy
  haproxy -c -f /etc/haproxy/haproxy.cfg && systemctl reload haproxy

  # Apache
  apachectl configtest && systemctl reload apache2
  ```

  **Risk:** Low. `nginx -t` validates config before reload; a graceful reload does not drop existing connections. **Duration:** Under 30 seconds. **Verification:** re-run Step 6; serials and `notAfter` match.

---

### Cause C: cert-manager Certificate stuck on a failing ACME challenge

**Statement:** The cert-manager Certificate shows `Ready=False` because its ACME HTTP-01 or DNS-01 challenge is blocked by a firewall, Ingress misconfiguration, or DNS propagation failure.

**Chain:**
- root: the ACME challenge is unreachable — port 80 blocked / Ingress not routing `.well-known` / DNS-01 TXT not propagated or wrong API credentials
- s1: the ACME CA cannot validate the Order's Challenge, so issuance never completes
- s2: the Certificate stays `Ready=False` and the existing certificate is left to expire unrenewed
- D: the endpoint serves an expired certificate (or 502s) and clients reject it (points at Symptom Recognition)

**Indicators:**
- s2: [Step 5] `kubectl get certificates -A` shows `READY=False`
- s1: [Step 5] `kubectl get challenges -A` (or `kubectl describe challenge`) shows a failure reason or stays at `Waiting for dns-01 challenge propagation` / `Waiting for http-01 challenge propagation`
- root: [Step 7] port 80 connection refused or DNS TXT record absent

**Interventions:**
- **remediation** (root): fix challenge connectivity — allow `.well-known/acme-challenge/` through the Ingress and confirm RBAC, or refresh the DNS-01 provider secret.

  ```bash
  # For HTTP-01 — ensure the Ingress allows /.well-known/acme-challenge/
  kubectl describe clusterissuer <issuer-name>
  kubectl auth can-i create ingress --as=system:serviceaccount:cert-manager:cert-manager -n <namespace>

  # For DNS-01 — check the DNS provider secret exists and when it was made (shows key names and sizes, no values)
  kubectl describe secret <dns-provider-secret> -n cert-manager
  ```

  **Risk:** None from these commands (read only). Open only the challenge path on port 80, and keep the old DNS credential until the new one works. **Verification:** re-run Step 5; `kubectl get certificates -A -o wide` shows `READY=True` and `kubectl get orders,challenges -A` returns no pending items.
- **mitigation** (s1): after fixing the challenge, trigger re-issuance of the one affected Certificate.

  ```bash
  kubectl get challenges -A
  kubectl describe challenge <challenge-name> -n <namespace>
  cmctl renew <cert-name> -n <namespace>

  # Last resort, only if issuance stays stuck after cmctl renew: delete the latest
  # CertificateRequest of this one Certificate (never --all)
  kubectl get certificaterequest -n <namespace>
  kubectl delete certificaterequest <latest-request-of-this-certificate> -n <namespace>
  ```

  **Risk:** Low. The current Secret is not deleted. Deleting a CertificateRequest cannot be undone; at worst it causes a duplicate issuance. Each issuance counts against the CA's rate limits (Let's Encrypt: 5 per identical set of names per 7 days), so fix the challenge before retrying. **Duration:** Usually minutes once the challenge works. **Verification:** re-run Step 5; the Certificate goes `READY=True`.

---

### Cause D: Expired intermediate certificate in the trust chain

**Statement:** The leaf certificate is valid but an intermediate CA certificate in the served chain has passed its `notAfter` date, so chain validation fails on clients doing full-chain verification.

**Chain:**
- root: an intermediate CA certificate in the served chain has passed its `notAfter` (e.g. Let's Encrypt R3, expired 2025-09-15)
- s1: clients walk the chain leaf-to-root and hit the expired intermediate during path validation
- s2: path validation terminates with `certificate has expired` / `PKIX path validation failed`, even though the leaf is still valid
- D: clients performing full-chain verification reject the connection (points at Symptom Recognition)

**Indicators:**
- s1: [Step 1] `notAfter` on the leaf cert is in the future
- root: [Step 2] one of the intermediate certs shows a past `notAfter`

**Interventions:**
- **remediation** (root): replace the expired intermediate with the CA's current one and reload. If certbot or cert-manager manages the files, renew that one certificate instead (`certbot renew --cert-name <cert-name> --force-renewal` or `cmctl renew`): both write the full chain.

  ```bash
  openssl x509 -in /path/to/cert.pem -noout -issuer
  # Download that issuer's PEM from the CA's own certificate page (Let's Encrypt: https://letsencrypt.org/certificates/);
  # intermediates rotate, so never reuse a saved URL
  curl -fLo intermediate.pem <pem-url-from-the-CA-page>
  openssl x509 -in intermediate.pem -noout -subject -dates   # subject = the issuer above; notAfter in the future
  cp -p /path/to/fullchain.pem /path/to/fullchain.pem.bak
  cat /path/to/cert.pem intermediate.pem > /path/to/fullchain.pem
  nginx -t && systemctl reload nginx
  ```

  **Risk:** Medium. Overwrites the served chain file, and a wrong intermediate breaks TLS for every client. Undo by copying the `.bak` file back and reloading. A forced renewal instead issues a new certificate and counts against the CA's rate limits. **Verification:** re-run Step 2; all intermediates show future `notAfter`. Run `openssl s_client -connect <host>:443 -servername <host> -verify_return_error </dev/null 2>&1 | grep "Verify return code"` and confirm `0 (ok)`.

---

### Cause E: System clock skew making valid certificates appear expired

**Statement:** The local system clock is significantly ahead of real UTC, so in-date certificates fail `notAfter` validation because the skewed clock places the current time past their expiry.

**Chain:**
- root: the host lost NTP synchronization (snapshot restore, live migration, embedded device) and its clock drifted ahead of real UTC
- s1: TLS validity checks compare `notAfter` against the skewed local clock, not a network time source
- s2: an in-date certificate is judged expired locally because the clock places "now" past its `notAfter`
- D: client- or server-side validation rejects the handshake as expired (points at Symptom Recognition)

**Indicators:**
- s2: [Step 1] `notAfter` is later than real UTC but earlier than `date -u` on the affected host ([Step 4]); `-checkend 0` fails on that host and passes on a host with a correct clock
- root: [Step 4] `timedatectl status` shows `System clock synchronized: no`, or `date -u` is ahead of a trusted clock

**Interventions:**
- **remediation** (root): permanently enable NTP and confirm chrony is synchronized.

  ```bash
  timedatectl set-ntp true
  chronyc tracking
  ```

  **Risk:** Medium. Starting time synchronization can step the clock backwards at once (see the mitigation). Undo with `timedatectl set-ntp false`; a step already made stays. **Verification:** re-run Step 4; `timedatectl status` shows `System clock synchronized: yes`. On the affected host `openssl x509 -in <cert> -noout -checkend 0` exits 0.
- **mitigation** (root): force an immediate one-time hard time sync to clear the skew now.

  ```bash
  timedatectl set-ntp true
  chronyc makestep       # Force immediate sync (chrony)
  # or
  systemctl restart systemd-timesyncd   # Force sync (systemd-timesyncd)
  timedatectl status
  ```

  **Risk:** Medium. The clock jumps back at once and the jump cannot be undone; software that depends on time (databases, schedulers, anything measuring intervals) can be seriously affected, so stop or drain it on this host first. **Duration:** Immediate. **Verification:** re-run Step 4; offset is near zero and `System clock synchronized: yes`.

---

### Cause F: AWS ACM auto-renewal failed because the DNS validation record was removed

**Statement:** AWS Certificate Manager could not auto-renew a certificate because the CNAME DNS validation record it reuses for renewals was deleted from the hosted zone.

**Chain:**
- root: the `_<hash>.<domain>` CNAME validation record ACM reuses for renewals was removed
- s1: ACM cannot prove domain ownership, so auto-renewal does not complete; ACM only sends AWS Health and EventBridge events (from 30 days before expiry), unseen unless routed to an alert
- s2: the certificate stays `ISSUED` with `RenewalStatus=PENDING_VALIDATION` until it expires, then shows `RenewalStatus=FAILED`
- D: the ALB/NLB serves an expired certificate and clients reject it (points at Symptom Recognition)

**Indicators:**
- s2: [Step 5] `RenewalSummary.RenewalStatus` is `PENDING_VALIDATION` (certificate not yet expired) or `FAILED` (already expired)
- root: [Step 5] the CNAME listed in the certificate's `DomainValidationOptions` does not resolve in public DNS (`dig CNAME <cname-name>`)

**Interventions:**
- **remediation** (root): re-add the required CNAME validation record. This renews the certificate only while `RenewalStatus` is `PENDING_VALIDATION` and the certificate is in use by an AWS service. Once it is `FAILED` the certificate has expired: request a new one (mitigation).

  ```bash
  aws acm describe-certificate --certificate-arn <arn> \
    --query 'Certificate.DomainValidationOptions[*].ResourceRecord'

  aws route53 change-resource-record-sets --hosted-zone-id <zone-id> \
    --change-batch '{"Changes":[{"Action":"UPSERT","ResourceRecordSet":{"Name":"<cname-name>","Type":"CNAME","TTL":300,"ResourceRecords":[{"Value":"<cname-value>"}]}}]}'
  ```

  **Risk:** Low. `UPSERT` replaces an existing record of the same name and type: note its value first. Undo by restoring that value, or deleting a new record. **Verification:** re-run Step 5; `Status=ISSUED` and `RenewalStatus=SUCCESS` (the status can take several hours to update).
- **mitigation** (s2): request a fresh certificate and swap it into the listener.

  ```bash
  aws acm request-certificate --domain-name <domain> \
    --validation-method DNS --subject-alternative-names <san1> <san2>

  # Create its validation CNAME; only when its Status is ISSUED, note the listener's current ARN and swap
  aws elbv2 describe-listeners --listener-arns <listener-arn> --query 'Listeners[].Certificates'
  aws elbv2 modify-listener --listener-arn <listener-arn> \
    --certificates CertificateArn=<new-cert-arn>
  ```

  **Risk:** Medium. Replaces the listener's default certificate only (SNI certificates stay); request every name the old one had, or clients of a missing name fail. Undo with the same command and the old ARN, which brings the old certificate back. **Duration:** Depends on DNS propagation and ACM validation. **Verification:** Step 1 against `<alb-dns>:443` with `-servername <domain>` shows a future `notAfter`.

---

### Cause G: Kubernetes TLS Secret updated but Ingress controller did not reload

**Statement:** cert-manager renewed the Certificate and updated the TLS Secret, but the Ingress controller's broken Secret watch left it serving the old expired certificate from its in-memory cache.

**Chain:**
- root: the Ingress controller's Secret watch is broken (stale informer cache, missing RBAC to watch Secrets, or a controller bug)
- s1: cert-manager wrote the renewed certificate to the TLS Secret but the controller never detected the update
- s2: the controller keeps serving the old expired certificate cached in memory despite a valid Secret
- D: clients are served the expired certificate and reject the connection (points at Symptom Recognition)

**Indicators:**
- s1: [Step 5] `kubectl get certificates -A` shows `READY=True` for the Certificate
- s2: [Step 6] the Secret contains a valid cert but the live endpoint serves an expired cert (differing serials)

**Interventions:**
- **remediation** (root): find out whether the controller can still read Secrets, and upgrade a controller whose watch is faulty. Do not delete the TLS Secret to force an update: it holds the only valid certificate and key, and cert-manager does not recommend deleting it.

  ```bash
  # ingress-nginx names; both must answer "yes"
  kubectl auth can-i list secrets -n <namespace> --as=system:serviceaccount:ingress-nginx:ingress-nginx
  kubectl auth can-i watch secrets -n <namespace> --as=system:serviceaccount:ingress-nginx:ingress-nginx
  kubectl logs -n ingress-nginx deployment/ingress-nginx-controller --tail=200 | grep -i secret
  ```

  **Risk:** None from these commands (read only). If an answer is "no", the controller lacks the `list` and `watch` on Secrets that its version ships with: take that to the cluster's RBAC owner, since this access exposes private keys; this runbook gives no RBAC change. **Verification:** both answers are "yes"; after the next renewal the Step 6 serials match without a restart.
- **mitigation** (s2): restart the Ingress controller to force a full Secret re-read now.

  ```bash
  kubectl rollout restart deployment/ingress-nginx-controller -n ingress-nginx
  kubectl rollout status deployment/ingress-nginx-controller -n ingress-nginx
  ```

  **Risk:** Medium. Every controller pod is replaced: a stopping pod gets TERM and, when its grace period ends, KILL, so expect connections still open through it to end. With the default `RollingUpdate` strategy old pods are stopped only after new ones are up; if the Deployment's `.spec.strategy.type` is `Recreate`, all pods stop first and nothing answers until the new ones are ready. Running connections cannot be restored, and there is nothing to roll back (`kubectl rollout undo` would only replace the pods again). **Duration:** Until the next renewal, if the watch stays broken. **Verification:** re-run Step 6; live endpoint serial matches the Secret.

---

### Cause Z: Unidentified

**Statement:** The certificate expiry symptom could not be attributed to any diagnosed cause after completing all diagnostic steps.

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): capture a full certificate-chain diagnostic snapshot and escalate to the platform or security SME.

  ```bash
  openssl s_client -connect <host>:443 -servername <host> -showcerts </dev/null 2>/dev/null > /tmp/cert-chain.txt
  openssl s_client -connect <host>:443 -servername <host> -verify_return_error </dev/null >> /tmp/cert-chain.txt 2>&1
  cat /tmp/cert-chain.txt
  ```

  **Risk:** Low; the commands read the served chain and write it to /tmp/cert-chain.txt, replacing a file of that name. Do not disable TLS verification on clients as a workaround. **Duration:** Escalate immediately. **Verification:** confirm with the escalation team that a valid certificate is serving (`openssl s_client` verify return code `0 (ok)`).

## Prevention

- **Automate renewal with deploy hooks.** Configure certbot with `systemctl enable --now certbot.timer` and a deploy hook that reloads the web server. cert-manager renews at two thirds of the lifetime by default (30 days before expiry for a 90-day certificate); if you set `renewBefore`, do not go below that margin:

  ```yaml
  apiVersion: cert-manager.io/v1
  kind: Certificate
  spec:
    renewBefore: 720h    # 30 days, for a 90-day certificate
  ```

- **Alert at 30, 14, and 7 days before expiry.** Use Prometheus `blackbox_exporter` with the `probe_ssl_earliest_cert_expiry` metric:

  ```yaml
  - alert: TLSCertificateExpiringSoon
    expr: probe_ssl_earliest_cert_expiry - time() < 86400 * 30
    for: 1h
    labels:
      severity: warning
  - alert: TLSCertificateExpiringCritical
    expr: probe_ssl_earliest_cert_expiry - time() < 86400 * 7
    for: 1h
    labels:
      severity: critical
  ```

  For cert-manager, monitor `certmanager_certificate_expiration_timestamp_seconds` for the same thresholds.

- **Maintain a certificate inventory.** Run a nightly scan across all endpoints and alert on certificates expiring within 30 days:

  ```bash
  for domain in api.example.com app.example.com; do
    expiry=$(openssl s_client -connect "$domain:443" -servername "$domain" </dev/null 2>/dev/null | \
      openssl x509 -noout -enddate 2>/dev/null | cut -d= -f2)
    days_left=$(( ($(date -d "$expiry" +%s) - $(date +%s)) / 86400 ))
    [ "$days_left" -lt 30 ] && echo "WARNING: $domain expires in $days_left days"
  done
  ```

- **Prefer short-lived certificates (Let's Encrypt, 90-day).** Short validity forces regular automation testing and limits exposure from compromised private keys. Longer-lived certificates mask renewal pipeline failures for months before expiry.

- **Verify renewal pipelines in staging.** Test the full renewal path using Let's Encrypt staging (`certbot certonly -d <domain> --dry-run`, which uses the staging server) to catch firewall, DNS, and permission issues without consuming production rate limits.

- **Ensure deploy hooks cover all certificate consumers.** If multiple services (NGINX, HAProxy, a sidecar proxy) share a certificate directory, each must have its own reload hook. Missing one service silently leaves it serving the expired certificate.

- **Protect DNS validation records.** Tag or comment ACM CNAME validation records in Route 53 so DNS engineers know not to delete them. For cert-manager, use a dedicated subdelegated DNS zone for `_acme-challenge.*` records.

- **Monitor NTP synchronization.** Alert on `timedatectl status` showing `System clock synchronized: no` for more than 5 minutes. Clock skew causes spurious TLS failures that are difficult to distinguish from genuine expiry incidents.

## Sources

- [cert-manager Troubleshooting](https://cert-manager.io/docs/troubleshooting/) — Certificate and CertificateRequest status debugging, controller log analysis. Priority 2.
- [cert-manager ACME Troubleshooting](https://cert-manager.io/docs/troubleshooting/acme/) — Order and Challenge debugging for ACME-based issuers, DNS and HTTP solver diagnostics. Priority 2.
- [Let's Encrypt Documentation](https://letsencrypt.org/docs/) — ACME protocol, challenge types, rate limits, chain of trust, and certificate lifecycle. Priority 1.
- [Certbot User Guide](https://eff-certbot.readthedocs.io/en/stable/using.html) — Certificate issuance, renewal, deploy hooks, and troubleshooting. Priority 1.
- [OpenSSL s_client Manual](https://docs.openssl.org/3.0/man1/openssl-s_client/) — Official reference for TLS connection testing, certificate chain inspection, and verification flags. Priority 1.
- [cert-manager Certificate resource](https://cert-manager.io/docs/usage/certificate/) — Re-issuance with `cmctl renew`, warning against deleting the Secret, default renewal time. Priority 1.
- [AWS ACM: Check a certificate's renewal status](https://docs.aws.amazon.com/acm/latest/userguide/check-certificate-renewal-status.html) — Meaning of `PENDING_VALIDATION` and `FAILED`. Priority 1.
- [ingress-nginx RBAC](https://kubernetes.github.io/ingress-nginx/deploy/rbac/) — Service account and the Secret permissions the controller needs. Priority 1.
- [Prometheus blackbox_exporter](https://github.com/prometheus/blackbox_exporter) — TLS certificate expiry monitoring via `probe_ssl_earliest_cert_expiry` metric. Priority 2.
