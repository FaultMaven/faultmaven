---
id: "traefik-routing-failure"
title: "Traefik returns 404, 502 or 503 — router rule, Service, entrypoint and backend failures"
domain: networking
service: traefik
symptom_class: [service_unavailable]
severity: high
scope: global
version: "1.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [404-not-found, 502-bad-gateway, ingressroute, router-priority, no-available-server]
difficulty: intermediate
---

## Symptom Recognition

- Clients receive `404 page not found` (plain text body) for a hostname/path that should be routed.
- Clients receive `502 Bad Gateway` from Traefik: a router matched, and an error happened while contacting the backend.
- Clients receive `503 Service Unavailable` with the body `no available server`: a router matched, and its service has no server ready.
- Traefik access log shows `"DownstreamStatus":404` with no `"RouterName"` and `"ServiceName"` (no matching router).
- Traefik access log shows `"DownstreamStatus":502` with `"RouterName"`, `"ServiceName"` and `"ServiceAddr"` populated.
- Traefik's log (level ERROR) has, for an IngressRoute, `kubernetes service not found: <ns>/<name>`, `service port not found: <port>` or `no servers found for <ns>/<name>`; for a router, `error while parsing rule ...`, `EntryPoint doesn't exist` or `No valid entryPoint for this router`. `field not found, node: <key>` means an unknown key in the static or dynamic configuration.
- Traefik dashboard / `/api/http/routers` shows a router with `"status":"warning"` or `"status":"disabled"` and an `error` list.
- `/api/http/services/<name>` reports `loadBalancer.servers` empty, or (only where a health check is configured) `serverStatus` entries with `DOWN`.

## Applicability

- **Versions:** Traefik v3. The log strings, API fields and status codes here were read in the sources and documentation of v3.4.0 only; on another v3 release a string may differ, so match on its key words. Router rule examples use v3 rule syntax (backticks, `&&`).
- **Providers:** Steps 1–5 and Causes A and D hold for any provider. Step 6 and Causes B, C and E describe the Kubernetes CRD provider (IngressRoute) only; this runbook does not cover how the Docker and file providers treat a missing or empty service.
- **Access required:** shell/exec on the Traefik pod or host; `kubectl get/describe` on IngressRoute, Service, EndpointSlice; read access to the Traefik API/dashboard (the `traefik` entrypoint, port 8080, when `api.insecure=true`, otherwise via an authenticated route). In Kubernetes, reach it from your workstation with `kubectl port-forward -n <traefik-ns> deploy/<traefik-deployment> 8080:8080`; the `localhost:8080` in the steps below is that forward. Traefik writes its log and its access log to standard output unless `log.filePath` / `accesslog.filePath` are set, so in Kubernetes read both with `kubectl logs`.
- **Tools:** `curl`, `jq`, `kubectl`, access to Traefik access log and application log.

## Diagnostic Steps

### Step 1: Confirm whether a router matched the request

Replay the failing request and inspect the access log line. With JSON access logs enabled (`accessLog.format=json`):

```bash
curl -sv -H 'Host: example.com' http://<traefik-ip>/api/foo
# then read the access log line of that request (the file is wherever accesslog.filePath points; by default the access log goes to standard output)
grep '"RequestPath":"/api/foo"' /var/log/traefik/access.log | tail -n 1 | jq '{DownstreamStatus, OriginStatus, RouterName, ServiceName, ServiceAddr, RequestHost, RequestPath}'
```

Expected output: a JSON object. A populated `RouterName` means a router matched; an empty/absent `RouterName` with `"DownstreamStatus":404` means no router matched.

### Step 2: List routers and their status from the Traefik API

```bash
curl -s 'http://localhost:8080/api/http/routers?per_page=10000' | jq '.[] | {name, rule, priority, status, error, entryPoints, using, service}'
```

Expected output: an array of routers. Each healthy router shows `"status":"enabled"`. A router with `"status":"disabled"` is not serving (its rule did not parse, its service could not be built, or none of its entrypoints exists); `"status":"warning"` means it serves but something is wrong (for example one of several entrypoints does not exist). `error` lists the reasons and `using` the entrypoints it is really mounted on. A route of an IngressRoute that the Kubernetes provider skipped does not appear here at all. The API returns at most 100 entries per page; `per_page=10000` in the commands here asks for all of them, so that a router not listed is a router that does not exist.

### Step 3: Check whether the expected hostname/path is covered by any rule

```bash
curl -s 'http://localhost:8080/api/http/routers?per_page=10000' \
  | jq -r '.[] | "\(.priority)\t\(.status)\t\(.rule)\t-> \(.service)"' | sort -rn
