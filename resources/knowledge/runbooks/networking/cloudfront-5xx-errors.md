---
id: "cloudfront-5xx-errors"
title: "AWS CloudFront 502/504 errors: origin connection, SSL/cipher, timeout, and cache-behavior misrouting"
domain: networking
service: aws-cloudfront
symptom_class: [service_unavailable, timeout]
severity: high
scope: global
version: "1.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [cloudfront, http-502, http-504, ssl-handshake, origin-timeout, cache-behavior]
difficulty: advanced
---

## Symptom Recognition

- Viewer receives HTTP 502 (Bad Gateway) from CloudFront: it could not connect to the origin (TLS negotiation, certificate, port, DNS).
- Viewer receives HTTP 504 (Gateway Timeout) from CloudFront: the origin did not respond before the request expired, or returned a 504 itself.
- The sentence on CloudFront's error page is not in AWS's documentation and is not tied to one status code there: go by the status code.
- Response header `X-Cache: Error from cloudfront` on the failing requests.
- CloudWatch metric `5xxErrorRate` (namespace `AWS/CloudFront`, dimension `DistributionId`, Region `Global`/`us-east-1`) rises above baseline; per-code `502ErrorRate` / `504ErrorRate` spike when additional metrics are enabled.
- Origin access logs show TLS handshake aborts, or show NO matching request at all (CloudFront never reached the origin).

## Applicability

- Amazon CloudFront distributions with a custom origin (EC2, ALB, NLB, S3 website endpoint, or non-AWS HTTP origin). S3 REST origins (OAC/OAI) excluded.
- Requires: IAM permissions `cloudfront:GetDistributionConfig`, `cloudfront:GetDistribution`, `cloudwatch:GetMetricStatistics`; for Cause C's evidence `ec2:DescribeSecurityGroupRules` and `ec2:DescribeManagedPrefixLists`; for the Interventions that update the distribution `cloudfront:UpdateDistribution`; network reachability to the origin for connectivity tests.
- Tools: AWS CLI v2 (`aws cloudfront`, `aws cloudwatch`, `aws ec2`), `jq`, `openssl`, `curl`, `dig`/`nslookup`, `nc`/`telnet`, bash with GNU `date` (the `date -u -d '1 hour ago'` form fails on macOS/BSD).

## Diagnostic Steps

### Step 1: Confirm the error code and rate from CloudWatch
```bash
aws cloudwatch get-metric-statistics \
  --namespace AWS/CloudFront \
  --metric-name 5xxErrorRate \
  --dimensions Name=DistributionId,Value=E123EXAMPLE Name=Region,Value=Global \
  --start-time "$(date -u -d '1 hour ago' +%Y-%m-%dT%H:%M:%SZ)" \
  --end-time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --period 300 --statistics Average --region us-east-1
```
Expected output: `Datapoints` array (not in time order); a non-zero `Average` is the percentage of viewer requests answered with any 5xx, a 500 or 503 passed on from the origin included. It says neither which code nor which path. For the code, repeat with `--metric-name 502ErrorRate` and `504ErrorRate`: they have datapoints only when additional metrics are turned on for the distribution (charged), so an empty result is not zero. Otherwise take the status from a failing response, or from the standard logs (`sc-status`, `cs-uri-stem`, `x-edge-detailed-result-type`) where logging is on.

### Step 2: Dump the distribution origin and cache-behavior config
```bash
aws cloudfront get-distribution-config --id E123EXAMPLE --output json \
  | jq '.DistributionConfig | {Origins: .Origins.Items, DefaultCacheBehavior: .DefaultCacheBehavior, CacheBehaviors: .CacheBehaviors.Items}'
```
Expected output: each origin's `DomainName`, `CustomOriginConfig.OriginProtocolPolicy`, `OriginSslProtocols`, `ConnectionTimeout`, `OriginReadTimeout` (origin response timeout); each cache behavior's `PathPattern` and `TargetOriginId`.

