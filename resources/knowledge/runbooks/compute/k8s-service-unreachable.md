---
id: "k8s-service-unreachable"
title: "Kubernetes Service Unreachable"
domain: compute
service: kubernetes
symptom_class: [service_unavailable, connection_refused]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [kubernetes, services, networking, dns, kube-proxy, endpoints, endpointslices]
difficulty: intermediate
---

## Symptom Recognition

Clients receive connection errors when contacting a Kubernetes Service by ClusterIP, NodePort, or DNS name. Common presentations from within a cluster pod:

```text
curl: (7) Failed to connect to my-service port 8080: Connection refused
curl: (28) Connection timed out after 30001 milliseconds
** server can't find my-service.default.svc.cluster.local: NXDOMAIN
wget: server returned error: HTTP/1.1 503 Service Unavailable
```

External clients via LoadBalancer or NodePort see `ERR_CONNECTION_REFUSED` or `504 Gateway Timeout`. Kubernetes events may show `Readiness probe failed` on backend pods. `kubectl get endpoints <service>` shows `<none>` or an empty `ENDPOINTS` column. Prometheus alert `KubernetesServiceEndpointsEmpty` fires.

## Applicability

Applies to Kubernetes 1.21+ (EndpointSlice API stable) on any distribution (self-managed, EKS, GKE, AKS). Causes D and E name the objects a kubeadm cluster has in `kube-system` (Deployment `coredns`, ConfigMap `coredns`, DaemonSet `kube-proxy`, labels `k8s-app=kube-dns` and `k8s-app=kube-proxy`). A distribution may name them differently or use another DNS or Service implementation; those commands then do not apply as written. Requires `kubectl` with `get`/`list` permissions on Services, Endpoints, EndpointSlices, Pods, and NetworkPolicies. Running ephemeral debug pods requires `create pod` permission. Node-level iptables/IPVS inspection requires root on the node (SSH, or `kubectl debug node` with `--profile=sysadmin`, a profile `kubectl` has from v1.30; an older `kubectl` rejects it). Causes D and E change cluster-wide objects in `kube-system` and need the cluster administrator.

## Diagnostic Steps

### Step 1: Confirm the Service exists and inspect its configuration

```bash
kubectl get svc <service-name> -n <namespace>
kubectl get svc <service-name> -n <namespace> -o yaml
```

Expected output: A Service with a non-`None` `clusterIP`, the correct `port`/`targetPort` mapping, and a populated `spec.selector`. A headless Service shows `clusterIP: None` — it has no VIP and kube-proxy does not program rules for it.

### Step 2: Check whether Endpoints or EndpointSlices are populated

```bash
kubectl get endpoints <service-name> -n <namespace>
kubectl get endpointslices -n <namespace> -l kubernetes.io/service-name=<service-name>
```

Expected output: One or more pod IPs listed under `ENDPOINTS`. The two commands differ. `kubectl get endpoints` lists only ready pods: `<none>` there means no pod with an IP matches the selector, and an empty `ENDPOINTS` column means pods match but none is ready. `kubectl get endpointslices` lists every matching pod that has an IP, ready or not; an unready pod is marked `conditions.ready: false` in the slice (add `-o yaml` to see it). No address from either means no running pod matches the selector. The Endpoints API is deprecated from Kubernetes v1.33 and holds at most 1000 addresses per Service; the EndpointSlice is the authoritative object.

### Step 3: Compare the Service selector against pod labels

```bash
kubectl get svc <service-name> -n <namespace> -o jsonpath='{.spec.selector}'
kubectl get pods -n <namespace> --show-labels
kubectl get pods -n <namespace> -l <key>=<value>
```

Expected output: The selector key-value pairs printed, and matching pods listed by the label query. Zero results from the label query confirm a selector mismatch.

### Step 4: Inspect pod readiness status and readiness probe events

```bash
kubectl get pods -n <namespace> -l <selector-key>=<selector-value>
kubectl describe pod <pod-name> -n <namespace> | grep -A 10 "Readiness:"
kubectl get events -n <namespace> --field-selector involvedObject.name=<pod-name> | grep -i readiness
```

Expected output: Pods in `Running` status with `READY 1/1`. A `0/1` READY column with events containing `Readiness probe failed` indicates the pod is excluded from endpoints until the probe passes.

