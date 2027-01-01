---
id: "pubsub-subscription-backlog"
title: "GCP Pub/Sub Subscription Backlog: Undelivered Messages Growing"
domain: messaging
service: gcp-pubsub
symptom_class: [latency, throughput_degradation]
severity: high
scope: global
version: "1.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [num-undelivered-messages, oldest-unacked-message-age, ack-deadline, flow-control, ordering-key]
difficulty: advanced
---

## Symptom Recognition

- `subscription/num_undelivered_messages` rising and not draining (backlog count climbing).
- `subscription/oldest_unacked_message_age` increasing in seconds, trending toward the subscription's message retention duration.
- `subscription/backlog_bytes` growing over time.
- End-to-end delivery latency increasing; consumers process events minutes/hours late.
- Monitoring alert: "oldest unacked message age exceeded threshold" or backlog SLO breach.
- Cloud Monitoring "Delivery latency health score" chart flags contributing factors (expired acks, high redelivery, too few open StreamingPull connections).

## Applicability

- Service: Google Cloud Pub/Sub pull or StreamingPull subscriptions. Push subscriptions are outside this runbook: the flow-control and StreamingPull checks do not apply to them.
- Access: IAM roles `roles/pubsub.viewer` (describe/metrics) and `roles/pubsub.editor` (update subscription, seek). `roles/monitoring.viewer` to read metrics.
- Tools: `gcloud` CLI (Cloud SDK), `curl` 7.55 or later and GNU `date` for the Monitoring API calls (or Metrics Explorer), the subscriber client library config (flow control / lease management).
- Region/project context known: `PROJECT_ID`, `SUBSCRIPTION_ID`, `TOPIC_ID`.

## Diagnostic Steps

### Step 1: Inspect subscription configuration

```bash
gcloud pubsub subscriptions describe SUBSCRIPTION_ID \
  --project=PROJECT_ID
```

Expected output: shows `ackDeadlineSeconds`, `messageRetentionDuration`, `enableMessageOrdering`, `enableExactlyOnceDelivery`, `deadLetterPolicy`, and `retryPolicy`. Note the ack deadline and whether ordering/exactly-once are enabled.

### Step 2: Read the backlog and delivery metrics

```bash
M=num_undelivered_messages   # then oldest_unacked_message_age, expired_ack_deadlines_count
gcloud auth print-access-token | sed 's/^/Authorization: Bearer /' | \
curl -s -G -H @- "https://monitoring.googleapis.com/v3/projects/PROJECT_ID/timeSeries" \
  --data-urlencode "filter=metric.type=\"pubsub.googleapis.com/subscription/$M\" AND resource.labels.subscription_id=\"SUBSCRIPTION_ID\"" \
  --data-urlencode "interval.startTime=$(date -u -d '-30 minutes' +%Y-%m-%dT%H:%M:%SZ)" \
  --data-urlencode "interval.endTime=$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --data-urlencode "view=FULL"
```

Expected output: JSON with a `timeSeries` list whose `points` run from newest to oldest. Read the three metrics to see whether the backlog count, the age, and the ack-expiry rate are all climbing. gcloud has no command that reads time series, so this calls the Monitoring API; the access token goes in on standard input (`-H @-`), not on a command line. Metrics Explorer in the console shows the same series.

### Step 3: Sample undelivered messages without acking

```bash
gcloud pubsub subscriptions pull SUBSCRIPTION_ID \
  --project=PROJECT_ID \
  --limit=10 \
  --format='value(message.orderingKey, message.publishTime)'
```

Expected output: up to 10 messages with their `orderingKey` and `publishTime`. Many rows sharing one `orderingKey` (or old `publishTime`s) indicates a hot ordering key or stalled delivery. Never add `--auto-ack`: it acknowledges what it pulls, and the subscribers never get those messages. Even without it this is a delivery: the pulled messages are leased to this command until the ack deadline passes and are then redelivered, with ordering enabled together with every later message of the same key, and on a subscription with a dead-letter policy each delivery is counted. Keep the limit small and do not run it in a loop.

### Step 4: Check open StreamingPull connections and ack latency

```bash
M=open_streaming_pulls   # then ack_latencies
gcloud auth print-access-token | sed 's/^/Authorization: Bearer /' | \
curl -s -G -H @- "https://monitoring.googleapis.com/v3/projects/PROJECT_ID/timeSeries" \
  --data-urlencode "filter=metric.type=\"pubsub.googleapis.com/subscription/$M\" AND resource.labels.subscription_id=\"SUBSCRIPTION_ID\"" \
  --data-urlencode "interval.startTime=$(date -u -d '-30 minutes' +%Y-%m-%dT%H:%M:%SZ)" \
  --data-urlencode "interval.endTime=$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --data-urlencode "view=FULL"
```

