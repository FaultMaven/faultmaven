---
id: "lambda-timeout"
title: "AWS Lambda Function Timeout"
domain: compute
service: aws-lambda
symptom_class: [timeout, latency]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [aws, lambda, serverless, cold-start, vpc, provisioned-concurrency]
difficulty: intermediate
---

## Symptom Recognition

- CloudWatch Logs show `Task timed out after X.XX seconds` in the function's log group; in Lambda's newer log format that line is absent and the `REPORT` line ends with `Status: timeout`
- REPORT line shows `Duration` equal to the configured `Timeout` value (e.g., `Duration: 15000.00 ms` when timeout is 15 s)
- Lambda `Errors` CloudWatch metric spikes; corresponding `Throttles` metric may also increase if retries pile up
- API Gateway, ALB, or EventBridge callers receive 5xx errors at the same rate as timeouts
- `INIT_START` present in logs before `Task timed out` — the timeout hit a cold start (Cause A only if Init overran its own 10-second limit; otherwise read the other Causes first)
- X-Ray traces show a subsegment (HTTP call, DB query, SDK call) that does not return before the trace terminates

## Applicability

- Applies to all Lambda runtimes (Python, Node.js, Java, Go, .NET, Ruby, custom runtimes) in any AWS region
- Required IAM permissions: `lambda:GetFunctionConfiguration`, `lambda:UpdateFunctionConfiguration`, `lambda:InvokeFunction`, `logs:StartQuery`, `logs:GetLogEvents`, `logs:DescribeLogStreams`, `cloudwatch:GetMetricStatistics`
- For VPC-connected functions: add `ec2:DescribeSubnets`, `ec2:DescribeRouteTables`, `ec2:DescribeNatGateways`, `ec2:DescribeVpcEndpoints`
- Commands are written for AWS CLI v2 (v1 has no `--cli-binary-format`; drop that option there). Shell snippets use GNU `date -d` (Linux); on macOS/BSD use `date -v-1H +%s` and the like
- Also needed: `lambda:GetFunction`, `lambda:GetFunctionConcurrency`, `lambda:GetPolicy`, `lambda:ListEventSourceMappings`, `logs:GetQueryResults`, `xray:GetTraceSummaries`, `xray:BatchGetTraces`; for the Interventions the matching write actions (`lambda:PublishVersion`, `lambda:PutProvisionedConcurrencyConfig`, `lambda:PutFunctionConcurrency`, `lambda:DeleteFunctionConcurrency`, `lambda:RemovePermission`, `lambda:UpdateEventSourceMapping`)
- Configurable timeout range: 1 second to 1,800 seconds (30 minutes); default is 3 seconds

## Diagnostic Steps

### Step 1: Retrieve timeout and memory configuration

```bash
aws lambda get-function-configuration \
  --function-name my-function \
  --query '{Timeout:Timeout,MemorySize:MemorySize,Runtime:Runtime,VpcConfig:VpcConfig}'
```

Expected output: JSON with `Timeout` (seconds), `MemorySize` (MB), runtime identifier, and `VpcConfig` (empty object if not VPC-attached).

### Step 2: Inspect recent log stream REPORT lines

```bash
STREAM=$(aws logs describe-log-streams \
  --log-group-name /aws/lambda/my-function \
  --order-by LastEventTime --descending --limit 1 \
  --query 'logStreams[0].logStreamName' --output text)

aws logs get-log-events \
  --log-group-name /aws/lambda/my-function \
  --log-stream-name "$STREAM" \
  --limit 100 \
  --query 'events[*].message' --output text
```

Expected output: Log lines including `INIT_START`, `START`, `REPORT`, any `Task timed out after` message, and `INIT_REPORT` when Init failed or timed out. The `REPORT` line shows `Duration`, `Billed Duration`, `Memory Size`, `Max Memory Used`, and optionally `Init Duration`. Functions that use the JSON log format write a `platform.initStart` event instead of the `INIT_START` line.

### Step 3: Quantify cold-start frequency and init duration

