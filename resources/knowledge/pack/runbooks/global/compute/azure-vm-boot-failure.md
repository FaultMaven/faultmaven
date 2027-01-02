---
id: "azure-vm-boot-failure"
title: "Azure Linux VM fails to boot (kernel panic, fstab/disk errors, agent not Ready)"
domain: compute
service: azure-vm
symptom_class: [service_unavailable]
severity: critical
scope: global
version: "1.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [kernel-panic, fstab, emergency-mode, waagent, serial-console, az-vm-repair]
difficulty: advanced
---

## Symptom Recognition

- VM Agent status in the Azure portal is not **Ready**; SSH connection times out or is refused.
- Boot diagnostics / serial console log ends with a kernel panic line, e.g. `Kernel panic - not syncing: VFS: Unable to mount root fs on unknown-block(0,0)` or `Kernel panic - not syncing: Attempted to kill init!`.
- Serial console shows the systemd emergency prompt: `Welcome to emergency mode!` / `You are in emergency mode.` with `Give root password for maintenance`.
- Boot log shows `Timed out waiting for device ...`, `Dependency failed for Local File Systems`, and `Failed to mount /<mountpoint>`.
- Filesystem errors in the boot log: `EXT4-fs warning (device sda1): ext4_clear_journal_err:4532: Marking fs in need of filesystem check.`, `XFS (sdc1): Unmount and run xfs_repair`, `[FAILED] Failed to mount /data`.
- waagent log shows `An error occurred while retrieving the goal state` (`/var/log/waagent.log`).

## Applicability

- Azure Linux VMs (Ubuntu, RHEL, CentOS, SLES, Oracle Linux, etc.), Generation 1 and Generation 2, managed-disk based, ARM deployment model.
- Required access: an Azure role with read/write/delete on the resource group containing the target VM (Contributor or Owner at the resource group scope — VM Contributor is insufficient for `az vm repair`).
- Tools: Azure CLI 2.0.67 or later (`az --version`), the `vm-repair` and `serial-console` CLI extensions, and serial console enabled on the VM. The serial console needs boot diagnostics enabled on the VM and the Virtual Machine Contributor role or higher on it.
- Outbound port 443 from the repair VM is required for `az vm repair run`. A single repair script can run for at most 90 minutes and cannot be canceled.

## Diagnostic Steps

### Step 1: Capture the serial / boot diagnostics log

```bash
az vm show --name myVM --resource-group myResourceGroup --query diagnosticsProfile.bootDiagnostics
az vm boot-diagnostics get-boot-log --name myVM --resource-group myResourceGroup | tail -n 120
```

The first command shows whether boot diagnostics is enabled (`"enabled": true`). Only where it is not, enable it with `az vm boot-diagnostics enable --name myVM --resource-group myResourceGroup`; this changes the VM's configuration, and with no `--storage` it uses managed storage. The serial console of Step 2 needs it as well.

Expected output: the last screens of the boot console. A healthy VM ends at a login prompt; a failing VM ends at a `Kernel panic`, `emergency mode`, or `Failed to mount` line.

### Step 2: Connect to the serial console and read the failure

```bash
az serial-console connect --name myVM --resource-group myResourceGroup
```

Expected output: an interactive serial console. Scroll to the end of the boot output and note the exact terminal line (`Kernel panic - not syncing: ...`, `Welcome to emergency mode!`, or a `[FAILED] Failed to mount` entry).

### Step 3: Inspect the OS disk from a repair VM (offline)

```bash
az extension add -n vm-repair
az vm repair create -g myResourceGroup -n myVM --verbose
# SSH into the repair VM, then identify the attached copy of the OS disk:
sudo lsblk -f
```

This step changes the subscription: it creates a new resource group with a repair VM of the same size and region as the failed VM, and a copy of the failed VM's OS disk attached to it. They are billed until they are deleted. The command prompts for the repair VM's admin user name and password and whether it gets a public IP; let it prompt, so the password is not on a command line or in shell history. `-g` and `-n` name the failed VM here and in every later `az vm repair` command, in the same letter case.

Expected output: `az vm repair create` reports the new repair resource group and repair VM name; `lsblk -f` lists the attached OS disk partitions, their FSTYPE (ext4/xfs/LVM2_member), UUIDs, and mountpoints.

### Step 4: Check the Azure Linux Agent (provisioning) once the VM is reachable

