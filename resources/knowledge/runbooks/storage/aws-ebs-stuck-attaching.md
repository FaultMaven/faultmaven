---
id: "aws-ebs-stuck-attaching"
title: "AWS EBS Volume Stuck Attaching or Detaching"
domain: storage
service: aws-ec2
symptom_class: [service_unavailable]
severity: high
scope: global
version: "2.0.3"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [aws, ebs, volume, attaching, detaching, stuck, ec2, nvme, nitro, force-detach]
difficulty: intermediate
---

## Symptom Recognition

- `aws ec2 describe-volumes` shows attachment `State: "attaching"` or `State: "detaching"` (or `State: "busy"`) for more than 5 minutes with no transition
- Volume state remains `in-use` despite a detach API call completing without error
- Instance is inaccessible or application fails because a data volume did not attach within the expected 30–60 second window
- CloudWatch `VolumeQueueLength` spikes on the affected volume while I/O requests queue behind the stuck operation
- Automation reports `RequestLimitExceeded` on `AttachVolume` or `DetachVolume` calls, and the volumes stay `available` (or attached) instead of changing state

## Applicability

Applies to all AWS accounts using Amazon EBS volumes (gp2, gp3, io1, io2, st1, sc1) attached to EC2 instances. Requires IAM permissions: `ec2:DescribeVolumes`, `ec2:DescribeInstances`, `ec2:DescribeInstanceStatus`, `ec2:DetachVolume`, `ec2:AttachVolume`, `cloudtrail:LookupEvents`, and the permission for each further EC2 action you run (console output, snapshot, image, reboot, stop, start, terminate). OS-level steps require SSH or AWS Systems Manager Session Manager access to the instance. Affects all instance families; NVMe-specific steps apply to Nitro-based instances only (C5, M5, R5, T3, and later).

## Diagnostic Steps

### Step 1: Confirm volume and attachment state

```bash
aws ec2 describe-volumes --volume-ids vol-0123456789abcdef0 \
  --query 'Volumes[].{VolumeId:VolumeId,VolumeState:State,AZ:AvailabilityZone,Attachments:Attachments[].{InstanceId:InstanceId,Device:Device,AttachState:State,AttachTime:AttachTime}}' \
  --output json
```

Expected output: `AttachState` is `attaching`, `detaching`, or `busy`; an `attaching` volume whose `AttachTime` is more than 5 minutes in the past is stuck (rule of thumb). `AttachTime` is when the attachment was initiated, so for a detach take the time of the `DetachVolume` event in Step 6 instead.

### Step 2: Check EC2 instance system status

```bash
aws ec2 describe-instance-status --instance-ids i-0123456789abcdef0 --include-all-instances \
  --query 'InstanceStatuses[].{InstanceState:InstanceState.Name,SystemCheck:SystemStatus.Status,InstanceCheck:InstanceStatus.Status,Events:Events}'
```

Expected output: `running` state with both checks `ok`. Without `--include-all-instances` only running instances are returned, so a stopped instance gives an empty list. `impaired` on `SystemCheck` points to the systems that support the instance (hardware, network); `impaired` on `InstanceCheck` points to a problem inside the instance.

### Step 3: Check OS-level mount and open file handles (stuck detaching)

```bash
# Via SSH or SSM Session Manager on the instance
lsblk
mount | grep -E 'xvdf|nvme1'

lsof +D /mnt/data
fuser -vm /mnt/data
```

Expected output: if `lsblk` shows the device as mounted or `lsof`/`fuser` lists active PIDs, the filesystem is still in use — detachment cannot complete until those are cleared.

### Step 4: Retrieve OS console output for shutdown or I/O errors

```bash
aws ec2 get-console-output --instance-id i-0123456789abcdef0 \
  --query 'Output' --output text | tail -100
```

Expected output: look for kernel I/O errors (`blk_update_request`, `I/O error`), NVMe timeout messages (`nvme: I/O timeout`), or shutdown stalls (`A stop job is running`) that explain why the volume operation does not complete.

### Step 5: Verify NVMe device mapping on Nitro instances

```bash
# On the instance (Nitro only — C5, M5, R5, T3, etc.)
sudo nvme list
sudo nvme id-ctrl /dev/nvme1n1 | grep -i sn
```

