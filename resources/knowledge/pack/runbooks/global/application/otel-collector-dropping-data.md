---
id: "otel-collector-dropping-data"
title: "OpenTelemetry Collector dropping spans and metrics"
domain: application
service: opentelemetry
symptom_class: [data_loss, throughput_degradation]
severity: high
scope: global
version: "1.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [memory-limiter, sending-queue, batch-size, send-failed-spans, refused-spans, backpressure]
difficulty: advanced
---

## Symptom Recognition

- Backend shows gaps: spans/metrics arriving at a lower rate than emitted by instrumented services.
- Collector log lines (debug/info):
  - `Dropping data because sending_queue is full. Try increasing queue_size.` (v0.86; later versions report the error `sending queue is full`)
  - `data refused due to high memory usage` (from the `memory_limiter` processor)
  - `Exporting failed. Rejecting data.` (v0.100.0 and later: the exporter did not take the data, for example because its queue is full) / `context deadline exceeded`
  - `Exporting failed. No more retries left. Dropping data.` (v0.86; later: `Exporting failed. Dropping data.` with the error `no more retries left`)
- Internal telemetry on `:8888/metrics` shows nonzero/growing counters (the names may end in `_total`):
  - `otelcol_exporter_send_failed_spans`, `otelcol_exporter_send_failed_metric_points`
  - `otelcol_exporter_enqueue_failed_spans`
  - `otelcol_processor_refused_spans`, `otelcol_processor_refused_metric_points` (from v0.155.0: `otelcol_processor_memory_limiter_refused_*`)
  - `otelcol_receiver_refused_spans`
  - `otelcol_exporter_queue_size` pinned at `otelcol_exporter_queue_capacity`

## Applicability

- OpenTelemetry Collector (core or contrib) v0.86.0+; config syntax current as of v0.100.0+ (checked against v0.86.0, v0.100.0, v0.111.0 and the current v0.167.0; metric names and log strings differ by version, see Steps 1 and 3). The `batch` processor is deprecated since 2026-11-24 in favour of batching in the exporter (`sending_queue.batch`); see Cause C.
- Read access to the Collector host/pod, its config file, and its stdout/stderr logs.
- Network reach to the Collector internal telemetry endpoint (default `127.0.0.1:8888`). From outside the pod, read it through `kubectl port-forward` or an existing Prometheus scrape. Binding the endpoint to the pod IP or to `0.0.0.0` exposes unauthenticated telemetry to everything that can reach the pod: the owner of the platform's network policy decides it. This runbook gives no command or setting that changes the bind address. (Before v0.123.0 the setting was `service::telemetry::metrics::address`; since then it is the `host` of the Prometheus reader.)
- Tools: `curl`, `kubectl`/`docker` (for log access), a Prometheus or `grep`-able scrape of `:8888`.

## Diagnostic Steps

### Step 1: Scrape the Collector internal telemetry endpoint

```bash
# Run it where the Collector listens: on its host, or after `kubectl port-forward deploy/otel-collector 8888:8888`
curl -s http://127.0.0.1:8888/metrics \
  | grep -E 'otelcol_(exporter_(send_failed|enqueue_failed|sent)|processor_(memory_limiter_)?refused|receiver_(refused|accepted))'
```

Expected output: Prometheus counter lines (the names may end in `_total`). On a healthy Collector the `failed` and `refused` counters stay at `0` while `accepted` and `sent` grow together; a growing `failed` or `refused` value localizes the drop to the exporter (send/enqueue) or a processor/receiver (refused). The memory limiter's counter is `otelcol_processor_refused_*` up to v0.154 and `otelcol_processor_memory_limiter_refused_*` from v0.155.0.

### Step 2: Read exporter queue depth vs capacity

```bash
curl -s http://127.0.0.1:8888/metrics \
  | grep -E 'otelcol_exporter_queue_(size|capacity)'
```

Expected output: two gauges, e.g. `otelcol_exporter_queue_size 1000` and `otelcol_exporter_queue_capacity 1000`. `size` riding at `capacity` means the sending queue is saturated.

### Step 3: Search Collector logs for drop/refuse reasons

