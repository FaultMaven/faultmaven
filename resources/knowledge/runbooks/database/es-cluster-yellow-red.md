---
id: "es-cluster-yellow-red"
title: "Elasticsearch Cluster Yellow or Red Health Status"
domain: database
service: elasticsearch
symptom_class: [service_unavailable, disk_full]
severity: critical
scope: global
version: "2.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [elasticsearch, cluster-health, shards, disk-watermark, allocation]
difficulty: intermediate
---

## Symptom Recognition

- `GET _cluster/health` returns `"status": "yellow"` or `"status": "red"` with `unassigned_shards > 0`.
- Yellow status: all primary shards assigned, one or more replica shards unassigned — cluster functional but has no fault-tolerance margin.
- Red status: one or more primary shards unassigned — search results incomplete, indexing fails with `UnavailableShardsException`.
- Indexing is rejected with a `ClusterBlockException` for block 12: `TOO_MANY_REQUESTS/12/disk usage exceeded flood-stage watermark, index has read-only-allow-delete block` (7.17, 8.x; HTTP 429) or `FORBIDDEN/12/index read-only / allow delete (api)` (early 7.x; HTTP 403).
- `_cat/shards` shows rows with `state=UNASSIGNED`; `unassigned.reason` values include `NODE_LEFT`, `ALLOCATION_FAILED`, `INDEX_CREATED`.
- Application logs show `503 Service Unavailable` or `NoNodeAvailableException` from Elasticsearch client.
- Kibana displays a "Cluster Health: Red" banner.
- Monitoring shows the number of unassigned shards above zero or increasing.

## Applicability

Applies to self-managed Elasticsearch 7.x and 8.x and Elastic Cloud. Amazon OpenSearch Service is covered only in part: of the APIs used here AWS lists `_cluster/health`, `_cluster/allocation/explain` and `_cat` except `_cat/nodeattrs` (Cause E), but not `_cluster/reroute`, `_ilm` (it has ISM instead) or the `cluster.routing.allocation.*` settings, so use the diagnosis there and ask AWS Support for those changes. Steps that read files or services on a node need a self-managed cluster. Requires network access to the Elasticsearch REST API (default port 9200). With security on, `_cluster/settings` updates and `_cluster/reroute` need the `manage` cluster privilege and `_cluster/allocation/explain` needs `monitor` or `manage`; use `https` and let `curl` read the credentials from a protected file (`--netrc-file`), never from the command line. Commands use `curl`; substitute `GET`/`PUT`/`POST` in Kibana Dev Tools as needed.

## Diagnostic Steps

### Step 1: Check cluster health summary

```bash
curl -s "http://localhost:9200/_cluster/health?pretty"
```

Expected output: JSON with `status` (`green`/`yellow`/`red`), `number_of_nodes`, `active_primary_shards`, `active_shards`, `unassigned_shards`, `initializing_shards`, `relocating_shards`. Note the exact `status` value and `unassigned_shards` count.

### Step 2: List unassigned shards and reason codes

```bash
curl -s "http://localhost:9200/_cat/shards?v&h=index,shard,prirep,state,unassigned.reason&s=state"
```

Expected output: Table of shards. Rows with `state=UNASSIGNED` name the problem shards. The `prirep` column shows `p` (primary) or `r` (replica). The `unassigned.reason` column contains reason codes: `NODE_LEFT`, `ALLOCATION_FAILED`, `INDEX_CREATED`, `REPLICA_ADDED`, `REROUTE_CANCELLED`, `CLUSTER_RECOVERED`. It records the last change to the shard, not why the shard is unassigned now: Step 3 gives that.

### Step 3: Explain allocation for an unassigned shard

```bash
curl -s -X GET "http://localhost:9200/_cluster/allocation/explain?pretty" \
  -H 'Content-Type: application/json' \
  -d '{"index": "<INDEX_NAME>", "shard": <SHARD>, "primary": true}'
```

Take the index and the shard number from a Step 2 row; use `"primary": false` for a replica (`prirep` is `r`).

