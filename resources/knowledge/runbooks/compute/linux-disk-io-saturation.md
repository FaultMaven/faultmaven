---
id: "linux-disk-io-saturation"
title: "Linux Disk I/O Saturation"
domain: compute
service: linux
symptom_class: [latency, disk_full]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [iostat, iotop, blktrace, io-scheduler, iowait, nvme, ebs, sysstat]
difficulty: advanced
---

## Symptom Recognition

- `iostat -xz 1` shows `%util` at or above 90% on one or more block devices (this means saturation only for a device that serves requests serially, such as a single HDD; for SSD, NVMe, cloud volumes and RAID arrays judge by latency and queue length)
- `r_await`/`w_await` (`await` in older sysstat) above 20 ms on SSD or above 50 ms on HDD, with `aqu-sz` (`avgqu-sz` in older sysstat) greater than 1
- `mpstat` shows `%iowait` sustained above 20%
- `top` or `ps aux` shows multiple processes in `D` (uninterruptible sleep) state
- Application-level timeouts on database queries, log writes, or file operations with no corresponding CPU spike
- `vmstat` shows non-zero `si`/`so` columns indicating active swap I/O
- Cloud provider metrics: AWS EBS `VolumeQueueLength` above 1 or `BurstBalance` approaching 0 on gp2 volumes

## Applicability

- Linux kernel 4.18+ with any storage backend: local HDD, SSD, NVMe, AWS EBS, GCP Persistent Disk, Azure Managed Disks, SAN/NAS
- Requires root or sudo access
- Tools required: `sysstat` package (`iostat`, `pidstat`, `sar`, `mpstat`), `iotop`, optionally `blktrace`/`blkparse`/`btt` for advanced tracing
- Cause A covers PostgreSQL and MySQL 8.0/8.4 commands
- For cloud volumes, requires cloud CLI access (`aws`, `gcloud`, or `az`) to inspect provisioned limits and modify IOPS/throughput settings
- In the commands, replace each `<...>` with a value read on the host; `<device>` is the kernel name from Step 1, such as `sda` or `nvme0n1`

## Diagnostic Steps

### Step 1: Confirm I/O saturation and identify the bottleneck dimension

```bash
iostat -xz 1 5
```

Expected output: per-device statistics; the first report is the average since boot, the next four are one-second intervals. Key columns: `%util` (share of time the device had requests in flight; not a capacity measure for SSD, NVMe or RAID), `r_await` and `w_await` (average read/write latency in ms, queue time included), `aqu-sz` (average queue length; `avgqu-sz` in older sysstat), `r/s` and `w/s` (IOPS), `rkB/s` and `wkB/s` (throughput). Older sysstat also prints a combined `await`.

### Step 2: Identify which processes are generating I/O

```bash
iotop -oPa
```

Expected output: processes sorted by disk I/O, showing `DISK READ`, `DISK WRITE` and the `IO>` percentage. The `-o` flag shows only active I/O processes, `-P` shows processes not threads; with `-a` the two columns are accumulated amounts, not bytes per second (drop `-a` to see the rate). `iotop` reports bytes, not IOPS, and no file names.

### Step 3: Check for swap thrashing

```bash
vmstat 1 5
```

Expected output: columns include `si` (memory swapped in from disk per second) and `so` (memory swapped out to disk per second), in KiB unless `-S` changes the unit. Sustained non-zero values (rule of thumb: above 100 KiB/s) indicate the system is actively swapping, converting a memory problem into an I/O bottleneck. The first line is the average since boot.

### Step 4: Measure CPU-level I/O wait

```bash
mpstat 1 5
```

Expected output: the average over all CPUs (add `-P ALL` for one line per CPU), including `%iowait`. As a rule of thumb, a value above 20% combined with low `%usr` and `%sys` points to I/O as the bottleneck; `%iowait` is idle time with I/O outstanding, so a busy CPU can hide it.

### Step 5: Check the active I/O scheduler

```bash
cat /sys/block/<device>/queue/scheduler
```

