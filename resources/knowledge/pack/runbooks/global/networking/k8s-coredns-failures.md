---
id: "k8s-coredns-failures"
title: "Kubernetes CoreDNS Resolution Failures"
domain: networking
service: kubernetes
symptom_class: [connection_refused, timeout]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [coredns, dns, ndots, conntrack, kube-dns, kube-system, networkpolicy]
difficulty: intermediate
---

## Symptom Recognition

- Pods receive `connection refused` or `timeout` errors when contacting other services by name
- `nslookup <service-name>` or `dig` from within a pod returns `SERVFAIL`, `NXDOMAIN`, or times out
- Application logs show `dial tcp: lookup <host> on 10.96.0.10:53: i/o timeout` or `no such host`
- DNS lookups take 5 seconds or more, up to about 30 (the resolver waits 5 seconds by default before each retry)
- External hostnames fail to resolve while internal service names succeed, or vice versa
- CoreDNS pods in `kube-system` show `CrashLoopBackOff`, `OOMKilled`, or `0/1 Running`
- Only pods built on Alpine (musl) images fail, and only for names such as `<service>.<namespace>`, while the fully qualified name resolves
- CoreDNS logs contain `Loop ... detected for zone`, `i/o timeout`, or `failed to list *v1.Service ... is forbidden`
- Prometheus metric `coredns_dns_responses_total{rcode="SERVFAIL"}` is non-zero and rising
- `dmesg` on affected nodes shows `nf_conntrack: table full, dropping packet`

## Applicability

- Kubernetes 1.21+ clusters using CoreDNS as the cluster DNS provider (the steps use the `discovery.k8s.io/v1` EndpointSlice API, available since 1.21)
- Object names are those of a kubeadm cluster: Deployment, ConfigMap and container `coredns`, Service `kube-dns`, label `k8s-app=kube-dns`, all in `kube-system`. A managed or customised cluster may name them differently, or restore its own copy over a manual edit
- Required access: `kubectl` with permissions to read/exec pods, configmaps, services, endpoints, and logs in `kube-system`; `describe` and `get` on NetworkPolicy cluster-wide
- For node checks (Step 6 node file, Step 7): root on the node by SSH, or, with kubectl 1.30 or later, `kubectl debug node/<node> -it --image=busybox --profile=sysadmin` (older clients have no `sysadmin` profile: use SSH; node files are under `/host`; delete the `node-debugger-...` pod afterwards)
- The fixes in Causes A, B, D, E and G change cluster-wide DNS, a workload or node settings; agree them with whoever runs these
- Causes C and F need a change of RBAC or NetworkPolicy. This runbook gives no command for it: it shows what is missing, and the owner of the RBAC or of the namespace's policy decides
- Tools needed: `kubectl`, `nslookup` or `dig` (available inside test pods), `dmesg`, `sysctl`

## Diagnostic Steps

### Step 1: Check CoreDNS pod status

```bash
kubectl get pods -n kube-system -l k8s-app=kube-dns -o wide
```

Expected output: two or more pods in `Running` state, `READY 1/1`. Pods in `CrashLoopBackOff`, `OOMKilled`, or `Pending` indicate DNS is degraded or down.

### Step 2: Inspect CoreDNS logs for error patterns

```bash
kubectl logs -n kube-system -l k8s-app=kube-dns --tail=100
```

Expected output: startup info lines with no `[ERROR]` entries. Key patterns to look for:

- `plugin/loop: Loop (<addr> -> <addr>) detected for zone "."` — forwarding loop; CoreDNS exits and the pod goes to `CrashLoopBackOff`
- `failed to list *v1.Service` or `failed to list *v1.EndpointSlice` followed by `is forbidden` — RBAC error; followed by a timeout or connection error instead, it means CoreDNS cannot reach the API server, which is not an RBAC fault
- `read udp <ip>:<port>-><upstream-ip>:53: i/o timeout` (from the `errors` plugin) — upstream resolver unreachable
- `no nameservers found` — the file named in `forward` (such as `/etc/resolv.conf`) holds no usable nameserver, so CoreDNS does not start