Expected output: `nvme list` shows volumes with their serial numbers (the volume ID without the hyphen: `vol0123456789abcdef0` for `vol-0123456789abcdef0`). A missing entry means the operating system does not see the volume.

### Step 6: Check CloudTrail for the original API call and errors

```bash
aws cloudtrail lookup-events \
  --lookup-attributes AttributeKey=ResourceName,AttributeValue=vol-0123456789abcdef0 \
  --start-time "$(date -u -d '2 hours ago' +%Y-%m-%dT%H:%M:%SZ)" \
  --query 'Events[].{Time:EventTime,Name:EventName,ErrorCode:CloudTrailEvent}' \
  --output json
```

Expected output: `AttachVolume` or `DetachVolume` events; inspect the `CloudTrailEvent` JSON for `errorCode` and `errorMessage` fields that reveal the API-layer cause: a device name already in use (`InvalidParameterValue`), throttling (`RequestLimitExceeded`), or the instance's volume limit (`AttachmentLimitExceeded`: detach a volume or use a larger instance type).

## Causes

### Cause A: Filesystem still mounted when detach was requested

**Statement:** A detach requested while the volume's filesystem is still mounted on a reachable instance leaves the attachment in `busy` or `detaching` until the volume is unmounted, force-detached or the instance is rebooted.

**Chain:**
- root: The filesystem on the EBS device is still mounted when `DetachVolume` is called.
- s1: Processes with open files on it keep the filesystem busy, so it cannot be unmounted.
- D: The volume stays stuck in `detaching`/`busy` past the expected window (Symptom Recognition).

**Indicators:**
- root: [Step 3] `mount | grep` shows the device is still mounted (e.g., `/dev/xvdf on /mnt/data type xfs`)
- s1: [Step 3] `lsof +D /mnt/data` or `fuser -vm /mnt/data` lists active PIDs with open file handles
- D: [Step 1] `AttachState` is `detaching` or `busy`, with the `DetachVolume` event (Step 6) more than 5 minutes old

**Interventions:**
- **remediation** (root): Stop the applications that use the volume, unmount it, and only then detach. Make this sequence mandatory in all tooling. If a detach is already pending, the unmount is what lets it finish.

  ```bash
  sudo umount /mnt/data   # fails with "target is busy" while files are open
  # Only if Step 1 no longer shows a detach in progress:
  aws ec2 detach-volume --volume-id vol-0123456789abcdef0
  ```

  **Verification:** `aws ec2 describe-volumes --volume-ids vol-0123456789abcdef0 --query 'Volumes[].State'` returns `"available"`.
- **mitigation** (s1): Kill the processes that hold the filesystem, then unmount. **Precondition:** you have read the process list and every process on it may be killed; stop databases with their own shutdown command first.

  ```bash
  sudo fuser -v -M -m /mnt/data    # list; -M refuses if the path is not a mount point
  sudo fuser -k -M -m /mnt/data    # sends SIGKILL to every process listed
  sudo umount /mnt/data
  ```

  **Risk:** SIGKILL gives the processes no chance to save: data they have not yet written is lost, and this cannot be undone. Without `-M`, a path that is no longer a mount point would match every process on the filesystem that holds it, such as the root filesystem. **Duration:** Immediate after a successful unmount. **Verification:** `mount | grep /mnt/data` returns nothing and `describe-volumes` shows the volume reaching `available`.

---

### Cause B: Impaired host under the instance

**Statement:** The systems that host the EC2 instance are impaired (failed system status check), and volume attach or detach operations on it do not complete.

**Chain:**
- root: The hardware or network that supports the instance is impaired, failing the system status check.
- s1: I/O and volume operations on that host do not complete.
- D: The volume remains in `attaching`/`detaching` (Symptom Recognition).

**Indicators:**
- root: [Step 2] `SystemCheck` shows `impaired`
- root: [Step 2] `Events` lists an `instance-retirement` event (AWS has detected irreparable failure of the underlying hardware)
- s1: [Step 4] Console output shows NVMe or block I/O timeouts

