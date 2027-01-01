---
id: "k8s-networkpolicy-blocking"
title: "Kubernetes NetworkPolicy Unexpectedly Blocking Pod Traffic"
domain: security
service: kubernetes
symptom_class: [timeout]
severity: high
scope: global
version: "1.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [networkpolicy, default-deny, egress, ingress, cni]
difficulty: advanced
---

## Symptom Recognition

- Pod-to-pod or pod-to-service connections hang then fail: `wget: download timed out`
- `nc -zv <svc-ip> <port>` ends in `timed out` (no response) rather than `Connection refused`
- Application logs show `dial tcp <ip>:<port>: i/o timeout` or `context deadline exceeded`
- Traffic that worked yesterday breaks immediately after a `NetworkPolicy` is applied to the namespace
- `kubectl get endpoints <svc>` lists healthy backend IPs, yet clients still cannot reach them
- Usually DNS resolves (`nslookup` returns the ClusterIP) but the TCP connection never completes; if a policy blocks DNS too, the lookup itself times out

## Applicability

- Kubernetes 1.21+ clusters with `networking.k8s.io/v1` NetworkPolicy objects and a network plugin that enforces them (Calico, Cilium, Antrea, kube-router, etc.)
- Required access: `get`/`list` on `networkpolicies`, `pods`, `services`, `endpoints`, `namespaces` and `daemonsets`; `create` on `pods/exec`; for `kubectl debug`, `patch` on `pods/ephemeralcontainers` and `create` on `pods/attach`; for Step 6, `create` and `delete` on `pods` and `create` on `pods/attach` in the debugging namespace
- Every fix for a blocked flow opens a network path. This runbook gives no command that does so: it shows the exact flow that is blocked and the rule that is missing, and the owner of the namespace's network policy decides and applies the change
- Tools: `kubectl`, plus `nc`/`wget`/`nslookup` in the client pod or in a debug container (e.g. `busybox`)
- Where the plugin has no NetworkPolicy controller, policies have no effect (see Cause D)

## Diagnostic Steps

### Step 1: Reproduce the failure from the client pod and classify it as a timeout (not a refusal)

```bash
kubectl exec -ti <client-pod> -n <client-ns> -- nc -zv -w 5 <dest-svc-or-pod-ip> <port>
kubectl exec -ti <client-pod> -n <client-ns> -- nslookup <dest-svc>.<dest-ns>.svc.cluster.local
```

If the image has no such tools, run the same commands in a debug container of that pod (Kubernetes 1.25+; it stays listed in the pod until the pod is replaced):

```bash
kubectl debug <client-pod> -n <client-ns> -ti --image=registry.k8s.io/busybox:1.27.2 -- \
  nc -zv -w 5 <dest-svc-or-pod-ip> <port>
```

Expected output: `open` when the path works. A line ending in `timed out` means the traffic is usually dropped on the way (NetworkPolicy or firewall). `Connection refused` points away from NetworkPolicy toward a dead listener or wrong port. A timeout of `nslookup` means DNS is blocked too.

Test from the client pod itself. Policies select pods by label, so a new test pod can be judged by other rules than the client, and its result does not settle the client's. Do not give a test pod the client's labels: a Service or ReplicaSet with a matching selector would take it in.

### Step 2: List NetworkPolicies in BOTH the source and destination namespaces

```bash
kubectl get networkpolicy -n <dest-ns>
kubectl get networkpolicy -n <client-ns>
```

Expected output: a table of policy names with a `POD-SELECTOR` column, e.g. `access-nginx   app=nginx`. An empty selector renders as `<none>` and selects every pod in that namespace.

