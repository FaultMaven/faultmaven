---
id: "ec2-instance-stuck-stopping"
title: "AWS EC2 Instance Stuck in Stopping State"
domain: compute
service: aws-ec2
symptom_class: [service_unavailable]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [aws, ec2, stopping, shutting-down, force-stop, hibernate, ebs]
difficulty: intermediate
---

## Symptom Recognition

- An EBS-backed EC2 instance stays in `stopping` for 15 minutes or more (rule of thumb: EC2 normally performs a hard shutdown after a few minutes) and does not reach `stopped`
- An instance stays in `shutting-down` and does not reach `terminated`: it is being terminated, not stopped (Cause D)
- A hibernated instance stays in `stopping`
- `aws ec2 describe-instances` keeps returning `"stopping"`, and repeating the normal stop request changes nothing
- The instance cannot be started again, because it has not reached `stopped`

Instance usage is not charged while an instance is `stopping`, except for an instance that is hibernating.

## Applicability

Applies to Amazon EBS-backed EC2 instances in any AWS Region, Linux or Windows. An instance with an instance store root volume cannot be stopped or hibernated, only terminated, so only Cause D can apply to it. Requires AWS CLI v2 (2.27.58 or later for `--skip-os-shutdown`). Required IAM permissions: `ec2:DescribeInstances`, `ec2:DescribeInstanceStatus`, `ec2:DescribeVolumes`, `ec2:DescribeVolumeStatus`, `ec2:DescribeInstanceTypes`, `ec2:GetConsoleOutput`, `cloudwatch:GetMetricStatistics` (Step 5), and for the interventions `ec2:StopInstances`, `ec2:StartInstances`, `ec2:CreateSnapshot`, `ec2:CreateImage`. A denied read prints an authorization error, not an empty result. The systemd commands apply to Linux distributions that use systemd.

## Diagnostic Steps

### Step 1: Confirm the instance state, the reason and the elapsed time

```bash
aws ec2 describe-instances --instance-ids i-0abc123def456789 \
  --query 'Reservations[0].Instances[0].{State:State.Name,ReasonCode:StateReason.Code,Reason:StateTransitionReason,RootDeviceType:RootDeviceType,Hibernation:HibernationOptions.Configured}' \
  --output table
```

Expected output: `State` is `stopping` (a stop) or `shutting-down` (a termination). `Reason` contains the time of the request, such as `User initiated (2026-05-12 10:00:00 GMT)`. `ReasonCode` is `Client.UserInitiatedShutdown` for a stop through the EC2 API, `Client.UserInitiatedHibernate` for a hibernation, `Server.ScheduledStop` for a scheduled retirement. `RootDeviceType` is `ebs` for an instance that can be stopped.

### Step 2: Check system and instance status checks

```bash
aws ec2 describe-instance-status --instance-ids i-0abc123def456789 \
  --include-all-instances \
  --query 'InstanceStatuses[0].{SystemStatus:SystemStatus.Status,InstanceStatus:InstanceStatus.Status,Events:Events}' \
  --output json
```

Expected output: a system status of `impaired` (its `Details` entry then reads `failed`) points to the underlying host, and a listed `instance-retirement` event means that AWS has detected irreparable failure of the underlying hardware. A `system-maintenance` event only announces network or power maintenance. Status checks are performed on running instances, so for an instance in `stopping` the status may carry no verdict (`not-applicable` or `insufficient-data`): neither that nor an empty `Events` list rules out a host fault, which AWS names as the typical reason for an instance stuck in `stopping`. Step 5 shows the check's result from before the stop.

### Step 3: List the attached volumes and their status

```bash
aws ec2 describe-volumes \
  --filters Name=attachment.instance-id,Values=i-0abc123def456789 \
  --query 'Volumes[].{VolumeId:VolumeId,Device:Attachments[0].Device,DeleteOnTermination:Attachments[0].DeleteOnTermination}' \
  --output table
# With the volume IDs printed above
aws ec2 describe-volume-status --volume-ids vol-0123456789abcdef0 \
  --query 'VolumeStatuses[].{VolumeId:VolumeId,Status:VolumeStatus.Status}' \
  --output table
```

