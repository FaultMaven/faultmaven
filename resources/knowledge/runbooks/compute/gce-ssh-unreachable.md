---
id: "gce-ssh-unreachable"
title: "GCE Instance Unreachable via SSH (connection refused / timeout / publickey)"
domain: compute
service: gcp-compute
symptom_class: [connection_refused, timeout]
severity: high
scope: global
version: "1.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [ssh, permission-denied-publickey, os-login, 35-235-240-0-20, no-space-left-on-device, emergency-mode]
difficulty: advanced
---

## Symptom Recognition

- Client-side: `ssh: connect to host <ip> port 22: Connection refused`
- Client-side: `ssh: connect to host <ip> port 22: Operation timed out` / `Connection timed out`
- Client-side: `Permission denied (publickey).`
- `gcloud compute ssh` retries then fails: `Could not connect, retrying...`
- Serial console boot log contains: `emergency mode` or `No space left on device`
- `gcloud compute ssh VM_NAME --troubleshoot` reports a failed test: user permissions, network connectivity, VM instance status, VM boot status or VPC settings.

## Applicability

- Google Compute Engine Linux VMs (Debian, Ubuntu, RHEL/CentOS, Rocky, SUSE) with the Google guest environment installed.
- Required access: IAM roles `roles/compute.viewer` (read), `roles/compute.instanceAdmin.v1` (stop/start/resize, snapshots, attaching and detaching disks), and `roles/iap.tunnelResourceAccessor` plus `roles/compute.osLogin` when connecting through IAP / OS Login. Firewall rules, IAM grants and the OS Login setting are changed by their owners, not under this runbook.
- Tools: `gcloud` CLI (Google Cloud SDK) authenticated to the project; a local SSH client.
- Run all commands with the instance's zone in scope, e.g. `gcloud config set compute/zone ZONE` or append `--zone=ZONE`.

## Diagnostic Steps

### Step 1: Run the built-in SSH troubleshooter

```bash
gcloud compute ssh VM_NAME --zone=ZONE --troubleshoot --tunnel-through-iap
```

Expected output: a report per test: user permissions (the IAM permissions needed to connect), network connectivity, VM instance status (is the VM running), VM boot status (the serial port output) and VPC settings (the default SSH port). The tool asks for permission before it runs the tests. (Drop `--tunnel-through-iap` if you connect over a public/internal IP rather than IAP.)

### Step 2: Inspect ingress firewall rules for TCP port 22

```bash
gcloud compute firewall-rules list --filter="direction=INGRESS" --sort-by=priority \
  --format="table(name,network,priority,sourceRanges.list():label=SRC_RANGES,allowed[].map().firewall_rule().list():label=ALLOW,denied[].map().firewall_rule().list():label=DENY,targetTags.list():label=TARGET_TAGS,disabled)"
```

Expected output: the ingress rules of the project, lowest priority number first. Read the rows of the VM's network: port 22 is open to a source when an enabled rule whose targets include the VM allows `tcp:22`, a range that holds 22, `tcp` or `all` from a range that covers the client (or the IAP range `35.235.240.0/20`), and no `DENY` row with a lower priority number matches first. The vendor's quick check, `gcloud compute firewall-rules list | grep "tcp:22"`, finds only rules written as `tcp:22`. Rules of network firewall policies are not in this list; the Cause A commands show them.

### Step 3: Read the serial console boot log

```bash
gcloud compute instances get-serial-port-output VM_NAME --zone=ZONE
```

Expected output: kernel and systemd boot messages. Scan for `emergency mode`, `No space left on device`, `google-guest-agent`, and `sshd` startup lines.

### Step 4: Grep the serial log for known failure markers

```bash
gcloud compute instances get-serial-port-output VM_NAME --zone=ZONE | grep -E "emergency mode|No space left on device"
```

Expected output: empty if the OS booted cleanly with disk space; any match pinpoints a boot/full-disk fault.

### Step 5: Verify the OS Login setting on the instance and project

