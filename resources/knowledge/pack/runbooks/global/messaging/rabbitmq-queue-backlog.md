---
id: "rabbitmq-queue-backlog"
title: "RabbitMQ Queue Backlog and Dead-Letter Accumulation"
domain: messaging
service: rabbitmq
symptom_class: [latency, throughput_degradation]
severity: high
scope: global
version: "2.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [rabbitmq, queue, backlog, dead-letter, dlx, prefetch, consumer, quorum]
difficulty: intermediate
---

## Symptom Recognition

- `messages_ready` metric on affected queues grows steadily in the RabbitMQ Management UI (port 15672)
- `rabbitmqctl list_queues` shows queues with high `messages` count and zero or very few `consumers`
- End-to-end message latency (publish timestamp to consumer acknowledgment) grows beyond SLA threshold
- Dead-letter queue depth increases — indicating repeated consumer rejections or TTL expiry
- Prometheus metric `rabbitmq_queue_messages` keeps growing (per queue only where per-object metrics are scraped; the default endpoint aggregates across queues)
- Publisher connections show `blocking` or `blocked` once the backlog has set a memory or disk alarm (`flow` alone is per-connection flow control and appears with no alarm)
- Consumer `basic.nack` or `basic.reject` rate increases in Management UI statistics tab
- Consumer application logs show processing errors, downstream timeouts, or unhandled exceptions
- `redeliver_details.rate` is elevated relative to `ack_details.rate` — indicating retry loops

## Applicability

Applies to RabbitMQ 3.10+, classic and quorum queues. Streams are not covered: reading a stream removes nothing from it, and streams do not dead-letter. Requires CLI access to `rabbitmqctl` and `rabbitmq-diagnostics`, plus HTTP access to the RabbitMQ Management API (default port 15672). `rabbitmqctl list_queues`, `list_consumers`, `list_policies` and `set_policy` act on one virtual host, `/` unless `-p <vhost>` is given: repeat them for each virtual host in use. Consumer applications must use manual acknowledgment mode (`basic.ack` / `basic.nack` / `basic.reject`). Does not cover MQTT or STOMP protocol consumers.

## Diagnostic Steps

### Step 1: Identify queues with growing backlogs

```bash
# name comes last so that a queue name with a blank cannot shift the numeric columns
rabbitmqctl list_queues --no-table-headers messages messages_ready messages_unacknowledged consumers memory name \
  | sort -k1,1nr | head -20
```

Expected output: The 20 deepest queues, as `messages messages_ready messages_unacknowledged consumers memory name`. Queues with high `messages_ready` and low `consumers` are accumulating. Queues with `consumers=0` are fully stalled.

### Step 2: Check publish rate vs acknowledge rate per queue

```bash
# <netrc-file>: a file only you can read, one line "machine localhost login <user> password <password>"
curl -s --netrc-file <netrc-file> \
  "http://localhost:15672/api/queues?sort=messages&sort_reverse=true" | \
  python3 -c "
import sys, json
queues = json.load(sys.stdin)
for q in queues[:20]:
    pub = q.get('message_stats', {}).get('publish_details', {}).get('rate', 0)
    ack = q.get('message_stats', {}).get('ack_details', {}).get('rate', 0)
    redeliver = q.get('message_stats', {}).get('redeliver_details', {}).get('rate', 0)
    print(f\"{q['name']:50s} msgs={q.get('messages',0):>8,} consumers={q.get('consumers',0):>3} pub={pub:.1f}/s ack={ack:.1f}/s redeliver={redeliver:.1f}/s\")
"
```

Expected output: Queues where publish rate exceeds ack rate are actively accumulating. High `redeliver` rate signals a requeue loop.

### Step 3: Check consumer prefetch count per channel

```bash
rabbitmqctl list_channels pid name messages_unacknowledged prefetch_count consumer_count
# Which queue each channel consumes from: channel_pid is the pid in the first column above
rabbitmqctl list_consumers queue_name channel_pid consumer_tag prefetch_count
```

Expected output: Each row of the first command shows one channel; the second names the queue behind each channel. If `messages_unacknowledged` equals `prefetch_count` for many channels, consumers are prefetch-saturated and processing is stalled. A `prefetch_count` of 1 is the throughput bottleneck indicator.

### Step 4: Inspect dead-letter queue configuration and depth

