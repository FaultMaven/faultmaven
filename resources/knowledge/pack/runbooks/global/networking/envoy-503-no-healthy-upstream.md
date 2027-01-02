---
id: "envoy-503-no-healthy-upstream"
title: "Envoy returns 503 'no healthy upstream' for a cluster"
domain: networking
service: envoy
symptom_class: [service_unavailable, connection_refused]
severity: high
scope: global
version: "1.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [no-healthy-upstream, http-503, response-flag-uh, outlier-detection, health-check, eds]
difficulty: advanced
---

## Symptom Recognition

- HTTP response body: `no healthy upstream` with status `503 Service Unavailable`.
- Access-log response flag `UH` (no healthy upstream host in the cluster).
- A `503` with access-log flag `UO` (circuit breaking) or `UF` (upstream connection failure) is a different failure with a different body; this runbook covers flag `UH` only.
- Admin `/clusters` shows host `health_flags` containing `/failed_active_hc`, `/failed_eds_health`, or `/failed_outlier_check`.
- Stat `cluster.<name>.membership_healthy` is `0` while `cluster.<name>.membership_total` is `> 0`, on a cluster whose panic threshold is `0` or that sets `fail_traffic_on_panic`. At Envoy's default panic threshold of 50% the load balancer ignores health and sends to all hosts instead.
- In Istio meshes the same body and flag appear for sidecar-proxied traffic; the sidecar's Envoy admin port is `15000`. A standalone Envoy has no default admin port: it listens where its bootstrap `admin` block says (the commands below use `localhost:9901` as the example).

## Applicability

- Envoy with the v3 API and its admin interface enabled; applies equally to Istio `istio-proxy` sidecars. The JSON forms of `/clusters` and `/config_dump` are not guaranteed stable between releases, so a `jq` filter below may need adjusting. An Istio sidecar records only a minimal set of statistics by default (`cluster_manager`, `listener_manager`, `server`, `cluster.xds-grpc`): the `/stats` commands below print nothing for an application cluster unless the pod's `proxyStatsMatcher` includes those stats, and empty output then proves nothing. On a sidecar go by the `/clusters` and `/config_dump` commands (first command of Step 1, Steps 2 and 3); where the `istio-proxy` image has no `curl`, `kubectl exec <pod> -c istio-proxy -- pilot-agent request GET '<path>'` reads the same admin paths.
- Required access: shell on the Envoy/sidecar pod or host, or network reach to the admin interface (the address in the bootstrap `admin` block, `localhost:9901` in the examples here; Istio `localhost:15000`).
- Tools: `curl`, `jq`, and (for Istio) `kubectl` / `istioctl`.
- The admin interface is privileged — only reach it over localhost or a trusted network.

## Diagnostic Steps

### Step 1: Confirm the cluster has zero healthy endpoints

```bash
curl -s http://localhost:9901/clusters | grep -E '::(health_flags|hostname|weight)::' | head -40
curl -s "http://localhost:9901/stats?filter=membership" | grep -E 'membership_(healthy|total|degraded)'
curl -s "http://localhost:9901/stats?filter=lb_healthy_panic"
```

Expected output: per-host `::health_flags::healthy` for a working cluster; `membership_healthy` equals `membership_total`. A failing cluster shows `membership_healthy: 0` and `health_flags` such as `/failed_active_hc`, `/failed_eds_health` or `/failed_outlier_check`. A rising `cluster.<name>.lb_healthy_panic` means the cluster is in panic mode. Unless the cluster sets `fail_traffic_on_panic`, requests are then sent to all hosts whatever their health, and the 503s with body `no healthy upstream` do not come from this cluster's health state. With `fail_traffic_on_panic` the counter rises as well and every request still gets this 503.

### Step 2: Read the per-host health-flag reason

```bash
curl -s "http://localhost:9901/clusters?format=json" \
  | jq -r '.cluster_statuses[] | .name as $n | (.host_statuses // [])[] | "\($n) \(.address.socket_address.address) \(.health_status)"'
```

Expected output: lines such as `<cluster> 10.0.0.5 {"eds_health_status":"HEALTHY"}`; a failing host adds `"failed_active_health_check":true` or `"failed_outlier_check":true`, or shows `"eds_health_status":"UNHEALTHY"`. Fields with default values are not printed.

