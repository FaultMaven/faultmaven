---
id: "grafana-dashboard-slow"
title: "Grafana Dashboard Loading Slowly"
domain: application
service: grafana
symptom_class: [latency]
severity: medium
scope: "global"
version: "2.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [grafana, dashboard, observability, query-performance, prometheus, rendering]
difficulty: intermediate
---

## Symptom Recognition

Dashboards take more than 5–10 seconds to render or time out entirely. Individual panels display spinner icons indefinitely or show "No data" while other panels complete. Browser developer tools (Network tab) show XHR requests to `/api/ds/query` exceeding 30 seconds. Grafana server logs contain `context deadline exceeded`, `query timeout`, or `i/o timeout` errors. Template variable dropdowns with "All" selected trigger cascading slow loads. Auto-refresh causes the browser tab to become unresponsive. Panels that previously loaded in under 2 seconds now take 10–30 seconds after the monitored environment grew in cardinality or retention depth.

## Applicability

Applies to Grafana OSS and Grafana Enterprise 9.x–11.x (checked against 9.0 and the current main, 13.x) and Grafana Cloud. Requires Grafana admin or editor role to access Query Inspector and dashboard JSON. Direct API or shell access to the underlying data source (Prometheus, InfluxDB, Loki, Elasticsearch, or SQL database) is needed for backend-side steps. For Kubernetes-deployed Grafana, `kubectl` access to the `monitoring` namespace is required; there the settings come from `GF_<SECTION>_<KEY>` variables, a ConfigMap or Helm values, so a `grafana.ini` edit or `systemctl` command below is made in that source instead.

## Diagnostic Steps

### Step 1:

Open the slow dashboard, click a panel title, and select **Inspect > Query**. Record query execution time and data-point count from the Stats tab.

```bash
# Alternatively via API — replace the data source UID and the query.
# First, as a command of its own: `read -rs GRAFANA_TOKEN`, then paste a service-account token (never on a command line)
curl -s -H "Authorization: Bearer $GRAFANA_TOKEN" \
  "http://localhost:3000/api/ds/query" \
  -H "Content-Type: application/json" \
  -d '{"queries":[{"datasource":{"uid":"<DS_UID>"},"expr":"<QUERY>","range":true}],"from":"now-1h","to":"now"}'
```

Expected output: the Stats tab shows the request timing and the response size (the labels differ by version and data source). For the API call, add `-o /dev/null -w '%{time_total}s\n'` to read the time. A request under 1 second that returns under 10 000 rows indicates a healthy panel query.

### Step 2:

Time a representative slow query directly against the data source to isolate whether slowness is in Grafana or the backend.

```bash
# Prometheus
time curl -sG 'http://prometheus:9090/api/v1/query_range' \
  --data-urlencode 'query=sum(rate(http_requests_total[5m]))by(service)' \
  --data-urlencode "start=$(date -d '1 hour ago' +%s)" --data-urlencode "end=$(date +%s)" --data-urlencode 'step=60s' \
  | python3 -c "import sys,json; d=json.load(sys.stdin); print(len(d['data']['result']), 'series')"
```

Expected output: Response under 500 ms with fewer than 500 result series. Response over 2 seconds confirms a data-source bottleneck independent of Grafana.

### Step 3:

Measure Grafana server resource utilization.

```bash
# Bare-metal or VM
ps aux | grep grafana-server | grep -v grep | awk '{print "CPU:",$3,"% MEM:",$4,"%"}'
curl -s http://localhost:3000/metrics \
  | grep -E 'grafana_datasource_request_duration_seconds_bucket|grafana_api_response_status_total'

# Kubernetes
kubectl top pod -l app.kubernetes.io/name=grafana -n monitoring
```

Expected output: CPU below 80 % and memory within configured limits. `grafana_datasource_request_duration_seconds` p99 bucket label `le="2.5"` should carry the majority of requests.

### Step 4:

Count panels, total queries, and template variable cardinality via the dashboard API.

```bash
curl -s -H "Authorization: Bearer $GRAFANA_TOKEN" \
  "http://localhost:3000/api/dashboards/uid/<DASHBOARD_UID>" \
  | jq '{
      panel_count: (.dashboard.panels | length),
      total_queries: ([.dashboard.panels[].targets // [] | length] | add // 0),
      multi_all_vars: [.dashboard.templating.list[]
        | select(.multi == true and .includeAll == true)
        | {name, query: .query}]
    }'
```

