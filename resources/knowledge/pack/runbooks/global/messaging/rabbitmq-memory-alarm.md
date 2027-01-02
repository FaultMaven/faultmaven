---
id: "rabbitmq-memory-alarm"
title: "RabbitMQ Memory Alarm and Publisher Flow Control"
domain: messaging
service: rabbitmq
symptom_class: [oom, throughput_degradation]
severity: high
scope: global
version: "2.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [rabbitmq, memory, flow-control, memory-alarm, lazy-queue, publisher-blocking, quorum-queues]
difficulty: intermediate
---

## Symptom Recognition

- RabbitMQ Management UI shows `mem_alarm` badge on the node status panel (red highlight)
- Publisher connections show state `blocking` or `blocked` in the Connections tab
- `rabbitmq-diagnostics status` lists `Memory alarm on node <node>` under Alarms, and its Memory section shows `Total memory used` above the value that the `Memory high watermark setting` line is `computed to`
- Publishing stalls: the node stops reading from publishing connections, so publishes back up and eventually time out or fail; connections that only consume keep receiving deliveries
- AMQP `connection.blocked` notification received by publisher client libraries that support it
- RabbitMQ log: `memory resource limit alarm set on node <node>` followed by `Publishers will be blocked until this alarm clears`
- Prometheus metric `rabbitmq_alarms_memory_used_watermark` equals 1
- Consumer throughput continues normally; end-to-end latency spikes because new messages stop arriving
- Not this runbook on its own: a connection in state `flow` is being slowed by per-connection flow control because it publishes faster than queues can take; that happens with no memory alarm set

## Applicability

Applies to RabbitMQ 3.10 and later. Three things differ by version: the default watermark is 0.4 of detected RAM up to 3.13 and 0.6 from 4.0; the lazy mode of classic queues exists only before 3.12 (from 3.12 the setting is ignored and classic queues keep few messages in memory); classic queue mirroring (`ha-*` policy keys) exists only before 4.0. Requires shell access to run `rabbitmqctl` and `rabbitmq-diagnostics`. `rabbitmqctl list_queues`, `list_policies` and `set_policy` act on one virtual host, `/` unless `-p <vhost>` is given: repeat them for each virtual host in use. HTTP API diagnostics require the `rabbitmq_management` plugin enabled (default port 15672); the `curl` examples read the user and password from a protected file (`--netrc-file`), never from the command line. In containers a node does not always detect its memory limit.

## Diagnostic Steps

### Step 1: Confirm the memory alarm and identify affected nodes

```bash
rabbitmq-diagnostics alarms
```

Expected output: a line `Memory alarm on node rabbit@hostname` for each node over its watermark. With none: `Node rabbit@hostname reported no alarms, local or clusterwide`. An alarm on one node blocks publishers on every node of the cluster.

```bash
# <netrc-file>: a file only you can read, one line "machine localhost login <user> password <password>"
curl -s --netrc-file <netrc-file> http://localhost:15672/api/nodes | \
  python3 -c "
import sys, json
for n in json.load(sys.stdin):
    print(n['name'], 'mem_alarm='+str(n['mem_alarm']),
          'mem_used_mb='+str(round(n['mem_used']/1024**2)),
          'mem_limit_mb='+str(round(n['mem_limit']/1024**2)))
"
```

Expected output: Each node on one line with `mem_alarm=True` confirming the alarm and the used vs limit figures in MB.

### Step 2: Break down memory by subsystem

```bash
rabbitmq-diagnostics memory_breakdown
```

Expected output: A table of memory consumers — `binary`, `queue_procs`, `connection_readers`, `connection_writers`, `mnesia`, `mgmt_db`, `plugins`, and others — each with byte totals. The largest subsystem is the primary contributor.

### Step 3: Identify queues with the highest memory and backlog

```bash
# name comes last so that a queue name with a blank cannot shift the numeric columns
rabbitmqctl list_queues --no-table-headers messages memory consumers name | sort -k2,2nr | head -20
```