If the log shows `is forbidden`, read the permissions CoreDNS has:

```bash
kubectl describe clusterrole system:coredns
```

Expected output: `list` and `watch` on `endpoints`, `namespaces`, `pods`, `services` and `endpointslices.discovery.k8s.io`.

### Step 3: Test DNS resolution from a debug pod

```bash
kubectl run dnsutils --image=registry.k8s.io/e2e-test-images/agnhost:2.39 \
  --restart=Never
kubectl exec -it dnsutils -- nslookup kubernetes.default
kubectl exec -it dnsutils -- nslookup google.com
```

Expected output for internal:

```text
Server:    10.96.0.10
Address 1: 10.96.0.10 kube-dns.kube-system.svc.cluster.local
Name:      kubernetes.default
Address 1: 10.96.0.1 kubernetes.default.svc.cluster.local
```

If internal succeeds but external fails, look at the upstream resolvers. If both fail, look at CoreDNS itself or at the path to it. The result holds for this pod only: NetworkPolicy and `dnsConfig` can differ for the affected pod, so repeat the lookup there when its image has `nslookup`. Delete the test pod when done: `kubectl delete pod dnsutils`.

### Step 4: Inspect pod resolv.conf

```bash
kubectl exec -n <namespace> <affected-pod> -- cat /etc/resolv.conf
kubectl exec -n <namespace> <affected-pod> -- cat /etc/os-release
kubectl exec -it dnsutils -- cat /etc/resolv.conf
```

Expected output:

```text
nameserver 10.96.0.10
search default.svc.cluster.local svc.cluster.local cluster.local
options ndots:5
```

Verify in the affected pod: `nameserver` is the `kube-dns` Service ClusterIP (or the NodeLocal DNSCache address); another address means the pod does not use cluster DNS (`dnsPolicy: Default`, or `hostNetwork` without `ClusterFirstWithHostNet`). Kubernetes writes `ndots:5`. A name with fewer dots than `ndots` is tried through the `search` list first, so a name without dots, such as `my-service`, still resolves with `ndots:1`. A name with at least `ndots` dots is tried as an absolute name first: glibc then goes on to the search list, musl (Alpine, shown by `os-release`) does not.

If the image has `getent`, test both forms with the resolver of the image's C library (a Go program may use its own resolver, which goes on to the search list as glibc does):

```bash
kubectl exec -n <namespace> <affected-pod> -- getent ahosts <service>.<service-namespace>
kubectl exec -n <namespace> <affected-pod> -- getent ahosts <service>.<service-namespace>.svc.cluster.local
```

Expected output: the Service address from both. No output for the first form only means the search list was not used for it. (`cluster.local` is the default cluster domain; use yours.)

### Step 5: Verify the kube-dns Service and endpoints

```bash
kubectl get svc kube-dns -n kube-system
kubectl get endpointslices -n kube-system -l kubernetes.io/service-name=kube-dns
```

Expected output: Service has a ClusterIP; EndpointSlice lists IPs of running CoreDNS pods. No endpoints mean no CoreDNS pod exists or the pod labels do not match the Service selector. The slice also lists pods that are not Ready (`-o yaml` shows `conditions.ready`).

### Step 6: Inspect the CoreDNS Corefile ConfigMap

```bash
kubectl get configmap coredns -n kube-system -o yaml
```

Expected output: a valid Corefile with a `kubernetes cluster.local in-addr.arpa ip6.arpa` block and a `forward` directive. With `forward . /etc/resolv.conf` the upstreams are those in the file the kubelet passes to the CoreDNS pod. Read it on a node that runs CoreDNS:

```bash
grep resolvConf /var/lib/kubelet/config.yaml
grep nameserver /etc/resolv.conf
```

Expected output: the file the kubelet passes on (`/etc/resolv.conf` when `resolvConf` is not set; a `--resolv-conf` kubelet flag overrides it) and the addresses in it. If `resolvConf` names another file, read that one. A loopback address such as `127.0.0.53` (systemd-resolved) is the usual source of a forwarding loop.

