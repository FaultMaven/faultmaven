---
id: "dynamodb-throttling"
title: "AWS DynamoDB throttling: ProvisionedThroughputExceededException and hot partitions"
domain: database
service: aws-dynamodb
symptom_class: [throughput_degradation, latency]
severity: high
scope: global
version: "1.0.3"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [provisioned-throughput-exceeded, hot-partition, gsi-throttling, adaptive-capacity, exponential-backoff]
difficulty: advanced
---

## Symptom Recognition

- Application errors / SDK exceptions:
  - `ProvisionedThroughputExceededException`
  - `ThrottlingException`
  - `RequestLimitExceeded`
- HTTP status `400 Bad Request` returned by the DynamoDB endpoint for the throttling exceptions above.
- Elevated read/write latency and retries exhausting the SDK retry queue ("retry queue is too large to finish").
- CloudWatch `AWS/DynamoDB` metrics breaching zero:
  - `ThrottledRequests` (Sum > 0), published per table and `Operation`
  - `ReadThrottleEvents` (Sum > 0)
  - `WriteThrottleEvents` (Sum > 0) — base table only unless a `GlobalSecondaryIndexName` dimension is supplied
- Throttling on a single table/index while overall consumed capacity is well below provisioned capacity (a hot-partition signature).

## Applicability

- Service: Amazon DynamoDB, both provisioned and on-demand capacity modes.
- Affected operations: `GetItem`, `Query`, `Scan`, `PutItem`, `UpdateItem`, `DeleteItem`, `BatchGetItem`, `BatchWriteItem`, and any GSI updates triggered by a base-table write.
- Required access/permissions: diagnostics need `dynamodb:DescribeTable`, `dynamodb:DescribeContributorInsights`, `dynamodb:UpdateContributorInsights`, `cloudwatch:GetMetricStatistics`, `cloudwatch:ListMetrics`; the Interventions also need `dynamodb:UpdateTable`, `dynamodb:CreateTable`, `application-autoscaling:DescribeScalableTargets`, `application-autoscaling:RegisterScalableTarget`, `application-autoscaling:PutScalingPolicy` and `cloudwatch:PutMetricAlarm`. An `AccessDenied` on a `cloudwatch` call is a missing permission of yours, not a DynamoDB throttle.
- Tools: AWS CLI v2 (`aws dynamodb`, `aws cloudwatch`), CloudWatch Contributor Insights enabled (optional but recommended for hot-key diagnosis).
- Names, numbers and dates in the commands are examples: `ProductCatalog`, `GSI_Status`, the capacity figures and the time window. Put your own in their place.

## Diagnostic Steps

### Step 1: Confirm throttling is occurring at the table/index level

```bash
aws cloudwatch list-metrics \
  --namespace AWS/DynamoDB \
  --metric-name ThrottledRequests \
  --dimensions Name=TableName,Value=ProductCatalog

aws cloudwatch get-metric-statistics \
  --namespace AWS/DynamoDB \
  --metric-name ThrottledRequests \
  --dimensions Name=TableName,Value=ProductCatalog Name=Operation,Value=PutItem \
  --start-time 2026-06-24T00:00:00Z \
  --end-time 2026-06-24T23:59:59Z \
  --period 300 \
  --statistics Sum
```

Expected output: `list-metrics` prints each dimension set of `ThrottledRequests` that reported data in the past two weeks; the metric is published per `Operation` (`PutItem`, `GetItem`, `Query`, ...), so run the second command once for each `Operation` listed. Any datapoint with `Sum` greater than `0` confirms requests were throttled in that 5-minute window. An empty `Datapoints` array is not a zero: CloudWatch returns nothing for a dimension set that was not published and does not add the operations up. After a fix, read the same dimension sets that showed throttling and look for no new datapoint above `0`. `ReadThrottleEvents` and `WriteThrottleEvents` (Step 2) can be read with `TableName` alone. Put your own incident window in place of the example dates; a window that starts 15 to 63 days ago needs a `--period` that is a multiple of 300, an older one a multiple of 3600.

### Step 2: Separate read vs write throttling and isolate a GSI

