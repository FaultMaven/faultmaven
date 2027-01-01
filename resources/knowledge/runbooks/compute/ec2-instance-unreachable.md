---
id: "ec2-instance-unreachable"
title: "AWS EC2 Instance Unreachable via SSH or RDP"
domain: compute
service: aws-ec2
symptom_class: [connection_refused, timeout]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [aws, ec2, ssh, rdp, security-group, network-acl, routing, key-pair, ssm]
difficulty: intermediate
---

## Symptom Recognition

- `ssh: connect to host ... port 22: Connection timed out` when connecting to instance
- `ssh: connect to host ... port 22: Connection refused`
- `Permission denied (publickey)` returned immediately after TCP handshake succeeds
- `WARNING: UNPROTECTED PRIVATE KEY FILE!` followed by `Permission denied (publickey)`
- `No route to host` or `Network error: Connection timed out` in PuTTY/SSH clients
- RDP connection to port 3389 times out or is refused on Windows instances
- Instance shows `running` state in EC2 console but remote session cannot be established
- SSH authentication succeeds but the connection closes at once, with no shell prompt
- AWS EC2 instance status checks show `ok`/`ok` yet the instance remains unreachable over the network

## Applicability

Applies to all Amazon EC2 Linux and Windows instances in any AWS region and VPC configuration. Requires AWS CLI v2 with `ec2:Describe*`, `ec2:DescribeSecurityGroupRules`, `ec2:GetConsoleOutput`, and `ssm:DescribeInstanceInformation` permissions; the interventions need the permission for each further action you run (`ssm:StartSession`; `ec2:StopInstances`, `ec2:StartInstances`, `ec2:DetachVolume`, `ec2:AttachVolume`; `ec2:AllocateAddress`, `ec2:AssociateAddress`; `cloudwatch:PutMetricAlarm`). The SSH private key (.pem) for the instance key pair must be available for key-pair-related causes. For Windows instances, substitute SSH (port 22) with RDP (port 3389) throughout. AMI-specific default usernames: `ec2-user` (Amazon Linux, Oracle, FreeBSD; RHEL and SUSE: `ec2-user` or `root`; Fedora: `fedora` or `ec2-user`; CentOS: `centos` or `ec2-user`), `ubuntu` (Ubuntu), `admin` (Debian), `rocky` (Rocky Linux), `bitnami` (Bitnami).

## Diagnostic Steps

### Step 1: Verify instance state and status checks

```bash
aws ec2 describe-instance-status \
  --instance-ids i-0abc123def456789 \
  --include-all-instances \
  --query 'InstanceStatuses[0].{State:InstanceState.Name,System:SystemStatus.Status,Instance:InstanceStatus.Status}' \
  --output table
```

Expected output: `State: running`, `System: ok`, `Instance: ok`. Without `--include-all-instances` only running instances are reported, and a stopped one prints nothing. If the instance is not running, find out who stopped it and why, then start it. If status is `impaired`, proceed to Step 6.

### Step 2: Confirm the instance has a routable public IP address

```bash
aws ec2 describe-instances \
  --instance-ids i-0abc123def456789 \
  --query 'Reservations[0].Instances[0].{PublicIp:PublicIpAddress,PrivateIp:PrivateIpAddress,SubnetId:SubnetId,VpcId:VpcId}' \
  --output table
```

Expected output: `PublicIp` field contains a non-null IP address. A null value means the instance has no public IPv4 address (none auto-assigned and no Elastic IP); it says nothing about the subnet's routing (Step 5).

### Step 3: Check security group inbound rules for SSH/RDP access

```bash
SG_IDS=$(aws ec2 describe-instances \
  --instance-ids i-0abc123def456789 \
  --query 'Reservations[0].Instances[0].SecurityGroups[*].GroupId' \
  --output text)

for SG in $SG_IDS; do
  echo "=== Security Group: $SG ==="
  aws ec2 describe-security-group-rules \
    --filters "Name=group-id,Values=$SG" \
    --query 'SecurityGroupRules[?IsEgress==`false`].{Port:FromPort,ToPort:ToPort,Protocol:IpProtocol,Source:CidrIpv4,SourceGroup:ReferencedGroupInfo.GroupId,PrefixList:PrefixListId}' \
    --output table
done
```