To test whether an upstream address answers from the pod network:

```bash
kubectl exec -it dnsutils -- nslookup google.com <upstream-ip>
```

Expected output: an answer from that server. `connection timed out` means it cannot be reached from that pod.

### Step 7: Check conntrack table saturation on affected nodes

```bash
cat /proc/sys/net/netfilter/nf_conntrack_count
cat /proc/sys/net/netfilter/nf_conntrack_max
dmesg | grep "nf_conntrack: table full"
grep "^Udp:" /proc/net/snmp
```

Run these in the node's own network namespace (see Applicability); inside an ordinary pod the count is that pod's. Expected output: `nf_conntrack_count` well below `nf_conntrack_max`. A recent `nf_conntrack: table full` line means the kernel is dropping packets that would open a new connection, DNS queries among them.

### Step 8: Check NetworkPolicies blocking DNS egress

```bash
kubectl get networkpolicy -A
kubectl get networkpolicy -n <affected-namespace> -o yaml
```

Expected output: either no NetworkPolicy with `Egress` in `policyTypes` selects the affected pod, or at least one that selects it allows UDP and TCP port 53 to the DNS pods. Policies add up: one that allows it is enough. Note the `podSelector` of each egress policy that selects the affected pod.

## Causes

### Cause A: CoreDNS pods not running

**Statement:** No CoreDNS pod is Ready (the pods are absent, `Pending`, evicted or crashing for a reason other than a forwarding loop or missing permissions), so no DNS server answers any pod's queries.

**Chain:**
- root: the CoreDNS Deployment has no Ready pod: scaled to zero, unschedulable, evicted, out of memory, or rejecting a broken Corefile.
- s1: the `kube-dns` Service has no ready endpoint.
- s2: queries are refused at once (kube-proxy in iptables mode rejects traffic to a Service without endpoints) or time out, depending on the Service implementation.
- D: pods in every namespace fail to resolve names (Symptom).

**Indicators:**
- root: [Step 1] no pod is `Running` with `READY 1/1`, and [Step 2] the logs show neither `Loop ... detected` nor `is forbidden`
- D: [Symptom] DNS fails in all namespaces at the same time

**Interventions:**
- **remediation** (root): find why the pods are not Ready, then apply only the fix that matches.

  ```bash
  kubectl get deployment coredns -n kube-system
  kubectl describe pod <coredns-pod> -n kube-system
  kubectl logs <coredns-pod> -n kube-system --previous --tail=50
  # Desired replicas are 0 or too low:
  kubectl scale deployment/coredns -n kube-system --replicas=<count>
  # Last State shows Reason OOMKilled:
  kubectl set resources deployment/coredns -n kube-system -c coredns --limits=memory=<higher-limit>
  ```

  For `Pending` or `Evicted`, fix what the pod's events name (node capacity, taints, node pressure); a restart does not help. If the log names a Corefile error, save a copy of ConfigMap `coredns` and correct that line only.

  **Risk:** `scale` sets the count: never give one below the current `spec.replicas`, or DNS loses capacity. A DNS autoscaler, if installed, overwrites it. `set resources` starts a rolling replacement of the CoreDNS pods. Undo with the previous count, or `kubectl rollout undo deployment/coredns -n kube-system`. **Verification:** Step 1 shows every pod `Running 1/1`, and Step 3 resolves `kubernetes.default`.
- **mitigation** (root): restart the Deployment when the failure looks transient.

  ```bash
  kubectl rollout restart deployment/coredns -n kube-system
  ```

  **Risk:** replaces every CoreDNS pod by a rolling update, the ones still working included. Do not use it while the Corefile is broken: a running pod with the `reload` plugin keeps its old good configuration, a new pod does not start. **Duration:** until the new pods are Ready, usually within a minute or two. **Verification:** new pods reach `Running 1/1`; if they fail too, the cause is not transient.

---

### Cause B: Forwarding loop — CoreDNS resolves back to itself

