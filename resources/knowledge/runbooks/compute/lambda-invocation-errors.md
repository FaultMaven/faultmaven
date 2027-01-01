---
id: "lambda-invocation-errors"
title: "AWS Lambda Runtime Invocation Errors"
domain: compute
service: aws-lambda
symptom_class: [oom, auth_failure, connection_refused]
severity: high
scope: global
version: "2.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [aws, lambda, serverless, runtime-error, oom, vpc, iam, handler, concurrency, throttling]
difficulty: intermediate
---

## Symptom Recognition

Lambda function invocations return a non-200 HTTP status code, or a 200 response with a `FunctionError` header and JSON error body. CloudWatch `Errors` metric is non-zero. Common presentations:

```text
REPORT RequestId: abc-123 Duration: 3000.00 ms Billed Duration: 3000 ms Memory Size: 128 MB Max Memory Used: 129 MB
RequestId: abc-123 Error: Runtime exited with error: signal: killed
Runtime.ExitError
```

```text
[ERROR] Runtime.ImportModuleError: Unable to import module 'handler': No module named 'handler'
```

```text
Runtime.HandlerNotFound: index.handler is undefined or not exported
```

```text
[ERROR] ClientError: An error occurred (AccessDeniedException) when calling the PutItem operation: User: arn:aws:iam::123456789012:role/my-function-role is not authorized to perform: dynamodb:PutItem
```

```text
[ERROR] EndpointConnectionError: Could not connect to the endpoint URL: "https://dynamodb.us-east-1.amazonaws.com/"
```

```text
TooManyRequestsException: Rate exceeded
```

```text
Couldn't find valid bootstrap(s): [/var/task/bootstrap /opt/bootstrap]
Runtime.InvalidEntrypoint
```

## Applicability

Applies to all AWS Lambda runtimes (Python 3.x, Node.js 18+, Java 11/17/21, .NET 8, Ruby 3.x, and OS-only `provided.al2023`, which Go now uses since the `go1.x` runtime is deprecated) deployed as .zip archives or container images in any AWS region. Requires AWS CLI v2 with permissions: `lambda:GetFunction`, `lambda:GetFunctionConfiguration`, `lambda:InvokeFunction`, `logs:StartQuery`, `logs:GetQueryResults`, `iam:SimulatePrincipalPolicy`, `iam:ListRolePolicies`, `iam:ListAttachedRolePolicies`, `lambda:GetFunctionConcurrency`, `lambda:GetAccountSettings`, and `cloudwatch:GetMetricStatistics`. The Interventions also need the write action of each command they use (for example `lambda:UpdateFunctionConfiguration`, `lambda:UpdateFunctionCode`, `lambda:PutFunctionConcurrency`). An `AccessDenied` from a diagnostic command concerns your own identity, not the function's role. For VPC-connected functions also requires `ec2:DescribeSubnets`, `ec2:DescribeRouteTables`, `ec2:DescribeVpcs`, `ec2:DescribeVpcEndpoints`.

## Diagnostic Steps

### Step 1: Retrieve the most recent error logs

```bash
QUERY_ID=$(aws logs start-query \
  --log-group-name /aws/lambda/my-function \
  --start-time $(date -d '1 hour ago' +%s) \
  --end-time $(date +%s) \
  --query-string 'filter @message like /ERROR|Error|Exception|killed|ImportModule|HandlerNotFound|InvalidEntrypoint/ | sort @timestamp desc | limit 30' \
  --query 'queryId' --output text)
sleep 5
# Results are partial while the status is Running or Scheduled: repeat until this prints Complete
aws logs get-query-results --query-id "$QUERY_ID" --query 'status' --output text
aws logs get-query-results --query-id "$QUERY_ID" \
  --query 'results[*][?field==`@message`].value' --output text
```

Expected output: Error strings identifying the failure class — `Runtime.ImportModuleError`, `Runtime.HandlerNotFound`, `Runtime.ExitError signal: killed`, `AccessDeniedException`, `EndpointConnectionError`, `TooManyRequestsException`, or `Runtime.InvalidEntrypoint`.