```bash
aws cloudwatch get-metric-statistics \
  --namespace AWS/DynamoDB \
  --metric-name WriteThrottleEvents \
  --dimensions Name=TableName,Value=ProductCatalog Name=GlobalSecondaryIndexName,Value=GSI_Status \
  --start-time 2026-06-24T00:00:00Z \
  --end-time 2026-06-24T23:59:59Z \
  --period 300 \
  --statistics Sum
```

Expected output: `Datapoints` with `Sum > 0` for the `GSI_Status` dimension means the GSI is throttling and applying back-pressure to base-table writes; run the same call with `ReadThrottleEvents` and with the `TableName`-only dimension to compare. Use your own incident window in place of the example dates.

### Step 3: Compare consumed vs provisioned capacity

```bash
aws cloudwatch get-metric-statistics \
  --namespace AWS/DynamoDB \
  --metric-name ConsumedReadCapacityUnits \
  --dimensions Name=TableName,Value=ProductCatalog \
  --start-time 2026-06-24T00:00:00Z \
  --end-time 2026-06-24T23:59:59Z \
  --period 300 \
  --statistics Sum
```

Expected output: `Sum` datapoints, the read capacity units consumed in each 5-minute period (use your own window in place of the example dates). Divide each `Sum` by the period (300) to get consumed units per second and compare that with the provisioned `ReadCapacityUnits` from Step 4 (run the same call with `ConsumedWriteCapacityUnits` for writes). `Average` and `Maximum` of this metric are per-request values, not a rate. If consumed capacity per second sits well below the provisioned value yet Step 1 shows throttling, suspect a hot partition rather than aggregate under-provisioning, but a throttling GSI (Step 2) and a spike shorter than the period give the same picture. The limit metrics decide (same call, same dimensions): `ReadKeyRangeThroughputThrottleEvents` or `WriteKeyRangeThroughputThrottleEvents` with `Sum > 0` counts the requests throttled at the partition limit (Cause A), `ReadProvisionedThroughputThrottleEvents` or `WriteProvisionedThroughputThrottleEvents` those throttled at the provisioned limit (Cause B). An on-demand table has no provisioned value to compare with: read these metrics only. A 5-minute figure hides short spikes.

### Step 4: Read the table's provisioned throughput and GSI list

```bash
aws dynamodb describe-table \
  --table-name ProductCatalog \
  --query 'Table.[BillingModeSummary.BillingMode, ProvisionedThroughput, GlobalSecondaryIndexes[].{Index:IndexName,Keys:KeySchema,PT:ProvisionedThroughput}]'
```

Expected output: the billing mode (`PROVISIONED` or `PAY_PER_REQUEST`), the table's provisioned RCU/WCU, and each GSI's key schema and provisioned throughput — used to map a throttling index to its partition-key attribute. In on-demand mode the provisioned values are `0`, so non-zero values mean provisioned mode even if the billing mode prints `null`.

### Step 5: Identify the hottest keys with Contributor Insights

```bash
aws dynamodb update-contributor-insights \
  --table-name ProductCatalog \
  --contributor-insights-action ENABLE

aws dynamodb describe-contributor-insights \
  --table-name ProductCatalog \
  --query '[ContributorInsightsStatus, ContributorInsightsRuleList]'
```

Expected output: `ContributorInsightsStatus` transitions to `ENABLED`; the resulting CloudWatch Contributor Insights "most throttled keys" graph names the specific partition-key (or partition+sort) value receiving disproportionate, throttled traffic. The first command changes the table's configuration: it is billed (a monthly charge per rule plus a charge per event processed; add `--contributor-insights-mode THROTTLED_KEYS` to process throttled requests only), and the graphs show key values in plaintext, so AWS says not to enable it on a table whose keys must stay KMS-encrypted. Turn it off with `--contributor-insights-action DISABLE`. It is enabled per table or index: for a GSI (Cause C) add `--index-name GSI_Status` to both commands.

## Causes