```

Expected output: routers sorted by priority (highest first). Confirm exactly one rule matches the failing Host/Path; multiple equal-priority overlapping rules indicate a precedence conflict.

### Step 4: Inspect the target service and its backend servers

```bash
curl -s 'http://localhost:8080/api/http/services/<service-from-step-2>' \
  | jq '{status, error, loadBalancer: .loadBalancer.servers, serverStatus}'
```

Use the `service` value Step 2 printed for the router, with its provider suffix appended: for an IngressRoute it is a generated name of the form `<namespace>-<ingressroute-name>-<hash>@kubernetescrd`, not the Kubernetes Service's name.

Expected output: `loadBalancer.servers` lists backend URLs (for Kubernetes, pod IP and target port) and `serverStatus` maps each URL to `UP` or `DOWN`. Traefik marks every server `UP` when it builds the service; only a configured health check turns one `DOWN`. Empty `servers` or all-`DOWN` `serverStatus` explains a 503, not a 502.

### Step 5: Verify the entrypoint that received the request exists and is bound

```bash
curl -s http://localhost:8080/api/entrypoints | jq '.[] | {name, address}'
```

Expected output: a list of entrypoints (e.g. `web` on `:80`, `websecure` on `:443`). The entrypoint named on the failing router (Step 2 `entryPoints`) must appear here.

### Step 6: (Kubernetes) Inspect the IngressRoute and its backing Service/EndpointSlice

```bash
kubectl get ingressroute <name> -n <ns> -o jsonpath='{.spec.entryPoints}{"\n"}{range .spec.routes[*]}{.match}{" -> "}{range .services[*]}{.name}{":"}{.port}{" "}{end}{"\n"}{end}'
kubectl get endpointslices -n <ns> -l kubernetes.io/service-name=<service-name>
kubectl get service <service-name> -n <ns> -o jsonpath='{range .spec.ports[*]}{.name}{" "}{.port}{" -> "}{.targetPort}{"\n"}{end}'
kubectl logs -n <traefik-ns> deploy/<traefik-deployment> --tail=2000 | grep -F '<name>'
```

Expected output: the first command prints the entrypoints and one line per route, in order, with its Service name and port; the EndpointSlice lists ready backend IPs; the IngressRoute's `port` is one of the Service's ports (by number or by name). Traefik records nothing on the IngressRoute object itself: when it skips a route, the reason is an ERROR line in Traefik's own log that carries the IngressRoute's name and namespace: `kubernetes service not found: <ns>/<service>`, `service port not found: <port>`, or `no servers found for <ns>/<service>`.

## Causes

### Cause A: Router rule does not match the request (or has invalid v3 syntax)
**Statement:** The router `rule` does not match the incoming Host/Path — either the rule expression is wrong/too narrow, or it uses invalid v3 syntax (single quotes instead of backticks, deprecated v2 operators) and the router fails to build, leaving the request with no matching router.
**Chain:**
- root: router rule mismatch or invalid v3 rule syntax
- s1: no router is mounted for the requested Host/Path
- D: Traefik returns 404 page not found
**Indicators:**
- root: [Step 3] no rule in the priority-sorted list matches the failing Host/Path, or the intended rule uses single quotes / v2 operators. A route that the Kubernetes provider skipped is missing from this list too: when Traefik's log (Step 6) has `kubernetes service not found`, `service port not found` or `no servers found` for the IngressRoute, the rule is not at fault (the Service, its port or its endpoints are)
- s1: [Step 1] access log line has empty `RouterName` with `"DownstreamStatus":404`
- root: [Step 2] when the rule failed to parse, the router's `status` is `disabled` and its `error` starts with `error while parsing rule` or `error while adding rule`
**Interventions:**
- **remediation** (root): Fix the rule to use v3 syntax with backticks and matchers that cover the request, e.g.:

  ```yaml
  routes:
    - kind: Rule
      match: Host(`example.com`) && PathPrefix(`/api`)
      services:
        - name: my-service
          port: 80
  ```

  **Verification:** Re-run Step 3 and confirm the rule appears with `status: enabled` and matches the failing Host/Path; re-run Step 1 and confirm `RouterName` is now populated.

### Cause B: Backend Service has no ready endpoints, so the route is not served
**Statement:** The Kubernetes Service behind the route has no serving endpoints (Deployment scaled to zero, or every pod failing readiness), so Traefik has no server for it: by default the Kubernetes CRD provider skips the route, and requests match no router.
**Chain:**
- root: the backend Service has no serving endpoints in its EndpointSlices
- s1: the provider logs `no servers found for <ns>/<service>` and does not create the router for that route
- D: Traefik returns 404 page not found (503 `no available server` where `allowEmptyServices` is on)
**Indicators:**
- root: [Step 6] the EndpointSlices of the Service list no ready address, while the Service and the port the IngressRoute names both exist
- s1: [Step 6] Traefik's log has `no servers found for <ns>/<service>` for this IngressRoute
- s1: [Step 2] the route's router is absent from `/api/http/routers`; with `providers.kubernetesCRD.allowEmptyServices=true` it is present and [Step 4] shows empty `loadBalancer.servers`
**Interventions:**
- **remediation** (root): Restore ready endpoints. First see why there are none; these commands only read:

  ```bash
  kubectl get deployment <deploy> -n <ns> -o jsonpath='{.spec.replicas}{" wanted, "}{.status.readyReplicas}{" ready\n"}'
  kubectl get hpa -n <ns>
  kubectl get pods -n <ns> -l <selector>
  ```

  If pods exist but are not Ready, fix what fails their readiness probe (`kubectl describe pod`); scaling does not help. Only if the wanted count is 0, and after asking who set it, scale up:

  ```bash
  kubectl scale deployment/<deploy> -n <ns> --replicas=<n>
  kubectl rollout status deployment/<deploy> -n <ns>
  ```

  **Risk:** starts a workload someone may have stopped on purpose; its owner decides. **Undo:** the same command with the count read before. **Verification:** Step 6 lists ready IPs and Step 2 shows the router with `status: enabled`.
- **mitigation** (s1): Temporarily point the route at a maintenance backend. `maintenance-svc` must exist in the same namespace, have ready pods and expose the port the route names. Read the routes first (first command of Step 6); note the failing route's index and current Service name: `0/services/0` means the first route's first service.

  ```bash
  kubectl patch ingressroute <name> -n <ns> --type=json \
    -p='[{"op":"test","path":"/spec/routes/0/services/0/name","value":"<current-service>"},{"op":"replace","path":"/spec/routes/0/services/0/name","value":"maintenance-svc"}]'
  ```

  The `test` operation fails the whole patch, changing nothing, if that position does not hold the Service you read. **Risk:** all traffic of that route goes to the maintenance page, also after the backend is back; the route's owner decides. **Undo:** the same patch with the two names exchanged. **Duration:** until endpoints recover. **Verification:** `curl -H 'Host: example.com' http://<traefik-ip>/` returns the maintenance page, not 404.