Expected output: available schedulers with the active one in brackets, e.g. `[mq-deadline] none kyber bfq`.

### Step 6: Check device type and IOPS/throughput limits

```bash
cat /sys/block/<device>/queue/rotational
lsblk -o NAME,SIZE,TYPE,ROTA,MOUNTPOINT
# EBS only: the volume's provision, and whether the workload exceeded it in the last hour
aws ec2 describe-volumes --volume-ids <volume-id> \
  --query 'Volumes[0].{Type:VolumeType,IOPS:Iops,Throughput:Throughput}'
aws cloudwatch get-metric-statistics --namespace AWS/EBS \
  --metric-name VolumeIOPSExceededCheck \
  --dimensions Name=VolumeId,Value=<volume-id> \
  --start-time "$(date -u -d '1 hour ago' +%Y-%m-%dT%H:%M:%SZ)" \
  --end-time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --period 60 --statistics Maximum
```

Expected output: `rotational` returns `1` for HDD, `0` for SSD/NVMe. Compare observed `r/s + w/s` from Step 1 against device-rated IOPS (gp3 EBS: 3,000 baseline, up to 80,000 provisioned; io2: up to 256,000 on Nitro instances; rough orders of magnitude for local devices: SATA SSD 10,000–100,000, NVMe 100,000–1,000,000+). For EBS, run the `aws` commands in the volume's own account and region, and the last one again with `VolumeThroughputExceededCheck`: 1 means the workload exceeded the provision, 0 that it did not (Nitro instances only).

### Step 7: Identify the top I/O-generating files or directories

```bash
lsof +D /var/log | sort -k7 -rn | head -10
```

Expected output: open files sorted by the `SIZE/OFF` column (file size or offset, not a write rate). Run it twice a few seconds apart: the file whose value grows fastest is the one being written most.

### Step 8: Check filesystem mount options and fragmentation

```bash
df -hT
mount | grep -E 'sda|nvme|xvd'
e4defrag -c /dev/<partition> 2>/dev/null
```

Expected output: filesystem type and mount options. Without `noatime` the kernel default is `relatime`, which updates the access time only when it is not newer than the last modification or is more than a day old; only `strictatime` writes on every read. `e4defrag -c` (ext4, run as root) prints a fragmentation score; its own output says whether defragmentation is needed.

### Step 9: Check RAID array status

```bash
cat /proc/mdstat
```

Expected output: status of `md` arrays. A line such as `[====>................]  recovery = 22.3%` indicates a rebuild/resync is in progress, consuming bandwidth on member drives.

## Causes

### Cause A: Database write amplification saturating write IOPS

**Statement:** A database process (PostgreSQL, MySQL, MongoDB) is issuing continuous high-volume writes through WAL/redo logging, checkpointing, or compaction, saturating write IOPS capacity.

**Chain:**
- root: a misconfigured database engine (e.g. low `checkpoint_completion_target`, high `innodb_io_capacity`) compresses WAL/redo, checkpoint, and compaction writes into short bursts
- s1: those write bursts exceed the block device's IOPS ceiling
- s2: queue depth climbs above 1 and `w_await` rises while application read queries queue behind the write backlog
- D: the device's queue stays full and applications see I/O timeouts (Symptom Recognition)

**Indicators:**
- root: [Step 2] `iotop` shows `postgres`, `mysqld`, or `mongod` at the top of the I/O list with sustained high `DISK WRITE`
- s2: [Step 1] `w_await` is significantly higher than `r_await` and `aqu-sz` stays above 1

**Interventions:**
- **remediation** (root): persist IOPS-friendly database tuning so checkpoint/flush I/O stays within device capacity across restarts.

  ```bash
  # PostgreSQL: the ALTER SYSTEM in the mitigation below already persists, in
  # postgresql.auto.conf, which overrides postgresql.conf. To keep it in postgresql.conf
  # instead: edit the ONE file this names, ALTER SYSTEM RESET the parameter, then reload
  sudo -u postgres psql -p <port> -c "SHOW config_file;"
  sudo -u postgres psql -p <port> -c "SELECT pg_reload_conf();"

  # MySQL: SET GLOBAL is lost at restart; write the values that worked to its option file
  # [mysqld]
  # innodb_io_capacity = <lower-value>
  # innodb_io_capacity_max = <lower-max>
  ```

  **Verification:** `iostat -xz 1 60` shows `w_await` and `aqu-sz` declining under normal write load.
