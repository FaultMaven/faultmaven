---
id: istio-503-upstream
title: "Istio 503 Upstream Connect Error"
domain: networking
service: istio
symptom_class:
  - service_unavailable
  - connection_refused
severity: high
scope: global
version: "2.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags:
  - istio
  - envoy
  - "503"
  - service-mesh
  - mtls
  - destination-rule
  - sidecar
  - peer-authentication
  - circuit-breaker
difficulty: intermediate
---

# Istio 503 Upstream Connect Error

## Symptom Recognition

- Clients receive HTTP `503 Service Unavailable`. A `server: istio-envoy` header shows only that the response passed through an Envoy proxy: Envoy writes its server name on responses it forwards as well as on those it generates. The response flag in the access log says whether the proxy produced the 503.
- The Envoy access log line for the failed request carries a `%RESPONSE_FLAGS%` value after the response code: `UF`, `UH`, `UO`, `NR`, `NC` or `UC`. `URX` beside one of them says only that the retry limit was reached; read the other flag. Fragments in Istio's JSON log format look like `"response_code":503,"response_flags":"UF"`.
- `response_code_details` values that go with them: `no_healthy_upstream`, `cluster_not_found`, `route_not_found`, and `upstream_reset_before_response_started{...}`, where the braces name the reset reason (connection failure, connection termination, overflow).
- The 503 burst is bounded to traffic flowing through one specific Service / DestinationRule / VirtualService combination, with the rest of the mesh healthy.
- `istioctl proxy-status` may show a workload as `STALE` in the `CDS`, `EDS`, `LDS` or `RDS` column.
- Not this runbook: a `403`. An AuthorizationPolicy denial is a 403 with `rbac_access_denied_matched_policy[...]` in the access log, and an external authorizer that cannot be reached also gives 403 unless its `statusOnError` was changed.

## Applicability

- Istio in sidecar mode on Kubernetes (`istio-proxy` Envoy container in every workload pod), installed with automatic mutual TLS on, which is the default. Ambient-mode (`ztunnel`) deployments are out of scope.
- `kubectl` configured for the affected cluster with `get`, `logs`, and `exec` on the workload namespaces and on `istio-system`.
- `istioctl` binary on the operator's host, matching the control plane minor version (`istioctl version` agrees with `istiod` deployed version).
- Read access to `PeerAuthentication`, `DestinationRule`, `VirtualService`, `AuthorizationPolicy`, `Gateway`, and `Sidecar` resources cluster-wide (or in the affected namespaces).
- For proxy config inspection: ability to `kubectl exec` into the affected pod's `istio-proxy` container, or use `istioctl proxy-config` against it.
- For mTLS investigation: ability to read the istiod logs in `istio-system` (`kubectl logs -n istio-system deploy/istiod`).

## Diagnostic Steps

### Step 1: Confirm Envoy is the responder and capture the response flag

```bash
curl -sS -o /dev/null -D - https://<host>/<path> 2>&1 | grep -iE "^(HTTP|server|x-envoy)"
# From the client-side sidecar:
kubectl logs -n <src-ns> <src-pod> -c istio-proxy --tail=200 | grep -E '"response_code":503|HTTP/[0-9.]+" 503'
# From the destination-side sidecar:
kubectl logs -n <dst-ns> <dst-pod> -c istio-proxy --tail=200 | grep -E '"response_code":503|HTTP/[0-9.]+" 503'
```

Expected output: `HTTP/2 503` (or `HTTP/1.1 503`). An `x-envoy-upstream-service-time` header means an upstream host answered, so the 503 came from the application or a proxy further on; follow it there. In the default log format the response flags stand right after the response code. Record the flag (`UF`, `UH`, `UO`, `NR`, `NC`, `UC`) and any `response_code_details` value: they select the Cause below. `URX` next to another flag means only that retries were used up. A lone `UC`, or a flag not listed, is not covered by a specific Cause here. `NR` (`route_not_found`) comes from Envoy's router with a `404`, not a 503; the 503 for a route whose cluster is missing carries `NC` (`cluster_not_found`).

### Step 2: Verify the destination sidecar is injected and ready