### Cause C: IngressRoute names a Service or port that does not exist
**Statement:** The IngressRoute's `services` entry names a Kubernetes Service that does not exist in its namespace, or a `port` that the Service does not expose, so the Kubernetes CRD provider logs an error and skips the route; requests then match no router.
**Chain:**
- root: the IngressRoute's Service `name` or `port` matches no existing Service port
- s1: the provider logs the error and does not create the router for that route
- D: Traefik returns 404 page not found
**Indicators:**
- root: [Step 6] the Service named by the route does not exist in the IngressRoute's namespace, or the route's `port` is neither a port number nor a port name of that Service
- s1: [Step 6] Traefik's log has `kubernetes service not found: <ns>/<service>` or `service port not found: <port>` for this IngressRoute
- s1: [Step 2] the route's router is absent from `/api/http/routers`
**Interventions:**
- **remediation** (root): Correct the `name` or `port` of the route's `services` entry so that it names a port the Service exposes (the Service's `port`, not the pod's `targetPort`). The durable fix is in the manifest the IngressRoute is applied from. To change the live object, read it first: the first two commands print the Service's ports and the IngressRoute's routes in order; note the index of the failing route and the port it has now (in the patch a port given by name goes in double quotes, a number without). `0/services/0` below means the first route's first service.

  ```bash
  kubectl get service <service-name> -n <ns> -o jsonpath='{range .spec.ports[*]}{.name}{" "}{.port}{" -> "}{.targetPort}{"\n"}{end}'
  kubectl get ingressroute <name> -n <ns> -o jsonpath='{range .spec.routes[*]}{.match}{" -> "}{range .services[*]}{.name}{":"}{.port}{" "}{end}{"\n"}{end}'
  kubectl patch ingressroute <name> -n <ns> --type=json \
    -p='[{"op":"test","path":"/spec/routes/0/services/0/port","value":<current-port>},{"op":"replace","path":"/spec/routes/0/services/0/port","value":<service-port>}]'
  ```

  The `test` operation makes the whole patch fail, changing nothing, if that position does not hold the port you read. **Risk:** the route starts sending live traffic to the port you name; a wrong one gives errors on that route. The route's owner decides, and a GitOps sync reverts a live edit. **Undo:** the same patch with the two port values exchanged. **Verification:** Re-run Step 2 and confirm the router is present with `status: enabled`; re-run Step 4 and confirm non-empty `loadBalancer.servers`; replay the request and confirm it reaches the backend.

