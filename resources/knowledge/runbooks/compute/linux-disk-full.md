---
id: "linux-disk-full"
title: "Linux Disk Full"
domain: compute
service: linux
symptom_class: [disk_full]
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [disk-space, inode, ext4, xfs, lsof, du, df, no-space-left, enospc, logrotate]
difficulty: intermediate
---

## Symptom Recognition

- `No space left on device` (errno ENOSPC) returned on any write operation
- Services fail to start or crash with write errors referencing ENOSPC
- Log rotation silently fails; logs stop rotating and grow unbounded
- Databases refuse writes: PostgreSQL logs `could not write to file`, MySQL logs `Errcode: 28`
- `df -h` shows `Use%` at 100% on one or more mount points
- `df -i` shows `IUse%` at 100% with block space still available (inode exhaustion variant)
- Kernel messages in `dmesg` from the filesystem (prefix `EXT4-fs` or `XFS`) at the time of the failures; the wording differs by kernel version, and a full filesystem often logs nothing at all
- Prometheus alert: `node_filesystem_avail_bytes / node_filesystem_size_bytes < 0.05`
- Application health checks fail due to inability to write temp files or PID files

## Applicability

Applies to any Linux host (kernel 3.x+) running ext4, XFS, or tmpfs filesystems. Covers bare-metal servers, virtual machines, and container hosts. Requires root or sudo access for all diagnostic and remediation commands. Tools required: `df`, `du`, `lsof`, `find`, `tune2fs` (ext4), `xfs_info` (XFS), `journalctl`. Distribution-agnostic unless noted. `journalctl --vacuum-size=` and `--rotate` need systemd 218 and 227 or later; Cause D covers Docker Engine (`dockerd --validate` needs 23.0 or later). In the commands, replace each `<...>` with a value read on the host before running the line.

## Diagnostic Steps

### Step 1: Identify the full filesystem and exhaustion type

```bash
df -h && echo "---" && df -i
```

Expected output: `Use%` at 100% for block space or `IUse%` at 100% for inodes on one or more mount points. Note the mount point and device. If inode usage is 100% but block usage is not, skip to Step 4. If both are high, address block space first.

### Step 2: Locate large files and directories

```bash
du -xh --max-depth=1 <mount-point> 2>/dev/null | sort -rh | head -20
```

`<mount-point>` is the full filesystem found in Step 1 (`-x` and `-xdev` do not cross into other mounts). Expected output: Sorted list of its top-level directories by size. Common offenders: `/var/log`, `/var/lib/docker`, `/var/lib/mysql`, `/tmp`, `/home`. Repeat drilling into the largest directory (e.g., `du -xh --max-depth=1 /var/log 2>/dev/null | sort -rh | head -20`).

```bash
find <mount-point> -xdev -type f -size +100M -exec ls -lh {} \; 2>/dev/null | sort -k5 -rh | head -20
```

Expected output: Individual files larger than 100 MB on the affected filesystem. Large log files, core dumps, heap dumps, and database WAL segments are frequent offenders.

### Step 3: Check for deleted-but-open files

```bash
lsof +L1 2>/dev/null | awk '{print $1, $2, $4, $7, $10}' | sort -k4 -rn | head -20
```

Expected output: Columns show process name, PID, file descriptor, file size in bytes, and the path the file was opened by (`lsof` prints ` (deleted)` after it). Large values in the size column (hundreds of MB or more) indicate the kernel cannot reclaim those blocks until the holding process closes or restarts.

### Step 4: Count files per directory for inode exhaustion

```bash
for d in /tmp /var/spool /var/cache /var/lib /var/log; do
  echo "$(find "$d" -xdev -type f 2>/dev/null | wc -l) $d"
done | sort -rn
```

Expected output: File count per directory, sorted descending. Directories with hundreds of thousands or millions of files are consuming inodes. Common culprits: PHP session files (`/var/lib/php/sessions`), mail queue (`/var/spool/postfix`), container overlay layers. Repeat the loop over the subdirectories of the largest one until you reach the directory that holds the files.

### Step 5: Check reserved blocks (ext4) or metadata reservation (XFS)

