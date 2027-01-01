---
id: "aws-alb-504-timeout"
title: "AWS ALB 504 Gateway Timeout"
domain: networking
service: aws-alb
symptom_class: [timeout]
severity: high
scope: global
version: "2.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [aws, alb, "504", gateway-timeout, load-balancer, idle-timeout, target-group]
difficulty: intermediate
---

## Symptom Recognition

- HTTP 504 responses received by clients behind an AWS Application Load Balancer
- CloudWatch metric `HTTPCode_ELB_504_Count` shows non-zero `Sum` in `AWS/ApplicationELB` namespace
- ALB access logs contain entries where `elb_status_code` (field 9) is `504`
- `target_status_code` (field 10) is `-` and `target_processing_time` (field 7) is `-1` when the ALB timed out waiting for the target
- `target_status_code` is `504` when the target itself generated the error (shifts investigation to the application layer)
- CloudWatch `TargetResponseTime` p99 approaching or exceeding the configured idle timeout value
- `TargetConnectionErrorCount` metric showing non-zero `Sum` when the ALB cannot establish TCP connections to targets
- `UnHealthyHostCount` equal to the number of registered targets does not explain a 504 by itself: a target group with only unhealthy targets still receives requests (the load balancer fails open), and a target group with no registered targets, or only unused ones, gives 503
- An HTTP 502 or 503 is not this runbook: AWS lists their causes apart (502 for a target keep-alive shorter than the idle timeout, a refused connection, or a Lambda function that fails, times out or is throttled; 503 for a target group without usable targets) in "Troubleshoot your Application Load Balancers" (Sources)

## Applicability

- All AWS ALB deployments in any region; covers EC2, ECS, and IP-based targets. For a Lambda target AWS lists one cause of a 504, the Lambda service not answering the connection: see Cause Z
- Required permissions for the diagnostic steps: `elasticloadbalancing:Describe*`, `cloudwatch:GetMetricStatistics`, `ec2:DescribeSecurityGroups`, `ec2:DescribeNetworkAcls`. The Interventions that change a setting need `elasticloadbalancing:ModifyLoadBalancerAttributes` as well
- Read access to the ALB access log S3 bucket if logging is enabled
- AWS CLI v2 with credentials configured, or AWS Console access. The `date -u -d '1 hour ago'` form in the metric commands is GNU date (Linux); on macOS/BSD use `date -u -v-1H`
- Targets accessible from a bastion host or SSM Session Manager for direct connectivity tests

## Diagnostic Steps

### Step 1: Confirm the 504 origin using access logs

```bash
# List recent log files in the configured S3 bucket
aws s3 ls s3://<logging-bucket>/<prefix>/AWSLogs/<account-id>/elasticloadbalancing/<region>/$(date +%Y/%m/%d)/ --recursive | tail -5

# Download and decompress the most recent log
aws s3 cp s3://<logging-bucket>/<path>.log.gz /tmp/alb.log.gz && gunzip /tmp/alb.log.gz

# Extract 504 entries: field 6=request_processing_time, field 7=target_processing_time,
# field 9=elb_status_code, field 10=target_status_code; $14 is the URL inside the quoted request line (field 13)
awk '$9 == 504 {print $6, $7, $9, $10, $14}' /tmp/alb.log | head -20
```

Expected output: When `target_processing_time` (field 7) is `-1` and `target_status_code` (field 10) is `-`, the ALB never received a response from the target — the timeout is ALB-side. If `request_processing_time` (field 6) is also `-1`, no TCP connection to the target was established within the 10-second connection timeout (Cause B or C); if field 6 is a time, the request was sent and the target did not respond before the idle timeout (Cause A). When `target_status_code` is `504`, the target itself returned the error and the problem is in the application layer.

### Step 2: Check the ALB idle timeout value

```bash
aws elbv2 describe-load-balancer-attributes \
  --load-balancer-arn <alb-arn> \
  --query "Attributes[?Key=='idle_timeout.timeout_seconds'].Value" \
  --output text
```

Expected output: a number — default is `60`. If the application has endpoints that legitimately take longer than this value (report generation, batch processing), the ALB returns 504 before the target finishes. A value already much higher than 60 suggests a previous workaround was applied.

### Step 3: Check target health status