### Step 5: Test DNS resolution for the Service name

```bash
kubectl run -it --rm dns-test --image=busybox:1.36 --restart=Never -- \
  nslookup <service-name>.<namespace>.svc.cluster.local
kubectl run -it --rm dns-test --image=busybox:1.36 --restart=Never -- \
  nslookup kubernetes.default.svc.cluster.local
kubectl exec -n <namespace> <pod-name> -- cat /etc/resolv.conf
kubectl get pods -n kube-system -l k8s-app=kube-dns
kubectl logs -n kube-system -l k8s-app=kube-dns --tail=50
```

Expected output: `nslookup` resolves both names, the first to the Service `clusterIP`. `NXDOMAIN` for the Service name while `kubernetes.default` resolves means DNS works and that name does not exist: check the name, the namespace and Step 1. (`cluster.local` is the default cluster domain.) `/etc/resolv.conf` should contain `nameserver <dns-service-ip>` and `search <namespace>.svc.cluster.local svc.cluster.local cluster.local`. CoreDNS pods should be `Running`.

### Step 6: Test direct pod IP connectivity bypassing the Service

```bash
kubectl get endpoints <service-name> -n <namespace> \
  -o jsonpath='{.subsets[*].addresses[*].ip}'
kubectl run -it --rm curl-test --image=curlimages/curl --restart=Never -- \
  curl -sv http://<pod-ip>:<target-port>/
kubectl exec -n <namespace> <pod-name> -- ss -tlnp
```

Expected output: An HTTP response (e.g., `200 OK`) when hitting the pod IP directly. `ss -tlnp` lists the port the container is actually bound on. `Connection refused` with no matching listener in `ss` points at the application or the port, not at kube-proxy. A timeout points at the network or a NetworkPolicy (Step 8). Policies select pods by label and namespace, so for that question repeat the request from the client pod itself (`kubectl exec`), not from `curl-test`. If the client's image holds no `curl`, use a client it does hold (`wget`, or the application's own); do not start a test pod with the client's labels, which its ReplicaSet would take over.

### Step 7: Verify kube-proxy is running and has programmed forwarding rules

```bash
kubectl get pods -n kube-system -l k8s-app=kube-proxy
kubectl logs -n kube-system -l k8s-app=kube-proxy --tail=50
# On the affected node, as root (SSH, or a `kubectl debug node/<node>` session started with --profile=sysadmin; delete its node-debugger pod afterwards):
sudo iptables -t nat -L KUBE-SERVICES -n | grep <cluster-ip>
sudo ipvsadm -L -n | grep <cluster-ip>
```

Expected output: All kube-proxy pods in `Running` state, one per Linux node. Which node command applies depends on kube-proxy's mode (its log names it at startup, so `--tail=50` of a long-running pod may not show the line; the `mode` field of its configuration also holds it, empty meaning the default). In `iptables` mode, `iptables` shows a `KUBE-SVC-*` chain entry for the Service ClusterIP, but only if the Service has an endpoint: with none, kube-proxy installs a REJECT rule in the `filter` table and nothing in `nat`. In `ipvs` mode, `ipvsadm` shows a virtual server entry for the ClusterIP with real server entries for each pod IP. In `nftables` mode neither command shows the Service. If the cluster does not use kube-proxy, this step does not apply.

### Step 8: Check for NetworkPolicies blocking ingress to backend pods

```bash
kubectl get networkpolicy -n <namespace>
kubectl describe networkpolicy -n <namespace>
kubectl get networkpolicy -n <client-namespace>
```

Expected output: If any NetworkPolicy selects the backend pods for ingress (`policyTypes` contains `Ingress`, or is absent, which defaults to `Ingress`), only traffic that the `ingress` rules of those policies allow gets in; the rules of all such policies add up. If none of them matches the client pod, its traffic is blocked. Two limits: a NetworkPolicy has an effect only if the cluster's network plugin implements it, and the client pod's own egress must be allowed too (policies with `Egress` in `<client-namespace>`).

## Causes

### Cause A: Selector Mismatch

**Statement:** The Service `spec.selector` contains a key-value pair that does not exactly match the labels on any running pod, so the controller creates no Endpoints.