Expected output: each volume with `Status: ok`. `impaired` means that the volume might hold inconsistent data, so check it before use. AWS documents no link between an impaired volume and an instance stuck in `stopping`: record it for the support case, do not take it as the cause.

### Step 4: Retrieve console output for shutdown clues

```bash
aws ec2 get-console-output --instance-id i-0abc123def456789 --latest --output text
```

Expected output: the last messages of the operating system. On Linux with systemd, look for `A stop job is running for <service>` or `Job <service>/stop running`; on an instance enabled for hibernation, also for lines from `hibinit-agent`. `--latest` is supported only on Nitro-based instances; on other instance types drop it and read the buffered output. For Windows instances the output is the last three system event log errors. No output proves nothing by itself.

### Step 5: Read the system status check from before the stop

```bash
aws cloudwatch get-metric-statistics \
  --namespace AWS/EC2 \
  --metric-name StatusCheckFailed_System \
  --dimensions Name=InstanceId,Value=i-0abc123def456789 \
  --start-time $(date -u -d '6 hours ago' +%Y-%m-%dT%H:%M:%SZ) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%SZ) \
  --period 300 --statistics Maximum --output table
```

Expected output: `0` (passed) or `1` (failed) for each five minutes; the rows are not in time order. Compare them with the time of the stop request (Step 1, `Reason`). If the stop was requested more than six hours ago, move the start time back. `date -d` is GNU date; on macOS/BSD use `date -u -v-6H +%Y-%m-%dT%H:%M:%SZ`.

## Causes

### Cause A: Underlying host failure

**Statement:** The host computer under the instance has a fault (failed system status check, or a scheduled retirement), so the stop of the instance does not complete.

**Chain:**
- root: The host computer has a hardware or software fault.
- s1: AWS reports a failed system status check, and for irreparable hardware schedules a retirement.
- s2: The shutdown of the instance does not complete on that host.
- D: The instance stays in `stopping` and never reaches `stopped` (Symptom).

**Indicators:**
- s1: [Step 2] `SystemStatus` is `impaired`, or `Events` contains an `instance-retirement` event.
- s1: [Step 5] `StatusCheckFailed_System` was `1` before or at the time of the stop request.
- s1: [Step 1] `ReasonCode` is `Server.ScheduledStop` (stopped for a scheduled retirement).

**Interventions:**
- **mitigation** (s2): force-stop the instance (a graceful shutdown is attempted first, then a forced one). **Precondition:** Step 1 still shows `stopping` (the command also force-stops a running instance), and the owner of the instance's data accepts the risk below.

  ```bash
  aws ec2 stop-instances --instance-ids i-0abc123def456789 --force
  ```

  **Risk:** If the graceful shutdown does not finish in time, the instance is shut down without flushing file system caches and metadata: data loss or corruption is possible and cannot be undone. Run file system check and repair afterwards, on unmounted file systems. AWS does not recommend force stop for Windows instances. In rare cases writes still reach the EBS volumes after the stop. **Duration:** Allow 10 minutes; if it has not stopped, post on AWS re:Post or open a support case with the instance ID and the steps taken. **Verification:** `State.Name` is `stopped`.
- **mitigation** (D): while it stays stuck, build a replacement from an image. **Precondition:** only the system status check failed (Step 2, Step 5); after an instance status check failure the image copies the broken operating system.

  ```bash
  aws ec2 create-image --instance-id i-0abc123def456789 \
    --name "replacement-i-0abc123def456789" --no-reboot
  ```

  **Risk:** Nothing on the instance changes, but the image holds only data already written to the volumes, and its snapshots are charged. **Duration:** until the original is `stopped`. **Verification:** the image is `available`, and the instance launched from it works.