Expected output: JSON with `current_state`, `can_allocate`, `allocate_explanation`, and a `node_allocation_decisions` array. Each node entry has a `deciders` list; each item has `decider`, `decision` (`YES`/`NO`/`THROTTLE`) and `explanation`. The `decider` field names the blocking decider in lower case: `disk_threshold`, `same_shard`, `filter`, `awareness`, `max_retry`, `enable`, `shards_limit`, `data_tier`. `unassigned_info` holds `reason`, `details` and `failed_allocation_attempts`.

### Step 4: Check per-node disk usage

```bash
curl -s "http://localhost:9200/_cat/allocation?v&h=node,disk.used,disk.avail,disk.total,disk.percent,shards"
```

Expected output: Table with one row per node. Note `disk.percent` values. Thresholds: `>= 85%` blocks new shard allocation (low watermark), `>= 90%` triggers relocation away from node (high watermark), `>= 95%` sets indices read-only (flood stage). These are the defaults. The 8.17 documentation also caps the free space they ask for (200, 150 and 100 GB), so on large disks they apply at a higher percentage.

### Step 5: Check watermark and allocation-enable settings

```bash
curl -s "http://localhost:9200/_cluster/settings?include_defaults=true&flat_settings=true&pretty" \
  | grep -E "watermark|read_only|allocation\.enable"
```

Expected output: Lines for `cluster.routing.allocation.disk.watermark.low`, `.high`, `.flood_stage`, `cluster.routing.allocation.enable`, and the `cluster.blocks.read_only*` values. `allocation.enable` is `all` by default; `none`, `primaries` or `new_primaries` means allocation was restricted manually.

### Step 6: Check node health and resource usage

```bash
curl -s "http://localhost:9200/_cat/nodes?v&h=name,heap.percent,ram.percent,cpu,load_1m,disk.used_percent,node.role"
```

Expected output: One row per node with live resource metrics. Missing nodes indicate failure or network partition. A sustained `heap.percent` above 85 (a rule of thumb) points to memory pressure, and long GC pauses can make a node drop out. `node.role` shows `d` (data), `h`/`w`/`c`/`f`/`s` (hot, warm, cold, frozen, content data tiers), `m` (master-eligible), `-` (coordinating only).

### Step 7: Check for index read-only blocks

```bash
curl -s "http://localhost:9200/_all/_settings/index.blocks.*?flat_settings=true&pretty"
```

Expected output: only the indices that carry a block, by name. `"index.blocks.read_only_allow_delete" : "true"` is the flood-stage block (or was set by hand); `"index.blocks.read_only" : "true"` was set manually.

### Step 8: Check the per-node shard limits

```bash
curl -s "http://localhost:9200/_cluster/settings?include_defaults=true&flat_settings=true&pretty" \
  | grep "total_shards_per_node"
curl -s "http://localhost:9200/<INDEX_NAME>/_settings/index.routing.allocation.total_shards_per_node?flat_settings=true&pretty"
```

Expected output: the value of `cluster.routing.allocation.total_shards_per_node` (default `-1`, unlimited), then the index's own `index.routing.allocation.total_shards_per_node`, or an empty object when the index has none. Compare a limit above 0 with the `shards` column of Step 4 (cluster limit) or with that index's shards per node in `_cat/shards/<INDEX_NAME>?v` (index limit). `cluster.max_shards_per_node` (default 1000) is another setting: it rejects requests that create shards ("this action would add [N] shards") and leaves no existing shard unassigned.

## Causes

### Cause A: Disk watermark exceeded

**Statement:** One or more data nodes have exceeded the low (85%) or flood-stage (95%) disk watermark, preventing Elasticsearch from assigning new shards to those nodes.

**Chain:**
- root: a data node's disk usage rises to or above the low watermark (85%)
- s1: the `disk_threshold` decider denies shard placement on the over-watermark node
- s2: at the flood stage (95%) affected indices are set `read_only_allow_delete: true`, blocking writes
- s3: the block is removed automatically once disk usage falls below the high watermark (7.17, 8.x); early 7.x (7.0 documentation) needs a manual release
- D: shards stay unassigned / indices stay write-blocked → cluster yellow or red (Symptom)