Expected output: A rule with `Port: 22` (or `3389` for RDP), `Protocol: tcp`, and a `Source` CIDR that includes your current public IP address. A port range that contains 22, or `Protocol: -1` (all protocols), allows it too. A rule whose source is another security group or a prefix list shows `None` under `Source`.

### Step 4: Verify network ACL allows SSH traffic (inbound and outbound ephemeral)

```bash
SUBNET=$(aws ec2 describe-instances \
  --instance-ids i-0abc123def456789 \
  --query 'Reservations[0].Instances[0].SubnetId' \
  --output text)

NACL=$(aws ec2 describe-network-acls \
  --filters "Name=association.subnet-id,Values=$SUBNET" \
  --query 'NetworkAcls[0].NetworkAclId' \
  --output text)

echo "=== Inbound Rules ==="
aws ec2 describe-network-acls --network-acl-ids "$NACL" \
  --query 'NetworkAcls[0].Entries[?Egress==`false`].{Rule:RuleNumber,Action:RuleAction,Protocol:Protocol,Port:PortRange,CIDR:CidrBlock}' \
  --output table

echo "=== Outbound Rules ==="
aws ec2 describe-network-acls --network-acl-ids "$NACL" \
  --query 'NetworkAcls[0].Entries[?Egress==`true`].{Rule:RuleNumber,Action:RuleAction,Protocol:Protocol,Port:PortRange,CIDR:CidrBlock}' \
  --output table
```

Expected output: Inbound — an ALLOW rule for TCP port 22 from your source CIDR with a lower rule number than any DENY for the same range. Outbound — an ALLOW rule for TCP ports 1024–65535 to your CIDR. `Protocol` prints a number: `6` is TCP, `-1` is all protocols (and then all ports).

### Step 5: Confirm route table has an internet gateway route

```bash
SUBNET=$(aws ec2 describe-instances \
  --instance-ids i-0abc123def456789 \
  --query 'Reservations[0].Instances[0].SubnetId' \
  --output text)

aws ec2 describe-route-tables \
  --filters "Name=association.subnet-id,Values=$SUBNET" \
  --query 'RouteTables[0].Routes[*].{Destination:DestinationCidrBlock,Target:GatewayId,State:State}' \
  --output table
```

Expected output: A route with `Destination: 0.0.0.0/0`, `Target: igw-xxxxxxxx`, and `State: active`. An empty table or `None` does not mean the route is missing: the `association.subnet-id` filter returns nothing for a subnet with no explicit association, which uses the VPC's main route table. Re-run with `--filters "Name=vpc-id,Values=<VpcId>" "Name=association.main,Values=true"` and read that table instead.

### Step 6: Read console output for OS-level boot and sshd errors

```bash
aws ec2 get-console-output \
  --instance-id i-0abc123def456789 \
  --latest \
  --output text | tail -80
```

Expected output: Boot sequence ending with a login prompt or `sshd` start confirmation such as `Started OpenBSD Secure Shell server`. Kernel panics, filesystem mount failures, or `sshd: error` lines indicate OS-level causes. `--latest` is supported only on Nitro-based instances; on other instance types drop it and read the buffered output. For Windows instances the output is the last three system event log errors, not a boot log.

### Step 7: Test SSH verbosely to isolate handshake failure point

```bash
ssh -vvv -i /path/to/key.pem \
  -o ConnectTimeout=15 \
  ec2-user@<EC2_PUBLIC_IP> 2>&1 | head -80
```

Expected output: Verbose lines progressing through key exchange and authentication. Stalling at `Connecting to...` means network-level block. Reaching `Permission denied (publickey)` means the network is reachable but auth fails. If SSH reports a changed host key, confirm that a change was expected (a new public IP can cause it) and verify the fingerprint before you go on; do not turn the check off.

### Step 8: Verify key pair name and private key file permissions

```bash
# Confirm which key pair the instance expects
aws ec2 describe-instances \
  --instance-ids i-0abc123def456789 \
  --query 'Reservations[0].Instances[0].KeyName' \
  --output text

# Check local key file permissions (must be 400 or 600)
ls -la /path/to/key.pem
```

Expected output: Key name matches the file you are using. File permissions show `-r--------` (400) or `-rw-------` (600). Permissions of `0777` or group/other readable trigger `WARNING: UNPROTECTED PRIVATE KEY FILE!` and SSH ignores the key.

## Causes

### Cause A: Security group missing inbound SSH/RDP rule for source IP