```bash
# Find queues with a dead-letter exchange configured
rabbitmqctl list_queues name arguments | grep -i "dead-letter\|x-dead-letter"

# Check depth of dead-letter queues
rabbitmqctl list_queues name messages consumers | grep -iE "dlq|dead|\.error|\.retry"

# Check cluster-level redeliver and return rates
curl -s --netrc-file <netrc-file> http://localhost:15672/api/overview | \
  python3 -c "
import sys, json
data = json.load(sys.stdin)
stats = data.get('message_stats', {})
print('Deliver rate:    ', stats.get('deliver_details',{}).get('rate',0))
print('Ack rate:        ', stats.get('ack_details',{}).get('rate',0))
print('Redeliver rate:  ', stats.get('redeliver_details',{}).get('rate',0))
print('Return unrouted: ', stats.get('return_unroutable_details',{}).get('rate',0))
"
```

Expected output: Dead-letter queues should have zero or negligible depth. A non-zero and growing DLQ depth indicates consumer-side processing failures. High `redeliver_details.rate` without matching `ack_details.rate` confirms a retry loop.

### Step 5: Check consumer application logs for processing errors

```bash
grep -E "error|exception|timeout|nack|reject|failed|refused|OOM" \
  /var/log/consumer/consumer.log | tail -40

grep -E "connection closed|channel closed|heartbeat missed|IOException|broken pipe" \
  /var/log/consumer/consumer.log | tail -20
```

Expected output: Specific error classes (database connection failures, downstream API timeouts, deserialization exceptions, poison pill stack traces). Connection-close errors indicate heartbeat or network issues, not application logic failures.

### Step 6: Check queue configuration for TTL, length limits, and overflow policy

```bash
# Queue arguments, and the one policy that applies to each queue with the keys in effect
rabbitmqctl list_queues name type arguments policy effective_policy_definition

# All policies, with pattern and priority
rabbitmqctl list_policies
```

Expected output: TTL, length limit, overflow and dead-lettering come either from the queue's `x-` arguments (fixed when the queue was declared) or from the keys of the one policy that applies (`message-ttl`, `max-length`, `overflow`, `dead-letter-exchange`). A queue with a length limit and no overflow setting uses `drop-head`: the oldest messages are dropped, or dead-lettered when a dead-letter exchange is set. A message TTL shorter than the time messages wait in the queue expires them before they are consumed. With no dead-letter exchange, rejected and expired messages are discarded for good.

## Causes

### Cause A: Insufficient consumer instances for the message rate

**Statement:** The number of consumer processes is too low to drain the queue at the incoming publish rate, causing messages to accumulate.

**Chain:**
- root: aggregate consumer throughput (consumers × per-consumer ack rate) is below the publish rate
- s1: `messages_ready` grows continuously because deliveries cannot keep pace with publishes
- s2: backlog compounds until publisher flow control triggers or the queue hits its memory/disk limit
- D: queue backlog and end-to-end latency exceed SLA (Symptom Recognition)

**Indicators:**
- root: [Step 2] publish rate significantly exceeds ack rate with no sign of convergence
- s1: [Step 1] `consumers` count is low (1–2) while `messages_ready` is in the thousands or growing

**Interventions:**
- **remediation** (root): make the higher consumer count permanent in the deployment's own manifest or autoscaling policy, through the normal change process, so capacity tracks load.

  **Verification:** `messages_ready` on the affected queue falls over 5–10 minutes; ack rate in Step 2 exceeds publish rate.
- **mitigation** (s1): scale the consumer deployment up to drain the existing backlog.

  ```bash
  # Note the current replica count first: it is the undo
  kubectl get deployment <consumer> -o jsonpath='{.spec.replicas}'
  kubectl scale deployment <consumer> --replicas=<n>

  # Verify new consumers registered
  rabbitmqctl list_consumers queue_name consumer_tag | grep -F "<queue>"
  ```

  **Risk:** each consumer adds a connection and channels on the broker (`rabbitmq_connections`) and load on whatever the consumers call: check both have room. **Duration:** keep scaled until the backlog drains, then undo with `kubectl scale deployment <consumer> --replicas=<noted count>`. **Verification:** ack rate in Step 2 rises above publish rate; `messages_ready` trends down.

### Cause B: Consumer prefetch count set too low

**Statement:** A `basic.qos` prefetch count of 1 (or similarly low value) prevents the broker from pipelining messages to consumers, capping single-consumer throughput to one round-trip latency per message.

**Chain:**
- root: consumer `basic.qos` prefetch count is set to 1 (or a similarly low value)
- s1: broker waits for each ack before delivering the next message, capping throughput to 1 message per round-trip
- s2: per-consumer throughput stays well below broker capacity, so `messages_ready` climbs
- D: queue backlog and latency exceed SLA (Symptom Recognition)