### Step 3: Test the origin TLS handshake and certificate chain
```bash
openssl s_client -connect origin.example.com:443 -servername origin.example.com -tls1_2 \
  -verify_hostname origin.example.com -showcerts </dev/null 2>&1 \
  | grep -E -i 'verify return code|verify error|subject=|issuer=|Cipher is|Protocol'
```
Expected output: `Verify return code: 0 (ok)`, a non-empty issuer chain (leaf + intermediates), and a `Protocol`/`Cipher` line for the negotiated TLS 1.2 session. `-tls1_2` offers only TLS 1.2: CloudFront offers an origin only the protocols listed in `OriginSslProtocols` (Step 2), whose possible values are `SSLv3`, `TLSv1`, `TLSv1.1` and `TLSv1.2`, so a default `openssl` run that negotiates TLS 1.3 shows nothing about CloudFront. For another listed protocol use `-tls1_1` or `-tls1`. If the distribution forwards the viewer's `Host` header, give that name to `-servername` and `-verify_hostname`. The check uses this host's trust store; CloudFront trusts the CAs that Mozilla does.

### Step 4: Test origin reachability and response latency end to end
```bash
curl -sv -o /dev/null --max-time 65 \
  -w 'dns=%{time_namelookup} connect=%{time_connect} tls=%{time_appconnect} ttfb=%{time_starttransfer} total=%{time_total} code=%{http_code}\n' \
  https://origin.example.com/healthz
```
Expected output: `code=200` with `ttfb` well under the origin's response timeout (Step 2 `OriginReadTimeout`; 30s when unset). Run it from a host the origin's rules admit: where the origin admits only CloudFront, a hang at `connect` from any other host is the intended result and shows nothing. From an admitted host, a hung `connect`/`tls` points at blocking on the path, and a `ttfb` near or over the response timeout at a slow origin. Where that timeout is 65s or more, raise `--max-time` above it, or `curl` gives up first.

## Causes