```bash
kubectl get pod -n <dst-ns> <dst-pod> -o jsonpath='{range .spec.containers[*]}{.name}{"\n"}{end}'
kubectl get pod -n <dst-ns> <dst-pod> -o jsonpath='{.status.containerStatuses[?(@.name=="istio-proxy")].ready}'
kubectl get ns <dst-ns> -L istio-injection,istio.io/rev
kubectl get pod -n <dst-ns> <dst-pod> -o jsonpath='{.metadata.annotations.sidecar\.istio\.io/inject}'
```

Expected output: container list contains both the application container and `istio-proxy`; the `istio-proxy` `ready` field is `true`; the namespace shows `istio-injection=enabled` (or carries an `istio.io/rev=<revision>` label for revisioned injection) and the pod-level `sidecar.istio.io/inject` label or annotation is unset or `true`. A pod with no `istio-proxy` container is outside the mesh. That alone does not produce this 503: with automatic mutual TLS the client sidecar sends plain text to a workload that has no sidecar. It matters only when a DestinationRule forces a TLS mode for the host (Step 5).

### Step 3: Check sidecar config sync with the control plane

```bash
istioctl proxy-status
istioctl proxy-status <dst-pod>.<dst-ns>
```

Expected output: every workload row shows `SYNCED` in the `CDS`, `EDS`, `LDS`, and `RDS` columns. `STALE` against the affected pod means istiod sent an update that the proxy has not acknowledged, so the proxy may lack recent clusters, routes or endpoints. `NOT SENT` is not a fault: istiod had nothing to send for that type.

### Step 4: Dump the cluster, endpoint, and route config from the client sidecar

```bash
istioctl proxy-config cluster -n <src-ns> <src-pod> --fqdn <dst-svc>.<dst-ns>.svc.cluster.local
istioctl proxy-config endpoint -n <src-ns> <src-pod> --cluster "outbound|<svc-port>||<dst-svc>.<dst-ns>.svc.cluster.local"
istioctl proxy-config route -n <src-ns> <src-pod> --name <port-or-vhost>
istioctl proxy-config listener -n <src-ns> <src-pod>
```

Expected output: the cluster command lists `outbound|<port>||<fqdn>` (and one `outbound|<port>|<subset>|<fqdn>` row per subset a DestinationRule defines); the endpoint command prints one `HEALTHY` row per ready destination pod IP. No cluster row for the host or subset the route names goes with flag `NC`; an empty endpoint list, or no row in status `HEALTHY`, goes with flag `UH`.

### Step 5: Verify PeerAuthentication and DestinationRule TLS modes align

```bash
kubectl get peerauthentication -A -o custom-columns=NS:.metadata.namespace,NAME:.metadata.name,MTLS:.spec.mtls.mode,SELECTOR:.spec.selector
kubectl get destinationrule -A -o custom-columns=NS:.metadata.namespace,NAME:.metadata.name,HOST:.spec.host,TLS:.spec.trafficPolicy.tls.mode
istioctl x describe pod -n <dst-ns> <dst-pod>
```