**Statement:** The EC2 instance's security group has no inbound rule permitting TCP port 22 (or 3389) from the operator's current public IP address.

**Chain:**
- root: Security group lacks an inbound ALLOW rule for TCP 22/3389 from the operator's public IP.
- s1: Inbound SYN packets that no rule allows are dropped before they reach the instance.
- s2: No TCP SYN-ACK is returned, so the client's connection attempt never completes.
- D: SSH/RDP connection times out though the instance is running (Symptom Recognition).

**Indicators:**
- root: [Step 3] No inbound rule covers TCP 22 (or 3389) for the operator's current IP: none has a port range that contains it, or `Protocol: -1`, with a source that contains that address.
- s2: [Symptom] Connection times out (not refused) — the packet is dropped, not rejected.

**Interventions:**
- **mitigation** (root): Ask the owner of the security group to allow TCP 22 (3389 for RDP) from the operator's current public IPv4 address only. This runbook gives no command that opens a security group: an inbound rule changes who can reach every resource that uses the group, and the group's owner decides it. Hand them the evidence below.

  ```bash
  # Read-only: the address to allow (as a /32) and the groups on the instance
  curl -s https://checkip.amazonaws.com
  aws ec2 describe-instances \
    --instance-ids i-0abc123def456789 \
    --query 'Reservations[0].Instances[0].SecurityGroups[*].GroupId' \
    --output text
  ```

  **Risk:** A source of `0.0.0.0/0` exposes the port to the internet; a single address that is not static stops matching when it changes. **Duration:** Rule changes are applied automatically to all resources associated with the group. **Verification:** Re-run Step 3; the rule appears, then `ssh -o ConnectTimeout=10 -i key.pem ec2-user@<IP> echo OK` prints `OK`.
- **remediation** (root): Have the owner of the VPC's security policy replace per-operator rules with one reviewed rule set, managed in IaC: SSH allowed only from the corporate CIDR, or only from a bastion's security group. This runbook gives no command that creates or opens a security group; the source range is the owner's decision.

  **Verification:** Re-run Step 3 to read the rule that now applies; then `ssh -o ConnectTimeout=10 -i key.pem ec2-user@<IP> echo OK` prints `OK`.

### Cause B: Network ACL DENY rule blocks SSH before security group is evaluated

**Statement:** A subnet-level network ACL has a DENY rule with a lower number than the SSH ALLOW, or lacks the outbound ephemeral-port ALLOW required for response traffic.

**Chain:**
- root: A subnet NACL has a lower-numbered DENY than the port-22 ALLOW, or no outbound ALLOW for ports 1024–65535.
- s1: Stateless NACL evaluation in ascending order matches the DENY first, or response packets find no outbound ALLOW.
- s2: The TCP handshake is silently dropped or the SSH response stream is cut.
- D: Connection times out identically to a security group miss, even after SG is confirmed open (Symptom Recognition).

**Indicators:**
- root: [Step 4] Inbound rules show a DENY with rule number lower than the ALLOW for port 22, OR outbound rules have no ALLOW for ports 1024–65535.
- s2: [Symptom] Timeout persists even after confirming security group allows port 22.

**Interventions:**
- **mitigation** (root): Ask the owner of the subnet's network ACL to add an inbound ALLOW for TCP 22 from the operator's address, numbered below the DENY that matches it, and an outbound ALLOW for TCP 1024–65535 to that address. This runbook gives no command that adds a network ACL allow rule: it overrides a DENY somebody placed, and the ACL's owner decides it. Hand them the Step 4 output (both directions) and the ACL ID.

  **Risk:** A network ACL can be associated with several subnets, and a rule applies to all of them. Rules are evaluated from the lowest number and the first match is applied, so an ALLOW below a DENY overrides it for the traffic it matches. An entry cannot be modified afterwards, only replaced or deleted. **Duration:** As long as the owner's change takes. **Verification:** Re-run Step 4 and confirm no lower-numbered DENY precedes the ALLOW; then SSH completes.
- **remediation** (root): Have the ACL's owner codify the NACL rules in IaC (Terraform/CloudFormation) so that unreviewed manual changes do not recur. This runbook gives no command that changes a network ACL.

  **Verification:** Re-run Step 4 and confirm no lower-numbered DENY precedes the ALLOW. Then attempt SSH connection.

### Cause C: Subnet route table missing internet gateway route (private subnet)