**Indicators:**
- root: [Step 4] `disk.percent` >= 85 on one or more nodes
- s1: [Step 3] a `node_allocation_decisions` entry has `"decider": "disk_threshold"` with decision `NO`
- s2: [Step 7] `index.blocks.read_only_allow_delete` is `true` on one or more indices

**Interventions:**
- **remediation** (root): add disk or data nodes, or expire old indices with an ILM delete phase. **Precondition:** the first command finds no policy of that name; if it prints one, choose another name.

  ```bash
  curl -s "http://localhost:9200/_ilm/policy/<NEW_POLICY>?pretty"
  curl -X PUT "http://localhost:9200/_ilm/policy/<NEW_POLICY>?pretty" \
    -H 'Content-Type: application/json' \
    -d '{"policy": {"phases": {"delete": {"min_age": "<RETENTION>", "actions": {"delete": {}}}}}}'
  ```

  **Risk:** a PUT on an existing name replaces that policy and cannot be reverted. A new policy deletes nothing until an index names it in `index.lifecycle.name`; from then on ILM permanently removes the index at that age. The owner of the data decides the retention and which indices get it. **Verification:** re-run Step 4; all nodes below 85%.
- **mitigation** (root): find what can be removed to bring usage below the watermark; this runbook gives no command that deletes an index.

  ```bash
  curl -s "http://localhost:9200/_cat/indices?v&h=index,store.size,docs.count&s=store.size:desc" | head -20
  curl -s "http://localhost:9200/_snapshot?pretty"
  ```

  The change: delete unneeded indices by exact name (8.x rejects wildcards and `_all` by default). **Risk:** a deleted index is gone unless a snapshot holds it; the owner of the data decides which go, after checking retention and snapshots. **Duration:** space is freed almost at once. **Verification:** re-run Step 4; over-watermark nodes drop below 85%.
- **defensive_fix** (s3): clear the flood-stage block by hand only on an early 7.x release, or to restore writes at once (7.17 and 8.x remove it below the high watermark). First free the disk.

  ```bash
  curl -X PUT "http://localhost:9200/<INDEX_NAME>/_settings?pretty" \
    -H 'Content-Type: application/json' \
    -d '{"index.blocks.read_only_allow_delete": null}'
  ```

  **Verification:** re-run Step 7; the index is no longer listed.

### Cause B: Node failure or departure

**Statement:** A data node left the cluster unexpectedly, leaving its primary or replica shards with no host until Elasticsearch reallocates them to surviving nodes.

**Chain:**
- root: a data node departs the cluster unexpectedly (crash, network partition, restart)
- s1: its shards are marked `UNASSIGNED` with reason `NODE_LEFT`
- s2: reallocation waits out `index.unassigned.node_left.delayed_timeout` (default 1m), so the missing replicas are not re-created at once
- s3: if the node held the only copy of a primary, no surviving node has the data
- D: unassigned shards persist → cluster yellow (replica lost) or red (primary lost) (Symptom)

**Indicators:**
- s1: [Step 2] `unassigned.reason` = `NODE_LEFT` on multiple shards
- root: [Step 1] `number_of_nodes` lower than expected
- root: [Step 6] expected node name absent from output

**Interventions:**
- **remediation** (root): recover the node; once it rejoins, Elasticsearch allocates its shards itself (`POST _cluster/reroute` with no body skips the delay). If it is gone for good, a surviving replica is already primary; only a new replica is missing. If Step 3 shows a node may take it and it stays unassigned, assign it by hand.

  ```bash
  curl -X POST "http://localhost:9200/_cluster/reroute?pretty" \
    -H 'Content-Type: application/json' \
    -d '{"commands": [{"allocate_replica":
         {"index": "<INDEX>", "shard": <SHARD>, "node": "<SURVIVING_NODE>"}}]}'
  ```

  **Risk:** copies the shard over the network; loses nothing. **Verification:** re-run Step 1; `unassigned_shards: 0` and `status: green`.