```bash
# Per-target health with failure reason codes
aws elbv2 describe-target-health \
  --target-group-arn <target-group-arn>

# CloudWatch unhealthy host count over the past hour
aws cloudwatch get-metric-statistics \
  --namespace AWS/ApplicationELB \
  --metric-name UnHealthyHostCount \
  --dimensions Name=TargetGroup,Value=<tg-suffix> Name=LoadBalancer,Value=<alb-suffix> \
  --statistics Maximum \
  --period 300 \
  --start-time $(date -u -d '1 hour ago' +%Y-%m-%dT%H:%M:%S) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%S)
```

Expected output: at least one target with `State: healthy`. If all targets show `unhealthy`, the load balancer fails open and routes requests to all of them regardless of health, so a 504 then comes from whatever keeps the targets from answering: continue with Steps 4 to 7. The `Reason` field (e.g., `Target.Timeout`, `Target.FailedHealthChecks`) narrows the sub-cause. No registered targets, or only targets in state `unused`, gives 503, not 504.

### Step 4: Measure target response time

```bash
aws cloudwatch get-metric-statistics \
  --namespace AWS/ApplicationELB \
  --metric-name TargetResponseTime \
  --dimensions Name=LoadBalancer,Value=<alb-suffix> \
  --extended-statistics p99 \
  --period 300 \
  --start-time $(date -u -d '1 hour ago' +%Y-%m-%dT%H:%M:%S) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%S)
```

Expected output: p99 `TargetResponseTime` well below the idle timeout from Step 2. If p99 approaches the idle timeout, slow targets are the likely cause of the 504s. The metric is the time until the target starts to send response headers, so a request the load balancer gave up on adds no datapoint: the p99 can stay under the idle timeout while requests time out (rule of thumb; check the access log of Step 1 for those).

### Step 5: Check target TCP connection errors

```bash
aws cloudwatch get-metric-statistics \
  --namespace AWS/ApplicationELB \
  --metric-name TargetConnectionErrorCount \
  --dimensions Name=LoadBalancer,Value=<alb-suffix> \
  --statistics Sum \
  --period 300 \
  --start-time $(date -u -d '1 hour ago' +%Y-%m-%dT%H:%M:%S) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%S)
```

Expected output: an empty `Datapoints` list (the metric is reported only when it is non-zero, so no datapoints means no connection errors). A non-zero value means the ALB cannot establish TCP connections to targets: the attempt got no answer within the 10-second connection timeout (backlog full, a network rule blocking the port: 504) or was refused (target process not listening: the client sees 502, not 504). The metric does not apply to Lambda targets.

### Step 6: Verify security groups and subnet NACLs

```bash
# Check target security group allows inbound from ALB security group on target port
aws ec2 describe-security-groups --group-ids <target-sg-id> \
  --query "SecurityGroups[].IpPermissions[]"

# Check the target subnet's NACL: inbound on the target port, outbound on ephemeral ports (1024-65535) back to the ALB
aws ec2 describe-network-acls \
  --filters "Name=association.subnet-id,Values=<target-subnet-id>" \
  --query "NetworkAcls[].Entries[]"
```