- **mitigation** (root): spread checkpoint I/O / cap background flush live to immediately flatten the write bursts.

  ```bash
  # PostgreSQL 13 and older (0.9 is the default from 14); the first line prints the undo
  sudo -u postgres psql -p <port> -c "SHOW checkpoint_completion_target;"
  sudo -u postgres psql -p <port> -c "ALTER SYSTEM SET checkpoint_completion_target = '0.9';"
  sudo -u postgres psql -p <port> -c "SELECT pg_reload_conf();"

  # MySQL: read the current values (the undo), then set LOWER ones
  mysql -e "SELECT @@innodb_io_capacity, @@innodb_io_capacity_max, @@innodb_flush_sync;"
  mysql -e "SET GLOBAL innodb_io_capacity = <lower-value>;"
  mysql -e "SET GLOBAL innodb_io_capacity_max = <lower-max>;"
  # Both are ignored in checkpoint bursts while innodb_flush_sync is ON (the default)
  ```

  **Risk:** More WAL may stay on disk between checkpoints; slower InnoDB flushing raises the dirty page count. Undo: set the values read first. The database's owner decides. **Duration:** Effective at once; review after 30 minutes. **Verification:** `iostat -xz 1 60` shows `w_await` and `aqu-sz` declining.

### Cause B: Log flooding from debug-level logging in production

**Statement:** An application or system service is writing debug or trace logs at a rate that exceeds the filesystem's sustainable write throughput.

**Chain:**
- root: a service is configured at debug/trace level, generating an order of magnitude more log volume than info-level
- s1: synchronous `write()` calls from application threads push log volume to megabytes per second
- s2: the device's write-throughput ceiling is reached, so writer threads block on `write()` and enter D-state
- D: `w_await` climbs and the device saturates, stalling other workloads (Symptom Recognition)

**Indicators:**
- root: [Step 7] `lsof +D /var/log` (run twice) shows one log file growing fast and the application process that holds it open
- s1: [Step 2] `iotop` shows the process that holds that log file open (Step 7) near the top by `DISK WRITE`

**Interventions:**
- **remediation** (root): set the application log level to INFO/WARN permanently so it stops emitting high-volume debug output.

  ```bash
  # Set application log level to INFO or WARN via its config file/environment variable
  # Example for a Java app: LOG_LEVEL=INFO in /etc/app/env
  # Persist journald rate-limit via the .conf file created in the mitigation
  ```

  **Risk:** An application that reads its log level only at start needs a restart, which interrupts it: its owner decides. **Verification:** `iostat -xz 1 10` shows `wkB/s` and `w_await` back near baseline.
- **mitigation** (s1): where the verbose source logs to the journal, rate-limit journald to cap the write rate while the source is being reconfigured (default limit: 10000 messages in 30s per service).

  ```bash
  # 500 messages per 30s is an example; replaces a drop-in of this name
  sudo mkdir -p /etc/systemd/journald.conf.d/
  sudo tee /etc/systemd/journald.conf.d/rate-limit.conf <<'EOF'
  [Journal]
  RateLimitIntervalSec=30s
  RateLimitBurst=500
  EOF
  systemctl status systemd-journald --no-pager
  sudo systemctl restart systemd-journald
  ```

  **Risk:** Messages over the limit are dropped for good (journald records only how many), for every service, errors included. It limits only what services send to the journal; an application that writes its own file under `/var/log` (the Step 7 indicator) is not slowed by it: lower that application's log level instead. Undo: remove `rate-limit.conf` and restart `systemd-journald`. The owner of the host's logging decides. **Duration:** Until logging configuration is permanently updated. **Verification:** `iostat -xz 1 10` shows `wkB/s` and `w_await` back near baseline.

