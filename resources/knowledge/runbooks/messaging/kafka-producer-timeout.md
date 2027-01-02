---
id: kafka-producer-timeout
title: "Kafka Producer Timeout and Message Loss"
domain: messaging
service: kafka
symptom_class:
  - timeout
  - data_loss
severity: high
scope: global
version: "2.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags:
  - kafka
  - producer
  - timeout
  - acks
  - batching
  - message-loss
  - linger
difficulty: intermediate
---

## Symptom Recognition

- Producer callback or future fails with `org.apache.kafka.common.errors.TimeoutException: Expiring N record(s) for <topic>-<partition>:<ms> ms has passed since batch creation` (the batch outlived `delivery.timeout.ms`).
- Producer logs show `Connection to node <id> (<host>) could not be established. Node may not be available.` (the wording varies with the client version; node `-1` is a bootstrap server), `Bootstrap broker <host> disconnected`, or `NetworkException` / `DisconnectException` on repeated attempts.
- `NotLeaderOrFollowerException` appears after a broker restart or leader election, indicating stale partition metadata.
- `RecordTooLargeException` when a message exceeds the producer `max.request.size` or the topic-level `max.message.bytes`.
- `BufferExhaustedException` when the producer's `buffer.memory` is full and `max.block.ms` is exceeded — the calling thread blocks and then fails.
- JMX metric `kafka.producer:type=producer-metrics,client-id=*` `record-error-rate` is non-zero or rising; `record-send-rate` drops to zero.

- `buffer-available-bytes` trending toward zero and `waiting-threads > 0` confirm buffer exhaustion under sustained load.
- Silent message loss with `acks=0` or `acks=1` — the broker acknowledges but fails before replication; no exception is raised by the producer.

## Applicability

- Apache Kafka 2.6+ brokers and Java `kafka-clients` 2.6+ (or librdkafka 1.6+ equivalent). Configuration defaults referenced below match Apache Kafka 3.x / Confluent Platform 7.x.
- Shell access to a host with `kafka-broker-api-versions.sh`, `kafka-configs.sh`, `kafka-topics.sh`, `kafka-console-producer.sh` and `kafka-get-offsets.sh` (Kafka 3.0+) on the `PATH`.
- Read access to producer application logs (typically `/var/log/<app>/producer.log` or container stdout) and to the producer's configuration.
- Network reachability from the diagnostic host to broker listeners (typically port `9092` PLAINTEXT or `9093` TLS) for connectivity checks.
- JMX exposure on the producer JVM or a Prometheus JMX exporter scrape to observe producer-side metrics.
- Permission to restart the producer application to apply configuration changes.

## Diagnostic Steps

### Step 1: Identify the exact exception from producer logs

```bash
grep -E "TimeoutException|NetworkException|DisconnectException|NotLeaderOrFollower|RecordTooLarge|BufferExhausted" \
  /var/log/<app>/producer.log | tail -40
grep -E "Connection to node|could not be established|Bootstrap broker" \
  /var/log/<app>/producer.log | tail -20
```

Expected output: error lines with timestamps, broker node IDs, and topic-partition references. `TimeoutException` with `Expiring N record(s) for <topic>-<partition>:<ms> ms has passed since batch creation` means a batch outlived `delivery.timeout.ms`; with `Topic <topic> not present in metadata after <ms> ms.` it means `send()` gave up waiting for metadata (`max.block.ms`). `NetworkException` or `DisconnectException` points to broker connectivity loss. `BufferExhaustedException` confirms the internal send buffer is exhausted.

### Step 2: Review producer configuration for durability and timeout settings