Expected output: `panel_count` under 25, `total_queries` under 30, `multi_all_vars` empty or each resolving to fewer than 50 values.

### Step 5:

Identify expensive queries via the Prometheus query log (requires `query_log_file` enabled).

```bash
# Enable in prometheus.yml if absent:
# global:
#   query_log_file: /var/log/prometheus/query.log

cat /var/log/prometheus/query.log \
  | jq -r 'select(.stats.timings.evalTotalTime > 2)
      | "\(.stats.timings.evalTotalTime | tostring | .[0:5])s  \(.params.query)"' \
  | sort -rn | head -20
```

Expected output: Ranked list of queries over 2 seconds. PromQL with `{__name__=~".*"}`, high-cardinality label matchers, or very wide range windows (`[24h]`) appear most frequently.

### Step 6:

Check Grafana data-proxy and connection-pool configuration.

```bash
# Only the [dataproxy] and [rendering] sections; a leading `;` means commented out (the default applies)
awk '/^\[/{f=/^\[(dataproxy|rendering)\]/; if(f)print} f && /^;?(max_conns_per_host|max_idle_conn|idle_conn_timeout|timeout|concurrent_render)/' \
  /etc/grafana/grafana.ini
# Kubernetes: the same file in the container, and the variables that override it
kubectl exec -n monitoring deploy/grafana -- grep -nE '^\[dataproxy\]|^;?(timeout|max_conns_per_host)' /etc/grafana/grafana.ini
kubectl exec -n monitoring deploy/grafana -- printenv GF_DATAPROXY_TIMEOUT GF_DATAPROXY_MAX_CONNS_PER_HOST
```

Expected output: `[dataproxy]` section visible. Default values: `max_conns_per_host = 0` (unlimited), `timeout = 30`; `concurrent_render_request_limit = 30` is under `[rendering]`.

### Step 7:

Check whether Grafana's backend database is SQLite and whether it is under write contention.

```bash
awk '/^\[database\]/{f=1;next} /^\[/{f=0} f && /^;?(type|path|host|name) *=/' /etc/grafana/grafana.ini
# A commented-out or absent `type` means the default, sqlite3, unless GF_DATABASE_TYPE is set for the service.
sqlite3 /var/lib/grafana/grafana.db "PRAGMA journal_mode;"
```

Expected output: `type = sqlite3`, a commented-out `;type` or no `type` line indicates the embedded database is in use; `journal_mode` prints `delete` (the default) or `wal`. Under concurrent users, SQLite serialises writes and creates queueing delays for dashboard-save and session operations.

## Causes

### Cause A: Data Source Query Returns Excessive Series or Data Points

**Statement:** A PromQL or other data-source query returns hundreds of series or millions of data points, saturating network transfer and browser rendering capacity.

**Chain:**
- root: a high-cardinality query forces a full scan of TSDB head blocks or index structures and returns hundreds of series or millions of data points
- s1: Grafana streams the full result to the browser, allocating each data-point tuple in the JavaScript heap
- s2: result point count exceeds the browser rendering threshold (~50 000 points per panel), blocking the main thread during chart re-draw
- D: the browser tab freezes and the panel renders slowly or times out (see Symptom Recognition)

**Indicators:**
- root: [Step 2] direct data-source timing for the panel query exceeds 2 seconds
- s2: [Step 1] the Query Inspector's Stats tab shows more than 10 000 rows or a request time above 2 000 ms