**Chain:**
- root: Service selector has a key-value pair matching no running pod's labels
- s1: The endpoint controller finds no pod and the Service has no endpoints
- s2: kube-proxy has no backend to forward to for the ClusterIP
- D: connections to the Service IP fail; with kube-proxy in `iptables` mode they are rejected at once, so the client sees `Connection refused` rather than a timeout (Symptom)

**Indicators:**
- root: [Step 3] a label query with the full selector returns zero pods
- s1: [Step 2] neither `kubectl get endpoints` nor `kubectl get endpointslices` lists a pod IP

**Interventions:**
- **mitigation** (root): change the Service selector to labels the pods already carry. This can stay as the lasting fix if the selector was the mistake.

  ```bash
  kubectl get svc <service-name> -n <namespace> -o yaml > svc-backup.yaml
  # Which pods would the new selector match? It must list the intended pods only:
  kubectl get pods -n <namespace> -l <key>=<correct-value>,<other-selector-pairs>
  # The patch merges: it sets the keys it names and keeps the others; null removes a key.
  kubectl patch svc <service-name> -n <namespace> \
    -p '{"spec":{"selector":{"<key>":"<correct-value>","<key-to-remove>":null}}}'
  ```

  **Risk:** no pod restarts, but the Service at once sends traffic to every pod in the namespace that the new selector matches. Undo by patching the previous pairs back from the backup. **Duration:** takes effect within seconds as a rule; keep it until the labels and manifests agree. **Verification:** Step 2 lists the intended pod IPs and no others.
- **remediation** (root): if the pods lack the label, add it to the Deployment's pod template, and correct the manifest in version control.

  ```bash
  kubectl patch deployment <deployment-name> -n <namespace> \
    -p '{"spec":{"template":{"metadata":{"labels":{"<key>":"<value-the-service-selects>"}}}}}'
  ```

  **Risk:** starts a rollout that replaces every pod. It works only for a key that is not in the Deployment's own `spec.selector`: that selector cannot be changed, and a template that no longer matches it is rejected. Undo with `kubectl rollout undo deployment/<deployment-name> -n <namespace>`. **Verification:** once the new pods are Ready, Step 2 lists their IPs.

---

### Cause B: Pods Not Ready Due to Failing Readiness Probe

**Statement:** Backend pods are Running but excluded from Service Endpoints because their readiness probes are continuously failing.

**Chain:**
- root: the readiness probe fails: wrong path or port, fired before the app is up, or the app is unhealthy
- s1: the pod's `Ready` condition stays `False`
- s2: the pod's endpoint is marked not ready, so the Service has no ready endpoint
- D: clients cannot reach the Service even though pods are Running (Symptom)

**Indicators:**
- root: [Step 4] pod shows `READY 0/1` and events contain `Readiness probe failed`
- s2: [Step 2] `kubectl get endpoints` lists no address (its `ENDPOINTS` column is empty), while the EndpointSlice still lists the pod IPs with `conditions.ready: false`

**Interventions:**
- **remediation** (root): compare the probe with what the application answers, then correct the one that is wrong.

  ```bash
  kubectl get pod <pod-name> -n <namespace> -o json | jq '.spec.containers[].readinessProbe'
  kubectl exec <pod-name> -n <namespace> -- curl -sv localhost:<probe-port><probe-path>

  # Only if the probe is wrong. This form edits the httpGet path of the first container:
  kubectl patch deployment <deployment-name> -n <namespace> --type='json' \
    -p='[{"op":"replace","path":"/spec/template/spec/containers/0/readinessProbe/httpGet/path","value":"<correct-health-path>"}]'
  ```

  If the health endpoint itself reports an error, the probe is right: fix the application. The patch fails for a `tcpSocket`, `exec` or `grpc` probe, or one on another container; use `kubectl edit deployment` there.

  **Risk:** starts a rollout that replaces every pod. Undo with `kubectl rollout undo deployment/<deployment-name> -n <namespace>`. **Verification:** Step 4 shows `READY 1/1` and `kubectl get endpoints` lists the pod IPs.
- **mitigation** (s1): remove the readiness probe so the pods receive traffic. Precondition: Step 6 shows that the pods answer real requests correctly, so that only the probe is wrong.

  ```bash
  kubectl patch deployment <deployment-name> -n <namespace> \
    -p '{"spec":{"template":{"spec":{"containers":[{"name":"<container>","readinessProbe":null}]}}}}'
  ```

  **Risk:** starts a rollout; from then on pods get traffic as soon as they run, broken or still starting ones included. **Duration:** only until the probe is corrected by the remediation above, which restores it. `kubectl rollout undo` brings the failing probe back. **Verification:** `kubectl get endpoints` lists pod IPs and requests to the Service succeed.