```bash
tune2fs -l "$(df --output=source <mount-point> | tail -1)" 2>/dev/null | grep -i "block count"
```

Expected output: `Block count` and `Reserved block count`, the blocks held for root; reserved divided by total is the percentage (default 5%). Non-root processes receive ENOSPC once only those blocks are free; `df` then shows `Avail` 0 and `Use%` 100%.

```bash
xfs_info <mount-point> 2>/dev/null | head -5
```

Expected output: XFS geometry including `agcount`, `agsize`, and internal log size. XFS does not have the same root-reservation model as ext4.

### Step 6: Identify active growth source

```bash
find <mount-point> -xdev -type f -mtime -1 -size +10M -exec ls -lh {} \; 2>/dev/null | sort -k5 -rh | head -20
```

Expected output: Files modified in the last 24 hours that are large. Correlate file path with owning service to find what is actively filling the disk.

```bash
journalctl --disk-usage
```

Expected output: Total disk usage of the systemd journal. Compare it with the size of the filesystem that holds `/var/log/journal`: the default cap is 10% of it, at most 4 GB.

## Causes

### Cause A: Unbounded application log growth

**Statement:** An application writes to a log file without enforced size limits and logrotate is absent or misconfigured, allowing the log to fill the filesystem.

**Chain:**
- root: Log rotation is absent or its config lacks a `maxsize` directive, so no policy bounds the application's log file.
- s1: The log file grows continuously with each request, error, or debug event, with no cap to truncate or rotate it.
- s2: The growing log consumes the last free blocks and the filesystem reaches 100% utilization.
- D: All write syscalls on that partition return ENOSPC, cascading failures across services (Symptom Recognition).

**Indicators:**
- s1: [Step 2] A single file under `/var/log/` or an application log directory dominates `du` output.
- s1: [Step 6] The same file appears among recently modified large files.
- D: [Step 1] `df -h` shows `Use%` at 100% on the affected mount.

**Interventions:**
- **remediation** (root): install a logrotate policy with `maxsize`, so the log rotates by size as well as daily. `maxsize` is tested only when logrotate runs (normally once a day): run it hourly for a log that can fill the disk in a day.

  ```bash
  # A rule already names this log, or a pattern that covers it? Then edit that one
  grep -rn '<log-file>' /etc/logrotate.conf /etc/logrotate.d/
  ls /etc/logrotate.d/<app>   # exists? edit it, skip the cat
  cat > /etc/logrotate.d/<app> << 'LOGROTATE'
  <log-file> {
      daily
      rotate 7
      compress
      delaycompress
      missingok
      notifempty
      copytruncate
      maxsize 500M
  }
  LOGROTATE
  logrotate -d /etc/logrotate.d/<app>     # dry run
  ```

  **Risk:** Rotation deletes the copies beyond `rotate` for good: the log's owner sets that number. `copytruncate` can lose lines written between copy and truncation. `cat >` replaces a file of that name: edit one that exists instead. Undo: remove the file. **Verification:** `df -h` on the affected partition stays below 85% over the next rotations.
- **mitigation** (s1): copy the runaway log to another filesystem, then empty it in place.

  ```bash
  # <log-file> = the ONE log file read in Step 2
  ls -l <log-file> && tail -n 200 <log-file>
  df -h <dir-on-another-filesystem>       # room for the copy?
  # Only after the log's owner agreed
  cp -p <log-file> <dir-on-another-filesystem>/ && truncate -s 0 <log-file>
  ```

  **Risk:** Permanent: what was not copied is lost, and it may be the only record of the incident. Without room for a full copy on another filesystem, copy it, or at least its tail, to another host. The owner of the log decides; do not run it without their agreement, and only on a log file, never a database, spool or data file. A writer that did not open the file with `O_APPEND` keeps its old offset, so the apparent size returns. **Duration:** Until the log grows back; set up rotation within 24 hours. **Verification:** Re-run Step 2; `df -h` shows the space back.

---

### Cause B: Deleted-but-open file handles

**Statement:** Files deleted from the directory tree are still held open by running processes, preventing the kernel from reclaiming their disk blocks until the process closes or restarts.