```bash
QID=$(aws logs start-query \
  --log-group-name /aws/lambda/my-function \
  --start-time $(date -d '1 hour ago' +%s) \
  --end-time $(date +%s) \
  --query-string 'filter @type = "REPORT" | stats count() as invocations, count(@initDuration) as coldStarts, max(@initDuration) as maxInitMs, avg(@duration) as avgDurationMs by bin(5m)' \
  --query 'queryId' --output text)

# Repeat until "status" is "Complete"; results read while it is "Running" are partial
aws logs get-query-results --query-id "$QID"
```

Expected output: Per-5-minute rows with `invocations`, `coldStarts`, `maxInitMs`, and `avgDurationMs`. A non-zero `coldStarts` column confirms cold-start overhead is present.

### Step 4: Check memory usage versus allocation

```bash
QID=$(aws logs start-query \
  --log-group-name /aws/lambda/my-function \
  --start-time $(date -d '1 hour ago' +%s) \
  --end-time $(date +%s) \
  --query-string 'filter @type = "REPORT" | stats max(@maxMemoryUsed) as peakMemBytes, avg(@duration) as avgMs, max(@duration) as maxMs' \
  --query 'queryId' --output text)

# Repeat until "status" is "Complete"; results read while it is "Running" are partial
aws logs get-query-results --query-id "$QID"
```

Expected output: `peakMemBytes` (raw bytes), `avgMs`, `maxMs`. Divide `peakMemBytes` by 1048576 to convert to MB and compare to the `MemorySize` from Step 1.

### Step 5: Check VPC subnet IP availability

```bash
SUBNET_IDS=$(aws lambda get-function-configuration \
  --function-name my-function \
  --query 'VpcConfig.SubnetIds[]' \
  --output text)

for subnet in $SUBNET_IDS; do
  aws ec2 describe-subnets --subnet-ids "$subnet" \
    --query 'Subnets[0].{SubnetId:SubnetId,AvailableIPs:AvailableIpAddressCount,CidrBlock:CidrBlock}'
done
```

