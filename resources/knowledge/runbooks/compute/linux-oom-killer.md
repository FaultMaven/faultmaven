---
id: "linux-oom-killer"
title: "Linux OOM Killer Invocation"
domain: compute
service: linux
symptom_class: [oom]
severity: critical
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [linux, oom, memory, kernel, dmesg, overcommit, cgroups, memory-leak, swap, slab]
difficulty: intermediate
---

## Symptom Recognition

- `dmesg` or `journalctl -k` shows: `Out of memory: Killed process <PID> (<name>) total-vm:<N>kB, anon-rss:<N>kB, …` (kernel 4.18 prints `Out of memory: Kill process <PID> (<name>) score <N> or sacrifice child`, then `Killed process <PID> (<name>) total-vm:…` with no prefix; a kill at a cgroup limit begins `Memory cgroup out of memory`)
- `dmesg` shows: `<name> invoked oom-killer: gfp_mask=...`
- A service restarts unexpectedly with no application-level exception — systemd reports `Main process exited, code=killed, status=9/KILL`
- `systemctl status <service>` shows `Active: failed` or a restart loop, with `code=killed, status=9/KILL` (137 = 128+9 where a wrapper shell reports it). Any SIGKILL gives this: the kernel line of Step 1 is the proof of an OOM kill
- System becomes sluggish or unresponsive before the kill event
- Monitoring alerts on available memory dropping below threshold followed by a process disappearing

## Applicability

Applies to Linux systems running kernel 4.18 or later with any memory configuration. Covers bare-metal hosts, VMs, and the host-level OOM killer for containerized workloads (cgroup-level OOM kills in containers are partially covered here; for Kubernetes-specific OOMKilled see the `k8s-oomkilled` runbook). Required access: root or sudo. Required tools: `procps` (`ps`, `free`), `util-linux` (`dmesg`), `systemd` (`journalctl`, `systemctl`), `sysstat` (`sar`); `vmstat` and `slabtop` come with `procps`. Step 7 gives the cgroup v2 file names with the v1 names beside them; `MemoryMax=` and `MemoryHigh=` need cgroup v2. Optional: `valgrind`, `jcmd` (a JDK), Docker CLI.

## Diagnostic Steps

### Step 1: Confirm OOM kill and identify the victim

```bash
dmesg -T | grep -E "oom-kill|Out of memory|Killed process"
```

Expected output: one or more timestamped lines such as `[Tue May 12 04:23:11 2026] Out of memory: Killed process 18432 (myapp) total-vm:8192000kB, anon-rss:7800000kB, file-rss:4096kB`. The same line beginning `Memory cgroup out of memory` is a kill at a cgroup limit (Cause D). An empty result does not clear the host: `dmesg` reads the kernel ring buffer, which starts empty at boot and keeps only the latest messages. Check journald as well (`-k` shows the current boot; add `-b -1` for the one before):

```bash
journalctl -k --grep="oom|Killed process" --no-pager
```

### Step 2: Determine kill timeline and frequency

```bash
dmesg -T | grep -oE '^\[[^]]+\].*Killed process [0-9]+ \([^)]+\)'
```

Expected output: timestamps and process names for every OOM kill since boot. Multiple kills within minutes indicate sustained pressure. Also check whether the service restarted automatically:

```bash
systemctl status <service-name> --no-pager
```

Expected output: `Active: active (running)` means it auto-restarted. `Active: failed` means it is not running; systemd records the result `oom-kill` when a process of the unit was killed by the OOM killer, and `signal` with `status=9/KILL` for any other SIGKILL.

### Step 3: Assess current memory pressure

```bash
free -h
```

Expected output: `available` column estimates the memory new programs can use without swapping; it already counts the cache that can be reclaimed. As a rule of thumb, `available` under 200 MB with free swap at or near 0 means the system is still under pressure. Also pull fine-grained fields:

```bash
grep -E "MemTotal|MemAvailable|SwapTotal|SwapFree|Committed_AS|CommitLimit|Slab|SReclaimable|SUnreclaim" /proc/meminfo
```

