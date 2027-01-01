---
id: "es-search-latency"
title: "Elasticsearch Search Latency Spikes"
domain: database
service: elasticsearch
symptom_class: [latency, oom]
severity: high
scope: global
version: "2.0.2"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [elasticsearch, latency, gc-pressure, circuit-breaker, slow-queries, heap, thread-pool]
difficulty: intermediate
---

## Symptom Recognition

- Search API response times increase from milliseconds to seconds or time out
- Application-side query errors with HTTP `429` and message containing `circuit_breaking_exception` (a memory breaker) or `es_rejected_execution_exception` (a full search queue)
- `_cat/nodes` shows `heap.percent` above 75% on one or more data nodes
- `_cat/thread_pool/search` shows non-zero and growing `rejected` count
- GC logs contain stop-the-world old-generation pauses exceeding 200 ms
- `_nodes/stats` shows elevated `search.query_time_in_millis` growth rate
- Kibana dashboards load slowly or time out on aggregation-heavy panels
- Queries that were previously fast now slow across all indices simultaneously (systemic resource pressure)

## Applicability

Applies to self-managed Elasticsearch 7.x and 8.x clusters and Elastic Cloud. Point-in-Time search (Cause F) needs 7.10 or later. Steps that edit files on a node need a self-managed cluster. Amazon OpenSearch Service and other forks differ in places (for example the PIT API and static settings you cannot edit); check that vendor's documentation for each command. Requires access to the Elasticsearch REST API on port 9200 (or 9243 for TLS), read access to search slow log files on data nodes, and JVM/GC log access. Kibana Search Profiler (6.4+) is optional but aids profile visualization.

## Diagnostic Steps

### Step 1: Check cluster health and per-node resource utilization

```bash
curl -s "http://localhost:9200/_cluster/health?pretty"
curl -s "http://localhost:9200/_cat/nodes?v&h=name,heap.percent,ram.percent,cpu,load_1m,disk.used_percent,node.role"
```

Expected output: cluster health JSON with `status` field; node table with heap, CPU, disk, and load columns per node.

### Step 2: Check search thread pool rejections

```bash
curl -s "http://localhost:9200/_cat/thread_pool/search?v&h=node_name,active,queue,rejected,completed"
```

Expected output: one row per node; `rejected` column shows cumulative rejections since node start.

### Step 3: Check JVM heap usage and GC activity

```bash
curl -s "http://localhost:9200/_nodes/stats/jvm?pretty" | grep -E "heap_used_percent|\"young\"|\"old\"|collection_count|collection_time_in_millis"
```

Expected output: per-node `heap_used_percent`, then `collection_count` and `collection_time_in_millis` under each collector name; read the values under `old`. Both counters are cumulative, so run the step twice and compare.

### Step 4: Check circuit breaker status

```bash
curl -s "http://localhost:9200/_nodes/stats/breaker?pretty"
```

Expected output: per-node breaker objects each with `limit_size`, `estimated_size`, and `tripped` counter for `request`, `fielddata`, `in_flight_requests`, and `parent` breakers.

### Step 5: Enable and review the search slow log

```bash
curl -X PUT "http://localhost:9200/<INDEX_NAME>/_settings?pretty" \
  -H 'Content-Type: application/json' -d '{
    "index.search.slowlog.threshold.query.warn": "5s",
    "index.search.slowlog.threshold.query.info": "2s",
    "index.search.slowlog.threshold.fetch.warn": "1s",
    "index.search.slowlog.threshold.fetch.info": "500ms"
  }'
tail -50 /var/log/elasticsearch/<CLUSTER_NAME>_index_search_slowlog.json
```

Expected output: JSON log entries with `elasticsearch.slowlog.took_millis` and `elasticsearch.slowlog.source` (the query body); 7.x names them `took_millis` and `source`. The PUT changes the index's settings: set each threshold back to `-1` to disable slow logging afterwards.

### Step 6: Profile a specific slow query

```bash
curl -s -X GET "http://localhost:9200/<INDEX_NAME>/_search?pretty" \
  -H 'Content-Type: application/json' -d '{
    "profile": true,
    "query": { "match": { "<FIELD>": "<VALUE>" } }
  }'
```

Expected output: a `profile` block per shard with `time_in_nanos` and `breakdown` for each query component (`create_weight`, `build_scorer`, `next_doc`, `score`, `advance`, `match`).

### Step 7: Check field data memory usage