### Step 2: Check memory utilisation against the configured limit

```bash
QUERY_ID=$(aws logs start-query \
  --log-group-name /aws/lambda/my-function \
  --start-time $(date -d '1 hour ago' +%s) \
  --end-time $(date +%s) \
  --query-string 'filter @type="REPORT" | stats max(@maxMemoryUsed/1000000) as maxMemMB, max(@memorySize/1000000) as limitMB by bin(5m)' \
  --query 'queryId' --output text)
sleep 5
# Partial while "status" is Running or Scheduled: repeat until it is Complete
aws logs get-query-results --query-id "$QUERY_ID"
```

Expected output: `maxMemMB` and `limitMB` columns per 5-minute bucket. If `maxMemMB` equals (or exceeds) `limitMB`, invocations are using all of the assigned memory; together with `signal: killed` in Step 1 the function is being OOM-killed.

### Step 3: Inspect the function handler configuration

```bash
aws lambda get-function-configuration --function-name my-function \
  --query '{Handler:Handler,Runtime:Runtime,PackageType:PackageType,MemorySize:MemorySize}'
```

Expected output: `Handler` in the form `module.function` (Python: `handler.lambda_handler`, Node.js: `index.handler`, Java: `com.example.MyHandler::handleRequest`). For `provided.al2023` custom runtimes the handler field is used by the bootstrap; verify the bootstrap file exists at the ZIP root.

### Step 4: Verify the deployment package structure

```bash
LOC=$(aws lambda get-function --function-name my-function \
  --query 'Code.Location' --output text)
curl -sL "$LOC" -o /tmp/lambda.zip
unzip -l /tmp/lambda.zip | head -40
```

Expected output: The file named in the `Handler` field (e.g., `handler.py` for `handler.lambda_handler`, or `bootstrap` for `provided.al2023`) must appear at the ZIP root — not inside a subdirectory.

### Step 5: Simulate the execution role permissions

```bash
ROLE_ARN=$(aws lambda get-function-configuration --function-name my-function \
  --query 'Role' --output text)

# Replace action/resource with what the AccessDeniedException cited
aws iam simulate-principal-policy \
  --policy-source-arn "$ROLE_ARN" \
  --action-names dynamodb:PutItem \
  --resource-arns arn:aws:dynamodb:us-east-1:123456789012:table/my-table \
  --query 'EvaluationResults[*].{Action:EvalActionName,Decision:EvalDecision}'
```

Expected output: `EvalDecision` is `allowed`. Any `implicitDeny` or `explicitDeny` confirms the execution role's own policies (with any boundary and SCPs) do not allow the action. The simulator does not read the resource's own policy for a role, so `allowed` here does not rule out a deny in a bucket, key or queue policy.

### Step 6: Inspect VPC routing for NAT Gateway or VPC endpoint

```bash
aws lambda get-function-configuration --function-name my-function \
  --query 'VpcConfig.{SubnetIds:SubnetIds,SecurityGroupIds:SecurityGroupIds}'

VPC_ID=$(aws lambda get-function-configuration --function-name my-function \
    --query 'VpcConfig.VpcId' --output text)
for SUBNET in $(aws lambda get-function-configuration --function-name my-function \
    --query 'VpcConfig.SubnetIds[]' --output text); do
  RTB=$(aws ec2 describe-route-tables \
    --filters "Name=association.subnet-id,Values=$SUBNET" \
    --query 'RouteTables[0].RouteTableId' --output text)
  # No explicit association (None): the subnet uses the VPC's main route table
  if [ "$RTB" = "None" ]; then
    RTB=$(aws ec2 describe-route-tables \
      --filters "Name=vpc-id,Values=$VPC_ID" "Name=association.main,Values=true" \
      --query 'RouteTables[0].RouteTableId' --output text)
  fi
  echo "Subnet: $SUBNET  RouteTable: $RTB"
  aws ec2 describe-route-tables --route-table-ids "$RTB" \
    --query 'RouteTables[0].Routes[].{Dest:DestinationCidrBlock,PrefixList:DestinationPrefixListId,Nat:NatGatewayId,Gateway:GatewayId}'
done

# Interface endpoints are not in route tables: list every endpoint of the VPC
aws ec2 describe-vpc-endpoints --filters "Name=vpc-id,Values=$VPC_ID" \
  --query 'VpcEndpoints[].{Service:ServiceName,Type:VpcEndpointType,State:State}'
```