**Interventions:**
- **remediation** (root): create a Prometheus recording rule for the expensive aggregation so the dashboard reads a pre-computed series. The rule is cluster-wide; a bad expr gives no data until corrected (roll back: remove the rule, reload Prometheus, restore the panel query).

  ```bash
  # Create a Prometheus recording rule for the expensive aggregation
  cat >> /etc/prometheus/rules/dashboard-opt.yml <<'EOF'
  groups:
    - name: dashboard-opt
      interval: 60s
      rules:
        - record: http_requests:rate5m_by_service
          expr: sum by (service) (rate(http_requests_total{<LABEL_SELECTOR>}[5m]))
  EOF
  # `>>` on an existing file adds a second `groups:` key: merge by hand. Operator: a PrometheusRule.
  promtool check rules /etc/prometheus/rules/dashboard-opt.yml
  # Prometheus' owner agrees. Needs --web.enable-lifecycle (else SIGHUP); then
  # prometheus_config_last_reload_successful is 1.
  curl -X POST http://prometheus:9090/-/reload
  # Update dashboard panel query to reference recording-rule metric name
  ```

  **Verification:** Query Inspector request time drops below 1 000 ms and the row count drops below 5 000; the browser tab no longer freezes during panel render.
- **mitigation** (s2): narrow the query with a label selector and cap returned points to keep the result under the browser rendering threshold.

  ```bash
  # Add label selector to restrict cardinality — example for Prometheus
  # Change: sum(rate(http_requests_total[5m])) by (service)
  # To:     sum(rate(http_requests_total{<LABEL_SELECTOR>}[5m])) by (service)
  # Also set Max data points = 1000 in panel Query Options via UI
  ```

  **Risk:** Narrowing the query reduces historical visibility; ensure oncall engineers are aware of changed panel scope. **Duration:** Immediate; revert by removing the label filter. **Verification:** Query Inspector row count drops and the panel renders without the tab freezing.

---

### Cause B: Template Variable Resolves to High-Cardinality "All" Selection

**Statement:** A multi-value template variable with `includeAll = true` expands to hundreds of values, multiplying the query count by the number of variable values on each dashboard load.

**Chain:**
- root: a multi-value template variable with `includeAll = true` resolves to N (hundreds of) values when "All" is selected
- s1: a repeated row or panel using that variable fires N independent queries per panel, generating thousands of concurrent data-source requests
- s2: the burst exhausts the query worker pool, stalling all other user requests
- D: the dashboard renders slowly or times out (see Symptom Recognition)

**Indicators:**
- root: [Step 4] `multi_all_vars` array contains a variable whose resolved value count exceeds 50
- s1: [Step 1] panel load time scales linearly with the number of selected variable values

**Interventions:**
- **remediation** (root): replace the high-cardinality multi-select variable with a recording rule that pre-aggregates across the dimension, removing the need to select individual values. Users lose per-value drill-down; provide a linked detail dashboard for per-service investigation (roll back by re-importing the original dashboard JSON from `Dashboard Settings > Versions`).

  ```bash
  # Define a recording rule that pre-aggregates across the variable dimension,
  # then point the panel at the pre-aggregated metric instead of the variable.
  # See Cause A for recording-rule syntax and `curl -X POST .../-/reload`.
  ```

  **Verification:** Dashboard load time is constant regardless of how many variable values are logically available; Step 4 `multi_all_vars` shows resolved count under 20.
- **mitigation** (root): disable `includeAll` and pin the default selection to a specific subset.

  ```bash
  # Via dashboard JSON: set includeAll=false and set current.value to a specific subset
  curl -s -H "Authorization: Bearer $GRAFANA_TOKEN" \
    "http://localhost:3000/api/dashboards/uid/<UID>" \
    | jq '.dashboard.templating.list[] |= if .name == "<VAR_NAME>" then .includeAll = false | .current.value = ["<VALUE_1>","<VALUE_2>"] else . end' \
    > /tmp/patched.json
  # Review it; the dashboard's owner agrees. Then POST {"dashboard": ..., "folderUid": ...} to /api/dashboards/db
  # with the folderUid from the `meta` part of the file: without it the dashboard moves to the General folder.
  ```

  **Risk:** Restricting the default selection requires users to manually choose the full set; communicate the change in a team channel. **Duration:** Immediate; revert by re-enabling `includeAll` in dashboard JSON. **Verification:** Step 4 `multi_all_vars` shows resolved count under 20 and dashboard load time is constant.

---

### Cause C: Dashboard Has Too Many Panels Firing Concurrent Queries

**Statement:** A dashboard with 30 or more panels generates a burst of concurrent data-source requests that saturates both the Grafana query worker pool and the data source's connection limit.