Expected output: key values for committed vs limit comparison. `CommitLimit` is enforced only in strict overcommit mode (`vm.overcommit_memory=2`, Step 8); in modes 0 and 1 a `Committed_AS` above it is normal and nothing fails because of it.

### Step 4: Identify top memory consumers

```bash
ps -eo pid,user,rss,vsz,comm --sort=-rss | head -20
```

Expected output: processes sorted by RSS (resident set — actual physical pages) descending. The top entries are the largest current consumers. Note the PID and process name for the suspected offender.

### Step 5: Check for memory growth (leak detection)

```bash
ps -eo pid,lstart,rss,comm --sort=-rss | head -10
```

Expected output: process start times alongside current RSS. One reading does not show a leak: a database or a JVM with a large heap holds gigabytes by design. Track growth of the large, long-running processes with:

```bash
watch -n 30 'grep VmRSS /proc/<PID>/status'
```

Expected output: the process's `VmRSS`. A value that rises over hours without levelling off, also when traffic falls, suggests a leak.

### Step 6: Inspect OOM scores

```bash
for pid in /proc/[0-9]*/; do
  pid_num=${pid//[^0-9]/}
  name=$(cat /proc/$pid_num/comm 2>/dev/null) || continue
  score=$(cat /proc/$pid_num/oom_score 2>/dev/null)
  adj=$(cat /proc/$pid_num/oom_score_adj 2>/dev/null)
  [ "${score:-0}" -gt 100 ] 2>/dev/null && echo "PID=$pid_num score=$score adj=$adj name=$name"
done | sort -t= -k3 -rn | head -20
```

Expected output: processes with the highest OOM score (most likely to be killed next). `oom_score_adj` of -1000 means the process is never killed; +1000 means it is killed first.

### Step 7: Check cgroup memory limits (containers / systemd units)

```bash
# The cgroup of the unit or container: take a running PID of it (Step 4) and read its cgroup path
cat /proc/<PID>/cgroup        # cgroup v2: one line 0::/<path>; v1: the line whose controller list holds "memory"
# cgroup v2. The files are in the unit's or container's own directory: the root cgroup has none
cat /sys/fs/cgroup/<path>/memory.max /sys/fs/cgroup/<path>/memory.current
grep oom_kill /sys/fs/cgroup/<path>/memory.events
# cgroup v1 (the memory hierarchy's mount point, usually /sys/fs/cgroup/memory)
cat /sys/fs/cgroup/memory/<path>/memory.limit_in_bytes /sys/fs/cgroup/memory/<path>/memory.usage_in_bytes

# Docker containers
docker stats --no-stream --format "table {{.Name}}\t{{.MemUsage}}\t{{.MemPerc}}" 2>/dev/null
```

Expected output: `memory.max` shows the cgroup ceiling (`max` means no limit); `memory.current` shows current usage; `oom_kill` in `memory.events` counts the processes of this cgroup killed by any OOM killer, the host-wide one included (a new container or a restarted unit can start again at 0). The evidence of a cgroup-level kill, independent of host memory state, is the kernel line `Memory cgroup out of memory` of Step 1. Usage at or near the limit alone is not: the kernel first reclaims at the limit and kills only when usage cannot be reduced.

### Step 8: Check overcommit settings

```bash
sysctl vm.overcommit_memory vm.overcommit_ratio
grep -E "CommitLimit|Committed_AS" /proc/meminfo
```

Expected output: `vm.overcommit_memory` value of 0 (heuristic, the default), 1 (always overcommit, never check), or 2 (strict). Under mode 2, `CommitLimit = swap + (RAM − huge pages) × (overcommit_ratio / 100)`, or `swap + overcommit_kbytes` when that is set, and an allocation that would take `Committed_AS` past it fails with ENOMEM. In modes 0 and 1 the limit is not enforced.

### Step 9: Check kernel slab cache size

```bash
grep -E "^(Slab|SReclaimable|SUnreclaim):" /proc/meminfo
slabtop -o --sort=c | head -20
```

