---
id: "efs-mount-failure"
title: "AWS EFS mount fails or hangs: connection timeout, access denied, and burst-credit exhaustion"
domain: storage
service: aws-efs
symptom_class: [connection_refused, timeout]
severity: high
scope: global
version: "1.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [efs, nfs-2049, mount-nfs4, access-denied, az-mismatch, burst-credit]
difficulty: intermediate
---

## Symptom Recognition

- `mount.nfs4: Connection timed out` (`mount.nfs:` with `mount -t nfs`) — `mount -t efs` or `mount -t nfs4` hangs for a minute or two (AWS's example shows a wait of over 2 minutes), then fails.
- `mount.nfs4: access denied by server while mounting 127.0.0.1:/` (EFS mount helper with TLS) or `...while mounting fs-xxxx.efs.<region>.amazonaws.com:/`.
- `mount.nfs4: Failed to resolve server fs-xxxx.efs.<region>.amazonaws.com: Name or service not known` (raw NFS mount by DNS name), or, from `mount -t efs`: `Failed to resolve "fs-xxxx.efs.<region>.amazonaws.com" - check that your file system ID is correct, and ensure that the VPC has an EFS mount target for this file system ID.` Exception: with the `tls,iam` options and the default `connection_mode = auto`, amazon-efs-utils 4.0.2 does not stop at a name that does not exist; it logs `Using endpoint mode to mount filesystem` in `mount.log` and tries an EFS Endpoint, which needs `elasticfilesystem:CreateMountSession` and the `elasticfilesystem-endpoint:` client actions, so the mount then fails, if it does, with some other message. Steps 2 and 4 decide Causes B and C either way.
- `mount.nfs4: mounting access_point failed, reason given by server: No such file or directory` (the access point's root directory does not exist; see the note in Cause D).
- `/var/log/amazon/efs/mount.log` shows `Connection reset by peer`, `Failed to resolve`, or `Tls bound to port ... but cannot connect`.
- Mount succeeds but I/O stalls: reads/writes intermittently hang for seconds; CloudWatch `BurstCreditBalance` at/near 0 and `MeteredIOBytes` per second equal to `PermittedThroughput`.

## Applicability

- Amazon EFS (Standard / One Zone) mounted from EC2, ECS/Fargate, or EKS Linux clients.
- `amazon-efs-utils` package installed (provides `mount -t efs`, TLS, and IAM helper) — recommended over raw `mount -t nfs4`. Helper messages and behaviour here were checked against amazon-efs-utils 4.0.2 (2.0.0 and later use efs-proxy for TLS, earlier versions stunnel); the NFS client is the Linux NFSv4.1 client; commands are AWS CLI v2 (checked against the 2.44 reference).
- Required to diagnose: `aws` CLI with `elasticfilesystem:Describe*`, `ec2:DescribeVpcAttribute`, `ec2:DescribeSecurityGroups` and `cloudwatch:GetMetricStatistics` permissions; shell access to the client host with `nc`/`telnet`. An `AccessDenied` from one of these calls is about the investigator's credentials, not the mount.
- IAM-authenticated mounts require client IAM permissions `elasticfilesystem:ClientMount`/`ClientWrite` and the `-o tls,iam` mount options of the EFS mount helper.

## Diagnostic Steps

### Step 1: Attempt the mount and read the mount helper log

```bash
sudo mkdir -p /mnt/efs   # an unused directory: a mount hides what is already there
# use the options of the failing mount: tls,iam with IAM; tls,accesspoint=fsap-... with an access point
sudo mount -t efs -o tls fs-0123456789abcdef0:/ /mnt/efs
sudo tail -n 40 /var/log/amazon/efs/mount.log
```

Expected output: a successful mount produces no error and `mount | grep efs` shows the filesystem. On failure, the exact `mount.nfs4:` error string is printed and recorded in `mount.log`.

### Step 2: List mount targets and their AZs / security groups

```bash
aws efs describe-mount-targets --file-system-id fs-0123456789abcdef0 \
  --query 'MountTargets[].{AZ:AvailabilityZoneName,Subnet:SubnetId,IP:IpAddress,State:LifeCycleState,MT:MountTargetId}' --output table
# Compare against this client instance's AZ:
TOKEN=$(curl -s -X PUT "http://169.254.169.254/latest/api/token" -H "X-aws-ec2-metadata-token-ttl-seconds: 60")
curl -s -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/placement/availability-zone
```

Expected output: a mount target in `available` state whose AZ matches the client AZ printed by the metadata call.

### Step 3: Test NFS reachability on TCP 2049 to the mount-target IP

```bash
# Use the IP of the mount target in THIS client's AZ from the Step 2 table
# (each mount target has its own security groups); if none is in this AZ, see Cause B.
MT_IP="<IP column of the Step 2 row whose AZ matches the client>"
nc -vz -w 5 "$MT_IP" 2049 ; echo "exit=$?"
# or: telnet "$MT_IP" 2049
```

Expected output: `succeeded!` / `Connected to ...` and `exit=0` when port 2049 is open end-to-end.

### Step 4: Resolve the EFS DNS name and check VPC DNS settings

```bash
# on the client host; the second query asks the Amazon DNS server directly
nslookup fs-0123456789abcdef0.efs.us-east-1.amazonaws.com
nslookup fs-0123456789abcdef0.efs.us-east-1.amazonaws.com 169.254.169.253
aws ec2 describe-vpc-attribute --vpc-id vpc-0abc --attribute enableDnsSupport \
  --query 'EnableDnsSupport.Value'
aws ec2 describe-vpc-attribute --vpc-id vpc-0abc --attribute enableDnsHostnames \
  --query 'EnableDnsHostnames.Value'
```

Expected output: both queries resolve the DNS name to the mount-target private IP from Step 3; both VPC attributes return `true`.

### Step 5: Inspect access point, IAM, and file-system policy

```bash
aws efs describe-access-points --file-system-id fs-0123456789abcdef0 \
  --query 'AccessPoints[].{AP:AccessPointId,Root:RootDirectory.Path,POSIX:PosixUser}' --output table
aws efs describe-file-system-policy --file-system-id fs-0123456789abcdef0 \
  --query 'Policy' --output text
aws sts get-caller-identity --query 'Arn' --output text
```

Expected output: each access point's root path is listed (the call cannot show whether the directory exists on the file system). If `describe-file-system-policy` fails with `PolicyNotFound`, no file-system policy is in effect: the default policy applies, which does not use IAM and gives full access to any client that can connect through a mount target, so Cause D does not apply. Otherwise the file-system policy or the client role's identity policy must hold an `Allow` for `elasticfilesystem:ClientMount` (`ClientWrite` to write) for the client's role, with no applicable `Deny`. Run `sts get-caller-identity` on the client host: it names the identity the CLI uses there (for a role, an `assumed-role` ARN of that role).

### Step 6: Check burst-credit balance and permitted throughput

```bash
aws cloudwatch get-metric-statistics --namespace AWS/EFS \
  --metric-name BurstCreditBalance --period 300 --statistics Minimum \
  --dimensions Name=FileSystemId,Value=fs-0123456789abcdef0 \
  --start-time "$(date -u -d '1 hour ago' +%FT%TZ)" --end-time "$(date -u +%FT%TZ)" \
  --query 'Datapoints[].Minimum'
aws efs describe-file-systems --file-system-id fs-0123456789abcdef0 \
  --query 'FileSystems[0].{ThroughputMode:ThroughputMode,PerformanceMode:PerformanceMode}'
```

Expected output: `BurstCreditBalance` well above 0 for a healthy Bursting filesystem; throughput mode (`bursting`/`elastic`/`provisioned`) and performance mode (`generalPurpose`/`maxIO`) reported. The `date -u -d '1 hour ago'` form is GNU date (Linux); on macOS/BSD use `date -u -v-1H +%FT%TZ`.

## Causes

### Cause A: Mount-target security group blocks inbound NFS on TCP 2049
**Statement:** The mount target's security group (or the client SG / subnet NACL on the path) does not allow inbound TCP 2049 from the client's IP range, so the NFS handshake never completes.
**Chain:**
- root: no security-group or NACL rule lets the client reach the mount target on TCP 2049
- s1: TCP connection to the mount-target IP on 2049 is dropped/never established
- D: mount hangs and fails with `mount.nfs4: Connection timed out`
**Indicators:**
- root: [Step 3] `nc -vz <mt-ip> 2049` reports timeout / non-zero exit against the mount target in the client's AZ
- s1: [Step 1] `mount.log` / console shows `Connection timed out`
- D: [Symptom] `mount.nfs4: Connection timed out`
**Interventions:**
- **remediation** (root): the mount target's security group needs an inbound rule for TCP 2049 from the clients. Adding it changes who can reach the file system, so this runbook gives no command that opens a security group or a network ACL. Confirm the rule is missing and collect the evidence (read-only), then hand it to the owner of the mount target's security group (the VPC's network or security owner), who decides and makes the change:

  ```bash
  aws efs describe-mount-target-security-groups --mount-target-id fsmt-0123456789abcdef0
  aws ec2 describe-security-groups --group-ids sg-MOUNTTARGET \
    --query 'SecurityGroups[].IpPermissions'
  ```

  The change to ask for: one inbound rule on that group, TCP 2049, source = the clients' security group (the form AWS documents) or the narrowest client CIDR, never `0.0.0.0/0`. **Risk:** every host in the source can then open the NFS port; with no file-system policy in effect, any client that can connect gets full access. If a matching rule is already there, the block is elsewhere on the path (the client group's outbound 2049, a subnet network ACL, routing): this fix does not apply.

  **Verification:** re-run Step 3 — `nc -vz <mt-ip> 2049` returns `exit=0`; then Step 1 mount succeeds.

### Cause B: No EFS mount target in the client's Availability Zone
**Statement:** The filesystem has no mount target in the client instance's AZ, so the file system DNS name, which resolves only to the mount target in the client's own AZ, does not resolve and a mount by DNS name fails. Mount targets in other AZs stay reachable by IP address.
**Chain:**
- root: no mount target exists in `available` state in the client's AZ
- s1: `fs-xxxx.efs.<region>.amazonaws.com` has no resolvable endpoint for that AZ
- s2: a mount by DNS name has no address to connect to
- D: mount fails with `Failed to resolve server` (NFS client) or `Failed to resolve "<dns-name>"` (mount helper)
**Indicators:**
- root: [Step 2] no mount-target AZ matches the client AZ from instance metadata
- s1: [Step 4] `nslookup` of the EFS DNS name returns no address, from the Amazon DNS server as well
- D: [Symptom] `Failed to resolve server` (NFS client) or `Failed to resolve "<dns-name>"` (mount helper). `Connection timed out` is not this Cause: see Cause A. With `tls,iam`, efs-utils 4.x may try an EFS Endpoint instead of printing this (`Using endpoint mode` in `mount.log`): Step 2 still decides
**Interventions:**
- **remediation** (root): create a mount target in the client's AZ/subnet (wait 90s for DNS to propagate before mounting). A file system can have only one mount target per AZ, all in one VPC; a One Zone file system can have a single mount target, in its own AZ only, so for a client in another AZ this step is not available: keep the mount by IP below or move the client. **Risk:** the new mount target is a new network path to the file system for everything that the group in `--security-groups` admits on TCP 2049 (with no file-system policy, full access for any client that connects): name a group that admits only the intended clients. It takes a subnet IP address. Undo: deleting the mount target, which forcibly breaks every mount that uses it and can lose uncommitted writes.

  ```bash
  aws efs create-mount-target --file-system-id fs-0123456789abcdef0 \
    --subnet-id subnet-CLIENTAZ --security-groups sg-MOUNTTARGET
  ```

  **Verification:** re-run Step 2 — an `available` mount target now matches the client AZ; Step 1 mount succeeds.
- **mitigation** (s2): mount through a mount target in another AZ by its IP (Step 2) while the new target propagates. The helper does not pick another AZ by itself while it knows the client's AZ.

  ```bash
  # add iam or accesspoint=... if the failing mount used them
  sudo mount -t efs -o tls,mounttargetip=<other-az-mount-target-ip> \
    fs-0123456789abcdef0:/ /mnt/efs
  ```

  **Risk:** cross-AZ traffic costs data transfer, adds latency and depends on the other AZ. **Duration:** until the in-AZ mount target is `available` and its DNS has propagated; then unmount and mount by name. **Verification:** `mount | grep efs` shows the filesystem mounted.

### Cause C: VPC DNS disabled or custom DNS does not forward to the Amazon resolver
**Statement:** `enableDnsSupport`/`enableDnsHostnames` is off on the VPC, or a custom DNS server fails to forward `*.amazonaws.com` to the Amazon DNS (`VPC_CIDR_base+2`), so the EFS DNS name cannot resolve.
**Chain:**
- root: VPC DNS attributes are disabled or custom resolver does not forward `*.amazonaws.com`
- s1: `fs-xxxx.efs.<region>.amazonaws.com` fails to resolve on the client
- D: mount fails with `mount.nfs4: Failed to resolve server ...: Name or service not known`
**Indicators:**
- root: [Step 4] `describe-vpc-attribute` returns `false` for DNS support or hostnames; or both are `true` and only the query to `169.254.169.253` resolves (the client's own DNS server does not forward)
- s1: [Step 4] `nslookup` cannot resolve the EFS DNS name although [Step 2] shows an `available` mount target in the client's AZ (none there: Cause B)
- D: [Symptom] `Failed to resolve server` (NFS client) or `Failed to resolve "<dns-name>"` (mount helper). With `tls,iam`, efs-utils 4.x may try an EFS Endpoint instead of printing this (`Using endpoint mode` in `mount.log`): Step 4 still decides
**Interventions:**
- **remediation** (root): enable whichever of DNS support/hostnames is `false` on the VPC. If both are `true`, change nothing here: the owner of the custom DNS server must forward `*.amazonaws.com` to the Amazon DNS server.

  ```bash
  # only the line whose attribute Step 4 shows as false
  aws ec2 modify-vpc-attribute --vpc-id vpc-0abc --enable-dns-support '{"Value":true}'
  aws ec2 modify-vpc-attribute --vpc-id vpc-0abc --enable-dns-hostnames '{"Value":true}'
  ```

  **Risk:** both settings act on the whole VPC, not on this client: with both on, instances with public IPs get public DNS hostnames and names in associated private hosted zones start to resolve, so some names can answer differently. The VPC's owner agrees first. Undo: set back to `false` the one you changed (Step 4 shows the earlier values), hostnames before support.

  **Verification:** re-run Step 4 — both attributes return `true` and `nslookup` resolves the EFS DNS name; Step 1 mount succeeds.
- **mitigation** (s1): mount via the IP of the mount target in the client's AZ (Step 2) to bypass DNS. First choice, keeping TLS and IAM: the helper with `-o tls,mounttargetip=<mount-target-ip>` (add `iam` or `accesspoint=...` if the failing mount used them). Without the helper:

  ```bash
  sudo mount -t nfs4 -o nfsvers=4.1,rsize=1048576,wsize=1048576,hard,timeo=600,retrans=2,noresvport \
    <mount-target-ip>:/ /mnt/efs
  ```

  **Risk:** the raw NFS mount sends data unencrypted and without IAM (a file-system policy that requires either refuses it: do not relax the policy for it); an IP mount won't follow mount-target IP changes. **Duration:** until VPC/DNS is corrected. **Verification:** `mount | grep efs` shows the filesystem mounted.

### Cause D: IAM / access-point authorization denies the mount
**Statement:** A file-system policy is in effect and the client has no `Allow` for `elasticfilesystem:ClientMount`/`ClientWrite`, or a `Deny` applies to its connection, so the server rejects the mount with `access denied`.
**Chain:**
- root: caller identity is not granted ClientMount/ClientWrite, or a policy `Deny` applies
- s1: EFS mount target refuses the TLS/IAM mount request
- D: mount fails with `mount.nfs4: access denied by server while mounting 127.0.0.1:/`
**Indicators:**
- root: [Step 5] neither the file-system policy nor the role's identity policy has an `Allow` for the client's role, or the file-system policy has a `Deny` that applies
- s1: [Step 1] mount attempted with `-o tls,iam` still rejected (without `iam` the client is anonymous: retry with it first)
- D: [Symptom] `mount.nfs4: access denied by server`. Not this Cause: `mounting access_point failed ... No such file or directory` means the access point's root directory does not exist and EFS was given no owner UID, GID and permissions to create it with; create the directory, or an access point that has them
**Interventions:**
- **remediation** (root): the client's role needs an `Allow` for `elasticfilesystem:ClientMount` (read-only; `elasticfilesystem:ClientWrite` as well only if it writes) on this file system, in its identity policy or in the file-system policy, and no `Deny` that applies to the connection. Granting it changes who may mount the file system, so this runbook gives no command that edits an IAM policy or the file-system policy. Collect the evidence (read-only) and hand it to the owner of the role and of the file-system policy, who decides and makes the change:

  ```bash
  aws iam list-role-policies --role-name efs-client-role
  aws iam list-attached-role-policies --role-name efs-client-role
  aws efs describe-file-system-policy --file-system-id fs-0123456789abcdef0 \
    --query 'Policy' --output text
  ```

  The change to ask for: an `Allow` of `elasticfilesystem:ClientMount` (and `ClientWrite` if needed) with this file system's ARN as the resource, for this role only. **Risk:** an `Allow` in the identity policy does not override an explicit `Deny` in the file-system policy, which its owner must change instead; `put-role-policy` under a policy name the role already has replaces that inline policy, so the owner merges rather than overwrites.

  **Verification:** re-run Step 5 (policy now allows the caller), then Step 1 with `-o iam,tls` mounts without `access denied`.

### Cause E: Bursting burst credits exhausted (mount works, I/O stalls)
**Statement:** A Bursting-throughput filesystem has drained `BurstCreditBalance` to 0, dropping permitted throughput to the size-proportional baseline (50 KiBps/GiB), which manifests as intermittent multi-second I/O hangs after a successful mount.
**Chain:**
- root: sustained throughput exceeded baseline until `BurstCreditBalance` reached 0
- s1: `PermittedThroughput` collapses to baseline and metered I/O per second reaches it
- s2: NFS operations queue and stall waiting for throughput
- D: reads/writes hang intermittently for seconds (timeout symptom_class) on an already-mounted FS
**Indicators:**
- root: [Step 6] `BurstCreditBalance` Minimum at/near 0
- s1: [Step 6] throughput mode is `bursting`
- D: [Symptom] mounted FS shows intermittent I/O stalls; `MeteredIOBytes` (Sum over the period, divided by the period's seconds, in a CloudWatch metric math expression) equals `PermittedThroughput`
**Interventions:**
- **remediation** (root): switch the filesystem to Elastic (or Provisioned) throughput to remove the credit ceiling. Elastic is not supported in Max I/O performance mode (Step 6 prints `maxIO`): use Provisioned there. Changing the mode causes no downtime. **Risk:** Elastic is billed for the data read and written, so a heavy steady load can cost much more. Undo: `--throughput-mode bursting`.

  ```bash
  aws efs update-file-system --file-system-id fs-0123456789abcdef0 \
    --throughput-mode elastic
  ```

  **Verification:** re-run Step 6 — `ThroughputMode` is `elastic`; I/O latency normalizes and stalls stop.
- **mitigation** (s2): temporarily raise capacity via Provisioned throughput to ride out the spike. Set `$MIBPS` a little above the rate the workload needs, not to a fixed figure: the amount is what is billed.

  ```bash
  aws efs update-file-system --file-system-id fs-0123456789abcdef0 \
    --throughput-mode provisioned --provisioned-throughput-in-mibps "$MIBPS"
  ```

  **Risk:** Provisioned throughput is billed for the amount provisioned above the file system's included baseline, used or not; after this change you must wait at least 24 hours before you can switch to Elastic or Bursting or lower the provisioned amount, so do not use it if you mean to apply the Elastic remediation within the day. **Duration:** at least 24 hours, then until traffic subsides or Elastic is adopted. **Verification:** I/O stalls clear; `PermittedThroughput` reflects the provisioned rate.

### Cause Z: Unidentified
**Statement:** The mount failure or hang does not match Causes A–E (e.g. NFS client kernel/module issue, stale `efs-utils`, efs-proxy or stunnel state, regional EFS service event, or a layered firewall outside the SG/NACL path).
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the storage/AWS SME.

  ```bash
  ts=$(date -u +%Y%m%dT%H%M%SZ); out="efs-diag-$ts"; mkdir -p "$out"
  sudo cp -a /var/log/amazon/efs/ "$out/efs-logs" 2>/dev/null
  dmesg | tail -n 200 > "$out/dmesg.txt"
  mount | grep -i efs > "$out/mounts.txt"
  { rpm -q amazon-efs-utils nfs-utils stunnel 2>&1 || dpkg -l amazon-efs-utils nfs-common stunnel4 2>&1; } > "$out/pkgs.txt"
  aws efs describe-file-systems --file-system-id fs-0123456789abcdef0 > "$out/fs.json"
  aws efs describe-mount-targets --file-system-id fs-0123456789abcdef0 > "$out/mt.json"
  tar czf "$out.tgz" "$out"
  ```

  **Risk:** log/diagnostic collection only; no production change. **Duration:** N/A. **Verification:** `efs-diag-*.tgz` produced and attached to the escalation ticket.

## Prevention

- Create a mount target in **every AZ** your clients run in (a One Zone file system has one, in its own AZ: run its clients there); have each mount-target security group admit TCP 2049 from the clients' security group only.
- Enable `enableDnsSupport` and `enableDnsHostnames` on the VPC; forward `*.amazonaws.com` on any custom resolver. Wait 90s after creating a mount target before mounting.
- Prefer `mount -t efs -o tls,iam` (amazon-efs-utils) over raw `mount -t nfs4`; bake `amazon-efs-utils` into the AMI/container image.
- Grant clients only `elasticfilesystem:ClientMount`, and `ClientWrite` where they write; pre-create access-point root directories or set `CreationInfo` (owner UID, GID and permissions) when creating the access point.
- Use **Elastic throughput** for spiky/unpredictable workloads; for Bursting, alarm on CloudWatch `BurstCreditBalance` (a falling Minimum, at a level that leaves time to act) and on `MeteredIOBytes` per second reaching `PermittedThroughput` (metric math).

## Sources

- [Troubleshooting efs mounting](https://docs.aws.amazon.com/efs/latest/ug/troubleshooting-efs-mounting.html) — exact `mount.nfs4` error strings (Connection timed out, access denied, Failed to resolve), missing access-point root directory, AZ-local DNS requirement.
- [Using VPC security groups](https://docs.aws.amazon.com/efs/latest/ug/network-access.html) — inbound and outbound TCP 2049 rules, source = the client security group.
- [Mounting with a DNS name](https://docs.aws.amazon.com/efs/latest/ug/mounting-fs-mount-cmd-dns-name.html) and [with an IP address](https://docs.aws.amazon.com/efs/latest/ug/mounting-fs-mount-cmd-ip-addr.html) — the in-AZ mount target the name needs, VPC DNS settings, 90 s propagation, the raw NFS command.
- [Using IAM to control access](https://docs.aws.amazon.com/efs/latest/ug/iam-access-control-nfs-efs.html) — client actions, default policy, `PolicyNotFound`.
- [Create and delete mount targets](https://docs.aws.amazon.com/efs/latest/ug/manage-fs-access-create-delete-mount-targets.html) — one per AZ, a single one for One Zone.
- [amazon-efs-utils](https://github.com/aws/efs-utils) — mount options (`mounttargetip`, `accesspoint`), `/var/log/amazon/efs/mount.log`, DNS failure message.
- [EFS performance](https://docs.aws.amazon.com/efs/latest/ug/performance.html) — baseline 50 KiBps/GiB, Elastic and Max I/O, how each mode is billed.
- [Fargate unable to mount efs](https://repost.aws/knowledge-center/fargate-unable-to-mount-efs) — security-group inbound TCP 2049 rules, mount target must exist in the client AZ.
- [Ecs problems with efs dns name](https://repost.aws/knowledge-center/ecs-problems-with-efs-dns-name) — DNS resolution fallback to efs-utils, VPC DNS support/hostnames requirement, 90s propagation delay.
- [Efs access points directory access](https://repost.aws/knowledge-center/efs-access-points-directory-access) — access-point root directory and `-o iam`/`-o tls`.
- [Managing throughput](https://docs.aws.amazon.com/efs/latest/ug/managing-throughput.html) — changing the throughput mode, no downtime, the 24-hour wait after a change to Provisioned.
- [Efs metrics](https://docs.aws.amazon.com/efs/latest/ug/efs-metrics.html) — `BurstCreditBalance`, `PermittedThroughput`, `MeteredIOBytes` CloudWatch metrics and interpretation.
- [Efs burst credits](https://repost.aws/knowledge-center/efs-burst-credits) — burst-credit exhaustion drops throughput to baseline; recover via Provisioned/Elastic.
