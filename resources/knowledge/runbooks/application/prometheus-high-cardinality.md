---
id: prometheus-high-cardinality
title: "Prometheus High Cardinality"
domain: application
service: prometheus
symptom_class:
  - oom
  - latency
severity: high
scope: global
version: "2.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags:
  - prometheus
  - cardinality
  - tsdb
  - memory
  - observability
difficulty: intermediate
---

# Prometheus High Cardinality

## Symptom Recognition

- Prometheus process is OOMKilled or restarted by the supervisor; container exit code is 137 on Kubernetes deployments.
- `prometheus_tsdb_head_series` trends upward without plateau, often crossing 5M (warning) or 10M (likely problem) for a single instance.
- PromQL queries time out or return `query processing would load too many samples into memory`.
- Scrape durations grow: `scrape_duration_seconds` for affected jobs exceeds 80% of the scrape interval.
- `scrape_samples_post_metric_relabeling` for one job jumps by 10x within minutes, or the sum of `scrape_series_added` per hour stays high for hours.
- Scrape targets show `sample limit exceeded` as their last error (Step 7).
- Dashboards backed by Prometheus return empty panels or query errors; alert evaluation lags (`prometheus_rule_evaluation_duration_seconds` rising).
- New deployment or label change immediately precedes the spike (correlation in `scrape_series_added` with a `job` or `instance` label).

## Applicability

- Prometheus 2.45 or later, and 3.x (TSDB-based; legacy Prometheus 1.x is out of scope). Before 2.45 `/api/v1/status/tsdb` has no `limit` parameter and returns ten items per list.
- Self-hosted Prometheus, kube-prometheus-stack, or Prometheus Operator deployments. Managed Prometheus services (Grafana Cloud, AMP, GMP) expose similar APIs but vendor consoles supersede some commands below.
- Requires HTTP access to the Prometheus admin endpoints (`/api/v1/query`, `/api/v1/status/tsdb`, `/api/v1/targets`, `/-/reload`). The `--web.enable-lifecycle` flag must be set to use the `/-/reload` endpoint.
- Requires write access to `prometheus.yml` and rule files, plus the ability to reload (HTTP POST `/-/reload`, or `SIGHUP`). Run `promtool check config` (or `promtool check rules`) before every reload. If the new configuration is not well-formed it is not applied: confirm after each reload that `prometheus_config_last_reload_successful` is 1 (or read the log). In Kubernetes the configuration is a mounted ConfigMap or an Operator-generated Secret: an edit of the file inside the pod is lost. With the Prometheus Operator (kube-prometheus-stack) `prometheus.yml` is generated, so every "edit `prometheus.yml`" below goes into the `ServiceMonitor`/`PodMonitor` (`metricRelabelings`, `sampleLimit`), the `PrometheusRule`, or the Helm values, and the Operator's sidecar reloads. Where `--web.enable-lifecycle` is off, use `SIGHUP`; switching it on lets anyone who reaches the port reload or shut down the server, so the server's owner decides. This runbook gives no command that enables it.
- `promtool` CLI on the local host for rule and config validation.
- `curl` + `jq` for the diagnostic queries. `kubectl` if Prometheus runs on Kubernetes.
- Optional: `mimirtool` for identifying unused metrics against Grafana dashboards.

## Diagnostic Steps

### Step 1: Read current head series count and memory usage

```bash
curl -s 'http://localhost:9090/api/v1/query?query=prometheus_tsdb_head_series' \
  | jq -r '.data.result[0].value[1]'
curl -s 'http://localhost:9090/api/v1/query?query=process_resident_memory_bytes' \
  | jq -r '.data.result[0].value[1]'
```

Expected output: two numeric values. Head series under 5,000,000 is typical for a single instance; resident memory should sit well below the container or host limit. A series count above 10,000,000 or memory above 80% of the limit is consistent with a cardinality problem.

### Step 2: Rank metric names by series count via TSDB status API

```bash
curl -s 'http://localhost:9090/api/v1/status/tsdb?limit=20' \
  | jq '.data.seriesCountByMetricName'
```

Expected output: array of `{name, value}` pairs sorted descending. The top entries are the highest-cardinality metric names. A single metric responsible for 30%+ of total series, or any metric over ~500,000 series on a small-to-mid instance, is the prime suspect.

### Step 3: Rank labels by distinct value count

```bash
curl -s 'http://localhost:9090/api/v1/status/tsdb?limit=20' \
  | jq '.data.labelValueCountByLabelName'
curl -s 'http://localhost:9090/api/v1/status/tsdb?limit=20' \
  | jq '.data.memoryInBytesByLabelName'
```