Expected output: Each subnet's default route (`Dest` `0.0.0.0/0`) has a `Nat` value (`nat-xxxx`). A default route whose `Gateway` is an internet gateway (`igw-xxxx`) does not count: connecting a function to a public subnet doesn't give it internet access. A row with a `PrefixList` value (`pl-xxxx`) and a `Gateway` of `vpce-xxxx` is a gateway endpoint route for S3 or DynamoDB. If `VpcConfig.SubnetIds` is empty the function is not VPC-attached. If there is no NAT Gateway route, the function reaches only the services that have a VPC endpoint (interface endpoints do not appear in route tables; the last command lists them).

### Step 7: Check concurrency limits and throttle count

```bash
aws lambda get-function-concurrency --function-name my-function

aws lambda get-account-settings \
  --query '{TotalConcurrency:AccountLimit.ConcurrentExecutions,Unreserved:AccountLimit.UnreservedConcurrentExecutions}'

aws cloudwatch get-metric-statistics --namespace AWS/Lambda \
  --metric-name Throttles \
  --dimensions Name=FunctionName,Value=my-function \
  --start-time $(date -d '1 hour ago' -u +%Y-%m-%dT%H:%M:%SZ) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%SZ) \
  --period 300 --statistics Sum
```

Expected output: `ReservedConcurrentExecutions` shows 0 only if the function is disabled. Non-zero `Throttles` sum confirms the function is being throttled.

### Step 8: Run a synchronous test invocation

```bash
# This runs the real handler once with this payload: use an event the function treats as a no-op
aws lambda invoke \
  --function-name my-function \
  --cli-binary-format raw-in-base64-out \
  --payload '{"_test":true}' \
  --log-type Tail \
  --query 'LogResult' --output text output.json | base64 -d
cat output.json
```

Expected output: Decoded log tail shows the last 4 KB of execution output including REPORT line and any error. Without `--query`, the command prints `StatusCode` (200 for a synchronous call, even when the function failed) and, on a function error, `FunctionError`; the error details are in `output.json`. A throttled call returns no output: the CLI exits with the error `TooManyRequestsException` (HTTP 429).

## Causes

### Cause A: Out of memory — function exceeds configured memory limit

**Statement:** The function exhausts its configured memory allocation, causing the Lambda runtime to send SIGKILL and terminate the execution environment before the handler returns.
**Chain:**
- root: function RSS memory reaches its configured hard ceiling during execution
- s1: runtime kills the process immediately with SIGKILL (signal 9), skipping cleanup handlers
- s2: invocation aborts and emits `Runtime.ExitError` with `signal: killed`
- D: invocation returns a non-200/FunctionError result (Symptom Recognition)
**Indicators:**
- root: [Step 2] `maxMemMB` equals or exceeds `limitMB` in the REPORT query output
- s2: [Step 1] log contains `signal: killed` in the `Runtime.ExitError` line
**Interventions:**
- **remediation** (root): profile 24h peak usage and set memory to ~1.5× peak so RSS never reaches the ceiling.

  ```bash
  # Profile peak usage over 24 hours, then set memory to 1.5x peak
  QUERY_ID=$(aws logs start-query \
    --log-group-name /aws/lambda/my-function \
    --start-time $(date -d '24 hours ago' +%s) \
    --end-time $(date +%s) \
    --query-string 'filter @type="REPORT" | stats max(@maxMemoryUsed/1000000) as peakMB' \
    --query 'queryId' --output text)
  sleep 5
  # Repeat until "status" is Complete: a partial peak is too low
  aws logs get-query-results --query-id "$QUERY_ID"
  # Then set memory to ceil(peakMB * 1.5): any whole number of MB from 128 to 10240
  aws lambda update-function-configuration --function-name my-function --memory-size <calculated-value>
  ```

  **Risk:** More memory costs more per millisecond. Undo: set back the `MemorySize` Step 3 showed. **Verification:** Re-run Step 2 after 15 minutes of production traffic; `maxMemMB` should be ≤ 75% of new `limitMB`.