```bash
gcloud compute instances describe VM_NAME --zone=ZONE --format="yaml(metadata.items)"
gcloud compute project-info describe --format="yaml(commonInstanceMetadata.items)"
```

Expected output: the metadata items of the instance, then of the project, each as a `key` and a `value`. Read the value of the item whose key is exactly `enable-oslogin` (not `enable-oslogin-2fa`) in each; where there is no such item the value is blank, that is, not set. The instance's value wins: OS Login is on for this VM when the instance says `TRUE`, or when the instance value is blank and the project says `TRUE`; an instance value of `FALSE` turns it off even under a project `TRUE`. This determines whether metadata SSH keys are honored.

## Causes

### Cause A: Ingress firewall rule does not allow TCP 22 from the client (or IAP range)
**Statement:** No VPC ingress firewall rule permits `tcp:22` from the connecting source — either the client's public CIDR for direct SSH or `35.235.240.0/20` when tunneling through IAP — so the TCP handshake never completes.
**Chain:**
- root: no INGRESS allow rule covers `tcp:22` from the client/IAP source range
- s1: SYN packets to port 22 are dropped at the VPC firewall
- D: client reports connection refused/timeout, SSH unreachable
**Indicators:**
- root: [Step 2] no enabled ingress allow rule that covers port 22, as Step 2 reads it, for the VM from the client CIDR or `35.235.240.0/20`, or a `DENY` row matches first
- s1: [Step 1] the troubleshooter's network connectivity tests fail
- D: [Symptom] `Operation timed out` / `Connection refused` on port 22
**Interventions:**
- **remediation** (root): confirm with the commands below which rules reach the VM, then have the missing rule made. The change, in words: an ingress allow rule for `tcp:22` on the VM's network whose source range is `35.235.240.0/20` (the range IAP uses for TCP forwarding) or, for direct SSH, the client's own CIDR, limited by target tag or service account to the VMs that need it. Risk: without a target the rule opens port 22 on every VM of the network, and a source of `0.0.0.0/0` opens it to the internet. The owner of the VPC's firewall policy decides and makes the change. This runbook gives no command that creates or changes a firewall rule.

  ```bash
  gcloud compute instances describe VM_NAME --zone=ZONE \
    --format="yaml(networkInterfaces[].network,tags.items,serviceAccounts[].email)"
  gcloud compute instances network-interfaces get-effective-firewalls VM_NAME --zone=ZONE
  ```

  **Verification:** re-run Step 2 and confirm a rule for `tcp:22` now covers the source and the VM; then `gcloud compute ssh VM_NAME --zone=ZONE --tunnel-through-iap` succeeds.

### Cause B: OS Login is enabled but the connection presents a metadata-based SSH key
**Statement:** OS Login is enabled on the project or instance, which makes the guest reject SSH keys stored in instance/project metadata, so a metadata-keyed login is denied with publickey.
**Chain:**
- root: OS Login is enabled while the login attempt uses a metadata-stored SSH key
- s1: guest agent ignores `~/.ssh/authorized_keys` derived from metadata and requires an OS Login identity
- s2: the presented public key is not accepted by `sshd`
- D: client receives `Permission denied (publickey).`
**Indicators:**
- root: [Step 5] `enable-oslogin` is `TRUE` on the instance, or blank on the instance and `TRUE` on the project, and the key offered is one stored in metadata
- s1: [Step 1] the troubleshooter's user permissions tests fail, or the key offered is one from metadata
- D: [Symptom] `Permission denied (publickey).`
**Interventions:**
- **remediation** (root): connect through OS Login, not with a metadata key: `gcloud compute ssh` as a user who holds an OS Login role sets the key up itself. Read who holds the roles on the VM first; the command lists grants made on the VM only, not a role held on the project. Where the user lacks one, the change, in words: the user is granted `roles/compute.osLogin` (or `roles/compute.osAdminLogin` for sudo) on the VM or the project. It lets that user log in to the VM, so the owner of the project's IAM policy decides and makes the grant. This runbook gives no command that grants a role.

  ```bash
  gcloud compute instances get-iam-policy VM_NAME --zone=ZONE
  gcloud compute ssh VM_NAME --zone=ZONE --tunnel-through-iap
  ```

  **Verification:** re-run Step 1; the user permissions tests pass and the SSH session opens without `publickey` errors.
