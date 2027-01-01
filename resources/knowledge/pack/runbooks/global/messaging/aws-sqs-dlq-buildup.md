---
id: aws-sqs-dlq-buildup
title: "AWS SQS Dead Letter Queue Buildup"
domain: messaging
service: aws-sqs
symptom_class:
  - data_loss
  - throughput_degradation
severity: high
scope: global
version: "2.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags:
  - aws
  - sqs
  - dlq
  - dead-letter
  - visibility-timeout
  - poison-pill
  - redrive
difficulty: intermediate
---

## Symptom Recognition

- `ApproximateNumberOfMessagesVisible` on the DLQ queue rises steadily in CloudWatch; any non-zero value on a DLQ warrants immediate investigation.
- Source queue `NumberOfMessagesReceived` metric is elevated but `NumberOfMessagesDeleted` lags behind — messages are received but not deleted.
- Consumer logs show repeated exceptions or unhandled errors for the same message IDs across multiple processing attempts.
- CloudWatch alarm on `ApproximateNumberOfMessagesVisible > 0` for the DLQ enters ALARM state.
- For Lambda event source mappings: the function's `Errors` metric spikes (Lambda emits `IteratorAge` for stream sources only, not for SQS).
- Messages silently disappear from the DLQ when `MessageRetentionPeriod` is reached, causing silent data loss — standard queues use original enqueue timestamp, so DLQ retention must exceed source queue retention.
- For FIFO queues: a single failing message blocks all subsequent messages in the same message group ID from being delivered.

## Applicability

- AWS SQS Standard and FIFO queues in any AWS Region. Requires IAM permissions: `sqs:GetQueueAttributes`, `sqs:ReceiveMessage`, `sqs:DeleteMessage`, `sqs:ChangeMessageVisibility`, `sqs:SetQueueAttributes`, `cloudwatch:GetMetricStatistics`, `logs:FilterLogEvents`, and `iam:SimulatePrincipalPolicy`.
- AWS CLI v2 installed and configured with credentials for the target account. Python 3.8+ available for inline scripts. The `date -u -d '1 hour ago'` form needs GNU date (Linux). The Interventions also need `lambda:GetFunctionConfiguration`, `lambda:ListEventSourceMappings`, `lambda:UpdateEventSourceMapping`, `lambda:UpdateFunctionConfiguration`, and for a redrive `sqs:StartMessageMoveTask`, `sqs:ListMessageMoveTasks`, `sqs:ListDeadLetterSourceQueues` on the DLQ and `sqs:SendMessage` on the source queue.
- Access to the consumer application's CloudWatch log group. For Lambda-triggered queues: Lambda function name and IAM execution role ARN. For ECS/EC2-based consumers: the application's log group name.
- The source queue URL, DLQ URL, and their respective ARNs. The `maxReceiveCount` value configured in the source queue's redrive policy.

## Diagnostic Steps

### Step 1: Measure DLQ depth and confirm active growth

```bash
SOURCE_Q="https://sqs.us-east-1.amazonaws.com/123456789012/my-queue"
DLQ_Q="https://sqs.us-east-1.amazonaws.com/123456789012/my-queue-dlq"

# Current approximate message count in the DLQ
aws sqs get-queue-attributes \
  --queue-url "$DLQ_Q" \
  --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible \
  --output json

# Growth rate over the past hour via CloudWatch (5-minute granularity)
aws cloudwatch get-metric-statistics \
  --namespace AWS/SQS \
  --metric-name ApproximateNumberOfMessagesVisible \
  --dimensions Name=QueueName,Value=my-queue-dlq \
  --start-time "$(date -u -d '1 hour ago' +%Y-%m-%dT%H:%M:%SZ)" \
  --end-time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --period 300 \
  --statistics Maximum \
  --output json | python3 -c "
import sys, json
data = json.load(sys.stdin)
pts = sorted(data['Datapoints'], key=lambda x: x['Timestamp'])
for p in pts:
    print(f\"{p['Timestamp']}: {p['Maximum']:.0f} messages\")
"
```