- **mitigation** (root): immediately double the memory size to lift the ceiling above current peak.

  ```bash
  CURRENT=$(aws lambda get-function-configuration --function-name my-function \
    --query 'MemorySize' --output text)
  NEW=$((CURRENT * 2)); [ "$NEW" -gt 10240 ] && NEW=10240   # 10,240 MB is the maximum
  aws lambda update-function-configuration --function-name my-function --memory-size $NEW
  ```

  **Risk:** Doubling memory doubles cost-per-invocation proportionally; it also increases CPU, which may reduce duration and partly offset the cost. Undo: `--memory-size "$CURRENT"`. **Duration:** Takes effect once `LastUpdateStatus` is `Successful`. **Verification:** Re-run Step 2; `maxMemMB` no longer equals `limitMB`.

---

### Cause B: Handler not found — module path or export name mismatch

**Statement:** The `Handler` configuration field does not match the actual module file path or exported function name in the deployment package, so the runtime cannot locate the handler entry point.
**Chain:**
- root: `Handler` config (e.g. `handler.lambda_handler`) does not match a module/export present at the ZIP root
- s1: on cold start the runtime fails to import the module or resolve the exported attribute
- s2: runtime emits `Runtime.ImportModuleError` or `Runtime.HandlerNotFound` before the Invoke phase begins
- D: every invocation fails (Symptom Recognition)
**Indicators:**
- s2: [Step 1] log contains `Runtime.ImportModuleError` or `Runtime.HandlerNotFound`
- root: [Step 3] `Handler` value does not correspond to a file visible in Step 4's ZIP listing
**Interventions:**
- **remediation** (root): rebuild the package with the handler module at the ZIP root, redeploy, and set `Handler` to match.

  ```bash
  # Verify and redeploy (Python example)
  cd /path/to/project
  # Dependencies must sit at the ZIP root beside handler.py, not in a subfolder
  pip install --target ./package -r requirements.txt
  (cd package && zip -r ../function.zip .)
  zip function.zip handler.py
  aws lambda update-function-code --function-name my-function --zip-file fileb://function.zip
  # The next update is refused until this one finishes (polls every 5 s, exits 255 after 60 checks)
  aws lambda wait function-updated --function-name my-function
  aws lambda update-function-configuration --function-name my-function --handler handler.lambda_handler
  ```

  **Risk:** The upload replaces the whole package of `$LATEST`. Keep Step 4's `/tmp/lambda.zip` and Step 3's `Handler`: putting them back is the undo. **Verification:** Run Step 8; the response must not contain `FunctionError` and the log tail must not contain `ImportModuleError` or `HandlerNotFound`.
- **mitigation** (root): if the package is correct but the field is wrong, correct only the `Handler` configuration field.

  ```bash
  # Run ONE of these. Python: file handler.py at ZIP root, function lambda_handler
  aws lambda update-function-configuration --function-name my-function \
    --handler handler.lambda_handler

  # Node.js: file index.js at ZIP root, export named handler
  aws lambda update-function-configuration --function-name my-function \
    --handler index.handler

  # Java: fully qualified class with method
  aws lambda update-function-configuration --function-name my-function \
    --handler com.example.MyHandler::handleRequest
  ```

  **Risk:** Low — only changes the handler configuration field; no code is modified. Undo: set back the `Handler` Step 3 showed. **Duration:** Takes effect once `LastUpdateStatus` is `Successful`. **Verification:** Run Step 8; log tail must not contain `ImportModuleError` or `HandlerNotFound`.