Expected output: two arrays sorted descending. `labelValueCountByLabelName` shows distinct values per label; `memoryInBytesByLabelName` shows memory consumed by label values. A label with more than 10,000 distinct values, or any label appearing first in both lists, is a cardinality driver.

### Step 4: Identify scrape targets contributing the most samples

```bash
curl -s 'http://localhost:9090/api/v1/query?query=topk(20,scrape_samples_post_metric_relabeling)' \
  | jq '.data.result[] | {job: .metric.job, instance: .metric.instance, samples: .value[1]}'
curl -sG 'http://localhost:9090/api/v1/query' \
  --data-urlencode 'query=topk(10,sum_over_time(scrape_series_added[1h]))' \
  | jq '.data.result[] | {job: .metric.job, instance: .metric.instance, added_1h: .value[1]}'
```

Expected output: top jobs/instances by post-relabeling sample count and by series added in the last hour. `scrape_series_added` is the number of new series in one scrape, not a counter, so it is summed over time and never passed to `rate()`. As a rule of thumb, a single target above ~100,000 samples per scrape, or one that keeps adding series hour after hour, is a misbehaving target.

### Step 5: Locate the high-cardinality label on a specific metric

```bash
# Replace <metric> with the metric name from Step 2.
curl -sG 'http://localhost:9090/api/v1/query' \
  --data-urlencode 'query=topk(10, count by (__name__) ({__name__="<metric>"}))'
# Then count distinct values for each candidate label:
curl -sG 'http://localhost:9090/api/v1/query' \
  --data-urlencode 'query=count(count by (path) (<metric>))'
curl -sG 'http://localhost:9090/api/v1/query' \
  --data-urlencode 'query=count(count by (user_id) (<metric>))'
```

Expected output: the per-label distinct-value count. Whichever label returns the largest count is the cardinality driver for that metric. Under 100 values is fine, 100–1,000 is borderline, above 10,000 is the cause.

### Step 6: Check whether sample/series limits are configured per scrape job

```bash
curl -s http://localhost:9090/api/v1/status/config \
  | jq -r '.data.yaml' \
  | grep -E 'sample_limit|target_limit|label_limit|label_value_length_limit' || echo "NO LIMITS CONFIGURED"
```

Expected output: any `sample_limit:`, `label_limit:`, or related lines, or the literal `NO LIMITS CONFIGURED`. Absence of these limits means a single misbehaving target can ingest arbitrary cardinality.

### Step 7: Inspect targets for scrape failures driven by limits

```bash
curl -s http://localhost:9090/api/v1/targets \
  | jq '.data.activeTargets[] | select(.lastError != "") | {job: .labels.job, instance: .labels.instance, lastError}'
```

Expected output: targets with non-empty `lastError`. Messages such as `sample limit exceeded`, `label_limit exceeded (metric: ...)`, or `label_value_length_limit exceeded (metric: ...)` confirm that an upstream target is emitting more than the configured ceiling allows; the whole scrape of such a target is discarded.

### Step 8: Correlate the spike with a recent deployment or config reload

```bash
curl -s 'http://localhost:9090/api/v1/query_range?query=prometheus_tsdb_head_series&start='$(date -u -d '24 hours ago' +%s)'&end='$(date -u +%s)'&step=300' \
  | jq '.data.result[0].values[-30:]'
curl -sG 'http://localhost:9090/api/v1/query' \
  --data-urlencode 'query=changes(prometheus_config_last_reload_success_timestamp_seconds[24h])' \
  | jq '.data.result[0].value[1]'
```

Expected output: a series of `[timestamp, value]` pairs for head series and the count of successful reloads in the last 24 hours. A vertical step in head series at the same minute as a config reload, or coinciding with an application deployment, points to a label change or new target.

### Step 9: Identify metrics with no consumer (optional, requires Grafana access)

```bash
# The first two commands write JSON files that the third reads. Local files need no token.
mimirtool analyze dashboard ./dashboards/*.json     # writes metrics-in-grafana.json
mimirtool analyze rule-file ./rules/*.yml           # writes metrics-in-ruler.json
mimirtool analyze prometheus --address=http://localhost:9090 \
  --grafana-metrics-file=metrics-in-grafana.json --ruler-metrics-file=metrics-in-ruler.json
# To read the dashboards from Grafana instead of files, type a service-account token at a
# prompt (never on the command line):  read -rs GRAFANA_API_KEY; export GRAFANA_API_KEY
# then:  mimirtool analyze grafana --address=http://grafana:3000
```

