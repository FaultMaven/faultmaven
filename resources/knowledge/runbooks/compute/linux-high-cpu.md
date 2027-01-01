---
id: linux-high-cpu
title: "Linux High CPU Utilization"
domain: compute
service: linux
symptom_class:
  - cpu_saturation
  - latency
severity: high
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags:
  - linux
  - cpu
  - perf
  - mpstat
  - pidstat
  - runaway-process
  - kernel-cpu
  - ebpf
  - cgroup
difficulty: intermediate
---

## Symptom Recognition

- Load average (from `uptime` or `/proc/loadavg`) sustained above the number of CPU cores — 1-minute load > `nproc` output. On Linux the load average also counts tasks in uninterruptible I/O wait, so it needs the `vmstat` and `mpstat` lines below to mean CPU saturation.
- `mpstat -P ALL 1 5` shows one or more CPUs with `%idle` below 10% sustained over multiple samples.
- `vmstat 1 5` `r` column (run queue depth) consistently exceeds the CPU count.
- Application response time SLA breaches, health check timeouts, or request queuing observed in application metrics.
- Alerts fire: `node_load1 > on(instance) count by (instance) (node_cpu_seconds_total{mode="idle"})` (Prometheus), CloudWatch `CPUUtilization > 90%`, or equivalent.
- `top` or `pidstat -u 1 5` shows one or more processes consuming 100%+ CPU continuously (`ps` `%cpu` is CPU time over the process's whole lifetime, so a long-running process that has just started to spin still shows a low figure there).
- Container CPU throttling: `container_cpu_cfs_throttled_seconds_total` rate increasing; `nr_throttled` in cgroup `cpu.stat` incrementing.

## Applicability

- Linux kernel 4.18 or newer on any architecture (x86_64, ARM64, RISC-V).
- Requires `sysstat` package for `mpstat`, `pidstat`, `sar`; `procps` for `top`, `ps`, `vmstat`.
- `perf` profiling requires `linux-tools-$(uname -r)` (Debian/Ubuntu) or `perf` (RHEL/Fedora) matching the running kernel; system-wide and kernel profiling requires root, `CAP_PERFMON` (newer kernels; `CAP_SYS_ADMIN` before it) or a `kernel.perf_event_paranoid` value that permits it. This runbook does not change that setting.
- eBPF tools (`bpftrace`, BCC suite) require kernel 4.18+ with BPF enabled and the BCC or bpftrace packages installed.
- Cgroup v2 CPU controller stats (`cpu.stat`) available on kernel 4.15+ with unified hierarchy; cgroup v1 uses other paths and field names (Step 7).
- For containerized workloads, host-level `top`/`mpstat` shows aggregate consumption; per-container breakdown requires `docker stats` or Kubernetes `kubectl top`.

## Diagnostic Steps

### Step 1: Assess overall CPU state with load average and run queue

```bash
uptime && nproc
```

Expected output: load averages for 1/5/15 minutes and total CPU core count. If 1-minute load exceeds `nproc`, the system is CPU-saturated or has tasks blocked on I/O (both count); `vmstat` below tells which.

```bash
vmstat 1 5
```

Expected output: five rows; the first is the average since boot, so read the last four. The `r` column shows the runnable tasks (running or waiting for a CPU). Values consistently above the CPU count confirm saturation. The `cs` column shows context switches per second.

### Step 2: Identify top CPU-consuming processes

```bash
top -bn1 -o %CPU | head -30
```

Expected output: process list sorted by CPU percentage descending. Note the PID, user, and command for the top consumers.

```bash
pidstat -u 1 5
```

Expected output: per-process CPU utilization sampled each second for 5 seconds, with `%usr` and `%system` columns separated. More precise than `top` for transient spikes.

### Step 3: Break down CPU time by mode (user vs kernel vs iowait)

```bash
mpstat -P ALL 1 5
```

Expected output: per-CPU rows showing `%usr`, `%sys`, `%iowait`, `%irq`, `%soft`, `%idle`. High `%usr` across all CPUs = application saturation. High `%sys` = kernel overhead. One CPU at 100% while others idle = single-threaded bottleneck or IRQ affinity. High `%iowait` = I/O-blocked, not CPU-bound.

### Step 4: Profile the hottest functions system-wide

```bash
perf top -g
```

Expected output: a live list of the hottest functions across all CPUs, sorted by share of samples, with user-space and kernel symbols and (`-g`) expandable call chains. Press `q` to exit. Needs root, or a `kernel.perf_event_paranoid` setting that permits system-wide profiling.

```bash
perf stat -a -d -- sleep 5
```

Expected output: system-wide counter summary: context-switches, cycles, instructions with `insn per cycle` (IPC), branch-misses and, because of `-d`, the L1 and last-level-cache (LLC) loads and load misses. Without `-d` no cache counter is printed. `<not supported>` beside a counter means that this machine does not offer it (common in virtual machines): Cause F cannot be judged from it. Rule of thumb, not a vendor figure: IPC below about 0.5 together with a high LLC miss rate suggests a memory-bound workload, not genuine CPU saturation.

### Step 5: Capture a per-process CPU profile

```bash
perf record -F 99 -p <PID> -g -- sleep 30
perf report --stdio | head -60
```

Expected output: function-level CPU profile sorted by percentage of samples, with call chains. A function with a large share of the samples is on the hot code path. `perf record` writes `perf.data` into the current directory: run it where there is free space. The file and the report name the program's functions, libraries and process names, not the data they handle: treat them as internal data.

### Step 6: Investigate kernel CPU time (if %sys > 20%)

```bash
perf stat -a -e raw_syscalls:sys_enter -e syscalls:sys_enter_futex -- sleep 10
```

Expected output: two counts for the 10 seconds: all syscall entries on the host (`raw_syscalls:sys_enter`) and the `futex` entries among them. A large `futex` share points to lock contention (Cause C). There is no event `syscalls:sys_enter`: the per-syscall events are `syscalls:sys_enter_<name>`. For the other syscalls (`epoll_wait`: event-loop spin; repeated `read`/`write`: I/O-intensive path) use the per-process summary below. Needs root.

```bash
strace -c -f -p <PID>
```

Expected output: after Ctrl-C (which detaches and leaves the process running), a syscall count and time summary for all threads of the process (`-f`). A traced process runs more slowly than a non-traced one: attach for a few seconds only on production. Needs root or the process's own user, and a `kernel.yama.ptrace_scope` that allows attaching; a refusal here is a permission, not a symptom.

### Step 7: Check for cgroup CPU throttling

```bash
# Run INSIDE the container (these paths are then its own cgroup). On the host they are the
# root cgroup, which has no limit: there, read cpu.stat in the target's directory, which
# `cat /proc/<PID>/cgroup` names (v2: below /sys/fs/cgroup; v1: below /sys/fs/cgroup/cpu)
cat /sys/fs/cgroup/cpu.stat 2>/dev/null || cat /sys/fs/cgroup/cpu/cpu.stat 2>/dev/null
```

Expected output: cgroup CPU statistics including `nr_periods`, `nr_throttled` and the time throttled (`throttled_usec` on cgroup v2; `throttled_time`, in nanoseconds, on v1). Incrementing `nr_throttled` means the container is hitting its CPU limit — the process needs more CPU quota, not that the host is overloaded.

```bash
grep -E "nr_switches|nr_voluntary_switches|nr_involuntary_switches|se.sum_exec_runtime" /proc/<PID>/sched
# where that file is absent: grep ctxt_switches /proc/<PID>/status
```

Expected output: scheduler statistics for the one thread whose ID is the PID (each other thread has its own under `/proc/<PID>/task/<TID>/`). A high ratio of involuntary to voluntary context switches indicates the process is being preempted (CPU contention), not yielding voluntarily.

### Step 8: Check interrupt distribution across CPUs

```bash
grep -E 'CPU|eth0' /proc/interrupts; sleep 5; grep -E 'CPU|eth0' /proc/interrupts
```

Expected output: two snapshots of the header and the NIC's interrupt lines (adjust `eth0` to the interface; some drivers label the lines with the driver or queue name instead). A single IRQ line incrementing rapidly in one CPU column indicates an interrupt storm pinned to one core.

## Causes

### Cause A: Runaway application process

**Statement:** A single application process consumes 100% of one or more CPU cores continuously because an infinite loop, unbounded retry, or bug prevents it from yielding.

**Chain:**
- root: application code contains an infinite loop, unbounded retry, or missing sleep/backoff so the process never yields the CPU.
- s1: the process never calls a blocking syscall or sleep, so the kernel scheduler gives it every available quantum on its core(s).
- s2: other processes on those cores are starved of CPU time and the process holds a stable high CPU percentage across samples.
- D: CPU saturation manifests as described in Symptom Recognition.

**Indicators:**
- s2: [Step 2] same PID appears at or near 100% `%CPU` across all `pidstat` sample intervals.
- root: [Step 5] `perf report` shows a single flat call chain with no blocking points (tight loop).

**Interventions:**
- **mitigation** (s1): confine all threads of the process to a few cores, or lower their priority, so other workloads get CPU time. On Linux affinity and nice value belong to a thread: `taskset -p <PID>` and `renice -p <PID>` alone change only the thread whose ID is the PID.

  ```bash
  # What is hit, and the current values (they are the undo)
  ps -L -o pid,tid,user,ni,psr,comm -p <PID>; taskset -acp <PID>
  # Confine all threads (-a) to two cores; 0,1 is an example, choose from the mpstat output
  taskset -acp 0,1 <PID>
  # Or: 10 is the new nice value itself, not an increment; one call per thread
  for t in /proc/<PID>/task/*; do renice -n 10 -p "${t##*/}"; done
  ```

  **Risk:** Slows this service, so its owner decides; the runaway process keeps running and the root cause is unfixed. A nice value counts only against threads of the same scheduling group (the same cgroup or login session): between two services `renice` may change nothing, `taskset` does. The confined threads share those cores with whatever else runs there; children forked later inherit the list; a list outside the process's cpuset is refused. Undo with the values read first (`taskset -acp <previous list> <PID>`; where threads showed different lists, `taskset -cp <list> <TID>` for each); lowering a nice value again needs root. **Duration:** Until the code fix; aim for hours. **Verification:** `mpstat` shows other workloads regaining CPU time.
- **remediation** (root): profile to find the looping code path, then fix the loop/retry/backoff in the application and deploy.

  ```bash
  # Profile the process to identify the looping code path
  perf record -F 99 -p <PID> -g -- sleep 30
  perf report --stdio --sort=dso,symbol | head -40
  ```

  **Verification:** After the fix is deployed, `pidstat -u -p <PID> 1 10` shows CPU usage returned to expected baseline and does not approach 100% on any sample.

---

### Cause B: User-space CPU saturation from aggregate application load

**Statement:** The host is under-provisioned for current traffic, so multiple application processes collectively saturate all CPU cores without any single process misbehaving.

**Chain:**
- root: the host's CPU capacity is under-provisioned for the current request rate (a capacity problem, not an application bug).
- s1: total request rate exceeds what the CPUs can service, so every core runs high `%usr` with minimal `%idle`.
- s2: load average climbs above CPU count and run queue depth rises as work backs up.
- D: CPU saturation manifests as described in Symptom Recognition.

**Indicators:**
- s2: [Step 1] run queue `r` > CPU count across all `vmstat` intervals.
- s1: [Step 3] `mpstat` shows all CPUs with `%usr` > 70% and `%idle` < 10%, with no single dominant process in Step 2 (rules of thumb).

**Interventions:**
- **mitigation** (s1): keep batch/non-critical workloads off most cores, or lower their priority, to free CPU for serving traffic.

  ```bash
  # Identify non-critical batch processes, then pick ONE PID
  ps -eo pid,user,%cpu,comm --sort=-%cpu | grep -E "cron|batch|backup|report"
  # Its current values (the undo)
  ps -L -o tid,ni,comm -p <BATCH_PID>; taskset -acp <BATCH_PID>
  # Confine all its threads to a few cores (0,1 is an example), or renice every thread
  taskset -acp 0,1 <BATCH_PID>
  for t in /proc/<BATCH_PID>/task/*; do renice -n 15 -p "${t##*/}"; done
  ```

  **Risk:** The batch job runs longer and can miss its window: its owner decides. `renice` counts only against threads of the same scheduling group (the same cgroup or login session); against another service it may change nothing, `taskset` does. Undo with the values read first (`taskset -cp <list> <TID>` per thread where the lists differed); lowering a nice value again needs root. **Duration:** Until capacity is scaled; aim for 24 hours. **Verification:** `mpstat` shows `%idle` headroom returning on serving cores while batch jobs run slower.
- **remediation** (root): horizontally scale by adding instances behind the load balancer. Ensure node capacity exists or trigger cluster-autoscaler; rollback by scaling back to the replica count read first.

  ```bash
  # Horizontal scale: add instances behind the load balancer
  # Kubernetes example — read the current replica count, then increase it
  kubectl get deployment <name> -n <namespace>
  kubectl scale deployment <name> -n <namespace> --replicas=<N+K>
  ```

  **Verification:** After scaling, `uptime` shows load average below CPU count per node, and `mpstat` shows `%idle` headroom on all cores (rule of thumb: above 20%).

---

### Cause C: High kernel CPU time from lock contention (futex storms)

**Statement:** Lock contention in multi-threaded application code drives a futex syscall storm that consumes excessive `%sys` CPU time.

**Chain:**
- root: multi-threaded application code contends on a shared mutex or spin-lock.
- s1: threads repeatedly call `futex(FUTEX_WAIT/FUTEX_WAKE)`, so the kernel spends CPU managing the futex queue rather than running application logic.
- s2: `mpstat` shows high `%sys`, `futex` tops syscall profiles, and the process's voluntary context switches climb (`pidstat -w`, `cswch/s`): a thread that waits for a lock blocks.
- D: CPU saturation manifests as described in Symptom Recognition.

**Indicators:**
- s2: [Step 3] `mpstat` aggregate `%sys` > 20% sustained (rule of thumb).
- s1: [Step 6] `syscalls:sys_enter_futex` is a large share of the `raw_syscalls:sys_enter` count (rule of thumb), and `strace -c -f` on the process lists `futex` at the top.

**Interventions:**
- **mitigation** (s1): profile the futex syscalls to confirm and localize the contention before changing code.

  ```bash
  perf record -e syscalls:sys_enter_futex -p <PID> -g -- sleep 10
  perf report --stdio | head -30
  ```

  **Risk:** This records every `futex` call of the process, not a 99 Hz sample: the cost grows with the call rate, so keep it to the 10 seconds shown (no vendor page gives an overhead figure). `strace` slows the traced process; use it for at most 30 seconds on production. `perf record` writes `perf.data` into the current directory. **Duration:** One short capture; it changes nothing, the contention lasts until the code fix. **Verification:** profile pinpoints the contended futex/lock to target in the fix.
- **remediation** (root): reduce lock contention — narrow critical sections, use read-write or lock-free structures, reduce shared state — then deploy.

  ```bash
  # Java: capture thread dump to identify contended locks (run as the JVM's own user).
  # It lists thread names, stack frames and lock owners, no heap contents: internal data
  jstack <PID> > /tmp/threaddump.txt
  grep -A5 "BLOCKED" /tmp/threaddump.txt | head -40
  ```

  **Verification:** After deploying the fix, `mpstat` aggregate `%sys` drops back (rule of thumb: below 5%), and `perf stat -a -- sleep 5` shows IPC improved and context-switch rate decreased.

---

### Cause D: CPU saturation from interrupt storm on a single core

**Statement:** A high-frequency hardware interrupt (typically from a network interface) is pinned to a single CPU core, saturating it while other cores remain underutilized.

**Chain:**
- root: IRQ affinity pins a single NIC queue's interrupts to one core (set by the driver, by `irqbalance` or by hand; the kernel's own default mask permits all CPUs).
- s1: under high packet rates that single queue's interrupts saturate the one core with `%irq`/`%soft` work.
- s2: `mpstat` shows one CPU at 100% with high `%irq`/`%soft` while others idle, and `/proc/interrupts` shows one IRQ line incrementing rapidly in one column.
- D: CPU saturation manifests as described in Symptom Recognition.