Network plugins can also have policy kinds of their own (for example `CiliumNetworkPolicy`, or Calico's `GlobalNetworkPolicy`), which this list does not show:

```bash
kubectl api-resources -o name | grep -i networkpolic
```

Expected output: `networkpolicies.networking.k8s.io`, plus any plugin kinds. Read those with `kubectl get <kind> -A`; their rules follow the plugin's documentation, not this runbook.

### Step 3: Describe each candidate policy to read its policy types, ingress, and egress rules

```bash
kubectl describe networkpolicy -n <dest-ns>
kubectl describe networkpolicy -n <client-ns>
```

Expected output: `Policy Types: Ingress, Egress`, the blocks `Allowing ingress traffic:` / `Allowing egress traffic:` (or `Not affecting ingress traffic`), and under them one `From:` / `To:` entry per peer with its `NamespaceSelector:` and `PodSelector:` lines. `<none> (Selected pods are isolated for ingress connectivity)` means there is no rule at all. How to read a peer:

- `PodSelector` alone: pods with those labels in the policy's own namespace only
- `NamespaceSelector` alone: every pod in the namespaces with those labels
- both under one `From:`: only pods that match both
- a selector shown as `<none>` is empty and matches all: every pod of the policy's namespace (`PodSelector` alone), every namespace (`NamespaceSelector`)
- `From: <any> (traffic not restricted by source)` or `To: <any> (traffic not restricted by destination)`: every peer
- `IPBlock:` with `CIDR:` and `Except:`: addresses, not labels; it covers a pod only while the pod's IP lies in the range
- the `To Port:` lines above the peers: the rule allows only those ports (`<any>`: all ports). A peer that matches under a rule without the destination pod's port does not allow the connection; report that port to the policy's owner with this output

Policies add up; order does not matter and none can deny what another allows. A selected direction with no matching rule in any policy is blocked.

### Step 4: Compare the pods' labels against the selectors

```bash
kubectl get pod <dest-pod> -n <dest-ns> --show-labels
kubectl get pod <client-pod> -n <client-ns> --show-labels
kubectl get namespace <client-ns> <dest-ns> --show-labels
```

Expected output: the labels of both pods and both namespaces, to match against the selectors printed in Step 3.

### Step 5: Find out whether the network plugin enforces NetworkPolicy

```bash
kubectl get daemonsets -A -o wide
```

Expected output: the DaemonSet of the cluster's network plugin with `READY` equal to `DESIRED`. Look the plugin up in its own documentation: Calico, Cilium, Antrea and kube-router implement NetworkPolicy; flannel alone does not; on Amazon EKS it is a feature of the VPC CNI that must be switched on. The name and namespace vary (Calico installed by its operator runs in `calico-system`), so a missing name proves nothing. Kubernetes itself cannot report whether a policy is enforced.

### Step 6: Test the node path with host-network pods

Run it twice, once on the destination pod's node and once on another node (`kubectl get pod <dest-pod> -n <dest-ns> -o wide` shows the node). A namespace that enforces the `baseline` or `restricted` Pod Security Standard rejects this pod; use a debugging namespace.

```bash
kubectl run npnode --rm -ti --restart=Never -n <debug-ns> \
  --overrides='{"apiVersion":"v1","spec":{"hostNetwork":true,"nodeName":"<node>"}}' \
  --image=registry.k8s.io/busybox:1.27.2 -- nc -zv -w 5 <dest-pod-ip> <port>
```

Expected output: from the destination's own node, `open`, because a policy cannot block the pod's own node; a failure there means the pod does not listen. From another node, a timeout can be an ingress policy or the network between the nodes; it points to the network only if no ingress policy selects the destination pod, or the plugin enforces none (Step 5). `open` from a node does not clear NetworkPolicy for the client pod.

## Causes

### Cause A: Destination has an ingress policy that does not select the client as a source
**Statement:** An ingress NetworkPolicy selects the destination pod, and no rule in any policy that selects it names the client's pod labels or namespace, so the destination is isolated and the client's connections are dropped.
**Chain:**
- root: an ingress policy selects the destination pod, and no `from` rule mentions the client
- s1: the destination pod is isolated for ingress; only its own node and the listed sources may connect
- s2: the network plugin drops the client's packets at the destination
- D: client connection times out (Symptom Recognition)
**Indicators:**
- root: [Step 3] a policy that selects the destination pod has `Ingress` in `Policy Types:`, and in all policies that select it no `From:` entry mentions the client pod's labels or the client namespace's labels seen in Step 4, and none takes the client in without naming it: `From: <any>`, a selector shown as `<none>` that reaches the client, or an `IPBlock` whose `CIDR` holds the client pod's IP
- s2: [Step 1] `nc` ends in `timed out`, not `Connection refused`
**Interventions:**
- **remediation** (root): describe the blocked flow exactly and ask the owner of `<dest-ns>`'s network policy to allow it.

  ```bash
  # Source: labels of the client pod and its namespace
  kubectl get pod <client-pod> -n <client-ns> --show-labels
  kubectl get namespace <client-ns> --show-labels
  # Destination: labels, and the port the pod listens on (the Service's targetPort)
  kubectl get pod <dest-pod> -n <dest-ns> --show-labels
  kubectl get svc <dest-svc> -n <dest-ns> -o jsonpath='{.spec.ports}'
  # The policies that isolate the destination, as evidence
  kubectl get networkpolicy -n <dest-ns> -o yaml
  ```

  The change, in words: a separate ingress policy in `<dest-ns>` that allows, in **one** `from` entry, the client's namespace (`namespaceSelector`) and its pod labels (`podSelector`), on that one port. Policies add up, so the existing ones stay as they are. Use labels from the workloads' pod templates; one set by hand on a pod is lost when the pod is replaced.

  **Risk:** the commands only read. The change lets every pod of that namespace with those labels connect to every pod the new policy selects. The new policy must select only pods that an ingress policy already selects: any other pod becomes isolated by it and loses its other inbound traffic. Do not delete or relax the existing policy to get the traffic through. The owner of the network policy decides. **Verification:** a few seconds after the owner's change, Step 1 reports `open` on a new connection.

### Cause B: Client has an egress policy that does not permit the destination
**Statement:** An egress NetworkPolicy selects the client pod, and no egress rule that applies to it covers the destination (or DNS), so its outbound connections are dropped even when the destination's ingress rules allow everything.
**Chain:**
- root: an egress policy selects the client pod, and no `to` rule covers the destination
- s1: the client pod is isolated for egress
- s2: its connections, and its DNS queries if port 53 is not allowed, are dropped before they reach the destination
- D: client connection times out (Symptom Recognition)
**Indicators:**
- root: [Step 3] a policy in the client namespace that selects the client pod has `Egress` in `Policy Types:`, and no `To:` entry of any policy that selects the client covers the destination pod on its port. Read each entry as in Step 3: one that names the destination's labels but does not match it (a `PodSelector:` alone for a pod in another namespace) does not cover it
- s2: [Step 1] `nc` ends in `timed out`; `nslookup` times out as well when DNS is not allowed
**Interventions:**
- **remediation** (root): describe the blocked flow exactly and ask the owner of `<client-ns>`'s network policy to allow it.

  ```bash
  # The policies that isolate the client, as evidence
  kubectl get networkpolicy -n <client-ns> -o yaml
  kubectl get pod <client-pod> -n <client-ns> --show-labels
  # Destination: labels of pod and namespace, and the pod's port (the Service's targetPort)
  kubectl get pod <dest-pod> -n <dest-ns> --show-labels
  kubectl get namespace <dest-ns> --show-labels
  kubectl get svc <dest-svc> -n <dest-ns> -o jsonpath='{.spec.ports}'
  # Is DNS blocked too? And which resolver does the pod use?
  kubectl exec <client-pod> -n <client-ns> -- cat /etc/resolv.conf
  kubectl get pods -n kube-system -l k8s-app=kube-dns --show-labels -o wide
  ```

  The change, in words: a separate egress policy in `<client-ns>` that allows the client's pods to reach the destination's namespace and pod labels (one `to` entry) on that port and, if Step 1 showed DNS blocked, UDP and TCP 53 to the cluster DNS pods. Pods that resolve through a node-local DNS cache need its address in an `ipBlock` instead. Name the pod's port: whether a plugin also compares the Service port is not defined by Kubernetes.

  **Risk:** the commands only read. The change lets the selected client pods open those connections. The new policy must select only pods that an egress policy already selects: any other pod loses all its other outbound traffic. The owner of the network policy decides. **Verification:** a few seconds after the owner's change, Step 1 resolves the name and reports `open`. If it still times out, check the destination's ingress policies: both sides must allow the connection.

### Cause C: Allow rule names the client but its selectors do not reach it
**Statement:** An ingress allow rule meant for this client exists, but its peer entry does not match it: a `podSelector` alone covers only the policy's own namespace, and a combined entry needs both the namespace labels and the pod labels, of which the client has only one.
**Chain:**
- root: the peer entry written for the client does not match it, because of the namespace it is limited to or a selector that must match as well
- s1: the rule adds nothing for this client to the connections allowed
- s2: the isolated pod drops the client's traffic as if there were no rule
- D: connection times out (Symptom Recognition)
**Indicators:**
- root: [Step 3] a `From:` entry of a policy that selects the destination names the client's labels, but is `PodSelector:` alone while the client runs in another namespace; or has `NamespaceSelector:` and `PodSelector:` under one `From:`, and Step 4 shows that the client matches only one of them. An egress `To:` entry that fails to match the destination is Cause B
- D: [Symptom] `wget: download timed out`
**Interventions:**
- **remediation** (root): show the entry next to the labels it should have matched, and ask the policy's owner to correct it.

  ```bash
  kubectl get networkpolicy <policy-name> -n <policy-ns> -o yaml
  kubectl get pod <client-pod> -n <client-ns> --show-labels
  kubectl get namespace <client-ns> --show-labels
  ```

  The change, in words: append one entry to the `from` list of that rule which holds both a `namespaceSelector` and a `podSelector`, with the labels the client and its namespace really have, and leave the old entry, since other pods may rely on it. Both selectors belong to one list item. With a `-` before each, they are two entries, and the rule allows every pod of the namespace.

  **Risk:** the commands only read. The change lets pods with those labels in that namespace reach every pod the policy selects, on the ports of the rule. Giving the client pod or its namespace the labels the rule expects opens the same path, and any other path that those labels open. The policy's owner decides. **Verification:** after the owner's change, Step 3 shows both selectors under one `From:`, and Step 1, repeated after a few seconds, reports `open`.

  Two entries where one was meant never block the intended client: that form allows more, not less. Treat it as a security finding, not as the cause of a timeout.

### Cause D: Network plugin does not enforce NetworkPolicy; another layer drops the traffic
**Statement:** The cluster's network plugin enforces no NetworkPolicy, so the policies have no effect, and the connection is dropped by another layer, such as a node firewall, a cloud security group or a missing route between the nodes.
**Chain:**
- root: a layer outside NetworkPolicy drops the traffic, in a cluster whose network plugin does not implement NetworkPolicy
- s1: no NetworkPolicy, present or added, changes the result
- D: client connection times out (Symptom Recognition)
**Indicators:**
- root: [Step 5] the plugin's documentation says it does not implement NetworkPolicy or that the feature is off; and [Step 6] the destination's own node connects while another node times out
- s1: [Step 1] a new connection still times out some seconds after allow rules for this flow were in place on both sides (ingress at the destination, egress at the client). Do not delete a policy as a test: that opens every pod it selected
**Interventions:**
- **remediation** (root): have the layer that drops the traffic corrected by its owner. Collect what they need:

  ```bash
  kubectl get pod <client-pod> -n <client-ns> -o wide
  kubectl get pod <dest-pod> -n <dest-ns> -o wide
  kubectl get nodes -o wide
  kubectl get daemonsets -A -o wide
  ```

  Ask the owner of the node firewall or cloud network to compare the rules between the two nodes with the ports and protocols that the network plugin's documentation requires between nodes, and to open only those, only between cluster nodes.

  **Risk:** the commands only read. The change opens a path between the nodes; this runbook gives no command for it, and the network owner decides. Do **not** install or switch on a policy-enforcing plugin to cure this timeout: it does not touch the layer that drops the traffic, and every NetworkPolicy already stored takes effect in every namespace, so pods lose each connection no policy allows. If enforcement is wanted, plan it as a separate change: review every policy from `kubectl get networkpolicy -A` first and try it outside production. **Verification:** Step 6 from the other node and Step 1 from the client both report `open`.

### Cause Z: Unidentified
**Statement:** Traffic is blocked but no NetworkPolicy ingress/egress mismatch, selector error, or CNI enforcement gap from Causes A–D matches the collected evidence.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the networking SME with the bundle attached. If Step 2 listed plugin policy kinds, add `kubectl get <kind> -A -o yaml`: they can block traffic that no NetworkPolicy explains.

  ```bash
  NS_DEST=<dest-ns>; NS_CLIENT=<client-ns>
  kubectl get networkpolicy -A -o yaml > np-snapshot.yaml
  kubectl get pods -n "$NS_DEST" --show-labels -o wide >> np-snapshot.yaml
  kubectl get pods -n "$NS_CLIENT" --show-labels -o wide >> np-snapshot.yaml
  kubectl get ns --show-labels >> np-snapshot.yaml
  kubectl get endpoints,svc -n "$NS_DEST" -o wide >> np-snapshot.yaml
  kubectl get daemonsets -A -o wide >> np-snapshot.yaml
  ```

  **Risk:** read-only on the cluster; writes a local file that describes the network layout, so share it only with those who need it. **Duration:** n/a. **Verification:** confirm `np-snapshot.yaml` contains policies, labels, endpoints, and CNI state before handing off.

## Prevention

- Adopt an explicit default-deny baseline per namespace, so missing rules fail closed predictably. In a namespace already in use, create the allow policies (DNS included) first: from the moment this policy is enforced, every pod in the namespace loses each connection that no policy allows. The owner of the namespace's network policy decides when it goes in, and whether it comes out again:

  ```yaml
  apiVersion: networking.k8s.io/v1
  kind: NetworkPolicy
  metadata:
    name: default-deny-all
    namespace: <ns>
  spec:
    podSelector: {}
    policyTypes:
    - Ingress
    - Egress
  ```

- For every set of pods isolated for egress, allow DNS (UDP/TCP 53 to the cluster DNS pods) to avoid timeouts that masquerade as connectivity loss. Where pods resolve through a node-local DNS cache, a pod or namespace selector usually does not match it; allow its address with an `ipBlock`.
- Always set `policyTypes` explicitly; relying on the default (`Ingress` always, `Egress` only when egress rules exist) hides intent during review.
- Label namespaces and pods with stable, documented keys (e.g. `kubernetes.io/metadata.name`) so selectors are auditable.
- Validate policies in staging with the `wget --spider --timeout=1`/`nc -zv` toggle test before promoting; alert on a rise in TCP connection timeouts to selected pods.
- Confirm in the plugin's documentation that it enforces NetworkPolicy, and monitor its DaemonSet, so that policies without effect (Cause D) are noticed early.

## Sources

- [Network policies](https://kubernetes.io/docs/concepts/services-networking/network-policies/) — NetworkPolicy semantics: additive (non-conflicting) allow rules, ingress/egress isolation once a pod is selected, podSelector vs namespaceSelector scoping, empty-selector `{}` behavior, default-deny YAML, policyTypes defaulting, and the CNI-must-implement requirement.
- [Debug service](https://kubernetes.io/docs/tasks/debug/debug-application/debug-service/) — connectivity debugging commands (`wget -qO-`, `nslookup`) and the explicit note to review NetworkPolicy ingress rules affecting target pods.
- [Declare network policy](https://kubernetes.io/docs/tasks/administer-cluster/declare-network-policy/) — plugins that support NetworkPolicy, and the `wget --spider --timeout=1` blocked-vs-allowed test (`wget: download timed out` vs `remote file exists`).
- [Debug running pods](https://kubernetes.io/docs/tasks/debug/debug-application/debug-running-pod/) and [ReplicaSet](https://kubernetes.io/docs/concepts/workloads/controllers/replicaset/) — debug containers in a running pod; why a bare pod with a workload's labels is taken over by its ReplicaSet.
- [Calico GlobalNetworkPolicy](https://docs.tigera.io/calico/latest/reference/resources/globalnetworkpolicy), [Cilium network policy](https://docs.cilium.io/en/stable/network/kubernetes/policy/), [Flannel](https://github.com/flannel-io/flannel) — plugin policy kinds; flannel does not enforce NetworkPolicy by itself.