### Cause D: Router bound to an undefined or wrong entrypoint
**Statement:** The router's `entryPoints` list names an entrypoint that is not defined in the static configuration (or names the wrong one), so the router never mounts on the entrypoint that actually receives the client's traffic.
**Chain:**
- root: router `entryPoints` references an entrypoint not bound by the static config
- s1: the router is not mounted on the entrypoint serving the request
- D: Traefik returns 404 page not found on that entrypoint
**Indicators:**
- root: [Step 5] the entrypoint named in the router's `entryPoints` is absent from `/api/entrypoints`
- s1: [Step 2] the router's `entryPoints` do not include the one the client connects to; for a name that does not exist, `error` holds `entryPoint "<name>" doesn't exist` (`status: warning`), and `no valid entryPoint for this router` (`status: disabled`) when none of them exists
- s1: [Step 1] access log shows empty `RouterName` with `"DownstreamStatus":404` on the served entrypoint
**Interventions:**
- **remediation** (root): Point the IngressRoute `entryPoints` at an entrypoint that exists in the static config (verify names with Step 5).

  ```yaml
  spec:
    entryPoints:
      - web
      - websecure
  ```

  **Verification:** Re-run Step 5 to confirm the entrypoint exists, then re-run Step 2 and confirm the router's `entryPoints` includes the served entrypoint and `status: enabled`.
- **defensive_fix** (s1): Define the missing entrypoint in static config so future routes referencing it mount correctly.

  ```yaml
  entryPoints:
    websecure:
      address: ":443"
  ```

  Entrypoints are static configuration: the change takes effect only when Traefik is restarted, which ends the connections that instance holds, so roll it the way the platform's owner normally does (one replica at a time). In Kubernetes the new port must also be a container port and a port of Traefik's own Service, or nothing reaches it. **Verification:** after the restart, `/api/entrypoints` (Step 5) lists the entrypoint.

### Cause E: Backend refuses or breaks the connection
**Statement:** A router matches and its service has servers, but the connection from Traefik to the pod fails: nothing listens on the Service's target port, or the pod closes the connection before it answers (some servers do so when sent plain HTTP on an HTTPS port). Traefik then answers 502 itself.
**Chain:**
- root: the pod address and port Traefik was given do not accept or complete the request
- s1: Traefik's proxy gets a network error from the backend connection (a timeout gives 504 instead)
- D: Traefik returns 502 Bad Gateway
**Indicators:**
- s1: [Step 1] access log shows `"DownstreamStatus":502` with `RouterName`, `ServiceName` and `ServiceAddr` populated
- root: [Step 6] the `targetPort` of the Service (the port in `ServiceAddr`) is not a port the container listens on, or the application serves HTTPS there while the route's service has no `scheme: https` (a server that answers such a request itself, with a 400, is not Traefik's 502)
- s1: [Step 4] the service is `enabled` and lists servers, so the route and the pool are in order
**Interventions:**
- **remediation** (root): Find which side is wrong; these commands only read. They print the Service's ports with their targets, and each pod's declared container ports and restart count:

  ```bash
  kubectl get service <service-name> -n <ns> -o jsonpath='{range .spec.ports[*]}{.name}{" "}{.port}{" -> "}{.targetPort}{"\n"}{end}'
  kubectl get pods -n <ns> -l <selector> -o jsonpath='{range .items[*]}{.metadata.name}{" ports="}{.spec.containers[*].ports[*].containerPort}{" restarts="}{.status.containerStatuses[*].restartCount}{"\n"}{end}'
  ```

  Then make the change in the manifest the object comes from and apply it: set the Service's `targetPort` to the port the application listens on; or, when the application serves HTTPS on that port, set `scheme: https` on the route's service in the IngressRoute (Traefik uses `http` unless the port is 443 or its name contains `https`). Traefik must then be able to verify the backend's certificate (the service's `serversTransport` says how), or the request fails with another error status. When the ports agree and pods restart or close connections, the fault is in the application and its owner takes it from the pod's logs. **Verification:** replay the request (Step 1); `DownstreamStatus` is no longer 502.

### Cause Z: Unidentified
**Statement:** None of the causes this runbook describes is confirmed by the diagnostics; the routing failure has an unestablished root cause.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot and escalate to the platform/SME owner.

  ```bash
  curl -s http://localhost:8080/api/rawdata > traefik-rawdata.json
  kubectl get ingressroute,svc,endpointslices -A -o yaml > traefik-routing-dump.yaml
  kubectl logs -n <traefik-ns> deploy/<traefik-deployment> --tail=500 > traefik-app.log
  ```

  **Risk:** No change to the system; failure persists until escalation resolves it. The files hold the whole routing configuration of every namespace, which can include middleware settings such as basic-auth user hashes and custom headers: keep them readable by you only, and look through them before they leave the team. **Duration:** Until SME responds. **Verification:** Snapshot files exist and are attached to the incident ticket.

## Prevention

- Run Traefik with `accessLog.format=json` and `log.level=INFO` (raise to `DEBUG` only when debugging config loads); ship access logs so `RouterName`/`ServiceName`/`OriginStatus` are queryable.
- Validate IngressRoute manifests in CI: confirm `match` rules use v3 backtick syntax and that referenced Service `name`/`port` exist before merge.
- Watch `/api/overview`: it counts `warnings` and `errors` for routers, services and middlewares. Alert on the metric `traefik_service_server_up == 0` where health checks are configured, and on the provider's ERROR lines (`service not found`, `service port not found`, `no servers found`), since a skipped IngressRoute route shows up nowhere else.
- Define all entrypoints in static config and lint that every IngressRoute `entryPoints` value is a known entrypoint.
- Set explicit `priority` on overlapping routers to make precedence deterministic rather than length-based.
- Make Kubernetes readiness probes test what the application needs to serve, so that a pod that cannot answer leaves the EndpointSlices (Traefik then stops sending to it) instead of producing 502s.

## Sources

- [Traefik Logs & Access Logs (install-configuration/observability)](https://doc.traefik.io/traefik/reference/install-configuration/observability/logs-and-accesslogs/) — access log fields (RouterName, ServiceName, ServiceAddr, OriginStatus, DownstreamStatus, RequestHost, RequestPath), `accessLog.format=json`, `log.level` values/default.
- [Traefik Kubernetes CRD provider (install-configuration/providers)](https://doc.traefik.io/traefik/reference/install-configuration/providers/kubernetes/kubernetes-crd/) — `allowEmptyServices` (default false; 503 for a service with no endpoint when on), `allowCrossNamespace`.
- [Traefik source, Kubernetes CRD provider](https://github.com/traefik/traefik/blob/v3.4.0/pkg/provider/kubernetes/crd/kubernetes_http.go) — the errors with which a route of an IngressRoute is skipped (`kubernetes service not found`, `no servers found for`), and `service port not found` in `kubernetes.go` beside it.
- [Traefik API Documentation v3.4](https://doc.traefik.io/traefik/v3.4/operations/api/) — `/api/http/routers`, `/api/http/services`, `/api/entrypoints`, `/api/overview`, `/api/rawdata` paths; `api.insecure` :8080 dashboard.
- [Kubernetes IngressRoute CRD reference](https://doc.traefik.io/traefik/reference/routing-configuration/kubernetes/crd/http/ingressroute/) — IngressRoute YAML (entryPoints, routes, match, priority, services name/port/kind) and entrypoint-not-matching behavior; kubectl inspection commands.
- [Traefik HTTP Routers Rules & Priority](https://doc.traefik.io/traefik/reference/routing-configuration/http/routing/rules-and-priority/) — v3 rule syntax (backticks vs single quotes), priority disambiguation.
- [Traefik Getting Started FAQ](https://doc.traefik.io/traefik/getting-started/faq/) — 502 on an error while contacting the backend; 503 when a router matched but no server is ready; why a missing router yields 404 rather than 503 (dynamic aggregated config).