```bash
curl -s "http://localhost:9200/_nodes/stats/indices/fielddata?pretty" | grep -E "memory_size|evictions"
curl -s "http://localhost:9200/_cat/fielddata?v&format=json" | head -30
```

Expected output: per-node field data heap consumption broken down by field name; `evictions` counter shows cache pressure.

### Step 8: Check segment counts on top indices

```bash
curl -s "http://localhost:9200/_cat/indices?v&h=index,pri,rep,docs.count,store.size,segments.count&s=segments.count:desc" | head -20
```

Expected output: index table sorted by segment count descending. `segments.count` covers all primaries and replicas of the index: divide it by `pri * (1 + rep)` for segments per shard.

## Causes

### Cause A: Expensive query pattern

**Statement:** A query using leading wildcards, regex, unbounded terms aggregations, or Painless scripts forces full index scans, consuming disproportionate CPU and heap on every execution.

**Chain:**
- root: A query uses a leading wildcard, regex, unbounded `terms` aggregation, or Painless script.
- s1: The query rewrites into a union of every matching term, scaling with index cardinality rather than result-set size.
- s2: Each scatter-gather execution amplifies CPU and heap consumption across all shards touched.
- D: Search response times rise to seconds or time out (points at Symptom Recognition).

**Indicators:**
- root: [Step 5] slow log entries repeat the same query `source` pattern across multiple shards
- s2: [Step 6] `build_scorer` or `next_doc` `time_in_nanos` dominates the profile breakdown for the slow query

**Interventions:**
- **remediation** (root): Lower the cluster-wide `search.max_buckets` limit (default 65,536 in current versions) to 10 000 so any aggregation returning more buckets fails with an error instead of consuming heap. It limits aggregations only: wildcard, regex and script queries need the rewrite below. **Risk:** this also fails existing dashboards and reports that legitimately return between 10 000 and 65,536 buckets: check for them first. Dynamic; no restart required. Rollback: set `search.max_buckets` to `null` to restore the default.

  ```bash
  curl -X PUT "http://localhost:9200/_cluster/settings?pretty" \
    -H 'Content-Type: application/json' -d '{
      "persistent": {
        "search.max_buckets": 10000
      }
    }'
  ```

  **Verification:** Run `curl -s "http://localhost:9200/_nodes/stats/indices/search?pretty" | grep query_time` before and after; confirm `query_time_in_millis` grows more slowly once the limit is in place.
- **defensive_fix** (s1): Rewrite the leading-wildcard query as a `match` on an analyzed field and cap `terms` aggregation cardinality. Test in staging first — query changes may alter result relevance. Effective immediately once the new query is deployed.

  ```bash
  # Replace leading-wildcard with match on an analyzed field
  curl -s -X GET "http://localhost:9200/<INDEX>/_search?pretty" \
    -H 'Content-Type: application/json' -d '{
      "query": { "match": { "message": "error" } }
    }'
  # Cap terms aggregation cardinality
  curl -s -X GET "http://localhost:9200/<INDEX>/_search?pretty" \
    -H 'Content-Type: application/json' -d '{
      "size": 0,
      "aggs": { "top_terms": { "terms": { "field": "status.keyword", "size": 100 } } }
    }'
  ```

  **Verification:** Re-run Step 6; confirm `build_scorer`/`next_doc` no longer dominate the profile breakdown.

---

### Cause B: JVM heap pressure and GC pauses

**Statement:** Sustained JVM heap utilization above 75% triggers frequent stop-the-world old-generation garbage collection pauses that directly add to query response time.

**Chain:**
- root: JVM heap utilization is sustained above 75% on a data node.
- s1: Segment metadata, field data caches, query results, and request buffers fill the old generation.
- s2: The G1GC collector stops all JVM threads for tens to hundreds of milliseconds to reclaim space; above 85–90% it thrashes continuously without freeing enough memory.
- s3: Queries in flight during a pause accumulate wall-clock latency equal to the GC pause duration.
- D: Search response times rise to seconds or time out (points at Symptom Recognition).

**Indicators:**
- root: [Step 3] `heap_used_percent` above 75 on any data node
- s2: [Step 3] old-generation `collection_count` and `collection_time_in_millis` rising rapidly between two runs (more than 5 collections per minute as a rule of thumb)