- **defensive_fix** (s1): where metadata keys are meant to be used on this VM, the alternative is to turn OS Login off for it. The change, in words: `enable-oslogin` is set to `FALSE` in the instance's metadata, which holds even when the project sets `TRUE`. Risk: it changes who can log in: every SSH key in instance and project metadata is accepted again, and access is no longer decided by IAM roles. The owner of the VM's access policy decides and makes the change. This runbook gives no command that turns OS Login off.

  ```bash
  gcloud compute instances describe VM_NAME --zone=ZONE --format="yaml(metadata.items)"
  ```

  **Verification:** re-run Step 5 and confirm the instance value is `FALSE`; the metadata-keyed SSH connection succeeds.

### Cause C: Boot disk is full, blocking authorized_keys provisioning
**Statement:** The VM's boot disk has no free space, so the guest environment cannot write the session public key into `~/.ssh/authorized_keys` and the login fails.
**Chain:**
- root: boot disk is 100% full ("No space left on device")
- s1: guest environment cannot create/update `~/.ssh/authorized_keys` for the session
- s2: `sshd` has no matching authorized key for the connecting user
- D: SSH login fails (publickey / could-not-connect)
**Indicators:**
- root: [Step 4] serial log contains `No space left on device`
- s1: [Step 3] serial log shows guest-agent / `authorized_keys` write failures
- D: [Symptom] `Permission denied (publickey).` or `Could not connect, retrying...`
**Interventions:**
- **remediation** (root): stop the VM, snapshot the boot disk, grow it, then start the VM. `DISK_SIZE` is larger than the present size. A disk cannot be made smaller again and the larger disk is billed from then on, so the VM's owner agrees to the size. Most images then expand the root filesystem themselves; where `df -h` shows they did not, extend the partition and the filesystem. `DEVICE_NAME` and `PARTITION_NUMBER` are the disk and partition that `lsblk` shows mounted at `/` (for example `sda` and `1`), `PARTITION_NAME` its name there (`sda1`, `nvme0n1p1`); `resize2fs` is for ext4, and for xfs it is `sudo xfs_growfs /`.

  ```bash
  gcloud compute instances stop VM_NAME --zone=ZONE
  gcloud compute snapshots create SNAPSHOT_NAME --source-disk=BOOT_DISK_NAME --source-disk-zone=ZONE
  gcloud compute disks resize BOOT_DISK_NAME --zone=ZONE --size=DISK_SIZE
  gcloud compute instances start VM_NAME --zone=ZONE
  # On the VM, only if the filesystem did not grow by itself:
  lsblk
  sudo env TMPDIR=/dev/shm growpart /dev/DEVICE_NAME PARTITION_NUMBER
  sudo resize2fs /dev/PARTITION_NAME
  ```

  **Verification:** after restart run `df -h` on the VM and confirm free space on `/`; re-run Step 4 and confirm `No space left on device` no longer appears; SSH succeeds.
- **mitigation** (s1): restart the VM once and retry; a restart can free enough space for a login. Where it does not, the vendor's other option is a startup script that deletes files known to be unneeded. This runbook gives no command for it: the files cannot be listed before they are deleted, the deletion is permanent, and setting `startup-script` replaces a script the VM already has (the first command shows one). The owner of the VM's data decides which files go and writes that script; otherwise use the remediation above.

  ```bash
  gcloud compute instances describe VM_NAME --zone=ZONE --format="yaml(metadata.items)"
  gcloud compute instances stop VM_NAME --zone=ZONE
  gcloud compute instances start VM_NAME --zone=ZONE
  ```

  **Risk:** the stop ends everything running on the VM, and an ephemeral external IP address can change. **Duration:** one-time. **Verification:** SSH succeeds and `df -h` shows free space on `/`.