**Chain:**
- root: A process holds an open file descriptor on a log/data file that logrotate or a script has since unlinked from the directory tree.
- s1: The kernel cannot free the file's data blocks while a descriptor is open.
- s2: `df` reports full utilization (blocks allocated) while `du` shows lower usage (directory entry gone).
- D: Writes on the partition return ENOSPC because the orphaned blocks remain unreclaimable (Symptom Recognition).

**Indicators:**
- s1: [Step 3] `lsof +L1` shows one or more unlinked files above 100 MB (a rule of thumb).
- s2: [Step 1] `df -h` shows `Use%` at 100% while `du` (Step 2) reports less consumed space.

**Interventions:**
- **remediation** (root): have logrotate tell the app to reopen its logs, with the signal the app documents for it. A signal the app does not handle can terminate it at every rotation (the default action of `USR1` and `HUP`).

  ```bash
  ps -o pid,user,cmd -p "$(cat <pidfile>)"   # what the signal will hit
  ls /etc/logrotate.d/<app>   # exists? edit it, skip the cat
  cat > /etc/logrotate.d/<app> << 'LOGROTATE'
  /var/log/<app>/*.log {
      daily
      rotate 14
      compress
      delaycompress
      missingok
      notifempty
      create 0640 <user> <group>
      sharedscripts
      postrotate
          kill -s <signal> "$(cat <pidfile>)" || true
      endscript
  }
  LOGROTATE
  ```

  **Risk:** Replaces an existing file of that name; copies beyond `rotate` are deleted for good. The service's owner decides. **Verification:** after a rotation, `lsof +L1 2>/dev/null | awk 'NR > 1 && $7+0 > 104857600 {print $1, $2, $7, $10}'` prints nothing.
- **mitigation** (s1): copy the content, then empty the file through its descriptor, or restart the process that holds it.

  ```bash
  lsof +L1 2>/dev/null | sort -k7 -rn | head -5   # PID: column 2; FD: column 4 without its r/w/u letter
  systemctl status <PID>                          # the unit that holds it
  df -h <dir-on-another-filesystem>               # room for the copy? else copy to another host
  cp /proc/<PID>/fd/<FD> <dir-on-another-filesystem>/
  # After that copy succeeded and the owner agreed, ONE of the two.
  # Method 1, ONLY when NAME is a log file
  cat /dev/null > /proc/<PID>/fd/<FD>
  # Method 2, any other file
  systemctl restart <service-name>
  ```

  **Risk:** Both lose the file's content for good (the last close frees it too). Method 1 on a database, spool or temp file still in use corrupts it; a writer without `O_APPEND` keeps its offset, so the size can return. Method 2 interrupts the service. The owner of the data and the service decides; run neither without their agreement. **Duration:** Until the next rotation. **Verification:** Re-run Step 3; `df -h` shows the space back.

---

### Cause C: Inode exhaustion from small file accumulation

**Statement:** Millions of small files have consumed all inodes on the filesystem, preventing new file creation even though significant block space remains free.

**Chain:**
- root: An application creates many small files (PHP sessions, mail queue entries, package metadata) with no cleanup policy.
- s1: Each file consumes one inode from the fixed-size inode table (ext4: one inode per 16 KB by default), draining the inode pool while blocks stay largely free.
- s2: The inode table is fully allocated: `df -i` shows `IUse%` at 100% while `df -h` still shows free block space.
- D: Any attempt to create a file returns ENOSPC because no inode is available (Symptom Recognition).

**Indicators:**
- s1: [Step 4] One directory contains hundreds of thousands or millions of files.
- s2: [Step 1] `df -i` shows `IUse%` at 100% while `df -h` shows block space available.

**Interventions:**
- **remediation** (root): have the application expire its own files, and repair mail delivery so the queue drains. A scheduled `find ... -delete` is a permanent delete whose list nobody reads: this runbook gives no command that installs one; the owner of the data decides.

  ```bash
  # PHP removes sessions older than gc_maxlifetime only when gc_probability is above 0
  # (the web server's PHP may read another php.ini than this one)
  php -i | grep 'session.gc_'
  # Mail queue: read why delivery fails and repair it, then retry once
  postqueue -p | tail -n 20
  postfix check && postqueue -f
  ```

  **Risk:** `postqueue -f` tries to deliver all queued mail at once and cannot be recalled: if the listing shows mail that must not go out (a loop, spam), do not flush; the mail system's owner decides. **Verification:** `df -i` shows `IUse%` below 90% and not rising.