---

### Cause C: Port or TargetPort Mismatch

**Statement:** The Service `targetPort` specifies a port number or name that does not match the port the container application actually listens on, causing immediate connection refusals at the pod.

**Chain:**
- root: Service `targetPort` differs from the container's actual listening port
- s1: kube-proxy routes ClusterIP traffic to the wrong port on the pod IP
- s2: the kernel finds no listener on that port and refuses the connection
- D: clients see `Connection refused` though the pod IP is reachable (Symptom)

**Indicators:**
- root: [Step 6] curl to the pod IP on the Service `targetPort` returns `Connection refused`, and `ss -tlnp` shows the application listening on all addresses, but on a different port. A `targetPort` given as a name that no container port of the pod carries looks different: the pod gets no endpoint for that Service port, so compare the name with the pod's `ports[].name`
- s1: [Step 2] the Service has ready endpoints (`kubectl get endpoints` lists pod IPs)

**Interventions:**
- **remediation** (root): patch `targetPort` to the port the container actually listens on.

  ```bash
  # Confirm the position of the port in the list (0 is the first) and note the old value
  kubectl get svc <service-name> -n <namespace> -o yaml
  kubectl patch svc <service-name> -n <namespace> --type='json' \
    -p='[{"op":"replace","path":"/spec/ports/0/targetPort","value":<correct-port>}]'
  ```

  **Risk:** applies to all clients of that Service port at once; new connections use the new port. No pod restarts. Undo by patching the old value back, and correct the manifest in version control, or the next deployment restores the fault. **Verification:** `kubectl run -it --rm curl-test --image=curlimages/curl --restart=Never -- curl -sv http://<service-name>.<namespace>.svc.cluster.local:<port>/` returns the expected HTTP status code.

---

### Cause D: DNS Resolution Failure (CoreDNS Down or Misconfigured)

**Statement:** CoreDNS pods are unavailable or misconfigured, preventing pods from resolving Service names to ClusterIP addresses.

**Chain:**
- root: CoreDNS pods are crashlooping/pending or the Corefile has a syntax error
- s1: DNS queries for every Service name time out, are refused, or are answered wrongly
- s2: the application cannot resolve the Service name to its ClusterIP
- D: clients fail to connect to the Service by name, while its ClusterIP works (Symptom)

**Indicators:**
- root: [Step 5] `kubectl get pods -n kube-system -l k8s-app=kube-dns` shows `CrashLoopBackOff`, `Pending` or `0/1 Running`, or the CoreDNS log shows errors
- s1: [Step 5] `nslookup` fails for the Service name and also for `kubernetes.default.svc.cluster.local`. `NXDOMAIN` for the Service name alone is not this Cause: the name, the namespace or the Service is wrong

**Interventions:**
- **remediation** (root): read why CoreDNS fails; if the log names a Corefile error, correct that line.

  ```bash
  kubectl describe pods -n kube-system -l k8s-app=kube-dns
  kubectl logs <coredns-pod> -n kube-system --previous --tail=50
  kubectl get configmap coredns -n kube-system -o yaml > coredns-backup.yaml
  kubectl edit configmap coredns -n kube-system
  ```

  **Risk:** affects name resolution in the whole cluster. Change only the faulty line: a ConfigMap has no history, and replacing the whole Corefile by a default one deletes stub domains and custom zones. Undo from the backup. Do not restart CoreDNS to apply it: the `reload` plugin picks the change up, and with a faulty Corefile a running pod keeps its old configuration while a restarted one fails. **Verification:** after a minute or two the CoreDNS pods are `Running 1/1` and Step 5 resolves both names.
- **mitigation** (root): roll-restart CoreDNS when the pods fail for a transient reason, never while the Corefile is at fault.

  ```bash
  kubectl rollout restart deployment/coredns -n kube-system
  ```

  **Risk:** replaces every CoreDNS pod by a rolling update, the ones still working included; with a single replica DNS can stop for a moment cluster-wide. **Duration:** until the rollout completes, usually a few minutes. **Verification:** Step 5 resolves both names.