```bash
sudo systemctl status walinuxagent || sudo systemctl status waagent
sudo tail -n 50 /var/log/waagent.log
curl --max-time 10 'http://168.63.129.16/?comp=versions'
```

Expected output: `Active: active (running)` for a healthy agent; the `curl` to the WireServer returns an XML version list. A failing agent is `inactive`/`failed`, or `waagent.log` shows `An error occurred while retrieving the goal state`, or the `curl` hangs/fails.

## Causes

### Cause A: Bad kernel after upgrade/downgrade leaves no usable initramfs
**Statement:** A recent kernel package change installed a kernel whose initramfs is missing or incompatible, so the kernel cannot mount the root filesystem and panics at boot.
**Chain:**
- root: kernel upgrade/downgrade left the default GRUB kernel without a valid initramfs
- s1: kernel cannot locate the root block device at boot
- D: VM panics before init and never reaches a login prompt
**Indicators:**
- root: [Step 2] the panic line is `VFS: Unable to mount root fs on unknown-block(0,0)`, or GRUB reports `error: file '/initramfs-<version>.img' not found`; `Attempted to kill init!` alone has other origins (SELinux, missing files, libraries or partitions) and is not this Cause
- s1: [Step 1] boot log ends at the kernel panic banner
- D: [Symptom] VM Agent status is not Ready and SSH is unreachable
**Interventions:**
- **mitigation** (s1): boot the previous known-good kernel from the GRUB menu via the serial console.

  ```bash
  az serial-console connect --name myVM --resource-group myResourceGroup
  # At the GRUB menu, press a key to halt the countdown, select "Advanced options",
  # then choose the previous kernel entry and press Enter to boot it.
  ```

  **Risk:** boots an older kernel that may miss security fixes; default kernel is unchanged so the next reboot panics again. **Duration:** until the broken kernel is fixed or removed. **Verification:** VM reaches a login prompt; `uname -r` shows the previous kernel.