Expected output: `Slab:` total in kB and its two parts. `SReclaimable` (caches such as dentries and inodes) is what the kernel can give back under memory pressure, except objects in use; it is large on any host that touches many files. `SUnreclaim` cannot be reclaimed. As a rule of thumb, several GB of `SUnreclaim` on a host with a modest workload, or a `SUnreclaim` that keeps growing, points to slab growth. `slabtop` names the largest caches (e.g., `dentry`, `inode_cache`); compare two readings to see which one grows.

## Causes

### Cause A: Application memory leak

**Statement:** A long-running process continuously allocates memory without releasing it, exhausting physical RAM and swap over time.

**Chain:**
- root: process retains references to allocated objects (unclosed handles, unbounded caches, circular references) so the allocator cannot return pages to the OS
- s1: the process's virtual and resident set sizes grow without bound across hours
- s2: the growing process drives total memory demand past physical RAM and swap
- D: the kernel OOM killer fires and usually kills the leaking process ([Symptom])

**Indicators:**
- s1: [Step 5] `VmRSS` for the process increases monotonically across 30-minute intervals without stabilising
- s1: [Step 4] the same process appears at the top of the RSS ranking for multiple hours
- D: [Step 1] the same process name is killed repeatedly, also in the boot before (`journalctl -k -b -1`; `dmesg` starts empty at each boot)

**Interventions:**
- **mitigation** (s1): restart the service to release leaked memory and buy time. The restart destroys the evidence: take the dump below first if you need it.

  ```bash
  systemctl status <service-name> --no-pager   # what the restart will hit: the unit, its main PID, its uptime
  # The service's owner or its on-call decides the restart
  systemctl restart <service-name>
  ```

  **Risk:** Requests in flight and in-memory state are lost; the leak resumes and the kill recurs without the root fix. **Duration:** Hours to days, depending on the leak rate. **Verification:** service returns to `Active: active (running)`; `VmRSS` is back at its warm-up baseline.