**Indicators:**
- s2: [Step 3] `mpstat -P ALL` shows one CPU with `%irq` + `%soft` > 50% while other CPUs show < 10% utilization (rules of thumb).
- s2: [Step 8] single IRQ line increments far faster than the others in one CPU column (rule of thumb: >50,000 per 5-second interval; supporting only).

**Interventions:**
- **mitigation** (s1): stop `irqbalance` and manually permit the NIC IRQs on more cores.

  ```bash
  systemctl status irqbalance   # what the stop will hit: is it running, since when
  systemctl stop irqbalance
  # Save each NIC IRQ's mask (the undo), then permit CPUs 0-7 (adjust eth0 and ff). Run ONCE: a second run saves the new masks
  grep -w eth0 /proc/interrupts | awk '{print $1}' | tr -d ':' | while read irq; do
      echo "$irq $(cat /proc/irq/$irq/smp_affinity)" >> /root/irq-affinity.before
      echo ff > /proc/irq/$irq/smp_affinity
  done
  ```

  **Risk:** May cause brief packet reordering on the NIC. The mask only permits CPUs; with `irqbalance` stopped nothing rebalances the host's other IRQs, so the owner of the host decides the stop. **Duration:** Lost at reboot, and `irqbalance` assigns affinity itself once it runs again. Undo: write back the masks saved in `/root/irq-affinity.before`, then `systemctl start irqbalance`. **Verification:** `mpstat -P ALL` shows the interrupt load leaving the single core; if it stays, use the remediation.