**Statement:** The instance's subnet has no `0.0.0.0/0` route to an internet gateway, making the subnet private and the instance unreachable from the internet even with a public IP.

**Chain:**
- root: The subnet route table has no `0.0.0.0/0` route targeting an internet gateway (IGW).
- s1: Traffic from the internet has no path to the instance.
- s2: Return traffic has no internet-facing path either, so the TCP handshake never completes.
- D: Connection times out though a public IP is assigned (Symptom Recognition).

**Indicators:**
- root: [Step 5] The subnet's route table (the VPC's main route table when Step 5's filter returns nothing) has no route with `Destination: 0.0.0.0/0` and `Target: igw-*`.
- s2: [Step 2] Instance has a public IP assigned (non-null `PublicIp`) yet connections time out.

**Interventions:**
- **mitigation** (s1): Reach the instance via SSM Session Manager, which needs no inbound path from the internet.

  ```bash
  aws ssm start-session --target i-0abc123def456789
  ```

  **Risk:** No change to the broken routing. Needs the SSM agent, its instance profile, the local Session Manager plugin, and HTTPS (443) from the instance to the Systems Manager endpoints: with no internet route that means a NAT route or VPC interface endpoints. **Duration:** Immediate when those hold. **Verification:** The SSM session opens an interactive shell on the instance.
- **remediation** (root): the fix is a `0.0.0.0/0` route to the VPC's internet gateway on the subnet's route table. That route makes a private subnet public, so this runbook gives no command that creates, replaces or deletes a route or attaches a gateway: the VPC's network owner decides it and makes the change. Hand them the output below.

  ```bash
  # Read-only. Attached internet gateway (none: the VPC has no internet gateway yet)
  aws ec2 describe-internet-gateways \
    --filters "Name=attachment.vpc-id,Values=vpc-abc123" \
    --query 'InternetGateways[].InternetGatewayId' --output text
  # Route table, its subnets and routes. Empty: the VPC's main table, shared by all subnets
  # without their own; use --filters Name=vpc-id,Values=vpc-abc123 Name=association.main,Values=true
  aws ec2 describe-route-tables \
    --filters "Name=association.subnet-id,Values=subnet-abc123" \
    --query 'RouteTables[].{Id:RouteTableId,Subnets:Associations[].SubnetId,Routes:Routes[].DestinationCidrBlock}'
  ```

  **Risk:** the commands only read. With the route, every resource with a public IPv4 address in every subnet on that route table becomes reachable from the internet where security groups and network ACLs allow it; replacing an existing `0.0.0.0/0` route (e.g. to a NAT gateway) cuts those subnets' outbound path. **Verification:** after the owner's change, Step 5 shows `0.0.0.0/0 → igw-*` with `State: active`; then attempt SSH.

### Cause D: Instance has no public IP address (non-Elastic IP lost on stop/start)

**Statement:** The instance was stopped and restarted, releasing its non-Elastic public IP without reassignment, leaving it reachable only by its private IP.

**Chain:**
- root: A stop/start cycle released the instance's auto-assigned public IP and no new one was assigned (the instance is not configured to receive one, or it has a secondary network interface).
- s1: The instance now has only a private IP, with no internet-routable address.
- s2: External SSH/RDP clients have no public address to connect to.
- D: The instance is unreachable from the internet after a stop/start (Symptom Recognition).

**Indicators:**
- root: [Step 2] `PublicIp` field is null in `describe-instances` output.
- s2: [Symptom] Instance was reachable before a stop/start operation and is now unreachable. If `PublicIp` is non-null but differs from the address in use, the address only changed: connect to the new one.

**Interventions:**
- **mitigation** (s1): Reach the instance via SSM Session Manager, which needs no public IP.

  ```bash
  # Immediate access via SSM (no public IP required)
  aws ssm start-session --target i-0abc123def456789
  ```

  **Risk:** Low; SSM does not assign an address and leaves the instance private. It works only if the agent is running, the instance profile allows it, the Session Manager plugin is installed locally, and the instance has HTTPS (443) outbound to the Systems Manager endpoints: without a public IP that means a NAT route or VPC interface endpoints. **Duration:** Immediate when those hold. **Verification:** The SSM session opens an interactive shell on the instance.