- **mitigation** (s2): extend the delay if the node will return soon, so its replicas are not copied elsewhere.

  ```bash
  curl -X PUT "http://localhost:9200/_all/_settings?pretty" \
    -H 'Content-Type: application/json' \
    -d '{"index.unassigned.node_left.delayed_timeout": "10m"}'
  ```

  **Risk:** only the re-creation of missing replicas is delayed (survivors are promoted at once, writes continue), with fewer copies meanwhile. It is set on every index. **Duration:** until the node is back; then set it back (`null`: default 1m). **Verification:** re-run Step 1; `unassigned_shards` decreasing toward 0.
- **mitigation** (s3): if the lost node held the only in-sync copy of a primary, collect the evidence: Step 3 for that shard (`can_allocate: no_valid_shard_copy` confirms no usable copy) and the snapshot repositories.

  ```bash
  curl -s "http://localhost:9200/_snapshot?pretty"
  ```

  This runbook gives no command that forces a primary. In order: bring the node back, restore from a snapshot, re-index from the source. The last resort, the reroute command `allocate_stale_primary`, needs a node that holds a stale copy. **Risk:** it may lose data, cannot be undone, and a good copy on a node that rejoins later is deleted or overwritten. The owner of the data decides it. **Duration:** the shard stays red until then. **Verification:** re-run Step 1.

### Cause C: Insufficient nodes for replica count

**Statement:** The cluster has fewer eligible data nodes than the copies each shard needs (`number_of_replicas + 1`), so replicas stay unassigned because no two copies of a shard may share a node.

**Chain:**
- root: the cluster has fewer data nodes than `number_of_replicas + 1`
- s1: the `same_shard` decider forbids placing a replica on the node already holding its primary
- s2: replica shards stay `UNASSIGNED` since no eligible node exists
- D: unassignable replicas → permanent cluster yellow status (Symptom)

**Indicators:**
- s2: [Step 2] only replica shards (`prirep=r`) are unassigned, every primary is `STARTED`; `unassigned.reason` is often `INDEX_CREATED` or `REPLICA_ADDED` but it records the last change, not the current obstacle, so confirm with Step 3
- s1: [Step 3] a `node_allocation_decisions` entry has `"decider": "same_shard"` with decision `NO` ("a copy of this shard is already allocated to this node")
- root: [Step 6] the number of data nodes is lower than `number_of_replicas + 1`

**Interventions:**
- **remediation** (root): add a data node to the same tier; the waiting replicas are then allocated by themselves. Where the replica count is higher than wanted, or was lowered to 0 earlier, set it for each index concerned, and keep at least 1.

  ```bash
  curl -s "http://localhost:9200/_cat/indices?v&h=index,health,pri,rep"
  curl -X PUT "http://localhost:9200/<INDEX_NAME>/_settings?pretty" \
    -H 'Content-Type: application/json' \
    -d '{"index.number_of_replicas": <REPLICAS>}'
  ```

  **Risk:** a lower count drops copies and redundancy; a higher one copies shards over the network and uses disk. Note the `rep` value first; undo by setting it back. **Verification:** re-run Step 1; `unassigned_shards: 0` and `status: green`.
- **mitigation** (s2): on a development or single-node cluster only, set the replica count to 0 so no replica needs placement.

  ```bash
  curl -X PUT "http://localhost:9200/<INDEX_NAME>/_settings?pretty" \
    -H 'Content-Type: application/json' \
    -d '{"index.number_of_replicas": 0}'
  ```

  **Risk:** `number_of_replicas: 0` eliminates fault tolerance — if the node holding a shard fails, its data is lost. **Duration:** immediate; restore the previous count once another data node is added. **Verification:** re-run Step 1; `status: green` and `unassigned_shards: 0`.

### Cause D: Shard allocation manually disabled

**Statement:** `cluster.routing.allocation.enable` was set to `none` or `primaries` during maintenance and was never re-enabled, leaving new and unassigned shards stranded.