- **remediation** (root): enable multi-queue support on the NIC for a sustained fix. Requires driver support; a brief link flap is possible, so the owner of the host decides; rollback with `ethtool -L eth0 combined <the count read before>`.

  ```bash
  ethtool -l eth0   # current and maximum channel counts
  # <N>: no more than the maximum shown above and no more than the number of CPUs
  ethtool -L eth0 combined <N>
  systemctl enable --now irqbalance
  ```

  **Verification:** `mpstat -P ALL 1 5` shows interrupt load spread across multiple CPUs with no single core dominated by `%irq`/`%soft`.

---

### Cause E: Container CPU throttling from under-provisioned cgroup limit

**Statement:** A cgroup CPU quota set too low for the workload throttles a containerized process, causing application latency while the host CPU still has headroom.

**Chain:**
- root: the container's cgroup CPU quota (`cpu.max` on cgroup v2; `cpu.cfs_quota_us / cpu.cfs_period_us` on v1) is set lower than its actual workload needs.
- s1: the container exhausts its quota within a scheduling period, so the CFS bandwidth controller throttles all its threads until the next period.
- s2: `nr_throttled` increments in `cpu.stat` and container response latency spikes, even though host `mpstat` shows `%idle > 20%`.
- D: container latency/throttling manifests as described in Symptom Recognition.