- **remediation** (root): Allocate and associate an Elastic IP for stable persistent addressing. **Precondition:** the instance's owner confirms that it is meant to be reachable from the internet, and Step 2 shows no `PublicIp`.

  ```bash
  EIP_ALLOC=$(aws ec2 allocate-address \
    --domain vpc \
    --query 'AllocationId' \
    --output text)
  aws ec2 associate-address \
    --instance-id i-0abc123def456789 \
    --allocation-id "$EIP_ALLOC"
  echo "Allocation ID: $EIP_ALLOC"
  ```

  **Risk:** An Elastic IP gives the instance an address that the internet can reach wherever the subnet has an internet gateway route and the security groups allow; it is charged while allocated, and an auto-assigned public address is released for good when it is associated. **Verification:** Re-run Step 2 — `PublicIp` should now show the Elastic IP. Attempt SSH to that IP. Rollback: `aws ec2 disassociate-address --association-id eipassoc-ID && aws ec2 release-address --allocation-id eipalloc-ID`.

### Cause E: Wrong SSH key file or wrong AMI username

**Statement:** SSH authentication fails because the private key does not match the instance's authorized key, or the AMI default username is wrong.

**Chain:**
- root: The operator uses the wrong `.pem` key file or wrong AMI default username for the instance.
- s1: The SSH client offers a key that matches no authorized key of that user.
- s2: The server rejects authentication immediately after a successful key exchange.
- D: `Permission denied (publickey)` is returned though the network path is fine (Symptom Recognition).

**Indicators:**
- s2: [Step 7] Verbose output shows `Permission denied (publickey)` after key exchange succeeds (network path is fine).
- root: [Step 8] Key pair name in console does not match the filename of the `.pem` file being used.

**Interventions:**
- **mitigation** (root): Confirm the expected key pair name and retry with the correct key and username.

  ```bash
  aws ec2 describe-instances --instance-ids i-0abc123def456789 \
    --query 'Reservations[0].Instances[0].KeyName' --output text
  # ubuntu for Ubuntu, admin for Debian, ec2-user for Amazon Linux
  ssh -i /path/to/correct-key.pem ubuntu@<EC2_PUBLIC_IP>
  ```

  **Risk:** Low; nothing on the instance changes. **Duration:** Immediate. **Verification:** SSH reaches a shell prompt.
- **remediation** (root): If the key is lost, a new key has to be authorized on the instance. This runbook gives no command that adds or replaces a key in `authorized_keys`: it changes who can log in to the instance, and the instance's owner decides it and whose key it is. Hand them the output below.

  ```bash
  # Read-only: key pair name, root volume type (the procedure needs ebs), root device name, zone
  aws ec2 describe-instances --instance-ids i-0abc123def456789 --output table \
    --query 'Reservations[0].Instances[0].{Key:KeyName,RootType:RootDeviceType,RootDevice:RootDeviceName,AZ:Placement.AvailabilityZone}'
  ```

  AWS's procedure ("I've lost my private key", first Source) is for an EBS root volume only: stop the instance, detach the root volume and wait until it is `available`, attach and mount it on a temporary instance in the same Availability Zone, write the new public key to the user's `authorized_keys`, unmount, and reattach the volume under the same root device name, or the instance cannot start.

  **Risk:** The stop is downtime, loses instance store data, changes an auto-assigned public IP, and makes an Auto Scaling group replace the instance. AWS's `cp` overwrites the user's `authorized_keys`, so every other key in it stops working; appending instead leaves the lost key valid. Whoever holds the new private key can log in as that user. **Verification:** `ssh -i /path/to/new-key.pem ec2-user@<IP> echo OK` prints `OK` (read the address again with Step 2).

### Cause F: Private key file has insecure permissions (SSH ignores it)

**Statement:** The SSH client refuses to use the private key because its filesystem permissions allow group/other read access, triggering the `UNPROTECTED PRIVATE KEY FILE` error.

**Chain:**
- root: The local `.pem` file has permissions wider than 0600 (group or other can read it).
- s1: OpenSSH's permission check prints the warning and ignores the key file.
- s2: With no usable key offered, authentication fails immediately.
- D: SSH prints `UNPROTECTED PRIVATE KEY FILE!` then `Permission denied (publickey)` (Symptom Recognition).

**Indicators:**
- root: [Step 8] `ls -la` on the key file shows group or other read/write bits set.
- s1: [Step 7] Output contains `WARNING: UNPROTECTED PRIVATE KEY FILE!` and shows permissions like `0644` or `0777`.