Expected output: `prometheus-metrics.json`, with `in_use_metric_counts` (metrics the given dashboards and rule files use) and `additional_metric_counts` (metrics they do not). The second list holds candidates to drop, not proof: ad-hoc queries, other Grafana instances, federation or remote-write consumers and rule files not passed in are not seen, so the owners of the dashboards and alerts confirm before a drop. The command requests every active series: on a server already short of memory it is slow and adds load.

## Causes

### Cause A: Unbounded-identifier label on an application metric

**Statement:** An application metric carries a label whose value space is unbounded (user ID, request ID, trace ID, session token, email), so every distinct request creates a new time series.

**Chain:**
- root: the application emits a label drawn from an unbounded identifier set (user ID, request ID, trace ID, email) on a metric.
- s1: Prometheus creates one time series per unique metric-name + label-value combination, so series count grows linearly with traffic.
- s2: the TSDB head block holds every active series in memory (~1–3 KB per series for index plus chunk references), so resident memory rises toward the host or container limit.
- D: the process hits the memory limit and is OOMKilled, while query evaluation (which scales with selected series) slows then fails — the Symptom.

**Indicators:**
- root: [Step 3] the same label name (`user_id`, `request_id`, `trace_id`, `email`) tops `labelValueCountByLabelName` with thousands of distinct values.
- s1: [Step 2] one application metric is at the top of `seriesCountByMetricName` with hundreds of thousands of series.
- s1: [Step 5] `count(count by (<label>) (<metric>))` for that metric returns a value above 10,000.

**Interventions:**
- **remediation** (root): stop emitting the unbounded label at the application source.

  ```bash
  # Permanent fix: stop emitting the unbounded label at the application source.
  # Go (prometheus/client_golang): remove the offending label from the metric definition.
  # Java (micrometer): remove the high-cardinality tag from .tag(...) in the timer/counter builder.
  # Python (prometheus_client): drop the kwarg from .labels(...) calls.
  # Then redeploy the application and remove the labeldrop.
  ```

  **Verification:** Re-run Step 2 and Step 3 after 15 minutes; the metric must drop out of the top entries in `seriesCountByMetricName` and the offending label must drop out of `labelValueCountByLabelName`. `prometheus_tsdb_head_series` should plateau or decline within 2 hours.
- **mitigation** (s1): drop the unbounded label at scrape time (on every metric of the job) so no new series are created from it.

  ```yaml
  # In prometheus.yml under the affected scrape_configs entry.
  metric_relabel_configs:
    - regex: '<label>'
      action: labeldrop
  ```

  ```bash
  promtool check config prometheus.yml
  curl -X POST http://localhost:9090/-/reload
  ```

  **Risk:** Series that differed only in this label collide: Prometheus keeps one sample per label set per scrape, so the metric's values are wrong until the source is fixed. Check first that no dashboard or alert uses the label. **Duration:** Permanent at the scrape layer, but treat as a stopgap — fix the instrumentation upstream within days, not weeks. **Verification:** Re-run Step 3 after 15 minutes; the offending label must drop out of `labelValueCountByLabelName`.

### Cause B: HTTP path or URL label captures raw paths instead of route templates

**Statement:** A web framework's metrics middleware emits the raw request path (`/users/12345/orders/A7B9`) as a label, so each distinct URL produces a separate time series.

**Chain:**
- root: the instrumentation library reads `request.path` / `request.uri` instead of the matched route template, so every distinct URL becomes a label value.
- s1: for an API with path parameters, distinct path values grow with resources × routes, making the metric effectively unbounded.
- D: Prometheus index size, head memory, and query time grow linearly with the path label cardinality until OOM or query failure — the Symptom.

**Indicators:**
- root: [Step 5] a path/uri/url label on the HTTP metric has thousands of distinct values, many embedding numeric or UUID segments.
- s1: [Step 2] an HTTP-related metric (`http_requests_total`, `http_request_duration_seconds_count`, `http_server_requests_seconds_count`) dominates `seriesCountByMetricName`.
- s1: [Symptom] the cardinality spike correlates with traffic to a parameterised API route rather than with a deployment.

**Interventions:**
- **remediation** (root): emit the matched route template instead of the raw path at the application layer.

  ```text
  # Application-level fix per framework — emit the matched route template:
  # Express.js:  req.route?.path            Spring Boot: WebMvcMetricsFilter 'uri' (automatic)
  # Django/DRF:  request.resolver_match.route   Flask: request.url_rule.rule
  # FastAPI:     request.scope['route'].path    Go (chi/gin/mux): router matched pattern
  ```

  **Verification:** After redeploy, run `curl -sG 'http://localhost:9090/api/v1/query' --data-urlencode 'query=count(count by (path) (http_requests_total))'`; the result must fall to the number of templated routes, not unique URLs.