### Step 3: Inspect endpoint discovery (EDS) membership

```bash
curl -s "http://localhost:9901/config_dump?include_eds" \
  | jq -r '.configs[] | select(.["@type"] | test("EndpointsConfigDump")) | (.dynamic_endpoint_configs // [])[] | .endpoint_config | "\(.cluster_name) \([.endpoints[]?.lb_endpoints | length] | add // 0)"'
curl -s "http://localhost:9901/stats?filter=cluster" | grep -E 'update_(attempt|success|failure|empty)|membership_total'
```

Expected output: one line per EDS cluster with its endpoint count, and a positive count for the affected cluster. A count of `0`, or the cluster missing from the list, together with `cluster.<name>.membership_total: 0` means discovery gave the cluster no endpoints. A rising `cluster.<name>.update_failure` means membership updates from service discovery are failing. `update_empty` alone proves nothing here: Envoy documents it as an update "ending with empty cluster load assignment and continuing with previous config".

### Step 4: Inspect outlier-detection ejections

```bash
curl -s "http://localhost:9901/stats?filter=outlier_detection" \
  | grep -E 'ejections_(active|enforced_total|detected_consecutive_5xx)'
```

Expected output: `cluster.<name>.outlier_detection.ejections_active: 0` when nothing is ejected. A value equal to `membership_total` means outlier detection ejected every host.

### Step 5: Check active health-check outcomes

```bash
curl -s "http://localhost:9901/stats?filter=health_check" \
  | grep -E 'health_check\.(attempt|success|failure|healthy)'
```

Expected output: `health_check.healthy` equals `membership_total` and `health_check.failure` is flat. Rising `health_check.failure` with `health_check.healthy: 0` confirms active health checks are failing. No output at all means the cluster has no active health check configured (an Istio sidecar normally has none), so failed health checks are not the cause.

## Causes