**Indicators:**
- s2: [Step 7] `nr_throttled` in the container's own `cpu.stat` increases across repeated reads.
- s2: [Step 3] host-level `mpstat` shows available `%idle` (rule of thumb: > 20%; the host is NOT saturated).

**Interventions:**
- **mitigation** (s1): raise the CPU limit of the target's own cgroup (cgroup v2, as root). A stopgap: the kubelet, the container runtime or systemd owns this file.

  ```bash
  cat /proc/<PID>/cgroup   # the target's cgroup is the path after "0::"
  cat /sys/fs/cgroup<cgroup-path>/cpu.max   # current "$MAX $PERIOD" (microseconds)
  # Write a quota ABOVE the one read (e.g. "150000 100000" = 1.5 CPUs)
  echo "<new-quota> <period>" > /sys/fs/cgroup<cgroup-path>/cpu.max
  ```

  **Risk:** The container takes more host CPU: check the host has headroom. A value below the one read throttles harder. A parent cgroup's own `cpu.max` caps the container too (the kubelet sets a pod's from the sum of its containers' limits), and the container's `cpu.stat` counts only its own limit: read `cpu.max` one directory up, and if it is no higher, use the remediation. **Duration:** Not durable: lost at restart, and its owner may rewrite it. Undo: write back the value read. **Verification:** `nr_throttled` stops incrementing on the next read of `cpu.stat`.