- **remediation** (root): start the instance again once it is `stopped`; in most cases it then runs on a new host (not when it is allocated to a Dedicated Host).

  ```bash
  aws ec2 start-instances --instance-ids i-0abc123def456789
  ```

  **Risk:** Data on instance store volumes was lost with the stop, and an auto-assigned public IPv4 address changes (an Elastic IP stays). If the instance was force-stopped, check its file systems before the applications write to them. **Verification:** Step 2 shows both checks `ok` and no `instance-retirement` event.

### Cause B: OS-level service blocking shutdown

**Statement:** A service in the guest operating system does not finish stopping, so the graceful shutdown that EC2 requested hangs (console: a stop job that keeps running) while the host is healthy.

**Chain:**
- root: A systemd unit needs very long to stop and has a long stop timeout or none (e.g. a database dump, a log-shipping agent).
- s1: The shutdown sequence of the operating system waits for that unit.
- s2: The graceful shutdown does not finish, and EC2 waits for it before it performs a hard shutdown.
- D: The instance remains in `stopping` (Symptom).

**Indicators:**
- s1: [Step 4] Console output contains `A stop job is running for` or `Job <service>/stop running`, naming the service, with its elapsed time and limit (`no limit` if it has none).
- s2: [Step 5] `StatusCheckFailed_System` was `0` up to the stop request, and Step 2 lists no `instance-retirement` event. This alone commonly only delays a stop, since EC2 performs a hard shutdown after a few minutes: if a forced stop fails too, suspect the host.

**Interventions:**
- **mitigation** (s2): force-stop the instance. **Precondition:** Step 1 still shows `stopping`, and the owner of the service named on the console agrees that it is cut off (a dump or flush it is writing is lost).

  ```bash
  aws ec2 stop-instances --instance-ids i-0abc123def456789 --force
  ```

  **Risk:** Force stop first attempts a graceful shutdown; if that does not finish within the timeout period, the instance is shut down without flushing file system caches and metadata, so in-flight writes may be lost and file systems corrupted. That cannot be undone. Run file system check and repair afterwards, on unmounted file systems. AWS does not recommend this option for Windows instances. **Duration:** AWS states no time; if the instance has not stopped after 10 minutes, ask AWS (re:Post, or a support case). **Verification:** `State.Name` is `stopped`.
- **defensive_fix** (root): after the restart, give the named unit a stop timeout shorter than its present one but longer than its longest legitimate stop.

  ```bash
  systemctl show -p TimeoutStopUSec <service>   # present limit; "infinity" = none
  sudo mkdir -p /etc/systemd/system/<service>.service.d/
  cat <<'EOF' | sudo tee /etc/systemd/system/<service>.service.d/timeout.conf
  [Service]
  TimeoutStopSec=60
  EOF
  sudo systemctl daemon-reload
  ```

  **Risk:** When the time passes, systemd skips the remaining `ExecStop=` commands and terminates the service (SIGTERM, then SIGKILL): a dump or flush that needs longer is cut short. Undo: remove the file and run `sudo systemctl daemon-reload`. **Verification:** `systemctl show` prints the new limit, and the next planned stop reaches `stopped` without the stop-job message.

### Cause C: Hibernation that does not finish

**Statement:** The stop request was a hibernation: the instance stays in `stopping` until the operating system has saved its memory to the root volume and shut down, and this takes very long or hangs.

**Chain:**
- root: The instance was hibernated, and its operating system does not complete the hibernation; AWS's usual explanation for a long one is that hibernation was not properly configured at launch.
- s1: The operating system freezes its processes, writes the RAM to the EBS root volume, and only then shuts down.
- D: The instance remains in `stopping` (Symptom).

**Indicators:**
- root: [Step 1] `ReasonCode` is `Client.UserInitiatedHibernate`. `Hibernation: True` alone only means that the instance is enabled for it.
- root: [Step 4] `hibinit-agent` lines report a failure, such as `Insufficient disk space. Cannot create setup for hibernation`. A last line `hibinit-agent: Running: swapoff /swap` means it was configured properly.