- **remediation** (root): profile the application to find the leak site and patch it.

  ```bash
  # C/C++
  valgrind --leak-check=full --show-leak-kinds=all ./myapp

  # Java — heap dump for Eclipse MAT. List the JVMs, then dump the ONE PID you read, as the JVM's own user
  pgrep -a java
  sudo -u <jvm-user> jcmd <PID> GC.heap_dump <dir-with-free-space>/heap.hprof

  # Python — add to app code at startup
  # import tracemalloc; tracemalloc.start()

  # Node.js — start with inspector, attach Chrome DevTools heap profiler
  node --inspect myapp.js
  ```

  **Risk:** `valgrind ./myapp` and `node --inspect myapp.js` start a NEW instance, not the running one. The Java dump pauses the JVM for a time that grows with the heap (a liveness probe can restart it meanwhile: the service's owner decides); the file is about as large as the heap and holds the process's memory, secrets included: keep it readable by the service user only and delete it after analysis. The inspector listens on 127.0.0.1:9229; whoever reaches that port can run code in the process. **Verification:** After redeploying, `watch -n 60 'grep VmRSS /proc/<PID>/status'` for 2 hours under production load: RSS must level off after warm-up. No new OOM entries in `dmesg -T`.

---

### Cause B: Undersized instance / steady-state demand exceeds RAM

**Statement:** The combined steady-state memory requirement of all workloads on the host permanently exceeds available physical RAM, making OOM kills inevitable under any sustained load.

**Chain:**
- root: aggregate steady-state memory demand of all workloads on the host permanently exceeds physical RAM
- s1: as workloads warm up (JVM heaps, connection pools, in-process caches), their demand passes physical RAM
- s2: swap absorbs the excess but is far slower than RAM (10–100× is a rule of thumb), raising latency until swap is exhausted
- D: with RAM and swap exhausted the OOM killer fires ([Symptom])

**Indicators:**
- root: [Step 4] total RSS of the top 10 processes is near `MemTotal` (rule of thumb: above 90%) and steady over hours, not growing as in Cause A
- s1: [Step 3] `available` memory is low even at quiet hours (rule of thumb: under 200 MB)
- s2: [Step 3] swap is heavily used during normal operations (rule of thumb: more than half)

**Interventions:**
- **mitigation** (s2): add a temporary swap file to absorb the excess until resize.

  ```bash
  # Not on a Kubernetes node: by default the kubelet fails to start while swap is on
  swapon --show; ls -l /swapfile; df -h /
  # 4 GiB is an example and must fit. conv=excl stops if /swapfile exists: then use another name throughout
  sudo dd if=/dev/zero of=/swapfile bs=1MiB count=4096 conv=excl &&
    sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
  ```

  **Risk:** Swap is far slower than RAM: interim relief only. Writing the file is 4 GiB of disk I/O and disk space. **Duration:** Until the resize. Taking the swap file out again is the host owner's decision: turning swap off moves every page held in it back into RAM, and a host still short of memory then fails to do so or kills processes. Read-only evidence for it: `swapon --show` (how much is in use) and `free -h` (`available` must be well above that). This runbook gives no command that turns swap off or deletes the file. **Verification:** `swapon --show` lists the swapfile; OOM kills pause under current load.
- **remediation** (root): resize the instance or VM to provide at least 20% headroom (rule of thumb) above peak demand. A resize usually restarts the host: its owner decides when.

  ```bash
  # Estimate required RAM: add the swap in use; pages shared between processes are counted once per process
  echo "Total RSS now (kB), not the peak: sample it at the busiest hour:"
  ps -eo rss --sort=-rss | awk 'NR>1{sum+=$1} END{print sum}'
  echo "Current MemTotal (kB):"
  grep MemTotal /proc/meminfo | awk '{print $2}'
  ```

  **Verification:** After resize, `free -h` shows `available` above 20% of `MemTotal` under peak load. Swap use stays low. No OOM entries in `dmesg -T` for 24 hours post-resize.

---

### Cause C: No or insufficient swap space

**Statement:** The host has no swap configured (or swap is smaller than peak memory bursts), so transient allocation spikes that exceed RAM have no safety buffer and immediately trigger OOM kills.

**Chain:**
- root: host has no swap (or swap smaller than peak bursts), so there is no overflow store for anonymous pages
- s1: a transient allocation spike exhausts physical RAM with no buffer to evict anonymous pages into
- D: the OOM killer fires immediately rather than letting the spike subside ([Symptom])

**Indicators:**
- root: [Step 3] `SwapTotal: 0 kB` (no swap), or `SwapFree` at or near `0 kB` with a `SwapTotal` smaller than the spike (swap full). `SwapFree` equal to `SwapTotal` means the swap is unused and points away from this Cause
- s1: [Step 1] OOM kill occurs during a known batch job or traffic spike; outside it `MemAvailable` (Step 3) is comfortable, unlike in Cause B, and no process keeps growing, unlike in Cause A

**Interventions:**
- **mitigation** (root): add a swap file now to give transient spikes a buffer.

  ```bash
  # Not on a Kubernetes node: by default the kubelet fails to start while swap is on
  swapon --show; ls -l /swapfile; df -h /
  # 4 GiB is an example and must fit. conv=excl stops if /swapfile exists: then use another name throughout
  sudo dd if=/dev/zero of=/swapfile bs=1MiB count=4096 conv=excl &&
    sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
  ```

  **Risk:** HDD-backed swap causes severe latency (as a rule of thumb, 10–100× slower than RAM). SSD-backed swap is acceptable short-term. Never use swap as a substitute for right-sizing. Writing the file is 4 GiB of disk I/O and disk space. **Duration:** Until the node reboots. Turning swap off earlier is the host owner's decision: its pages must fit back into RAM. **Verification:** `swapon --show` lists the swapfile; `free -h` shows non-zero swap.
- **remediation** (root): make swap persistent across reboots and tune swappiness.

  ```bash
  # Not on a Kubernetes node. Read first: the swap lines already there, and the current swappiness (the undo)
  grep swap /etc/fstab; sysctl vm.swappiness; cat /etc/sysctl.d/99-swap.conf
  # Run once: tee -a appends, a second run duplicates the fstab line
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
  # Optional: below the default of 60 the kernel swaps less readily; it does not turn swap off
  echo 'vm.swappiness=10' | sudo tee /etc/sysctl.d/99-swap.conf   # replaces that file
  sudo sysctl -p /etc/sysctl.d/99-swap.conf
  ```

  **Risk:** Survives reboots. Undo: take the added `fstab` line and the `vm.swappiness` line out again and set the value read first with `sudo sysctl -w`. **Verification:** after the next reboot `swapon --show` lists the swapfile with the expected size. No subsequent OOM events for the same transient workload pattern.

---

### Cause D: Cgroup memory limit hit (containerized workload)

**Statement:** A container or systemd unit hit its cgroup memory ceiling, triggering a cgroup-level OOM kill even though the host has sufficient free memory.

**Chain:**
- root: a container or systemd unit's cgroup ceiling (`memory.max`; `memory.limit_in_bytes` on cgroup v1) is set below its actual peak use
- s1: the cgroup's memory use climbs to the ceiling regardless of host-level free memory, and the kernel cannot reclaim enough
- D: the OOM killer kills a process of that cgroup ([Symptom])

**Indicators:**
- D: [Step 1] the kernel line begins `Memory cgroup out of memory` (a host-wide kill begins `Out of memory`); newer kernels (5.15 has it, 4.18 does not) add a line `oom-kill:constraint=CONSTRAINT_MEMCG` with the cgroup path in `oom_memcg=`
- root: [Step 7] `memory.max` of the target cgroup is a number, not `max`, and `memory.current` approaches it (supporting only: a cgroup can sit at its limit without a kill)
- s1: [Step 7] `oom_kill` in the cgroup's `memory.events` is above 0 (supporting only: it counts host-wide kills too); `docker stats` shows the container near its limit

**Interventions:**
- **mitigation** (s1): raise the cgroup limit to stop the immediate kills, only if the host has headroom (`MemAvailable`, Step 3). For a leak (Cause A) this only postpones the kill.

  ```bash
  # Read the current limits first: they are the undo, and every new value must be ABOVE them
  # Docker prints memory, then memory + swap, in bytes. <new-total> = memory + swap; equal to <new-limit>: no swap; -1: unlimited
  docker inspect --format '{{.HostConfig.Memory}} {{.HostConfig.MemorySwap}}' <container-id>
  docker update --memory <new-limit> --memory-swap <new-total> <container-id>

  # systemd unit (cgroup v2): applied at once and kept across boots; no restart needed
  systemctl show -p MemoryMax <unit>.service
  sudo systemctl set-property <unit>.service MemoryMax=<new-limit>
  ```

  **Risk:** A value below current use makes the kernel reclaim and OOM-kill in the cgroup until it fits; a higher one takes more host memory. Undo: set the values read first. **Duration:** Immediate; a recreated container gets the limit of its run command or Compose file again. **Verification:** usage stays below the new ceiling; no new `Memory cgroup out of memory` line for it.
- **remediation** (root): set the limit about 25% (rule of thumb) above the observed peak where the container or unit is defined, or optimise the app to reduce its peak. A killed workload never shows its true peak: raise the limit first, then measure.

  ```bash
  # Current usage / limit (not the peak: sample it under the workload)
  docker stats --no-stream --format "{{.MemUsage}}" <container-name>
  ```

  **Verification:** Run the workload pattern that triggered the kill: usage stabilises below the new limit, and no OOM entry for it appears in `dmesg -T` or `journalctl -k`.

---

### Cause E: Kernel slab cache exhaustion

**Statement:** On a filesystem- or network-heavy workload, kernel slab memory (dentries, inodes, network buffers) that the kernel cannot give back takes so much RAM that the OOM killer fires although the processes together are far smaller than RAM.

**Chain:**
- root: a filesystem- or network-heavy workload makes the kernel create large numbers of objects (dentries, inodes, buffers) that stay in use
- s1: the slab caches holding them grow; under memory pressure the kernel frees unused dentries and inodes (`SReclaimable`), but not objects in use, nor `SUnreclaim` slab
- s2: the slab that is not freed takes RAM from user-space processes, lowering `MemAvailable`
- D: with nothing left to reclaim the OOM killer fires ([Symptom])

**Indicators:**
- s1: [Step 9] `SUnreclaim` keeps growing, or is several GB and a large share of `MemTotal` (rule of thumb). `SReclaimable` counts only if it is still large right after a kill: what the kernel did not free then is in use (`MemAvailable` is computed from it and can overstate). On a host without kills it is a normal cache and points away from this Cause
- s2: [Step 3] `MemAvailable` is low although the processes in Step 4 add up to far less than `MemTotal`
- root: [Step 9] `slabtop` names the cache that grows between two readings (`dentry`, `inode_cache` or `ext4_inode_cache` at the top is usual on a file-heavy host: supporting only)

**Interventions:**
- **mitigation** (s1): where dentries and inodes are the large part, raise `vfs_cache_pressure` so that the kernel prefers to reclaim them. It forces nothing and does not touch `SUnreclaim`.

  ```bash
  # Note the value: it is the undo. Default 100; at 0 the kernel never reclaims dentries and inodes, which alone can lead to OOM
  sysctl vm.vfs_cache_pressure
  sudo sysctl -w vm.vfs_cache_pressure=200
  ```

  **Risk:** Filesystem latency can rise as dentries and inodes are read back from disk; values far above the default can cost performance, because reclaim takes locks to look for freeable objects. Undo: `sudo sysctl -w vm.vfs_cache_pressure=<value noted>`. **Duration:** Until reboot; it acts only when the kernel reclaims. **Verification:** under memory pressure `SReclaimable` declines and `MemAvailable` recovers.
- **remediation** (root): find the job whose runs the growing cache follows (file scan, backup, connection churn) and change it with its owner. If `SUnreclaim` is the part that grows, no setting here helps: take two `slabtop` readings to the kernel or driver vendor (Cause Z).

  ```bash
  slabtop -o --sort=c | head -20   # once before and once after a run of the suspected job
  # Only if the mitigation helped; tee replaces that file
  echo 'vm.vfs_cache_pressure=200' | sudo tee /etc/sysctl.d/99-slab.conf
  sudo sysctl -p /etc/sysctl.d/99-slab.conf
  ```

  **Verification:** the cache that grew stays level across runs of the job, and `MemAvailable` with it. No new OOM kills in `dmesg -T`.

---

### Cause F: Aggressive overcommit allowing runaway allocation

**Statement:** `vm.overcommit_memory=1` permits unlimited memory overcommit, allowing processes to commit far more virtual memory than physically exists, making OOM kills likely when pages are actually faulted in.

**Chain:**
- root: `vm.overcommit_memory=1` makes the kernel never refuse a `mmap`/`malloc` regardless of committed memory
- s1: processes over-allocate virtual memory far beyond physical RAM and the allocations succeed
- s2: when those committed pages are faulted in, no physical memory is available to back them
- D: the OOM killer fires ([Symptom])

**Indicators:**
- root: [Step 8] `vm.overcommit_memory = 1`
- s1: [Step 8] `Committed_AS` is far above `MemTotal` plus swap (rule of thumb: 2× `MemTotal` or more)
- D: [Step 1] OOM kills occur without a gradual memory climb in monitoring (supporting only: Cause C looks the same)

**Interventions:**
- **mitigation** (root): switch to strict overcommit (mode 2), only if the check below passes.

  ```bash
  # Who set mode 1? Redis asks for it; the kubelet requires it on its node (no file shows it). Leave such hosts as they are
  grep -rs overcommit /etc/sysctl.conf /etc/sysctl.d/ /usr/lib/sysctl.d/
  # Note the current values (the undo)
  sysctl vm.overcommit_memory vm.overcommit_ratio vm.overcommit_kbytes
  # The check: (MemTotal - HugePages_Total × Hugepagesize) × 0.8 + SwapTotal must be well above Committed_AS
  grep -E "MemTotal|SwapTotal|Committed_AS|HugePages_Total|Hugepagesize" /proc/meminfo
  # Only then, if the host's owner agrees, in a root shell (`sudo -i`): ratio, then mode
  sudo sysctl -w vm.overcommit_ratio=80
  sudo sysctl -w vm.overcommit_memory=2
  ```

  **Risk:** In mode 2 every allocation and `fork` that would take `Committed_AS` past `CommitLimit` fails with `ENOMEM`, for every process on the host; programs that ignore a failed `malloc` crash. If `Committed_AS` is near or above the new limit (likely, see s1) do NOT switch: nothing new could start, perhaps not even a login. The over-allocating service is then resized or restarted first; its owner decides. Undo, from a root shell kept open: `echo <value noted> > /proc/sys/vm/overcommit_memory`, then `sysctl -w` the ratio noted (or the kbytes, if not 0). **Duration:** Immediate, until reboot. **Verification:** `sysctl vm.overcommit_memory` returns `2`; `Committed_AS` stays below `CommitLimit`.
- **remediation** (root): persist the stricter overcommit policy.

  ```bash
  # Only after the applications ran well in mode 2. tee replaces the file
  echo 'vm.overcommit_ratio=80' | sudo tee /etc/sysctl.d/99-overcommit.conf
  echo 'vm.overcommit_memory=2' | sudo tee -a /etc/sysctl.d/99-overcommit.conf
  sudo sysctl -p /etc/sysctl.d/99-overcommit.conf
  ```

  **Verification:** after a reboot `sysctl vm.overcommit_memory` still returns `2`. In most situations a process now gets an error at allocation instead of being killed later; kills at a cgroup limit go on.

---

### Cause Z: Unidentified

**Statement:** The OOM kill cause cannot be determined from the available diagnostic output and does not match any of the above patterns.

**Chain:**
- root: the OOM kill arises from an unusual combination (slab growth, network buffer pressure, NUMA imbalance, HugePages misconfiguration, or a kernel bug) not matched above
- D: memory exhaustion triggers the OOM killer with no identified pattern ([Symptom])

**Indicators:**
- root: [Default] None of Causes A–F match the diagnostic output

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to kernel/platform engineering.

  ```bash
  # Full memory snapshot; a new set of files at each run
  d=$(date +%Y%m%d%H%M)
  cat /proc/meminfo > /tmp/meminfo-$d.txt
  ps -eo pid,user,rss,vsz,comm --sort=-rss > /tmp/ps-$d.txt
  dmesg -T > /tmp/dmesg-$d.txt
  slabtop -o --sort=c >> /tmp/meminfo-$d.txt
  ```

  **Risk:** Low — the commands only read, and write three small files per run under `/tmp`. **Duration:** Repeat them for 30 minutes during a reproduction window, then escalate. **Verification:** N/A — escalation required. Escalate to kernel/platform engineering with the collected snapshots and `dmesg` output. Reference: Linux kernel OOM documentation at `https://www.kernel.org/doc/html/latest/admin-guide/mm/concepts.html`.

## Prevention

### Set systemd Memory Limits on Services

Use `MemoryHigh` (throttle) and `MemoryMax` (hard limit) on service units; both need cgroup v2. Above `MemoryHigh` the processes are slowed down and memory is taken from them, which shows as latency before `MemoryMax` brings a kill. The numbers below are EXAMPLES for a unit called `myapp`: read the unit's usage first (Step 7: `memory.current`) and set both above its peak. A `MemoryMax` below what the service uses gets it OOM-killed:

```ini
# /etc/systemd/system/myapp.service.d/memory.conf
[Service]
MemoryHigh=1500M
MemoryMax=2G
OOMScoreAdjust=200
```

### Protect Critical System Processes

Prevent the OOM killer from selecting a small essential service (sshd, for example) by setting `OOMScoreAdjust=-1000` in its unit file. Do not set it on the application that uses the memory: the kill then moves to other processes, and with nothing left to kill the host hangs or panics:

```ini
# /etc/systemd/system/sshd.service.d/oom.conf
[Service]
OOMScoreAdjust=-1000
```

### Configure Swap Equal to 50–100% of RAM

Swap acts as a safety buffer for transient spikes. As a rule of thumb, a swap file equal to 50% of RAM is a reasonable baseline on servers with 8 GB+ RAM. Not on Kubernetes nodes: by default the kubelet fails to start while swap is on. Run the block once:

```bash
swapon --show; ls -l /swapfile; df -h /; grep swap /etc/fstab; sysctl vm.swappiness
# 4 GiB is an example; needs that much free disk. conv=excl stops if /swapfile exists
sudo dd if=/dev/zero of=/swapfile bs=1MiB count=4096 conv=excl &&
  sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile &&
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
# Optional; replaces that file
echo 'vm.swappiness=10' | sudo tee /etc/sysctl.d/99-swap.conf
sudo sysctl -p /etc/sysctl.d/99-swap.conf
```

### Alert on Memory Pressure Before OOM

Alert at 80% used (warning) and 90% used (critical) with a sustained window to avoid false positives:

```yaml
- alert: HostMemoryPressureWarning
  expr: (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) > 0.80
  for: 5m
  labels:
    severity: warning
  annotations:
    summary: "Host {{ $labels.instance }} memory usage above 80%"

- alert: HostMemoryPressureCritical
  expr: (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) > 0.90
  for: 2m
  labels:
    severity: critical
  annotations:
    summary: "Host {{ $labels.instance }} memory usage above 90% — OOM risk"
```

### Enable Memory Profiling in CI/CD

For garbage-collected runtimes (Java, Python, Node.js, Go), run a memory growth test in the CI pipeline. Fail the build if RSS grows more than 20% over a 10-minute soak test:

```bash
# Example soak test harness
pid=$(pgrep -o myapp)
start_rss=$(grep VmRSS /proc/$pid/status | awk '{print $2}')
sleep 600
end_rss=$(grep VmRSS /proc/$pid/status | awk '{print $2}')
growth=$(( (end_rss - start_rss) * 100 / start_rss ))
[ "$growth" -gt 20 ] && echo "FAIL: RSS grew ${growth}%" && exit 1
```

### Monitor Slab Cache Growth

Alert when slab that cannot be reclaimed takes more than 15% of total RAM (rule of thumb). Total slab is a poor signal: on a file-heavy host most of it is cache that the kernel gives back:

```yaml
- alert: KernelSlabHighUsage
  expr: node_memory_SUnreclaim_bytes / node_memory_MemTotal_bytes > 0.15
  for: 10m
  labels:
    severity: warning
  annotations:
    summary: "Unreclaimable kernel slab on {{ $labels.instance }} above 15% of RAM"
```

## Sources

- [Linux Kernel Documentation: Memory Management Concepts](https://www.kernel.org/doc/html/latest/admin-guide/mm/concepts.html) — Priority 1. Reclaim, compaction and the OOM killer in outline. Overcommit modes: [Overcommit Accounting](https://docs.kernel.org/mm/overcommit-accounting.html); cgroup limits and cgroup OOM: [Control Group v2](https://docs.kernel.org/admin-guide/cgroup-v2.html).
- [Linux Kernel Documentation: vm sysctl parameters](https://www.kernel.org/doc/html/latest/admin-guide/sysctl/vm.html) — Priority 1. Authoritative reference for `overcommit_memory`, `overcommit_ratio`, `swappiness`, `vfs_cache_pressure`, and `oom_kill_allocating_task`.
- [Linux man pages: proc_pid_oom_score(5)](https://man7.org/linux/man-pages/man5/proc_pid_oom_score.5.html) and [proc_pid_oom_score_adj(5)](https://man7.org/linux/man-pages/man5/proc_pid_oom_score_adj.5.html) — Priority 1. OOM score, adjustment range -1000 to +1000.
- [systemd.resource-control(5)](https://www.freedesktop.org/software/systemd/man/systemd.resource-control.html) — Priority 1. `MemoryMax`, `MemoryHigh` (cgroup v2). `OOMScoreAdjust`: [systemd.exec(5)](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html).
- [Linux man pages: proc_meminfo(5)](https://man7.org/linux/man-pages/man5/proc_meminfo.5.html) — Priority 1. `/proc/meminfo` fields: `MemAvailable`, `SwapFree`, `CommitLimit`, `Committed_AS`, `SReclaimable`, `SUnreclaim`.
- [Linux man pages: swapon(8)](https://man7.org/linux/man-pages/man8/swapon.8.html) — Priority 1. Swap files made with `dd`, files with holes, `swapoff` and lack of memory.
- [Redis: administration](https://redis.io/docs/latest/operate/oss_and_stack/management/admin/) — Priority 1 (vendor). Why a Redis host runs with `vm.overcommit_memory=1`.