### Cause C: Backup or snapshot job generating sustained sequential I/O

**Statement:** A backup process (rsync, tar, mysqldump, pg_dump, cloud snapshot agent) is running during peak hours and consuming the device's full read or write throughput.

**Chain:**
- root: a backup job (rsync, tar, mysqldump, pg_dump, snapshot agent) runs during peak hours at maximum, unthrottled speed
- s1: it reads source data sequentially at full speed while writing the destination, producing competing read/write streams (or CPU-heavy on-the-fly compression reading the source flat-out)
- s2: combined streams saturate device throughput; `r_await` and/or `wkB/s` spike near the rated ceiling
- D: read-dependent application queries queue behind the backup and latency climbs (Symptom Recognition)

**Indicators:**
- root: [Step 2] `iotop` shows `rsync`, `tar`, `mysqldump`, `pg_dump`, or a cloud backup agent process at the top with high `DISK READ` or `DISK WRITE`
- s2: [Step 1] `rkB/s` or `wkB/s` is near the device's rated throughput ceiling while `r_await` or `w_await` climbs

**Interventions:**
- **remediation** (root): schedule backups off-peak with idle I/O class so they do not compete with production load.

  ```bash
  # Schedule backups off-peak; the idle I/O class helps only where the scheduler honours it (not none)
  # In crontab: 0 2 * * * ionice -c 3 nice -n 19 /usr/local/bin/backup.sh
  ```

  **Verification:** Backup window no longer overlaps peak; `iostat -xz 1 5` during business hours shows throughput and latency at baseline.
- **mitigation** (s1): lower the in-flight backup's I/O priority, or pause it, to free throughput now.

  ```bash
  # List the matches (-f matches whole command lines), then act only on the backup PID you read
  pgrep -af rsync
  ps -o pid,user,lstart,cmd -p <PID>
  # Idle I/O class: reads and direct or synchronous writes only. Honoured by bfq, by
  # mq-deadline from kernel 5.14, by cfq where 4.18 offers it; not under none or kyber
  ionice -p <PID>                 # the present class: the undo
  sudo ionice -c 3 -p <PID>
  # Or pause it. To resume: kill -CONT <PID>
  sudo kill -STOP <PID>
  ```

  **Risk:** Low for a file copy: nothing is lost, the backup takes longer. A stopped process keeps its locks, open files and connections, and the far end of a network copy may time out; do not stop `mysqldump` or `pg_dump` this way (they hold locks or an open transaction in the database). A job under a supervisor may be restarted. The owner of the backup job decides. Resume with `kill -CONT` on the same PID when off-peak. **Duration:** Resume the backup during off-peak hours (e.g. 02:00–05:00). **Verification:** `iostat -xz 1 5` shows `r_await`/`w_await` returning to baseline.

### Cause D: Swap thrashing converting memory pressure into I/O saturation

**Statement:** The system is actively paging anonymous memory to and from swap, generating random I/O that saturates the storage device independently of application workload.

**Chain:**
- root: resident memory exceeds physical RAM, so the kernel page-reclaim algorithm starts paging anonymous memory
- s1: each reclaim event issues a small random read (swap in) or write (swap out) to the swap partition/file
- s2: at high swap rates these random requests queue alongside application I/O and latency climbs sharply
- D: the device saturates even though no application workload explains the load (Symptom Recognition)

**Indicators:**
- root: [Step 3] `vmstat` shows `si` or `so` above 100 (KiB/s; a rule of thumb) sustained across multiple 1-second intervals
- s2: [Step 1] the device is busy but neither `r/s` nor `w/s` corresponds to a known application workload