- **remediation** (root): regenerate the initramfs on the copy of the OS disk that the repair VM from Step 3 holds, with the vendor's ALAR action `initrd`, then swap the repaired copy in. `az vm repair restore` replaces the VM's OS disk with the repaired copy; the VM's owner decides before it is run. Neither the original disk nor the copy is deleted by it. It asks before it deletes the repair resources.

  ```bash
  az vm repair run -g myResourceGroup -n myVM --run-id linux-alar2 --parameters initrd --run-on-repair --verbose
  az vm repair restore -g myResourceGroup -n myVM --verbose
  ```

  By hand instead of the script: in a chroot of the copied disk on the repair VM, regenerate the initramfs for the kernel version the panic names, written out (`uname -r` there gives the repair VM's own kernel). On RHEL: `depmod -a VERSION`, then `dracut -f /boot/initramfs-VERSION.img VERSION`; then regenerate the GRUB configuration. **Undo:** the original OS disk is kept in the VM's resource group; putting it back is another OS-disk swap, which the VM's owner decides. **Verification:** re-run Step 1; the boot log reaches a login prompt and no `Kernel panic` line is present.

### Cause B: Invalid /etc/fstab entry blocks systemd local-fs target
**Statement:** An `/etc/fstab` entry references a device/UUID that is wrong or absent and lacks the `nofail` option, so systemd waits for the device, fails the local-filesystems target, and drops the VM into emergency mode.
**Chain:**
- root: fstab entry has a wrong UUID/device name and no `nofail` option
- s1: systemd times out waiting for the device and fails `Local File Systems`
- s2: boot is diverted into emergency mode requiring a root password
- D: VM never reaches multi-user; SSH unreachable and agent not Ready
**Indicators:**
- root: [Step 2] at the serial console's root prompt, `cat /etc/fstab` beside `blkid` shows an entry pointing at a device/UUID that `blkid` does not list, without `nofail`
- s1: [Step 1] boot log shows `Timed out waiting for device` and then `Dependency failed for Local File Systems`; the second line alone does not separate this Cause, since a mount that fails on an `EXT4-fs` or `XFS` error (filesystem corruption) prints it too
- s2: [Step 2] serial console shows the emergency-mode banner
- D: [Symptom] VM Agent status is not Ready
**Interventions:**
- **mitigation** (s2): in single-user/emergency mode over the serial console, comment out the offending line and reboot. Where the `cp` reports `Read-only file system`, make root writable first with `mount -o remount,rw /`, then repeat it.

  ```bash
  cp -p /etc/fstab /etc/fstab.before-edit
  vi /etc/fstab          # comment out (#) the failing data-disk line; do not delete it
  mount -a               # validate remaining entries report no errors
  reboot -f
  ```

  **Risk:** the affected filesystem is not mounted until the entry is corrected; commenting a system mount can break the OS. **Duration:** until the entry is fixed and `nofail` added. **Verification:** the VM reaches a bash prompt in the serial console and SSH succeeds.
- **defensive_fix** (root): correct the entry to use the partition UUID and add `nofail` so a missing data disk never blocks boot.

  ```bash
  blkid                  # read the real UUID of the data filesystem
  # Replace the fstab line with the UUID form, e.g.:
  #   UUID=<uuid>  /data   xfs   defaults,nofail   0  0
  mount -a
  ```

  **Verification:** re-run Step 1 after a reboot; no `Dependency failed for Local File Systems` and no emergency-mode banner appear.

### Cause C: Disk/filesystem corruption on a mounted volume
**Statement:** A filesystem on an attached disk is corrupted (ext4 journal/inode or xfs metadata damage), so the mount fails its consistency check and systemd diverts the boot into emergency mode.
**Chain:**
- root: ext4/xfs metadata on the disk is corrupted
- s1: the mount unit fails its filesystem check and cannot mount the volume
- s2: boot is diverted into emergency mode
- D: VM never reaches multi-user; SSH unreachable and agent not Ready
**Indicators:**
- root: [Step 1] boot log shows the kernel filesystem driver flagging corruption
- s1: [Step 1] a specific mount fails
- s2: [Step 2] serial console shows `You are in emergency mode.`
- D: [Symptom] VM Agent status is not Ready
**Interventions:**
- **remediation** (root): take a snapshot of the disk, then repair the filesystem while it is not mounted. The repair changes the data on the disk and data loss may occur (ext4 puts files it cannot place into `lost+found`); the snapshot is the only way back, so the data's owner agrees before the repair runs. For root or `/usr`, work on the repair VM from Step 3 and do not mount the problem disk's volumes there. `DEVICE` is the partition or logical volume that `lsblk -f` shows with the failing filesystem and no mountpoint. Do not repair a device that shows a mountpoint or that you cannot match to the boot log's error.

  ```bash
  az snapshot create -g myResourceGroup -n before-fs-repair --source DISK_RESOURCE_ID
  lsblk -f
  fsck -y DEVICE          # ext4: repeat until it reports "clean"
  xfs_repair -n DEVICE    # xfs: check only, changes nothing
  xfs_repair DEVICE       # xfs: repair
  ```

  Where `xfs_repair` refuses because of a dirty log, the remaining option, `xfs_repair -L`, discards the log and often results in data loss; this runbook gives no command for it, and the data's owner decides. **Verification:** `fsck` exits with a `clean` status (or `xfs_repair` completes without errors); after `az vm repair restore`, re-run Step 1 and confirm the VM boots to a login prompt.

### Cause D: Azure Linux Agent cannot reach the WireServer, so provisioning never completes
**Statement:** The Azure Linux Agent (waagent) is stopped or is blocked from reaching the host WireServer at 168.63.129.16 (firewall/iptables/proxy on ports 80, 443, 32526), so the VM Agent never reports Ready even though the OS itself boots.
**Chain:**
- root: waagent is not running, or outbound access to 168.63.129.16 is blocked
- s1: the agent cannot retrieve the goal state from the Fabric Controller
- D: VM Agent status stays not Ready and extensions/provisioning fail
**Indicators:**
- root: [Step 4] `waagent.log` reports a goal-state retrieval error
- root: [Step 4] WireServer connectivity probe fails
- D: [Symptom] VM Agent status in the portal is not Ready
**Interventions:**
- **remediation** (root): restart the agent (start it where it is stopped) and wait a few minutes. Where the probe below still fails, something blocks 168.63.129.16 on port 80, 443 or 32526: a local firewall on the VM (iptables or another product) or a proxy. The change, in words: the rule that drops this traffic is removed or an allow rule for 168.63.129.16 is put before it. The owner of the VM's firewall policy decides and makes it. This runbook gives no command that changes a firewall rule.

  ```bash
  sudo systemctl restart walinuxagent || sudo systemctl restart waagent
  sudo iptables -S                                  # read only: policies and rules, look for DROP/REJECT
  curl --max-time 10 'http://168.63.129.16/?comp=versions'   # must return XML versions
  ```

  **Verification:** re-run Step 4; `systemctl status` shows `active (running)`, the `curl` succeeds, and the portal VM Agent status returns to Ready.
- **defensive_fix** (root): keep the agent current by enabling auto-update so a stale agent does not silently go Not Ready.

  ```bash
  sudo sed -i 's/^AutoUpdate.Enabled=.*/AutoUpdate.Enabled=y/' /etc/waagent.conf
  sudo systemctl restart walinuxagent || sudo systemctl restart waagent
  ```

  **Verification:** `grep -n '^AutoUpdate\.' /etc/waagent.conf` returns `AutoUpdate.Enabled=y` and the agent restarts cleanly. Where it also returns an `AutoUpdate.UpdateToLatestVersion` line (agent 2.10.0.8 and later), that line overrides this one: it is the one to set to `y` by hand. No output means the file has no active line for the setting (commented out or absent) and the `sed` changed nothing; the line is then added by hand.

### Cause Z: Unidentified
**Statement:** The boot failure does not match any known cause above and requires a full diagnostic capture before escalation.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a complete diagnostic snapshot and escalate to the compute/VM SME.

  ```bash
  az vm boot-diagnostics get-boot-log --name myVM --resource-group myResourceGroup > boot.log
  az vm get-instance-view --name myVM --resource-group myResourceGroup \
    --query "instanceView.statuses" -o json > instance-view.json
  az snapshot create -g myResourceGroup -n myVM-osdisk-snap \
    --source "$(az vm show -g myResourceGroup -n myVM --query storageProfile.osDisk.managedDisk.id -o tsv)"
  ```

  **Risk:** none beyond minor snapshot storage cost; no change to the running VM. **Duration:** until the SME responds. **Verification:** `boot.log`, `instance-view.json`, and the OS-disk snapshot exist and are attached to the escalation ticket.

## Prevention

- Add `nofail` to every non-critical data-disk entry in `/etc/fstab` and mount by UUID (`blkid`), so a missing or corrupt data disk never blocks boot (only `/`, `/usr`, `/var` should omit `nofail`).
- After any kernel change, reboot once in a maintenance window and verify the VM boots before relying on it; keep the previous kernel installed so GRUB can fall back.
- Enable boot diagnostics on every VM (`az vm boot-diagnostics enable`) and ensure the serial console is enabled, so failures are diagnosable without a repair VM.
- Keep `AutoUpdate.Enabled=y` in `/etc/waagent.conf` and never block outbound access to 168.63.129.16 on ports 80/443/32526.
- Schedule periodic filesystem health checks and snapshot OS disks before disruptive maintenance so a known-good restore point exists.

## Sources

- [Welcome virtual machines linux](https://learn.microsoft.com/en-us/troubleshoot/azure/virtual-machines/linux/welcome-virtual-machines-linux) — "VM is not booting" index (kernel panic, fstab, filesystem, agent articles).
- [Linux kernel panic troubleshooting](https://learn.microsoft.com/en-us/troubleshoot/azure/virtual-machines/linux/linux-kernel-panic-troubleshooting) — exact kernel-panic strings, serial-console recovery, previous-kernel boot, repair-VM/initramfs path.
- [Linux virtual machine cannot start fstab errors](https://learn.microsoft.com/en-us/troubleshoot/azure/virtual-machines/linux/linux-virtual-machine-cannot-start-fstab-errors) — emergency-mode/dependency-failed strings, fstab edit + `nofail`, `mount -a`, `reboot -f`, ALAR `repair-button fstab`.
- [Linux recovery cannot start file system errors](https://learn.microsoft.com/en-us/troubleshoot/azure/virtual-machines/linux/linux-recovery-cannot-start-file-system-errors) — ext4/xfs corruption strings, `lsblk -f`, `fsck -y`, `xfs_repair -n/-L`.
- [Linux azure guest agent](https://learn.microsoft.com/en-us/troubleshoot/azure/virtual-machines/linux/linux-azure-guest-agent) — waagent status/restart, `/var/log/waagent.log` goal-state error, 168.63.129.16 WireServer `curl` probe, AutoUpdate setting.
- [Repair linux vm using azure virtual machine repair commands](https://learn.microsoft.com/en-us/troubleshoot/azure/virtual-machines/linux/repair-linux-vm-using-azure-virtual-machine-repair-commands) — exact `az extension add -n vm-repair`, `az vm repair create/run/restore`, `az vm boot-diagnostics enable` syntax and role requirements.
