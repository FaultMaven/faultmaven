---
id: "route53-resolution-failure"
title: "AWS Route 53 DNS resolution failures: resolver rules, alias records, failover, and PHZ association"
domain: networking
service: aws-route53
symptom_class: [connection_refused, timeout]
severity: high
scope: global
version: "1.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [route53, dns-resolver, private-hosted-zone, servfail, nxdomain, dns-failover]
difficulty: advanced
---

## Symptom Recognition

- Application errors: `Name or service not known`, `Temporary failure in name resolution`, `getaddrinfo ENOTFOUND <name>`.
- `dig <name>` returns `status: NXDOMAIN` (name does not exist) or `status: SERVFAIL` (the resolver answered with a failure, which by itself names no cause: Steps 2 to 5 do).
- `dig <name>` returns `;; connection timed out; no servers could be reached` against `169.254.169.253`, the VPC+2 address or a Resolver inbound endpoint IP.
- On-prem queries for a private domain hosted in a VPC time out, while in-VPC queries succeed.
- Failover record keeps serving the primary endpoint even though the endpoint is down; or returns no answer for a name that should fail over.
- CloudWatch `AWS/Route53Resolver` `EndpointHealthyENICount` drops below the number of configured IP addresses for an endpoint.

## Applicability

- AWS Route 53 (public + private hosted zones), Route 53 Resolver inbound/outbound endpoints and forwarding rules, Route 53 health checks / failover routing.
- Required IAM permissions (read-path): `route53:ListHostedZonesByVPC`, `route53:ListResourceRecordSets`, `route53:GetHostedZone`, `route53:TestDNSAnswer`, `route53:GetHealthCheckStatus`, `route53resolver:ListResolverEndpoints`, `route53resolver:ListResolverRules`, `route53resolver:ListResolverRuleAssociations`, `route53resolver:GetResolverRule`, `ec2:DescribeVpcAttribute`, `ec2:DescribeSecurityGroups`, `ec2:DescribeNetworkAcls`, `cloudwatch:GetMetricStatistics`. Write path additionally needs `route53:ChangeResourceRecordSets`, `route53:AssociateVPCWithHostedZone`, `route53resolver:AssociateResolverRule`, `route53resolver:DisassociateResolverRule`, `route53resolver:UpdateResolverRule`, `ec2:ModifyVpcAttribute`. A refused call is a permissions matter, not one of the Causes.
- Tools: AWS CLI v2 (`aws route53`, `aws route53resolver`, `aws ec2`, `aws cloudwatch`), `dig` (bind-utils / dnsutils) or `nslookup`, `jq`, a shell on an EC2 instance inside the target VPC.

## Diagnostic Steps

### Step 1: Resolve the name directly against the VPC resolver and capture the status code

Run from an EC2 instance in the affected VPC. `169.254.169.253` is the link-local address of the Amazon-provided DNS (Route 53 Resolver); the base of the VPC's primary IPv4 CIDR plus two also works.

```bash
dig +nocmd <name> any +noall +comments @169.254.169.253
dig <name> @169.254.169.253
nslookup <name> 169.254.169.253
```

Expected output: an `ANSWER SECTION` with the record and `status: NOERROR`. Note the exact `status:` value (`NOERROR` / `NXDOMAIN` / `SERVFAIL`) and whether the query times out.

### Step 2: Confirm VPC DNS attributes are enabled

```bash
aws ec2 describe-vpc-attribute --vpc-id <vpc-id> --attribute enableDnsSupport
aws ec2 describe-vpc-attribute --vpc-id <vpc-id> --attribute enableDnsHostnames
```

Expected output: both `EnableDnsSupport.Value` and `EnableDnsHostnames.Value` are `true`.

### Step 3: Verify the private hosted zone exists and is associated with the querying VPC

```bash
aws route53 list-hosted-zones-by-vpc --vpc-id <vpc-id> --vpc-region <region>
aws route53 list-resource-record-sets --hosted-zone-id <zone-id> \
  --query "ResourceRecordSets[?Name=='<name>.']"
```