Expected output: the number of open StreamingPull streams. A value at or near zero, or far below the number of subscriber replicas, while the backlog grows indicates too little subscriber capacity. `ack_latencies` (a distribution) shows how long subscribers take to acknowledge.

## Causes

### Cause A: Ack deadline too short for processing time

**Statement:** The subscription's `ackDeadlineSeconds` is shorter than the subscriber's per-message processing time and the subscriber does not extend the deadline, so messages are not acked in time and Pub/Sub redelivers them, inflating the backlog with repeated deliveries.
**Chain:**
- root: ack deadline shorter than real processing time
- s1: messages exceed the deadline and ack-deadline expirations accumulate
- s2: Pub/Sub redelivers expired messages, multiplying outstanding/duplicate work
- D: undelivered-message backlog and oldest-unacked age grow
**Indicators:**
- root: [Step 1] `ackDeadlineSeconds` (default 10) is below the known processing time, and the subscriber does not extend deadlines itself: it uses unary pull or its own client without `modifyAckDeadline`, or processing outlasts the client library's maximum extension period
- s1: [Step 2] `subscription/expired_ack_deadlines_count` is non-zero and rising
- s2: [Symptom] same messages reappear; delivery-latency health score flags expired acks
**Interventions:**
- **remediation** (root): raise the subscription ack deadline above the p99 processing time (10 to 600 seconds). Note Step 1's current value first: the undo is the same command with it. A high value delays the redelivery of messages whose processing failed.

  ```bash
  gcloud pubsub subscriptions update SUBSCRIPTION_ID \
    --project=PROJECT_ID \
    --ack-deadline=120
  ```

  **Verification:** re-run Step 2; `subscription/expired_ack_deadlines_count` falls to ~0 and `num_undelivered_messages` begins draining.
- **defensive_fix** (s1): ensure the subscriber uses lease management (modifyAckDeadline / client auto-extension) so long-running messages keep extending their deadline instead of expiring; keep flow control aligned (see Cause B).

  ```bash
  gcloud pubsub subscriptions describe SUBSCRIPTION_ID \
    --project=PROJECT_ID \
    --format='value(ackDeadlineSeconds)'
  ```

  **Verification:** ack latencies stay below the (extended) deadline; expired-ack count stays flat under load.

### Cause B: Flow control limit set too high for subscriber capacity

**Statement:** The subscriber's flow control lets it pull more messages than it can process and acknowledge in time, so acknowledgment deadlines expire, the messages are redelivered, and the redelivered duplicates add to the load.
**Chain:**
- root: the maximum number of outstanding messages exceeds what the subscriber can process within the deadline
- s1: subscriber holds more outstanding messages than it can ack in time
- s2: deadlines expire and duplicates are redelivered, overflowing the subscriber
- D: backlog and oldest-unacked age keep growing
**Indicators:**
- root: [Step 4] subscribers are connected (`open_streaming_pulls` matches the replica count), and the flow-control setting in the subscriber's code or configuration is unset or far above what one instance finishes within the deadline
- s1: [Step 2] `subscription/expired_ack_deadlines_count` rising. An ack deadline that is too short shows the same; the root indicators tell the two apart (whether the subscriber extends deadlines, and how many messages it holds at once)
- s2: [Symptom] the same message IDs are delivered repeatedly; subscriber CPU/memory pegged
**Interventions:**
- **remediation** (root): reduce the maximum number of outstanding messages (and bytes) in the subscriber's flow-control configuration, so the client pulls only what it can ack in time. There is no value that fits all: set it from the measured throughput of one instance. Example (Python client):

  ```python
  from google.cloud import pubsub_v1
  flow_control = pubsub_v1.types.FlowControl(max_messages=100, max_bytes=10 * 1024 * 1024)
  subscriber.subscribe(subscription_path, callback=cb, flow_control=flow_control)
  ```

  It takes effect when the subscriber is redeployed; the subscriber's owner makes the change. **Verification:** re-run Step 2; the expired-ack count drops and `num_undelivered_messages` trends down as duplicates stop.
- **defensive_fix** (s1): run enough subscriber replicas, each with its own open StreamingPull streams, that total capacity exceeds the publish rate. **Verification:** Step 4 shows `open_streaming_pulls` rising with the replica count, and the backlog drains.

### Cause C: Slow or under-provisioned subscribers

