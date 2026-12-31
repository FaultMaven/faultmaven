# Orchestration Capabilities

This document details the core orchestration capabilities of the FaultMaven Investigation Engine, specifically focusing on state management, debugging, execution control, and real-time feedback.

These capabilities are implemented in the `MilestoneEngine` and supported by the `CaseRepository`. §1 and §2 record two that were retired.

## 1. State Checkpointing — RETIRED

> **Removed (#1882, owner ruling 2026-10-08).** Case checkpoints — a full
> `case.model_dump()` snapshot taken before each state transition, stored in
> `case_checkpoints` — are gone: the service, the four engine sites, the
> repository methods, the model and the table (revision 009 drops it).

Nothing ever read a checkpoint, and no deployment ever wrote one: the composition
root never constructed the checkpoint service, so every site was skipped in
production. What a pre-transition snapshot was meant to preserve is kept where it
is read:

- **`case_actions`** (`case.action_history`) records every state transition: from,
  to, who and when.
- **`statement_history`** keeps every revision of the problem statement.
- **`turn_history`** (`TurnProgress`) records every turn: gate and progress
  milestones, evidence added, hypotheses generated, the outcome. It is the
  per-turn audit surface and the feed for the turn-by-turn UI.

And since #1882 a turn commits once, at the end, or not at all, so "the state
before a transition" is simply the committed row the transition's turn started
from.

## 2. Replay & Debugging (Time Travel) — RETIRED

> **Removed.** `GET /cases/{case_id}/snapshot/{turn_number}` and
> `GET /cases/{case_id}/diff` existed, were mounted, and were published in the
> OpenAPI spec. They were deleted along with `CaseReplayer`, and dropped from the
> spec, because they could not honour the contract they advertised.

### 2.1 Why

`restore_at_turn` matched a case checkpoint by exact turn number, with no
nearest-preceding fallback. Checkpoints were written only at state transitions,
so most turn numbers had no snapshot and the endpoint answered
`NotFoundError`. It was not a degraded experience; for the substance of an
investigation — turns that add evidence and hypotheses without changing state —
it was a guaranteed 404.

Nothing called it. Neither the dashboard nor the copilot has a hand-written caller;
both only carried the generated type declarations derived from the spec. So this
was a mounted, advertised, permanently-failing surface with no consumer — the same
shape as the shadow stack removed in #982, and removed for the same reason.

### 2.2 What it would take to bring back

Replay needs per-turn snapshots, and per-turn snapshots need a retention policy
first — a full `case.model_dump()` per turn costs turns × case size, and the case
grows as the investigation does. Designing that is the prerequisite; the API is
the easy part and should be rebuilt against whatever the retention model turns
out to be, not restored from git. Nothing of the retired case checkpoints (§1)
survives to build on.

### 2.3 What still answers "what happened on turn N"

`case.turn_history` (§1). It is per-turn, it is already the feed for the
turn-by-turn UI, and it costs a row rather than a full case snapshot.

## 3. Interrupt & Resume (Human-in-the-Loop)

Human-in-the-Loop (HIL) is enforced via **Design Pattern** rather than explicit "Suspend/Resume" backend states.

### 3.1 The "Read-Only" Agent

- **Current State**: The Agent has **zero autonomy** to execute destructive actions (e.g., restarting servers, modifying code, deleting data). The tools it is given (`_create_investigation_tools`: `search_file`, `deep_analysis`, `web_search`, `kb_qa`, `vectorize_file`, `case_evidence_search`, and under their flags `find_entity`, `list_top_entities` and `reclassify_evidence`) take no destructive action: `vectorize_file` writes the case's vector index, `reclassify_evidence` reclassifies an uploaded file and the evidence rows extracted from it, `web_search` sends the query the model writes, which can carry investigation text, to a third-party search provider (Tavily or Google Custom Search), and the rest read.
- **Future Remediation**: When write-capable remediation tools are added, the **"Recommend-Verify-Act"** pattern (Section 3.2) becomes the primary safety enforcement mechanism. Prompt engineering must strictly enforce this pattern to prevent autonomous destructive actions.

### 3.2 The "Recommend-Verify-Act" Workflow

Instead of the Agent executing a fix (especially with future write-capable tools), the workflow forces user interaction:

1. **Recommend**: Agent proposes a specific action during DIAGNOSIS (e.g., "Run `kubectl rollout undo deployment/payment-api`").
2. **Verify**: The Agent provides the reasoning and evidence for this recommendation.
3. **Act**: The **User** must physically perform the action and submit results. User compliance (executing and pasting output) triggers inference-based stage transitions (DIAGNOSIS → TREATMENT or DIAGNOSIS → MITIGATION).

### 3.3 Frontend Implementation

- **No "Resume" API needed**: The frontend does not need to "resume" a suspended thread.
- **Confirmation UI**: Disposition case actions (RESOLVED/CLOSED) use the User-Agent Handshake pattern — the agent proposes resolution and the user confirms via standard message. Intermediate stage transitions (DIAGNOSIS → TREATMENT, DIAGNOSIS → MITIGATION) are inference-based — the user's compliance (executing an action and submitting results) IS acceptance, no explicit confirmation step required.

## 4. Streaming Support

> **Implementation Status: NOT IMPLEMENTED**
>
> Streaming was served by `AgentOrchestrationService.execute_agent`, which yielded
> `ExecutionEvent` objects over SSE from `POST /sessions/{session_id}/message?stream=true`.
> That service, that route and the `ExecutionEventSSE` wire model were deleted as
> dead code in #982 — the frontends had already stopped calling them.

### 4.1 Current Behaviour

A turn is a single request/response. `POST /cases/{case_id}/turns` runs the
milestone engine to completion — including the whole tool loop — and returns the
finished response in one body. Nothing is emitted mid-turn, so the UI shows an
indeterminate pending state for the turn's full duration rather than per-tool
progress.

This is why the turn timeout ladder matters: server 120s < copilot 300s <
ingress 600s. Each inner rung must stay below its client, because a caller has no
partial output to fall back on.

### 4.2 Event Vocabulary (removed)

`domain/events/execution_events.py` defined `ExecutionEvent`,
`ExecutionEventType`, `LLMEvent`, `ToolCall`, `ToolResult`, `Message` and
`AgentContext`. Only `Tool` had a live consumer, so it moved to
`tools/base.py` — where its one caller, `AgentTool.to_llm_tool`, converts an
`AgentTool` into the LLM function-calling schema — and the rest of the module was
deleted in #982. Nothing had imported the event types since the service went, so
there is no vocabulary in the tree waiting for a streaming implementation.

Any future streaming work should be designed against the engine's tool loop
(`_tool_augmented_generate()`), not restored from the deleted service — the
tool-choice, budget and vectorization behaviour there has since diverged.

## 5. Orchestration Hardening (Mechanical Safety Nets)

The `MilestoneEngine` includes two mechanical safety nets that improve the agent's data access decisions without requiring prompt changes. These are non-blocking advisories and automated actions — hints injected into the LLM context and mechanical triggers, not hard gates.

### 5.1 Coverage Gap Detection (R3) — REMOVED

> **Not implemented, and not to be restored as written.** This net lived only in
> `AgentOrchestrationService` and was deleted with it in #982. Its gap check was
> a substring test — `if ts not in coverage_lower`, where `coverage_lower` is the
> rendered coverage strings joined together — so a query for `14:32` against a
> range rendered `12:00 to 19:45` reported a *covered* time as a gap. It
> manufactured false advisories, which is what the no-incorrect-conclusion
> guarantee forbids. The gap it aimed at is real; the mechanism was not sound.

**Problem**: The LLM doesn't know its Tier 1 structural index only covers a specific time range or set of services. It may answer questions about uncovered data with incomplete evidence.

**Mechanism (as it worked)**:

1. **Query entity extraction**: Regex-based extraction of timestamps, service names, HTTP error codes, E-codes, and IP addresses from the user's message.
2. **Coverage comparison**: Extracted entities were compared against `file_meta.time_range` read from each evidence record's `structural_index`, plus a legacy branch that parsed a `--- COVERAGE METADATA ---` separator format the extractors had already stopped emitting. The comparison itself was a substring test against those strings joined together.
3. **Advisory injection**: When query entities appeared to fall outside evidence coverage, an advisory was injected into the LLM context before the system prompt.

**Current state**: nothing tells the agent when a question ranges outside what its
evidence covers. Coverage itself is intact and better-typed than when R3 was
written — `ExtractResult.file_meta` carries it as a structured dict, and
`Evidence.coverage_start_ts` / `coverage_end_ts` are real columns with real
writers. Closing the gap means an interval comparison against those columns,
wired into `_tool_augmented_generate()` — not a port of the substring check.

### 5.2 Per-Evidence DA Failure Tracking + Auto-Vectorization (R4, v5.0)

**Proactive pre-vectorization**: At DA-mode turn entry, before the tool loop begins, the engine starts background vectorization tasks for large unvectorized evidence files via `_start_proactive_vectorization()`. These run concurrently with the LLM's first iteration so semantic search (`case_evidence_search`) is available by the time the agent needs it. This optimization is gated on `force_tool_use=True` (Directed Analysis turns only) — triage and knowledge query turns don't use case evidence via semantic search, so pre-vectorization on those turns would be wasted work. See [Data Preprocessing §5](../data-processing/data-preprocessing-design-specification.md) (vectorization is scoped to DA-mode turns).

**Reactive auto-vectorization**: The agent may call `search_file` or `deep_analysis` repeatedly on the same evidence file without resolution, hitting empty results or low-confidence answers.

**Mechanism** (`track_da_result()` and `_reactive_vectorize()` on the `EvidenceVectorizer` collaborator, `milestone_engine/vectorization.py`):

1. Track DA failure signals **independently per evidence file**, keyed by `evidence_id` in turn-local dicts (`da_empty_search_counts`) plus the tool result's own timeout and confidence signals. State is **in-turn only**: persisting it across turns would need a backing column on Evidence, which nothing else wants yet.
2. When **any single trigger** fires on a qualifying file, auto-vectorize it — no user confirmation needed. Qualifying means `vectorization_min_size_bytes <= size <= VECTORIZATION_MAX_SIZE_BYTES`; files outside that band are left alone.
3. Three independent triggers: tool timeout, 3+ consecutive empty `search_file` results on the same file, and `deep_analysis` confidence below 0.2.
4. After 3 consecutive empty searches the tool result also carries a `[SYSTEM]` advisory suggesting a different `deep_analysis` query.
5. Reactive vectorization runs inside the tool loop, so it is bounded by `vectorization_reactive_timeout_seconds` plus the encode worker's load, `index_slot.WORKER_LOAD_SECONDS` (30 s, #2905); on timeout the agent proceeds without semantic search for that turn. Proactive vectorization (above) has no bound of its own because it runs concurrently with the LLM rather than blocking it; the embedding guard still bounds its encode (#2055). Either path's encode runs in an encode worker that loads BGE-M3 first, about 20 s, and is killed at the guard's bound (#2905).

> **Changed in #982.** The named `EvidenceDAState` dataclass, the fourth trigger
> (3+ DA invocations) and the cross-turn `da_invocation_count` persisted on the
> Evidence model all belonged to `AgentOrchestrationService` and were removed with
> it. The engine's equivalent is the three-trigger, in-turn version above. Raw
> content injection for small files does not exist on this path either — a file
> below the threshold simply gets no vectorization.

See [Data Preprocessing](../data-processing/data-preprocessing-design-specification.md) Section 6.1 for related detail.

### 5.3 Context Budget (R5)

**Problem**: Multiple tool results can fill the context window with low-signal log noise, pushing out high-value information.

**Mechanism** (message elision: the budget/marker primitives `_ToolLoopBudget`, `_tool_loop_message_tokens`, `_tool_payload_tokens`, `_TOOL_LOOP_ELISION_MARKER` in `milestone_engine/text_budget.py`, applied by the tool loop on the `StructuredOutputGenerator` collaborator, `milestone_engine/generation.py`):

1. Resolve two per-call caps (#614): a soft cap on the messages — the prompt target plus `prompt_budget.tool_observation_max_tokens` — and, when `resolve_model_budget()` knows the model's context window, that window less the call's completion (its `max_tokens`, or the response reserve if larger) as a hard cap on the messages plus the `tools=` payload, so the ceiling tracks the model actually in use.
2. Before the first call, and only when the window is known, fit the head (system + base task) beside the completion and the largest `tools=` payload: when it does not fit, re-assemble the base for the receiving model at the room left, and refuse the loop (non-tool path) if even that cannot fit. With the window unknown the base is sent as assembled.
3. On every call, estimate tokens per assembled message, and for the `tools=` definitions sent on that call (the schema tool alone on the final iteration) when a window is known. If both caps hold, pass the messages through untouched.
4. Otherwise keep the head and re-add tool-call groups newest-first while they fit, dropping whole groups rather than thinning them.
5. Insert one marker in place of what was dropped: *"[Earlier tool calls and their results were elided to stay within the context budget. Re-run a search if you need those specifics.]"*

**Key**: elision affects only what the LLM sees on this call, and it never alters
the text of a result the agent does see — a tool result is either present in full
or absent with the marker accounting for it.

**The non-tool fallback keeps what the tools found (#3253).** When the loop
fails after its tools ran (a send the provider refuses, or a forced schema call
it will not make), `ToolCallingUnsupportedError.gathered` carries, in call
order, each successful result of a finding tool (`search_file`,
`deep_analysis`, `case_evidence_search`, `web_search` and the entity tools),
and what a `reclassify_evidence` call did, or that it failed, because it can
change the turn's case (#3625). Each is formatted as the loop formats it but without the loop's advisories or the
tool's advisory fields (`list_top_entities`' `note`, `search_file`'s
`truncation_note`), then redacted, then cut to
its per-result cap, so no cut splits a secret. Not carried: an empty
case-evidence search, which is no finding; a `kb_qa` answer, whose runbook
citations a fallback reply cannot confirm; `vectorize_file`'s text, which
directs the next tool call; and a search that failed. (An answer after
gathering, §5.5, carries `kb_qa`, and says which searches failed or had nothing
to search.) A reclassification is listed first, so the cut reaches it last. If
preparing them fails, the fallback runs without
them. The fallback's prompt is rebuilt for no tools
with those results in a `<tool_results>` block: one fenced leaf
headed by a sentence saying no tool is available now, each result numbered and
listed newest first, none named by its tool, since the prompt gives none
(#1939). The advisor rule that lists what may be cited, and every rule that says
where a fact comes from, name the block as a source before the user (`carried`
in `prompts/templates/`). It sits in the per-turn tail before the user's message, on the
INQUIRY, INVESTIGATING and terminal templates, and is the variable section
after hypotheses, so it never displaces the case's own state: given less room
than it needs, it keeps its newest results and is re-sealed, and given none, a
line says results were returned and none fit. Until #3253 the fallback carried
only the turn's original prompt, so a cause the searches had found could come
back as "cannot be read". The minimal prompt after a context-length rejection
carries none of them ([Knowledge Base Architecture](../knowledge-and-ai/knowledge-base-architecture.md)).

> **Changed in #982.** The previous net counted characters against a fixed 30K
> `TOOL_RESULT_BUDGET` and compressed individual results by keyword-filtering
> lines (keeping `error`, `exception`, `timeout`, `traceback` and similar). That
> lived in `AgentOrchestrationService`. The engine's version is token-based,
> model-aware, and drops at group granularity, which is why there is no longer a
> high-signal keyword list. Note the audit consequence: the old net preserved
> uncompressed content in the `AgentToolCall` record, and the `agent_tool_calls`
> table that held those records was dropped (#1001).

### 5.4 Tool-Augmented Generation (v5.0 → v6.0)

**Problem**: The LLM needs access to case evidence (search_file, deep_analysis) and knowledge base (kb_qa) to produce grounded responses. Without tool access, the LLM either hallucinates details or answers from training data instead of runbook content.

**Mechanism** (`_tool_augmented_generate()` on the `StructuredOutputGenerator` collaborator, `milestone_engine/generation.py`):

1. A turn gets tools when `investigation_tools` is registered **and** the turn has something for them to target. A turn with no searchable material takes the single-shot structured path instead — see [§5.5](#55-generation-path-selection-v61). On the loop, the LLM decides which tool to invoke based on the user's question and tool descriptions.
2. `tool_choice` varies by query context:
   - **Directed Analysis + a file a tool can read** (`_should_force_tools()`: an evidence row whose file is stored, or a stored upload that renders; #2375): `tool_choice="required"` — LLM must call a tool. The schema tool is one of them and can end the loop at any iteration, so forcing rules out a prose reply rather than guaranteeing evidence before the conclusion
   - **All other turns** (knowledge queries, triage, terminal Q&A): `tool_choice="auto"` — LLM decides whether to use tools
3. The LLM receives investigation tools plus the schema tool as function-calling tools, with a system instruction that includes Type A/B/C question routing, evidence-vs-knowledge distinction, and OBSERVATION + ANALYSIS response format. A **terminal Q&A turn** is the exception (#1964): it is offered only the registered tools in `TERMINAL_QA_TOOLS` (a subset of the registry, the read-only lookups in the table below) and gets a short read-only system message naming exactly those, with no question routing or search mandate — see [investigation-lifecycle-logic.md §1.7.2](./investigation-lifecycle-logic.md#172-terminal-mode).
4. The loop runs for up to 4 iterations. Each iteration either:
   - Executes a tool call and feeds the result back to the LLM. Only a tool the call offered is executed; a call naming any other tool (one the registry lacks, or a registered one the turn withheld) gets a tool error stating the offered set, and is counted `unknown_tool`
   - Terminates when the LLM returns a structured response via `schema_tool`
5. If the LLM returns no tool calls, its text response is captured and the next iteration forces the schema tool. On a forced iteration whose next iteration is not the final one, a reply neither cut (`MAX_TOKENS`; with no stop reason, a body that reads as cut is treated as cut and takes the schema-only iteration) nor refused (`CONTENT_FILTER`) means the forcing did not hold, whatever provider answered (#1755): the first such reply is instead nudged with every tool still offered, and a second consecutive one forces the schema tool. A blank reply is not echoed.

**Investigation Tools** (registered in `_create_investigation_tools()`):

| Tool | Purpose | Cost | Terminal Q&A |
|------|---------|------|--------------|
| `search_file` | Keyword/regex search on raw evidence files | $0 | offered |
| `deep_analysis` | LLM-interpreted analysis of evidence sections (1/turn limit) | ~$0.01 | withheld (new investigation) |
| `web_search` | Search trusted technical domains (Google CSE or Tavily provider) | $0 | withheld (outside the case record and the KB) |
| `kb_qa` | Unified KB Q&A — searches all accessible scopes (global + personal + team) | ~$0.01 | offered |
| `case_evidence_search` | Case-scoped forensic Q&A via semantic search on vectorized evidence | ~$0.01 | offered |
| `vectorize_file` | Index one evidence file into the case vector store for `case_evidence_search`; registered only beside it. The engine also runs it directly for proactive and reactive vectorization | $0 (local embedding) | withheld (writes) |

Tools are registered conditionally — only available tools appear in the LLM's function-calling schema. If no search provider API key is configured, `web_search` is omitted. If KB vector stores aren't populated, `kb_qa` is omitted. `find_entity` and `list_top_entities` (offered on terminal Q&A: they read the case's entity registry) are registered only under `FAULTMAVEN_ENTITY_REGISTRY`, and `reclassify_evidence` (withheld on terminal Q&A: it writes) only under `FAULTMAVEN_RECLASSIFY_ENABLED`. On a terminal turn the offered tools are a subset of the registered ones, and reactive vectorization is skipped.

**DA System Instruction (Type A/B/C question routing)**: The system instruction injected for DA turns includes:

- **TYPE A — Case question**: Questions about THIS case's evidence (IPs, errors, timestamps, patterns). Agent MUST search evidence (`search_file`, `deep_analysis`) before responding. The structural indexes are summaries — they lack specific values needed for grounded analysis.
- **TYPE B — Knowledge question**: General technical questions not answerable from case evidence. Agent answers from own knowledge, optionally using `web_search` or `kb_qa` for supplementary detail. Connect to case context when relevant.
- **TYPE C — Hybrid**: Questions bridging case data and external knowledge (e.g., "Is our Redis config following best practices?"). Agent searches evidence first, then applies knowledge/KB context for the reference baseline.
- **Default**: When uncertain, treat as Type A — evidence search is always safe. Only skip evidence search when the question clearly cannot be answered from log files, configs, or other submitted data.

**Tool priority guidance** in the DA system instruction:

1. Start with case evidence (`search_file`, `deep_analysis`) — ground analysis in THIS case's data first
2. Check knowledge base (`kb_qa`) for documented solutions when evidence alone doesn't explain the issue
3. Use `web_search` as a last resort when evidence and KB have no answers

**Additional DA system instruction elements:**

- **File-backed flag**: Items in `<evidence_collected>` are tagged with `file_backed="true"` when the case holds the raw file behind them: a stored file, `UploadedFile.has_stored_content` (#2375). An evidence item qualifies when its `source_file_id` resolves to an `UploadedFile` row on the case with stored content; an `<uploaded_file>` entry (rendered in the main context only when its `structural_index` passes `structural_index_is_searchable()`, `context_builder/budget.py`) when its file is stored, and so does the fallback prompt's current-turn upload stub, which renders whatever the index length. The engine's forced-tool gate (`_has_readable_material`) and the attachment reroute apply both tests to an upload, and the gate counts an evidence row only when its file is stored (#708, #2375). Evidence with no source file (the engine's own M6 row) is never file-backed. The flag is provenance, not a capability: it renders whatever tools the turn is given (#1969). When `search_file` is given, the instruction tells the LLM to only call it on items with this flag, by the `id` of an `<evidence>` block or the `file_id` of an `<uploaded_file>` block — other items have no stored file to search.
- **Entity-first search**: Extract specific entities (IPs, usernames, timestamps, error codes) from the user's question and search for those exact terms
- **Keyword-first search mode**: Use `search_type: "keyword"` by default; fall back to regex only for pattern matching
- **PII token warnings**: Explicit instruction that PII tokens (IPs, hostnames, usernames) in uploaded evidence are NOT real PII and must not be redacted from tool calls
- **RESPONSE FORMAT**: OBSERVATION section must cite filename and line numbers from search results (e.g., "In data_6-1.log, line 42: ..."). ANALYSIS section explains significance with causal language.

**Evidence Resolution** (3 paths, tried in order): The `search_file` tool resolves evidence content through:

1. **In-memory case**: Check `ToolContext.in_memory_case` for evidence not yet persisted to DB (fixes race condition on first-turn uploads)
2. **Standalone table**: Query `evidence_artifacts` table by evidence ID → read raw content from `content_ref`
3. **Case-embedded (DB)**: Load case via `case_repo.get()` → find matching `Evidence` object → read content from `content_ref`

The `Evidence.original_filename` field (set during `_preprocess_attachment()`) provides the display filename in search results instead of the opaque evidence ID.

**Tool result formatting**: `search_file` results append citation guidance ("In filename, line 42: ..."). `kb_qa` results are wrapped with relay instruction and source citation guidance.

**Stage-aware context**: `_build_tool_context()` injects the current investigation stage and the in-memory `case` object into `ToolContext`, enabling stage-appropriate query enrichment and in-memory evidence access.

**Evidence vs Knowledge rule** in the DA system instruction:

Evidence is user-submitted case data (logs, metrics, configs) — only user-submitted data goes in `evidence_to_add`. Knowledge from `kb_qa`, `web_search`, or LLM training data informs analysis but is NEVER recorded as evidence.

**Key characteristics:**

- Zero additional LLM calls for mechanical tools (search_file, web_search are $0)
- KB synthesis costs ~$0.01 per call (vector search + LLM synthesis, max_tokens=2000)
- `tool_choice="auto"` for non-DA turns adds zero overhead when LLM doesn't need tools
- Falls back gracefully to single-shot on loop exhaustion or provider incompatibility
- `kb_qa` results are formatted with relay instructions and source citation guidance; the sections the answer cited also enter the turn's `sources` (`trigger` `kb_qa`) when the reply came from the tool loop that ran it (`kb_tool_citations.py`, `knowledge-base-architecture.md` §"Searches run for the turn itself")

See [Data Preprocessing Design §5.0](../data-processing/data-preprocessing-design-specification.md) for the scenario-driven processing model that determines when DA mode is selected.

### 5.5 Generation-Path Selection (v6.1)

**Problem**: on the `gpt-5.x` family the API rejects function tools alongside any reasoning effort, so the provider pins `reasoning_effort: "none"` on every tool-bearing call (see [adding-llm-providers.md](../../guides/adding-llm-providers.md)). A turn whose case holds no evidence rows and no stored, indexed upload has nothing for `search_file` or `deep_analysis` to target, so it paid that pin for tools it could not use. Those turns are also the inference-dense ones: with no tool to gather from, the whole causal step has to happen in one pass over the conversation.

**Mechanism** (`_route_toolless_turn_single_shot()` in `milestone_engine/stage_gates.py`): a turn takes the single-shot structured path rather than the tool loop when all three hold.

| condition | why |
|---|---|
| tools are not forced (`_should_force_tools()` is False) | a Directed-Analysis turn must search before concluding; where tools switch reasoning off, its answer is a call of its own ("Gather, then answer" below), so it gives up neither |
| the case has no searchable material (`_has_searchable_material()` is False) | no evidence row, and no upload with a stored file and a searchable structural index (#2375) — the loop would offer tools with nothing to target |
| the turn is not `knowledge_query` | `kb_qa` and `web_search` exist only inside the loop, and a knowledge question needs them; a question about the knowledge base that reports nothing about the case is one (§5.6) |

On that path the call declares `ReasoningIntent.INFERENCE` with `min_output_tokens=TOOLLESS_INFERENCE_OUTPUT_FLOOR` (2048). The intent is what lifts the structured-call effort from the `"low"` shape default to `"medium"`; the floor is mandatory alongside `INFERENCE` (#1117) because the intent lifts provider starvation guards and reasoning bills against the same budget as the visible answer. The prompt for this route is built with `given_tools=NO_TOOLS` (#1939), so it names no tool and no evidence extract is replaced by an index stub that no `search_file` will recover.

The route is decided from case state, not configuration. It stops firing for a case as soon as the case holds anything searchable, which is normally the first stored upload.

**What the route gives up is the searches the model would choose itself.** Every knowledge-base use the prompts ask for has a tool-less wording that reads `<knowledge_context>`: on INQUIRY its knowledge-base check and `inquiry_knowledge_help`; on INVESTIGATING the symptom search at the start of hypothesis work, the diagnostic approaches for a hypothesis and the known workarounds before mitigation (`diagnosis.py` `_kb_first`, `_kb_none`, `_search_strategy`; `treatment.py` `_mitigation_runbook_step`); and `knowledge_query_instructions`. That block carries the push: on INQUIRY, once a problem statement is proposed, that statement searched before each prompt (`KbPrefetcher.prefetch_symptom`, contracts 14.26.0 and 14.26.1), on INVESTIGATING what was fetched at the transition, at a re-confirmed statement revision and at the root-cause edge. What is absent is `kb_qa` and `web_search` called with a query the model picks. A case reaches this route only with no upload, and a paste is stored as one, so a case that stays here is one whose user typed everything.

Measured on the local stack's logs (2026-11-11 to 11-14; 159 tool-loop generations, every case with uploads, so none of them single-shot turns): the model called `kb_qa` 113 times, 41 of them after the loop's first iteration (most narrowing the symptom's causes or next step; about a quarter about something else, such as "how to interpret chronyc tracking vs ntpq -p", or asking `kb_qa` about the case's own pasted logs), and `web_search` never, although it was registered and the loop's tool guidance lists it as a last resort (`tool_messages.py`). Each of the 88 INVESTIGATING `kb_qa` queries was replayed offline through the hybrid path over the shipped pack (k = 5) and compared with the runbook sections that turn's prompt carried (13 cases, two scenarios). Of the 307 hits outside the pushed sections, 129 were further sections of a pushed runbook, 147 were off the topic and 31 were on-topic runbooks the push lacked. Those 31 matter: on the clock-skew scenario the push carried the decisive section (the TLS runbook's "Cause E: System clock skew") on 26 of 37 queries, and on 10 of the other 11 the model's `kb_qa` query found it.

| Candidate for this route | Measured | Status |
|---|---|---|
| A deterministic search per turn with the leading hypothesis's statement, rendered with the push | offline, on the 70 queries whose hypothesis predates the turn (approximated from final likelihoods): a section the push lacked, on topic, for 29–53%, and an off-topic runbook for 13–70% (raw cosine floor 0.65 down to 0.5); off-topic hits score up to 0.73, on-topic new ones around 0.6, so no floor separates them. On the clock-skew scenario the push lacked the decisive section on 9 of 31 queries and this search found it on all 9, but on each the hypothesis already named clock skew. Live (2026-11-14, Azure `gpt-5.4-mini`, single-shot call, 20 per arm, the section rendered first): on two such turns, replies with and without it did not differ — every reply named time sync, none cited the runbook or used its commands (28 and 25 replies) | not built: on the turns where it found something, the model already held the cause it describes |
| The same search with the user's message | on 86 queries: an on-topic section for 2–24%, off-topic for 0–92%, and almost nothing (2–6%) at the floors where its noise fell to about 1% | not built: a user message on INVESTIGATING is mostly an answer, not a topic |
| Gather-then-reason for `web_search`: a first call that emits one query or declines, then this route's call with the results | not run | not built: the model never chose `web_search` when the loop offered it |

Open: whether a deeper push changes single-shot replies. The push takes at most two sections of one runbook when other runbooks can fill its five entries (`KB_CONTEXT_MAX_PER_RUNBOOK`), so a matched runbook's diagnostic steps reach the prompt only when they rank there. The push also admits off-topic sections at its 0.5 floor (on the clock-skew scenario, a Terraform provider-authentication cause on 28 of 37 queries), on this route and on INQUIRY's. The live replay's harm check, whether a clock-skew section misleads a TLS-expiry turn, could not be read: the call starved on 34 of 40 attempts there (#2802).

**Why the effort matters here** (`case_bf484a484a77` turn 9 replayed through the engine, 20 reps per arm): a `causal_evidence` row linked to a hypothesis persisted in 8/20 runs at `"none"`, 19/20 at `"low"`, 17/20 at `"medium"`. Reasoning does not change whether the model *notices* the decisive datum — the prose named it in every run at every effort — it changes whether the model finishes the state emission that records and links it. The visible answer did not shrink at any effort (1,208–2,121 tokens) and no body approached the 8,000-token cap (worst observed 3,636), so the floor guards a misconfiguration rather than an observed squeeze. That held for the model it was measured on, not for every model.

**When reasoning starves the answer** (#2802, replayed 2026-11-14 on Azure, three stored INVESTIGATING turns, 20 per arm, rate-limited attempts re-run):

| Model, effort | Starved | Hypothesis-linked evidence row, on the two turns that add evidence | Median time |
|---|---|---|---|
| gpt-5.4-mini, `"medium"` | 38 of 97 attempts, 34 of 40 on one turn | (too few replies) | — |
| gpt-6-luna-1, `"medium"` | 7 of 60, 6 of 20 on one turn; each 52-63 s | 29 of 33 replies | 22-49 s |
| gpt-6-luna-1, `"low"` | 0 of 48 | 20 of 33 replies (3 of 16 on the turn that asks for the root cause and what rules out the alternatives) | 11-19 s |

`"low"` alone would trade starvation for the evidence links this route exists to protect, and a bigger cap does not fit the turn budget (a doubled 16,000-token attempt takes about the whole 120 s at ~140 output tokens/s). So the call keeps `INFERENCE`, and a starved one is re-issued once per engine call without the intent, at the provider's structured default (`"low"` effort on the OpenAI reasoning families, the capped thinking level on Gemini 3.x), outside the cache, when the turn budget affords a fraction of the starved attempt's own duration (`STARVED_INFERENCE_RETRY_COST_FRACTION`, `generation.py`). "Starved" is one signal from three sources while the intent is on: the router's floor check (`LLMOutputFloorError`), a provider that reports the cut itself (Gemini), and a body returned cut at the cap; none of them doubles the cap. Outcomes are counted on `faultmaven_inference_starved_total`. Before, a starved call failed the turn on the router path (the error is non-retryable) and doubled the cap with the intent kept on Gemini.

#### Gather, then answer (#3625)

**Statement**: where sending tools switches the model's reasoning off, the tool loop gathers and does not conclude. A call without tools, which reasons, writes the turn's answer and is the only one that updates the case.

**Problem**: a turn with something to search runs the tool loop, and the loop's answer was itself a tool call. On the families pinned to `reasoning_effort: "none"` beside tools, every such turn concluded without reasoning. On the reported case (`gpt-6-luna-1`, the cause already identified) the replies kept asking for output they had been shown instead of proposing the fix. Replayed with the same prompt and no tools, three of its turns gave the fix in 21 of 21 runs at `"low"` effort and 3 of 21 at `"none"`. Showing older pastes in full, or removing the engine's own mistaken notes, did not change it.

**Mechanism** (`_answers_after_gathering()`, `GatheringStep` and `_answer_prompt()` in `milestone_engine/generation.py`):

1. The provider declares it: `tools_disable_reasoning(model)`, False by default, True on `OpenAIProvider` for the families it pins. The engine asks the loop's receiver once per turn and names no model. Everywhere else the loop answers as before, with the same requests.
2. The loop runs as in §5.4, with the schema tool replaced by `finish_gathering`, which takes no arguments. It ends when the model calls it, replies in text, or reaches the point where the loop would force the answer. No reply is read as an answer.
3. The answer is the single-shot structured call, on the loop's model, with the prompt the non-tool fallback uses: built for no tools, with the tools' results in `<tool_results>` (§5.3). What it shows of the case's files is what the budget leaves room for ([Prompt Token Budget §2.1](./prompt-token-budget-allocation.md#21-composition-rules)). Beyond the fallback's set it carries `kb_qa` answers, whose runbooks are cited when the answer's prompt held them, and one line for each search that failed or had nothing to search, because the answer cannot search again. The results keep the loop's own allowance (`PROMPT_TOOL_OBSERVATION_MAX_TOKENS`) beside the prompt's target, and the prompt's size and the request's shape are those of the loop's receiver, not the chat provider's.
4. On an INVESTIGATING case that prompt also asks, just before the answering rule, for a record of each new file the user sent, healthy results included (`SAVE_BEFORE_ANSWERING`), because a later turn may not show the file again. Without it this call recorded next to nothing on a turn whose data showed no fault. A `knowledge_query` or `agent_meta` turn is not asked, nor is the minimal fallback prompt.
5. It declares no reasoning intent, so it runs at the structured default (`"low"`). The single-shot route above keeps `INFERENCE`: its measurements are its own.
6. `ANSWER_SECONDS` of the turn is held back from gathering (at most half of what is left), so a slow search cannot spend the answer's time. Each answer call may also take that long where the provider's timeout is shorter, unless `LLM_PROVIDER_TIMEOUT_OVERRIDES` names the provider. An attempt cut short by that hold is not a failure on the router's circuit breaker, which would refuse the answer; a cut at the provider's own timeout or at the turn's end still is. If gathering fails, the answer is asked from what was gathered. If the answer fails, `with_retry` asks again while the turn affords it, and then the turn fails with a 503 and commits nothing ([error handling §2.3](./error-handling-and-recovery.md)).

`reclassify_evidence` is the one tool that changes the case while gathering. It changes the turn's in-memory case only, which the turn's single commit saves, so a failed turn discards it.

A terminal case's Q&A is not split: it concludes nothing, and it was not measured.

`faultmaven_answer_after_gathering_total{outcome}` counts whether each answer reasoned (`reasoned`, `unreasoned`, `unreported`), because a model can accept an effort and skip it.

**Measured** (2026-12-30, Azure `gpt-6-luna-1`, stored turns replayed through the engine; 8 turns of 3 cases, which are 2 incidents):

| | Loop answers | Gather, then answer |
|---|---|---|
| Fix recorded, cause already known | 6 of 40 | 29 of 32 |
| Turns that recorded it in at least half the runs | 3 of 8 | 8 of 8 |
| Fix recorded before the cause was known | 0 of 8 | 0 of 8 |
| Replies calling supplied output missing, one case, read blind | 22 of 24 | 2 of 16, 3 more borderline |
| Model time per turn | 8–16 s | 10–16 s |
| Model cost per turn | $0.002 | $0.006 |

The table is the prototype's: one of its incidents is #3625's, from a live test cluster, and the other is an authored scenario. The final code, with `SAVE_BEFORE_ANSWERING`, was replayed on 15 turns of four live-cluster cases with one reported fault, three runs each (2026-12-31). "Before" is the loop answering; the middle column is the split without that instruction:

| Runs that recorded at least one | Before | Split, no instruction | Final |
|---|---|---|---|
| Fix, #3625's four stalled turns | 1 of 12 | 12 of 12 | 12 of 12 |
| Evidence, 6 early turns whose paste shows a failure | 17 of 18 | 18 of 18 | 18 of 18 |
| Evidence, 5 other early turns | 4 of 15 | 0 of 15 | 6 of 15 |
| Journal finding, those 5 turns | 8 of 15 | 1 of 15 | 14 of 15 |
| Working conclusion, those 5 turns | 15 of 15 | 1 of 15 | 15 of 15 |

The two answer-step columns reuse one set of search results per turn, so they measure the answer, not the search. An earlier run of the same instruction recorded evidence in 8 of 15 on the third row: read it as 6 to 8. What the instruction adds is not all new: in that run 3 of 29 rows repeated known data or supported no claim. It also lengthens the answer: about 300 to 450 output tokens and 3 to 6 s at the median. It does not lower how often a reply asks again for a file it was sent before the cause is known; that needs the prompt to show what was sent ([Prompt Token Budget §2.1](./prompt-token-budget-allocation.md#21-composition-rules)).

**Considered**: OpenAI's Responses endpoint accepts tools with reasoning. At `"low"` the model still mostly skipped it when its answer was a function call (6 of 15 gave the fix); at `"medium"` it did not (9 of 9), at a median of 69 s and up to 99 s of a 120 s turn.

**Degradation parity**: this path validates through `_validate_with_degradation()`, the same ladder the tool path uses. Before that was true, one rejected list entry — for example a `suggested_follow_ups` item carrying `evidence_need_id` under a non-`EVIDENCE` `action_type` — failed the entire turn here while the tool path pruned the entry and continued.


### 5.6 User Questions About the Knowledge Base

**Problem**: knowledge reached a turn two ways, both serving the investigation: the push (`kb_prefetch`, runbooks fetched at case transitions) and the pull (`kb_qa`, a lookup the model elects). Both rightly stay silent about a miss — a runbook that is not there is not worth mentioning while solving a problem. Nothing served a user who asks *about* the knowledge base ("is there a runbook for X?", "what does our runbook on Y say?"). Such a question was classified as diagnostic work, so on a case with no files it took the single-shot route and nothing searched at all; where `kb_qa` did run, the "don't mention the search" rules turned a "no" into a generic procedure that read as if a runbook existed.

**Statement**: when the user asks about the knowledge base itself, the knowledge base is searched before the reply is generated, and the reply reports what the search found — a miss included — before anything else. The "don't mention the search" rules keep governing every other turn: troubleshooting lookups and ordinary how-to questions.

**Mechanism**:

| Step | Where | What |
|---|---|---|
| Recognise | `query_classifier.detect_kb_question` | A flag on the classification (`kb_question`) beside the processing mode. Precision-first: every pattern names the knowledge base ("runbook" or "knowledge base"; a bare "KB" is kilobytes; "playbook" only with a topic complement, since bare it is as often an Ansible playbook). Asking to write, convert, edit or follow a runbook is not a question about what the store holds, and the action must govern the noun inside one clause and one sentence ("We run postgres 15. Is there a runbook for replication lag?" is a question). Nor is a runbook already in the conversation — a determiner-opened noun with its step, output or error, "the runbook you just showed me", "the runbook above" — nor a noun that a second noun phrase has taken as its subject ("is there a reason the runbook restarts the broker first?"). A question about FaultMaven (`agent_meta`) is never one. A miss falls back to the message's ordinary handling. Detection, like the rest of the classifier, reads a bounded window of the message (`classification_window`, #2798) with bounded quantifiers: it runs synchronously on every turn. |
| Topic | `query_classifier._kb_question_topic` | The topic the question names, cut at its clause (a full stop, a semicolon, ", and …", never a colon, so an error message stays whole) and stripped of determiners. The question's own frame (auxiliaries, request verbs) is stripped only from a message that is nothing but a noun phrase, so a topic may start with "open" or "list". A runbook's name before the noun stays beside the subject a reading verb asks about ("what does the nginx 502 runbook say about upstream timeouts?" searches "nginx 502 upstream timeouts"). A question that names none ("…, is there a runbook for this?") takes the rest of its paragraph (`from_context`), unless that is over 300 characters: a pasted log is evidence, not a description, and the engine then searches with the problem statement. |
| Mode | `query_classifier.classify_query` | A question that reports nothing about the case — no anchor outside its topic (a timestamp, status code, IP, "we're seeing", "the logs"), and a topic it named rather than took from the rest of the message — is `knowledge_query`, not `directed_analysis`. Per §5.5 that keeps it on the tool loop with tools offered but not forced: answering it needs no evidence search. A message that also reports a symptom keeps its diagnostic mode. |
| Route | `out_of_band.needs_llm_triage` | A flagged message never goes to the off-topic classifier: it is about the user's own engineering material. |
| Record | `investigation_service._kb_question_intent` | The service writes the question into `intent_data` on every path into the engine — the conversation route and each typed intent's handler — `None` included, so the engine never classifies a message again. Only a direct engine call carries no key; the engine then classifies the message, which reads only the classifier's bounded window. |
| Look up | `milestone_engine/kb_question_lookup.look_up_kb_question` | Run by the engine once per turn before the prompt is built — on the tool loop, the single shot and terminal Q&A (only when answering, not on a card action) alike, since it needs no tool. Searches with the topic; with none, the case's problem statement (in INQUIRY, the proposed one); with neither, nothing. `query_source` records which: `question` (a topic the user named), `message` (the rest of the message) or `problem_statement`. Scope is the driver's (`case_retrieval_scope`, ADR-020 D9) with `raise_on_failure`, so a failed team lookup cannot narrow the search into a false "not found". A case with no usable enterprise (`usable_tenant_id`) is decided before the scope is built: every arm of the scope carries the enterprise (#1775), so nothing is searched and the lookup reports `not_searchable`. A knowledge service with no vector store refuses with `KNOWLEDGE_STORE_UNAVAILABLE` rather than answering empty: the lookup reports it as `unavailable`, while the push reads it as "no runbooks" and clears stale context. Not governed by `KB_PREFETCH_ENABLED`, which switches the push only. |
| Render | `kb_question.render_kb_lookup_block` | A `KNOWLEDGE BASE LOOKUP` section in the per-turn tail of the INQUIRY, INVESTIGATING and terminal templates (below `CACHE_BOUNDARY` on INVESTIGATING, #613), reserved in the prompt budget and fenced with the other caller-controlled blocks (runbook text is user text). It takes precedence over the three "don't mention the search" rules (`inquiry_knowledge_help`, INQUIRY's KNOWLEDGE BASE CHECK step, `knowledge_query_instructions`), which name it as their exception, and tells the model to disregard it when the message only mentions a runbook in passing — the recogniser's residual false positives. The minimal fallback prompt, which replaces the whole prompt when it cannot fit (`_assemble_allocated`) and on the runtime context-overflow retry (#662), carries a few-line verdict instead (`kb_lookup_verdict`): found by fenced title, nothing, could not search, or cannot search for this case. |
| Cite | `turn_bookkeeping._record_turn_kb_sources` | The lookup's runbooks enter the turn's `sources` with `metadata.trigger = "question"`, always `new_this_turn`. A section both the push and the lookup carry is cited once, as the lookup's (`kb_question.section_key`: document and the opening of the text, so a snippet matches the content it was cut from). `new_this_turn` on a pushed entry compares against every entry of the most recent row whose prompt carried pushed context — a pushed entry, or a lookup or `kb_qa` entry that took a pushed section over (`metadata.also_pushed`, `kb_question.take_over_pushed`) — so a question turn neither makes standing context read as new nor hides a section it showed. Terminal turns return only the lookup's: that template carries no push. INQUIRY turns carry the push too once a problem statement is proposed, from the search of it run before their prompt (`KbPrefetcher.prefetch_symptom`, contracts 14.26.0 and 14.26.1). What a `kb_qa` call answered from is cited beside them (`trigger` `kb_qa`, `knowledge-base-architecture.md` §"Searches run for the turn itself"); a section both found stays the lookup's. |

**What the lookup can establish** (`KbLookupStatus`):

| Status | When | The reply |
|---|---|---|
| `candidates` | hits at or above the candidate floor (0.45) | names a runbook only if its title or excerpt is about the topic, answers from the excerpt and points to the Dashboard for the full runbook; if none is but a further title plainly is, names that one as the likely match; if none is about it, says none was found and names the closest |
| `nothing` | the search ran; nothing reached the floor | for a topic the user named, says first that no runbook was found in the knowledge base they can access; for a description (`message`, `problem_statement`), says no runbook matched it and offers to look again for a named topic |
| `unavailable` | no knowledge service, no store, or the scope or search failed | says the knowledge base could not be checked — never that no runbook exists |
| `not_searchable` | the case has no usable enterprise (#1775); nothing is searched | says it cannot check the knowledge base for this case — never that no runbook exists, and never to try again later |
| `no_topic` | no topic, and no problem statement to search with | asks which topic or runbook is meant |
| `listing` | "what runbooks do you have?" with no topic | says chat cannot list the knowledge base, points to its Dashboard page, never lists titles |

On `candidates` and `nothing`, a runbook that a knowledge-base search the model runs itself that turn does find may be reported instead. General guidance, where the reply gives any, is offered only on an engineering or operations topic and is labelled as not from their knowledge base.

**Why the score does not decide "found"** (recorded 2026-11-14 through the real hybrid path, `KnowledgeVectorStore.hybrid_search`, over the shipped pack, searched as the lookup searches: `tests/eval/kb_retrieval/question-lookups.json`, replayed through the lookup by `test_kb_question_floor_recording.py`): for 16 bare topics the pack covers, the covering runbook's best chunk scored 0.585–0.724 raw cosine; for 6 it does not cover, the closest chunk scored 0.493–0.541 — every one above the push's 0.5 floor ("SAP HANA backup failures" → a PostgreSQL runbook at 0.541). A floor alone would assert runbooks that do not exist, so the floor (0.45, under which nothing was on topic) only decides what is shown, and the reply judges relevance from titles and excerpts. On the shipped pack that judgement is what answers an off-topic question: all six came back as `candidates`, and `nothing` speaks only for a knowledge base with nothing near the topic. One covered topic ("disk full on a linux server") ranked its runbook sixth, below three unrelated sections — the domain skew of fm#1272 — and is reached through the further titles. The floor is a raw cosine calibrated on bare topics, which is why a description that misses is reported more softly. Searching the extracted topic rather than the whole question matters as much: framed as "Is there a runbook for X?", the same 16 topics lost two rank-1 hits and fell as low as 0.405, because "there" and "runbook" join the query's terms.

**Not covered**: fetching one runbook in full by title (the reply answers from up to three section excerpts and points to the Dashboard); listing the knowledge base in chat; and a recogniser measurement on stored real user messages, which the patterns have not yet had (a follow-up: only constructed probes stand behind its precision).

## 6. Terminal Observability

When a case reaches a terminal state (RESOLVED or CLOSED), today's emission surface is:

- **Invariant-scoped Prometheus counters** in `faultmaven/core/investigation/lifecycle_metrics.py`. These measure outcomes, follow the bounded-label discipline (no case_id, user_id, or other unbounded identifiers), and are no-ops unless `ENABLE_METRICS=true` and `prometheus_client` is installed (see `shims/metrics.py`). The terminal-relevant counters include `faultmaven_resolution_cause_leg_total{provider, leg}`, incremented at the top of `terminal_transitions.finalize_resolution_truth_surface` — the INV-41 backstop-reliance gate (see [Investigation Invariants](./investigation-invariants.md)) — and `faultmaven_terminal_summary_total{summary_type, outcome}`, below.
- **Standard log lines** from `terminal_transitions.py` recording each transition (e.g. `transitioned to RESOLVED (terminal state)`).
- **Funnel gauges** in `faultmaven/infrastructure/observability/funnel_metrics.py`, projected from the `cases` table on an interval: `faultmaven_cases{state, closure_reason}`, `faultmaven_case_resolution_turns_quantile_7d{to_state, quantile}` and `faultmaven_case_duration_seconds_quantile_7d{to_state, quantile}` (wall-clock `closed_at - created_at`; both over cases closed in the trailing 7 days).
- **`faultmaven_terminal_summary_total{summary_type, outcome}`**, an event counter in `lifecycle_metrics.py`, incremented once per automatic terminal-summary attempt (`generated|empty|failed|skipped`). A failure writes no `reports` row, so it cannot be projected from durable state.

The rest of the case-analytics suite designed in an earlier revision of this section (per-transition terminal counters, turn-count and evidence-count histograms, an active-cases gauge, a `case.terminal` structured log event) was ruled out of scope on 2026-09-30 and is not built. The funnel gauges above answer active cases, resolution by closure reason, effort (turns) and wall-clock duration; the evidence-count correlation was ruled out.