---

### Cause C: Missing bootstrap — invalid entrypoint for custom runtime

**Statement:** A `provided.al2023` custom-runtime function fails to start because the `bootstrap` executable is absent from the root of the deployment package ZIP or is not executable.
**Chain:**
- root: `bootstrap` is missing from the ZIP root, sits in a subdirectory, or is not executable
- s1: Lambda's custom-runtime contract cannot find an executable at `/var/task/bootstrap`
- s2: runtime emits `Runtime.InvalidEntrypoint` / `Couldn't find valid bootstrap` before any handler code runs
- D: every invocation fails immediately (Symptom Recognition)
**Indicators:**
- s2: [Step 1] log contains `Runtime.InvalidEntrypoint` or `Couldn't find valid bootstrap`
- root: [Step 4] `bootstrap` is absent from the root of the ZIP listing or listed under a subdirectory path
**Interventions:**
- **remediation** (root): rebuild with an executable `bootstrap` (mode 755) at the ZIP root and redeploy.

  ```bash
  # Verify bootstrap is executable and at ZIP root (the zipinfo listing shows the mode)
  unzip -Z /tmp/lambda.zip | grep bootstrap
  # Must show: -rwxr-xr-x ... bootstrap  (x set, no leading path)

  # Rebuild: bootstrap must be at root, mode 755
  chmod 755 bootstrap
  zip -j function.zip bootstrap   # -j strips directory paths
  # Add every other file the function needs: the upload replaces the whole package
  aws lambda update-function-code --function-name my-function --zip-file fileb://function.zip
  ```

  **Risk:** Replaces the code of `$LATEST`. Undo: upload Step 4's `/tmp/lambda.zip` again. **Verification:** Run Step 8; the log tail must not contain `InvalidEntrypoint` or `Couldn't find valid bootstrap`.

---

### Cause D: Missing IAM permission — execution role denied downstream access

**Statement:** The function's IAM execution role lacks a required permission for a downstream AWS service, causing the SDK call to fail with `AccessDeniedException`.
**Chain:**
- root: execution role policy omits the required IAM action on the downstream resource
- s1: the function's SDK call to that service (DynamoDB, S3, SQS, etc.) is rejected with `AccessDeniedException`
- s2: the SDK exception propagates as an unhandled error, incrementing the `Errors` metric
- D: invocation returns a FunctionError result (Symptom Recognition)
**Indicators:**
- s1: [Step 1] log contains `AccessDeniedException` with the denied action name
- root: [Step 5] `EvalDecision` is `implicitDeny` or `explicitDeny` for that action
**Interventions:**
- **remediation** (root): generate a least-privilege policy from CloudTrail activity via IAM Access Analyzer and hand it to the role's owner to review and apply. This runbook gives no command that applies it.

  ```bash
  # Starts a job; it changes no policy. Read the result with:
  #   aws accessanalyzer get-generated-policy --job-id <jobId>
  aws accessanalyzer start-policy-generation \
    --policy-generation-details '{"principalArn": "arn:aws:iam::123456789012:role/my-function-role"}' \
    --cloud-trail-details '{
      "trails": [{"cloudTrailArn": "arn:aws:cloudtrail:us-east-1:123456789012:trail/my-trail", "allRegions": true}],
      "accessRole": "arn:aws:iam::123456789012:role/AccessAnalyzerRole",
      "startTime": "2026-05-05T00:00:00Z",
      "endTime": "2026-05-12T00:00:00Z"
    }'
  ```

  **Verification:** After the owner applies it, run Step 5 (`EvalDecision` is `allowed`), then Step 8 (no `AccessDeniedException`).
- **mitigation** (root): no command here. A grant changes who may do what; the owner of the execution role decides it. Collect the evidence for them.

  ```bash
  ROLE_NAME=$(aws lambda get-function-configuration --function-name my-function \
    --query 'Role' --output text | awk -F/ '{print $NF}')

  # Read-only: what the role holds today
  aws iam list-role-policies --role-name "$ROLE_NAME"
  aws iam list-attached-role-policies --role-name "$ROLE_NAME"
  ```

  The change, in words: allow only the action the `AccessDeniedException` names, on only the resource ARN it names, in the role's policy. If Step 5 shows `explicitDeny`, an allow does not help: the deny statement (role policy, permissions boundary or SCP) must change instead. **Risk:** every function sharing the role gets the grant, and `put-role-policy` under an existing inline policy's name replaces that whole policy. **Who decides:** the role's owner; give them the denied action, the resource ARN, the Step 5 result and the two listings. This runbook gives no command that grants a permission or edits a role's policy. **Duration:** until the owner acts. **Verification:** re-run Step 5 (`EvalDecision` is `allowed`), then Step 8.

---

### Cause E: VPC-connected function lacks NAT Gateway or VPC endpoint for AWS services

**Statement:** A Lambda function attached to a VPC subnet that has no NAT Gateway route and no matching VPC endpoint cannot reach public AWS service endpoints, causing all outbound SDK calls to time out.
**Chain:**
- root: the function's VPC subnet route table has no `0.0.0.0/0` NAT Gateway route and no VPC endpoint for the target service
- s1: outbound packets to public AWS endpoints (e.g. `dynamodb.us-east-1.amazonaws.com`) have no valid route via the Hyperplane ENI (Lambda gets no public IP)
- s2: the SDK connection times out, emitting `EndpointConnectionError` / `ConnectTimeoutError`
- D: the invocation fails on the timed-out downstream call (Symptom Recognition)
**Indicators:**
- s2: [Step 1] log contains `EndpointConnectionError`, `ConnectTimeoutError`, or `Could not connect to the endpoint URL`
- root: [Step 6] subnet route table has no `0.0.0.0/0` route targeting a NAT Gateway, and the service has no VPC endpoint
**Interventions:**
- **remediation** (root): the fix is a NAT Gateway (public subnet) with a `0.0.0.0/0` route on the Lambda subnets' route table, or, if the function needs no VPC resource, removing its VPC configuration. Both open internet egress: the route for every subnet on that table, the detach for the function, which also leaves its security groups and loses its path to VPC resources. So this runbook gives no command that creates a route or a NAT gateway or detaches a function from its VPC: the VPC's network owner decides, for the detach together with the function's owner. Hand them Step 6's output. A NAT Gateway is billed per hour and per GB.

  ```bash
  # Read-only: the function's subnets and security groups (Step 6 prints their route tables)
  aws lambda get-function-configuration --function-name my-function \
    --query 'VpcConfig.{SubnetIds:SubnetIds,SecurityGroupIds:SecurityGroupIds}'
  ```

  **Verification:** after the owner's change, run Step 8; `EndpointConnectionError`/`ConnectTimeoutError` must not appear. Step 6 shows a `0.0.0.0/0` route with a `Nat` value, or an empty `VpcConfig.SubnetIds`.
- **mitigation** (root): if the failing calls go to DynamoDB or S3, a free Gateway VPC endpoint gives them a path. It adds a route to the subnets' route table, so this runbook gives no command that creates it: the VPC's network owner decides. Hand them Step 6's output (route tables, existing endpoints) and the service name.

  **Risk:** Step 6 only reads. No charge, but every resource in subnets using that route table then reaches the service through the endpoint, which by default gets a policy allowing full access to it. Creating it disconnects their open TCP connections to that service. S3 policies that use `aws:SourceIp` stop matching for that traffic. **Duration:** until the owner acts. **Verification:** after the owner's change, run Step 8; no endpoint error for that service.

---

### Cause F: Concurrency throttling — reserved concurrency zero or account limit reached

**Statement:** Lambda rejects invocations with `TooManyRequestsException` because the function's reserved concurrency is 0 or used up, or the account-level concurrent execution limit is exhausted.
**Chain:**
- root: function reserved concurrency is 0 or fully in use, or the account unreserved concurrency pool (default 1000/region) is exhausted by other functions
- s1: Lambda throttles the invocation against the concurrency ceiling, returning HTTP 429 / `TooManyRequestsException`
- s2: for asynchronous invocations Lambda returns a throttled event to its queue and retries for up to 6 hours by default; an event that expires is discarded, or sent to the dead-letter queue if one is configured. With reserved concurrency 0, new events go there at once, without retries
- D: invocation is rejected (Symptom Recognition)
**Indicators:**
- root: [Step 7] `ReservedConcurrentExecutions` is 0, or the CloudWatch `Throttles` metric sum is non-zero
- s1: [Step 8] the invoke call fails with `TooManyRequestsException` (HTTP 429) instead of returning a `StatusCode`
**Interventions:**
- **remediation** (root): if the account limit is the constraint, request a concurrency quota increase (it applies only once AWS grants it).

  ```bash
  # Confirm the code for "Concurrent executions" (expected L-B99A9384) and the current value first
  aws service-quotas list-service-quotas --service-code lambda \
    --query "Quotas[?QuotaName=='Concurrent executions'].[QuotaCode,Value]" --output text
  aws service-quotas request-service-quota-increase \
    --service-code lambda \
    --quota-code L-B99A9384 \
    --desired-value <new-limit>
  ```

  **Verification:** Once granted, run Step 7; `Throttles` sum drops to 0. Re-run Step 8 — `StatusCode` must be 200.
- **mitigation** (root): raise the function's reserved concurrency, or delete it to use the account pool.

  ```bash
  # Record the current value: the rollback needs it
  aws lambda get-function-concurrency --function-name my-function

  # Either raise it
  aws lambda put-function-concurrency --function-name my-function \
    --reserved-concurrent-executions <N, above the current value>

  # or remove the limit (use the account pool)
  aws lambda delete-function-concurrency --function-name my-function
  ```

  **Risk:** A reserved concurrency of 0 is how a function is stopped on purpose: find out who set it before lifting it. Reserving N takes N from the pool the account's other functions share and caps this function at N; the call is refused if it would leave fewer than 100 unreserved. Removing the reserved cap may let the function consume all account concurrency, starving other functions. Rollback: set the recorded value again with `put-function-concurrency`, or run `delete-function-concurrency` if none was set. **Duration:** Immediate. **Verification:** Re-run Step 7; `Throttles` sum is 0.

---

### Cause Z: Unidentified Lambda invocation failure

**Statement:** The invocation error does not match any identified pattern and requires deeper investigation or escalation.
**Chain:**
- root: an unrecognised failure mode (unhandled application exception, Init-phase timeout `Sandbox.Timedout`, KMS key issue, EFS/S3 mount failure, `Runtime.NodejsExit`, or transient AWS disruption)
- D: invocation fails without matching any known error string (Symptom Recognition)
**Indicators:**
- root: [Default] none of Causes A–F match the error strings observed in Steps 1 and 8
**Interventions:**
- **mitigation** (root): capture a full diagnostic snapshot (function state, X-Ray, Init-phase log scan) and escalate to AWS Support / the SME.

  ```bash
  # Check function state and last update status
  aws lambda get-function-configuration --function-name my-function \
    --query '{State:State,StateReason:StateReason,LastUpdateStatus:LastUpdateStatus,LastUpdateStatusReason:LastUpdateStatusReason}'

  # Enable X-Ray active tracing for deeper per-segment context
  aws lambda update-function-configuration --function-name my-function \
    --tracing-config Mode=Active

  # Check for Init-phase timeouts (Sandbox.Timedout) and other rare faults
  QUERY_ID=$(aws logs start-query \
    --log-group-name /aws/lambda/my-function \
    --start-time $(date -d '1 hour ago' +%s) \
    --end-time $(date +%s) \
    --query-string 'filter @message like /Sandbox|KMS|EFS|NodejsExit|Init/ | sort @timestamp desc | limit 20' \
    --query 'queryId' --output text)
  sleep 5
  # Repeat until "status" is Complete
  aws logs get-query-results --query-id "$QUERY_ID"
  ```

  **Risk:** Low — the first and third commands only read. Enabling tracing is a configuration update that stays until set back (`--tracing-config Mode=PassThrough`), and traces are uploaded only if the execution role already has X-Ray write permission (`AWSXRayDaemonWriteAccess`); this runbook gives no command that adds it. **Duration:** Diagnostic only; escalate with the function ARN, failing request IDs, and the CloudWatch output from Steps 1 and 8. **Verification:** Confirm the `Errors` metric returns to zero after the SME-identified fix is applied.

## Prevention

Configure a CloudWatch alarm on the `Errors` metric to detect failures within 5 minutes (an existing alarm of the same name is overwritten). The `date -d` forms in this runbook are GNU date; on macOS/BSD use `date -v-1H`:

```bash
aws cloudwatch put-metric-alarm \
  --alarm-name "lambda-errors-my-function" \
  --metric-name Errors --namespace AWS/Lambda \
  --dimensions Name=FunctionName,Value=my-function \
  --statistic Sum --period 300 --evaluation-periods 1 \
  --threshold 1 --comparison-operator GreaterThanOrEqualToThreshold \
  --alarm-actions arn:aws:sns:us-east-1:123456789012:ops-alerts