**Interventions:**
- **remediation** (root): Stop the instance and start it again with the mitigation below; this also answers a scheduled retirement. Replace the instance only if it cannot be started again and the owner of its data agrees; if not, do not terminate it. **Precondition:** it is stopped, the AMI is `available`, and every volume to keep shows `DeleteOnTermination: false` or has a completed snapshot.

  ```bash
  # Which volumes would termination delete?
  aws ec2 describe-volumes --filters Name=attachment.instance-id,Values=i-0123456789abcdef0 \
    --query 'Volumes[].Attachments[].{VolumeId:VolumeId,DeleteOnTermination:DeleteOnTermination}'
  aws ec2 create-image --instance-id i-0123456789abcdef0 --name "recovery-ami"
  # Irreversible; only after both checks above. The wait gives up after 10 minutes (exit 255);
  # repeat it until it exits 0. `&&` keeps the termination from running before.
  aws ec2 wait image-available --image-ids <ami-id> &&
    aws ec2 terminate-instances --instance-ids i-0123456789abcdef0
  ```

  **Risk:** Termination is permanent. It deletes every attached volume with `DeleteOnTermination: true` and all instance store data. An instance launched from the AMI gets copies of the volumes, not the originals. **Verification:** the replacement shows both status checks `ok` and its data is present.
- **mitigation** (s1): Stop and start the instance; in most cases it moves to a new host. **Precondition:** its root volume is an EBS volume, and nothing on its instance store volumes is needed.

  ```bash
  aws ec2 stop-instances --instance-ids i-0123456789abcdef0
  aws ec2 wait instance-stopped --instance-ids i-0123456789abcdef0
  aws ec2 start-instances --instance-ids i-0123456789abcdef0
  ```

  **Risk:** Downtime. If the operating system does not shut down cleanly within a few minutes, EC2 performs a hard shutdown, and data not yet written to disk is lost. Instance store data is lost for good, and an auto-assigned public IPv4 address changes (an Elastic IP stays). An Auto Scaling group treats a stopped instance as unhealthy and replaces it. **Duration:** Minutes; plan for application downtime. **Verification:** both status checks return `ok` and the volume leaves the `attaching`/`detaching` state.

---

### Cause C: Attached volume has no NVMe device in the OS (Nitro instances)

**Statement:** On a Nitro-based instance whose status checks pass, EC2 lists the volume as attaching or attached but the operating system shows no NVMe device for it.

**Chain:**
- root: The operating system's NVMe driver has no working device for the volume.
- s1: I/O to the volume times out or has no device to go to.
- D: The attachment stays stuck, or the application cannot find its data volume (Symptom Recognition).