**Interventions:**
- **remediation** (root): Restrict the key file to owner-read-only.

  ```bash
  chmod 400 /path/to/key.pem
  ssh -i /path/to/key.pem ec2-user@<EC2_PUBLIC_IP>
  ```

  **Verification:** `ls -la /path/to/key.pem` shows `-r--------` (400). SSH connects without the unprotected key warning.

### Cause G: SSH daemon not running or crashed inside the OS

**Statement:** The `sshd` daemon failed to start or crashed inside the guest OS, so the kernel rejects port-22 connections at the network layer, producing `Connection refused`.

**Chain:**
- root: A bad `sshd_config`, failed systemd unit, or removed SSH package leaves `sshd` (unit `ssh` on Ubuntu) stopped or crashed inside the OS.
- s1: Nothing listens on port 22, so the kernel returns a TCP RST to incoming SYNs.
- D: SSH fails immediately with `Connection refused` (not a timeout) (Symptom Recognition).

**Indicators:**
- s1: [Step 7] Connection is immediately refused (`Connection refused` within 1 second, not a timeout).
- root: [Step 6] Console output shows `sshd.service: Main process exited`, `Failed to start OpenBSD Secure Shell server`, or missing sshd startup lines.

**Interventions:**
- **mitigation** (root): Access via SSM, test the configuration, then start and enable the service.

  ```bash
  aws ssm start-session --target i-0abc123def456789
  # Inside the session (the unit is ssh, not sshd, on Ubuntu):
  # sudo sshd -t                     # prints nothing when the configuration is valid
  # sudo systemctl status sshd
  # sudo systemctl start sshd
  # sudo systemctl enable sshd
  ```

  **Risk:** Low; starting and enabling the service changes nothing else on the instance. Needs a working SSM session (agent, instance profile, HTTPS outbound to the Systems Manager endpoints). **Duration:** Immediate if SSM is available; the rescue procedure in the remediation takes longer and stops the instance. **Verification:** Via SSM, `sudo systemctl status sshd` shows `active (running)`.
- **remediation** (root): Repair what Step 6 or `sshd -t` reports: in the SSM session, or, without SSM, through a rescue instance. For the rescue: note the root device name and volume, stop the instance, detach the root volume and wait until it is `available`, attach it to an instance in the same Availability Zone and mount it. Afterwards unmount it and reattach it under the same root device name, or the instance cannot start.

  ```bash
  # On the rescue instance, with the root volume mounted on /mnt/rescue:
  sudo cp -p /mnt/rescue/etc/ssh/sshd_config /mnt/rescue/etc/ssh/sshd_config.bak
  sudo sshd -t -f /mnt/rescue/etc/ssh/sshd_config
  # Fix only the lines reported, and run the test again before you unmount. Run here, the test reads
  # this instance's own host keys and its own /etc/ssh for Include lines, not the volume's
  ```

  **Risk:** The rescue needs an EBS root volume and means downtime: the stop loses instance store data, changes an auto-assigned public IP, and makes an Auto Scaling group replace the instance. Undo the edit with the `.bak` file. **Verification:** SSH connects without `Connection refused`.

### Cause H: Root filesystem full, blocking sshd session spawning

**Statement:** The instance's root filesystem has reached 100% capacity, which can keep `sshd`, PAM or the shell from writing the files a new session needs.

**Chain:**
- root: The root filesystem is at 100% capacity (`ENOSPC` on writes to `/tmp` or `/var`).
- s1: Session setup (`sshd`, PAM or shell init) can abort when it cannot write its files; no vendor page says so.
- s2: The TCP connection is accepted and the key may be accepted, but the session immediately closes with no shell.
- D: New SSH connections fail immediately (`Connection closed`/rapid disconnect) (Symptom Recognition).

**Indicators:**
- root: [Step 6] Console output shows `No space left on device` or similar; confirm with `df -h /` at 100% (via SSM or the serial console). Rule of thumb: no AWS page ties a full disk to failed logins.
- s2: [Step 7] Authentication succeeds (key accepted) but session immediately closes without a shell prompt.

