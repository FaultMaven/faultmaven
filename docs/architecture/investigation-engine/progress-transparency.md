# Progress Transparency

This document specifies the progress transparency feature for the FaultMaven investigation engine. When an investigation stalls, the agent surfaces what is needed to reach the next milestone — not as a generic reminder, but as case-specific guidance grounded in the current evidence and context.

**Related Documents**:

- [Insufficient-Evidence Handling](./insufficient-evidence-handling.md) — How the stall signals and repair patterns below combine with the causal-graph assurance grade into the engine's handling of "no cause can be grounded from available data", and the direction toward a single computed *verification status*
- [Agent Behavioral Rules](./agent-behavioral-rules.md) — The 8 rules governing agent behavior (output, resilience, and input reading)
- [Investigation Lifecycle Logic](./investigation-lifecycle-logic.md) — Stage transitions and milestones
- [Prompt Assembly Architecture](./prompt-assembly-architecture.md) — Where progress transparency is injected
- [Error Handling and Recovery](./error-handling-and-recovery.md) — System-level safety nets

---

## Design Philosophy

The agent follows behavioral rules at every turn. By this standard alone, the agent should not be the reason for a stalled investigation. However, investigations can stall for legitimate reasons — insufficient data, access constraints, non-deterministic problems, or simply the nature of the issue.

Progress transparency makes the investigation state visible to the user when progress stalls. It does not detect or judge user behavior. It does not try to force progress. It influences the user by illuminating the situation — what milestone is pending, what evidence would advance it, and (from the agent) what specifically that means for this case.

**Core principles:**

1. **The user controls the conversation.** The agent serves the user's query. Progress transparency informs but never pressures.
2. **The agent always knows what's needed.** Milestone dependencies are deterministic. The question is when to surface them, not whether they're known.
3. **Influence through visibility, not steering.** Like a light: it draws attention and lets you see what's there. It doesn't push you anywhere.
4. **Case-specific over generic.** "We need evidence of network connectivity issues from 14:00-16:00 UTC" is useful. "We need symptom evidence" is not.

---

## Two Modes

### Silent Mode (default)

Progress is tracked internally. The agent works through milestones naturally following the stage-specific templates. Nothing extra is surfaced to the user.

### Transparent Mode (activated on stall)

When N turns pass without a milestone completing in the current stage, transparent mode activates. The agent is informed via prompt injection and provides case-specific guidance on what evidence would advance the pending milestone.

### Transitions

| Transition           | Trigger                                                              |
|----------------------|----------------------------------------------------------------------|
| Silent → Transparent | N data-bearing turns without a milestone completing in current stage |
| Transparent → Silent | Any milestone is completed                                           |

**What counts toward the counter:** Turns where the user submitted data (files or pasted content attached) OR the agent executed diagnostic tools (search_file, deep_analysis, etc.) against existing evidence. These are **investigative turns** — turns where diagnostic work was attempted. Conversational turns (questions, off-topic chat, acknowledgments without data or tool calls) do not increment the counter. Since #1329 an off-topic aside is also routed **around** the engine (`TurnOutcome.OUT_OF_BAND`, see [Agent Behavioral Rules §Rule 9](./agent-behavioral-rules.md#rule-9-know-thyself)); the shared `NON_INVESTIGATIVE_OUTCOMES` set is what this counter, the UI adapter and `Case.investigation_turn_count` all read.

This means the counter tracks "N turns of investigative work without a milestone advancing." Whether the user provided new data or the agent dug deeper into existing data, diagnostic effort was spent without result.

**The exact threshold is not critical.** A higher number means the light turns on later; a lower number means earlier. Neither derails the investigation — transparent mode is informational, not corrective. The default threshold of 5 investigative turns is a reasonable starting point.

**One-turn delay:** Progress transparency flows through `system_feedback`, which is stored on the current turn and delivered to the LLM on the next turn. This means the transparency guidance appears in the agent's response **one turn after the threshold is reached**. If the threshold is met on Turn 9, the user sees the guidance in the Turn 10 response. This is inherent to the `system_feedback` mechanism and applies to all system-injected instructions (stagnation, validation errors, etc.).

Transparent mode is **stage-scoped**. A stage transition resets the counter. A milestone completion in the current stage turns the light off.

Cause identification turns it off like any other milestone, and that costs the engine one deliberate step: `cause_state` is engine-derived (INV-35), so no LLM claim puts `root_cause_identified` in the turn's `milestones_completed`. The engine appends it itself, on the turn `cause_state` newly reaches `IDENTIFIED`. The counter reads the per-turn list, so **without that append the light stays on through the case's most important milestone** — which is what it did until the append existed.

**Scope:** Progress transparency applies only during the INVESTIGATING phase. INQUIRY has no milestones to track. TERMINAL is read-only.

---

## What the Agent Sees (Prompt Injection)

When transparent mode activates, the following is injected into the prompt via `system_feedback`:

```text
PROGRESS TRANSPARENCY: The investigation has been in {stage} for {N} turns 
without reaching the next milestone.
Pending milestone: {milestone_name} — {milestone_description}.
In your response, provide case-specific guidance on what evidence would 
advance this milestone. Be concrete: name specific files, services, time 
ranges, or commands based on what you know about this case.
```

While cause identification is held open on a validated root (`cause_identification_held_open`, M1), the pending description names the why-stopping route instead of another validation (#3048): a validated root a cited row shows re-produced by a mechanism (#3382) is asked to re-root onto that mechanism, or, when a row recorded since shows it stopped or not acting here, to re-send `root_is_terminal` true citing it, with the hold's ask-once exit. A held root that is not validated keeps the generic description.

This is **new information** the LLM doesn't have in the base prompt — the turn count, the specific pending milestone, and the instruction to be concrete. It is not a restated behavioral rule.

---

## What the User Sees

The agent's response, which includes case-specific guidance informed by the injection. There is no separate system message — the agent's response IS the transparency mechanism.

The case header in the UI already displays milestone status. Transparent mode does not duplicate this. It adds contextual, case-aware guidance in the conversation flow where the user is reading.

---

## Milestone Dependency Map

Each milestone has known evidence dependencies. This map is static — it defines what category of evidence advances each milestone. The LLM provides case-specific detail on top of this.

| Pending Milestone | Stage | What Would Advance It |
|---|---|---|
| symptom_verified | DIAGNOSIS | Evidence showing error patterns, symptoms, or anomalies (logs, error reports, metrics) |
| cause_state → IDENTIFIED (engine-derived, INV-35) | DIAGNOSIS | Validated hypothesis with supporting causal evidence |
| solution_proposed | DIAGNOSIS | Sufficient confidence in root cause to propose a concrete fix |
| mitigation_verified | MITIGATION | User confirmation that temporary fix stabilized the situation |
| solution_verified | TREATMENT | User confirmation that permanent fix resolved the issue |

---

## Agent State Repair (Exception Handling)

While in transparent mode, the system also checks for specific agent-internal failure patterns that require structural intervention beyond prompt injection. These are conditions where the agent's internal state is broken, not just where progress has stalled.

### Patterns

| Pattern | Stages | Detection | Structural Action |
|---|---|---|---|
| **HYPOTHESIS_DEADLOCK** | DIAGNOSIS, TREATMENT | 3+ hypotheses, all INCONCLUSIVE | Retire all inconclusive hypotheses — gives LLM a clean slate |
| **HYPOTHESIS_ANCHORING** | DIAGNOSIS, TREATMENT | 4+ failed hypotheses in same category | Ban the anchored category and suggest alternatives from `ProgressMonitor.ALL_CATEGORIES` (`code`, `config`, `environment`, `network`, `data`, `database`, `hardware`, `security`, `external`, `human`, `other`) — adds a constraint the LLM doesn't have on its own |
| **EXHAUSTED** | DIAGNOSIS | 2+ categories explored, 2+ hypotheses refuted, 2+ evidence items, no validated hypothesis, **both** `current_turn ≥ 8` AND `turns_without_progress ≥ 5` | Agent produces structured handoff — summary of findings, what remains uncertain, options for user |
| **FIX_FAILURE_CYCLE** | MITIGATION, TREATMENT | TREATMENT: 2+ fix windows of recorded fixes FAILED (`fix_windows`; a relapsed window 0 is no recorded attempt and is not counted), unless the latest window SUCCEEDED (a fix that worked after them is no cycle; one not yet observed does not lift it). MITIGATION: 2+ accepted MITIGATION actions, the record not verified | Agent summarizes what was tried and presents options |
| **ACTION_LOOP** | All stages | Identical structural output across 5+ consecutive turns | Prompt injection (current); tool blocking (future) |

These patterns are checked **only while transparent mode is active** — if progress is being made (silent mode), there is no reason to check for failure patterns.

### Relationship to Progress Transparency

Progress transparency is the container. The repair patterns are specific diagnoses within it:

```text
Silent Mode (progress being made)
  └── No checks needed

Transparent Mode (progress stalled)
  ├── Always: LLM injection with pending milestone + case-specific guidance
  └── Additionally, check for:
      ├── HYPOTHESIS_DEADLOCK → retire hypotheses
      ├── HYPOTHESIS_ANCHORING → ban category
      ├── EXHAUSTED → structured handoff
      ├── FIX_FAILURE_CYCLE → structured summary + options
      └── ACTION_LOOP → break the loop
```

---

## Threshold Configuration

| Parameter | Default | Description |
|---|---|---|
| `transparency_threshold` | 5 | Turns without milestone progress before transparent mode activates |
| `category_anchoring_threshold` | 4 | Failed hypotheses in same category before ANCHORING fires |
| `action_loop_threshold` | 5 | Turns with identical structural output before ACTION_LOOP fires |
| `exhaustion_min_turns` | 8 | Minimum total turns before EXHAUSTED can fire (first threshold) |
| `exhaustion_stall_threshold` | 5 | Turns without progress also required for EXHAUSTED (second threshold — both must be met) |
| `fix_failure_threshold` | 2 | Failed fix windows (TREATMENT), or accepted-but-unverified mitigations, before FIX_FAILURE_CYCLE fires |

---

## Implementation

### Components

- **Progress Monitor** (`core/investigation/progress_monitor.py`): Tracks investigative turns, determines silent/transparent mode, checks repair patterns, builds prompt injection.
- **Milestone Engine** (`core/investigation/milestone_engine/engine.py`): Calls `ProgressMonitor.check_progress()` after each turn, stores injection in `system_feedback`.
- **API Models** (`models/api_models.py`): `ProgressTransparencyInfo` model on `TurnResponse` and `CaseUIResponse_Investigating`.
- **Case UI Adapter** (`modules/case/domain/services/case_ui_adapter.py`): Computes progress transparency from turn history for case page loads.
- **Investigation Service** (`modules/agent/domain/services/investigation_service/turn_response.py`, `_build_progress_transparency`): Populates `ProgressTransparencyInfo` from turn metadata.

### Design Decisions

- **Stateless**: Progress transparency is fully computed from `case.turn_history` each turn. No persisted state, no schema changes.
- **No separate system message**: The agent's response carries the case-specific guidance. The `ProgressTransparencyInfo` in the API response enables frontend UI indicators.
- **Prompt injection via `system_feedback`**: Delivered to the LLM on the next turn (one-turn delay).
- **Context builder complement**: The context builder condenses the hypotheses in MITIGATION and TREATMENT once no cause work is live (`cause_work_live`, #3711), which frees token budget: the `<working_hypotheses>` block lists each standing cause with its chain's node ids. While cause work is live, both stages show the whole `<causal_graph>`. DIAGNOSIS keeps the whole `<causal_graph>` on every turn, long cases included (#3395): the state summary lists every active/validated hypothesis with its `hyp_` id (bounded by `STATE_SUMMARY_MAX_HYPOTHESES`, #1116) but no node id and no per-root note. Every condensed block keeps what the record excludes (each refuted hypothesis with its reason, and a "Ruled out on record" line), because a user can question an alternative in any stage and the answer must come from the record (#1911).

---

## Example Scenario

**Turn 1-4 (Silent mode):** User submits logs, agent analyzes them, verifies symptoms, assesses scope. Milestones advancing normally. Investigative turn counter: 4.

**Turn 5-7 (Silent mode):** Agent forms hypotheses, requests additional data. User provides some. Agent tests hypotheses but can't validate any. Investigative turn counter: 7 (3 more investigative turns, still below threshold of 5 since last milestone at turn 4).

**Turn 8 (Silent mode, user chats):** User asks "what does connection pooling mean?" Agent answers. This is a conversational turn — counter stays at 7, not incremented.

**Turn 9 (Threshold reached):** User provides config file. Agent analyzes it, still can't validate. Counter reaches 5 investigative turns since last milestone. System detects threshold breach and stores the prompt injection in `system_feedback`.

**Note: one-turn delay.** The transparency guidance is stored on Turn 9 but delivered to the LLM on Turn 10. The user does not see it in the Turn 9 response.

**Turn 10 (Transparent mode — user sees guidance):** User sends a message. The LLM receives the `system_feedback` injection:

```text
PROGRESS TRANSPARENCY: The investigation has been in DIAGNOSIS for 5 
investigative turns without reaching the next milestone.
Pending milestone: cause identification (cause_state → IDENTIFIED) — 
Validated hypothesis with supporting causal evidence.
In your response, provide case-specific guidance on what evidence would 
advance this milestone. Be concrete: name specific files, services, time 
ranges, or commands based on what you know about this case.
```

Agent response includes: "We've narrowed the issue to either a connection pool exhaustion or a DNS resolution timeout, but the current evidence doesn't distinguish between them. A packet capture from the application server during the next error window (likely between 14:00-16:00 UTC based on the pattern) would tell us which one it is. Alternatively, the connection pool metrics from the monitoring dashboard would show whether connections are being exhausted."

**Turn 11:** User provides packet capture. Agent analyzes it, validates hypothesis, and the engine derives `cause_state=IDENTIFIED`. Transparent mode → Silent mode. Counter resets.

---

## What This Feature Does NOT Do

- **Does not detect or judge user behavior.** If the user chats for 20 turns without providing data, the counter only increments on turns where the agent attempted diagnostic work. Conversational turns don't trigger transparency.
- **Does not force the agent to do anything.** The injection provides context and asks for case-specific guidance. It does not override the behavioral rules or the stage-specific template.
- **Does not replace the behavioral rules.** Rules 1-8 govern per-turn agent behavior. Progress transparency governs multi-turn trajectory awareness.
- **Does not guarantee resolution.** Some investigations won't resolve regardless. This feature makes the dependencies visible so the user can make informed decisions.