```bash
kubectl logs deploy/otel-collector --tail=500 2>/dev/null || docker logs --tail 500 otel-collector
```

Expected output: explicit reason lines such as `sending_queue is full` (later versions: `sending queue is full`), `data refused due to high memory usage`, or `No more retries left. Dropping data.` (later versions: `Exporting failed. Dropping data.` with `no more retries left`). `not retryable` in the line (v0.86: `The error is not retryable`) means the backend refused that request for good: read the status and message it gives (a size refusal, commonly 413 or `received message larger than max`: Cause C). Search without regard to case and to `_`.

### Step 4: Inspect the running pipeline config

```bash
# The contrib image reads /etc/otelcol-contrib/config.yaml; on Kubernetes the file comes from a ConfigMap
grep -nE 'memory_limiter|batch|sending_queue|retry_on_failure|limit_mib|queue_size|max_size|timeout' \
  /etc/otelcol/config.yaml
# The service section: which components each pipeline uses, and which extensions are enabled
awk '/^service:/{f=1;print;next} /^[^ #]/{f=0} f' /etc/otelcol/config.yaml
```

Expected output: the configured processor/exporter knobs, or their absence (e.g. no `sending_queue` block, no `memory_limiter` in the `service.pipelines` list).

### Step 5: Confirm backend reachability via the debug exporter and zpages

```bash
# Optional: a debug exporter (verbosity: detailed) is a config change applied by a restart, which discards
# the in-memory queue; the Collector's owner decides. With it in place, watch:
kubectl logs deploy/otel-collector -f 2>/dev/null | grep -i 'TracesExporter\|MetricsExporter\|resource spans\|resource metrics'
# And inspect live span/error state:
curl -s http://127.0.0.1:55679/debug/tracez | head -40
```

Expected output: debug exporter prints payloads if data reaches the pipeline; `/debug/tracez` lists active/error spans. Connection-refused on `:55679` means the `zpages` extension is not enabled.

## Causes

### Cause A: Exporter sending queue saturated by a slow or unreachable backend
**Statement:** The downstream backend cannot keep up with (or is unreachable for) the export rate, so the exporter's `sending_queue` fills to `queue_size` and every further item is dropped before it reaches retry logic.
**Chain:**
- root: backend export throughput is lower than ingest rate (slow/erroring/unreachable backend)
- s1: in-flight items accumulate in the exporter sending queue
- s2: queue depth reaches `queue_size`, new items cannot be enqueued
- D: spans/metrics dropped at the exporter (data_loss)
**Indicators:**
- root: [Step 1] `otelcol_exporter_send_failed_spans` / `_metric_points` growing: export attempts fail or time out
- s2: [Step 2] `otelcol_exporter_queue_size` equals `otelcol_exporter_queue_capacity`
- s2: [Step 1] `otelcol_exporter_enqueue_failed_spans` is nonzero and increasing
- s2: [Step 3] log line `Dropping data because sending_queue is full` (v0.86; later: error `sending queue is full`)
**Interventions:**
- **remediation** (root): Restore backend throughput: its owner fixes the outage, raises the ingest quota or scales it. More Collectors do not help a backend that cannot keep up.
  ```bash
  curl -so /dev/null -w '%{http_code} %{time_total}s\n' https://<backend-endpoint>/v1/traces   # any status = reachable; 000 = not
  ```
  **Verification:** Re-run Step 1; `otelcol_exporter_send_failed_spans` stops increasing and Step 2 shows `queue_size` draining below capacity.
- **defensive_fix** (s1): Enlarge the queue above its current size (Step 4) and keep retry on, so transient slowness is absorbed. It uses more memory; the restart that applies it empties the in-memory queue.

  ```yaml
  exporters:
    otlp:
      endpoint: <backend-endpoint>
      sending_queue:
        enabled: true
        queue_size: <QUEUE_SIZE>   # above the current value; default 1000
      retry_on_failure:
        enabled: true
        initial_interval: 5s
        max_interval: 30s
        max_elapsed_time: 300s
  ```

  **Verification:** Re-run Step 2 after a traffic spike; `queue_size` rises but stays under capacity and `otelcol_exporter_enqueue_failed_spans` (Step 1) stays at 0.