### Cause A: Low-cardinality partition key concentrates traffic on one partition
**Statement:** The table's partition key has too few distinct, evenly-accessed values (e.g. a status or date key), so one partition receives more than the per-partition limit of 3000 read units/sec or 1000 write units/sec.
**Chain:**
- root: low-cardinality / skewed partition key
- s1: a single physical partition absorbs a disproportionate share of traffic (hot partition)
- s2: that partition exceeds its 3000 RCU/sec or 1000 WCU/sec ceiling while total table capacity is unused
- D: requests to those keys fail with ProvisionedThroughputExceededException
**Indicators:**
- root: [Step 5] Contributor Insights "most throttled keys" graph is dominated by one or a few partition-key values
- s1: [Step 3] `ReadKeyRangeThroughputThrottleEvents` or `WriteKeyRangeThroughputThrottleEvents` has `Sum > 0`, with consumed capacity far below provisioned (that gap alone fits Cause C too)
- s2: [Step 1] ThrottledRequests Sum > 0 on the base table
- D: [Symptom] application logs show ProvisionedThroughputExceededException or ThrottlingException with reason `TableReadKeyRangeThroughputExceeded` or `TableWriteKeyRangeThroughputExceeded` in `ThrottlingReasons`
**Interventions:**
- **remediation** (root): Redesign the partition key for high cardinality and uniform access — switch to a key with many distinct values, or add a calculated write-sharding suffix so writes spread across N logical partitions; backfill into a new table and repoint the application.

  ```bash
  aws dynamodb create-table \
    --table-name ProductCatalog_v2 \
    --attribute-definitions AttributeName=pk_sharded,AttributeType=S AttributeName=sk,AttributeType=S \
    --key-schema AttributeName=pk_sharded,KeyType=HASH AttributeName=sk,KeyType=RANGE \
    --billing-mode PAY_PER_REQUEST
  ```

  **Risk:** the command only creates an empty on-demand table. A key redesign means migrating all data and changing every reader and writer, usually with dual writes or downtime; plan it, not mid-incident. **Verification:** re-run Step 5 — Contributor Insights shows throttled traffic distributed across many keys with no single dominant key; re-run Step 1 returns `Sum = 0`.
- **mitigation** (s1): Raise table-wide provisioned capacity for short-term headroom while the partition-key redesign ships.

  ```bash
  aws dynamodb update-table \
    --table-name ProductCatalog \
    --provisioned-throughput ReadCapacityUnits=4000,WriteCapacityUnits=2000
  ```

  **Risk:** the numbers are examples and absolute: read Step 4 and set both above the current values (a lower one cuts capacity and uses a daily decrease). Provisioned mode only; with auto scaling, raise the scalable target's range instead. Raising table-wide capacity costs more and does not fix the skew if a single key still exceeds the per-partition limit. **Duration:** until the partition-key redesign ships. **Verification:** Step 1 `ThrottledRequests` Sum trends toward 0.

### Cause B: Aggregate provisioned capacity is below sustained demand
**Statement:** The table is in `PROVISIONED` mode and consumed read or write capacity has risen to meet or exceed the configured `ReadCapacityUnits`/`WriteCapacityUnits`, so even evenly-distributed traffic is throttled.
**Chain:**
- root: provisioned RCU/WCU set below sustained workload demand
- s1: consumed capacity reaches the provisioned ceiling table-wide
- D: requests are throttled with ProvisionedThroughputExceededException
**Indicators:**
- root: [Step 4] describe-table shows `BillingMode` PROVISIONED with low ProvisionedThroughput relative to load
- s1: [Step 3] consumed capacity per second (`Sum` ÷ period) is at or near provisioned units (not a hot-partition pattern)
- D: [Step 1] ThrottledRequests Sum > 0; [Step 5] the throttled keys are many, with no dominant one
**Interventions:**
- **remediation** (root): Raise provisioned capacity to cover sustained demand, or convert to on-demand (`PAY_PER_REQUEST`) so capacity scales automatically; pre-warm with warm throughput ahead of known spikes.

  ```bash
  aws dynamodb update-table \
    --table-name ProductCatalog \
    --billing-mode PAY_PER_REQUEST
  ```

  **Risk:** the switch can take several minutes; until then the table delivers its provisioned throughput. At most four switches to on-demand per 24 hours (back at any time). Billing becomes per request. On-demand is still throttled at partition limits (Cause A) and above the table quota (40,000 units by default). **Verification:** re-run Step 3 — consumed capacity no longer pinned at a ceiling; Step 1 `ThrottledRequests` returns `Sum = 0`.