**Statement:** The aggregate subscriber fleet processes messages slower than the publish rate (insufficient replicas, regressed code, or resource exhaustion), so messages accumulate faster than they are acked.
**Chain:**
- root: subscriber processing throughput below publish throughput
- s1: messages arrive faster than they are acked
- s2: unacked messages accumulate in the subscription
- D: num_undelivered_messages and oldest_unacked_message_age rise together
**Indicators:**
- root: [Step 4] `open_streaming_pulls` is zero or below the number of subscriber replicas, or `ack_latencies` rose when the backlog began (a deploy, a slow dependency)
- s1: [Step 2] `num_undelivered_messages` and `oldest_unacked_message_age` increase together while `expired_ack_deadlines_count` stays near zero: messages wait, they are not redelivered
- s2: [Symptom] subscriber CPU/memory/network saturated; recent deploy correlates with onset
**Interventions:**
- **remediation** (root): raise subscriber capacity above the publish rate: more replicas, each holding its own StreamingPull streams, or the slow code or dependency fixed (roll back the deploy the onset follows). This is done where the subscribers run; there is no Pub/Sub command for it. Use the backlog metrics as the autoscaling signal. **Verification:** re-run Step 2; `num_undelivered_messages` decreases and `oldest_unacked_message_age` stops climbing.
- **mitigation** (s2): when the backlog is known to be worthless or unprocessable, the owner of the data the subscription carries can discard it by seeking the subscription to a timestamp. This runbook gives no command that seeks a subscription. Collect for that owner (read-only): Step 1's `retainAckedMessages` and `messageRetentionDuration`, Step 2's backlog size and age, Step 3's sample.

  ```bash
  gcloud pubsub subscriptions describe SUBSCRIPTION_ID --project=PROJECT_ID \
    --format='yaml(retainAckedMessages, messageRetentionDuration, topic)'
  ```

  **Risk:** seeking to a time marks every message received before that time as acknowledged, the good ones with the bad, and the subscribers never get them. It can be taken back only by a seek to an earlier time while the subscription retains acknowledged messages or the topic has message retention, or by a seek to a snapshot made beforehand (`gcloud pubsub snapshots create`; a snapshot lives 7 days minus the age of the oldest unacked message, and cannot be made when that leaves under 1 hour). Without one of these the loss is permanent. **Duration:** one decision by the data's owner, not a routine. **Verification:** after the owner's seek, `oldest_unacked_message_age` falls and the subscribers keep up.

### Cause D: Hot ordering key causing head-of-line blocking

**Statement:** Message ordering is enabled and much of the traffic shares one ordering key, so messages for that key are processed one after another, and a single slow, unacknowledged or nacked message holds back every later message for the key.
**Chain:**
- root: traffic skewed onto one ordering key with ordering enabled
- s1: messages for that key are delivered in order, each only after the one before it is acknowledged, at the speed of the subscriber
- s2: a message that is not acknowledged is redelivered together with all later messages for the key, acknowledged ones included
- D: oldest_unacked_message_age rises and backlog for that key cannot drain
**Indicators:**
- root: [Step 1] `enableMessageOrdering: true` on the subscription
- s1: [Step 3] pulled sample shows many messages sharing one `orderingKey`
- s2: [Step 2] `subscription/oldest_unacked_message_age` rising while the subscribers are not saturated and `expired_ack_deadlines_count` stays low
**Interventions:**
- **remediation** (root): publish with the most granular ordering keys the data allows and cut the per-message processing time. If order is not needed, publish without ordering keys and consume from a subscription without ordering; the property cannot be changed on an existing subscription, so that is a new one:

  ```bash
  gcloud pubsub subscriptions create SUBSCRIPTION_ID_UNORDERED \
    --project=PROJECT_ID \
    --topic=TOPIC_ID
  ```

  It gets default settings, not the old one's (Step 1). The backlog stays on the old subscription, whose subscribers must drain it; while both exist each receives every new message, so move the consumers rather than run both. **Verification:** re-run Step 3 — pulled messages span many ordering keys; `oldest_unacked_message_age` declines.
- **defensive_fix** (s2): do not nack a message to skip it: acknowledge a message that will never be processed, and give the subscription a retry policy with exponential backoff. A dead-letter topic takes messages that keep failing out of the stream. This runbook gives no command that sets a dead-letter policy. Check first (read-only):

  ```bash
  gcloud pubsub subscriptions describe SUBSCRIPTION_ID --project=PROJECT_ID \
    --format='yaml(deadLetterPolicy, retryPolicy)'
  # The dead-letter topic must have a subscription of its own
  gcloud pubsub topics list-subscriptions DLQ_TOPIC_ID --project=PROJECT_ID
  ```

  In words: `gcloud pubsub subscriptions update --dead-letter-topic --max-delivery-attempts` (5 to 100, counted approximately). A message forwarded to a topic with no subscription is lost, forwarded messages lose their order, and forwarding works only once the Pub/Sub service agent has the publisher role on the dead-letter topic and the subscriber role on this subscription. The project's owner decides those IAM grants. **Verification:** failing messages arrive on the dead-letter topic's subscription and the key's backlog falls.

### Cause Z: Unidentified