- **mitigation** (s1): Add a `file_storage` persistent queue so buffered data survives restarts.

  ```yaml
  extensions:
    file_storage/otc:
      directory: /var/lib/otelcol/queue
  exporters:
    otlp:
      sending_queue:
        storage: file_storage/otc
  service:
    extensions: [file_storage/otc]   # add to the existing list; unlisted = not enabled
  ```

  **Risk:** Needs the contrib distribution and an existing, writable `directory` (a persistent volume on Kubernetes). `queue_size` bounds it. The restart that applies it loses the current in-memory queue: the Collector's owner decides. **Duration:** Until the backend recovers. **Verification:** Files appear under `/var/lib/otelcol/queue`; Step 2 `queue_size` drains once send-failures stop.

### Cause B: memory_limiter refusing data under memory pressure
**Statement:** Collector memory usage crosses the `memory_limiter` soft/hard threshold (`limit_mib` minus `spike_limit_mib`), so the processor refuses incoming data to avoid an OOM. The receiver gets a retryable error: data is lost where the sender does not retry, or gives up.
**Chain:**
- root: Collector heap memory exceeds the `memory_limiter` threshold (under-provisioned memory or undersized limit vs traffic)
- s1: `memory_limiter` enters refusing state on its `check_interval`
- s2: receivers/processors get refused responses and shed incoming data
- D: spans/metrics refused before reaching the exporter (data_loss)
**Indicators:**
- s2: [Step 1] `otelcol_processor_refused_spans` / `_metric_points` increasing (from v0.155.0: `otelcol_processor_memory_limiter_refused_spans` / `_metric_points`)
- s1: [Step 3] log line `data refused due to high memory usage`
- root: [Step 4] `memory_limiter` present with a `limit_mib` small against the traffic (a limit below the container's memory is the correct setup and shows nothing by itself)
**Interventions:**
- **remediation** (root): Raise the container/pod memory and align `limit_mib` to ~80% of it (keep `spike_limit_mib` at about 20% of `limit_mib`). The restart that applies it discards the in-memory queue; the Collector's owner decides.

  ```yaml
  processors:
    memory_limiter:
      check_interval: 1s
      limit_mib: <LIMIT_MIB>         # about 80% of the container memory limit, in MiB; above the current value, below the container limit
      spike_limit_mib: <SPIKE_MIB>   # default: 20% of limit_mib; must be less than limit_mib
  ```

  **Verification:** Re-run Step 1; the `memory_limiter` refused counter (`otelcol_processor_refused_spans`, or the v0.155.0 name) stops increasing under steady load.
- **mitigation** (s1): Scale out the Collector (add replicas / shard load) so per-instance memory pressure drops immediately.

  ```bash
  kubectl get deploy/otel-collector -o jsonpath='{.spec.replicas}{"\n"}'   # the current count
  kubectl scale deploy/otel-collector --current-replicas=<CURRENT> --replicas=<NEW>   # NEW above CURRENT
  ```

  **Risk:** More replicas increase backend connection count and cost; may shift backpressure to the backend (see Cause A). Where an autoscaler or the OpenTelemetry Operator owns the replica count, change it there: a manual scale is reverted. Do not scale out this way a Collector that scrapes (Prometheus receiver) or runs a stateful processor such as tail sampling: the Scaling page treats both apart from stateless ones. The Collector's owner decides. **Duration:** Until vertical sizing is corrected. **Verification:** Step 3 stops logging `high memory usage` and Step 1 refused counters flatten.

### Cause C: Batches larger than the backend accepts, dropped without a retry
**Statement:** The `batch` processor (or the exporter's `sending_queue.batch`) builds export requests larger than the receiving endpoint accepts. The endpoint refuses them with a non-retryable error, and the exporter drops each of those batches at once while its queue stays short.
**Chain:**
- root: the batch size has no upper limit (`send_batch_max_size` is 0, the default), or a limit too high for the backend
- s1: some export requests exceed the endpoint's size limit and are refused (HTTP 413, or gRPC `ResourceExhausted`)
- s2: the exporter treats the error as permanent and drops the whole batch without a retry
- D: spans/metrics dropped at the exporter although the backend is up (data_loss)
**Indicators:**
- s1: [Step 3] the export error says the request is too large: gRPC `received message larger than max`, or over HTTP a status that is not retried (any but 429, 502, 503, 504) with a size message, commonly 413; this separates it from Causes A and B
- s2: [Step 3] log line `Exporting failed. Dropping data.` with `not retryable error` (v0.86: `Exporting failed. The error is not retryable. Dropping data.`)
- s2: [Step 1] `otelcol_exporter_send_failed_spans` / `_metric_points` growing while [Step 2] the queue stays well below capacity (in Cause A it is full)
- root: [Step 4] no `send_batch_max_size` (or `sending_queue.batch.max_size`); that is the default, so it counts only with the error above
**Interventions:**
- **remediation** (root): Cap the batch below the endpoint's limit. An OTLP receiver of another current Collector takes 4 MiB per gRPC message and 20 MiB per HTTP request by default; for a vendor backend use its documented limit. The cap counts items, not bytes: lower it until the error stops. The restart that applies it discards the in-memory queue; the Collector's owner decides.

  ```yaml
  processors:
    batch:
      send_batch_size: <BATCH_ITEMS>       # a trigger, not a limit; default 8192; not above MAX_ITEMS
      send_batch_max_size: <MAX_ITEMS>     # the limit; larger batches are split; default 0 = none
  # Where the exporter does the batching (the batch processor is deprecated), set instead:
  #   sending_queue: { batch: { sizer: items, min_size: <BATCH_ITEMS>, max_size: <MAX_ITEMS> } }
  #   (with `sizer: bytes` both sizes are in bytes, which fits a backend limit given in bytes)
  ```

  Smaller batches mean more requests to the backend. Raising the endpoint's own limit instead is for its owner to decide.

  **Verification:** Step 3 shows no new 413 or `larger than max` line and the Step 1 send-failed counters stop growing.

### Cause D: Pipeline misconfiguration — exporter/processor not wired into the service pipeline
**Statement:** A receiver, processor, or exporter is defined in the config but omitted from the relevant `service.pipelines` list (or the data type routes to the wrong pipeline), so matching telemetry is silently never exported.
**Chain:**
- root: target component is absent from the `service.pipelines.<traces|metrics>` chain
- s1: telemetry enters via the receiver but is never routed to the intended exporter
- D: that signal type never reaches the backend (data_loss)
**Indicators:**
- root: [Step 4] exporter/processor defined under `exporters:`/`processors:` but missing from the pipeline's `exporters:`/`processors:` list
- s1: [Step 1] `otelcol_receiver_accepted_spans` increases while `otelcol_exporter_sent_spans` for that signal stays flat
- s1: [Step 5] debug exporter prints nothing for the affected signal type
**Interventions:**
- **remediation** (root): Add the missing component to the existing lists of the correct pipeline (the lists below are an example, not a replacement) and restart the Collector. The restart discards the in-memory queue; the Collector's owner decides.

  ```yaml
  service:
    pipelines:
      traces:
        receivers: [otlp]
        processors: [memory_limiter, batch]
        exporters: [otlp]
  ```

  **Verification:** Re-run Step 1; `otelcol_exporter_sent_spans` for the signal rises in step with `otelcol_receiver_accepted_spans`.

### Cause Z: Unidentified
**Statement:** None of the above roots match; the drop mechanism is not yet localized to exporter queue, memory_limiter, batch size, or pipeline wiring.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot and escalate to the observability/SRE SME.

  ```bash
  umask 077; ts=$(date +%s)
  curl -s http://127.0.0.1:8888/metrics > "/tmp/otelcol-metrics-$ts.txt"
  curl -s http://127.0.0.1:55679/debug/tracez > "/tmp/otelcol-tracez-$ts.txt"
  curl -s http://127.0.0.1:55679/debug/pipelinez > "/tmp/otelcol-pipelinez-$ts.txt"
  cp /etc/otelcol/config.yaml "/tmp/otelcol-config-$ts.yaml"
  (kubectl logs deploy/otel-collector --tail=2000 || docker logs --tail 2000 otel-collector) \
    > "/tmp/otelcol-logs-$ts.txt" 2>&1
  ```

  **Risk:** Read-only on the Collector. The config file can hold exporter tokens and headers, so the files are written readable by you only (`umask 077`): redact credentials before anything is attached to a ticket. **Duration:** N/A. **Verification:** Snapshot files exist and are attached to the escalation ticket.

## Prevention

- Set `service.telemetry.metrics` to export `:8888` to Prometheus and alert on any increase in `otelcol_exporter_send_failed_*`, `otelcol_exporter_enqueue_failed_*`, and `otelcol_processor_refused_*` (`otelcol_processor_memory_limiter_refused_*` from v0.155.0). Who may reach that endpoint is the network owner's decision (see Applicability).
- Alert when `otelcol_exporter_queue_size / otelcol_exporter_queue_capacity > 0.8` for 5m (early backpressure warning).
- Always include `memory_limiter` as the FIRST processor in every pipeline, sized to ~80% of the container memory limit. Batch in the exporter (`sending_queue.batch`) where the version has it, else with `batch` after `memory_limiter` and any sampling processor, and cap the batch size below the backend's request limit.
- Set explicit `sending_queue.queue_size` and `retry_on_failure` on every exporter; for outage tolerance, back the queue with `file_storage` persistence.
- Enable the `zpages` extension (`:55679`) in non-prod and a `debug` exporter behind a flag for fast triage.
- Scale a gateway Collector tier on its queue size (the Scaling page suggests 60-70% of capacity) while the backend keeps up; when the backend is the limit, added replicas only raise the pressure on it.

## Sources

- [Troubleshooting](https://opentelemetry.io/docs/collector/troubleshooting/) — "Collector is dropping data" guidance; `memory_limiter` as a refusal cause; `debug` exporter `verbosity: detailed`; `zpages` extension on `:55679` with `/debug/tracez`.
- [Internal telemetry](https://opentelemetry.io/docs/collector/internal-telemetry/) — exact `:8888` metric names (`otelcol_exporter_send_failed_spans`, `otelcol_exporter_send_failed_metric_points`, `otelcol_exporter_sent_spans`, `otelcol_exporter_queue_size`, `otelcol_exporter_queue_capacity`, `otelcol_exporter_enqueue_failed_spans`, `otelcol_receiver_refused_spans`, `otelcol_receiver_accepted_spans`, `otelcol_processor_batch_batch_send_size`) and the prometheus self-telemetry config (default `127.0.0.1:8888`).
- [Configuration](https://opentelemetry.io/docs/collector/configuration/) — `memory_limiter` example (`check_interval`, `limit_mib`, `spike_limit_mib`); pipeline/`service.pipelines` wiring.
- [README.md](https://github.com/open-telemetry/opentelemetry-collector/blob/main/exporter/exporterhelper/README.md) — `sending_queue` (`enabled`, `num_consumers` default 10, `queue_size` default 1000), `retry_on_failure` (`enabled`, `initial_interval` 5s, `max_interval` 30s, `max_elapsed_time` 300s, `multiplier`), queue-full drop behavior, `sending_queue.batch` (`min_size`, `max_size`), `file_storage` persistent queue.
- [Batch processor README](https://github.com/open-telemetry/opentelemetry-collector/blob/main/processor/batchprocessor/README.md) — `send_batch_size` is a trigger, `send_batch_max_size` (default 0) the limit; deprecation notice.
- [otlpexporter otlp.go](https://github.com/open-telemetry/opentelemetry-collector/blob/main/exporter/otlpexporter/otlp.go) and [otlphttpexporter otlp.go](https://github.com/open-telemetry/opentelemetry-collector/blob/main/exporter/otlphttpexporter/otlp.go) — which gRPC codes and HTTP statuses are retried; the rest is permanent and dropped at once.
- [Scaling](https://opentelemetry.io/docs/collector/scaling/) — `otelcol_processor_refused_*` semantics under `memory_limiter` and scale-out guidance.
