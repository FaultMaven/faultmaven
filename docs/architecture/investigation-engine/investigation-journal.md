# Investigation Journal

A structured, append-only log of key decisions and findings that gives the FaultMaven agent durable long-term memory across an entire investigation. The journal ensures the agent stays sharp in long investigations by preserving distilled insights that would otherwise be lost when conversation history is evicted from context.

**Related Documents**:

- [Progress Transparency](./progress-transparency.md) — Progress monitoring and milestone dependencies
- [Agent Behavioral Rules](./agent-behavioral-rules.md) — Rules governing agent behavior (esp. Rule 2: Evidence-Grounded)
- [Investigation Data Models](./investigation-data-models.md) — Case domain model and turn tracking

---

## The Problem

The FaultMaven agent has persistent memory — the Case object stores all evidence, hypotheses, turn history, working conclusions, and milestones. This is why users can continue an investigation across sessions. However, the LLM that powers the agent is stateless. Every turn, it receives a fresh prompt assembled by the context builder from the agent's persistent state.

The context builder can only fit a fraction of the agent's memory into each LLM prompt. As investigations grow long, the compression becomes lossy — important details that exist in the agent's state don't make it into the prompt the LLM sees:

| What's lost | When | Why it matters |
|---|---|---|
| Specific details from early evidence | After Tier A eviction (~3 turns) | Agent can't cite specific error codes, timestamps, or patterns from early data |
| Conversation nuance | After turn 15 (state summary mode) | User's environment details, throwaway comments that matter later |
| Rejected reasoning | When conversation turns are summarized | Agent may re-propose a hypothesis it already refuted |
| User-provided context | When conversation turns are evicted | "We deployed last Tuesday," "this only happens in EU region" |

The existing durable artifacts (evidence summaries, hypothesis state, working conclusion) each carry part of the picture, but none provides a structured chronological record of what the investigation has established and why.

---

## The Solution: Investigation Journal

An append-only list of short, structured entries that capture the key decisions, findings, user context, and ruled-out paths at each significant turn. The journal is included in every investigating prompt — a compact representation of the agent's accumulated knowledge that the LLM can access every turn. Its standing entries (`blocker`, `user_context`) render in a reserved `<standing_facts>` section that no other section can cut; the narrative rest is cut under budget pressure by whole entries, or, when no whole entry is kept, to a fragment of its newest end (`prompt-token-budget-allocation.md` §5.2).

### Design Principles

