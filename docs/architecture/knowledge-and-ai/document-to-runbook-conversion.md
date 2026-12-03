# Runbook Conversion (Document + Case Sources)

**Document Type:** Feature Specification
**Version:** 2.0
**Status:** Implemented
**Date:** 2026-03-26

---

## Executive Summary

This specification defines the runbook conversion feature that generates standardized runbook files from two sources:

1. **Document-to-runbook**: Uploaded documents (PDF, DOCX, TXT, Markdown, HTML) are analyzed for failure modes and converted to runbooks.
2. **Case-to-runbook**: Resolved investigation cases are converted to runbooks using the root cause, solutions, and evidence collected during the investigation.

Both sources produce output compliant with the [Runbook Content Architecture](./runbook-content-architecture.md) and share the same draft review workflow (edit → verify → ingest).

### Objectives

1. Reduce the manual effort required to populate the Knowledge Base with properly structured runbooks.
2. Enforce the "one runbook = one failure mode" rule automatically by detecting and splitting multi-topic source documents.
3. Maintain quality standards by gating all generated output through the existing `kb-validate` pipeline and quality scorer.
4. Keep generated runbooks as non-searchable drafts until a human explicitly promotes them to `verified` status.
5. Close the knowledge flywheel: a resolved case produces a draft runbook that, once human-verified, re-enters investigation as searchable, self-contained cause→fix units. (The KB cause seeder, which also instantiated them as *structured causal candidates* from an extracted graph record, was removed in fm#1295.) See §6.6 **Flywheel closure**.

### Non-Goals

- Real-time URL scraping or web page fetching. Users save web content to a file before uploading.
- Batch upload UI. Batch conversion is achieved by looping over the single-file API endpoint.
- Automatic ingestion into ChromaDB. Drafts remain outside the vector store until manually verified.

---

## 1. System Architecture

### 1.1 High-Level Flow

```mermaid
sequenceDiagram
    participant U as User (Dashboard)
    participant API as FaultMaven API
    participant DP as DocumentParser
    participant LLM as KNOWLEDGE_PROVIDER
    participant VAL as kb-validate
    participant QS as QualityScorer
    participant FS as FileStorage
    participant DB as SQLite/PostgreSQL

    U->>API: POST /api/v1/knowledge/convert (file + scope)
    API->>DP: Parse document to plain text
    DP-->>API: extracted_text, source_metadata
    API->>LLM: Analyze text -- identify failure modes
    LLM-->>API: failure_mode_list (1..N)
    loop For each failure mode
        API->>LLM: Convert to runbook (template + failure mode context)
        LLM-->>API: runbook_markdown
        API->>VAL: Validate (Gate 1: metadata, Gate 2: structure)
        VAL-->>API: validation_result
        API->>QS: Score quality
        QS-->>API: quality_score
        API->>DB: Create ConversionDraft record (its text in conversion_drafts.content)
    end
    API->>DB: Record the source's name, size and type (uploaded_files, storage_ref NULL)
    API->>FS: Delete the uploaded temp file (sources are not retained, §9.4)
    API-->>U: ConversionResponse (drafts[], source_file, warnings)
```

### 1.2 Component Diagram

```mermaid
graph TD
    subgraph "Dashboard"
        UI[ConvertDocumentPage]
    end

    subgraph "API Layer"
        EP[POST /knowledge/convert]
        EP2[GET /knowledge/conversions/{id}]
        EP7[GET /knowledge/conversions/by-case/{case_id}]
        EP3[PUT /knowledge/conversions/{id}/drafts/{draft_id}]
        EP4[POST /knowledge/conversions/{id}/drafts/{draft_id}/verify]
        EP5[DELETE /knowledge/conversions/{id}/drafts/{draft_id}]
    end

    subgraph "Domain Services"
        CS[ConversionService]
        KS[KnowledgeService]
    end

    subgraph "Infrastructure"
        DP[DocumentParser]
        LLM[LLMRouter - KNOWLEDGE_PROVIDER]
        VAL[RunbookValidator]
        QS[QualityScorer]
        FS[FileStorage]
        VDB[(ChromaDB)]
        DB[(Database)]
    end

    UI --> EP
    UI --> EP2
    UI --> EP3
    UI --> EP4
    UI --> EP5
    EP --> CS
    EP4 --> KS
    CS --> DP
    CS --> LLM
    CS --> VAL
    CS --> QS
    CS --> FS
    CS --> DB
    KS --> VDB
```

### 1.3 Module Placement

The conversion feature is a **domain service** within the knowledge module. It does not own its own database tables -- it creates `KnowledgeItem` records via the existing knowledge infrastructure and stores conversion metadata in a new `conversion_jobs` table.

```
faultmaven/modules/knowledge/
    domain/
        services/
            conversion_service/        # NEW -- orchestrates the pipeline
            document_parser.py         # NEW -- text extraction from file formats
        models/
            conversion.py             # NEW -- ConversionJob, ConversionDraft models
    api/
        conversion_routes.py          # NEW -- /knowledge/convert endpoints
```

This placement follows the established pattern: conversion is business logic that creates knowledge items through the existing knowledge module contracts.

### 1.4 Two Conversion Sources

Both sources use the same downstream pipeline (LLM generation with canonical template, validation, quality scoring, draft persistence) but differ in input:

| Aspect | Document Source | Case Source |
|--------|----------------|-------------|
| **Entry point** | `POST /knowledge/convert` (file upload) | Copilot RESOLVED-turn *"Generate runbook from this case"* affordance (chat-only; no HTTP endpoint) |
| **Preprocessing** | 6-stage pipeline (extract, PII, triage, etc.) | None (case data is already structured) |
| **Analysis** | LLM identifies failure modes from text | Single failure mode from case root cause |
| **Source material** | Extracted document text | Assembled from case title, description, root cause, solutions, hypotheses, evidence |
| **Tracking** | `source_type = "document"` on ConversionJob | `source_type = "case"`, `case_id` populated |
| **Dashboard** | Drafts tab on KB page | Drafts tab on KB page (case-sourced drafts shown with "from case" badge) |

The source material is held to `CASE_SOURCE_MAX_CHARS` (100,000 characters) before redaction: over it whole parts are cut in a fixed order and a marker line is added, and a case whose uncut parts alone pass it is refused (`conversion_service/case_source.py`; [Principle 14's in-process table](../core-architecture/architectural-design-principles.md#14-bounded-execution)).

The `ConversionService.convert_from_case()` method constructs a `FailureModeAnalysis` from the case data and calls `_convert_single_failure_mode()` — the same method used for document-driven conversion. This ensures identical template compliance, validation, and quality scoring.

**A case is authored under the case policy, not the document's (#1880).** A case names an incident in its title and statement. A runbook is reusable knowledge. A case also records no technology: what it holds is the user's own service ("checkout"), and a runbook's `service` is the technology ("postgresql"). So the case path supplies no `service`, no `symptom_class` and no title. `_convert_single_failure_mode(case_id=…)` tells the model to write a de-identified failure-mode title and to infer `service` and `symptom_class` from the source material. The id is minted after the write, from the frontmatter the model produced (§5.3), and the draft is named by the produced title. The rules come from `faultmaven/modules/knowledge/domain/case_authoring.py` (`CASE_ID_RULE`, `TECHNOLOGY_RULE`, `DE_IDENTIFICATION_RULES`).

**Case-data extraction for this path is single-sourced**: the chat-side dispatcher (`RunbookCreator.handle_runbook_creation`, `milestone_engine/runbook_creation.py`) builds the `CaseConversionRequest` via the `CaseConversionRequest.from_case(case, scope=...)` factory in `faultmaven/modules/knowledge/domain/models/conversion.py`, never via inline extraction. A static guard test (`TestCaseConversionUsesFactory`) pins this so a future regression can't reintroduce a parallel extraction path.

It is the only case→runbook writer. A second one — the knowledge-suggestion extraction (`POST /cases/{case_id}/extract-knowledge` into a platform-admin review queue that published at global scope) — was removed whole in #1897, with no replacement: a case-generated runbook lands in its owner's personal scope, and nothing promotes it to the global tier.

**One trigger path for the Case Source — chat-initiated (Copilot) only.** On the RESOLVED ack-turn, the agent emits a DECIDE *"Generate runbook from this case"* suggestion (shown iff `runbook_conversion_ready`, §1.1). Clicking submits the precomposed payload, which routes via exact-match dispatch in `_process_terminal_turn` to `_handle_runbook_creation`. That handler runs the pre-flight gates (content readiness + existing-draft idempotence + similarity dedup) synchronously, then kicks off the conversion pipeline as a fire-and-forget background task (`asyncio.create_task` wrapping `_run_runbook_conversion`). The agent reply returns immediately ("Creating a runbook draft from this case. It will appear in the case creator's **Knowledge Base > Drafts** in the Dashboard once generation finishes."). When the background task finishes (success, no-drafts, or exception), it appends a `role="system"` completion message to `case.messages` with the outcome — naming the draft on success ("The runbook draft **X** is ready in the case creator's **Knowledge Base > Drafts** in the Dashboard."), or stating that nothing was saved and pointing at manual authoring in the Dashboard Knowledge Base on no-drafts or exception. The append acquires the per-case lock to avoid interleaving with a concurrent Q&A turn, and notification-write failures are logged but never propagate. The row is a SYSTEM_NOTICE rendered to every reader of the case (copilot#209), so each notice is true for the creator, the driver and a read-only teammate alike. See `investigation-lifecycle-logic.md §1.7.3` for the chat-side flow in full.

There is **no Dashboard-initiated case→runbook path**: the Dashboard is view-only for case runbooks, and the former `POST /knowledge/convert-from-case` endpoint was removed in Phase 5.1 (it was dead — it 503'd in production because nothing wired `app.state.case_repository`).

**Case conversion lookup**: `GET /knowledge/conversions/by-case/{case_id}` returns the conversion job and drafts for a specific case (used by the Dashboard Runbook tab for viewing).

### 1.1 Soundness gate: only an authority-grounded cause may seed the KB (§7)

Auto-converting a case into a runbook seeds *reusable* knowledge, so it carries the first soundness guarantee (NO INCORRECT CONCLUSION) one step further than a single investigation: a confidently-wrong cause that becomes a runbook can mislead every future case that retrieves it. Both case-sourced paths therefore gate on a single assurance grade before any conversion runs.

`grade_cause_assurance(case)` (in `faultmaven/core/investigation/cause_assurance.py`) classifies the case's identified cause into one of three mutually-exclusive grades:

| Grade | Meaning | Convertible? |
|-------|---------|--------------|
| `CONFIRMED` | ≥1 VALIDATED root borne out by a **counterfactual confirmation** — a SUPPORTS evidence link backed by a `causal_absence_evidence` row on that root (the cause was removed and the problem went with it; M2 gone⇒gone). | **Yes** |
| `MECHANISTIC` | ≥1 VALIDATED root (empirical rung evidence or a deductive derivation), but none counterfactually confirmed. | No |
| `NO_ROOT` | No VALIDATED root at all — a bare `RootCauseConclusion` is LLM prose with zero causal graph. | No |

Only `CONFIRMED` clears the bar. Validation method never raises the grade — a deductive derivation rests on model-mediated refutations plus an asserted-exhaustive differential, so it stays `MECHANISTIC` without the confirmation. The two held grades are distinguished in the user-facing copy for *different* reasons (confirm the cause vs. identify one).

**One canonical predicate.** The grade is one input to a single source-of-truth predicate, `runbook_conversion_ready(case)` (in `cause_assurance.py`): a case is convertible iff it has a verified problem definition **and** a `CONFIRMED` cause with a populated `RootCauseConclusion` record **and** an actionable solution. Every case→runbook gate defers to it, so the offer boundary and the enforcement boundary cannot drift (#698): the RESOLVED offer affordance (`_runbook_suggestion`) is shown iff the predicate holds — identical to the boundary `assess_runbook_readiness` treats as `NOT_SUITABLE` — so a case is never offered-then-denied. The grade half enforces soundness (no confidently-wrong cause becomes reusable knowledge); the problem-definition and actionable-solution halves enforce that the runbook won't be a shell the LLM has to fabricate content for.

**Actionable solution means a fix the user executed, not one that was merely floated.** A resolved case accumulates every fix the agent proposed in `case.solutions`, including offers that were replaced before the user ran them and proposals the engine refused as fixes. The engine never stamps per-`Solution` lifecycle fields (`applied_at`/`verified_at`/`effectiveness` are unset) — the live signal is the `ProposedAction` a solution is co-created with (same `description`/`commands`). `solution_outcome(solution, proposed_actions, record)` (in `case/domain/models/solution.py`) reads its `state`/`action_type` and the case's outcome record (`progress.outcome`; #3140 S4c-2b):

- `APPLIED` — a matching action ran: `executed_actions(record, actions)`, the accepted actions the record's attempts hold (every accepted `SOLUTION`) and the accepted `MITIGATION`s, the same read the report's fix sections take.
- `FAILED` — never executed or refused: no matching action accepted as a fix, and one `superseded`/`rejected` (replaced while pending, never run) **or** engine-downgraded to `DIAGNOSTIC` (refused as a fix).
- `PROPOSED` — otherwise (pending, uncorrelated, or accepted but not on an absent or stale record); surfaced but flagged unconfirmed.

**Deliberate limit.** `accepted` means the user *executed* the fix, not that it *worked* (that is the case-level `solution_verified` / the resolution itself), and the engine records no per-fix success signal. An executed fix that failed is indistinguishable from one step of a compound remediation — both are `accepted`, neither is superseded — so the classifier does **not** infer failure from ordering (e.g. "a later `SOLUTION` exists, therefore the earlier executed fix failed"). Doing so would wrongly drop real remediation and could block a legitimate conversion. Excluding only the unambiguous never-executed/refused cases keeps the guarantee one-directional: a never-run fix is never laundered in, and a fix the user actually ran is never dropped.

This drives two guards against **solution laundering** (a never-run fix's commands surfacing verbatim as a runbook's remediation): (1) `has_actionable_solution` ignores `FAILED` solutions, so a case whose only actionable fixes were never executed is not convertible; (2) `CaseConversionRequest.from_case` **drops** `FAILED` solutions from the source material and outcome-tags the survivors (`Outcome: applied` / `Outcome: proposed`), ordered executed-first, so the conversion prompt treats fixes the user ran as remediation material and unconfirmed proposals as candidates. A case with no compliance chain (e.g. a stub) classifies its solutions `PROPOSED` and surfaces them all, preserving the prior behavior. A case with no record has no executed action: a solution with an accepted `SOLUTION` or `MITIGATION` match reads `PROPOSED`, surfaced and flagged unconfirmed, and one with no accepted fix among its matches but a superseded, rejected or accepted-`DIAGNOSTIC` one still reads `FAILED` and is dropped.

**Case→runbook is chat-initiated only.** There is no case-conversion HTTP endpoint (the dead `POST /knowledge/convert-from-case`, which 503'd in production because nothing wired `app.state.case_repository`, was removed in Phase 5.1). The Dashboard is view-only for case runbooks. The single live trigger is the *"Generate runbook from this case"* DECIDE suggestion on RESOLVED turns; **acting on it** routes through `_handle_runbook_creation`, which runs `evaluate_runbook_suggestion` → `assess_runbook_readiness` (the predicate above) and, on a non-convertible case, returns `NOT_READY` with **no draft side effect**.

**Idempotence (unique runbook per case).** Before generating, both the chat handler and — authoritatively — the service funnel (`_convert_from_case_impl`) call `get_conversion_by_case`: a case that already produced a **live** draft (`DRAFT`/`VERIFIED`) is refused with `CASE_RUNBOOK_EXISTS`, so the same case never yields a second runbook. A case whose only prior drafts were **discarded** (or whose prior attempt failed with no drafts) is free to regenerate. The in-flight lock in `convert_from_case` covers the concurrent double-fire race; this persisted-job check covers the sequential repeat. The funnel additionally rejects a request with no root-cause text (`MISSING_ROOT_CAUSE`) as defense-in-depth — a runbook with no root cause is not reusable knowledge.

**Provenance-based uniqueness (across cases) — removed.** The KB cause seeder (fm#1295) once stamped the runbook a cause was seeded from, and a sync tier above the similarity dedup read that stamp to suppress the "Generate runbook" offer and to name the covering runbook. The seeder's writer was removed in #1307, the `001` baseline re-provisioned every deployment, and #1921 deleted the dead readers (`seeded_provenance`, the offer-gate check, the Step 0 branch of `_handle_runbook_creation`, `KnowledgeService.get_runbook_title`). The cross-case tier is now the similarity dedup alone: `evaluate_runbook_suggestion`'s `SIMILAR_FOUND` verdict (≥ 0.70 best-chunk match) stops the turn and offers the choice — stated as overlap, never as coverage; a draft is created only on explicit "generate anyway" confirmation (see `runbook-dedup.md`). The manual `POST /knowledge/runbooks/create` path stays open for a user who wants a distinct runbook anyway.

> **Rejected alternative:** an earlier gate keyed on the *negative* predicate "cause validated only by fallback support." It returned False for the `NO_ROOT` case (no validated root is not "fallback-only"), so a pure-prose `RootCauseConclusion` slipped through. Gating on the positive top grade closes that hole — a record with no validated root is graded `NO_ROOT`, never `CONFIRMED`.

---

## 2. Preprocessing Pipeline

Before the source document reaches the LLM, it passes through a preprocessing pipeline that extracts text, removes noise, enforces size limits, checks for sensitive content, and triages non-actionable documents. This pipeline runs entirely server-side — the user uploads a file and receives either converted drafts or a rejection with explanation.

### 2.1 Pipeline Flow

```text
Upload (file + scope + metadata)
  │
  ├── 1. Format Extraction
  │     PDF/DOCX/HTML → plain text with structure preserved
  │     Markdown/TXT → pass through
  │     The pipeline's own DocumentParser (modules/knowledge/domain/
  │     services/document_parser.py, called at preparation.py:553), not
  │     the case-evidence extractors in modules/preprocessing/
  │     Stages 0-5 run in a worker process, one per conversion, under two
  │     slots (Principle 14, #2622): started by spawn, it imports the
  │     parsers, the secret patterns, token counting and frontmatter, and
  │     sets its own memory limit, which grows with MAX_UPLOAD_SIZE_MB. No
  │     slot free within 120 s: REJECT with HTTP 503 / CONVERSION_BUSY +
  │     Retry-After. A PDF page pypdf's budgets refuse is skipped and named
  │     in a warning. A worker past 120 s is
  │     killed; it, a document-level budget, or refused pages leaving too
  │     little to convert: REJECT with HTTP 422 / DOCUMENT_TOO_COMPLEX, as
  │     is a worker past its memory limit, or one a signal kills while its
  │     parser reads the file. Any other end of the worker answers 500 with
  │     the request id. Corruption pypdf reports as a limit stays FILE_CORRUPT.
  │     No text to read, in any format: REJECT with HTTP 422 /
  │     NO_TEXT_LAYER. That is a scanned PDF, a PDF with no pages or with a
  │     page tree pypdf reads as empty, or a file of whitespace. The text
  │     is refused once it passes 3,840,000 characters (`MAX_TOKEN_LIMIT` ×
  │     128, the longest cl100k token, so such text is over 30,000 tokens
  │     as extracted): REJECT with HTTP 413 / DOCUMENT_TOO_LONG (step 4
  │     shows the sentence), ahead of 1b and whatever a later stage would
  │     have answered; PDF, DOCX and HTML stop reading parts there (the
  │     parse itself is not shortened), so a parse failure in a later part
  │     is never reached. What cleanup and redaction would have made of the
  │     text is not measured: the bound is on the extracted text, which
  │     redaction (step 3) can grow. A file with no text still answers
  │     NO_TEXT_LAYER. Each parser refusal carries its code by type, never
  │     by its wording (#2593)
  │
  ├── 1b. Already-a-Runbook Gate (deterministic, no LLM)
  │     Detect: runbook frontmatter (≥4 of id/domain/service/symptom_class/
  │             severity/status) AND the canonical body skeleton
  │             (`## Symptom Recognition` + `## Causes`, exact-anchored)
  │     If both: REJECT with HTTP 422 / ALREADY_A_RUNBOOK
  │       → "This document is already a FaultMaven runbook. Converting it
  │          would re-derive a new runbook from its prose — splitting its
  │          causes into separate runbooks and resetting its verification
  │          status — rather than adding the runbook you already have."
  │     Both halves are required: the frontmatter threshold alone is met by
  │     an incident-report export carrying id/service/severity/status, and
  │     an incident report is a document this pipeline exists to convert.
  │     See §5.4 for what conversion does to a runbook that gets through.
  │
  ├── 2. Content Cleanup
  │     Strip: navigation boilerplate, cookie banners, sidebars
  │     Strip: table of contents (redundant with headings)
  │     Strip: marketing/sales content ("Try our enterprise plan!")
  │     Strip: page numbers, copyright notices, revision history
  │     Strip: embedded image references (LLM can't see them)
  │     Collapse: excessive whitespace, repeated blank lines
  │     Preserve: headings, lists, code blocks, tables (structural elements)
  │
  ├── 3. Sensitive Content Scan
  │     Run Presidio + regex detection (same as evidence pipeline)
  │     Detect: API keys, credentials, private keys, DB connection strings
  │     Action: Redact and log what was removed
  │     Warning: "N sensitive items were redacted. Redacted commands may be
  │              incomplete in the generated runbook. Review before verifying."
  │
  ├── 4. Size Check (hard limit)
  │     Measure: token count (tiktoken or model-appropriate tokenizer)
  │     Limit: 30,000 tokens (~120K chars)
  │     If under limit: pass through
  │     If over limit: REJECT with HTTP 413 Payload Too Large
  │       → "Document contains {actual} tokens (limit: 30,000).
  │          Please split the document into smaller, focused chapters
  │          and convert each one separately."
  │     Past the character bound, refused in step 1 with:
  │       → "Document contains more than 30,000 tokens (limit: 30,000).
  │          Please split the document into smaller, focused chapters
  │          and convert each one separately."
  │     No silent truncation — truncation causes silent data loss
  │     where failure modes at the end of the document are never
  │     detected, and the user has no way to know.
  │
  ├── 5. Source Metadata Extraction
  │     Capture: original filename, file size, format, page count (PDF),
  │              word count, detected language, extraction timestamp
  │     Purpose: feeds into Sources section of generated runbook and
  │              ConversionJob record for provenance tracking
  │
  └── 6. Content Triage (CLASSIFIER_PROVIDER)
        Send only the FIRST 2,000 tokens to the classifier (introduction,
        abstract, and table of contents are always sufficient to determine
        document type). Full document is never sent — classifiers often
        have small context windows (8K) and the cost is wasted.
        Prompt: "Does this document contain troubleshooting procedures,
        diagnostic steps, error resolution, or incident response content?"
        Response: { is_actionable: bool, confidence: float, reason: str }
        confidence is read with fm#1502's rule (fm#1672): (1, 100] is a
          percentage and rescaled, a bool is coerced; anything else, or
          none, is the 0.5 default, which can only warn. Each repair is
          counted on faultmaven_schema_field_repairs_total
          {schema="TriageResult"} and logged with the raw value's type
          and length, never the value.
        If not actionable (confidence > 0.8):
          → Reject with: "This document does not appear to contain
             troubleshooting content. The conversion pipeline produces
             runbooks from diagnostic procedures, incident reports,
             vendor troubleshooting guides, or postmortems."
        If uncertain (confidence ≤ 0.8):
          → Proceed with warning: "This document may not contain
             sufficient troubleshooting content. Generated runbooks
             may have incomplete sections."
```

### 2.2 Format Extraction Details

| Format | Extractor | Structure Preservation | Notes |
|--------|-----------|----------------------|-------|
| PDF | `PyPDF2` / `pdfplumber` | Tables extracted as markdown tables, headings from font size heuristics | Multi-column layouts may need reflow |
| DOCX | `python-docx` | Headings, lists, tables preserved as markdown | Embedded images stripped |
| HTML | `BeautifulSoup` | `h1-h6` → markdown headings, `pre/code` → fenced blocks, `table` → markdown tables, `ul/ol` → lists | Strip `nav`, `footer`, `aside`, `script`, `style` tags |
| Markdown | Pass-through | Full structure preserved | Strip HTML comments |
| TXT | Pass-through | No structure | Best-effort heading detection (ALL CAPS lines, underlined lines) |

The existing extractors in `faultmaven/modules/preprocessing/` handle PDF, DOCX, and unstructured text. HTML extraction exists in the page capture pipeline (`source_type="page_capture"` branch). These should be reused — the conversion pipeline calls the same extraction functions, not new implementations.

### 2.3 Content Cleanup Rules

The cleanup step removes content that would waste tokens and dilute embeddings without contributing to runbook quality:

**Always remove:**
- Repeated headers/footers (detected by identical text appearing on multiple pages)
- Navigation elements (`<nav>`, breadcrumbs, sidebar menus)
- Cookie/privacy banners
- "Last updated by..." revision metadata (we capture this in frontmatter instead)
- Empty sections (heading with no content before next heading)

**Never remove:**
- Code blocks (even if they look like boilerplate — the LLM decides relevance)
- Tables (often contain the most useful content: error codes, parameters, thresholds)
- Inline error messages or log excerpts
- URLs (potential sources for the Sources section)

### 2.4 Sensitive Content Handling

The sensitive content scan detects secrets with the sanitizer's own secret pattern set, `SECRET_PATTERNS` in `infrastructure/security/secret_patterns.py` (#1980): private keys, connection URLs with credentials, provider tokens (GitHub, Slack, `sk-`/`pk-` keys, AWS keys), JWTs, `Bearer`/`Basic` credentials, and `password`/`secret`/`token`/`api_key` assignments. It runs on every conversion, whatever `SANITIZE_PII` says. The sanitizer's network-address patterns (internal IPs, MAC addresses) and Presidio's entities (cards, SSNs, emails, phone numbers) are not applied here: on this path they belong to the model-boundary redaction, which `SANITIZE_PII` governs (#1901).

Each secret is replaced with a `[REDACTED:{type}]` marker, `{type}` the sanitizer's entity type in lower case (`password`, `database_url`, `private_key`, …). The LLM sees these markers and can note in the runbook that specific values need to be filled in by the user.

The scan produces a `redaction_report` included in the `ConversionResponse`:

```json
{
  "redactions": [
    { "type": "api_key", "count": 2, "context": "Found in code blocks" },
    { "type": "database_url", "count": 1, "context": "Found in text content" }
  ],
  "warning": "3 sensitive items were redacted. Review generated runbooks for [REDACTED] placeholders."
}
```

### 2.5 Size Limit Rationale

The 30,000-token limit is chosen to leave headroom for the LLM's system prompt (~2K tokens for the template), the analysis response, and safety margin. This accommodates most troubleshooting guides (typically 5-20 pages).

**Hard rejection, not silent truncation.** If a document exceeds 30K tokens, the pipeline returns HTTP 413 with a clear instruction to split the document. Silent truncation is rejected as a design option because:

1. **Silent data loss** — Failure modes described later in the document are never detected, and the user has no indication this happened.
2. **False completeness** — The user believes the entire document was processed, leading to incomplete KB coverage.
3. **User agency** — The user knows their document better than any heuristic. They can split it into focused chapters that each convert cleanly.

For very large documents (vendor manuals, comprehensive guides), the recommended workflow is: split by chapter or topic → convert each chapter separately → review and merge if needed.

### 2.6 Integration with ConversionService

The preprocessing pipeline is encapsulated in a `DocumentPreprocessor` class:

```python
class DocumentPreprocessor:
    """Preprocesses uploaded documents before LLM conversion."""

    async def preprocess(
        self,
        file_path: Path,
        file_format: str,
    ) -> PreprocessingResult:
        """
        Returns:
            PreprocessingResult with:
              - extracted_text: cleaned, size-managed text
              - source_metadata: filename, format, word count, etc.
              - redaction_report: what sensitive content was removed
              - triage_result: is_actionable, confidence, reason
              - warnings: list of user-facing warnings
              - is_rejected: True if content triage says not actionable
              - rejection_reason: explanation if rejected
        """
```

The `ConversionService` calls `DocumentPreprocessor.preprocess()` as the first step. If `is_rejected` is True, it returns immediately with the rejection reason. Otherwise, it passes `extracted_text` to the analysis and conversion LLM calls.

---

## 3. KNOWLEDGE_PROVIDER Capability

### 3.1 Definition

A new LLM capability for knowledge extraction and content transformation tasks. These tasks require strong instruction-following for structured output (template compliance), content analysis (failure mode detection), and technical writing (producing actionable runbook sections).

### 3.2 Settings Integration

Add to `LLMSettings` in `faultmaven/config/settings.py`:

```python
class LLMSettings(BaseSettings):
    # Existing providers
    provider: LLMProvider = Field(...)
    multimodal_provider: Optional[LLMProvider] = Field(default=None)
    synthesis_provider: Optional[LLMProvider] = Field(default=None)
    classifier_provider: Optional[LLMProvider] = Field(default=None)
    code_provider: Optional[LLMProvider] = Field(default=None)
    da_provider: Optional[LLMProvider] = Field(default=None)

    # NEW
    knowledge_provider: Optional[LLMProvider] = Field(default=None)
```

Environment variable: `KNOWLEDGE_PROVIDER`

Getter method (follows established pattern):

```python
def get_knowledge_provider(self) -> LLMProvider:
    return self.knowledge_provider or self.provider
```

### 3.3 Model Selection per Provider

Each provider has an **optional** per-task knowledge-model override in `LLMSettings`, all defaulting to `None`:

```python
# Knowledge transformation models — optional per-task overrides.
# None means "inherit the provider's base model" (see resolution below).
openai_knowledge_model: Optional[str] = Field(default=None)
anthropic_knowledge_model: Optional[str] = Field(default=None)
fireworks_knowledge_model: Optional[str] = Field(default=None)
gemini_knowledge_model: Optional[str] = Field(default=None)
groq_knowledge_model: Optional[str] = Field(default=None)
# ...also cohere_/huggingface_/openrouter_knowledge_model, all default=None
```

Resolution (`_get_model_for_provider_and_task(provider, "knowledge")`): the
per-task override `{PROVIDER}_KNOWLEDGE_MODEL` if set, else the provider's base
`{PROVIDER}_MODEL`, else empty string. There are **no** hardcoded per-provider
knowledge-model defaults — the knowledge task uses the provider's base model
unless an operator sets an explicit override in `.env`.

### 3.4 Routing Rationale

| Task | Why not reuse existing capability |
|------|----------------------------------|
| Failure mode analysis | Not classification (CLASSIFIER) -- requires reading comprehension and domain knowledge |
| Template-compliant generation | Not synthesis (SYNTHESIS) -- requires long-form structured writing, not fast JSON |
| Technical content transformation | Not code (CODE) -- not generating executable code, generating technical documentation |

The knowledge provider should be pointed at a model with strong instruction-following (Anthropic Claude or OpenAI GPT-class) because template compliance is the critical quality dimension. Since the knowledge task inherits the provider's base model by default, choose the base `{PROVIDER}_MODEL` (or set an explicit `{PROVIDER}_KNOWLEDGE_MODEL` override) accordingly. Cheaper models can be tested but are not recommended.

### 3.5 Model Resolution in ConversionService

The `ConversionService` calls `LLMRouter.route()` with the model resolved from `settings.llm.get_knowledge_model()`:

```python
model = self._settings.llm.get_knowledge_model()
response = await self._llm_router.route(
    messages=messages,
    model=model,
    max_tokens=4096,
    temperature=0.3,  # Low temperature for structured compliance
)
```

---

## 4. LLM Prompt Design

The conversion pipeline makes two distinct LLM calls per source document:

1. **Analysis call** -- identify distinct failure modes in the source document
2. **Conversion call** -- one per failure mode, producing a template-compliant runbook

### 4.1 Analysis Prompt (Failure Mode Detection)

**System message:**

```
You are an expert at analyzing technical documentation to identify distinct
failure modes. A failure mode is a specific way a system can fail, characterized
by unique symptoms, diagnostic procedures, and resolution steps.

Your task: Read the provided document and identify every distinct failure mode
it covers. For each failure mode, provide:
1. A short title (include the technology and failure type)
2. The symptoms or error messages associated with it
3. A brief summary of the resolution approach

Rules:
- If the document covers only ONE failure mode, return exactly one item.
- If the document is purely architectural/conceptual with no failure modes,
  return an empty list and set "is_actionable" to false.
- Do NOT invent failure modes not present in the source material.
- Failure modes must be distinct -- different symptoms OR different resolutions.
```

**Response format** (structured output via `response_format`):

```json
{
  "is_actionable": true,
  "failure_modes": [
    {
      "id": "pg-connection-pool-exhaustion",
      "title": "PostgreSQL Connection Pool Exhaustion",
      "domain": "database",
      "service": "postgresql",
      "symptom_class": ["connection_refused", "latency"],
      "severity": "high",
      "symptoms_summary": "FATAL: too many connections for role...",
      "resolution_summary": "Terminate idle connections, resize pool..."
    }
  ],
  "source_assessment": {
    "content_type": "troubleshooting_guide",
    "actionability_rating": "high",
    "missing_information": ["No verification steps provided"]
  }
}
```

### 4.2 Conversion Prompt (Per Failure Mode)

**System message:**

````
You are a technical writer converting source material into a FaultMaven
runbook. You MUST produce output that exactly matches the template below.
Every section is required. Do not add sections. Do not rename sections.
Do not include commentary, explanations, or meta-text -- only the runbook.

TEMPLATE:
=========

---
id: {kebab-case-id}
title: "{Title -- include failure mode, not just technology}"
domain: {domain}
service: {service}
symptom_class: [{symptom_classes}]
scope: {scope}
tags: [{tags}]
difficulty: {difficulty}
severity: {severity}
version: "1.2"
last_updated: {today_iso}
verified_by: ""
status: draft
---

# Runbook: {Title}

## Symptom Recognition
- Exact alert names, error messages as they appear in logs, metric patterns.
- Be specific: include the actual strings a user would grep for.

## Applicability
- Concrete system/version, required tools, access/permissions.

## Diagnostic Steps

### Step 1: {description}
```{language}
{command}
```
{interpretation guidance: what to look for, what findings mean}

### Step 2: {description}
...

## Causes

### Cause A: {name}
**Statement:** Single declarative sentence stating the single root cause (≤300 chars).
**Chain:**
- root: the root cause (the chain's top node; mirrors Statement)
- s1: intermediate state — the direct effect of the node above
- D: the failure (points at Symptom Recognition; do not re-author it)
**Indicators:**
- root: [Step 1] {observable from Step 1 that confirms the root rung}
- s1: [Step 2] {observable that confirms intermediate state s1}
**Interventions:**
- **remediation** (root): {the durable fix at the root}
  ```{language}
  {durable fix command}
  ```
  **Verification:** Re-run Step N; {what confirms the fix worked}.
- **mitigation** (s1): {a temporary interception — include only if one genuinely exists}
  ```{language}
  {quick fix command}
  ```
  **Risk:** {what could go wrong}. **Duration:** {how long safe}. **Verification:** {cause-specific check}.

### Cause Z: Unidentified
**Statement:** None of the documented causes match the observed evidence.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): Capture full diagnostic output and consult an SME.
  **Risk:** Diagnostic only. **Duration:** Until SME review. **Verification:** N/A.

## Prevention
- {configuration change to prevent recurrence}
- {monitoring alert to add}

## Sources
- {source_filename} -- primary source document for this runbook

=========

RULES:
1. Every section and sub-field MUST contain content. No empty fields.
2. ## Diagnostic Steps MUST contain fenced code blocks under numbered
   `### Step N: <title>` headers (number, colon, then a short inline title).
3. ## Causes MUST have at least one real ### Cause A subsection AND the fallback
   ### Cause Z: Unidentified.
4. Each ### Cause declares exactly ONE root — never two roots, never an AND-gate.
   Each ### Cause (except Z) needs **Statement**, **Indicators**, and
   **Interventions**; **Chain** is optional (omit it for a simple one-step cause).
   For two co-necessary conditions: when one enables the other, express them as
   sequential Chain rungs; when neither causes the other, fold the second into the
   root Statement.
5. Statement ≤300 characters; each Chain rung ≤300 characters. Hard limits.
6. Each Indicator entry carries a rung ref (`root`, `s1`, …, or `D`) and at least
   one `[Step N]` (N matches an existing Diagnostic Step) or `[Symptom]`; the
   Cause Z fallback uses `- [Default]`.
7. Each Intervention is tagged with exactly one quadrant — `remediation` /
   `defensive_fix` / `mitigation` / `loop_break` — names the rung it targets in
   `(parens)`, and carries a **Verification:**; every `mitigation` also carries
   **Risk** and **Duration**.
8. If source material lacks enough information for a field, write
   "[INSUFFICIENT SOURCE DATA -- manual completion required]".
9. Use the `domain` and `service` values provided; do not change them.
   `symptom_class` MUST be one or more values from the controlled vocabulary,
   usually one; never invent a value (a long-tail symptom goes in `tags`).
````

**User message** (document path):

```
Convert the following source material into a runbook for this specific
failure mode:

RUNBOOK_ID: {runbook_id}
FAILURE MODE: {failure_mode.title}
DOMAIN: {failure_mode.domain}
SERVICE: {failure_mode.service}
SYMPTOM_CLASS: {failure_mode.symptom_class or '(none supplied — classify from the controlled vocabulary in rule 9)'}
SEVERITY: {failure_mode.severity or '(not assessed — choose one of <the severity vocabulary> from the source material)'}
SCOPE: {scope}
SOURCE FILENAME: {original_filename}
TODAY: {iso_date}

The frontmatter `id` field MUST be exactly: {runbook_id}
(lowercase, kebab-case; do not derive a different id from the title).

--- SOURCE MATERIAL ---
{relevant_excerpt_or_full_text}
--- END SOURCE MATERIAL ---
```

Rule 9 constrains the values; the instruction to classify when no `symptom_class` is supplied is not in rule 9 but in the user message's `SYMPTOM_CLASS` line above.

On the case path (§1), no `RUNBOOK_ID` is sent. `FAILURE MODE` and `SERVICE` say that they are not supplied for a case: the model writes the title and infers the technology. The `id` instruction is replaced by the three `case_authoring` rules: the id rule, the technology rule and the de-identification rules. Rule 9 still reads "the values provided", and on this path no `service` value is provided.

`<the severity vocabulary>` is rendered from `RunbookSeverity` (`faultmaven/modules/knowledge/taxonomy.py`), whose values are the spec's: [runbook-content-architecture.md §Taxonomy Schema](./runbook-content-architecture.md#taxonomy-schema).

### 4.3 Prompt Design Decisions

| Decision | Rationale |
|----------|-----------|
| Template embedded in system prompt | The LLM sees the exact target format every call. No drift from a separate template file. |
| Low temperature (0.3) | Structured compliance is more important than creative variation. |
| `max_tokens=4096` | A single runbook is typically 1500-3000 tokens. 4096 provides headroom without encouraging verbosity. |
| "[INSUFFICIENT SOURCE DATA]" marker | Prevents LLM hallucination of commands. Visible to the user in the editor. |
| Separate analysis and conversion calls | Analysis needs holistic document understanding. Conversion needs focused, template-compliant generation. Combining them degrades both. |

---

## 5. Multi-Runbook Splitting Logic

### 5.1 Detection Strategy

**A failure mode is defined by what the operator OBSERVES, not by why it
happened.** This is the rule that decides how many runbooks a document becomes,
and it is the direct expression of the content model's *"One runbook = one
failure mode … multiple `### Cause N` subsections within a runbook are expected
and correct"* ([runbook-content-architecture.md §2](./runbook-content-architecture.md)):

- Several **root causes of the same observable symptom** are **one** failure
  mode. A guide covering "502 Bad Gateway" whose causes are a dead upstream, a
  slow upstream, oversized headers and stale DNS is ONE runbook with four
  `### Cause` sections. Telling those causes apart is the job the runbook does.
- Different **observable symptoms** are different failure modes. A reference
  covering `OOMKilled`, `ImagePullBackOff`, `Pending` and `CrashLoopBackOff` is
  four runbooks.

The operational test is `symptom_class`: two candidates carrying the same
`symptom_class` for the same `service` are one failure mode with two causes.

⚠ Until #1375 the prompt read *"distinct — different symptoms **OR** different
resolutions"*. Causes of one failure differ by resolution **by definition**, so
that `OR` licensed one runbook per cause, for every input rather than only for a
runbook fed back in. Measured on `gemini-3.7-flash`: a vendor guide with one
symptom and five causes analysed into 4 failure modes and produced 3 drafts
(the fourth lost to the §5.4 collapse); every shipped pack runbook re-analysed
into `causes − 1` modes. After the fix all nine analyse to 1, the four-symptom
control still analyses to 4, and the vendor guide generates a single runbook
carrying Causes A–E plus Cause Z, passing `RunbookValidator`. The labelled
documents and the full before/after table are in
[`tests/eval/conversion_splitting/`](../../../tests/eval/conversion_splitting/README.md);
any change to `ANALYSIS_SYSTEM_PROMPT` should be re-measured against them,
**including the control** — a criterion that merely always answered "1" would
score two of three and look like a fix.

The splitting logic is:

```python
# conversion_service/pipeline.py
async def _analyze_document(
    llm_router,
    settings,
    text: str,
    filename: str,
    redaction: CaseRedactionContext,
) -> AnalysisResult:
    """Analyze document for failure modes using KNOWLEDGE_PROVIDER.

    Returns AnalysisResult with failure_modes:
      - 0 modes: source is not actionable (architectural/conceptual)
      - 1 mode:  single runbook — INCLUDING a document that covers one symptom
                 with several causes, however many causes it lists (§5.1)
      - N modes: N separate runbook conversions, one per observable symptom
    """
    knowledge_model = settings.llm.get_knowledge_model()

    # Redacted once at the model boundary, before the retry closure (#1901).
    messages = await redaction.asanitize_messages(
        [
            {"role": "system", "content": ANALYSIS_SYSTEM_PROMPT},
            {"role": "user", "content": f"Analyze this document:\n\n{text}"},
        ]
    )

    async def _analyze(cap: int):
        return await llm_router.route(
            messages=messages,
            model=knowledge_model,
            max_tokens=cap,
            temperature=0.2,
            response_format={"type": "json_object"},
            # Lands on KNOWLEDGE_PROVIDER when the operator set one.
            **_knowledge_route_kwargs(settings),
        )

    # A document with many failure modes can outgrow the budget; raise the cap
    # once rather than reporting an unparseable body (#1094).
    response = await generate_with_truncation_retry(
        _analyze,
        max_tokens=ANALYSIS_MAX_TOKENS,
        ceiling=ANALYSIS_MAX_TOKENS_CEILING,
        label=f"document analysis ({filename})",
    )
    ...
```

### 5.2 Text Routing for Multi-Mode Documents

When multiple failure modes are detected, the conversion prompt receives the **full source text** for each failure mode, not a pre-extracted excerpt. The LLM is instructed to focus on the specified failure mode and extract only the relevant content. This avoids lossy heuristic text splitting.

There is no section-header pre-chunking step: because the preprocessor hard-rejects anything over the 30,000-token limit (§5, §10.2), every document that reaches conversion already fits in context and is passed in full per failure mode.

### 5.3 ID Generation

Runbook IDs are minted deterministically from a failure mode's service and title. There is one mint point, `runbook_id_from_parts(service, title)` in `faultmaven/utils/runbook_id.py`, and all three groups of paths that write an id use it:

- the LLM conversion path from a document, through `generate_runbook_id(failure_mode)` in `faultmaven/modules/knowledge/domain/models/conversion.py`, before the LLM call;
- the LLM conversion path from a case, through `mint_case_runbook_id(content, case_id)` in `faultmaven/modules/knowledge/domain/case_authoring.py`. This runs after the model writes the draft and reads the `service` and `title` the model produced, never the case title, which names the incident. A draft with no usable title falls back to `case-<case_id>`. `usable_title` decides what is usable, for this mint and for the draft's title alike: not blank, not the rule-8 `[INSUFFICIENT SOURCE DATA ...]` placeholder, and not a title with no character the slug keeps (`!!!`);
- the manual path, `ConversionService.create_runbook_from_template`.

Because a case-built id comes from what the model wrote, two different cases about the same failure can mint the same id, and the slot is enterprise-wide, so the holder can be another user's personal draft. On the case path only, `claim_case_draft_slot` (`conversion_service/draft_slots.py`) re-mints once, as `runbook_id_from_parts(<minted id>, case-<case_id>)`, when the minted id's slot is held. The forced frontmatter `id` and the row both use the id it returns. When the re-minted id is held too, or the minted id already is the case stem, the conversion is refused with the usual 409. With today's `case_<12 hex>` ids the stem is 22 characters, so a minted id over 37 characters leaves no room for it, and the stem then shows only through the over-length hash below.

The rules:

- **Slug.** `service-title` is lowercased, and each run of characters outside `[a-z0-9]` becomes one `-`.
- **Over-length.** A slug over 60 characters becomes its first 55 characters, a hyphen, and the first 4 characters of an md5 of the full slug, so two long titles that share a prefix still get distinct ids.
- **Empty slug.** A slug with no allowlisted characters becomes `runbook-` plus the first 8 characters of an md5 of the `(service, title)` pair, rather than an empty id.
- **Invariant.** The result always matches `^[a-z0-9]+(-[a-z0-9]+)*$`.

The value is persisted in `conversion_drafts.runbook_id` and in runbook frontmatter, so its output is pinned by a differential test. Changing the rule would orphan rows that already exist.

### 5.4 Handling Edge Cases

| Scenario | Behavior |
|----------|----------|
| Document covers ONE symptom with several causes | **One** runbook, whose `## Causes` carries one `### Cause` per documented cause. This is the common shape of a vendor troubleshooting guide and of a postmortem, and it is decided in the analysis pass (§5.1) — not by any downstream merge. |
| Document is already a FaultMaven runbook | Rejected in preprocessing (§2.1 stage 1b) with `ALREADY_A_RUNBOOK`, before either LLM call. A runbook is one failure mode with N causes ([runbook-content-architecture.md §2](./runbook-content-architecture.md)), but the analysis prompt's definition of a failure mode — "different symptoms OR different resolutions" — is satisfied by each `### Cause` separately, since a Cause carries its own Statement, Indicators and Interventions. Left to run, the analyzer therefore emits one failure mode per cause: measured over the shipped pack, 7 of 9 runbooks fed back analysed into exactly `causes − 1` modes, yielding up to 4 drafts from one runbook (#1375). Splitting is correct for an ordinary source document and wrong only here, which is why the gate is a refusal of the input rather than a change to the analysis prompt. The round trip would be lossy regardless: the runbook is re-derived under `RUNBOOK_MAX_TOKENS` (4096, ~16K chars) from sources routinely 34K chars long, and `status`/`verified_by`/`version` reset to `draft`/`""`/`1.0.0`. |
| Document has 0 failure modes (architectural/conceptual) | Return 422 with message: "Source document does not contain actionable failure modes. Runbooks require specific symptoms, diagnostics, and resolution steps." |
| Document has 1 failure mode | Standard single-runbook conversion. |
| Document has 2-5 failure modes | Parallel conversion (asyncio.gather). |
| Document has 6+ failure modes | Sequential conversion to avoid LLM rate limits. Warn user: "Source document is very broad. Consider splitting the source into focused documents for better results." |
| LLM returns duplicate failure modes | Deduplicate by `(service, symptom_class)` tuple before conversion. |

---

## 6. API Contract

### 6.1 Endpoints

| Method | Path | Purpose | Auth |
|--------|------|---------|------|
| `POST` | `/api/v1/knowledge/convert` | Upload document and start conversion | Scoped (see 6.6) |
| `GET` | `/api/v1/knowledge/conversions/{conversion_id}` | Get conversion job status and drafts | Owner only |
| `GET` | `/api/v1/knowledge/conversions` | List user's conversion jobs | Owner only |
| `PUT` | `/api/v1/knowledge/conversions/{conversion_id}/drafts/{draft_id}` | Edit draft content | Owner only |
| `POST` | `/api/v1/knowledge/conversions/{conversion_id}/drafts/{draft_id}/verify` | Promote draft to verified (triggers ingestion) | Scoped (see 6.6) |
| `DELETE` | `/api/v1/knowledge/conversions/{conversion_id}/drafts/{draft_id}` | Delete a draft | Owner only |

### 6.2 POST /api/v1/knowledge/convert -- Request

Multipart form data:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `file` | `UploadFile` | Yes | Source document (PDF, DOCX, TXT, MD, HTML) |
| `scope` | `string` | Yes | Target KB tier: `global`, `team`, `personal` |
| `team_id` | `string` | No | Required if scope is `team` |

Allowed MIME types:

```python
CONVERSION_ALLOWED_TYPES = {
    "text/plain",
    "text/markdown",
    "text/html",
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
```

Max file size: Governed by existing `MAX_UPLOAD_SIZE_MB` setting (default 10 MB).

### 6.3 POST /api/v1/knowledge/convert -- Response (201)

```json
{
  "conversion_id": "conv_a1b2c3d4",
  "status": "completed",
  "source_file": {
    "filename": "postgres-troubleshooting.pdf",
    "size_bytes": 45230,
    "content_type": "application/pdf"
  },
  "analysis": {
    "failure_modes_detected": 3,
    "is_actionable": true,
    "source_assessment": {
      "content_type": "troubleshooting_guide",
      "actionability_rating": "high",
      "missing_information": []
    }
  },
  "drafts": [
    {
      "draft_id": "draft_x1y2z3",
      "runbook_id": "pg-connection-pool-exhaustion",
      "title": "PostgreSQL Connection Pool Exhaustion",
      "scope": "global",
      "status": "draft",
      "validation": {
        "passed": true,
        "errors": [],
        "warnings": ["No external references found"]
      },
      "quality_score": {
        "overall": 72.5,
        "grade": "C",
        "completeness": 85.0,
        "clarity": 70.0,
        "actionability": 65.0,
        "comprehensiveness": 68.0
      },
      "content_preview": "---\nid: pg-connection-pool-exhaustion\ntitle: ..."
    }
  ],
  "warnings": [],
  "created_at": "2026-03-22T14:30:00Z"
}
```

### 6.4 PUT /api/v1/knowledge/conversions/{id}/drafts/{draft_id} -- Request

```json
{
  "content": "---\nid: pg-connection-pool-exhaustion\ntitle: ...\n(full markdown content)"
}
```

Response: Updated draft object with re-run validation and quality score.

### 6.5 POST .../drafts/{draft_id}/verify -- Response (200)

```json
{
  "draft_id": "draft_x1y2z3",
  "runbook_id": "pg-connection-pool-exhaustion",
  "status": "verified",
  "knowledge_item_id": "ki_abc123",
  "ingested": true,
  "ingested_at": "2026-03-22T15:00:00Z",
  "collection": "faultmaven_kb",
  "chunks_created": 8
}
```

This endpoint:
1. Updates frontmatter `status` from `draft` to `verified` and sets `verified_by` in the draft's text, `conversion_drafts.content` (so chunk metadata carries `status=verified`). `verified_by` is the verifier's display name, read from their `users` row by user id: the runbook is published at its scope, and a username can be an email's local part (#1924). The JWT principal carries the username in its `display_name`, so the request's user object is never the source. It also sets the frontmatter `scope` to the job's scope, the tier the item is published at (`taxonomy.KnowledgeScope`): a file's own `scope:` line is a claim the scan never honoured (a `team_*` file is published personal, #1986), and the stored text now says what the row says. Runbooks verified before #1942 carried the username; migration `019_verified_by_is_the_display_name` (#1948) rewrote those, in the published item and its verified draft alike, to the verifier's current display name (`""` when the verifier's account is gone). It chooses runbooks by `knowledge_items.verified_by` and rewrites only an account-derived value (the username, an address, the real email's local part), so a name or team an owner chose stays; uploads and the KB pack are untouched.
2. (Removed in fm#1295.) Until then this step extracted the v4 `## Causes` graph record from the markdown and stored it as `knowledge_items.metadata["causes"]` for the KB cause seeder; with the seeder gone the record had no reader, and extraction, the record and the chunk cause-letter stamp were retired. The runbook's `## Causes` section still chunks one Cause per chunk, so a verified runbook re-enters investigations as retrievable cause→fix units. See **Flywheel closure** below.
3. Ingests the runbook via `KnowledgeService.ingest_runbook()` — creates the `knowledge_items` row, then writes ChromaDB chunks. If either step fails, the ingest removes its row (never its vectors, which no row then admits, so no KB door serves them) and a 500 is returned; the draft stays in `DRAFT` state.
4. In the transaction that completes the ingestion (its `record`, #2396), writes the verified text with `status = VERIFIED`, `verified_at`, `verified_by`, `knowledge_item_id` as one **compare-and-swap** `UPDATE … WHERE status = 'draft' AND content = <the text it read>` (#1950), so one commit makes the item ready and the draft verified. If that COMMIT raises, its outcome is decided as the [KB ingestion failure contract](./kb-ingestion-architecture.md#failure-contract) states: one that landed is the verify's success; one whose outcome cannot be learned answers 500 with `x-error-code: KB_INGEST_OUTCOME_UNKNOWN`, and the draft may then be `VERIFIED`. If the row changed during ingestion, nothing is swapped and the completion rolls back with it: nothing is published, and the caller gets a 409 naming what won — `already_verified` (another verify; `verify_batch` records it as skipped), `discarded` (a delete) or `changed_during_verification` (an edit, which survives). An edit's own write is conditional too (`UPDATE … WHERE status = 'draft'`), so an edit can never overwrite a draft a verify has just published.

**Flywheel closure.** A verified case-derived runbook closes the loop the same way a built-in one does: it is ingested, chunked one Cause per chunk, and retrieved into later investigations as prose. The `RunbookValidator` gate (§12.1) is anchored on the same shared parse grammar the toolkit's pack builder uses, so a draft the gate passes is one the toolkit parses identically. (A structural closure existed until fm#1295: on verify, an in-repo extractor turned the `## Causes` section into a `metadata["causes"]` record that the KB cause seeder instantiated as candidate hypotheses, guarded by a golden cross-check against the toolkit's output and a runtime refusal of EXPERIMENTAL-tier records. Seeder, extractor, record and guards were all removed; the design and evidence record is in `docs/archive/2026/09/kb-cause-seeder/`.)

> **Runtime loop scope (the case driver's knowledge).** A runbook can only reach an investigation if the engine's KB pre-fetch (or `kb_qa`) retrieves it. Both search the case driver's knowledge (`case_retrieval_scope`, #1919): **`global` ∪ the driver's own `personal` KB ∪ the runbooks shared to the driver's teams**, keyed on `case.user_id` (the driver until #1898), so a user's own resolved cases — converted to personal-scoped runbooks — surface in that user's *own* future investigations. The personal condition is keyed on the driver's `user_id`, so user B's case can never surface user A's personal runbooks. The team arm is live: KB uploads, `/knowledge/convert`, `/runbooks/create` and KB pack entries can all write team-shared runbooks (case→runbook conversion itself writes only `personal`). Stored excerpts in a turn's `sources` are gated per viewer when read back (`knowledge-base-architecture.md`, Implementation Status).

**Ordering (changed 2026-05-26):** The DB status flip to `VERIFIED` is the *last* mutation. Previously the status was committed up-front and ingestion failure left half-state rows (status=verified, knowledge_item_id=NULL) which a subsequent KB-page scan would mis-classify and revert. The new ordering eliminates that drift class. What a failed ingestion leaves of the item is the failure contract in [`kb-ingestion-architecture.md`](./kb-ingestion-architecture.md#failure-contract): nothing a KB door serves.

**Frontmatter mutation implementation note:** The draft's text (`conversion_drafts.content`) is re-serialised before ingestion with `python-frontmatter` — not regex substitution, since YAML has edge cases (quoted strings, multiline values) that regex cannot handle reliably; there is no text fallback. The mutated text is written by the same compare-and-swap as the `VERIFIED` status, so a failed ingestion leaves the row exactly as it was, text included (#1950). It may be longer than the draft, up to about 11.5 times its draft, measured (§12.5: block re-emission and PyYAML's 10-character `\U…` escape per astral character together; a 99,999-character draft would publish 1,014,721), so it is held to the draft bound too (§9.1, #3155): a longer verified text is refused (422, naming both lengths) before anything is written, and the draft stays a draft. A draft near the bound can be refused at verify. An edit (`PUT …/drafts/{id}`) is refused with `409 already_verified` once a draft is verified, in both of its sessions.

### 6.6 Access Control

| Scope | Who can convert | Who can verify |
|-------|----------------|----------------|
| `global` | Platform admin only | Platform admin only |
| `team` | Team admin only | Team admin only |
| `personal` | Any authenticated user (own KB) | Any authenticated user (own KB) |

Implementation: Reuse existing `require_platform_admin` dependency for global scope. Add `require_team_admin(team_id)` dependency for team scope. Personal scope uses standard auth with user ID scoping.

### 6.7 Error Responses

| Status | Condition | Body |
|--------|-----------|------|
| 400 | Missing required fields | `{"detail": "scope is required"}` |
| 401 | Not authenticated | Standard auth error |
| 403 | Insufficient permissions for scope | `{"detail": "Global KB conversion requires platform admin role"}` |
| 413 | File too large | `{"detail": "File exceeds maximum size of 10MB"}` |
| 415 | Unsupported file type | `{"detail": "Unsupported file type: image/png. Allowed: ..."}` |
| 422 | Source is already a FaultMaven runbook (§2.1 stage 1b) | `{"detail": "This document is already a FaultMaven runbook...", "error_code": "ALREADY_A_RUNBOOK"}` |
| 422 | Document not actionable | `{"detail": "Source document does not contain actionable failure modes..."}` |
| 422 | All drafts failed validation | `{"detail": "Generated runbooks failed quality validation", "validation_errors": [...]}` |
| 500 | LLM failure after retries | `{"detail": "Document conversion failed. Please try again."}` |
| 503 | No LLM provider available | `{"detail": "Knowledge provider is not configured or unavailable"}` |

Every refusal above carries an `error_code` alongside `detail`; the Dashboard
keys its user-facing copy on that code, not on the prose. **This table is
illustrative, not exhaustive** — the authoritative mapping is the `status_map`
in `modules/knowledge/api/conversion_routes.py`, which also returns
`FILE_EMPTY`, `FILE_CORRUPT`, `ENCODING_ERROR`, `NO_TEXT_LAYER`,
`DOCUMENT_TOO_SHORT`, `DOCUMENT_TOO_COMPLEX`, `NO_TECHNICAL_CONTENT` and
`LLM_PARSE_ERROR` as 422, and `CONVERSION_BUSY` as 503 with `Retry-After`.
Read the map rather than extending this list, or the two drift apart again.

---

## 7. Pydantic Models

### 7.1 Request/Response Models

Location: `faultmaven/modules/knowledge/domain/models/conversion.py`

> **Illustrative subset of the public conversion API surface** — see the canonical module for the complete set. Other types defined there but not reproduced here include `ConversionErrorCode`, `TriageResult`, `RedactionEntry`, `RedactionReport`, `PreprocessingResult`, and `ConversionError` (used by error handling and the §2.6 `DocumentPreprocessor.preprocess()` return value).

```python
from datetime import datetime
from enum import Enum
from typing import List, Optional
from pydantic import BaseModel, Field


class ConversionStatus(str, Enum):
    PROCESSING = "processing"
    COMPLETED = "completed"
    PARTIAL = "partial"        # Some drafts failed validation
    FAILED = "failed"
    CANCELLED = "cancelled"    # No writer; admitted by the CHECK, so it must
                               # be parseable on read (fm#520)


class DraftStatus(str, Enum):
    """Conversion-workflow state for a draft runbook.

    Distinct from the runbook lifecycle in `runbook-content-architecture.md §5`
    (`draft | in-review | verified | stale | deprecated`). DraftStatus tracks
    a draft inside the conversion job; once `VERIFIED`, the draft is ingested
    as a runbook and adopts the runbook lifecycle (verified → stale → deprecated).
    `DISCARDED` is a conversion-only state — drafts that never become runbooks.
    """

    DRAFT = "draft"
    VERIFIED = "verified"
    DISCARDED = "discarded"


class SourceType(str, Enum):
    """Whether a draft was generated from an uploaded document or a resolved case."""
    DOCUMENT = "document"
    CASE = "case"


class CaseConversionRequest(BaseModel):
    """Carrier for the case-to-runbook flow (§1.4 'Case Source').

    A structured extraction of a RESOLVED Case: case_id, title, description,
    root_cause(+mechanism), applied and proposed solutions, the validated
    hypotheses, the working conclusion (+reasoning) and evidence briefs,
    domain/service/symptom_class/severity, tags, and scope.
    """
    case_id: str
    title: str
    description: str
    # ...root_cause, applied_solutions, proposed_solutions, hypotheses_summary,
    #    working_conclusion, working_conclusion_reasoning, evidence_briefs,
    #    domain, service, symptom_class, severity, tags...
    scope: str = "personal"

    @classmethod
    def from_case(cls, case, scope: str = "personal") -> "CaseConversionRequest":
        """Extract runbook-generation data from a RESOLVED Case domain object.
        Reused by both the API route and the milestone engine."""
        ...


class FailureModeAnalysis(BaseModel):
    id: str
    title: str
    domain: str
    service: str
    symptom_class: List[str]
    severity: Optional[str]  # None: the source carried no severity (case-sourced conversions)
    symptoms_summary: str
    resolution_summary: str


class SourceAssessment(BaseModel):
    content_type: str
    actionability_rating: str = Field(
        description="low, medium, or high"
    )
    missing_information: List[str]


class AnalysisResult(BaseModel):
    is_actionable: bool
    failure_modes: List[FailureModeAnalysis]
    source_assessment: SourceAssessment


class ValidationResult(BaseModel):
    passed: bool
    errors: List[str]
    warnings: List[str]


class QualityScore(BaseModel):
    overall: float
    grade: str
    completeness: float
    clarity: float
    actionability: float
    comprehensiveness: float


class SourceFileInfo(BaseModel):
    # Name, size and type only. Never a location: no backend holds a
    # conversion source, and a server path is not the client's to see (#836).
    filename: str
    size_bytes: int
    content_type: str


class ConversionDraft(BaseModel):
    draft_id: str
    runbook_id: str
    title: str
    scope: str
    status: DraftStatus
    source_type: SourceType = SourceType.DOCUMENT  # Distinguishes document- vs case-driven drafts
    case_id: Optional[str] = None                  # Set when source_type == CASE; powers the
                                                   # ?tab=runbook Dashboard link from a resolved case
    validation: ValidationResult
    quality_score: QualityScore
    content_preview: str = Field(
        max_length=500,
        description="First 500 chars of generated markdown"
    )
    content: str  # conversion_drafts.content, the draft's one home (#1950)
    quality_warning: Optional[str] = Field(
        default=None,
        description="Warning if quality score < 50"
    )


class ConversionResponse(BaseModel):
    conversion_id: str
    status: ConversionStatus
    source_file: SourceFileInfo
    analysis: AnalysisResult
    drafts: List[ConversionDraft]
    warnings: List[str]
    created_at: datetime


class DraftUpdateRequest(BaseModel):
    content: str = Field(
        min_length=100,
        description="Full runbook markdown content including frontmatter"
    )


class VerifyResponse(BaseModel):
    draft_id: str
    runbook_id: str
    status: str  # "verified"
    knowledge_item_id: str
    ingested: bool
    ingested_at: Optional[datetime]
    collection: str
    chunks_created: int
```

---

## 8. Dashboard UI Flow

### 8.1 Entry Point

Add a "Convert Document" button to the existing KBPage, next to the existing upload functionality. The button is visible only when the user has write access to the current KB tier.

### 8.2 Conversion Flow (Wireframe-Level)

**Step 1: Upload**

```
+--------------------------------------------------+
|  Convert Document to Runbook(s)                   |
|                                                   |
|  [Drop file here or click to browse]              |
|  Supported: PDF, DOCX, TXT, Markdown, HTML        |
|                                                   |
|  Target KB:  ( ) Personal  ( ) Team  ( ) Global   |
|              [Team selector if Team selected]     |
|                                                   |
|  [Convert]                                        |
+--------------------------------------------------+
```

**Step 2: Processing (shown while API call is in progress)**

```
+--------------------------------------------------+
|  Converting: postgres-troubleshooting.pdf          |
|                                                   |
|  [============================     ] 75%           |
|                                                   |
|  Analyzing document...                             |
|  Found 3 failure modes                             |
|  Generating runbook 2 of 3...                      |
+--------------------------------------------------+
```

Note: The conversion is synchronous from the user's perspective (single API call that blocks until complete). The progress indication is approximate, driven by polling or SSE in a future iteration. V1 uses a spinner with status text.

**Step 3: Review Drafts**

```
+--------------------------------------------------+
|  Conversion Complete: 3 runbooks generated         |
|                                                   |
|  Source: postgres-troubleshooting.pdf (44 KB)      |
|  Assessment: High actionability                    |
|                                                   |
|  +----------------------------------------------+ |
|  | pg-connection-pool-exhaustion    Score: 73/C  | |
|  | Validation: PASSED (2 warnings)               | |
|  | [Edit] [Verify] [Discard]              | |
|  +----------------------------------------------+ |
|  | pg-replication-lag               Score: 68/D  | |
|  | Validation: PASSED (1 warning)                | |
|  | [Edit] [Verify] [Discard]              | |
|  +----------------------------------------------+ |
|  | pg-wal-disk-full                 Score: 45/F  | |
|  | ! Quality below 50 -- source may lack detail  | |
|  | Validation: FAILED (missing code blocks)      | |
|  | [Edit] [Delete]                               | |
|  +----------------------------------------------+ |
+--------------------------------------------------+
```

Verify button is disabled when validation fails. User must edit to fix validation errors first.

**Step 4: Edit (inline markdown editor)**

```
+--------------------------------------------------+
|  Editing: pg-connection-pool-exhaustion            |
|                                                   |
|  [Markdown Editor -- full content]                 |
|                                                   |
|  Validation: PASSED                                |
|  Quality: 73/C                                     |
|                                                   |
|  [Save Draft]  [Verify]  [Cancel]           |
+--------------------------------------------------+
```

On save, the API re-runs validation and quality scoring. The results update in real time.

**Step 5: Verification Confirmation**

```
+--------------------------------------------------+
|  Verify Runbook?                                  |
|                                                   |
|  This will:                                        |
|  - Set status to "verified"                        |
|  - Set verified_by to your display name            |
|  - Ingest into ChromaDB (faultmaven_kb collection) |
|  - Make the runbook searchable by the AI           |
|                                                   |
|  [Confirm]  [Cancel]                               |
+--------------------------------------------------+
```

### 8.3 Dashboard Components

| Component | File | Purpose |
|-----------|------|---------|
| `ConvertUpload` | `components/ConvertUpload.tsx` | File selection, scope picker, convert trigger |
| `ConversionResults` | `components/ConversionResults.tsx` | Draft cards with scores and actions |
| `DraftEditor` | `components/DraftEditor.tsx` | Markdown editor with live validation |
| `VerifyConfirmDialog` | Reuse `ConfirmDialog.tsx` | Verification confirmation modal |

### 8.4 API Client Functions

Add to `faultmaven-dashboard/src/lib/knowledge/`:

```typescript
interface ConversionResponse { /* matches API response */ }
interface DraftUpdateRequest { content: string; }
interface VerifyResponse { /* matches API response */ }

export async function convertDocument(
  file: File,
  scope: string,
  teamId?: string
): Promise<ConversionResponse>;

export async function getConversion(
  conversionId: string
): Promise<ConversionResponse>;

export async function updateDraft(
  conversionId: string,
  draftId: string,
  content: string
): Promise<ConversionDraft>;

export async function verifyDraft(
  conversionId: string,
  draftId: string
): Promise<VerifyResponse>;

export async function deleteDraft(
  conversionId: string,
  draftId: string
): Promise<void>;
```

---

## 9. Storage and Lifecycle

### 9.1 Where a Draft Lives

A draft's text lives in its row, `conversion_drafts.content` (`TEXT NOT NULL`),
written in the same transaction as the row by every path that makes or edits a
draft: document conversion, case conversion, the template create, the KB upload
(`KnowledgeService.upload_document`, an immediately-verified draft) and the
scan's import. Every API replica reads the same text, and no rollout loses it.
A published runbook's text lives in `knowledge_items.content` the same way.
**No draft is written to or read from disk** (#1950; until then the text was a
file under the writing pod's `data/knowledge/`, which on a multi-replica
deployment with no shared volume was missing on the other replica and gone
after a rollout).

**The draft bound.** A draft's text is at most `DRAFT_CONTENT_MAX_CHARS`
(100,000 characters, `faultmaven/modules/knowledge/draft_content.py`), so every
draft can be saved back. `ConversionDraftModel`'s `content` validator enforces
it on every ORM write (`ValidationException`, 422), and each writer checks it
first: the edit request model, the template create (422), each conversion
failure mode (a per-mode error in `warnings`), the KB upload (422 before
anything is ingested) and the scan (an `errors` entry). Verify checks its
rewritten text against it before anything is written (§6.5), and
`ingest_runbook` refuses a longer KB document text from any caller (#3155).

`data/knowledge/` survives only as the **standalone import directory** the scan
reads (§9.5):

```
data/knowledge/
    global/                          # imported as global-scope drafts (operator only)
    team_{team_id}/                  # imported as PERSONAL drafts: no teams here (§9.5)
    user_{user_id}/                  # imported as personal drafts
```

### 9.2 Database Schema

New table: `conversion_jobs`

| Column | Type | Description |
|--------|------|-------------|
| `id` | `VARCHAR(36)` PK | Conversion job ID (conv_ prefix + UUID) |
| `user_id` | `VARCHAR(36)` FK | User who initiated conversion |
| `organization_id` | `VARCHAR(36)` | Organization context |
| `scope` | `VARCHAR(20)` | Target KB tier |
| `team_id` | `VARCHAR(36)` | Team ID (if scope=team) |
| `status` | `VARCHAR(20)` | processing, completed, partial, failed |
| `source_file_id` | `VARCHAR(36)` FK | The source's `uploaded_files` row: name, size and content type. Its `storage_ref` is NULL, because no source is retained (§9.4) |
| `failure_modes_detected` | `INTEGER` | Number of failure modes found |
| `analysis_result` | `JSON` | Full analysis LLM response |
| `created_at` | `DATETIME` | Job creation time |
| `completed_at` | `DATETIME` | Job completion time |

New table: `conversion_drafts`

| Column | Type | Description |
|--------|------|-------------|
| `id` | `VARCHAR(36)` PK | Draft ID (draft_ prefix + UUID) |
| `conversion_id` | `VARCHAR(36)` FK | Parent conversion job |
| `runbook_id` | `VARCHAR(100)` | Generated runbook ID (kebab-case) |
| `title` | `VARCHAR(255)` | Runbook title |
| `content` | `TEXT NOT NULL` | The draft's full markdown, frontmatter included. `''` only on a row migration 018 discarded because its text was already gone |
| `status` | `VARCHAR(20)` | draft, verified, discarded |
| `validation_passed` | `BOOLEAN` | Whether kb-validate passed |
| `validation_errors` | `JSON` | Validation error list |
| `validation_warnings` | `JSON` | Validation warning list |
| `quality_score` | `FLOAT` | Overall quality score |
| `quality_details` | `JSON` | Full quality scorer output |
| `knowledge_item_id` | `VARCHAR(36)` | Set when verified and ingested |
| `created_at` | `DATETIME` | Draft creation time |
| `verified_at` | `DATETIME` | When status changed to verified |
| `verified_by` | `VARCHAR(36)` | User who verified |

### 9.3 Lifecycle State Machine

```mermaid
stateDiagram-v2
    [*] --> Draft: Conversion generates runbook
    Draft --> Draft: User edits content
    Draft --> Verified: User verifies (triggers ingestion)
    Draft --> Discarded: User deletes draft
    Verified --> Discarded: KB document deleted (via KnowledgeService)
    Verified --> [*]: Runbook is live in ChromaDB
    Discarded --> [*]: Soft-deleted (row kept)
```

Key rules:
- **Draft**: Text in `conversion_drafts.content`. NOT in ChromaDB. NOT searchable by the AI.
- **Verified**: Text updated with `status: verified`, `verified_by` and `scope` (the published tier). Ingested into ChromaDB. Searchable.
- **Discarded**: Soft-delete. Database row retained (audit trail), `knowledge_item_id` cleared.
- **No reverse transition**: Once verified, the runbook follows the standard KB lifecycle. It is no longer a "conversion draft."

### 9.4 Single-Owner Principle for Draft Mutations

**The conversion package (`conversion_service/`) is the sole owner of `conversion_drafts` mutations.** No other service writes directly to the `conversion_drafts` table, except `KnowledgeService.upload_document()`, which writes an upload's verified draft beside its item and removes it if the upload fails (#2365).

`KnowledgeService.delete_document()` operates on the `knowledge_items` inventory directly (provenance-gated: built-in → unpublish + vector delete; authored → hard delete + vector delete — see [knowledge-base-architecture.md Storage Architecture](./knowledge-base-architecture.md#storage-architecture)). Deleting an authored runbook also discards the draft that published it (#2369), through the package's `draft_retirement.discard_drafts_naming_item`, in the delete's own transaction and **before** its `DELETE`: the draft's key to the item is `ON DELETE SET NULL`, so after the `DELETE` no draft names the item. The item row is locked first (`FOR UPDATE`), so a draft another transaction is still linking to it (a `verify_draft` swap, an upload) is waited for rather than missed. `fm-reset-kb` locks every item, discards the drafts naming them the same way (`discard_drafts_naming_any_item`), and deletes exactly the items it locked: a runbook written meanwhile (only a running API writes one) is kept, with its draft, and reported. Every draft naming it becomes `discarded` with `knowledge_item_id` cleared: its text is kept, it leaves the drafts list, its `runbook_id` slot is freed, and a case job whose last live draft it was releases its `live_case_id`, so the runbook can be re-created or the case converted again. A delete that does not commit leaves the draft as it was. A built-in has no draft, so an unpublish touches none.

`KnowledgeService` holds no reference to `ConversionService`. `ConversionService` is constructed with its collaborators in the container's service providers (`container/providers/services.py`); the delete reaches drafts only through `discard_drafts_naming_item`, which writes in the session the delete supplies and commits nothing.

### 9.5 The Scan: a Standalone Import

`POST /knowledge/scan` (`ConversionService.scan_for_runbooks()`) is an
**import, never a reconciliation** (#1950). It walks `data/knowledge/` and makes
a draft row, holding the file's text, for each `.md` file that is not already a
live draft (matched by `runbook_id`) or a published runbook; such a file is
counted as skipped. A symlink out of the tree is refused, a file over the draft
bound (§9.1) is reported as an error,
and a global-scope file is imported only for a platform operator. What is on
disk decides nothing about an existing draft: a draft whose file is gone keeps
its row and its text. Deleting a runbook frees its draft's slot (§9.4, #2369),
so a runbook the scan imported, whose file is still there, comes back as a
pending draft on the next scan; remove the file too to keep it out.

**A `team_*` directory imports as personal (#1986).** A team's visibility is a
share row tied to a real team (ADR-013 §D4), and a directory name is not one.
The scan runs only on a single-tenant deployment, which builds no team service
and has no teams, so a `team_{id}/` file has no team to be shared with. It is
imported with `scope="personal"` — what it can be — rather than as a team-scope
draft with no team, which would publish a row labelled team that only its
owner sees. The response says so per file, in its `notes` list
(`"team_x/foo.md imported as personal: this deployment has no teams to share it
with"`); `errors` stays the list of files that were not imported. Verify then
publishes a personal row, because the job's scope is the one a publish reads.

Under `TENANT_PROVIDER=multi` the service refuses the scan with a
`ValidationException` — `422`, detail "This deployment has no runbook
directory; upload or convert instead" — because the API runs as replicas with
no shared disk, so there is no directory to import from. Any other failure of
the scan is a 500 with no exception text (#836).

**Verified-row policy (changed 2026-05-26):** The scan no longer reverts rows with `status=verified` but `knowledge_item_id=NULL` back to `draft`. The product's own paths no longer produce that half-state: `verify_draft` commits `verified` only with its item, and both deleters of items, `KnowledgeService.delete_document` and `fm-reset-kb`, discard the drafts naming an item before the foreign key's `SET NULL` could clear the key (§9.4, #2369). The key still allows it to any other deleter, such as a hand-run `DELETE`; the schema-level guard is #2385. The previous "self-healing" behaviour turned out to be the destructive corruption path that downgraded user-verified runbooks every time the KB page was visited. A row an earlier version or another deleter left is surfaced via a WARN log so an operator can clean it up explicitly; the scan itself is read-only with respect to verified rows.

**Already-published reconciliation (phantom-draft prevention):** The scan reconciles against `knowledge_items`, not just `conversion_drafts`. Built-in runbooks are ingested *directly* into `knowledge_items` by the bootstrap and never get a draft row, so a scan that only checked `conversion_drafts` treated each one as "untracked" and manufactured a redundant `status='draft'` row — flooding the Drafts tab with runbooks already published in the Runbooks tab. The scan now:

- **skips** any on-disk file whose derived `item_id` already exists in `knowledge_items` (no new draft created); and
- **discards** any existing `status='draft'` row whose `runbook_id` maps to a published `knowledge_items` row.

Both are database-only clean-up, as is discarding a `status='draft'` row that already has a `knowledge_item_id`; a case job whose last live draft one of them discards releases its `live_case_id` in the same transaction.

### 9.4 Source Files Are Not Retained

`POST /knowledge/convert` writes the upload to a temporary file for the
conversion and deletes it when the request ends, whatever the outcome. What is
kept is the source's `uploaded_files` row: its name, size and content type,
with `upload_source = 'conversion_source'` and no `case_id`. That row's
`storage_ref` is NULL. The column holds a storage-backend key or nothing, and
no backend holds a conversion source (#836).

- **Provenance** is that row, and the job's `analysis_result`.
- **Re-conversion** means uploading the document again.
- **The response** names the source by `source_file.filename`, never by a
  location.

---

## 10. Document Parsing

### 10.1 Parser Implementation

Location: `faultmaven/modules/knowledge/domain/services/document_parser.py`

The parser extracts plain text from supported file formats. It does not interpret or transform the content -- that is the LLM's job.

| Format | Library | Notes |
|--------|---------|-------|
| PDF | `pypdf` (already a dependency) | Extract text per page. A PDF with no text on any page (scanned, image-only), no pages, or a page tree pypdf reads as empty is refused: 422 `NO_TEXT_LAYER`, as is a file of any format with no text. |
| DOCX | `python-docx` (already a dependency) | Extract paragraphs, tables, and list items. Preserve code blocks from monospace styling. |
| TXT | Built-in | Read as UTF-8. |
| Markdown | Built-in | Pass through as-is (already text). Strip HTML if embedded. |
| HTML | `beautifulsoup4` | Extract text content. Preserve code block content from `<pre>` and `<code>` tags. Strip all other HTML. |

### 10.2 Text Size Limits

| Limit | Value | Rationale |
|-------|-------|-----------|
| Max extracted text | 30,000 tokens (`MAX_TOKEN_LIMIT`, ~120K chars) | Beyond this the LLM context window plus template/response headroom is exceeded. Hard-rejected with HTTP 413 (`DOCUMENT_TOO_LONG`) — no truncation, no section-routing (also refused during extraction past the character bound, §2.1 step 1). |
| Min extracted text | 200 characters (`MIN_TEXT_LENGTH`) | Below this, the source lacks sufficient content. Rejected. |

Measured in **tokens** (tiktoken `cl100k_base`), not characters — see `preparation.py`. Documents that pass the gate are converted in full per failure mode (§5.2); there is no 50K-character "target input" step or relevant-section extraction.

### 10.3 BeautifulSoup Dependency

`beautifulsoup4` is required for HTML parsing. Add to `requirements/base.txt`:

```
beautifulsoup4>=4.12.0
```

This is the only new dependency. All other parsers use existing dependencies.

---

## 11. Error Handling

### 11.1 Error Categories and Recovery

| Error Category | Example | Recovery Strategy |
|----------------|---------|-------------------|
| **Parse failure** | Encrypted PDF, corrupt DOCX | Return 422 with specific message. Do not attempt LLM call. |
| **LLM analysis failure** | Provider timeout, rate limit | Retry via BaseExternalClient circuit breaker (3 retries). If all fail, return 503. |
| **LLM conversion failure** | One of N failure mode conversions fails | Mark that draft as failed, continue with remaining. Return `status: partial` with successful drafts + error details. |
| **Validation failure** | Generated runbook missing required sections | Include the draft with `validation.passed = false`. User can edit to fix. |
| **Quality below threshold** | Score < 50 | Include warning in draft. Do not block -- user decides. |
| **Storage failure** | Disk full, permission error | Return 500. No partial state -- transaction rolls back. |

### 11.2 LLM Failure Handling

```python
async def _convert_failure_mode(
    self,
    text: str,
    failure_mode: FailureModeAnalysis,
    scope: str,
    filename: str,
) -> ConversionDraft | ConversionError:
    """Convert a single failure mode. Returns draft or error."""
    try:
        response = await self._llm_router.route(
            messages=self._build_conversion_messages(text, failure_mode, scope, filename),
            model=self._knowledge_model,
            max_tokens=4096,
            temperature=0.3,
        )
        return self._process_llm_output(response, failure_mode, scope)
    except Exception as e:
        logger.error(f"Conversion failed for {failure_mode.id}: {e}")
        return ConversionError(
            failure_mode_id=failure_mode.id,
            error=str(e),
            retryable=getattr(e, 'retryable', False),
        )
```

### 11.3 Idempotency

Without an `Idempotency-Key`, each upload creates a new conversion job; the Dashboard disables the "Convert" button after submission and shows the processing state. With one (#2433), the job commits a `kb_request_receipts` row in the same transaction, and a retry with the same file and fields publishes nothing: it is answered 201 with `X-Idempotency-Replayed: true` and the job as `GET /knowledge/conversions/{conversion_id}` reads it now, edits, verifies and discards included (`_replayed_conversion`, `modules/knowledge/api/conversion_routes.py`). The receipt stores only the job's id, never a copy of its drafts, so text edited out of a draft is not kept under the key (#2452). A job that is gone, or whose rows no longer parse, is 409 `IDEMPOTENCY_REPLAY_UNAVAILABLE`. The rest of the key's rules (reuse, in progress, a duplicate that ran without a claim): `.claude/rules/api-contract.md`.

---

## 12. Integration with KB Toolkit Validation and Quality Scoring

### 12.1 Validation Integration

The `ConversionService` invokes an **in-repo replica** of the KB Toolkit's `RunbookValidator` — `faultmaven.modules.knowledge.domain.services.runbook_validator` — so the backend takes no cross-repo dependency on `faultmaven-kb-toolkit` at runtime. The replica's cause validation is anchored on the **shared parse grammar** (`runbook_grammar`, the same regexes + sub-field parser the upstream pack builder uses), so a draft the gate PASSES is exactly one the toolkit parses identically — the gate can no longer be looser than the parser it fronts. Its cause-level ERRORS mirror the upstream validator (strict `### Cause X:` heading; unique letters; Cause Z reserved for the `[Default]` fallback; exactly one fallback; parseable Chain; quadrant-tagged Interventions; token-anchored Indicators whose `[Step N]` refs resolve). Behavioral parity is guarded by the identical test cases in each repo's suite.

The service holds no validator or scorer. It awaits a module-level gate over the draft's markdown content, which validates once and scores the validated content in a worker process (`avalidate_and_score` in `modules/knowledge/domain/services/runbook_gate.py`; §12.5). Verification (`verify_draft`) does not run it again: it refuses a draft whose stored `validation_passed` is false (`ConversionService.verify_draft`, `conversion_service/service.py`), then awaits a second gate on the draft text, `aenforce_runbook_security` (`runbook_gate.py`), which refuses a body holding a credential. The text it publishes, its frontmatter rewritten, is checked in the same worker call, and `ingest_runbook` enforces that answer instead of checking it again:

```python
from faultmaven.modules.knowledge.domain.services.runbook_gate import (
    avalidate_and_score,
)

validation, quality = await avalidate_and_score(content, principal=user_id)
#   validation -> ValidationResult(passed, errors, warnings)
#   quality    -> QualityScore(overall, grade, completeness, clarity,
#                              actionability, comprehensiveness)
```

The conversion pipeline calls it in five places, each over content, never a file (`modules/knowledge/domain/services/conversion_service/`):

| Where | Call |
|-------|------|
| Each failure mode's draft, at conversion (`_convert_single_failure_mode`) | `service.py` |
| A draft row stored without a score, a knowledge-base upload's written before #2661, on its first read (`get_conversion` via `_score_stored_draft`, which then stores the score, or the check's refusal, which later reads answer again) | `service.py` |
| An edit of a draft (`update_draft`, §12.4) | `service.py` |
| A runbook authored from a template (`create_runbook_from_template`) | `service.py` |
| The disk scan for runbooks (`_scan_for_runbooks_impl`) | `runbook_scan.py` |

**Retrieval-chunk boundary gate (a Cause is never cut, never fused whole into another Cause).** The validator also ERRORs, per Cause, on any `### Cause X:` block that would not survive chunking as its own clean retrieval unit — one `ContentChunker` would CUT, or one so small the chunker whole-MERGES it into a neighboring Cause. Two hard properties of a passing Cause: it is never cut (search never returns it split mid-chain or mid-interventions), and it is never so small the chunker fuses it whole into a neighbor (two Causes in one chunk). The chunker splits on markdown heading boundaries, then merges any section below its minimum size into a neighbor and line-splits any section above its maximum. The gate measures each Cause block exactly as the chunker sees it (heading line through the block terminus, stripped) and rejects three authoring shapes:

- **Oversized** (block over the chunk maximum) — the chunker would line-split it mid-block (a cut).
- **Undersized** (block under the chunk minimum) — the chunker would fuse it whole into a neighboring section (not a cut, but two Causes land in one chunk).
- **Embedded heading boundary** — any body line matching the chunker's split pattern (a line starting with `#`–`####` then whitespace and text), including a bash `# comment` inside a fenced code block (the chunker does not parse code fences), splits the Cause at that line regardless of size. The fix is to indent the line one space so it no longer starts at column 0.

The size bounds and the split-boundary regex are **imported from `ContentChunker`** (`MAX_CHUNK_CHARS` / `MIN_CHUNK_CHARS` / `HEADER_SPLIT_BOUNDARY_RE`), never re-declared, so the gate can never drift from the code that actually chunks the runbook for retrieval.

### 12.2 Quality Scoring Integration

The score comes back from the same gate call as the validation (§12.1): `validate_and_score` (`runbook_validator.py`) runs `RunbookValidator.validate_content` once and hands its result to `QualityScorer.score_validated` (`runbook_validator.py`), so a draft is never validated twice to be scored. `QualityScorer` is the same in-repo replica module as `RunbookValidator`. The `QualityScore` (`overall`, `grade`, `completeness`, `clarity`, `actionability`, `comprehensiveness`) is stored on the draft row as `quality_score` (the overall) and `quality_details` (the whole score), by every writer of a draft row: the conversion, the template, the scan and the edit through `validate_and_score`, and the knowledge-base upload through `aenforce_runbook_quality`, which returns the score of the body it passes (#2661). So reading a draft runs no check.

### 12.3 Quality Warning Threshold

If `quality_score.overall < 50` (`QUALITY_WARNING_THRESHOLD`), the draft carries a `quality_warning`, one text per writer, each a constant beside the threshold (`conversion_service/runbook_scan.py`):

| Writer | Constant | Text |
|--------|----------|------|
| A document or case conversion | `CONVERSION_QUALITY_WARNING` | "Quality score is below 50. The source material may lack sufficient diagnostic commands, resolution steps, or verification procedures. Manual editing is recommended before verification." |
| The template (`create_runbook_from_template`) | `TEMPLATE_QUALITY_WARNING` | "Quality score is below 50. Consider adding more detailed diagnostic commands, resolution steps, or verification procedures." |
| The disk scan | `SCAN_QUALITY_WARNING` | "Quality score is below 50. Review and edit before verifying." |

The edit (§12.4) answers with its own text, "Quality score is below 50. Manual editing recommended.", in its response only.

**On read** (`get_conversion`, behind `GET /knowledge/conversions/{conversion_id}`, the by-case read and a keyed convert's replay), the warning is derived, not stored (#2451): a draft still in `draft` status whose stored score is below the threshold gets its writer's text, chosen by the job's stored analysis (failure modes present: the conversion text; `source_assessment.content_type` `manual`: the template text; `file_scan`: the scan text). A verified draft gets none, and so does a knowledge-base upload's draft, whose job stores no analysis. After an edit the stored score is the edited text's, paired with the writer's text.

### 12.4 Re-Validation on Edit

When a user edits a draft via `PUT .../drafts/{draft_id}` (`update_draft` in `modules/knowledge/api/conversion_routes.py`), `ConversionService.update_draft` (`conversion_service/service.py`):
1. Loads the job and the draft. A global-scope draft needs a platform administrator (403); a missing or discarded draft is 404; a draft that is no longer a draft (verified) is 409.
2. Normalizes the content's line endings, and refuses content longer than `DRAFT_CONTENT_MAX_CHARS` (422, `modules/knowledge/draft_content.py:50`).
3. Runs the gate over the content, outside any transaction (`avalidate_and_score`).
4. Writes the content and its verdict (`validation_passed`, `validation_errors`, `validation_warnings`, `quality_score`, `quality_details`) to the `conversion_drafts` row in one conditional `UPDATE` that applies only while the row is still a draft; a verify that committed first leaves nothing to update, and the edit is 409. No file is written: the row's `content` column is the draft's text.
5. Returns the updated draft with the new validation and quality results, and a quality warning when the overall score is below 50 (`QUALITY_WARNING_THRESHOLD`).

This provides a tight feedback loop: the user edits, saves, and immediately sees whether their changes fixed validation errors or improved the quality score.

### 12.5 Where the Gate Runs: a Worker Its Deadline Stops (#2661)

No gate check runs in the API process (Principle 14). The checks (`validate_and_score` for a draft's verdict and score, `enforce_runbook_quality` on upload, `enforce_runbook_security` wherever a body is published or edited) run through `runbook_gate` in a process of their own (`validation_worker`), under four slots shared by the users waiting by Principle 14's admission rule. The checks one request needs run in one worker call, in order, stopping at the first refusal: an upload's quality and security checks of its text, and verify's check of the draft and of the text it publishes. A text checked earlier in the request is not checked again. An ingest no user asked for checks under the system's principal. Every input is bounded at 100,000 characters first, the text verify publishes included: `frontmatter.dumps` re-emits its frontmatter in block style, up to about 11.5 times its length, measured (block re-emission and PyYAML's 10-character `\U…` escape per astral character together), so verify refuses a text over `DRAFT_CONTENT_MAX_CHARS` before the gate call (#3155); no frontmatter load accepts a YAML anchor, an alias or nesting past three levels, which grew it without bound (#2674). Each check's deadline is 3 s of its own CPU time, counted by `ITIMER_PROF` from its start and disarmed however it ends; the legitimate worst at the bound is 0.04-0.22 s. A CPU deadline counts the check alone, so outside a band of 1 s around it a document gets the same verdict under any load. The gate fails closed: content is admitted only by a check that finished and passed. A frontmatter block PyYAML cannot load, its constructors' errors included (`last_updated: 2026-11-31`), is the existing refusal of unparseable frontmatter, not an end of the check; an anchor or alias, or nesting past three levels, is refused with its own message (#2674), and verify answers a draft stored before those refusals with the same 422. The answers:

| The check | Upload, edit, draft edit, verify, template create; `GET /conversions/{id}` checking a stored unscored draft | A conversion's draft | `POST /knowledge/scan` |
|---|---|---|---|
| Past its CPU deadline | 422, `reason: validation_timeout`: "This document took too long to check. Split it into smaller runbooks." | The draft fails with that sentence, not retryable | That file is listed in `errors` |
| Past its memory limit | 422, `reason: validation_too_large`: "This document is too large to check. Split it into smaller runbooks." | As above | As above |
| An answer past its output limit | 422, `reason: validation_output_too_large`: "This document has too many problems to list. Split it into smaller runbooks." | As above | As above |
| No slot within its wait | 503 `RUNBOOK_VALIDATION_BUSY` + `Retry-After`: "The server is busy checking other runbooks. Try again in a moment." | The draft fails, retryable; every conversion waits for a slot longer first, since its model calls are paid for | 503; the files before it stay imported |
| Past the wall-clock backstop, killed, or a worker that could not start | 503 `RUNBOOK_VALIDATION_UNAVAILABLE` + `Retry-After`: "The runbook check could not run. Try again in a moment." | As above | As above |
| The check raised (a defect in it) | 500 `SERVICE_ERROR`, no `Retry-After`, logged with the worker's failure | The draft fails by the error's class, not retryable | 500; the files before it stay imported |

Each 422 carries `reason`, and its sentence as `detail`, `message`, `help` and the one entry of `errors`. A stored unscored draft is checked once: its score, or a 422's refusal, is stored on the row, and a stored refusal answers the same 422 on every later read without a check; a 503 or 500 stores nothing. `verify-batch` records a 422 or a 500 as that draft's `failed`, and from the first check that was busy or could not run, defers that draft and the rest of the batch: "Not verified: the runbook check was busy or could not run. Verify it again."

---

## 13. Implementation Phases

### Phase 1: Core Pipeline (Estimated: 3-4 days)

1. Add `KNOWLEDGE_PROVIDER` to `LLMSettings` with getter and per-provider model fields.
2. Implement `DocumentParser` for all 5 file formats.
3. Implement `ConversionService` with analysis and conversion LLM calls.
4. Integrate KB Toolkit `RunbookValidator` and `QualityScorer`.
5. Create database migration for `conversion_jobs` and `conversion_drafts` tables.
6. Implement `POST /api/v1/knowledge/convert` endpoint.

### Phase 2: Draft Management (Estimated: 2-3 days)

1. Implement `GET /conversions/{id}`, `GET /conversions` endpoints.
2. Implement `PUT .../drafts/{draft_id}` with re-validation.
3. Implement `POST .../drafts/{draft_id}/verify` with ingestion trigger.
4. Implement `DELETE .../drafts/{draft_id}`.
5. Wire access control (admin for global, team admin for team, owner for personal).

### Phase 3: Dashboard UI (Estimated: 3-4 days)

1. `ConvertUpload` component with file drop and scope selection.
2. `ConversionResults` component with draft cards.
3. `DraftEditor` component with markdown editing and live validation display.
4. Integration with existing KBPage.
5. API client functions in `lib/knowledge/`.

### Phase 4: Testing and Hardening (Estimated: 2-3 days)

1. Unit tests for `DocumentParser` (each file format).
2. Unit tests for `ConversionService` (mock LLM responses).
3. Integration tests for the conversion API endpoint.
4. Integration tests for the verify-and-ingest flow.
5. Edge case testing: empty documents, huge documents, non-English content, OCR PDFs.

---

## 14. Testing Strategy

### 14.1 Unit Tests

| Component | Test File | Coverage Target |
|-----------|-----------|-----------------|
| `DocumentParser` | `tests/unit/modules/knowledge/test_document_parser.py` | 90%+ |
| `ConversionService` | `tests/unit/modules/knowledge/test_conversion_service.py` | 80%+ |
| Pydantic models | `tests/unit/modules/knowledge/test_conversion_models.py` | 90%+ |
| ID generation | Included in `test_conversion_service.py` | 100% |

### 14.2 Integration Tests

| Scenario | Test File |
|----------|-----------|
| Full conversion flow (upload -> drafts -> verify -> ingested) | `tests/integration/modules/knowledge/test_conversion_flow.py` |
| Access control (admin, team admin, user) | `tests/integration/modules/knowledge/test_conversion_auth.py` |
| Edit and re-validate | `tests/integration/modules/knowledge/test_conversion_edit.py` |

### 14.3 Test Fixtures

LLM responses are mocked using `AsyncMock` (established pattern). Fixture files contain representative LLM analysis and conversion responses for deterministic testing.

```python
@pytest.fixture
def mock_analysis_response():
    return AnalysisResult(
        is_actionable=True,
        failure_modes=[
            FailureModeAnalysis(
                id="pg-connection-pool-exhaustion",
                title="PostgreSQL Connection Pool Exhaustion",
                domain="database",
                service="postgresql",
                symptom_class=["connection_refused", "latency"],
                severity="high",
                symptoms_summary="FATAL: too many connections",
                resolution_summary="Terminate idle, resize pool",
            )
        ],
        source_assessment=SourceAssessment(
            content_type="troubleshooting_guide",
            actionability_rating="high",
            missing_information=[],
        ),
    )
```

---

## 15. Rollback Procedures

### 15.1 Route Registration

Document conversion ships enabled — there is no feature flag. The conversion
router is registered unconditionally in `faultmaven/main.py`:

```python
app.include_router(conversion_router, prefix="/api/v1")
```

To disable the feature, revert the registration (and, if needed, the database
migration below); there is no runtime toggle.

### 15.2 Database Rollback

The Alembic migration for `conversion_jobs` and `conversion_drafts` includes a `downgrade()` that drops both tables. Existing data (knowledge items created via verification) persists in the standard `knowledge_items` table and ChromaDB -- those are not touched by rollback.

### 15.3 Data Cleanup

If the feature is disabled after use:
- Unverified drafts can be discarded (`DELETE /knowledge/conversions/{id}/drafts/{draft_id}`); their text is in `conversion_drafts.content` and no file holds it.
- Verified runbooks remain in the KB (they are now standard knowledge items).

---

## 16. Observability

### 16.1 Structured Logging

```python
logger.info(
    "document_conversion_started",
    extra={
        "conversion_id": conversion_id,
        "filename": filename,
        "content_type": content_type,
        "scope": scope,
        "text_length": len(extracted_text),
    }
)

logger.info(
    "document_conversion_completed",
    extra={
        "conversion_id": conversion_id,
        "failure_modes_detected": len(analysis.failure_modes),
        "drafts_generated": len(drafts),
        "drafts_passed_validation": sum(1 for d in drafts if d.validation.passed),
        "avg_quality_score": mean_quality,
        "duration_seconds": duration,
    }
)
```

### 16.2 Opik Tracing

The conversion LLM calls are traced via the existing `@opik.track` decorator on `LLMRouter.route()`. No additional Opik instrumentation is needed for the conversion service itself -- the LLM calls are the unit of tracing interest.

### 16.3 Metrics

Add Prometheus counters:

| Metric | Type | Labels | Purpose |
|--------|------|--------|---------|
| `faultmaven_conversions_total` | Counter | `scope`, `status` | Total conversion jobs |
| `faultmaven_conversion_drafts_total` | Counter | `scope`, `validation_passed` | Total drafts generated |
| `faultmaven_conversion_duration_seconds` | Histogram | `scope`, `failure_modes` | Conversion pipeline latency |
| `faultmaven_conversion_quality_score` | Histogram | `scope` | Quality score distribution |
| `faultmaven_conversion_verifications_total` | Counter | `scope` | Drafts promoted to verified |

---

## 17. Security Considerations

### 17.1 File Upload Security

- File type validation via MIME type AND file extension (defense in depth).
- File size limit enforced by `MAX_UPLOAD_SIZE_MB`.
- Filenames sanitized before storage (remove path traversal, special characters).
- Uploaded files stored outside the web-accessible directory.

### 17.2 LLM Security

- Source document content is passed to the LLM as user content, not system content. The system prompt is hardcoded and not influenced by the uploaded document.
- Generated runbook content is validated by the deterministic `RunbookValidator` before being presented to the user. The LLM cannot inject arbitrary content that bypasses validation.
- A credential in a runbook body is never published and never rewritten (#2012). The validator's security check refuses the sanitizer's shape-detected secrets (private keys, credential URLs, provider tokens, AWS keys, JWTs, bearer and basic credentials) unless the secret part is a placeholder, so a draft holding one fails validation. The scan takes the grammar's decoded reading too, so a secret inside a JSON string that holds an escaped quote (JSON held in JSON) is found, and each is judged as written, its JSON escapes decoded: there, `redis:\/\/user:<password>@db` is a placeholder, as `redis://user:<password>@db` is, and `redis:\/\/user:hunter2@db` is refused, as its unescaped twin is (#3212). Publishing (`verify_draft`, through `ingest_runbook`) refuses such a credential again, with 422, for a draft whose verdict predates the check. A bare `redis:\/\/user:hunter2@db` fragment, in a string holding no escaped quote, is not decoded and reads as on main. A `[REDACTED:{type}]` marker the preprocessing scan wrote is a placeholder and does not block. See [Case-Scoped PII Redaction](../security/case-scoped-pii-redaction.md) §Knowledge Item Titles.
- PII in source documents: The preprocessing pipeline (Section 2.4) runs a regex scan on the source document **before** sending to the LLM. Sensitive content (API keys, credentials, connection strings, private keys) is redacted and replaced with `[REDACTED:{type}]` markers. This is required because the KNOWLEDGE_PROVIDER may be a third-party LLM API — user-uploaded documents must be scrubbed before leaving the server. The redaction report is included in the `ConversionResponse` so the user knows what was removed and can fill in placeholders in the generated runbook.
- Model-boundary redaction: every model call conversion makes — triage, analysis, and each failure mode's generation, on the document and the case path — also redacts its outbound messages with the DI sanitizer (regex + Presidio) under `SANITIZE_PII`, the rule an investigation turn follows (#1901). A required redaction that cannot run fails the conversion with nothing sent. See [Case-Scoped PII Redaction](../security/case-scoped-pii-redaction.md) §Knowledge-Authoring Paths.

### 17.3 User Isolation

- Conversion jobs are scoped to the user who created them.
- Users can only access their own conversion jobs and drafts.
- Personal KB drafts are rows of `conversion_drafts` under the enterprise's row-level security, read only through their owner's conversion job.
- The existing knowledge repository layer enforces user isolation.

---

## Related Documents

- [Runbook Content Architecture](./runbook-content-architecture.md) -- Template, taxonomy, quality gates, lifecycle
- [Knowledge Base Architecture](./knowledge-base-architecture.md) -- Storage, retrieval, 3-tier system
- [KB Toolkit](https://github.com/FaultMaven/faultmaven-kb-toolkit) -- Validation, quality scoring, ingestion tools