**Indicators:**
- root: [Step 5] `nvme list` does not show the volume (serial number = volume ID without the hyphen)
- s1: [Step 4] Console output contains NVMe messages such as `nvme: I/O timeout` or `controller is down`
- D: [Step 1] Volume `AttachState` is `attaching` and has not progressed for more than 10 minutes (rule of thumb) while Step 2 shows both checks `ok`, the device name is not in use or recently force-detached (Cause D), and, for a volume encrypted with a customer managed KMS key, the key is usable (with an invalid key the attach fails, and EBS emits an `attachVolume` event with the result `failed` and the key as its cause: that is for the key's owner to settle, not for a reboot)

**Interventions:**
- **mitigation** (root): Reboot the instance so that the operating system discovers its devices again. Do not unload the NVMe kernel modules instead: on a Nitro instance the EBS root volume is an NVMe device too. **Precondition:** the applications on the instance can be interrupted and have been stopped cleanly.

  ```bash
  aws ec2 reboot-instances --instance-ids i-0123456789abcdef0
  ```

  **Risk:** A reboot interrupts everything running on the instance. If the system does not shut down cleanly within a few minutes, EC2 performs a hard reboot, and data not yet written to disk is lost. Instance store data and IP addresses are kept. **Duration:** Until the instance is running again. **Verification:** `sudo nvme list` shows the volume's serial number and `aws ec2 describe-volumes` shows `AttachState: attached`. If it does not, stop and start the instance (Cause B mitigation, with its precondition and risk) or escalate (Cause Z).

---

### Cause D: Device name conflict at attachment time

**Statement:** The device name given to `AttachVolume` is already in use on the instance, so the attach request is rejected or the attachment does not complete.

**Chain:**
- root: The requested device name (e.g., `/dev/sdf`) is assigned to another volume, or is still held on the instance after an earlier stuck or forced detach.
- s1: EC2 rejects the request with an error that the device is already in use; if only the operating system still holds the name, the attachment can be accepted and then not complete.
- D: The volume stays `available` after the error, or remains in `attaching` (Symptom Recognition).

**Indicators:**
- root: [Step 1] the `Device` requested for the volume is also in `describe-instances` block device mappings for another volume, or a volume was recently force-detached from that name
- s1: [Step 6] CloudTrail `AttachVolume` event has `errorCode` `InvalidParameterValue` with a message that the device is already in use (`AttachmentLimitExceeded` is a different cause: the instance's volume limit)

**Interventions:**
- **remediation** (root): Attach the volume under a device name that is free. **Precondition for the detach:** Step 1 shows the volume still `attaching`, and `lsblk` on the instance does not show it mounted. Skip the detach when the volume is `available`.

  ```bash
  # Device names EC2 has assigned; compare with lsblk on the instance
  aws ec2 describe-instances --instance-ids i-0123456789abcdef0 \
    --query 'Reservations[].Instances[].BlockDeviceMappings[].DeviceName'
  # Only if the volume is still attaching: normal detach, without --force
  aws ec2 detach-volume --volume-id vol-0123456789abcdef0
  aws ec2 wait volume-available --volume-ids vol-0123456789abcdef0
  # Attach with a free device name
  aws ec2 attach-volume \
    --volume-id vol-0123456789abcdef0 \
    --instance-id i-0123456789abcdef0 \
    --device /dev/sdg
  ```

  **Risk:** Detaching a volume that is mounted after all leaves it stuck in `detaching` (Cause A). If the detach does not complete, do not force it: reboot the instance (Cause C mitigation, with its precondition and risk), which interrupts everything running on it but also frees a held device name. **Verification:** `aws ec2 describe-volumes --volume-ids vol-0123456789abcdef0 --query 'Volumes[].Attachments[].State'` returns `"attached"`; `lsblk` on the instance shows the new device node.

---

### Cause E: Failed instance cannot release the volume

**Statement:** The instance's operating system has crashed or is unreachable while its host is healthy, so the volume cannot be unmounted and the detach stays in `detaching`.

**Chain:**
- root: The operating system has crashed, hung or become unreachable (failed instance status check).
- s1: Nobody can unmount the filesystem, and the instance does not release the device.
- D: The volume remains stuck in `detaching` (Symptom Recognition).

**Indicators:**
- root: [Step 2] `InstanceCheck` is `impaired` while `SystemCheck` is `ok`
- s1: [Step 4] Console output shows a crashed or panicked OS, and SSH and Session Manager do not connect
- D: [Step 1] `AttachState` is `detaching`, with the `DetachVolume` event (Step 6) more than 15 minutes old (rule of thumb)

**Interventions:**
- **remediation** (root): Reboot the failed instance (`aws ec2 reboot-instances`); a reboot can release the volume without a forced detach. **Risk:** It interrupts anything still running there. If the system does not shut down cleanly within a few minutes, EC2 performs a hard reboot, and data not yet written to disk is lost; that cannot be undone. **Verification:** `InstanceCheck` returns `ok` and the volume reaches `available`.
- **mitigation** (s1): if the reboot does not release the volume, snapshot it and escalate; this runbook gives no forced detach.

  ```bash
  aws ec2 create-snapshot --volume-id vol-0123456789abcdef0 \
    --description "Stuck volume escalation snapshot"
  ```

  **Risk:** The snapshot changes nothing on the volume, but holds only data already written to it, not what the instance still has cached. A forced detach (`--force`) can lose data or corrupt the filesystem and cannot be undone: leave it to AWS Support or to an engineer who has done one. **Duration:** The snapshot can take minutes to hours. **Verification:** the snapshot reaches `completed` and the escalation is open (Cause Z).

---

### Cause F: API throttling rejecting attach/detach requests

**Statement:** Automation exceeds the EC2 API request rate, so some attach or detach requests are rejected and those volumes never change state while the automation waits for them.

**Chain:**
- root: Automation issues many `AttachVolume`/`DetachVolume` and describe calls at once, exceeding the account's EC2 API request limits in the Region.
- s1: EC2 rejects the excess calls with `RequestLimitExceeded`; a rejected call does nothing to the volume.
- s2: The caller does not retry with backoff, or ignores the error, and keeps waiting.
- D: The volumes stay `available` (attach) or attached (detach), and the automation times out (Symptom Recognition).

**Indicators:**
- root: [Step 6] `Client.RequestLimitExceeded` on `AttachVolume`/`DetachVolume` in CloudTrail or in the automation's own error output
- s1: [Step 1] the affected volume has no attachment in `attaching` or `detaching`; its state is the one it had before the call

**Interventions:**
- **remediation** (root): Retry throttled calls with exponential backoff, jitter and a maximum number of attempts, and check every call's exit status. The AWS CLI's `standard` retry mode retries `RequestLimitExceeded` with exponential backoff:

  ```bash
  export AWS_RETRY_MODE=standard AWS_MAX_ATTEMPTS=8
  # Volumes really in transition (not throttled ones):
  aws ec2 describe-volumes \
    --filters "Name=attachment.status,Values=attaching,detaching" \
    --query 'length(Volumes[])'
  ```

  **Verification:** no further `RequestLimitExceeded` errors; every requested volume reaches `attached` or `available`.
- **mitigation** (s2): Re-issue the rejected attaches one at a time. **Precondition:** each volume is `available` and each device name is free on the instance.

  ```bash
  # One free device name per volume
  for pair in vol-aaa:/dev/sdf vol-bbb:/dev/sdg vol-ccc:/dev/sdh; do
    vol="${pair%%:*}"; dev="${pair##*:}"
    aws ec2 attach-volume --volume-id "$vol" \
      --instance-id i-0123456789abcdef0 --device "$dev" || break
    aws ec2 wait volume-in-use --volume-ids "$vol"
    sleep 5
  done
  ```

  **Risk:** Attaching changes no data on the volume; undo with an unmount and a normal detach. Going one by one is slower. **Duration:** Until the loop ends. **Verification:** `aws ec2 describe-volumes` shows `Attachments[].State` `attached` for each volume.

---

### Cause Z: Unidentified

**Statement:** The volume remains stuck in `attaching`/`detaching` and no diagnostic step has identified an OS-level, instance-health, NVMe, device-conflict, or throttling cause (AWS infrastructure-side events are not customer-diagnosable).

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): Snapshot the volume, collect the facts (volume ID, instance ID, AZ, timeline, CloudTrail event IDs, steps already taken), then escalate to AWS Support or AWS re:Post.

  ```bash
  aws ec2 create-snapshot \
    --volume-id vol-0123456789abcdef0 \
    --description "Stuck volume escalation snapshot"
  # Open an AWS Support case with the volume ID, instance ID, and timeline
  ```

  **Risk:** The snapshot changes nothing on the volume, but holds only data already written to it, not what the instance still has cached. Do not force-detach as a routine step: it can corrupt the filesystem, and AWS reserves it for a failed instance (Cause E) or a volume about to be deleted. **Duration:** One-time. **Verification:** AWS Support confirms the cause; monitor with `aws ec2 describe-volumes` until the volume reaches `available` or `attached`.

## Prevention

1. **Always unmount before detaching.** Automate the sequence in all tooling: stop the application → `umount` → `detach-volume`. Never issue a `DetachVolume` API call while the filesystem is mounted.

2. **Mount EBS volumes through systemd mount units** so that they are unmounted in order when the instance shuts down:

   ```ini
   # /etc/systemd/system/mnt-data.mount
   [Unit]
   Description=EBS Data Volume
   After=local-fs.target

   [Mount]
   What=/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_vol0123456789abcdef0
   Where=/mnt/data
   Type=xfs
   Options=defaults,nofail

   [Install]
   WantedBy=multi-user.target
   ```

3. **Check the attachment state after every attach/detach API call.** `aws ec2 wait volume-in-use` tests the volume's state, not the attachment's, so also confirm `attached`; after a detach use `wait volume-available`. Raise an alert if it takes more than 2 minutes (rule of thumb):

   ```bash
   timeout 120 bash -c 'until [ "$(aws ec2 describe-volumes \
     --volume-ids vol-0123456789abcdef0 \
     --query "Volumes[].Attachments[].State" --output text)" = attached ]; do sleep 10; done' \
     || echo "ALERT: volume did not reach attached within 2 minutes"
   ```

4. **Limit the request rate of volume automation.** Spread `AttachVolume`/`DetachVolume` and describe calls out, and add exponential backoff with jitter and a maximum number of retries on `RequestLimitExceeded` errors.

5. **Set a CloudWatch alarm on VolumeQueueLength** to detect I/O saturation that may cause detach to hang:

   ```bash
   aws cloudwatch put-metric-alarm \
     --alarm-name EBSHighQueueLength \
     --metric-name VolumeQueueLength \
     --namespace AWS/EBS \
     --statistic Average \
     --period 300 \
     --threshold 10 \
     --comparison-operator GreaterThanThreshold \
     --dimensions Name=VolumeId,Value=vol-0123456789abcdef0 \
     --evaluation-periods 2 \
     --alarm-actions arn:aws:sns:us-east-1:123456789012:ops-alerts
   ```

6. **Never use EBS Multi-Attach (io1/io2) with non-cluster-aware filesystems.** ext4 and XFS do not support concurrent writes from multiple instances; use only with cluster filesystems (GFS2, OCFS2) or for specialized applications that implement their own locking.

7. **Create pre-detach EBS snapshots for critical volumes** before any planned detach, especially during instance migrations, to enable point-in-time recovery if force detach becomes necessary.

## Sources

- [Detach an Amazon EBS volume — AWS EBS User Guide](https://docs.aws.amazon.com/ebs/latest/userguide/ebs-detaching-volume.html) — unmount procedure, `busy` state description, force detach guidance (Priority 1)
- [Attach an Amazon EBS volume — AWS EBS User Guide](https://docs.aws.amazon.com/ebs/latest/userguide/ebs-attaching-volume.html) — attachment considerations, device naming, `AttachmentLimitExceeded` (Priority 1)
- [describe-instance-status — AWS CLI Command Reference](https://docs.aws.amazon.com/cli/latest/reference/ec2/describe-instance-status.html) — system and instance status values, scheduled events, `--include-all-instances`, used in Step 2 (Priority 1)
- [describe-volumes — AWS CLI Command Reference](https://docs.aws.amazon.com/cli/latest/reference/ec2/describe-volumes.html) — `attachment.status` filter, `AttachTime`, `DeleteOnTermination` (Priority 1)
- [Error codes for the Amazon EC2 API](https://docs.aws.amazon.com/AWSEC2/latest/APIReference/errors-overview.html) — `InvalidParameterValue` for a device in use, `AttachmentLimitExceeded`, `RequestLimitExceeded` (Priority 1)
- [fuser(1)](https://man7.org/linux/man-pages/man1/fuser.1.html) — `fuser -k` sends SIGKILL, `-M` (Priority 1)
- [AWS CLI retries](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-retries.html) — `AWS_RETRY_MODE`, `AWS_MAX_ATTEMPTS`, retried error codes (Priority 1)
- [How EC2 instance stop and start works](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/how-ec2-instance-stop-start-works.html) — what is lost and kept, migration to a new host (Priority 1)
- [Terminate Amazon EC2 instances](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/terminating-instances.html) — termination is irreversible; `DeleteOnTermination` volumes are deleted (Priority 1)
- [Instance retirement](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/instance-retirement.html) — stop/start migrates an EBS-backed instance to new hardware (Priority 1)
- [Amazon CloudWatch metrics for Amazon EBS — AWS EBS User Guide](https://docs.aws.amazon.com/ebs/latest/userguide/using_cloudwatch_ebs.html) — `VolumeQueueLength` (read/write requests waiting to complete), used in Symptom Recognition and the Prevention alarm (Priority 1)
- [Amazon EBS and NVMe on Linux — AWS EBS User Guide](https://docs.aws.amazon.com/ebs/latest/userguide/nvme-ebs-volumes.html) — NVMe device naming (`/dev/nvme[0-26]n1`) and reordering vs the block device mapping (Priority 1)
- [Map Amazon EBS volumes to NVMe device names — AWS EBS User Guide](https://docs.aws.amazon.com/ebs/latest/userguide/identify-nvme-ebs-device.html) — the volume ID is the NVMe serial number; `nvme id-ctrl` / `ebsnvme-id` / `lsblk -o +SERIAL`, used in Step 5 (Priority 1)
- [Amazon EventBridge events for Amazon EBS — AWS EBS User Guide](https://docs.aws.amazon.com/ebs/latest/userguide/ebs-cloud-watch-events.html) — `attachVolume` with the result `failed` when the volume's KMS key is invalid, used in Cause C (Priority 1)