Expected output: The 20 queues that use most memory, as `messages memory consumers name`. Queues with `messages` in the millions and `consumers` of zero are stale or abandoned. Queues with growing `messages` and non-zero `consumers` indicate consumer capacity shortfall.

### Step 4: Check publisher and consumer message rates

```bash
curl -s --netrc-file <netrc-file> http://localhost:15672/api/overview | \
  python3 -c "
import sys, json
d = json.load(sys.stdin)
s = d.get('message_stats', {})
print('publish_rate:', s.get('publish_details', {}).get('rate', 0))
print('deliver_rate:', s.get('deliver_details', {}).get('rate', 0))
print('ack_rate:    ', s.get('ack_details', {}).get('rate', 0))
print('total_msgs:  ', d.get('queue_totals', {}).get('messages', 0))
"
```

Expected output: `publish_rate` significantly exceeding `deliver_rate` confirms the backlog is growing. Equal rates mean backlog is stable; lower publish than deliver means backlog is draining.

```bash
rabbitmqctl list_connections name state send_pend recv_cnt | grep -E "blocking|blocked|flow"
```

Expected output: Lines showing connections in `blocking` or `blocked` state confirm publishers are affected by the alarm.

### Step 5: Inspect the memory watermark configuration

```bash
rabbitmq-diagnostics status | grep -i "memory high watermark"
rabbitmq-diagnostics environment | grep -E "total_memory_available_override_value|vm_memory_high_watermark"
# The node logs the limit and the total it detected when it starts and when the watermark is set
grep "Memory high watermark set to" <rabbitmq-log-file> | tail -2
```

Expected output: `Memory high watermark setting: 0.4 of available memory, computed to: <n> gb` (or an absolute value), and the log line `Memory high watermark set to <n> MiB (<n> bytes) of <n> MiB (<n> bytes) total`, whose last figure is the memory the node detected. The default fraction is 0.4 up to 3.13 and 0.6 from 4.0. In a container the detected total can be the host's RAM, not the container's memory limit: the alarm then never fires before the container is killed.

### Step 6: Check queue types and lazy/quorum configuration

```bash
rabbitmq-diagnostics server_version
rabbitmqctl list_queues name type policy effective_policy_definition arguments
rabbitmqctl list_policies
```

Expected output: the server version; per queue its `type` (`classic`, `quorum` or `stream`), the one policy that applies to it and the keys in effect. Before 3.12, a classic queue with neither an `x-queue-mode: lazy` argument nor a `queue-mode` policy key keeps message bodies in memory. Before 4.0, a policy with `ha-mode` makes classic queues mirrored: each mirror holds its own copy.

## Causes

### Cause A: Queue backlog growth from consumer capacity shortfall

**Statement:** Publishers produce messages faster than consumers can process them, so the in-memory queue backlog grows until the memory watermark is exceeded.

**Chain:**
- root: publish rate consistently exceeds deliver rate (consumer capacity shortfall)
- s1: messages that are ready, or delivered but not yet acknowledged, stay in the queue
- s2: queue state, indices and the message bodies still held in memory grow with the backlog (most on classic queues before 3.12 that are not lazy)
- D: in-memory backlog crosses the high watermark, triggering the memory alarm and publisher flow control (see Symptom Recognition)

**Indicators:**
- root: [Step 4] `publish_rate` is materially higher than `deliver_rate`
- s1: [Step 3] One or more queues show rapidly increasing `messages` count with non-zero `consumers`

**Interventions:**
- **mitigation** (root): add consumer capacity so the backlog drains.

  ```bash
  # Note the current replica count first: it is the undo
  kubectl get deployment <consumer> -o jsonpath='{.spec.replicas}'
  kubectl scale deployment <consumer> --replicas=<n>
  ```

  **Risk:** more consumers put more load on whatever they call (database, downstream APIs): check that capacity first. A higher prefetch is a change in the consumer application, not a broker command. Undo: scale back to the noted count. **Duration:** minutes to hours, by backlog depth and consumer throughput. **Verification:** Step 4 `deliver_rate` and `ack_rate` reach or pass `publish_rate`; Step 1 reports no alarm once memory is below the watermark.