- **mitigation** (s1): delete the accumulated files last modified before a fixed time, after their list was read.

  ```bash
  # <dir> = the ONE directory found in Step 4; <time> = a fixed 'YYYY-MM-DD hh:mm'
  # 1. The full list, written to another filesystem
  find <dir> -xdev -type f ! -newermt '<time>' -print > <list-file>
  wc -l <list-file>; less <list-file>
  # 2. Only after the owner agreed: the same selection and time, -delete last
  find <dir> -xdev -type f ! -newermt '<time>' -delete
  ```

  **Risk:** Permanent: deleted files cannot be restored, and users lose their sessions. The owner of the data decides; do not delete without their agreement or before reading the list. `-delete` placed first deletes everything below the directory. Never use it on a mail queue, a database, a package directory or container layers. Deferred mail is undelivered mail: delete only messages whose queue IDs (`postqueue -p`) its owner named, one by one, with `postsuper -d <queue-id>`. **Duration:** Until the files accumulate again. **Verification:** Step 1 (`df -i`) shows `IUse%` below 90%.

---

### Cause D: Docker or container runtime storage accumulation

**Statement:** Docker or another container runtime has accumulated stopped containers, unused images, unused volumes and container logs that nothing removes automatically.

**Chain:**
- root: Docker does not remove stopped containers, unused images or unused volumes unless asked to (only the build cache has a default garbage collection), and `json-file` container logs have no size limit by default.
- s1: Each `docker pull`, `docker build`, or stopped container leaves layers, writable filesystems, and volumes under `/var/lib/docker`.
- s2: On hosts with CI/CD or frequent rebuilds, `/var/lib/docker` grows to tens or hundreds of GB and dominates the filesystem.
- D: The host filesystem reaches capacity and writes return ENOSPC (Symptom Recognition).

**Indicators:**
- s2: [Step 2] `du` output shows `/var/lib/docker` as the dominant consumer.
- D: [Step 1] `df -h` shows `Use%` at or near 100% on the host filesystem.

**Interventions:**
- **remediation** (root): cap container log size. Scheduled pruning is a permanent delete whose list nobody reads: this runbook gives no command that installs one; the host's owner decides, and limits it to images and build cache.

  ```bash
  docker ps                       # what the daemon restart will stop
  cp -p /etc/docker/daemon.json /etc/docker/daemon.json.bak
  # Add by hand, KEEPING every key already in the file:
  #   "log-driver": "json-file",
  #   "log-opts": { "max-size": "50m", "max-file": "3" }
  # Only after the owners of those containers agreed (--validate: Docker 23.0+)
  dockerd --validate && systemctl restart docker
  ```

  **Risk:** The restart stops every running container unless `live-restore` is on. The cap applies only to containers created afterwards. Undo: restore the `.bak` (no file before: remove the new one) and restart. **Verification:** `docker inspect -f '{{.HostConfig.LogConfig}}' <container>` of a new container shows the limits.
- **mitigation** (s1): free what can be rebuilt or pulled again first: build cache, then unused images.

  ```bash
  docker system df -v             # images with CONTAINERS 0 are the ones step 2 removes
  docker ps -a
  # Only after the host's owner agreed; each prune asks before it deletes
  docker builder prune            # 1. dangling build cache (-a: all unused)
  docker image prune -a           # 2. every image no container uses
  docker rm <container>           # 3. one stopped container its owner named
  ```

  **Risk:** Permanent. An image no longer in a registry is lost; a removed container loses its writable layer and its logs. The owner decides; do not run any of them without their agreement. Volumes hold data: this runbook gives no command that deletes one, and do not add `--volumes` to a prune. **Duration:** Until images accumulate again. **Verification:** Re-run Step 2; `df -h` shows the space back.

---

### Cause E: systemd journal consuming excessive space

**Statement:** The systemd journal has no size cap of its own configured and has grown to a significant fraction of a filesystem that other consumers also fill, particularly on hosts with verbose logging.