### Cause A: Origin TLS protocol/cipher mismatch
**Statement:** The custom origin offers no SSL/TLS protocol or cipher suite in common with the set CloudFront supports, so the TLS handshake between CloudFront and the origin fails and CloudFront returns 502.
**Chain:**
- root: origin's enabled protocols/ciphers do not intersect CloudFront's supported set
- s1: TLS ClientHello/ServerHello negotiation aborts with no agreed cipher
- s2: CloudFront cannot establish the back-end TLS session and drops the connection
- D: 502 Bad Gateway returned to the viewer (Symptom Recognition)
**Indicators:**
- root: [Step 3] with the option for each protocol in `OriginSslProtocols` (`-tls1_2`, `-tls1_1`, `-tls1`) the handshake fails, for example at an origin that accepts only TLS 1.3. A `Cipher is` line outside CloudFront's list of supported origin ciphers is a hint only: the origin may share another cipher with CloudFront
- s1: [Step 2] `OriginSslProtocols` on the origin config omits the protocol the origin actually requires
- D: [Symptom] response header `X-Cache: Error from cloudfront` with a 502 page
**Interventions:**
- **remediation** (root): Enable a CloudFront-supported protocol and cipher on the origin (TLS 1.2 with a cipher from CloudFront's origin list); that change is the origin owner's. Then set that one origin's `OriginSslProtocols` to match. **Risk:** with only `TLSv1.2` listed, an origin that cannot speak TLS 1.2 fails every request: confirm Step 3 first. `update-distribution` replaces the whole configuration of a production distribution and reaches every viewer once deployed; the distribution's owner decides. Keep `dist.json`: it is the rollback (submit its `.DistributionConfig` with a fresh ETag).

  ```bash
  OID='<Id of the origin, from Step 2>'
  aws cloudfront get-distribution-config --id E123EXAMPLE --output json > dist.json
  ETAG=$(jq -r '.ETag' dist.json)
  jq --arg id "$OID" \
    '.DistributionConfig | (.Origins.Items[] | select(.Id == $id) | .CustomOriginConfig.OriginSslProtocols) = {Quantity: 1, Items: ["TLSv1.2"]}' \
    dist.json > dist-config.json
  # Only that origin's OriginSslProtocols may differ:
  diff <(jq -S '.DistributionConfig' dist.json) <(jq -S . dist-config.json)
  aws cloudfront update-distribution --id E123EXAMPLE \
    --distribution-config file://dist-config.json --if-match "$ETAG"
  ```
  **Verification:** Re-run Step 3; expect `Verify return code: 0 (ok)` and a TLS 1.2 `Protocol` line, then re-run Step 1 and confirm `5xxErrorRate` returns to baseline.

### Cause B: Origin certificate invalid, self-signed, or incomplete chain
**Statement:** The origin's certificate is expired, self-signed, or served without the full intermediate chain (or its SAN/CN does not match the Origin Domain Name), so CloudFront cannot validate it and returns 502.
**Chain:**
- root: origin certificate is untrusted (expired/self-signed/missing intermediates/name mismatch)
- s1: CloudFront's certificate validation of the origin fails during the handshake
- s2: CloudFront drops the TCP connection to the origin
- D: 502 Bad Gateway returned to the viewer (Symptom Recognition)
**Indicators:**
- root: [Step 3] `openssl s_client` completes the handshake and shows a `Verify return code` other than 0 (expired, self-signed, incomplete chain, or a name mismatch, which `-verify_hostname` checks against the SAN/CN), or `-showcerts` lists the certificates out of order (leaf first, then each issuer). The name must match the Origin Domain Name or, if the `Host` header is forwarded, that header. A certificate from a CA outside Mozilla's list can pass on a host that trusts it and still fail at CloudFront
- s1: [Step 2] `OriginProtocolPolicy` is `https-only` or `match-viewer` (TLS to origin is in force, so cert validation applies)
- D: [Symptom] HTTP 502 with `X-Cache: Error from cloudfront`
**Interventions:**
- **remediation** (root): Install a publicly trusted certificate (e.g. ACM-issued on the ALB, or a CA cert) that includes the full intermediate chain in correct order and whose SAN matches the Origin Domain Name; CloudFront does not support self-signed origin certs.

  ```bash
  # After install, re-run the Step 3 command: it verifies the chain the origin serves and, with -verify_hostname,
  # the name; -showcerts prints the certificates in the order the server sent them (leaf first, then each issuer).
  openssl s_client -connect origin.example.com:443 -servername origin.example.com -tls1_2 \
    -verify_hostname origin.example.com -showcerts </dev/null 2>&1 \
    | grep -E -i 'verify return code|verify error|subject=|issuer=|Cipher is|Protocol'
  ```
  **Verification:** Re-run Step 3 and confirm `Verify return code: 0 (ok)` with leaf + intermediate(s) present; reload the distribution URL and confirm a 200 instead of 502.

### Cause C: Origin unreachable from CloudFront (firewall / security group / private origin)
**Statement:** A security group, firewall, or network ACL blocks inbound traffic from CloudFront edge IPs to the origin (or the origin is on a private network with no public route), so CloudFront's connection attempt never completes and it returns 504.
**Chain:**
- root: inbound path from CloudFront edge ranges to the origin port is blocked or the origin has no public route
- s1: CloudFront's TCP connect attempts to the origin time out (3 attempts, 10s each = 30s default)
- s2: no origin response is received before the request expires
- D: 504 Gateway Timeout returned to the viewer (Symptom Recognition)
**Indicators:**
- root: [Symptom] the origin's access logs show no CloudFront request while viewers get 504. A Step 4 run that hangs at `connect` counts only from a host the origin's rules admit
- s1: [Step 2] the origin's `DomainName` gives a private address or nothing to `dig +short` on the public internet, or the rule listing below has no inbound rule that covers CloudFront on the origin port
- D: [Symptom] HTTP 504 on requests that miss the cache (an origin that rejects traffic on its port: 502)
**Interventions:**
- **remediation** (root): the fix is an inbound rule on the origin's security group or firewall that admits CloudFront on the origin port, for example by the managed prefix list `com.amazonaws.global.cloudfront.origin-facing`, and an origin reachable from the internet. That opens a path: the security group's owner decides and makes the change. This runbook gives no command that adds or widens a security-group, firewall or network-ACL rule. Hand the owner this rule listing, the origin's port from Step 2, and the prefix list's ID in the origin's Region:

  ```bash
  aws ec2 describe-security-group-rules --filters Name=group-id,Values=sg-0abc123   # rules with "IsEgress": false
  aws ec2 describe-managed-prefix-lists \
    --filters Name=prefix-list-name,Values=com.amazonaws.global.cloudfront.origin-facing \
    --query 'PrefixLists[0].PrefixListId' --output text
  ```
  **Risk:** the rule admits all of CloudFront's origin-facing servers, not this distribution alone, and counts as 55 rules against the group's quota (60 by default).

  **Verification:** the failing URL returns 200 through the distribution (an error is cached for 10 seconds by default); re-run Step 1. Step 4 from a host outside CloudFront still hangs when only CloudFront is admitted.

- **mitigation** (s1): none by command. Opening the origin port to `0.0.0.0/0` as a test exposes the origin to the whole internet, past CloudFront and any WAF, and shows nothing the rule listing above does not. This runbook gives no command for it; the security group's owner decides any widening. **Risk:** none, read-only. **Duration:** N/A. **Verification:** the listing shows which sources the origin port admits.

### Cause D: Origin response slower than the origin response timeout
**Statement:** The origin takes longer to start responding, or pauses longer between two packets, than the origin's response timeout (`OriginReadTimeout`, default 30s, 1 to 120s), or the whole response outlasts `ResponseCompletionTimeout` where set, so CloudFront ends the connection and returns 504.
**Chain:**
- root: origin processing time for the request exceeds the configured `OriginReadTimeout`
- s1: CloudFront's read on the established origin connection times out
- s2: CloudFront terminates the in-flight request before a body is returned
- D: 504 Gateway Timeout returned to the viewer (Symptom Recognition)
**Indicators:**
- root: [Step 4] `curl` `ttfb` for the slow path approaches or exceeds the configured `OriginReadTimeout` (`total` counts only against `ResponseCompletionTimeout`)
- s1: [Step 2] `Origins.Items[].CustomOriginConfig.OriginReadTimeout` is at default 30 while the workload's p99 exceeds it
- D: [Symptom] 504 page returned only on the slow/expensive endpoints
**Interventions:**
- **defensive_fix** (s1): Raise the slow origin's `OriginReadTimeout` above its current value (up to 120 seconds) while the origin is optimized. Never write a lower value: that makes the 504s worse. **Risk:** `update-distribution` replaces the whole configuration of a production distribution and reaches every viewer; the distribution's owner decides. A `ResponseCompletionTimeout`, if set, must stay at or above the new value. `dist.json` is the rollback (submit its `.DistributionConfig` with a fresh ETag).

  ```bash
  OID='<Id of the slow origin, from Step 2>'; NEW=60
  aws cloudfront get-distribution-config --id E123EXAMPLE --output json > dist.json
  # Current value; go on only if it is a number below $NEW:
  jq --arg id "$OID" '.DistributionConfig.Origins.Items[] | select(.Id == $id) | .CustomOriginConfig.OriginReadTimeout' dist.json
  ETAG=$(jq -r '.ETag' dist.json)
  jq --arg id "$OID" --argjson t "$NEW" \
    '.DistributionConfig | (.Origins.Items[] | select(.Id == $id) | .CustomOriginConfig.OriginReadTimeout) = $t' \
    dist.json > dist-config.json
  aws cloudfront update-distribution --id E123EXAMPLE \
    --distribution-config file://dist-config.json --if-match "$ETAG"
  ```
  **Verification:** `aws cloudfront get-distribution --id E123EXAMPLE --query 'Distribution.Status' --output text` prints `Deployed`; the slow path returns 200 through the distribution and `5xxErrorRate` falls in Step 1.
- **remediation** (root): Reduce origin processing time below the timeout (optimize the slow query/handler or offload long jobs to async) so responses complete well within `OriginReadTimeout`.

  ```bash
  curl -sv -o /dev/null --max-time 65 \
    -w 'ttfb=%{time_starttransfer} total=%{time_total} code=%{http_code}\n' \
    https://origin.example.com/slow-endpoint
  ```
  **Verification:** `ttfb`/`total` drop comfortably below `OriginReadTimeout` and 504s disappear from Step 1.

### Cause E: Cache-behavior path-pattern misrouting to the wrong origin
**Statement:** A cache behavior's path pattern routes matching requests to a `TargetOriginId` that cannot serve them (a misconfigured, decommissioned, or wrong origin), because CloudFront uses the first matching behavior in list order, so those requests fail with 502/504.
**Chain:**
- root: a cache behavior's `PathPattern`/order sends a request path to the wrong `TargetOriginId`
- s1: CloudFront forwards the request to an origin that is unconfigured or down for that path
- s2: that origin fails to connect or to respond
- D: 502/504 returned to the viewer for the affected paths only (Symptom Recognition)
**Indicators:**
- root: [Step 2] the `PathPattern` of an earlier-listed cache behavior matches the failing path and its `TargetOriginId` points at the wrong/dead origin
- s1: [Step 1] in the standard logs the 5xx `sc-status` rows share a `cs-uri-stem` prefix (the metric covers the whole distribution and cannot show this)
- D: [Symptom] only requests under one path prefix return 502/504 while others return 200
**Interventions:**
- **remediation** (root): Correct the offending cache behavior's `TargetOriginId` so the path routes to a healthy origin; the value must be the `Id` of an origin in `Origins.Items`. To change the order instead, reorder `CacheBehaviors.Items` in `dist-config.json` by hand. **Risk:** `update-distribution` replaces the whole configuration of a production distribution; every request that matches the pattern goes to the other origin once deployed, and the distribution's owner decides. Keep `dist.json`: it is the rollback (submit its `.DistributionConfig` with a fresh ETag).

  ```bash
  PATTERN='<PathPattern of the behavior, from Step 2>'; OID='<Id of the healthy origin>'
  aws cloudfront get-distribution-config --id E123EXAMPLE --output json > dist.json
  ETAG=$(jq -r '.ETag' dist.json)
  jq --arg p "$PATTERN" --arg id "$OID" \
    '.DistributionConfig | (.CacheBehaviors.Items[] | select(.PathPattern == $p) | .TargetOriginId) = $id' \
    dist.json > dist-config.json
  # Only that behavior's TargetOriginId may differ:
  diff <(jq -S '.DistributionConfig' dist.json) <(jq -S . dist-config.json)
  aws cloudfront update-distribution --id E123EXAMPLE \
    --distribution-config file://dist-config.json --if-match "$ETAG"
  ```
  **Verification:** Re-run Step 2 and confirm the path maps to the intended healthy `TargetOriginId`; request the affected path and confirm 200, then confirm 5xx clears in Step 1.

### Cause Z: Unidentified
**Statement:** The 502/504 errors persist after ruling out TLS/cipher mismatch, certificate validity, origin reachability, response timeout, and cache-behavior routing; the root cause is not yet identified from available evidence.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot and escalate to the networking/CloudFront SME.

  ```bash
  TS=$(date -u +%Y%m%dT%H%M%SZ); OUT="cloudfront-${TS}"
  aws cloudfront get-distribution-config --id E123EXAMPLE --output json > "${OUT}-dist.json"
  aws cloudwatch get-metric-statistics --namespace AWS/CloudFront --metric-name 5xxErrorRate \
    --dimensions Name=DistributionId,Value=E123EXAMPLE Name=Region,Value=Global \
    --start-time "$(date -u -d '3 hours ago' +%Y-%m-%dT%H:%M:%SZ)" \
    --end-time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --period 300 --statistics Average \
    --region us-east-1 > "${OUT}-5xx.json"
  openssl s_client -connect origin.example.com:443 -servername origin.example.com -tls1_2 -showcerts </dev/null > "${OUT}-tls.txt" 2>&1
  curl -sv -o /dev/null --max-time 65 \
    -w 'dns=%{time_namelookup} connect=%{time_connect} tls=%{time_appconnect} ttfb=%{time_starttransfer} total=%{time_total} code=%{http_code}\n' \
    https://origin.example.com/ 2> "${OUT}-curl.txt"
  tar czf "${OUT}.tgz" "${OUT}"-*
  ```
  **Risk:** Read-only, but `${OUT}-dist.json` holds the whole configuration, the values of any custom headers CloudFront sends to the origin included: redact a header used as a shared secret before attaching. **Duration:** N/A. **Verification:** `${OUT}.tgz` contains the distribution config, 5xx metric window, TLS handshake, and curl timing; attach to the escalation ticket.

## Prevention

- Enable CloudFront additional metrics so `502ErrorRate`/`504ErrorRate` are queryable, and create a CloudWatch alarm on `5xxErrorRate` (statistic Average, namespace `AWS/CloudFront`) above a low threshold.
- Pin `OriginSslProtocols` to `TLSv1.2` and use ACM-managed certificates with auto-renewal on the origin (ALB) to prevent expiry and chain-order regressions.
- Have the owner of each origin's security group admit CloudFront by the `com.amazonaws.global.cloudfront.origin-facing` managed prefix list, so edge-IP range changes do not break connectivity. The rule counts as 55 rules against the group's quota (60 by default) and admits all of CloudFront's origin-facing servers.
- Set `OriginReadTimeout` based on the workload's measured p99 (up to 120s; more by quota request) and alert on origin TTFB approaching it; move long-running work to async endpoints.
- Review cache-behavior `PathPattern` ordering and `TargetOriginId` mappings on every distribution change; validate with `aws cloudfront get-distribution-config` in CI before deploying.

## Sources

- [HTTP 502 status code (Bad Gateway) — Amazon CloudFront](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/http-502-bad-gateway.html) — TLS/cipher negotiation failure, self-signed/expired cert and chain-order causes, SAN/CN domain-name match requirement, `X-Cache: Error from cloudfront`.
- [HTTP 504 status code (Gateway Timeout) — Amazon CloudFront](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/http-504-gateway-timeout.html) — firewall/security-group blocking, private/non-public origin, origin response timeout, curl timing test.
- [Resolve "CloudFront wasn't able to connect to the origin" error — AWS re:Post](https://repost.aws/knowledge-center/resolve-cloudfront-connection-error) — origin connectivity and certificate-chain validation guidance.
- [Troubleshoot 504 errors in CloudFront — AWS re:Post](https://repost.aws/knowledge-center/cloudfront-troubleshoot-504-errors) — CloudFront managed prefix list for origin security groups, connectivity test commands.
- [Types of metrics for CloudFront — Amazon CloudFront](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/programming-cloudwatch-metrics.html) — `5xxErrorRate` definition, namespace `AWS/CloudFront`, `DistributionId` dimension, Region `Global`/us-east-1, per-code metrics.
- [Cache behavior settings — Amazon CloudFront](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/DownloadDistValuesCacheBehavior.html) — path-pattern first-match ordering and `TargetOriginId` routing behavior.
- [Origin settings — Amazon CloudFront](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/DownloadDistValuesOrigin.html) — `OriginProtocolPolicy`, `OriginSslProtocols`, connection attempts and timeout (3 × 10s), response timeout.
- [CustomOriginConfig — Amazon CloudFront API Reference](https://docs.aws.amazon.com/cloudfront/latest/APIReference/API_CustomOriginConfig.html) — `OriginReadTimeout` range (1–120s) and default, `OriginSslProtocols` values.
- [update-distribution — AWS CLI Command Reference](https://docs.aws.amazon.com/cli/latest/reference/cloudfront/update-distribution.html) — the update replaces the whole configuration; ETag and `--if-match`.
- [Locations and IP address ranges of CloudFront edge servers](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/LocationsOfEdgeServers.html) and [AWS-managed prefix lists](https://docs.aws.amazon.com/vpc/latest/userguide/working-with-aws-managed-prefix-lists.html) — the managed prefix list and its weight of 55 rules.