- **defensive_fix** (s1): Enable auto scaling: register a scalable target, then attach a target-tracking policy (the target alone scales nothing). `1000`/`8000` are examples: registering moves current capacity inside the range at once, so set the range around the Step 4 value. Repeat for read capacity and each GSI.

  ```bash
  aws application-autoscaling register-scalable-target \
    --service-namespace dynamodb \
    --resource-id "table/ProductCatalog" \
    --scalable-dimension "dynamodb:table:WriteCapacityUnits" \
    --min-capacity 1000 --max-capacity 8000

  aws application-autoscaling put-scaling-policy \
    --service-namespace dynamodb \
    --resource-id "table/ProductCatalog" \
    --scalable-dimension "dynamodb:table:WriteCapacityUnits" \
    --policy-name ProductCatalogWriteScaling \
    --policy-type TargetTrackingScaling \
    --target-tracking-scaling-policy-configuration '{"PredefinedMetricSpecification":{"PredefinedMetricType":"DynamoDBWriteCapacityUtilization"},"TargetValue":70.0}'
  ```

  **Risk:** both calls overwrite an existing target or same-named policy; look first with `aws application-autoscaling describe-scalable-targets --service-namespace dynamodb`. **Verification:** consumed capacity stays below the dynamically-scaled provisioned value; Step 1 stays at 0 through the next traffic peak.

### Cause C: GSI back-pressure throttles base-table writes
**Statement:** A global secondary index has insufficient write capacity or a hot GSI partition key (e.g. `status` with few values), so the GSI throttles and propagates back-pressure that throttles the base-table write even when the base table has ample capacity.
**Chain:**
- root: GSI under-provisioned or its partition key is low-cardinality
- s1: the GSI cannot absorb the index-write volume from base-table updates
- s2: GSI back-pressure throttles the originating base-table write
- D: writes fail with ProvisionedThroughputExceededException / ThrottlingException
**Indicators:**
- root: [Step 4] describe-table shows the GSI key schema uses a low-cardinality attribute and/or low ProvisionedThroughput
- s1: [Step 2] WriteThrottleEvents Sum > 0 when the GlobalSecondaryIndexName dimension is supplied
- s2: [Step 1] base-table ThrottledRequests Sum > 0 with no base-table hot key in Step 5
- D: [Symptom] write paths log ThrottlingException / ProvisionedThroughputExceededException with an `IndexWrite...` reason and the index's ARN in `ThrottlingReasons`
**Interventions:**
- **remediation** (root): Provision the GSI's write capacity to match the base-table write rate; for a hot GSI partition, build a new index on a higher-cardinality or sharded key.

  ```bash
  # example values: read the current ones in Step 4, set both above them
  aws dynamodb update-table \
    --table-name ProductCatalog \
    --global-secondary-index-updates '[{"Update":{"IndexName":"GSI_Status","ProvisionedThroughput":{"ReadCapacityUnits":3000,"WriteCapacityUnits":3000}}}]'
  ```

  **Risk:** a value below the current one lowers the index's capacity and uses a daily decrease. `Update` changes throughput only, in provisioned mode; it does not cure a hot GSI partition (reason `IndexWriteKeyRangeThroughputExceeded`). **Verification:** re-run Step 2 against the `GSI_Status` dimension — `WriteThrottleEvents` Sum returns to 0; base-table writes succeed.
- **mitigation** (s1): If nothing reads the throttling GSI itself, delete it (deleting another one does not help). The first command prints the index's definition: keep it.

  ```bash
  aws dynamodb describe-table --table-name ProductCatalog \
    --query 'Table.GlobalSecondaryIndexes[?IndexName==`GSI_Status`]'

  aws dynamodb update-table \
    --table-name ProductCatalog \
    --global-secondary-index-updates '[{"Delete":{"IndexName":"GSI_Status"}}]'
  ```

  **Risk:** the index is gone for good and every query on it fails; table data is kept. Run it only if its query owners agree and Step 3's call with `Name=GlobalSecondaryIndexName,Value=GSI_Status` added shows `Sum` 0 (not empty) over your least frequent job's cycle (`--period 86400`). Undo is a new index built by backfill: slow on a large table, unusable until `ACTIVE`. **Duration:** until a replacement GSI is built. **Verification:** Step 2 on the index returns no new datapoints; base-table throttling clears.