Expected output: `ApproximateNumberOfMessages` > 0 confirms buildup. The CloudWatch time series shows whether the count is growing (active consumer failures), stable (historical failures, root cause may be resolved), or decreasing (a redrive in progress, or messages expiring at the DLQ's retention period: check before assuming a redrive). A rising trend across multiple 5-minute intervals confirms the consumer is currently failing.

### Step 2: Sample DLQ messages and inspect receive counts

```bash
DLQ_Q="https://sqs.us-east-1.amazonaws.com/123456789012/my-queue-dlq"

# Receive and inspect up to 10 sample messages (nothing is deleted; each one is hidden for the DLQ's visibility timeout and its receive count rises by one)
aws sqs receive-message \
  --queue-url "$DLQ_Q" \
  --max-number-of-messages 10 \
  --attribute-names All \
  --message-attribute-names All \
  --output json | python3 -c "
import sys, json
data = json.load(sys.stdin)
msgs = data.get('Messages', [])
print(f'Sampled {len(msgs)} messages')
for i, msg in enumerate(msgs):
    attrs = msg.get('Attributes', {})
    body_preview = msg.get('Body', '')[:120]
    print(f'--- Message {i+1} ---')
    print(f'  MessageId: {msg.get(\"MessageId\")}')
    print(f'  ApproximateReceiveCount: {attrs.get(\"ApproximateReceiveCount\", \"N/A\")}')
    print(f'  SentTimestamp: {attrs.get(\"SentTimestamp\", \"N/A\")}')
    print(f'  Body preview: {body_preview}')
"
```

Expected output: every message shows an `ApproximateReceiveCount` at or above the source queue's `maxReceiveCount`: the count is kept across queues, SQS moves a message to the DLQ only when it exceeds `maxReceiveCount`, and each receive from the DLQ (this sampling included) adds one. The count therefore does not tell the Causes apart. Look for structural patterns in message bodies: shared schema violations, messages from a specific producer, consistently oversized payloads, or missing required fields. If all messages share a structural pattern, it points to a poison pill condition; if they do not, the failure lies outside the message (Causes A, C, D, E). `Sampled 0 messages` does not prove an empty queue: a short poll of a small queue can return nothing, so repeat the call.

### Step 3: Retrieve the source queue redrive policy and visibility timeout

```bash
SOURCE_Q="https://sqs.us-east-1.amazonaws.com/123456789012/my-queue"

aws sqs get-queue-attributes \
  --queue-url "$SOURCE_Q" \
  --attribute-names RedrivePolicy VisibilityTimeout MessageRetentionPeriod \
  --output json | python3 -c "
import sys, json
data = json.load(sys.stdin)
attrs = data.get('Attributes', {})
print(f'VisibilityTimeout: {attrs.get(\"VisibilityTimeout\", \"N/A\")} seconds')
print(f'MessageRetentionPeriod: {attrs.get(\"MessageRetentionPeriod\", \"N/A\")} seconds')
rp = attrs.get('RedrivePolicy', '{}')
rp_parsed = json.loads(rp)
print(f'maxReceiveCount: {rp_parsed.get(\"maxReceiveCount\", \"N/A\")}')
print(f'deadLetterTargetArn: {rp_parsed.get(\"deadLetterTargetArn\", \"N/A\")}')
"
```

Expected output: `maxReceiveCount` should be between 5 and 10 for most workloads — a value of 1 means any single transient failure immediately DLQs the message. As a rule of thumb `VisibilityTimeout` should be several times the consumer's processing time; for Lambda-triggered queues AWS recommends at least 6x the Lambda function timeout, and the function timeout must not exceed it. Values of `VisibilityTimeout=30` (default) combined with processing times over 5 seconds indicate a timeout misconfiguration.

### Step 4: Search consumer logs for the specific failure reason

```bash
# For Lambda-triggered consumers
aws logs filter-log-events \
  --log-group-name "/aws/lambda/my-queue-processor" \
  --filter-pattern "?ERROR ?Exception ?Timeout ?failed ?error ?timed ?timeout" \
  --start-time "$(date -u -d '1 hour ago' +%s)000" \
  --end-time "$(date -u +%s)000" \
  --max-items 30 \
  --output json | python3 -c "
import sys, json
data = json.load(sys.stdin)
for e in data.get('events', []):
    print(e.get('message', '').rstrip())
"

# For ECS or EC2-based consumers
aws logs filter-log-events \
  --log-group-name "/ecs/my-consumer-service" \
  --filter-pattern "?Exception ?error ?failed ?timeout" \
  --start-time "$(date -u -d '1 hour ago' +%s)000" \
  --end-time "$(date -u +%s)000" \
  --max-items 30 \
  --output json | python3 -c "
import sys, json
data = json.load(sys.stdin)
for e in data.get('events', []):
    print(e.get('message', '').rstrip())
"
```

Expected output: specific exception types and messages indicating the failure reason. `JSONDecodeError` or `ValidationError` points to malformed message payloads (poison pill). `ConnectionRefused`, `TimeoutError`, or `ServiceUnavailable` points to downstream dependency failures. `AccessDenied` or `403` errors point to IAM permission issues. A Lambda function that runs out of time logs `Task timed out after N seconds` or a `REPORT` line ending in `Status: timeout`, with no exception: that points to the function timeout, not to Cause E. No error output at all when the consumer appears to process messages may indicate the consumer is not calling `DeleteMessage` after successful processing.

### Step 5: Verify consumer IAM permissions for SQS actions

```bash
CONSUMER_ROLE_ARN="arn:aws:iam::123456789012:role/my-consumer-role"
SOURCE_QUEUE_ARN="arn:aws:sqs:us-east-1:123456789012:my-queue"

aws iam simulate-principal-policy \
  --policy-source-arn "$CONSUMER_ROLE_ARN" \
  --action-names sqs:ReceiveMessage sqs:DeleteMessage sqs:ChangeMessageVisibility sqs:GetQueueAttributes \
  --resource-arns "$SOURCE_QUEUE_ARN" \
  --output json | python3 -c "
import sys, json
data = json.load(sys.stdin)
for r in data.get('EvaluationResults', []):
    action = r.get('EvalActionName')
    decision = r.get('EvalDecision')
    print(f'{action}: {decision}')
"
```

Expected output: all four actions should print `allowed`. The result covers the role's identity-based policies (with its permissions boundary and the account's SCPs) only: the simulator does not read the queue's own policy, does not support resource control policies and can differ from live behaviour (VPC endpoint policies, real context keys). So `allowed` does not prove the live call succeeds, and `implicitDeny` is not a denial where the queue's policy, in the same account, allows the role. Confirm with Step 4: an `AccessDenied` on `DeleteMessage` in the consumer's logs. A consumer that cannot delete receives and processes messages, and every processed message is redelivered until `maxReceiveCount` is exhausted and the message is DLQ'd.