1. **Distilled, not verbose.** Each entry is max 200 characters. The journal is a compressed signal, not a conversation transcript.
2. **Append-only.** Entries are never modified or deleted once appended. The chronological record is the ground truth.
3. **Agent-generated.** The LLM produces journal entries as part of its structured output, like it produces evidence and hypotheses.
4. **In every investigating prompt, under a budget.** The main prompt renders the standing entries as `<standing_facts>` (reserved) and the narrative ones as `<investigation_journal>`, the two together capped at `PROMPT_JOURNAL_MAX_TOKENS`; only the narrative journal is cut by budget pressure. The template-fallback prompt carries a shorter digest (`_fallback_journal_digest`), standing entries first. How each is cut: `prompt-token-budget-allocation.md` §5.2.
5. **Selective, not exhaustive.** Not every turn produces a journal entry. Only turns with significant findings, decisions, or user context. The first reading of a file the user sent is significant, a healthy result included: later turns may not show that file.
6. **A narrative entry naming a hypothesis is cause work.** The journal outlives the turn (it is stored in the case row's metadata blob), so it never records cause work that did not stand. While a revised statement awaits re-confirmation, an entry with a `hypothesis_id` is staged with the turn's other cause work: replayed, dated at its own turn, when the user confirms, and dropped with it on a decline. A same-turn reference (`new_index_N`, or a bare `N`, quoted, padded or not: both fields are `IdRef`) is resolved through the hypotheses that apply created, as the hypothesis links resolve it, and the entry stores the id it names. An entry naming a hypothesis the case does not hold once the turn's updates are applied (a slot the gate refused, or an id no hypothesis on the case has) is dropped and logged; a reference empty once normalised (whitespace, `[]`) names no hypothesis. An `evidence_id` resolves the same way through the apply's evidence slots (on a replay, the staged bundle's), and the entry stores it only when the id is among the case's loaded evidence rows: an out-of-range or refused slot, an unknown id, or a row outside the loaded set (each repository loads the 1,000 most recent; a failed load leaves none) is stored as no evidence, logged at INFO with the case id and the raw reference, and the entry stands, since the citation is bad, not the content. Entries naming no hypothesis apply on their own turn as before (`response_application.py`, step 6). A standing entry (`blocker`, `user_context`) is never cause work, whatever it names: it is written on its own turn while cause work is staged, never replayed, and a reference to a hypothesis the case does not hold is cleared and logged while the entry stands (#3413).

### Durable facts are typed; the journal is narrative

The narrative journal is a section that can be cut, so rule 1 of [Prompt Token Budget Allocation §2.1](./prompt-token-budget-allocation.md) applies to it (#3413; #3332 lost a declined relief offer that way). The journal's own rule goes further: a fact the engine depends on must not have the narrative journal as its only home either. No engine decision reads the journal today; prompt rules do. The audit, per entry type:

| Type | Facts it carries | Read by | Typed home | Verdict |
|---|---|---|---|---|
| `finding` | Observations from evidence (counts, times, names; most cite an `evidence_id`); a change event | Continuity ("do not re-discover") | Evidence rows and their summaries; hypotheses and their links | Narrative |
| `decision` | The direction chosen and why | Continuity | Hypotheses, needs and the working conclusion carry the direction. A refusal written as a decision is misfiled: refusals are blockers | Narrative |
| `ruled_out` | A direction eliminated and why | "Do not re-propose directions ruled out" | A refuted hypothesis: its id and reason in `exclusion_record`. Without one it is not an exclusion: only a cause refuted on record is said ruled out (`causal_graph_block.py`) | Narrative |
| `milestone` | A milestone reached, with its fact | Continuity | `InvestigationProgress` milestones, rendered in their own section | Narrative |
| `blocker` | A check that cannot run here; a refusal no `causal_verification` need carries | "Never request a check a journal blocker names" (DIAGNOSIS, MITIGATION, TREATMENT) | A refusal a need carries: `obtainability=unobtainable` (engine-read, not rendered, revoked when the need is terminal). The rest: the entry, standing | **Standing** |
| `user_context` | What the user said: constraints, holds, answers (the change question), refusals | The once-per-case change question; offers awaiting an answer | A relief decline: `relief_declined_in_turn` (#3332). The rest: the entry, standing | **Standing** |

A standing entry is its own typed record: its type alone places it in `<standing_facts>`, reserved and cut only by the journal cap, and no gate holds or drops it (principle 6). It needs no second field: a separate list would carry the same shape as `JournalEntry` and a second writer.

### Entry Types

| Type | What it captures | Example |
|---|---|---|
| `finding` | A specific, concrete discovery from evidence | "142 OOM errors from service-A, 14:02-16:45 UTC, correlating with ChromaDB upgrade" |
| `decision` | An investigative direction chosen and why | "Focusing on ChromaDB connection pooling — memory growth matches upgrade timeline" |
| `user_context` | Important context the user provided that isn't evidence; also the standing change question: that it was asked, and the answer ([playbook](./agent-stage-playbook.md) Zone 1 duty 6) | "User deployed ChromaDB 0.4.22 on Feb 9; only EU region affected" |
| `ruled_out` | A hypothesis or direction that was eliminated and why | "Network hypothesis refuted: packet captures show no loss or latency anomalies" |
| `blocker` | A check the case's evidence shows cannot run here, quoting the item and the reason (it reopens only on evidence recorded after it); or a refusal no `causal_verification` need carries, quoting the item refused and what the refusal covers (the item, or the boundary it states; evidence on record at any time limits it) | "Connection pool settings in the ChromaDB config: user has no access to that config" |
| `milestone` | A milestone was reached with key supporting fact | "Root cause identified: ChromaDB 0.4.22 connection pooling disabled by default" |

### Data Model

```python
class JournalEntry(BaseModel):
    """A single entry in the investigation journal.
    
    Captures a distilled insight, decision, or context that the agent
    needs to remember across the entire investigation. Entries are
    append-only. The prompt renders the journal under a token budget; how it
    is cut: ``prompt-token-budget-allocation.md`` §5.2.
    """
    
    turn: int = Field(
        description="Turn number when this entry was created"
    )
    
    entry_type: Literal[
        "finding", "decision", "user_context", 
        "ruled_out", "blocker", "milestone"
    ] = Field(
        description="Type of journal entry"
    )
    
    content: str = Field(
        description="The distilled insight (max 200 chars)",
        max_length=200
    )
    
    evidence_id: Optional[str] = Field(
        default=None,
        description="Evidence ID this entry relates to, if any"
    )
    
    hypothesis_id: Optional[str] = Field(
        default=None,
        description="Hypothesis ID this entry relates to, if any"
    )
```

Added to the Case model:

```python
class Case(BaseModel):
    ...
    investigation_journal: List[JournalEntry] = Field(
        default_factory=list,
        description="Structured log of key findings, decisions, and context. "
        "Append-only. Rendered into the investigation prompt under a token budget "
        "(prompt-token-budget-allocation.md §5.2)."
    )
```

### LLM Schema Addition

The structured output schema for INVESTIGATING turns adds:

```python
class StateUpdates(BaseModel):
    ...
    journal_entries: Optional[List[JournalEntryOutput]] = Field(
        default=None,
        description="Key findings or decisions to record in the investigation journal. "
        "Only include entries for significant insights — not every turn needs one."
    )

class JournalEntryOutput(BaseModel):
    entry_type: Literal["finding", "decision", "user_context", "ruled_out", "blocker", "milestone"]
    content: str = Field(description="The distilled insight (max 200 chars)")
    evidence_id: Optional[IdRef] = None  # an ev_ id, or new_index_N
    hypothesis_id: Optional[IdRef] = None  # a hyp_ id, or new_index_N

    @field_validator("content")
    @classmethod
    def truncate_content(cls, v: str) -> str:
        """Truncate instead of rejecting — LLMs often exceed the 200 char guideline."""
        if len(v) > 200:
            return v[:197] + "..."
        return v
```

> The LLM-facing `JournalEntryOutput` schema truncates over-length content rather than rejecting it, because structured-output rejections from a single chatty turn would corrupt the whole response. The persisted `JournalEntry` domain model in `modules/case/domain/models/documentation.py` keeps a strict `max_length=200` — by the time content lands there it has already been normalized.

### Prompt Injection

The journal is presented to the LLM in the context as two structured blocks, the standing entries first:

```xml
<standing_facts>
[T5] USER_CONTEXT: Deployed ChromaDB 0.4.22 on Feb 9; EU region only
[T12] BLOCKER: User cannot access ChromaDB config to verify pool settings
</standing_facts>

<investigation_journal>
[T3] FINDING: 142 OOM errors from service-A, 14:02-16:45 UTC
[T7] RULED_OUT: Network hypothesis — no packet loss in captures
[T9] DECISION: Focus on ChromaDB connection pooling (memory growth matches upgrade timeline)
[T15] FINDING: kubectl top shows ChromaDB pods at 92% memory, growing 5MB/min
[T18] MILESTONE: Root cause — ChromaDB 0.4.22 disabled connection pooling by default
</investigation_journal>
```

The instruction to the LLM:

```text
INVESTIGATION JOURNAL (journal_entries):
<investigation_journal> and <standing_facts> (its blocker and user_context
entries) record this investigation: do not re-discover what is recorded or
re-propose directions ruled out.

If this turn produces a significant finding, decision, or context, add
a journal entry via state_updates.journal_entries. Not every turn needs
an entry — only record what future turns would need to know.
```

### Context Builder Integration

In `build_investigation_context()` (`context_builder/assembly.py`), the standing entries are a reserved section (`standing_facts_block`), as the working conclusion and the causal graph are (#3405, #3395), bounded by `PROMPT_JOURNAL_MAX_TOKENS`. The narrative journal is the third variable section in priority order, after evidence and conversation history and ahead of KB results, capped at what the standing facts leave of `PROMPT_JOURNAL_MAX_TOKENS`. Each renders one `[T<turn>] <TYPE>: <content>` line per entry in turn order. A narrative journal that does not fit is cut by `_cut_journal`: whole entries in `journal_keep_order` (`decision`, `finding` and `ruled_out` entries as one tier, then milestones, each tier newest first), up to the first that does not fit, rendered in turn order after a `[... N entries omitted ...]` line. When the cut keeps no whole entry, the newest end of the turn-ordered journal is kept as a fragment instead. Design, with the exact conditions: `prompt-token-budget-allocation.md` §5.2.

Budget impact: a 50-turn investigation produces about 25 entries of up to 200 characters, which can reach the cap on identifier-dense content; the cap: `prompt-token-budget-allocation.md` §5.1.

---

## Complementary Improvements

The journal is the primary architectural change. These improvements strengthen the existing mechanisms that work alongside it.

### 1. Richer Evidence Summaries

**Problem:** Evidence summaries are generated at creation time and often vague ("Log file with errors"). Once the structural index falls out of Tier A, only the summary remains. A vague summary means permanent information loss.

**Fix:** Update the evidence creation prompt to require specific summaries:

```text
When creating evidence records, the summary MUST include specific values:
- Counts: "142 errors" not "multiple errors"
- Entity names: "service-A, host-B" not "several services"  
- Time ranges: "14:02-16:45 UTC" not "afternoon"
- Error identifiers: "OOM killed, exit code 137" not "crash errors"
```

This is a prompt change in `templates/` — no model changes needed. The TRIAGE SUMMARY QUALITY section in the INQUIRY template already has this guidance; it should be replicated in the INVESTIGATING template for evidence creation.

**Implementation:** Add to INVESTIGATION_BASE after the CREATING EVIDENCE RECORDS section:

```text
EVIDENCE SUMMARY QUALITY:
Summaries are the long-term memory for evidence — they persist after the
structural index is evicted from context. Be SPECIFIC:
- BAD: "Log file showing errors from the service"
- GOOD: "142 OOM errors from service-A between 14:02-16:45 UTC (chromadb 0.4.22)"
Include: counts, entity names, time ranges, error codes, version numbers.
```

### 2. Increase Working Conclusion Reasoning Cap

**Problem:** Working conclusion reasoning is truncated to 500 chars in the context builder. For complex investigations with multiple competing hypotheses, 500 chars can't capture the reasoning chain.

**Fix:** Increase from 500 to 1000 chars in `context_builder/assembly.py`:

```python
# Current:
conclusion_str += f"REASONING: {wc.reasoning[:500]}\n"

# Change to:
conclusion_str += f"REASONING: {wc.reasoning[:1000]}\n"
```

Budget impact: +500 chars (~125 tokens) in the worst case. Negligible compared to the 8K-32K total budget.

### 3. Hypothesis Refutation Reason

**Problem:** When a hypothesis is refuted, its state changes to REFUTED but the *reasoning* is in a conversation turn that gets evicted. The agent may re-propose a similar hypothesis because it can't see why the original was refuted.

**Fix:** Add `refutation_reason` to the Hypothesis model:

```python
class Hypothesis(BaseModel):
    ...
    refutation_reason: Optional[str] = Field(
        default=None,
        description="Why this hypothesis was refuted (set when state → REFUTED)",
        max_length=200
    )
```

The context builder includes it in the hypothesis block:

```python
if h.status.value == "refuted" and h.refutation_reason:
    hypothesis_str += f"- [REFUTED] {h.statement} — Reason: {h.refutation_reason}\n"
```

The LLM schema adds `refutation_reason` to hypothesis updates:

```python
class HypothesisUpdate(BaseModel):
    ...
    refutation_reason: Optional[str] = Field(
        default=None,
        description="Why this hypothesis is being refuted (required when setting state to REFUTED)"
    )
```

---

## Implementation Plan

### Phase 1: Quick Wins (prompt + config changes only) — DONE

No model changes, no schema changes. Implemented in commit `a4b8924d`.

| Change | File | Status |
|---|---|---|
| Evidence summary quality prompt | `templates/investigation.py` (INVESTIGATION_BASE) | Done |
| Working conclusion reasoning cap 500→1000 | `context_builder/assembly.py` | Done |

### Phase 2: Investigation Journal — DONE

The core feature. Model change, schema change, context builder change, and prompt change.

| Change | File | Status |
|---|---|---|
| `JournalEntry` model | `modules/case/domain/models/documentation.py` | Done |
| `investigation_journal` field on Case | `modules/case/domain/models/case.py` | Done |
| Export from contracts | `modules/case/contracts.py` | Done |
| `JournalEntryOutput` in LLM schema | `core/investigation/schemas.py` | Done |
| Journal extraction in milestone engine | `core/investigation/milestone_engine/` | Done |
| Journal section in context builder | `core/investigation/prompts/context_builder/assembly.py` | Done |
| Journal prompt instructions | `core/investigation/prompts/templates/investigation.py` | Done |
| Persistence (metadata blob) | `_case_record_params` / `_row_to_case` in both case repositories (`modules/case/infrastructure/`) | Done (lost from `1b1689adc`, April, until #2945) |
| Tests (24 tests) | `tests/unit/core/investigation/test_investigation_journal.py` | Done |

### Phase 3: Hypothesis Refutation Reason

Implemented with a **pair-integrity invariant**: `status=REFUTED` and
`refutation_reason` travel together — a Hypothesis with one but not the
other cannot exist. Domain-level Pydantic validator enforces the pair at
construction; the LLM schema permits each field optional so structured-
output parsing is resilient. The LLM-driven `HypothesisUpdate` consumer
(`milestone_engine.hypothesis_updates._apply_hypothesis_updates`) queues the REFUTED +
`refutation_reason` pair, and `_apply_pending_refutations` applies it after the
turn's link passes, only on data on record (INV-47, #1911); likelihood
tracking applies as before. Other state
transitions (VALIDATED / RETIRED / ACTIVE / INCONCLUSIVE) are deliberately
not applied in that slice. Internal refutation paths in
`hypothesis_manager` set both fields atomically.

RETIRED is the explicit fallback when the agent wants to abandon a
hypothesis without disproof — the prompt guides the agent toward RETIRED
rather than forcing an invented refutation reason.

| Change | File | Status |
|---|---|---|
| `refutation_reason` on Hypothesis (+ `@model_validator` pair check) | `modules/case/domain/models/hypothesis.py` | Done |
| Schema field on `HypothesisUpdate` (dormant: no consumer yet, future-ready) | `core/investigation/schemas.py` | Done |
| Context builder: inline rendering of refutation reason under REFUTED hypotheses | `core/investigation/prompts/context_builder/causal_graph_block.py` | Done |
| Prompt: REFUTED-vs-RETIRED distinction + pair-integrity requirement | `core/investigation/prompts/templates/diagnosis.py` | Done |
| `hypothesis_manager` atomic assignment in auto-refute + user-driven refute paths | `core/investigation/hypothesis_manager.py` | Done |
| UI DTO: `refutation_reason` on `HypothesisSummary` | `models/case_ui.py`, `modules/case/domain/services/case_ui_adapter.py` | Done |
| Persistence: ORM column + migration + repository mapping | `infrastructure/persistence/models.py`, `alembic/versions/...`, `modules/case/infrastructure/sqlite_case_repository/repository.py` | Done |
| Tests | `tests/unit/modules/case/test_hypothesis_refutation_reason.py` | Done (15 invariant tests) |

---

## Budget Analysis

Context budget impact of all changes combined, for a 50-turn investigation:

| Component | Current | After changes | Delta |
|---|---|---|---|
| Investigation journal (25 entries) | 0 | ~5 KB | +5 KB |
| Working conclusion reasoning | ~500 chars | ~1000 chars | +500 chars |
| Refutation reasons (~4 refuted hypotheses) | 0 | ~800 chars | +800 chars |
| Evidence summaries | Same size, better quality | Same | 0 |
| **Total additional context** | | | **~6.3 KB (~1600 tokens)** |

Against a typical 8K token budget (32K chars), this adds ~5% utilization. Against a 32K token budget (Anthropic/OpenAI), it adds ~1.2%. Well within budget.

The journal replaces information that was previously in conversation history turns — it's not net-new context, it's a more efficient encoding of the same information.

---

## What This Achieves

| Scenario | Without journal | With journal |
|---|---|---|
| Turn 20: agent needs to reference a finding from turn 3 | Falls back to vague evidence summary, may lose specifics | Journal entry preserves the key fact at 200 chars |
| Turn 15: agent considers a hypothesis similar to one refuted at turn 7 | May re-propose it — refutation reasoning is in evicted history | Journal entry says "RULED_OUT: Network hypothesis — no packet loss" |
| Turn 25: agent needs user context mentioned at turn 4 | Lost — "deployed last Tuesday" was in a conversation turn | Journal entry says "USER_CONTEXT: Deployed ChromaDB 0.4.22 on Feb 9" |
| Turn 30: new team member takes over the investigation | Must read entire transcript to understand state | Journal provides a 25-line summary of everything significant |

The journal is to the LLM what notes are to a human investigator — you don't re-read the entire conversation, you check your notes. The agent remembers everything; the journal ensures the LLM sees what matters.

---

## What This Does NOT Do

- **Does not replace conversation history.** The journal is a complement, not a replacement. Graduated history and state summary still provide recent conversational context.
- **Does not replace evidence.** Evidence artifacts with their structural indexes remain the primary data source. The journal records insights derived from evidence, not the evidence itself.
- **Does not replace the working conclusion.** The working conclusion is the agent's current best answer. The journal is the trail of reasoning that led there.
- **Does not guarantee the agent never repeats itself.** The journal improves recall but the LLM may still miss entries. The journal makes repetition less likely, not impossible.