- **mitigation** (s1): normalise common ID shapes to a placeholder at scrape time so `/users/12345` collapses to `/users/{id}`.

  ```yaml
  # Anchored: only an ID in the second path segment (/users/12345 -> /users/{id}).
  metric_relabel_configs:
    - source_labels: [path]
      regex: '(/[^/]+)/[0-9]+(.*)'
      target_label: path
      replacement: '${1}/{id}${2}'
    - source_labels: [path]
      regex: '(/[^/]+)/[0-9a-f-]{36}(.*)'
      target_label: path
      replacement: '${1}/{uuid}${2}'
  ```

  ```bash
  promtool check config prometheus.yml
  curl -X POST http://localhost:9090/-/reload
  ```

  **Risk:** Relabeling does not sum series: those left with the same `path` collide and Prometheus keeps one sample per scrape, so values for rewritten paths are wrong until the middleware is fixed. Check dashboards and alerts on `path` first. **Duration:** Permanent scrape-time guard, but fix the middleware to emit the route template. **Verification:** Re-run the per-label count query; distinct `path` values must collapse toward the templated-route count.

### Cause C: Histogram with too many buckets or per-handler bucket explosion

**Statement:** A histogram metric is configured with a large `buckets` array and is sliced by additional labels, so the bucket count multiplies with each label combination.

**Chain:**
- root: a histogram is defined with a large `buckets` array (high N) and sliced by extra labels such as `method`, `status_code`, and `handler`.
- s1: a histogram with N buckets generates N+2 series per label combination (`_bucket` × N, `_sum`, `_count`), and the cumulative `le` label compounds — each extra bucket adds one series for every existing combination.
- s2: a single histogram emits thousands of series per pod and becomes the largest contributor in `seriesCountByMetricName`.
- D: head series and memory rise until OOM — the Symptom.

**Indicators:**
- root: [Step 3] the `le` label has more than 15 distinct values.
- s1: [Step 5] series count for the histogram equals roughly (bucket count + 2) × distinct combinations of other labels.
- s2: [Step 2] a metric ending in `_bucket` dominates `seriesCountByMetricName`.

**Interventions:**
- **remediation** (root): prune the buckets array at the instrumentation source, or switch to native histograms.

  ```text
  # Application-level fix: prune the buckets array at the instrumentation source.
  # Java/micrometer:      .serviceLevelObjectives(Duration.ofMillis(100), Duration.ofMillis(500), Duration.ofSeconds(1), Duration.ofSeconds(5))
  # Go/client_golang:     prometheus.HistogramOpts{Buckets: []float64{0.1, 0.5, 1, 5}}
  # Python/prom_client:   Histogram(..., buckets=(0.1, 0.5, 1, 5))
  # Or native histograms (one series per label combination): 2.40 to 3.7 the server
  #   flag --enable-feature=native-histograms; from 3.8 the scrape setting
  #   scrape_native_histograms: true (the flag is a no-op from 3.9). The client must emit them.
  ```

  **Verification:** Re-run Step 2; the `_bucket` metric must show a series count consistent with `kept_buckets × distinct_combinations_of_other_labels`. `prometheus_tsdb_head_series` should drop within one head-block boundary.
- **mitigation** (s1): keep only SLO-critical bucket boundaries at scrape time and drop the rest.

  ```yaml
  # One drop rule that lists the boundaries to remove, written as the server stores
  # them (v3: le="1.0"; v2 text format: le="1"). Never +Inf. No `keep`: it drops all else.
  metric_relabel_configs:
    - source_labels: [__name__, le]
      regex: '<metric>_bucket;(<le_1>|<le_2>|<le_3>)'
      action: drop
  ```

  ```bash
  promtool check config prometheus.yml
  curl -X POST http://localhost:9090/-/reload
  ```

  **Risk:** Fewer boundaries lower quantile resolution; check which `le` values alerts and dashboards use before dropping. **Duration:** Permanent. Revisit if SLO thresholds change. **Verification:** Re-run Step 2; the `_bucket` series count must reflect only the kept boundaries.

### Cause D: Exporter emitting high-cardinality default metrics (kube-state-metrics, cAdvisor, node_exporter)

**Statement:** A community exporter runs with its default metric set, exposing per-object or per-container series that no dashboard or alert consumes.