```

Set memory to at least 1.5× the observed 24-hour peak from Step 2's REPORT query. Use the AWS Lambda Power Tuning tool (`github.com/alexcasalboni/aws-lambda-power-tuning`) to find the cost-optimal memory configuration.

Validate handler path in CI/CD before every deployment:

```bash
# Python: assert the handler module exists at ZIP root
unzip -Z1 function.zip | grep -qx 'handler\.py' || { echo "handler.py missing at ZIP root"; exit 1; }
```

Generate execution role policies from real CloudTrail activity using IAM Access Analyzer rather than hand-crafting them. Review policies quarterly to remove unused permissions.

Configure a Dead Letter Queue (SQS) for async-invoked functions so failures are preserved for analysis. The execution role needs `sqs:SendMessage` on the queue (the role's owner decides that), and the command replaces a dead-letter target already set:

```bash
aws lambda update-function-configuration --function-name my-function \
  --dead-letter-config TargetArn=arn:aws:sqs:us-east-1:123456789012:my-function-dlq
```

Enable AWS X-Ray active tracing to capture per-segment timing for Init and Invoke phases (traces arrive only if the execution role has X-Ray write permission, which its owner decides):

```bash
aws lambda update-function-configuration --function-name my-function \
  --tracing-config Mode=Active