**Interventions:**
- **mitigation** (s1): wait a few minutes first, which a hibernation normally takes. If the instance is still stuck, force-stop it. **Precondition:** Step 1 still shows `stopping`, and the owner of the workload accepts losing what was in memory.

  ```bash
  aws ec2 stop-instances --instance-ids i-0abc123def456789 --force
  ```

  **Risk:** Count the memory contents as lost: the applications then start from disk, not where they were. If the shutdown does not finish in time, file system caches and metadata are not flushed either, so data loss or corruption is possible. None of this can be undone. Run file system check and repair afterwards, on unmounted file systems. AWS does not recommend force stop for Windows instances. **Duration:** if the instance has not stopped after 10 minutes, ask AWS (re:Post, or a support case). **Verification:** `State.Name` is `stopped`.
- **remediation** (root): stop this instance without `--hibernate` from now on. Hibernation cannot be enabled on an existing instance, so to keep using it, launch a replacement that meets AWS's prerequisites: a supported AMI and instance type, and an encrypted EBS root volume large enough for the RAM contents plus normal use. Compare the present sizes:

  ```bash
  # Root volume in GiB (take the root device's volume ID from Step 3), then RAM in MiB
  aws ec2 describe-volumes --volume-ids vol-0123456789abcdef0 --query 'Volumes[].Size'
  aws ec2 describe-instance-types --instance-types <type> \
    --query 'InstanceTypes[].MemoryInfo.SizeInMiB'
  ```

  **Verification:** the replacement's console output ends its `hibinit-agent` lines with `Running: swapoff /swap`, and a test hibernation reaches `stopped` and resumes.

### Cause D: The instance is being terminated, not stopped

**Statement:** The instance is in `shutting-down`, not `stopping`: a termination was requested, and it is delayed while the shutdown of the instance does not finish.

**Chain:**
- root: The instance was terminated: by a user, by automation such as an Auto Scaling group, or by a shutdown from inside an instance whose shutdown behavior is `terminate`.
- s1: The shutdown takes longer than a few minutes, because shutdown scripts are still running or the host computer has a problem.
- D: The instance stays in `shutting-down` and does not reach `terminated` (Symptom).

**Indicators:**
- D: [Step 1] `State` is `shutting-down`. An instance with `RootDeviceType` `instance-store` cannot be stopped at all, so for it this is the only case.

**Interventions:**
- **mitigation** (s1): wait. Amazon EC2 treats an instance that stays in `shutting-down` as stuck and forcibly terminates it by itself (AWS says "within a few hours" and "after several hours"). A termination is permanent and irreversible, and an instance in `shutting-down` cannot be force-stopped. If the termination was not intended, save now what is still there: Step 3 shows which volumes have `DeleteOnTermination` `True` and will be deleted with the instance. Snapshot each one to keep:

  ```bash
  aws ec2 create-snapshot --volume-id vol-0123456789abcdef0 \
    --description "Before termination of i-0abc123def456789"
  ```

  **Risk:** The snapshot changes nothing on the volume, but holds only data already written to it, not what the instance still has cached, and it is charged until deleted. All data on instance store volumes is lost with the instance. This runbook gives no command that terminates an instance. AWS also says that you can attempt a forced termination of an instance that stays in `shutting-down`, although a note on the same page excludes that state; it may leave file system caches unflushed on volumes that are kept. The owner of the instance and of its data decides on it. **Duration:** up to several hours; if the instance is still not terminated then, post on AWS re:Post or open a support case. **Verification:** the snapshot is `completed`, and Step 1 shows `terminated`.

### Cause Z: Unidentified

**Statement:** The instance is stuck in `stopping` but the cause cannot be determined from the available diagnostic output.

**Chain:**
- root: A fault that the diagnostic steps do not show, such as a host problem without a failed status check, holds the stop.
- D: The instance remains in `stopping` although status checks, events and console output show nothing (Symptom).

**Indicators:**
- root: [Default] No step above points to a cause, yet the instance remains in `stopping`.