Expected output: target security group has an inbound rule permitting traffic from the ALB security group on the target port (the port the targets listen on, not the ALB listener's) and, if it differs, on the health check port. Subnet NACLs must allow both inbound on the target port and outbound on ephemeral ports (1024-65535). A missing NACL outbound rule for ephemeral ports silently drops responses from targets back to the ALB.

### Step 7: Test target directly (bypass ALB)

```bash
# From within the VPC via bastion or SSM session
time curl -v http://<target-private-ip>:<port>/health

# Measure connection and TTFB for slow endpoints
time curl -o /dev/null -s \
  -w "connect: %{time_connect}s\nttfb: %{time_starttransfer}s\ntotal: %{time_total}s\n" \
  http://<target-private-ip>:<port>/slow-endpoint
```

Expected output: successful response with total time well below the idle timeout. If the target responds slowly or fails when accessed directly, the problem is the application. If the target responds quickly directly but times out through the ALB, the problem is in the network path or ALB configuration.

## Causes

### Cause A: Target response exceeds ALB idle timeout

**Statement:** The target application does not return response headers before the ALB idle timeout expires, causing the ALB to close the connection and return 504.

**Chain:**
- root: a target endpoint is slow (long DB queries, unguarded downstream calls, large serialization, or GC pauses) and does not emit any response byte quickly
- s1: the ALB idle timeout (default 60s) elapses while the ALB waits for the first response byte from the target
- s2: the ALB closes the target connection without having received a response
- D: the ALB returns HTTP 504 to the client (points at Symptom Recognition)

**Indicators:**
- root: [Step 4] p99 `TargetResponseTime` approaches or exceeds the idle timeout value from Step 2
- s2: [Step 1] `target_processing_time` (field 7) is `-1`, `target_status_code` is `-`, and `request_processing_time` (field 6) is not `-1`: the request was sent to a target that did not answer within the idle timeout. With field 6 also `-1` the connection to the target was never made (Cause B or C)

**Interventions:**
- **remediation** (root): Identify and optimize the slowest endpoints; apply connection-level timeouts in the application for all downstream calls.

  ```bash
  # Identify the slowest endpoints from ALB access logs
  # field 7 = target_processing_time; the request line (field 13) is quoted and holds spaces,
  # so split on blanks its URL is awk's $14 ($13 is the method with a leading quote)
  awk '$7 > 5 && $9 != 504 {print $7, $14}' /tmp/alb.log | sort -rn | head -20
  ```

  Profile and optimize the slow endpoints (query optimization, async offloading, caching). Endpoint optimization is application-scoped; no ALB restart required.

  **Verification:** Monitor `HTTPCode_ELB_504_Count` Sum and `TargetResponseTime` p99 in CloudWatch for 15 minutes after optimization. Both metrics should trend to zero/below threshold.
- **mitigation** (s1): Raise the ALB idle timeout above its current value so slow targets are not cut off while the application is optimized. Read the current value from Step 2 and note it: a value below it cuts off requests that complete today.

  ```bash
  # <new-value>: above the current value from Step 2 and above the slowest legitimate response; valid range 1-4000
  aws elbv2 modify-load-balancer-attributes \
    --load-balancer-arn <alb-arn> \
    --attributes Key=idle_timeout.timeout_seconds,Value=<new-value>
  ```

  **Risk:** The setting applies to every client and target connection of this load balancer, so the load balancer's owner decides it. It is a temporary measure: it does not fix slow targets, and idle connections are held longer on the load balancer and on the targets. **Duration:** Revert to the value noted from Step 2 (not to a fixed 60) after optimizing the target application. **Verification:** `HTTPCode_ELB_504_Count` Sum drops while optimization proceeds.

### Cause B: ALB cannot establish TCP connection to target

**Statement:** The ALB cannot complete a TCP handshake to the target within the 10-second connection timeout because the target does not answer the connection attempt: the connection backlog is full, the target is overloaded or gone, or a security group blocks the port.

**Chain:**
- root: the target does not answer on the registered port (OS connection backlog exhausted under load, a wrong port that is filtered, or the target security group blocks inbound from the ALB). A target that refuses the connection outright (nothing listening on the port: TCP RST) gives HTTP 502, not 504
- s1: the ALB's TCP handshake to the target fails and `TargetConnectionErrorCount` increments
- s2: the ALB cannot forward the HTTP request to any target
- D: the ALB returns HTTP 504 (points at Symptom Recognition)

**Indicators:**
- s1: [Step 5] `TargetConnectionErrorCount` Sum is non-zero
- root: [Step 7] direct `curl` to the target IP and port times out at connect (a refused connection points to a 502, not to this Cause)

**Interventions:**
- **remediation** (root): Ensure the application process is running and bound to the correct port; fix a misconfigured target group port; scale out if the backlog is exhausted.

  ```bash
  # Confirm the application process is listening on the expected port (run on target via SSM)
  ss -tlnp | grep <port>
  ```

  **Verification:** `TargetConnectionErrorCount` Sum drops to 0 in CloudWatch; `describe-target-health` shows targets as healthy.
- **mitigation** (root): Verify the registered port, and have the missing ALB-to-target rule added by the owner of the target security group. An inbound allow rule changes what may reach the targets. This runbook gives no command that adds or changes a security group rule.

  ```bash
  # Verify registered target port matches what the application listens on
  aws elbv2 describe-target-groups --target-group-arns <target-group-arn> \
    --query "TargetGroups[].{Port:Port,Protocol:Protocol,HealthCheckPort:HealthCheckPort}"
  ```

  Hand the owner the Step 6 listing of the target security group's inbound rules, the ALB's security group ID, the target port from the command above and the health check port. The change, in words: one inbound TCP rule on the target security group whose source is the ALB's security group (not a CIDR range), for the target port and, if it differs, the health check port. **Risk:** everything that carries the ALB's security group can then reach the targets on those ports; nothing else is opened and no connection is interrupted. To undo it, the owner removes that rule. **Duration:** the rule stays until the owner removes it. **Verification:** after the owner's change, Step 6 shows the rule and `TargetConnectionErrorCount` returns no non-zero datapoints.

### Cause C: Subnet NACL blocks ephemeral port return traffic

**Statement:** The subnet Network ACL does not allow outbound traffic on ephemeral ports (1024–65535) from target subnets back to ALB nodes, silently dropping TCP responses.

**Chain:**
- root: the target subnet NACL is missing or denying an outbound ALLOW rule for TCP ephemeral ports (1024–65535) toward the ALB subnets
- s1: because NACLs are stateless, target HTTP responses (destined to an ALB-chosen ephemeral port) are silently dropped at the subnet boundary
- s2: the ALB never receives the target response and its wait times out
- D: the ALB returns HTTP 504 (points at Symptom Recognition)

**Indicators:**
- root: [Step 6] NACL entries show no outbound `ALLOW` rule covering TCP ports 1024–65535 toward ALB subnets
- s1: [Step 7] direct curl to the target succeeds but traffic through the ALB times out
- s1: [Step 5] `TargetConnectionErrorCount` does not separate this Cause from Cause B: it counts every connection to a target that was not established, whatever dropped the packets. The NACL listing of Step 6 is what separates the two

**Interventions:**
- **remediation** (root): the fix is an outbound allow rule for the ephemeral ports in the target subnets' network ACL and, in the ALB subnets' ACL, the matching inbound rule. A network ACL allow rule changes what traffic may leave or enter a subnet, and the VPC's network owner decides and makes the change. This runbook gives no command that creates, replaces or deletes a network ACL entry. Hand the owner:
  - the Step 6 listing for each target subnet and the same listing for each ALB subnet (`RuleNumber`, `Egress`, `RuleAction`, `PortRange`, `CidrBlock`);
  - the CIDR blocks of the ALB subnets and of the target subnets, and the target port.

  ```bash
  aws ec2 describe-network-acls \
    --filters "Name=association.subnet-id,Values=<target-subnet-id>,<alb-subnet-id>" \
    --query "NetworkAcls[].{Id:NetworkAclId,Subnets:Associations[].SubnetId,Entries:Entries}"
  ```

  The change, in words: in the target subnets' ACL an outbound `allow` for TCP 1024-65535 to the ALB subnets; in the ALB subnets' ACL an inbound `allow` for the same ports from the target subnets. **Risk:** rules are evaluated from the lowest number and the first match decides, so the new entry has no effect behind a `deny` that matches the same traffic, and a `deny` it is placed before no longer covers that traffic; an ACL applies to every subnet associated with it, not only the targets'. To undo it, the owner deletes the entry.

  **Verification:** after the owner's change, Step 6 shows the entry and `HTTPCode_ELB_504_Count` returns no non-zero datapoints. Confirm with a few `curl` requests through the ALB DNS name.

### Cause Z: Unidentified

**Statement:** None of Causes A to C fits the 504. AWS lists three more causes of a 504; the Intervention names them, and this runbook has no procedure for them.

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot (enable ALB access logs, collect CloudWatch metric screenshots for the incident window, target group ARN, and access log fields 6–10, 13, 25) and escalate to the SME / AWS Support. Say in the ticket which of AWS's three other causes of a 504 the evidence allows:
  - the target sends a `Content-Length` larger than the body, and the load balancer times out waiting for the missing bytes;
  - the TLS handshake with an HTTPS target takes longer than 10 seconds (look at the `TargetTLSNegotiationErrorCount` metric);
  - the target is a Lambda function and the Lambda service did not answer the connection (access log `error_reason`, field 25, `LambdaConnectionTimeout`; metric `LambdaInternalError`).

  ```bash
  # Current access log settings (access_logs.s3.enabled, .bucket, .prefix)
  aws elbv2 describe-load-balancer-attributes --load-balancer-arn <alb-arn> \
    --query "Attributes[?starts_with(Key,'access_logs')]"
  ```

  Only where they are off:

  ```bash
  # Enable ALB access logs
  aws elbv2 modify-load-balancer-attributes \
    --load-balancer-arn <alb-arn> \
    --attributes Key=access_logs.s3.enabled,Value=true \
                 Key=access_logs.s3.bucket,Value=<bucket-name> \
                 Key=access_logs.s3.prefix,Value=alb-logs
  ```

  **Risk:** Low, and the load balancer's owner decides — enabling access logs does not affect production traffic; the log objects are charged as S3 storage. The bucket must be in the load balancer's Region and already carry a bucket policy that lets Elastic Load Balancing write to it, or the call is refused; the bucket's owner adds that policy (this runbook gives no command that writes a bucket policy). If access logs are already enabled, do not run the command: it would move them to another bucket and prefix. **Duration:** A log file is published per load balancer node every 5 minutes. **Verification:** Escalation path opened; access logs enabled for future diagnosis.

## Prevention

1. **Enable ALB access logs** — Access logs are disabled by default. Enable them to an S3 bucket immediately after provisioning the ALB. The `target_processing_time` and `target_status_code` fields are essential for 504 root cause analysis and are unavailable without them.

2. **Alert on HTTPCode_ELB_504_Count** — Create a CloudWatch alarm on `HTTPCode_ELB_504_Count` Sum > 10 in a 5-minute window. Route to your incident channel. Use a short evaluation period (1–2 data points) to catch bursts early.

3. **Alert on TargetResponseTime p99** — Set a CloudWatch alarm when p99 `TargetResponseTime` exceeds 80% of the ALB idle timeout. This provides early warning before timeouts begin.

4. **Monitor UnHealthyHostCount with Minimum statistic** — Alarm on `UnHealthyHostCount` Minimum > 0 for more than one data point. Using Minimum detects when every ALB node and AZ considers a target unhealthy. Unhealthy targets are a warning, not the 504 itself: when every target is unhealthy the load balancer still routes to all of them.

5. **Apply explicit downstream timeouts in the target application** — All downstream calls (database, external APIs, file I/O) must have timeouts shorter than the ALB idle timeout. A single unguarded slow dependency consumes the full idle timeout budget.

6. **Use Auto Scaling with response time targets** — Configure Auto Scaling using a target tracking policy on `RequestCountPerTarget` or `TargetResponseTime` so that capacity scales out before targets become overloaded and slow.

7. **Keep cross-zone load balancing on** — For an Application Load Balancer cross-zone load balancing is on at the load balancer level and cannot be changed there; it can be turned off per target group (`load_balancing.cross_zone.enabled` = `false` in the target group attributes). Leave target groups at the default `use_load_balancer_configuration` unless every zone has enough target capacity of its own.

8. **Tune deregistration delay for in-flight requests** — Set the target group `deregistration_delay.timeout_seconds` to at least the application's maximum request duration so in-flight requests complete before a target is removed from the pool during deployments or scale-in.

9. **Set up Athena over access logs for incident analysis** — Create an Athena table over the ALB access log S3 bucket so that during incidents, SQL queries can aggregate 504s by URL, target IP, and time window without downloading individual log files.

## Sources

- [AWS: Troubleshoot your Application Load Balancers](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-troubleshooting.html) — Priority 1. Official AWS documentation covering all HTTP 504 causes: connection timeout, idle timeout, NACL blocking ephemeral ports, Content-Length mismatch, Lambda connection timeout, and SSL handshake timeout.
- [AWS: CloudWatch Metrics for Application Load Balancers](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-cloudwatch-metrics.html) — Priority 1. Reference for metric names, namespaces, dimensions, and recommended statistics for HTTPCode_ELB_504_Count, TargetResponseTime, UnHealthyHostCount, and TargetConnectionErrorCount.
- [AWS: Access Logs for Application Load Balancers](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-access-logs.html) — Priority 1. Defines all access log fields by position including elb_status_code (9), target_status_code (10), target_processing_time (7), and the semantics of `-1` and `-` values used for 504 diagnosis.
