# Agent Module

**Type**: Domain Service — business logic only, owns no database tables.

---

## Overview

The Agent module supplies the investigation turn workflow and the tool set the
milestone engine calls during an investigation. It is a leaf: nothing imports
it, and it owns no persistence of its own — anything it stores goes through the
Case module's contracts.

It exposes **no HTTP routes**. Investigation turns arrive through the Case
module's turn endpoint and are driven by `core/investigation/milestone_engine/`.
The agent-execution endpoints (`POST /cases/{id}/sessions/{sid}/execute`, with
its SSE streaming variant) were removed along with the `AgentOrchestrationService`
they drove; the milestone engine had already taken over that work, and nothing
called them.

---

## Module Structure

```
faultmaven/modules/agent/
├── api/
│   └── __init__.py             # No routes — see Overview
├── domain/
│   ├── models/
│   │   └── agentic.py          # Agentic framework models, QueryIntent, SuggestedAction
│   └── services/
│       ├── investigation_service/    # Turn lifecycle around the MilestoneEngine
│       │   ├── service.py            # InvestigationService, _IntentDispatchKind
│       │   ├── attachments.py        # Binary detection, _preprocess_attachment
│       │   ├── clarification.py      # Classification-clarification cards
│       │   ├── reclassification.py   # The reclassification seam, _handle_file_reclassification
│       │   ├── turn_bookkeeping.py   # SERVICE-dispatched turn-record backstop
│       │   └── intent_gates.py       # INV-26 guard for resolver-minted intents
│       └── query_classifier.py       # Deterministic processing-mode classifier
├── jobs/
│   └── storage_cleanup.py      # TTL-based orphan-file sweep
├── tools/
│   ├── base.py                 # AgentTool base class, ToolContext, Tool, AgentToolRegistry
│   ├── list_top_entities_tool.py
│   ├── find_entity_tool.py
│   ├── reclassify_evidence_tool.py
│   ├── vectorize_file_tool.py
│   ├── case_evidence_qa.py     # Case-scoped evidence Q&A
│   ├── kb_tool_adapter.py      # kb_qa, and the case_evidence_search adapter
│   ├── kb_sections.py          # Runbook sections as the model reads them
│   ├── document_qa_tool.py     # Answers written from a store (strategy pattern)
│   ├── search_file_tool.py     # Tier 2 mechanical search (keyword/regex/extractor)
│   ├── deep_analysis_tool.py   # Tier 3 deep LLM analysis
│   ├── web_search.py           # Web search tool
│   ├── kb_config.py            # Abstract KBConfig strategy interface
│   └── kb_configs/             # Knowledge base configurations
│       └── case_evidence_config.py
└── exceptions.py
```

There is no `infrastructure/`: as a Domain Service the module owns no tables, so
it has no repositories. There is no execution audit data either: the
`agent_executions` / `agent_tool_calls` tables, with their ORM models and
`ICaseRepository` methods, were dropped (#1001). Investigation activity is
recorded by the Case module, in `case_messages` and `case_actions`.

---

## Services

### InvestigationService

Wraps the `MilestoneEngine` with the turn lifecycle around it: access control,
case retrieval and persistence, turn creation and processing, progress
reporting, and session integration.

### QueryClassifier

Classifies a user message into a processing mode — `TRIAGE`,
`DIRECTED_ANALYSIS`, `KNOWLEDGE_QUERY`, or `AGENT_META` (a question about
FaultMaven itself, #1328) — from entity-detection heuristics.
Deterministic and LLM-free, so it is cheap enough to run on every turn.

---

## Tools

Tools are constructed explicitly via DI during container initialization; there
is no self-registering tool registry. The model is given the tools that
`_create_investigation_tools` (`container/providers/services.py`) registers;
`FindEntityTool`, `ListTopEntitiesTool` and `ReclassifyEvidenceTool` are built,
and so given, only under their feature flags.

**Evidence tools** (work on the case's evidence rows and uploaded files):

- `ListTopEntitiesTool` — most-referenced entities across the case
- `FindEntityTool` — locate a named entity in case evidence
- `ReclassifyEvidenceTool` — correct an evidence classification
- `VectorizeFileTool` — vectorize a file into the case vector store
- `AnswerFromCaseEvidence` (via `CaseEvidenceQAAdapter`, tool name
  `case_evidence_search`) — Q&A over case evidence
- `SearchFileTool` — Tier 2 mechanical search (keyword/regex/extractor), with
  two-pass keyword matching and zero-result vocabulary recovery
- `DeepAnalysisTool` — Tier 3 deep LLM analysis. `DEEP_ANALYSIS_BACKEND` is
  `local` (the one implementation, through the LLM router) or `disabled`
  (the tool is not built)

**Knowledge tools**:

- `KBToolAdapter` (tool name `kb_qa`) — returns the runbook sections that match,
  searching every accessible scope (global + personal + team) in one query
- `DocumentQATool` — writes an answer from a store's documents (strategy
  pattern with `KBConfig`); the base of `case_evidence_search`'s answerer

**Web tools**:

- `WebSearchTool` — web search capability

---

## Dependencies

### What the Agent module imports

| Module/Layer | Usage |
|--------------|-------|
| `core/investigation/` | Milestone engine, hypothesis manager, intent resolver |
| `infrastructure/llm/` | LLM provider abstractions and routing |
| `modules/case/contracts` | `Case`, `ICaseRepository`, and the case types a turn reads and writes (e.g. `CaseState`, `TurnReceipt`, `ChatDataOffer`, the message-row helpers) |
| `modules/evidence/` | `FileStorageService`, which the orphan-file sweep (`jobs/storage_cleanup.py`) builds |
| `modules/knowledge/contracts` | `describe_troubleshooting_domains` / `describe_troubleshooting_scope`, for the orientation and out-of-band prompts |

### What imports the Agent module

**Nothing.** Agent is a leaf module: it sits at the top of the dependency graph
and consumes services from the modules below it. If the Case module ever needs
agent status, that goes through domain events rather than a direct import.

---

## Architectural Decisions

### `core/investigation/` stays shared infrastructure

The milestone engine and hypothesis manager are not agent-module internals —
they are the investigation core, and they stay in `core/investigation/`. Agent
services import from there.

```python
from faultmaven.core.investigation.milestone_engine import MilestoneEngine
```

### LLM infrastructure stays shared

LLM providers and routing live in `infrastructure/llm/`, not here. Report needs
them for summaries and Knowledge needs them for embeddings, so they belong below
every module that calls them rather than inside one.

### All tools live in this module

Tools stay in `modules/agent/tools/` rather than being distributed to the
modules whose data they read. One location means one place to look and one
construction path. The tools import neither the Evidence nor the Knowledge
module: `container/providers/tools.py` passes in what they read (file storage,
the case repository, the KB and case vector stores, the deep-analysis service).

---

## Usage

```python
# Tools
from faultmaven.modules.agent.tools.base import AgentTool, Tool, ToolContext
```

The module does not eagerly import its submodules — import them directly, as
above, rather than expecting attributes on the package.

---

## Testing

**Unit tests** — tool behaviour per tool class, model validation, and the
query classifier's mode boundaries.

**Integration tests** — tool invocation against real Evidence and Knowledge
services, and turn processing through `InvestigationService`.