- **remediation** (root): cap the queue's length, in the policy that already applies to the queue, so a future imbalance is refused at publish time.

  ```bash
  # At most one policy applies to a queue: see which one does now, and its keys
  rabbitmqctl list_queues name policy effective_policy_definition | grep -F "<queue>"
  rabbitmqctl list_policies
  # Declare THAT policy again (same name, pattern, priority, apply-to) with its
  # existing keys plus the two new ones
  rabbitmqctl set_policy <policy-name> "<its-pattern>" \
    '{<its-existing-keys>,"max-length":<limit>,"overflow":"reject-publish"}' \
    --apply-to queues --priority <its-priority>
  ```

  A policy under a new name would not add to the old one: the one with the higher priority applies alone and the other's keys (TTL, dead-lettering, mirroring) stop applying to the queue. With `reject-publish` the newest publishes are discarded once the queue holds `<limit>` ready messages, and only a publisher that uses confirms is told (`basic.nack`): the owner of the queue's data chooses the limit and agrees first. Undo: `set_policy` again with the previous definition. If none applies: a new one for this queue only.

  **Verification:** Step 6 shows the two new keys in the queue's `effective_policy_definition` beside the old ones; under the same imbalance Step 1 no longer reports a memory alarm.

### Cause B: Classic queues holding all messages in RAM

**Statement:** On RabbitMQ before 3.12, classic queues that are not in lazy mode keep message bodies in memory, so a backlog on them exhausts RAM and the memory alarm fires.

**Chain:**
- root: the node runs a version before 3.12 and the backlogged queues are classic with no lazy mode (`x-queue-mode` argument or `queue-mode` policy key)
- s1: message bodies stay in memory (the `binary` category) and queue state in `queue_procs` until delivered and acknowledged
- s2: with consumers down or slower than publishers, those two categories dominate the node's memory
- D: memory crosses the high watermark and the alarm blocks publishers (see Symptom Recognition)

**Indicators:**
- root: [Step 6] the server version is below 3.12, and the backlogged queues show `type` classic with no `x-queue-mode: lazy` argument and no `queue-mode` key in `effective_policy_definition`
- s2: [Step 2] `binary` or `queue_procs` is the largest category

**Interventions:**
- **mitigation** (s1): before 3.12 only (later versions ignore the setting), add `"queue-mode":"lazy"` to the policy that already applies to the backlogged queues.

  ```bash
  # At most one policy applies to a queue: see which one does now, and its keys
  rabbitmqctl list_queues name policy effective_policy_definition | grep -F "<queue>"
  rabbitmqctl list_policies
  # Declare THAT policy again (same name, pattern, priority, apply-to) with its
  # existing keys plus queue-mode. If no policy applies, use a new name and a
  # pattern that matches only the queues Step 3 named.
  rabbitmqctl set_policy <policy-name> "<pattern>" \
    '{<its-existing-keys>,"queue-mode":"lazy"}' \
    --apply-to queues --priority <its-priority>
  ```

  **Risk:** a policy under a new name does not add to the old one: the one with the higher priority applies alone, and the other's keys (TTL, limits, dead-lettering, mirroring) stop applying. A queue that converts first writes every message it holds in memory to disk and accepts no publishes until that is done: on a deep queue this takes time and loads the disk. Undo: `set_policy` again with the previous definition. **Duration:** until the upgrade below. **Verification:** Step 6 shows `queue-mode` in the queue's `effective_policy_definition`; Step 2 `binary` and `queue_procs` fall.