**Chain:**
- root: a dashboard with 30 or more panels fires all visible panel queries in parallel on load, each occupying a connection slot on the Grafana and data-source sides
- s1: the burst exceeds the data source's `max_connections` or Prometheus's `--query.max-concurrency`, so queries queue waiting for a free slot
- D: panels load sequentially despite intended parallelism and the dashboard renders slowly (see Symptom Recognition)

**Indicators:**
- root: [Step 4] `panel_count` exceeds 25 or `total_queries` exceeds 30
- s1: [Step 3] `grafana_datasource_request_duration_seconds` p99 is high while direct data-source queries are fast (Step 2)

**Interventions:**
- **remediation** (root): export the dashboard and split it into two or more focused dashboards of 10–15 panels each, then add Grafana dashboard links (`Dashboard Settings > Links`) for navigation. Users must navigate between dashboards for full coverage; consider a summary "overview" dashboard with links to detail views (roll back by re-importing the original dashboard JSON from version history).

  ```bash
  # Export the dashboard, split panels into focused dashboards of 10-15 panels,
  # and re-import each via /api/dashboards/db; add cross-links under Settings > Links.
  ```

  **Verification:** Each resulting dashboard loads in under 3 seconds; Step 4 shows `panel_count` below 20 per dashboard.
- **mitigation** (s1): collapse non-critical rows so that fewer panels load at once, cutting the concurrent burst.

  ```bash
  # In the dashboard's edit mode: group the secondary panels in rows, collapse those rows and save.
  # The dashboard's owner agrees first. Do it in the UI: setting `collapsed` alone in the JSON is not documented.
  # Reload with the browser Network tab open: fewer /api/ds/query requests are sent.
  ```

  **Risk:** Splitting/collapsing changes the at-a-glance view; use Grafana dashboard links to preserve navigation. **Duration:** Immediate; revert through the dashboard's version history. **Verification:** the Network tab shows fewer `/api/ds/query` requests on load, Step 3 `grafana_datasource_request_duration_seconds` p99 drops and panels load without queueing.

---

### Cause D: Grafana Data-Proxy Timeout Too Short for Legitimate Queries

**Statement:** The Grafana data-proxy `timeout` is shorter than the time a legitimately slow data-source query needs to complete, causing premature cancellation and "No data" or timeout errors in panels.

**Chain:**
- root: the Grafana data-proxy `timeout` (default 30 s) is set shorter than the time an inherently slow data-source query (e.g. a 7-day Loki aggregation or a complex SQL join) needs to evaluate
- s1: the data-proxy context deadline fires before the query completes, cancelling the outbound request while the data source keeps processing the abandoned query
- D: the panel returns an empty or `context deadline exceeded` error and renders as "No data" or a timeout (see Symptom Recognition)

**Indicators:**
- root: [Step 1] Query Inspector shows a request error or `"context deadline exceeded"` in the response rather than a data result
- s1: [Symptom] Grafana logs contain `context deadline exceeded` or `request canceled` paired with the `/api/ds/query` path

**Interventions:**
- **remediation** (root): raise the data-proxy `timeout` past the legitimate query duration so the request is no longer cancelled, and simultaneously optimize the query via a recording rule (see Cause A) to bring response time back below the original 30-second limit.

  ```bash
  # /etc/grafana/grafana.ini
  # [dataproxy]
  # timeout = 90
  sudo cp -p /etc/grafana/grafana.ini /etc/grafana/grafana.ini.bak-$(date +%s)
  sudo sed -i 's/^;timeout = .*/timeout = 90/' /etc/grafana/grafana.ini
  grep -n '^timeout = 90' /etc/grafana/grafana.ini || echo "unchanged: edit timeout under [dataproxy] by hand"
  sudo systemctl restart grafana-server  # only if the grep matched; in-flight queries fail, its owner agrees first
  ```

  **Verification:** Step 1 Query Inspector no longer returns `context deadline exceeded` and panels complete within the new timeout.