```bash
grep -E "acks|retries|delivery\.timeout|request\.timeout|linger|batch\.size|buffer\.memory|max\.block|max\.request\.size|enable\.idempotence|max\.in\.flight" \
  /etc/<app>/producer.properties 2>/dev/null
# Or from the producer's start-up log: the Java client logs every value under "ProducerConfig values:"
grep -A 120 "ProducerConfig values" /var/log/<app>/producer.log \
  | grep -E "acks|retries|delivery\.timeout|request\.timeout|linger|batch\.size|buffer\.memory|max\.block|max\.request\.size|enable\.idempotence" | tail -12
```

Expected output: each key with its value. Defaults of the Java client 3.x: `acks=all`, `enable.idempotence=true` (off in 3.0.0 and 3.1.0 unless set), `retries=2147483647`, `delivery.timeout.ms=120000` (2 min), `request.timeout.ms=30000`, `linger.ms=0` (5 from client 4.0), `batch.size=16384`, `buffer.memory=33554432` (32 MB), `max.block.ms=60000`, `max.request.size=1048576`. Flag `acks=0`, `acks=1`, `retries=0`, and a `delivery.timeout.ms` set below the default. A `delivery.timeout.ms` below `linger.ms + request.timeout.ms` is not a state a producer runs in: the client refuses to start with `delivery.timeout.ms should be equal to or larger than linger.ms + request.timeout.ms`.

### Step 3: Test TCP connectivity and DNS resolution to brokers

```bash
# Replace kafka1/kafka2/kafka3 with your broker hostnames
for HOST in kafka1 kafka2 kafka3; do
  nc -zv $HOST 9092 2>&1
  nslookup $HOST 2>&1 | tail -3
done
# Verify advertised listeners via Kafka API
kafka-broker-api-versions.sh --bootstrap-server kafka1:9092 2>&1 | head -5
# Check TLS if SSL listener is in use. openssl verifies against the CA file named here,
# not against the producer's truststore: give the CA that issued the brokers' certificates
openssl s_client -connect kafka1:9093 -servername kafka1 -CAfile /path/to/ca.crt </dev/null 2>/dev/null | grep "Verify return code"
```

Expected output: `nc` reports `succeeded` or `Connection to <host> 9092 port [tcp/*] succeeded!` for each broker. DNS resolves to the expected IP. `kafka-broker-api-versions.sh` returns a broker API version table, confirming authentication and TCP connectivity. TLS check should show a valid certificate chain — `Verify return code: 0 (ok)`. Without `-CAfile` openssl uses the system's CA store, and a broker certificate from a private CA then shows a non-zero code although the producer's truststore accepts it.

### Step 4: Check broker-side overload and topic message-size limits

```bash
# Broker request handler idle percentage (JMX: kafka.server:type=KafkaRequestHandlerPool,name=RequestHandlerAvgIdlePercent)
# Values below 0.30 indicate the broker is overloaded and queuing produce requests.
grep -E "ERROR|WARN" /var/log/kafka/server.log | \
  grep -i "produce\|timeout\|too.large\|reject" | tail -20
# Topic-level max.message.bytes
kafka-configs.sh --bootstrap-server kafka1:9092 \
  --entity-type topics --entity-name <topic> --describe --all \
  | grep max.message.bytes
```

Expected output: no `ERROR` / `WARN` lines about produce rejections in a healthy cluster. `max.message.bytes` defaults to 1048588 bytes (~1 MB) per topic. `RequestHandlerAvgIdlePercent` lies between 0 and 1; Kafka's documentation calls above 0.3 ideal, so a value that stays below it means the request handler threads are busy most of the time.

### Step 5: Inspect producer buffer and batching metrics

```bash
# Prometheus JMX exporter — adjust host/port for your deployment
curl -s http://<producer-host>:9404/metrics \
  | grep -E 'kafka_producer_(record_error_rate|record_send_rate|batch_size_avg|record_queue_time_avg|buffer_available_bytes|waiting_threads|request_latency_avg|records_per_request_avg)' \
  | head -20
```