**Interventions:**
- **mitigation** (D): keep the output of Steps 1–5. If the owner of the instance's data accepts the losses below, force-stop it, and only if it is still `stopping` after 10 minutes add `--skip-os-shutdown`; without that agreement go straight to AWS Support. **Precondition:** Step 1 still shows `stopping`; both commands also act on a running instance.

  ```bash
  aws ec2 stop-instances --instance-ids i-0abc123def456789 --force
  # Only after 10 minutes without result; skips the OS shutdown
  aws ec2 stop-instances --instance-ids i-0abc123def456789 --force --skip-os-shutdown
  ```

  **Risk:** A forced shutdown does not flush file system caches and metadata. `--skip-os-shutdown` also bypasses the graceful OS shutdown and cannot be taken back for this stop: memory contents might not be flushed to disk, in-flight I/O might be lost and shutdown scripts skipped. Data loss or corruption is possible and cannot be undone: run file system check and repair afterwards, on unmounted file systems. AWS does not recommend force stop for Windows instances. In rare cases writes still reach the EBS volumes after the stop. **Duration:** Wait 10 minutes after each command. If the instance is still stuck, post on AWS re:Post or open a technical support case with the instance ID, the Region and the steps taken. **Verification:** `State.Name` is `stopped`.

## Prevention

Configure the systemd stop timeout globally only if no service needs longer. The default is already 90 s, so a unit blocks longer only if it sets its own `TimeoutStopSec=`; the example below lowers the default to 30 s for every unit that does not, and a service that needs longer to stop cleanly is then killed:

```bash
sudo mkdir -p /etc/systemd/system.conf.d/
cat <<'EOF' | sudo tee /etc/systemd/system.conf.d/shutdown-timeout.conf
[Manager]
DefaultTimeoutStopSec=30s
EOF
sudo systemctl daemon-reload
```

For network-backed mounts, `_netdev` in `/etc/fstab` makes systemd treat the mount as a network mount, ordered after the network (and so unmounted before it goes down); NFS is recognised as one by its type already. The NFS option `timeo` (tenths of a second) is no shutdown limit: it sets only the retry interval, and a default `hard` mount still retries indefinitely:

```text
server:/share /mnt/nfs nfs defaults,_netdev 0 0
```

Simplified automatic recovery is enabled by default on supported instances: when a system status check fails, AWS tries to move the instance to a healthy host, preserving instance ID, IP addresses and attached EBS volumes (what was in memory is lost). If it was disabled on the instance, set it back to the default:

```bash
aws ec2 modify-instance-maintenance-options \
  --instance-id i-0abc123def456789 \
  --auto-recovery default
```

Stop and start an instance with an `instance-retirement` event yourself, at a time you choose, before the scheduled date.

Automate daily EBS snapshots via Amazon Data Lifecycle Manager to enable rapid replacement if an instance becomes unrecoverable (`dlm-policy.json` is the policy you write: target tags, schedule, retention):

```bash
aws dlm create-lifecycle-policy \
  --description "Daily EC2 snapshots 7-day retention" \
  --state ENABLED \
  --execution-role-arn arn:aws:iam::123456789012:role/AWSDataLifecycleManagerDefaultRole \
  --policy-details file://dlm-policy.json
```

Create an EventBridge rule that matches every instance entering the `stopping` or `shutting-down` state. It fires at the state change, not after 10 minutes in the state, and does nothing until a target is attached to the rule; how long an instance stays there needs a check of its own:

```bash
aws events put-rule \
  --name ec2-stopping-state-change \
  --event-pattern '{"source":["aws.ec2"],"detail-type":["EC2 Instance State-change Notification"],"detail":{"state":["stopping","shutting-down"]}}'
```

## Sources