Expected output: the PHZ for the domain appears in `HostedZoneSummaries`, and the queried record name/type is present in `ResourceRecordSets`.

### Step 4: Inspect Resolver endpoints, forwarding rules, and their VPC associations

```bash
aws route53resolver list-resolver-endpoints \
  --query "ResolverEndpoints[].{Id:Id,Dir:Direction,Status:Status,IpCount:IpAddressCount}"
aws route53resolver list-resolver-rules \
  --query "ResolverRules[].{Id:Id,Domain:DomainName,Type:RuleType,Target:TargetIps[].Ip,Ep:ResolverEndpointId}"
aws route53resolver list-resolver-rule-associations \
  --filters Name=VPCId,Values=<vpc-id>
```

Expected output: the inbound/outbound endpoint `Status` is `OPERATIONAL`; a `FORWARD`/`SYSTEM` rule for the domain exists with correct `TargetIps`; and that rule ID appears in the associations for `<vpc-id>`.

### Step 5: Check the outbound-endpoint security group and NACL egress for DNS

```bash
aws ec2 describe-security-groups --group-ids <resolver-ep-sg-id> \
  --query "SecurityGroups[].IpPermissionsEgress"
aws ec2 describe-network-acls --filters Name=association.subnet-id,Values=<ep-subnet-id> \
  --query "NetworkAcls[].Entries"
```

Expected output: the SG egress allows UDP and TCP port 53 to the target DNS server IPs; the NACL allows outbound UDP/TCP 53 to the DNS server and, because replies come back to an ephemeral port that the querying side chose, inbound UDP/TCP on those ports from it (`1024-65535` covers the ranges AWS lists).

### Step 6: Check failover record configuration and health-check status

```bash
aws route53 list-resource-record-sets --hosted-zone-id <zone-id> \
  --query "ResourceRecordSets[?Failover!=null].{Name:Name,FO:Failover,HC:HealthCheckId,Alias:AliasTarget.EvaluateTargetHealth}"
aws route53 get-health-check-status --health-check-id <health-check-id>
aws route53 test-dns-answer --hosted-zone-id <zone-id> \
  --record-name <name> --record-type A
```

Expected output: a `PRIMARY` and `SECONDARY` record exist; the primary has a `HealthCheckId` (or `EvaluateTargetHealth=true` for an ELB alias); `get-health-check-status` shows recent `Success`; `test-dns-answer` returns the value Route 53 would serve. `test-dns-answer` supports public hosted zones only: for a private zone read the answer with Step 1's `dig` from inside the VPC.

## Causes

### Cause A: VPC DNS attributes disabled
**Statement:** The querying VPC has `enableDnsSupport` and/or `enableDnsHostnames` set to false. With `enableDnsSupport` false the Amazon-provided resolver (VPC+2, `169.254.169.253`) does not resolve queries at all; with either attribute false, private hosted zone records cannot resolve.
**Chain:**
- root: VPC `enableDnsSupport`/`enableDnsHostnames` is false
- s1: the VPC+2 Amazon-provided DNS resolver is unreachable / does not serve PHZ records
- D: name resolution fails in the application
**Indicators:**
- root: [Step 2] `EnableDnsSupport.Value` or `EnableDnsHostnames.Value` is `false`.
- s1: [Step 1] the query to `169.254.169.253` gets no usable answer for the private name. AWS does not state how it fails (time-out, `SERVFAIL` or `NXDOMAIN`): Step 2 decides.
**Interventions:**
- **remediation** (root): enable both VPC DNS attributes, DNS support first (DNS hostnames can be enabled only when DNS support is on; one attribute per request). The VPC's network owner decides: the change applies to every workload in the VPC. With both on, instances with public IP addresses get public DNS hostnames and the private hosted zones associated with the VPC start to answer. Undo: the same command with `"{\"Value\":false}"` for the attribute that Step 2 showed as false.

  ```bash
  aws ec2 modify-vpc-attribute --vpc-id <vpc-id> --enable-dns-support "{\"Value\":true}"
  aws ec2 modify-vpc-attribute --vpc-id <vpc-id> --enable-dns-hostnames "{\"Value\":true}"
  ```

  **Verification:** re-run Step 2 — both values are `true`; re-run Step 1 — `dig` returns `status: NOERROR` with an answer.