**Interventions:**
- **remediation** (root): relieve the underlying memory pressure (the swap I/O is secondary) by shrinking the memory-heavy process, adding RAM, or tuning OOM scores.

  ```bash
  # Identify the memory-heavy process
  ps aux --sort=-%mem | head -10
  # Reduce its memory footprint, add RAM, or add OOM score tuning
  # See linux-oom-killer runbook for full memory pressure resolution
  ```

  **Verification:** `vmstat 1 10` shows `si` and `so` drop to 0; `iostat` shows latency returning to baseline.
- **mitigation** (s1): lower swappiness so the kernel prefers page-cache eviction over swap, reducing random swap I/O.

  ```bash
  sysctl vm.swappiness            # the undo; go on only if it is above 10
  sudo sysctl vm.swappiness=10
  ```

  **Risk:** Low. Reducing swappiness nudges the kernel to prefer page cache eviction over swap, but does not eliminate swap when memory is truly exhausted, and evicting page cache adds file re-reads. Undo: set the value read first (default 60). **Duration:** Until next reboot; persist with `echo 'vm.swappiness=10' | sudo tee /etc/sysctl.d/99-swap.conf`. **Verification:** `vmstat 1 10` shows `si`/`so` falling.

### Cause E: I/O scheduler mismatch reducing device throughput

**Statement:** The active I/O scheduler is suboptimal for the storage device type, causing unnecessary serialization or reordering overhead that reduces effective throughput.

**Chain:**
- root: the active scheduler is mismatched to the device (e.g. `bfq` on fast NVMe, or `none` on an HDD with mixed workloads)
- s1: the scheduler adds per-request overhead the device does not need, or allows request starvation the device cannot internally reorder away
- s2: effective IOPS the device can service drops, so saturation appears at loads below its rated capacity
- D: latency rises under otherwise-normal load (Symptom Recognition)

**Indicators:**
- root: [Step 5] Active scheduler is `bfq` on a fast SSD/NVMe (its per-request overhead limits the IOPS one CPU can process), or `none` on an HDD (no reordering of requests)
- root: [Step 6] `rotational` gives the device class. A rule of thumb only: the kernel documentation ranks no scheduler per device type and calls `kyber` suitable for fast devices; confirm by comparing `r_await`/`w_await` under the same load after the switch

**Interventions:**
- **remediation** (root): once the live switch below proved better, pin the scheduler per device class via a udev rule so it survives reboots.

  ```bash
  # Replaces a file of this name. Keep only the lines you need, with names that Step 5 lists
  sudo tee /etc/udev/rules.d/60-io-scheduler.rules <<'EOF'
  ACTION=="add|change", KERNEL=="sd[a-z]", ATTR{queue/rotational}=="0", ATTR{queue/scheduler}="none"
  ACTION=="add|change", KERNEL=="nvme[0-9]*", ATTR{queue/scheduler}="none"
  ACTION=="add|change", KERNEL=="sd[a-z]", ATTR{queue/rotational}=="1", ATTR{queue/scheduler}="mq-deadline"
  EOF
  sudo udevadm control --reload && sudo udevadm trigger --subsystem-match=block
  ```

  **Risk:** Applies to every matching disk on the host. Undo: remove the file, reload, and write back the names read first. **Verification:** `cat /sys/block/<device>/queue/scheduler` shows the new name in brackets; if not, the device does not offer that name.
- **mitigation** (root): switch the scheduler live (no unmount) to restore throughput immediately while the udev rule is being deployed.

  ```bash
  # The bracketed name is the undo; only a name listed here can be written
  # (4.18 may list noop/deadline/cfq: none and mq-deadline then fail)
  cat /sys/block/<device>/queue/scheduler

  # ONE of the two. For SSD/NVMe: none (device-managed queue)
  echo "none" | sudo tee /sys/block/<device>/queue/scheduler
  # For HDD or mixed database workloads: mq-deadline
  echo "mq-deadline" | sudo tee /sys/block/<device>/queue/scheduler
  ```

  **Risk:** Low: live and reversible. If latency gets worse, write back the name read first. Under `none`, `ionice` has no effect. **Duration:** Until next reboot; persist via udev rules. **Verification:** `iostat -xz 1 30` shows lower `r_await`/`w_await` under the same load.