Expected output: every workload either inherits the mesh-wide `STRICT` / `PERMISSIVE` mode from `istio-system` or carries an explicit `PeerAuthentication`; a `DestinationRule` for an in-mesh destination shows TLS `<none>` (automatic mutual TLS decides) or `ISTIO_MUTUAL`; `SIMPLE` / `MUTUAL` are for external TLS destinations and `DISABLE` is explicit plain text. `istioctl x describe pod` prints `Effective PeerAuthentication:` with a `Workload mTLS mode:` line and lists the matching DestinationRules and VirtualServices. Two of its warnings matter here: `WARNING Pilot predicts TLS Conflict on <pod> port <port> (pod enforces mTLS, clients speak HTTP)` (printed by the releases that Istio's page describes) and `Warning: Route to subset <name> but NO DESTINATION RULE defining subsets!`.

### Step 6: Run istioctl analyze on the affected namespace

```bash
istioctl analyze -n <dst-ns>
istioctl analyze --all-namespaces 2>&1 | head -50
```

Expected output: `No validation issues found when analyzing namespace <dst-ns>`. An `Error [IST0101]` message (`ReferencedResourceNotFound`, for example `Referenced host not found: "<name>"`) against a VirtualService or Gateway names a reference to something that does not exist, which is what leaves a route without an upstream. `Info [IST0118]` (`PortNameIsNotUnderNamingConvention`) says a Service port name does not follow `<protocol>[-<suffix>]`; it is advice and does not by itself explain a 503.

### Step 7: Inspect outlier detection and connection pool state

```bash
kubectl exec -n <src-ns> <src-pod> -c istio-proxy -- pilot-agent request GET 'clusters?format=json' \
  | jq '.cluster_statuses[] | select(.name | contains("<dst-svc>")) | {name, host_statuses}'
kubectl exec -n <src-ns> <src-pod> -c istio-proxy -- pilot-agent request GET stats \
  | grep -E "<dst-svc>.*(upstream_rq_pending_overflow|upstream_cx_overflow|outlier_detection.ejections_active)"
kubectl get destinationrule -A -o custom-columns=NS:.metadata.namespace,NAME:.metadata.name,HOST:.spec.host,POOL:.spec.trafficPolicy.connectionPool,OUTLIER:.spec.trafficPolicy.outlierDetection
```

Expected output: every `host_statuses` row carries `"health_status":{"eds_health_status":"HEALTHY"}` and no `failed_outlier_check`. A non-zero and rising `upstream_rq_pending_overflow` or `upstream_cx_overflow` goes with flag `UO`; `outlier_detection.ejections_active` equal to the number of hosts goes with flag `UH`. No output from the stats command does not mean zero: a sidecar records only a minimal set of Envoy statistics by default, and these counters exist only where the pod's `proxyStatsMatcher` includes them. Then go by the flag from Step 1 and by `failed_outlier_check` in the first command. The last command shows which DestinationRule sets `connectionPool` limits or `outlierDetection` for the host: Istio's own defaults for the pool limits are 2^32-1, so a limit that can overflow exists only where a rule sets one (limits inside `subsets` or `portLevelSettings` need `-o yaml` to see).

### Step 8: Confirm the Kubernetes Service and Endpoints exist with ready pods

```bash
kubectl get svc -n <dst-ns> <dst-svc> -o wide
kubectl get endpoints -n <dst-ns> <dst-svc>
kubectl get endpointslices -n <dst-ns> -l kubernetes.io/service-name=<dst-svc>
kubectl get pod -n <dst-ns> -l <selector-from-service> -o wide
```

Expected output: Service selector matches at least one pod's labels; `kubectl get endpoints` lists at least one `<ip>:<port>` pair (not `<none>`); `EndpointSlice` rows show `ready=true` for each address. An empty `Endpoints` object (or `Endpoints: <none>`) means no pod is `Ready` for the Service, which surfaces as `UH` (`no_healthy_upstream`) at the sidecar.

### Step 9: Repeat the request from the client's application container

```bash
# The application container's traffic goes through the sidecar; needs curl in the image.
kubectl exec -n <src-ns> <src-pod> -c <app-container> -- curl -sS -o /dev/null -D - \
  http://<dst-svc>.<dst-ns>.svc.cluster.local:<svc-port>/<probe-path>
```

Expected output: the application's normal status line. A `503` without an `x-envoy-upstream-service-time` header reproduces the failure at the client sidecar; read its flag with Step 1 right after. Do not test from the `istio-proxy` container (it runs as the UID reserved for the proxy, and its own traffic is not the application's path), and do not test against a pod IP: Istio documents that a request to a pod IP of a headless service can itself fail with `503 UC` because of the `Host` header.

### Step 10: Inspect istiod control-plane logs and push status

```bash
kubectl logs -n istio-system deploy/istiod --tail=500 | grep -E "ACK ERROR|Push debounce|XDS: Pushing|<src-pod>"
istioctl x internal-debug syncz <src-pod>.<src-ns>
```

Expected output: the istiod log shows `Push debounce stable[N]` and `XDS: Pushing` lines and no `ACK ERROR` line for the affected workload. A line `ADS:<type>: ACK ERROR <proxy-id> ...` means that proxy rejected the configuration istiod sent, with the reason at the end of the line. `deploy/istiod` reads one replica only; repeat per istiod pod when there are several.

## Causes

### Cause A: DestinationRule sends plain text to a destination that requires mutual TLS

**Statement:** A DestinationRule for the destination host makes client sidecars send plain text (`tls.mode: DISABLE`, or no TLS mode where automatic mutual TLS is off) while the destination requires mutual TLS (PeerAuthentication `STRICT`), so the server sidecar refuses it and the client sidecar answers 503.