- **mitigation** (s1): apply the same `timeout` bump as a stopgap until the underlying slow query is optimized or a recording rule is in place.

  ```bash
  # Temporarily widen the data-proxy deadline (revert once the query is optimized)
  sudo cp -p /etc/grafana/grafana.ini /etc/grafana/grafana.ini.bak-$(date +%s)
  sudo sed -i 's/^;timeout = .*/timeout = 90/' /etc/grafana/grafana.ini
  grep -n '^timeout = 90' /etc/grafana/grafana.ini || echo "unchanged: edit timeout under [dataproxy] by hand"
  sudo systemctl restart grafana-server  # only if the grep matched; in-flight queries fail, its owner agrees first
  ```

  **Risk:** Increasing the timeout lets slow queries consume Grafana worker threads longer; monitor concurrent-request depth. **Duration:** Temporary — apply until the underlying slow query is optimized or a recording rule is in place. **Verification:** Step 1 Query Inspector no longer returns `context deadline exceeded` and panels complete within the new timeout.

---

### Cause E: Grafana Server Under-Resourced (CPU or Memory Saturation)

**Statement:** The Grafana server process is CPU- or memory-saturated, causing query response-processing and result-serialization to queue behind other concurrent requests.

**Chain:**
- root: the Grafana server process is CPU- or memory-saturated (undersized pod under concurrent user load)
- s1: in-process post-query work (JSON deserialization, transformation pipeline, server-side rendering) and GC pauses stall in-flight request goroutines
- D: panel response-processing and serialization queue, so panels render slowly even when data sources respond quickly (see Symptom Recognition)

**Indicators:**
- root: [Step 3] `kubectl top pod` shows `cpu` at or near the CPU limit, or memory near the memory limit
- s1: [Step 2] direct data-source queries are fast but Step 1 panel load times are slow

**Interventions:**
- **remediation** (root): scale Grafana horizontally (replicas behind a load balancer) once its backend database is a shared PostgreSQL or MySQL; on SQLite, Cause F's remediation comes first. Sessions live in that database, so any replica serves any user (roll back by scaling to the former count).

  ```bash
  # First confirm the backend is NOT sqlite (a commented-out type is sqlite3):
  kubectl exec -n monitoring deploy/grafana -- printenv GF_DATABASE_TYPE
  kubectl exec -n monitoring deploy/grafana -- \
    grep -A5 '\[database\]' /etc/grafana/grafana.ini | grep type
  # Only then scale: read the current count, set a higher one (an autoscaler or Helm value is changed there)
  kubectl get deployment/grafana -n monitoring -o jsonpath='{.spec.replicas}{"\n"}'
  kubectl scale deployment/grafana -n monitoring --current-replicas=<CURRENT> --replicas=<NEW>
  ```

  **Verification:** Step 3 `kubectl top pod` shows CPU below 70 % during peak load; Step 1 panel query times drop proportionally with reduced server-side processing load.
- **mitigation** (root): raise CPU/memory limits to relieve saturation on the existing deployment; Grafana's owner agrees.

  ```bash
  # Read the current values; set only higher ones, on the grafana container. The change rolls the pod.
  kubectl get deployment/grafana -n monitoring -o jsonpath='{.spec.template.spec.containers[*].resources}'
  kubectl set resources deployment/grafana -n monitoring -c grafana \
    --requests='cpu=<CPU>,memory=<MEM>' --limits='cpu=<CPU_LIMIT>,memory=<MEM_LIMIT>'
  ```

  **Risk:** The change rolls the pod: with one replica Grafana can be down meanwhile. **Duration:** Immediate after pod restart; monitor for 15 minutes to confirm CPU drops below 70 %. **Verification:** Step 3 `kubectl top pod` shows CPU below 70 % during peak load.

---

### Cause F: Grafana Backend Database Is SQLite Under Concurrent Load

**Statement:** Grafana's embedded SQLite database serialises writes and creates lock contention when multiple users access dashboards simultaneously.

**Chain:**
- root: Grafana uses the embedded SQLite backend, which holds a single file-level write lock
- s1: concurrent dashboard saves, annotation writes, or session refreshes queue behind the single active writer
- s2: the Grafana UI API (sharing the Gorilla mux thread pool with panel data requests) returns slowly for all users
- D: panels and dashboards render slowly, correlated with concurrent user count (see Symptom Recognition)

**Indicators:**
- root: [Step 7] `type` in the `[database]` section is `sqlite3`, commented out or absent (the default), and `GF_DATABASE_TYPE` is not set
- s1: [Symptom] slowness correlates with the number of concurrent active Grafana users rather than with data-source query complexity