**Statement:** CoreDNS forwards external queries to an address that leads back to itself, usually a loopback resolver (`127.0.0.53` of systemd-resolved) taken from the node's `resolv.conf`, so the `loop` plugin stops the process and the pods go to `CrashLoopBackOff`.

**Chain:**
- root: the Corefile has `forward . /etc/resolv.conf`, and the file the kubelet passes to the CoreDNS pod names a loopback address.
- s1: inside the pod that address is the pod's own loopback, so CoreDNS forwards to itself.
- s2: the `loop` plugin detects this at start and exits; the pod goes to `CrashLoopBackOff`.
- D: no CoreDNS pod stays up, so DNS fails cluster-wide (Symptom).

**Indicators:**
- root: [Step 6] the Corefile forwards to `/etc/resolv.conf`, and the kubelet's file on that node contains a `127.x.x.x` or `::1` nameserver
- s2: [Step 2] `plugin/loop: Loop (...) detected for zone "."`

**Interventions:**
- **remediation** (root): point the kubelet at the node's real resolver file, then recreate the CoreDNS pods. Do one node at a time, on every node with the loopback file.

  ```bash
  # On the node. The file must list real upstream addresses, none loopback:
  grep nameserver /run/systemd/resolve/resolv.conf
  sudo cp /var/lib/kubelet/config.yaml /var/lib/kubelet/config.yaml.bak
  sudoedit /var/lib/kubelet/config.yaml   # resolvConf: /run/systemd/resolve/resolv.conf
  sudo systemctl restart kubelet
  # When the nodes are done:
  kubectl rollout restart deployment/coredns -n kube-system
  ```

  **Risk:** running containers keep running while the kubelet restarts, but an invalid file stops the kubelet and the node goes `NotReady`: copy the backup over it and restart again. The next `kubeadm upgrade` overwrites the file from the cluster-wide `kubelet-config` ConfigMap: set the field there too only if every node has that path, else repeat this edit after each upgrade. A `--resolv-conf` flag overrides the file. **Verification:** the kubelet is `active`, the node `Ready`, and CoreDNS pods stay `Running` with no `Loop` line.
- **mitigation** (s1): name the upstream resolvers in the Corefile.

  ```bash
  kubectl get configmap coredns -n kube-system -o yaml > coredns-backup.yaml
  kubectl edit configmap coredns -n kube-system
  # Change this line only:  forward . /etc/resolv.conf  ->  forward . <upstream-ip> [<upstream-ip>]
  ```

  **Risk:** keep every other line: a ConfigMap has no history, and stub domains or custom zones would be lost. Use your own upstream resolvers; public ones cannot resolve private zones. Pods with `dnsPolicy: Default` still get the loopback file. Undo by editing the old line back from the backup. **Duration:** crashing pods read it at their next restart; keep it until the remediation is done. **Verification:** no new `Loop` line; Step 3 resolves an external name.

---

### Cause C: RBAC missing — CoreDNS cannot list Services or EndpointSlices

**Statement:** The `system:coredns` ClusterRole lacks `list` or `watch` on `services`, `endpointslices` or the other objects CoreDNS reads, so CoreDNS cannot load cluster names and its log shows `is forbidden`.

**Chain:**
- root: the `system:coredns` ClusterRole, or its binding to the `coredns` ServiceAccount, does not grant `list` and `watch` on the objects CoreDNS reads.
- s1: the `kubernetes` plugin cannot synchronise with the API server, so the pod does not report Ready.
- s2: CoreDNS answers `SERVFAIL` for cluster names it has not synchronised; if no pod is Ready, the `kube-dns` Service has no ready endpoint and external names fail as well.
- D: pods fail to resolve internal services by name (Symptom).

**Indicators:**
- root: [Step 2] `failed to list *v1.Service` or `*v1.EndpointSlice` followed by `is forbidden`, and the ClusterRole output lacks `list` or `watch` on that resource
- s1: [Step 1] CoreDNS pods are `0/1 Running` rather than in `CrashLoopBackOff`