### Step 6: Compare visibility timeout to observed consumer processing duration

```bash
FUNCTION_NAME="my-queue-processor"

# Check Lambda function timeout configuration
aws lambda get-function-configuration \
  --function-name "$FUNCTION_NAME" \
  --query "{Timeout: Timeout, MemorySize: MemorySize, Role: Role}" \
  --output json

# Check average and maximum duration over the past hour
aws cloudwatch get-metric-statistics \
  --namespace AWS/Lambda \
  --metric-name Duration \
  --dimensions Name=FunctionName,Value="$FUNCTION_NAME" \
  --start-time "$(date -u -d '1 hour ago' +%Y-%m-%dT%H:%M:%SZ)" \
  --end-time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --period 3600 \
  --statistics Average Maximum \
  --output json | python3 -c "
import sys, json
data = json.load(sys.stdin)
pts = data.get('Datapoints', [])
if pts:
    mx = max(p.get(\"Maximum\", 0) for p in pts)
    print(f'Datapoints: {len(pts)}')
    print(f'Maximum duration: {mx:.0f} ms')
    print(f'Rule-of-thumb min VisibilityTimeout: {int(mx / 1000 * 6 + 60)} seconds')
else:
    print('No datapoints: the function was not invoked in this window')
"
```

Expected output: the `VisibilityTimeout` from Step 3 must exceed the maximum observed duration. AWS recommends that for Lambda event source mappings, the queue visibility timeout is at least 6 times the Lambda function timeout setting. If maximum observed duration is 45,000 ms (45 s) and visibility timeout is 30 s, every slow message will be redelivered and eventually DLQ'd.

## Causes