**Interventions:**
- **mitigation** (root): Access via SSM, find what fills the disk, and free space. **Precondition:** you have seen the files below, copied off what the investigation needs (what filled the disk is usually in those logs), and the owner of the data agrees to the loss; otherwise delete nothing.

  ```bash
  aws ssm start-session --target i-0abc123def456789
  # Inside the session, read only:
  # df -h /
  # sudo sh -c 'du -xsh /var/log/*' | sort -rh | head -10
  # journalctl --disk-usage
  # sudo sh -c 'ls -ltr /var/log/journal/*/'        # oldest first
  # Deletes archived journal files from that list, oldest first, until they use less than 500M:
  # sudo journalctl --vacuum-size=500M
  # Empties one named log file from the list above:
  # sudo truncate -s 0 /var/log/<file>
  ```

  **Risk:** `truncate -s 0` destroys the file's contents and `journalctl --vacuum-size` deletes archived journal files; neither can be undone. Needs a working SSM session. **Duration:** Immediate via SSM. **Verification:** `df -h /` shows below 85% usage and SSH reaches a shell prompt; if not, the disk was not the cause (Cause Z).
- **remediation** (root): Enable log rotation for the files that grew, and set a disk alarm (needs the CloudWatch agent on the instance).

  ```bash
  # --dimensions must equal the set the agent publishes; read it first:
  aws cloudwatch list-metrics --namespace CWAgent --metric-name disk_used_percent
  # Overwrites an existing alarm with this name
  aws cloudwatch put-metric-alarm \
    --alarm-name ec2-disk-full-i-0abc123def456789 \
    --metric-name disk_used_percent --namespace CWAgent \
    --dimensions Name=InstanceId,Value=i-0abc123def456789 Name=path,Value=/ \
    --statistic Average --period 300 --threshold 85 \
    --comparison-operator GreaterThanThreshold --evaluation-periods 2 \
    --alarm-actions arn:aws:sns:us-east-1:123456789012:alerts
  ```

  **Verification:** `df -h /` stays below 85% and the alarm leaves `INSUFFICIENT_DATA`.

### Cause Z: Unidentified

**Statement:** The EC2 instance remains unreachable after ruling out security groups, NACLs, routing, public IP, key pair, sshd status, and disk space.

**Chain:**
- root: An undiagnosed condition (OS firewall, CPU saturation, corrupted `authorized_keys`, or host hardware failure) blocks the connection.
- D: The instance stays unreachable despite all prior steps returning expected results (Symptom Recognition).

**Indicators:**
- root: [Default] All prior diagnostic steps returned expected results but SSH still fails.

**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot via SSM (OS firewall, authorized_keys, CPU load) and escalate to the SME / AWS Support.

  ```bash
  # Access via SSM to investigate further
  aws ssm start-session --target i-0abc123def456789

  # Inside SSM: check OS firewall
  # sudo iptables -L INPUT -n --line-numbers
  # sudo firewall-cmd --list-all

  # Check authorized_keys ownership and permissions
  # ls -la ~/.ssh/authorized_keys

  # Check CPU load
  # uptime
  # top -bn1 | head -5
  ```

  **Risk:** Low for the SSM session, which reads only. A stop/start is not: it is downtime, data on instance store volumes is lost, an auto-assigned public IPv4 address changes (an Elastic IP stays), and an Auto Scaling group replaces a stopped instance. It needs an EBS root volume and the agreement of the instance's owner. **Duration:** Immediate if SSM agent is running; if SSM is also unavailable, stop/start the instance, which typically migrates it to a new host (resolves host hardware failures). **Verification:** Open an AWS Support case referencing the instance ID, AZ, and Step 6 console output; or after stop/start, read the new address with Step 2 and `ssh -i key.pem ec2-user@<IP> 'echo OK; uptime'` returns `OK` and an uptime line.

## Prevention

**Use AWS Systems Manager Session Manager as primary instance access method.** Session Manager provides interactive shell access without inbound ports, key pairs, or bastion hosts. The instance role needs the permissions of the `AmazonSSMManagedInstanceCore` policy, which the owner of the role grants, and the instance needs HTTPS (443) outbound to the Systems Manager endpoints; SSM agent is pre-installed on Amazon Linux 2/2023 and Windows AMIs. Access then no longer depends on inbound security group rules or key pairs.

```bash
# Verify SSM agent is reachable before closing SSH access
aws ssm describe-instance-information \
  --filters "Key=InstanceIds,Values=i-0abc123def456789" \
  --query 'InstanceInformationList[0].PingStatus' \
  --output text
# Should return: Online
```