**Interventions:**
- **remediation** (root): show which rule or binding is missing and ask the owner of the cluster's RBAC to restore it.

  ```bash
  kubectl describe clusterrole system:coredns
  kubectl get deployment coredns -n kube-system -o jsonpath='{.spec.template.spec.serviceAccountName}'
  # Must name that ServiceAccount in kube-system
  kubectl describe clusterrolebinding system:coredns
  # "no" marks a missing permission; repeat for endpoints, pods, namespaces and for watch
  kubectl auth can-i list services -A --as=system:serviceaccount:kube-system:coredns
  kubectl auth can-i list endpointslices.discovery.k8s.io -A \
    --as=system:serviceaccount:kube-system:coredns
  ```

  What the Kubernetes DNS guide lists for this role is `list` and `watch` on `endpoints`, `services`, `pods` and `namespaces` in the core API group, and on `endpointslices` in `discovery.k8s.io`, bound to the CoreDNS ServiceAccount. Ask for what is missing from that set and nothing more.

  **Risk:** the commands only read (`--as` needs permission to impersonate). The change lets everything bound to this ClusterRole list these objects in all namespaces; it needs no other verbs, Secrets or wildcards. This runbook gives no command that changes the role; the owner of the cluster's RBAC decides. **Verification:** after the owner's change, no new `is forbidden` lines appear, CoreDNS pods reach `1/1`, and Step 3 resolves `kubernetes.default`.

---

### Cause D: Low ndots on a musl image — partial names skip the search list

**Statement:** Pods on a musl image (such as Alpine) run with a `dnsConfig` that lowers `ndots`, so names with at least that many dots, such as `my-service.other-namespace`, are never tried against the cluster search domains and fail, while the fully qualified name resolves.

**Chain:**
- root: the pod template's `dnsConfig` sets `ndots` below the Kubernetes value of 5, and the image uses musl.
- s1: a name with at least `ndots` dots, such as `my-service.other-namespace` under `ndots:1`, is queried only as an absolute name.
- s2: no such absolute name exists, so the answer is `NXDOMAIN`; musl does not go on to the search list, which glibc does.
- D: only these pods fail, and only for partially qualified names (Symptom).

**Indicators:**
- root: [Step 4] the affected pod shows `ndots` below 5 and an Alpine `os-release`. A low `ndots` alone is not a fault: glibc images and names without dots still resolve
- s2: [Step 4] `getent ahosts <service>.<service-namespace>` prints nothing, and the same name with `.svc.cluster.local` resolves

**Interventions:**
- **remediation** (root): remove the `ndots` override so the pods get `ndots:5` again.

  ```bash
  kubectl edit deployment <name> -n <namespace>
  # In spec.template.spec.dnsConfig.options delete only the entry "name: ndots".
  # With dnsPolicy: None there is no default: set its value to "5" instead.
  ```

  **Risk:** changes the pod template, so every pod of the Deployment is replaced by a rolling update. Keep the other `options`. External names then take extra lookups through the search list, which the override may have been meant to avoid. Undo with `kubectl rollout undo deployment/<name> -n <namespace>`. **Verification:** in a new pod, Step 4 shows `ndots:5` and the partial name resolves.
- **mitigation** (s1): configure the application to use the fully qualified name, which works with any `ndots`.

  ```text
  <service>.<service-namespace>.svc.cluster.local
  ```

  **Risk:** changing the setting usually restarts the application; the name then contains the cluster domain. Undo by restoring the old value. **Duration:** can stay for good, and keeps the low `ndots`. **Verification:** the application connects, and its log shows no new `no such host` errors.

---

### Cause E: Conntrack table exhaustion causing UDP DNS packet drops

**Statement:** The conntrack table of a node is full, so the kernel drops packets that would open a new connection, DNS queries among them; lookups from that node time out now and then with nothing in the CoreDNS log.