### Cause A: Visibility timeout shorter than consumer processing time

**Statement:** The source queue's `VisibilityTimeout` is shorter than the consumer's processing time, so SQS makes the message visible again mid-processing, causing repeated redelivery until `maxReceiveCount` is exhausted.

**Chain:**
- root: `VisibilityTimeout` is set shorter than the consumer's actual processing time.
- s1: SQS makes the message visible again before the consumer calls `DeleteMessage`, incrementing `ApproximateReceiveCount`.
- s2: each slow message is redelivered every visibility window, consuming one `maxReceiveCount` unit per cycle even though it eventually succeeds.
- D: once redeliveries exceed `maxReceiveCount`, messages move to the DLQ and DLQ depth rises (Symptom).

**Indicators:**
- root: [Step 3] `VisibilityTimeout` is 30 (the default) while the workload has non-trivial downstream I/O.
- s1: [Step 6] maximum observed Lambda duration exceeds the `VisibilityTimeout` from Step 3.
- s2: [Step 4] consumer logs show no error for the message IDs sampled in Step 2 (processing succeeded, but too late). Cause E shows the same: s1 decides.

**Interventions:**
- **remediation** (root): set `VisibilityTimeout` to at least 6x the Lambda timeout (AWS's recommendation; other consumers: above the observed maximum) and align the Lambda timeout; for long-running consumers add a `ChangeMessageVisibility` heartbeat rather than a high static timeout.

  ```bash
  # Long-running consumers: heartbeat via ChangeMessageVisibility (e.g. every 30s)
  aws sqs change-message-visibility \
    --queue-url "https://sqs.us-east-1.amazonaws.com/123456789012/my-queue" \
    --receipt-handle "<receipt-handle>" \
    --visibility-timeout 120

  # Lambda: queue first, then the function. T = function timeout, V = 6 x T;
  # neither below its current value (Timeout: Step 6, VisibilityTimeout: Step 3)
  aws sqs set-queue-attributes \
    --queue-url "https://sqs.us-east-1.amazonaws.com/123456789012/my-queue" \
    --attributes VisibilityTimeout="<V>"
  aws lambda update-function-configuration \
    --function-name my-queue-processor --timeout "<T>"
  ```

  **Verification:** Step 6 duration stays below the new `VisibilityTimeout`; Step 1 DLQ stable or decreasing; Step 3 confirms the updated value.
- **mitigation** (s1): raise `VisibilityTimeout` to at least 6x the Lambda timeout (other consumers: above the observed maximum) to stop mid-processing redelivery immediately.

  ```bash
  # V = 6x the function Timeout (Step 6), never below the current value (Step 3)
  aws sqs set-queue-attributes \
    --queue-url "https://sqs.us-east-1.amazonaws.com/123456789012/my-queue" \
    --attributes VisibilityTimeout="<V>"
  ```

  **Risk:** A higher `VisibilityTimeout` delays retry of a crashed consumer's message by another consumer. **Duration:** Up to 60 seconds to propagate. **Verification:** Step 6 duration sits below the new `VisibilityTimeout`; Step 1 DLQ no longer growing.

### Cause B: Poison pill messages with malformed or incompatible payloads

**Statement:** One or more messages carry payloads that consistently trigger unhandled consumer exceptions, so every attempt fails until `maxReceiveCount` is exhausted and they move to the DLQ.

**Chain:**
- root: a message carries content the consumer cannot handle — malformed JSON, missing fields, oversized body, unexpected schema version, or invalid data type.
- s1: the consumer throws an unhandled exception on every receive of that message, so `DeleteMessage` is never called.
- s2: SQS requeues the message each visibility timeout, exhausting `maxReceiveCount`; on FIFO this blocks every message in the same `MessageGroupId`.
- D: after `maxReceiveCount` attempts the poison pill moves to the DLQ, growing DLQ depth (Symptom).

**Indicators:**
- root: [Step 2] DLQ messages share a structural pattern in their body previews — missing fields, unusual encoding, size outlier, or identical schema.
- s1: [Step 4] consumer logs show `JSONDecodeError`, `ValidationError`, `KeyError`, `NullPointerException`, or similar parsing/schema error for the same message IDs.
- s2: [Step 2] `ApproximateReceiveCount` is at or above `maxReceiveCount` (retries exhausted; true under every Cause).

**Interventions:**
- **remediation** (root): add schema validation before business logic so invalid payloads are logged and deleted rather than retried; for Lambda enable `ReportBatchItemFailures`; fix the producer emitting them.

  ```bash
  # Enable partial-batch reporting; the function must return failed IDs in batchItemFailures
  aws lambda update-event-source-mapping \
    --uuid "<event-source-mapping-uuid>" \
    --function-response-types ReportBatchItemFailures
  ```

  **Verification:** Step 4 shows no unhandled exceptions for these payloads; Step 1 DLQ no longer growing.
- **mitigation** (s2): delete one identified poison pill from the DLQ. The loss is permanent: the owner of the queue's data decides, and it is not run without that agreement.

  ```bash
  DLQ="https://sqs.us-east-1.amazonaws.com/123456789012/my-queue-dlq"
  F=./poison-pill-$(date +%s).json
  # 1. Receive one message (hidden 10 min); save and show it
  aws sqs receive-message --queue-url "$DLQ" --max-number-of-messages 1 \
    --visibility-timeout 600 --attribute-names All --output json | tee "$F"
  ```

  Stop. Continue only if the `MessageId` and `Body` shown are the poison pill the owner agreed to remove.

  ```bash
  # 2. Delete that message, by its saved receipt handle
  aws sqs delete-message --queue-url "$DLQ" --receipt-handle \
    "$(python3 -c "import sys,json;print(json.load(open(sys.argv[1]))['Messages'][0]['ReceiptHandle'])" "$F")"
  ```

  **Risk:** Cannot be undone; `$F` holds the only copy of the body. If step 1 shows another message, do not delete: it reappears after 10 minutes. **Duration:** Stop-gap until the fix is deployed. **Verification:** Step 1 DLQ drops by one.

### Cause C: maxReceiveCount set too low for the transient failure rate

**Statement:** The source queue's `maxReceiveCount` is configured at 1 to 3, causing a transient consumer failure — network blip, brief downstream timeout, cold start — to route the message to the DLQ after little or no retrying.

**Chain:**
- root: `maxReceiveCount` is set at 1, 2, or 3, leaving no retry headroom for expected transient failures.
- s1: a normal transient failure (Lambda cold start, brief connection drop, packet loss) trips the low ceiling on the first or second attempt.
- s2: the message is DLQ'd immediately with no further retry, even though the consumer is fundamentally healthy.
- D: steady DLQ growth accumulates from routine transient failures (Symptom).

**Indicators:**
- root: [Step 3] `maxReceiveCount` is 1, 2, or 3 in the redrive policy output.
- s1: [Step 4] consumer logs show transient errors (connection timeouts, rate limit errors, brief exceptions) rather than persistent schema or logic failures.
- s2: [Step 2] DLQ messages show a low `ApproximateReceiveCount`, at or just above the `maxReceiveCount` of Step 3 (plus any receives from the DLQ itself) — they were set aside after one to three attempts.

**Interventions:**
- **remediation** (root): increase `maxReceiveCount` to 5-10 in the redrive policy so transient failures are retried instead of immediately quarantined.

  ```bash
  # Increase maxReceiveCount to 5-10. RedrivePolicy is written whole:
  # DLQ_ARN must be the deadLetterTargetArn that Step 3 printed
  SOURCE_Q="https://sqs.us-east-1.amazonaws.com/123456789012/my-queue"
  DLQ_ARN="arn:aws:sqs:us-east-1:123456789012:my-queue-dlq"

  aws sqs set-queue-attributes \
    --queue-url "$SOURCE_Q" \
    --attributes "{\"RedrivePolicy\": \"{\\\"deadLetterTargetArn\\\":\\\"${DLQ_ARN}\\\",\\\"maxReceiveCount\\\":\\\"10\\\"}\"}"
  ```

  **Verification:** Step 3 shows the updated `maxReceiveCount` value; Step 1 shows DLQ growth rate decreasing after the change; Step 4 shows transient errors resolving on subsequent consumer attempts without messages reaching the DLQ.

  **Risk:** A message that can never succeed is now received up to 10 times before it is set aside. A wrong `deadLetterTargetArn` sends failed messages to another queue. Undo: set the `maxReceiveCount` that Step 3 printed, the same way.

### Cause D: Downstream dependency failure causes persistent consumer errors

**Statement:** A downstream dependency — database, HTTP API, or internal service — is unavailable or slow, so every consumer attempt fails and messages accumulate in the DLQ after `maxReceiveCount` retries.

**Chain:**
- root: a downstream dependency the consumer delegates to becomes unreachable or slow (DB down, API 5xx, network ACL blocking egress).
- s1: every consumer processing attempt fails, so `DeleteMessage` is never called and SQS requeues each message.
- s2: each message exhausts its `maxReceiveCount` retries during the outage window and is moved to the DLQ.
- D: DLQ depth grows with the messages arriving during the outage (Symptom).

**Indicators:**
- root: [Step 4] consumer logs show `ConnectionRefused`, `ServiceUnavailable`, `ReadTimeout`, `ConnectionTimeout`, or `HTTPError 5xx` for the downstream dependency.
- s1: [Step 1] DLQ growth rate tracks the source queue's incoming message rate — every message processed during the outage ends up in the DLQ.
- s2: [Step 1] DLQ depth rises during the downstream outage window.

**Interventions:**
- **remediation** (root): once Step 4 shows no downstream errors, re-enable the mapping; then, if the queue's and the consumer's owners agree, redrive the DLQ.

  ```bash
  DLQ_Q="https://sqs.us-east-1.amazonaws.com/123456789012/my-queue-dlq"
  DLQ_ARN="arn:aws:sqs:us-east-1:123456789012:my-queue-dlq"
  aws lambda update-event-source-mapping \
    --uuid "<event-source-mapping-uuid>" --enabled
  # The redrive moves every DLQ message, to these source queues
  aws sqs get-queue-attributes --queue-url "$DLQ_Q" --attribute-names ApproximateNumberOfMessages
  aws sqs list-dead-letter-source-queues --queue-url "$DLQ_Q"
  ```

  Stop. Continue only if both owners agree to move that many messages to those queues.

  ```bash
  aws sqs start-message-move-task --source-arn "$DLQ_ARN"
  aws sqs list-message-move-tasks --source-arn "$DLQ_ARN"
  ```

  **Risk:** The consumer processes every redriven message again (side effects repeat); it cannot be undone. **Verification:** Step 4 shows no downstream errors; the task's `Status` is `COMPLETED`.
- **mitigation** (s1): suspend the Lambda event source mapping while the downstream is restored, so messages wait in the source queue instead of exhausting retries.

  ```bash
  # Restore with --enabled
  ESM_UUID=$(aws lambda list-event-source-mappings \
    --function-name my-queue-processor \
    --event-source-arn arn:aws:sqs:us-east-1:123456789012:my-queue \
    --query "EventSourceMappings[].UUID" --output text)
  aws lambda update-event-source-mapping --uuid "$ESM_UUID" --no-enabled
  ```

  **Risk:** The function stops consuming this queue (its owner decides); messages waiting past the queue's `MessageRetentionPeriod` (Step 3) are deleted. **Duration:** Until the downstream is healthy, then re-enable. **Verification:** Step 1 DLQ stops growing.

### Cause E: Consumer does not call DeleteMessage after successful processing

**Statement:** The consumer processes messages successfully but never calls `DeleteMessage`, so SQS requeues each processed message at the end of every visibility timeout until `maxReceiveCount` is exhausted and it moves to the DLQ.

**Chain:**
- root: the consumer completes processing but omits the `DeleteMessage` call (missing `finally`, cleanup-branch exception, or misread Lambda ESM contract).
- s1: SQS never gets the success ack, so it treats the message as unprocessed and requeues it each visibility timeout.
- s2: the message is redelivered until `maxReceiveCount` is exhausted; with `ReportBatchItemFailures` disabled, one failed item redelivers the entire Lambda batch.
- D: each phantom-redelivered message eventually moves to the DLQ, growing depth despite healthy processing (Symptom).

**Indicators:**
- root: [Step 5] `sqs:DeleteMessage` is `allowed` for the consumer role and [Step 4] shows no `AccessDenied` (an IAM cause is unlikely).
- s1: [Step 1] run on the source queue: `ApproximateNumberOfMessagesNotVisible` stays high even when throughput appears normal — messages remain in flight.
- s2: [Step 4] consumer logs show successful processing but no errors — the consumer appears healthy yet DLQ depth grows.

**Interventions:**
- **remediation** (root): ensure `DeleteMessage` is called (or the Lambda returns successfully) for every message, and enable `ReportBatchItemFailures` so partial failures don't redeliver the batch.

  ```bash
  # Prevent whole-batch redelivery; the function must return failed IDs in batchItemFailures
  aws lambda update-event-source-mapping \
    --uuid "<event-source-mapping-uuid>" \
    --function-response-types ReportBatchItemFailures
  # Non-Lambda: call sqs.delete_message only on success, else re-raise to retry.
  ```

  **Verification:** Step 1, run on the source queue: `ApproximateNumberOfMessagesNotVisible` returns to near zero after each batch; DLQ stops growing; Step 4 shows processing without phantom redeliveries.
- **mitigation** (s1): inspect Lambda REPORT lines to confirm the function completes without error (missing delete, not thrown exception) before deploying the fix.

  ```bash
  # Check Lambda REPORT lines for clean completion
  aws logs filter-log-events \
    --log-group-name "/aws/lambda/my-queue-processor" \
    --filter-pattern "REPORT" \
    --start-time "$(date -u -d '30 minutes ago' +%s)000" \
    --max-items 20 --output text --query "events[*].message"
  ```

  **Risk:** None; read-only. **Duration:** Diagnostic. When a function behind an event source mapping returns without error, Lambda deletes the batch itself: clean REPORT lines rule Cause E out for a Lambda consumer, unless partial batch responses are on and the response counts as a failure (invalid JSON; an empty, null or unknown `itemIdentifier`). **Verification:** a consumer that polls SQS itself logs processing with no delete.

### Cause Z: Unidentified

**Statement:** DLQ depth is confirmed growing but the Cause A–E indicators did not match; the driver is a less common origin (SQS service-side issue, cross-account redrive misconfig, Lambda concurrency or in-flight `OverLimit` quota, VPC endpoint connectivity, or SSE-KMS key access failure).

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): collect a full diagnostic snapshot (source and DLQ attributes, a DLQ message sample, and the DLQ depth metric), then escalate to AWS Support or the queue owner with the artefacts attached.

  ```bash
  # Collect a diagnostic bundle before escalation
  DLQ_Q="https://sqs.us-east-1.amazonaws.com/123456789012/my-queue-dlq"
  SOURCE_Q="https://sqs.us-east-1.amazonaws.com/123456789012/my-queue"
  TS=$(date +%s)

  aws sqs get-queue-attributes \
    --queue-url "$SOURCE_Q" \
    --attribute-names All > /tmp/sqs-source-attrs-$TS.json

  aws sqs get-queue-attributes \
    --queue-url "$DLQ_Q" \
    --attribute-names All > /tmp/sqs-dlq-attrs-$TS.json

  aws sqs receive-message \
    --queue-url "$DLQ_Q" \
    --max-number-of-messages 10 \
    --attribute-names All \
    --output json > /tmp/sqs-dlq-sample-$TS.json

  aws cloudwatch get-metric-statistics \
    --namespace AWS/SQS \
    --metric-name ApproximateNumberOfMessagesVisible \
    --dimensions Name=QueueName,Value=my-queue-dlq \
    --start-time "$(date -u -d '6 hours ago' +%Y-%m-%dT%H:%M:%SZ)" \
    --end-time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    --period 300 --statistics Maximum > /tmp/sqs-dlq-depth-$TS.json

  tar czf /tmp/sqs-dlq-bundle-$TS.tgz /tmp/sqs-*-$TS.json
  echo "Diagnostic bundle: /tmp/sqs-dlq-bundle-$TS.tgz"
  ```

  **Risk:** The sample file holds message bodies, which can carry customer data: attach it only where the data's owner allows. Sampling hides up to 10 DLQ messages for the DLQ's visibility timeout. Do not purge the DLQ: a purge permanently deletes all messages and discards forensic data. **Duration:** Minutes; collect, document findings, then escalate to AWS Support or the queue owner with the source queue ARN, DLQ ARN, onset time window, and consumer runtime details. **Verification:** Hand-off acknowledged by the receiving engineer and an incident ticket opened with the captured artefacts, the DLQ growth timeline, and a follow-up owner assigned.