**Chain:**
- root: A DestinationRule for the host turns mutual TLS off on the client side while the destination's PeerAuthentication is `STRICT`.
- s1: The client sidecar sends plain HTTP to the destination's inbound listener, which expects encrypted requests.
- s2: The connection to the upstream fails and the client sidecar records flag `UF`.
- D: Client receives 503 from the client sidecar (points at Symptom Recognition).

**Indicators:**
- root: [Step 5] the DestinationRule list shows a rule for the destination host with TLS `DISABLE`, and the destination's effective PeerAuthentication is `STRICT`
- root: [Symptom] the 503s began right after a DestinationRule for the host was applied
- s1: [Step 5] `istioctl x describe pod` prints `WARNING Pilot predicts TLS Conflict on <pod> port <port> (pod enforces mTLS, clients speak HTTP)`
- s2: [Step 1] client sidecar access log shows the 503 with flag `UF`

**Interventions:**
- **remediation** (root): set the rule's TLS mode to `ISTIO_MUTUAL`. Find the rule in the Step 5 list and read it first:

  ```bash
  kubectl get destinationrule <dr-name> -n <dr-ns> -o yaml
  kubectl patch destinationrule <dr-name> -n <dr-ns> --type merge \
    -p '{"spec":{"trafficPolicy":{"tls":{"mode":"ISTIO_MUTUAL"}}}}'
  ```

  The merge patch changes only `spec.trafficPolicy.tls.mode` of the named rule, for every client of that host, and keeps its other settings. A subset or `portLevelSettings` entry with its own `tls` block is corrected in the rule's source. Undo: patch the mode back to the value the `get` printed. A rule that comes from Git or Helm is changed there. The owner of the service's mesh configuration decides.

  **Verification:** no new 503 with flag `UF` in `kubectl logs -n <src-ns> <src-pod> -c istio-proxy --tail=100` over 10 minutes of traffic.
- **mitigation** (root): in `PERMISSIVE` mode the destination's sidecar accepts both plain text and mutual TLS. That is a change of who may connect, given in words only: the workload would accept unauthenticated plain text from any client that reaches it. The owner of the mesh security policy decides, makes it, and sets `STRICT` again afterwards. This runbook gives no command that changes a PeerAuthentication. Read the policies in force:

  ```bash
  kubectl get peerauthentication -A
  ```

  **Risk:** mutual TLS is no longer enforced for the workload while the mode is `PERMISSIVE`. **Duration:** until the DestinationRule is corrected. **Verification:** new requests return 2xx and no fresh `UF` lines appear in the client sidecar log.

### Cause B: No healthy upstream — Service has zero ready Endpoints

**Statement:** The destination Kubernetes Service has no ready pods behind it, so istiod gives client sidecars an empty endpoint list for its cluster and Envoy answers 503 with flag `UH` and `no_healthy_upstream`.

**Chain:**
- root: Every backing pod is Terminating, failing its readinessProbe, evicted, or unmatched by the Service selector, so the EndpointSlice has no ready addresses.
- s1: istiod's endpoint discovery mirrors the empty ready set and the client sidecars' cluster for the Service has no endpoints.
- s2: Envoy has no healthy host to load-balance to and rejects requests with `no_healthy_upstream`.
- D: Client receives 503 / `UH` from the client sidecar (points at Symptom Recognition).

**Indicators:**
- root: [Step 8] `kubectl get endpoints -n <dst-ns> <dst-svc>` shows `<none>`
- s1: [Step 4] `istioctl proxy-config endpoint` returns no row for the affected cluster
- s2: [Step 1] client sidecar access log shows flag `UH` with `response_code_details` `no_healthy_upstream`

**Interventions:**
- **remediation** (root): find why no pod is Ready and fix that (readinessProbe path, a dependency, the image, or Service selector and pod labels that do not match).

  ```bash
  kubectl get svc -n <dst-ns> <dst-svc> -o jsonpath='{.spec.selector}{"\n"}'
  kubectl get pod -n <dst-ns> -l <selector-from-service> -o wide
  kubectl describe pod -n <dst-ns> <dst-pod> | sed -n '/Events:/,$p'
  kubectl logs -n <dst-ns> <dst-pod> -c <app-container> --tail=200
  ```

  The fix itself is a change to the workload's manifest (or to the Service selector) and is made by the service owner through the normal deployment path; these commands only read.

  **Verification:** `kubectl get endpoints -n <dst-ns> <dst-svc>` lists at least one `<ip>:<port>` pair; Step 4 prints rows with status `HEALTHY`; the access log shows no new `UH` flags over 10 minutes.