### Cause A: Active health checks fail for every endpoint
**Statement:** The cluster has an active health check configured and every endpoint fails it (wrong health-check path or port, or the application's health endpoint answering with a failure status), so Envoy marks all hosts unhealthy although they may still be able to serve.
**Chain:**
- root: active health check probes fail for every endpoint of the cluster
- s1: each host gets the `/failed_active_hc` health flag and `health_check.healthy` falls to 0
- s2: `membership_healthy` reaches 0; with a panic threshold of 0, or with `fail_traffic_on_panic`, the load balancer has no host to pick
- D: the router returns 503 `no healthy upstream` with flag `UH`
**Indicators:**
- root: [Step 5] `health_check.failure` is climbing while `health_check.success` is flat
- s1: [Step 2] every host's `health_status` shows `"failed_active_health_check":true`
- s2: [Step 1] `membership_healthy: 0` with `membership_total` greater than 0, and panic ruled out as Step 1 says; outlier ejection looks the same, the flag in Step 2 separates them
- D: [Symptom] response body `no healthy upstream` with flag `UH`
**Interventions:**
- **remediation** (root): make the health check and the application agree. First read what the check asks for and what an endpoint answers (an HTTP check passes only on status `200` unless `expected_statuses` lists others):

  ```bash
  curl -s "http://localhost:9901/config_dump" \
    | jq -c '.. | objects | select(.health_checks? != null) | {name, health_checks}'
  curl -s -o /dev/null -w '%{http_code}\n' "http://<endpoint-ip>:<hc-port><hc-path>"
  ```

  Then change one side: the cluster's `health_checks` (path, port, `expected_statuses`) in the configuration that the control plane or the static bootstrap delivers, or the application's health endpoint, so that the probed URL answers with an expected status. The owner of that Envoy configuration makes the change through its normal delivery path; this runbook gives no command for it because that path differs per control plane.

  **Verification:** re-run Step 5: `health_check.success` increments, and Step 1 shows `membership_healthy` rising to `membership_total`.
- **mitigation** (s1): take the `health_checks` block out of the cluster's configuration until the check is corrected, so that Envoy stops marking the hosts unhealthy. This is a configuration change given in words only: the owner of the Envoy configuration decides and makes it, and undoes it by putting the recorded block back. Record the block first with the `config_dump` command above, then confirm the effect:

  ```bash
  curl -s http://localhost:9901/clusters | grep -c '::health_flags::healthy'
  ```

  **Risk:** with no active check, endpoints that really are dead receive traffic and answer clients with errors. **Duration:** until the health-check definition is fixed. **Verification:** Step 1 shows `membership_healthy` greater than 0 and the 503s stop.

### Cause B: EDS delivers an empty (or no) endpoint set for the cluster
**Statement:** Endpoint discovery (EDS) from the control plane, such as Istiod or a custom management server, gives the cluster no endpoints: the backing Service has no ready pods, its selector matches nothing, or membership updates are failing. The cluster is empty.
**Chain:**
- root: EDS delivers a `ClusterLoadAssignment` with no endpoints, or no assignment at all
- s1: the cluster's endpoint list is empty and `membership_total` is 0
- D: the load balancer has no host and the router returns 503 `no healthy upstream` with flag `UH`
**Indicators:**
- root: [Step 3] the affected cluster is listed with endpoint count `0`, or is missing from the EDS dump
- s1: [Step 1] `membership_total: 0` for the affected cluster (with failed health checks or ejections the total stays above 0)
- D: [Symptom] response body `no healthy upstream` with flag `UH`
**Interventions:**
- **remediation** (root): restore the endpoint source so that EDS has members to advertise. On Kubernetes, read what the Service selects:

  ```bash
  kubectl get endpointslices -n <ns> -l kubernetes.io/service-name=<svc> -o wide
  kubectl get svc -n <ns> <svc> -o jsonpath='{.spec.selector}{"\n"}'
  kubectl get pods -n <ns> -l <selector> -o wide   # Ready pods must exist and carry the Service's labels
  ```

  Then correct what is wrong: the Service selector or the pod labels, the workload's replica count or readiness, or, when `update_failure` is rising, the management server's EDS stream. The owner of the workload or of the control plane makes that change.

  **Verification:** re-run Step 3: the cluster's endpoint count is positive, and Step 1 shows `membership_total` greater than 0.
- **defensive_fix** (s1): alert when a production cluster's `membership_total` is 0 or its `update_failure` rises, so that an emptied cluster is seen before clients report it. Read the current values:

  ```bash
  curl -s "http://localhost:9901/stats?filter=cluster" | grep -E 'membership_total|update_failure'
  ```

  **Verification:** the alert fires in a test where the backing workload is scaled to 0 in a non-production namespace.

### Cause C: Outlier detection ejected every endpoint
**Statement:** Outlier detection ejected every endpoint of the cluster after repeated errors (consecutive 5xx or gateway failures), and the cluster's `max_ejection_percent` was high enough to let all of them go, so no host is eligible although the endpoints still exist.
**Chain:**
- root: every endpoint trips an outlier-detection threshold and `max_ejection_percent` does not stop the ejections (the default of 10% would)
- s1: `outlier_detection.ejections_active` equals `membership_total` and hosts carry `/failed_outlier_check`
- s2: `membership_healthy` reaches 0; with a panic threshold of 0, or with `fail_traffic_on_panic`, the load balancer has no host to pick
- D: the router returns 503 `no healthy upstream` with flag `UH`
**Indicators:**
- root: [Step 4] `outlier_detection.ejections_enforced_total` and `ejections_detected_consecutive_5xx` are climbing
- s1: [Step 2] every host's `health_status` shows `"failed_outlier_check":true`
- s2: [Step 1] `membership_healthy: 0`, `membership_total` unchanged, panic ruled out as Step 1 says; failed health checks look the same
- D: [Symptom] response body `no healthy upstream` with flag `UH`
**Interventions:**
- **remediation** (root): fix the upstream errors that drive the ejections, then cap `max_ejection_percent` below 100 so that one wave of errors cannot eject the whole cluster. Read the current settings first:

  ```bash
  curl -s "http://localhost:9901/config_dump" \
    | jq -c '.. | objects | select(.outlier_detection? != null) | {name, outlier_detection}'
  ```

  ```yaml
  # Envoy cluster; in Istio the same fields are trafficPolicy.outlierDetection
  # (consecutive5xxErrors, interval, baseEjectionTime, maxEjectionPercent) of the DestinationRule
  outlier_detection:
    consecutive_5xx: 5
    interval: 10s
    base_ejection_time: 30s
    max_ejection_percent: 50
  ```

  The owner of the Envoy (or mesh) configuration applies the change through its normal delivery path.

  **Verification:** re-run Step 4: `ejections_active` stays below `membership_total`; Step 1 keeps `membership_healthy` greater than 0.
- **mitigation** (s1): take the `outlier_detection` block out of the cluster (in Istio, the `outlierDetection` block out of the DestinationRule) while the upstream errors are fixed. This is a configuration change given in words only: the owner of that configuration decides and makes it, and undoes it by putting the recorded block back. An ejected host also returns by itself when its ejection time ends (`base_ejection_time` multiplied by the number of times it was ejected in a row). Watch the effect:

  ```bash
  curl -s "http://localhost:9901/stats?filter=outlier_detection" | grep ejections_active
  ```

  **Risk:** endpoints that keep failing stay in rotation and answer clients with errors. **Duration:** until the upstream failure is resolved. **Verification:** `ejections_active: 0` and Step 1 shows `membership_healthy` greater than 0.

### Cause Z: Unidentified
**Statement:** The 503 with body `no healthy upstream` is confirmed, but the evidence matches none of the specific causes of this runbook.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a full data-plane diagnostic snapshot and escalate to the networking/service-mesh SME.

  ```bash
  ts=$(date +%s)
  for p in clusters "config_dump?include_eds" listeners server_info "stats?filter=cluster"; do
    curl -s "http://localhost:9901/${p}" > "/tmp/envoy_${ts}_$(echo "$p" | tr '/?=&' '_').json"
  done
  # Istio: also grab istioctl proxy-config
  istioctl proxy-config cluster <pod>.<ns> -o json > "/tmp/envoy_${ts}_istio_clusters.json" 2>/dev/null
  ```

  **Risk:** the commands only read, but the files hold the proxy's whole configuration. Envoy tries to redact private keys and passwords and may miss some, so keep the files private and attach them only to a ticket with restricted access. **Duration:** n/a. **Verification:** snapshot files exist and are attached to the escalation ticket.

## Prevention

- Set `outlier_detection.max_ejection_percent` below 100 (e.g. 50) so a 5xx wave cannot eject an entire cluster.
- Alert on `cluster.<name>.membership_healthy == 0 while membership_total > 0` for any production cluster.
- Alert on rising `cluster.<name>.outlier_detection.ejections_active`; `ejections_overflow` counts ejections that the cap stopped.
- Validate health-check definitions in CI: the configured HC path/port must return an expected status from a real endpoint before rollout.
- Know each cluster's panic threshold: at Envoy's default of 50% traffic goes to all hosts when too few are healthy, while a threshold of 0 or `fail_traffic_on_panic` turns an all-unhealthy cluster into `503 no healthy upstream`. Choose this per service.
- Monitor endpoint discovery via `cluster.<name>.update_failure` and `membership_total`, and the proxy's xDS connection to the control plane.

## Sources

- [Admin](https://www.envoyproxy.io/docs/envoy/latest/operations/admin) — admin interface: `/clusters`, `/stats`, `/config_dump`, `/server_info`, `/listeners`, format/filter query params, host health flags.
- [Cluster stats](https://www.envoyproxy.io/docs/envoy/latest/configuration/upstream/cluster_manager/cluster_stats) — exact stat names: `membership_healthy/total`, `health_check.*`, `outlier_detection.ejections_*`, `update_empty/failure`, `lb_healthy_panic`.
- [Access log formatting](https://www.envoyproxy.io/docs/envoy/latest/configuration/advanced/substitution_formatter) — response flags `UH` (no healthy upstream), `UF` (upstream connection failure), `UO` (upstream overflow / circuit breaking).
- [Panic threshold](https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/upstream/load_balancing/panic_threshold) — default threshold of 50%, and "503 - no healthy upstream" when the threshold is 0% and all hosts are unhealthy.
- [Outlier](https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/upstream/outlier) — outlier-detection ejection semantics (`consecutive_5xx`, `max_ejection_percent`, ejection time).
- [Istio application requirements](https://istio.io/latest/docs/ops/deployment/application-requirements/) — ports used by the sidecar, Envoy admin port `15000`.
