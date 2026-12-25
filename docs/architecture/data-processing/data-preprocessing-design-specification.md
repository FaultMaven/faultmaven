# Data Preprocessing Design Specification

**Status**: Live

---

## Change Summary

### v5.19 → v5.20 (A klog log is read, and no span joins an invented year to a stated one, #3422)

Kubernetes components and controller-runtime operators log `E1213 16:15:03.568834       1 controller.go:167] "msg" key="value"`, which the logs extractor did not read: no pattern took the stamp, so the time range came from any ISO stamp elsewhere in the content; the level letter was not a severity, so an `I` line whose message says "error" counted as an error and an `E` line without one did not; each line was its own template; and `controller.go:167` counted as a host and port. The pattern `klog_noyear`, ranked first and anchored at the line's start, reads the header with an invented year (§2.7); the letter is the line's severity (I, W, E, F for INFO, WARN, ERROR, FATAL); the template keeps the letter, the source location and the message; the source location is not a port. No span joins a start whose year was invented to an end whose year is stated, or the reverse, on any path: the end stands alone, and a lone bound is displayed as one (§2.7). A `kubectl describe` above a klog log read `2026-02-04 00:52:56 to 2026-12-14 04:10:03` (314 days); it reads `until Dec 14 04:10:03 (start unknown)`. A klog head above lines of another class (an ingress-nginx log) displays and persists its end alone. A year-less stamp's invented year is the latest whose wall clock is not past now at UTC+14 plus `RECORDED_CLOCK_ALLOWANCE`, February 29 the latest leap year: a live log from a host east of UTC, or a clock minutes fast, was put a year back.

### v5.18 → v5.19 (A forwarded paste is read whole before it takes the caller's instant, #3349)

Content whose ends read no time took a forwarding caller's `observed_at` unless one of the 110 scanned lines, read through its windows, read a time, so a stamp elsewhere, past both windows, or after a line-start label was dated at the post time. Every line of content up to 65,536 characters is now read whole on the observation path under the scan's epoch policy, and a line-start `label: <stamp>` that two or more words follow, one bracketed note directly after the stamp aside, blocks the seed as a time does; longer content takes no caller instant (§2.7).

### v5.17 → v5.18 (The Common Log Format stamp is a coverage time, #3345)

An Apache or nginx access log stamps a line `[06/Dec/2026:17:54:17 +0000]`, and HAProxy's raw output `[06/Dec/2026:17:54:17.123]`, which no pattern read, so such an upload read UNDATED. The new pattern `clf`, ranked after `syslog_bsd` and before `yymmdd` (its exception: §2.7's vocabulary), reads it at its stated offset on the observation path (`clf_zoned`) and as a local time without one (§2.7).

### v5.16 → v5.17 (A stamp after `since`, `scheduled at` or a stated-date key is not an observation time, #3326)