**Chain:**
- root: an operator set `cluster.routing.allocation.enable` to `none` or `primaries` (e.g. before a rolling restart) and never reverted it
- s1: the cluster refuses to place any unassigned shard while allocation is disabled
- D: unassigned shards remain stranded → cluster yellow or red (Symptom)

**Indicators:**
- root: [Step 5] `cluster.routing.allocation.enable` = `none`, `primaries` or `new_primaries`
- s1: [Step 3] a `node_allocation_decisions` entry has `"decider": "enable"` with decision `NO` and an explanation such as "no allocations are allowed due to cluster setting [cluster.routing.allocation.enable=none]" or "replica allocations are forbidden due to cluster setting [cluster.routing.allocation.enable=primaries]" (it says "index setting [index.routing.allocation.enable=...]" when the block is on the index)

**Interventions:**
- **remediation** (root): once the maintenance is finished, re-enable allocation by clearing the override (returns to default `all`). If Step 3 names an index setting, set `index.routing.allocation.enable` to `null` on that index instead.

  ```bash
  curl -X PUT "http://localhost:9200/_cluster/settings?pretty" \
    -H 'Content-Type: application/json' \
    -d '{"persistent": {"cluster.routing.allocation.enable": null}, "transient": {"cluster.routing.allocation.enable": null}}'
  ```

  **Risk:** if allocation was disabled due to an active issue, re-enabling may cause unwanted shard movement before the root cause is resolved. Undo by setting the previous value. **Verification:** re-run Step 5; `cluster.routing.allocation.enable` is `all`. Monitor `initializing_shards` via Step 1 until it returns to 0.

### Cause E: Allocation filter excludes all nodes

**Statement:** An allocation filter (`index.routing.allocation.require`, `include` or `exclude`, or its `cluster.routing.allocation.*` form) matches no available data node, so every node refuses the shard.

**Chain:**
- root: a routing filter asks for a node attribute (e.g. `zone: us-east-1a`) that no available data node carries, or excludes every node that could take the shard
- s1: the `filter` decider rejects every node when comparing the filter to node attributes
- s2: the shard cannot be placed anywhere and stays unassigned; this silently persists until corrected
- D: unassignable shards → cluster yellow or red (Symptom)

**Indicators:**
- s1: [Step 3] every node's entry has `"decider": "filter"` with decision `NO` ("node does not match index setting [...] filters [...]")
- root: [Step 3] the `filter` decider's explanation quotes the setting and its filters (`index.routing.allocation.require`, `.include`, `.exclude`, or the `cluster.routing.allocation.*` forms), and no data node has that attribute value (node attributes: `GET _cat/nodeattrs?v`)

**Interventions:**
- **remediation** (root): correct the filter that Step 3 quotes to match actual node attributes. `<ATTRIBUTE>` is its key (for example `zone`, or `_name`); use `include` or `exclude` in place of `require` if that is the filter quoted.

  ```bash
  curl -s "http://localhost:9200/_cat/nodeattrs?v"
  curl -s "http://localhost:9200/<INDEX_NAME>/_settings/index.routing.allocation.*?flat_settings=true&pretty"
  curl -X PUT "http://localhost:9200/<INDEX_NAME>/_settings?pretty" \
    -H 'Content-Type: application/json' \
    -d '{"index.routing.allocation.require.<ATTRIBUTE>": "<CORRECT_VALUE>"}'
  ```

  **Risk:** correcting a filter may relocate shards across nodes, causing recovery I/O. Note the old value; undo by setting it back. A `cluster.routing.allocation.*` filter is changed in `_cluster/settings` and acts on every index; it is often there to drain a node, so ask who set it. **Verification:** re-run Step 3; the `filter` decider no longer says `NO` on the intended nodes, and the shard starts.
- **mitigation** (s1): remove the filter to unblock allocation if the constraint is not safety-critical.

  ```bash
  curl -X PUT "http://localhost:9200/<INDEX_NAME>/_settings?pretty" \
    -H 'Content-Type: application/json' \
    -d '{"index.routing.allocation.require.<ATTRIBUTE>": null}'
  ```

  **Risk:** removing the filter may place shards on unintended nodes if it enforced data-locality (e.g. compliance zone pinning): its owner must agree first. **Duration:** immediate; restore the corrected filter as soon as a matching node exists. **Verification:** re-run Step 3; shards allocate on the next allocation cycle.

