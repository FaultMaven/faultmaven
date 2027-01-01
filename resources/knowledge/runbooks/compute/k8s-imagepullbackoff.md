---
id: k8s-imagepullbackoff
title: "Kubernetes ImagePullBackOff"
domain: compute
service: kubernetes
symptom_class:
  - image_pull_failure
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags:
  - kubernetes
  - image-pull
  - registry
  - containerd
  - ecr
  - dockerhub
difficulty: intermediate
---

# Kubernetes ImagePullBackOff

## Symptom Recognition

- `kubectl get pods` shows `STATUS: ImagePullBackOff` or `STATUS: ErrImagePull` with `READY 0/1` and `RESTARTS 0`. The status alternates between `ErrImagePull` (pull just failed) and `ImagePullBackOff` (waiting for retry timer).
- `kubectl describe pod` Events section contains lines such as `Failed to pull image "<ref>": rpc error: ...`, `Error: ErrImagePull`, `Back-off pulling image "<ref>"`, and `Error: ImagePullBackOff`.
- Specific runtime error strings observed in events or container-runtime logs identify the failure family: `<ref>: not found` or `manifest unknown`, `unauthorized: authentication required`, `pull access denied, repository does not exist or may require authorization`, `no basic auth credentials`, `dial tcp: lookup <host>: no such host`, `connection refused`, `i/o timeout`, `toomanyrequests` (HTTP 429), `x509: certificate signed by unknown authority`, `no match for platform in manifest`, `ErrImageNeverPull`.
- Container state in `kubectl get pod <name> -o jsonpath` shows `waiting.reason=ImagePullBackOff` or `waiting.reason=ErrImagePull` with `waiting.message` carrying the underlying error.
- A Prometheus alert on `kube_pod_container_status_waiting_reason{reason="ImagePullBackOff"} > 0` fires for the affected pod.

## Applicability

- Kubernetes 1.24 or newer on any distribution (vanilla, EKS, GKE, AKS, OpenShift, Rancher) using containerd or CRI-O as the container runtime. The node-level steps and fixes are written for containerd; `hosts.toml` and the containerd journal do not exist under CRI-O.
- Requires `kubectl` access with `get` and `list` on `pods`, `events`, `nodes` and `serviceaccounts`, and `get` on `secrets` in the target namespace. The Interventions need `patch` on deployments, and some also `create` and `patch` on secrets, `patch` on serviceaccounts or on nodes, or `delete` on pods.
- Node-level steps use `kubectl debug node/<node>` with `--profile=sysadmin` (`kubectl` 1.30 or later), which creates a privileged pod; with an older client run the same commands over SSH. Step 7 creates a pod on the host network, and node debugging a privileged pod in the host's namespaces; a namespace that enforces the `baseline` or `restricted` Pod Security Standard refuses both (run them from a namespace that allows `privileged`).
- Image inspection from a workstation requires one of: `crane` (go-containerregistry), `skopeo`, or `docker` CLI configured for the target registry.
- ECR-specific diagnostics require AWS CLI v2 and an identity with ECR pull permissions, plus read access to IAM and EC2 for Causes D and F.

## Diagnostic Steps

### Step 1: Capture the pod's waiting reason and exact pull error message

```bash
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{range .status.containerStatuses[*]}{.name}{"  reason="}{.state.waiting.reason}{"  msg="}{.state.waiting.message}{"\n"}{end}'
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{range .status.initContainerStatuses[*]}{.name}{"  reason="}{.state.waiting.reason}{"  msg="}{.state.waiting.message}{"\n"}{end}'
kubectl describe pod <pod-name> -n <namespace> | sed -n '/Events:/,$p'
```

Expected output: a line per container (init containers come second) with `reason=ImagePullBackOff` or `reason=ErrImagePull` and a `msg=` field carrying the error, plus the `Events` block listing `Failed to pull image "<ref>": <error>` warnings from `kubelet`.

### Step 2: Read the image reference and pull policy from the pod spec

```bash
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{range .spec.containers[*]}{.name}{"  image="}{.image}{"  imagePullPolicy="}{.imagePullPolicy}{"\n"}{end}'
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{range .spec.initContainers[*]}{.name}{"  image="}{.image}{"  imagePullPolicy="}{.imagePullPolicy}{"\n"}{end}'
```

Expected output: one line per container with the full image reference (`<registry>/<repo>:<tag>` or `<registry>/<repo>@sha256:<digest>`) and the resolved pull policy (`Always`, `IfNotPresent`, or `Never`).

### Step 3: Resolve the image manifest against the registry from a workstation

```bash
crane manifest <registry>/<repo>:<tag>
# Or, if crane is unavailable:
skopeo inspect --raw docker://<registry>/<repo>:<tag>
# Or:
docker manifest inspect <registry>/<repo>:<tag>
```

Expected output: a JSON manifest or manifest-list body. Non-zero exit with `MANIFEST_UNKNOWN`, `manifest unknown`, or `not found` means the tag does not exist in the repository. An authentication error here concerns the workstation's own credentials, not the cluster's.

### Step 4: List per-architecture manifests for the image

```bash
crane manifest <registry>/<repo>:<tag> | jq -r '.manifests[]? | "\(.platform.os)/\(.platform.architecture)  \(.digest)"'
```

Expected output: one row per supported platform (e.g., `linux/amd64`, `linux/arm64`). Empty output means the image is a single-platform manifest; read its platform with `crane config <registry>/<repo>:<tag> | jq '{os, architecture}'`.

### Step 5: Identify which imagePullSecrets the pod actually resolves