**Interventions:**
- **remediation** (root): move Grafana to a PostgreSQL or MySQL database; its documentation advises against SQLite in production. Pointing Grafana at a new database copies nothing: it starts there without the existing dashboards, users, data sources and annotations. Grafana's pages describe no copy from SQLite, so this runbook gives no command that moves the data. Grafana's owner decides how it is moved or re-created, tests that on a second instance and plans the downtime. Roll back by restoring the former `[database]` settings; what was saved meanwhile stays in the new database.

  ```bash
  # Back up with Grafana stopped (an outage its owner agrees to); the copy holds users and data-source secrets
  sudo systemctl stop grafana-server
  sudo cp -p /var/lib/grafana/grafana.db /var/lib/grafana/grafana.db.bak-$(date +%s)
  sudo systemctl start grafana-server
  # Settings of the move: GF_DATABASE_TYPE, _HOST, _NAME, _USER; the password through GF_DATABASE_PASSWORD__FILE (container)
  ```

  **Verification:** Step 7 shows `type` as `postgres` or `mysql`, the dashboards and users are there, and response times stay stable as users are added.
- **mitigation** (s1): enable WAL journal mode for read-concurrency relief while the move is prepared.

  ```bash
  # Grafana is down for every user meanwhile: its owner agrees.
  # Copy the database while stopped. Where `[database] wal` exists (not in 9.0), set `wal = true` instead.
  sudo systemctl stop grafana-server
  sudo cp -p /var/lib/grafana/grafana.db /var/lib/grafana/grafana.db.bak-$(date +%s)
  sudo sqlite3 /var/lib/grafana/grafana.db "PRAGMA journal_mode=WAL;"   # prints wal
  sudo systemctl start grafana-server
  ```

  **Risk:** The PRAGMA writes to the database file and Grafana is down while it runs; keep the copy until Grafana has started cleanly. **Duration:** persists across restarts. **Verification:** Step 7 `journal_mode` prints `wal`; response times improve under concurrent reads.

---

### Cause G: Grafana Data-Proxy Connection Pool Limit Set Too Low

**Statement:** The Grafana data-proxy connection pool limit (`max_conns_per_host`) is set too low, causing panel queries to queue rather than execute in parallel.

**Chain:**
- root: `[dataproxy] max_conns_per_host` is set to a low non-zero value (e.g. 5)
- s1: when a dashboard fires more panel queries than the limit (e.g. 30 against a limit of 5), the excess queries wait for a free connection slot
- D: panels load sequentially as queue latency, mimicking slow queries (see Symptom Recognition)

**Indicators:**
- root: [Step 6] `max_conns_per_host` is set to a non-zero value less than 20
- s1: [Step 4] `total_queries` exceeds the configured `max_conns_per_host` value

**Interventions:**
- **defensive_fix** (root): raise `max_conns_per_host` so the data-proxy can fan out panel queries in parallel.

  ```bash
  grep -n 'max_conns_per_host' /etc/grafana/grafana.ini
  # Edit that line under [dataproxy] by hand to 25 (0, the default, means no limit), or set
  # GF_DATAPROXY_MAX_CONNS_PER_HOST; do not append a second [dataproxy] section.
  sudo systemctl restart grafana-server  # in-flight queries fail; Grafana's owner agrees first
  ```

  **Verification:** Panels that previously loaded sequentially now load in parallel; the browser Network tab shows `/api/ds/query` requests overlapping rather than starting one after another, and Step 3 Grafana metrics show reduced p99 latency.
- **mitigation** (s1): apply the same connection-limit bump as an immediate stopgap, monitoring data-source load after the change.

  ```bash
  # Quick relief: widen the data-proxy pool, then watch data-source CPU
  grep -n 'max_conns_per_host' /etc/grafana/grafana.ini
  # Edit that line under [dataproxy] by hand to 25 (0, the default, means no limit), or set
  # GF_DATAPROXY_MAX_CONNS_PER_HOST; do not append a second [dataproxy] section.
  sudo systemctl restart grafana-server  # in-flight queries fail; Grafana's owner agrees first
  ```

  **Risk:** Increasing the connection limit may overload the data source if it cannot handle additional concurrent connections; monitor data-source CPU after the change. **Duration:** Immediate after restart. **Verification:** Step 4 `total_queries` is now within the new `max_conns_per_host` and panels load in parallel.