**Use Elastic IPs for instances that are stopped and restarted.** Auto-assigned public IPs are released on every stop, and a start normally assigns a different one. Allocate an Elastic IP and associate it at launch time for any instance requiring a stable address. Elastic IPs are charged while allocated.

**Enforce SSH key hygiene with EC2 Instance Connect.** `aws ec2-instance-connect send-ssh-public-key` pushes a public key to the instance for one user; the key remains for 60 seconds, so no long-lived key pair file has to be kept. You then connect with SSH from your own address, which the security group must allow; allowing the EC2 Instance Connect prefix list instead is for connections made from the EC2 console.

**Monitor disk usage with CloudWatch Agent.** The built-in EC2 `StatusCheckFailed` metric does not detect full filesystems. Install the CloudWatch Agent to collect `disk_used_percent` and create an alarm at 85% to alert before SSH is impacted.

```bash
# Requires the CloudWatch agent. --dimensions must equal the set it publishes; read it with:
# aws cloudwatch list-metrics --namespace CWAgent --metric-name disk_used_percent
# An existing alarm with this name is overwritten; add --alarm-actions to be notified.
aws cloudwatch put-metric-alarm \
  --alarm-name "ec2-disk-85pct" \
  --metric-name "disk_used_percent" \
  --namespace "CWAgent" \
  --dimensions Name=InstanceId,Value=i-0abc123def456789 Name=path,Value=/ \
  --statistic Average \
  --period 300 \
  --threshold 85 \
  --comparison-operator GreaterThanOrEqualToThreshold \
  --evaluation-periods 1
```

**Manage security group changes through IaC.** Use Terraform or AWS CloudFormation to manage security group rules. This prevents accidental rule deletion during security audits and provides a change history for diagnosing sudden connectivity loss.

**Set up a `StatusCheckFailed` CloudWatch alarm.** Create an alarm on the `StatusCheckFailed_System` metric with automatic recovery action (`arn:aws:automate:<region>:ec2:recover`) to migrate impaired instances to healthy hosts automatically. This recovery restarts the instance: what is in memory and data on instance store volumes is lost.

## Sources

- [AWS EC2: Troubleshoot Connecting to Your Linux Instance](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/TroubleshootingInstancesConnecting.html) — Primary source: all common connection error messages, security group verification steps, key pair recovery procedure, AMI username table, NACL requirements.
- [AWS EC2: Troubleshooting Overview](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/TroubleshootingInstances.html) — EC2 troubleshooting topic index; supplemental context on status checks and instance health.
- [AWS Systems Manager Session Manager](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager.html) — Session Manager requirements, IAM policy needs, CLI usage, and port-free access model used throughout mitigation and prevention sections.
- [AWS EC2: How EC2 instance stop and start works](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/how-ec2-instance-stop-start-works.html) — what a stop loses, when a new public address is assigned, Auto Scaling behavior.
- [Amazon VPC: Internet gateways](https://docs.aws.amazon.com/vpc/latest/userguide/VPC_Internet_Gateway.html) — public and private subnets, the default route (Cause C).
- [Amazon VPC: Network ACLs](https://docs.aws.amazon.com/vpc/latest/userguide/vpc-network-acls.html) and [Security group rules](https://docs.aws.amazon.com/vpc/latest/userguide/security-group-rules.html) — rule order, statelessness, when changes apply (Causes A, B).
- [describe-route-tables](https://docs.aws.amazon.com/cli/latest/reference/ec2/describe-route-tables.html) — AWS CLI Command Reference: implicit association with the main route table (Step 5).
- [AWS Systems Manager: Session Manager prerequisites](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-prerequisites.html) — endpoints, plugin, instance permissions.
- [AWS EC2: Elastic IP addresses](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/elastic-ip-addresses-eip.html) — charges, release of the previous public address (Cause D).
- [Metrics collected by the CloudWatch agent](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/metrics-collected-by-CloudWatch-agent.html) — `disk_used_percent`, namespace `CWAgent` (Cause H).
- [journalctl(1)](https://man7.org/linux/man-pages/man1/journalctl.1.html), [truncate(1)](https://man7.org/linux/man-pages/man1/truncate.1.html) and [sshd(8)](https://man7.org/linux/man-pages/man8/sshd.8.html) — what `--vacuum-size` and `-s 0` remove; `sshd -t`.