**Chain:**
- root: a community exporter (kube-state-metrics, cAdvisor, node_exporter) runs with its default metric set and label collectors enabled.
- s1: kube-state-metrics emits one series per object per metric; cAdvisor emits hundreds of `container_*` metrics per container per node; node_exporter collectors expand with unit count.
- s2: on a busy cluster these defaults dominate head series — often for data nothing queries.
- D: head series and memory climb until OOM or query failure — the Symptom.

**Indicators:**
- root: [Step 2] metrics named `kube_pod_*`, `container_*`, or `node_*` occupy multiple of the top slots in `seriesCountByMetricName`.
- s1: [Step 4] the `kube-state-metrics`, `cadvisor`, or `node-exporter` job tops `scrape_samples_post_metric_relabeling`.
- s2: [Step 9] `mimirtool analyze` reports many of those metrics as unused.

**Interventions:**
- **remediation** (root): reduce exporter output at the source (resource/label allowlists, collector selection).

  ```bash
  # kube-state-metrics: read its arguments, then change them where it is deployed
  # (manifest or Helm values; `kubectl set` has no `args`). This rolls the pod.
  kubectl get deployment -n <NAMESPACE> kube-state-metrics \
    -o jsonpath='{.spec.template.spec.containers[*].args}'
  # --resources=<KINDS>: a kind left out loses all its kube_* metrics and their alerts.
  # --metric-labels-allowlist ADDS label keys (none by default): shorten it.
  # cAdvisor in the kubelet has no such flag; node_exporter: --collector.disable-defaults, then --collector.<name>.
  ```

  **Verification:** After rollout, re-run Step 2 and Step 4; the job's `scrape_samples_post_metric_relabeling` must drop and the dropped families must leave `seriesCountByMetricName`.
- **mitigation** (s1): drop confirmed-unused exporter metrics at scrape time (run Step 9 first).

  ```yaml
  # Drop unused kube_pod_* and container_* metrics at scrape time.
  scrape_configs:
    - job_name: kube-state-metrics
      metric_relabel_configs:
        - source_labels: [__name__]
          regex: '<kube-state-metrics names Step 9 shows unused>'
          action: drop
    - job_name: cadvisor
      metric_relabel_configs:
        - source_labels: [__name__]
          regex: '<cAdvisor names Step 9 shows unused>'
          action: drop
  ```

  ```bash
  promtool check config prometheus.yml
  curl -X POST http://localhost:9090/-/reload
  ```

  **Risk:** A dropped metric is no longer stored, and an alert on it never fires: run Step 9 first, and the owners of the dashboards and alerts confirm. **Duration:** Permanent; re-check quarterly with `mimirtool analyze`. **Verification:** Re-run Step 2; the dropped families must not appear.

### Cause E: No per-job sample_limit or target_limit allows a single misbehaving target to dominate

**Statement:** Scrape jobs lack `sample_limit`, `target_limit`, or `label_value_length_limit`, so any target emitting high-cardinality output is ingested in full.

**Chain:**
- root: scrape jobs lack `sample_limit` / `target_limit` / `label_value_length_limit`, so Prometheus accepts every sample a target emits regardless of cardinality.
- s1: a buggy release adding an unbounded label, or a new SD-discovered target, spikes that job's `scrape_samples_post_metric_relabeling` 10x within minutes, with no cap.
- s2: the new series flow uncapped into the head block; the operator learns of the spike only after memory pressure or alert-eval degradation.
- D: head series grow without bound until OOM — the Symptom.

**Indicators:**
- root: [Step 6] `sample_limit` / `target_limit` / `label_limit` are absent from the active config. They default to 0, so this alone does not separate E from A–D: E is the missing guard, and the Cause it let through is fixed too.
- s1: [Step 4] one scrape job is responsible for the majority of samples and keeps adding series (`added_1h`).
- s2: [Step 8] head series shows a step change coinciding with `prometheus_config_last_reload_success_timestamp_seconds` updates or new targets appearing in `prometheus_sd_*` metrics.

**Interventions:**
- **remediation** (root): apply scrape-side cardinality limits to every job in `prometheus.yml`.

  ```yaml
  # prometheus.yml — apply scrape-side cardinality limits to every job.
  scrape_configs:
    - job_name: my-app
      sample_limit: <N>            # per scrape of one target; above its Step 4 peak
      label_limit: <N>
      label_value_length_limit: <N>
      target_limit: <N>            # above the job's target count
  ```

  ```bash
  promtool check config prometheus.yml
  curl -X POST http://localhost:9090/-/reload
  ```

  **Verification:** Re-run Step 7; a breaching target must show `sample limit exceeded` in `lastError` and `prometheus_tsdb_head_series` must stabilise. Alert on `prometheus_target_scrapes_exceeded_sample_limit_total`.