```bash
kubectl get pod <pod-name> -n <namespace> -o jsonpath='{.spec.imagePullSecrets[*].name}{"\n"}'
SA=$(kubectl get pod <pod-name> -n <namespace> -o jsonpath='{.spec.serviceAccountName}')
kubectl get serviceaccount "$SA" -n <namespace> -o jsonpath='{.imagePullSecrets[*].name}{"\n"}'
```

Expected output: two whitespace-separated lists — pull secrets declared on the pod itself, then those inherited from its ServiceAccount. Both empty means no pull secret is in play; the kubelet may still get credentials from a kubelet credential provider or from node-level registry configuration, so this alone does not prove an anonymous pull.

### Step 6: Decode the referenced docker-registry secret

```bash
kubectl get secret <secret-name> -n <namespace> -o jsonpath='{.data.\.dockerconfigjson}' | base64 -d | jq '.auths | keys, (to_entries[] | {host: .key, user: (.value.username // (.value.auth | @base64d | split(":")[0]))})'
```

Expected output: the list of registry hostnames the secret holds credentials for, plus the username for each. A `jq: error` from this command means the secret is malformed; no output at all usually means the secret has no `.dockerconfigjson` key, that is, another type than `kubernetes.io/dockerconfigjson`. The command prints no password.

### Step 7: Test registry DNS and HTTPS reachability from the node's network

```bash
NODE=$(kubectl get pod <pod-name> -n <namespace> -o jsonpath='{.spec.nodeName}')
kubectl run net-probe-$$ -n <namespace> --rm -i --tty --restart=Never \
  --overrides="{\"apiVersion\":\"v1\",\"spec\":{\"nodeName\":\"$NODE\",\"hostNetwork\":true,\"dnsPolicy\":\"Default\"}}" \
  --image=alpine:3.20 -- sh -c '
    apk add --no-cache curl bind-tools >/dev/null
    nslookup <registry-host>
    curl -sSv -o /dev/null -w "%{http_code}\n" "https://<registry-host>/v2/"
  '
```