Expected output: `record_error_rate` at zero, `record_send_rate` positive, `buffer_available_bytes` well above zero, `waiting_threads` at zero. `record_queue_time_avg` should approximate `linger.ms`. `waiting_threads > 0` confirms threads are blocked waiting for buffer space. The names above depend on the exporter's rules; the client's own are the attributes `record-error-rate`, `record-queue-time-avg`, `buffer-available-bytes`, `waiting-threads` and so on of `kafka.producer:type=producer-metrics,client-id=*`.

### Step 6: Run an end-to-end produce health check

```bash
# This writes one real record. Use a topic made for tests on the same cluster,
# never a topic that applications consume: they would process the test record.
T=<test-topic>
kafka-get-offsets.sh --bootstrap-server kafka1:9092 --topic "$T"    # end offsets before
echo "health-check-$(date +%s)" | kafka-console-producer.sh --bootstrap-server kafka1:9092 \
  --topic "$T" --producer-property acks=all
kafka-get-offsets.sh --bootstrap-server kafka1:9092 --topic "$T"    # end offsets after
```

Expected output: `kafka-get-offsets.sh` (Kafka 3.0+) prints `topic:partition:offset` per partition; after the produce exactly one partition's offset is one higher, and the producer printed no error. An exception from the producer, or unchanged offsets, confirms that the delivery path to this cluster is broken. The result speaks for the brokers and the network from this host, not for the application's own settings.

## Causes

### Cause A: `delivery.timeout.ms` too short for network latency and broker processing time

**Statement:** The producer's `delivery.timeout.ms` has been set so low that an ordinary delay (a leader election, a broker restart, a slow request and its retry) outlasts it, so batches expire although the cluster recovers by itself.

**Chain:**
- root: `delivery.timeout.ms` is set well below its default of 120000 ms; it bounds the whole life of a record: waiting in its batch, the request, and every retry.
- s1: a transient delay keeps a batch unsent or unacknowledged for longer than that bound.
- s2: the producer expires the batch instead of retrying once the partition has a leader again.
- D: the send fails with `TimeoutException: Expiring N record(s) ... ms has passed since batch creation` (points at Symptom Recognition).

**Indicators:**
- root: [Step 2] `delivery.timeout.ms` is set explicitly, below 120000
- s1: [Step 1] the `ms has passed since batch creation` errors come in bursts next to `NotLeaderOrFollowerException` or disconnect lines, and stop by themselves
- s2: [Step 3] and [Step 4] show the brokers reachable and not overloaded outside those bursts

**Interventions:**
- **remediation** (root): return `delivery.timeout.ms` to the default or higher in the producer's configuration and redeploy the application.

  ```properties
  delivery.timeout.ms=120000
  request.timeout.ms=30000
  # the client refuses to start unless delivery.timeout.ms >= linger.ms + request.timeout.ms
  ```

  The Kafka client reads no environment variable: the values go where the application builds its producer properties (a file, a framework setting, or a variable the application itself maps). A redeploy replaces every instance of the producer. A longer timeout keeps undelivered records in `buffer.memory` for longer. Undo: the previous values and another redeploy.

  **Verification:** Step 2 shows the new value; across the next leader election or broker restart, Step 1 shows no new `ms has passed since batch creation` lines and Step 5 `record_error_rate` stays 0.

### Cause B: `acks=0` or `acks=1` — silent message loss on broker failure

**Statement:** The producer uses `acks=0` or `acks=1`, so messages are acknowledged before replication completes and are silently lost when the leader broker fails before replicas receive the data.

**Chain:**
- root: producer is configured with `acks=0` (fire-and-forget) or `acks=1` (leader-only acknowledgement).
- s1: a record is acknowledged before followers fetch it, so it is unreplicated when the leader crashes.
- s2: no `TimeoutException` is raised — the callback reports success while the record is gone.
- D: consumers silently miss messages (points at Symptom Recognition).

