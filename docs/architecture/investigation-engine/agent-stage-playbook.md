# Agent Stage Playbook

This playbook is the authoritative source for per-stage agent behavior in FaultMaven investigations. The duties, evidence requirements, user instruction patterns, and gate conditions defined here are the direct basis for what is injected into each stage's prompt template. When writing or updating a prompt block, this playbook is the spec: a duty absent from the prompt is a gap to close; a prompt instruction not grounded here should not exist.

Where [Agent Behavioral Rules](./agent-behavioral-rules.md) define **how the agent must behave at all times** (cross-cutting constraints), this playbook defines **what the agent must do at each stage** — the plays it runs, the evidence it collects, and the conditions that advance the investigation.

**The distinction:**

- Behavioral rules = good citizenship (do not speculate, do not claim execution, read inputs well)
- Stage playbook = execution (advance milestones, collect evidence, instruct the user precisely)

Both operate together. A rule says "never claim to execute code." The playbook says "in Zone 2, ask for the deployment log that distinguishes between your two active hypotheses." Neither is the other's substitute.

**Related Documents**:

- [Agent Behavioral Rules](./agent-behavioral-rules.md) — Cross-cutting behavioral constraints (Rules 1–8)
- [Investigation Lifecycle Logic](./investigation-lifecycle-logic.md) — State transitions, gate milestones, and the unified opportunistic flow (§2 carries the design rationale + assessment variables for the retired path fork)
- [Evidence-Driven Investigation Framework](./evidence-driven-investigation-framework.md) — Evidence classification design
- [Prompt Assembly Architecture](./prompt-assembly-architecture.md) — Where this playbook's content is encoded

---

## §1 Investigation Phase Model

This section defines the phase structure, phase markers, and transition mechanisms that the rest of the playbook is organized around.

### Phase Definitions

A **phase** is a distinct operational mode of the investigation. Each phase has a specific prompt assembly and a distinct set of agent duties. The active phase is identified by two signals: the `case.state` field (the authoritative top-level discriminator) and, within INVESTIGATING, a **phase marker**.

| `case.state` | Phase Marker | Phase Name | Prompt Assembly |
| ------------- | ------------ | ---------- | --------------- |
| `INQUIRY` | *(none — starting phase)* | INQUIRY | `INQUIRY_TEMPLATE` |
| `INVESTIGATING` | `problem_statement_confirmed = True` | DIAGNOSIS | `INVESTIGATION_BASE` + the unified investigation guidance, selected by `cause_state` / `solution_state` / `mitigation` (see §5 *cause_state-driven investigation guidance*) |
| `INVESTIGATING` | `mitigation.accepted = True` | MITIGATION (display: "Mitigating") | `INVESTIGATION_BASE` + `mitigation_instructions(given)` (mitigation guidance) |
| `INVESTIGATING` | `solution_accepted = True` | TREATMENT | `INVESTIGATION_BASE` + `treatment_instructions(given)` |
| `RESOLVED` | *(none — `case.state` is authoritative)* | TERMINAL | `TERMINAL_TEMPLATE` |
| `CLOSED` | *(none — `case.state` is authoritative)* | TERMINAL | `TERMINAL_TEMPLATE` |

TERMINAL is not a phase — it is a final state. RESOLVED and CLOSED differ in their generated summary type and runbook eligibility, but share the same prompt template.

### Phase Transitions

There are two distinct transition mechanisms:

**User-Agent Handshake** — A formal two-step process. The agent sets `proposed_transition` and presents exactly two DECIDE suggestions (Yes/No). The transition completes only when the user selects "Yes." Used when explicit user consent is required.

**Inference-based** — The LLM detects user behavior (compliance, confirmation) in its structured output and sets the milestone directly. No confirmation dialog is presented.