### Cause D: No exponential backoff, so transient/adaptive-capacity throttles surface as hard errors
**Statement:** The client does not implement (or has disabled) the SDK's exponential-backoff retry, so brief throttles that DynamoDB adaptive capacity would absorb within seconds bubble up as application-visible ProvisionedThroughputExceededException failures.
**Chain:**
- root: exponential-backoff retry missing or disabled in the client
- s1: short-lived throttles (e.g. before adaptive capacity reallocates) are not retried and ride out
- D: transient throttles become user-facing errors
**Indicators:**
- root: [Symptom] client config shows retries set to 0 or a custom client that bypasses SDK backoff
- s1: [Step 1] ThrottledRequests appears in brief bursts that resolve on their own within minutes
- D: [Symptom] application surfaces ProvisionedThroughputExceededException instead of silently succeeding on retry
**Interventions:**
- **defensive_fix** (s1): Use the AWS SDK default retry/backoff (progressively longer waits — e.g. up to 50 ms, then 100 ms, then 200 ms) and raise max retry attempts; for batch operations, back off the whole batch so the individual requests are far more likely to succeed.

  ```bash
  # run as the application's user on the application's host: writes ~/.aws/config
  aws configure set default.retry_mode standard
  aws configure set default.max_attempts 10
  ```

  **Risk:** the two settings go to the `[default]` profile of the shared config file, which the AWS CLI and the SDKs read, and replace the values there (`aws configure get default.retry_mode` prints the current one). A retry setting made in the client's own code (this Cause's root) or in `AWS_RETRY_MODE`/`AWS_MAX_ATTEMPTS` overrides the file, so change it there. `max_attempts` counts the first call. More attempts mean a longer wait before an error surfaces. `adaptive` mode is not used: it adds a client-side rate limiter that can delay every request of the client, and AWS does not recommend it as a general default. **Verification:** with backoff enabled, brief throttle bursts in Step 1 no longer correlate with application errors; the SDK retry eventually succeeds.

### Cause Z: Unidentified
**Statement:** Throttling persists but none of the above roots match — escalate with a full diagnostic snapshot.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): Capture a complete diagnostic snapshot (metrics window, table description, Contributor Insights output) and escalate to the DynamoDB SME / AWS Support.

  ```bash
  aws dynamodb describe-table --table-name ProductCatalog > /tmp/ddb-describe.json
  aws dynamodb describe-contributor-insights --table-name ProductCatalog > /tmp/ddb-ci.json
  # one call and one file per Operation that Step 1 listed; use your own incident window
  aws cloudwatch get-metric-statistics --namespace AWS/DynamoDB --metric-name ThrottledRequests \
    --dimensions Name=TableName,Value=ProductCatalog Name=Operation,Value=PutItem \
    --start-time 2026-06-24T00:00:00Z --end-time 2026-06-24T23:59:59Z \
    --period 300 --statistics Sum > /tmp/ddb-throttle-PutItem.json
  ```

  **Risk:** snapshot-only, no change applied — throttling continues until the SME acts. **Duration:** until escalation is answered. **Verification:** SME confirms receipt of the files and assigns a root cause.

## Prevention

- Design partition keys for high cardinality and uniform access from the start; add write-sharding suffixes for known hot entities so no single key exceeds 3000 RCU/sec or 1000 WCU/sec.
- Mirror partition-key cardinality rules onto every GSI; a base table can be balanced while a low-cardinality GSI partition key (e.g. `status`) silently throttles writes.
- Keep CloudWatch Contributor Insights enabled in `THROTTLED_KEYS` mode on busy tables and indexes to surface hot keys before they cause incidents.
- Prefer on-demand (`PAY_PER_REQUEST`), or enable auto scaling and pre-provision warm throughput ahead of expected traffic spikes, so adaptive/burst capacity has headroom.
- Always run the AWS SDK default exponential backoff with adequate `max_attempts`; never disable retries on DynamoDB clients.
- Alarm on throttling so it is caught early: one alarm for `WriteThrottleEvents` and one for `ReadThrottleEvents`. `TableName` alone covers the table only, so add a pair per GSI with `GlobalSecondaryIndexName`. `put-metric-alarm` overwrites an existing alarm of the same name; the SNS topic is an example:

  ```bash
  aws cloudwatch put-metric-alarm \
    --alarm-name ProductCatalogWriteThrottleEvents \
    --alarm-description "Alarm when DynamoDB write requests are throttled" \
    --namespace AWS/DynamoDB \
    --metric-name WriteThrottleEvents \
    --dimensions Name=TableName,Value=ProductCatalog \
    --statistic Sum --threshold 0 --comparison-operator GreaterThanThreshold \
    --period 300 --unit Count --evaluation-periods 1 \
    --treat-missing-data notBreaching \
    --alarm-actions arn:aws:sns:us-east-1:123456789012:dynamodb-throttling
  ```