---

### Cause E: kube-proxy Not Running or Has Stale/Missing Rules

**Statement:** kube-proxy is absent or crashlooping on one or more nodes, so those nodes lack current forwarding rules for the Service ClusterIP, although the Service has ready endpoints.

**Chain:**
- root: kube-proxy is absent or crashlooping on one or more nodes
- s1: the forwarding rule for the ClusterIP is missing or out of date on those nodes
- s2: connections to the ClusterIP from pods on those nodes get no answer or reach a pod that no longer exists
- D: connectivity is intermittent depending on the client pod's node (Symptom)

**Indicators:**
- root: [Step 7] kube-proxy pods show `CrashLoopBackOff`, or a Linux node has none. Or, only in `iptables` mode and only if Step 2 shows ready endpoints, `iptables -t nat -L KUBE-SERVICES -n` has no entry for the ClusterIP; in `ipvs` mode read `ipvsadm -L -n` instead. A Service with no endpoints never has a `nat` entry, with kube-proxy healthy
- s2: [Step 6] from a pod on the affected node (`kubectl exec` in the client pod), a request to the pod IP succeeds while the same request to the ClusterIP fails

**Interventions:**
- **remediation** (root): find why kube-proxy fails on that node and correct it.

  ```bash
  kubectl get pods -n kube-system -l k8s-app=kube-proxy -o wide --field-selector spec.nodeName=<node>
  kubectl describe pod <kube-proxy-pod> -n kube-system
  kubectl logs <kube-proxy-pod> -n kube-system --previous --tail=50
  kubectl get configmap kube-proxy -n kube-system -o yaml
  ```

  A missing pod is a scheduling or node problem (see `kubectl describe daemonset kube-proxy -n kube-system`); a crash is named in the log.

  **Risk:** these commands only read. A change to the ConfigMap `kube-proxy` reaches every node when its pod restarts: keep a copy and try it on one node. **Verification:** Step 7 shows a `Running 1/1` pod and the rule on that node, and a pod on that node reaches the Service.
- **mitigation** (root): recreate the kube-proxy pod of the affected node only.

  ```bash
  kubectl delete pod <kube-proxy-pod> -n kube-system
  ```

  **Risk:** the DaemonSet creates a new pod; until it is ready, changes to Services and endpoints do not reach that node. Save the log first, as it goes with the pod. It does not help against a configuration error. `kubectl rollout restart daemonset/kube-proxy -n kube-system` does the same on every node, one after the other: use it only if all nodes are affected. **Duration:** usually under a minute per node. **Verification:** as above.

---

### Cause F: NetworkPolicy Blocking Ingress to Backend Pods

**Statement:** A NetworkPolicy selects the backend pods with an `Ingress` rule that lacks an allow entry for the client pod or namespace, silently dropping traffic at the network layer.

**Chain:**
- root: a NetworkPolicy selects the backend pods for ingress, and no policy that selects them has a `from` rule matching the client
- s1: the network plugin blocks the connection before it reaches the application
- s2: the connection attempt usually hangs, with no refusal sent
- D: clients time out connecting to the Service (Symptom)

**Indicators:**
- root: [Step 8] a NetworkPolicy selects the backend pods for ingress, and no `from` rule of any such policy covers the client pod's namespace and labels
- s2: [Step 6] curl to the pod IP from the client pod itself times out (most plugins do not refuse), while a client that a rule allows connects

**Interventions:**
- **remediation** (root): describe the blocked flow exactly and ask the owner of the namespace's network policy to allow it.

  ```bash
  # The policies that isolate the backend, as evidence
  kubectl get networkpolicy -n <namespace> -o yaml
  kubectl get pods -n <namespace> -l <key>=<value> --show-labels
  # The client's labels and those of its namespace
  kubectl get pod <client-pod> -n <client-namespace> --show-labels
  kubectl get namespace <client-namespace> --show-labels
  # The pod port to allow is the targetPort
  kubectl get svc <service-name> -n <namespace> -o jsonpath='{.spec.ports}'
  ```

  The change, in words: a separate ingress policy in `<namespace>` that allows the client's namespace and pod labels, both in one `from` entry, on the `targetPort` only. A `podSelector` alone matches only the policy's own namespace; a `namespaceSelector` alone admits every pod of that namespace.

  **Risk:** the commands only read. The change opens a path to every pod the new policy selects. It must select only pods that an ingress policy already selects (Step 8): any other pod becomes isolated by it and loses its other inbound traffic. This runbook gives no command that opens the path, and the existing policy should not be deleted to get around it; the owner of the network policy decides. **Verification:** a few seconds after the owner's change, a new connection from the client pod to `<service-name>.<namespace>.svc.cluster.local:<port>` succeeds.