## Prevention

- Set `maxReceiveCount` to 5-10 for most workloads to tolerate transient failures while still quarantining persistent ones within a reasonable time window.
- Set `VisibilityTimeout` above the consumer's maximum processing duration (several times it, as a rule of thumb); for Lambda event source mappings AWS recommends at least 6x the Lambda function timeout, and the function timeout must not exceed it.
- Create a CloudWatch alarm on DLQ `ApproximateNumberOfMessagesVisible > 0` — any message in the DLQ warrants investigation because it represents a processing failure.
- Set the DLQ `MessageRetentionPeriod` to 14 days (maximum) and verify it exceeds the source queue retention period; for Standard queues the DLQ uses the original enqueue timestamp, so a message that spent 3 days in the source queue has only 1 day of DLQ retention remaining with the default 4-day DLQ retention.
- Enable `ReportBatchItemFailures` on Lambda SQS event source mappings whose function returns the failed IDs in `batchItemFailures`, to prevent re-processing successfully handled items in a batch when one item fails.
- Add input schema validation in the consumer before business logic, and explicitly call `DeleteMessage` (or return successfully from Lambda) for messages that are unprocessable, after saving the payload (the deletion is permanent), to prevent them from exhausting `maxReceiveCount` retries.
- Use `ChangeMessageVisibility` in long-running consumers to extend the visibility timeout programmatically as a heartbeat rather than setting an excessively high static timeout; the maximum visibility timeout is 12 hours from first receive.
- Alert on DLQ `ApproximateNumberOfMessagesVisible` rising over consecutive 5-minute periods — sustained growth indicates an ongoing consumer failure rather than a one-time event. Do not use the DLQ's `NumberOfMessagesSent` for this: messages that SQS moves to a DLQ after `maxReceiveCount` are not counted in it.
- Alert on `ApproximateAgeOfOldestMessage` growing on the source queue — it shows processing falling behind. On a standard queue it does not see repeated failures: a message received three or more times without being deleted is left out of the metric, so it can stay flat while such messages head for the DLQ.
- For FIFO queues, implement per-message-group error isolation in the consumer so a single poison pill does not block the entire message group; track `MessageGroupId` in error logs to identify which groups are stalled.
- Implement exponential backoff in consumers for downstream dependency calls to reduce the rate at which transient failures consume `maxReceiveCount` retries.
- Automate DLQ monitoring with a scheduled Lambda function that checks DLQ depth and alerts when depth exceeds zero; optionally integrate with PagerDuty or Slack for immediate notification.