**Chain:**
- root: `SystemMaxUse` is not set, so the journal may grow to its default cap, 10% of its filesystem and at most 4 GB, or the cap was set too high for this disk.
- s1: Every application and the kernel writes to the journal, which grows up to that cap.
- s2: The journal occupies a significant fraction of the filesystem, pushing free space toward zero.
- D: Combined with other consumers, the partition reaches capacity and writes return ENOSPC (Symptom Recognition).

**Indicators:**
- s2: [Step 6] `journalctl --disk-usage` reports a large share of the full filesystem's size, among the largest consumers found in Step 2 (rule of thumb: above 1 GB).

**Interventions:**
- **remediation** (root): set an explicit limit in a drop-in file, with its `[Journal]` header.

  ```bash
  # Archived files above the new limit are deleted: list them, copy off what is needed
  ls -ltr /var/log/journal/*/ /run/log/journal/*/ 2>/dev/null
  mkdir -p /etc/systemd/journald.conf.d
  # 500M and 1G are examples; replaces a file of this name
  printf '[Journal]\nSystemMaxUse=500M\nSystemKeepFree=1G\n' \
    > /etc/systemd/journald.conf.d/60-journal-size.conf
  # Only after the owner of the host's logs agreed
  systemctl status systemd-journald --no-pager
  systemctl restart systemd-journald
  ```

  **Risk:** From then on journald deletes its oldest archived files above the limit for good: keep what retention requires. Undo (for the limit, not the files): remove the drop-in and restart. **Verification:** `journalctl --disk-usage` falls to about 500 MB (active files are not removed).
- **mitigation** (s1): vacuum old journal entries to reclaim space. Only archived journal files are deleted, oldest first; `journalctl --rotate` archives the active files first.

  ```bash
  journalctl --disk-usage
  ls -ltr /var/log/journal/*/ /run/log/journal/*/ 2>/dev/null   # oldest first
  # Copy off what the investigation needs
  journalctl --since "<start>" > <file-on-another-filesystem>
  # Only after the owner of the host's logs agreed. Deletes archived files from that
  # list, oldest first, until they use less than 500M
  journalctl --vacuum-size=500M
  ```

  **Risk:** Permanent: deleted journal files cannot be restored. The owner of the host's logs decides; do not run it without their agreement, and keep what retention requires. **Duration:** Until the journal grows back; set the limit above. **Verification:** Re-run Step 6; `df -h` shows the space back.

---

### Cause F: ext4 reserved block percentage causing ENOSPC for non-root processes

**Statement:** Non-root processes receive ENOSPC while about 5% of the blocks are still free, because ext4 reserves 5% of blocks for root by default, even on data-only partitions.

**Chain:**
- root: An ext4 data partition retains the default 5% reserved-block allocation, which is meant to keep root and system daemons working.
- s1: As used blocks approach 95% of the size, the reserved margin is reached and only root-owned processes may consume the remaining blocks.
- D: Non-root application processes fail writes with ENOSPC and `df -h` shows `Avail` 0, although about 5% of the blocks are free and root writes still succeed (Symptom Recognition).

**Indicators:**
- root: [Step 5] `tune2fs -l` shows `Reserved block count` at about 5% of `Block count`.
- s1: [Step 1] `df -h` shows `Avail` 0 and `Use%` 100% although `Size` minus `Used` is still about the reserved share (5% by default): `df` computes `Use%` from the space available to non-root users. Writes by root still succeed.

**Interventions:**
- **remediation** (root): on a data-only partition, set the reserved percentage to 1%.

  ```bash
  # The device of the data partition, and its present reserve (the undo)
  df --output=source <mount-point>
  tune2fs -l <device> | grep -i 'block count'
  tune2fs -m 1 <device>
  ```

  **Risk:** Loses nothing and can be undone with `tune2fs -m <previous-percentage> <device>` (the default is 5). The reserve also limits fragmentation. Never on `/` or `/boot`. The host's owner decides. **Verification:** `df -h` shows `Use%` below 100%; `tune2fs -l <device> | grep -i 'block count'` shows the new count.