### Cause F: Cloud EBS volume hitting provisioned IOPS or throughput ceiling

**Statement:** An AWS EBS volume has reached its provisioned IOPS or throughput limit, causing all additional I/O requests to queue and latency to climb.

**Chain:**
- root: application workload (database writes, log ingestion, backups) exceeds the EBS volume's provisioned IOPS/throughput quota (e.g. gp3 baseline 3,000 IOPS / 125 MiB/s)
- s1: the EBS subsystem throttles excess requests and queues them; CloudWatch `VolumeQueueLength` climbs
- s2: from the OS the volume shows rising latency although the backing SSD is not physically saturated: the limit is the provisioned quota
- D: every additional I/O request queues and application latency climbs (Symptom Recognition)

**Indicators:**
- root: [Step 1] `r/s + w/s` (or `rkB/s + wkB/s`) sits at the volume's own provisioned IOPS (or throughput), as [Step 6] `describe-volumes` returns them, not at a fixed 3,000; `%util` proves nothing on EBS
- s2: [Step 6] CloudWatch `VolumeIOPSExceededCheck` or `VolumeThroughputExceededCheck` is 1 for the volume (Nitro instances). No datapoints (not a Nitro instance, or a Multi-Attach volume) decide nothing. If both are 0, look at the instance type's own EBS limit and at Causes A–D

**Interventions:**
- **remediation** (root): raise the gp3 IOPS/throughput provision to above the measured peak (no downtime), removing the quota ceiling.

  ```bash
  # Check current volume configuration
  aws ec2 describe-volumes --volume-ids <volume-id> \
    --query 'Volumes[0].{Type:VolumeType,IOPS:Iops,Throughput:Throughput}'

  # gp3 only. 6000/250 are examples: set values ABOVE those just read, never below
  aws ec2 modify-volume \
    --volume-id <volume-id> \
    --iops 6000 \
    --throughput 250
  ```

  **Risk:** Medium. A modification takes from minutes to hours and cannot be cancelled; the next one must wait for `completed`, and at most four are allowed per volume in 24 hours. You pay for the new IOPS and throughput: the owner of the volume and its cost decides. **Verification:** `iostat -xz 1 10` shows latency back at baseline under the same load, and both `ExceededCheck` metrics are 0.
- **mitigation** (s2): shed or defer non-critical I/O (pause backups, drop log verbosity) to drop below the current quota while the modification optimizes.

  ```bash
  # Monitor modification progress while load is shed
  aws ec2 describe-volumes-modifications \
    --volume-ids <volume-id> \
    --query 'VolumesModifications[0].ModificationState'
  # State transitions: modifying -> optimizing -> completed
  ```

  **Risk:** Low: the deferred work (backups, debug logs) is delayed or missing meanwhile; its owners decide. **Duration:** Until the modification completes. **Verification:** CloudWatch `VolumeQueueLength` and `iostat` latency fall.

### Cause G: RAID rebuild consuming full device throughput

**Statement:** A RAID array reconstruction or resync after a disk failure or new member addition is consuming the entire I/O bandwidth of the surviving drives.

**Chain:**
- root: a RAID array is rebuilding/resyncing after a disk failure or member addition, with the `md` speed ceiling at its default (`speed_limit_max`, 200000 KiB/s per device)
- s1: the rebuild reads every block from all surviving members and writes parity/mirror data as sustained sequential I/O
- s2: that sustained I/O saturates each member drive's throughput for hours or days, leaving no headroom for application I/O
- D: multiple physical drives show high `%util` simultaneously and application I/O stalls (Symptom Recognition)

**Indicators:**
- s1: [Step 9] `cat /proc/mdstat` shows a rebuild in progress (e.g., `[====>................]  recovery = 22.3%`)
- s2: [Step 1] `iostat` shows high `%util` on multiple physical drives simultaneously with similar `rkB/s`/`wkB/s` patterns