## Sources

- [AWS SQS Developer Guide — Dead-Letter Queues](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html) — Priority 1. `maxReceiveCount` semantics, `redrive policy` and `redrive allow policy` configuration, message retention period behaviour difference between Standard and FIFO DLQs (Standard: original enqueue timestamp unchanged; FIFO: reset on DLQ move), recommendation to set DLQ retention longer than source queue retention.
- [AWS SQS Developer Guide — Visibility Timeout](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html) — Priority 1. Visibility timeout mechanics (message hidden on receive, re-queued on expiry), `ChangeMessageVisibility` API for programmatic extension, 12-hour maximum from first receive, in-flight message limits (120,000 for Standard queues, `OverLimit` error), heartbeat pattern recommendation, FIFO group-level visibility semantics.
- [AWS Lambda Developer Guide — Using Lambda with Amazon SQS](https://docs.aws.amazon.com/lambda/latest/dg/with-sqs.html) — Priority 1. Lambda polling and batch deletion behaviour (deletes on success, returns the whole batch to the queue on an error), idempotency requirement. Its sub-pages: [Creating and configuring an Amazon SQS event source mapping](https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-configure.html) (6x Lambda timeout recommendation for queue `VisibilityTimeout`, `maxReceiveCount` of at least 5) and [Handling errors for an SQS event source](https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-errorhandling.html) (`ReportBatchItemFailures`, partial batch responses).