- **mitigation** (s1): temporarily lower reserved blocks to 1% to unblock non-root writes during the incident.

  ```bash
  tune2fs -l <device> | grep -i 'block count'   # reserved / total = the percentage to restore
  tune2fs -m 1 <device>
  # After the root cause is resolved:
  tune2fs -m <previous-percentage> <device>
  ```

  **Risk:** Reducing reserved blocks on `/` or `/boot` removes the margin that keeps root and system daemons working when the disk is full. Use only on data partitions (e.g. `/data`), with the host owner's agreement. **Duration:** Temporary; the freed margin fills too if growth goes on. **Verification:** Re-run Step 1 (`df -h`); available space is visible and non-root writes succeed.

---

### Cause Z: Unidentified

**Statement:** The filesystem is full but the cause cannot be determined from the standard diagnostic steps.

**Chain:**
- root: A less common consumer (LVM snapshot overflow, container storage metadata, or a mount that hides files written below its mount point) is filling the filesystem and is not surfaced by Steps 1–6.
- D: The filesystem reports full and writes return ENOSPC with no clear dominant consumer (Symptom Recognition).

**Indicators:**
- [Default] None of Steps 1–6 identify a clear dominant consumer.

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot, free what can be downloaded again, and escalate to the infrastructure SME.

  ```bash
  # Diagnostic snapshot for escalation
  df -h; df -i
  du -xh --max-depth=2 <mount-point> 2>/dev/null | sort -rh | head -30
  lsof +L1 2>/dev/null | sort -k7 -rn | head -20

  # Package cache: see what the next line empties. Only after the host's owner agreed
  du -sh /var/cache/apt/archives /var/cache/dnf /var/cache/yum 2>/dev/null
  apt-get clean 2>/dev/null || yum clean all 2>/dev/null || dnf clean all 2>/dev/null

  # Journal: list its files (oldest first) and copy off what the investigation needs
  journalctl --disk-usage
  ls -ltr /var/log/journal/*/ /run/log/journal/*/ 2>/dev/null
  journalctl --since "<start>" > <file-on-another-filesystem>
  # Only after the owner of the host's logs agreed. Deletes archived files from that
  # list, oldest first and for good, until they use less than 500M
  journalctl --vacuum-size=500M

  # Old temp files, largest first, with the user who owns each
  find /tmp /var/tmp -xdev -type f -mtime +7 -printf '%s %u %p\n' | sort -rn | head -50
  ```

  **Risk:** Cleaning the package cache deletes the downloaded packages and repository metadata for good; they are downloaded again at the next install, except a version its repository no longer holds. The host's owner decides. The journal vacuum is permanent: the owner of the host's logs decides; do not run it without their agreement or before reading the listing. Nothing on the host shows whether a temp file is still needed: give the list to the users it names, who decide and delete their own; this runbook gives no command that deletes them. **Duration:** Partial relief. **Verification:** Re-run `df -h`. If usage remains at 100%, escalate immediately: a live process may be filling the disk faster than space can be reclaimed.

## Prevention

Configure disk usage and inode monitoring alerts at multiple thresholds:

```yaml
# Prometheus alerting rules (prometheus/rules/disk.yml)
groups:
  - name: disk
    rules:
      - alert: DiskUsageWarning
        expr: node_filesystem_avail_bytes{mountpoint="/"} / node_filesystem_size_bytes{mountpoint="/"} < 0.20
        for: 5m
        labels:
          severity: warning
      - alert: DiskUsageCritical
        expr: node_filesystem_avail_bytes{mountpoint="/"} / node_filesystem_size_bytes{mountpoint="/"} < 0.10
        for: 2m
        labels:
          severity: critical
      - alert: InodeUsageWarning
        expr: node_filesystem_files_free / node_filesystem_files < 0.10
        for: 5m
        labels:
          severity: warning
```

Ensure logrotate covers every application log directory:

```bash
# Dry run: show errors in the existing logrotate configuration (it does not list logs that no rule covers)
logrotate -d /etc/logrotate.conf 2>&1 | grep -i error
```