**Chain:**
- root: the node's `nf_conntrack_count` reaches `nf_conntrack_max` (many short connections; each UDP entry stays about 30 seconds).
- s1: the kernel drops the packets of new connections, so the DNS query never reaches CoreDNS.
- s2: the pod's resolver waits 5 seconds by default, then retries.
- D: DNS lookups from that node are slow or time out intermittently (Symptom).

**Indicators:**
- root: [Step 7] `nf_conntrack_count` at or near `nf_conntrack_max`
- s1: [Step 7] `dmesg` shows recent `nf_conntrack: table full, dropping packet`

**Interventions:**
- **mitigation** (root): raise the limit now, from the node's own current value.

  ```bash
  cur=$(cat /proc/sys/net/netfilter/nf_conntrack_max); echo "previous value: $cur"
  sudo sysctl -w net.netfilter.nf_conntrack_max=$((cur * 2))
  ```

  **Risk:** uses more kernel memory; check free memory first. Never set a fixed number: kube-proxy sizes the table per CPU core (default 32768 per core, at least 131072), so a fixed value can be lower than the current one and drop more. Undo with `sysctl -w` and the previous value. **Duration:** until the next reboot. **Verification:** the new maximum is higher, the count stays below it, and no new `table full` lines appear.
- **remediation** (root): keep the higher limit across reboots on the affected nodes.

  ```bash
  # <new-max> must be higher than the value read in Step 7 on this node
  ls /etc/sysctl.d/99-conntrack.conf   # must not exist yet; if it does, edit it instead
  echo "net.netfilter.nf_conntrack_max=<new-max>" | sudo tee /etc/sysctl.d/99-conntrack.conf
  sudo sysctl -p /etc/sysctl.d/99-conntrack.conf
  ```

  **Risk:** as above. At boot the setting is skipped if the conntrack module loads later, so check the value after the next reboot. Undo: delete the file and set the previous value. **Verification:** as above, also after a reboot.