Expected output: One JSON object per subnet showing `AvailableIPs`. Values near 0 suggest IP exhaustion that can prevent Hyperplane ENI creation (a rule of thumb: AWS's pages describe the function then staying in `Pending` or failing to invoke, not `Task timed out`; check `State` and `LastUpdateStatus` in `get-function-configuration`).

### Step 6: Verify internet routing for VPC functions

```bash
SUBNET_ID=$(aws lambda get-function-configuration \
  --function-name my-function \
  --query 'VpcConfig.SubnetIds[0]' --output text)

RTB_ID=$(aws ec2 describe-route-tables \
  --filters "Name=association.subnet-id,Values=$SUBNET_ID" \
  --query 'RouteTables[0].RouteTableId' --output text)

# "None" = no explicit association: the subnet uses the VPC's main route table
if [ "$RTB_ID" = "None" ]; then
  VPC_ID=$(aws lambda get-function-configuration --function-name my-function \
    --query 'VpcConfig.VpcId' --output text)
  RTB_ID=$(aws ec2 describe-route-tables \
    --filters "Name=vpc-id,Values=$VPC_ID" "Name=association.main,Values=true" \
    --query 'RouteTables[0].RouteTableId' --output text)
fi

aws ec2 describe-route-tables --route-table-ids "$RTB_ID" \
  --query 'RouteTables[0].Routes[*].{Dest:DestinationCidrBlock,GatewayId:GatewayId,NatGatewayId:NatGatewayId}'
```

Expected output: Route table entries. A `0.0.0.0/0` route with a `NatGatewayId` confirms internet access for VPC functions. Absence of this route means the function cannot reach public endpoints; a `0.0.0.0/0` route to an internet gateway (`GatewayId` `igw-...`) does not count, because a function in a public subnet has no internet access. Repeat for every subnet in `VpcConfig.SubnetIds`.

### Step 7: Inspect X-Ray subsegment durations

```bash
aws lambda update-function-configuration \
  --function-name my-function \
  --tracing-config Mode=Active
# Until the update finishes, invocations still use the old configuration
aws lambda wait function-updated --function-name my-function

aws lambda invoke \
  --function-name my-function \
  --cli-binary-format raw-in-base64-out \
  --payload '{}' /tmp/lambda-out.json

aws xray get-trace-summaries \
  --start-time $(date -d '5 minutes ago' +%s) \
  --end-time $(date +%s) \
  --query 'TraceSummaries[*].{Id:Id,Duration:Duration,HasError:HasError}'
```

Expected output: Trace summaries. Retrieve the longest trace ID, then run `aws xray batch-get-traces --trace-ids <id>` to see per-subsegment durations identifying the specific bottleneck call. This step is not read-only: it leaves active tracing on until set back with `--tracing-config Mode=PassThrough` (the execution role needs `AWSXRayDaemonWriteAccess` or the same permissions, or no trace arrives; the role's owner decides that grant), and it runs the real handler once with an empty event; skip the `invoke` where that has side effects and wait for ordinary traffic. X-Ray samples requests, so one invocation may leave no trace.

### Step 8: Check for recursive invocation loops

```bash
aws cloudwatch get-metric-statistics \
  --namespace AWS/Lambda \
  --metric-name ConcurrentExecutions \
  --dimensions Name=FunctionName,Value=my-function \
  --start-time $(date -d '30 minutes ago' -u +%Y-%m-%dT%H:%M:%SZ) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%SZ) \
  --period 60 --statistics Maximum
```

Expected output: `Maximum` concurrency per minute. Sustained high concurrency approaching the account limit while the function is not handling external traffic indicates a recursive loop. The metric `RecursiveInvocationsDropped` above 0 means Lambda itself detected a loop and stopped it.

## Causes

### Cause A: Cold start exhausts the timeout budget

**Statement:** The Init phase (loading code, global state) overruns its own 10-second limit, so Lambda runs it again inside the first invocation, under the function timeout, leaving too little time for the handler.

**Chain:**
- root: No warm execution environment is available, so Lambda runs a full Init phase (imports, SDK clients, global init).
- s1: Init does not finish within 10 s and is re-run during the invocation (a suppressed init), which a short timeout (around 3 s) may not cover.
- s2: The handler (Invoke phase) starts with too little remaining time and cannot finish before the timeout fires.
- D: The invocation terminates with `Task timed out after X seconds` (see Symptom Recognition).

**Indicators:**
- root: [Step 2] `INIT_START`, then `Task timed out after` (or REPORT `Status: timeout`) in the same invocation (a cold start; not sufficient alone)
- s1: [Step 2] an `INIT_REPORT` line with `Status: timeout` precedes the timed-out invocation, or [Step 3] `maxInitMs` nears 10000 (Init's own limit)
- s2: [Step 3] `coldStarts` count is high relative to `invocations` (rule of thumb: above 20%)

**Interventions:**
- **mitigation** (s1): Raise the timeout to buy time while initialization is optimized.

  ```bash
  aws lambda update-function-configuration \
    --function-name my-function \
    --timeout <seconds, above Step 1's Timeout, at most 1800>
  ```

  **Risk:** Raises the maximum cost per invocation. Undo: set Step 1's `Timeout` back. **Duration:** Until initialization is optimized. **Verification:** Re-run Step 2; cold starts no longer end in a timeout.
- **remediation** (root): Eliminate cold-start init via SnapStart or provisioned concurrency (one, never both on a version).

  ```bash
  # Option 1: SnapStart (Java 11+, Python 3.12+, .NET 8+)
  aws lambda update-function-configuration \
    --function-name my-function \
    --snap-start ApplyOn=PublishedVersions
  aws lambda wait function-updated --function-name my-function
  aws lambda publish-version --function-name my-function

  # Option 2: provisioned concurrency (not on a SnapStart version)
  VERSION=$(aws lambda publish-version --function-name my-function \
    --query 'Version' --output text)
  aws lambda put-provisioned-concurrency-config \
    --function-name my-function \
    --qualifier "$VERSION" \
    --provisioned-concurrent-executions 5
  ```

  Impact: Provisioned concurrency costs continuously, whatever the traffic; size it to peak concurrency. SnapStart is billed (not on Java) per version until deleted, and reuses values created during Init (unique IDs, connections). Rollback: `aws lambda delete-provisioned-concurrency-config --function-name my-function --qualifier "$VERSION"`, or `--snap-start ApplyOn=None`.

  **Verification:** Point callers at the version or an alias of it (`$LATEST` gets neither fix), invoke that 10 times and confirm none times out and `Duration` stays below 80% of the timeout.

---

### Cause B: Downstream service latency blocks the handler

**Statement:** A downstream dependency (database, external API, or AWS service) responds slowly or not at all, causing the handler to block until the Lambda timeout fires.

**Chain:**
- root: A downstream dependency (DB, external API, or AWS service) is degraded due to high load, cold connection pools, or misconfigured DNS.
- s1: The handler makes a synchronous network call whose client timeout exceeds the Lambda timeout (or has none), so it waits indefinitely.
- s2: The function consumes execution time while blocked on the call and never reaches its response logic.
- D: The function terminates with `Task timed out after X seconds` without producing output (see Symptom Recognition).

**Indicators:**
- root: [Step 7] X-Ray subsegment for a specific downstream call (DynamoDB, RDS, HTTP) shows duration equal to total trace duration
- s1: [Step 2] Application logs show the function reaching the downstream call but no response log after it
- s2: [Symptom] Duration in REPORT line equals the configured timeout consistently across invocations

**Interventions:**
- **defensive_fix** (s1): Add explicit client-side timeouts so the call fails fast instead of consuming the whole budget.

  ```bash
  # No CLI command — add SDK timeout in application code:
  # Python boto3 example:
  # from botocore.config import Config
  # config = Config(connect_timeout=3, read_timeout=8, retries={'max_attempts': 2})
  # client = boto3.client('dynamodb', config=config)
  echo "Deploy updated function code with explicit client timeouts"
  ```

  **Verification:** After deploy, confirm timeouts surface as a specific client error rather than a silent Lambda timeout, and `Duration` drops below the configured timeout.
- **remediation** (root): Fix the degraded dependency identified via X-Ray.

  ```bash
  # After identifying the bottleneck via X-Ray, address root cause per service:
  # DynamoDB — add a GSI or enable DAX caching
  # RDS — add a read replica or connection pool (RDS Proxy)
  # External API — add circuit breaker or async offload via SQS

  # Example: RDS Proxy for a MySQL database. A new resource billed by the hour; it has no
  # effect until the database is registered (register-db-proxy-targets) and the
  # function connects to the proxy endpoint
  aws rds create-db-proxy \
    --db-proxy-name my-proxy \
    --engine-family MYSQL \
    --auth '[{"AuthScheme":"SECRETS","SecretArn":"arn:aws:secretsmanager:...","IAMAuth":"DISABLED"}]' \
    --role-arn arn:aws:iam::123456789012:role/rds-proxy-role \
    --vpc-subnet-ids subnet-abc subnet-def
  ```

  **Verification:** After deployment, run `aws xray get-trace-summaries` following 5–10 invocations and confirm no subsegment duration exceeds 50% of the Lambda timeout (a rule of thumb).

---

### Cause C: Insufficient memory causing CPU starvation

**Statement:** The function is allocated insufficient memory, resulting in proportionally low CPU that makes computation-heavy operations too slow to complete within the timeout.

**Chain:**
- root: The function is allocated low memory (128–256 MB); Lambda allocates CPU linearly with memory, so it receives only a fraction of a vCPU.
- s1: CPU-bound work (JSON parsing, compression, image processing, crypto) runs more slowly than it would with more memory.
- s2: The slow computation cannot complete within the configured timeout.
- D: The invocation terminates with `Task timed out after X seconds` (see Symptom Recognition).

**Indicators:**
- root: [Step 1] `MemorySize` is 128 or 256 MB
- s1: [Step 4] `peakMemBytes` is well below the `MemorySize` allocation (not memory-bound), yet `avgMs` is high
- s2: [Step 2] No downstream service call in logs immediately before timeout — function appears to time out inside CPU-bound code

**Interventions:**
- **mitigation** (s1): Raise memory to grant proportionally more CPU.

  ```bash
  aws lambda update-function-configuration \
    --function-name my-function \
    --memory-size <MB, above Step 1's MemorySize>
  ```

  **Risk:** Increasing memory increases per-ms cost but typically reduces total invocation duration; net cost often decreases. Undo: set Step 1's `MemorySize` back. **Duration:** Once `LastUpdateStatus` is `Successful`. **Verification:** Re-run Step 4; `avgMs` drops and no longer approaches the timeout.
- **remediation** (root): Right-size memory with Lambda Power Tuning for the optimal cost/performance point.

  ```bash
  # Use AWS Lambda Power Tuning to find the optimal memory/cost/performance trade-off
  aws stepfunctions start-execution \
    --state-machine-arn arn:aws:states:us-east-1:123456789012:stateMachine:powerTuningStateMachine \
    --input '{
      "lambdaARN": "arn:aws:lambda:us-east-1:123456789012:function:my-function",
      "powerValues": [128, 256, 512, 1024, 1769, 3008],
      "num": 20,
      "payload": "{}"
    }'
  ```

  Impact: The tuning run invokes the real function `num` times per power value with the given payload: use one without side effects. The memory size you then set applies to all later invocations. Rollback: `aws lambda update-function-configuration --function-name my-function --memory-size <MemorySize recorded in Step 1>`.

  **Verification:** After the memory increase, confirm `avgMs` from Step 4 drops clearly (40% is a rule of thumb) and no longer approaches the timeout.

---

### Cause D: VPC subnet IP exhaustion or missing NAT Gateway

**Statement:** A VPC-attached function either cannot get a Hyperplane ENI because its subnet is out of IPs, or cannot reach public endpoints because its route table has no NAT Gateway route.

**Chain:**
- root: The function is VPC-attached, so it depends on the networking of the configured subnets.
- s1: Either the subnet lacks free IPs for a Hyperplane ENI, OR the route table has no `0.0.0.0/0` route to a NAT Gateway and no VPC endpoint route.
- s2: New environments cannot be created, or outbound calls block with no path to their endpoint.
- D: The invocation terminates with `Task timed out after X seconds` (see Symptom Recognition).

**Indicators:**
- root: [Step 1] `VpcConfig.SubnetIds` is non-empty (function is VPC-attached)
- s1: [Step 5] `AvailableIPs` for a subnet is near 0 (a rule of thumb; not sufficient alone)
- s1: [Step 6] No route with `NatGatewayId` exists for `0.0.0.0/0` in the subnet route table

**Interventions:**
- **mitigation** (s1): if the calls that time out go to DynamoDB or S3 only, a gateway VPC endpoint gives them a path without a NAT gateway. It adds a route to the subnets' route table, so this runbook gives no command that creates it: the VPC's network owner decides. Hand them Step 6's output and the service name.

  ```bash
  # Read-only: the endpoints the VPC already has, and the route tables they are on
  VPC_ID=$(aws lambda get-function-configuration \
    --function-name my-function \
    --query 'VpcConfig.VpcId' --output text)
  aws ec2 describe-vpc-endpoints --filters "Name=vpc-id,Values=$VPC_ID" \
    --query 'VpcEndpoints[].{Service:ServiceName,Type:VpcEndpointType,RouteTables:RouteTableIds}'
  ```

  **Risk:** the commands only read. Gateway endpoints cost nothing extra but cover only DynamoDB and S3. Creating one, for every subnet on that route table, drops open connections to the service, stops S3 policies on `aws:SourceIp` matching, and by default allows full access to the service. **Duration:** until the owner acts. **Verification:** after the owner's change, DynamoDB/S3 calls complete; re-check Step 6.
- **remediation** (root): the fix is a NAT Gateway in a public subnet and a `0.0.0.0/0` route to it on the route table of the function's subnets. That route opens internet egress for every subnet on the table, so this runbook gives no command that creates a NAT gateway or a route: the VPC's network owner decides and makes the change. Hand them Step 6's output for each subnet of the function.

  **Risk:** Step 6 only reads. A NAT Gateway is billed hourly and per GB. If the table already has a `0.0.0.0/0` route to an internet gateway, the function is in a public subnet: replacing that route cuts the internet path of everything else there, so the function is moved to private subnets instead. **Verification:** after the owner's change, the function completes without timeout; Step 6 shows a `NatGatewayId` for `0.0.0.0/0`.

---

### Cause E: Recursive invocation loop

**Statement:** The function triggers itself recursively (e.g., by writing to the same S3 bucket or SQS queue that invokes it), which can drive concurrency up to the account limit and make invocations time out.

**Chain:**
- root: The function writes to the same resource (S3 bucket / SQS queue) that is configured as its own trigger.
- s1: Each invocation spawns new invocations; concurrency can climb to the account limit (default 1,000). By default Lambda stops a loop through SQS, S3, SNS or an EventBridge custom bus after about 16 invocations; a sustained loop suggests another service, an old SDK, or detection turned off.
- s2: Executions wait on downstream invocations that are themselves throttled.
- D: Invocations terminate with `Task timed out after X seconds`; `Throttles` rise alongside `Errors` (see Symptom Recognition).

**Indicators:**
- root: [Step 2] Function logs show the same event payload pattern repeating across multiple log streams
- s1: [Step 8] `Maximum` concurrent executions is at or near the account concurrency limit (default 1000)
- s2: [Symptom] Lambda `Throttles` metric is also elevated simultaneously with `Errors`

**Interventions:**
- **loop_break** (s1): Set reserved concurrency to 0 to stop the cascade immediately.

  ```bash
  # Note the current value first (no output: none set); the remediation needs it
  aws lambda get-function-concurrency --function-name my-function
  aws lambda put-function-concurrency \
    --function-name my-function \
    --reserved-concurrent-executions 0
  ```

  **Risk:** Setting concurrency to 0 stops all invocations including legitimate traffic; apply only to a confirmed loop. Asynchronous events then go straight to the dead-letter queue or on-failure destination, without retries; with neither configured, expect to lose them. **Duration:** Until the trigger is corrected. **Verification:** Re-run Step 8; `Maximum` concurrency drops to 0.
- **remediation** (root): Remove the self-referential trigger and restore concurrency.

  ```bash
  # Also fix the design (example: separate S3 input and output buckets)
  # S3/SNS (they call the function): list the statements, keep a copy, revoke the
  # trigger's own. Restoring it is a new grant, for the function's owner to decide
  aws lambda get-policy --function-name my-function
  aws lambda remove-permission \
    --function-name my-function \
    --statement-id <Sid of the looping trigger>
  # SQS/streams (Lambda polls; remove-permission changes nothing): pause the mapping
  # (undo: --enabled)
  aws lambda list-event-source-mappings --function-name my-function
  aws lambda update-event-source-mapping --uuid <mapping-uuid> --no-enabled

  # Only once the loop is gone: remove the 0 limit, or put back the value noted before
  aws lambda delete-function-concurrency --function-name my-function
  ```

  **Verification:** After restoring concurrency, confirm `ConcurrentExecutions` (Step 8) stays at expected levels.

---

### Cause Z: Unidentified

**Statement:** The timeout root cause cannot be determined from available logs, metrics, or traces (e.g., EFS mount latency, infrequent SDK credential refresh, or a runtime-specific bug).

**Chain:**
- root: An uncommon trigger not covered by Causes A–E is producing the timeout, and current instrumentation does not reveal it.
- D: The invocation terminates with `Task timed out after X seconds` (see Symptom Recognition).

**Indicators:**
- root: [Default] Steps 1–8 did not conclusively match any cause above

**Interventions:**
- **mitigation** (D): Enable active tracing and verbose logging, capture a full diagnostic snapshot, then escalate to AWS Support / the SME.

  ```bash
  # Enable active tracing and add structured timing logs to the function
  aws lambda update-function-configuration \
    --function-name my-function \
    --tracing-config Mode=Active
  # No command here sets LOG_LEVEL=DEBUG: update-function-configuration
  # --environment REPLACES the entire set of variables, so sending that one alone
  # deletes all the others. Add it in the console, or send every existing value too
  # (read them with get-function-configuration and keep a copy).

  # Capture full configuration for escalation (the file holds the environment
  # variables and a short-lived download link to the code: redact before sharing)
  aws lambda get-function --function-name my-function > lambda-snapshot.json
  ```

  Escalate to AWS Support with the X-Ray trace ID, CloudWatch Logs Insights query results, and the function configuration export.

  **Risk:** Traces and debug logs may expose sensitive data. Tracing stays on until set back (`--tracing-config Mode=PassThrough`) and needs X-Ray write permission on the execution role, which its owner decides. **Duration:** Collect data for about 1 hour before escalating. **Verification:** Timeout is no longer occurring after AWS Support resolution.

## Prevention

Set the function timeout to 2–3x the observed P99 duration, not an arbitrary value:

```bash
QID=$(aws logs start-query \
  --log-group-name /aws/lambda/my-function \
  --start-time $(date -d '7 days ago' +%s) \
  --end-time $(date +%s) \
  --query-string 'filter @type = "REPORT" | stats pct(@duration, 99) as p99Ms, pct(@duration, 99.9) as p999Ms' \
  --query 'queryId' --output text)

# Repeat until "status" is "Complete"
aws logs get-query-results --query-id "$QID"
```

Add explicit client-side timeouts to every SDK and HTTP call shorter than the function timeout. This ensures the function fails fast with a meaningful error rather than silently timing out.

Set a CloudWatch alarm on p99 Duration to catch latency regression before it causes timeouts (an existing alarm of the same name is overwritten; set `--threshold`, in ms, from your own p99):

```bash
aws cloudwatch put-metric-alarm \
  --alarm-name "lambda-duration-p99-high-my-function" \
  --metric-name Duration \
  --namespace AWS/Lambda \
  --dimensions Name=FunctionName,Value=my-function \
  --extended-statistic p99 \
  --period 300 \
  --evaluation-periods 3 \
  --threshold 10000 \
  --comparison-operator GreaterThanThreshold \
  --alarm-actions arn:aws:sns:us-east-1:123456789012:ops-alerts
```

Keep deployment packages small (remove dev dependencies, use Lambda Layers for shared libraries) to reduce Init phase duration for cold starts.

Use provisioned concurrency for latency-sensitive functions with predictable traffic patterns to eliminate cold start overhead entirely.

For workloads that may exceed the 30-minute maximum, redesign to use AWS Step Functions, SQS + worker Lambda, or ECS Fargate instead of increasing the Lambda timeout.

## Sources

- [AWS Lambda: Troubleshoot invocation issues](https://docs.aws.amazon.com/lambda/latest/dg/troubleshooting-invocation.html) — Priority 1. Official troubleshooting guide covering `Sandbox.Timedout`, recursive loop detection, provisioned concurrency spillover, and VPC Pending states.
- [AWS Lambda: Configure function timeout](https://docs.aws.amazon.com/lambda/latest/dg/configuration-timeout.html) — Priority 1. Timeout reference: 3 s default, adjustable in 1 s increments up to 1,800 s (30 minutes), and `update-function-configuration --timeout`.
- [AWS Lambda: Configure function memory](https://docs.aws.amazon.com/lambda/latest/dg/configuration-memory.html) — Priority 1. CPU allocated in proportion to memory (128 MB–10,240 MB; one vCPU at 1,769 MB) — the lever for shortening duration on CPU-bound functions.
- [AWS Lambda: VPC access configuration](https://docs.aws.amazon.com/lambda/latest/dg/configuration-vpc.html) — Priority 1. Hyperplane ENI lifecycle, subnet IP requirements, internet access via NAT Gateway, and VPC endpoint configuration for AWS services.