- **remediation** (root): raise the CPU limit in the deployment manifest so it persists across pod recreation.

  ```bash
  kubectl get deployment <name> -n <namespace> -o wide   # what the rolling restart hits
  # Read the current limits; <new-limit> must be above this container's
  kubectl get deployment <name> -n <namespace> -o jsonpath='{range .spec.template.spec.containers[*]}{.name}{"  cpu limit="}{.resources.limits.cpu}{"\n"}{end}'
  kubectl patch deployment <name> -n <namespace> -p \
    '{"spec":{"template":{"spec":{"containers":[{"name":"<container>","resources":{"limits":{"cpu":"<new-limit>"}}}]}}}}'
  ```

  **Risk:** Replaces every pod of the Deployment by a rolling restart; the owner of the service decides. Undo by patching back the limit read first. **Verification:** On a new pod `nr_throttled` stops incrementing, and application latency returns to baseline.

---

### Cause F: Memory-bound workload misdiagnosed as CPU saturation

**Statement:** Cache misses stall the CPU pipeline rather than compute-bound work, so the workload appears CPU-saturated when the real bottleneck is memory access.

**Chain:**
- root: the application's working set exceeds the CPU's last-level cache (LLC).
- s1: many memory accesses miss the cache and wait for DRAM, so the CPU counts as busy but completes few instructions per cycle (low IPC).
- s2: scaling CPU cores or raising CPU limits does not help; throughput stays low while `%usr` looks high.
- D: apparent CPU saturation manifests as described in Symptom Recognition.