- **remediation** (root): upgrade to 3.12 or later, where classic queues write messages to disk with no setting, or have the applications declare quorum queues (`x-queue-type=quorum`). Both are planned changes for the cluster's owner and the application teams: a queue's type is fixed when it is declared and no policy changes it.

  **Verification:** Step 6 shows the new version, or `type` quorum for the newly declared queues; Step 2 `binary` and `queue_procs` stay low under backlog.

### Cause C: Watermark set too low or misconfigured in containers

**Statement:** The memory watermark is set below the workload's operating point, or RabbitMQ detects host RAM instead of the container limit, making the effective watermark dangerously wrong.

**Chain:**
- root: watermark fraction is mis-set, or container memory detection reports host RAM not the cgroup limit
- s1: the effective memory ceiling diverges from real available memory for the broker
- s2a: if the ceiling is too high (host-RAM detection), the OS OOM killer fires before the alarm ever does
- s2b: if the ceiling is too low (e.g. 0.2 on a busy cluster), legitimate workloads trip false alarms
- D: the watermark either fails to protect against OOM or fires prematurely, producing the observed alarm/blocking (see Symptom Recognition)

**Indicators:**
- root: [Step 5] the watermark setting is a fraction below the default (0.4 up to 3.13, 0.6 from 4.0), or an absolute value far below the memory the node really has
- s2a: [Step 5] the total in the `Memory high watermark set to ... of ... total` log line is the host's RAM, far above the container's memory limit

**Interventions:**
- **mitigation** (s1): where the limit is too low for the memory the node really has, raise it at runtime.

  ```bash
  # Step 5 shows the value in force now: note it, it is the undo
  # Bare metal or VM: a fraction; the vendor's recommended range is 0.4 to 0.7
  rabbitmqctl set_vm_memory_high_watermark <fraction>
  # Container: an absolute limit below the container's memory limit
  rabbitmqctl set_vm_memory_high_watermark absolute "<limit, e.g. 1536MB>"
  ```

  **Risk:** the watermark only decides when publishers are blocked; the node can use more than it. Every raise leaves less room before the kernel or the container runtime kills the node, so do not raise a fraction where Step 5 showed the host's RAM as the total (s2a): set an absolute limit there. Undo: the same command with the noted value. **Duration:** the alarm clears once usage is below the new limit; the setting lasts until the node stops. **Verification:** Step 1 shows no alarm; Step 5 shows the new setting.
- **remediation** (root): put the limit in `rabbitmq.conf` so it survives a restart.

  ```ini
  # Containers: an absolute limit (the vendor's advice for Kubernetes)
  vm_memory_high_watermark.absolute = <limit below the container limit, e.g. 1536MiB>
  # Or tell the node how much memory it has and keep a relative watermark:
  # total_memory_available_override_value = <container limit in bytes>
  # vm_memory_high_watermark.relative = 0.6
  ```

  The file is read when a node starts: restart the nodes one at a time. Where the RabbitMQ Cluster Operator runs the cluster it sets the memory limit itself: change the pod's memory limit there, not the file. Undo: restore the previous file and restart.

  **Verification:** after the restart, Step 5 shows the new setting and, with the override, a total equal to the container's memory limit.

### Cause D: Classic mirrored queues multiplying memory across replicas

**Statement:** On RabbitMQ before 4.0, classic queues mirrored by an `ha-mode` policy keep a copy of every message on each mirror node, multiplying the cluster's memory use compared with a single copy.

**Chain:**
- root: a policy with `ha-mode` (`all`, `exactly` or `nodes`) applies to high-volume classic queues (mirroring was removed in 4.0)
- s1: the leader replica forwards every message to each mirror
- s2: each mirror holds its own copy, so memory across the cluster grows with the number of mirrors
- D: the copies push one or more nodes over the watermark; the alarm then blocks publishers on every node (see Symptom Recognition)

**Indicators:**
- root: [Step 6] `list_policies` shows a definition with `ha-mode`, and the large queues carry that policy
- s2: [Step 2] run on each node: `queue_slave_procs` (classic queue mirrors) is among the largest categories on the nodes that hold mirrors, as `queue_procs` is on the node of the leaders