### Cause F: Allocation retry limit exhausted

**Statement:** Elasticsearch attempted to allocate a shard multiple times, exhausted its retry limit (default 5), and marked the shard permanently unallocatable until an operator resets the counter.

**Chain:**
- root: a transient failure (e.g. momentary node overload) makes the first allocation attempts fail
- s1: after 5 failed attempts the `max_retry` decider says `NO` on every node and automatic retries stop
- s2: the retry counter is not reset automatically, so the shard stays unassigned even after the original cause clears
- D: shard remains unassigned → cluster yellow or red (Symptom)

**Indicators:**
- s1: [Step 3] a `node_allocation_decisions` entry has `"decider": "max_retry"` with decision `NO` and an explanation starting "shard has exceeded the maximum number of retries [5] on failed allocation attempts"; `unassigned_info.failed_allocation_attempts` equals the limit
- root: [Step 2] `unassigned.reason` = `ALLOCATION_FAILED`, and [Step 3] `unassigned_info.details` names a failure other than corruption

**Interventions:**
- **remediation** (root): read the original failure in `unassigned_info.details` (the first command explains one unassigned shard; Step 3 a chosen one) and in the log of the node it names, correct it, then retry.

  ```bash
  curl -s "http://localhost:9200/_cluster/allocation/explain?pretty" | grep -E "details|failed_allocation_attempts"
  curl -X POST "http://localhost:9200/_cluster/reroute?retry_failed=true&pretty"
  ```

  **Risk:** it retries every shard blocked by failures, once; it loses nothing. **Verification:** re-run Step 3; no `max_retry` decider says `NO`; Step 1 shows `initializing_shards > 0` briefly then `unassigned_shards: 0`.
- **mitigation** (s2): reset the retry counter to trigger a fresh allocation attempt without first finding the root cause.

  ```bash
  curl -X POST "http://localhost:9200/_cluster/reroute?retry_failed=true&pretty"
  ```

  **Risk:** if the underlying cause is unresolved, the failure cycle repeats and exhausts retries again. **Duration:** seconds for the call; shard placement takes seconds to minutes. **Verification:** re-run Step 1; `initializing_shards > 0` then `unassigned_shards: 0`.

### Cause G: Total shards per node limit reached

**Statement:** A per-node shard limit that an operator set (`cluster.routing.allocation.total_shards_per_node`, or `index.routing.allocation.total_shards_per_node` on one index; both unlimited by default) leaves no data node with room, so shards stay unassigned.

**Chain:**
- root: an operator set a per-node shard limit that is too low for the shards to place on the data nodes there are (e.g. `1` per index, or a node was lost since)
- s1: the `shards_limit` decider says `NO` on every node that already holds that many shards
- s2: a shard whose other nodes are ruled out too has no place to go and stays `UNASSIGNED`
- D: unassigned shards persist → cluster yellow (replicas) or red (primaries) (Symptom)

**Indicators:**
- root: [Step 8] one of the two `total_shards_per_node` settings is above 0
- s1: [Step 3] a `node_allocation_decisions` entry has `"decider": "shards_limit"` with decision `NO` and "too many shards [N] allocated to this node, cluster setting [...]" or "too many shards [N] allocated to this node for index [...], index setting [...]"

**Interventions:**
- **remediation** (root): raise the limit that Step 3 quotes, or remove it with `null`. **Precondition:** whoever set it agrees, Step 4 shows disk room on the nodes, and the old value is noted.

  ```bash
  # Cluster-wide limit: acts on every index
  curl -X PUT "http://localhost:9200/_cluster/settings?pretty" \
    -H 'Content-Type: application/json' \
    -d '{"persistent": {"cluster.routing.allocation.total_shards_per_node": <NEW_LIMIT>}}'
  # Limit on one index
  curl -X PUT "http://localhost:9200/<INDEX_NAME>/_settings?pretty" \
    -H 'Content-Type: application/json' \
    -d '{"index.routing.allocation.total_shards_per_node": <NEW_LIMIT>}'
  ```

  Run only the one that applies. **Risk:** nodes then hold more shards, and several shards of a busy index can share a node, which the limit was there to prevent. No data is lost. Undo by setting the old value, which can move shards and load the cluster. **Verification:** re-run Step 8 (if the old cluster value is still shown, a transient setting overrides it: set that to `null`) and Step 1; `unassigned_shards: 0`.