- **mitigation** (s1): set a permissive `sample_limit` on the dominating job to cap the immediate breach.

  ```yaml
  scrape_configs:
    - job_name: my-app
      sample_limit: <N>
  ```

  ```bash
  promtool check config prometheus.yml
  curl -X POST http://localhost:9090/-/reload
  ```

  **Risk:** A limit does not trim a scrape: a target over it fails whole (`up` is 0; its metrics and the alerts on them stop) while it is over. Set it above the current value (Step 4), or the target is blacked out at the reload. The owner of the target's alerts agrees first. **Duration:** Permanent; tune to observed `scrape_samples_post_metric_relabeling` baselines. **Verification:** Re-run Step 7; the breaching target must surface `sample limit exceeded` and head series must stabilise.

### Cause F: Missing recording rules force every dashboard query to evaluate over millions of raw series

**Statement:** Dashboards and alerts query raw high-cardinality metrics at every refresh, so pressure comes from query evaluation, not ingestion.

**Chain:**
- root: dashboards and alerts query raw high-cardinality metrics directly, with no pre-aggregated recording rules.
- s1: PromQL loads all selected series into memory before aggregating, so a panel over a 1M-series metric materialises 1M series per evaluation.
- s2: with 30 s auto-refresh across many panels, the query layer dominates CPU and triggers `query processing would load too many samples into memory`.
- D: memory, latency, and OOM/query failures look like a cardinality problem even when ingest is steady — the Symptom.

**Indicators:**
- root: [Symptom] dashboards driven by raw high-cardinality metrics time out while alert evaluation lags (`prometheus_rule_group_iterations_missed_total` increments).
- s1: [Symptom] PromQL queries fail with `query processing would load too many samples into memory`.
- s2: [Symptom] `prometheus_engine_query_duration_seconds` p99 climbs even when `prometheus_tsdb_head_series` is flat.

**Interventions:**
- **remediation** (root): pre-aggregate the metrics referenced by dashboards/alerts via recording rules.

  ```yaml
  # rules/cardinality.yml — pre-aggregate metrics referenced by dashboards/alerts.
  groups:
    - name: precompute
      interval: 30s
      rules:
        - record: service:http_requests:rate5m
          expr: sum by (service, status_code) (rate(http_requests_total[5m]))
        - record: service:http_request_duration:p99_5m
          expr: histogram_quantile(0.99, sum by (service, le) (rate(http_request_duration_seconds_bucket[5m])))
  ```

  ```bash
  promtool check rules rules/cardinality.yml
  # Add 'rule_files: [rules/cardinality.yml]' to prometheus.yml, then reload.
  curl -X POST http://localhost:9090/-/reload
  ```

  **Verification:** After 5 minutes, run `curl -sG 'http://localhost:9090/api/v1/query' --data-urlencode 'query=service:http_requests:rate5m'`; the rule must return non-empty results and dashboard p99 query duration should drop below 1 s.
- **defensive_fix** (s1): migrate dashboards/alerts to the recorded series so queries read pre-aggregated data instead of millions of raw series.

  ```bash
  # Repoint each dashboard panel and alert expr from the raw metric to its recorded
  # series (http_requests_total -> service:http_requests:rate5m), then reload.
  promtool check rules rules/cardinality.yml
  curl -X POST http://localhost:9090/-/reload
  ```

  **Verification:** After migration, panels read hundreds of recorded series instead of millions; query latency drops 1–2 orders of magnitude and `too many samples` errors stop.

### Cause G: Series churn from short-lived targets and pod rollouts

**Statement:** Service discovery keeps replacing targets (CI runners, batch jobs, autoscaled pods, every pod at a rollout), so the head block holds the series of many targets that no longer exist.

**Chain:**
- root: targets are replaced often; each new pod or runner is a new `instance` with its own full set of series.
- s1: a vanished target's series stay in the head block until the next block is cut (about every two hours, with the head covering up to three), so with aggressive turnover the head holds many dead cohorts at once.
- s2: the series added per hour stay high and resident memory rises with them, though no single label exploded.
- D: head series climb between block cuts, driving memory pressure and OOM — the Symptom.