### Cause B: Private hosted zone not associated with the querying VPC
**Statement:** The private hosted zone for the domain is not associated with the VPC the client queries from (wrong VPC ID or never associated), so VPC Resolver finds no matching private zone and sends the query to public DNS, which answers NXDOMAIN for a name that exists only privately.
**Chain:**
- root: PHZ is missing the association for the querying VPC
- s1: the VPC resolver has no authoritative data for the domain
- s2: resolver answers from public DNS or not at all
- D: name resolution fails (NXDOMAIN) for the private name
**Indicators:**
- root: [Step 3] the domain's PHZ is absent from `list-hosted-zones-by-vpc` output for `<vpc-id>` (a zone that reaches the VPC through a Route 53 Profile is not listed there).
- s2: [Step 1] `dig @169.254.169.253` returns `status: NXDOMAIN` for the private name, or the public answer where a public zone has the same name. `NXDOMAIN` alone does not pick this Cause: an associated zone that lacks the record returns it too (Step 3, second command).
**Interventions:**
- **remediation** (root): associate the VPC with the private hosted zone. The zone's owner and the VPC's network owner decide: from then on every workload in the VPC gets the zone's answers for its namespace, and a name the zone lacks returns `NXDOMAIN` instead of its public answer (unless public DNS fallback is on for the zone). Undo: `aws route53 disassociate-vpc-from-hosted-zone` with the same two options. A zone created by another account needs that account's authorization first; that is a grant, its owner decides it, and this runbook gives no command for it.

  ```bash
  aws route53 associate-vpc-with-hosted-zone --hosted-zone-id <zone-id> \
    --vpc VPCRegion=<region>,VPCId=<vpc-id>
  ```

  **Verification:** re-run Step 3 — the PHZ now appears for `<vpc-id>`; re-run Step 1 — the private record resolves with `status: NOERROR`.

### Cause C: Resolver forwarding rule misconfigured or not associated with the VPC
**Statement:** The conditional-forwarding rule for the domain is missing, points at the wrong target DNS IPs, references a non-operational outbound endpoint, or is not associated with the querying VPC, so queries for the forwarded domain are never delivered to the authoritative on-prem/peer DNS server.
**Chain:**
- root: forwarding rule is misconfigured or unassociated for the domain in `<vpc-id>`
- s1: queries for the domain are not forwarded to the correct target DNS servers
- s2: the client gets no usable answer for the name
- D: name resolution fails for the forwarded domain
**Indicators:**
- root: [Step 4] no `FORWARD` rule for the domain is associated with `<vpc-id>`, or its `TargetIps`/`ResolverEndpointId` is wrong / not `OPERATIONAL`.
- s2: [Step 1] `dig` for the forwarded domain gets an error status, no reply, or, with no rule associated, whatever public DNS answers. None of these picks this Cause over Cause D: Step 4 against Step 5 decides.
**Interventions:**
- **remediation** (root): correct the rule's target IPs if Step 4 shows them wrong, then associate the rule with the VPC if it is not. The rule's owner (network/DNS team) decides: a rule serves every VPC it is associated with. Undo: `update-resolver-rule` with the saved `TargetIps`; `disassociate-resolver-rule` for an association made here.

  ```bash
  aws route53resolver get-resolver-rule --resolver-rule-id <rule-id>   # save TargetIps
  # only if the targets are wrong (the whole TargetIps list is overwritten):
  aws route53resolver update-resolver-rule --resolver-rule-id <rule-id> \
    --config 'TargetIps=[{Ip=<dns-ip-1>,Port=53},{Ip=<dns-ip-2>,Port=53}]'
  # only if the rule is not associated:
  aws route53resolver associate-resolver-rule \
    --resolver-rule-id <rule-id> --vpc-id <vpc-id> --name <assoc-name>
  ```

  **Verification:** re-run Step 4 — the rule shows correct `TargetIps` and appears in associations for `<vpc-id>`; re-run Step 1 — the forwarded name resolves with `status: NOERROR`.