### Cause D: Guest agent or sshd is not running after boot
**Statement:** The `google-guest-agent` service (which provisions SSH keys) or the `sshd` daemon failed to start, so the VM does not accept SSH connections even though the network path is open.
**Chain:**
- root: `google-guest-agent.service` (or `sshd`) is stopped/failed on the VM
- s1: SSH keys are not provisioned and/or no daemon is listening on port 22
- D: client sees `Connection refused` or `Could not connect, retrying...`
**Indicators:**
- root: [Step 3] serial log has none of the Step 4 markers, and over the serial console `systemctl status` (the remediation's last command) shows the guest agent or the SSH unit not `active (running)`; the serial log's own wording for this differs by image
- s1: [Step 1] the troubleshooter's VM boot status tests fail while its network connectivity tests pass
- D: [Symptom] `Connection refused` or `Could not connect, retrying...`
**Interventions:**
- **remediation** (root): first wait until the VM has finished booting and retry. Then, via the serial console (or a rescue boot), check the guest agent and sshd; where one is disabled or stopped, enable and start it, then confirm both are active. The SSH unit is `sshd.service` on RHEL, Rocky and SUSE and `ssh.service` on Debian and Ubuntu; use the name the first command lists.

  ```bash
  systemctl list-unit-files 'ssh*.service' google-guest-agent.service
  sudo systemctl enable --now google-guest-agent.service
  sudo systemctl enable --now SSH_UNIT
  sudo systemctl status google-guest-agent.service SSH_UNIT
  ```

  **Verification:** `systemctl status` reports both services `active (running)`; re-run Step 1 and confirm its tests pass; SSH connects.
- **mitigation** (s1): if the services cannot be recovered in place, reset the instance to force a clean boot of the guest environment.

  ```bash
  gcloud compute instances reset VM_NAME --zone=ZONE
  ```

  **Risk:** a hard reset does not shut the guest OS down cleanly: running workloads stop at once, and in-memory state and writes not yet on disk are lost. The VM's owner agrees first. **Duration:** one-time recovery action. **Verification:** after reset, re-run Step 4 (no `emergency mode`) and Step 1; SSH succeeds.

### Cause E: VM boots into emergency mode (filesystem/fstab fault)
**Statement:** A filesystem error or a bad `/etc/fstab` entry drops the VM into systemd emergency mode before networking and sshd come up, leaving it unreachable over SSH.
**Chain:**
- root: corrupted filesystem or invalid `/etc/fstab` entry halts normal boot
- s1: systemd enters emergency mode; `sshd` and networking never start
- D: SSH connection times out / is refused
**Indicators:**
- root: [Step 4] serial log contains `emergency mode`
- s1: [Step 3] serial log shows boot halting before `sshd` / network targets reached
- D: [Symptom] `Operation timed out` / `Connection refused` on port 22
**Interventions:**
- **remediation** (root): snapshot the boot disk, then repair it on a running rescue VM and put it back. The VM is stopped for the whole repair. A filesystem repair changes the disk and can lose data; the snapshot is the way back, and the owner of the VM's data agrees before the repair runs. On the rescue VM, find the disk with `lsblk -d -o NAME,SERIAL` (its serial is `recovery`) and its Linux partition with `sudo fdisk -l /dev/NAME`. For a bad `/etc/fstab` entry, mount that partition and correct or comment out the entry. For a damaged filesystem, check and repair the partition while it is not mounted (`sudo fsck PARTITION` for ext4). Do not repair a partition you cannot match to the attached disk. Unmount before detaching.

  ```bash
  gcloud compute instances stop VM_NAME --zone=ZONE
  gcloud compute snapshots create SNAPSHOT_NAME --source-disk=BOOT_DISK_NAME --source-disk-zone=ZONE
  gcloud compute instances detach-disk VM_NAME --zone=ZONE --disk=BOOT_DISK_NAME
  gcloud compute instances attach-disk RESCUE_VM --zone=ZONE \
    --disk=BOOT_DISK_NAME --device-name=recovery
  # after the repair on RESCUE_VM:
  gcloud compute instances detach-disk RESCUE_VM --zone=ZONE --disk=BOOT_DISK_NAME
  gcloud compute instances attach-disk VM_NAME --zone=ZONE --disk=BOOT_DISK_NAME --boot
  gcloud compute instances start VM_NAME --zone=ZONE
  ```

  **Undo:** where the repair fails, the disk is restored from the snapshot. **Verification:** re-run Step 4 (`emergency mode` absent) and confirm SSH succeeds.

### Cause Z: Unidentified
**Statement:** None of the known causes above match the collected evidence; the root cause is not yet identified.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the Compute Engine SME / Google Cloud Support.

  ```bash
  gcloud compute instances describe VM_NAME --zone=ZONE > vm-describe.txt
  gcloud compute instances get-serial-port-output VM_NAME --zone=ZONE > serial.log
  gcloud compute firewall-rules list > firewall-rules.txt
  gcloud compute ssh VM_NAME --zone=ZONE --troubleshoot --tunnel-through-iap 2>&1 | tee ssh-troubleshoot.txt   # answer its prompt
  ```

  **Risk:** snapshot is read-only and safe; escalation may add latency. **Duration:** until SME review. **Verification:** the four artifacts are attached to the case and the SME confirms receipt.

## Prevention

- Standardize SSH access on IAP TCP forwarding: create one ingress rule allowing `tcp:22` from `35.235.240.0/20` and remove broad `0.0.0.0/0` port-22 rules so identity (not network) governs access.
- Enable OS Login project-wide and grant `roles/compute.osLogin` via IAM rather than distributing metadata SSH keys, keeping key/identity management centralized.
- Alert on boot-disk utilization (Ops Agent / Monitoring `disk/used_percent`) at 80% and 90% so full-disk lockouts are caught before they block SSH; size boot disks with headroom for logs.
- Add a Monitoring uptime/health signal and alert on instances entering non-running or repeated-reset states so guest-agent/emergency-mode boot faults surface proactively.
- Keep the Google guest environment package up to date in your images so `google-guest-agent` key provisioning stays reliable.

## Sources

- [Troubleshooting ssh errors](https://docs.cloud.google.com/compute/docs/troubleshooting/troubleshooting-ssh-errors) — core SSH troubleshooter usage (`--troubleshoot`, `--tunnel-through-iap`), serial console access, OS Login vs metadata key conflict, full-disk authorized_keys failure, `.ssh` permission requirements, exact error strings (`Permission denied (publickey)`, `Could not connect, retrying...`), `systemctl status/restart sshd.service`, `google-guest-agent.service` enable/start, emergency-mode and firewall `tcp:22` grep checks.
- [General tips for using Compute Engine](https://docs.cloud.google.com/compute/docs/troubleshooting/general-tips) — interactive serial-console access, the direct-internet-access conditions (external IP plus a default route to the internet gateway), and `gcloud compute ssh --ssh-key-file`.
- [Troubleshooting disk full resize](https://docs.cloud.google.com/compute/docs/troubleshooting/troubleshooting-disk-full-resize) — full boot disk detection (`No space left on device`), `gcloud compute instances stop/start`, `gcloud compute disks resize --size`, `growpart`/`resize2fs`/`df -h`, startup-script recovery.
- [Network access](https://docs.cloud.google.com/compute/docs/connect/ssh-best-practices/network-access) — IAP firewall best practice and the `35.235.240.0/20` IAP TCP-forwarding source range; `gcloud compute firewall-rules create ... --source-ranges=35.235.240.0/20`.
- [Using tcp forwarding](https://docs.cloud.google.com/iap/docs/using-tcp-forwarding) — IAP TCP forwarding source range and the requirement to allow `35.235.240.0/20` ingress to port 22.