**Indicators:**
- root: [Step 3] `prefetch_count` is 1 for channels on the affected queue while `messages_ready` is large
- s1: [Step 3] `messages_unacknowledged` is 1 per channel (matching the low prefetch)

**Interventions:**
- **remediation** (root): set prefetch in consumer application code and redeploy (the vendor's guide gives 100 through 300 as the range that usually offers optimal throughput; 1 is the most conservative value and the slowest).

  ```bash
  # Set prefetch in consumer application code, redeploy
  # Python pika: channel.basic_qos(prefetch_count=100)
  # Java:        channel.basicQos(100)
  ```

  **Verification:** `messages_unacknowledged` per channel rises to ~prefetch_count; ack rate in Step 2 increases proportionally; Step 3 shows the new prefetch value.
- **mitigation** (s1): raise prefetch via a config change and restart consumers to apply the new value immediately.

  ```bash
  # Update consumer application configuration (code-level change)
  # Set prefetch_count to 100, then restart consumer to apply
  ```

  **Risk:** Higher prefetch means more in-flight messages in consumer memory; when a consumer's channel or connection closes, its unacknowledged deliveries are requeued and delivered again, so a crash redelivers up to that many messages. **Duration:** Effective immediately after consumer restart; keep as the new baseline. **Verification:** Step 3 shows the higher prefetch and `messages_unacknowledged` rising toward it.

### Cause C: Consumer requeue loop — nack with requeue=true without retry limit

**Statement:** Consumers requeue every failed delivery (`basic.nack` or `basic.reject` with `requeue=true`) with no limit, so a message that cannot be processed is redelivered again and again in a loop that starves other messages.

**Chain:**
- root: consumer code requeues on every failure with no retry or attempt limit
- s1: a persistently failing message (dependency down, payload that cannot be parsed) goes back to its original position when possible and is ready for redelivery at once
- s2: the poison message cycles at broker delivery rate, burning consumer CPU and blocking downstream messages; `redeliver_details.rate` approaches `deliver_details.rate`
- D: backlog grows for later messages and latency exceeds SLA (Symptom Recognition)

**Indicators:**
- root: [Step 5] consumer logs show the same error message repeated at high frequency
- s2: [Step 2] `redeliver` rate is close to or exceeds `ack` rate
- s2: [Step 4] DLQ depth is zero despite consumer errors (no DLX configured, or nack requeues instead of routing to DLX)

**Interventions:**
- **remediation** (root): bound the retries in the consumer. A requeue leaves no count on the message: the broker adds `x-death` only when a message is dead-lettered. So the consumer counts redeliveries itself, or the retry goes through a dead-letter exchange and the consumer reads `count` in `x-death`; after N attempts it rejects with `requeue=false`. On quorum queues the broker can enforce it: a `delivery-limit` (default 20 from 4.0, none before) dead-letters or drops a message returned too often; which returns count depends on the version (Quorum Queues guide, "Poison Message Handling").

  **Verification:** Step 2 shows the `redeliver` rate near zero; the DLQ in Step 4 starts to receive the poison messages.
- **loop_break** (s1): see where a rejected message will go, then deploy the consumer change that rejects the failing message with `requeue=false`.

  ```bash
  # A dead-letter exchange comes from an x-argument or from the policy in effect
  rabbitmqctl list_queues name arguments effective_policy_definition | grep -F "<queue>"
  ```

  With neither an `x-dead-letter-exchange` argument nor a `dead-letter-exchange` policy key, a message rejected with `requeue=false` is discarded for good: the owner of the queue's data decides whether that is acceptable before the deploy.

  **Verification:** Step 2 redeliver rate falls toward zero; the repeated error in Step 5 stops recurring.

### Cause D: Dead-letter queue has no consumer — rejected messages accumulate silently

**Statement:** A dead-letter exchange is configured but the dead-letter queue has no attached consumer, causing all rejected or expired messages to pile up indefinitely.

**Chain:**
- root: the dead-letter queue bound to the configured DLX has no attached consumer
- s1: every `basic.nack(requeue=false)` or TTL-expired message is routed to the DLQ but never processed
- s2: DLQ depth grows unbounded, consuming broker memory and disk while root-cause failures stay uninvestigated
- D: dead-letter accumulation and broker resource pressure appear (Symptom Recognition)

**Indicators:**
- root: [Step 4] DLQ row shows `consumers=0`
- s2: [Step 4] DLQ depth is non-zero and growing

**Interventions:**
- **remediation** (root): deploy a permanent DLQ consumer service that logs every dead-lettered message with `x-death` context, retries retriable errors with backoff, and archives + alerts on non-retriable ones.

  ```bash
  # Deploy a permanent DLQ consumer service that:
  # - Logs every dead-lettered message with x-death header context
  # - Applies retry logic with exponential backoff for retriable errors
  # - Archives non-retriable messages and fires an alert
  ```

  **Verification:** DLQ depth in Step 4 decreases; an alert fires when DLQ depth exceeds 0 going forward.
- **mitigation** (s2): look at what is in the DLQ; move the messages back to the source queue only when the failure that dead-lettered them is fixed and the owner of the data agrees.

  ```bash
  # What would move (the whole DLQ), and that the target queue exists under this name
  rabbitmqctl list_queues name messages consumers | grep -F "<queue>"
  # Needs the rabbitmq_shovel plugin enabled
  rabbitmqctl set_parameter shovel dlq-redrive \
    '{"src-protocol":"amqp091","src-uri":"amqp://","src-queue":"<queue>.dlq",
      "dest-protocol":"amqp091","dest-uri":"amqp://","dest-queue":"<queue>",
      "src-delete-after":"queue-length"}'
  rabbitmqctl shovel_status
  ```

  **Risk:** the shovel moves as many messages as the DLQ held when it started, whatever put them there; consumers process them again, and with the cause unfixed they are dead-lettered again. A `dest-queue` that does not exist is declared by the shovel as a classic durable queue: check the name. A move cannot be reversed. Stop early with `rabbitmqctl clear_parameter shovel dlq-redrive`. **Duration:** until the counted messages are moved; the shovel then deletes itself. **Verification:** Step 4 shows the DLQ at zero and `shovel_status` no longer lists `dlq-redrive`.

### Cause E: Downstream dependency failure causing consumer processing stalls

**Statement:** An external dependency (database, API, cache) that consumers call during message processing has failed, causing all consumers to block until timeout and stop acknowledging messages.

**Chain:**
- root: a downstream dependency (database, API, cache) called during message processing has failed or is unreachable
- s1: consumers block on the downstream call holding messages unacknowledged until the client timeout fires
- s2: all `prefetch_count` slots fill with blocked messages so the broker delivers no new ones; the queue drains at zero rate
- D: queue backlog grows and latency exceeds SLA while the outage persists (Symptom Recognition)

**Indicators:**
- root: [Step 5] consumer logs contain downstream errors: `connection refused`, `timeout`, `ECONNREFUSED`, or `upstream connect error`
- s2: [Step 3] `messages_unacknowledged` equals `prefetch_count` across all channels for the affected queue, and [Step 2] the ack rate is at or near zero (consumers that are only too few still acknowledge steadily)

**Interventions:**
- **remediation** (root): add a circuit breaker plus explicit connection timeout (e.g. 5s) to all downstream calls in consumer code; on open circuit, fast-fail with `nack(requeue=false)` to the DLX.

  ```bash
  # Permanent fix: implement circuit breaker + timeout in consumer code
  # Set explicit connection timeout (e.g., 5s) for all downstream calls
  # Implement fast-fail path: if circuit is open, nack+requeue=false to DLX
  ```

  **Verification:** After downstream recovery, `messages_unacknowledged` drops from prefetch_count to normal; ack rate in Step 2 recovers to match publish rate.
- **mitigation** (s2): once the downstream is healthy again, let the consumers recover on their own; close a consumer's connection only if it stays stuck.

  ```bash
  # Channels at their prefetch limit, with the pid of the connection each is on
  rabbitmqctl list_channels connection name messages_unacknowledged prefetch_count consumer_count
  # Whose connection that pid is
  rabbitmqctl list_connections pid name user peer_host
  # Closes exactly one connection: the pid listed above, in quotes
  rabbitmqctl close_connection "<connection-pid>" "downstream recovered, reconnect"
  ```

  **Risk:** closing a connection closes every channel on it, including any the application publishes on; its unacknowledged deliveries are requeued and delivered again, so consumers must tolerate duplicates. A client that does not reconnect by itself stays down until restarted: the owner of the consumer application decides. Closing before the downstream is fixed only stalls the consumers again. **Duration:** one-off, per stuck connection. **Verification:** Step 3 `messages_unacknowledged` falls below `prefetch_count`; Step 2 ack rate recovers.

### Cause F: Message TTL too short — messages expire before consumers process them

**Statement:** The queue's `x-message-ttl` is configured shorter than the consumer processing time, causing messages to expire in-queue and route to the dead-letter exchange before being consumed.

**Chain:**
- root: the queue's `x-message-ttl` is set shorter than the actual consumer processing/throughput time
- s1: messages at the queue head expire and are dead-lettered (or discarded if no DLX) before a consumer reaches them
- s2: a large fraction of traffic is lost to expiry; `messages_ready` looks shallow while DLQ depth grows rapidly
- D: backlog manifests as message loss / dead-letter accumulation rather than depth (Symptom Recognition)

**Indicators:**
- root: [Step 6] `x-message-ttl` is set to a value (e.g., 60000 ms) shorter than observed consumer processing time
- s2: [Step 4] DLQ depth grows rapidly even when consumers are active and `messages_ready` is low

**Interventions:**
- **remediation** (root): set the TTL from the business deadline of the message, with room for slow consumers. For an `x-message-ttl` argument that is an application change: the queue is declared without it, or with the right value, under a new name, or again after its owner has drained and deleted the old one. This runbook gives no command that deletes a queue.

  **Verification:** Step 6 shows the intended TTL or none; Step 4 shows no new expiry-driven dead-lettering.
- **mitigation** (root): where the TTL comes from a policy, raise `message-ttl` in that policy. Where it is the queue's own `x-message-ttl` argument, no policy can raise it: the argument takes precedence over a policy and is fixed when the queue is declared.

  ```bash
  # Where the TTL comes from: arguments, or the policy in effect (note the old value)
  rabbitmqctl list_queues name arguments policy effective_policy_definition | grep -F "<queue>"
  rabbitmqctl list_policies
  # Policy case: declare THAT policy again (same name, pattern, priority,
  # apply-to) with its other keys and the new TTL in milliseconds
  rabbitmqctl set_policy <policy-name> "<its-pattern>" \
    '{<its-other-keys>,"message-ttl":<ms>}' \
    --apply-to queues --priority <its-priority>
  ```

  **Risk:** a policy under a new name would not add to the one in force: the higher priority applies alone and the other's keys (dead-lettering, limits) stop applying. A longer TTL keeps more messages queued: watch memory and disk. Undo: `set_policy` again with the old value. **Duration:** from the moment the policy is set. **Verification:** Step 6 shows the new `message-ttl` in `effective_policy_definition`; Step 4 DLQ growth slows.

### Cause G: Queue overflow set to drop-head — silent message loss masking the real backlog

**Statement:** A queue with a length limit overflows by `drop-head`, the default, so the oldest messages are dropped or dead-lettered whenever it is full, and the queue depth hides how far consumers are behind.

**Chain:**
- root: the queue has `max-length` or `max-length-bytes` (argument or policy) and overflow is `drop-head`, set or by default
- s1: at the limit, each new message pushes the oldest one out: dropped, or dead-lettered with reason `maxlen` when a dead-letter exchange is set
- s2: `messages_ready` stays at the limit and neither publishers nor consumers see an error
- D: missing data downstream or a growing DLQ, with no visible growth of the backlog (Symptom Recognition)

**Indicators:**
- root: [Step 6] a length limit is set and overflow is `drop-head` or not set at all
- s1: [Step 1] `messages_ready` sits at the limit while [Step 2] the publish rate stays above the ack rate

**Interventions:**
- **mitigation** (root): show the owner of the queue's data what is being lost and let them choose. This runbook gives no command that changes the overflow behaviour, because each choice loses different messages.

  ```bash
  rabbitmqctl list_queues name type messages_ready arguments policy effective_policy_definition | grep -F "<queue>"
  ```

  `drop-head` loses the oldest messages. `reject-publish` discards the newest instead, and only a publisher that uses confirms is told (`basic.nack`). `reject-publish-dlx` also dead-letters them and is not supported by quorum queues. An `x-overflow` argument on a classic queue takes precedence over a policy and is fixed at declaration. Changing `overflow` by policy means declaring the policy that already applies again with all its keys: a policy under a new name replaces it. **Risk:** none from the listing. **Duration:** until the owner decides. **Verification:** the owner has the queue's limit, its overflow setting and the two rates.
- **remediation** (root): remove the cause of the overflow: add consumer capacity so the queue stays below its limit, and have publishers use confirms before any `reject-publish` setting is adopted.

  **Verification:** Step 1 shows `messages_ready` below the limit; Step 2 shows the ack rate at or above the publish rate.

### Cause Z: Unidentified

**Statement:** The queue backlog or dead-letter accumulation root cause could not be identified from the diagnostic steps above.

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot (broker alarms, logs, cluster status) and escalate to the RabbitMQ administrator / SME.

  ```bash
  # Check broker-level alarms (memory, disk)
  rabbitmq-diagnostics alarms

  # Check broker logs for resource warnings or cluster partitions
  journalctl -u rabbitmq-server --since "1 hour ago" | grep -iE "alarm|partition|warning|error"

  # Check cluster health
  rabbitmq-diagnostics cluster_status
  ```

  **Risk:** Low — diagnostic-only commands with no change to the production system. **Duration:** One-off; escalate immediately with the captured output. **Verification:** N/A — escalation path; SME continues isolation from the snapshot.

## Prevention

- Configure a dead-letter exchange (`x-dead-letter-exchange`) on every production queue to capture rejected and expired messages instead of discarding them silently.
- Deploy a DLQ consumer for every dead-letter queue that logs, alerts, and optionally retries messages with exponential backoff; never leave a DLQ unmonitored.
- Set `basic.qos` prefetch for throughput-oriented consumers in the range the vendor's guide gives as usually optimal, 100 through 300; a prefetch of 1 limits single-consumer throughput to one round-trip per message.
- Bound retries: count redeliveries in the consumer, or retry through a dead-letter exchange and read `count` in `x-death` (the broker adds it only on dead-lettering); on quorum queues set a `delivery-limit`. Never requeue without a limit.
- Choose queue overflow knowingly: `drop-head` (the default) loses the oldest messages; `reject-publish` loses the newest unless publishers use confirms and send again; `reject-publish-dlx` is not supported by quorum queues.
- Monitor `rabbitmq_queue_messages_ready` per queue and alert when depth exceeds a threshold (e.g., 5 minutes of production throughput equivalent).
- Monitor dead-letter queue depth and alert on any non-zero value within 1 minute.
- Use quorum queues for durability-critical queues: they replicate through a Raft log and write all data to disk.
- Set message TTL based on actual business SLAs; validate that consumer processing time is comfortably below the TTL value under degraded conditions.
- Implement publisher confirms to detect when the broker cannot accept messages; treat rejected publishes as a signal to pause and alert.
- Plan consumer capacity for 2–3× normal throughput to absorb burst traffic and allow catch-up after maintenance windows.
- Use separate queues per message priority with dedicated consumer pools to prevent low-priority backlogs from blocking high-priority processing.

## Sources

- [RabbitMQ Documentation — Dead Lettering](https://www.rabbitmq.com/docs/dlx) — DLX configuration, x-death headers, triggers for dead-lettering, priority 1
- [RabbitMQ Documentation — Consumer Prefetch](https://www.rabbitmq.com/docs/consumer-prefetch) — basic.qos semantics, channel vs connection prefetch, throughput impact, priority 1
- [RabbitMQ Documentation — Queue Length Limits](https://www.rabbitmq.com/docs/maxlength) — x-max-length, x-max-length-bytes, overflow modes (drop-head, reject-publish, reject-publish-dlx), priority 1
- [RabbitMQ Documentation — Policies](https://www.rabbitmq.com/docs/policies) — at most one policy applies to a queue; arguments take precedence over a policy, priority 1
- [RabbitMQ Documentation — Time-To-Live](https://www.rabbitmq.com/docs/ttl) — message TTL by policy and by argument, priority 1
- [RabbitMQ Documentation — Consumer Acknowledgements and Publisher Confirms](https://www.rabbitmq.com/docs/confirms) — requeueing, automatic requeue on channel close, publisher confirms, priority 1
- [RabbitMQ Documentation — Dynamic Shovels](https://www.rabbitmq.com/docs/shovel-dynamic) — shovel parameters, `src-delete-after`, priority 1
- [RabbitMQ Documentation — Quorum Queues](https://www.rabbitmq.com/docs/quorum-queues) — replication, `delivery-limit` and poison message handling, priority 1
- [RabbitMQ Documentation — Monitoring](https://www.rabbitmq.com/docs/monitoring) — Management API endpoints, key metrics (messages_ready, messages_unacknowledged, redeliver_details), priority 1
- [RabbitMQ Documentation — Troubleshooting](https://www.rabbitmq.com/docs/troubleshooting) — CLI diagnostics, alarms, cluster status, priority 1