Set systemd journal size limits in a drop-in such as `/etc/systemd/journald.conf.d/60-journal-size.conf` (keys outside the `[Journal]` section are ignored; archived journal files above the limit are deleted for good, so the owner of the host's logs sets it):

```ini
[Journal]
SystemMaxUse=500M
SystemKeepFree=1G
```

For Docker hosts, add container log limits to `/etc/docker/daemon.json`, keeping the keys already in it. They apply to containers created after the daemon restarts, and that restart stops running containers unless `live-restore` is on:

```json
{
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "50m",
    "max-file": "3"
  }
}
```

See which systemd-tmpfiles rules already clean the temp directories, and which files are old:

```bash
systemd-tmpfiles --cat-config | grep -E '[[:space:]]/(var/)?tmp'
find /tmp -xdev -type f -mtime +7 -atime +7 -ctime +7 -print | head -50
```

A rule with an age (for example `d /var/tmp 1777 root root 30d`) is a recurring, permanent delete: each cleanup run removes the entries below the path whose time stamps are all older than that age, and nobody reads a list first. Adding one, or shortening an age, is decided by the owners of the host's workloads after they read the list above; this runbook gives no command that installs it. Where several files name the same path, the entry in the file with the lexicographically earliest name applies.

Set reserved block percentages appropriate to partition role:

```bash
tune2fs -m 5 <system-device>    # system partitions (/, /boot): keep the default 5%
tune2fs -m 1 <data-device>      # data-only partitions (e.g. /data): reduce to 1%
```

Implement capacity planning: track weekly disk usage trends and provision additional storage when usage exceeds 70% with a growth trajectory reaching 90% within 30 days.

## Sources

- [Linux man pages: df(1)](https://man7.org/linux/man-pages/man1/df.1.html) — Priority 1. Authoritative reference for filesystem disk space reporting, `-h` and `-i` flags.
- [Linux man pages: du(1)](https://man7.org/linux/man-pages/man1/du.1.html) — Priority 1. Authoritative reference for disk usage estimation, `-x` (single filesystem) flag.
- [Linux man pages: lsof(8)](https://man7.org/linux/man-pages/man8/lsof.8.html) — Priority 1. `+L1` deleted-but-open file detection and the output columns.
- [Linux man pages: find(1)](https://man7.org/linux/man-pages/man1/find.1.html) — Priority 1. `-delete` and its warning, `-newermt`, `-xdev`.
- [Linux man pages: truncate(1)](https://man7.org/linux/man-pages/man1/truncate.1.html) and [unlink(2)](https://man7.org/linux/man-pages/man2/unlink.2.html) — Priority 1. What a truncation loses; when the blocks of an unlinked file are freed.
- [Linux man pages: tune2fs(8)](https://man7.org/linux/man-pages/man8/tune2fs.8.html) — Priority 1. ext4 reserved block configuration and `-m` percentage parameter.
- [logrotate(8) manual](https://man7.org/linux/man-pages/man8/logrotate.8.html) — Priority 1. `copytruncate`, `postrotate`, `maxsize` directives for log rotation.
- [journald.conf(5)](https://www.freedesktop.org/software/systemd/man/latest/journald.conf.html) and [journalctl(1)](https://man7.org/linux/man-pages/man1/journalctl.1.html) — Priority 1. `SystemMaxUse`, `SystemKeepFree`, drop-in files; what `--vacuum-size` deletes.
- [tmpfiles.d(5)](https://www.freedesktop.org/software/systemd/man/latest/tmpfiles.d.html) — Priority 1. The age field and what a cleanup run deletes.
- [Docker: Prune unused objects](https://docs.docker.com/engine/manage-resources/pruning/), [JSON File logging driver](https://docs.docker.com/engine/logging/drivers/json-file/) and [Live restore](https://docs.docker.com/engine/daemon/live-restore/) — Priority 1. What each prune removes, log limits, what a daemon restart stops.
- [Postfix: postsuper(1)](https://www.postfix.org/postsuper.1.html) and [postqueue(1)](https://www.postfix.org/postqueue.1.html) — Priority 1. Deleting one message, listing and flushing the queue.
- [PHP: session configuration](https://www.php.net/manual/en/session.configuration.php) — Priority 1. `session.gc_maxlifetime` and `session.gc_probability`.