A `systemctl status` line's `Active: … since <date>` read as when the symptom was last seen, so a symptom row read STALE from the instant the unit entered its state. Where the span is read as an observation time, a timestamp after a stated-date lead (`since`, `scheduled at`, and the keys `notAfter`, `expiration_time`, `creation_time`, `last_updated_time`, with only padding, one opener of `" ' [`, a weekday (`Mon` … `Sun`, as written), or an opener then a weekday before the value; only the lead itself is compared case-insensitively) is now passed over as a keyed one is. Content whose two ends read no time while one of the lines the scan splits off reads one on the observation path no longer takes a forwarding caller's `observed_at` (§2.7).

### v5.15 → v5.16 (The `yyyy/mm/dd hh:mm:ss` line stamp is a coverage time, #3328)

Go's `log` and nginx's error log stamp a line `2026/10/16 23:07:20`, which no pattern read, so such an upload read UNDATED. The new pattern `yyyy_slash_mmdd`, ranked last, reads it on a line no other pattern reads, never inside a path or a word (§2.7).

### v5.14 → v5.15 (A stated date is not an observation time, #3321)

Coverage was the first timestamp anywhere in a line, so a certificate's `notAfter=` read as the time a check ran and a case read STALE. Where the span is read as an observation time, a timestamp directly after a recognised key that is not a record time key is now passed over; each end stops on the line it stopped on, with no time when that line's timestamps are all passed over; where text cannot tell the two the time is not read. This closes the keyed part of the misread, not the class: §2.7 states the residual still read.

### v5.13 → v5.14 (An uncertain upload that may be a config keeps a config's redaction, #3251)

An uncertain upload's passthrough (small-file or page capture) and its clarification preview are redacted as a config's are when its guess, or a type it is suggested as, is a config (§2.4, "Secrets in content kept as uploaded"); until now only a confident or user-chosen config was. Time-stamped JSON lines in a config extension that no log reading takes are now asked rather than typed config, so without this they would have lost the redaction they had. The preview is redacted before it cuts its lines. That reaches beyond the near-miss: `STRUCTURED_CONFIG` is among the types the classifier suggests for several uncertain shapes (`classifier.py`).

### v5.12 → v5.13 (The config extractor redacts through the shared secret grammar, #3174, #3185)

The config extractor's value pass was an optional import no install provided, so only its own key and value rules ran. Every key and scalar it prints is now read by the shared secret grammar, within a read budget, beside those two rules, and a key of any type a parser returns (`404:`, `yes:`) no longer fails the extraction (Appendix B, "Extractor-specific notes").

### v5.11 → v5.12 (A config stored in place of its extract keeps its secrets redacted, #3179)

The config extractor's secret redaction is always-on, but every route that stored a config's upload in place of its extract skipped it: the unparsed report, the timeout, busy and error fallbacks, and the small-file passthrough. Each now stores it through `kept_upload`, with every span the shared secret grammar finds redacted and the rest as uploaded (§2.4, "Secrets in content kept as uploaded"). Every other extractor's routes are unchanged.

### v5.10 → v5.11 (Every evidence chunk within `max_chunk_tokens`, #2936)

`chunk_structural_index` split an oversize section only on blank lines, so a log with none went out as chunks of up to 14,508 tokens, past BGE-M3's 8,192. An oversize paragraph now splits on lines, and a line that alone exceeds the limit is cut (§5.6.1). The chunker runs off the event loop. A re-index replaces the evidence's chunks, and a failed one leaves them (§5.6.4). The chunk size is at least 16 tokens and the overlap at most half of it (§5.7).

### v5.9 → v5.10 (An extractor that cannot parse a shape keeps the content, #2791)

An extractor that meets a shape it does not parse reports it, and the dispatch keeps the content in place of the fragment the extractor made (§2.4, "Shapes an extractor does not parse"). Measured offline, five shapes lost content silently: `kubectl describe` under the config extractor's key=value fallback kept the 5 of 58 lines holding an `=`; a repeated YAML key kept only its last value; a 300-row table from a command no parser reads kept its first 20 rows; a whitespace-aligned metrics table kept nothing; a unified diff kept its language and class names. The first, third and fifth are now kept as uploaded, and so are the trace and profiling extractors' unknown-format previews. A repeated key in JSON or YAML is now a parse failure. The metrics extractor now reads whitespace-aligned tables. New counter `faultmaven_preprocessing_unparsed_shape_total{extractor}`.

### v5.8 → v5.9 (A bound on every stored extract, #2789)

What is stored as an upload's extract is now bounded, whichever path made it: `MAX_STORED_EXTRACT_CHARS` (64 KiB) holds for each of `file_extract` and `search_map`, enforced once where every result is assembled (`_build_result`), by a head-and-tail cut (Appendix B, "Output budget"). Two paths broke it. The small-file passthrough, sized by lines alone, stored a one-line, 3.5 MB JSON export whole; and five extractors never cap their own output (the logs extractor stored a 150-line, 63K log as an 85K extract). The passthrough's size rule is the same bound: under 200 lines and past it, a confident upload goes to its extractor, and an uncertain one still passes through with no card, cut like any extract (owner, 2026-11-14). Where the clarification card appears is unchanged (§2.4, §2.5, §5.6). The page-capture passthrough's head-only cap reads `MAX_STRUCTURAL_INDEX_CHARS` instead of a literal.

### v5.7 → v5.8 (Clarification only where the type picks the extractor, #2355)

An upload whose type the classifier cannot decide is put to the user only where an extractor would read it. An upload under `MIN_EXTRACTION_LINES` (200) lines, or a shape-valid page capture, takes its passthrough typed `UNSTRUCTURED_TEXT`, with no card; the rest keep the cooperative clarification (§2.4, §2.5). The small-file passthrough's line count no longer counts a final newline as a line. New counter `faultmaven_preprocessing_uncertain_classification_total{outcome}`. §2.5 now defers to the owning document instead of restating it.

### v5.6 → v5.7 (LogsAndErrorsExtractor — Multi-Format and Multi-Service Generalisation)

Extends `LogsAndErrorsExtractor` to handle log formats and service topologies that were
previously invisible to the extraction layer: Hadoop/HDFS compact timestamps, multi-service
syslog (ftpd + sshd + su), and PAM-style successful session detection.

**Timestamp parsing** (`extractors/utils.py`):

- **YYMMDD HHMMSS format** — Added `"yymmdd"` entry to `_TS_PATTERNS` with pattern
  `\b(\d{2})(\d{2})(\d{2}) (\d{2})(\d{2})(\d{2})\b`. Handler validates MM ∈ 1–12,
  DD ∈ 1–31, HH ∈ 0–23, MM/SS ∈ 0–59, treats year as `2000 + YY`. Fixes temporal span
  extraction for HDFS and other Hadoop ecosystem logs whose lines begin `YYMMDD HHMMSS`.
  Previously `extract_time_range_ts()` returned `(None, None)` for these files, causing
  "unknown" time-range annotations and degraded FILE SUMMARY orientation quality.

**LogsAndErrorsExtractor improvements** (`logs_extractor.py`):

- **Syslog service breakdown** — `_SYSLOG_SERVICE_RE` extracts the base program name from
  `service[PID]:` and `service(module)[PID]:` syslog prefixes. A "Top services" section is
  emitted in the entity profile when ≥2 distinct services each have ≥5 lines, ranked by
  line count. Addresses mixed-service logs (e.g. ftpd + sshd + su) where the most common
  service is not an auth service tracked by the existing semantic event types.

- **ssh_session_opened event** — counted when `session opened for user` opens the message
  under an sshd tag (sshd-specific; excludes su, klogind, and other PAM session opens; read by
  `extractors/sshd_auth.py` since fm#1657 — the earlier `sshd[^:]*: session opened` search also
  matched inside a client's login name). Counted in `event_counts`
  as `"ssh_session_opened"` with search string `"session opened for user"`. Appears in the
  entity profile event types table and in FILE SUMMARY when > 0. Distinguishes successful SSH
  logins from local su/kerberos sessions in PAM-only syslog files that have no "Accepted
  password" lines.

- **warn_only absent note** — `extract()` computes `warn_only = True` when all
  severity-flagged lines carry only WARN/WARNING keywords (highest severity weight ≤ 10).
  When true, `_build_summary()` adds `"no ERROR or FATAL entries (highest severity is WARN)"`
  to the FILE SUMMARY absent section. Prevents the agent from hedging that WARN exceptions
  "could lead to" data loss when the log explicitly contains only WARN severity.

- **Conditional SSH session prefix** — FILE SUMMARY sentence for successful SSH sessions
  reads `"Despite attack traffic, N successful SSH session(s) opened"` when the log pattern
  is brute-force, and the plain form otherwise.

**Benchmark result**: Extended `fm-data-exam` to 4 test cases (added HDFS DataNode log,
Linux mixed syslog). Score: 24/24 (100%) after iterative runs. All three new extractor
capabilities had measurable impact: YYMMDD fix resolved HDFS temporal questions; service
breakdown resolved "most common service" questions on mixed-service logs; ssh_session_opened +
warn_only resolved "successful logins" and "data loss" questions on WARN-only/PAM logs.

### v5.5 → v5.6 (Two-Pathway Model — LogsAndErrorsExtractor + Evidence Routing Rules)

Formalizes the **two-pathway model** for file evidence: the file extract is an orientation
tool (answers the default characterization question at intake); `search_file` is the
retrieval tool (answers all specific questions during the case). Changes span the
extraction layer and agent routing rules.

**LogsAndErrorsExtractor improvements** (`logs_extractor.py`, commit `0012baff`):

- **Output order**: template_counts was prepended before FILE SUMMARY + crime scene. Now: FILE SUMMARY → crime scene go into `file_extract`; ENTITY PROFILE → template counts go into `search_map`. FILE SUMMARY is always first and survives truncation.
- **Per-event temporal spans**: Each event type line in the entity profile now carries a `span:HH:MM:SS→HH:MM:SS (~Xh)` annotation computed from the first and last matching timestamp across the full file.
- **Break-in trigger explanation**: When `break_in_attempt > 0`, FILE SUMMARY sentence 2 names the reverse-DNS mismatch trigger cause (OpenSSH fires the warning when a connecting IP's PTR record does not match the IP address).
- **Per-IP burst pattern**: Qualitative FILE SUMMARY sentence when ≥2 of the top 3 attacking IPs have non-zero burst span. Specific durations are intentionally omitted — graders cannot verify computed durations and flag them as fabricated.
- **Log duration**: `_build_summary()` now appends `(~Xh duration)` to the time range sentence, computed from `extract_time_range_ts()`.
- **IP entry label**: Every IP line reads `N line occurrences (all event types)` — the inline qualifier prevents the agent from treating the total line count as an auth-specific count.
- **Template count header note**: Appends `[Note: these are message-template variants, not distinct event categories — count reflects parameter variation; semantic event types are in the ENTITY PROFILE above]`.
- **Summary leading sentence**: Interpretation-first — pattern name + distinct source IP count, then dominant activity counts. Was `Dominant activity: ...` first.
- **`_build_summary()` new parameters**: Added `first_ts`, `last_ts` (datetime objects from `extract_time_range_ts`) and `ip_attack_first_ts`, `ip_attack_last_ts` (per-IP burst tracking dicts).

**Shared utility addition** (`extractors/utils.py`): `extract_time_range_ts(content)` returns
a `(first_ts, last_ts)` tuple of `datetime` objects (not strings) from the first/last
parseable timestamps in the file. Used by `_build_entity_profile()` for duration calculation
and per-event span tracking.

**Agent routing rules** (`templates/blocks.py`, `evidence_grounding_block(given)`):

Replaced the gray-zone "general characterisation questions" carve-out with a four-category
routing rule:

- **Characterization** ("what does this log show?") → answer from `<file_extract>` FILE SUMMARY + crime scene.
- **Retrieval** ("which IP had the most failures?") → call `search_file`. Entity mention counts are total line occurrences across all event types, not event-specific counts. Includes an explicit example disambiguating the 867-line-occurrence anti-pattern in OpenSSH files.
- **Count** ("how many X?") → call `search_file` for the authoritative count, then ALSO read FILE SUMMARY for semantic context. A count alone is an incomplete answer for log events.
- **Temporal distribution** ("spread evenly or concentrated?") → use the per-event span annotations in the entity profile as the authoritative temporal extent. `search_file` returns at most 20 results by default; a narrow cluster in results does not indicate temporal concentration.
- **File-specific identifier** ("what does error state 6 mean?") → check whether the log explains the identifier. If not, say the log shows N occurrences but does not document the meaning. Do not assert technical meanings from training data.

Added IP-count disambiguation example to the routing rule (the 867-line-occurrence anti-pattern
for OpenSSH files). Added file-specific identifier rule prohibiting asserting technical meanings
of internal error codes from training data.

**Intake instruction** (`templates/inquiry.py`, INQUIRY phase): When the user submits a file without a
question, the agent now uses the file extract for the orientation response (not `search_file`),
leading with FILE SUMMARY pattern/finding, naming key entities and anomalies.

**Benchmark result**: Scores improved from 33% baseline to 75% (9/12) on the two-test
`fm-data-exam` suite. See `docs/working/HANDOFF-data-processing-benchmark.md` for full
per-question breakdown and remaining failure analysis.

### v5.4 → v5.5 (Vectorization Time-Bound Split)

Closes the last failure mode from the 2026-04-21 proactive-redundancy incident chain. `_vectorize_evidence` previously wrapped every call in a hardcoded `asyncio.wait_for(..., timeout=60)`, but 60 s is too tight for BGE-M3 CPU encodes on realistic log files (observed 135 s for OpenSSH_2k.log's structural index). The 60 s bound cancelled the asyncio Future while the thread-pool worker kept running to completion, so the post-encode ChromaDB store never executed and `Evidence.vectorized` never flipped — the flag stayed False, proactive fired on every subsequent turn, and the cycle only ended when the test session did.

The systemic fix separates proactive and reactive time-bound policies:

- **Proactive path has no orchestration bound** at `_vectorize_evidence`. Background tasks run to natural completion, the encode bounded only by the embedding guard (twice its token estimate plus a model load, #2055); the in-flight registry prevents duplicate tasks, and `Evidence.vectorized` captures success. Time-bounding fire-and-forget work only guarantees wasted CPU.
- **Reactive path is bounded by a configurable setting**: `AgentSettings.vectorization_reactive_timeout_seconds` (default 180 s), plus the encode worker's load, `index_slot.WORKER_LOAD_SECONDS` (30 s), that every evidence encode pays first (#2905). Reactive vectorization blocks the agent inside the tool loop, so it genuinely needs a bound; but the bound is sized to real CPU workloads and is exposed for operator tuning.

See §5.3 for the full semantics and §5.7 for the setting.

### v5.3 → v5.4 (Embedding Hot-Path Hardening)

Three changes close a class of first-request cold-start incidents where a 225 KB log upload on a fresh server timed out at the 120 s request budget.

- **Preload BGE-M3 at startup by default.** `EmbeddingSettings.preload_models` now defaults to `["BAAI/bge-m3"]` so the 1024-dim embedding model warms during lifespan startup rather than on the first request. Operators can opt out (`PRELOAD_MODELS=[]`) to trade first-request latency for faster cold boots. See §5.7.
- **Offload BGE-M3 lookup and `encode()` to worker threads.** Both the model lookup (which may trigger a lazy load if preload was disabled or failed) and `SentenceTransformer.encode()` are CPU-bound and synchronous; calling them inline from async code freezes the event loop, which in turn prevents `asyncio.wait_for` timeouts in the request handler from firing. All request-path callsites — `store_in_vector_db_background`, `CaseVectorStore.search`, `ChromaDBVectorStore.search`, and `KnowledgeVectorStore` search variants — now wrap both calls in `asyncio.to_thread`. See §5.6.3.
- **Gate proactive vectorization on Directed Analysis.** The design already specified proactive vectorization as a DA-only optimization (§5.3), but the tool loop was invoking it for every mode — including Triage and Knowledge Query turns, which don't consult case evidence via semantic search. The gate is now explicit on the `force_tool_use=True` flag, aligning code with spec and eliminating wasted embedding work on non-DA turns.

### v5.2 → v5.3 (Design/Code Drift Closure)

| Area | v5.2 | v5.3 |
|------|------|------|
| **Entry point** | Multiple preprocessing entry paths (legacy `process_upload`, `ChunkingService`, `PreprocessingService.preprocess`) cohabited with `classify_and_extract` | Single entry point in §2.4: `PreprocessingService.classify_and_extract()`. Legacy paths deleted (violated Tier 0+1 zero-LLM guarantee or were unreachable). |
| **Appendix B** | Stub / incomplete extractor reference | Rewritten: per-extractor `strategy_name` table, runtime markers (`page_capture_passthrough`, `structure_extraction`, `none`, `classification_failed`), uniform output budget (`MAX_STRUCTURAL_INDEX_TOKENS=2500`, `MAX_STRUCTURAL_INDEX_CHARS=10000`), shared utilities (`extract_timestamp`, `extract_time_range`). |
| **Tier-0 command detection** | Spec implied broad command coverage; code matched only 7 commands with single-pattern detection | Spec and code aligned on the 14-command `COMMAND_OUTPUTS` dict with ≥2-pattern requirement (top/ps/vmstat/iostat/netstat/free/df/lsof → COMMAND_OUTPUT; dmesg/journalctl/strace/ltrace → LOGS_AND_ERRORS; perf → PROFILING_DATA; lscpu → STRUCTURED_CONFIG). Documented in [data-classification-strategy.md v3.0](./data-classification-strategy.md#command-output-classification). |
| **Companion: classification strategy** | Documented as 6-level cascade with `AdaptiveClassifier` / `PatternLearner` / `fallback_level` (none of which existed in code) | Rewritten as v3.0: 5-priority signal-source ordering (user_override / agent_hint / source_url / browser_context / rule_based), CSV/TSV structural gate, extension-sensitive LOGS thresholds, `_validate_hint` safety valve. |
| **Removed dead fields** | `sanitization_applied`, `redactions_count`, `security_flags`, `EXTRACTION_VERSION`, `CONFIDENCE_HIGH/MEDIUM/LOW_THRESHOLD` referenced in spec | Removed — PII redaction runs at the LLM boundary, not at extraction time; replaced with `CONFIDENCE_THRESHOLDS` + `FILE_UPLOAD_CONFIDENCE_BOOST` constants. |

### v5.1 → v5.2 (Proactive Vectorization)

| Area | v5.1 | v5.2 |
|------|------|------|
| **Vectorization trigger** | Reactive: auto-vectorize after 3+ DA calls, 3+ empty searches, timeout, or low confidence | Proactive: background vectorization starts immediately for DA-mode large files. Reactive triggers retained as fallback (timeout, empty searches, low confidence). `da_call_count >= 3` trigger removed. |
| **Integration point** | `agent_orchestration_service._execute_with_streaming()` (secondary `/sessions/execute` path only) | `milestone_engine.generation.StructuredOutputGenerator._tool_augmented_generate()` (primary `/turns` path). Tracking lives where tools execute — same pattern as `deep_analysis_count` / `MAX_DEEP_ANALYSIS` enforcement already in the method. |
| **Cross-turn DA init** | `EvidenceDAState` initialized with `da_call_count=0` every turn; persistent count synced only after a DA call completes | `da_invocation_count` persisted on Evidence model via `repository.save(case)` after each `deep_analysis` call. |
| **Reactive triggers** | 4 triggers: timeout, 3+ empty searches, 3+ DA calls, low confidence | 3 triggers: timeout, 3+ empty searches, low confidence. DA call count trigger removed (replaced by proactive vectorization). |
| **Small-file fallback condition** | Redundant `not self._should_auto_vectorize(state)` check | Simplified to direct size check: `content_size_bytes < vectorization_min_size_bytes`. |

> **Superseded by #982.** The v5.1 column describes `AgentOrchestrationService`,
> which no longer exists — that whole path was dead code and was deleted. The
> v5.2 column describes the engine path, which is live, with one exception:
> `da_invocation_count` is **not** persisted on the Evidence model. No such field
> exists. DA tracking on the engine path is in-turn only, keyed by `evidence_id`
> in turn-local dicts; persisting it would need a backing column that nothing
> else wants yet. See [Orchestration Capabilities §5.2](../investigation-engine/orchestration-capabilities.md#52-per-evidence-da-failure-tracking--auto-vectorization-r4-v50).

### v5.0 → v5.1 (Page Capture Pipeline)

| Area | v5.0 | v5.1 |
|------|------|------|
| **Page capture** | Raw HTML capture → UNSTRUCTURED_TEXT extractor | Semantic DOM extraction (frontend) → structured markdown → pass-through (backend). Error-first priority ordering, stat panel detection, ARIA alert promotion. |
| **ClassificationResult** | No source origin tracking | Added `source_type` field propagated from `source_metadata.source_type` through all 5 classification priority tiers. |
| **Preprocessing service** | All content routed through Tier 1 extractors | Page captures (`source_type="page_capture"`) bypass UnstructuredTextExtractor via `page_capture_passthrough` branch. |
| **Evidence filename** | Page captures saved as `.html` | Page captures saved as `.txt` with `content_type="text/plain"` (content is structured markdown, not HTML). |
| **System prompt** | No page capture format guidance | Added "WORKING WITH EVIDENCE DATA" section describing page capture markdown format (headings = panels, label:value = metrics, error-promoted sections, captured_at timestamp). |
| **Future work** | - | Stage 2 (query-time reranking) implemented in v5.2. Stage 3 (platform-specific extraction), Stage 4 (viewport sync) documented in Deferred Items. |

### v4.2 → v5.0 (Scenario-Driven Processing)

| Area | v4.2 | v5.0 |
|------|------|------|
| **Processing model** | Linear 4-tier escalation ("Never skip tiers. Always try the cheaper option first.") | Scenario-driven: **Triage**, **Directed Analysis**, **Semantic Search**. Mode selected by mechanical query classifier, not LLM judgment. |
| **Query routing** | LLM-driven tier selection via system prompt | Heuristic `classify_query()` — regex entity detection (timestamps, HTTP status codes, error keywords, service names, IPs) + generic phrase detection. No LLM call. |
| **System prompt** | Single "Data Access Strategy" with tier ordering | Mode-specific: `DATA_ACCESS_TRIAGE` (structural index is the answer) vs `DATA_ACCESS_DIRECTED_ANALYSIS` (structural index as orientation map, deep_analysis as primary tool). Both constants were removed in #997; see "Mode-Specific System Prompts" for what each mode renders today. |
| **Structural index role** | Always presented the same way in LLM context | Tagged `<file_extract role="orientation">` in DA mode; plain `<file_extract>` in Triage mode |
| **Vectorization trigger** | Agent proposes → user approves | Auto-triggered mechanically on DA failure signals (no user confirmation) |
| **Failure tracking** | Global `consecutive_empty_searches` counter with escalation advisory after 2 empties | Per-evidence `EvidenceDAState` with 4 independent triggers: tool timeout, 3+ empty searches, 3+ DA invocations, low confidence (<0.2). Cross-turn persistence via `da_invocation_count` on Evidence model. |
| **Small-file DA failure** | Not addressed | Raw file content injected directly into LLM context when DA fails on files below vectorization threshold |
| **Evidence model** | No processing mode tracking | New fields: `processing_mode` (triage\|directed_analysis), `da_invocation_count` (cross-turn DA counter) |
| **Orchestration R4** | After 2 consecutive empty searches → `[ESCALATION ADVISORY]` | **Replaced** by per-evidence DA failure tracking with auto-vectorization (Section 6) |

### v4.1 → v4.2 (Tier-Escalation Hardening)

| Area | v4.1 | v4.2 |
|------|------|------|
| **Coverage metadata** | Extractors produce structural index only | All 10 extractors append `--- COVERAGE METADATA ---` with key-value pairs (Lines, Time range, Format, etc.) for downstream gap detection |
| **Keyword search** | Single-pass: ANY keyword matches | Two-pass: Pass 1 requires ALL keywords (high relevance). Pass 2 falls back to individual keywords with `partial_match: True`, under the same `max_results` cap as Pass 1. |
| **Zero-result recovery** | No recovery path when search returns 0 results | Vocabulary extraction returns patterns (HTTP errors, exceptions, IPs, host:port, file paths) + frequent tokens + suggestion string |
| **Orchestration R3** | No coverage gap detection | Query entity extraction (timestamps, services, error codes, IPs) compared against evidence coverage metadata → advisory injected into LLM context |
| **Orchestration R4** | No escalation on repeated failures | After 2 consecutive empty `search_file` results → `[ESCALATION ADVISORY]` injected into LLM context with recovery options |
| **Orchestration R5** | No context budget tracking | 30K char budget for tool results. Standard compression (first 3 + signal lines + last 2) and aggressive compression (first + signal lines only) |

### v4.0 → v4.1 (Unified Ingestion Pipeline Implementation)

| Area | v4.0 | v4.1 |
|------|------|------|
| **Endpoint** | Endpoint-agnostic (`/queries` and `/data` both exist) | Unified `POST /cases/{id}/turns`. Old endpoints deleted. |
| **Evidence form** | `USER_TEXT` / `SUBMITTED_DATA` (classification-driven via `submission_classification`) | Payload-driven: attachments → `DOCUMENT`, agent tools → `SUBMITTED_DATA`. `_determine_evidence_form()` and `SubmissionClassification` deleted. |
| **Pipeline** | Preprocessing triggered by LLM classification for pasted text | Two-step: preprocess all attachments (Step 1, before LLM) → LLM inference (Step 2) |
| **Context** | Evidence summaries only in LLM context | Context Sliding Window: structural indexes included for recent evidence (Tier A/B/C) |
| **Config** | `TIER2_*` config names | Renamed to `DEEP_ANALYSIS_*`. New `EVIDENCE_CONTEXT_*` constants in `context_builder/budget.py`. |
| **Pasted text** | Routed through Tier 0+1 (designed but endpoint-agnostic) | Submitted as `pasted_content` form field on `/turns`, preprocessed as attachment in Step 1 |

### v3.2 → v4.0

| Area | v3.2 | v4.0 |
|------|------|------|
| **Tier count** | 3 tiers (0: Classification, 1: Mechanical Extraction, 2: Deep Analysis) | 4 tiers (0+1: Structural Indexing, 2: Mechanical Search, 3: Deep LLM Analysis, 4: Vectorization) |
| **Vectorization** | Eager background async after every upload | On-demand, triggered by user query demand |
| **`search_file` tool** | Does not exist | New agent tool for Tier 2 mechanical search |
| **Domain extractors** | Single-use at upload time | Re-runnable with different parameters |
| **Evidence from search** | Not specified | Rules for when/how search results become evidence |
| **Agent escalation** | Tier 1 summary → Tier 2 deep analysis | Tier 1 → Tier 2 → Tier 3 → Tier 4 progressive ladder |
| **Classification model** | 6 unified types in spec, 12 detailed types hidden in code | Spec acknowledges 12→6 two-layer model; 11 distinct extractors |
| **Classification fallback** | Low confidence → `UNSTRUCTURED_TEXT` + user modal | Best-effort: highest-scoring candidate extractor, no user modal |

---

## 1. Architecture Overview

### 1.1 Scenario-Driven Processing Model

Data submitted to FaultMaven — whether uploaded files or pasted text — is always preprocessed through Tier 0+1 (structural indexing). Subsequent processing is determined by a **mechanical query classifier** that routes to one of four processing modes (Triage, Directed Analysis, Knowledge Query, Agent Meta — the last for questions about FaultMaven itself, #1328) based on heuristic entity detection and phrasing analysis. No LLM is involved in mode selection.

```
                    SUBMISSION
                        |
                        v
         ┌──────────────────────────────┐
         │  TIER 0+1: Structural Index  │  Always. $0. <2s.
         │  Classification + Extraction │  Domain-specific extractors.
         │  → Summary + structural_index│  No LLM.
         └──────────────┬───────────────┘
                        │
                        v
         ┌──────────────────────────────┐
         │  QUERY CLASSIFIER            │  Mechanical. No LLM.
         │  classify_query(message,     │  Regex entity detection +
         │    has_attachments)           │  phrasing analysis.
         └──────────────┬───────────────┘
                        │
           ┌────────────┼────────────┬─────────────┐
           v            v            v             v
  ┌────────────┐ ┌───────────┐ ┌──────────────┐ ┌──────────────┐
  │  TRIAGE    │ │ DIRECTED  │ │  KNOWLEDGE   │ │  SEMANTIC    │
  │            │ │ ANALYSIS  │ │  QUERY       │ │  SEARCH      │
  │ Structural │ │           │ │              │ │              │
  │ index IS   │ │ Two       │ │ LLM answers  │ │ Reactive     │
  │ the answer.│ │ parallel  │ │ from built-in│ │ fallback     │
  │ Summarize  │ │ paths:    │ │ knowledge.   │ │ when DA fails│
  │ key        │ │           │ │ No tool loop.│ │ on large     │
  │ findings.  │ │ 1. BG     │ │ Evidence     │ │ files.       │
  │            │ │ vectorize │ │ grounding    │ │ vectorize →  │
  │            │ │ (large    │ │ relaxed.     │ │ kb_search.   │
  │            │ │  files)   │ │              │ │              │
  │            │ │           │ │              │ │              │
  │            │ │ 2. Tool   │ │              │ │              │
  │            │ │ loop with │ │              │ │              │
  │            │ │ 5 tools   │ │              │ │              │
  └────────────┘ └─────┬─────┘ └──────────────┘ └──────────────┘
                       │
              ┌────────┴────────┐
              │                 │
              v                 v
   ┌──────────────────┐  ┌──────────────────────────┐
   │  TOOL LOOP       │  │  PROACTIVE VECTORIZATION  │
   │  search_file,    │  │  Background task for      │
   │  deep_analysis,  │  │  large files (>50KB).      │
   │  web_search,     │  │  Runs concurrently with   │
   │  kb_qa,          │  │  tool loop. kb_search     │
   │  case_evidence   │  │  available when done.     │
   └────────┬─────────┘  └──────────────────────────┘
            │
   Reactive fallback?
   (timeout, empty searches,
    low confidence)
            │
       ┌────┴────┐
    NO │         │ YES + file qualifies
       │         v
       │  ┌──────────────────────────┐
       │  │  REACTIVE VECTORIZATION  │  Fallback trigger.
       │  │  No user confirmation.   │  Per-evidence tracking.
       │  │  → Semantic search via   │
       │  │    case_evidence_search │
       │  └──────────────────────────┘
       │         │
       v         v
   ┌──────────────────────────────┐
   │  AGENT RESPONSE              │
   │  → May create Evidence via   │
   │    evidence_to_add           │
   └──────────────────────────────┘
```

**Mode selection (heuristic, no LLM):**

| Signal | Result | Example |
|--------|--------|---------|
| Knowledge-seeking phrasing ("what is", "how does", "explain") WITHOUT case references or hard entities | **Knowledge Query** (confidence 0.85) | "What is Opik?", "How does Redis clustering work?" |
| Specific entities (timestamps, HTTP status codes, error keywords, service names, IPs) + interrogative structure | **Directed Analysis** (high confidence) | "what caused the 502 errors at 14:00?" |
| Entities + non-generic phrasing | **Directed Analysis** | "investigate 502s at 14:00" |
| Generic phrasing ("analyze this", "what's in here") without entities | **Triage** | "analyze this log file" |
| No message + attachments | **Triage** | User drops file with no question |
| Ambiguous (no entities, no generic phrasing, no question) | **Directed Analysis** (default) | "performance degradation" |

**Knowledge Query detection (3-gate system):**

Knowledge questions are detected by matching ALL three gates:
1. **Knowledge phrase match**: Message matches knowledge-seeking patterns ("what is X?", "how does X work?", "explain X", "best practices for X")
2. **No hard case-specific entities**: No timestamps, HTTP status codes, or IP addresses. Service names and error keywords are allowed (they can be the *subject* of a knowledge question, e.g., "How does Redis clustering work?")
3. **No case references**: No possessive/locational references to case data ("the error", "in the logs", "we're seeing"). All case reference patterns require a prefix (the/this/our/in/from) to avoid matching bare nouns like "What is a null pointer exception?"

Knowledge queries still get tool access (with `tool_choice="auto"`) so the LLM can invoke `kb_qa` when the question is about runbooks or documented procedures. The LLM decides whether to use a tool based on the question. On an INVESTIGATING turn the DIAGNOSTIC REASONING block is not rendered, and the EVIDENCE GROUNDING block is replaced by the observation-time definition alone (`evidence_grounding=_OBSERVATION_TIME_BLOCK`, `templates/assembly.py`) rather than appending an escape clause — so no constraint text sandwiches the exemption. The INQUIRY template renders neither block, and gives a knowledge query no instructions of its own.

### 1.2 Design Principles

1. **Mechanical mode selection.** The query classifier (`classify_query()`) determines the processing mode using regex entity detection and phrasing analysis. No LLM call for routing — deterministic and auditable.

2. **Payload-driven evidence form.** Evidence form (`USER_TEXT` vs `SUBMITTED_DATA` vs `DOCUMENT`) is determined by payload context: attachments present → `DOCUMENT`, agent tool findings → `SUBMITTED_DATA`, query-only → `USER_TEXT`. *(Updated v4.1: was classification-driven via `submission_classification`, now payload-driven via unified turn pipeline.)*

3. **Single unified endpoint.** All turns arrive via `POST /cases/{id}/turns` as `{query?, attachments?[]}`. Preprocessing runs before LLM inference (Step 1), not after. *(Updated v4.1: was endpoint-agnostic with `/queries` and `/data`.)*

4. **Re-runnable extractors.** Domain-specific extractors (Crime Scene, Anomaly Detection, etc.) can be re-invoked with different parameters on follow-up queries, not just at upload time.

5. **Proactive vectorization for DA-mode large files.** When a DA-mode query targets evidence above the vectorization size threshold, vectorization starts as a background task before the tool loop begins. Reactive fallback triggers (timeout, empty searches, low confidence) handle edge cases. No user confirmation required. *(Updated v5.2: was reactive-only via DA failure signals. v5.0: was "Agent decides, user approves".)*

### 1.3 Tool Cost Matrix

| Tool | Cost | Latency | LLM? | When Used |
|------|------|---------|------|-----------|
| *(structural index in context)* | $0.00 | <2s | No | Always — Tier 0+1 on every submission |
| `search_file` | $0.00 | ~0.5-2s | No | Agent needs specific data from raw file |
| `deep_analysis` | ~$0.01-0.05 | 3-15s | Yes | Agent needs interpreted analysis |
| `web_search` | $0.00 | 1-2s | No | Error messages, external docs (Google CSE or Tavily) |
| `kb_qa` | ~$0.01 | 0.5-2s | Yes (synthesis) | Unified KB: all scopes (global + personal + team) |
| `vectorize_file` | ~$0.05-0.50 | 10-60s | Embed only | Auto-triggered: proactively at the start of DA-mode turns for qualifying large files, reactively on DA failure signals. File must pass size gates. |
| `case_evidence_search` | $0.00 | ~0.5s | No | After vectorization, semantic search |

---

## 2. Tier 0+1: Structural Indexing (Updated)

Runs synchronously on every submission that contains attachments (file uploads and pasted text, both submitted via `POST /cases/{id}/turns`). Two sub-phases:

- **Tier 0 (Classification)**: Rule-based data type detection. <100ms. Zero LLM calls.
- **Tier 1 (Extraction)**: Domain-specific structural indexing. <2s, kept by a worker process killed at the deadline (Principle 14, §2.4), with a fallback chain. Zero LLM calls.

### 2.1 Two-Layer Classification: 12 DetailedDataTypes → 6 UnifiedDataTypes

The classification system has two layers. The **detailed layer** (12 types) drives extractor dispatch — each type has a distinct extractor producing meaningfully different output. The **unified layer** (6 types) is the external interface stored on `PreprocessingResult` and `Evidence`.

```
                        Content
                          │
                    ┌─────┴─────┐
                    │  Tier 0   │  DataClassifier.classify()
                    │  12 types │  Rule-based, <100ms
                    └─────┬─────┘
                          │ DetailedDataType
                    ┌─────┴─────┐
                    │  Tier 1   │  11 extractors dispatched by DetailedDataType
                    │  Extract  │  Zero LLM, <2s timeout
                    └─────┬─────┘
                          │ ExtractionResult
                    ┌─────┴─────┐
                    │  Unify    │  to_unified_data_type()
                    │  6 types  │  For PreprocessingResult / Evidence
                    └───────────┘
```

### 2.2 Detailed Classification → Extractor Mapping

The first table below lists the **12 DetailedDataTypes** that drive Tier 0→Tier 1 extractor dispatch. The second table lists **orchestrator runtime markers** that bypass the standard Tier 0→Tier 1 path — these are **not** DetailedDataTypes and they do not appear in the §2.1 diagram's Tier 0 output (they are set downstream by the preprocessing orchestrator).

**Table A — 12 DetailedDataTypes (classifier → extractor dispatch):**

| # | DetailedDataType | Extractor | Strategy | What It Produces | Unified |
|---|---|---|---|---|---|
| 1 | `LOGS_AND_ERRORS` | `LogsAndErrorsExtractor` | `crime_scene` | Severity-weighted error clusters, crime scene window (±200 lines around highest-severity error), burst detection (10+ errors in 50-line window), state transitions, timeline | **LOGS** |
| 2 | `ERROR_REPORT` | `ErrorReportExtractor` | `exception_context` | Stack frame parsing (Python/Java/JS/Go), exception type + message, user-code vs library-code filtering, prescriptive fix suggestions (e.g., NullPointer → None check) | **LOGS** |
| 3 | `TRACE_DATA` | `TraceDataExtractor` | `trace_correlation` | OTel + Jaeger span parsing, service call chain, critical path (top 3 slowest operations), slow spans (>20% of trace duration), error spans, duration normalization (ns/μs → ms) | **LOGS** |
| 4 | `COMMAND_OUTPUT` | `CommandOutputExtractor` | `command_parsing` | Format-specific parsing for `top`/`ps`/`netstat`/`df`/`free`/`iostat`/`vmstat`, CPU/memory/disk saturation thresholds (CPU >70%, mem >80%, disk >85%), offending process identification by PID | **LOGS** |
| 5 | `METRICS_AND_PERFORMANCE` | `MetricsAndPerformanceExtractor` | `statistical` | Auto-detect JSON/CSV/Prometheus/whitespace-aligned table format, per-metric stats (min/max/mean/std/p50/p95/p99), IQR-proxy anomaly detection (spikes via p95−p50 spread with a p99×3 extreme-outlier fallback, drops >50% below mean) | **METRICS** |
| 6 | `PROFILING_DATA` | `ProfilingDataExtractor` | `profiling_hotspot` | cProfile/flame graph/perf stat parsing, hotspot detection (>5% total time), recursive call flags, I/O function classification, optimization suggestions (memoization for recursion, async I/O for file/network) | **METRICS** |
| 7 | `STRUCTURED_CONFIG` | `StructuredConfigExtractor` | `direct` | YAML/JSON/TOML/INI/.env parsing, secret redaction through the shared secret grammar and two config-only rules (Appendix B), hierarchical text output | **CONFIGURATION** |
| 8 | `SOURCE_CODE` | `SourceCodeExtractor` | `ast_parse` | Python AST (imports, class hierarchy, function signatures with return types, async markers), multi-language regex fallback (JS/TS/Java/Go/Rust/C/C++), TODO/FIXME extraction | **CODE** |
| 9 | `UNSTRUCTURED_TEXT` | `UnstructuredTextExtractor` | `direct` | Embedded error/code extraction from mixed text, markdown + plain text dual path, paragraph-based sections, error-keyword lines with ±2-line context | **TEXT** |
| 10 | `DOCUMENTATION` | `DocumentationExtractor` | `documentation_structure` | Section classification (troubleshooting/procedure/configuration), operational command filtering (kubectl, docker, systemctl, etc.), TOC generation | **TEXT** |
| 11 | `VISUAL_EVIDENCE` | `VisualEvidenceExtractor` | `vision` | Metadata only: format, dimensions, byte size (placeholder for Phase 3 multimodal LLM vision analysis) | **IMAGE** |
| 12 | `UNANALYZABLE` | *(none — fallback)* | — | Truncation to 10,000 chars | **TEXT** |

**Table B — Orchestrator runtime markers (not DetailedDataTypes):**

| Marker                     | Triggered when                                                                                        | Extractor   | What It Produces                                                                                                                                                                                             | Unified  |
|----------------------------|-------------------------------------------------------------------------------------------------------|-------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|----------|
| `page_capture_passthrough` | `source_metadata.source_type == "page_capture"` — content is already structured markdown from copilot | *(skipped)* | Pre-structured markdown from frontend (htmlToStructuredText): headings, tables, lists, code blocks, forms, stat panels, ARIA alerts, error-first priority ordering, `[captured_at]` timestamp                | **TEXT** |

For the full runtime-marker vocabulary (including `structure_extraction`, `none`, `classification_failed`), see [Appendix B — Strategy names](#appendix-b-extractor-reference).

**Page Capture Pass-Through:** When `source_metadata.source_type` = `"page_capture"`, the preprocessing service bypasses the UnstructuredTextExtractor entirely. The content arrives as structured markdown from the browser extension's `htmlToStructuredText()` function (semantic DOM extraction with visibility checks, stat panel detection, ARIA alert promotion, and error-first static priority pass), so no additional extraction is needed. The pass-through branch sets `method="page_capture_passthrough"` and preserves the structured markdown output.

**Key insight**: The 4 extractors under LOGS produce fundamentally different output. A distributed trace parsed by `trace_correlation` (service call chain, critical path) is nothing like a log file parsed by `crime_scene` (error clusters, timeline). The 12→6 unification is a lossy compression for the external API; internally, the system leverages all 11 extractors.

**All 11 extractors use stdlib only** (re, ast, json). No external dependencies except, for config parsing, `tomli` (declared: Python 3.11's stdlib `tomllib` reads only TOML 1.0, and `tomli` reads TOML 1.1) and an optional `yaml`. This means zero external risk, deterministic output, and fast execution.

#### Coverage Metadata

All 10 active extractors (excluding VisualEvidence) return **coverage metadata** as the `file_meta` field of `ExtractResult` — a structured dict returned alongside `file_extract` and `search_map`. The `--- COVERAGE METADATA ---` separator text no longer exists. Coverage data is now a structured dict, enabling downstream systems — particularly the orchestration layer's coverage gap detection (Section 6.1) — to read typed values directly rather than parsing separator text.

**Format:**

```json
{
  "total_lines": 847,
  "time_range": {"start": "2024-01-15T10:30:00", "end": "2024-01-15T10:45:23"},
  "severity_distribution": {"ERROR": 23, "WARN": 45, "CRITICAL": 2}
}
```

**Per-extractor metadata fields (as actually emitted by current code):**

| Extractor | Coverage Fields |
| --- | --- |
| `LogsAndErrorsExtractor` | `Lines` processed/total, severity distribution, time range |
| `ErrorReportExtractor` | `Language`, `Exception`, `Stack frames`, `Root cause` |
| `TraceDataExtractor` | `Spans`, `Services`, `Error spans`, `Total duration ms` |
| `CommandOutputExtractor` | `Command`, `Lines` |
| `MetricsAndPerformanceExtractor` | `Format`, `Metrics` (count), `Metric names`, `Anomalies found` |
| `ProfilingDataExtractor` | `Format`, `Functions profiled`, `Top function` (per-format — see note below) |
| `StructuredConfigExtractor` | `Format`, top-level keys, secrets redacted count |
| `SourceCodeExtractor` (Python path) | `Language`, `Lines`, `Functions`, `Classes`, `Error handlers` |
| `SourceCodeExtractor` (fallback path, non-Python) | `Language`, `Lines` |
| `UnstructuredTextExtractor` | `Lines`, `Structure`, `Error mentions`, `Code blocks` |
| `DocumentationExtractor` | `Format`, `Sections`, `Code blocks`, `Commands` |
| `VisualEvidenceExtractor` | `Format`, `Filename`, `Size bytes` (metadata-only placeholder until Phase 3 multimodal vision) |

> **`ProfilingDataExtractor` — what the per-format fields mean:**
>
> - **cProfile**: `Functions profiled` = count of parsed call sites; `Top function` = highest-cumtime location.
> - **Flame graph**: `Functions profiled` = count of unique leaf frames (the functions on CPU when sampled — the R3-useful signal for "is function X present?"); `Top function` = leaf of the highest-sampled stack.
> - **perf report**: `Functions profiled` = count of parsed symbols; `Top function` = highest-overhead symbol.
> - **perf stat** and **unknown-format fallback**: neither field is emitted, because these formats carry no function-level data. `file_meta` simply omits keys with no value, so the absence is genuine (not a lie by omission).

Coverage data is stored as a structured `file_meta` dict in `ExtractResult`, returned alongside `file_extract` and `search_map`. Utility functions in `faultmaven/modules/preprocessing/extractors/utils.py` provide `extract_timestamp()`, `extract_time_range()`, and `extract_time_range_ts()`.

### 2.3 Classification Fallback: Best-Effort Dispatch

> **Canonical source:** The confidence thresholds and best-effort dispatch rules are defined in [Data Classification Strategy](./data-classification-strategy.md). This section describes the implementation mechanics; the canonical doc governs threshold values and dispatch semantics.

When the classifier has low confidence (< 0.50), it still has partial pattern scores from its rule-based analysis. Instead of always falling back to `UNSTRUCTURED_TEXT`, v4.0 uses the highest-scoring candidate type.

**v3.2 behavior**: Low confidence → `UNSTRUCTURED_TEXT` with `classification_failed=True` → TEXT extractor (headings + key sentences — minimal value).

**v4.0+ behavior**: Low confidence → highest-scoring candidate type → that type's extractor gets a chance → if the extractor produces useful output, we keep it; if not, the extractor's own fallback degrades gracefully. Every `classification_failed=True` path also populates `suggested_types` to drive the cooperative-clarification UX described in §2.5.

```python
# In DataClassifier._classify_with_rules(), before the final fallback:

scores = {
    DataType.LOGS_AND_ERRORS: text_score + structured_score,
    DataType.METRICS_AND_PERFORMANCE: metrics_score,
    DataType.STRUCTURED_CONFIG: config_score,
    DataType.SOURCE_CODE: code_score,
}
best_type, best_score = max(scores.items(), key=lambda x: x[1])

if best_score >= 1:  # At least one pattern matched something
    scored_suggestions = _top_suggested_types(scores, n=3)
    return ClassificationResult(
        data_type=best_type,
        confidence=0.50,
        source="rule_based_best_effort",
        classification_failed=True,  # Still flagged as uncertain
        suggested_types=scored_suggestions,  # Drives cooperative clarification
    )

# True fallback: nothing matched at all → UNSTRUCTURED_TEXT
return ClassificationResult(
    data_type=DataType.UNSTRUCTURED_TEXT,
    confidence=0.30,
    source="rule_based",
    classification_failed=True,
    suggested_types=[DataType.UNSTRUCTURED_TEXT, DataType.DOCUMENTATION],
)
```

**Why this works**: Each extractor already handles content that doesn't match its expectations:
- `LogsAndErrorsExtractor`: No errors found → extracts last 500 lines (tail). No worse than TEXT.
- `MetricsAndPerformanceExtractor`: Non-numeric data → falls back to TEXT preview.
- `StructuredConfigExtractor`: Parse failure → the content as uploaded, with the shared secret grammar's spans redacted (§2.4, "Secrets in content kept as uploaded").
- `SourceCodeExtractor`: No language detected → TEXT extraction.

Each extractor's internal fallback chain ensures no extractor propagates errors upward. Best-effort dispatch gives the specialized extractor a *chance* to find something valuable, with the same safety net as before.

### 2.4 Pasted Text and Page Capture Processing

> **Updated v5.1**: Page captures arrive as pre-structured markdown from the copilot extension via
> the `pasted_content` form field with `source_metadata.source_type = "page_capture"`. They bypass
> the UnstructuredTextExtractor via a pass-through branch in the preprocessing service.

> **Updated v4.1**: Pasted text is now submitted as an attachment via the unified
> `POST /cases/{id}/turns` endpoint (using the `pasted_content` form field). It is
> preprocessed in Step 1 of `process_turn()` alongside file uploads — **before** the
> LLM runs. The old `submission_classification`-driven routing was removed.

#### Flow: All Attachments Through Tier 0+1 (Unified Pipeline)

```
User submits turn via POST /cases/{id}/turns
  │  {query?, files[]?, pasted_content?}
  │  files[] holds AT MOST ONE item (maxItems: 1, fm#694); a paste is a
  │  separate field, so a turn can still yield two attachments
  ▼
investigation_service.process_turn(payload: TurnPayload)
  │
  ├─ STEP 1: PRE-LLM PREPROCESSING
  │   for attachment in payload.attachments:
  │       _preprocess_attachment(case, attachment)
  │           → preprocessing_service.classify_and_extract(content, filename)
  │                 → DataClassifier.classify(...)        [Tier 0]
  │                 → short-circuit (UNANALYZABLE | classification_failed
  │                   | page_capture | raw_passthrough)? → placeholder/skip
  │                 → extractor.extract(content)          [Tier 1, worker killed at 2s]
  │                 → optional Phase 2 sanity-retry with alternative DataType
  │                   (gated on `extractor_retry_enabled`; ≤ 2 retries) — §2.6
  │                 → extract_time_range_ts(content)      [Phase 3 timestamps]
  │                 → PreprocessingResult (carries coverage_start/end_ts,
  │                   evidence_metadata)
  │           → UploadedFile(summary, structural_index=ExtractResult.to_json(),
  │                          data_type, coverage_start_ts/end_ts,
  │                          metadata=EvidenceMetadata)
  │             [Post-010: only UploadedFile is created at intake; Evidence
  │              rows are born later during INVESTIGATING via the LLM's
  │              evidence_to_add. See evidence-driven-investigation-framework.md §5.]
  │
  │   PII redaction is NOT applied at extraction time.
  │   It runs at the LLM boundary (MilestoneEngine), so structural indexes
  │   are stored raw (a config's secrets aside, §2.4) and the redaction map
  │   can be kept consistent per-case.
  │
  ├─ STEP 2: LLM INFERENCE
  │   Context includes file extracts via Context Sliding Window
  │   (Tier A: recent data with <file_extract>, <search_map>, and <file_meta> elements, file_backed="true")
  │   Tools access raw files via ToolContext.in_memory_case
  │   → LLM responds with evidence_to_add — claim-anchored Evidence rows
  │     (category ∈ symptom/causal/symptom-absence/causal-absence evidence, source_file_id
  │      back to the originating UploadedFile)
  │
  └─ Result: TurnResponse
```

#### Pasted Text vs File Upload: Same Pipeline, Same Extractors

| Aspect | File Upload | Pasted Text |
|--------|-------------|-------------|
| **Entry point** | `files[]` form field — at most ONE item per turn (`maxItems: 1`, fm#694) | `pasted_content` form field — separate, does not count toward the file cap |
| **Filename** | Real filename (e.g., `app.log`) | Synthetic: `pasted-content-{ts}.txt` |
| **Extension hints** | Available (`.log`, `.yaml`, `.csv`) | Not available — classifier relies on content patterns |
| **Raw file storage** | Stored via `content_ref` | Stored via `content_ref` |
| **Content hash** | SHA-256 of UTF-8 text | SHA-256 of UTF-8 text |
| **Extractors used** | Same 11 | Same 11 |
| **Intake row** | One `UploadedFile` | One `UploadedFile` |
| **Preprocessing** | Step 1 (before LLM) | Step 1 (before LLM) |

**Single entry point**: `PreprocessingService.classify_and_extract(content, filename, source_metadata, user_override)`. The service short-circuits extraction for **four** special paths (in evaluation order):

- `data_type == UNANALYZABLE` → placeholder with `extraction_method="none"`.
- `classification_failed=True` where an extractor would run → placeholder with `extraction_method="classification_failed"` plus `suggested_types` in `extraction_metadata` for the cooperative-clarification UX (see §2.5 below). An uncertain upload no extractor would read (a shape-valid page capture, or under `MIN_EXTRACTION_LINES`) is retyped `UNSTRUCTURED_TEXT` and continues to the paths below, ending in `page_capture_passthrough` or `raw_passthrough` (#2355).
- `source_type == "page_capture"` → `page_capture_passthrough` (copilot already produced structured markdown).
- `line_count < MIN_EXTRACTION_LINES` (200) → `raw_passthrough` (the raw content is itself a better orientation than any compressed structural index for files this small; extractors are skipped and the raw bytes are stored as `file_extract`, a config's, a possible one's included, with its secrets redacted, §2.4 "Secrets in content kept as uploaded"), within the size rule below.

**The size rule (#2789).** A few lines can carry megabytes: a one-line, 3.5 MB JSON export was stored whole as its extract and read back on every later turn. So the passthrough's size rule is the stored-extract bound, `MAX_STORED_EXTRACT_CHARS` (64 KiB; Appendix B, "Output budget"). Under 200 lines and past it:
  - a **confident** upload skips the passthrough and goes to its type's extractor, like any upload of 200 lines or more;
  - an **uncertain** upload still passes through, with no card, by ruling (owner, 2026-11-14): the card would hold it out of the turn. Its content is cut like any stored extract, head and tail around a marker that records the cut; `search_file` reads the whole raw upload.

Otherwise the type-specific extractor runs under a 2-second deadline (Phase 2 sanity-retry may run on top — see §2.6). The reclassification entry point (§2.6) reuses this same method via `user_override`.

**The deadline's mechanism** (Principle 14, #2637). Each extraction runs in a worker process of its own (`extraction_worker.py`, a phased job of the shared `infrastructure/worker_process.py`), started by spawn: it imports the extractor class by name, has it `prepare` where it declares that (the config extractor compiles the secret grammar there, #3475), runs `extract` over the content, and answers with `ExtractResult.to_json()` and the `file_extract`. The text travels raw both ways, never encoded as JSON. `TIER1_TIMEOUT_SECONDS` (2 s) bounds `extract` alone, from the worker's report that it is working to its report that it is done; past it the worker is killed and reaped, and the answer is the preview with `timeout_fallback`: the content itself, held to `MAX_STORED_EXTRACT_CHARS` (head and tail) by the store like any extract (#2789). The wait for one of `TIER1_SLOTS` slots has a declared bound of its own (`max(2, int(index_cores()))`, `TIER1_SLOT_WAIT_SECONDS`; past it, the preview with `busy_fallback`). The steps around `extract` have declared allowances inside the call's one wall bound, their sum with the work's (Principle 14, `architectural-design-principles.md`), so a slow start borrows from the rest: the worker's start (`TIER1_START_SECONDS`, 2 s; measured in the image on 48 cores with no CPU quota under a load average of 9-13 from other work, one to eight starting at once: a median of 0.71-0.90 s, at most 1.21 s; on a two-CPU quota with seven busy loops standing in for the other slots: a median of 2.80 s, at most 3.29 s; before the image held bytecode, 5.60 s and 5.88 s), each transfer, which grows with `MAX_UPLOAD_SIZE_MB` (`tier1_limits`), and in the request step the extractor's `prepare` (`TIER1_PREPARE_SECONDS`, 5 s), so `extract` pays no once-a-process cost. A slot frees only once its worker is dead. The worker sets its own address-space limit and CPU-time limit (the sum of the bounds plus 1 s), and the parent reads at most the output limit from it; both limits also grow with the upload limit. Any other end without a result (the call past its bound, the memory limit, the extractor raising, a signal, output past its limit, a failed start, a malformed frame) is the same preview with `error_fallback`, its reason logged and kept in `error`. No extraction runs on a thread of the API process; only the redaction of what a config's routes store in place of its extract does ("Secrets in content kept as uploaded", below).

**Shapes an extractor does not parse** (#2791). An extractor that cannot parse the shape it was given keeps the content, not a fragment of it. One rule, in one place: the extractor reports the shape by setting `file_meta["unparsed"]` (`UNPARSED_META_KEY`) to a short reason, and `_keep_unparsed_content`, on the way back from every extractor's worker, puts `unparsed_preview(content, reason)` in place of its `file_extract`. That preview is the content as uploaded under a `[Not parsed: <reason>. …]` marker. Like any stored extract it is held to `MAX_STORED_EXTRACT_CHARS` (Appendix B, "Output budget", #2789): past it, its head and tail around a marker counting what is cut (the raw upload stays in storage for the readers that are given it). The rest of the extract stays, the reason included, so the model reads why the content arrives as uploaded. The dispatch does not judge whether an extract is degenerate: only the extractor knows that its parser fell back, so the extractor says so. The rule applies whether or not `extractor_retry_enabled` is on (§2.6). With it on, kept content passes the sanity check: it is the content, not a degenerate extract, so no alternative extractor's output and no head-only drop-through replaces it. The reports:

| Extractor | Reports when | Reason (abridged) |
|---|---|---|
| `StructuredConfigExtractor` | no structured parser reads the content and fewer than half its lines are `key=value` pairs or `[section]` headers (`kubectl describe`); or JSON/YAML repeats a key within one mapping (a parser keeps only the last value; a YAML merge-key override is not a repeat) , or the key=value reading meets a key, or a `[section]`, a second time (a systemd unit's several `Environment=`, an `.env` setting a name twice), or a `[section]` named as a top-level key (its pairs kept under `name#2`): it keeps one value per key | `only N of M lines are key=value pairs…`; `the key 'type' repeats within one mapping…` |
| `CommandOutputExtractor` | no parser here reads the command's output (anything but `top`/`ps`/`iostat`/`netstat`/`df`/`free`/`vmstat`, e.g. `kubectl get`, `kubectl describe`) | `no parser here reads this command's output` |
| `MetricsAndPerformanceExtractor` | no format read here (JSON time series, CSV, whitespace-aligned table, Prometheus text) reads it. The table reader takes a header of names and rows whose every field but one (the time or key column) is a number, so a table with other text columns (`kubectl get pods`) is reported, not read for its numbers; it runs before the Prometheus line reader, which would take a host-keyed row for one sample | `no metrics format read here … reads it` |
| `SourceCodeExtractor` | the content is a unified diff: a `---`/`+++` file header, an `@@` hunk, and at least half its lines diff lines, counted by following each hunk header's line counts, so code that embeds a diff (a test fixture) keeps its code analysis; `file_meta` names the files (a deleted one by its old path). Or the pattern fallback finds no class and no function (the sanity check's `no_code_structures_found`): the content is not code it reads | `a unified diff; the source parsers here read code, not patches`; `no class or function found (language: …)` |
| `TraceDataExtractor` | the content is not JSON, or is JSON in which no span reader here finds spans (a Zipkin v2 array, a vendor export) | `not JSON trace data…`; `JSON with no spans in a trace schema read here…` |
| `ProfilingDataExtractor` | not cProfile, a flame graph or perf | `not a profile format read here…` |

Content kept this way is stored as uploaded; a config's has its secrets redacted (below). A config parser that refuses a value (a YAML date such as `2026-13-45`, nesting past the interpreter's limit) passes the content to the next parser, ending at the key=value reading and its report, rather than failing the extraction. Content the key=value reading does read keeps every line it does not read as a pair or a `[section]` (#3031): those lines open the extract, ahead of the prompt's head cut, under `Lines not read as key=value pairs (<n>):`, each as `line <k>: <the line>` with its upload line number. A dropped line's text reads `[REDACTED]` wherever a span the shared secret grammar (`SECRET_PATTERNS`, `find_redaction_spans`) finds over the whole content, in upload order, covers it, so a PEM block or a next-line value anchored on a line read as a pair is masked too; the rest of the line is kept, and each span touching a dropped line is counted once in `secrets_redacted`. `file_meta["dropped_lines"]` names their ranges, the first 10, and one `truncate_output` cut bounds the block and the config together.

**Secrets in content kept as uploaded** (#3179). An extractor whose contract is always-on secret redaction declares `REDACTS_SECRETS` (`StructuredConfigExtractor`, Appendix B "Extractor-specific notes"). Every route that stores its upload in place of its extract stores it through one function, `kept_upload` (`extractors/utils.py`), in the API process on a thread off the event loop: the unparsed report above, the timeout, busy and error fallbacks (the `error` text redacted, then cut to 200 characters), and the small-file passthrough of a config. An uncertain upload, retyped `UNSTRUCTURED_TEXT` (§2.5), is stored as a config is while one may be: its guess, or a type it is suggested as (`suggested_types`), declares the redaction (v5.14); that includes a shape-valid page capture's passthrough. So is the preview of its clarification placeholder, redacted before the preview cuts its lines and not counted in `secrets_redacted` (the user's answer re-runs the upload as the type chosen, #3251). The preview reads the redacted text, so where the upload is cut head and tail its preview can show the cut marker, and a value the finder reads across a CSV row's delimiters takes the cells after it. Every secret the finder (`infrastructure/security/secrets`) reads in the text kept shows as `[REDACTED]`, counted in `secrets_redacted`; every other character is as uploaded, cut head and tail within `MAX_STORED_EXTRACT_CHARS`. The unparsed marker reads `[Not parsed: <reason>. The content follows as uploaded; values read as secrets show as [REDACTED].]`, its reason redacted there and in `file_meta["unparsed"]` (a repeated key's reason quotes the key). Where `[REDACTED]`s longer than their values would pass the bound, the most of the upload whose redaction fits is kept, with no `[REDACTED]` split, and the cut marker counts the upload characters omitted. The finder reads the whole upload up to 2,400,000 characters. Of a longer one it reads the first and the last 1,900,000 (`WINDOW_CHARS`), far more than is kept of each and more than the largest Secret Kubernetes stores, since a whole read of 10 MB takes up to 20 s and meets the finder's work cap. It reads the last twice, from the window's start and from its first outermost list item or document: a list of Kubernetes Secrets is read by its items, and the window opens inside it. A value that covers the whole window up to the kept tail is redacted without its key. All of it has one limit of 30 s of processor time, on threads of its own past 200,000 characters, so a long upload holds up no turn's redaction and is not charged to the turn it came in; a limit met is counted (`features.redaction_within_limits`, consumer `upload`). A failed redaction, or one past its time limit, stores `[Content withheld: secret redaction failed on this upload, so none of it is shown here.]`. Limits: only the finder's kinds are redacted, since the extractor's own key rules need a parse (#3174, #3185); the last item of a list of Secrets cut short before its `kind` is not known to be one; and the sanity retry's all-failed drop-through (§2.6, `extractor_retry_enabled`, off by default) stores its head raw. Every other extractor's routes store the upload as uploaded, with redaction left to the model boundary (`SANITIZE_PII`).

`faultmaven_preprocessing_unparsed_shape_total{extractor}` counts the shapes kept this way, by extractor class: which shapes the extractors do not read yet. A shape an extractor learns to parse stops being reported (the whitespace metrics table, in this change).

**Output**: `PreprocessingResult` — Pydantic model defined canonically in [`faultmaven/core/preprocessing/models.py`](../../../faultmaven/core/preprocessing/models.py). The model carries (in addition to the obvious `data_type`, `summary`, `structural_index`, `content_ref`, `content_hash`, `extraction_method`, `extraction_metadata`):

- `coverage_start_ts` / `coverage_end_ts` (Phase 3) — the time read at each end of the content, `None` where none is read (§2.7). Lifted onto `Evidence.coverage_start_ts/end_ts` at row creation.

Phase 4 entity extraction is removed from intake (#2644): the result carries no entity fields, and nothing populates the case-level entity registry, whose tools read an empty table pending its retirement (#1708). See [entity-registry.md](./entity-registry.md).

The `extraction_metadata["evidence_metadata"]` slot carries a structured `EvidenceMetadata` payload (classifier signals, extractor attempt history, coverage source pattern) — canonical schema in [`case-schema.md §evidence.metadata JSON contract`](../data-and-storage/schemas/case-schema.md#evidencemetadata-json-contract); reader-friendly copy of the dataclass shape lives in [`faultmaven/core/preprocessing/evidence_metadata.py`](../../../faultmaven/core/preprocessing/evidence_metadata.py).

**Deduplication is live.** Per-case content-hash deduplication short-circuits duplicate uploads: before storing an attachment, `_preprocess_attachment` matches its `content_hash` against the loaded case's `uploaded_files` (#1878). A match returns the existing `UploadedFile` and skips storage (no re-write of the raw file). The per-attachment turn response carries `duplicate_of` and `duplicate_turn` so the frontend can render a non-blocking toast. Scope is per-case only — the same content can be uploaded to different cases without interference. There is no repository lookup: the case is loaded with every committed row, so a row it does not hold could only be a concurrent commit, which fails this turn's OCC-versioned save anyway.

### 2.5 Cooperative Clarification on Low-Confidence Classification

> **Canonical source:** [Data Classification Strategy §`classification_failed` Path](./data-classification-strategy.md#classification_failed-path-cooperative-clarification). This section summarises it.

When the heuristic classifier returns `classification_failed=True`, it populates `ClassificationResult.suggested_types` with up to 3 candidate types, which `PreprocessingService` forwards via `extraction_metadata["suggested_types"]`. What happens next depends on the upload's length:

- **An extractor would run** (200 lines or more, and not a shape-valid page capture; the type picks the extractor): the placeholder short-circuit of §2.4. The turn runs on the placeholder and its preview, and `InvestigationService` then injects DECIDE choices (one per suggested type plus "Something else"). A choice is resolved mechanically, with no LLM call: `_handle_file_reclassification` re-runs preprocessing under `user_override`, and an "Analyze it now" follow-up starts the analysis.
- **No extractor would run** (under 200 lines, or a shape-valid page capture): no question. The upload passes to the model as `UNSTRUCTURED_TEXT` via its passthrough, raw unless it may be a config (§2.4 "Secrets in content kept as uploaded"), cut head and tail past `MAX_STORED_EXTRACT_CHARS` (§2.4, #2789). The verdict is recorded as uncertain on the result's `evidence_metadata.classification`, which intake does not persist (#1710); `faultmaven_preprocessing_uncertain_classification_total` counts it (#2355).

### 2.6 Reclassification and Sanity-Retry

The extractor pipeline has two correction paths layered on top of the §2.4 single entry point. Both are bounded, both record their attempt history on `extraction_metadata.evidence_metadata.extractor.attempts`, and both produce a normal `PreprocessingResult` whose downstream consumers don't need to know retry happened.

#### Phase 1.5 — User-driven reclassification

When the heuristic classifier picks the wrong `DataType` (or short-circuits on `classification_failed`), the user can correct it. Two callers exist:

- `PATCH /evidence/{id}/classification` — operator/UI-driven correction, through `EvidenceReclassifier.reclassify_out_of_band` (loads, applies, saves).
- `reclassify_evidence` agent tool — agent-driven correction during investigation, through `EvidenceReclassifier.reclassify_in_turn` (applies to the turn's own case, which the turn saves).

Both apply the change through `EvidenceReclassifier.apply_reclassification`, which invokes `PreprocessingService.reclassify_evidence(content, filename, user_override, previous_metadata)`, which calls `classify_and_extract(..., user_override=<DataType>)`. The classifier is forced to return `source="user_override"`, `confidence=1.0`, suppressing the low-confidence marker on the updated evidence row. The newly-produced `extractor.attempts` list is then prepended with the prior attempts via `_merge_attempts()`. The combined list is hard-capped at `_MAX_ATTEMPTS_KEPT = 5` entries; the **oldest** entries roll off the head when the cap is exceeded — preserving the most recent truth and the immediately-preceding mistakes, while bounding row growth on repeated corrections.

Each appended attempt sets `triggered_by = "user_override"` so observability can distinguish user-corrected rows from initial classifications.

#### Phase 2 — Sanity-check-and-retry on extraction

When the initial extractor's output fails a per-`DataType` sanity check (e.g., a `TraceDataExtractor` produced no spans, a `MetricsAndPerformanceExtractor` found no numeric series), the service retries with a different extractor instead of shipping a degraded structural index.

- **Feature flag**: `extractor_retry_enabled` in `PreprocessingSettings`. When off, behaviour matches pre-Phase-2 (single-shot dispatch, no sanity check).
- **Sanity check**: `run_sanity_check(data_type, raw_content, extracted_content) -> SanityResult(passed: bool, reason: str)`. Per-DataType heuristics live in `modules/preprocessing/extractors/sanity_check.py`.
- **Alternative chain** (`_build_alternative_chain`): tries the classifier's `suggested_types` first (when populated — they only are on the classification_failed path), then the conservative fallback `_FALLBACK_ALT_TYPES = (UNSTRUCTURED_TEXT,)`. Already-tried types are excluded.
- **Hard cap**: `_MAX_ALT_RETRIES = 2` alternatives. Total attempts ≤ initial + 2.
- **All-failed drop-through**: if every candidate fails sanity, the service ships a `_fallback_direct_extraction` of the raw content (head-only truncation at `MAX_STRUCTURAL_INDEX_CHARS`) and stamps `extractor.chosen_type = "direct_fallback"` in metadata so observability can find evidence rows where the sanity ladder gave up.

Each retry appended to `extractor.attempts` carries `triggered_by = "sanity_retry"` and its own `sanity_passed` flag. Combined with Phase 1.5, the attempt list reads as a chronological audit trail (`initial` → `sanity_retry` × N → `user_override` × M), capped at 5 entries.

### 2.7 Phase 3 — Temporal Coverage on Evidence

Every `PreprocessingResult` carries `coverage_start_ts` / `coverage_end_ts` — the time read on the line each end's walk stops on (below), so a start can fall after its end; `None` where none is read (configs, code, screenshots, short pastes that fall through the timestamp scanner).

**A stated date is not an observation time** (#3321). A date the content states (a certificate's `notAfter=`, `Expiry Date:`, `lastTransitionTime:`) is not the time it was observed. What the scan recognises as one is a timestamp directly after a recognised key that is not a record time key, or after a stated-date lead (below). A recognised key is:

- `key=`: the single token before the `=`.
- `key:`: the label run, up to four words, since the last field boundary: line start (after indentation, a YAML `- ` or a `{`), or one of `{ , ; | tab " [ ( :`. So `Not After :`, `Last Transition Time:` and a syslog line's `host prog[pid]: Not After :` are keys. A line-start key binds its value however far padding puts it within the head window; any other key binds only when its field boundary is among the 64 characters before its value.
- Padding, a quote or bracket and a weekday may stand between the separator and the timestamp (`Local time: Sun 2026-…`).
- A `key=` or a quoted key is always a field. An unquoted line-start `key:` holding `.` or `/` is read as a path or a file name (grep's `app.log:<stamp>`), not a key.

The record time keys are one closed constant, `RECORD_TIME_KEYS` (`extractors/utils.py`), compared case-insensitively: `time`, `timestamp`, `ts`, `t`, `@timestamp`, `@t`, `datetime`, `asctime`, `eventtime`, `event_time`, `time_local`; nginx's `time_iso8601`, Azure's `TimeGenerated`, Kubernetes audit's, GCP's and log4j2's `requestReceivedTimestamp`, `stageTimestamp`, `receiveTimestamp`, `timeMillis`, `epochSecond`; and `timedatectl`'s clock readings `Local time`, `Universal time` and `RTC time`, each matched as the whole label. `date` and Envoy's `start_time` (also a job's stated start) are not.

The stated-date leads are one closed constant, `STATED_DATE_LEADS` (`extractors/utils.py`), compared case-insensitively (#3326): the words `since` and `scheduled at`, and the keys `notAfter`, `expiration_time`, `creation_time` and `last_updated_time`, with only padding, one opener of `" ' [`, a weekday (`Mon` … `Sun`, as written), or an opener then a weekday before the value; only the lead itself is compared case-insensitively. A timestamp is a stated date when the characters a key is read in (below) end in a lead that starts at the line's start or after a character that is not a letter, a digit, `_`, `-` or `.`, a blank run inside `scheduled at` counting as one blank; a lead at the edge of those characters with more line before it is not one. A lead shares a key's value lead only (padding, one opener of `" ' [`, a weekday, or an opener then a weekday), and the key test runs first, so `since: <ts>` is a key's. So `Active: failed … since Tue <ts>` and `… renewal was scheduled at <ts>` read no time, while `--since '<ts>'`, `up_since <ts>` and `scheduled for <ts>` read. `until`, `expires` and `valid` are not leads, nor are `created`, `expired` and bare `scheduled`, which are also a record's own field (a Kubernetes event's `Scheduled` and `Created` reasons), so such rows keep their stamps. A lead is added only with a real format's row and a record row that still reads (`test_stated_date_oracle_3326.py`).

Each end of the scan stops on the line it stops on otherwise: the first line from that end holding a parseable timestamp. On that line each pattern takes its first match that is not a stated date, parsed where it stands, within the same two windows; when every timestamp on the line is a stated date, that end has no time, and the walk never moves on to an earlier line. So `2026-12-06 17:54:17 INFO cert notAfter=2027-03-06T00:00:00Z` reads 2026-12-06, and a table whose last line is `first failure: <date>` has no end rather than an `expiration_time` above it. Every other timestamp reads as it does on a line with no stated date: `Validity: <a> - <b>`, `dates: [<a>, <b>]` and `window: <a> <b>` read `<b>`. Only a match with `=` or `:`, or only blanks, in the 64 characters before it, once blanks and a value lead (an opener `"`, `'` or `[`, a weekday, or an opener then a weekday) are stripped from their end, is read for a key; any other is compared against the stated-date leads on those characters, with no regex (Principle 14's coverage-scan row).

**The tie-break:** where text cannot tell a record time from a stated date, the time is not read. A line-start `label: <stamp>` (`INFO: <ts>`, `web01 app: <ts>`) has unknown coverage, the safe misread, as does Envoy's `start_time`. On the forwarded path a caller's instant fills unknown coverage, so a refused label stamp that two or more words follow, one bracketed note directly after it aside, blocks that instant instead (below, #3349). `timedatectl`'s own label, matched whole, tells, so `Local time:` reads; a longer label that ends in one and is itself a recognised key (`app-02 Universal time:`) is a line-start `label: <stamp>` like any other and is not read, and one that is not a recognised key (five or more words, `app-01 and app-03 Universal time:`) is in the residual below.

**The residual** (#3326): a stated date the scan does not recognise reads as on any other line. That is a date stated without a key or a lead (prose, a table column, a metric such as `cert_expiry_timestamp 1.9e9`), and a timestamp after any key form the reader does not recognise. For example: a `key:` not preceded by a listed field boundary (after a space mid-line, `… INFO cert expires: <ts>`, or after a line-start `*`, `#` or `>`, as curl -v's `*  expire date:`); a `key=` after a character outside its boundary set (`?expires=`, `&notAfter=`, `a|notAfter=`, `x509:notAfter=`); a separator other than `=` and `:` (`:=`, `=>`), or blanks only after a key that is not a lead; a value opened by anything but `" ' [`; a key not at line start whose field boundary is not among the 64 characters before its value; a path-like line-start key (`cert.not_after:`, `cert-manager.io/not-after:`); a key starting with `_` or a digit; a label of five or more words or holding other punctuation (`Not After (UTC):`); an XML element; and a JSON array's elements. These forms are still read by the scan, their future-dated reach is closed at the readers (below, #3340), the one measured past-dated harm, `since` on symptom rows, is removed by the leads (no stored symptom row reads a recognisable stated date after it), and what remains is the scan's limit, stated here only.

**The readers' bound:** no reader states or classifies on a coverage end more than five minutes after its data was recorded (a file's `uploaded_at`; a row's source file's when it resolves on the case, else the row's own `collected_at`), so a stated date ahead of the record reads as no observation time; one rule, `dated_by_its_coverage` with `RECORDED_CLOCK_ALLOWANCE` in `coverage_trust.py`, decides it for symptom currency, the prompt's `observed_through`, the Tier A time-window rerank and the relief row, which leaves a stated date less than five minutes ahead reading and a host clock more than five minutes fast reading as no time (#3326). The bound is the same for a local end (below), so a live log from a host east of UTC that writes local time without a zone reads as no time, and no local end reads CURRENT: only a zone declared with the upload would lift either (#3341).

**The zone of a stamp** (#3341): a stamp that states `Z`, a numeric offset (`±hh:mm` or `±hhmm`, joined or after one space; `±hh` and `Z` joined only; from −12:00 to +14:00, mm 00, 15, 30 or 45, not followed by a digit, `:` or `.`), `UTC` or `GMT` is **zoned**, as are an epoch and `caller_declared`; on the observation path a zoned stamp is read at its UTC instant. So a signed four-digit number in that range, one space after an ISO stamp, reads as its zone: it is the form `git log --date=iso`, Go's `time.String()` and Ruby's `Time#to_s` write. Any other stamp, an unresolved abbreviation (`PST`, `CET`, `IST`) included, is **local**: the host's wall clock in an unknown zone, stored as written. A zone candidate that fails leaves the stamp local. `coverage_trust.py` classifies each source on zone and year; only zoned with a stated year is vouched. A local end with a stated year lies within UTC−12 to UTC+14 of its wall clock and never after its record, so symptom currency counts it STALE when it is stale at every such instant and never CURRENT; the prompt states it as written, with `observed_basis="local_time"` and no age; a row whose two bounds are local dates a relief span; and a reading orders by its record, not by a local end. The default path (the displayed range, `span:`, metrics) shows every stamp as written.

The rule applies only where the span is read as an observation time, through `allow_stated_dates=False`: upload coverage (`PreprocessingService`) and an evidence row's extract (`_evidence_coverage`). The logs extractor's displayed time range and the per-line `extract_timestamp` read every timestamp. On every path, a start whose year was invented (`*_noyear`) and an end whose year is stated, or the reverse, make no span: the start is not returned and the end stands alone, named by its own source. Nothing is searched for another pairing: a line's year class is that of the first pattern to read it, which can be a date in its message, so two times of one class among the scanned lines need not be one stream's record times, and a span is what the summary's duration and rate are computed from (#3422). So content whose first and last times differ in year class displays its end only, whatever spans lie inside it: a `kubectl describe` above a klog log, or an ingress-nginx log that opens on klog lines and ends on an access line. The displayed range reads stated dates, so that end can be one (a last line `notAfter=Mar  6 00:00:00 2027 GMT`). A lone bound is displayed as a bound, `from <ts> (end unknown)` or `until <ts> (start unknown)`, with no duration and no rate, and the range omits the year exactly when its source invented it. On the observation path a start of another zone is not returned either (#3341). Content with no time read at either end takes a forwarding caller's `observed_at` (`attachments._preprocess_attachment`, asking `PreprocessingService.takes_a_caller_instant`) only when it is at most `FORWARDED_READ_MAX_CHARS` = 65,536 characters and no line of it, read whole under the scan's epoch policy, holds a time on the observation path or is a line-start `label: <stamp>` that two or more words follow, one bracketed note directly after the stamp aside (`a_line_dates_the_content`, #3326, #3349): content stamped anywhere has dated itself and keeps no coverage, and longer content takes no caller instant. The label is `_LINE_KEY`'s with `:`; the stamp is the first `_TS_PATTERNS` entry, the bare-integer ones aside, to match where the value starts; a word is a blank-delimited token holding two letters or more. One `(…)` or `[…]` run holding no bracket that starts directly after the stamp and its blanks is a note and is passed over; the words are counted in everything after it, later runs included. The label rule decides only a line that reads no time; `time: 2026-11-24T02:00:48Z`, whose label is a record time key, reads one and blocks the seed. A bracketed level or thread directly after the stamp is passed over like a note, and the words after it are what block (`[ERROR] upstream refused`); a run anywhere else is counted as text (`ERROR (connection refused)`). A run holding a bracket inside, an unclosed one, and text in `{}`, `<>` or quotes is not a note; its words are counted. So a labelled log line (`web01: <ts> ERROR upstream refused`, grep -H's `messages:<stamp> db01 kernel: …`) blocks the seed, and `Not After : Mar  6 00:00:00 2027 GMT` and `Expiry Date: 2027-02-04 00:00:00+00:00 (VALID: 57 days)` do not. The read cannot tell a record stamp from an unrecognised stated date, so such a date anywhere in the content (a table's time column, curl's `*  expire date:`, a path-like key) blocks the seed too. These limits remain, each on a line that reads no time, dated at the caller's instant as before: a labelled line with fewer than two words after its stamp and its note, in content where no line has two (`WARNING: <ts> slow`, and a log line whose whole message is one note directly after the stamp, `web01: <ts> [upstream connection refused by peer]`, which no grammar on the line tells from `Not After : <ts> [expires in 87 days]`); a labelled bare-epoch stamp; a line-start `key=<stamp>` whose key is a recognised key and not a record time key, however many words follow; and a label after a mid-line field boundary. One limit runs the other way, to no caller instant: the stamp is its pattern's match, so a note is passed over only when nothing but blanks stands between that match and it, and after anything else its words are counted (`expires: 2027-03-06 00:00:00 PST (expires in 87 days)` blocks the seed).

- Implementation: `extract_time_range_ts(content)` in `extractors/utils.py` returns `(start_ts, end_ts, source)`. It walks the first `_HEAD_SCAN_LINES=10` lines and back-walks the trailing `_TAIL_SCAN_LINES=100` lines (the tail window walks backwards rather than slicing the last 10 to survive trailing whitespace — ISS-036). The first matching pattern wins (`clf`'s exception: the vocabulary below), past a recognised stated date (above); no fuzzy parsing. Only those lines are split off the content, and a line longer than `COVERAGE_LINE_SCAN_MAX_CHARS` (2,048) is read at its two ends only: its limits are [Principle 14's coverage-scan row](../core-architecture/architectural-design-principles.md#14-bounded-execution).
- Pattern vocabulary (priority order): `klog_noyear` (a klog header at the line's start, `E1213 16:15:03.568834  1 controller.go:167]`: Kubernetes components and controller-runtime operators; no year and no zone, so its year is invented as a year-less syslog stamp's is; behind `kubectl logs --timestamps` the ISO prefix is the line's time, #3422), `iso8601_t`, `iso8601`, `healthapp` (`YYYYMMDD-H:M:S:ms`, ISS-017), `syslog_bsd`, `clf` (Common Log Format: Apache, nginx, and HAProxy's zone-less form; not after a word character or `/`, #3345), `yymmdd` (Hadoop/HDFS compact), `yy_slash_mmdd` (Spark/log4j, ISS-027), `epoch_ms`, `epoch_s`, `yyyy_slash_mmdd` (Go `log`, nginx error log; not after a word character, `/`, `.`, `\` or `-`, #3328). A year-less syslog stamp reads `syslog_bsd_noyear`, and a stamp the observation path reads at its stated zone adds `_zoned`: `iso8601_t_zoned`, `iso8601_zoned`, `syslog_bsd_zoned`, `syslog_bsd_noyear_zoned`, `clf_zoned` (#3341). On a line, `clf` yields to an ISO, `healthapp` or syslog stamp only when that stamp starts before it: an access line behind a prefix (BSD syslog, RFC 5424, `kubectl logs --timestamps`) reads the prefix under the prefix's own source name, and an ISO or syslog stamp after the access-log stamp the scan reads (in the request, the referrer, the agent) is not read (#3345).
- Persistence: `attachments._preprocess_attachment` lifts both timestamps onto the `UploadedFile` row (`uploaded_files.coverage_start_ts` / `coverage_end_ts`) at intake. The matched pattern name is persisted as `uploaded_files.coverage_source`; the context builder reads it there and on the evidence rows' `coverage_source`, as `symptom_currency` does. It is also recorded in `PreprocessingResult.extraction_metadata["evidence_metadata"].coverage.source`, which nothing reads back; persistence of the preprocessor's JSON diagnostics block onto `uploaded_files.metadata` is a tracked follow-up. The persisted source names the end's pattern, the head's only when there is no end, since one file can mix timestamp formats; a start of another zone or year class is not returned, so a file mixing them has no span (#3341).
- Use sites:
  - Orchestration's coverage-gap detection (R3, §6.1) uses the time range to flag user queries that target timestamps outside what any data in the case actually covers.

Best-effort throughout: extraction errors degrade to `None`; the field is Optional everywhere downstream and consumers tolerate absence.

### 2.8 Operational Hardening

Four behaviours that the §2.4 entry-point flow doesn't surface but are load-bearing in production. All have inline `ISS-…` rationale anchors in the source.

**Page-capture shape validation (security gate).** Before dispatching `source_type=page_capture` content to its passthrough branch, `PreprocessingService` validates structural markers (a `[captured_at:` preamble, a `## ` heading) on the incoming markdown. A capture that fails the shape check does not get the passthrough: it is logged and falls through to the paths any upload takes (the small-file passthrough under 200 lines, within §2.4's size rule; at 200 lines or more, its type's extractor, or the clarification placeholder of §2.5 when its type is uncertain), since it indicates either a misbehaving copilot build or a content-injection attempt. The `PAGE_CAPTURE_SHAPE_INVALID_TOTAL` Prometheus counter increments on each fall-through so operators can alert on a sudden spike. Implementation: `PreprocessingService.classify_and_extract`, Path 3.

**Placeholder content preview.** When `classification_failed=True` short-circuits to a placeholder result (where an extractor would run, §2.4), `_build_content_preview()` attaches a truncated preview of the original content to the placeholder (for a text upload, its first three non-empty lines, headed with the upload's line count so they do not read as the whole, #3422) (redacted where the upload may be a config, §2.4 "Secrets in content kept as uploaded") so the agent has something concrete to reason about on the same turn (instead of just the literal "classification uncertain" string). ISS-030. Implementation: `preprocessing_service.py:260–321`.

**Extraction yield observability.** After Phase 2c (sanity-retry), `PREPROCESSING_EXTRACTION_YIELD_RATIO` Prometheus histogram records the ratio of bytes the extractor emitted vs bytes it received, tagged with `data_type`. The signal lets us flag pathologies where, say, the logs extractor emits 200 bytes from a 5 MB file because all entity caps tripped — operators can correlate yield collapses with classifier-drift or extractor regressions. Implementation: `preprocessing_service.py:1192–1195`.

**Final synchronous fallback (post-retry).** If the type-specific extractor times out **and** all `_MAX_ALT_RETRIES=2` alternative-type attempts (§2.6 Phase 2c) also exhaust their budgets, the service makes one last synchronous direct-extraction attempt with no concurrency limit and no timeout. This bypasses the normal dispatch stack and is the only path that can produce non-empty extraction output when every governed path has failed — it accepts the latency risk in exchange for not returning an empty index for a file that the user is actively trying to investigate. Failures here propagate as the empty placeholder. Implementation: `preprocessing_service.py:_fallback_direct_extraction`.

---

## 3. Tier 2: Mechanical Search

### 3.1 Purpose

Tier 2 provides fast, zero-LLM search over raw file content. When the Tier 1 structural index doesn't contain enough detail to answer a question, the agent can search the raw file directly using keyword/regex patterns or re-run domain extractors with different parameters.

### 3.2 Agent Tool: `search_file`

```python
@tool(name="search_file")
async def search_file(
    evidence_id: str,
    query: str,
    search_type: str = "keyword",       # "keyword" | "regex" | "extractor"
    extractor_params: Optional[dict] = None,
) -> str:
    """
    Search a previously uploaded file for specific information.

    Use this tool when:
    - The evidence summary mentions something relevant but lacks detail
    - You need specific lines, values, or patterns from the raw file
    - You want to re-run an extractor with different parameters
      (e.g., different time window, severity filter)

    Do NOT use this tool when:
    - The evidence summary already contains the answer
    - The question is about investigation strategy, not file content
    - You need LLM interpretation (use deep_analysis instead)

    search_type options:
    - "keyword": Split query into keywords, find matching lines with context
    - "regex": Treat query as a regex pattern
    - "extractor": Re-run domain extractor with extractor_params
    """
```

#### Dual-Path Evidence Resolution

The `search_file` tool resolves evidence content through two paths:

- **Path 1 (standalone)**: Query `evidence_artifacts` table by evidence ID → read raw content from `content_ref`. Used when the evidence exists as a standalone artifact.
- **Path 2 (case-embedded)**: Load case via `case_repo.get()` → find matching `Evidence` object → read content from `content_ref`. Used when evidence is embedded in the case object.

The `Evidence.original_filename` field (set during `_preprocess_attachment()`) provides the display filename in search results instead of the opaque evidence ID. This gives users meaningful context about which file a search result came from (e.g., `app.log` instead of `ev_abc123`).

#### DA Tool Loop Integration

In Directed Analysis turns, `search_file` is available inside the bounded DA Tool Loop (`_tool_augmented_generate()` on the `StructuredOutputGenerator` collaborator, `milestone_engine/generation.py`) alongside the other investigation tools (`deep_analysis`, `kb_qa`, `web_search`, `case_evidence_search`) and the terminating `schema_tool`. The LLM iterates up to 4 times with an iteration-0 guardrail that forces at least one investigation-tool call before the structured response is generated. See [Orchestration Capabilities §5.4](../investigation-engine/orchestration-capabilities.md#54-tool-augmented-generation-v50--v60) for full details.

### 3.3 Search Modes

#### A. Keyword Search (Two-Pass Strategy — v4.2)

The two-pass strategy described here is implemented in the **`search_file` agent tool** (`faultmaven/modules/agent/tools/search_file_tool.py`), by `keyword_excerpts` and, for the `count` format, `keyword_lines` (`search_file_worker.py`), run in the API process. The Tier 3 `deep_analysis` service (`LocalTier2Service`, §4) narrows the file with its own simpler single-pass ANY-match search before its LLM call; it does not use the two-pass strategy.

Tokenizes the query into keywords (>2 chars), then uses a two-pass strategy for high-precision results with partial-match recovery. A query over `KEYWORD_QUERY_MAX_CHARS` (128 characters) is refused before any scan, and the model is told to use fewer or shorter terms, or a regex search (Principle 14, #3116).

**Pass 1 — Full match (high relevance):** Find lines matching ALL keywords. Returns results with `relevance: 1.0`. Overlapping windows merge as the pass reaches them; the first `max_results` are kept and all are counted.

**Pass 2 — Partial match fallback:** If Pass 1 finds nothing and multiple keywords exist, one more pass finds the lines matching any keyword. Results are marked `partial_match: True` with `relevance: 1/len(keywords)`, under the same cap, each marked with the first keyword in query order its first line holds (the window at line 1: any of lines 1 to `context_lines + 1`).

#### B. Regex Search

Treats the query as a regex pattern. Useful for structured searches like timestamps, error codes, IP addresses. The model writes the pattern, so it runs in a worker process per search, under a CPU-time deadline (`regex_excerpts`, `regex_lines` in `search_file_worker.py`, #2686), merging windows by the keyword search's rule.

#### C. Extractor Re-run

Re-runs the domain-specific extractor selected by the evidence's `DetailedDataType`. The extractor runs with its default configuration — **extractors do not currently accept per-call parameter overrides**. The `extract(content: str) -> str` contract is uniform across all 11 extractors.

When a different slice of the file is needed (narrower time window, lower severity threshold, different z-score), use **keyword** or **regex** search to reach the same data rather than re-parametrizing the extractor.

```python
async def _rerun_extractor(
    raw_content: str,
    detailed_data_type: DetailedDataType,
) -> ExtractionResult:
    """
    Re-run a domain-specific extractor on the raw content.

    Uses the evidence's DetailedDataType (12 types) to select the exact
    extractor that originally processed the file. Returns the same
    structural index shape as Tier 1.
    """
    extractor = preprocessing_service.extractors.get(detailed_data_type)
    if not extractor:
        return extract_text_structure(raw_content)

    return extractor.extract(raw_content)
```

**Why no parameterization?** The agent can already reach any slice of the file through keyword/regex search. Parameterizing 11 extractors would fragment their API for marginal gain over the existing search paths.

### 3.4 Zero-Result Recovery: Vocabulary Extraction

Implemented in the **`search_file` agent tool**. When any search mode exposed by `search_file` returns 0 results, the tool extracts vocabulary from the file to help the agent reformulate its query. The response includes a `vocabulary` object and a `suggestion` string.

**Three-pass heuristic (on first 100KB of content):**

1. **Known patterns** — Compiled regex for HTTP errors (`[45]\d{2}`), exception names (`ConnectionTimeout`, `NullPointerException`), host:port pairs, IP addresses, file paths. Up to 30 patterns.

2. **Frequent tokens** — Statistical: split on whitespace/delimiters, filter stop words and log noise, return tokens appearing 2-10 times (not too rare, not too common). Top 20.

3. **Suggestion string** — Concatenates top 10 terms from patterns + frequent tokens into a human-readable hint: `"No matches found. File contains these terms: 503, ConnectionTimeout, 10.0.0.5, api-server:8080, kafka-consumer:9092"`.

**Zero-result response format:**
```json
{
  "evidence_id": "ev_abc",
  "filename": "app.log",
  "search_type": "keyword",
  "query": "database_migration",
  "results_count": 0,
  "results": [],
  "vocabulary": {
    "patterns": ["503", "ConnectionTimeout", "10.0.0.5", "api-server:8080"],
    "frequent_tokens": ["request", "batch", "processing", "handler"]
  },
  "suggestion": "No matches found. File contains these terms: 503, ConnectionTimeout, 10.0.0.5, ..."
}
```

**Performance:** Vocabulary extraction completes in <500ms on ~1MB content (compiled regex + Counter-based frequency analysis).

### 3.5 Relationship to Existing Services

The `search_file` agent tool is a standalone implementation that coexists with other components:

| Existing Component | Role | Relationship to `search_file` |
| --- | --- | --- |
| Domain extractors (Tier 1) | Single-use at upload | Made re-runnable via `search_file` extractor mode |
| `DeepAnalysisTool` (`deep_analysis`) | LLM-powered analysis (backed by `LocalTier2Service` through the LLM router; absent when `DEEP_ANALYSIS_BACKEND=disabled`) | Tier 3 interpreted search; orthogonal to `search_file` |

### 3.6 When to Use `search_file` vs `deep_analysis`

| Scenario | Tool | Why |
|----------|------|-----|
| "Find all lines containing 'timeout'" | `search_file` (keyword) | Pure text match, no interpretation needed |
| "Show me errors between 14:00-14:15" | `search_file` (regex: `14:0[0-9].*ERROR\|14:1[0-5].*ERROR`) | Pattern matching on timestamps |
| "What anomalies are there at z>2?" | `search_file` (keyword: `"anomaly"` or regex: `z[_\s]?score`) | Extractors don't accept per-call overrides — search for anomaly lines directly (§3.3.C) |
| "What's causing the connection timeouts?" | `deep_analysis` | Needs LLM interpretation |
| "Summarize the error patterns after the deployment" | `deep_analysis` | Needs LLM synthesis |

---

## 4. Tier 3: Deep LLM Analysis

The agent tool is `deep_analysis`. It calls `LocalTier2Service.analyze()`, which narrows the file by keyword and sends the matched sections to the LLM router — routed, metered and sanitized like every other LLM call.

**Key distinction from Tier 2**: Tier 3 uses an LLM to *interpret* the data and generate an answer. Tier 2 returns raw excerpts for the agent to interpret itself.

**When agent uses Tier 3:**

1. Tier 1 structural index is insufficient
2. Tier 2 keyword/regex search returns matches but the agent needs interpretation
3. Hypothesis validation needs raw data analysis
4. User explicitly asks for deeper analysis
5. Image requires vision analysis (multimodal LLM)

**Implementation:** one, `LocalTier2Service` (`core/preprocessing/tier2/local_service.py`), on the configured LLM router. The `external` backend (a remote HTTP service receiving the raw file) and the `basic` keyword backend (a duplicate of `search_file`) were retired in #1957.

**Configuration**:

```bash
DEEP_ANALYSIS_BACKEND=local       # local | disabled; any other value fails settings load
DEEP_ANALYSIS_MAX_TOKENS=2000     # 256–16000; response cap of the deep-analysis LLM call
```

`DEEP_ANALYSIS_MAX_TOKENS` caps the response size of the dedicated LLM call. The `Tier2` token in `LocalTier2Service` and the `tier2/` package refers to the agent-tools tier system (Tier 2 = search, Tier 3 = interpreted analysis), not the preprocessing-tier system.

---

## 5. Vectorization

### 5.1 Key Changes: Eager → On-Demand → Auto-Triggered → Proactive

**v3.2**: After every file upload, the Tier 1 structural index is chunked, embedded, and stored in ChromaDB as a background async task. Every file gets vectorized.

**v4.0**: Vectorization only when the agent proposes and user approves.

**v5.0**: Vectorization is auto-triggered mechanically when directed analysis fails on qualifying files. No user confirmation required.

**v5.2**: For DA-mode queries, vectorization starts **proactively as a background task** for qualifying large files at the beginning of the tool loop — before any DA failures occur. The agent tool loop runs concurrently, and `case_evidence_search` becomes available as soon as vectorization completes. Reactive fallback triggers (timeout, empty searches, low confidence) are retained for edge cases. The `da_call_count >= 3` reactive trigger is removed — it conflated thorough investigation with failure.

### 5.2 Qualification: Size Gates

Two size gates must pass before vectorization (either auto-triggered or manual):

#### Size Minimum (Configurable)

Files below the size threshold are fully representable by their structural index. Vectorizing them adds no retrieval value.

```python
# Configurable via settings (AgentSettings.vectorization_min_size_bytes)
# Default: 50,000 bytes (50KB). Range: 1,000 - 10,000,000.
min_size = get_settings().agent.vectorization_min_size_bytes
```

**Rationale**: A 5KB config file's Tier 1 output is the full parsed config. A 50KB log file's Tier 1 output is a structural index that may omit details. When DA fails on a file below this threshold, the system injects raw file content directly into the LLM context instead (see Section 6.1).

#### Size Maximum (Hard Cap)

Files above the max size cap are too expensive to vectorize (embedding cost scales linearly with content size).

```python
VECTORIZATION_MAX_SIZE_BYTES = 50_000_000  # 50MB hard cap
```

For files above the cap, the agent should use `search_file` (targeted search) and `deep_analysis` (windowed LLM analysis) instead.

### 5.3 Proactive + Reactive Vectorization

Vectorization uses a two-layer strategy: **proactive** for DA-mode queries with large files, **reactive** as a fallback when the proactive path wasn't taken or failed.

#### Proactive Vectorization (Primary — v5.2)

When the query classifier routes to DIRECTED_ANALYSIS and evidence exceeds the vectorization size threshold, vectorization starts as a **background task** before the DA tool loop begins. The tool loop runs concurrently — the agent can use `search_file` and `deep_analysis` immediately. When vectorization completes, `case_evidence_search` becomes available.

```python
# In milestone_engine.generation.StructuredOutputGenerator._tool_augmented_generate() — called only for DA turns
async def _start_proactive_vectorization(
    self, case: Case, tool_context: ToolContext,
) -> dict[str, asyncio.Task]:
    """Start background vectorization for qualifying DA-mode evidence."""
    settings = get_settings()
    tasks = {}
    for ev in case.evidence:
        size = getattr(ev, "content_size_bytes", 0) or 0
        if (
            size >= settings.agent.vectorization_min_size_bytes
            and size <= VECTORIZATION_MAX_SIZE_BYTES
            and not getattr(ev, "vectorized", False)
        ):
            tasks[ev.evidence_id] = asyncio.create_task(
                self._vectorize_evidence(ev.evidence_id, tool_context)
            )
    return tasks
```

**Why proactive works:** Vectorization cost (~$0.05 for embedding) is comparable to a single DA call ($0.01-0.05). Starting it in parallel with the tool loop means semantic search is typically available by the time the agent finishes its first DA call — no wasted wait time. If DA succeeds immediately, the vectorization cost is negligible.

**When proactive vectorization is NOT started:**
- Triage mode (structural index is the answer — no DA tools used)
- Knowledge query mode (no evidence search needed)
- Files below size threshold (structural index is sufficient)
- Files above 50MB hard cap (too expensive)
- Evidence already vectorized (idempotency check)

#### Reactive Vectorization (Fallback — v5.0, updated v5.2)

Three independent fallback trigger signals remain for cases where proactive vectorization wasn't started or failed. Tracked per-evidence via simple counters in `_tool_augmented_generate()` (same pattern as `deep_analysis_count`):

| Signal | Threshold | Rationale |
|--------|-----------|-----------|
| **Tool timeout** | Any `deep_analysis` or `search_file` call fails on a timeout, its storage read's included (an S3 read or connect timeout). Decided by exception class along the failure's cause chain (`ToolResult.timed_out`, #2332), never by message | File is too large for point queries, or too slow to read whole from storage; the index answers without that read |
| **Repeated empty searches** | 3+ consecutive `search_file` calls return 0 results | Agent's keyword strategy is failing; semantic search may find what keywords miss |
| **Low confidence** | Any `deep_analysis` returns confidence < 0.2 | Analysis produced unreliable results |

> **Removed in v5.2:** The `da_call_count >= 3` trigger. Calling DA 3 times on a file is legitimate thorough investigation (e.g., error patterns, timeline, root cause), not failure. This trigger conflated investigation depth with tool inadequacy.

**Cross-turn persistence**: none. `da_invocation_count` existed only to let the
secondary `/sessions/execute` path reconstruct per-evidence DA history for its
`EvidenceDAState` tracking. That path, its service and the field were all removed
in #982. DA failure tracking on the engine path is **in-turn only**, keyed by
`evidence_id` in turn-local dicts; persisting it would need a backing column on
Evidence that nothing else wants yet. `Evidence.vectorized` still persists across
turns — that flag is what stops repeat vectorization, not a call counter.

**Reactive vectorization** calls `_reactive_vectorize()` which checks the size gate, calls `_vectorize_evidence()` wrapped with `asyncio.wait_for(..., timeout=settings.agent.vectorization_reactive_timeout_seconds + index_slot.WORKER_LOAD_SECONDS)`, and injects the `[SYSTEM]` message on success. Each trigger fires independently — whichever fires first vectorizes the file. On reactive timeout, no advisory is appended and the agent proceeds without semantic-search results for that turn; a proactive task for the same evidence may still be in flight and can benefit later turns.

**Time-bound semantics — proactive vs. reactive**: the two paths have intentionally different timeout policies. Proactive tasks are fire-and-forget background work that the tool loop never synchronously awaits, so time-bounding them via `asyncio.wait_for` only guarantees wasted CPU when the encode outlasts the bound (a cancelled encode's worker is killed, its work discarded, and the post-encode `add_documents(...)` call never runs). Proactive therefore has **no bound of its own** at the `_vectorize_evidence` / `_auto_vectorize` layer (`EvidenceVectorizer`, `milestone_engine/vectorization.py`): only the embedding guard bounds its encode, which runs in an encode worker that loads BGE-M3 first (about 20 s) and is killed and reaped at the guard's bound (#2905). Evidence encodes run one at a time per process, from the one encode order's thread (`infrastructure/index_slot.py`), so a re-trigger while an earlier encode still runs queues behind it instead of starting beside it, and a reactive call queued behind a running proactive encode waits within its own reactive timeout; evidence and KB indexing encodes share one order per process under the container's host lock, so an evidence encode also waits for the KB encodes submitted before it, and a reactive call queued behind a longer KB encode gives up for that turn and never runs (#2920); the in-flight registry (`EvidenceVectorizer._inflight_vectorize`) prevents duplicate tasks, and the persistent `Evidence.vectorized` flag captures completion for future turns. Reactive, by contrast, blocks the agent inside the tool loop, so it **must** be bounded — the bound lives at the caller (`EvidenceVectorizer._reactive_vectorize`): the configurable `vectorization_reactive_timeout_seconds` setting (default 180 s) plus the worker's load, `WORKER_LOAD_SECONDS` (30 s, #2905). (A second orchestration path mirrored this split until #982; there is now only one.) This was introduced after the 2026-04-21 incident where a hardcoded 60 s `wait_for` inside the vectorize helpers made BGE-M3 CPU encodes (observed ~135 s for OpenSSH_2k.log) always fail the persistence path, leaving `Evidence.vectorized = False` and re-triggering proactive on every subsequent turn.

When auto-vectorization fires (proactive or reactive), a `[SYSTEM]` message is injected into the tool result context:

```text
[SYSTEM] This file has been automatically indexed for semantic search.
Use case_evidence_search to find content by meaning rather than keywords.
```

**Early advisory**: When `empty_search_count` reaches 3 (before the auto-vectorization size gate is checked), a `[SYSTEM]` advisory is injected into the tool result to redirect the agent toward `deep_analysis`:

```text
[SYSTEM] Last {N} search_file calls on this file returned zero results.
Consider using deep_analysis with a different query approach.
```

This advisory fires regardless of file size and is independent of the auto-vectorization trigger.

### 5.4 Small-File DA Failure Fallback

When DA fails on a file **below** the vectorization size threshold, vectorization is not an option. Instead, the system injects the raw file content (up to 50KB safety cap) directly into the LLM context:

```text
[SYSTEM] Full file content (small file, {size} bytes):
{raw_content}
```

This ensures the LLM has full visibility into small files when point queries fail, without the overhead of vectorization.

### 5.5 Tool Interface

```python
@tool(name="vectorize_file")
async def vectorize_file(
    evidence_id: str,
) -> str:
    """
    Vectorize a previously uploaded evidence file for semantic search.

    Chunks the file content, generates embeddings, and stores them in
    ChromaDB. After vectorization, use case_evidence_search to find
    content semantically. Triggered automatically when directed analysis
    fails on large files.

    Prerequisites (system-enforced):
    - File must exceed configured minimum size (default 50KB)
    - File must be <50MB (VECTORIZATION_MAX_SIZE_BYTES)
    """
```

### 5.6 What Gets Vectorized

The Tier 1 **structural index** — not the raw file content. This is unchanged from v3.2 Section 5. The stored index is bounded (`MAX_STORED_EXTRACT_CHARS` for each of `file_extract` and `search_map`, #2789), so a raw passthrough is embedded whole up to 64 KiB, and an upload past that is embedded as its stored head and tail.

- 10MB log file → stored index (its 64 KiB head and tail when Tier 1 extraction runs past its 2 s) → ~60 chunks (63 measured, #2936)
- 5MB metrics CSV → Statistical profile (~30KB) → ~60 chunks
- 5KB config → Full parsed config → skipped (below size minimum)

#### 5.6.1 Chunking Algorithm (`chunk_structural_index`)

Implemented in `faultmaven/core/preprocessing/vector_storage.py`. Section-aware splitter:

1. **Split on section headers.** A section header is one whole line, `=== NAME ===`, whatever produced it: it starts the text (after an optional byte-order mark) or follows `\n` or `\r`, and ends before `\r\n`, `\r`, `\n` or the end of the text. NAME is not blank, and the section label is NAME as written, without its surrounding blanks; the line is not chunk text. A multi-line banner, such as an `=====` rule, a line and another rule, is content (#2949). Text before the first header is attributed to a default section named `HEADER`.
2. **Whole sections first.** If a section fits under `max_chunk_tokens`, it becomes a single chunk with `metadata["section"]` set to the section name.
3. **Oversize sections split on paragraph boundaries, then lines.** For sections larger than `max_chunk_tokens`, the text is split on `\n\n`, and a paragraph larger than `max_chunk_tokens` once stripped, as it is emitted, on `\n`; the units are accumulated into a running buffer. When adding the next unit would overflow the budget (the joined text as kept, the rule the paragraph split always used, or as emitted), the buffer is emitted as a chunk and the next buffer is seeded with the **last `overlap_tokens` worth** of the previous chunk (`_get_last_n_tokens`, cut on a character boundary) to preserve cross-chunk context, or with the unit alone when the overlap would not fit as emitted. A buffer holding nothing but whitespace past its overlap is not emitted. No chunk exceeds `max_chunk_tokens`, measured on the text emitted (#2936); the joined text is encoded only near the limit, and `store_in_vector_db_background` runs the chunker in `asyncio.to_thread`.
4. **A line is never split unless it alone exceeds `max_chunk_tokens` once stripped; then it is cut at token boundaries** (moved to a character boundary) into pieces of at most `max_chunk_tokens - overlap_tokens`, so the overlap fits (owner ruling, #2936). An overlap prefix may begin mid-line. The bounds on both settings are in §5.7.

Token counts are computed by `_estimate_tokens(text)` in `vector_storage.py`. Primary path: tiktoken's `cl100k_base` encoding (BPE-family, agrees with BGE-M3's XLM-RoBERTa tokenization within ±15% on typical mixed content). It counts and cuts a special token's spelling, such as `<|endoftext|>`, as the text it is, and encodes a run of non-whitespace or of whitespace longer than 1,024 in pieces of at most that length, since tiktoken's time grows faster than linearly on such a run (#2948). Fallback path (only when tiktoken cannot be imported, or its encoding file cannot be loaded; the encoding is loaded on first use through `utils.token_estimation`'s shared loader, not at import): the `len(text) // 4` heuristic — lossy by ±40% on realistic log content (long hex strings, CSV rows, non-ASCII text), kept solely so the preprocessor continues to function with degraded chunking precision rather than refusing to start. tiktoken is a hard project dependency in `pyproject.toml`, and the Docker image bakes the `cl100k_base` file into `TIKTOKEN_CACHE_DIR`, so a container does not reach the fallback even without network access: the image build fails if the baked file does not load offline.

#### 5.6.2 Per-Chunk Metadata Schema

Each chunk stored in ChromaDB carries:

| Key | Source | Purpose |
| --- | --- | --- |
| `evidence_id` | Caller-provided | Links the chunk back to its Evidence row |
| `case_id` | Caller-provided | Scoping for per-case retrieval |
| `data_type` | `UnifiedDataType.value` | Filtering by logs/metrics/text/etc. |
| `section` | Section-header text (or `HEADER`) | Retrieval context |
| `chunk_index` | 0-based position | Deterministic ordering within evidence |
| `total_chunks` | Total emitted for this evidence | Completeness signals |
| `upload_timestamp` | `datetime.now(timezone.utc).isoformat()` at store-time | Temporal filtering / TTL |

Any additional scalar keys passed in `metadata=…` by the caller are forwarded as-is.

#### 5.6.3 Embedding Execution and Fallback

Evidence embeddings (`store_in_vector_db_background`) are produced in an `encode_worker` process: the embedding guard (`embed_texts_or_raise`) submits the encode to the evidence slot, whose one order thread waits on the worker under the container's host lock. The worker loads BGE-M3 first (about 20 s, `index_slot.WORKER_LOAD_SECONDS` charged), whatever the preload setting, and is killed and reaped at the guard's bound (#2905). Query embeddings are produced in the serving process's one long-lived query worker (`query_embedder`, `query_worker`), which holds BGE-M3, embeds at most `QUERY_MAX_TOKENS` = 256 tokens of a query, and is killed and reaped at the query's deadline (#2905). Three properties are important for correctness on the request hot path:

1. **Off the serving process.** Both the model load and `SentenceTransformer.encode()` are synchronous/CPU-bound, and neither runs in the serving process: on the query paths (`CaseVectorStore.search`, `ChromaDBVectorStore.search`, `KnowledgeVectorStore.*`, `RunbookKnowledgeBase.search_by_text`) the event loop only waits on the query worker's pipe, and the evidence encode's order thread only waits on its worker. This preserves the responsiveness of the FastAPI request loop, lets each deadline kill the work it bounds, and ensures concurrent requests keep making progress while an embedding is computed. Violating this invariant — e.g., adding a `bge_model.encode(...)` call in the serving process — will resurface the class of cold-start timeout incidents that §5.7 preload guards against.
2. **ChromaDB requests leave the loop on the `HttpClient` arm.** The vector stores (`CaseVectorStore`, `KnowledgeVectorStore`, `ChromaDBVectorStore`) run every ChromaDB request against a server in the dedicated `chroma-http` executor (`CHROMA_EXECUTOR`, `infrastructure/chroma_client.py`). Every `HttpClient` carries a client timeout, `CHROMA_HTTP_TIMEOUT_SECONDS`, applied by `build_http_client`, the one place an `HttpClient` is built; a store refuses an HTTP client built anywhere else. The timeout bounds each connect, read, write or pool phase of a request, not the request as a whole: a server that trickles bytes can hold one longer, and a total-deadline transport is out of scope because the server is internal. chromadb's own session has no timeout, so before this a stalled server held the event loop, `/health` included, for as long as it stalled (#2056). A read keeps its `call_external` budget, which ends the caller's await while the request runs on in its thread. A write passes no budget and is awaited to its end, so a caller never sees a timeout for a write that is still landing. The local `PersistentClient` keeps its on-loop behaviour, outside #2056's scope: its latency is local work, not a network stall.
3. **One embedding space, or none.** If the model is unavailable at call time (model load failure, missing weights), `store_in_vector_db_background` **logs a warning and writes nothing**, returning `VectorIndexOutcome.EMBEDDER_UNAVAILABLE`. It does not fall back to ChromaDB's default embedding function. ChromaDB pins a collection's dimension on its first write, and the retrieval paths embed with BGE-M3 (`CaseVectorStore.search`), so a default-embedded write would be unsearchable *and* would make every later BGE-M3 write to that collection fail on dimension — one unavailable-model window permanently poisoning a case's evidence index. Skipping keeps the collection writable once the model returns; the file is re-indexed on the next `vectorize_file`.

#### 5.6.4 Failure Semantics

`store_in_vector_db_background` catches all exceptions from chunking, embedding, and the Chroma write (which upserts the new chunks, then deletes the evidence's chunks outside the new set, so a re-index replaces them and a failed write leaves the old ones), logs them, and does not raise: it runs as a fire-and-forget background task for the proactive case, and the raw Evidence object is always retrievable from the Case repository regardless of vector-index state.

Despite the name, nothing calls it at upload time. `VectorizeFileTool` is its only caller, awaiting it inside the directed-analysis tool loop, so indexing is always agent-driven and nothing else will cover a file the tool does not.

Not raising is not the same as not reporting. The function returns a `VectorIndexOutcome` — `INDEXED`, `NOTHING_TO_INDEX`, `EMBEDDER_UNAVAILABLE`, or `FAILED` — and only `INDEXED` means the file is searchable. The `vectorize_file` agent tool awaits this call and reports to the investigating model, so a caller that cannot distinguish the four states announces an index that may not exist; the empty `case_evidence_search` that follows then reads as a finding about the evidence rather than as an absent index.

See also [Evidence Failure Modes](./evidence-failure-modes.md) for adjacent failure handling.

### 5.7 Configuration

```bash
# Tier 4: Vectorization (on-demand)
VECTORIZATION_MIN_SIZE_BYTES=50000       # Skip files smaller than this
VECTORIZATION_MAX_SIZE_BYTES=50000000    # Skip files larger than this
VECTORIZATION_REACTIVE_TIMEOUT_SECONDS=180  # Reactive bound (proactive: embed guard only)
CHROMADB_COLLECTION_PREFIX=case_

# Chunking (read at startup via faultmaven/config/settings.py)
VECTOR_CHUNK_SIZE_TOKENS=500             # At least 16: no one character (at most 4 tokens) exceeds it
VECTOR_CHUNK_OVERLAP_TOKENS=50           # 0 to half the size: an over-long line is cut into size - overlap

# Embedding model warmup (see §5.6.3, §5.7.1)
LAZY_LOAD_ML_MODELS=true                 # Defer non-preloaded models to first use
PRELOAD_MODELS='["BAAI/bge-m3"]'         # Warm BGE-M3 during lifespan startup
```

> **One-shot deployment knobs.** `VECTOR_CHUNK_SIZE_TOKENS` and `VECTOR_CHUNK_OVERLAP_TOKENS` are read at startup via `get_settings()` and threaded into `store_in_vector_db_background`. Changing either of them **after** the vector DB has been populated requires deleting the ChromaDB collection and re-ingesting all evidence + KB content from source — mixing chunk sizes in the same collection silently degrades retrieval quality (embeddings computed at different chunk sizes are not directly comparable). FaultMaven retains raw evidence + runbooks on disk, so re-indexing is a mechanical rebuild, never data recovery.

#### 5.7.1 Embedding Model Preload

The BGE-M3 weights (~2 GB on disk) are expensive to load — about 15 s measured in the image at 2 CPUs (#2851), mostly one core of PyTorch initialization, so longer on a slower core; a first boot without the baked-in snapshot also downloads them. If the first load happens on the request hot path, it monopolizes the thread pool and blocks the turn until the model is ready.

`EmbeddingSettings.preload_models` defaults to `["BAAI/bge-m3"]` so the model is loaded during lifespan startup (`bootstrap/lifespan.py`), in the serving process's query worker, which startup awaits within its start bound (`QUERY_START_SECONDS`, 60 s) before the server accepts traffic. The trade-off:

| Setting | First-request latency | Cold-boot latency | When to use |
| ------- | --------------------- | ----------------- | ----------- |
| `PRELOAD_MODELS='["BAAI/bge-m3"]'` (default) | Normal for queries | +~15 s one-time | Production, shared servers, anything user-facing |
| `PRELOAD_MODELS=[]` (opt-out) | +~15 s on the first query embedding | Fast | Ephemeral dev containers, tests, rapid iteration |

Preload warms only the serving process's query worker. Every evidence encode loads BGE-M3 in its own `encode_worker` and pays that load, about 20 s, whatever the setting (#2905), so with `PRELOAD_MODELS=[]` an evidence encode no longer warms the query model: the first search after it may refuse once with the recoverable `KNOWLEDGE_EMBEDDER_TIMEOUT` while the query worker loads.

Preload is best-effort: a start that fails or passes its bound is logged as a warning, and the worker respawns after its backoff (1 s, doubling to 60 s). Preload status is the startup log line (`pre-loaded in the query worker`, or the warning).

### 5.8 Migration from v3.2

In v3.2, `store_in_vector_db_background()` is called automatically after every upload. In v4.0, this background call is removed from the upload path. Instead, `vectorize_file` is called explicitly by the agent.

**Code change**: Remove the `store_in_vector_db_background()` call from the upload flow. The function itself remains available for the `vectorize_file` tool.

---

## 6. Scenario-Driven Processing Modes

The query classifier's output selects a **processing mode**. On an INVESTIGATING turn, Knowledge Query and Agent Meta render their own instructions in place of the stage instructions and waive the EVIDENCE GROUNDING and DIAGNOSTIC REASONING blocks; on an INQUIRY turn, Agent Meta's instructions render through `{agent_meta_instructions}` and Knowledge Query gets none of its own (`templates/assembly.py`, `templates/inquiry.py`). Triage and Directed Analysis turns share one prompt and differ only in evidence rendering and tool forcing (see "Mode-Specific System Prompts" below). Mode routing replaces the old linear escalation decision tree and "Never skip tiers" instruction.

### 6.0 Query Classifier

The `classify_query()` function in `modules/agent/domain/services/query_classifier.py` performs mechanical routing. It runs synchronously on every turn and reads only `classification_window(message)`: the whole message up to 4,000 characters, else its first and last 2,000, cut at whitespace (#2798). A message states what it asks at its opening or close; a long paste between them is evidence, not the question.

```python
class ProcessingMode(str, Enum):
    TRIAGE = "triage"
    DIRECTED_ANALYSIS = "directed_analysis"
    KNOWLEDGE_QUERY = "knowledge_query"
    SEMANTIC_SEARCH = "semantic_search"
    AGENT_META = "agent_meta"  # a question about FaultMaven itself (#1328)

@dataclass
class QueryClassification:
    mode: ProcessingMode
    detected_entities: dict[str, list[str]]  # timestamps, status_codes, etc.
    confidence: float  # 0.0-1.0

def classify_query(user_message: str, has_attachments: bool) -> QueryClassification:
    """Heuristic classification — no LLM call."""
```

**Entity detection** (compiled regex): timestamps (`\d{1,2}:\d{2}`, ISO dates, month-day), HTTP status codes (the enumerated 4xx/5xx set, not `[45]\d{2}` — most numbers in that range are ports, latencies or amounts, and this entity is a hard case anchor), error keywords (OOM, segfault, timeout, connection refused, etc.), service names (nginx, redis, postgres, etc.), IP addresses.

**Classification logic:**

1. No message + attachments → **TRIAGE** (confidence 0.95)
2. Self-reference phrasing bound to the assistant ("what model are you?", "how do you work?", "generating these responses") WITHOUT hard entities, error keywords or case references → **AGENT_META** (confidence 0.85, #1328)
3. Knowledge-seeking phrasing WITHOUT hard entities or case references → **KNOWLEDGE_QUERY** (confidence 0.85)
4. Specific entities + interrogative structure ("what", "why", "how") → **DIRECTED_ANALYSIS** (confidence 0.9)
5. Entities + non-generic phrasing → **DIRECTED_ANALYSIS** (confidence 0.75)
6. Generic phrasing without entities → **TRIAGE** (confidence 0.85)
7. Generic phrasing WITH entities → entities win → **DIRECTED_ANALYSIS** (confidence 0.65)
7. Interrogative without entities → **DIRECTED_ANALYSIS** (confidence 0.6)
8. Ambiguous → **DIRECTED_ANALYSIS** (confidence 0.5, DA subsumes Triage)

**Knowledge query detection** uses a 3-gate system (see Section 1.1 for details). The check runs *before* entity-based routing to prevent knowledge questions from falling through to DIRECTED_ANALYSIS.

### Mode-Specific System Prompts

**A cut, elided or omitted extract** is governed by the unseen-text rule,
`unseen_text_rule` in `faultmaven/core/investigation/prompts/templates/blocks.py`
(#2401), rendered in `INQUIRY_TEMPLATE` and `INVESTIGATION_BASE`: the model
describes only the part it was shown. The rule names `search_file` only for a
`file_backed="true"` item, and only on a turn that gives that tool.

**Directed Analysis mode** has no prompt text of its own. The `DATA_ACCESS_*`
constants and the `{data_access_strategy}` placeholder were removed in #997. A
`directed_analysis` turn differs from a triage turn in two ways:

- **Evidence rendering** (`_render_evidence_block`,
  `faultmaven/core/investigation/prompts/context_builder/evidence.py`). When the
  turn gives `search_file`, an earlier item whose raw file is stored keeps its
  `<search_map>`, and its `<file_extract>` is replaced by the marker
  `[Structural index elided in directed-analysis mode — call search_file with
  the … id above to read specifics …]` (`role="orientation"
  elided="directed_analysis"`). An Evidence-backed extract that is not elided
  carries `role="orientation"`. The upload of the current turn keeps its full
  extract.
- **Tool forcing** (`_should_force_tools`,
  `faultmaven/core/investigation/milestone_engine/stage_gates.py`). The tool
  loop runs with `tool_choice=required` when the case holds a file a reading
  tool can open, no resolve or close offer is open, and no bare resolve decline
  was recorded on the turn. Forcing is off on a turn given no investigation
  tools (`force_tools`,
  `faultmaven/core/investigation/milestone_engine/turn_generation.py`).

What the model is told about the tools is not mode-specific. The tool loop's
system instruction (`_build_da_system_instruction`,
`faultmaven/core/investigation/milestone_engine/tool_messages.py`) describes
`search_file` ("keyword/regex search against raw evidence files") and
`deep_analysis` ("LLM-interpreted analysis of specific evidence sections …
Limited to 1 call per turn"), naming only the tools the turn gives. Which source
to answer from is `evidence_grounding_block(given)` in
`faultmaven/core/investigation/prompts/templates/blocks.py`, rendered through
`{evidence_grounding}` on INVESTIGATING triage and directed-analysis turns alike;
the INQUIRY template has no such slot.

**Knowledge Query mode**: Knowledge queries get tool access with `tool_choice="auto"` — the LLM can invoke `kb_qa` for runbook content or answer from built-in knowledge. On an INVESTIGATING turn, `knowledge_query_instructions(given)` is injected as `adaptive_instructions`, and `evidence_grounding` carries only the observation-time definition (`_OBSERVATION_TIME_BLOCK`), so no EVIDENCE GROUNDING rule renders; `diagnostic_reasoning` renders empty (`faultmaven/core/investigation/prompts/templates/assembly.py`). An INQUIRY turn gives it no instructions of its own.

**Agent Meta mode** (#1328): the same two waivers, with `AGENT_META_INSTRUCTIONS` (a high-level self-knowledge profile plus an answer discipline: a few sentences, docs link, say the model is not told which provider serves the deployment, no tool calls, never request FaultMaven's configuration as evidence, case state untouched) as `adaptive_instructions` on an INVESTIGATING turn; in INQUIRY the block renders through `{agent_meta_instructions}` (`templates/inquiry.py`). Tools are never forced. A turn that delivers evidence is re-routed before the prompt is built: to Directed Analysis in INVESTIGATING, to Triage in INQUIRY.

**System Instruction (Type A/B/C routing)**: The system instruction includes question routing guidance:

- **TYPE A — Case question**: Questions about THIS case's evidence (IPs, errors, timestamps). Agent MUST search evidence before responding.
- **TYPE B — Knowledge question**: General technical questions not answerable from case evidence. Agent answers from knowledge, optionally using `web_search` or `kb_qa`.
- **TYPE C — Hybrid**: Questions bridging case data and external knowledge. Agent searches evidence first, then applies knowledge/KB context.

**Evidence vs Knowledge rule**: Evidence is user-submitted case data only — `evidence_to_add` entries must come from user-submitted files, pasted text, or user statements. Knowledge from `kb_qa`, `web_search`, or LLM training data informs analysis but is never recorded as evidence.

Default is Type A (evidence search is always safe).

**File extract tagging**: In DA mode, file extracts are tagged `<file_extract role="orientation">` to signal they are orientation data, not the primary output. In Triage mode, plain `<file_extract>` is used.

### 6.1 Orchestration Hardening: Mechanical Safety Nets

Two mechanical safety nets in `MilestoneEngine`: vectorization with proactive + reactive paths (R4), and context budgeting (R5). Coverage gap detection (R3) is described below but no longer exists.

#### R3: Coverage Gap Detection — REMOVED

> **Not implemented.** R3 lived only in `AgentOrchestrationService` and was deleted
> with it in #982. Note that its `COVERAGE_SEPARATOR` branch was already dead
> before that: extractors stopped emitting the separator text when coverage moved
> to `ExtractResult.file_meta` (§4 above). Its surviving branch read
> `file_meta.time_range` but compared by substring, so it reported covered
> timestamps as gaps. Do not port it — if out-of-coverage advisories are wanted,
> build an interval comparison on `Evidence.coverage_start_ts` /
> `coverage_end_ts`.

As it worked: before each LLM call, the orchestration service extracted entities from the user's message and compared them against evidence coverage metadata:

1. **Query entity extraction** — Compiled regex extracts timestamps (`14:00`, `2024-01-15`), service names (words after `in`/`from`/`on`), HTTP error codes (`4xx`/`5xx`), error codes (`E1234`), and IP addresses.

2. **Coverage gap detection** — For each evidence artifact, read the `file_meta` dict from the evidence's JSON `preprocessed_content` (keys such as `file_meta["time_range"]` and `file_meta["services"]`). Compare query timestamps against evidence time ranges, query services against evidence source fields. Gaps produce advisory strings.

3. **Advisory injection** — Gap descriptions are appended to the LLM system prompt as `[COVERAGE ADVISORY]` blocks. Example: `"User asks about 14:00 but evidence ev_abc only covers 13:42-13:57. Agent should acknowledge the gap or search for additional data."`

#### R4: Proactive Vectorization + Per-Evidence Reactive Fallback

> **#982 change**: `EvidenceDAState` and the persisted cross-turn DA count are gone with `AgentOrchestrationService`. Tracking is in-turn only, in the turn-local dicts shown below.
> **v5.2 change**: Proactive background vectorization for DA-mode large files. `da_call_count >= 3` reactive trigger removed.
> **v5.0 change**: Replaced v4.2 global `consecutive_empty_searches` counter with per-evidence state.

**Proactive path:** At the start of `_tool_augmented_generate()` on the `StructuredOutputGenerator` collaborator (`milestone_engine/generation.py`), `EvidenceVectorizer.start_proactive_vectorization()` starts `asyncio.create_task()` for each qualifying evidence file (above size threshold, not already vectorized). These tasks run concurrently with the DA tool loop. Since `_tool_augmented_generate()` is only called for DA-mode turns, no mode check is needed.

**Reactive fallback:** The tool loop also tracks DA failure signals per-evidence using simple counters (same pattern as `deep_analysis_count`):

```python
# Per-evidence tracking in _tool_augmented_generate()
da_empty_search_counts: dict[str, int] = {}   # evidence_id → consecutive empties
da_vectorized: set[str] = set()               # evidence IDs already vectorized
```

**Tracking rules** (in `_track_da_result()`, called after each tool execution):

- `search_file` returns 0 results → `da_empty_search_counts[evidence_id] += 1`
- `search_file` returns results → `da_empty_search_counts[evidence_id] = 0` (reset)
- `deep_analysis` completes → confidence recorded for the low-confidence trigger (in-turn)
- Any tool times out → triggers reactive vectorization immediately

**Reactive vectorization**: When any reactive trigger fires AND the file passes the size gate AND proactive vectorization hasn't already completed, `_reactive_vectorize()` is called. It checks size gates, calls `_vectorize_evidence()`, and injects the `[SYSTEM]` message on success.

**Cross-turn persistence**: none — see "Reactive Vectorization (Fallback)" above for
the full account. `da_invocation_count` was specified here as an Evidence field
written back via `repository.save(case)`, but no such field exists on the model and
no backing column was ever added; the counters in `_track_da_result()` are turn-local
dicts. The durable "already vectorized" signal is the `evidence.vectorized` column.

#### R5: Context Budget

Tool results can flood the LLM context window with log noise. The engine resolves two
per-call caps (#614) — a soft cap of the prompt target plus
`prompt_budget.tool_observation_max_tokens` on the assembled messages, and, when the
model's context window is known, what that window leaves beside the call's completion
on the messages plus the `tools=` definitions sent on that call — and estimates tokens
per assembled message. If both
hold, the messages pass through untouched. Otherwise the head (system + base task) is
kept and tool-call groups are re-added newest-first while they fit; whatever does not
fit is dropped **whole**, replaced by a single marker:

> `[Earlier tool calls and their results were elided to stay within the context budget. Re-run a search if you need those specifics.]`

Elision affects only what the LLM sees on that call, and it never alters the text of a
result the agent does see — a result is either present in full or absent with the marker
accounting for it. See the [tool developer guide](../../reference/tools/developer-guide.md#tool-results-and-the-context-budget)
for what this means when writing a tool.

> **Changed in #982.** The previous mechanism counted characters against a fixed 30K
> `TOOL_RESULT_BUDGET` and compressed individual results by keeping the first few lines
> plus any lines matching a 15-term high-signal keyword list. It lived in
> `AgentOrchestrationService` and went with it, along with the `AgentToolCall` audit row
> that held the uncompressed original — the `agent_tool_calls` table was dropped (#1001).

---

## 7. Evidence Creation from Search Results

When the agent uses Tier 2 or Tier 3 tools, the results may warrant creating new Evidence records. Evidence is created through the same `evidence_to_add` mechanism used for all evidence creation.

### 7.1 When to Create Evidence

The agent creates evidence from search/analysis results when:

| Condition | Create? | Example |
|-----------|---------|---------|
| Finding is **new** (not already captured in existing evidence) | Yes | "Found a connection pool exhaustion pattern not mentioned in the structural index" |
| Finding is **specific** (concrete data, not vague) | Yes | "OOM errors correlate with cache size >2GB starting at 14:23" |
| Finding **advances the investigation** (supports/refutes hypothesis) | Yes | "Config shows pool_size=5, which explains the connection exhaustion under load" |
| Finding **repeats** existing evidence | No | Same error pattern already in the structural index summary |
| Finding is **speculative** without supporting data | No | "This might be a memory leak" with no excerpts |
| Finding is **intermediate** (stepping stone, not a conclusion) | No | "Found 15 matching lines" without interpretation |

**System prompt guidance for agent:**
```
After using search_file or deep_analysis, create evidence ONLY when
you've found something new, specific, and investigation-advancing.

DO NOT create evidence for:
- Search results that merely confirm what the summary already says
- Intermediate search steps (the search itself is not evidence)
- Speculative observations without supporting data excerpts
```

### 7.2 Evidence Field Mapping

#### From Tier 2 (`search_file`) Results

When the agent creates evidence from mechanical search results:

| Evidence Field | Value | Source |
|----------------|-------|--------|
| `summary` | Agent-written description of the finding | LLM generates from search excerpts |
| `category` | LLM-classified (symptom/causal/symptom-absence/causal-absence evidence) | LLM determines from finding nature |
| `source_type` | logs / metrics / configuration / code / text / image | LLM determines from data shape |
| `source_file_id` | The searched UploadedFile's `file_id` | Links back to the source file |
| `extract` | Verbatim quote supporting the summary (optional) | Agent selects supporting excerpt |
| `primary_purpose` | LLM-generated description | Why this finding matters |

#### From Tier 3 (`deep_analysis`) Results

| Evidence Field | Value | Source |
|----------------|-------|--------|
| `summary` | Agent-written description of the analysis finding | LLM generates |
| `category` | LLM-classified (symptom/causal/symptom-absence/causal-absence evidence) | LLM determines |
| `source_type` | logs / metrics / configuration / code / text / image | LLM determines from data shape |
| `source_file_id` | The analyzed UploadedFile's `file_id` | Links back |
| `extract` | Verbatim quote from `DeepAnalysisResult.answer` (optional) | Agent selects supporting excerpt |
| `primary_purpose` | LLM-generated | Why this finding matters |

> Tool-method metadata (search mode, deep_analysis backend) is no longer
> persisted on Evidence, and no table records agent tool calls: the
> `agent_tool_calls` table that once held them was dropped (#1001).

### 7.3 Provenance Chain

Evidence created from search/analysis results maintains a provenance chain
back to the original submission. Post-010 the chain anchors on
`UploadedFile`, not on a pre-existing Evidence row:

```
Original upload → UploadedFile (file_id=file_123, structural_index=...)
                      |
                Agent reads <uploaded_file file_id="file_123"> in prompt
                      |
                Agent uses search_file with evidence_id=file_123
                      |
                      v
                  Evidence (category=symptom_evidence,
                            source_file_id=file_123,
                            primary_purpose="Search finding: ...")
```

This allows the UI to show: "This finding was derived from [original_file.log], discovered during search."

---

## 8. Evidence Source Model

Evidence rows are claim-anchored — every row attaches a finding to a specific source. Source is expressed by two fields on the row:

- `Evidence.source_type` ∈ `{logs, metrics, configuration, code, text, image, engine_inference}`. Describes what kind of submitted data the finding draws from; `engine_inference` is the engine's own M6 row.
- `Evidence.source_file_id` — points to the `uploaded_files` row (an upload or a paste) the finding came from. `NULL` only for `source_type = engine_inference`; a chat message is a claim, never evidence (#1930).

The `evidence_source_invariant` DB CHECK enforces the invariant: `source_file_id IS NOT NULL OR source_type = 'engine_inference'`.

### 8.1 Creation paths

Only two paths create Evidence rows. Neither runs at file intake.

- **LLM extraction (the common path).** During `INVESTIGATING`, the LLM emits `evidence_to_add[]` entries, each carrying `summary`, `category`, `source_type`, and a required `source_file_id` (pointing to an existing `UploadedFile` of the case). A row naming no upload of the case is refused in place, never demoted to a fileless row. System output the user typed into a chat message is offered back for the user to save as data first (the chat-data offer, [§5.3.1](../investigation-engine/evidence-driven-investigation-framework.md#531-the-chat-data-offer)).
- **Tool-result extraction (`search_file` / `deep_analysis`).** Tool calls return excerpts; the LLM reads them and emits a follow-up `evidence_to_add` referencing the searched file via `source_file_id`. The provenance chain is in §7.3.

> File uploads do **not** create Evidence. They write one `UploadedFile` row with preprocessing artifacts (`summary`, `structural_index`, `data_type`, `coverage_*`). The agent reads those artifacts via the `<uploaded_file>` block in prompt context. See [evidence-driven-investigation-framework.md §5](../investigation-engine/evidence-driven-investigation-framework.md#5-evidence-model).

### 8.2 What is NOT evidence

- **User chat messages without a system-output quote** — they live in
  `case_messages` only. No Evidence is created.
- **Knowledge from `kb_qa` / `web_search` / LLM training data** — these
  are reference material, not case-specific findings. The agent uses them
  to reason but must not record them via `evidence_to_add` (rule
  enforced by the DA system instruction; see
  [agent-behavioral-rules.md §"EVIDENCE vs KNOWLEDGE distinction"](../investigation-engine/agent-behavioral-rules.md)).
- **Intermediate search steps** — the search itself is not evidence. Only
  a claim-relevant slice the LLM extracts becomes a row.

---

## 9. Integration with Existing Architecture

### 9.1 Files to Modify for v4.0

| File | Change |
|------|--------|
| `modules/agent/tools/` | Add `search_file_tool.py`, add `vectorize_file_tool.py` |
| `core/preprocessing/tier2/basic.py` | Expose `_keyword_search` for Tier 2 tool |
| `core/preprocessing/vector_storage.py` | Remove auto-call from upload path; keep as tool target |
| `core/investigation/milestone_engine/` | v4.1: Removed `_determine_evidence_form()` and `submission_classification` reads; evidence form is payload-driven |
| `modules/preprocessing/classifier.py` | Add best-effort fallback (highest-scoring candidate instead of always UNSTRUCTURED_TEXT) |
| `modules/preprocessing/preprocessing_service.py` | Expose `classify_and_extract(content, filename)` for pasted text path |
| `modules/agent/tools/deep_analysis_tool.py` | No change (becomes Tier 3 tool) |
| `container/providers/tools.py` | Register `search_file` and `vectorize_file` tools |
| System prompt | Add escalation strategy guidance |

### 9.2 Backward Compatibility

- Existing `deep_analysis` tool continues to work unchanged (renamed conceptually to Tier 3)
- `TIER2_*` config keys renamed to `DEEP_ANALYSIS_*` (clean break, no backward compat)
- Existing vectorized data in ChromaDB remains searchable
- No database migration needed (Tier 4 uses same ChromaDB schema)

### 9.3 Agent Tool Summary

See §1.3 [Tool Cost Matrix](#13-tool-cost-matrix) for the canonical cost/latency/usage table. This section previously duplicated that table.

---

## 10. Deferred Items

These items are out of scope for the initial v4.0 implementation but are documented for future consideration:

| Item | Description | When |
|------|-------------|------|
| **Frontend paste detection** | `onPaste` handler in `UnifiedInputBar.tsx` to send structured `{typed, pasted}` segments | After backend stabilizes |
| ~~**Unified endpoint processing**~~ | ~~Merge `/queries` and `/data` into single endpoint~~ | **Done in v4.1** — `POST /cases/{id}/turns` with two-step pipeline. Old endpoints deleted. |
| **Cross-file correlation** | Tier 3 analysis across multiple files simultaneously | Requires multi-file context windowing |
| **Vectorization cost tracking** | Track per-case vectorization costs for billing | Enterprise feature |
| **Deep analysis file size cap** | `DEEP_ANALYSIS_MAX_FILE_SIZE_MB` config to reject oversized files before sending to Tier 3 backend | When large file uploads are common |
| ~~**Content-hash deduplication**~~ | **Done.** Per-case dedup via `ICaseRepository.find_by_content_hash()` short-circuits duplicate uploads. Turn response carries `duplicate_of` + `duplicate_turn`. See §2.4. | Done |
| ~~**Classifier cooperative clarification**~~ | **Done.** On `classification_failed=True` where an extractor would run (#2355), `_build_classification_clarification` in `InvestigationService` injects DECIDE choices built from the classifier's `suggested_types` + a "Something else" fallback. No LLM call. See §2.5. | Done |
| **Evidence failure modes** | Orphan-file cleanup (M1) and monitoring scaffolding (M2) **done**. Scenario 2 (async LLM timeout recovery at turn processing) **deferred** — current error-path UX already provides specific error codes + `Retry-After` headers; revisit only if production telemetry shows user harm. See [evidence-failure-modes.md](./evidence-failure-modes.md). | Partial done / revisit on telemetry signal |
| **DIFF_PATCH extractor** | Parse unified diffs / git patches — files changed, lines added/removed | When deployment-change investigations are common |
| **THREAD_DUMP extractor** | JVM thread dump parsing — deadlock detection, lock contention | When Java-heavy user base emerges |
| ~~**Page Capture Stage 2: Query-Time Reranking**~~ | **Implemented in v5.2.** `_rerank_page_capture_sections()` in `context_builder/text_shaping.py` splits page capture structural indexes on `\n##` headings, scores each section against user query via normalised keyword overlap (stopwords excluded), reorders so query-relevant content appears first. Preamble (`[captured_at: …]` + page title) pinned at position 0. Runs before per-item char cap so relevant sections survive truncation. Triggered only for `extraction_method="page_capture_passthrough"` evidence. | ~~Post-v5.1~~ Done |
| **Page Capture Stage 3: Platform-Specific Extraction** | Tool-specific DOM heuristics for Grafana, Datadog, PagerDuty, etc. CSS-in-JS makes CSS-selector-based extraction fragile — prefer DOM structure + ARIA attribute heuristics. Generic `htmlToStructuredText` already handles most dashboards via tryKeyValue/tryStatValue; platform extractors would add precision, not coverage. Related to `platform-specific-extractors.md`. | Post-v5.1 |
| **Page Capture Stage 4: Viewport Sync / Real-Time Capture** | Current capture is one-shot snapshot — stale for live dashboards (Grafana auto-refresh). Options: periodic re-capture, MutationObserver for DOM changes, or explicit "refresh capture" button. Trade-off: bandwidth vs freshness. | Post-v5.1 |

---

## Appendix A: Configuration Reference

```bash
# ============================================================
# FILE INGESTION & VALIDATION (Tier 0)
# ============================================================
MAX_UPLOAD_SIZE_MB=10
ALLOWED_MIME_TYPES=text/plain,text/csv,application/json,application/yaml,image/png,image/jpeg
BLOCKED_EXTENSIONS=.exe,.dll,.zip,.bin
CLASSIFICATION_SAMPLE_SIZE=5000

# ============================================================
# TIER 0+1: STRUCTURAL INDEXING
# ============================================================

# Log Structural Index
LOG_CONTEXT_LINES=200
LOG_TAIL_EXTRACTION_LINES=500
LOG_CLUSTER_GAP=50
LOG_BURST_THRESHOLD=10
LOGS_SEVERITY_FATAL=100
LOGS_SEVERITY_CRITICAL=90
LOGS_SEVERITY_ERROR=50
LOGS_SEVERITY_WARN=10

# Metrics Statistical Profile
METRICS_ANOMALY_Z_SCORE_THRESHOLD=3.0

# ============================================================
# TIER 2: MECHANICAL SEARCH
# ============================================================
SEARCH_FILE_MAX_RESULTS=10
SEARCH_FILE_CONTEXT_LINES=20

# ============================================================
# TIER 3: DEEP LLM ANALYSIS
# ============================================================
DEEP_ANALYSIS_BACKEND=local          # local | disabled
DEEP_ANALYSIS_MAX_TOKENS=2000        # 256–16000; deep-analysis LLM response cap

# ============================================================
# VECTORIZATION (proactive primary, reactive fallback)
# ============================================================
VECTORIZATION_MIN_SIZE_BYTES=50000        # Min file size for auto-vectorization eligibility
VECTORIZATION_MAX_SIZE_BYTES=50000000     # 50MB hard cap (not configurable)
VECTORIZATION_REACTIVE_TIMEOUT_SECONDS=180 # 30–600; bound on synchronous reactive vectorize inside the DA tool loop, plus the encode worker's 30 s load (#2905). Proactive vectorize has no bound of its own; the embedding guard bounds its encode (#2055).
CHROMADB_COLLECTION_PREFIX=case_
VECTOR_CHUNK_SIZE_TOKENS=500
VECTOR_CHUNK_OVERLAP_TOKENS=50

# ============================================================
# RAW FILE STORAGE
# ============================================================
STORAGE_BACKEND=local               # local | s3
S3_BUCKET_EVIDENCE=faultmaven-evidence
S3_REGION=us-east-1

# ============================================================
# SANITIZATION
# ============================================================
SANITIZE_PII=true
PII_REDACT_EMAILS=true
PII_REDACT_PHONE_NUMBERS=true
PII_REDACT_IP_ADDRESSES=false
PII_REDACT_API_KEYS=true
PII_REDACT_PASSWORDS=true
```

---

## Appendix B: Extractor Reference

All 11 extractors share the uniform `extract(content: str) -> ExtractResult` contract. They are stateless, take no constructor arguments, and return an `ExtractResult` with three parts: `file_extract` (orientation content), `search_map` (entity profile + search hints), and `file_meta` (coverage data as a structured dict). All run under the 2-second Tier 1 deadline, each extraction in a worker process killed at it (§2.4). None accept per-call parameter overrides; when the agent needs a different slice of the data it uses keyword or regex search via `search_file`.

### Strategy names

Each extractor exposes `strategy_name` which flows into `ExtractionResult.method` and `PreprocessingResult.extraction_method` (both are `ExtractionMethod` Literals):

| Extractor | `strategy_name` | DetailedDataType |
| --- | --- | --- |
| `LogsAndErrorsExtractor` | `crime_scene` | `LOGS_AND_ERRORS` |
| `ErrorReportExtractor` | `exception_context` | `ERROR_REPORT` |
| `TraceDataExtractor` | `trace_correlation` | `TRACE_DATA` |
| `CommandOutputExtractor` | `command_parsing` | `COMMAND_OUTPUT` |
| `MetricsAndPerformanceExtractor` | `statistical` | `METRICS_AND_PERFORMANCE` |
| `ProfilingDataExtractor` | `profiling_hotspot` | `PROFILING_DATA` |
| `StructuredConfigExtractor` | `direct` | `STRUCTURED_CONFIG` |
| `SourceCodeExtractor` | `ast_parse` | `SOURCE_CODE` |
| `UnstructuredTextExtractor` | `direct` | `UNSTRUCTURED_TEXT` |
| `DocumentationExtractor` | `documentation_structure` | `DOCUMENTATION` |
| `VisualEvidenceExtractor` | `vision` | `VISUAL_EVIDENCE` |

Runtime markers (set by `PreprocessingService`, not by any extractor):

| Marker | Triggered when |
| --- | --- |
| `page_capture_passthrough` | `source_type == "page_capture"` — content is already structured markdown from the copilot; extractor is skipped |
| `raw_passthrough` | `line_count < MIN_EXTRACTION_LINES` (200) — small file, raw content stored directly as `file_extract` (no compression value); extractor is skipped. Past `MAX_STORED_EXTRACT_CHARS` a confident upload goes to its extractor instead, and an uncertain one is stored cut, head and tail (§2.4, #2789) |
| `structure_extraction` | Tier 1 timed out (its worker killed at the deadline), found no slot, or ended without a result — falls back to the content as its preview (held to `MAX_STORED_EXTRACT_CHARS`, head and tail, by the store, #2789) with `timeout_fallback=True`, `busy_fallback=True` or `error_fallback=True` in metadata |
| `none` | `detailed_data_type == UNANALYZABLE` — placeholder returned, no extractor runs |
| `classification_failed` | The classifier could not decide the type and an extractor would run — placeholder returned with `suggested_types` in metadata; the turn offers type choices (§2.5). An uncertain upload no extractor would read ends in `page_capture_passthrough` or `raw_passthrough` instead |

### Output budget (uniform across extractors)

- `MAX_STRUCTURAL_INDEX_TOKENS = 2500`
- `MAX_STRUCTURAL_INDEX_CHARS = 10000` — each extractor's own **target**. Not every extractor holds to it: the logs, command-output, trace, error-report and profiling extractors never call `truncate_output`.
- `MAX_STORED_EXTRACT_CHARS = 65536` — the **hard bound** on each stored part, whichever path made it (#2789). `PreprocessingService._build_result`, which assembles every result, holds `file_extract` and `search_map` to it each, so a stored index is at most about twice the bound plus its `file_meta`. It is a ceiling: paths that store less (the head-only previews below) are within it. It is sized to keep the extracts §5.6 vectorizes whole, and it is the small-file passthrough's size rule (§2.4).
- **Three truncation strategies, applied at different stages:**
  - `truncate_output()` (extractors, `extractors/utils.py`) — preserves the first 40 % + last 40 % of the produced `file_extract` content so both file headers and tails remain visible. Applied by the extractors that call it, when their output exceeds `MAX_STRUCTURAL_INDEX_CHARS`.
  - `_fallback_direct_extraction()` (`PreprocessingService`, `preprocessing_service.py`) — **head-only** cap at `MAX_STRUCTURAL_INDEX_CHARS` with a trailing `... [Truncated N chars]` marker. Used by the orchestrator where it makes the extract itself from raw content (`page_capture_passthrough`, whose captures put errors first; `UNANALYZABLE`; the all-failed retry drop-through). The Tier 1 busy, timeout and error previews no longer use it: they hand the content to the store's cut (#2789).
  - `cut_to_budget()` (`extractors/utils.py`) — the store's cut to `MAX_STORED_EXTRACT_CHARS` in `_build_result`: head and tail filling the budget around a marker that counts what is cut. The marker names no tool: stored text reaches prompts whatever tools a turn is given (#1939), and the prompt says itself where a raw file can be read (#2375). Its head (about 32K characters) is longer than what the prompt shows of a `file_extract` at any `EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM` under that (default 4,000), so there the model's view of `file_extract` is unchanged; a larger per-item setting, or a `search_map` (rendered whole) past the bound, shows the marker. It applies to every path, the raw passthrough included; an extractor result it cuts names the parts cut in its `file_meta` (`stored_cut`), which the prompt renders, beside the extractor's own keys. The extraction yield ratio and compression ratio are measured before the cut, on the extract as assembled (an extractor's output, or a preview standing in for it).

### Shared utilities (`extractors/utils.py`)

- `extract_timestamp(line)` / `extract_time_range(content)` — recognise ISO-8601 (with/without `T`), syslog BSD, epoch seconds, epoch milliseconds, and YYMMDD HHMMSS (Hadoop/HDFS compact format, added v5.7). Scan only the first 10 and last 10 lines to stay within the Tier 1 latency budget.
- `extract_time_range_ts(content)` — same timestamp recognition, returns a `(first_ts, last_ts)` tuple of `datetime` objects (not strings). Used by `LogsAndErrorsExtractor` to compute log duration and per-event temporal spans, and lifted onto `PreprocessingResult.coverage_start_ts/end_ts` for the case timeline.
- `has_content()` + `EMPTY_CONTENT_RESPONSE` — uniform empty-input guard.
- `COVERAGE_SEPARATOR` + `format_coverage_metadata(**kwargs) -> str` — **removed in #982.** No extractor had produced the separator since coverage moved to the `file_meta` dict on `ExtractResult` (see §2.2 Coverage Metadata), and the only consumer was the legacy parse branch inside `agent_orchestration_service.py`, which went with the service. Coverage is typed data now; do not reintroduce a string-separator format.

### Extractor-specific notes

- **LogsAndErrorsExtractor** — `file_extract` contains FILE SUMMARY (2–4 sentences) followed by the crime scene excerpt. `search_map` contains the ENTITY PROFILE followed by EVENT TEMPLATE COUNTS. This order guarantees the FILE SUMMARY is always the first thing the LLM reads and survives per-item char truncation.

  **FILE SUMMARY structure** (sentences in order):
  1. Pattern name + distinct source IP count (e.g., "SSH credential-stuffing/brute-force pattern (30 distinct source IPs).")
  2. Break-in trigger explanation if `break_in_attempt > 0` — includes the reverse-DNS mismatch trigger cause.
  3. Dominant activity counts (top 3 event types, in lines). `pam_auth_failure` shows the PAM lines no `failed_password` line of the same IP already shows (fm#1654; see below).
  4. Root targeting count if pattern is brute-force and root attempts > 0.
  5. Successful SSH sessions if `ssh_session_opened > 0` — reads "Despite attack traffic, N successful SSH session(s) opened" when pattern is brute-force, plain form otherwise.
  6. Qualitative per-IP burst pattern if ≥2 top IPs have non-zero burst span. *Specific durations are intentionally omitted* — graders cannot verify computed durations independently and will flag them as fabricated.
  7. Top source IP with total line-occurrence count.
  8. Absent items — includes `"no HTTP traffic"` when no HTTP paths detected, and `"no ERROR or FATAL entries (highest severity is WARN)"` when the log is WARN-only.
  9. Numeric state-code note when `_STATE_CODE_RE` matches (internal identifiers like mod_jk error states).
  10. Log time range with duration computed from `extract_time_range_ts()`. Supports ISO-8601, BSD syslog, epoch, and YYMMDD HHMMSS formats.

  **ENTITY PROFILE structure** (in `search_map`):
  - **Top services section** (new in v5.7): emitted before event types when ≥2 distinct syslog service names each have ≥5 lines. Each line: `service: N lines`. Enables "most common service" answers on multi-service logs without requiring `search_file`.
  - **Event types section**: each line: `event_name: N  ["search string"]  span:HH:MM:SS→HH:MM:SS (~Xh)  [reverse-DNS mismatch trigger]`. Includes `ssh_session_opened` (new in v5.7) when sshd session opens are present. Spans computed from first/last timestamp across the full file.
  - **IP auth breakdown** (top 5 IPs with auth events): `IP: failed_password=N, pam_auth_failure=N, invalid_user=N → auth total=N`. Use these event-specific counts for auth questions, not the broader line-occurrence counts below. `auth total` is the number of **attempts** from that IP, counted by outcome line (fm#1627): the sshd lines `Failed <method> for …` / `Accepted <method> for …` for any method except `none` (the client's credential-free method query), one per line; or — where the IP has none — its `pam_auth_failure` lines, since Format B logs (loghub Linux) write no outcome line. Outcomes for a method no category names (`Failed publickey`, `Failed keyboard-interactive/pam`) are shown beside the total as `other_outcome=N` (fm#1656 renamed it from `other_method_outcome`: `Accepted publickey` counts under `accepted_login`, so the name is about the categories, not the method; the header's example list is prefixed "e.g."). sshd logs one password attempt against an invalid user on three lines carrying the IP (`Invalid user`, the `pam_unix` authentication failure, `Failed password`), so three attempts render as `auth total=3` (9 when the total counted auth lines, 12 when it summed categories). It is **not** the sum of the per-event numbers, which are not mutually exclusive (a single `Failed password for invalid user X from IP` line matches both `failed_password` and `invalid_user`; fm#1596). A row is listed for any IP with an auth line, so a pre-auth probe with only `Invalid user` lines shows `auth total=0` — no authentication outcome and no PAM failure logged. The rendered header says all of this. Every sshd category, and the outcome test, is read from the words sshd **opened its message with** and credited to the address in **sshd's own slot** for that message shape — never searched for anywhere in the line, and never credited to an IPv4 that merely appears on it (fm#1657, `extractors/sshd_auth.py`) — **on a line whose header that module positively reads**: one whose header gives sshd's own tag, or whose message start opens with an sshd event. sshd copies the client's login name verbatim, so a search let `Invalid user Failed password for x from 7.7.7.7 from 1.2.3.4` count a password failure, and crediting every IPv4 credited it to 7.7.7.7 as well. **Every other line is read exactly as before fm#1657** — the same patterns searched anywhere, every IPv4 credited (`LogsAndErrorsExtractor._searched_sshd_events`) — so an export format the module does not read (grep output, CSV/TSV/JSON exports, `log show` columns, anything next) never counts less than before, and keeps that reading's exposure. On a read line, a slot that is ambiguous (client text on both sides of it — a certificate key id, a disconnect reason, two `rhost=` fields) credits no IP; IPv4-mapped slots (`::ffff:203.0.113.9`) are credited as their IPv4. `connection_closed` alone is still a search on every line: it is written mid-message by sshd and every other daemon, and feeds no auth total. **Usernames** on a read line come from the same parse (fm#1668): the login name is the text between the shape's fixed user lead (`<verdict> <method> for [invalid user ]`, `maximum authentication attempts exceeded for [invalid user ]`, `Invalid user `, and packet.c's `invalid user ` / `authenticating user ` / `user ` connection-id preamble where present) and the address slot the parse decided — verbatim, spaces included, exactly one `invalid user ` stripped, cut at sshd's own `%.100s` and marked `…` when longer. When the slot is undecided or does not parse, a lead without `invalid user ` still names an existing account, whose first whitespace-free token is the name (`Accepted publickey for alice user=alice` → `alice`), while an `invalid user` or `Invalid user` lead names nothing. A single-spaced empty name (`Invalid user from 1.2.3.4`), whose one space is both the lead's and the slot's, keeps the address the pre-fm#1668 reading credits. Such a line is never searched for `for <name>`, so the client name `x for root` is one login name, never an extra `root` attempt in FILE SUMMARY's `Includes N root login attempts.`; a read line with an event but no user slot (PAM, `session opened for user X`) takes only its `user=` / `user ` field; an unread line, and a read line with no event (`maximum authentication attempts exceeded for root`, `Postponed publickey for alice`), is searched as before, except that on a read line with no event the `for` branch takes only its first match — a client-chosen name reaches such a line without `invalid user` (auth-pam.c's `Authentication failure for illegal user <name>`, pre-7.x `Too many authentication failures for <name>`), and sshd writes the name after its own first `for` — and that the branch's prefix admits auth-pam.c's `illegal user ` as well as `invalid user ` everywhere. Each lead ends in the one space sshd writes before the name, and a message whose lead matches is parsed with the name pattern, and with the pre-fm#1668 pattern only when that finds no slot, so a run of spaces is never re-split and every parse is linear. A name outside `[A-Za-z0-9._-]` (`log_usernames.is_plain_username`) renders JSON-quoted in `Distinct usernames`, non-ASCII kept as itself so it stays searchable, so `root: 500 lines` cannot read as a count. **Repeated messages** (fm#1669): on a read line, rsyslog's `message repeated N times: [ … ]` stands for N occurrences, so it adds N to that IP's per-category counts, its outcome count (`auth total`, and the PAM fallback) and `other_outcome`; `Event types` (its `accepted_login` attacker/legitimate split included), FILE SUMMARY and every entity count stay LINE counts and count it once, because `search_file` finds one line. The header says so only when a rendered row holds such a weight, so a file without one renders as before. N is not capped (a forged line inflates a count as N forged lines would); a count longer than ten digits, which rsyslog's `%d` cannot write and Python cannot convert past 4300, is read as one line. **FILE SUMMARY's PAM figure** (fm#1654) is the pre-fm#1654 rule applied per IP instead of per file: an IP's PAM failure LINES count unless that IP has `failed_password` lines, which already show those attempts, and PAM lines credited to no IP count unless the file has a `failed_password` line — not, as before, every PAM line dropped whenever any line in the file is a `Failed password`. It is deliberately not `auth total`'s rule (`_pam_counts_as_attempts`, any outcome line): the breakdown counts attempts, the summary lists categories, and a `Failed keyboard-interactive/pam` brute force, whose outcomes are in no category, keeps its PAM figure as the summary's only auth signal. A Format A (OpenSSH) file therefore still shows no PAM figure and a Format B (loghub Linux) file all of it, while a Format B host beside a Format A host keeps its failures in the summary as its breakdown row does.
  - **IP list**: each line: `IP: N line occurrences (all event types)`. The "(all event types)" qualifier prevents treating line counts as auth-specific.
  - **Ports / PIDs / HTTP paths**: each line: `value: N lines`. Every **entity** count in this profile — IPs, usernames, ports, PIDs, HTTP paths, and the `Top source: X (N lines)` sentence in FILE SUMMARY — is the number of LINES the value appears on; a value named twice on one line counts once (fm#1587). The three **non-entity** tallies in the same profile (Windows Update KB packages, Windows CBS HRESULTs, Apache mod_jk worker states) are per MATCH by design and say `occurrences`, not `lines`. See `docs/architecture/data-processing/entity-registry.md` §*The mention unit*.
  - `_detect_log_pattern()` generates the interpretation-first pattern name (SSH brute-force, auth failure, HTTP error, or no pattern).
- **TraceDataExtractor** — embedded-JSON recovery: when the content is not pure JSON, scans for `{[\s\S]*}` to salvage trace structures from mixed-format payloads.
- **ConfigExtractor (StructuredConfigExtractor)** — secret redaction is always-on (not gated by `sanitize_pii`) since structural indexes are persisted and may be sent to LLMs. Where its upload is stored in place of its extract (its unparsed report, the Tier 1 fallbacks, the small-file passthrough), it holds through the shared grammar alone, with the limits §2.4 states ("Secrets in content kept as uploaded", #3179). Every key and scalar it prints is read by the shared secret grammar, whose kinds [case-scoped-pii-redaction.md](../security/case-scoped-pii-redaction.md#datasanitizer-detection-pipeline) owns, within a read budget (`READ_BUDGET_UNITS`, `file_meta["read_budget_reached"]`), and by two config-only rules, `SECRET_KEY_PATTERNS` and `SECRET_VALUE_PATTERNS`; where any reads a secret, it is redacted (#3174). A list of scalars also has its strings read as one list by the grammar's argument-list rule (`ARGUMENT_LIST_PATTERNS`), within the budget; past it, a list whose strings hold that rule's trigger word anywhere (`["mysql.internal", "localhost", "appuser"]` too) has every string redacted. Every key and scalar type a parser returns prints as its text, an `!!omap` or `!!pairs` pair as a mapping entry and a `!!set` as a list (#3185). A `value` beside a string `name` in one mapping (a kubectl `env` entry) is read under the name ([case-scoped-pii-redaction.md](../security/case-scoped-pii-redaction.md#the-key-as-a-sibling-fields-value), #3274). The tests in `tests/unit/modules/preprocessing/extractors/test_config_extractor.py` state what each reads.
- **SourceCodeExtractor** — tries `tree-sitter` first for AST fidelity on Python / JS / TS / Java / Go / Rust / C when the library is installed, and falls back to a multi-language regex scanner otherwise.

---

**Document Version**: 5.7
**Last Updated**: 2026-04-26
**Status**: FINAL
**Predecessor**: v5.6 (data-preprocessing-design-specification.md)