---

### Cause G: Application Not Listening or Bound to Loopback Only

**Statement:** The container application has no listening socket, or is bound to `127.0.0.1` only, so all external connections are refused even though the pod is Running and Ready.

**Chain:**
- root: the app is not started/crashed, or binds `127.0.0.1` instead of `0.0.0.0`
- s1: there is no listener on the pod's network interface for that port
- s2: traffic reaching the pod IP on the target port is refused at once
- D: clients see `Connection refused` despite ready endpoints (Symptom)

**Indicators:**
- root: [Step 6] `ss -tlnp` inside the pod shows no listener of the application on any port, or its listener bound to `127.0.0.1` or `[::1]` only. A listener on all addresses but on another port than `targetPort` is a port mismatch, not this Cause
- s2: [Step 2] the Service has ready endpoints (`kubectl get endpoints` lists pod IPs)

**Interventions:**
- **remediation** (root): make the application listen on all addresses, in its configuration or through the variable it reads for its bind address.

  ```bash
  # The variable's name depends on the application; one it does not read changes nothing
  kubectl set env deployment/<deployment-name> -n <namespace> -c <container> \
    <BIND_ADDRESS_VARIABLE>=0.0.0.0

  # Only if the fix was made elsewhere (for example in a ConfigMap): set env already rolls out
  kubectl rollout restart deployment/<deployment-name> -n <namespace>
  ```

  **Risk:** replaces every pod by a rolling update. The port becomes reachable from the whole pod network: if it was bound to loopback on purpose (an admin port), do not open it. Undo with `kubectl rollout undo deployment/<deployment-name> -n <namespace>`. **Verification:** `kubectl exec <pod-name> -n <namespace> -- ss -tlnp` shows the target port on `0.0.0.0`, `*` or `[::]`; a curl to the Service succeeds.
- **mitigation** (s1): delete the affected pod so the controller recreates it (for a listener that died while the container kept running).

  ```bash
  kubectl logs <pod-name> -n <namespace> > <pod-name>.log
  # Prints the controller, then any emptyDir. No controller: do not delete the pod
  kubectl get pod <pod-name> -n <namespace> -o jsonpath='{.metadata.ownerReferences[*].kind} {.spec.volumes[*].emptyDir}'
  kubectl delete pod <pod-name> -n <namespace>
  ```

  **Risk:** precondition: a controller (Deployment, StatefulSet, DaemonSet) owns the pod; a pod created directly is not recreated. The delete ends the pod's connections and destroys its `emptyDir` data and container state; it cannot be undone. **Duration:** until the fault returns; find why the listener died. **Verification:** Step 6 curl to the new pod's IP returns an HTTP response.

---

### Cause Z: Unidentified

**Statement:** The Service is unreachable but none of the diagnostic steps reveal a clear cause such as selector mismatch, endpoint failure, DNS failure, kube-proxy failure, NetworkPolicy block, or application bind error.

**Chain:**
- root: an edge-case fault (CNI bug, netfilter corruption, IPv6/dual-stack, a pod calling itself through its own Service, intermittent infra) not surfaced by standard diagnostics
- D: the Service is unreachable despite nominally correct configuration (Symptom)

**Indicators:**
- [Default] All diagnostic steps (1–8) show nominally correct configuration: endpoints are ready, DNS resolves correctly, kube-proxy rules exist, no blocking NetworkPolicy, and the application listens on the correct address, yet connectivity fails.

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the cluster administrator / SME.

  ```bash
  # Capture traffic for the pod on all interfaces of its node (the sysadmin profile needs kubectl v1.30 or later)
  NODE=$(kubectl get pod <pod-name> -n <namespace> -o jsonpath='{.spec.nodeName}')
  kubectl debug node/$NODE -it --image=nicolaka/netshoot --profile=sysadmin -- \
    tcpdump -i any host <pod-ip> and port <target-port> -nn -c 100
  # The session leaves a pod named node-debugger-<node>-<suffix>: delete that one afterwards
  kubectl delete pod node-debugger-<node>-<suffix>
  ```

  **Risk:** the capture only reads traffic, but it runs a third-party image in a privileged pod on the node's network, and payloads may hold secrets: get the administrator's approval and share the capture with care. **Duration:** Capture can run for up to 10 minutes for intermittent issues. **Verification:** attach the capture and the network plugin's logs to the escalation; after the fix, re-run Steps 1–8 and confirm end-to-end Service connectivity from the client pod.