- **mitigation** (root): when pods fail for lack of capacity and not for a defect every replica shares, add one replica. Read the current count first; it is also the undo value:

  ```bash
  kubectl get deployment/<dst-deploy> -n <dst-ns> -o jsonpath='{.spec.replicas}{"\n"}'
  kubectl scale deployment/<dst-deploy> -n <dst-ns> --replicas=<current-plus-one>
  kubectl get pod -n <dst-ns> -l <selector-from-service>
  ```

  The command changes the replica count of the named Deployment only. Where a HorizontalPodAutoscaler manages it, the autoscaler sets the count again; change its minimum instead. The service owner decides. Undo: scale back to the count read first.

  **Risk:** a new replica of a workload that crashes for a shared reason fails the same way and uses capacity. **Duration:** Minutes, until at least one pod becomes Ready. **Verification:** `kubectl get endpoints` lists at least one address and 503 / `UH` stops appearing.

### Cause C: VirtualService routes to a subset or destination that is not defined (`NC`, `NR`)

**Statement:** A VirtualService for the destination routes to a subset that no DestinationRule defines yet (or to a host the mesh does not know), so the configuration istiod generates points at an upstream pool that does not exist and the client sidecar answers 503 with flag `NC` or `NR`.

**Chain:**
- root: A VirtualService names a subset before, or without, the DestinationRule that defines it; or the rule was removed while a route still uses the subset.
- s1: istiod generates Envoy configuration whose route refers to a non-existent upstream pool.
- s2: The client sidecar finds no cluster for the selected route and rejects the request with `cluster_not_found`.
- D: Client receives 503 / `NC` (Istio's troubleshooting page names `NR` for a missing route) from the client sidecar (points at Symptom Recognition).

**Indicators:**
- root: [Step 6] `istioctl analyze` reports `Error [IST0101]` against the VirtualService that routes to the destination (undefined subset: `Referenced host+subset in destinationrule not found`)
- root: [Step 5] `istioctl x describe pod` prints `Warning: Route to subset <name> but NO DESTINATION RULE defining subsets!`
- s1: [Step 4] `istioctl proxy-config cluster` lists no `outbound|<port>|<subset>|<fqdn>` row for the subset the route names
- s2: [Step 1] client sidecar access log shows flag `NC` or `NR` with `response_code_details` `cluster_not_found` or `route_not_found`

**Interventions:**
- **remediation** (root): make the route and the subsets agree. Read both objects:

  ```bash
  istioctl x describe svc <dst-svc> -n <dst-ns>
  kubectl get destinationrule -A -o custom-columns='NS:.metadata.namespace,NAME:.metadata.name,HOST:.spec.host,SUBSETS:.spec.subsets[*].name'
  kubectl get virtualservice <vs-name> -n <vs-ns> -o yaml
  ```

  Then either add the missing subset to the DestinationRule for the host, or correct the subset, host or port that the VirtualService names. Order matters: add a subset to the DestinationRule first, wait a few seconds for it to reach the sidecars, then let the VirtualService use it; when removing a subset, take it out of the VirtualService first. Make the change in the objects' source and apply the complete object: a partial manifest, or a merge patch of `subsets` or `http`, replaces the whole list. The owner of the service's routing configuration makes the change; this runbook gives no command for it.

  **Verification:** Step 4 lists the `outbound|<port>|<subset>|<fqdn>` cluster; `istioctl analyze -n <dst-ns>` reports no `IST0101`; no new `NC` / `NR` lines in the client sidecar log.
- **defensive_fix** (root): run `istioctl analyze` on the manifests before they are applied, and apply DestinationRules before the VirtualServices that use them.

  ```bash
  istioctl analyze -n <dst-ns>
  ```

  **Verification:** the pipeline stops a change whose VirtualService names an undefined subset or host.

### Cause D: Connection-pool overflow / circuit breaking (`UO`)

**Statement:** A DestinationRule for the destination sets `connectionPool` limits below the concurrency its clients produce, so the client sidecar's circuit breaker rejects the excess requests with 503 and flag `UO` (upstream overflow) while the destination pods are healthy.

**Chain:**
- root: A DestinationRule sets `connectionPool` limits (`tcp.maxConnections`, `http.http1MaxPendingRequests`, `http.http2MaxRequests`) below peak concurrency; without a rule each limit is 2^32-1.
- s1: Concurrent connections or requests from a client sidecar to the destination pass a configured limit.
- s2: Envoy increments `upstream_cx_overflow` or `upstream_rq_pending_overflow` and rejects the request before it reaches the upstream.
- D: Client receives 503 / `UO` from the client sidecar (points at Symptom Recognition).

**Indicators:**
- root: [Step 7] the DestinationRule list shows `connectionPool` limits on a rule for the destination host
- s2: [Step 1] client sidecar access log shows the 503 with flag `UO`
- s2: [Step 7] `upstream_rq_pending_overflow` or `upstream_cx_overflow` for the destination's cluster is non-zero and rising

**Interventions:**
- **remediation** (root): raise the limits that overflow to values sized from measured peak concurrency, after confirming the destination can take the load. Read the current values first; they are also the undo:

  ```bash
  kubectl get destinationrule <dr-name> -n <dr-ns> -o jsonpath='{.spec.trafficPolicy.connectionPool}{"\n"}'
  kubectl patch destinationrule <dr-name> -n <dr-ns> --type merge -p '
  {"spec":{"trafficPolicy":{"connectionPool":{
    "tcp":{"maxConnections":<new-max-connections>},
    "http":{"http1MaxPendingRequests":<new-max-pending>,"http2MaxRequests":<new-max-requests>}
  }}}}'
  ```

  The merge patch changes only the named fields of the named rule and keeps its TLS mode, subsets and other settings; it takes effect for every client of that host. Leave out a field that should stay as it is. Limits inside `subsets` or `portLevelSettings` are separate and are changed in the rule's source. Undo: patch the values read first back in. If the rule comes from Git or a Helm release, change it there, or the patch may be reverted. The service owner decides.

  **Risk:** higher limits move the pressure to the destination; a burst that the breaker used to shed can overload its threads or its own dependencies.

  **Verification:** `kubectl exec -n <src-ns> <src-pod> -c istio-proxy -- pilot-agent request GET stats | grep -E "<dst-svc>.*(upstream_rq_pending_overflow|upstream_cx_overflow)"` shows counters that no longer rise (where it prints nothing, see Step 7, go by the log alone); no 503 / `UO` in the client sidecar log over 15 minutes of steady traffic.

### Cause E: Outlier detection ejected every endpoint, emptying the pool (`UH`)

**Statement:** Outlier detection configured in a DestinationRule ejected every host of the destination after consecutive errors, which a `maxEjectionPercent` raised to 100 allows, so the client sidecar has no host left and answers 503 with flag `UH` although the pods are Running and Ready.

**Chain:**
- root: A DestinationRule sets `outlierDetection` with `maxEjectionPercent` at or near 100; the default of 10% would keep most of the pool in service.
- s1: An upstream incident produces `consecutive5xxErrors` or `consecutiveGatewayErrors` on every host.
- s2: Every host is ejected for `baseEjectionTime` multiplied by the number of times it was ejected; with `minHealthPercent` at its default of 0% the proxy does not fall back to all hosts.
- D: Client receives 503 / `UH` from the client sidecar although the Service still lists ready endpoints (points at Symptom Recognition).

**Indicators:**
- root: [Step 7] the DestinationRule list shows `outlierDetection` with a high `maxEjectionPercent` on a rule for the destination host
- root: [Step 8] `kubectl get endpoints` still lists ready addresses for the Service
- s2: [Step 7] `outlier_detection.ejections_active` equals the number of hosts and the hosts show `failed_outlier_check`
- D: [Step 1] client sidecar access log shows the 503 with flag `UH`

**Interventions:**
- **remediation** (root): fix the upstream errors that trip the detector, and cap `maxEjectionPercent` so that a wave of errors cannot empty the pool. Read the current block first; it is also the undo:

  ```bash
  kubectl get destinationrule <dr-name> -n <dr-ns> -o jsonpath='{.spec.trafficPolicy.outlierDetection}{"\n"}'
  kubectl patch destinationrule <dr-name> -n <dr-ns> --type merge \
    -p '{"spec":{"trafficPolicy":{"outlierDetection":{"maxEjectionPercent":50}}}}'
  ```

  The merge patch changes only `maxEjectionPercent` of the named rule and keeps every other setting; it takes effect for every client of that host. An `outlierDetection` block inside `subsets` or `portLevelSettings` is separate and is changed in the rule's source. Undo: patch the value read first back in. If the rule comes from Git or a Helm release, change it there, or the patch may be reverted. The service owner decides.

  **Risk:** with a lower cap a host that really is failing can stay in rotation and return errors to some callers.

  **Verification:** `kubectl exec -n <src-ns> <src-pod> -c istio-proxy -- pilot-agent request GET stats | grep "<dst-svc>.*outlier_detection.ejections_active"` stays below the number of hosts (where it prints nothing, see Step 7, read `failed_outlier_check` with Step 7's first command); no new `UH` lines in the client sidecar log.

### Cause F: Client sidecar configuration is stale (503 from one proxy only)

**Statement:** One client sidecar has not acknowledged the latest configuration from istiod and shows `STALE` in `istioctl proxy-status`, so it still routes with an old cluster and route table and can answer 503 for destinations created or changed recently, while other proxies reach them.

**Chain:**
- root: A networking problem between the proxy and istiod, an overloaded istiod, or a configuration the proxy rejects keeps the update from being acknowledged.
- s1: The proxy's `CDS`, `EDS`, `LDS` or `RDS` column stays `STALE`.
- s2: Requests from that pod to a recently created or changed destination can find no cluster (`NC`), though the objects are correct.
- D: Client receives 503 from that one client sidecar (points at Symptom Recognition).

**Indicators:**
- root: [Step 10] the istiod log has `ACK ERROR` lines for the client proxy, or no recent `XDS: Pushing` lines at all
- s1: [Step 3] `istioctl proxy-status` shows `STALE` against the client pod (`NOT SENT` alone is not a fault)
- s2: [Step 1] only this pod's sidecar logs the 503 for the destination while other client pods reach it, and [Step 6] `istioctl analyze` reports no missing reference

**Interventions:**
- **remediation** (root): find what keeps the proxy from acknowledging. These commands only read:

  ```bash
  istioctl proxy-status <src-pod>.<src-ns>
  kubectl get pods -n istio-system -l app=istiod -o wide
  kubectl top pod -n istio-system -l app=istiod
  kubectl logs -n istio-system deploy/istiod --tail=500 | grep -E "ACK ERROR|Push debounce|<src-pod>"
  ```

  `istioctl proxy-status <pod>.<ns>` prints the difference between what Envoy has loaded and what istiod would send. An `ACK ERROR` line gives the reason the proxy rejected a configuration; correct the object it names. For an istiod short of CPU or memory, or unreachable from the pod's node, the owner of the mesh control plane adds capacity or restores the network path. This runbook gives no command that scales istiod.

  **Verification:** `istioctl proxy-status` reports `SYNCED` for the pod; its access log shows no new 503 for the destination.
- **mitigation** (s1): replace the client pod so that its new sidecar opens a fresh connection to istiod. Given in words only: the owner of the client workload restarts it through its normal rollout, which cuts that pod's in-flight requests and discards whatever the pod keeps on its own filesystem. This runbook gives no command that deletes a pod. Confirm first that a controller owns the pod and will replace it:

  ```bash
  kubectl get pod -n <src-ns> <src-pod> -o jsonpath='{.metadata.ownerReferences[*].kind}{"\n"}'
  ```

  **Risk:** with an overloaded istiod the new connection adds load and the replacement can be stale as well. **Duration:** Minutes. **Verification:** the replacement pod reports `SYNCED` and the 503s stop for that workload.

### Cause Z: Unidentified

**Statement:** Diagnostic steps confirmed a 503 produced by an Envoy sidecar, but the evidence gathered matches none of the specific causes of this runbook.

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): capture a diagnostic snapshot and escalate to the mesh owner / SME.

  ```bash
  istioctl proxy-config log <src-pod> -n <src-ns> --level http:debug,router:debug,connection:debug
  # reproduce the failing request once, then:
  kubectl logs -n <src-ns> <src-pod> -c istio-proxy --tail=2000 > /tmp/istio-proxy.log
  istioctl proxy-config all <src-pod> -n <src-ns> -o json > /tmp/istio-proxy-config.json
  kubectl logs -n istio-system deploy/istiod --tail=2000 > /tmp/istiod.log
  istioctl proxy-config log <src-pod> -n <src-ns> --reset
  ```

  **Risk:** the first command changes the log level of that one running proxy until the last command resets it to the default (`warning`); at `debug` a busy proxy writes a large volume of log lines. The dump holds the proxy's whole configuration: keep the files private and attach them only to a ticket with restricted access. **Duration:** Minutes; run the reset as soon as the capture is complete. **Verification:** `istioctl proxy-config log <src-pod> -n <src-ns>` shows the loggers back at `warning`, and the files are attached to an incident ticket with an owner.

## Prevention

- Enforce `PeerAuthentication` `STRICT` only after every client of the workload has a sidecar: a client without one cannot comply and its requests fail.
- For in-mesh destinations leave `trafficPolicy.tls` unset (automatic mutual TLS decides) or set `ISTIO_MUTUAL`; treat `DISABLE` as exceptional and review it.
- Apply a DestinationRule that defines subsets before the VirtualService that uses them, and remove the VirtualService's references before removing a subset.
- Name Service ports `<protocol>[-<suffix>]`, and run `istioctl analyze` in CI so that references to missing hosts or gateways (`IST0101`) stop a change.
- Set `connectionPool` limits only from measured peak concurrency (without a rule each limit is 2^32-1), and alert on `istio_requests_total` with `response_code="503"` and `response_flags="UO"`.
- Keep `outlierDetection.maxEjectionPercent` well below 100 (the default is 10%) so that a wave of errors cannot eject the whole pool.
- Alert per destination service on the rate of `istio_requests_total{response_code="503"}`, grouped by `response_flags`, so that the flag is known when the page arrives.
- Run more than one istiod replica, and watch `istioctl proxy-status` for proxies that stay `STALE`.
- Consider `holdApplicationUntilProxyStarts` (`meshConfig.defaultConfig`), which delays application startup until the pod's proxy is ready to accept traffic.

## Sources

- [Istio — Common Problems: Network Issues](https://istio.io/latest/docs/ops/common-problems/network-issues/) — response flags `NR`, `UO`, `UF`; 503 errors after setting a destination rule (TLS conflict); 503 `UC` on a pod-IP request to a headless service.
- [Istio — Debugging Envoy and Istiod](https://istio.io/latest/docs/ops/diagnostic-tools/proxy-cmd/) — `istioctl proxy-status` (`SYNCED`, `NOT SENT`, `STALE`), `istioctl proxy-config` for clusters, endpoints, listeners and routes.
- [Istio — Understand your Mesh with Istioctl Describe](https://istio.io/latest/docs/ops/diagnostic-tools/istioctl-describe/) — TLS conflict and undefined-subset warnings.
- [Istio — Diagnose your Configuration with Istioctl Analyze](https://istio.io/latest/docs/ops/diagnostic-tools/istioctl-analyze/) — `IST0101` and other analysis messages.
- [Istio — Traffic Management Best Practices](https://istio.io/latest/docs/ops/best-practices/traffic-management/) — 503 errors while reconfiguring routes: subsets must exist before a VirtualService uses them.
- [Istio — Authentication Policy](https://istio.io/latest/docs/tasks/security/authentication/authn-policy/) — automatic mutual TLS: plain text to workloads without sidecars.
- [Istio — Mutual TLS Migration](https://istio.io/latest/docs/tasks/security/authentication/mtls-migration/) — `PERMISSIVE` and `STRICT`; a client without a sidecar fails against a `STRICT` workload.
- [Istio — DestinationRule Reference](https://istio.io/latest/docs/reference/config/networking/destination-rule/) — TLS modes, `connectionPool` fields and their defaults, `outlierDetection` fields and their defaults.
- [Istio — Circuit Breaking Task](https://istio.io/latest/docs/tasks/traffic-management/circuit-breaking/) — `pilot-agent request GET stats` and `upstream_rq_pending_overflow`.
- [Istio — Standard Metrics](https://istio.io/latest/docs/reference/config/metrics/) — `istio_requests_total` with `response_code` and `response_flags`.
- [Envoy — Access log formatting / Response Flags](https://www.envoyproxy.io/docs/envoy/latest/configuration/advanced/substitution_formatter) — definitions of `UH`, `UF`, `UO`, `NR`, `NC`, `UC`, `URX`.
- [Envoy — Response Code Details](https://www.envoyproxy.io/docs/envoy/latest/configuration/http/http_conn_man/response_code_details) — `no_healthy_upstream`, `cluster_not_found`, `route_not_found`, `upstream_reset_before_response_started{details}`.