**Interventions:**
- **remediation** (root): persist `md` rebuild speed limits via sysctl so future rebuilds always leave bandwidth for applications.

  ```bash
  # Persist the lower ceiling only (tee replaces that file); speed_limit_min stays at its default (1000)
  echo 'dev.raid.speed_limit_max = 51200' | sudo tee /etc/sysctl.d/99-raid.conf
  sudo sysctl -p /etc/sysctl.d/99-raid.conf
  ```

  **Risk:** Every later rebuild takes longer, and the array runs without full redundancy for that time: the storage owner decides. Undo: remove the file and write back the value read below. **Verification:** during a rebuild, `cat /proc/mdstat` shows it progressing and application latency stays near baseline.
- **mitigation** (s2): cap the live rebuild speed to reclaim throughput for applications during the current rebuild.

  ```bash
  # Check RAID status
  cat /proc/mdstat

  # Read the current limits first (KiB/s per device; defaults 1000 and 200000): they are the undo
  cat /proc/sys/dev/raid/speed_limit_min /proc/sys/dev/raid/speed_limit_max
  # Lower the ceiling (example: 50 MiB/s per device). Do not raise speed_limit_min: it is the speed
  # md aims for while other I/O is active, and 10240 would be ten times the default
  echo 51200 | sudo tee /proc/sys/dev/raid/speed_limit_max
  ```

  **Risk:** A slower rebuild extends the window of reduced redundancy, in which another disk failure can lose the array: the storage owner decides. **Duration:** Until the rebuild completes; then write back the value read. **Verification:** `cat /proc/mdstat` shows the rebuild progressing; `iostat -xz 1 5` shows lower latency on the member devices.

### Cause Z: Unidentified I/O source

**Statement:** The source of disk I/O saturation cannot be attributed to any specific process or configuration cause using standard diagnostic tools.

**Chain:**
- root: the saturating I/O originates somewhere standard tools cannot cleanly attribute (kernel drivers, DMA, heavily multithreaded workloads not surfaced by `iotop`)
- D: latency and queue length stay high with no dominant process identified (Symptom Recognition)

**Indicators:**
- root: [Default] None of Causes A–G match; `iotop` shows no dominant process yet `r_await`/`w_await` and `aqu-sz` stay high

**Interventions:**
- **mitigation** (D): capture a full block-level diagnostic snapshot (`blktrace`/`btt`, eBPF) and escalate to storage/kernel engineering.

  ```bash
  # Block-level tracing for 10 seconds (needs debugfs mounted). <dir> is on a disk other
  # than the traced one; blktrace writes <dir>/trace.blktrace.<cpu>
  sudo blktrace -d /dev/<device> -o <dir>/trace -w 10
  sudo blkparse -i <dir>/trace -d <dir>/trace.bin | tail -50
  sudo btt -i <dir>/trace.bin

  # eBPF I/O latency histogram (one 10-second sample) and per-I/O list (requires bcc-tools)
  sudo biolatency -d <device> 10 1
  sudo biosnoop -d <device> | head -50
  ```

  **Risk:** The tracing tools change nothing on the device; they add load, and `blktrace` writes its trace files. The bcc pages call the overhead negligible below about 10,000 IOPS and say to test and quantify it first on high-IOPS storage. Keep the 10-second bound. **Duration:** Collect traces, then analyze offline. **Verification:** Resolution not deterministic from this runbook. Escalate to storage or kernel engineering with `btt` output, `biosnoop` trace, and `iostat` capture attached; confirm with the storage team after root cause identification.

## Prevention

Set up Prometheus `node_exporter` alerts for I/O saturation before it causes user impact (the first is `%util`: it means saturation only on devices that serve requests serially):

```yaml
groups:
  - name: disk_io
    rules:
      - alert: DiskIOSaturation
        expr: rate(node_disk_io_time_seconds_total[5m]) > 0.9
        for: 10m
        labels:
          severity: warning
        annotations:
          summary: "Disk {{ $labels.device }} on {{ $labels.instance }} is >90% utilized"
      - alert: DiskIOHighAwait
        expr: rate(node_disk_read_time_seconds_total[5m]) / rate(node_disk_reads_completed_total[5m]) > 0.02
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "Disk read latency on {{ $labels.device }} above 20ms"
```