- **defensive_fix** (s1): keep the limit and add a data node to the tier the index targets; the waiting shards are then allocated by themselves. This shows the tier:

  ```bash
  curl -s "http://localhost:9200/<INDEX_NAME>/_settings/index.routing.allocation.include._tier_preference?flat_settings=true&pretty"
  ```

  **Verification:** re-run Step 6 for the new node, then Step 1; `unassigned_shards: 0`.

### Cause H: Corrupt or unrecoverable shard data

**Statement:** A data node experienced an unclean shutdown or storage fault that corrupted a shard's segment files, causing every allocation attempt to fail with a shard corruption exception.

**Chain:**
- root: an unclean shutdown or storage fault corrupts a shard's segment files (checksum failure or missing segments)
- s1: Elasticsearch fails segment validation when loading the shard and marks it `ALLOCATION_FAILED`
- s2: the retries on the corrupt copy are soon used up (`max_retry` decider)
- s3: with no healthy replica, the only copies are corrupt
- D: the shard cannot be allocated from any copy → cluster red (Symptom)

**Indicators:**
- s1: [Step 3] `can_allocate` is `no_valid_shard_copy`, `allocate_explanation` says the copies are "stale or corrupt", and a node's `store.store_exception` names a corruption error (`CorruptIndexException`), which tells corrupt from stale
- s3: [Step 2] `unassigned.reason` = `ALLOCATION_FAILED` on a primary shard with no corresponding healthy replica

**Interventions:**
- **remediation** (root): restore the index from a snapshot.

  ```bash
  curl -X POST "http://localhost:9200/_snapshot/<REPO>/<SNAPSHOT>/_restore?pretty" \
    -H 'Content-Type: application/json' \
    -d '{"indices": "<INDEX_NAME>"}'
  ```

  **Risk:** the restore is refused while an open index of that name exists: it must first be closed (same number of primary shards as in the snapshot) or deleted, which discards what its healthy shards hold; the owner of the data decides. Writes after the snapshot are not restored. **Verification:** re-run Step 2; all shards of the index in `STARTED` state; cluster returns `green`.
- **defensive_fix** (s2): if a healthy replica exists, retry allocation so the shard re-syncs from the replica instead of staying stuck on the corrupt copy.

  ```bash
  curl -s "http://localhost:9200/_cat/shards?v&h=index,shard,prirep,state,node" | grep "<INDEX_NAME>"
  curl -X POST "http://localhost:9200/_cluster/reroute?retry_failed=true&pretty"
  ```

  **Verification:** re-run Step 2; shard reaches `STARTED`; recovery from a healthy replica may take minutes to hours depending on shard size.
- **mitigation** (s3): when no copy can be allocated, collect the evidence: Step 3 for that shard and the snapshot repositories.

  ```bash
  curl -s "http://localhost:9200/_snapshot?pretty"
  ```

  This runbook gives no command that allocates an empty primary. In order: recover the node that holds a copy, restore from a snapshot, re-index from the source. The last resort is the reroute command `allocate_empty_primary`. **Risk:** all data in that shard is lost, it cannot be undone, and a copy on a node that rejoins later is deleted too. Only when node recovery is no longer possible and no snapshot holds the index; the owner of the data decides it. **Duration:** the shard stays red until then. **Verification:** re-run Step 2.

### Cause Z: Unidentified allocation failure