```

For VPC-connected functions, prefer private subnets with a NAT Gateway over public subnets. Use free Gateway VPC endpoints for DynamoDB and S3 to eliminate NAT data-transfer costs on those services.

## Sources

- [AWS Lambda — Troubleshoot invocation issues](https://docs.aws.amazon.com/lambda/latest/dg/troubleshooting-invocation.html) (Priority 1) — Runtime error type catalog: `Runtime.ExitError`, `Runtime.InvalidEntrypoint`, `Sandbox.Timedout`, `Runtime.NodejsExit`, `ResourceConflictException`, EFS/S3 mount errors, throttle handling, invocation loop detection.
- [AWS Lambda — Troubleshoot execution issues](https://docs.aws.amazon.com/lambda/latest/dg/troubleshooting-execution.html) (Priority 1) — Memory and CPU constraints, downstream service unavailability, async handler pitfalls, JSON payload errors, X-Ray trace gaps.
- [AWS Lambda — Giving Lambda functions access to resources in an Amazon VPC](https://docs.aws.amazon.com/lambda/latest/dg/configuration-vpc.html) (Priority 1) — Hyperplane ENI lifecycle, NAT Gateway requirement, VPC endpoint options, required IAM permissions (`ec2:CreateNetworkInterface`, `AWSLambdaVPCAccessExecutionRole`), internet access routing rules.