## Prevention

Use consistent labeling standards across all Deployments and Services. Apply the recommended Kubernetes common labels so selectors are predictable and discoverable:

```yaml
metadata:
  labels:
    app.kubernetes.io/name: my-app
    app.kubernetes.io/component: backend
    app.kubernetes.io/version: "1.2.0"
```

Configure readiness probes on every pod behind a Service. The probe should test the same server and port that handle real traffic:

```yaml
readinessProbe:
  httpGet:
    path: /healthz
    port: 8080
  initialDelaySeconds: 5
  periodSeconds: 10
  failureThreshold: 3
```

Use named ports in both Pod specs and Service specs to eliminate numeric port mismatch:

```yaml
# Pod spec
ports:
  - name: http
    containerPort: 8080
# Service spec
ports:
  - name: http
    port: 80
    targetPort: http
```

Alert on zero-endpoint Services to catch selector mismatches early (kube-state-metrics; older releases had `kube_endpoint_address_available` instead). Test the expression on your metrics first, and exclude Services that are meant to be empty:

```yaml
- alert: KubernetesServiceEndpointsEmpty
  expr: kube_endpoint_info{endpoint!="kubernetes"} unless on (namespace, endpoint) kube_endpoint_address{ready="true"}
  for: 5m
  labels:
    severity: warning
  annotations:
    summary: "Service {{ $labels.namespace }}/{{ $labels.endpoint }} has no ready endpoints"
```

Add a smoke-test step in CI/CD pipelines that waits for pods to be ready and verifies Service connectivity before marking a deployment complete:

```bash
kubectl wait --for=condition=ready pod -l app=<label> -n <namespace> --timeout=120s
kubectl run -i --rm smoke --image=curlimages/curl --restart=Never -- \
  curl -sf http://<service-name>.<namespace>.svc.cluster.local:<port>/healthz
```

Document all NetworkPolicies and audit them on each deployment change. A default-deny policy applied before its allow rules blocks Services at once: create the allow rules first.

## Sources

- [Kubernetes: Debug Services](https://kubernetes.io/docs/tasks/debug/debug-application/debug-service/) — Primary diagnostic workflow for service connectivity failures; commands and expected outputs used in Steps 1–8
- [Kubernetes: Service Concepts](https://kubernetes.io/docs/concepts/services-networking/service/) — Port chain mechanics (port/targetPort/containerPort), selector-to-endpoint mapping, headless services, EndpointSlices
- [Kubernetes: Virtual IPs and Service Proxies](https://kubernetes.io/docs/reference/networking/virtual-ips/) — kube-proxy iptables/IPVS rule programming, `KUBE-SERVICES` chain inspection, stale rule detection, IPVS vs iptables diagnostic differences
- [Kubernetes: Network Policies](https://kubernetes.io/docs/concepts/services-networking/network-policies/) — isolation, additive rules, selector scope
- [Kubernetes: Debug Running Pods](https://kubernetes.io/docs/tasks/debug/debug-application/debug-running-pod/) — node debugging with `--profile=sysadmin`, packet capture, cleaning up the debug pod
- [Kubernetes: Deployments](https://kubernetes.io/docs/concepts/workloads/controllers/deployment/) — what starts a rollout, immutable selector
- [Kubernetes: Debugging DNS Resolution](https://kubernetes.io/docs/tasks/administer-cluster/dns-debugging-resolution/) and [CoreDNS reload plugin](https://coredns.io/plugins/reload/) — CoreDNS checks, editing the Corefile, how a changed Corefile is loaded
- [kube-state-metrics: endpoint metrics](https://github.com/kubernetes/kube-state-metrics/blob/main/docs/metrics/service/endpoint-metrics.md) — metric names in the alert