**Statement:** Shards remain unassigned and none of the identified deciders or configuration causes account for the allocation block.

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the SME / Elastic Support.

  ```bash
  curl -s "http://localhost:9200/_cluster/allocation/explain?pretty" > /tmp/es-alloc-explain.json
  curl -s "http://localhost:9200/_cluster/state?pretty" > /tmp/es-cluster-state.json
  journalctl -u elasticsearch --since "1 hour ago" | grep -iE "error|warn|allocation|shard" \
    > /tmp/es-recent.log
  ```

  **Risk:** low — collecting diagnostics does not change cluster state. **Duration:** collect and escalate to Elastic Support (or GitHub issues for open-source deployments) with the Elasticsearch version (`GET /`). **Verification:** re-run Step 1; cluster returns `green` and `unassigned_shards: 0` after resolution with SME/Elastic Support guidance.

## Prevention

1. Implement Index Lifecycle Management (ILM): configure rollover, shrink, and delete phases to control index and shard count proactively. Target 10–50 GB per shard.

2. Alert at 75% disk usage on all data nodes — well before the 85% low watermark fires. Use `elasticsearch_exporter` for Prometheus or Elastic's built-in monitoring stack.

3. Alert immediately when `unassigned_shards > 0` persists for more than 5 minutes. This is the earliest signal of cluster degradation.

4. Size clusters for N-1 redundancy: the remaining nodes after losing one data node must not exceed 85% disk usage.

5. Use dedicated master-eligible nodes (3 nodes) in production clusters with 3+ data nodes to prevent split-brain and ensure stability during data node failures.

6. Keep `number_of_replicas` at 1 or more for all production indices. Use `number_of_replicas: 0` only for ephemeral or easily re-indexable data.

7. Configure allocation awareness (`cluster.routing.allocation.awareness.attributes`) to distribute shards across availability zones, ensuring zone-level failures produce yellow (not red) status.

8. Use data streams for time-series data — they enforce rollover, prevent unbounded shard growth, and integrate with ILM out of the box.

9. Periodically test node failure recovery in staging: stop one data node and verify the cluster returns to green within your SLA.

10. Keep `cluster.max_shards_per_node` (a limit on creating shards) at the default 1000 and reduce shard count with ILM rather than raising it. Set a `total_shards_per_node` limit (a limit on placing them) only if the nodes left after losing one can still hold every shard.

## Sources

- [Elasticsearch Reference — Fix Common Cluster Issues](https://www.elastic.co/docs/troubleshoot/elasticsearch/fix-common-cluster-issues) — priority 1; watermark thresholds, allocation decider names, reroute commands
- [Elasticsearch Reference — Troubleshooting](https://www.elastic.co/docs/troubleshoot/elasticsearch) — priority 1; overview of cluster allocation topics and index-level blocks
- [Elasticsearch Docs — Red or Yellow Cluster Status](https://www.elastic.co/docs/troubleshoot/elasticsearch/red-yellow-cluster-status) — priority 1; diagnostic API commands and resolution patterns
- [Elasticsearch API — Cluster Allocation Explain](https://www.elastic.co/docs/api/doc/elasticsearch/operation/operation-cluster-allocation-explain) — priority 1; `decider`, `can_allocate` and explanation fields
- [Elasticsearch API — Cluster Reroute](https://www.elastic.co/docs/api/doc/elasticsearch/operation/operation-cluster-reroute) — priority 1; `retry_failed`, `allocate_replica`, and what the two forced-primary commands lose
- [Elasticsearch Reference — Total Shards per Node](https://www.elastic.co/docs/reference/elasticsearch/index-settings/total-shards-per-node) — priority 1; the two per-node limits and their defaults
- [Elasticsearch Docs — Total Shards per Node Reached](https://www.elastic.co/docs/troubleshoot/elasticsearch/increase-cluster-shard-limit) — priority 1; raising the cluster limit or adding nodes
- [Elasticsearch Docs — Restore a Snapshot](https://www.elastic.co/docs/deploy-manage/tools/snapshot-and-restore/restore-snapshot) — priority 1; an existing open index cannot be restored
- [Amazon OpenSearch Service — Supported Operations](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/supported-operations.html) — priority 1; which APIs and settings the managed service accepts