**Interventions:**
- **mitigation** (root): show which queues are mirrored and where, and hand the decision to the owner of the queues' data. This runbook gives no command that removes mirroring.

  ```bash
  rabbitmqctl list_policies
  rabbitmqctl list_queues name policy messages slave_pids synchronised_slave_pids
  ```

  Taking the `ha-*` keys out of the policy drops every mirror's copy: each queue is then on one node only, with nothing to fail over to if that node stops. Clearing the whole policy also removes its other keys (TTL, limits, dead-lettering) from the same queues. **Risk:** none from the two listings. **Duration:** until the owner decides. **Verification:** the owner has the list of mirrored queues with their sizes.
- **remediation** (root): move the workload to quorum queues, which replicate through a log written to disk. A mirrored classic queue cannot be converted: applications declare new queues with `x-queue-type=quorum`, publishers move to them, and each old queue is deleted once it is drained.

  ```bash
  # The old queue must show messages 0 and consumers 0
  rabbitmqctl list_queues name messages consumers | grep -F "<old-queue>"
  # Refuses unless the queue is empty and has no consumers
  rabbitmqctl delete_queue "<old-queue>" --if-empty --if-unused
  ```

  Deleting a queue is permanent: the queue and anything still in it are gone, which is why both guards stay on the command. The owner of the queue's data agrees before it is run; without that agreement do not run it. Nothing undoes it.

  **Verification:** Step 6 shows the new queues with `type` quorum; Step 2 `queue_slave_procs` is lower on the former mirror nodes.

### Cause E: Erlang binary memory accumulation and fragmentation

**Statement:** Memory stays above the watermark although queues are short: the runtime's binary heap (message bodies and metadata) has not been garbage collected, or the runtime holds memory it has allocated but does not use.

**Chain:**
- root: with some workloads the binary heap is collected infrequently, and allocator behaviour can leave memory allocated but unused (fragmentation)
- s1: the `binary` category stays high after the queues have drained
- s2: or `allocated_unused` is a large share of the node's memory on a long-running node
- D: the footprint stays over the watermark with little queued, so the alarm keeps publishers blocked (see Symptom Recognition)

**Indicators:**
- s1: [Step 2] `binary` is the largest category while [Step 3] shows few messages in every queue
- s2: [Step 2] `allocated_unused` is among the largest categories

**Interventions:**
- **mitigation** (s1): force a garbage collection on the node.

  ```bash
  rabbitmqctl force_gc
  ```

  **Risk:** asks every process on the node for a full collection: a short CPU spike; no message is touched. A version without the command is too old for this step; this runbook gives no `rabbitmqctl eval` snippet. **Duration:** one-off; the memory comes back if the workload that built it up continues. **Verification:** Step 2 shows `binary` lower within a minute.
- **defensive_fix** (s2): treat allocator settings as a tested change, not an incident step. RabbitMQ starts the runtime with `+MBas ageffcbf +MHas ageffcbf +MBlmbcs 512 +MHlmbcs 512 +MMmcs 30`; flags put in the environment variable `RABBITMQ_SERVER_ADDITIONAL_ERL_ARGS` override them at the next node start. The vendor gives no universal value: the right set depends on the workload and the message sizes, so compare `allocated_unused` before and after on a test node. Undo: remove the added flags and restart.

  **Verification:** over days of normal load, Step 2 shows `allocated_unused` as a smaller share and `rabbitmq_process_resident_memory_bytes` no longer climbing.

### Cause Z: Unidentified