**Indicators:**
- s1: [Step 4] `perf stat -a -d -- sleep 5` shows IPC below about 0.5 combined with an LLC load-miss rate above about 10% (rules of thumb; neither alone decides).
- s2: [Step 2] process shows high `%usr` CPU in `pidstat` but application throughput remains low.

**Interventions:**
- **mitigation** (s1): only on a host with several NUMA nodes, restart the process on one node's CPUs with that node as its preferred memory. `numactl` launches a command; it does not move a process that is already running.

  ```bash
  numactl --hardware   # the nodes, their CPUs and free memory; with one node this does not apply
  numastat -p <PID>   # memory of the process per node; already on its own node: nothing to gain
  ps -o pid,user,lstart,cmd -p <PID>   # what the restart will hit
  # Put this in the service's start command and restart the service. Typed beside the running one it starts a second copy
  numactl --cpunodebind=<node> --preferred=<node> <command>
  ```

  **Risk:** The restart loses requests in flight and in-memory state, so the owner of the service decides. The process gets only that node's CPUs: choose a node with enough cores and free memory. Do not use `--membind` here: allocation fails when the named nodes are full, even with memory free elsewhere; `--preferred` falls back to other nodes. In a container Docker's default seccomp profile blocks `set_mempolicy` unless the container has `CAP_SYS_NICE`, so `numactl` cannot set the memory policy there; this runbook gives no command that adds a capability. **Duration:** A stopgap while locality is optimized; undo by taking `numactl` out of the start command and restarting. **Verification:** after the restart `perf stat -d -p <PID> -- sleep 10` shows a higher IPC than before.
- **remediation** (root): optimize for cache locality — reduce working-set size, prefer structure-of-arrays, add prefetch hints; for JVM, tune GC to reduce heap fragmentation.

  ```bash
  # Before and after the change, under the same load
  perf stat -e cache-misses,cache-references,instructions,cycles -p <PID> -- sleep 10
  ```

  **Verification:** After optimization, `perf stat` shows a higher IPC and a lower cache-miss rate than before (rule of thumb: IPC above 1.0, misses below 5%), with application throughput returning to expected levels.

---

### Cause Z: Unidentified

**Statement:** CPU saturation is confirmed but the specific cause cannot be determined from the diagnostic steps in this runbook.

**Chain:**
- root: the underlying cause of the confirmed CPU saturation is not identified by any Cause A–F pattern in this runbook.
- D: CPU saturation manifests as described in Symptom Recognition.

**Indicators:**
- root: [Default] all Cause A–F indicators were checked but none matched the observed pattern.

**Interventions:**
- **mitigation** (D): capture a comprehensive system-wide diagnostic snapshot and escalate to the system or application owner (SME).

  ```bash
  # Collect a comprehensive system-wide profile for escalation
  perf record -F 99 -ag -o <dir-with-free-space>/perf.data -- sleep 60
  perf report --stdio -i <dir-with-free-space>/perf.data > /tmp/perf-report-$(hostname)-$(date +%Y%m%d%H%M).txt
  sar -u 1 300 > /tmp/sar-cpu-$(hostname)-$(date +%Y%m%d%H%M).txt
  ```

  **Risk:** Sampling at 99 Hz is usually cheap (rule of thumb; no vendor figure), and `perf.data` for 60 seconds of all CPUs with call graphs can be large. Escalation may require a maintenance window. **Duration:** The `perf` capture takes 60 seconds and the `sar` capture another 300; escalate with the captured files. **Verification:** SME receives `perf report` output, `sar` data, and `mpstat`/`pidstat` snapshots and confirms the handoff.

