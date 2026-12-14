# Data Classification Strategy

**Version**: 3.0
**Status**: Design Specification (matches implementation)
**Date**: 2026-04-18
**Role in Four-Tier Model**: **Tier 0: Classification** — the first stage in the [Data Preprocessing](./data-preprocessing-design-specification.md) four-tier model. Tier 0 runs on every submission (file uploads and pasted text via `POST /cases/{id}/turns`), completes in <100 ms with zero LLM calls, and produces a `DataType` enum + confidence score that determines which Tier 1 extractor runs next.

**Scope**: This document covers **data-type classification** — determining what kind of content has been submitted (logs vs metrics vs configuration, etc.). It is separate from **evidence classification** (symptom / causal / symptom-absence / causal-absence evidence — claim-anchored categories the LLM assigns during `INVESTIGATING`), which is described in [evidence-driven-investigation-framework.md §5](../investigation-engine/evidence-driven-investigation-framework.md#5-evidence-model).

**Entry point**: All turns arrive via `POST /cases/{id}/turns` as `{query?, attachments?[]}`. Attachments are routed through Tier 0+1 via `PreprocessingService.classify_and_extract()`. Query-only turns skip preprocessing entirely.

---

## Table of Contents

1. [Overview](#overview)
2. [Two-Layer Data Type Enum](#two-layer-data-type-enum)
3. [5-Priority Classification](#5-priority-classification)
4. [Priority 1 — User Override](#priority-1--user-override)
5. [Priority 2 — Agent Hint](#priority-2--agent-hint)
6. [Priority 3 — Source URL Patterns](#priority-3--source-url-patterns)
7. [Priority 4 — Browser Context](#priority-4--browser-context)
8. [Priority 5 — Rule-Based Content + Extension](#priority-5--rule-based-content--extension)
9. [Command-Output Classification](#command-output-classification)
10. [Disambiguation Helpers](#disambiguation-helpers)
11. [Confidence Thresholds](#confidence-thresholds)
12. [`classification_failed` Path (Cooperative Clarification)](#classification_failed-path-cooperative-clarification)
13. [Telemetry](#telemetry)
14. [Future Work](#future-work)

---

## Overview

### Classification Challenge

Submitted content can have overlapping characteristics (logs contain errors, metrics can be logged), ambiguous structure (CSVs could be metrics or lookup tables), missing context (pasted snippets have no filename), or short length.

### Design Goals

1. **Accuracy** — >95% correct classification on clear cases.
2. **Robustness** — graceful degradation on ambiguous cases.
3. **Speed** — <100 ms, zero LLM calls in Tier 0.
4. **Explainability** — every decision carries a `source` tag (user_override / agent_hint / source_url / browser_context / rule_based / rule_based_best_effort).
5. **Cooperative-clarification fallback, only where the type matters** — when confidence falls below 0.50 the classifier sets `classification_failed=True` and populates `suggested_types`. Where an extractor will read the upload, so the type picks it, the turn offers the user type choices that reclassify the file mechanically when clicked or typed. Where none will (an upload under `MIN_EXTRACTION_LINES` (200) lines, or a shape-valid page capture at any length), the upload is not put to the user: it passes to the model as `UNSTRUCTURED_TEXT` (#2355). See [§`classification_failed` Path](#classification_failed-path-cooperative-clarification).

### Architectural Position

```
POST /cases/{id}/turns → {query?, attachments?[]}
         ↓
Step 1 (pre-LLM, per attachment):
         ↓
Tier 0: DataClassifier.classify() (THIS DOC)       zero LLM, <100 ms
         ↓
Tier 1: extractor.extract()                        zero LLM, <2 s
  ├── LOGS_AND_ERRORS      → LogsAndErrorsExtractor   (crime_scene)
  ├── ERROR_REPORT         → ErrorReportExtractor     (exception_context)
  ├── TRACE_DATA           → TraceDataExtractor       (trace_correlation)
  ├── COMMAND_OUTPUT       → CommandOutputExtractor   (command_parsing)
  ├── METRICS_AND_PERFORMANCE → MetricsExtractor      (statistical)
  ├── PROFILING_DATA       → ProfilingExtractor       (profiling_hotspot)
  ├── STRUCTURED_CONFIG    → ConfigExtractor          (direct)
  ├── SOURCE_CODE          → SourceCodeExtractor      (ast_parse)
  ├── UNSTRUCTURED_TEXT    → TextExtractor            (direct)
  ├── DOCUMENTATION        → DocumentationExtractor   (documentation_structure)
  └── VISUAL_EVIDENCE      → VisualExtractor          (vision)
         ↓
Evidence created → Context Sliding Window → LLM Inference (Step 2)
```

**Pasted text** is submitted via the `pasted_content` form field on `/turns`, wrapped into an attachment with a synthetic filename (`pasted-content-{ts}.txt` or `page-capture-{ts}.txt`), and goes through the same Tier 0+1 pipeline. A paste's minted extension is ignored, so it is typed by content alone (§"Pasted text", #2361). A page capture's minted name is still read like any file's, after its URL and browser context (Priorities 3 and 4).

---

## Two-Layer Data Type Enum

The classifier emits a **detailed 12-value `DataType`** (internal). Downstream, `to_unified_data_type()` collapses it to a **unified 6-value `UnifiedDataType`** (public).

Two layers are needed for a concrete reason: Tier 1 dispatches to 11 specialized extractors based on the fine-grained type, while the Evidence API and UI surface a simpler, stable vocabulary for users and external callers.

| Detailed (`DataType`, 12 values) | Unified (`UnifiedDataType`, 6 values) | Extractor |
|---|---|---|
| `LOGS_AND_ERRORS` | `LOGS` | LogsAndErrorsExtractor |
| `ERROR_REPORT` | `LOGS` | ErrorReportExtractor |
| `TRACE_DATA` | `LOGS` | TraceDataExtractor |
| `COMMAND_OUTPUT` | `LOGS` | CommandOutputExtractor |
| `METRICS_AND_PERFORMANCE` | `METRICS` | MetricsExtractor |
| `PROFILING_DATA` | `METRICS` | ProfilingExtractor |
| `STRUCTURED_CONFIG` | `CONFIGURATION` | ConfigExtractor |
| `SOURCE_CODE` | `CODE` | SourceCodeExtractor |
| `UNSTRUCTURED_TEXT` | `TEXT` | TextExtractor |
| `DOCUMENTATION` | `TEXT` | DocumentationExtractor |
| `VISUAL_EVIDENCE` | `IMAGE` | VisualExtractor |
| `UNANALYZABLE` | `TEXT` | (none — reference-only placeholder) |

Mapping is defined in `faultmaven/core/preprocessing/models.py::_DETAILED_TO_UNIFIED`.

### `ClassificationResult`

```python
class ClassificationResult(BaseModel):
    data_type: DataType            # 12-value detailed enum
    confidence: float              # 0.0 - 1.0
    source: Literal[               # How the classification was determined
        "user_override",
        "agent_hint",
        "source_url",
        "browser_context",
        "rule_based",
        "rule_based_best_effort",
    ]
    classification_failed: bool    # True when confidence < 0.50 (triggers cooperative-clarification suggestions)
    suggested_types: Optional[List[DataType]]  # Populated on every classification_failed path; drives cooperative-clarification DECIDE suggestions
    source_type: Optional[str]     # page_capture / text_paste / file_upload
                                   # (propagated from source_metadata)
```

Note: the `source` field replaced an earlier `fallback_level: int` design. The named source is more informative — it encodes *which signal won*, not just how deep in the decision tree we went.

---

## 5-Priority Classification

Classification walks five priorities **in signal-reliability order** (not in confidence-magnitude order — a 0.95 agent hint is more trustworthy than a 0.98 content-pattern match, because the hint was given by another evidence-aware component):

| Priority | Signal | Confidence range | `source` value |
|---|---|---|---|
| 1 | User override | 1.00 | `user_override` |
| 2 | Validated agent hint | 0.95 | `agent_hint` |
| 3 | Source URL pattern | 0.88 – 0.96 | `source_url` |
| 4 | Browser context | 0.85 – 0.92 | `browser_context` |
| 5 | Rule-based content + extension | 0.45 – 0.99 | `rule_based` / `rule_based_best_effort` |

Each priority is either *matched and returned* or *skipped to the next*. Priority 5 always returns a result (worst case: `UNSTRUCTURED_TEXT` at 0.30 with `classification_failed=True`).

### Pre-Priority guard — empty/whitespace short-circuit

Before Priority 1 runs, `classify()` checks for empty or whitespace-only content. A 0-byte upload (or a paste that boils down to whitespace) carries no analysable signal — routing it through Priority 5 would land on a low-confidence `UNSTRUCTURED_TEXT` with `classification_failed=True`, which surfaces the cooperative-clarification modal asking "what should we treat this as?" That is the wrong UX for a confirmed-empty file. The guard returns `(UNANALYZABLE, confidence=1.0, source="rule_based")` and lets the preprocessing service emit a clean "file is empty" placeholder. The guard is deliberately placed **above** Priority 1 because a user_override on empty content is also meaningless. See `classifier.py:classify` (the `if not content or not content.strip()` block).

---

## Priority 1 — User Override

When the user has explicitly selected a type (e.g., via the `classification_failed` modal), bypass all inference. `confidence = 1.0`.

```python
if user_override:
    return ClassificationResult(
        data_type=user_override, confidence=1.0, source="user_override",
        classification_failed=False,
    )
```

---

## Priority 2 — Agent Hint

Agents (investigation, copilot) can suggest a type when they have context. The hint is validated against content/filename heuristics before acceptance — a hint that contradicts obvious signals is rejected.

```python
if agent_hint and self._validate_hint(filename, content, agent_hint):
    return ClassificationResult(
        data_type=agent_hint, confidence=0.95, source="agent_hint",
        classification_failed=False,
    )
```

`_validate_hint()` checks:

- `VISUAL_EVIDENCE` — must have image extension (`.png/.jpg/.jpeg/.gif/.webp/.bmp`)
- `STRUCTURED_CONFIG` — either config extension (`.yaml/.yml/.json/.toml/.ini/.env/.config`) or key-value pattern in content
- `SOURCE_CODE` — either code extension (`.py/.js/.ts/.jsx/.tsx/.java/.go/.rs/.cpp/.c/.h/.rb/.php/.swift/.kt/.scala/.sh/.bash`) or code-keyword pattern
- All other types — accepted without validation (hard to heuristically validate)

The validator is a safety valve: a bad agent hint (e.g., poisoned by prompt injection) could otherwise route secrets to the wrong extractor.

---

## Priority 3 — Source URL Patterns

Page captures carry `source_metadata.source_url`. The URL substring is often the strongest available signal — a URL containing `sentry.io` is definitively an error-tracking page.

| Category | Domains/patterns | DataType | Base confidence |
|---|---|---|---|
| Error tracking & logs | `sentry.io`, `bugsnag.com`, `rollbar.com`, `app.datadoghq.com/logs`, `kibana`, `splunk.com`, `logz.io`, `papertrailapp.com`, `/logs/` | `LOGS_AND_ERRORS` | 0.85 – 0.94 |
| APM & metrics | `grafana`, `app.datadoghq.com/apm` \| `/metric` \| `/dashboard`, `prometheus`, `newrelic.com`, `honeycomb.io`, `jaeger`, `zipkin`, `wandb.ai`, `/metrics/`, `/dashboard/` | `METRICS_AND_PERFORMANCE` | 0.82 – 0.92 |
| LLM observability (traces with embedded prompts) | `comet.com/opik`, `opik.comet.com`, `app.opik.com`, `langfuse.com`, `smith.langchain.com`, `langsmith`, `phoenix.arize.com`, `app.helicone.ai` | `TRACE_DATA` | 0.88 – 0.92 |
| Cloud consoles | `console.aws.amazon.com/cloudwatch`, `console.cloud.google.com/logs`, `portal.azure.com` | context-dependent | 0.88 – 0.90 |
| Source code | `github.com`, `gitlab.com`, `bitbucket.org` | `SOURCE_CODE` | 0.90 |
| Documentation | `readthedocs.io`, `docs.`, `confluence`, `notion.so` | `UNSTRUCTURED_TEXT` | 0.88 |

When `source_type == "page_capture"`, add `PAGE_CAPTURE_CONFIDENCE_BOOST = 0.02` (max 0.98). URLs are more specific for page captures than for file uploads or text pastes, justifying the bump.

The full pattern list lives in `classifier.py::_classify_from_source_url()`. Adding a platform is a matter of appending to `url_patterns`.

---

## Priority 4 — Browser Context

The copilot extension passes a `browser_context` string (`sentry`, `kibana`, `grafana`, `splunk`, `prometheus`, `datadog`, `jaeger`, `zipkin`). Confidence is lower than Priority 3 because the context is less specific than a URL.

| context | DataType | Confidence |
|---|---|---|
| `sentry` | `LOGS_AND_ERRORS` | 0.92 |
| `kibana` / `splunk` | `LOGS_AND_ERRORS` | 0.90 |
| `grafana` | `METRICS_AND_PERFORMANCE` | 0.90 |
| `prometheus` | `METRICS_AND_PERFORMANCE` | 0.92 |
| `datadog` | `METRICS_AND_PERFORMANCE` | 0.88 |
| `jaeger` / `zipkin` | `METRICS_AND_PERFORMANCE` | 0.85 |

---

## Priority 5 — Rule-Based Content + Extension

The catch-all. Runs when no stronger signal is available. Uses a sample of the first 5 KB of content plus the filename extension.

**File-upload boost.** When `source_metadata.source_type == "file_upload"`, add `FILE_UPLOAD_CONFIDENCE_BOOST = 0.03` to the final score (capped by type-specific max). Rationale: file extensions are trustworthy signals that pasted text and page captures don't carry.

### Pre-decision guard: documentation extensions skip the STRUCTURED_CONFIG branch

A `_doc_exts_early` set (`.md`, `.rst`, `.adoc`, `.txt`) is checked at the top of `_classify_with_rules` and, when matched, the STRUCTURED_CONFIG content heuristics are skipped. Without the guard, `.md` files containing YAML-looking fenced blocks or frontmatter would score high on the config detector and outrank the documentation path. The guard is an upstream filter, not a content veto — VISUAL_EVIDENCE / TRACE / PROFILING / etc. still run normally on those extensions.

### Pasted text: content only, by shape (#2361)

A paste's filename is minted by the client (`pasted-content-<ts>.txt`), so for `source_type == "text_paste"` the extension is ignored and the paste is typed by content alone. Three things change for a paste, and nothing changes for a file:

- **Shape rules first.** After the trace/profiling check, `paste_shapes.paste_shape` (`modules/preprocessing/paste_shapes.py`) names the paste by its shape, at 0.80. A rule speaks only when its shape accounts for at least 2/3 of the paste's non-empty lines, so a mixed paste stays uncertain.

  | Shape | Type |
  |---|---|
  | `systemctl status`: a unit header, then its fields | `COMMAND_OUTPUT` |
  | A unified diff: a file header (`diff --git`, or a `---`/`+++` pair) and a hunk; a bare hunk stays uncertain | `SOURCE_CODE` |
  | A JSON document whose meaning is configuration: not a log event or array of events (time plus level or message keys), a metrics query result or a trace | `STRUCTURED_CONFIG` |
  | JSON lines, each object recording an event: a time key (`time`, `ts`, `timestamp`, …) beside an event key (level, message, `type`), read also under a `data` member; or the strict reading step 4b gives an upload. A metrics dump, a dataset or a job list with a time column is not | `LOGS_AND_ERRORS` |
  | Timestamped log lines, each with a level: ISO or syslog stamp, logfmt (a line starting `key=value`, with a time and a level key in any order), or a klog header (`E1213 16:15:03.568834  1 controller.go:167]`, its letter the level, #3422) | `LOGS_AND_ERRORS` |
  | A column table: all-capitals headers, rows as wide as their header (`kubectl get`; `ps aux` and `df -h` headers are mixed-case and not claimed) | `COMMAND_OUTPUT` |
  | `curl -v`: `*`, `>` and `<` lines | `COMMAND_OUTPUT` |
  | A `KEY=value` block (not `Key=True <message>` status lines, not logfmt) | `STRUCTURED_CONFIG` |
  | A YAML mapping a parser reads whole: no aligned `Key:   value` columns, no repeated top-level key, and either nested or at least five keys, not HTTP-header-style (not a few `Name: value` message lines, not response headers) | `STRUCTURED_CONFIG` |

  Each rule reads its own window of the paste (`_RULES`) and at most that window's first 20,000 lines (`MAX_LINES`). Most read the first 20,000 characters (`SAMPLE_CHARS`), the YAML loader included; the JSON rule parses up to 2,000,000 (`JSON_PARSE_CHARS`), since the C JSON parser is cheap. The log-line rule reads the first 20,000 characters as every rule does, and when they are not logs, up to 2,000,000 (`LOG_LINES_CHARS`): the paste's own share. Judged on its first 20,000 characters alone, a short `kubectl describe` above long klog lines read as mixed (#3422); judged on its whole alone, log lines above a longer stack trace would. So a paste typed as logs on its first 20,000 characters is typed as before. The line cap, counted by every line end `splitlines` breaks on, bounds the rule's cost on the event loop. The classifier runs on the event loop. A JSON document over its limit does not parse and stays uncertain; a YAML document is judged on its first 20,000 characters.

- **The regex config rule and the 0.72 `UNSTRUCTURED_TEXT` default do not apply to a paste.** A paste is config only where a config parser reads it. A paste no rule claims, prose included, stays uncertain. Under 200 lines that costs nothing: the paste passes to the model as `UNSTRUCTURED_TEXT`. A paste of 200+ lines no rule claims is put to the user (§`classification_failed` Path), because there the type picks the extractor (owner, 2026-11-13).
- **Everything else runs as for an extensionless upload.** That includes the command signatures, the log patterns at the "other" threshold, and the best-effort fallback.

**The taxonomy the rules follow** (recorded on #2361, 2026-11-13). A shape gets the one type whose unified meaning is true of it and whose extractor parses it without dropping content.
- `STRUCTURED_CONFIG` means a document a config parser reads.
- A report or table a tool prints for people is `COMMAND_OUTPUT`, even when it is key-value: `kubectl describe`, `vault read` and `openssl x509 -text` are not config. The config extractor's key=value fallback read only their lines holding an `=`; since #2791 it reports such content as not parsed and the content is kept as uploaded.
- `lscpu` (§Command-Output Classification) is config because it is a flat YAML mapping, not because it is key-value.
- A shape whose extractor cannot read it gets no rule. A whitespace metrics table was one until the metrics extractor learned to read it (#2791); a rule for it waits on pastes from new scenarios, since the frozen set's held-out half has been read.

**Measured** on a frozen, hand-labelled set of 274 synthetic pastes: data from simulated incident scenarios, handed to FaultMaven by a test rig and kept in a private repository. Rules were written on a development half and gated on a held-out half (22 cases, 115 pastes), against bars stated in advance:

| Gate (held-out half) | Before | After | Bar |
|---|---:|---:|---|
| Wrong and confident | 83% | 2% | ≤ 10% |
| Logs, command output or metrics confidently typed config or code | 0 | 0 | 0 |
| Right and confident, single-shape pastes | 20% | 44% | ≥ 50% (missed; shipped on the owner's ruling) |
| A rule that adds a wrong-and-confident paste on either half ships | — | none does | none |

**The held-out half was not independent.** It was split by FaultMaven case, but the 44 cases are runs of four or five scenarios, each with runs in both halves, so 52 of the 115 held-out pastes repeat a development paste once digits are masked. On the 63 it had not seen, wrong and confident fell from 92% to 3% and right and confident rose from 10% to 34%. With near repeats removed as well (20 pastes), the figures are 75% → 5% and 31% → 12%. Precision holds; the recall gain on unseen pastes is uncertain. The next measurement splits by scenario.

Two rules failed the last gate and do not exist: a `vault read` `Key  Value` table and a Prometheus exposition. Each stays uncertain. Recall is the open side: a paste no rule claims is uncertain, which under 200 lines means it reaches the model as text and at 200+ lines that the user is asked.

### Decision order within Priority 5

1. **`VISUAL_EVIDENCE`** — image extension → 0.98+boost (max 0.99).
2. **`TRACE_DATA` vs `PROFILING_DATA`** — see [disambiguation helpers](#disambiguation-helpers).
2b. **A paste's shape** — pastes only, see above.
3. **Command output** — see [command-output classification](#command-output-classification).
4. **`ERROR_REPORT` vs `LOGS_AND_ERRORS`** — stack trace *without* timestamps → ERROR_REPORT; timestamps + log-level patterns → LOGS_AND_ERRORS. `.log` extension lowers the required pattern count (1), `.txt` needs more (2), others need strong patterns (≥3).
4b. **A JSON-lines log, any extension** — `paste_shapes.json_lines_log`, a strict reading of the paste table's JSON-lines rule → 0.88+boost (#3251). Audit and access logs carry their time under keys of their own naming and are mostly successes, so step 4's error-word and fixed-key patterns miss them, and step 5 read them as metrics at 0.50. Each line's own keys must stamp a time (a time key, or an ISO or common-log date under a key whose name contains `time`), it must carry no `parent_span_id`/`parentSpanId` (a span's key, whatever else the line carries), and its values must mark an event: a log level beside the line's body (a level name with `msg`/`message`/`event`/a payload/a rendered template/…, any level or `DEFAULT` beside a Cloud Logging entry's `logName` or `insertId`, a bunyan number with `msg`), an audit record (Vault `type` request/response, Kubernetes `auditID` with `stage` or `requestURI`, CloudTrail `eventSource` on `amazonaws.com`), an HTTP verb and a 100–599 status (or 0 beside Envoy's `response_flags`: no response sent) on a record with no parent id (`parentId`, `parent_id`), or a Docker, journald or CLEF line. The paste reading's generic nouns (`message`, `event`, any `type`, a key under `data`) also mark datasets and event streams, and this verdict is accepted without asking, so an upload does not take them. It runs after step 4, so a file step 4 types as a log is typed as before, and ahead of the config-extension rule, so a `.json` file of such lines is a log. A paste took the rule in its shape step and skips this one. An upload of JSON lines stamped with a time that this reading does not take, and that a config rule below would type silently (a `.json` file, say), is asked instead, `LOGS_AND_ERRORS` suggested first: a log in a format the reading does not know costs a question, not a wrong type. `.jsonl`/`.ndjson` get no extension rule: the shape decides, since JSON lines are also datasets and metric dumps.
4c. **A klog log, any extension** — `paste_shapes.klog_log`: klog headers on 2/3 of the non-empty lines of the first `SAMPLE_CHARS`, or of the log-line rule's window → 0.88+boost (#3422). Its level is a letter, so step 4's error-word patterns miss a klog log with no error word in it. Only the header, which no other format writes: the paste rule's ISO-and-level and logfmt readings are not asked of an upload, whose verdict is accepted without asking. Step 4's timestamp signal also takes a klog header.
5. **`METRICS_AND_PERFORMANCE`** — CSV/TSV with metric-keyword density, or JSON-array time-series shape.
6. **`STRUCTURED_CONFIG`** — config extension (`.yaml/.yml/.json/.toml/.ini/.env/.config`) → 0.92+boost; or ≥2 config patterns → 0.75+boost (not for a paste).
7. **`SOURCE_CODE`** — code extension → 0.95+boost; or ≥2 code patterns → 0.80+boost.
8. **HTML → `DOCUMENTATION`** — `.html/.htm` extension or ≥3 HTML structural patterns → 0.88+boost. Detected *before* generic documentation/text so page-like content is not misclassified.
9. **`DOCUMENTATION` vs `UNSTRUCTURED_TEXT`** — `.md/.rst/.adoc` or (≥2 markdown patterns + prose density > 0.1) → DOCUMENTATION. Otherwise `.txt` or ≥1 markdown pattern → UNSTRUCTURED_TEXT at 0.72 (not for a paste).
10. **CSV/TSV structural gate** — see [disambiguation helpers](#disambiguation-helpers).
11. **Best-effort fallback** — if any content score ≥1, return the winning type with confidence 0.50 and `source="rule_based_best_effort"`, `classification_failed=True`.
12. **True fallback** — nothing matched: `UNSTRUCTURED_TEXT` at 0.30, `classification_failed=True`.

### Extension-sensitive LOGS_AND_ERRORS thresholds

| Extension | Patterns required | Confidence ramp |
|---|---|---|
| `.log` | 1 text OR 1 structured | 0.88 – 0.97 (`0.88 + min(score, 3) * 0.03`) |
| `.txt` | 2 text OR 2 structured | 0.85 – 0.94 |
| other | 3 text OR 3 structured | 0.88 – 0.95 |

This encodes the intuition that `.log` is itself strong evidence, `.txt` is ambiguous, and unknown extensions need to earn the classification through content patterns alone.

---

## Command-Output Classification

Tier 0 recognizes **14 Linux/Unix commands** via `COMMAND_OUTPUTS` (classifier.py). Each command requires **≥2 pattern matches** to classify — this limits false positives from content that incidentally contains a single header-like line.

Commands route to the detailed `DataType` whose extractor produces the best structural index:

| Commands | Detailed type | Extractor | Rationale |
|---|---|---|---|
| `top`, `ps`, `vmstat`, `iostat`, `netstat`, `free`, `df`, `lsof` | `COMMAND_OUTPUT` | CommandOutputExtractor | Tabular resource-monitoring output; extractor parses process tables, IO stats, disk usage |
| `dmesg`, `journalctl`, `strace`, `ltrace` | `LOGS_AND_ERRORS` | LogsAndErrorsExtractor | Time-ordered log-like output with severity/context |
| `perf` | `PROFILING_DATA` | ProfilingExtractor | Performance counter / hotspot data |
| `lscpu` | `STRUCTURED_CONFIG` | ConfigExtractor | A flat `Key: value` mapping the YAML parser reads whole (a key-value report a parser cannot read is `COMMAND_OUTPUT`, #2361) |

Pattern table (excerpts — see `COMMAND_OUTPUTS` in `classifier.py` for the authoritative set):

```python
"top": {
    "type": DataType.COMMAND_OUTPUT,
    "patterns": [
        r"top\s+-\s+\d{2}:\d{2}:\d{2}\s+up",
        r"Tasks:\s+\d+\s+total,\s+\d+\s+running",
        r"%Cpu\(s\):",
        r"KiB Mem\s*:",
        r"PID\s+USER\s+PR\s+NI\s+VIRT\s+RES",
    ],
    "confidence": 0.95,
},
"dmesg": {
    "type": DataType.LOGS_AND_ERRORS,
    "patterns": [
        r"^\[\s*[\d\.]+\]",
        r"\bkernel:\s",
        r"\bLinux version\s",
    ],
    "confidence": 0.95,
},
"lscpu": {
    "type": DataType.STRUCTURED_CONFIG,
    "patterns": [
        r"Architecture:\s+\w+",
        r"CPU\(s\):\s+\d+",
        r"Model name:\s+",
    ],
    "confidence": 0.95,
},
```

Adding a command means appending to `COMMAND_OUTPUTS` with ≥2 patterns and a confidence.

---

## Disambiguation Helpers

### `_disambiguate_profiling_vs_trace()`

Both data types have numeric ID patterns that can look similar. Rules:

- **Trace wins** if ≥2 of four patterns match:
  - `(traceId|trace_id)["\s:]+[a-f0-9]{32}` — OpenTelemetry trace IDs
  - `(spanId|span_id|parentId)["\s:]+[a-f0-9]{16,}` — span IDs
  - `"(serviceName|service\.name)"` — service mesh identifier
  - `(?m)^(?>.*?"operationName").*"spans":\s*\[` — Jaeger structure (from the first `"operationName"` on a line only, so the line is read once)
- Otherwise, **profiling wins** if ≥1 of four patterns match:
  - `\bncalls\s+tottime\s+percall\s+cumtime` — cProfile header
  - `[\w.];[\w.]+\s+\d+` — flame-graph syntax (a `foo;bar;baz 123` chain matches exactly where its last two frames do)
  - `\d\s+calls?\s+in\s+[\d\.]+\s+seconds` — profiling summary
  - `filename:lineno\(function\)` — cProfile format

Confidence: TRACE_DATA at 0.95+boost, PROFILING_DATA at 0.92+boost.

### CSV/TSV structural gate

Best-effort fallback for `.csv/.tsv` files uses **structural analysis** rather than vocabulary scoring. The reason: cell content produces cross-type false positives ("error" → LOGS, "interface" → CODE, "cpu" → METRICS).

A CSV/TSV file is classified as `METRICS_AND_PERFORMANCE` (at 0.55, `classification_failed=True`) when **all three** hold:

1. **Structural breadth**: ≥5 columns (a data export, not a lookup table).
2. **Data density**: ≥10 data rows in the sample (a real dataset, not a stub).
3. **Numeric/metric evidence**: numeric-cell ratio ≥10% OR ≥1 metrics-vocabulary keyword matched.

Otherwise the file falls back to `UNSTRUCTURED_TEXT` at 0.45, also with `classification_failed=True`. Both paths populate `suggested_types`; what the pipeline then does depends on whether an extractor would read the file (see [§`classification_failed` Path](#classification_failed-path-cooperative-clarification)).

---

## Confidence Thresholds

Named in `CONFIDENCE_THRESHOLDS` (classifier.py):

```python
CONFIDENCE_THRESHOLDS = {
    "classification_failed": 0.50,   # below → classification_failed=True → clarification (an extractor would run) or passthrough
    "auto_accept": 0.85,             # at/above → auto-accept in downstream UX
}
```

Thresholds are named so downstream UX (cooperative-clarification injector, agent tools) can reason about confidence bands symbolically.

A third threshold — `LOW_CONFIDENCE_THRESHOLD = 0.65` — lives in `core/preprocessing/evidence_metadata.py` and captures the "classified-but-shaky" band between `auto_accept` (0.85) and `classification_failed` (0.50). When the per-attempt confidence falls in `[0.50, 0.65)`, the context_builder attaches `confidence="low"` to the `<evidence>` element in the agent prompt so the LLM treats the row as a hint rather than an assertion. Above 0.65, no marker is attached.

### Confidence boosts by content origin

Two classification paths add a small confidence bump for signals that ride alongside the content. They are applied at their own sites, not by a shared step. `_classify_from_source_url` adds the page-capture bump **inside its URL-pattern loop**, so it is reached only when a pattern matches; a capture from an unlisted host falls through to a later priority and receives nothing. `_classify_with_rules` computes the file-upload bump once and applies it at each of its return sites, including the extension-definitive image branch that does no content scoring at all. **Every site clamps**, so the realised bump is often smaller than the table's nominal value — the image branch caps at 0.99 against a 0.98 base, yielding 0.01 rather than 0.03.

| Origin | Boost | Reason |
| --- | --- | --- |
| `file_upload` | `FILE_UPLOAD_CONFIDENCE_BOOST = 0.03` | A real filename + extension is a weak but real signal. Nominal: each return site clamps, so a branch already near its ceiling realises less. |
| `page_capture` | `PAGE_CAPTURE_CONFIDENCE_BOOST = 0.02` | The URL is the strongest available signal for that source type. Applied only on a URL-pattern match; no DOM structure is inspected on this path. |
| `text_paste` / chat-paste | `TEXT_PASTE_CONFIDENCE_BOOST = 0.0` | **Deliberately zero.** Paste content is format-neutral — there is no filename, no extension, no source URL. A nonzero boost would override rule-based signals that are doing the actual work. ISS-053. |

The explicit zero is documented as a constant rather than left implicit because the boost table is the single audit point operators check when classification confidence looks off.

---

## `classification_failed` Path (Cooperative Clarification)

When classification produces `confidence < 0.50`, or when the CSV/TSV structural gate yields low-confidence results, `classification_failed=True`.

**Only an upload an extractor will read is put to the user (#2355).** `PreprocessingService` runs no extractor, whatever the type, on an upload under `MIN_EXTRACTION_LINES` (200) lines and within `MAX_STORED_EXTRACT_CHARS` (the small-file passthrough hands the raw content to the model) or on a shape-valid page capture at any length (the page-capture passthrough). There the type sets only labels (the `data_type` attribute, the "classified as …" wording of the implicit query on a paste sent without a message, the `deep_analysis` framing line) and whether bare epoch integers count as timestamps. Asking there held the upload out of the turn over a label that changes nothing the model reads: the prompt saw only a three-line preview, the upload was excluded from the forced directed analysis, and full analysis waited two more user turns (the choice, then "Analyze it now"). So such an upload takes its passthrough typed `UNSTRUCTURED_TEXT`, not the guess the classifier could not stand behind, with no card. Bare-epoch timestamp parsing still follows the guess, as it did under the placeholder, so an unconfirmed config does not start reading `2147483647` as a date. The result's `evidence_metadata.classification` records the verdict as uncertain (`failed=True`, `suggested_types`), but intake does not persist it (#1710); `faultmaven_preprocessing_uncertain_classification_total{outcome}` (`clarification`, `passthrough`) is the lasting record. The passthroughs decide this themselves: the clarification placeholder sits directly before the extractor dispatch, so an upload either passthrough takes is never carded, and a passthrough added later inherits the rule. The small-file line count treats a final newline as the end of the last line, not the start of another. **Past `MAX_STORED_EXTRACT_CHARS`** (under 200 lines; #2789) the type does pick what the model reads: a confident upload goes to its extractor. An uncertain one there is still not put to the user, by ruling rather than because its type would be inert (owner, 2026-11-14): it takes the passthrough typed `UNSTRUCTURED_TEXT`, stored cut head and tail like any extract.

A third trigger — **short-text ambiguity** — also sets the flag:

| Constant | Value | Role |
| --- | --- | --- |
| `_SHORT_TEXT_MAX_CHARS` | 1500 | Upper bound on content length for the guard to fire. |
| `_SHORT_TEXT_MAX_LINES` | 25 | Upper bound on line count for the guard to fire. |
| `_AMBIGUITY_MIN_DISTINCT_CATEGORIES` | 3 | Min number of distinct rule-based categories whose patterns scored on the sample for the content to be flagged ambiguous. |

When a `.txt` file (not a paste, #2361) lands inside both size bounds **and** triggers patterns in 3 or more distinct categories (e.g. a 20-line snippet that matches log, config, and code patterns simultaneously), `_assess_short_text_ambiguity()` forces `confidence = 0.40` and re-emits the result with `classification_failed=True`. Without the guard, the rule-based scorer often returns one of the matched categories at 0.60+ on weak evidence, a confident verdict the content does not support. Text inside these bounds is always under `MIN_EXTRACTION_LINES`, so since #2355 the guard never puts a card in front of the user: the upload passes to the model raw as `UNSTRUCTURED_TEXT`, recorded as uncertain. ISS-023.

Inside the guard, the per-category pattern checks themselves have signal-strength bars: **log-line shape requires at least two line-start datetime matches** before LOGS_AND_ERRORS counts as a candidate (ISS-050). A single datetime inside prose — e.g. a maintenance-window header like "scheduled for 2026-05-14 14:00 UTC" — is too weak; counting it would mis-suggest LOGS for any short notice that mentions a date. URL, email, code-fence, JSON-shape, and key:value patterns each contribute a single category vote on first match.

Every classification_failed path populates `ClassificationResult.suggested_types` with 2–3 candidate DataTypes from the scoring pass. Where an extractor would run, the service short-circuits extraction and returns a placeholder `PreprocessingResult` with:

- `extraction_method = "classification_failed"`
- Content: a user-facing text like `[Classification uncertain for 'foo.csv' — requesting user input] Suggested types: metrics_and_performance, unstructured_text`
- `extraction_metadata.suggested_types`: list of candidate DataType values (as strings)

The turn still runs, but the prompt carries the placeholder and its preview (`_build_content_preview`: the first three non-empty lines of a text upload, headed with how many lines the upload has, `Preview: the first 3 of 204 lines`, #3422), not the content. The implicit query of a turn sent without a message names no type for such an upload (`generate_implicit_query`'s `type_asked`): its `data_type` is the guess the user is asked to settle, not a classification (#3422). The upload does not force directed analysis (`_turn_delivers_evidence_bearing_attachment` excludes it, #708); the raw file stays stored and searchable, so the model may still open it with `search_file`. The reply says the upload has not been analyzed yet (`_clarification_note_for_failed`, #693). After the turn runs, `_build_classification_clarification` (`investigation_service/clarification.py`, called from `process_turn`'s `_absorb_engine_result` phase) injects **DECIDE suggestions** ahead of the engine's follow-ups in `TurnResponse.suggested_actions`.

**One set of cards per failed attachment, not per turn.** The `files` cap is `maxItems: 1`, but `pasted_content` is a separate form field that legitimately rides alongside a file, and the paste arm reaches `classification_failed` on its own — so a turn carries up to **two** attachments and both can fail. Each failed attachment gets up to 3 type-specific cards plus a **"Something else"** fallback, so a paste+file turn where both fell below threshold emits up to **8** cards spanning two attachments (#1222). The emitter does not reason from any field's cap; it clarifies whatever failed.

Each card carries:

| Field | Content |
|---|---|
| `payload` | The click-to-send message, naming the attachment the way the **user** knows it (`_clarification_subject`): a real file is *"Treat the file you shared (\"foo.csv\") as metrics or performance data."*; a paste is *"Treat the text you pasted as …"*, a capture *"Treat the page you captured as …"*. Never the minted `pasted-content-<ts>.txt` transport name (#1198/#666). |
| `label` | The button, always naming its subject — *"Metrics (foo.csv)"*, *"Metrics (pasted text)"*. Unconditionally, including for a lone attachment: a bare *"Metrics"* is a standing generic, and since a question now outlives its turn, a user typing that shorthand while looking at a later turn's cards resolved onto the earlier file. |
| `intent` | The engine-owned `file_reclassification` intent — `{"type": "file_reclassification", "file_id": …, "data_type": …}`. |

**The intent is the contract, not the text.** Every card has carried a `file_reclassification` intent since the cross-client resolution contract landed. Clients forward it on click, and the SERVICE handler (`_handle_file_reclassification`) re-runs preprocessing under `user_override` **mechanically — no LLM call**, so the choice can never be misread as an analysis request (e.g. deep-analyzing the file instead of re-labeling it). The `payload` remains the human-readable record of the choice; intent routing takes precedence over it server-side. A user who *types* a choice instead of clicking reaches the same handler through `IntentResolver` — see [choice-response-resolution.md](../investigation-engine/choice-response-resolution.md).

**The question outlives its turn, for a bounded number of turns.** `case.last_suggestions` is server-side memory (never rendered — the cards come from the TurnResponse), and it is rebuilt every turn, so a clarification the user did not answer used to vanish the moment anything else happened: answering one of two questions deleted the other (#1222), and ignoring the question entirely deleted it outright (#1245). Every stored entry now carries the turn that offered it (`offered_turn`) and the target file's `data_type` at that moment (`offered_data_type`), and an unanswered clarification is carried forward while all of:

- it is at most `CLARIFICATION_CARRY_TURNS` (**3**) turns old — offered on turn *T*, answerable on *T+1…T+3*;
- at most `CLARIFICATION_SPAN_CAP` (**3**) attachments are on offer, newest first, whole attachments admitted or dropped;
- no already-admitted attachment answers to the same typing (below);
- the target file is still in the case, the case is not terminal, and the file's `data_type` still matches `offered_data_type` — a change means the file was reclassified by *some* path, so the question is answered, whoever answered it.

**Two attachments a typed answer cannot tell apart are never on offer together.** The card wording is not, and cannot be, unique: two pastes are "the text you pasted" in every payload and "pasted text" in every label — that wording is ours by design, the minted `pasted-content-<ts>.txt` is a transport name the user never saw, and the turn number is not an identity (#1264). So uniqueness is a property of admission rather than of copy: an attachment joins the on-offer set only if none of its matchable strings (payload or label, folded the way `IntentResolver` folds them) already belongs to an admitted one. The older of an indistinguishable pair is simply not offered — which is where it was before #1245, so nothing regresses. Behind that, the resolver refuses outright to resolve a string that would answer two ways.

Engine follow-ups (confirmation, status transition) are not clarifications and expire after one turn. An entry with no `offered_turn` is treated as expired: it was not written by the turn seam, so nothing knows what turn it belongs to.

**A turn that closes the case offers nothing.** `_handle_file_reclassification` refuses on a terminal case, so a card there would be a button that answers 422 while the typed route is dropped by the liveness rule. The cards are derived from what survived storage, so one rule decides both and the note is suppressed with them.

When the user clicks a card, the next turn resolves the intent structurally. No re-classification at the classifier layer, no new LLM integration — deterministic post-turn injection using the existing DECIDE suggestion plumbing.

A rejected alternative: an "LLM rescue" pass that would auto-classify ambiguous files via a cheap LLM call. Rejected because DECIDE suggestions are zero-cost, user-authoritative (ground truth), and have no telemetry prerequisite. #2355 re-examined a model tier (the `classifier` role, and a hosted decision model) for the short uploads that #2361 leaves uncertain, and declined it: below `MIN_EXTRACTION_LINES` and within `MAX_STORED_EXTRACT_CHARS` a better guess changes nothing the model reads (past that bound, only a confident guess would pick an extractor), so the passthrough above removes the cost a model tier would only have reduced.

A parallel path exists for `UNANALYZABLE`:

- `extraction_method = "none"`
- Content: `[File 'foo.bin' marked as UNANALYZABLE — reference only, no analysis performed]`
- Signals: VISUAL_EVIDENCE when vision is disabled, or a user-opted-out file type.

Both placeholder paths produce real `PreprocessingResult` objects so the downstream Evidence pipeline handles them uniformly.

---

## Telemetry

`DataClassifier.classify()` is decorated with `@_opik_track_classifier` (classifier.py). When Opik is installed **and** tracing is enabled (`OPIK_ENABLED=true`), every call produces a span tagged with:

- `source:<source>` — user_override / agent_hint / source_url / browser_context / rule_based / rule_based_best_effort
- `data_type:<detailed_value>` — e.g., `logs_and_errors`, `command_output`
- `confidence:<bucket>` — `high` (≥0.85), `medium` (0.50–0.85), `low` (<0.50)
- `classification_failed:<bool>`

This lets us query classification distributions (e.g., "what fraction of turns hit `rule_based_best_effort` last week?") and detect pattern drift without touching logs. When Opik is not installed the decorator is not applied at all, and when tracing is disabled the wrapper re-checks the flag on every call and runs the undecorated function — so no Opik client is constructed either way.

Independent of tracing, `PreprocessingService.classify_and_extract` counts every `classification_failed` verdict on the Prometheus counter `faultmaven_preprocessing_uncertain_classification_total{outcome}`: `clarification` where an extractor would run and the user is asked, `passthrough` where none would and the upload goes to the model as `UNSTRUCTURED_TEXT` (#2355). It counts at preprocessing, before per-case dedup, so a re-sent duplicate counts again. It is the only always-on record of how often the rules cannot decide: no card shows for a passthrough, and intake persists no verdict.

---

## Future Work

- **Classification telemetry dashboard.** Use the Opik tags above to visualise classification outcomes over time and flag pattern drift (e.g., new URL patterns that should be added, command-output variants that are being missed).
- **Cooperative-clarification "pick one" visual grouping** (frontend UX polish). Today up to 8 clarification suggestions — 3–4 per failed attachment, and a turn can carry two — render as a flat list of clickable bullets. Functionally correct, but not framed as mutually-exclusive alternatives, and with two attachments in play the grouping is carried only by the label qualifier (*"Metrics (foo.csv)"* vs *"Metrics (pasted text)"*). A `<ClarificationGroup>` component per attachment, with an "Is this …?" header naming its subject, would improve discoverability and make the per-attachment structure visible rather than inferred. Tracked as a Dashboard/Copilot frontend task; not blocking any backend behavior.