## Sources

- [Error handling with DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Programming.Errors.html) — exact exception strings (`ProvisionedThroughputExceededException`, `ThrottlingException`, `RequestLimitExceeded`), HTTP 400 classification, SDK auto-retry behavior, and the exponential-backoff progression (50/100/200 ms) including batch-operation backoff guidance.
- [Designing partition keys to distribute your workload](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/bp-partition-key-uniform-load.html) — hot partitions from low-cardinality/skewed partition keys (status codes and rounded dates as the documented "Bad" uniformity examples), design for many distinct, evenly-accessed key values — grounds Cause A's root and the partition-key Prevention guidance.
- [Using write sharding to distribute workloads evenly](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/bp-partition-key-sharding.html) — random and calculated write-sharding suffixes that expand the partition-key space — grounds Cause A's sharding-suffix remediation and the Prevention sharding guidance.
- [Understanding GSI write throttling and back pressure](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/gsi-throttling.html) — GSI back-pressure mechanism and the low-cardinality `status` GSI example used in Cause C.
- [CloudWatch throttling metrics](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/TroubleshootingThrottling-cloudwatch.html) — `ThrottledRequests`, `ReadThrottleEvents`, `WriteThrottleEvents` semantics and the GSI dimension requirement.
- [DynamoDB burst and adaptive capacity](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/burst-adaptive-capacity.html) — adaptive capacity behavior and the 3000 RCU/sec, 1000 WCU/sec per-partition limits.
- [Monitoring metrics in DynamoDB with Amazon CloudWatch](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Monitoring-metrics-with-Amazon-CloudWatch.html) — `get-metric-statistics` command form used in Steps 1-3.
- [Creating CloudWatch alarms in DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Monitoring-metrics-creating-cloudwatch-alarms.html) — `put-metric-alarm` form used in Prevention.
- [CloudWatch Contributor Insights for DynamoDB: How it works](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/contributorinsights_HowItWorks.html) — most-throttled-keys graphs and `THROTTLED_KEYS` mode used in Step 5.
- [describe-contributor-insights — AWS CLI Reference](https://docs.aws.amazon.com/cli/latest/reference/dynamodb/describe-contributor-insights.html) — `describe-contributor-insights` command form used in Step 5.
- [update-contributor-insights — AWS CLI Reference](https://docs.aws.amazon.com/cli/latest/reference/dynamodb/update-contributor-insights.html) — `update-contributor-insights` form, `--index-name`, `--contributor-insights-mode`, and the plaintext-keys warning used in Step 5.
- [DynamoDB metrics and dimensions](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html) — dimensions of `ThrottledRequests`, the `Sum` ÷ period method for consumed capacity, and the key-range throttle metrics used in Steps 1 and 3.
- [Diagnosing throttling](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/throttling-diagnosing-workflow.html) — the `ThrottlingReasons` values that separate Causes A, B and C.
- [Quotas in Amazon DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/ServiceQuotas.html) — the daily limit on provisioned capacity decreases in Causes A and C.
- [Managing Global Secondary Indexes](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/GSI.OnlineOps.html) — deleting and rebuilding an index in Cause C.
- [Using the AWS CLI to manage DynamoDB auto scaling](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/AutoScaling.CLI.html) — the scalable target and scaling policy pair in Cause B.
- [Considerations when switching capacity modes](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/bp-switching-capacity-modes.html) — the four-switches limit and switch duration in Cause B.
- [Retry behavior — AWS SDKs and Tools Reference Guide](https://docs.aws.amazon.com/sdkref/latest/guide/feature-retry-behavior.html) — retry modes, `max_attempts` and configuration precedence in Cause D.