**Indicators:**
- root: [Step 3] `instance` and `pod` are near the top of `labelValueCountByLabelName`, and no identifier or path label is.
- s1: [Step 4] `added_1h` stays high for the job hour after hour, compared with its samples per scrape.
- s2: [Step 8] head series steps up at rollouts or batch runs and falls back when a block is cut.

**Interventions:**
- **remediation** (root): push the metrics of service-level batch jobs to Pushgateway; for pods that are rolled out often, make each pod's set of series smaller.

  ```bash
  # For service-level batch jobs only (not CI runners or autoscaled pods): deploy
  # Pushgateway, scrape it with honor_labels: true, and POST on completion. No per-run
  # or per-instance label in the URL: Pushgateway exposes every group it was sent, forever.
  echo 'job_duration_seconds 42.5' | curl --data-binary @- \
    http://pushgateway:9091/metrics/job/nightly-etl
  # Rolled-out pods stay scraped. Cut the series each one exposes (Causes A-D). Do not
  # labeldrop `instance` or `pod`: series must stay unique, and replicas would collide.
  ```

  **Verification:** After 2 hours (one head-block boundary), `prometheus_tsdb_head_series` must plateau and the job's `added_1h` (Step 4) must fall.
- **mitigation** (s1): exclude the short-lived job pods from service discovery for the affected scrape job.

  ```yaml
  # Exclude short-lived job pods; use the label and values your job pods really carry.
  scrape_configs:
    - job_name: my-app
      kubernetes_sd_configs:
        - role: pod
      relabel_configs:
        - source_labels: [__meta_kubernetes_pod_label_app_kubernetes_io_component]
          regex: '<component-1>|<component-2>'
          action: drop
  ```

  ```bash
  promtool check config prometheus.yml
  curl -X POST http://localhost:9090/-/reload
  ```

  **Risk:** The excluded pods are no longer monitored and alerts on them stop: their owners agree first. **Duration:** Permanent; pair with Pushgateway for batch-job metrics. **Verification:** After one head-block boundary, the job's `added_1h` must fall toward zero.

### Cause Z: Unidentified

**Statement:** Diagnostic steps confirm head series or memory pressure but do not isolate which metric, label, or target is responsible — Causes A–G indicators do not match the gathered evidence.

**Chain:**
- root: cardinality growth is confirmed (Step 1) but the TSDB status API and scrape-target inspection do not converge on a single dominant metric, label, or job.
- s1: the driver may be distributed across many metrics, hidden by an in-flight rule reload, or rooted in a custom exporter not covered by the controlled vocabulary above.
- D: head series and memory pressure persist with no isolated root cause — the Symptom.

**Indicators:**
- [Default] head series count and memory pressure are confirmed (Step 1) but Causes A–G indicators do not match.

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot, raise memory limits as a holding action, and escalate to the observability SME/vendor.

  ```bash
  # Capture diagnostic artefacts for handoff. Read config.json for secrets before sharing it.
  curl -s 'http://localhost:9090/api/v1/status/tsdb?limit=50' > tsdb-status.json
  curl -s 'http://localhost:9090/api/v1/targets' > targets.json
  curl -s 'http://localhost:9090/api/v1/status/config' > config.json
  curl -s 'http://localhost:9090/api/v1/query?query=prometheus_tsdb_head_series' > head-series.json
  # If running on Kubernetes, a higher memory limit is a holding action. It restarts
  # Prometheus (queries and alert evaluation stop while the WAL is replayed), so the
  # owner of the monitoring stack decides. Show what will be hit and the current limit:
  kubectl get statefulset -n <NAMESPACE> <STATEFULSET> -o wide
  kubectl get statefulset -n <NAMESPACE> <STATEFULSET> \
    -o jsonpath='{range .spec.template.spec.containers[*]}{.name}{" "}{.resources}{"\n"}{end}'
  # Operator-managed (kube-prometheus-stack): set spec.resources on the Prometheus object
  # or prometheus.prometheusSpec.resources in the Helm values; a change made on the
  # StatefulSet is reverted. Otherwise, the one container only:
  kubectl set resources statefulset/<STATEFULSET> -n <NAMESPACE> -c prometheus --limits=memory=<HIGHER_THAN_CURRENT>
  ```

  **Risk:** Increasing memory limits buys time but does not fix the cause; if the spike continues, the same OOM recurs at the new ceiling within hours. **Duration:** Hours, not days. Use only while engaging the observability team or vendor support with the captured artefacts. **Verification:** Receiving engineer acknowledges the handoff; an incident ticket is opened with all four captured artefacts (`tsdb-status.json`, `targets.json`, `config.json`, head-series timeline) attached and a named owner assigned for follow-up.