- [AWS EC2: Troubleshoot Amazon EC2 instance stop issues](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/TroubleshootingInstancesStopping.html) — Priority 1. Official guide for the stuck stopping state: the host as the likely reason, force stop, file system check, when to ask AWS.
- [AWS EC2: Methods for Stopping an Instance](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/instance-stop-methods.html) — Priority 1. Default stop, skip OS shutdown, force stop, and force stop with skip OS shutdown; data impact of each.
- [AWS EC2: How EC2 instance stop and start works](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/how-ec2-instance-stop-start-works.html) — Priority 1. ACPI shutdown, hard shutdown after a few minutes, what is lost and kept, migration to a new host.
- [AWS EC2: Stop and Start Amazon EC2 Instances](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/Stop_Start.html) — Priority 1. Instances with an instance store root volume cannot be stopped.
- [AWS EC2: Troubleshoot Amazon EC2 instance hibernation](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/troubleshoot-instance-hibernate.html) — Priority 1. Slow transition from stopping to stopped, `hibinit-agent` messages, forced stop of a stuck hibernation (Cause C).
- [AWS EC2: How instance hibernation works](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/instance-hibernate-overview.html), [Hibernate an instance](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/hibernating-instances.html) and [Hibernation prerequisites](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/hibernating-prerequisites.html) — Priority 1. Sequence of a hibernation, `Client.UserInitiatedHibernate`, root volume and AMI requirements (Cause C).
- [AWS EC2: Troubleshoot Amazon EC2 instance termination issues](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/TroubleshootingInstancesShuttingDown.html) — Priority 1. Delayed termination, forced termination after several hours (Cause D).
- [AWS EC2: Terminate Amazon EC2 instances](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/terminating-instances.html), [Instance state changes](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-instance-lifecycle.html) and [Troubleshoot an unreachable Amazon EC2 instance](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/troubleshoot-unreachable-instance.html) — Priority 1. Forced termination in `shutting-down`, the charge while hibernating, `--latest` on Nitro-based instances.
- [create-image](https://docs.aws.amazon.com/cli/latest/reference/ec2/create-image.html), [create-snapshot](https://docs.aws.amazon.com/cli/latest/reference/ec2/create-snapshot.html), [describe-volumes](https://docs.aws.amazon.com/cli/latest/reference/ec2/describe-volumes.html), [describe-volume-status](https://docs.aws.amazon.com/cli/latest/reference/ec2/describe-volume-status.html), [describe-instance-types](https://docs.aws.amazon.com/cli/latest/reference/ec2/describe-instance-types.html) and [get-console-output](https://docs.aws.amazon.com/cli/latest/reference/ec2/get-console-output.html) — AWS CLI Command Reference. Priority 1. Commands of Steps 3–4 and Causes A, C, D.
- [AWS EC2: Instance retirement](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/instance-retirement.html) — Priority 1. Meaning of the `instance-retirement` event.
- [AWS EC2: Status checks](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/monitoring-system-instance-status-check.html) and [CloudWatch metrics for EC2](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/viewing_metrics_with_cloudwatch.html) — Priority 1. `StatusCheckFailed_System` (Step 5).
- [stop-instances](https://docs.aws.amazon.com/cli/latest/reference/ec2/stop-instances.html), [describe-instances](https://docs.aws.amazon.com/cli/latest/reference/ec2/describe-instances.html), [describe-instance-status](https://docs.aws.amazon.com/cli/latest/reference/ec2/describe-instance-status.html) and [modify-instance-maintenance-options](https://docs.aws.amazon.com/cli/latest/reference/ec2/modify-instance-maintenance-options.html) — AWS CLI Command Reference. Priority 1. Options, state reason codes, status values.
- [systemd.service(5)](https://man7.org/linux/man-pages/man5/systemd.service.5.html) and [systemd-system.conf(5)](https://man7.org/linux/man-pages/man5/systemd-system.conf.5.html) — Priority 1. `TimeoutStopSec=`, `DefaultTimeoutStopSec=` and its 90 s default (Cause B, Prevention).
- [nfs(5)](https://man7.org/linux/man-pages/man5/nfs.5.html) and [systemd.mount(5)](https://man7.org/linux/man-pages/man5/systemd.mount.5.html) — Priority 1. `timeo`, `hard`, `_netdev` (Prevention).