## Prevention

- Configure Prometheus alerting on load average ratio and CPU idle headroom:

  ```yaml
  # Alert: sustained CPU saturation (load > 1.5x CPU count for 5 minutes)
  # expr: node_load1 > on(instance) count by (instance) (node_cpu_seconds_total{mode="idle"}) * 1.5
  # Alert: low CPU idle headroom (> 90% utilization for 10 minutes)
  # expr: avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m])) < 0.1
  # Alert: container CPU throttling
  # expr: rate(container_cpu_cfs_throttled_seconds_total[5m]) > 0.05
  ```

- Set CPU `requests` and `limits` on all Kubernetes containers. Requests drive scheduling; limits enforce cgroup quotas. The values below are examples: size them from observed use. Review limits quarterly against `container_cpu_cfs_throttled_seconds_total` to catch under-provisioned containers before they cause latency:

  ```yaml
  resources:
    requests:
      cpu: "500m"
    limits:
      cpu: "2000m"
  ```

- Enable continuous profiling with low-overhead tools (`py-spy` for Python, `async-profiler` for JVM, `perf` for native) to detect CPU regressions in pre-production load tests before they reach production.
- Install and enable `irqbalance` on all multi-core hosts to prevent interrupt storms pinned to a single CPU core:

  ```bash
  systemctl enable --now irqbalance
  ```

- Implement capacity planning: track weekly CPU utilization trends. Add compute capacity when sustained utilization exceeds 70% during peak hours. Prefer horizontal scaling (more instances) over vertical scaling for stateless services.

## Sources

- [Linux man page: perf-record(1)](https://man7.org/linux/man-pages/man1/perf-record.1.html), [perf-stat(1)](https://man7.org/linux/man-pages/man1/perf-stat.1.html), [perf-top(1)](https://man7.org/linux/man-pages/man1/perf-top.1.html) — sampling, counters (`-d` for cache events), live view. Priority 1.
- [Linux man page: taskset(1)](https://man7.org/linux/man-pages/man1/taskset.1.html), [renice(1)](https://man7.org/linux/man-pages/man1/renice.1.html), [sched(7)](https://man7.org/linux/man-pages/man7/sched.7.html) — affinity and nice value are per thread on Linux; a nice value counts within one task group. Priority 1.
- [Linux kernel docs: SMP IRQ affinity](https://docs.kernel.org/core-api/irq/irq-affinity.html) and [CFS bandwidth control](https://docs.kernel.org/scheduler/sched-bwc.html) — `smp_affinity`, cgroup v1 quota files and `cpu.stat`. Priority 1.
- [numactl(8)](https://github.com/numactl/numactl/blob/master/numactl.8) and [numastat(8)](https://github.com/numactl/numactl/blob/master/numastat.8) — `--cpunodebind`, `--preferred`, `--membind`, memory of a process per node. Priority 1.
- [Linux man page: mpstat(1)](https://man7.org/linux/man-pages/man1/mpstat.1.html) — per-CPU utilization breakdown (%usr, %sys, %iowait, %irq, %soft, %idle). Priority 1.
- [Linux man page: pidstat(1)](https://man7.org/linux/man-pages/man1/pidstat.1.html) — per-process and per-thread CPU utilization with user/system breakdown. Priority 1.
- [Linux man page: vmstat(8)](https://man7.org/linux/man-pages/man8/vmstat.8.html) — run-queue depth (`r`), context switches (`cs`), and block I/O wait indicators. Priority 1.
- [Linux kernel docs: cgroup-v2 CPU controller](https://www.kernel.org/doc/html/latest/admin-guide/cgroup-v2.html) — `cpu.max`, `cpu.stat` (`nr_throttled`, `throttled_usec`), CPU bandwidth limit. Priority 1.
- [Brendan Gregg — Linux Performance](https://www.brendangregg.com/linuxperf.html) — background reading, not a primary source. Priority 3.