- **defensive_fix** (s2): a Resolver forwarding rule takes precedence over a private hosted zone for the same domain name. If Step 4 shows such a rule on the VPC and the PHZ is the intended source, the rule's owner can disassociate it. First list what is hit: `aws route53resolver get-resolver-rule --resolver-rule-id <overlapping-rule-id>` (`DomainName`, `TargetIps`). **Risk:** Resolver stops forwarding that domain for every workload in the VPC: names only the on-premises DNS servers know stop resolving. Not run without the rule owner's agreement. Undo: `associate-resolver-rule` with the same IDs.

  ```bash
  aws route53resolver disassociate-resolver-rule --resolver-rule-id <overlapping-rule-id> --vpc-id <vpc-id>
  ```

  **Verification:** re-run Step 4 — no conflicting `FORWARD` rule shadows the PHZ domain; re-run Step 1 — the PHZ name resolves locally.

### Cause D: Outbound-endpoint security group or NACL blocks port 53
**Statement:** The security group on the outbound Resolver endpoint (or the subnet NACL) does not permit UDP/TCP port 53 egress to the target DNS servers and inbound ephemeral-port replies, so forwarded DNS queries are dropped on the path to the authoritative server.
**Chain:**
- root: SG egress or NACL blocks UDP/TCP 53 to the target DNS server (and ephemeral replies)
- s1: forwarded DNS packets are dropped on the network path
- s2: VPC Resolver gets no answer from any target IP
- D: name resolution fails for the forwarded domain
**Indicators:**
- root: [Step 5] SG `IpPermissionsEgress` has no rule allowing UDP/TCP port 53 to the target DNS IPs, or NACL lacks the ephemeral inbound range.
- s2: [Step 1] `dig` for the forwarded domain gets an error status or no reply, often slowly. Cause C can look the same: Step 5 decides. Where target name server metrics are turned on for the outbound endpoint (off by default), `TimeoutQueries` counts the queries that timed out at each target IP.
**Interventions:**
- **remediation** (root): the fix is an egress rule on the outbound endpoint's security group that allows UDP and TCP port 53 to the target DNS servers (for a NACL: outbound 53 to them and, from them, inbound on the ephemeral ports, 1024-65535). That opens a network path, and the owner of the security group or NACL (the VPC's network security owner) decides and makes the change. This runbook gives no command that adds a security-group or network-ACL rule. Hand the owner:
  - the Step 5 output (current egress rules and NACL entries) and the security group ID;
  - the rule's `TargetIps` from Step 4: the destinations the rule has to cover, and nothing wider.

  ```bash
  aws route53resolver get-resolver-rule --resolver-rule-id <rule-id> \
    --query "ResolverRule.TargetIps"
  aws ec2 describe-security-groups --group-ids <resolver-ep-sg-id> \
    --query "SecurityGroups[].IpPermissionsEgress"
  ```

  **Risk:** everything that uses the same security group gains the path; NACL entries are processed in ascending rule number, so a new entry can shadow or be shadowed by an existing one.

  **Verification:** after the owner's change, re-run Step 5 — egress shows UDP and TCP `ToPort: 53` to the DNS servers; re-run Step 1 — the forwarded name resolves with `status: NOERROR`.