**Statement:** Backlog growth persists after ruling out ack-deadline expiry, flow-control limits, subscriber capacity, and hot ordering keys; the root cause is not yet identified from available signals.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the Pub/Sub SME / on-call.

  ```bash
  gcloud pubsub subscriptions describe SUBSCRIPTION_ID --project=PROJECT_ID > sub_describe.txt
  for M in num_undelivered_messages oldest_unacked_message_age expired_ack_deadlines_count ack_latencies open_streaming_pulls; do
    gcloud auth print-access-token | sed 's/^/Authorization: Bearer /' | \
    curl -s -G -H @- "https://monitoring.googleapis.com/v3/projects/PROJECT_ID/timeSeries" \
      --data-urlencode "filter=metric.type=\"pubsub.googleapis.com/subscription/$M\" AND resource.labels.subscription_id=\"SUBSCRIPTION_ID\"" \
      --data-urlencode "interval.startTime=$(date -u -d '-30 minutes' +%Y-%m-%dT%H:%M:%SZ)" \
      --data-urlencode "interval.endTime=$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
      --data-urlencode "view=FULL" >> sub_metrics.txt
  done
  gcloud pubsub subscriptions pull SUBSCRIPTION_ID --project=PROJECT_ID --limit=20 \
    --format='value(message.orderingKey, message.publishTime)' >> sub_sample.txt
  ```

  **Risk:** the sample pull takes up to 20 messages away from the subscribers until the ack deadline passes, after which they are redelivered. **Duration:** one-time capture. **Verification:** `sub_describe.txt`, `sub_metrics.txt`, and `sub_sample.txt` are attached to the incident before escalation.

## Prevention

- Set `ackDeadlineSeconds` to comfortably exceed p99 processing time and enable client-side lease auto-extension for long-running work.
- Tune subscriber flow control (`max_outstanding_messages`, max outstanding bytes) to measured per-instance throughput; never leave it unbounded.
- Autoscale subscribers on `subscription/num_undelivered_messages` and/or `subscription/oldest_unacked_message_age` so capacity tracks publish rate.
- Alert on `subscription/oldest_unacked_message_age` approaching the message retention duration and on rising `subscription/expired_ack_deadlines_count`.
- Use ordering keys only when strictly required, with high key cardinality to avoid hot-key head-of-line blocking.
- Configure a dead-letter topic with `--max-delivery-attempts` (5–100) so poison messages are quarantined instead of looping the backlog.

## Sources

- [Troubleshooting](https://docs.cloud.google.com/pubsub/docs/troubleshooting) — top-level Pub/Sub troubleshooting entry point (confirmed backlog diagnostics live in the pull-troubleshooting/monitoring subpages).
- [Pull troubleshooting](https://docs.cloud.google.com/pubsub/docs/pull-troubleshooting) — primary source: causes of growing pull backlog (ack-deadline expiry, flow control, slow subscribers, redelivery/nacks, ordering/exactly-once), metric names, and the delivery-latency health score.
- [Monitor subscription](https://docs.cloud.google.com/pubsub/docs/monitor-subscription) — backlog/delivery metric list and monitoring guidance (oldest unacked, unacked-by-region, delivery latency health score).
- [Ordering](https://docs.cloud.google.com/pubsub/docs/ordering) — ordering-key throughput (1 MBps/key), head-of-line blocking on redelivery, hot-key detection via oldest_unacked_message_age, `--enable-message-ordering` immutability.
- [Lease management](https://docs.cloud.google.com/pubsub/docs/lease-management) — ack-deadline auto-extension based on p99 ack latency.
- [Update](https://docs.cloud.google.com/sdk/gcloud/reference/pubsub/subscriptions/update) — `gcloud pubsub subscriptions update` flags (`--ack-deadline`, `--dead-letter-topic`, `--max-delivery-attempts`, `--enable-exactly-once-delivery`).
- [Describe](https://docs.cloud.google.com/sdk/gcloud/reference/pubsub/subscriptions/describe) — `gcloud pubsub subscriptions describe` syntax.
- [Pull](https://docs.cloud.google.com/sdk/gcloud/reference/pubsub/subscriptions/pull) — `gcloud pubsub subscriptions pull` syntax and flags.
- [Dead letter topics](https://docs.cloud.google.com/pubsub/docs/dead-letter-topics) — dead-letter policy (`--max-delivery-attempts` range 5–100, counted approximately), the service agent's publisher and subscriber roles, delivery-attempt tracking.
- [Replay and purge messages with seek](https://docs.cloud.google.com/pubsub/docs/replay-overview) — what a seek to a time acknowledges, when it can be reversed, snapshot lifetime.
- [Flow control](https://docs.cloud.google.com/pubsub/docs/flow-control) — subscriber flow-control settings and the Python `FlowControl` example.
- [projects.timeSeries.list](https://docs.cloud.google.com/monitoring/api/ref_v3/rest/v3/projects.timeSeries/list) — the Monitoring API call behind Steps 2 and 4 (`filter`, `interval`, `view`).