- **defensive_fix** (s1): run NodeLocal DNSCache, which keeps DNS out of conntrack, as in [the Kubernetes procedure](https://kubernetes.io/docs/tasks/administer-cluster/nodelocaldns/). The upstream manifest holds `__PILLAR__...__` variables: never apply it unedited.

  **Risk:** changes the DNS path on every node, and in IPVS mode also the kubelet's `--cluster-dns`; try it outside production first. Undo: `kubectl delete -f` the edited manifest and revert the kubelet change. **Verification:** a `node-local-dns` pod is Ready on every node and names resolve.

---

### Cause F: NetworkPolicy blocking DNS egress on port 53

**Statement:** A NetworkPolicy isolates the affected pods for egress, and no egress policy that selects them allows port 53 to the cluster DNS pods, so their DNS queries are dropped while pods without an egress policy resolve names.

**Chain:**
- root: a policy with `Egress` in `policyTypes` selects the affected pods, and no policy that selects them allows UDP/TCP 53 to the DNS pods.
- s1: the network plugin blocks the queries before they reach CoreDNS.
- D: the selected pods time out resolving names (Symptom).

**Indicators:**
- root: [Step 8] an egress policy selects the affected pod, and none that selects it allows port 53
- s1: [Step 3] lookups fail in the affected pod but succeed in a pod that no egress policy selects

**Interventions:**
- **remediation** (root): describe the blocked flow exactly and ask the owner of the namespace's network policy to allow it.

  ```bash
  # The policies that isolate the affected pod, with their podSelector
  kubectl get networkpolicy -n <affected-namespace> -o yaml
  kubectl get pod <affected-pod> -n <affected-namespace> --show-labels
  # Where its queries go, and the DNS pods behind that address
  kubectl exec -n <affected-namespace> <affected-pod> -- cat /etc/resolv.conf
  kubectl get pods -n kube-system -l k8s-app=kube-dns --show-labels -o wide
  kubectl get namespace kube-system --show-labels
  ```

  The change, in words: a separate egress policy in `<affected-namespace>` with exactly the `podSelector` of the blocking policy, that allows UDP and TCP 53 to the `k8s-app=kube-dns` pods in `kube-system`. If Step 5 shows another port for the DNS pods, that port too. With NodeLocal DNSCache, whose pods use the host network, selectors usually do not match: the rule then needs the `nameserver` address of Step 4 in an `ipBlock`.

  **Risk:** the commands only read. Any pod the new policy selects becomes isolated for egress, so a wider selector, such as an empty one when the blocking policy selects only some pods, cuts all other outbound traffic of the rest. This runbook gives no command that opens the path; the owner of the namespace's network policy decides. **Verification:** after the owner's change, the affected pod resolves `kubernetes.default`, and its other traffic and that of its neighbours is unchanged.

---

### Cause G: Upstream DNS forwarder unreachable

**Statement:** The upstream resolvers in the CoreDNS `forward` directive cannot be reached from the CoreDNS pods, so external names fail with `SERVFAIL` or a timeout while internal service names keep resolving.

**Chain:**
- root: no upstream resolver that CoreDNS uses can be reached on port 53 (wrong or retired address, firewall, missing route).
- s1: CoreDNS gets no answer for names outside the cluster domain and returns `SERVFAIL`.
- D: pods fail to resolve external names while internal names work (Symptom).

**Indicators:**
- root: [Step 6] `nslookup google.com <upstream-ip>` times out for each upstream address in use
- s1: [Step 3] the external name fails while `kubernetes.default` resolves
- s1: [Step 2] `read udp <ip>:<port>-><upstream-ip>:53: i/o timeout` lines

**Interventions:**
- **remediation** (root): if the addresses are right, have the network owner restore UDP and TCP port 53 from the cluster to them; if they are wrong or retired, replace them. First confirm that the new resolver answers from the cluster.

  ```bash
  kubectl exec -it dnsutils -- nslookup google.com <new-upstream-ip>
  kubectl get configmap coredns -n kube-system -o yaml > coredns-backup.yaml
  kubectl edit configmap coredns -n kube-system
  # Change the forward line only:  forward . <new-upstream-ip> [<second-upstream-ip>]
  ```

  **Risk:** affects every external lookup in the cluster. Keep all other Corefile lines; a ConfigMap has no history, so the backup is the only copy. Use resolvers that know your private zones: public ones (such as `8.8.8.8`) do not, are often blocked by the same firewall, and send your queries to a third party, so they need the security team's approval. Do not restart CoreDNS for this: with the `reload` plugin a faulty Corefile is logged and the old one kept, while a restarted pod would fail. Undo by editing the old line back from the backup. **Verification:** after a minute or two for the ConfigMap plus the 30-second reload check, Step 3 resolves the external name and a private one, and the `i/o timeout` lines stop.

---

### Cause Z: Unidentified

**Statement:** DNS resolution failures are present but no specific cause above has been confirmed through the diagnostic steps.

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): collect evidence, with query logging on for a short time, and escalate to the cluster networking SME.

  ```bash
  kubectl get events -n kube-system
  kubectl get configmap coredns -n kube-system -o yaml > coredns-backup.yaml
  kubectl edit configmap coredns -n kube-system
  # Add a line "log" inside the ".:53 {" block and change nothing else
  kubectl logs -n kube-system -l k8s-app=kube-dns --follow --max-log-requests=<number-of-coredns-pods>
  ```

  Add the affected pod's `/etc/resolv.conf` (Step 4) and the node's conntrack numbers (Step 7).

  **Risk:** edits the live Corefile; the `log` plugin writes one line per query, so the log volume can be high and holds the names your workloads look up. Undo: edit the `log` line out again. **Duration:** up to about 30 minutes, then remove it. **Verification:** the log shows whether the affected pod's queries arrive and what is answered; attach it to the escalation.

## Prevention