**Indicators:**
- root: [Step 2] `acks=0` or `acks=1` is present in producer configuration
- root: [Step 2] `enable.idempotence` is false, or absent on a client where it is off by default: before 3.0, and 3.0.0 and 3.1.0 (a bug, fixed in 3.0.1, 3.1.1 and 3.2.0)
- D: [Symptom] consumer lag and offset growth do not match expected producer send count — loss detected only by comparing producer send-total with consumer receive-total

**Interventions:**
- **remediation** (root): set `acks=all` with `enable.idempotence=true` (`acks=all` is the client's default from 3.0, idempotence from 3.0.1, 3.1.1 and 3.2.0) in the producer's configuration and redeploy; on the topic, `min.insync.replicas=2` makes `acks=all` wait for two replicas.

  ```bash
  # The topic's replication factor, the ISR of each partition, and its config overrides
  kafka-topics.sh --bootstrap-server kafka1:9092 --describe --topic <topic>
  # Only with replication factor 3 or more and every ISR complete:
  kafka-configs.sh --bootstrap-server kafka1:9092 \
    --entity-type topics --entity-name <topic> \
    --alter --add-config min.insync.replicas=2
  ```

  The Kafka client reads no environment variable: `acks` goes where the application builds its producer properties. `min.insync.replicas=2` binds every producer of the topic: while a partition has fewer than two in-sync replicas, `acks=all` producers get `NotEnoughReplicasException` and cannot write, so with replication factor 2 one broker down stops the writes. The topic's owner agrees first. Undo: the value the first command showed under `Configs` (`--alter --delete-config min.insync.replicas` if it showed none).

  **Verification:** Step 2 shows `acks=all`; the first command shows `min.insync.replicas=2` under `Configs`; Step 5 `record_error_rate` stays 0. What a broker loss does is tested in a staging cluster, not here.

### Cause C: Broker unreachable — network partition, firewall, or DNS failure

**Statement:** The producer cannot establish or maintain TCP connections to broker advertised listeners because of a firewall rule, security group, DNS misconfiguration, or network partition.

**Chain:**
- root: a firewall rule, security group, DNS error, network partition, or wrong `advertised.listeners` blocks TCP to a broker listener.
- s1: the producer raises `NetworkException` for partitions whose leader is on the unreachable broker.
- s2: if all brokers are unreachable, the metadata fetch cannot complete and every send raises `TimeoutException`.
- D: produce requests fail with connectivity errors (points at Symptom Recognition).

**Indicators:**
- s1: [Step 3] `nc -zv` fails for one or more brokers — `Connection refused` or `timed out`
- s1: [Step 1] log contains `Connection to node -1 (<host>) could not be established`
- s1: [Step 3] `kafka-broker-api-versions.sh` returns no broker lines, or the log has `Error connecting to node`
- s2: [Step 1] `TimeoutException: Topic <topic> not present in metadata after <ms> ms.`

**Interventions:**
- **remediation** (root): where the brokers advertise an address the producer cannot reach, correct `advertised.listeners`; where a firewall rule, a security group or a DNS record is wrong, its owner corrects it. This runbook gives no command that opens a firewall or security-group rule.

  ```bash
  # What a broker advertises (static settings need --all); <id> is the broker's id
  kafka-configs.sh --bootstrap-server kafka1:9092 \
    --entity-type brokers --entity-name <id> --describe --all \
    | grep advertised.listeners
  # The same as clients get it: the host:port at the start of each line
  kafka-broker-api-versions.sh --bootstrap-server kafka1:9092 2>&1 | grep "(id:"
  ```

  `advertised.listeners` is changed where the brokers get their configuration (`server.properties`, the StatefulSet's environment, Helm values). Rolling it out restarts the brokers one at a time, each only when no partition is under-replicated: a planned change for the cluster's owner.

  **Verification:** Step 3 shows `nc` succeeds for all brokers and `kafka-broker-api-versions.sh` lists them; Step 6 passes.
- **mitigation** (s1): localize the block from the producer's host before anyone changes a rule.

  ```bash
  for HOST in kafka1 kafka2 kafka3; do
    timeout 5 bash -c "echo >/dev/tcp/$HOST/9092" 2>&1 \
      && echo "$HOST:9092 OPEN" || echo "$HOST:9092 BLOCKED"
  done
  traceroute kafka1
  ```

  **Risk:** none: both only read. **Duration:** minutes. **Verification:** the blocked hop or the name that does not resolve is identified and handed to the owner of the network or of DNS.

### Cause D: SSL/TLS handshake failure or certificate expiry

**Statement:** The producer cannot complete the TLS handshake to broker SSL listeners because of an expired certificate, untrusted CA, or hostname mismatch, causing all connection attempts to fail.

**Chain:**
- root: the broker certificate is expired, its CA is missing from the producer truststore, or the SAN does not match the hostname under `ssl.endpoint.identification.algorithm=https`.
- s1: the TLS handshake fails with `SSLHandshakeException` before any Kafka protocol bytes are exchanged.
- s2: the client reports `SslAuthenticationException: SSL handshake failed` for that broker; `record-error-rate` rises and `record-send-rate` drops to zero.
- D: all connection attempts to the SSL listener fail (points at Symptom Recognition).

**Indicators:**
- s1: [Step 1] log contains `failed authentication due to: SSL handshake failed` (`SslAuthenticationException`), with a cause such as `SSLHandshakeException`, `PKIX path building failed` or `certificate_expired`
- root: [Step 3] `Verify return code:` is not `0 (ok)` with the brokers' CA as `-CAfile`, or `notAfter` is in the past
- root: [Step 2] `security.protocol=SSL` or `SASL_SSL` is configured

**Interventions:**
- **remediation** (root): an expired or wrongly named broker certificate is reissued by the owner of the cluster's PKI and rolled out broker by broker. A CA missing from the producer's truststore is added to it:

  ```bash
  # The PKI's owner confirms this fingerprint over a second channel
  openssl x509 -in /path/to/ca.crt -noout -subject -fingerprint -sha256
  # keytool asks for the store password, shows the certificate, then asks whether to trust it
  keytool -importcert -alias <ca-alias> -file /path/to/ca.crt \
    -keystore /etc/<app>/kafka.client.truststore.jks
  ```

  Adding a CA makes the producer accept every certificate that CA signs: it changes whom the producer trusts, so the owner of the PKI or of the application's security decides. Undo: `keytool -delete -alias <ca-alias>` on the same keystore. The producer reads the truststore when it starts: redeploy it. This runbook gives no command that turns certificate verification off.

  **Verification:** after the redeploy, Step 1 shows no new `SSL handshake failed` lines.
- **mitigation** (root): read the broker's certificate and the producer's truststore to see which it is.

  ```bash
  # Broker certificate: validity, subject, issuer, host names
  openssl s_client -connect kafka1:9093 -servername kafka1 </dev/null 2>/dev/null \
    | openssl x509 -noout -dates -subject -issuer -ext subjectAltName
  # CAs the producer trusts; keytool asks for the store password
  keytool -list -v -keystore /etc/<app>/kafka.client.truststore.jks | grep -E "Alias name|Owner:|Valid from"
  ```

  **Risk:** none: both only read. **Duration:** minutes. **Verification:** the fault is named: `notAfter` in the past, an issuer absent from the truststore, or a host name the certificate lacks.

### Cause E: `buffer.memory` exhausted under sustained high throughput

**Statement:** The producer's send buffer reaches `buffer.memory` capacity because the application produces faster than brokers can acknowledge, causing `max.block.ms` to expire and raising `BufferExhaustedException`.

**Chain:**
- root: the application produces faster than brokers acknowledge, so all `buffer.memory` (default 32 MB) is occupied by record batches awaiting send.
- s1: a `send()` call with no free buffer blocks the calling thread for up to `max.block.ms` (default 60000 ms).
- s2: the buffer does not free within that window, so `BufferExhaustedException` is thrown before the record is even enqueued.
- D: the calling thread blocks then fails on produce (points at Symptom Recognition).

**Indicators:**
- s2: [Step 1] log contains `BufferExhaustedException`
- s1: [Step 5] `buffer_available_bytes` is near zero and `waiting_threads > 0`
- root: [Step 5] `record_queue_time_avg` is much higher than `linger.ms`, indicating batches are waiting for broker acknowledgment rather than just for batch accumulation

**Interventions:**
- **remediation** (root): first remove what slows the acknowledgements (an overloaded or unreachable broker shows in Steps 3 and 4). If the producer's own rate needs it, compress and enlarge the buffer in the producer's configuration and redeploy.

  ```properties
  compression.type=lz4
  buffer.memory=67108864
  ```

  The Kafka client reads no environment variable: the values go where the application builds its producer properties. `buffer.memory` comes out of the JVM's heap: raise `-Xmx` by what is added. Undo: the previous values and another redeploy.

  **Verification:** Step 5 shows `buffer_available_bytes` well above 0 and `waiting_threads = 0` for 15 minutes; Step 1 shows no new `BufferExhaustedException`.
- **mitigation** (s1): for a burst, let `send()` wait longer for buffer space (producer configuration, redeploy).

  ```properties
  max.block.ms=120000
  ```

  **Risk:** every caller of `send()` can block for that long: threads that serve requests stall with it. If the application produces faster than the brokers accept for longer than a burst, a longer wait or a larger buffer only delays the failure. Undo: the previous value. **Duration:** until the cause of the slow acknowledgements is fixed. **Verification:** Step 5 shows `waiting_threads = 0`; Step 1 shows no new `BufferExhaustedException`.

### Cause F: Message exceeds `max.request.size` or topic `max.message.bytes`

**Statement:** Messages exceed the producer `max.request.size` (default 1 MB) or topic `max.message.bytes`, so the broker rejects them with `RecordTooLargeException`.

**Chain:**
- root: a record is larger than the producer `max.request.size` or the topic `max.message.bytes` / broker `message.max.bytes`.
- s1: the producer rejects oversized records locally, or the broker returns `RecordTooLargeException` in the produce response.
- s2: Kafka does not split messages, so delivery fails until the record shrinks or both limits are raised.
- D: the broker rejects the message with `RecordTooLargeException` (points at Symptom Recognition).

**Indicators:**
- s1: [Step 1] log contains `RecordTooLargeException`
- root: [Step 4] `kafka-configs.sh ... --describe` shows `max.message.bytes` lower than the actual message size
- root: [Step 2] `max.request.size` is at the default 1048576 and application produces binary or JSON payloads that may exceed this

**Interventions:**
- **remediation** (root): make the record smaller where that is possible: enable `compression.type` on the producer (the topic limit applies to the batch after compression), or send a reference to a payload kept elsewhere. Raising the limits, below, is the fallback.

  **Verification:** Step 1 shows no new `RecordTooLargeException`.
- **mitigation** (s1): raise the topic's `max.message.bytes` and the producer's `max.request.size` together.

  ```bash
  # The value in effect (1048588 unless overridden): note it, it is the undo
  kafka-configs.sh --bootstrap-server kafka1:9092 \
    --entity-type topics --entity-name <topic> --describe --all | grep max.message.bytes
  kafka-configs.sh --bootstrap-server kafka1:9092 \
    --entity-type topics --entity-name <topic> \
    --alter --add-config max.message.bytes=<bytes>
  ```

  Then `max.request.size=<bytes>` in the producer's configuration and a redeploy (the Kafka client reads no environment variable). **Risk:** brokers, followers and every consumer of the topic must hold batches of that size in memory: the topic's owner agrees first. `replica.fetch.max.bytes` needs no change: a first batch larger than it is still returned. Undo: `--add-config max.message.bytes=<noted value>`, or `--delete-config max.message.bytes` if Step 4 without `--all` showed no override. **Duration:** the topic change is immediate; the producer's takes effect on redeploy. **Verification:** Step 1 shows no new `RecordTooLargeException`.

### Cause G: Broker overloaded — request handler threads exhausted

**Statement:** The broker's request handler thread pool is fully saturated, causing produce requests to queue beyond `request.timeout.ms` and triggering `TimeoutException` on the producer.

**Chain:**
- root: high partition counts, large requests, or sustained throughput saturate the broker's shared `num.io.threads` pool (default 8).
- s1: produce requests queue in the network layer and `RequestHandlerAvgIdlePercent` falls below 0.30 (30% idle).
- s2: queue delay plus processing time exceeds `request.timeout.ms`, so the producer retries against the same overloaded pool.
- s3: retries are also delayed until `delivery.timeout.ms` is exceeded and messages expire.
- D: the producer raises `TimeoutException` while TCP connectivity is healthy (points at Symptom Recognition).

**Indicators:**
- s1: [Step 4] broker JMX `RequestHandlerAvgIdlePercent < 0.30` (30%)
- s2: [Step 5] `request_latency_avg` is high (>500 ms for a local cluster) — brokers are slow to respond
- D: [Step 1] `TimeoutException` appears in producer logs but Step 3 confirms TCP connectivity is healthy

**Interventions:**
- **remediation** (root): add request-handler capacity. Lasting: more brokers, or partitions moved to less loaded ones (planned, with the cluster's owner). On a running broker whose host has idle CPU, `num.io.threads` can be raised without a restart.

  ```bash
  # The value in effect on the overloaded broker (8 unless set); <id> is its broker id
  kafka-configs.sh --bootstrap-server kafka1:9092 \
    --entity-type brokers --entity-name <id> --describe --all | grep num.io.threads
  # One change may at most double the current value
  kafka-configs.sh --bootstrap-server kafka1:9092 \
    --entity-type brokers --entity-name <id> \
    --alter --add-config num.io.threads=<n>
  ```

  More threads help only while the handlers are not waiting on a saturated CPU or disk: look at the host first. Undo: `--alter --delete-config num.io.threads` on the same broker returns it to its configured value.

  **Verification:** `RequestHandlerAvgIdlePercent` on that broker rises above 0.3; Step 5 `request_latency_avg` falls; Step 1 shows no new `TimeoutException` lines.
- **mitigation** (s2): let requests outlast the queueing: longer timeouts in the producer's configuration, then a redeploy (the Kafka client reads no environment variable).

  ```properties
  request.timeout.ms=60000
  delivery.timeout.ms=300000
  ```

  **Risk:** records wait longer in `buffer.memory` and errors reach the application later; this does nothing for the broker's load. Undo: the previous values. **Duration:** a stopgap until capacity is added. **Verification:** Step 1 shows no new `TimeoutException` lines.

### Cause Z: Unidentified

**Statement:** Producers are failing to deliver messages and the gathered evidence matches none of the specific causes of this runbook; a less common origin (authorization, a fenced producer, ISR shrinkage, a leadership storm) is likely.

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): capture a full diagnostic bundle and escalate to the Kafka platform on-call SME.

  ```bash
  # Collect a diagnostic bundle before escalation, in a directory only you can read
  OUT=$(mktemp -d)
  grep -E "TimeoutException|NetworkException|DisconnectException|AuthorizationException|ProducerFenced|NotEnoughReplicas|RecordTooLarge|BufferExhausted" \
    /var/log/<app>/producer.log | tail -100 > "$OUT/producer-errors.txt"
  kafka-broker-api-versions.sh --bootstrap-server kafka1:9092 > "$OUT/broker-api.txt" 2>&1
  kafka-configs.sh --bootstrap-server kafka1:9092 \
    --entity-type topics --entity-name <topic> --describe > "$OUT/topic-config.txt"
  echo "$OUT"
  ```

  **Risk:** None to the cluster: the commands only read. The bundle holds topic names, configuration and application log lines: keep it private. **Duration:** Minutes — collect, hand off, then escalate to the Kafka platform on-call with the affected topic, producer `client.id`, exception types, and the regression time window. **Verification:** Hand-off acknowledged by the receiving engineer; incident ticket opened with artefacts attached and a follow-up owner assigned.

## Prevention

- Always configure `acks=all`, `enable.idempotence=true`, and `retries=2147483647` for production topics; `acks=0` or `acks=1` is acceptable only for explicitly disposable telemetry streams.
- Set `min.insync.replicas=2` on production topics with replication factor 3 — with `min.insync.replicas=1`, `acks=all` is satisfied by the leader alone whenever the ISR has shrunk to it.
- Set `delivery.timeout.ms=300000` (5 min) and `request.timeout.ms=60000` (1 min) as baseline production defaults; tune per workload; the client refuses to start with `delivery.timeout.ms` below `linger.ms + request.timeout.ms`.
- Monitor `record-error-rate` with an alert at >0 sustained for 2 minutes; monitor `buffer-available-bytes` with a warning when it drops below 20% of `buffer.memory`.
- Monitor `request-latency-avg` per producer; broker-side latency above 200 ms for a local cluster signals broker overload before it cascades to client timeouts.
- Enable `compression.type=lz4` on producers of text/JSON workloads: smaller batches reduce buffer pressure and network bandwidth. Measure the ratio on your own payloads.
- Implement a producer error callback that logs failed messages with topic, partition, offset attempt, exception type, and timestamp for post-incident forensics.
- For Kubernetes deployments: verify `advertised.listeners` on each broker resolves to an address the producer can reach; test connectivity with `kafka-broker-api-versions.sh` from the producer pod before launch.
- Renew TLS certificates at least 30 days before expiry; alert on broker certificate `notAfter` within 30 days using a cron-based `openssl s_client` check or cert-manager certificate monitoring.
- Load-test producer behaviour under broker failure in staging: kill one broker and verify `acks=all` producers complete delivery without loss; kill two brokers on a 3-broker cluster and verify `min.insync.replicas=2` causes `NotEnoughReplicasException` rather than silent loss.
- Set `max.in.flight.requests.per.connection=5` with `enable.idempotence=true` to maintain ordering guarantees while allowing pipelining for throughput.

## Sources

- [Apache Kafka Documentation — Producer Configs](https://kafka.apache.org/documentation/#producerconfigs) — Priority 1. Authoritative defaults and descriptions for `delivery.timeout.ms=120000`, `request.timeout.ms=30000`, `linger.ms=0`, `batch.size=16384`, `buffer.memory=33554432`, `max.block.ms=60000`, `acks=all`, `retries=2147483647` (idempotence default), `max.in.flight.requests.per.connection=5`, `enable.idempotence=true`, `max.request.size=1048576`, `compression.type=none`, `connections.max.idle.ms=540000`.
- [Apache Kafka Documentation — Operations](https://kafka.apache.org/documentation/#operations) — Priority 1. Broker JMX metrics: `RequestHandlerAvgIdlePercent`, `TotalTimeMs` for produce requests, `UnderReplicatedPartitions`, `ISRShrinks`. Operational guidance on rolling restarts and dynamic broker configuration.
- [Confluent Platform — Kafka Monitoring](https://docs.confluent.io/platform/current/kafka/monitoring.html) — Priority 1. Producer-side JMX metrics: `record-error-rate`, `record-send-rate`, `batch-size-avg`, `record-queue-time-avg`, `buffer-available-bytes`, `waiting-threads`, `request-latency-avg`, `records-per-request-avg`. Metric naming conventions, threshold guidance, and Prometheus JMX exporter metric paths.