**Statement:** Memory exceeds the watermark but no single subsystem, queue, or configuration problem accounts for the alarm after completing all diagnostic steps.

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): capture the memory breakdown for escalation; raise the watermark only as a stopgap with room left.

  ```bash
  rabbitmq-diagnostics memory_breakdown --formatter json > /tmp/rmq-mem-$(date +%s).json
  rabbitmq-diagnostics status > /tmp/rmq-status-$(date +%s).txt
  # Stopgap, bare metal or VM only: Step 5 shows the fraction in force; go one
  # step above it and not above 0.7
  rabbitmqctl set_vm_memory_high_watermark <fraction>
  ```

  Escalate to the RabbitMQ cluster's owner or the vendor's support with both files and the RabbitMQ and Erlang versions. **Risk:** a higher watermark does not lower memory use: it delays the block and leaves less room before the kernel kills the node. Do not raise it in a container whose limit the node did not detect (Step 5). Undo: the same command with the previous fraction. **Duration:** re-evaluate within 30 minutes; if usage keeps climbing, the raise has bought nothing. **Verification:** Step 1 shows no alarm after the change, and Step 2 is re-run to follow the trend.

## Prevention

- Use quorum queues for new replicated queues: they replicate through a Raft log and write all data to disk, and classic queue mirroring no longer exists from 4.0.
- Keep a relative watermark within the vendor's recommended range of 0.4 to 0.7 (the default is 0.4 up to 3.13 and 0.6 from 4.0).
- In container deployments set `vm_memory_high_watermark.absolute` below the container's memory limit (or `total_memory_available_override_value` to that limit): a node does not always detect the limit itself.
- Apply queue length limits (`max-length` or `max-length-bytes`) where losing or refusing messages beyond the limit is acceptable; with `overflow: reject-publish` publishers must use confirms, or the refused messages are discarded without notice.
- Set message TTL (`x-message-ttl`) on queues where stale messages should expire rather than accumulate.
- Alert on Prometheus metric `rabbitmq_alarms_memory_used_watermark == 1` with a 1-minute `for` duration to catch alarms before they affect SLAs.
- Alert on queue depth exceeding a threshold (e.g., 100,000 messages) with no consumers as an early warning for abandoned queues.
- Set a `basic.qos` prefetch on every consumer: with unlimited prefetch, unacknowledged messages grow in memory. The vendor's guide gives 100 through 300 as the range that usually offers optimal throughput.
- Leave `management.rates_mode` at its default `basic` (`detailed` can have a large memory footprint), or set `none` where message rates are not needed.
- Before 3.12, use lazy mode on classic queues that hold backlogs; from 3.12 the setting is ignored and classic queues keep few messages in memory.

## Sources

- [RabbitMQ Documentation — Memory Alarms](https://www.rabbitmq.com/docs/memory) — watermark configuration, memory breakdown subsystems, container detection, paging behavior. Priority 1.
- [RabbitMQ Documentation — Flow Control](https://www.rabbitmq.com/docs/flow-control) — credit-based flow control, connection states (blocking/blocked/flow), relationship to memory alarms. Priority 1.
- [RabbitMQ Documentation — Lazy Queues](https://www.rabbitmq.com/docs/lazy-queues) — lazy mode existed until 3.12 and is ignored since. Priority 1.
- [RabbitMQ Documentation — Policies](https://www.rabbitmq.com/docs/policies) — at most one policy applies to a queue; how definitions combine. Priority 1.
- [RabbitMQ Documentation — Reasoning About Memory Footprint](https://www.rabbitmq.com/docs/memory-use) — breakdown categories, `force_gc`, allocated but unused memory. Priority 1.
- [RabbitMQ Documentation — Runtime Tuning](https://www.rabbitmq.com/docs/runtime) — default allocator flags and how to override them. Priority 1.
- [RabbitMQ Documentation — Quorum Queues](https://www.rabbitmq.com/docs/quorum-queues) — Raft replication, all data written to disk. Priority 1.
- [RabbitMQ Documentation — Monitoring](https://www.rabbitmq.com/docs/monitoring) — Prometheus metrics, HTTP API endpoints for memory and alarm status. Priority 1.
- [RabbitMQ Documentation — Troubleshooting](https://www.rabbitmq.com/docs/troubleshooting) — general diagnostic tooling and memory investigation. Priority 1.