**Interventions:**
- **remediation** (root): Add data nodes (or memory) so that each node carries fewer shards and less search load. Rollback: decommission the added nodes after moving their shards off (the shrink API reduces an index's primary shards; it does not remove nodes).

  ```bash
  curl -s "http://localhost:9200/_cat/allocation?v&h=node,shards,disk.percent"
  ```

  **Verification:** `curl -s "http://localhost:9200/_nodes/stats/jvm?pretty" | grep heap_used_percent` — confirm all nodes below 75% and sustained over 30 minutes of peak traffic.
- **mitigation** (root): Raise the JVM heap by setting `-Xms`/`-Xmx` to the same value in a file under `jvm.options.d/`, then rolling-restart one node at a time. **Precondition:** cluster health is `green` and every index has at least one replica; an index without one is unavailable while its node restarts.

  ```bash
  # Create /etc/elasticsearch/jvm.options.d/heap.options (do not edit the root
  # jvm.options) with both set to the same value:
  # -Xms16g
  # -Xmx16g
  # One node at a time. Before: set cluster.routing.allocation.enable to "primaries".
  sudo systemctl restart elasticsearch
  # After it rejoins: set it back to null, then wait for green.
  ```

  **Risk:** Each restart removes that node's capacity while it is down. Stay below the compressed ordinary object pointers (oops) threshold: it varies, 26 GB is safe on most systems and it can be as large as 30 GB on some. Never exceed 50% of the node's total memory. Undo by removing the file and restarting. **Duration:** Takes effect after node restart; complete the rolling restart before declaring resolved. **Verification:** re-run Step 3; confirm `heap_used_percent` drops below 75 on the restarted nodes.

---

### Cause C: Circuit breaker tripped

**Statement:** A circuit breaker (`request`, `fielddata`, or `parent`) has tripped, rejecting memory-intensive operations to prevent OOM, causing `429` errors and apparent latency.

**Chain:**
- root: A large aggregation or field data load exceeds a breaker limit (request 60%, fielddata 40%, or parent 95% of heap).
- s1: Elasticsearch rejects the offending operation with `CircuitBreakingException` to prevent OOM.
- s2: Applications without proper retry/backoff logic surface the rejection as high-latency or timeout errors.
- D: Application sees HTTP `429` with `circuit_breaking_exception` and apparent latency (points at Symptom Recognition).

**Indicators:**
- root: [Step 4] `tripped` counter is non-zero and rising between two runs on any breaker for any node (it counts from node start)
- s2: [Symptom] HTTP 429 responses with body containing `circuit_breaking_exception`

**Interventions:**
- **remediation** (root): Convert text fields used in aggregations to `keyword` to eliminate field data loading. Mapping changes do not backfill existing documents (populate them with an update by query or a reindex); new documents benefit immediately. Point the aggregations at `<FIELD>.keyword`. Rollback: reindex to original mapping if the keyword sub-field is not desired.

  ```bash
  curl -X PUT "http://localhost:9200/<INDEX>/_mapping?pretty" \
    -H 'Content-Type: application/json' -d '{
      "properties": {
        "<FIELD>": {
          "type": "text",
          "fields": { "keyword": { "type": "keyword" } }
        }
      }
    }'
  ```

  **Verification:** `curl -s "http://localhost:9200/_nodes/stats/breaker?pretty" | grep tripped` — confirm `tripped` counters stop increasing and the 429 error rate drops to zero.
- **mitigation** (s1): Temporarily lower the request breaker to fail expensive queries fast, and clear the field data cache if the fielddata breaker tripped.

  ```bash
  # Temporarily lower request breaker to fail fast expensive queries
  # (undo: send the same request with null instead of "40%")
  curl -X PUT "http://localhost:9200/_cluster/settings?pretty" \
    -H 'Content-Type: application/json' -d '{
      "persistent": {
        "indices.breaker.request.limit": "40%"
      }
    }'
  # Clear field data cache if fielddata breaker tripped
  curl -X POST "http://localhost:9200/_cache/clear?fielddata=true&pretty"
  ```

  **Risk:** Lowering the request breaker limit rejects more queries with 429 but protects the rest from OOM; the application must handle `CircuitBreakingException` gracefully with backoff. Clearing the fielddata cache may disrupt in-flight searches that use fielddata, and the cache reloads while queries still need it. **Duration:** Immediate. The setting is persistent and survives restarts, so reset it to `null` when done (Elastic no longer recommends transient settings, which can clear unexpectedly). **Verification:** re-run Step 4; confirm the offending breaker stops tripping.

---

### Cause D: Search thread pool saturation

**Statement:** The search thread pool is exhausted, causing incoming queries to queue and eventually be rejected, producing rising latency and 429 errors.

**Chain:**
- root: Indices with excessive shards (or high concurrency) consume search thread slots faster than they free (default `int((allocated processors * 3) / 2) + 1` threads; queue 1000 in 7.x and 8.x, 1000 × pool size from 9.0).
- s1: Each request touching N shards consumes N search threads on the data nodes holding those shards (one per shard), and the queues fill.
- s2: Elasticsearch rejects new search requests once the queue is full.
- D: Rising latency and HTTP `429` errors whose body carries `es_rejected_execution_exception` (not `circuit_breaking_exception`) as requests are rejected (points at Symptom Recognition).

**Indicators:**
- root: [Step 2] `rejected` column non-zero and increasing across polling intervals
- s1: [Step 2] `queue` column consistently above 500 during peak traffic

**Interventions:**
- **remediation** (root): Reduce the shards each search touches by shrinking over-sharded indices. **Precondition:** the index takes no writes, its health is `green`, and one node has free disk for a second copy of it.

  ```bash
  # Block writes, gather a copy of every shard on one node, wait for relocation
  curl -X PUT "http://localhost:9200/<INDEX>/_settings?pretty" -H 'Content-Type: application/json' \
    -d '{"index.blocks.write": true, "index.routing.allocation.require._name": "<NODE>"}'
  curl -X POST "http://localhost:9200/<INDEX>/_shrink/<SHRUNK_INDEX>?pretty" -H 'Content-Type: application/json' \
    -d '{"settings": {"index.number_of_shards": 1, "index.blocks.write": null,
         "index.routing.allocation.require._name": null}}'
  ```

  **Risk:** writes to the source index fail from the first command on (undo: set both settings to `null`), and relocation loads the cluster. Point searches at the new index; keep the source until it is verified.

  **Verification:** `curl -s "http://localhost:9200/_cat/thread_pool/search?v&h=node_name,active,queue,rejected"` — confirm `rejected` stops increasing and `queue` stays below 200 during peak.
- **mitigation** (s1): Increase the search queue size to buy time. The setting is static (not settable through the cluster settings API). **Precondition:** health is `green` and every index has a replica.

  ```bash
  # In /etc/elasticsearch/elasticsearch.yml on each data node:
  #   thread_pool.search.queue_size: 2000
  # (7.x: check max_queue_size too). One node at a time, green health between:
  sudo systemctl restart elasticsearch
  ```

  **Risk:** Each restart removes that node's search capacity on an already saturated cluster. A larger queue makes clients wait longer before failing. **Duration:** Takes effect on each node after its restart; undo by removing the line and restarting. **Verification:** re-run Step 2; confirm `rejected` stops increasing.

---

### Cause E: Excessive segment count

**Statement:** An index accumulates hundreds of segments per shard due to insufficient background merging, forcing queries to union results across all segments and increasing per-query overhead.

**Chain:**
- root: High write throughput outpaces background merge policy, so an index accumulates hundreds of small Lucene segments per shard (never force-merged once read-only).
- s1: Each query must open and search every segment independently, then merge results.
- s2: Segment metadata kept in heap grows with segment count, amplifying per-query overhead.
- D: Per-query overhead rises and search latency increases (points at Symptom Recognition).

**Indicators:**
- root: [Step 8] `segments.count` divided by the number of shard copies is high (above 200 per shard as a rule of thumb) on indices that are no longer receiving writes
- root: [Step 8] read-only time-based indices (e.g., Logstash `logstash-YYYY.MM.DD`) with high segment counts

**Interventions:**
- **remediation** (root): Force-merge the read-only index (open, and no longer receiving writes) to 1 segment, off-peak only. **Precondition:** no writes reach the index, and its nodes have free disk of up to three times the shard size.

  ```bash
  # Blocks until done; if the connection drops, the merge goes on in the background
  curl -X POST "http://localhost:9200/<INDEX_NAME>/_forcemerge?max_num_segments=1&pretty"
  ```

  **Risk:** resource-intensive, cannot be cancelled once started and is not reversible. On an index still receiving writes it can produce segments over 5 GB that regular merges no longer pick up. **Verification:** `curl -s "http://localhost:9200/_cat/indices/<INDEX_NAME>?v&h=index,pri,rep,segments.count"` — confirm `segments.count` is close to the number of shard copies, `pri * (1 + rep)`.
- **defensive_fix** (root): Increase the refresh interval during active indexing to reduce the segment creation rate on actively indexed indices. New documents become searchable only after a refresh, so search results lag by up to the interval. Rollback: set `index.refresh_interval` to `null` to restore the default.

  ```bash
  # Increase refresh interval during active indexing to reduce segment creation rate
  curl -X PUT "http://localhost:9200/<INDEX_NAME>/_settings?pretty" \
    -H 'Content-Type: application/json' -d '{
      "index.refresh_interval": "30s"
    }'
  ```

  **Verification:** Re-run Step 8; confirm new segment accumulation slows on the actively indexed index.

---

### Cause F: Deep pagination via from+size

**Statement:** Queries using `from` + `size` exceeding 10 000 force Elasticsearch to load and discard large result windows from every shard, causing memory pressure and latency proportional to the pagination depth.

**Chain:**
- root: A query uses `from` + `size` exceeding 10 000 (with `index.max_result_window` raised above the default).
- s1: Each shard must retrieve and sort all `from + size` documents before the coordinating node selects the final page (e.g. `from=9000, size=100` sends 9 100 hits per shard).
- s2: With many shards this allocates gigabytes of heap per query and can trip the request circuit breaker.
- D: Memory pressure and latency proportional to pagination depth (points at Symptom Recognition).

**Indicators:**
- root: [Step 5] slow log entries showing `from` values above 5 000 in the query `source`
- s2: [Step 4] `request` breaker `estimated_size` spikes correlated with pagination-heavy traffic

**Interventions:**
- **remediation** (root): Migrate to `search_after` with a Point-in-Time (PIT) for stateless cursor pagination instead of `from`+`size`.

  ```bash
  # Step 1: Open a PIT
  curl -X POST "http://localhost:9200/<INDEX_NAME>/_pit?keep_alive=1m&pretty"
  # Step 2: Use search_after with sort and pit.id from Step 1
  curl -s -X GET "http://localhost:9200/_search?pretty" \
    -H 'Content-Type: application/json' -d '{
      "size": 100,
      "query": { "match_all": {} },
      "sort": [{ "@timestamp": "desc" }, { "_shard_doc": "desc" }],
      "pit": { "id": "<PIT_ID>", "keep_alive": "1m" }
    }'
  ```

  **Verification:** Confirm no slow log entries contain `"from"` values above 1 000 and that request circuit breaker `estimated_size` stops spiking during pagination-heavy traffic windows.
- **mitigation** (root): Bring `index.max_result_window` back to its default of 10 000, so that deeper requests are rejected, as an interim measure pending the application-side change. It changes something only where the limit was raised.

  ```bash
  curl -X PUT "http://localhost:9200/<INDEX_NAME>/_settings?pretty" \
    -H 'Content-Type: application/json' -d '{
      "index.max_result_window": 10000
    }'
  ```

  **Risk:** Clients that page past the limit get an error until the application changes. Note the current value first; undo by setting it back. **Duration:** Immediate; blocks new deep-pagination requests. **Verification:** re-run Step 4; confirm `request` breaker `estimated_size` stops spiking during pagination-heavy windows.

---

### Cause Z: Unidentified

**Statement:** Search latency is elevated but the diagnostic steps do not clearly point to a single known cause.

**Chain:**
- root: No single threshold or pattern from Causes A–F matched after all diagnostic steps.
- s1: Latency arises from a combination of moderate stressors, a transient cluster event (network partition, shard relocation storm), or an application-side issue upstream of Elasticsearch.
- D: Search latency is elevated with no clear single indicator (points at Symptom Recognition).

**Indicators:**
- root: [Default] All Steps 1–8 completed and no single threshold or pattern from Causes A–F matched

**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot for escalation, then escalate to Elasticsearch support or a platform engineer with the snapshot files and GC log excerpts.

  ```bash
  curl -s "http://localhost:9200/_cluster/stats?pretty" > /tmp/es-cluster-stats.json
  curl -s "http://localhost:9200/_nodes/stats?pretty" > /tmp/es-nodes-stats.json
  curl -s "http://localhost:9200/_tasks?detailed=true&actions=*search*&pretty" > /tmp/es-search-tasks.json
  ```

  **Risk:** Escalation path; no cluster changes are made until the cause is identified. **Duration:** Safe indefinitely; no cluster changes made. **Verification:** Latency returns to baseline within SLA after the escalation team applies a targeted fix and a 24-hour monitoring period elapses.

## Prevention

1. **Profile queries before production.** Use the Profile API and slow log in staging. Set `index.search.slowlog.threshold.query.warn: 5s` via index templates so all new indices capture slow queries automatically.

2. **Size JVM heap correctly.** Allocate no more than 50% of the node's total memory to heap, and stay below the compressed oops threshold (26 GB is safe on most systems; up to 30 GB on some). Set `-Xms` and `-Xmx` to the same value in a file under `jvm.options.d/` to prevent heap resizing pauses.

3. **Monitor GC pauses.** Alert when old-generation GC pause time exceeds 200 ms or `heap_used_percent` is sustained above 75%. Use `elasticsearch_exporter` with Prometheus for continuous GC metrics.

4. **Use keyword fields for aggregations and sorting.** Never aggregate or sort on `text` fields. Map aggregation targets as `keyword` with `doc_values` enabled (the default). Set `indices.fielddata.cache.size: 20%` to cap field data heap consumption.

5. **Keep shard count down.** Aim for shards between 10GB and 50GB; a small set of large shards usually uses fewer resources than many small ones, and each shard searched takes one search thread. Use Index Lifecycle Management (ILM) to roll over, shrink, and force-merge time-series indices automatically.

6. **Alert on circuit breaker trips.** Any `tripped > 0` is an early warning of imminent OOM and correlates directly with latency spikes. Alert immediately and investigate before the breaker trips repeatedly.

7. **Use search_after for pagination.** Prohibit `from + size` above 1 000 in application code. Migrate user-facing pagination to `search_after` with PIT. Use the Scroll API only for batch reindex operations, not real-time access.

8. **Force-merge time-series indices that no longer receive writes.** Apply a force-merge to `max_num_segments=1` as the final ILM step before moving an index to the cold tier. This permanently eliminates per-query segment union overhead for historical data.

9. **Consider dedicated coordinating nodes for heavy aggregations.** Coordinating-only nodes (no `data`, `master`, or `ingest` roles) take over combining the per-shard results. The shard-level search work, and its thread pool, stays on the data nodes.

## Sources

- [Elasticsearch Reference — Fix Common Cluster Issues](https://www.elastic.co/docs/troubleshoot/elasticsearch/fix-common-cluster-issues) — Priority 1; circuit breaker overview and cluster health triage
- [Elasticsearch Reference — Circuit Breaker Settings](https://www.elastic.co/docs/reference/elasticsearch/configuration-reference/circuit-breaker-settings) — Priority 1; all breaker types, default limits (parent 95%, request 60%, fielddata 40%), and configuration API
- [Elasticsearch Reference — Thread Pool Settings](https://www.elastic.co/docs/reference/elasticsearch/configuration-reference/thread-pool-settings) — Priority 1; search pool size and queue defaults, and that thread pool settings are static
- [Elasticsearch Reference — Rejected Requests](https://www.elastic.co/docs/troubleshoot/elasticsearch/rejected-requests) — Priority 1; `es_rejected_execution_exception` and HTTP 429
- [Elasticsearch Reference — JVM Settings](https://www.elastic.co/docs/reference/elasticsearch/jvm-settings) — Priority 1; `jvm.options.d`, the 50% rule, the compressed oops threshold
- [Elasticsearch API — Force Merge](https://www.elastic.co/docs/api/doc/elasticsearch/operation/operation-indices-forcemerge) — Priority 1; read-only indices only, blocking, disk space, not cancelable
- [Elasticsearch API — Shrink](https://www.elastic.co/docs/api/doc/elasticsearch/operation/operation-indices-shrink) — Priority 1; prerequisites and settings cleared on the target
- [Elasticsearch Reference — Size Your Shards](https://www.elastic.co/docs/deploy-manage/production-guidance/optimize-performance/size-shards) — Priority 1; one thread per shard searched, shard size guidance
- [Elastic — Rolling Restart](https://www.elastic.co/docs/deploy-manage/maintenance/start-stop-services/full-cluster-restart-rolling-restart-procedures) — Priority 1; disabling and re-enabling replica allocation around a node restart
- [Elasticsearch Reference — Search Slow Log](https://www.elastic.co/docs/reference/elasticsearch/index-settings/slow-log) — Priority 1; threshold configuration for query and fetch phases, log format
- [Elasticsearch Reference — Profile API](https://www.elastic.co/docs/reference/elasticsearch/rest-apis/search-profile) — Priority 1; query timing breakdown phases (create_weight, build_scorer, next_doc, score), aggregation profiling
- [Elasticsearch Reference — Paginate Search Results](https://www.elastic.co/docs/reference/elasticsearch/rest-apis/paginate-search-results) — Priority 1; from+size 10 000 limit, search_after cursor, Point-in-Time API