Expected output: a resolved A/AAAA record for the registry host, followed by an HTTP status code. `200` indicates an open public registry; `401` confirms TCP+TLS reachability for a private registry (the kubelet's credentials handle the auth). `000`, `i/o timeout`, or `Could not resolve host` localize the failure to DNS or network egress on that specific node. `hostNetwork` and `dnsPolicy: Default` give the probe the node's network and resolver, which image pulls use. `unable to get local issuer certificate` shows only that the registry's CA is not a public one: the probe has its own CA bundle. The probe image is itself pulled on that node from Docker Hub, and `apk add` needs the internet: where the node cannot reach them (Causes E, F, G) the probe stays in `ErrImagePull`; use an image with `curl` and `nslookup` from a registry the node can reach.

### Step 8: Pull the image directly with the container runtime on the node

```bash
kubectl debug node/<node-name> -it --image=busybox --profile=sysadmin -- chroot /host sh -c "crictl pull <registry>/<repo>:<tag>"
# This leaves a pod node-debugger-<node-name>-<suffix> in the current namespace; delete that pod, and only that one, when finished:
kubectl delete pod <node-debugger-pod-name>
```

Expected output: `Image is up to date for ...` on success. `crictl pull` sends no credentials unless `--creds <user>:<password>` is given: it uses neither the pod's imagePullSecrets nor the kubelet credential provider, so against a private registry (ECR included) it fails with an authentication error even when the cluster's credentials are correct. Use it to test DNS, network, TLS and platform errors, and to test one credential: put `-u <user>` after `pull` and crictl 1.26 or later asks for the password; `--creds <user>:<password>` works on older ones, but the password is then visible in the node's process list and stays in your shell history. An authentication failure with no credential given proves nothing. The debug pod's image (`busybox`, no tag, so pull policy `Always`) is pulled on the same node; where that pull fails, pass `--image=` an image the node can get, or use SSH.

### Step 9: Read the container runtime's own pull logs on the node

```bash
kubectl debug node/<node-name> -it --image=busybox --profile=sysadmin -- chroot /host sh -c "journalctl -u containerd -n 200 --no-pager | grep -iE 'pull|auth|x509|denied|429|manifest' | tail -40"
# This leaves a pod node-debugger-<node-name>-<suffix> in the current namespace; delete that pod, and only that one, when finished:
kubectl delete pod <node-debugger-pod-name>
```

Expected output: containerd's log lines for the pull, with the registry host and any HTTP status, TLS or authorization error. `failed to fetch anonymous token` means containerd had no credential to send; `failed to fetch oauth token` means it had one and the token service refused it.

### Step 10: Check Docker Hub rate-limit headroom (only when the registry is Docker Hub)

```bash
TOKEN=$(curl -s "https://auth.docker.io/token?service=registry.docker.io&scope=repository:ratelimitpreview/test:pull" | jq -r .token)
curl -sI -H "Authorization: Bearer $TOKEN" "https://registry-1.docker.io/v2/ratelimitpreview/test/manifests/latest" | grep -iE 'ratelimit'
```

Expected output: three header lines — `ratelimit-limit: <N>;w=21600` (limit per 6-hour window), `ratelimit-remaining: <N>;w=21600` and `docker-ratelimit-source: <ip>`. `ratelimit-remaining: 0` means subsequent anonymous pulls return HTTP 429 with body `toomanyrequests`. Anonymous limit is 100 per 6 hours per IPv4 address or IPv6 /64 subnet; authenticated Personal accounts get 200 per account. The anonymous count belongs to the source IP of the request: run the two commands from a host that leaves through the same public IP as the node, or they report another host's quota.

## Causes

### Cause A: Image tag or repository does not exist in the registry

**Statement:** The image reference in the pod spec names a tag, digest or repository the registry does not have, so the manifest request fails as not found and the kubelet enters ImagePullBackOff.

**Chain:**
- root: the pod spec references a tag or digest that does not exist in the repository, or a wrong repository path (typo, or a tag deleted upstream).
- s1: the runtime requests the manifest; the registry answers HTTP 404, `MANIFEST_UNKNOWN` or `NAME_UNKNOWN`. Some registries answer a missing repository with an authorization error.
- s2: the runtime reports the failure to the kubelet, which records `Failed to pull image` and backs off; every retry asks for the same reference.
- D: the pod remains in ImagePullBackOff (see Symptom Recognition).

**Indicators:**
- s2: [Step 1] pull error ends in `<ref>: not found` (containerd), or contains `manifest unknown` or `name unknown`. If it mentions a platform, see Cause I.
- root: [Step 3] `crane manifest`/`skopeo inspect` with valid credentials also fails with not found for the same reference.

**Interventions:**
- **remediation** (root): confirm that the intended tag exists, correct the manifest in its source of truth, and roll out.

  ```bash
  crane manifest <registry>/<repo>:<correct-tag>
  kubectl set image deployment/<deployment-name> -n <namespace> \
    <container-name>=<registry>/<repo>:<correct-tag>
  kubectl rollout status deployment/<deployment-name> -n <namespace>
  ```

  **Risk:** Replaces every pod of the Deployment with the new image. Undo with `kubectl rollout undo deployment/<deployment-name> -n <namespace>`. A change made only in the cluster is overwritten by the next deploy from source. **Verification:** Step 1 on a new pod shows `Successfully pulled image` and the pod is `Running`.
- **mitigation** (root): go back to a tag that ran before.

  ```bash
  kubectl rollout history deployment/<deployment-name> -n <namespace>
  kubectl set image deployment/<deployment-name> -n <namespace> \
    <container-name>=<registry>/<repo>:<known-good-tag>
  ```

  **Risk:** Changes the version that runs; an older version may not fit data or configuration already migrated. Never substitute `latest`. Undo with `kubectl rollout undo`. **Duration:** Until the correct tag is published. **Verification:** `kubectl get pods -n <namespace> -l app=<label>` shows the pods `Running` and ready.

### Cause B: Missing or unattached imagePullSecret for a private registry

**Statement:** No credential for the registry host reaches the runtime, so the kubelet pulls anonymously and the private registry rejects the request. (For Amazon ECR see Cause D.)

**Chain:**
- root: no pull credential covers the registry host: none in the pod's or its ServiceAccount's `imagePullSecrets`, and none from a kubelet credential provider or the node's registry configuration.
- s1: the runtime sends the request without credentials.
- s2: the registry answers HTTP 401.
- s3: the runtime reports an authorization error and the kubelet enters backoff.
- D: the pod stays in ImagePullBackOff (see Symptom Recognition).

**Indicators:**
- s3: [Step 1] pull error contains `pull access denied, repository does not exist or may require authorization`, `unauthorized`, `failed to fetch anonymous token`, or `no basic auth credentials` from a host that is not ECR.
- root: [Step 5] both `imagePullSecrets` lists are empty, or [Step 6] no listed secret has an entry for the image's registry host.

**Interventions:**
- **remediation** (root): create a pull secret with a read-only token and attach it to the ServiceAccount the pod uses, so that its new pods get it.

  ```bash
  # --docker-server is the host in the image reference; for Docker Hub https://index.docker.io/v1/
  read -rs TOKEN   # bash: paste the read-only token; not echoed, not in the shell history
  kubectl create secret docker-registry regcred -n <namespace> \
    --docker-server=<registry-host> --docker-username=<user> --docker-password "$TOKEN"
  # REPLACES the ServiceAccount's whole list: read it first (Step 5) and add every existing name below
  kubectl patch serviceaccount <service-account> -n <namespace> \
    -p '{"imagePullSecrets":[{"name":"regcred"}]}'
  kubectl rollout restart deployment/<deployment-name> -n <namespace>
  ```

  **Risk:** A name left out of the list breaks other workloads' pulls. New pods of that ServiceAccount pull with this token, and whoever can read Secrets in the namespace can read it. The token shows in your machine's process list while `kubectl` runs. The restart replaces every pod. Undo: patch the old list back. **Verification:** Step 1 on a new pod shows `Successfully pulled image`.
- **mitigation** (root): create the secret as above and attach it to this one Deployment.

  ```bash
  # Merged by name into the template's list. A pod with its own list does NOT get its
  # ServiceAccount's secrets. Name those here too if the pod needs them (Step 5)
  kubectl patch deployment <deployment-name> -n <namespace> \
    -p '{"spec":{"template":{"spec":{"imagePullSecrets":[{"name":"regcred"}]}}}}'
  ```

  **Risk:** Starts a rolling update of the Deployment. Undo with `kubectl rollout undo`. **Duration:** Until the secret is in the manifest's source or on the ServiceAccount. **Verification:** Step 1 on a new pod shows `Successfully pulled image`.

### Cause C: imagePullSecret credentials are revoked or expired

**Statement:** A pull secret for the registry host is attached to the pod, but its credential has been rotated, revoked or has expired, so the registry rejects the pull although credentials are sent. (For Amazon ECR see Cause D.)

**Chain:**
- root: the credential stored in `.dockerconfigjson` when the secret was created is no longer valid; Kubernetes never refreshes it.
- s1: the runtime authenticates with the stale credential.
- s2: the registry or its token service refuses it (HTTP 401 or 403).
- s3: the kubelet backs off; every retry uses the same secret.
- D: the pod stays in ImagePullBackOff (see Symptom Recognition).

**Indicators:**
- s2: [Step 1] pull error contains `unauthorized`, `authorization failed` or `failed to fetch oauth token` (containerd had a credential to send).
- root: [Step 5] the pod references a pull secret AND [Step 6] it has an entry with a user name for the image's registry host.
- s1: [Step 8] `crictl pull` with the user and token from that secret, given as Step 8 says, fails the same way, and succeeds with a newly issued one.

**Interventions:**
- **remediation** (root): issue a new token with the same rights and write it into the same secret.

  ```bash
  # Saves the old content. It holds a credential, so delete the file afterwards
  kubectl get secret <secret-name> -n <namespace> -o yaml > old-secret.yaml
  # Replaces the whole content, with no moment without a secret. If Step 6 shows entries for
  # several registries, edit the decoded file and use --from-file=.dockerconfigjson=<file>
  read -rs TOKEN   # bash: paste the new token; not echoed, not in the shell history
  kubectl create secret docker-registry <secret-name> -n <namespace> \
    --docker-server=<registry-host> \
    --docker-username=<user> --docker-password "$TOKEN" \
    --dry-run=client -o yaml | kubectl apply -f -
  ```

  **Risk:** Every workload that uses this secret switches to the new credential at its next pull. The token shows in your machine's process list while `kubectl` runs. Renew again before the next expiry. **Verification:** the waiting pods pull at their next retry (at most 5 minutes apart), and Step 1 shows `Successfully pulled image`.
- **mitigation** (s3): after the secret is renewed, skip the wait by deleting one stuck pod.

  ```bash
  # Prints the controller, then any emptyDir. No controller: do not delete the pod
  kubectl get pod <pod-name> -n <namespace> -o jsonpath='{.metadata.ownerReferences[*].kind} {.spec.volumes[*].emptyDir}'
  kubectl delete pod <pod-name> -n <namespace>
  ```

  **Risk:** The pod's other containers stop and its `emptyDir` data is lost. Without the renewed secret this changes nothing. **Duration:** One pod; the others retry by themselves. **Verification:** the replacement pod is `Running`.

### Cause D: ECR authorization token expired or ECR credential provider absent

**Statement:** The node pulls from Amazon ECR without a valid authorization token: the kubelet's ECR credential provider is missing, its IAM role lacks ECR permissions, or a token kept in a secret is past its 12 hours.

**Chain:**
- root: the credential provider is missing or misconfigured, the node IAM role lacks ECR pull permissions, or a pull secret holds an old token.
- s1: no valid token for that registry and Region is sent with the pull.
- s2: ECR rejects it; AWS documents HTTP 403 or `no basic auth credentials` for a missing, wrong-Region or expired token.
- s3: the kubelet records the error and enters backoff.
- D: the pod stays in ImagePullBackOff (see Symptom Recognition).

**Indicators:**
- s2: [Step 1] pull error contains `no basic auth credentials`, `403 Forbidden` or `authorization failed`.
- root: [Step 2] the image reference matches `<account>.dkr.ecr.<region>.amazonaws.com/<repo>:<tag>`. This and the error above together select this Cause.

**Interventions:**
- **remediation** (root): find the missing part and have its owner restore it. These commands only read.

  ```bash
  # Policies of the node role
  aws iam list-attached-role-policies --role-name <node-role>
  aws iam list-role-policies --role-name <node-role>
  # Provider configuration on the node (path of the EKS AMI)
  kubectl debug node/<node-name> -it --image=busybox --profile=sysadmin -- chroot /host \
    cat /etc/eks/image-credential-provider/config.json
  kubectl delete pod <node-debugger-pod-name>
  ```

  No ECR permission: the IAM owner decides on pull-only rights for the node role (`AmazonEC2ContainerRegistryPullOnly`, or only the needed repositories). This runbook gives no command that changes IAM. No provider: the owner of the node image adds it.

  **Risk:** Rights on the role reach every node that has it, and any pod that can get the node's credentials. **Verification:** pods created after the change pull without a secret. (`crictl pull` does not use the provider and is no test.)
- **mitigation** (s1): put a fresh token into a secret and attach it to the Deployment.

  ```bash
  # As an identity with pull-only rights: whoever can read Secrets here can use the token
  kubectl create secret docker-registry ecr-creds -n <namespace> \
    --docker-server=<account>.dkr.ecr.<region>.amazonaws.com --docker-username=AWS \
    --docker-password=$(aws ecr get-login-password --region <region>) \
    --dry-run=client -o yaml | kubectl apply -f -
  # The pod then gets none of its ServiceAccount's secrets. Add their names if it needs them
  kubectl patch deployment <deployment-name> -n <namespace> \
    -p '{"spec":{"template":{"spec":{"imagePullSecrets":[{"name":"ecr-creds"}]}}}}'
  ```

  **Risk:** Starts a rolling update. Undo with `kubectl rollout undo`. **Duration:** 12 hours at most, then pulls fail again. **Verification:** Step 1 on a new pod shows `Successfully pulled image`.

### Cause E: Node cannot resolve the registry hostname (DNS failure)

**Statement:** DNS resolution of the registry hostname fails on the node, so the runtime cannot open a connection and reports `dial tcp: lookup <host>: no such host` or a lookup timeout.

**Chain:**
- root: the node's own DNS path is broken: a wrong or unreachable resolver in `/etc/resolv.conf`, a missing private-zone record, or a firewall rule blocking DNS (UDP/TCP 53) from the node.
- s1: the runtime pulls from the node's network and uses the node's resolver, not the cluster DNS; the lookup fails.
- s2: the runtime reports `Failed to pull image "<ref>": ... dial tcp: lookup <host> ...`.
- D: pods on the affected nodes stay in ImagePullBackOff (see Symptom Recognition).

**Indicators:**
- s2: [Step 1] pull error contains `dial tcp: lookup`, for example with `no such host` or `i/o timeout`.
- s1: [Step 7] `nslookup <registry-host>` in the probe pod, which uses the node's resolver, fails.
- root: [Step 8] `crictl pull` on that node fails with the same lookup error.

**Interventions:**
- **remediation** (root): find which resolver the node asks, and have that resolver, its record or the path to it repaired. These commands only read.

  ```bash
  kubectl debug node/<node-name> -it --image=busybox --profile=sysadmin -- sh
  # in that shell
  cat /host/etc/resolv.conf
  nslookup <registry-host> <resolver-from-resolv.conf>
  nslookup <registry-host> <another-internal-resolver>
  # afterwards, outside it
  kubectl delete pod <node-debugger-pod-name>
  ```

  One resolver fails: its owner repairs it. It does not answer at all: the network's owner checks the path and the firewall on port 53; this runbook gives no command that opens a firewall. All fail: the record is missing or the name is wrong. On AWS check the VPC's DHCP options set and DNS settings. Restarting CoreDNS does not help: the node does not use it.

  **Risk:** Resolver, DHCP and firewall changes reach every host that uses them; record the old value first. **Verification:** Step 7 resolves the name, and new pods on the node pull.
- **mitigation** (D): let the pod start on a node where the name resolves. Only if some nodes are healthy and have room.

  ```bash
  kubectl cordon <node-name>
  # Prints the controller, then any emptyDir. No controller: do not delete the pod
  kubectl get pod <pod-name> -n <namespace> -o jsonpath='{.metadata.ownerReferences[*].kind} {.spec.volumes[*].emptyDir}'
  kubectl delete pod <pod-name> -n <namespace>
  kubectl uncordon <node-name>   # once DNS works again
  ```

  **Risk:** The node takes no new pods until `uncordon`; pods running there stay. The deleted pod's other containers stop and its `emptyDir` data is lost. **Duration:** Until the node's DNS works. **Verification:** the replacement is `Running` on another node.

### Cause F: Registry network egress blocked by firewall or security group

**Statement:** DNS resolves correctly but TCP/443 from the node to the registry is blocked, so the runtime reports `connection refused` or `i/o timeout` for the registry's address.

**Chain:**
- root: a rule on the network path drops or rejects traffic from the node to the registry: route, security group, NACL, firewall, or a required HTTP proxy that containerd is not told about.
- s1: a dropped connection attempt ends in `i/o timeout`; a rejected one in `connection refused`.
- s2: the runtime reports `Failed to pull image "<ref>": ... dial tcp <ip>:443: i/o timeout`.
- D: pods on the affected path stay in ImagePullBackOff (see Symptom Recognition).

**Indicators:**
- s2: [Step 1] pull error contains `dial tcp <ip>:443:` with `i/o timeout` or `connection refused`, and no `lookup` (that is Cause E).
- s1: [Step 7] the name resolves, but `curl` to `/v2/` hangs or prints `000`.
- root: [Step 8] `crictl pull` on the node fails the same way while the registry answers from outside that network.

**Interventions:**
- **remediation** (root): show what the nodes may reach now and which proxy containerd uses, and take it to the owner of the network policy. These commands only read.

  ```bash
  # AWS: egress rules of the nodes' security group
  aws ec2 describe-security-groups --group-ids <node-sg> \
    --query 'SecurityGroups[].IpPermissionsEgress'
  # Proxy settings of containerd on the node
  kubectl debug node/<node-name> -it --image=busybox --profile=sysadmin -- chroot /host \
    systemctl show containerd -p Environment -p DropInPaths
  kubectl delete pod <node-debugger-pod-name>
  ```

  This runbook gives no command that opens egress. Ask for TCP/443 from the nodes to the registry's own addresses only, never to `0.0.0.0/0`. For ECR: its API and registry endpoints, and the Region's S3 prefix list (image layers). Where a proxy is mandatory, the owner of the node image sets `HTTPS_PROXY` and `NO_PROXY` for the containerd service.

  **Risk:** An egress rule applies to everything on the nodes, all pods included. A new proxy setting needs a containerd restart, one node at a time. **Verification:** Step 7 prints `200` or `401`, and new pods pull.
- **mitigation** (D): let the pod start on a node whose path works. Only if there is one with room.

  ```bash
  kubectl cordon <node-name>
  # Prints the controller, then any emptyDir. No controller: do not delete the pod
  kubectl get pod <pod-name> -n <namespace> -o jsonpath='{.metadata.ownerReferences[*].kind} {.spec.volumes[*].emptyDir}'
  kubectl delete pod <pod-name> -n <namespace>
  kubectl uncordon <node-name>   # once the path works
  ```

  **Risk:** No new pods on the node until `uncordon`. The deleted pod's other containers stop and its `emptyDir` data is lost. **Duration:** Until the path is open. **Verification:** the replacement is `Running`.

### Cause G: Docker Hub anonymous pull rate limit exhausted

**Statement:** The node's egress IP has used up its Docker Hub pull quota for the 6-hour window, so the registry answers HTTP 429 with `toomanyrequests`.

**Chain:**
- root: the node's egress IP (often a shared NAT address) has made more than Docker Hub's 100 anonymous pulls per 6 hours per IPv4 address or IPv6 /64 subnet.
- s1: Docker Hub answers manifest requests with HTTP 429.
- s2: the runtime reports `toomanyrequests` and a message about the pull rate limit.
- s3: retries fail until the window has passed or the pull is authenticated.
- D: the pod stays in ImagePullBackOff (see Symptom Recognition).

**Indicators:**
- s2: [Step 1] pull error contains `toomanyrequests`, `429 Too Many Requests` or `pull rate limit`.
- s1: [Step 10] `ratelimit-remaining: 0` from a host with the node's public IP.
- root: [Step 2] the image reference uses `docker.io/` or has no registry host.

**Interventions:**
- **remediation** (root): send Docker Hub pulls through a pull-through cache that you run.

  ```bash
  # Try ONE node first, then node provisioning. Root shell; delete the node-debugger pod afterwards
  kubectl debug node/<node-name> -it --image=busybox --profile=sysadmin -- chroot /host sh
  grep config_path /etc/containerd/config.toml   # must name /etc/containerd/certs.d
  cat /etc/containerd/certs.d/docker.io/hosts.toml   # if it exists, stop: save it and edit it instead
  mkdir -p /etc/containerd/certs.d/docker.io
  cat > /etc/containerd/certs.d/docker.io/hosts.toml <<'TOML'
  server = "https://registry-1.docker.io"
  [host."https://<mirror-host>"]
    capabilities = ["pull", "resolve"]
  TOML
  ```

  **Risk:** With `resolve` the mirror decides which image a tag means: use only one you control, over HTTPS. If it fails, containerd falls back to Docker Hub and its limit. No restart is needed for files under `certs.d`; setting a missing `config_path` needs one. Undo: remove the file or restore the saved one. **Verification:** Step 8 pulls a Docker Hub image, and the mirror's log shows the request.
- **mitigation** (s3): authenticate this Deployment's pulls with a Docker Hub account and a read-only access token.

  ```bash
  read -rs TOKEN   # bash: the token; not echoed, not in the shell history
  kubectl create secret docker-registry dockerhub-creds -n <namespace> \
    --docker-server=https://index.docker.io/v1/ \
    --docker-username=<user> --docker-password "$TOKEN"
  # The pod then gets none of its ServiceAccount's secrets. Add their names if it needs them
  kubectl patch deployment <deployment-name> -n <namespace> \
    -p '{"spec":{"template":{"spec":{"imagePullSecrets":[{"name":"dockerhub-creds"}]}}}}'
  ```

  **Risk:** Starts a rolling update, whose pulls count too. Undo with `kubectl rollout undo`. **Duration:** While the account stays under its limit: 200 pulls per 6 hours for a Personal account, shared by all nodes that use it. **Verification:** new pods are `Running`.

### Cause H: Registry TLS certificate not trusted by the container runtime

**Statement:** The registry's TLS certificate is signed by a CA the node does not trust (self-signed or internal CA), or has expired, so the runtime aborts the handshake with an `x509` error.

**Chain:**
- root: the registry's certificate chain ends in a CA that is not in the node's trust store, or its certificate has expired.
- s1: the runtime aborts the TLS handshake before any manifest request is sent.
- s2: it reports `x509: certificate signed by unknown authority` or `x509: certificate has expired or is not yet valid`.
- D: the pod stays in ImagePullBackOff (see Symptom Recognition).

**Indicators:**
- s2: [Step 1] pull error contains `x509: certificate signed by unknown authority` or `x509: certificate has expired`.
- s1: [Step 9] containerd's log shows the same `x509` error for that host.

**Interventions:**
- **remediation** (root): find out who signed the certificate and what containerd trusts for this registry, and have the right owner fix it. These commands only read.

  ```bash
  # Issuer, expiry and fingerprint of what the registry presents
  openssl s_client -connect <registry-host>:443 -servername <registry-host> </dev/null \
    | openssl x509 -noout -subject -issuer -enddate -fingerprint -sha256
  # Is a CA already configured for it on the node?
  kubectl debug node/<node-name> -it --image=busybox --profile=sysadmin -- chroot /host \
    sh -c 'grep config_path /etc/containerd/config.toml; cat /etc/containerd/certs.d/<registry-host>/hosts.toml'
  kubectl delete pod <node-debugger-pod-name>
  ```

  Expired: the registry's owner renews the certificate. Unknown CA: the owner of the security policy decides whether the nodes should trust it. If so, they get the CA file from the registry's owner, compare its fingerprint by another channel, and have node provisioning install it for this registry only (the `ca` key of its `hosts.toml`). This runbook gives no command that changes what the nodes trust. Nobody should turn verification off: whoever is on the path could then serve any image.

  **Risk:** A trusted CA can vouch for any server that presents itself as this registry. **Verification:** Step 8 no longer shows an `x509` error.
- **mitigation** (D): let the pod start on a node that already trusts the CA. Only if there is one with room; no help with an expired certificate.

  ```bash
  kubectl cordon <node-name>
  # Prints the controller, then any emptyDir. No controller: do not delete the pod
  kubectl get pod <pod-name> -n <namespace> -o jsonpath='{.metadata.ownerReferences[*].kind} {.spec.volumes[*].emptyDir}'
  kubectl delete pod <pod-name> -n <namespace>
  kubectl uncordon <node-name>   # once the CA is installed
  ```

  **Risk:** No new pods on the node until `uncordon`. The deleted pod's other containers stop and its `emptyDir` data is lost. **Duration:** Until every node has the CA. **Verification:** the replacement is `Running`.

### Cause I: Image manifest has no entry for the node's architecture or OS

**Statement:** The image is built for one platform, or its manifest list lacks the node's platform, and the runtime rejects the pull with `no match for platform in manifest`.

**Chain:**
- root: the image, or its manifest list, lacks the node's OS and architecture (for example a `linux/arm64`-only image on `linux/amd64` nodes).
- s1: the runtime looks for the node's platform in the manifest and finds none.
- s2: containerd reports `no match for platform in manifest`.
- D: the symptom appears only on nodes of the other platform (see Symptom Recognition).

**Indicators:**
- s2: [Step 1] pull error contains `no match for platform in manifest` or `no matching manifest for linux/`.
- root: [Step 4] neither the manifest list nor, for a single-platform image, its config names the architecture that `kubectl get node <node-name> -o jsonpath='{.status.nodeInfo.architecture}'` prints.

**Interventions:**
- **remediation** (root): build the image for every platform of the cluster, push it under a new tag, and roll it out.

  ```bash
  docker buildx create --use --name multiarch
  docker buildx build --platform linux/amd64,linux/arm64 \
    -t <registry>/<repo>:<new-tag> --push .
  crane manifest <registry>/<repo>:<new-tag> | jq '.manifests[].platform'
  kubectl set image deployment/<deployment-name> -n <namespace> \
    <container-name>=<registry>/<repo>:<new-tag>
  ```

  **Risk:** Replaces every pod of the Deployment with a new build. Do not push over an existing tag: others may use it, and there is then nothing to go back to. Undo with `kubectl rollout undo deployment/<deployment-name> -n <namespace>`. **Verification:** the `crane` line lists every platform, and pods run on nodes of each.
- **mitigation** (D): keep the Deployment on nodes of the image's architecture.

  ```bash
  # <image-arch> from Step 4, for example arm64. Check that such nodes exist
  kubectl get nodes -L kubernetes.io/arch,kubernetes.io/os
  kubectl patch deployment <deployment-name> -n <namespace> \
    -p '{"spec":{"template":{"spec":{"nodeSelector":{"kubernetes.io/arch":"<image-arch>"}}}}}'
  ```

  **Risk:** Starts a rolling update. With no matching node, or none with room, the pods stay `Pending`. Undo with `kubectl rollout undo`. **Duration:** Until the multi-platform image is deployed. **Verification:** new pods are `Running` on nodes of that architecture.

### Cause J: imagePullPolicy is Never and the image is not on the node

**Statement:** The container's `imagePullPolicy` is `Never` and the image has not been put on the node beforehand, so the kubelet does not try to pull it and reports `ErrImageNeverPull`.

**Chain:**
- root: the container has `imagePullPolicy: Never` and the image is not on the node (a node added or replaced without the image, or a policy copied from a local test cluster).
- s1: the kubelet only asks the runtime whether the image is present; it is not.
- s2: the kubelet records `Container image "<ref>" is not present with pull policy of Never`.
- D: the container waits with reason `ErrImageNeverPull` until the image is on the node or the policy changes (see Symptom Recognition).

**Indicators:**
- s2: [Step 1] the waiting reason is `ErrImageNeverPull`.
- root: [Step 2] `imagePullPolicy` is `Never`.

**Interventions:**
- **remediation** (root): let the kubelet pull the image when it is missing. Not for clusters without access to a registry: there, load the image on every node as part of node provisioning.

  ```bash
  # IfNotPresent suits a fixed tag or digest; use Always for a tag that moves
  kubectl patch deployment <deployment-name> -n <namespace> \
    -p '{"spec":{"template":{"spec":{"containers":[{"name":"<container-name>","imagePullPolicy":"IfNotPresent"}]}}}}'
  ```

  **Risk:** Starts a rolling update. Pods now depend on the registry, its network path and its credentials; the registry's image may differ from one loaded by hand. Undo with `kubectl rollout undo deployment/<deployment-name> -n <namespace>`. **Verification:** Step 1 on a new pod shows `Successfully pulled image` or `already present on machine`.
- **mitigation** (s1): pull the image onto the node where the pod waits.

  ```bash
  kubectl debug node/<node-name> -it --image=busybox --profile=sysadmin -- chroot /host \
    crictl pull <registry>/<repo>:<tag>
  # Private registry: add -u <user> after "pull" (crictl 1.26 or later asks for the token).
  # --creds <user>:<token> also works, but shows in the node's process list and your shell history
  kubectl delete pod <node-debugger-pod-name>
  ```

  **Risk:** Covers this node only, and the kubelet may remove the image again when it is unused and the disk fills. **Duration:** Until the pod is moved or the node is replaced. **Verification:** `crictl images` on the node lists the image, and the pod changes to `Running`.

### Cause Z: Unidentified

**Statement:** Diagnostic steps did not converge on a known image-pull failure mode; the pull error string does not match the indicators of Causes A–J.

**Chain:**
- root: the cause is outside the documented failure modes, for example a registry outage, a proxy that injects its own responses, or a runtime fault.
- s1: the gathered evidence (image reference, pull policy, secrets, network probe, runtime log, manifest platforms) does not isolate it.
- D: the kubelet recorded ImagePullBackOff but no Cause A–J indicator matched (see Symptom Recognition).

**Indicators:**
- root: [Default] ImagePullBackOff is confirmed (Step 1) but Causes A–J indicators do not match the pull error message and gathered evidence.

**Interventions:**
- **mitigation** (D): save the evidence, then escalate to the owner of the registry or the platform on-call. A restart is not needed: the kubelet retries by itself, at most 5 minutes apart.

  ```bash
  kubectl describe pod <pod-name> -n <namespace> > pod-describe.txt
  kubectl get events -n <namespace> --field-selector involvedObject.name=<pod-name> \
    --sort-by='.lastTimestamp' -o wide > pod-events.txt
  kubectl get pods -n <namespace> -o wide > pods.txt   # which nodes are affected
  ```

  **Risk:** None to the workload: the commands only read. **Duration:** Evidence collection only; the pod keeps failing meanwhile. **Verification:** these files and the output of Steps 3, 7, 8 and 9 are attached to the incident, and the receiving engineer has acknowledged it.

## Prevention

- Pin images by immutable digest, not by tag: `image: <registry>/<repo>@sha256:<digest>`. Tag-only references break silently when a tag is moved or deleted upstream; digests make pulls reproducible.
- Set `imagePullPolicy: Always` on deployments that use mutable tags; `IfNotPresent` is safe with a digest reference.
- Attach pull secrets to the namespace's `default` ServiceAccount or to the ServiceAccount each workload uses, so new pods get them. A pod that declares its own `imagePullSecrets` gets none from its ServiceAccount, so list them all there. Audit with `kubectl get sa -A -o jsonpath='{range .items[*]}{.metadata.namespace}{"/"}{.metadata.name}{"  "}{.imagePullSecrets[*].name}{"\n"}{end}'`.
- For ECR, use the kubelet credential provider with a node IAM role limited to pulling (`AmazonEC2ContainerRegistryPullOnly` or a policy for the needed repositories); the IAM owner decides. Do not rely on `aws ecr get-login-password` tokens in Kubernetes secrets, since they expire after 12 hours.
- Run an in-cluster pull-through cache (Harbor, Distribution, Zot) for Docker Hub and any public registry to insulate the cluster from rate limits, registry outages, and external network failures. Configure containerd `hosts.toml` mirrors per registry host, keep the upstream as `server` so that containerd can fall back to it, and use only mirrors you control.
- Validate image existence in CI before deployment: `crane manifest <registry>/<repo>:<tag> > /dev/null || exit 1`. For multi-arch fleets, also assert that the manifest list has an entry for each platform of the cluster.
- Renew registry credentials before they expire, with a tool that writes the new value into the Secret (for example External Secrets Operator).
- Alert on the failure surface, not the symptom: page on `kube_pod_container_status_waiting_reason{reason=~"ImagePullBackOff|ErrImagePull"} > 0` for `for: 5m`, scoped to production namespaces.
- Where the owner of the security policy has approved an internal registry CA, install it through node provisioning, so that new nodes trust it from the start.
- Enforce a registry allow-list with admission control (Kyverno, OPA Gatekeeper, or ImagePolicyWebhook) so pods cannot reference unknown registries that the cluster's network egress doesn't permit.

## Sources

- [Kubernetes — Images](https://kubernetes.io/docs/concepts/containers/images/) — Priority 1. ImagePullPolicy (Always/IfNotPresent/Never), ImagePullBackOff and its 5-minute limit, imagePullSecrets, kubelet credential provider, multi-architecture images, pre-pulled images.
- [Kubernetes — Pull an Image from a Private Registry](https://kubernetes.io/docs/tasks/configure-pod-container/pull-image-private-registry/) — Priority 1. `kubectl create secret docker-registry` exact syntax, `.dockerconfigjson` structure, attaching pull secrets to Pod and ServiceAccount, decoding existing secrets.
- [Kubernetes — Debug Pods](https://kubernetes.io/docs/tasks/debug/debug-application/debug-pods/) — Priority 1. `kubectl describe pod` and the order of checks on a waiting pod.
- [AWS ECR — Troubleshoot Docker commands and issues](https://docs.aws.amazon.com/AmazonECR/latest/userguide/common-errors-docker.html) — Priority 1. `no basic auth credentials` causes, 12-hour authorization-token expiry from `GetAuthorizationToken`, regional registry endpoint pattern `<account>.dkr.ecr.<region>.amazonaws.com`, region-mismatched-token failure mode.
- [AWS EKS — Troubleshoot problems with Amazon EKS clusters and nodes](https://docs.aws.amazon.com/eks/latest/userguide/troubleshooting.html) — Priority 1. Node networking prerequisites for image pulls (public-IP or NAT route), `Not authorized for images` Windows-AMI variant, node-role IAM requirements for ECR.
- [Docker — Docker Hub usage and limits](https://docs.docker.com/docker-hub/usage/) — Priority 1. Anonymous 100/6h per IPv4 or IPv6 /64, authenticated personal 200/6h, paid tier unlimited, 429 Too Many Requests response with `toomanyrequests` body, authentication for higher limits.
- [Kubernetes — Configure Service Accounts for Pods](https://kubernetes.io/docs/tasks/configure-pod-container/configure-service-account/) — Priority 1. Adding `imagePullSecrets` to a ServiceAccount; the patch replaces the list.
- [Kubernetes — Debug Running Pods](https://kubernetes.io/docs/tasks/debug/debug-application/debug-running-pod/) — Priority 1. `kubectl debug node`, the `sysadmin` profile, cleaning up the debug pod.
- [containerd — Registry host configuration](https://github.com/containerd/containerd/blob/main/docs/hosts.md) — Priority 1 (vendor). `config_path`, `hosts.toml`, `server`, `capabilities`, `ca`; no restart for changes under `certs.d`.
- [containerd source: resolver and authorizer](https://github.com/containerd/containerd/tree/release/1.7/remotes/docker) — Priority 1 (vendor). `not found`, `pull access denied`, `failed to fetch anonymous token` and `failed to fetch oauth token` messages.
- [cri-tools source: crictl image commands](https://github.com/kubernetes-sigs/cri-tools/blob/master/cmd/crictl/image.go) — Priority 1 (vendor). `crictl pull`, its `--creds` and `-u` flags, `Image is up to date for`.
- [Docker — Docker Hub pull usage and limits](https://docs.docker.com/docker-hub/usage/pulls/) — Priority 1. The `ratelimit-limit`, `ratelimit-remaining` and `docker-ratelimit-source` headers, the `ratelimitpreview/test` check, HEAD requests not counted.