## Prevention

- Treat every new metric label as a cardinality decision in code review. Reject labels whose value space is unbounded (IDs, emails, request UUIDs, raw paths). The Prometheus instrumentation guide recommends keeping per-metric cardinality "below 10", limiting metrics that exceed that to a handful across the system, and looking for another design where a metric's cardinality is over 100 or can grow that large.
- Set `sample_limit`, `label_limit`, `label_value_length_limit`, and `target_limit` on every scrape job. Limits convert silent cardinality explosions into loud scrape errors that surface in `prometheus_target_scrapes_exceeded_sample_limit_total`.
- Alert on cardinality growth before memory pressure: `prometheus_tsdb_head_series` above a threshold taken from your own baseline, and `sum by (job) (sum_over_time(scrape_series_added[5m]))` above the job's normal value, for 10 minutes. `scrape_series_added` is a per-scrape count, not a counter: do not use `rate()` on it.
- Audit exporters at deployment time. kube-state-metrics: pass `--resources` and `--metric-labels-allowlist` explicitly. cAdvisor: filter via `metric_relabel_configs` to keep only the `container_*` metrics actually consumed. node_exporter: enable only the collectors used.
- Use recording rules for any expression that runs on more than a few thousand series. Migrate dashboards and alerts to the recorded series; leave raw series for ad-hoc investigation only.
- Normalise HTTP paths at the instrumentation layer to use route templates (`/users/{id}`), not raw URLs. Most modern frameworks expose the matched route via the request object.
- Run `mimirtool analyze prometheus` quarterly against Grafana dashboards and rule files; drop unused metrics with `metric_relabel_configs action: drop`.
- Track TSDB self-monitoring metrics on a dedicated dashboard: `prometheus_tsdb_head_series`, `prometheus_tsdb_head_chunks`, `scrape_series_added`, `scrape_samples_post_metric_relabeling`, `process_resident_memory_bytes`, `prometheus_engine_query_duration_seconds`, and `prometheus_target_scrapes_exceeded_sample_limit_total`.
- For very large deployments, evaluate native histograms (the server flag `--enable-feature=native-histograms` from 2.40 to 3.7; the scrape setting `scrape_native_histograms: true` from 3.8, where the flag is a no-op from 3.9) — they replace classic bucket-based histograms with a single series per label combination.

## Sources

- [Prometheus — Instrumentation Best Practices](https://prometheus.io/docs/practices/instrumentation/) — Priority 1. Cardinality threshold guidance ("below 10", investigate above 100), label design rules, why high cardinality is problematic.
- [Prometheus — Metric and Label Naming](https://prometheus.io/docs/practices/naming/) — Priority 1. Explicit warning against labels with unbounded value spaces (user IDs, emails); naming conventions.
- [Prometheus — HTTP API: TSDB Status](https://prometheus.io/docs/prometheus/latest/querying/api/) — Priority 1. `/api/v1/status/tsdb` endpoint; `seriesCountByMetricName`, `labelValueCountByLabelName`, `memoryInBytesByLabelName`, `seriesCountByLabelPair` semantics.
- [Prometheus — Configuration](https://prometheus.io/docs/prometheus/latest/configuration/configuration/) — Priority 1. `metric_relabel_configs` action vocabulary (drop, keep, labeldrop, labelkeep, replace); `sample_limit`, `label_limit`, `label_value_length_limit`, `target_limit` semantics.
- [Prometheus — Recording Rules](https://prometheus.io/docs/prometheus/latest/configuration/recording_rules/) — Priority 1. Pre-aggregation pattern, `limit` per rule group, `promtool check rules` validation, SIGHUP reload.
- [Prometheus — Storage](https://prometheus.io/docs/prometheus/latest/storage/) — Priority 1. TSDB head block, WAL, ~1–2 bytes/sample compressed cost, why reducing series count is more effective than reducing scrape interval.
- [Grafana Mimir — mimirtool](https://grafana.com/docs/mimir/latest/manage/tools/mimirtool/) — Priority 1. `analyze dashboard`, `analyze rule-file`, `analyze grafana`, `analyze prometheus`: flags, environment variables, output files.
- [Prometheus — When to use the Pushgateway](https://prometheus.io/docs/practices/pushing/) — Priority 1. Service-level batch jobs only; pushed series are exposed until deleted; no instance label.
- [kube-state-metrics — CLI arguments](https://github.com/kubernetes/kube-state-metrics/blob/main/docs/developer/cli-arguments.md) — Priority 1. `--resources`, `--metric-labels-allowlist`.