Separate database data, WAL/redo logs, application logs, and temp files onto distinct volumes to prevent one workload from crowding out another:

```bash
# Example mount layout for PostgreSQL host
# /dev/nvme1n1  ->  /var/lib/postgresql/data   (database data, gp3 6000 IOPS)
# /dev/nvme2n1  ->  /var/lib/postgresql/pg_wal  (WAL writes, gp3 3000 IOPS dedicated)
# /dev/nvme3n1  ->  /var/log                    (application logs)
```

Mount filesystems with `noatime` (it implies `nodiratime`) to remove the access-time updates the default `relatime` still makes:

```bash
# Example fstab entry
/dev/sda1  /  ext4  defaults,noatime  0 1
```

Schedule backup and maintenance jobs off-peak, with idle I/O priority using `ionice` where the device's scheduler honours I/O classes (`bfq`, `mq-deadline` from kernel 5.14; not `none` or `kyber`):

```bash
# Crontab entry for nightly backup
0 2 * * * ionice -c 3 nice -n 19 /usr/local/bin/backup.sh >> /var/log/backup.log 2>&1
```

For AWS EBS: use `gp3` over `gp2` — `gp3` allows independent IOPS and throughput scaling without requiring a larger disk. Provision IOPS at 20% above the measured peak to absorb burst workloads.

## Sources

- [Linux man page: md(4)](https://man7.org/linux/man-pages/man4/md.4.html) — RAID recovery and the `speed_limit_min`/`speed_limit_max` files; priority 1.
- [Amazon EBS: Modify a volume](https://docs.aws.amazon.com/ebs/latest/userguide/ebs-modify-volume.html) — Limits and duration of volume modifications; priority 1.
- [Linux man page: iostat(1)](https://man7.org/linux/man-pages/man1/iostat.1.html) — Authoritative reference for all iostat fields including `%util`, `r_await`, `w_await`, `aqu-sz`; priority 1.
- [Linux man page: iotop(8)](https://man7.org/linux/man-pages/man8/iotop.8.html) — Per-process I/O monitoring tool reference; priority 1.
- [Linux man page: blktrace(8)](https://man7.org/linux/man-pages/man8/blktrace.8.html) — Block-level I/O tracing reference; priority 1.
- [Linux man pages: blkparse(1)](https://man7.org/linux/man-pages/man1/blkparse.1.html), [btt(1)](https://man7.org/linux/man-pages/man1/btt.1.html) and [ionice(1)](https://man7.org/linux/man-pages/man1/ionice.1.html) — Trace analysis; I/O classes; priority 1.
- [Linux Kernel Docs: Block I/O priorities](https://docs.kernel.org/block/ioprio.html) — Which schedulers honour I/O classes; priority 1.
- [journald.conf(5)](https://www.freedesktop.org/software/systemd/man/latest/journald.conf.html) — Rate limiting and drop-in files; priority 1.
- [PostgreSQL: Write Ahead Log settings](https://www.postgresql.org/docs/current/runtime-config-wal.html) and [MySQL: InnoDB parameters](https://dev.mysql.com/doc/refman/8.0/en/innodb-parameters.html) — `checkpoint_completion_target`; `innodb_io_capacity`, `innodb_flush_sync`; priority 1.
- [Amazon EBS: CloudWatch metrics](https://docs.aws.amazon.com/ebs/latest/userguide/using_cloudwatch_ebs.html) — `VolumeIOPSExceededCheck`, `VolumeThroughputExceededCheck`, `VolumeQueueLength`; priority 1.
- [Linux Kernel Docs: Block Layer Schedulers](https://www.kernel.org/doc/html/latest/block/index.html) — I/O scheduler documentation for mq-deadline, bfq, kyber, and none; priority 1.