### Cause E: Failover record served stale because Evaluate Target Health / health check is misconfigured
**Statement:** The primary failover record has no associated health check, or its ELB alias has `EvaluateTargetHealth=false`, so Route 53 cannot detect the primary as unhealthy and keeps returning it (or, when every record is unhealthy, reverts to serving all records as a last resort).
**Chain:**
- root: primary failover record lacks a working health check / `EvaluateTargetHealth` is false
- s1: Route 53 cannot determine the primary endpoint is unhealthy
- s2: queries continue to be answered with the dead primary (no failover to secondary)
- D: clients connect to a dead endpoint (connection refused / timeout)
**Indicators:**
- root: [Step 6] the `PRIMARY` record has no `HealthCheckId` and its alias `EvaluateTargetHealth` is `false`.
- s2: [Step 6] the answer is still the primary endpoint while that endpoint is down (`test-dns-answer` for a public zone; Step 1's `dig` inside the VPC for a private one).
**Interventions:**
- **remediation** (root): let Route 53 see the primary's health: `EvaluateTargetHealth=true` on an alias primary, or a `HealthCheckId` on a non-alias one. The service's DNS owner decides: the change acts on every client of the name.

  ```bash
  aws route53 list-resource-record-sets --hosted-zone-id <zone-id> \
    --query "ResourceRecordSets[?Name=='<name>.' && Type=='A' && Failover=='PRIMARY'] | [0]" > primary-before.json
  cat primary-before.json   # the one PRIMARY record
  # non-alias primary: (.HealthCheckId="<health-check-id>") instead
  jq '{Changes:[{Action:"UPSERT",ResourceRecordSet:(.AliasTarget.EvaluateTargetHealth=true)}]}' \
    primary-before.json > failover-records.json
  aws route53 change-resource-record-sets --hosted-zone-id <zone-id> \
    --change-batch file://failover-records.json
  ```

  **Risk:** `UPSERT` replaces the whole record set with the file's values; if the health check or alias target is failing, Route 53 answers with the secondary at once. Resolvers keep an old answer for its TTL. Undo: `UPSERT` the record in `primary-before.json`. **Verification:** re-run Step 6 — primary shows a `HealthCheckId`/`EvaluateTargetHealth=true`.
- **mitigation** (s2): the service's DNS owner can delete the dead primary record, and decides and makes that change; this runbook gives no command that deletes a failover record (AWS does not say what is answered when only the secondary is left). Save the records first: `aws route53 list-resource-record-sets --hosted-zone-id <zone-id> --query "ResourceRecordSets[?Name=='<name>.' && Failover!=null]" > failover-before.json`. A `DELETE` must carry the record's values exactly as saved; the only undo is a `CREATE` with them.

  **Risk:** every client of the name is moved, no failover is left, resolvers keep the old answer for its TTL. **Duration:** until the health-check fix lands. **Verification:** re-run Step 1 — `dig` returns only the secondary endpoint.

### Cause Z: Unidentified
**Statement:** None of the known causes match; the resolution failure stems from an unmodeled factor (DNSSEC validation failure, Resolver query throttling, DNS Firewall rule block, propagation delay, or an upstream authoritative-server fault).
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the networking/DNS SME.

  ```bash
  TS=$(date +%Y%m%d-%H%M%S)
  { dig +trace <name>; dig <name> @169.254.169.253;
    aws route53resolver list-resolver-endpoints;
    aws route53resolver list-resolver-rules;
    aws route53resolver list-resolver-rule-associations --filters Name=VPCId,Values=<vpc-id>;
    aws route53 list-resource-record-sets --hosted-zone-id <zone-id>;
    aws cloudwatch get-metric-statistics --namespace AWS/Route53Resolver \
      --metric-name EndpointHealthyENICount --start-time "$(date -u -d '-1 hour' +%FT%TZ)" \
      --end-time "$(date -u +%FT%TZ)" --period 300 --statistics Minimum \
      --dimensions Name=EndpointId,Value=<endpoint-id>;
  } > route53-diag-$TS.txt 2>&1
  ```

  **Risk:** read-only snapshot, no production impact. `dig +trace` queries the root and authoritative servers itself, so it shows nothing of a private hosted zone or a forwarding rule; `date -d` is GNU date. **Duration:** N/A. **Verification:** `route53-diag-$TS.txt` is non-empty and attached to the escalation ticket.

## Prevention

- Enforce `enableDnsSupport=true` and `enableDnsHostnames=true` as part of VPC provisioning (Terraform/CloudFormation guardrails); audit with a scheduled `aws ec2 describe-vpc-attribute` check or a custom AWS Config rule (the list of AWS managed rules has none for these attributes).
- Manage PHZ-to-VPC associations and Resolver rule associations as code so a new VPC is never left unassociated; review overlapping FORWARD-rule vs PHZ domains (the rule wins) before deploy.
- Pin outbound-endpoint SG and subnet NACL rules (UDP/TCP 53 egress + ephemeral inbound) in IaC and protect them from drift.
- Enable Resolver query logging (`aws route53resolver create-resolver-query-log-config`, then associate the configuration with each VPC: `AssociateResolverQueryLogConfig`) to a CloudWatch Logs group so SERVFAIL/NXDOMAIN patterns are queryable. The destination must allow the delivery, the logs are charged, and answers served from the resolver's cache are not logged.
- Alarm on `AWS/Route53Resolver` `EndpointHealthyENICount < IpAddressCount` and on Route 53 health-check `HealthCheckStatus` flapping; alarm on `InboundQueryVolume`/`OutboundQueryVolume` anomalies.
- For failover records: always pair a PRIMARY (`EvaluateTargetHealth=true` or a dedicated health check) with a SECONDARY; AWS's failover procedure sets Evaluate Target Health to Yes on both alias records, and a secondary with no health check is always served when the primary is unhealthy. Never leave empty target groups behind an ELB alias (a target group with no registered targets is treated as unhealthy).

## Sources

- [Route 53 fix dns resolution private zone](https://www.repost.aws/knowledge-center/route-53-fix-dns-resolution-private-zone) — further reading, not a source of this runbook's claims: private hosted zone resolution.
- [Route 53 fix dns resolution resolver](https://repost.aws/knowledge-center/route-53-fix-dns-resolution-resolver) — further reading, not a source of this runbook's claims: Resolver endpoints.
- [Route 53 resolver rules vpc](https://repost.aws/knowledge-center/route-53-resolver-rules-vpc) — further reading, not a source of this runbook's claims: Resolver rules.
- [Considerations when working with a private hosted zone](https://docs.aws.amazon.com/Route53/latest/DeveloperGuide/hosted-zone-private-considerations.html) — the two VPC DNS attributes, public DNS when no private zone matches, NXDOMAIN for a name the zone lacks, rule-over-PHZ precedence.
- [Values for outbound endpoints](https://docs.aws.amazon.com/Route53/latest/DeveloperGuide/resolver-forwarding-outbound-queries-endpoint-values.html) — the endpoint's security group must allow TCP and UDP outbound on the DNS port.
- [Custom network ACLs](https://docs.aws.amazon.com/vpc/latest/userguide/custom-network-acl.html) — a rule for response traffic on the client's ephemeral ports, and their ranges.
- [List resolver rules](https://docs.aws.amazon.com/cli/latest/reference/route53resolver/list-resolver-rules.html) — `aws route53resolver list-resolver-rules` filters (DomainName, Name, ResolverEndpointId, Status, Type) and output fields.
- [Dns failover determining health of endpoints](https://docs.aws.amazon.com/Route53/latest/DeveloperGuide/dns-failover-determining-health-of-endpoints.html) — health check determination; ELB Evaluate Target Health behavior, empty target group = unhealthy.
- [Dns failover problems](https://docs.aws.amazon.com/Route53/latest/DeveloperGuide/dns-failover-problems.html) — "all records unhealthy" last-resort behavior (Route 53 reverts to treating all as healthy).
- [Resource record sets values failover alias](https://docs.aws.amazon.com/Route53/latest/DeveloperGuide/resource-record-sets-values-failover-alias.html) — failover alias values; Evaluate Target Health and health-check behaviour.
- [Monitoring resolver with cloudwatch](https://docs.aws.amazon.com/Route53/latest/DeveloperGuide/monitoring-resolver-with-cloudwatch.html) — `AWS/Route53Resolver` metrics (healthy/OPERATIONAL ENIs, inbound/outbound query volume).
- [List resource record sets](https://docs.aws.amazon.com/cli/latest/reference/route53/list-resource-record-sets.html) — `aws route53 list-resource-record-sets`, `test-dns-answer`, alias-record health semantics.
- [Resolver query logging](https://docs.aws.amazon.com/Route53/latest/DeveloperGuide/resolver-query-logs.html) — Resolver query logging destinations (CloudWatch Logs log group, S3, Firehose) and logged values including the DNS response code (`NoError`/`ServFail`) — grounds the Prevention step enabling query logging to CloudWatch Logs so response-code patterns are queryable.