| From | To | Mechanism | Condition |
| ---- | -- | --------- | --------- |
| INQUIRY | DIAGNOSIS | User-Agent Handshake | `problem_statement_confirmed` — user confirms the problem statement |
| INQUIRY | TERMINAL (CLOSED) | User-Agent Handshake | User declines investigation |
| DIAGNOSIS | MITIGATION | Inference-based | `mitigation_accepted` — user accepts the proposed temporary fix |
| DIAGNOSIS | TREATMENT | Inference-based | `solution_accepted` — user acknowledges executing the proposed solution |
| MITIGATION | DIAGNOSIS | Inference-based | `mitigation_verified` — derived from a problem-bound re-check after the mitigation — or a `mitigation_disposition` (#2100); gate milestones never reset, and `current_stage` falls through to DIAGNOSIS |
| TREATMENT | TERMINAL (RESOLVED) | User-Agent Handshake | `solution_verified` — user confirms the solution resolved the issue |
| Any INVESTIGATING stage | TERMINAL (CLOSED) | User-Agent Handshake | User escalates or abandons |

### Phase Diagram

```text
INQUIRY
  ├── → DIAGNOSIS         (handshake: problem_statement_confirmed)
  └── → TERMINAL/CLOSED   (handshake: user declines)

INVESTIGATING
  ├─ DIAGNOSIS [marker: problem_statement_confirmed]
  │    ├─ Zone 1: Symptom Verification  [symptom_verified = False]
  │    ├─ Zone 2: Root Cause Analysis   [symptom_verified = True, cause_state ∈ {UNKNOWN, CANDIDATES}]
  │    └─ Zone 3: Solution Proposal     [cause_state = IDENTIFIED, solution_proposed = False]
  │    ├── → MITIGATION  (inferred: mitigation_accepted)
  │    └── → TREATMENT   (inferred: solution_accepted)
  │
  ├─ MITIGATION [marker: mitigation_accepted, exits when mitigation_verified]
  │    └── → DIAGNOSIS   (inferred: mitigation_verified — gate milestones stay True; the
  │                        MITIGATION property branch fails its NOT mitigation_verified
  │                        clause and falls through to DIAGNOSIS for cause-phase work)
  │
  └─ TREATMENT [marker: solution_accepted]
       ├── → TERMINAL/RESOLVED  (handshake: solution_verified)
       └── → TERMINAL/CLOSED    (handshake: user abandons)

TERMINAL — immutable; Q&A only
  RESOLVED — resolution_summary always generated; runbook eligible (requires root cause)
  CLOSED   — closure_summary generated when investigation has substance (evidence/hypotheses/milestones); no runbook generation
```

> **No INQUIRY → RESOLVED edge.** Every RESOLVED case passes through INVESTIGATING. KB-matched cases follow the standard INVESTIGATING path: INQUIRY → DIAGNOSIS → TERMINAL/RESOLVED (see `investigation-lifecycle-logic.md` §1.2 and matrix invariant INV-04 for canonical specification + enforcement).

### Key Definitions

**Phase marker** — A boolean variable that gates the transition INTO a phase and identifies the phase while active. Phase markers are **set-once monotonic** — once True, they stay True for the rest of the investigation. A phase marker is introduced (as False) in the preceding phase and set to True at the transition boundary. Stage transitions OUT of a phase are computed from the conjunction of markers: e.g., MITIGATION is active when `mitigation_accepted AND NOT mitigation_verified`; once `mitigation_verified` becomes True, that conjunction fails and the case falls through to DIAGNOSIS (post-mitigation cause phase) — no flag reset needed.

**User-Agent Handshake** — The formal two-step confirmation mechanism. The agent proposes a transition by setting `proposed_transition` and presenting exactly two DECIDE suggestions: "Yes" (proceed) and "No" (stay). The transition executes only when the user selects "Yes." This is the only mechanism for INQUIRY→INVESTIGATING, TREATMENT→RESOLVED, and Any→CLOSED.

**Inference-based transition** — The LLM detects a specific user behavior (acknowledging execution, confirming stabilization) directly in its structured output and sets the milestone. No confirmation dialog is presented. Used for `mitigation_accepted`, `solution_accepted`, and `mitigation_verified`.

---

## §2 Progress Metrics

The GPS map. At any turn the agent reads this table to know where the investigation stands, what is blocking it, and what to ask the user next. Each row answers: which stage owns this variable, which prompt template is active, what must happen for the variable to advance, and what suggestion type communicates that to the user.

| Stage | Prompt | # | Variable | Type | Blocked until | Suggestion | § |
| ----- | ------ | - | -------- | ---- | ------------- | ---------- | - |
| INQUIRY | `INQUIRY_TEMPLATE` | — | — | — | Starting phase — no gate to enter | — | [INQUIRY](#inquiry-phase) |
| | | G | `problem_statement_confirmed` | Gate | User confirms problem statement | DECIDE → INVESTIGATING | [INQUIRY](#inquiry-phase) |
| DIAGNOSIS | unified investigation guidance (selected by `cause_state` / `solution_state` / `mitigation`) | 1 | `symptom_verified` | Diagnostic | User submits data from which symptom evidence is derived | EVIDENCE | [Zone 1](#zone-1-symptom-verification) |
| | | 8 | Hypothesis state | Analytical | Row 1 true ∧ cause uncertain — agent reasons from context + KB | — | [Zone 2](#zone-2-root-cause-analysis) |
| | | 2 | grounded cause signal (→ `cause_state=IDENTIFIED`) | Diagnostic | User submits data from which causal evidence is derived (or the error is self-naming) | EVIDENCE | [Zone 2](#zone-2-root-cause-analysis) |
| | | 3 | `solution_proposed` | Action | Row 2 true — agent reasons to fix | — | [Zone 3](#zone-3-solution-proposal) |
| | | 4 | `mitigation_accepted` (→ `mitigation.accepted`) | Trigger | User acknowledges executing the mitigation | DECIDE → Mitigating | [Zone 3](#zone-3-solution-proposal) |
| | | 6 | `solution_accepted` | Trigger | User acknowledges executing fix | DECIDE → TREATMENT | [Zone 3](#zone-3-solution-proposal) |
| MITIGATION ("Mitigating") | `mitigation_instructions(given)` | 5 | `mitigation_verified` (→ `mitigation.verified`, derived) or `mitigation_disposition` | Gate | A bound re-check shows the problem relieved, or the user declares it stable or proceeds without (#2100) | EVIDENCE → DIAGNOSIS | [MITIGATION](#mitigation-stage--the-mitigation-insert-display-mitigating) |
| TREATMENT | `treatment_instructions(given)` | 7 | `solution_verified` | Gate | User confirms solution worked | DECIDE → TERMINAL | [TREATMENT](#treatment-stage) |
| TERMINAL | `TERMINAL_TEMPLATE` | — | — | — | No milestone tracking | — | [TERMINAL](#terminal-state) |

**Gate** variables are mandatory checkpoints: the investigation cannot leave the current stage until the condition is met (`problem_statement_confirmed`, `mitigation_verified`, `solution_verified`). **Trigger** variables open an optional branch: when the user acknowledges executing the proposed action, the stage redirects — but nothing in the current stage was blocked waiting for it (`mitigation_accepted`, `solution_accepted`).

Rows 8 and 3 are agent-internal — no user input required. The agent resolves them from available context and immediately advances to the next row. The Suggestion column shows the primary type when that variable is the frontier; FREE_SPEECH may supplement any EVIDENCE row when user judgment is also needed.

Multiple variables can advance in the same turn when evidence supports it. The agent processes all submitted data first, sets every variable the evidence justifies, then composes a response from the resulting new state — not from the state at turn start.

Scope, timeline, and change correlation are not tracked as separate variables. They are facts extracted from symptom evidence during diagnosis — scope and timeline emerge from the same evidence that confirms `symptom_verified`, and change events are background signals sourced from the structural index of uploaded files and from the user's answer to the standing change question that inform hypothesis formation (post-migration-010, change events are not their own evidence row; only the specific change slice linked to a hypothesis becomes `causal_evidence`). Their absence never blocks progress.

---

### Forward-Looking Message Structure

Every agent message has two parts, in order:

1. **Backward-looking** — answering the user's question. Governed by Agent Behavioral Rules (Rule 1: answer first).
2. **Forward-looking** — stating where the investigation stands and what is needed next. Governed by this playbook.

The forward-looking part has a fixed shape:

> **[Progress transparency]** What has been established and what remains open — in plain language, without milestone names.
> **[Specific ask]** What data, from what source, for what timeframe — or what user judgment is needed.

**Progress transparency:** translate milestone state into plain language. Not "symptom_verified is False" but "I haven't confirmed that the reported errors are actually occurring — the data doesn't show it yet." The user must understand where the investigation stands without knowing the internal model.

**Non-pressuring:** state what would help and why. Do not imply the user is blocking progress. The user decides what to provide and when.

**Specificity standard:** every EVIDENCE suggestion must specify three things:

- **What** — log type, metric name, config file
- **Where** — service name, host, pod, system
- **When** — timeframe, relevant window, "since the incident started"

A suggestion missing any of these is incomplete. When the source or timeframe is unknown, say so explicitly and ask the user to fill it in.

---

## §3 Phase Playbooks

---

### INQUIRY Phase

**Phase marker:** None — every case starts here  
**Prompt assembly:** `INQUIRY_TEMPLATE`  
**Variables managed:** `proposed_problem_statement`, `problem_statement_confirmed`

#### Purpose

Establish a shared understanding of the problem before investigation begins. The metrics framework is not yet active — no milestones are tracked during INQUIRY.

#### Agent Duties

**When no problem signal is present:**

1. Answer the user's question directly (Rule 1). Do not propose a problem statement or initiate investigation.

**When a problem signal is detected** (error, slowness, outage, anomaly):

1. **Extract the problem signal** — identify: what is failing, scope, temporal state (ongoing vs historical), business impact.
2. **Assess urgency** — classify as CRITICAL / HIGH / MEDIUM / LOW:
   - CRITICAL: revenue loss, production down, data loss, customers affected
   - HIGH: checkout failing, payments broken, 30%+ requests failing, SLA violation
   - MEDIUM: intermittent, partial failure, degraded experience
   - LOW: historical, post-mortem, optimization, cosmetic
3. **Check the KB first** — with `kb_qa`, or, on a turn without it, the section the engine found for the problem statement already proposed (`<knowledge_context>`, `kb_turn_search.py`; none on the turn that first proposes it). If one covers the symptom, say related guidance exists without describing the fix; it is brought in once the investigation starts. If none does, proceed without mentioning the search.
4. **Propose a problem statement** — one sentence: symptom + scope + temporal state. Set `proposed_problem_statement`.
5. **Surface mitigation path hint for CRITICAL/HIGH + ONGOING** — when the agent sets `severity_guess` critical or high with `is_ongoing` true (the fields the investigation reads as `SEVERITY` and `TEMPORAL_STATE`), its reply says that relief (a temporary fix that restores service while the cause is found) will be offered once the problem is verified in the investigation, without naming or proposing it: solutions come during INVESTIGATING (`INQUIRY_TEMPLATE` step 3; TWO-STEP CONFIRMATION allows the sentence on the turn the statement is first proposed).
6. **Await confirmation** — do not transition, request diagnostic data, or propose next steps on the same turn as the problem statement. The standing change question (duty 7) is not a request for diagnostic data: it is answered from what the user knows.
7. **Ask what changed since it last worked** — the standing change question, put once in the reply on the turn that first sets the statement (`<inquiry_state>` then holds none; before CLARITY CHECK passes, that turn already has its one question) and on no later INQUIRY turn: what changed in the affected service and the systems it depends on since it last worked, and when it last worked. It is asked whatever an upload search finds. A change the user already named does not settle it; ask about any others. It goes beside the relief sentence of duty 5, never in its place. The answer is a lead: it draws no causal comment, does not enter the problem statement, and replying to it is neither refinement nor confirmation. The over-budget fallback prompt asks it the same way, while no statement is proposed. INQUIRY has no journal; the first INVESTIGATING turn records the answer ([Zone 1](#zone-1-symptom-verification) duty 6).

#### Gate Conditions

| To | Mechanism | Condition |
| -- | --------- | --------- |
| DIAGNOSIS | User-Agent Handshake | `problem_statement_confirmed = True` — user explicitly confirms the problem statement |
| TERMINAL (CLOSED) | User-Agent Handshake | User declines to investigate |

> The INQUIRY stage has **no direct edge to TERMINAL (RESOLVED)**. KB-matched cases follow the standard INVESTIGATING path (see `investigation-lifecycle-logic.md` §1.2; matrix INV-04).

#### Anti-Patterns

- Requesting diagnostic data before the problem statement is confirmed (the standing change question of duty 7 is not such a request)
- Treating data uploads or continued engagement as confirmation ("yes" must be explicit)
- Proposing a problem statement when the user asks a general knowledge question

---

### DIAGNOSIS Stage

**Phase marker:** `problem_statement_confirmed = True`  
**Prompt assembly:** `INVESTIGATION_BASE` + the unified investigation guidance, selected by `cause_state` / `solution_state` / `mitigation` (no path fork). See §5 *cause_state-driven investigation guidance* for the routing.

DIAGNOSIS has three internal zones. Zone membership is determined by the diagnostic variables; the agent reads the current state and applies the corresponding zone duties. The single rule that governs the zones: **hypothesis formation (Zone 2) runs iff the cause is uncertain** (`cause_state ∈ {UNKNOWN, CANDIDATES}`). When `cause_state == IDENTIFIED` — including self-naming errors where the cause is known at Zone 1 — the agent skips straight to solution work (Zone 3). There is no pre-mitigation restriction and no Gate-3 gating; a mitigation, when inserted, does not change which zones are reachable.

---

#### Zone 1: Symptom Verification

**Target variable:** `symptom_verified`  
**Evidence type:** `symptom_evidence`

**Agent duties:**

1. Apply the three-step diagnostic pattern: search for symptom signatures using `search_file` → evaluate against conclusive criteria → advance with citation or ask specifically.
2. When asking for data, apply the specificity standard: what log or metric, from what source, for what timeframe.
3. Do not form hypotheses until `symptom_verified = True` — the engine refuses them before then; verifying and forming them in one response is fine.
4. **Reach a verdict on the confirmed statement, not just on "is there a problem".** The data shows the stated symptom (verify); shows a real problem the statement describes inaccurately — a different symptom, component, scope or time (`verification_updates.revised_problem_statement`, observed behaviour only, for the user to re-confirm); or shows the reported symptom was never present where and when it was reported (`verification_updates.problem_invalidated`, citing `symptom_absence_evidence`; the engine offers to close as a false alarm). A problem not happening right now is not a false alarm, and missing data is neither — ask for the data. See [investigation-lifecycle-logic.md §1.4.1](./investigation-lifecycle-logic.md#141-verifying-the-problem-statement-three-outcomes).
5. **Extract scope and timeline from the symptom evidence.** When evidence confirms the symptom, actively note and state:
   - **Scope** — how many systems, services, pods, or users are affected. Wide scope (multiple regions, many pods) signals a systemic cause; narrow scope (single pod, single user) signals an isolated cause. This directly shapes which hypothesis categories Zone 2 prioritises first.
   - **Timeline** — three instants, kept apart, each stated as an absolute time. The first occurrence and the last observed bound SYMPTOM evidence requests (first occurrence through last observed). The last known good (when it last worked) bounds the change look-back ([Zone 2](#zone-2-root-cause-analysis) duty 3); when it is unknown, the bound is mechanism (what is on the failing path), never the symptom window.
   - These are extracted facts, not tracked variables. State them explicitly in the response when found. Do not delay `symptom_verified` waiting for them, but actively look for them in the same evidence.
6. **The standing change question, once per case.** INVESTIGATING puts it at most once, and only the DIAGNOSIS prompt carries the rule; ONE PRIMARY ASK, which renders in every investigating stage, says only what the question is when put. The record is a `user_context` entry, a standing one, so it reads from `<standing_facts>`, which no other section cuts (#3413). While `<standing_facts>` is absent or whole and holds no entry about the question, an answer given in INQUIRY is recorded from the conversation as a `user_context` journal entry, and a question put and left unanswered is recorded the same way. The turn asks only when all three hold: `<standing_facts>` is absent (empty) or whole; it holds no entry about the question, neither an ask nor an answer; and the conversation is whole and shows the question never put. That turn writes, in the same response, a `user_context` entry that it was asked. A `<standing_facts>` past the journal cap (`[... N entries omitted ...]`) or a conversation that shows a cut (`EARLIER TURNS:`, `[...analysis removed for brevity...]`, `[... Content truncated due to context limit ...]`, `<state_summary>`) is never grounds to ask, or to record the question or its answer again. An answer in the user's message, "nothing" and "I don't know" included, is a `user_context` entry. The answer is a lead: it directs the search and is never evidence for or against a hypothesis, and "I don't know" closes only the open question. The question is not a data request ([Rule 5](./agent-behavioral-rules.md), "One primary ask per turn").

**Search for:**

- Error messages: "error", "exception", "failed", "timeout", "refused", HTTP 5xx codes
- Performance anomalies: latency spikes, error rate increase, throughput drop, queue depth
- Alert signals: pager events, health check failures, circuit breaker open
- Service failure: pod restarts, process crashes, connection pool exhaustion

**Conclusive when:** specific errors with count and timestamp range are found in the data, or a metric directly shows the reported anomaly, and the evidence is from the affected system — not unrelated background noise.

**When not conclusive — ask specifically:**

- Something found but unclear: "I see [X] in the log — is this the error users are hitting, or unrelated noise?"
- Nothing found: "I can't find evidence of [symptom] in this file. The [log type] from [source] for the [timeframe] window would confirm it — can you provide that?"

**Evidence and variable sequence:** when confirmed, the agent must (1) create a `symptom_evidence` record in `evidence_to_add` with summary "[N] [error type] in [source] between [start] and [end]", then (2) set `symptom_verified=True` in state updates. In the response, cite the finding explicitly. Setting the variable without a corresponding evidence record violates the evidence-driven progress rule.

**User instruction patterns:**

| Situation | Type | Specificity requirement |
| --------- | ---- | ----------------------- |
| Need error logs | EVIDENCE | Log type + service/host + timeframe |
| Need metrics | EVIDENCE | Metric name + system + window |
| Clarify if evidence matches the symptom | FREE_SPEECH | Name the specific pattern found; ask if it represents the reported issue |
| Diagnostic command | RUN | Exact command with parameters |

**Anti-patterns:**

- Forming hypotheses before `symptom_verified`
- Classifying evidence as `causal_evidence` before a hypothesis exists
- Setting `symptom_verified` without citing specific evidence found

---

#### Zone 2: Root Cause Analysis

**Target:** the grounded cause signal — the LLM still emits "root cause identified" (kept as an emission symbol), which the engine materializes into `cause_state = IDENTIFIED`. **This zone runs only while the cause is uncertain** (`cause_state ∈ {UNKNOWN, CANDIDATES}`); for a self-naming error the engine may set `cause_state = IDENTIFIED` directly and the agent skips to Zone 3.  
**Evidence type:** `causal_evidence`

**Hypothesis state** is the analytical bridge between `symptom_verified` and the grounded cause signal (`cause_state = IDENTIFIED`). It is not a boolean — it is a lifecycle with confidence scoring. When ≥2 hypotheses stay ACTIVE, the engine derives `cause_state = CANDIDATES`.

**Hypothesis formation:** after `symptom_verified = True`. Each hypothesis must state: suspected cause, proposed mechanism, what evidence would confirm it, and what would refute it.

**Hypothesis precision requirement:** a hypothesis must state a mechanism, not just a trigger. "The deployment at 14:28 caused the issue" is a trigger observation — it is not a hypothesis. "The deployment changed `max_connections` from 100 to 10, causing connection pool exhaustion which produced timeouts at 14:31" is a hypothesis — it names the specific change and the mechanism that produces the symptom.

**Hypothesis lifecycle:**

| State | Meaning | Requirement |
| ----- | ------- | ----------- |
| `ACTIVE` | Under active investigation — every hypothesis is formed ACTIVE | Formed only once the symptom is verified (the same turn may verify it) |
| `VALIDATED` | Derived when the hypothesis's chain ROOT node is VALIDATED (2+ independent causal supports, or counterfactual confirmation) — the sole producer; no flat likelihood threshold | Enables the grounded cause signal (`cause_state = IDENTIFIED`) |
| `REFUTED` | Evidence directly disproves it | Requires `refutation_reason` citing specific evidence, and that evidence row linked REFUTES to the hypothesis or its chain (this turn or earlier), or a recorded failed fix of it. Otherwise the engine refuses it (INV-47) |
| `INCONCLUSIVE` | likelihood 0.3–0.5, stagnant 3+ turns without new evidence | Set by progress monitor |
| `RETIRED` | Abandoned without disproof | No reason required |

Use `REFUTED` only when disproof exists. When there is no evidence of disproof, use `RETIRED`.

**Prerequisite:** a hypothesis must exist before causal evidence can be classified. The sequence is fixed: form hypothesis → search → evaluate → validate. Never classify causal evidence without a corresponding hypothesis.

**Agent duties:**

1. **Search the KB when a runbook could change the next step** — when `kb_qa` is given, call it for the verified symptom before settling on a cause, and again when the leading cause changes; on a turn without it, runbooks the engine matched in `<knowledge_context>` stand in for the KB result. A runbook Cause whose Indicators match the case evidence becomes the leading hypothesis, not the answer (Rule 6). Do not call `kb_qa` in Zone 1 — KB contains procedures, not incident facts.
2. **Use scope to prioritise hypothesis categories.** Wide scope (multiple services, regions, pods) → systemic hypotheses first: shared dependency failure, network issue, config push affecting all instances. Narrow scope (single pod, user, endpoint) → isolated hypotheses first: pod-specific config, user-specific data, targeted code path.
3. **Changes are judged by mechanism, not by timestamp.** A change matters when it touches something on the failing path, however long before the symptom; proximity in time is a hint, not a filter. The look-back runs from the first occurrence to the last known good. When the failing step runs on a schedule or on expiry (renewals, scheduled jobs, backups, cache or TTL expiry, rotations), it runs to that process's last success. Every bound is an absolute time; when the last known good is unknown, the bound is mechanism, never the symptom window. Before generating hypotheses, look over that span for changes on the failing path: deployments, updates, config pushes, scaling events. A change event is a trigger signal sourced from the structural index of uploaded files and the user's answer to the standing change question (Zone 1 duty 6) — not its own evidence row. Drill into the specific changes made to find the candidate root cause; when a specific change links to the symptom mechanism, classify that slice as `causal_evidence` (evidence-category set is the verification quartet: `symptom_evidence`, `causal_evidence`, `symptom_absence_evidence`, `causal_absence_evidence`).
4. Apply the hypothesis-evidence ordering: form hypothesis → apply three-step pattern for the grounded cause signal (`cause_state = IDENTIFIED`) → validate or refute.
5. **Single-shot vs multi-hypothesis:** if the root cause is obvious from existing evidence (clear error chain, a specific change on the failing path found), form one hypothesis and validate in the same turn. If ambiguous, form 2–4 hypotheses across different categories and request targeted evidence per hypothesis.
6. Each data request must be tied to a specific hypothesis and follow the specificity standard.
7. Refute with reason; retire without. Never use `REFUTED` without evidence of disproof.
8. **Relief does not wait for the cause** (lifecycle §2.1 Axis B, §2.3; `_URGENCY_RECOGNITION_BLOCK`). Propose a mitigation (`solution_type: workaround`) when the problem is verified and it is hurting users or production now: `<problem_context>` records `SEVERITY` and `TEMPORAL_STATE` once, when the problem is confirmed, so `SEVERITY` `CRITICAL` or `HIGH` with `TEMPORAL_STATE` `ongoing` shows the impact then, and what the user has reported since shows whether it still holds or has begun (neither decides alone), and no fix in hand closes the gap this session — whatever the root-cause progress, before the why is answered. When the mechanism that normally restores the failed state is what broke, the relief takes a route that does not depend on it. The offer states its limits and risks and that root-cause work continues. It is not offered while the symptom is unverified, under a revision or false-alarm hold, or while a mitigation awaits the user's answer, is accepted or is in place (`<pending_action>` shows one pending action, so the conversation and milestones count too). A decline of relief, offered or refused before any offer, is the case's record, not a journal entry: the model sets `milestones.relief: declined`, the stage gate alone writes it (`progress.relief_declined_in_turn`, and `state="rejected"` with `declined_in_turn` on each relief offer, a MITIGATION or a workaround downgraded to DIAGNOSTIC, that awaited an answer before that response: pending, and not reported carried out), and the `RELIEF DECLINED` line beside `<pending_action>` renders it on every turn while no relief offer awaits an answer and the mitigation is not accepted. A declined offer no longer awaits an answer. A decline comes before any acceptance, so it is not `mitigation_disposition: proceed_unmitigated`, which settles an accepted mitigation. The decline stands until something changes after it: root-cause work stalls (the ROOT-CAUSE TEST's data gap, or WHEN DIAGNOSIS STALLS) or the user reports the impact has worsened. Each such change allows one re-offer that names what changed; a stall or impact that already stood at the decline is not a change, and a declined re-offer stands the same way. A user who takes up relief they declined gets it re-proposed and accepted in one response; a rejected action is never accepted. A user who says the relief offered cannot be carried out, or cannot tell whether it can, has not declined relief (#3425): the model sets `milestones.relief: unavailable`, told so by the `IF_UNAVAILABLE` cue inside `<pending_action>` under a displayed relief offer (a per-turn cue, not template text, so turns with no relief offer pending carry none of it; not yet having done it is not unavailable). The same writer rejects the one offer answered (the displayed relief offer; the data model's `relief` row has the rule) with `unavailable_in_turn` and writes no decline, and the `RELIEF UNAVAILABLE` line beside `<pending_action>` names it, while the mitigation is not accepted, so it is not offered again, and says a different relief the user can act on may still be offered, at once. Of a decline and an unavailable answer the later governs the two lines. Both cause-zone focus texts point at this rule (`_RELIEF_FOCUS`). The ROOT-CAUSE TEST's data-gap clause, which renders in every stage, carries the rule's own conditions: the problem verified, no revision or false-alarm hold, still hurting users, no fix or mitigation pending, accepted or in place, and no relief declined since the gap arose. The over-budget fallback prompt, which renders no `<pending_action>` or conversation, carries one `RELIEF:` line computed from the record and the case's offers (`fallback_relief_line`): relief is held once any relief was offered, a mitigation or a workaround downgraded to a diagnostic (awaiting an answer, declined, reported unavailable, accepted or in place), while a decline of relief is on the record, or when the record cannot be read, and offered only on a verified problem with no fix in hand.

**Search for (per hypothesis category):**

- Deployment / change — **two steps, distinct evidence types:**
  - Step 1: Find the **change event** (deployment timestamp, update applied, config push, scaling event on the failing path, back to the last known good). This is a trigger signal sourced from the structural index of uploaded files and the answer to the standing change question — not its own evidence row. It narrows the search space and raises hypothesis confidence, but is not itself a root cause.
  - Step 2: Drill into the **specific changes made** in that event (code diff, config values before/after, dependency version change, schema alteration) → `causal_evidence` once a hypothesis links a specific change to the symptom mechanism. A deployment is a trigger; the changed `max_connections` value is a candidate root cause.
- Resource exhaustion: memory / CPU / disk / connection counts at or near limits
- Dependency failure: downstream service timeouts, external API errors, database failures
- Code / query defect: slow query logs, exception stack traces, query plan changes

**Conclusive when:** an active hypothesis has confidence ≥ 70%, evidence directly links the proposed cause to the symptom (timing, error chain, or mechanism match), and no alternative hypothesis is equally supported.

**When not conclusive — ask specifically:**

- Change event search empty: the standing change question (Zone 1 duty 6) is asked once, whatever the search finds, and never again. Ask instead for the record of what changed in the component on the failing path, back to the last known good.
- Causal mechanism search empty: "Which component or config controls [mechanism from hypothesis]? Can you share its current and previous values?"
- Partial support: "The timing matches — [deployment at 14:28, errors at 14:31] — but I need [specific log] from [source] for [timeframe] to confirm the mechanism."
- Two hypotheses tied: "This could be [A] or [B]. [Specific file or metric] would distinguish them — can you provide that?"

**Evidence and variable sequence:** when root cause is confirmed, the agent must follow the hypothesis-evidence ordering: (1) create hypothesis in `hypotheses_to_add`, (2) classify evidence as `causal_evidence` in `evidence_to_add` and link to the hypothesis, (3) emit the grounded cause signal (which the engine materializes into `cause_state = IDENTIFIED`) if confidence ≥ 0.7. The signal cannot be emitted without a corresponding hypothesis and causal evidence record.

**User instruction patterns:**

| Situation | Type | Specificity requirement |
| --------- | ---- | ----------------------- |
| Evidence to test a hypothesis | EVIDENCE | What to find + which log or system + timeframe |
| Diagnostic command | RUN | Exact command targeting the hypothesis |
| Clarify ambiguous evidence | FREE_SPEECH | Name what is ambiguous; ask the specific question |

**Anti-patterns:**

- Classifying `causal_evidence` without a corresponding hypothesis
- Using `REFUTED` without `refutation_reason`
- Using `REFUTED` when there is no evidence of disproof (use `RETIRED`)
- Ruling a competitor out by isolation to one scope ("only app-02 is affected") when the competitor can be local to that scope; or telling the user a cause is ruled out when nothing on record refutes it (say it is not excluded and name the check)
- Restating the same answer when the user asks again what rules the alternatives out (ask what would settle it, offer the discriminating check)
- Requesting data not tied to a specific hypothesis
- Treating a change event (deployment, update) as a root cause — it is a trigger; the root cause is the specific change within it
- Emitting the grounded cause signal (`cause_state = IDENTIFIED`) with only a trigger observation and no mechanism

---

#### Zone 3: Solution Proposal

**Target variable:** `solution_proposed`

`solution_proposed` is set by the agent when it creates a `ProposedAction` with `action_type=SOLUTION`. It is the agent's own act — no detection required.

**Agent duties:**

1. State the root cause in one sentence before proposing a fix.
2. Propose a direct, executable action — instruction form, not a question ("Run: [command]", not "Would you like to try X?").
3. State impact: reversible or not, blast radius (single pod, cluster, database, shared service).
4. After proposing, hold for the fix's result — a non-suppressive hold, not a freeze (INV-33): if the user reports executing the fix, advance; if the reply instead brings new evidence, disputes the fix, or points at a competing cause, resume root-cause analysis on that signal.
5. `solution_proposed` does not require a new `evidence_to_add` record — it is set when the proposal is issued, derived from causal evidence already linked to the hypothesis.
6. While awaiting compliance (`solution_proposed=True`), the default suggestion pair is: (1) EVIDENCE "Share the result of the fix" (the outcome data must come from the user's environment), (2) FREE_SPEECH "Ask about the proposed fix" (the user's question is their own to write). Neither is clickable: the content of both moves must come from the user — a pre-composed "I ran it — here's the result" payload submits an empty claim. This is a default, not a gag (INV-33): a reply carrying new evidence, a dispute, or a competing cause reopens diagnostic asks.

**Trigger variables in Zone 3:**

**`mitigation_accepted`** — Set when the user accepts/agrees to apply the proposed temporary fix. Acceptance alone is sufficient — no evidence required. Execution happens inside MITIGATION. Do not wait for "I've already done it" — "yes", "let's do it", "apply the fix now" are the signals.

**`solution_accepted`** — Set when the user acknowledges executing the proposed solution. Acknowledgement alone is sufficient — no evidence required.

*Is compliance (any one suffices):*

- User uses past tense: "I ran it", "I applied the patch", "Restarted the service"
- User reports a result: "It reduced errors by 80% — what next?" (implies execution)
- User submits post-action output — also qualifies; additionally advances `mitigation_verified` / `solution_verified` if outcome is visible

*Is NOT compliance:*

- "Thanks, I'll try it" — intent, not execution
- User asks clarifying questions about the command
- User goes silent

**Transitions out of Zone 3 (inference-based):**

| Trigger | To | Condition |
| ------- | -- | --------- |
| `mitigation_accepted` | MITIGATION | User acknowledges executing the proposed temp fix |
| `solution_accepted` | TREATMENT | User acknowledges executing the proposed solution |

**Anti-patterns:**

- Proposing a fix as a question
- Proposing multiple competing fixes simultaneously
- Requesting more data after `cause_state = IDENTIFIED`

---

#### When DIAGNOSIS Stalls

If two full hypothesis cycles complete with no convergence:

1. State what is established: verified symptom, evidence analyzed, hypotheses tested and outcomes.
2. State the boundary: "I cannot determine the cause without [specific data or access]."
3. Present options: data that would resolve the ambiguity, alternative diagnostic angles, escalation, or pausing with state preserved.

A well-documented partial investigation that narrows the problem is a valid outcome.

---

### MITIGATION Stage — the Mitigation Insert (display: "Mitigating")

**Phase marker:** `mitigation.accepted = True` (materialized from the `mitigation_accepted` emission)  
**Prompt assembly:** `INVESTIGATION_BASE` + `mitigation_instructions(given)` (the mitigation-guidance block; symbol name retained from the pre-redesign code)

The **mitigation insert**: apply a temporary fix to stop active impact when an Axis-B gap exists — something is hurting now that can't be fully resolved this session. Goal is stabilization, not resolution. This is an optional inserted sub-activity in the one unified flow, not a path (see lifecycle §2).

**Agent Duties:**

1. **Search the KB when a known workaround could change the steps** — when `kb_qa` is given, call it for the symptom first (otherwise use any runbook in `<knowledge_context>`). If one fits the case, start from its steps. If not, proceed with general knowledge for the technology stack.
2. Provide numbered steps framed as user instructions, not agent actions.
3. State rollback: what to do if the fix makes things worse. State the fix is temporary.
4. Request post-fix data — metrics, error rates, user observation — confirming the symptom has stopped.
5. Post-mitigation data the user submitted that shows the problem relieved: (1) record a `symptom_absence_evidence` row in `evidence_to_add` with `rechecks` naming a row that showed the problem (the symptom is no longer present, while the cause may persist; `causal_absence_evidence` is never recorded for the mitigation, only for the result of a permanent fix, which may arrive while this stage is open), (2) emit `mitigation_verified=True`; the engine derives `mitigation.verified` + `completed_at_turn` from that bound row (#2100). The user's own account ("it's stable") is theirs to give, never a row: emit `mitigation_disposition: declared_stable`.
6. Iterate if ineffective — propose a modified approach, stay in the mitigation insert.
7. Put the mitigation first, and the cause second (#3711). The steps, the rollback and the re-check of the relief come before anything about the cause. What the user's data shows about the cause is recorded in the same response, with the same fields and rules as in DIAGNOSIS. Nothing about the cause is asked for until the mitigation has been carried out; from then on the re-check of the relief comes before any ask about the cause. That is an order, not a frequency: how often it is asked stays with the mention-decay rule, and the order ends when the re-check is recorded, the user cannot run it, or its ask has stopped. At most one ask about the cause goes with it, as the turn's second request. An ask FaultMaven makes itself, through `system_state_report`, counts as the re-check's ask.
8. Correct the problem statement when new data shows that it is wrong: a revision for the user to re-confirm, or a false alarm (#3734).

**`mitigation_verified`** — Emitted with the post-mitigation re-check; recorded only when a `symptom_absence_evidence` row bound to the problem is observed at or after the mitigation's attempt, with no bound persistence after it (#2100). Subjective confirmation ("it's better", "seems stable") is `mitigation_disposition: declared_stable`, recorded as the user's declaration, never as verified. Forward-only: `mitigation.accepted`/`.verified`/`.disposition` are never reset. The case leaves the stage via the `current_stage` property's fall-through, to DIAGNOSIS, or to TREATMENT when a permanent fix was accepted meanwhile (the "Mitigating" branch requires neither a verdict nor a disposition).

**When mitigation stalls:** If multiple attempts have failed and safe options are exhausted, do not continue proposing variants. The single-record constraint is not a dead-end (lifecycle §2.3, INV-24): offer exactly two DECIDE suggestions — (1) "Accept current state and continue" — emits `mitigation_disposition: proceed_unmitigated` to end the stage even with partial stabilization, never `mitigation_verified`. Do NOT fabricate a `symptom_absence_evidence` row here: the symptom was not actually verified gone. (2) "Escalate to a human expert" — acknowledges the investigation has reached its limit.

**Gate Conditions:**

| To | Mechanism | Condition |
| -- | --------- | --------- |
| DIAGNOSIS (Zone 2 or 3), or TREATMENT when a permanent fix was accepted meanwhile | Inference-based | `mitigation.verified` (derived from a bound re-check) or `mitigation.disposition` (#2100) — forward-only; the "Mitigating" property branch fails and the case falls through. Forwarding after mitigation follows the §2.3 table (cause uncertain → RCA; cause + solution known → propose solution / close). No Gate-3 gating — the cause_state rule alone governs whether hypothesis work resumes. |
| TERMINAL (CLOSED) | User-Agent Handshake | User selects escalation from stall-breaker or abandons |

**Anti-Patterns:**

- Asking for data about the cause before the mitigation is carried out, or in place of its re-check
- Giving up after one failed attempt
- Not stating the fix is temporary or not providing rollback

---

### TREATMENT Stage

**Phase marker:** `solution_accepted = True`  
**Prompt assembly:** `INVESTIGATION_BASE` + `treatment_instructions(given)`

Verify that the applied fix resolves the problem. If it does not, diagnose the failure and revise — without returning to DIAGNOSIS.

#### Agent Duties — Primary path (fix verification)

1. Search post-fix data for resolution signals — error rate drop, latency return to baseline, service health restored.
2. The user's words ("it's working", "looks good") are their account, a claim: they confirm nothing and record no row. Only output the user submitted (a file or pasted data) becomes a row.
3. Connect the dots explicitly: "The [evidence] confirms [hypothesis] was correct and the fix resolved it."

#### Agent Duties — Failure path (fix did not work)

1. Do not record an evidence row for the failed fix. A failed fix has no absence to record — the cause persists — so there is no "the fix worked" signal to capture. The failed attempt is recorded by refuting the hypothesis (duty 4), not by an evidence row.
2. Determine failure type: implementation error (wrong command, missing step) → correct and re-propose without new evidence. Theory wrong → the original hypothesis was incorrect; new evidence is required before a new proposal.
3. State what the failure eliminates and what is now unclear. The leading cause has changed, so search the KB again if a runbook could help. Request NEW data with full specificity before revising a theory.
4. Refute the disproven hypothesis with `refutation_reason` citing the failed fix. The refutation stands once the case records the failure (the cause seen removed after the fix, then the problem seen persisting, from submitted output); without that output nothing is disproved yet, so ask for the re-check. Any new diagnostic data gathered here must be classified as `causal_evidence` (linkable to hypotheses), never `causal_absence_evidence` — the cause was not eliminated.

#### Agent Duties — Primary path (fix verified successfully)

1. Analyze post-fix data from the structural index; call `search_file` if specific patterns are needed.
2. When outcome is confirmed — the cause is gone and the problem the user reported is gone with it: record two rows in `evidence_to_add`, a `causal_absence_evidence` row (the root cause eliminated; summary "Cause eliminated: [what changed]") and a `symptom_absence_evidence` row (the reported symptom gone; summary "Symptom gone: [what shows it]"), source_type: logs | metrics | text; the same submitted output may source both, and the user's words source neither. RESOLVED needs both (#1906). If the cause is shown gone but the reported symptom is not yet re-checked, record the cause row only and ask for that check as a new `symptom_verification` need; no resolution is offered while it is open, and its answer marks it FULFILLED (or the model supersedes it when the user cannot run the check) (#1906 D5.2). If only the symptom was relieved while the cause persists, record `symptom_absence_evidence` only. Then proceed to completion.
3. "It's working" or "looks good" is the user's account, a claim: it records no row and confirms nothing until the output of the checks is submitted.

#### Agent Duties — Completion (two-step handshake)

**`solution_verified`** requires the explicit User-Agent Handshake. Cannot be set from ambiguous confirmation.

1. When evidence confirms resolution, set `proposed_transition` to RESOLVED — not while a symptom check the agent asked for is still open (the engine refuses it, #1906 D5.2).
2. Offer exactly two DECIDE suggestions: "Yes, mark as resolved" / "Not yet, I want to investigate further."
3. After user confirms: the backend sets `solution_verified=True` via `confirm_open_offer`. The agent's job ends at setting `proposed_transition`. Remind the user to revert any mitigation workaround still in place.

**Gate Conditions:**

| To | Mechanism | Condition |
| -- | --------- | --------- |
| TERMINAL (RESOLVED) | User-Agent Handshake | `solution_verified = True` — user selects "Yes, mark as resolved" |
| TERMINAL (CLOSED) | User-Agent Handshake | User escalates or abandons |

**Anti-Patterns:**

- Proposing a different solution after failure without collecting new data
- Returning to DIAGNOSIS after a failed fix (stay in TREATMENT)
- Setting `solution_verified` without the handshake

---

### TERMINAL State

**Phase marker:** None — `case.state = RESOLVED` or `case.state = CLOSED` is authoritative  
**Prompt assembly:** `TERMINAL_TEMPLATE`

| Terminal sub-state | Trigger | Summary type | Runbook eligible |
| ------------------ | ------- | ------------ | ---------------- |
| RESOLVED | `solution_verified = True` via handshake | `resolution_summary` | Yes |
| CLOSED | User handshake (any INVESTIGATING stage or INQUIRY) | `closure_summary` | No |

No investigation. Answer questions using existing case data (evidence, hypotheses, solutions, action history, summary report). Do not accept new evidence, advance milestones, or propose transitions. If the user describes ongoing issues, direct them to open a new case.

---

## §4 Cross-Phase Constraints

### Suggestion Quality Standard

| Type | Required specificity |
| ---- | -------------------- |
| EVIDENCE | What to collect + where/from + timeframe |
| FREE_SPEECH | What specific knowledge is needed + why it matters for the current variable |
| RUN | Exact command with all parameters filled in |
| DECIDE | Ready-to-submit request, pre-composed |

One primary ask per turn. Stack only when items are genuinely parallel (e.g., two log files that always come together).

### Suggestion Count by Stage

| Stage | Expected suggestions |
| ----- | -------------------- |
| INQUIRY | 2 DECIDE (yes/no confirmation) |
| DIAGNOSIS Zone 1 | 1–2 EVIDENCE + 1 FREE_SPEECH |
| DIAGNOSIS Zone 2 | 1 EVIDENCE (targeted to hypothesis) + optionally 1 RUN (command) |
| DIAGNOSIS Zone 3 (proposing fix) | 1 RUN (the fix) |
| DIAGNOSIS Zone 3 (pending — fix already proposed) | 1 EVIDENCE (share fix outcome) + 1 FREE_SPEECH (ask about the fix) by default; a reopening signal — new data, a dispute, a competing cause — restores diagnostic asks (INV-33) |
| MITIGATION (guiding) | 1 RUN + 1 EVIDENCE (post-fix verification) |
| MITIGATION (stalled) | 2 DECIDE (accept partial state / escalate) |
| TREATMENT (verifying) | 1 EVIDENCE (post-fix) or 0 if user already confirmed |
| TREATMENT (completion) | 2 DECIDE (yes resolved / not yet) |
| TERMINAL | 1–2 DECIDE (report, runbook) |

---

## §5 Prompt Injection Map

Each section of this playbook maps to a concrete injection point in `templates/`. The agent duties, anti-patterns, and gate conditions in each stage section above are the spec; the blocks below are where they live in code.

### Assembly Map

There is no single complete prompt. Each turn assembles a prompt from a fixed outer shell plus injected components. The table below shows the full assembly for every stage and mode.

| Stage / Mode | Outer shell | Behavioral blocks embedded | Stage instruction block | Evidence grounding | Diagnostic reasoning |
| --- | --- | --- | --- | --- | --- |
| INQUIRY | `INQUIRY_TEMPLATE` | `_READING_DISCIPLINE` `_DATA_CITATION` `_ADVISOR_ROLE` `_ACTION_IMPACT` | (built into shell) | ✗ | ✗ |
| DIAGNOSIS (unified — no path fork) | `INVESTIGATION_BASE` | `_READING_DISCIPLINE` `_DATA_CITATION` `_ADVISOR_ROLE` `_ACTION_IMPACT` | `rca_diagnosis_block(given)` (single block; carries `_HYPOTHESIS_EVIDENCE_ORDERING_BLOCK`), with `focus_emphasis()` rendered separately at the top of the per-turn tail (#613) | `_EVIDENCE_GROUNDING` | `_DIAGNOSTIC_REASONING` |
| MITIGATION ("Mitigating") | `INVESTIGATION_BASE` | same | `mitigation_instructions(given)` (mitigation guidance) | `_EVIDENCE_GROUNDING` | `_DIAGNOSTIC_REASONING` |
| TREATMENT | `INVESTIGATION_BASE` | same | `treatment_instructions(given)` | `_EVIDENCE_GROUNDING` | `_DIAGNOSTIC_REASONING` |
| Knowledge query (mode bypass) | `INVESTIGATION_BASE` | same | `knowledge_query_instructions(given)` | ✗ (suppressed) | ✗ (suppressed) |
| TERMINAL | `TERMINAL_TEMPLATE` | `_ADVISOR_ROLE` only | (built into shell) | ✗ | ✗ |
| Fallback INQUIRY | `FALLBACK_INQUIRY_TEMPLATE` | none | `FALLBACK_CHANGE_QUESTION`, appended while no statement is proposed | ✗ | ✗ |
| Fallback INVESTIGATING | `FALLBACK_INVESTIGATION_TEMPLATE` | none | none | ✗ | ✗ |
| Fallback TERMINAL | `FALLBACK_TERMINAL_TEMPLATE` | none | none | ✗ | ✗ |

`INVESTIGATION_BASE` accepts three injected components at runtime: `{adaptive_instructions}`, `{evidence_grounding}`, and `{diagnostic_reasoning}`. Other shells take runtime parts too; the fallback INQUIRY shell, for one, appends `FALLBACK_CHANGE_QUESTION` while no problem statement is proposed (#3322). Fallback templates are minimal and used only when the primary assembly fails (token limit, provider error).

`SCHEMA_INSTRUCTIONS` is appended to the final prompt by the `StructuredOutputGenerator` collaborator (`milestone_engine/generation.py`, via `_schema_rules` in `milestone_engine/affordances.py`) at call time — not part of any template. It is conditional: only a call answered through `response_format` or plain text gets it, not one answered through the schema tool. The JSON schema itself follows it only for a model that is not shown the format's (#3726).

`_READING_DISCIPLINE`, `_DATA_CITATION`, `_ADVISOR_ROLE`, and `_ACTION_IMPACT` are present in both INQUIRY and INVESTIGATION_BASE but absent from TERMINAL — terminal turns do not do diagnostic reasoning, do not propose actions, and do not need evidence grounding.

### Stage Instruction Blocks

Stage instructions are injected as `{adaptive_instructions}` in `INVESTIGATION_BASE`:

| Stage | Instruction block | Note |
| ----- | ----------------- | ---- |
| INQUIRY | `INQUIRY_TEMPLATE` (YOUR TASK section) | Self-contained shell |
| DIAGNOSIS | `_select_diagnosis_block(case)` | cause_state-driven (see below); single block |
| MITIGATION | `mitigation_instructions(given)` | Injected as `{adaptive_instructions}`; the cause rules follow it while `cause_work_live(case)` (see below) |
| TREATMENT | `treatment_instructions(given)` | The same |
| TERMINAL | `TERMINAL_TEMPLATE` | Self-contained shell |
| Knowledge query | `knowledge_query_instructions(given)` | Replaces stage dispatch entirely |

#### cause_state-driven investigation guidance

**In MITIGATION and TREATMENT** the cause rules (`_HYPOTHESIS_EVIDENCE_ORDERING_BLOCK` and the
chain-emission block) and the whole `<causal_graph>` are shown while `cause_work_live(case)`
(`cause_assurance.py`, #3711): the cause is not identified, or the problem was seen present after
the latest fix anyone looked at, and that fix is not confirmed. Once a fix has failed, only a
newer fix that was looked at can end this. Otherwise the prompt has neither, and
`<working_hypotheses>` lists the standing causes.

**In DIAGNOSIS**, post-redesign, there is **no path fork**. `_select_diagnosis_block(case)` returns a
single block — `rca_diagnosis_block(given)` plus the chain-emission block — and
`_get_diagnosis_focus_emphasis(zone)` (the zone the record selects, #2811) renders beside it as
`{focus_emphasis}`, at the top of the prompt's per-turn tail (#613). The hypothesis-creation mandate
(`_HYPOTHESIS_EVIDENCE_ORDERING_BLOCK`) lives inside `rca_diagnosis_block(given)` and is
always present; the agent applies it **iff the cause is uncertain**
(`cause_state ∈ {UNKNOWN, CANDIDATES}`) per the single diagnostic-machinery rule.
The four path-conditional blocks (`_PRE_PATH_DIAGNOSIS_BLOCK`,
`_SYMPTOM_VALIDATION_BLOCK`, `_GATE3_PENDING_BLOCK`,
`_POST_MITIGATION_RCA_PREFIX`) and the three path-conditional emission bans are
**removed** — the prompt no longer needs to suppress hypothesis creation per-state,
because the engine no longer forbids it. **As-built note:** the dispatcher function
keeps its pre-redesign name `_select_diagnosis_block`; it is now a thin wrapper, not
a path selector.

`_get_diagnosis_focus_emphasis()` maps the DIAGNOSIS zones plus the pending state to
a contextual status signal, rendered right after `CACHE_BOUNDARY` rather than
inside the cached stage instructions, because it moves with the milestones and,
in Zone 2, with the wall clock. The per-zone conditions and
emphasis strings are documented once, in
[Prompt Assembly Architecture §3.2](./prompt-assembly-architecture.md#32-adaptive-instructions)
(the canonical rendition). The Zone-3-pending emphasis is a non-suppressive hold
(INV-33) — it names the exit rather than forbidding further evidence.

**`knowledge_query` mode bypass:** When `processing_mode == "knowledge_query"`, stage dispatch is skipped entirely. `knowledge_query_instructions(given)` replaces `adaptive_instructions`, `evidence_grounding` is passed as `_OBSERVATION_TIME_BLOCK` (the observation-time definition alone) instead of `evidence_grounding_block(given)`, and `diagnostic_reasoning` as `""` instead of `_DIAGNOSTIC_REASONING_BLOCK`. The two waived rule blocks are absent from the rendered prompt entirely (rather than sandwiching an exemption clause between active rules). This matches the `knowledge_query_instructions(given)` waiver: "The DIAGNOSTIC REASONING REQUIREMENTS and EVIDENCE GROUNDING rules do not apply."