1. **Consider NodeLocal DNSCache** — A DNS cache on each node, which skips connection tracking for DNS, lowers latency and answers cached names while the central CoreDNS pods are unavailable. Stable since Kubernetes 1.18. See [NodeLocal DNSCache docs](https://kubernetes.io/docs/tasks/administer-cluster/nodelocaldns/).

2. **Give CoreDNS a real resolver file** — On nodes with systemd-resolved, set the kubelet's `resolvConf` to the file with the real upstream addresses (usually `/run/systemd/resolve/resolv.conf`), so that no pod receives the loopback stub. kubeadm detects this case by itself.

3. **Alert on CoreDNS error metrics** — Set Prometheus alerts on `rate(coredns_dns_responses_total{rcode="SERVFAIL"}[5m]) > 0`, `coredns_panics_total > 0`, and `kube_pod_container_status_restarts_total` for CoreDNS pods.

4. **Alert on conntrack table utilization** — Alert when `nf_conntrack_count / nf_conntrack_max > 0.75` to give headroom before drops begin.

5. **Include DNS egress in NetworkPolicy templates** — A template that isolates pods for egress must come with a policy that allows UDP/TCP port 53 to the cluster DNS pods for the same `podSelector`. Enforce it with a policy admission webhook (e.g., OPA/Gatekeeper).

6. **Use fully qualified names where ndots is lowered** — A lower `ndots` saves lookups for external names, but on musl (Alpine) images names such as `my-svc.my-namespace` then fail. Write `my-svc.my-namespace.svc.cluster.local` in those workloads.

7. **Scale CoreDNS with the cluster** — Use DNS horizontal autoscaling (the `kube-dns-autoscaler` Deployment in the Kubernetes guide) so that replicas follow the number of nodes and cores.

8. **Set appropriate resource requests for CoreDNS** — Ensure CoreDNS has CPU/memory requests that prevent eviction under node pressure, and avoid memory limits low enough to trigger OOMKill under query spikes.

9. **Test DNS in deployment smoke tests** — Include `nslookup <service>` checks in post-deployment health checks to catch Corefile misconfigurations or RBAC regressions before they impact production traffic.

## Sources

- [Kubernetes: Debugging DNS Resolution](https://kubernetes.io/docs/tasks/administer-cluster/dns-debugging-resolution/) — Priority 1. Official diagnostic guide: test pod setup, resolv.conf inspection, endpoint verification, RBAC checks, query log enablement.
- [Kubernetes: DNS for Services and Pods](https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/) — Priority 1. Reference for ndots behavior, dnsPolicy options, dnsConfig, search domain construction, and record formats.
- [Kubernetes: NodeLocal DNSCache](https://kubernetes.io/docs/tasks/administer-cluster/nodelocaldns/) — Priority 1. Deployment steps, conntrack elimination mechanism, IPVS vs iptables configuration, memory and cache tuning.
- [Kubernetes: Using CoreDNS for Service Discovery](https://kubernetes.io/docs/tasks/administer-cluster/coredns/) — Priority 1. Keeping the existing Corefile, migration from kube-dns.
- [Kubernetes: Network Policies](https://kubernetes.io/docs/concepts/services-networking/network-policies/) — Priority 1. Egress isolation, additive policies, DNS under default-deny egress.
- [Kubernetes: kube-proxy reference](https://kubernetes.io/docs/reference/command-line-tools-reference/kube-proxy/) — Priority 1. `--conntrack-max-per-core` and `--conntrack-min` defaults.
- [Kubernetes: Reconfiguring a kubeadm cluster](https://kubernetes.io/docs/tasks/administer-cluster/kubeadm/kubeadm-reconfigure/) — Priority 1. Changing and persisting the kubelet configuration.
- [CoreDNS: loop plugin](https://coredns.io/plugins/loop/) — Priority 1. Loop message, causes, and the kubelet and Corefile fixes. Also [reload](https://coredns.io/plugins/reload/), [forward](https://coredns.io/plugins/forward/) and [kubernetes](https://coredns.io/plugins/kubernetes/).
- [resolv.conf(5)](https://man7.org/linux/man-pages/man5/resolv.conf.5.html) and [musl: functional differences from glibc](https://wiki.musl-libc.org/functional-differences-from-glibc.html) — Priority 1. `ndots`, `search` and the 5-second timeout in each resolver.