---

### Cause Z: Unidentified

**Statement:** Dashboard load latency cannot be attributed to a specific diagnosable cause from the steps above.

**Indicators:**
- [Default] None of the above Causes match the observed diagnostic findings

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot (Grafana server logs for the slow period, the slow-panel Query Inspector JSON export, and a browser HAR file) and escalate to the SME. Escalate to Grafana support (Enterprise) or open a GitHub issue with the collected HAR file, Grafana server logs, and Query Inspector JSON export.

  ```bash
  # Collect Grafana server logs covering the slow period; files readable by you only
  umask 077
  journalctl -u grafana-server --since "1 hour ago" > /tmp/grafana-recent.log
  # Export slow panel query via Query Inspector JSON (click Download button in UI)
  # Capture browser HAR file: DevTools > Network > Export HAR
  grep -E 'error|warn|timeout|deadline' /tmp/grafana-recent.log | tail -50
  ```

  **Risk:** A HAR file holds session cookies and the query data, and the logs hold user names: remove them before anything is attached, above all to a public issue. **Duration:** Diagnostic only; no configuration change applied. **Verification:** Escalation initiated with full diagnostic artifacts (HAR file, server logs, Query Inspector JSON) attached.

## Prevention

- Set a dashboard performance budget of 3 seconds maximum load time; review dashboards quarterly using Query Inspector.
- Use Prometheus recording rules by default for any aggregation queried across more than 1 000 time series or referenced by more than one dashboard.
- Keep dashboards under 20 panels; use collapsed row grouping for secondary metrics.
- Set `Max data points = 1000` and `Min interval` (matching the scrape interval, e.g., `15s`) on every panel to prevent unbounded data-point returns.
- Set auto-refresh intervals proportional to time range: 10 s for a 5-minute window, 1 minute for a 1-hour window, 5 minutes or more for a 24-hour-plus window. Never use 5-second refresh on panels with expensive queries.
- Disable `includeAll` on high-cardinality template variables; default to a specific selection of 10–20 values and provide a linked detail dashboard for full enumeration.
- Monitor Grafana's own metrics: alert when `grafana_datasource_request_duration_seconds` p95 exceeds 3 seconds or `grafana_api_response_status_total{code="500"}` grows.
- Use PostgreSQL or MySQL as the Grafana backend database in any deployment with more than two concurrent editors.
- Enable Grafana query result caching (Grafana Enterprise and Grafana Cloud only) or place a caching reverse proxy (e.g., Nginx proxy_cache) in front of Prometheus for dashboards with identical repeated queries from multiple users.

## Sources

- [Grafana — Troubleshooting](https://grafana.com/docs/grafana/latest/troubleshooting/) — Official dashboard performance troubleshooting overview; priority 1
- [Grafana — Troubleshoot Queries](https://grafana.com/docs/grafana/latest/visualizations/panels-visualizations/query-transform-data/troubleshoot-queries/) — Query Inspector usage, data-point limits, and transformation debugging; priority 1
- [Grafana — Configure Grafana](https://grafana.com/docs/grafana/latest/setup-grafana/configure-grafana/) — `[dataproxy]`, `[rendering]`, and `[database]` section reference with default values; priority 1
- [Prometheus — Recording Rules](https://prometheus.io/docs/prometheus/latest/configuration/recording_rules/) — Pre-aggregation configuration for reducing query-time computation; priority 1
- [Prometheus — Query Logging](https://prometheus.io/docs/guides/query-log/) — Identifying expensive queries at the data-source level via `query_log_file`; priority 1
- [Grafana — Back up Grafana](https://grafana.com/docs/grafana/latest/administration/back-up-grafana/) — SQLite backup with Grafana stopped; priority 1
- [Grafana — Set up Grafana for high availability](https://grafana.com/docs/grafana/latest/setup-grafana/set-up-for-high-availability/) — shared MySQL or PostgreSQL database for more than one replica; priority 1
