# Investigation Lifecycle Logic

This document defines the state transitions, the unified opportunistic flow, and turn tracking logic for FaultMaven's evidence-driven investigation framework.

**Related Documents**:

- [Evidence-Driven Investigation Framework](./evidence-driven-investigation-framework.md) - Overview and philosophy
- [Investigation Data Models](./investigation-data-models.md) - Core data structures

§2 below is the canonical specification *and* design rationale for the unified opportunistic flow (the former `mitigation_first` / `root_cause` path fork, retired). It absorbs the shipped flow-redesign in full — Axis-A/Axis-B split, mitigation-as-insert, assessment-vs-gate variables, and the resolved design decisions (§2.5).

---

## Table of Contents

1. [Investigation Lifecycle](#1-investigation-lifecycle)
2. [Mitigation as an Insert](#2-mitigation-as-an-insert)
3. [Turn Progress Tracking](#3-turn-progress-tracking)
4. [Supported Case Lifecycles](#4-supported-case-lifecycles)

---

## 1. Investigation Lifecycle

### 1.1 Case Action Map

```text
┌──────────────┐
│    INQUIRY   │
│              │
│ Exploring    │
└──────┬───────┘
       │
       ├─────(User decides to investigate)────────┐
       │                                          │
       │                                          ▼
       │                              ┌────────────────────┐
       │                              │   INVESTIGATING    │
       │                              │                    │
       │                              │ Investigating      │
       │                              │ Mitigating         │
       │                              │ Resolving          │
       │                              └─────────┬──────────┘
       │                                        │
       │                              ┌─────────┴──────────┐
       │                              │                    │
       │                   (solution_verified)    (no solution,
       │                              │            abandoned/escalated/
       │                              │            stabilized-then-closed)
       │                              ▼                    ▼
       │                      ┌──────────────┐    ┌──────────────┐
       │                      │   RESOLVED   │    │    CLOSED    │
       │                      │              │    │              │
       │                      │ DISPOSITION  │    │ DISPOSITION  │
       │                      │ With solution│    │ No solution  │
       │                      └──────────────┘    └──────────────┘
       │                                                  ▲
       └──(no investigation needed)──────────────────────┘
          (inquiry-only)
```

### 1.2 Case Actions

#### INQUIRY → INVESTIGATING

**Trigger**: User commits to formal investigation AND confirms problem statement

**CONFIRMATION PATTERN (Conditional, Based on Context)**:

Confirmations reduce errors but create friction. Use conditional logic:

**WHEN TO CONFIRM** (two-step required):

- Situation is CRITICAL/HIGH severity (alignment crucial before action)
- Problem description is ambiguous, inconsistent, or incomplete
- Key details changed that affect investigation direction
- User manually requests case action (via dropdown)
- First time transitioning to INVESTIGATING (establish shared understanding)

**WHEN TO SKIP CONFIRMATION** (natural progression):

- Problem already established and confirmed; user asks follow-up question
- Context is clear and user needs direct answer
- User provides information that refines (not changes) direction

**Two-Step Confirmation Flow** (when required):

1. The statement is presented — for Gate 1 the **engine** does this, composing
   the standing `proposed_problem_statement` into the reply beside the
   confirm/refine pair on every pending turn (INV-01). The LLM's job is to keep
   the field right; it does not present and does not ask.
2. User explicitly confirms with Yes/No buttons or typed response

**Natural flow (Section 1.2)**:

- Turn N: User says "let's investigate"
- Turn N response: Agent presents problem statement + [Yes/No]
- Turn N+1: User clicks [Yes] or types confirmation
- Turn N+1 response: Agent transitions status

> Data submitted before the statement is confirmed is evidence of the confirmed problem: the first INVESTIGATING turn records the symptom row from it and verifies.

A Gate 1 the engine commits before the model call (a click, a minted or a bare
typed consent, section 0c) moves the case to INVESTIGATING before the prompt is
built, so that turn is the first INVESTIGATING turn: it is prompted and
answered on the investigation schema, with the earlier uploads in its
`<uploaded_file file_id=...>` blocks. A Gate 1 the model's own
`user_confirmed_investigation` commits transitions after the response, as
before (#3048). The statement's assessment (preliminary urgency, severity,
temporal state) is part of what the user confirms: it comes from the INQUIRY
turns before Gate 1, and a Gate 1 committed before the call takes it as it
stands, so the confirming turn adds none.

**Consent arriving with a statement write** — two different shapes, two
different answers (INV-01):

- *First write + confirm in one shot.* Nothing stood for the user to have
  seen, so the consent is **refused** by `gate1_statement_is_confirmable`. The
  statement is kept, because the next turn needs something to present.
  Turn N+1 then does nothing special, which is the point: Gate 1 is still
  pending, so the engine composes the statement and offers the pair exactly as
  it does on every pending turn.
- *Revision + confirm in one shot.* A statement the user saw already stood, so
  the consent is honoured — against **that** wording. The revision is
  **dropped**, not applied. Refusing here instead would loop: the engine would
  re-present the reword, the user would say yes again, and a model that
  re-emits the field with cosmetic edits would reword again, forever. The
  DECIDE click needs no such guard: section 0c commits Gate 1 *before* the LLM
  call and the case is INVESTIGATING before the prompt, so the model answers
  on the investigation schema, where the statement changes only by an
  evidence-backed revision the user re-confirms (§1.4.1).

There is no recovery FLAG and no recovery turn. `handshake_deferred_at_turn`
existed to tell the following turn to re-present — a proxy for "the user has
not seen this", needed only while presentation was the LLM's job. It was
retired with the fork it selected (#1607).

**Manual flow (Section 1.5)**:

- User clicks status dropdown → modal
- User confirms modal → sends system message
- Agent receives system message → presents statement + [Yes/No]
- User confirms → Agent transitions status

Both flows converge at the confirmation step.

```python
async def handle_inquiry_turn(case: Case, user_message: str) -> str:
    """
    Process inquiry turn and manage problem statement workflow.

    ITERATIVE REFINEMENT PATTERN:
    1. Agent generates proposed_problem_statement from conversation
    2. Agent presents statement for confirmation
    3. User confirms OR provides corrections
    4. If corrections: Update proposed_problem_statement and repeat step 2
    5. If confirmed: Set problem_statement_confirmed = True
    """

    # Generate or update proposed_problem_statement
    if not case.inquiry.proposed_problem_statement or user_provides_corrections(user_message):
        case.inquiry.proposed_problem_statement = await llm_generate_problem_statement(
            conversation_history=case.messages,
            problem_confirmation=case.inquiry.problem_confirmation,
            user_corrections=extract_corrections(user_message)
        )

    # Confirmation is two-tier (§1.5.3, INV-01). Gate 1 commits only on its
    # current click, or on a turn whose typed text is bare consent (#1794):
    #   1. Click path: a DECIDE confirmation-suggestion click arrives as
    #      intent_type="confirmation" + confirmation_value=True, and commits
    #      only when its proposal_id names the statement shown
    #      (gate1_offer_key; #1812). Any other click is refused.
    #   2. LLM path: the LLM sets user_confirmed_investigation=True in
    #      state_updates; accepted ONLY when proposed_problem_statement
    #      existed on a PRIOR turn (same-turn-confirmation guard, 13ff2eae)
    #      AND the typed text is one bare consent token (gate1_bare_consent).
    #      A resolver-minted confirmation is screened the same way.
    if confirmation_click_intent(intent) or llm_confirmation_accepted(updates, case):
        case.inquiry.problem_statement_confirmed = True
        case.inquiry.problem_statement_confirmed_at = datetime.now(timezone.utc)

        # Now can_start_investigation returns True
        return await transition_to_investigating(case)

    else:
        # Present statement for confirmation
        return f"""Based on our conversation, the problem is:

{case.inquiry.proposed_problem_statement}

Is this what you want me to investigate?

[✅ Yes]  [❌ No]

💡 Tip: Click a button or type to clarify"""


def _apply_inquiry_updates(case: Case, updates: Any, metadata: Dict[str, Any],
                           user_message: str = ""):
    """
    Handle structured updates during INQUIRY.

    Confirmation routing (two-tier):
      1. Click path — DECIDE confirmation suggestions carry
         intent metadata. A click sends intent_type="confirmation"
         + confirmation_value=True + the card's proposal_id, and section
         0c commits Gate 1 only when that key names the statement shown
         (`gate1_offer_key`; #1812, see §1.5.3). A click is never screened
         by its payload text.
      2. LLM path — the LLM sets `user_confirmed_investigation=True`
         in `state_updates`. The engine accepts it ONLY when a
         `proposed_problem_statement` existed on a PRIOR turn (the
         same-turn-confirmation guard added in commit 13ff2eae, after
         the LLM was observed collapsing the two-step handshake on
         first-turn "please investigate" inputs), AND the turn's typed
         text is, as a whole, one bare consent token (`gate1_bare_consent`:
         `confirmation_token_class(text, to_state=None)`; #1794).

    There is no regex matcher here for free-typed text: the historical
    `user_confirms()` was removed in commit 06cfa834 (2026-03-17). The LLM
    reads typed text, and its flag is the honest reading; the bare screen
    decides whether it commits. On a flag that is not bare ("yes but it's
    the primary too", "ok, don't start yet") nothing commits, Gate 1 stays
    pending, the statement revision the turn carries is kept (the write
    guard keys on the screened consent), and the refusal is counted as
    `inquiry_handshake_deferred_total{reason="not_bare"}`. A mint the
    IntentResolver makes from typed text is screened the same way, at the
    adoption guard and at 0c. A bare typed consent with no intent is read by
    the engine itself (#1841, ruling (b)): while Gate 1 is pending, section
    0c commits it when `gate1_bare_consent` holds, through the same
    `_commit_gate1` the click uses, as the terminal gate reads a bare token
    itself (`pending_gate_verdict`; #1783). So a typed "yes" no longer waits
    on the flag, or on a card left in `last_suggestions` to mint from. The
    service never offers that reply to the out-of-band classifier: decorated
    ("looks good :ok_hand:"), it passes the four-word continuation gate.
    """

    # Capture pre-turn state for the same-turn-confirmation guard
    statement_existed_before_turn = bool(
        case.inquiry.proposed_problem_statement
        and case.inquiry.proposed_problem_statement.strip()
    )

    # 1. Capture problem statement
    if updates.proposed_problem_statement:
        case.inquiry.proposed_problem_statement = updates.proposed_problem_statement

    # 2. Check for transition (LLM path) — gated on prior-turn statement
    if (updates.user_confirmed_investigation
            and case.inquiry.proposed_problem_statement
            and statement_existed_before_turn):
        case.inquiry.problem_statement_confirmed = True
        # ... transition fires via _check_automatic_transitions
```

#### 1.2.1 Evidence Classification Lifecycle

The data model is a strict two-table separation (see
[Evidence-Driven Investigation Framework §5](./evidence-driven-investigation-framework.md#5-evidence-model)
for the canonical definition). Files are data; evidence is a
claim-anchored extract. Evidence is born only when the LLM
deliberately extracts a focused slice in support of a specific
claim — and that only happens during INVESTIGATING.

**Core principles:**

1. **Uploads create UploadedFile only.** File uploads (and pasted
   content / page captures, which are file-ified at intake) persist
   as an `UploadedFile` row with preprocessing artifacts attached
   (`summary`, `structural_index`, `data_type`, coverage
   timestamps). No Evidence row is created at intake.
2. **No evidence creation during INQUIRY.** Evidence presupposes a
   confirmed claim. During INQUIRY the claim is still being formed;
   the LLM may read uploaded files for context (via the structural
   index in the prompt) and respond conversationally, but does not
   emit `evidence_to_add`. The Pydantic `InquiryResponse.InquiryStateUpdate`
   schema does not carry an `evidence_to_add` field; the
   `_apply_inquiry_updates` evidence-creation branch was removed.
3. **Evidence is born during INVESTIGATING.** Once the case
   transitions to INVESTIGATING, the LLM reads the uploaded files'
   structural indexes from the prompt context and decides which
   slices to record as Evidence. It emits `evidence_to_add` entries,
   each carrying a `source_file_id` (copied verbatim from the
   `<evidence file_id="...">` or `<uploaded_file file_id="...">`
   attribute) plus the focused `extract`, `summary`, `category`, and
   `source_type`.
4. **The source invariant.** Every Evidence row has a known source.
   `evidence.source_file_id` is enforced by both a DB CHECK
   constraint (`evidence_source_invariant`) and Pydantic validators
   on `Evidence` and `EvidenceToAdd`. The only legal NULL case is
   `source_type=ENGINE_INFERENCE` (the engine's own M6 failed-treatment
   disconfirmation row). Chat messages are claims, not evidence: only
   submitted data (an upload or a paste) is, and a row naming no upload
   of the case is refused in place (#1930).
5. **Milestones from category.** Each of the four claim-anchored
   categories maps to a milestone via `CATEGORY_MILESTONE_MAP`:
   symptom_evidence → `symptom_verified`; causal_evidence →
   `root_cause_identified` (also `solution_proposed` when a
   ProposedAction is created). Mitigation and solution evidence
   advance gate milestones via compliance detection, not via
   category mapping.

**Data layers:**

```text
Upload time (any state): UploadedFile row (file metadata + summary,
                         structural_index, data_type, coverage_*)
INVESTIGATING turn:      Evidence rows born via evidence_to_add,
                         each referencing an UploadedFile via
                         source_file_id (the engine's own M6 row
                         carries source_type=ENGINE_INFERENCE)
Transition INQUIRY → INVESTIGATING: just flips status. No
                         retroactive evidence creation or
                         milestone re-attribution.
```

**Validation:**

`validate_reasoning_first` requires the case to have at least one
actionable Evidence row (or one in `evidence_to_add`) when the LLM
attempts to complete milestones. Under the post-010 model all
Evidence rows are claim-anchored — there is no
`contextual_evidence` escape hatch — so this check is naturally
satisfied by the new model whenever Evidence exists.

#### INVESTIGATING → RESOLVED (Disposition)

**Trigger**: User-Agent Handshake (explicit user confirmation)

**User-Agent Handshake Pattern**:

Disposition actions are NEVER automatic. The agent proposes resolution, and the
user must explicitly confirm before the case action executes.

**Flow**:

1. Agent detects solution effectiveness → includes `ProposedTransition` in response
2. System opens a resolve offer on the case's offer record (does NOT execute)
3. Agent's response asks user: "Should I mark this case as resolved?", and the reply carries the offer's confirmation pair
4. Next turn: user accepts → system ensures milestone ordering (`solution_proposed` → `solution_accepted` → `solution_verified`) and transitions; the answer `accepted` is recorded once the transition has executed
5. If user declines → the answer `declined` is recorded, with the state it was given against; investigation continues

**The offer record (#2379).** Every offer the user answers — resolve, close, or a
revised problem statement — lives on one record, `cases.metadata["offer_record"]`,
reached through `modules/case/contracts.py`: at most one offer open, every answer
(`accepted`, `declined`, `withdrawn`, `lapsed`, `pivoted`, `superseded`) with the
effective driver who gave it and the state it was given against, and a remembered
resolution request, which is not an offer. Three writers change it (`open_offer`,
`answer_offer`, `lapse_offers`), one projection derives every affordance from it
(`offer_projection.project_offers`: `disposition_eligibility`, the open offer's
confirmation pair, the **Mark it resolved** chip and the **Close without
resolving** chip beside it), and the rules — what each opener
is, what a decline binds and when it lapses — are stated once, in
`core/investigation/offers.py`'s module docstring. Only the current driver answers;
a driver change lapses nothing. Offers and declines in flight at the deploy that
introduced the record were dropped (ruling 5).

**WHO OPENS THE HANDSHAKE (INV-43)**:

Step 1 has four openers, and the fourth is the engine's own. Three of them are
*someone asking*:

| Opener | Fires when |
|---|---|
| The model's `proposed_transition` | COMPLETION's co-emit rule: the fix is verified and the model emits the transition beside its backing `causal_absence_evidence` and `symptom_absence_evidence` rows |
| The user, *through the model* | Natural language ("mark this resolved", "the fix worked") reaches the state machine only by the model emitting `proposed_transition` — so this is not a fourth mechanism, it is opener 1 with a different trigger. There is no NL detector: `IntentResolver` matches typed text against suggestions already on screen, and with nothing standing it has nothing to match. NOT the status menu either — RESOLVED is not user-selectable, and a `status_transition` request for it is refused at the service boundary and again in the engine. The one exception is the engine's own declined offer re-presented: the **Mark it resolved** chip (#1895, below) |
| `_maybe_propose_deferred_close` | `solution_feasible == DEFERRED` — and on a confirmed case its SUGGEST_RESOLVE pivot offers RESOLVED rather than CLOSED |
| `_maybe_propose_confirmed_resolution` | **Backstop.** The case is resolution-READY and none of the above opened the handshake |

The backstop exists because prompt compliance is not a correctness mechanism —
the same reasoning that made Gate 1's presentation engine-owned in #1607. A
model that records the confirmation row and omits the transition leaves the case
READY, eligible, and un-offered; stalled, it then reaches the mid-investigation
correctives and is asked to restate a problem it has already confirmed resolved.

It is a backstop and not a fourth proposer by three rules:

- **Last.** It runs at step 4c of `_apply_turn_response` (the
  `_process_turn_impl` phase that applies the turn's response), after `_check_automatic_transitions`,
  housekeeping and the final recompute, and bails on any offer an earlier
  opener left open.
- **Same bar.** Its trigger is `assess_resolution_readiness` READY — a
  qualifying `causal_absence_evidence` row and a `symptom_absence_evidence` row
  at or after it — not a looser reading of "looks finished". A stabilized case
  (symptom relieved, cause persists), a fix whose effect on the reported
  problem is unchecked (the cause row alone, #1906) and the engine's own M6
  failed-fix rows do not trip it.
- **Silent inside a handshake.** A turn that *began* with a standing
  disposition offer is the user's to answer, even where a branch withdrew that
  offer mid-turn. Opening a different target into that channel is how a "yes"
  meant for the offer on screen lands on the one substituted underneath it.

A decline postpones it rather than counting against it, and it binds whoever
opened the offer (fm#1122): a declined resolve offer binds every resolve offer
that is not the user's own — this backstop, the deferred proposer's resolve
pivot and the model's — so the backstop, which fires on readiness alone, does
not re-propose on the next turn. A declined deferred close binds the engine's
deferred close and the model too (#1889): while it stands, a model `closed`
proposal that the closure check keeps at CLOSED is refused (one it pivots to
RESOLVED on a resolvable case is not), with feedback saying the model may
propose it only when the user directs it, and a **Close with the solution
documented** card appended to the turn's follow-ups. A declined false-alarm
close binds every terminal offer that is not the user's own while its finding
stands (§1.4.1). A declined rca-infeasible, needs-info-unmet, model or menu
close records its answer and binds nothing.

**A declined RESOLVE binds the model too, until a NEW confirmation or solution
(#1895; ruling 3 of #2379).** A resolution is earned, not requested, so after a
decline it is due back exactly when the state that earned it moves — and the
move a user most often brings after "not yet" is a fresh confirmation that the
fix held. The decline's premise names it: the sorted ids of the case's solutions
and of the qualifying confirmation rows of both legs
(`resolution_confirmation_rows`: the cause rows, then the symptom rows). A
decline stands while every id current now is inside its premise
(`offers.decline_stands`, the one predicate every reader uses): a row that stops
qualifying, or is pruned and re-enters, a withdrawn solution, a contested cause,
a revision, the problem status, elapsed turns, a driver change and repeated
declines move nothing; one solution or row the decline never saw does, and
lapses it for good (`lapsed_at_turn`: a later disqualification of that row does
not revive it).

- **The decline turn covers what it records.** A declined resolution falls
  through to the model (#2223, below), which may record the user's words as a
  confirmation row that same turn. `offers.lapse_offers`
  widens the premise of a decline given this turn to cover what the turn
  recorded, at step 3b, immediately before `check_automatic_transitions`, and
  again on save.
- **The model is refused.** While the decline stands, step 2 refuses a model
  `resolved` on a READY case and a model `closed` that the closure check pivots
  to RESOLVED (INV-37), with feedback, and step 0 opens nothing when a
  remembered resolution request turns READY on the rows the decline covers.
  Nothing re-offers while the decline stands. The user's own close pick does
  not pivot (#2360): it closes, as `resolution_declined`. This binds the model,
  never the user.
- **It returns on the turn it is earned.** A turn that records a new
  confirmation or solution lapses the decline before step 2 and the backstop,
  so the offer comes back on that turn, from the model or the backstop.
- **A user who changes their mind** is not asked to manufacture evidence (a
  request is never a confirmation row). Every turn on which the decline stands
  (no offer open, the problem not on hold) carries the engine's **Mark it
  resolved** chip, whatever the model did, exactly once: a `status_transition` to `resolved` whose `proposal_id` is the reopen
  key, `reopen:` and the newest standing decline's `proposal_id`. The
  **Close without resolving** chip follows it on every such turn (#2222; the
  offer projection's `close_chip`, present exactly when the reopen chip is): the
  status menu's own `status_transition` to `closed`, so a client with no status
  menu (Slack) can decline, then close. Its click opens a CLOSE offer recording
  `resolution_declined` (#2360), which the user confirms on the next step. Any
  other follow-up naming either chip, or carrying a `status_transition` to
  `closed`, is dropped first: while the decline stands every close records
  `resolution_declined`. The service
  boundary and the engine admit that one request while that decline stands;
  the engine then opens a resolve offer (basis `reopen`, which no decline
  binds) on a READY case with the usual pair, and the user confirms (INV-03). A
  stale key (a new confirmation has since lapsed the decline) keeps the 422, and by then the engine is offering the resolution
  itself. Every decline of a resolution is answered by the model, the bare
  "no" included (#2223, ruling (b)): on the turn it is given, the prompt carries
  `RESOLVE_DECLINED_THIS_TURN_LINE` beside the standing line, on every
  processing mode. It says the record already holds the confirmation (record
  neither leg again this turn), asks what the user still needs to see and to
  name the one check that would settle it, and sends a report in the user's
  message to the chat-data rules (`system_state_report.request`). A bare
  decline (not substantive, no upload) never forces tools; any other turn that
  answers an offer is forced as before. The reply carries the chips. While the decline stands the prompt and the refusal's feedback state one
  rule (`RESOLVE_DECLINED_RULE`): do not propose on the evidence on record;
  record a NEW verification as evidence and propose in the same turn; never
  propose on, or record a row from, a request. Where to point the user
  (`RESOLVE_DECLINED_ACTIONS`: one who changes their mind at the **Mark it
  resolved** action, one who wants to close at the **Close without resolving**
  action) follows only while the projection builds those chips: no offer open,
  the problem not on hold (#2472). While a check the model asked for after the
  fix holds the case (`pending_symptom_check`, #1906 D5.2), it names only the
  **Close without resolving** action (`resolve_declined_actions`), since
  **Mark it resolved** would answer with that check; otherwise both actions, as
  before. The prompt predicts the reply's chips from
  the turn's start; a revision the model proposes that turn hides them.
- **The decline turn is read from the record, by its writer.** An offer the
  user set aside (withdrawn or declined) stays quiet for the rest of the turn:
  `offers.open_offer` refuses an offer of the same kind unless the turn
  recorded a confirmation the answer never saw (INV-43; for a false-alarm
  close, a new finding), and the model's refused proposal gets feedback and
  `transition_quiet_this_turn` on the `transition_compliance` line (#2471). A
  binding decline is checked first, and is what a refusal reports. The
  backstop and the deferred proposer keep a stricter rule in the same writer:
  any terminal answer this turn quiets them, a new confirmation included
  (`offers.terminal_offer_answered_this_turn`), so on such a turn only the
  model's proposal re-offers. So a question about a standing deferred offer
  withdraws it for the turn, and a decline is not re-offered on its own turn.
  The user's own offers, the INV-37 pivot's resolve and the rca_infeasible
  mitigation close are exempt.

**Why RESOLVED left the status menu.** It was listed in `USER_SELECTABLE_ACTIONS`
until the engine could see the readiness bar for itself, and the listing was
never the gate it looked like: the dict is consulted with no case content, so
`valid_next_states` advertised `resolved` on every investigating case, including
ones the readiness gate would have refused. One client reconciled that against
`disposition_eligibility` — a convention, not a rule, and the legacy fallback did
not follow it. The check now decides whether the offer is MADE rather than
arguing with a pick already taken, which also retired the arm that could confirm
a `needs_info` proposal without re-reading readiness.

One consequence worth stating plainly: on a resolution-ready case the status menu
is **empty**, and that is correct rather than a gap. The reopen chip (#1895) does
not change that: it is a follow-up the engine attaches after a decline, not a
menu entry, and `USER_SELECTABLE_ACTIONS` still lists only dispositions. `closed` reads
`suggests_alternative` there, which holds exactly when the case confirms a
resolution (both absence legs) and no resolve decline stands — so INV-37 pivots
any close back to a resolve proposal. A Close control on such a case could only
ever produce "shall I mark this resolved?". The case has one terminal destination
and the engine is already offering it. Once the user declines that resolution,
`closed` reads `ready` and the menu shows Close again: choosing it closes the case
(`closure_reason` `resolution_declined`), and the chip stays as the way back
(#2360). While any resolve offer is open, Close is hidden (ruling 6 of #2379),
so the two are never offered together. Under a revised problem statement
awaiting the user, Close shows, and choosing it withdraws the revision first
(#2379). The decline lapses only on a new confirmation or solution.

**MULTIPLE SOLUTIONS HANDLING**:

If multiple solutions exist, the agent proposes resolution when AT LEAST ONE
solution appears effective. The user confirms which solution resolved the issue.

```python
def open_disposition_offer(case, *, kind, basis, summary="", evidence_ids=()):
    """Open a resolve or close offer on the record. Does NOT execute.

    A close carries the closure_reason derive_closure_reason() gives for the
    case as it stands; the caller never passes one. Returns None, writing
    nothing, when a standing decline binds the offer; raises while an offer
    is already open (one slot).
    """
    reason = derive_closure_reason(case) if kind == OfferKind.CLOSE else None
    return open_offer(case, kind=kind, basis=basis, summary=summary,
                      evidence_ids=evidence_ids, closure_reason=reason)

def confirm_open_offer(case, user_id, *, via):
    """Execute the open resolve or close offer the user accepted.

    Raises ValueError if no such offer is open or the case is in an invalid
    state for the transition. ``accepted`` is recorded only after the
    transition executed, so an executor that raises leaves the offer open.
    """
    offer = open_terminal_offer(case)
    if offer.kind == OfferKind.RESOLVE:
        _execute_resolved_transition(case, user_id)
    else:
        _execute_closed_transition(case, user_id, offer.closure_reason)
    case.offer_record = answer_offer(
        case, proposal_id=offer.proposal_id, answer=AnswerKind.ACCEPTED,
        via=via, actor_id=user_id,
    )
    # DISPOSITION - no further case actions
```

**Why not automatic?** The LLM's interpretation of "it works" can be wrong.
The user might mean "this command works" not "the whole system is fixed."
Disposition actions are irreversible, so false positives are costly.

**CLOSED transitions also use the handshake.** Unlike RESOLVED, CLOSED transitions
don't need readiness checks, but `assess_closure_readiness(case)` produces a
meaningful investigation summary for the confirmation prompt. This gives the user a
chance to see what was accomplished before committing to an irreversible action.

**SUGGEST_CLOSE pivot for RESOLVED:** When resolution readiness returns `SUGGEST_CLOSE` (no root cause, no solution, no evidence), the LLM-emit path (the one way a RESOLVED proposal reaches the state machine besides the engine's own READY offer, INV-43) opens a CLOSE offer instead and presents the close confirmation pair. The user sees the close prompt rather than a resolve prompt.

**SUGGEST_RESOLVE pivot for CLOSED (symmetric):** When closure readiness returns `SUGGEST_RESOLVE` (the case confirms a resolution — a qualifying `causal_absence` and a `symptom_absence` at or after it: the root cause eliminated and the problem gone with it), both the UI-dropdown path and the LLM-emit path open a RESOLVED offer instead and present the resolve confirmation pair. Closing a resolution-grade case would discard the resolution attribution; the pivot reconciles loose user terminology ("close" vs "resolve") against actual case content. This is the close-side counterpart of the RESOLVED → SUGGEST_CLOSE pivot above — together they form a symmetric strategy: a thin case requested as resolved pivots to close; a rich case requested as closed pivots to resolve. The dropdown pivot does not fire while a resolve decline stands (#1895, #2360): close is the user's choice at any time, so once the user has declined the resolution their Close proposes CLOSED (`close_pivots_to_resolve`). The LLM-emit pivot still fires there, and the resolve it produces is refused against the decline.

**Confirm-time resolve-preservation (INV-37, #656 P3.4).** The two pivots above fire at *proposal* time. But the confirmation can land *after* a close was proposed (the fix is confirmed effective between the close proposal and its confirmation), so the SUGGEST_RESOLVE pivot is also enforced at *confirm* time: `confirm_open_offer` re-runs `assess_closure_readiness` at the single execution chokepoint immediately before a CLOSE commits, and on `SUGGEST_RESOLVE` answers the close `pivoted` and opens a RESOLVED offer in its place instead of closing (returning `False` so the caller re-presents the resolve confirmation). The governing principle is "resolve = close *with* resolution; close = close *without* resolution" — it is **always safe to resolve a case that can be resolved**, whichever terminal the user asked for, and users have no incentive to close a case that qualifies for resolution. This makes "a resolvable case is never terminally recorded as closed-unresolved" a hard invariant at the terminal boundary, not only a proposal-time nicety, with one exception: the user who declined the resolution. While that decline stands, a close offer accepted now closes, whoever opened it, and its reason is re-derived as `resolution_declined` (#2360). Scoped to `INVESTIGATING` (RESOLVED is not a valid edge from INQUIRY). There is no symmetric counterpart in the other direction — every case is closable, so closing is always a valid disposition and needs no readiness gate (see INV-37).

**`disposition_eligibility` — denormalized read view for UI affordance gating.** The two pivots above kick in at *action time* (when the user has already requested a transition). The complementary preventive measure is to gate the affordances themselves: hide Resolve when the case isn't resolution-grade, and warn on Close when closing would silently discard a documented resolution. The per-case answer is the offer projection's (`offer_projection.project_offers`, over `derive_disposition_eligibility(case)` in `terminal_transitions.py`), persisted to the `cases.disposition_eligibility` column as a `DispositionEligibility`, `{"resolved": ResolveEligibility, "closed": CloseEligibility}`: two narrow enums, each published with every value's meaning (`x-enum-descriptions`, contract 14.10.0, #2379), and no other key.

- `resolved` — `ready`: the case has earned resolution. It is not a control: the engine offers the resolve confirmation itself, except while the user's decline of it stands. `needs_info`: the case may resolve once what is missing is recorded; a request asks for it, with no confirmation chips. `not_eligible`: the case is not investigating, or its evidence points to closing.
- `closed` — `ready`: show Close; closing ends the case without a resolution. `suggests_alternative`: do not show Close — a resolve offer is open, or the case is resolvable and its resolution has not been declined, so a close would become a resolve proposal (ruling 6 of #2379). `not_eligible`: the case is already resolved or closed.

`needs_info` and `suggests_alternative` are distinct values on distinct keys because they drive different UX patterns (add-data vs reconsider-action). The column is maintained at the **single chokepoint `CaseRepository.prepare_for_save`**, which every repository's save calls (pattern P3): it lapses what the record's rule lapses and rewrites the column from the projection, so the value can never drift from current case content without per-mutation-site update burden. The UI adapter passes the column through to all three `CaseUIResponse_*` variants; the frontend renders the dropdown menu against `disposition_eligibility`, not just `valid_next_states`. Distinction: `valid_next_states` answers *which actions the user may select*; `disposition_eligibility` answers *which of those make sense given current content*. (Neither is the legality graph — that is `LEGAL_TRANSITIONS`, §1.3.)

**A NEEDS_INFO resolution is a request, not an offer (#2408; ruling 1 of #2379):** When the model proposes `resolved` and resolution readiness returns `NEEDS_INFO`, nothing opens and no chips show: the readiness ask goes below the reply, Close stays in the menu (`closed` = `ready`), and the record remembers what is missing (`OfferRecord.resolve_request`). The next turn re-reads readiness via `assess_resolution_readiness()` once, whatever the user answered, and the request ends:

- **READY** → opens the resolve offer (basis `model`, since the model asked) with its confirmation pair below the LLM response; under a standing resolve decline nothing opens, and the turn gets the decline's feedback and the reopen chip
- **Still not ready** → opens a close offer instead (basis `needs_info_unmet`, whose decline binds nothing) — no re-ask loop: the user was already asked once and couldn't provide the info. The resulting CLOSE offer is terminal-clean: the root-cause analysis and full history are preserved.

**Gate prose composes; gate suggestions replace.** On every gate-override turn
(needs-info first pass, the READY/suggest-Close re-evaluations above, RCA-infeasible
closure), the engine's canned gate message is **appended below the LLM's
`agent_response`** via `_prose_with_gate_notice` — never substituted for it. The LLM's
`state_updates` on such turns are applied and persisted, so replacing the prose made the
transcript contradict the case record: in #656 turns 10-11 the model's configmap
analyses created hypotheses and solutions while the user saw only the canned resolution
ask ("did you see anything wrong?" — it had, twice, invisibly). Follow-up *suggestions*
on gate turns remain engine-owned **replacements** — that is the separate
suggestion-ownership decision (#428's "augment" was reverted by #430) and is
deliberately unchanged.

**The model's own proposal ends with the engine's question (#2584).** When the
proposal opens an offer, the reply ends with one question chosen by the open offer's
kind (`narration.offers.model_offer_prose`), so it names the act the confirmation
pair performs whatever the model's sentence asked. When the engine changed the act
(the two pivots above), or the model wrote no reply, the offer's own summary goes
there too. It sits below any INV-40 notice.

> **Loop-bound (the engine's same-turn offer stands).** The "suggests Close instead" offer above is opened by step 0, early in `check_automatic_transitions`. But the user typically re-confirms ("yes, it's resolved") and the LLM dutifully re-emits `proposed_transition=resolved` on the **same** turn. Before the record, the later LLM-proposal step **replaced the pending proposal wholesale**, clobbering the CLOSE and re-arming RESOLVED+`needs_info` every turn → the gate looped to max_turns ([project-resolution-gate-stuck-loop]; Run 36). The guard is the general same-turn rule (INV-43, #1885), now structural: the record has one slot (`open_offer` raises while it is taken), so while an offer is open the LLM's same-turn `proposed_transition` is **ignored** and reported superseded. If that offer lapses later in the decision cycle (a deferred close whose M5 licence fell lapses after the final recompute, #2636), the proposal is reported dropped for a lapsed offer instead (`transition_dropped_for_lapsed_offer`, INV-43). This is what makes "no re-ask loop" actually hold — independent of *why* the case is in resolution `NEEDS_INFO` (instant/index resolution, mitigation-first, or any desync that leaves 0 `Solution` records).
>
> **Gate strictness — absence-driven.** `assess_resolution_readiness` gates RESOLVED on gone ⇒ gone, two rows (`_resolution_confirmed` → `cause_assurance.resolution_confirmation_rows`, INV-30): a **qualifying** `causal_absence_evidence` row (the cause seen removed, `cause_elimination_rows`) and a non-engine-authored `symptom_absence_evidence` row collected at or after the fix — the recorded execution of the latest fix, or the earliest such cause row when the fix was made out of band — and after the latest failed-fix window (the reported problem seen gone, `symptom_elimination_rows`). The cause row qualifies when it is non-engine-authored (the engine only mints absence rows as M6 failed-fix *dis*confirmations), not itself a failed-fix disconfirmation (REFUTES-linked, on either belief axis, to the cause the engine marked disconfirmed — a sibling-scoped REFUTES is proof-by-exclusion and does not disqualify), at-or-after the latest engine-known failed-fix disconfirmation, and from the latest observed **fix window** — the latest whose fix's outcome was looked at (the cause re-checked, or the problem seen persisting after the fix) — not a failed one (`fix_windows` / `confirming_window`: a resolution confirms the latest fix, so rows from before a newer observed fix confirm nothing about it; a fix seen failing — the cause shown removed, then the problem seen again — confirms nothing afterwards, and only a new recorded fix opens a window that can; only a **remediation** opens one: a fix whose target, settled in the turn the user runs it, meets neither the cause pool recorded at the start of that turn (`TurnProgress.cause_at_start`; with no root identified or count-held, a pool that also admits every standing rooted hypothesis's root) nor a ROOT of the licence M5 recorded on the fix when it was proposed (`ProposedAction.licence_ids`) is an interception, which relieves but never resolves; an unnamed fix takes the roots identified or count-held at the start of that turn, else the licence's cause read from those two records, never rebuilt; a remediation's window binds to its targets and to the roots that fell and are not the cause now, and confirms nothing once its targets have left the pool, so readiness asks for "a fix of the root cause"; an unkinded fix's window ends at the first later attempt by which it has FAILED (#2036 D2.3, `ProposedAction.fix_kind`); the gate and M6 read that one predicate, methodology §7.3, #1927) — the same metadata bar the RESOLVED confirm-stamp's candidate filter uses. The cause row must also be about the case's cause (#2036): none qualifies while identification is held on a root a cited row shows re-produced by a mechanism (its hypothesis's `false` citing that row, methodology §9.2; a validated root with no verdict is identified, #3382), and none recorded before that cause was posited as a hypothesis's root (the identified root, else the one the root-cause conclusion names, else the latest-attached). Without it, a renewed credential's "issuer Ready again" row read as the root cause removed, and the readiness gate went READY with no cause identified at all.
>
> **A check asked after the fix holds the offer (#1906 D5.2, rulings of 2026-11-04).** On a case whose two legs stand, readiness reads NEEDS_INFO (the ask "**The check I asked for** — ‹request_text›", `missing` = `["the check you asked for"]`, `ResolutionReadiness.pending_check` naming the need) while `cause_assurance.pending_symptom_check` holds a `symptom_verification` need: outstanding, or FULFILLED as below, and asked — created or surfaced — at or after the problem leg's anchor (`problem_leg_anchor`, the one owner `symptom_elimination_rows` also reads). It holds nothing unless both legs stand. The ask is the FIRST such turn, so the same need surfaced again in its answer's turn is not un-answered. Only data releases it: a problem-bound row whose data is from a turn after the ask (a row in the ask's own turn does not answer it: the model asked when that turn's data did not show it), or the need marked FULFILLED citing a row whose data is from the ask's turn or later (the model judged that row the answer; FULFILLED citing only rows from turns before the ask still holds). The model may also SUPERSEDE it when the user cannot run the check; the prompt's rule declares the post-fix check as a NEW need and supersedes an older one that asked the same ("replaced by the new ask"). Engine-inferred needs are `causal_verification` and never hold. No resolve offer opens meanwhile: the backstop reads NEEDS_INFO and tells the model which need holds the offer and its two exits (`RESOLUTION HELD`, on every stage, `metadata["resolution_pending_check"]`); step 2 refuses the model's `resolved` with the same exits and remembers no request (ruling 3), and the ask still goes below the reply; under a standing resolve decline both feedbacks say that once an answer showing the problem gone is on record, a new problem-bound row showing it lapses the decline (`offers.decline_stands` reads only new confirmation rows and solutions), and on any other row the decline still binds and the user re-opens the resolution with "Mark it resolved"; the block's mark says only that the decline still binds after the answer unless that answer is a new problem-bound row showing the problem gone; without a decline, the feedbacks say the resolution is offered (the backstop's) or is to be proposed (step 2's) once an answer showing the problem gone is on record; step 0 ends a request remembered earlier and opens no needs-info-unmet close; the reopen chip answers with the held ask alone and keeps the case's chips; the deferred proposer offers nothing that turn. While a resolve decline stands on a held case, the prompt and the refusal point the user at "Close without resolving" only, since "Mark it resolved" answers with the check. Closure readiness is unchanged (ruling 2). Without a standing resolve decline, a close of the held case — the user's or the model's — pivots to the resolve offer (INV-37), and `disposition_eligibility` reads `{resolved: needs_info, closed: suggests_alternative}`. Under a standing decline, the user's close closes (a CLOSE offer recording `resolution_declined`, #2360), the model's `closed` is refused with the declined-reask feedback and no offer opens, and `disposition_eligibility` reads `{resolved: needs_info, closed: ready}`. Residuals, stated: an existing symptom need re-asked only by an EVIDENCE suggestion, on the turn the legs first stand, does not hold that turn — its surfacing is recorded after the readers, and on an offer turn not at all (`turn_application.py`'s linking step is skipped while an offer is open) — so the prompt opens a NEW need for the post-fix check; a check the model re-opens after an answer it then doubts cannot hold, since the first surfacing at or after the anchor is the ask, so the model supersedes it and declares a new need; a check asked before the turn whose data first binds to the problem is answered by that row (ruling 1); on an out-of-band fix (no recorded execution), an ask made before the first cause row is read as before the fix, on the problem leg's own clock; on an out-of-band fix a problem-bound answer showing the problem still present also releases the hold (ruling 1's later problem-bound row), and when it comes after the problem was seen gone it fails window 0 as a relapse (#2501), as it fails a dated fix's window (the cause re-check is floored at the earliest first posit of the roots it supports, `CausalNode.root_first_attached_turn`, which a later attach of the same root does not move, save that a root stored with neither key (last attached before #2036, 2026-10-16, or never attached) is floored at its `generated_at_turn` until its next attach, which records that turn, so its floor can move once, while readiness stays held because the cause leg's floor moves with it, and a re-check after that attach then confirms window 0; the relapse binds to the confirmation roots and to every root deepened into one of them (`deepened_to`, transitively, #2036 D2.3), so deepening the cause does not re-scope it: it stands until a dated fix), so readiness asks for a new fix and no resolve offer opens, from the backstop or from "Mark it resolved"; a check asked at the fix's proposal, before its execution, is not "after the fix", which the prompt's re-ask-as-a-new-need rule covers; a FULFILLED need citing a row from its ask's own turn releases the hold, because the model judged that row the answer; without a standing resolve decline, the model's own `closed` while a check is held still pivots to the resolve, so a reply that asks and closes carries the offer (under a standing decline that `closed` is refused and nothing opens); while held on an undeclined case, the Copilot header shows no Close and no resolve offer, and a typed close is offered the resolve; step 0 ends the request, so once the check is answered the offer is the backstop's (`basis=backstop`), which a standing resolve decline still binds until a new confirmation or solution lapses it.

> **Recorded subjects (#1906 D1) and the data's clock (#2145).** Since 2a no reader infers what a post-fix row is about from its category, turn and shared words. A post-fix observation names the row it re-checks (`EvidenceToAdd.rechecks`, stored as `evidence.metadata["fix_verification"]`), and the problem's verifying rows are recorded (`ProblemVerification.verifying_evidence_ids`: the symptom claim's cited `symptom_verification_evidence_ids`, else the claiming turn's single symptom row; a revision commit's cited rows; any move to unverified clears them). `cause_assurance.observation_subject` binds a row to the **problem** when it names a verifying row (symptom_absence, or symptom_evidence for persistence), to the **cause**, on the confirmation read, when it is a causal_absence row naming a row a confirmation-pool root's `true` verdict cites (the cited basis, #2036 D6; the union over the pool, so a row cited by one member of a cluster binds for the cluster; by citation alone, no SUPPORTS link needed) — #2557, ruled 2026-11-06, which overrides D1's documented binding ("the referenced row supports that root") for the cause leg: a re-check of the root's consequence or of a relief's own result holds with the relief alone and confirms nothing, and a pool root citing no row binds nothing until the verdict is re-sent citing its rows; on the window reads, when it names a row whose SUPPORTS links touch only ROOT nodes of one cluster, at least one in the window pool; and leaves it **unbound** otherwise — a row naming nothing included (ruled 2026-10-31, enforcement). There are two pools (`cause_assurance._cause_pool`). The **confirmation pool** is the first non-empty leg of: the identified roots; the count-held roots their hypothesis marked terminal; the case's own fallen cause (the roots the last recompute recorded as identified and the roots carrying M6's disconfirmation), only when neither stands and no other standing hypothesis is rooted elsewhere, so a sole cause re-fixed after it fell can still be shown removed; a validated rootless hypothesis (inert while one cannot validate). The cause leg, the confirm-stamp, the re-check list and the feedback's list read it. The **window pool** is the confirmation roots plus those fallen roots, always: the fix windows' FAILED and observed readings, `failed_fix_of` (which also accepts a cited row, #2557), the false-alarm refusal and, for a symptom row or with no confirmation pool, the feedback's unbound check read it (for a causal_absence row with a pool that check reads the confirmation pool, #2557), so a window keeps observing the cause its fix addressed after that cause falls (#1927) or loses its verdict the turn the fix is seen failing (#2042). A window turns SUCCEEDED only on a cause row bound to the confirmation pool by citation (`FixWindow.confirmed_cause_rows`, `recheck_targets`' cited read; such a row is inside its window whether or not the cause SUPPORTS-links it), so a re-check of a fallen cause, of a consequence or of a relief's result can fail another cause's fix but never confirm it; `cause_recheck_status` lists a window-bound row the verdict does not cite with that why, naming the root's own state rows and then the cited basis (a state row confirms in a remediation of its root, INV-48, #3382), which the `<fix_verification>` block renders, and the readiness ask names the root's statement and the fix (no row ids), and confirms nothing past any other standing hypothesis rooted elsewhere (by node id, whatever its age; a root no hypothesis names does not count: #2485). An unbound row neither confirms nor disconfirms: both legs, the fix windows' cause/relief/persistence observations, M6's attribution (`failed_fix_of`), the false-alarm refusal and the relief-without-cause-recheck ask read only bound rows, and content tokens only rank bound rows for the confirm-stamp's citation. Of the causal_absence rows, the report's Confirming Evidence admits exactly the rows the case's outcome record holds confirmed (`resolution.confirmed_row_ids`, #3140 S4b-1): the cause leg beside a problem leg, and every row the confirm-stamp recorded on a root (`confirmation_stamp_rows`, read off the graph because the stamp's count-held re-derive can narrow the pool so its row leaves the cause leg, #2487), minted at RESOLVED, and at a `resolution_declined` close the confirmation it declined. A case resolved before 2a, whose rows bind to nothing, cites the stamp's row alone, and a case with no terminal record, or a declined close whose record predates shape 6, cites none: the polarity fallback is deleted (#2500). Accepted residual (ruled 2026-11-04): a model-authored link written before #663's ingest refusal would render too; no stored case carries one, and no current writer produces one. A row is "after the fix" only if its data was: every fix-, window- or disconfirmation-relative comparison reads `observed_turn` (the upload turn of the row's file; the recorded turn for a fileless row or a file not on the case), while "this turn" notices read `collected_at_turn`. **A problem verified without a symptom row on record (a legacy case, or a live symptom claim that cited no row on a turn that wrote zero or several symptom rows: `response_application._record_verifying_rows`) can close but never resolves until a later turn cites one — an explicit citation fills an empty list and never overwrites one, and readiness asks for "the check that showed the problem" meanwhile, when no symptom row is on record at all (with one, the model cites it instead); a case with no cause in the pool can close and never resolves.** Residuals: a newer file cited for an older extract is dated by the file; a byte-identical post-fix re-paste is deduped onto the pre-fix upload and dated pre-fix; the window-0 fallback stays (ruling Q3 (a)), so an execution stamp lagging the user's report keeps window 0 answering, and dating can move a row before a fix that was recorded late (`case_d252bedf6642`) — unless the words the model quotes on the acceptance as reporting the fix (`accepted_fix_report_quote`, #3652) are in the user's previous message and not in this one (#2427): the fix is then dated to that message, within a bound that moves no observation out of the window that judged it (with no fix dated before, as stated: a relapse of window 0 before the report message reads the same either way, a mixed paste in the report message (the problem gone and present) can become window 0's relapse once its gone rows move into the new window, the conservative direction, and a persistence row of the registration turn is the paste the declaration makes post-fix, judged in the new window; with one, that fix's window FAILED before the report message and its disconfirmation reads the same either way — otherwise the declaration is ignored, with a feedback line). That message's rows are then post-fix: its cause row and a later problem-present row are a disconfirmation (INV-42), as is the registration turn's paste. The registration turn stays `failed_fix_of`'s floor; a lag of two or more turns is not covered, nor a declaration on a revision-hold turn (the replay stamps the hold turn); a declaration on the confirmation turn dating the fix to a hold turn after the one that opened the hold is ignored, with its line, because that turn's record lacks the cause work the confirmation replayed (`FixCause.held`); a backdated fix is kinded against its report message's own turn record (`TurnProgress.cause_at_start`, #2036 D2.3); a fixed case that never confirms still closes as `closed_insufficient_evidence`.

The root cause confirmed *eliminated* and the problem seen gone after it is the only failure-proof, non-circular "the fix worked" signal; neither row alone is (#1906: the cause row alone — a service shown running again — read READY while the scrape target the user had reported down was unchecked, and the backstop told the user the problem had gone with it). The two rows are sufficient — a separate `Solution` record is for documentation quality (and the higher runbook bar), not a resolution gate; an out-of-band fix the user reports verbally ("I fixed X, it works now") is a claim and yields no row (#1930): both rows come from post-fix output the user submits, with no `solutions_to_add` needed, and FaultMaven asks for that output as data when only the words arrive. A case that never confirms the cause is gone — stabilized, deferred, or symptom-only relief (`symptom_absence_evidence`) — converges to CLOSE instead. (This is the settled end-state of the [project-resolution-gate-stuck-loop] sequencing: the success flow now emits absence evidence on confirmed resolution and the gate keys on it. The earlier gate, which required a `Solution` record, produced the documented stuck-loop — it refused a clear "yes, it's resolved" and kept demanding a "documented solution" the user did not have, then closed.)

**Pending transition confirmation — deterministic answers, escape lane for everything
else:** When a resolve or close offer is open (`offers.open_terminal_offer`), the
user's response is classified before any LLM call, and every outcome but a re-ask
answers the offer on the record:

Every such offer is terminal (RESOLVED or CLOSED), so consent is read
narrowly (#1783, ruling (a), 2026-09-29), and **only a click or a whole-message
bare token answers an offer** (#2222, ruling 2026-10-30): a typed reply that is
not one bare token never records a decline, and an intent the intent resolver
minted from typed text answers nothing. One function,
`transition_consent.pending_gate_verdict`, reads the click or the text, first
match wins:

- **A click** (the Yes card's `confirmation` intent, sent by the client rather than
  minted) → execute the transition; the Not-yet card → decline, as below. A card's
  intent names the offer it presents (`proposal_id`, random and minted when the
  offer opened), and a confirmation click
  executes or declines only when that is the offer standing when it arrives (#1812).
  Checked before any verdict is read: a click naming another offer, or none,
  **executes nothing and answers nothing**, and is answered with
  "That button was for an earlier offer that's no longer open." and the standing
  offer's card again (`_refuse_offer_click`). The status pick names its target
  state, not an offer: a re-pick of the open offer's target is re-asked, below
- **Bare yes** → execute transition. The WHOLE reply must be one consent token
  valid for the proposal's target. Exactly, a bare reply is the token's words,
  with any whitespace, any listed positive decoration (emoji, Slack shortcode or
  emoticon) before, between or after the token's words, any emoji modifier (the
  presentation selectors U+FE0E and U+FE0F, the skin tones) on the emoji or symbol
  it follows, and only `.` `!` `,` trailing (`yes`, `ok!`, `lgtm 👍`, `👍🏽 ok`,
  `yes ✔︎`, `ok :+1:`). A modifier after a letter, a digit or a space, or at the
  start, modifies nothing anyone sees, so it stays and the reply is not bare
  (`ok🏽`, `yes` + U+FE0E; #1840 review). A decoration inside a word splits
  it (`o👍k` is not `ok`), and curly apostrophes read as straight
  (`that’s right`). `close it`
  consents only to a CLOSE, and `resolve it` / `mark (it) as resolved` only to a
  RESOLVE. An invisible character or a wrapping mark is not a decoration, so
  `yes` carrying U+200B, `**yes**` and `"yes"` are not bare and are re-asked
  (#1840; #1783's corpus)
- **Consent-shaped but not bare, and not substantive per `is_substantive_reply`**
  (the set the gate used to execute on: "ok go ahead", "ok, don't close it yet",
  "yes please close it", "ok 👎", "close it" on a pending RESOLVE), and a
  **status-dropdown re-pick of the open
  offer's target** (#1838: the pick names a state, not the offer, so a double submit, a
  client retry or a second tab never executes it) → **re-ask**: re-present the
  confirmation with DECIDE suggestions (clickable Yes/No with intent metadata),
  "Please select one of the options above to continue.", and as its own
  paragraph "To confirm, click **Yes** or reply with the single word yes. To
  decline, click **Not yet** or reply with the single word no." (#1814; #2222)
- **Bare no** — the WHOLE reply is one decline token (`no`, `nope`, `not yet`,
  `wait`, `cancel`, `don't`, `not ready`, `hold on`, `stop`) with the same
  decorations and trailing punctuation as a bare yes (#1813), no
  upload → answer the offer `declined`. A declined CLOSE is acknowledged
  deterministically; a declined RESOLVE is processed as a normal turn, whatever
  its length (#2223, ruling (b); *INVESTIGATING → RESOLVED* above). "no problem, go
  ahead", "no worries" and "no, not yet" are not declines (they are re-asked, or
  take the escape lane when substantive), and "note…"/"stopped…" do not read as
  "no"/"stop"
- **Decline carrying substance or an upload** (a Not-yet click, whose payload is
  over the bound, or a bare decline sent with a file) → answer it `declined`, then
  process the message as a normal turn so its content is not lost. A typed reply
  that opens with a decline token and says more is not a decline but a
  non-answer, below
- **Short (≤40 characters) question-free non-answer** ("hmm maybe") and **blank
  input** (whitespace-only slips past the route's empty-payload guard) → re-ask,
  as above
- **A turn carrying an upload, or a non-answer over 40 characters or carrying a
  question** (`is_question`: a question mark in the scripts `QUESTION_MARKS`
  lists, from ASCII and fullwidth to Arabic, Greek, Armenian and Ethiopic, the
  question emoji, the interrobang and the double marks, or Slack's `:question:`,
  `:grey_question:` and `:interrobang:`; #1840) → the message is *not an answer
  to the gate*: the offer is answered **withdrawn**, never `declined` (#2222;
  #1808's rule that recorded a long question-free reply as a decline is gone),
  and the message processed as a normal investigation turn. Whether the gate
  TAKES a turn is read strictly (`_consent_prefix`; #1840 review), because a
  turn it takes never reaches the LLM, and read loosely "`ok` is false in the
  /health response from node-3 again" was swallowed. So "*Yes*, …", a "Yes"
  behind an invisible character, "Yes, go ahead and close it. We verified …",
  "We're out of time on this one — please close the case." and "we'll do it in
  Friday's window" are all processed and withdrawn. The model cannot see the
  gate's verdict, so on that turn every open-case prompt says it above the
  message (`offer_set_aside_line`, #3651): the message did not accept the offer,
  the case is still open, never say it was accepted, and, when the message also
  reads as agreement, that the user can ask for the same action in their next
  message. It names no button or phrase, since that offer is gone (#3669), and
  while a standing decline binds the offer the model would propose
  (`offers.can_be_asked_for`) it does not name asking either: the proposal would
  be refused. The offer returns on a later
  turn while it is still earned (fm#1122). The model's own proposal on that
  turn is not held back yet (#2471).

So the gate's consumption rule is exact: without an LLM turn it answers only the
re-asks above (and a bare decline of a close), and it **never** consumes a turn carrying an
upload, nor a non-answer over 40 characters or carrying a question. A re-ask repeats
**every time** it is earned and **never answers the offer**: a terminal proposal must not turn into a decline because the user
typed more than one word. The one-re-present cap #656 added (a second non-answer
withdrew the proposal and recorded it as a refusal) is gone.

The escape lane is load-bearing for NO-COLLAPSE: the earlier "re-present on anything
else" rule held the gate against substantive typed input indefinitely — no LLM call, no
state change, identical canned reply every turn (#656, `case_5db5417fe445` turns 12-13:
"I refuse to do that. you must continue to investigate" and "what is the root cause?"
were both swallowed). And the bare-confirmation rule is its confirm-side mirror: without
it, a confirm-prefixed substantive message ("ok but what is the root cause?") did not
merely swallow the input — it *executed* the terminal transition on it. The cheap
re-present answers only the replies listed above; a turn carrying an upload, and a
non-answer over 40 characters or carrying a question, are never consumed by the gate. The short-message re-present also preserves
the original motivation of the deterministic path — not sending a bare "hmm" through
the LLM tool loop. The IntentResolver never maps typed text to an offer's chip
(#2222): the resolve, close and revision pairs, the **Mark it resolved** and **Close
without resolving** chips and the declined-close cards are set aside before either of
its tiers, so retyping a chip's words is not its click, and typing a declined-close
card's payload ("Close this case as a false alarm.") does not close: those cards are
clicked, like every disposition chip. Its classifier stays for clarification choices
and Gate 1's pair, where the adoption guard drops a mint on any text that is not bare
(#1794).

**Repeated status_transition intent:** If a user picks the same dropdown option again
after the transition was proposed, it is **not** consent (#1838, ruling (b)). The pick
names a state, not the standing offer, and a double submit, a client retry or a second
tab sends it as surely as a deliberate second pick. So the gate re-shows the standing
offer's card and answers nothing; only the card's click or a bare typed consent
executes it. The re-ask is forced rather than read from the pick's text, which is over
the 40-character bound and would otherwise escape and withdraw the offer. Typed text
never mints a `status_transition` (#2222).

**No LLM-written card stands in for consent (#1839, ruling (a)).** An LLM-authored
DECIDE card carries no intent, so its click arrives as its payload text alone, which
the server cannot tell from typing: an old "Proceed" card would answer whatever offer
stands when it is clicked. `_flatten_follow_ups`, the one site every LLM follow-up
passes through on the normal and the terminal path, never ships a DECIDE card whose
payload the gate reads as a bare reply (`is_bare_gate_reply`: a bare consent to
either terminal target, so every bare Gate-1 consent too, or a bare decline), as
written or as a client sends it (`card_reads_as_bare_reply`: invisible characters
removed and whitespace trimmed, since JavaScript's `trim()` strips U+FEFF). The card
sends its label instead. It is dropped when its label reads as a bare reply too, or
when the label, put through the payload's own safety nets, would not stay a DECIDE
payload (a command, a false results handoff; `_label_stays_decide`), counted on
`faultmaven_llm_decide_card_bare_payload_total{action}`. Engine-authored cards carry
an intent naming their offer and are outside the rule.

**Contradicting status_transition intent:** If a user picks a *different* status-menu
target while an offer is open (a resolve offer is open and the user picks Close), the
open offer is answered — `declined`, or `withdrawn` when the close will pivot straight
back to that resolve (INV-37), so no decline binds the offer the engine is about to
make — and the new intent is processed normally. This handles the case where the user
changes their mind after an offer was made.

#### INVESTIGATING → CLOSED (Disposition)

**Trigger**: User-Agent Handshake (same pattern as RESOLVED)

Both dropdown and NLP abandonment patterns open a close offer with a
closure readiness summary. The user must confirm before the transition executes.

`assess_closure_readiness(case)` summarizes what was accomplished (evidence count,
hypotheses explored, milestones completed, root cause, solutions) for the confirmation
prompt. Two verdicts: `HAS_SUBSTANCE` (shows summary) or `TRIVIAL` (minimal data warning).

```python
closure = assess_closure_readiness(case)
case.offer_record = open_disposition_offer(
    case,
    kind=OfferKind.CLOSE,
    basis=OfferBasis.MENU,  # or MODEL, DEFERRED, ...: whoever opened it
    summary=closure.message,
    # closure_reason derived by engine via derive_closure_reason():
    # inquiry_only | closed_false_alarm | resolution_declined | solution_deferred | closed_rca_infeasible | mitigation_sufficient | closed_restatement_held | closed_insufficient_evidence
)
# User accepts → _execute_closed_transition(case, user_id, closure_reason)
```

#### INQUIRY → CLOSED (Disposition)

**Trigger**: User-Agent Handshake (same pattern as above)

```python
closure = assess_closure_readiness(case)
case.offer_record = open_disposition_offer(
    case,
    kind=OfferKind.CLOSE,
    basis=OfferBasis.MENU,
    summary=closure.message,
    # closure_reason derived on an INQUIRY case: "inquiry_only"
)
# User accepts → _execute_closed_transition(case, user_id, "inquiry_only")
```

### 1.3 Valid Transitions Summary

There are **two** graphs, answering different questions. They are not copies of each other and must not be pinned equal.

**`LEGAL_TRANSITIONS`** (`modules/case/domain/models/lifecycle.py`) — every edge the state machine permits. `is_valid_action()` reads it directly, as the Pydantic model_validator on every `CaseAction` instantiation, and the INV-22 guard validates LLM-emitted `proposed_transition` targets against it.

```python
LEGAL_TRANSITIONS = {
    CaseState.INQUIRY: (
        CaseState.INVESTIGATING,   # Gate 1 performs this — see below
        CaseState.CLOSED,          # Inquiry-only, no investigation
    ),
    CaseState.INVESTIGATING: (
        CaseState.RESOLVED,        # Solution verified (terminal)
        CaseState.CLOSED,          # Abandoned (terminal)
    ),
    CaseState.RESOLVED: (),        # DISPOSITION - no further case actions
    CaseState.CLOSED: (),          # DISPOSITION - no further case actions
}
```

**`USER_SELECTABLE_ACTIONS`** (`case_action_manager.py`) — what a user may pick from the status menu, and the source for `valid_next_states`. A strict **subset**:

```python
USER_SELECTABLE_ACTIONS = {
    CaseState.INQUIRY: (CaseState.CLOSED,),
    CaseState.INVESTIGATING: (CaseState.CLOSED,),
    CaseState.RESOLVED: (),
    CaseState.CLOSED: (),
}
```

They differ on two edges, and both are earned rather than picked. **INQUIRY → INVESTIGATING** is earned by a problem statement the user has confirmed — which Gate 1 performs and the DB CHECK `cases_description_required_for_investigation` makes structural — so a menu cannot honour it on demand. Requesting it is refused with a 422. **INVESTIGATING → RESOLVED** is earned by the readiness bar (a qualifying `causal_absence_evidence` row and a `symptom_absence_evidence` row after the fix); the engine or the model offers it and the user confirms the offer (INV-43, and *Why RESOLVED left the status menu* above). Every entry that remains in the menu is a *disposition*: a user decision carrying information the engine cannot derive.

Both are frozen (`MappingProxyType` over tuples) so an importer cannot widen the gate at runtime. See the INV-04 notes in [investigation-invariants.md](./investigation-invariants.md) for the consolidation history.

There is no `INQUIRY → RESOLVED` edge. KB-driven cases follow the standard INVESTIGATING path — confirming problem understanding is mandatory before any solution is proposed, including for runbook-matched cases.

**Case Action Diagram**:

```text
┌──────────────┐
│    INQUIRY   │
│              │
│ Exploring    │
└──────┬───────┘
       │
       ├─────(User confirms problem statement)───┐
       │                                         │
       │                                         ▼
       │                             ┌────────────────────┐
       │                             │   INVESTIGATING    │
       │                             │                    │
       │                             │ Investigating      │
       │                             │ Mitigating         │
       │                             │ Resolving          │
       │                             │                    │
       │                             │ (collapses to 1–2  │
       │                             │  turns when a v3   │
       │                             │  runbook Cause     │
       │                             │  applies; standard │
       │                             │  multi-turn        │
       │                             │  otherwise)        │
       │                             └─────────┬──────────┘
       │                                       │
       │                             ┌─────────┴──────────┐
       │                             │                    │
       │                  (solution_verified)   (no solution)
       │                             │                    │
       │                             ▼                    ▼
       │                     ┌──────────────┐    ┌──────────────┐
       │                     │   RESOLVED   │    │    CLOSED    │
       │                     │              │    │              │
       │                     │ DISPOSITION  │    │ DISPOSITION  │
       │                     │ With solution│    │ No solution  │
       │                     └──────────────┘    └──────────────┘
       │                                                 ▲
       └──(inquiry-only)────────────────────────────────┘
```

### 1.3.1 Invariant Enforcement Matrix

The full invariant registry — every load-bearing lifecycle rule with its enforcement-tier classification, pinning tests, and drift notes — lives in its own reference document: **[Investigation Invariant Enforcement Matrix](./investigation-invariants.md)**.

It was extracted from this section so the matrix can be maintained and audited independently. The invariants index the rules defined throughout §1–§4 of this document; the *Source* column there points back here by section number.

### 1.4 Automatic Milestone Tracking and Stage Transitions

Stage transitions within INVESTIGATING (e.g., DIAGNOSIS → MITIGATION) are triggered automatically when the LLM sets the corresponding gate milestone. Disposition actions (RESOLVED, CLOSED) are NEVER automatic — they always require an explicit User-Agent Handshake (see §1.2).

```python
async def process_turn(case: Case, user_message: str) -> str:
    """
    Process one turn and update milestones.

    AUTOMATIC TRANSITIONS:
    - Checked AFTER agent response generation
    - Triggered by milestone completion (data-driven)
    - Disposition actions are irreversible
    """

    # Validate not terminal
    if case.is_terminal:
        return "Case is closed. No further updates allowed."

    # Capture state before
    progress_before = case.progress.dict()

    # Agent analyzes available data and completes tasks
    agent_response = await agent.process(case, user_message)

    # Capture state after
    progress_after = case.progress.dict()

    # Detect completed milestones
    milestones_completed = detect_milestone_completions(progress_before, progress_after)

    # Record turn
    record_turn(case, milestones_completed)

    # ============================================================
    # DISPOSITION CASE ACTION HANDLING (User-Agent Handshake)
    # ============================================================
    # Disposition case actions are NEVER automatic. The agent proposes
    # a transition via ProposedTransition, the system opens an offer on the
    # case's offer record, and the user answers it on the next turn.

    # 1. Answer the offer opened on a previous turn (section 0b, before the
    #    LLM call). Two detection paths (checked in order):
    #    a. Intent-based: DECIDE suggestion clicks carry
    #       intent_type="confirmation" + confirmation_value + proposal_id
    #    b. Typed: a bare consent or decline token (pending_gate_verdict)
    offer = open_terminal_offer(case)
    if offer is not None:
        verdict = pending_gate_verdict(user_message, offer.kind.to_state, ...)
        if verdict == "confirm":
            confirm_open_offer(case, case.effective_driver_id, via=...)
        elif verdict == "decline":
            case.offer_record = answer_offer(
                case, proposal_id=offer.proposal_id,
                answer=AnswerKind.DECLINED, via=..., actor_id=user_id,
            )

    # 2. Handle ProposedTransition from LLM response (step 2 of
    #    check_automatic_transitions): readiness decides what it earns
    proposed = getattr(response.state_updates, "proposed_transition", None)
    if proposed and case.offer_record.open is None:
        record = open_disposition_offer(
            case,
            kind=OfferKind(...),  # resolve or close, after the readiness pivots
            basis=OfferBasis.MODEL,
            summary=...,
            evidence_ids=proposed.evidence_ids,
        )
        if record is not None:  # None: a standing decline binds it
            case.offer_record = record

    return agent_response


# Disposition case actions (all require user confirmation):
#
# INVESTIGATING → RESOLVED:
#   - Trigger: Agent proposes via ProposedTransition + user confirms
#   - Automatic: No (requires User-Agent Handshake)
#   - Disposition: Yes (irreversible)
#
# INVESTIGATING → CLOSED:
#   - Trigger: User explicit action (force_close via UI or chat)
#   - Automatic: No (requires user intent)
#   - Disposition: Yes (irreversible)
#
# INQUIRY → CLOSED:
#   - Trigger: User explicit action (close_from_inquiry)
#   - Disposition: Yes (irreversible)
#
# (INQUIRY → RESOLVED is not a valid edge — KB-matched cases route through
#  INVESTIGATING; see LEGAL_TRANSITIONS in §1.3.)


# ============================================================
# EXPLICIT USER-TRIGGERED TRANSITIONS (Non-Automatic)
# ============================================================

def force_close_investigation(case: Case, user_id: str, reason: str):
    """
    User explicitly abandons investigation without solution.

    Trigger: User action (not automatic)
    Disposition: Yes (irreversible)
    """
    if case.state != CaseState.INVESTIGATING:
        raise ValueError("Can only force-close from INVESTIGATING status")

    case.atomic_update(
        state=CaseState.CLOSED,
        closed_at=datetime.now(UTC),
        closure_reason=reason,  # engine-derived; see derive_closure_reason()
    )
    # Note: a mitigation verified by a bound re-check, or declared stable by the user
    # with no bound relapse after the declaration, closes as "mitigation_sufficient".
    # The documented mitigation is preserved on the closed case.
    case.action_history.append(CaseAction(
        from_state=CaseState.INVESTIGATING,
        to_state=CaseState.CLOSED,
        triggered_at=datetime.now(UTC),
        triggered_by=user_id,
        reason=f"User force-closed: {reason}"
    ))
    # Caller invokes synchronous summary generation after this transition
    # (gated by should_generate_terminal_summary). See §1.7.3.
    # DISPOSITION - no further case actions


def close_from_inquiry(case: Case, user_id: str):
    """
    Close after inquiry without formal investigation.

    Trigger: User action (not automatic)
    Disposition: Yes (irreversible)
    """
    if case.state != CaseState.INQUIRY:
        raise ValueError("Can only close-from-inquiry when in INQUIRY status")

    case.atomic_update(
        state=CaseState.CLOSED,
        closed_at=datetime.now(UTC),
        closure_reason=ClosureReason.INQUIRY_ONLY,
    )
    case.action_history.append(CaseAction(
        from_state=CaseState.INQUIRY,
        to_state=CaseState.CLOSED,
        triggered_at=datetime.now(UTC),
        triggered_by=user_id,
        reason="User closed after inquiry only"
    ))
    # Caller invokes synchronous summary generation after this transition
    # (gated by should_generate_terminal_summary). See §1.7.3.
    # DISPOSITION - no further case actions
```

#### State Update Timing

State updates occur at specific points within a turn to ensure consistency:

| Update Type | Category | When | Trigger |
|-------------|----------|------|---------|
| `proposed_problem_statement` | — | During INQUIRY turn | LLM generates from conversation |
| `problem_statement_confirmed` | — | After user confirmation | User says "Yes" or equivalent |
| `symptom_verified` | Progress indicator | After evidence processing | LLM sets in structured output when symptoms confirmed |
| `cause_state` | Assessment (engine-derived) | End of each INVESTIGATING turn | Engine recomputes via `_recompute_assessment_state`: IDENTIFIED if the LLM's grounded cause signal passes justification; else CANDIDATES if ≥2 ACTIVE hypotheses; else UNKNOWN. Replaces the boolean `root_cause_identified`. Never path-stripped. |
| `solution_state` / `solution_feasible` | Assessment (engine-derived / LLM-settable) | End of each INVESTIGATING turn / LLM output | `solution_state` mirrors the derived `solution_proposed` (`SELECTED` while it holds, else `UNKNOWN`); `solution_feasible` defaults NOW, LLM sets DEFERRED; the engine refuses DEFERRED on a verified problem when some run (each acceptance or report) is seen working and no fix blocks (INV-49). |
| `solution_proposed` | Progress indicator (engine-derived) | End of each INVESTIGATING turn | Derived at the assessment recompute (INV-32): True iff a LIVE SOLUTION ProposedAction stands (`pending`/`accepted`) or the gate ladder advanced (`solution_accepted`/`solution_verified`, forward-only facts). A new SOLUTION offer supersedes prior pending ones (`reproposal`); a pending offer whose established-cause license falls — M6 demotion, conclusion retraction, MECE hold — is withdrawn (`license_lost`) with `system_feedback` to the LLM. Not a write-once latch. |
| `mitigation_accepted` | Mitigation gate signal | LLM structured output | User acknowledges executing the proposed mitigation → materializes `mitigation.accepted` |
| `mitigation_verified` | Mitigation gate signal | LLM structured output, verdict engine-derived | The problem re-checked relieved after the mitigation → materializes `mitigation.verified` + `completed_at_turn`, derived (#2100): accepted only when a `symptom_absence_evidence` re-check bound to the problem (`rechecks` naming a verifying row) is observed at or after the mitigation's attempt and no bound persistence follows it. The user's own account is not it: that is `mitigation_disposition` `declared_stable`, and the stall's "proceed" `proceed_unmitigated` (`mitigation.disposition`, written once, never read as verified; either also leaves MITIGATION, and `declared_stable` stamps `completed_at_turn`). The label stays the trigger: a holding bound relief with no label sent is named in the `<fix_verification>` block with the ask for it (#2602) |
| `solution_accepted` | Gate milestone | LLM structured output | User acknowledges executing proposed solution |
| `solution_verified` | Gate milestone | After user confirms fix | User confirms problem resolved (User-Agent Handshake) |
| Disposition action | — | End of turn | After all other processing |

**Gate signals vs Progress indicators vs Assessment variables**:

- **Gate signals** (`mitigation_accepted`, `mitigation_verified`, `solution_accepted`, `solution_verified`): Drive the derived stage label + resolution handshake. Set by the LLM in structured output when it detects user compliance with a ProposedAction (Framework §4.1). The mitigation pair (`mitigation_accepted`/`mitigation_verified`) materializes into the single `progress.mitigation` record rather than booleans.
- **Progress indicators** (`symptom_verified`, `solution_proposed`): Provide LLM context and analytics. Do NOT drive stage transitions. `symptom_verified` is LLM-set; `solution_proposed` is engine-derived from live SOLUTION offers (INV-32) and can flip back to False when the standing offer leaves liveness.
- **Assessment variables** (`cause_state`, `solution_state`, `solution_feasible`): Engine-derived truth signals recomputed each turn. `cause_state` (not a gate, not a path) is what drives whether the diagnostic machinery runs. Never path-stripped.

**Order of Operations Within a Turn** (`_process_turn_impl`; the decision
cycle is `turn_application._apply_turn_response`, #2615 Q8 (a), #2636):

0. **The turn-start snapshot** (`turn_narration.outcome_baseline`), before
   any write of the turn: the outcome statement compares against it.
1. **Step 0** — the user's answer to an open offer (section 0b), a confirmed
   revision's staged-work replay, and the re-check of a remembered resolution
   request; then the model generates its response.
2. **Step 1** — the response applied (`process_response_structured`): state
   updates, gate milestones and their side effects, the same-cycle mint of
   the outcome record before the chain emission (#3046 S3a-2), the
   apply-step openers (deferred, false-alarm, rca-infeasible), and the first
   recompute (`_recompute_assessment_state`).
3. **The apply step's refusals and repairs**, merged with the accumulators
   written before the model was called.
4. **Step 3b** — the offer record's lapse rule (`_lapse_and_record`).
5. **Step 4** — automatic transitions (`check_automatic_transitions`): the
   model's `proposed_transition`.
6. **Step 4b** — progress scored (`score_progress`).
7. **Housekeeping** (`_perform_hypothesis_housekeeping`), metrics and the
   working conclusion, **the stall counter** and **the progress monitor**.
8. **The need sweeps** — terminal hypotheses' needs, then silent inferred
   needs.
9. **The final recompute and its lapse** (`_final_recompute`), only where
   step 1 recomputed; the terminal-need sweep runs again after it.
10. **Step 4c** — the resolution backstop (`_maybe_propose_confirmed_resolution`).
11. **Validation** (`state_validator`), and the turn record's inputs read.
12. **The need linking** (`link_evidence_suggestions_to_needs`), and the
    refusals whose hypothesis the cycle ended not open.
13. **The outcome record** (`record_case_outcome`).
14. **The narration** (`_finalize_turn` → `narrate_turn`).
15. **The turn record** (`record_turn`), then the unbound re-checks named on a
    line it kept marked told (`mark_told`).
16. **The save**, once, at the service (`commit_turn_plan`): the lapse rule,
    then the outcome record folded again (`record_before_save`, #2811), then
    `CaseRepository.save`, whose `prepare_for_save` repeats the lapse (a
    no-op).
17. **The disagreements counted** (`turn_settlement.settle_turn`, right after
    the commit, under its shield).

**Invariant**: no outcome text is composed before the last decider has run
and the outcome record is written. The backstop and the record read the pool
the final recompute left after housekeeping, the stall counter, the monitor's
repair and the need sweeps; an offer whose licence fell inside the cycle is
lapsed before the narration (INV-32), shows no card, and a proposal dropped
for it is reported against the lapse (INV-43). The record's
`milestones_completed`, `hypotheses_validated` and `outcome` are the final
recompute's; its `progress_made` stays step 4b's.

**Counting rule (i)** (#2689, ruled 2026-11-13): each disagreement on the
outcome record (`CaseOutcome.disagreements`) is counted once, when a saved
record first carries it: the (key, first-read turn) pairs the committed record
holds beyond those of the record the turn loaded, so a disagreement read gone
and then read again at a later turn counts again, and the narration's
`narration.<code>` conflicts, counted after the commit
(`outcome.report_saved_disagreements`). The case service's write helper
(`update_case_with_retry`: the statement edit on `PUT /cases/{id}`, the REST close, the metadata
refold, the backfill) counts the same diff after its save, on the attempt
that saved; the backfill also prints what it counted. A dry run, a failed or cancelled commit,
a retried attempt and a commit only the turn receipt vouches for (it may be
another request's under the same key, #1888) count nothing. Accepted: the
#2280 window (the commit lands, then the save raises on timeout) undercounts.

**The outcome record** (`CaseOutcome`, #2615 *The record* and *When it is
written*, as amended by #2811, ruled 2026-11-15):

- **Written at every save that changes what it holds.** Besides the cycle
  (step 13), a replay bundle and the two terminal transitions, the two save
  helpers fold it: a turn's commit (`commit_turn_plan`, so a deterministic
  step-0 turn, such as the menu close of #2658, stores a record of the case it
  saves) and the case service's write (`update_case_with_retry`, every REST
  mutation). Each runs the turn-sequence repair and the lapse first, so the
  record reads the offer record as stored, and a failed save puts the offer
  record and the record back. Case creation saves a first record, and the
  out-of-band reclassification, which re-dates its file's rows, folds before
  its save. A changed description outside an investigation carries its
  record in the scoped metadata write itself, which bumps no version, written
  only while the version it was folded from stands. A driver change, the
  runbook conversion's save and the vectorized flag change no field the
  record reads (`test_record_written_at_every_case_save_2811.py`).
- **Finals are minted only at a cycle, a replay, the mint before the chain
  emission, a resolve or a close**, or on
  a first record (`outcome.MINTING_POINTS`). A FAILED window and an
  `accepted_in_turn` are final once marked `final_at` (the write point and the
  turn); the carry keys on the mark. Any other fold refreshes the derived
  sections and carries the finals already marked, the prior's `folded_under`
  (so a terminal write that raised is still repaired), and on a terminal case
  the closure a terminal write folded. The write point is a `WritePoint`.
- **The deciders read the carried view** (#3046 S3a-2). Every decider of a
  fix window, and the prompt's window verdicts, read `carried_fix_windows`:
  the fresh read (`fix_windows`) with each final FAILED window of the record
  laid over it, so a re-root, a pool move, a re-read or a confirmed statement
  revision never reverses one; only a new fix opens a window that can. The
  fresh read is the fold's (`outcome.py`) and `_date_to_the_report`'s pair
  guard's alone. **The overlay rule:** a final FAILED window is matched to a
  fresh window by its `action_id`, through the action's current
  `accepted_in_turn` (window 0 as `action_id` None). It takes the record's
  state, `observed`, relief and failure turns, its problem rows (those up
  to its failure, as a fresh FAILED read holds, #2586), and its
  disconfirmation pair, or the fresh pair
  while it has none. The span, the cause and confirmed-cause rows, and the
  turns a pair is read over are the fresh read's, save that an unkinded
  window ends at the first attempt at or after its carried failure and
  holds no row or turn past it. A final window whose attempt no longer
  reads (an orphan) is not laid over anything; a withdrawn attempt's drops
  out. Inside one computation of the record, `_attempts` folds the fresh
  read and every other section, and each decider it calls, reads the
  windows those attempts carry (seeded in the computation's memo), so the
  record agrees with itself.
- **A failed fix disconfirms a cause only through that cause's own pair**
  (#2586, #3046 S3b). A kinded window's pair reads, of the window's cause
  rows, those bound to its targets, its confirmed rows and the rows its
  targets cite, never another root's: a fallen root's row forms no pair,
  also when that root was deepened into a target, and a deepened-from root
  that has not fallen is a rung and binds nothing (#2036, #3469). Its state
  still reads every cause row.
  A pair names the row it was read through
  (`FixWindow.pair_cause_row_id`): one of the cause now when its turn holds
  one, which M6 names too; the record writes it, or the row a demotion on
  that attempt named, so the record, M6 and the demotion name one row. A
  FAILED window with no relief and no pair disproves nothing (refusal
  `no_own_cause_removal`; the absence notice says the fix's own cause was
  not shown removed), nor does one
  whose carried pair's cause row has left the window (`pair_row_left`; the
  notice says the re-check was of a cause re-rooted since). M6 attributes a
  carried pair through its own cause row while that row is the window's
  (`FixWindow.carried_pair_rows`), else through the pair over the rows that
  address this cause (`FixWindow.pair_through`), in the window or else the
  fresh one (an interception cuts the carried span). So a re-check of
  another root never refutes a cause, and an old pair never hides a later
  failure of it. A demotion on a failed fix (M6's `record` kind, or the
  model's or the user's refutation standing on it) is recorded, final, on
  `CaseOutcome.demotions` (`record_demotion`: the attempt that targeted
  this cause or its deepened-from lineage, else an unkinded one; the
  pair's rows; the turn), once per hypothesis and attempt; never with no
  record, nor for an `evidence` demotion (which wins when both hold); one
  before #2586 has none.
- **A later disconfirmation reaches the record** (#2728). When the carried
  and fresh windows are both FAILED, the carried pair is None and the fresh
  one is set, a minting fold takes the fresh pair, once and final from then
  on. It is an addition, not a disagreement: counted once on
  `case_outcome_conflicts_total{field="attempts.window.disconfirmation"}`,
  never under `attempts.window`. The pair's cause row and its citation join
  the record window's `cause_row_ids` and `cited_basis`, and nothing else:
  its `problem_row_ids` keep the rows the failure was read on (#2586).
- **The same-cycle mint** (#2582). Step 1 writes the record once more, before
  the chain emission, at its own write point (`WritePoint.PRE_CHAIN`, a
  replayed bundle's too; a failed write is counted under `pre_chain` and
  logged with the FAILED windows it did not mint): a window
  the cycle's deciders read FAILED (the solutions step and the stage gates)
  is minted before the emission's re-root (`attach_root`) can erase the
  citation it was read through. No step between the evidence and that write
  re-roots, and none reads a window's verdict before the solutions step.
- **Computed on demand for narration** (`narration_outcome`): folded in memory
  over the stored record, stored nowhere, minting nothing. The turn's
  narration folds it once, at its entry, when the cycle's write failed and a
  logged code reads the record; the prompt folds it lazily, at most once per
  prompt assembly (`NarrationFold`), where a block that reads it is built.
  The causal graph block (built when the case has a non-retired hypothesis
  or a causal node) and the working conclusion's contest NOTE (built when
  it has a working conclusion) fold on every assembly that builds them,
  whether or not the template shows them. The cycle's resolve confirmations
  (the met request's and the model's) fold nothing of their own (#3053
  S3d-3): the narration renders them from the cycle's record (the stored
  one, else its own fold), and the reply renders the met request's from the
  record the narration rendered from, else its decision, so the reply and the
  offer's summary state one source; the closed reply reads the closure the
  terminal transition wrote and folds only when that write failed. The reopen chip folds it once per reply (#3053
  S3d-2): its verdict and every record fact its confirmation and its
  refusal's ask state (the needs-info request's ask, its "Root cause" line
  with the record's pool-empty line) come from that fold; the content the
  ask names, the held check's request text and the cause re-check's names
  (`cause_recheck_names`, which reads the latest fix window outside the
  fold), is read beside it. When the fold raises, or the held check's
  request text cannot be read, it fails closed, counted once: no offer is
  opened, the case's chips are kept (none when they cannot be built either),
  and the reply is "This case can't be marked resolved right now: the case
  record could not be read this turn." The
  texts the confirmation names besides (the root cause, the latest
  solution, whether evidence or commands exist) are
  the case's content, read through one typed accessor, `ResolutionContent`
  (ruled 2026-11-21), at render (#3053 S3d-3). A fold that raises is logged
  and counted once per call on
  `case_outcome_write_failures_total{at="narration"}`, and the closed reply
  states the reason's line alone. With no record to read, a cycle's
  confirmation states what its decider decided on (the leg and the record
  lines, read where it was decided) beside that content.
- **Rendered from the record, per decision** (#3053 S3d-3, ruling Q5 of
  2026-11-25): every offer's prose states the cycle's record. A decision that
  disagrees with the record on a field it was decided from is counted
  (`narration.<code>`) and still renders the record, but in four cases ruled
  on 2026-11-26, where the template cannot render the disagreeing record and
  the decision's text stands: a readiness ask over a record reading
  CONFIRMED; a readiness ask over a pending check with no request text in the
  record or the decision; the backstop, the met request and the confirmation
  over a record whose reason is not CONFIRMED, and the deferred resolve over
  one whose closure eligibility differs from its decision; and a closure
  offer whose eligibility differs from its decision. Each is a disagreement,
  so each is counted. With no readable record, the decision's text stands.
  The in-cycle deciders read no record: they are its declared sources
  (ruling Q4).
- **A shape version** (`CaseOutcome.shape`, `CURRENT_OUTCOME_SHAPE`), raised by
  every change that adds or changes a field. A record of an older shape reads
  as that shape; a fold moves it one step per shape (`outcome.SHAPE_STEPS`;
  the 1 -> 2 step marks the finals shape 1 held; 2 -> 3, which adds
  `resolution.off_cause_turn` and `resolution.unrechecked_row_ids`, and
  3 -> 4, which adds `resolution.pending_check_reason`, and 4 -> 5, which
  adds `cause.contested_root_ids`, are the identity; 5 -> 6 re-derives a
  terminal-folded record's closure statement from the case, and gives a
  terminal-folded `resolution_declined` record the confirmation it declined,
  from its own cause and problem rows, without the stamp's rows, which the
  record does not hold, #3140 S4b-1; 6 -> 7, which adds
  `reported_change_turns`, is the identity, S4c-2a: below shape 7 the API
  publishes no closure statement; 7 -> 8, which adds the problem's last
  observation, `problem.last_observed_*`, is the identity, #3299: below shape
  8 the report states no status at close; 8 -> 9, which adds an attempt's
  earlier report turn, `attempts[].reported_in_turn`, is the identity,
  #3039 R2: below shape 9 the closing line dates a fix registered by name at
  its registration; 9 -> 10, which adds the problem's trailing run of
  observations showing it gone, `problem.gone_run_turns`, derived at every
  fold, is the identity, #3382; 10 -> 11, which adds the cause's grade and overclaim,
  `cause.grade` and `cause.overclaims`, and the accepted MITIGATION ids,
  `accepted_mitigation_ids`, None until a shape-11 fold writes them, is the
  identity, #3216), and
  `fm-backfill-case-outcome` rewrites it, so the backfill runs after each
  shape change, not once (amending #2615 Q6). A re-shape mints nothing.
- **The grade and the accepted mitigations are read off the record** (#3216
  S6b). The report's assurance note and its causal map, and the `/ui`
  resolved response, read `cause.grade` (and `cause.overclaims`); every
  reader of `executed_actions` (the report's fix sections, the UI's executed
  fix, `solution_outcome` and the knowledge harvest) reads the accepted
  mitigations from `accepted_mitigation_ids`. None of them grades the cause.
  A record without the grade (`None`), or no terminal record, gives the note
  `_Assurance: not recorded for this case._`, no map, and `unrecorded` with
  no overclaim on `/ui` (whose record is the one folded under the case's
  state); without the ids (`None`), no mitigation ran and the attempts still
  did. The report logs and counts each on
  `case_outcome_write_failures_total{at="read"}`. A terminal record's grade is
  as of its last fold, like every other field of the record: a derivation
  change that must reach closed cases raises the shape in its own PR.
- **The narrators read by id.** The record holds codes and ids, never display
  text (`cause.recheck`'s `RecheckReason`, with each reason's parameters as
  typed fields, rendered by `narration.rechecks`). A narrator fetches the
  text an id names through one accessor with no predicate but its kind,
  `content(id)` (an action or a need; with `row=True`, an evidence row), with
  the selected ids the record holds for it (stage S2b). The first is the
  `<fix_verification>` block (S2b-1a and S2b-1b-i, `narration.fix_verification`),
  rendered from the record, the identity fields, `content(id)`
  (`content_by_id`: a proposed action's description, a need's current
  request text; never a row), the window verdicts the deciders read (the
  carried view, #3046 S3a-2; `FixVerificationFresh`) and the needs pool
  (`narration.needs.NeedsView`). After the legs it prints the record's
  readiness, `resolution.verdict` and `reason` as their values
  (`RESOLUTION_MODEL_TEXT`, pin 6's model half, #3140 S4c-4).
  A need's state is the pool's own, never an outcome fact (ruled 2026-11-17),
  so the narrators read it through that one typed, text-free view, read at
  most once per prompt assembly; the held need, why it holds
  (`resolution.pending_check_reason`: unanswered, or FULFILLED only on rows
  from before the ask) and a standing resolve decline are the record's. The
  held need is `pending_symptom_check`'s, written whatever readiness
  answered, so a false-alarm finding (which readiness answers first) keeps
  it. The second is the `<evidence_needs>` block (S2b-1b-ii,
  `narration.evidence_needs`): its need sections render from the needs view
  and `content(id)` alone; its re-verification checklist from the record's
  `bindable` rows, `content(id, row=True)` (a row's text and established
  turn), the
  record's dated attempts for its heading and, where no row verified the
  problem, every symptom row read fresh (`EvidenceNeedsFresh`). The record and
  the needs view are each read at most once per prompt assembly and shared by
  both blocks (`NarrationFold`, `NarrationFold.needs`). A fold, fresh read,
  unreadable need text or render that raises replaces the
  `<fix_verification>` block with one declared line; a fold, fresh read or
  unreadable row text replaces the checklist with its own
  (`CHECKLIST_OMITTED`), even where no row would have shown, and leaves the
  need sections whole. Each block that renders an omission logs each
  distinct failure once per assembly, naming itself (a failed fold, read by
  both, is logged by both), and a failure is counted once per assembly, on
  `case_outcome_write_failures_total{at="narration"}`. A needs-view failure
  is no omission: it propagates out of the prompt build through
  `<evidence_needs>`, which reads the pool first and unguarded, as the
  block's pool read did before.

**The outcome statement** (#2811 S2c-3a, as ruled there). On a model turn the reply ends
with one engine line, "**Case record:** " and a clause per fact, joined by
"; " and ending with ".", exactly when a fact of the closed set changed during
the turn and the turn's own prose does not state it
(`narration.statement`).

- **The facts** (`outcome_changes`): the problem confirmed, no longer
  confirmed, or shown not present; a root cause identified, no longer
  standing, standing again, or no longer identified; each attempt accepted
  this turn (neither the snapshot nor the actions accepted at turn start
  held it, whatever turn it is dated to), keyed by `action_id` ("a fix was
  carried out (turn t)", an interception "a workaround …", an unkinded
  attempt a fix; window 0 has none). The cause has fallen when a root fell
  and the confirmation pool is empty (`pool_fallen`: `fallen_root_ids` also
  holds an identified root, and HELD_OPEN or IDENTIFICATION_CONTESTED can
  mask the reason). A leg that is a `working_conclusion`'s likelihood alone
  opens the gates but is never stated as identified (#3654), as nowhere it is
  stated: what any text may say of the cause on a leg is `cause_claim`'s
  (`cause_identification.py`, #3668), never `leg is not None`. The reply above
  this statement may rightly say no cause is established. The user is told when a
  conclusion or a validated chain follows, and only a cause they were told of
  is stated as no longer identified. Then one fact per fix window of the turn-final record,
  deduplicated on `fix_turn` (window 0 as none), in record order, after the
  attempts (#3046 S3c): a window that moved into SUCCEEDED ("after the fix
  carried out in turn t, the cause and the problem were both seen gone";
  window 0 "before any fix was carried out in the case, …"), or into FAILED
  ("…, the problem was seen gone, then seen again (turn f)" after a relief,
  window 0's always; else "…, the problem was still present (turn f)"),
  from anything else at turn start, absence included. `t` is the window's
  `fix_turn`, the `accepted_in_turn` of every attempt sharing it. A window
  leaving SUCCEEDED states nothing ("were seen gone" stays true of its turn,
  and the cause clause carries the usual trigger; ruling of 2026-11-25, Q2),
  nor does a FAILED one turning final, nor an attempt absent from the
  turn-final record. Then the mitigation's facts (#3053 S3d-4, ruling Q8),
  each stated when it enters its state from any other since the turn-start
  record, absence included (the declaration: when its turn is new), in S3c's
  observation wording, `a` the record's
  `mitigation.attempt_turn`: what the problem did after it, one of "after
  the mitigation carried out in turn a, the problem was seen gone" (the
  record's `verified`, holding, with a bound relief: a stored verdict with
  no bound row observed nothing and states nothing), "…, the problem was
  seen gone, then seen again (turn p)" (a relief that does not hold, keyed
  on its relief turn, so a new relief and relapse states again, and a
  relapse may be stated with no earlier relief line), or "…, the problem
  was still present (turn p)" (a persistence with no relief, or one in the
  relief's own turn, whose order the record cannot show: ruling F2), none
  of them with no dated attempt; "the user reported the mitigation stable (turn
  d)" (`declared_stable_effective`, each declaration once, by its turn, so
  one F5 voided and effective again after a later relief is not restated);
  and "the investigation went on before the
  mitigation was verified (turn d)" (`proceed_unmitigated`). The last two
  are the closure line's own clauses (`narration.offers`), with no turn
  printed when none is on record. Bookkeeping is not read. The readers the
  statement would otherwise contradict read the record in the same change:
  the milestone status (`milestones_shown`, and its disposition line only
  while a declaration is effective) and the statement guards' bar
  (`problem_status._acted_on_bar`, through the record's own source
  derivations; the false-alarm guard also refuses while the record holds a
  persistence, §1.4.1 (c)). The stored `MitigationRecord.verified` means "the verify
  gate registered", forward-only; it is read only by the declared inputs
  (the census's `MITIGATION_FLAG_INPUTS`, ruling Q10); the API's
  `milestones_completed` reads `milestones_shown` (#2609, S4a). Residual: a
  re-sent `mitigation_verified` after a relapse is absorbed, since the gate
  is registered once (`milestone_inference`, `stage_gates`).
- **Compared** between the turn-start snapshot (`OutcomeBaseline`: a deep
  copy of the record before any write of the turn, and the actions accepted
  then) and the turn-final record: the cycle's, or the narration's fold
  when the cycle's write failed; when that fold fails too, nothing is
  stated. A record minted this turn states nothing. The statement is
  rendered from those two records and the turn-start values beside the
  record (the restore target, the accepted actions) alone (pin 2).
- **The restoration rule.** A hold or a finding reads as the status it
  restores to (`problem_status.restores_to`, the one reading of its two
  owners: the revision offer's and the invalidation's `prior_status`), so a
  declined revision, of a false alarm too, or a withdrawn finding states no
  problem clause, and moving into a revision hold states none either. The
  baseline's restore target is selected by its record's own status; when
  that status is not the live one (a write that failed at the last save), no
  problem clause is stated that turn. Across a hold's start or end, a leg
  that appears or goes on a backstop (`rcc`, `working_conclusion`) is the
  hold's verified gate, not the cause, and states no cause clause; a `chain`
  leg states (ruled 2026-11-24 (a)).
- **What the prose states** (`stated`, keyed by `(OfferCode, composer)` as
  `RECORD_PROSE` is): read from the branch `_compose_turn_reply` took and the
  params its prose was rendered from. The resolve confirmation states a root
  cause when its root line names one, and the confirming attempt when it
  names it "(carried out turn t)"; the backstop states the cause when one is
  on record, and the deferred resolve when its record lines hold a cause
  line naming one; each of the three, when its record lines hold a cause
  line and a re-checked problem line, the SUCCEEDED of the window the
  resolution confirms through, the latest observed one (a shared window and
  window 0 included, which name no attempt); the false-alarm close, and a
  readiness message for a false alarm, the problem not present; a readiness
  message for a fix that did not hold, the latest window's FAILED; the
  needs-info ask whose "Root cause" line says the cause fell, that it fell;
  the rca-infeasible close, each mitigation fact its closure line states.
  A window's key is its `fix_turn`, so stating it covers every attempt
  sharing the window. Every prose's keys are read against the one record
  the statement compares, the turn-final record (`_statement_record`: the
  cycle's, or the narration's fold when the cycle's write failed): the
  narration publishes each prose's code and params, and
  `_compose_turn_reply` reads them against that record's attempts; with no
  record, no window verdict is stated. A model proposal's offer states
  something only when the reply carries its summary.
- **Placement**: last, below the INV-40 notice; under a #1442 placeholder
  the placeholder and its flag are kept and the statement goes under it and
  its drop note. The summary re-record runs because the text changed. S4
  publishes the composed statement as a field and never recomputes it from
  stored records.
- **The rule line** (#2811 S2c-3b, ruled wording, widened by #3046 S3c and
  #3053 S3d-4): "State that the problem is confirmed, that a root cause is
  identified, or that a fix or a mitigation worked only through the
  structured fields; the engine states what the case record holds under
  your reply." A fix that did not hold is
  left out: TREATMENT asks for the failure's analysis in prose. It sits in `INVESTIGATION_BASE`'s cached prefix (#613), above
  the evidence-grounding block, so every stage and the knowledge-query and
  meta turns carry it. INQUIRY does not: there, confirming the problem means
  agreeing the statement, and the problem is not yet confirmed. The fallback
  stub does not: it is a last-resort prompt with a tight token budget.
  TERMINAL does not: its turns take the terminal path, whose reply carries
  no statement. On a stage turn the grounding rules' "never state that a
  problem is resolved or fixed without verification evidence" follow the
  rule and stand (the evidence-grounding block directly under it, the
  diagnostic-reasoning block later); a knowledge-query or meta turn waives
  both blocks, so the rule stands alone there. Naming the cause's content
  ("state the root cause in one sentence before proposing the fix") is not
  a record claim and stays, as does TREATMENT's "verification evidence shows
  the fix has held", a condition for proposing, not prose to emit (S3c,
  #3046). In the MITIGATION prompt, the line it quoted for the return to
  DIAGNOSIS ("The temporary fix is in place and things are stabilizing")
  is replaced by "Say what comes next, the root-cause work, without saying
  the mitigation worked; the engine states what the case record holds
  under your reply." (#3053 S3d-4, D1); its conditions and failure analysis
  stay. The line costs about 46 tokens
  of the prefix, so the budget backstop's starvation boundary moved up by
  that much, and a turn that falls back is given no rule.
  `narration_outcome_prose_total{provider,set}` counts the INVESTIGATING
  model turns whose prompt carried the rule and whose own reply still
  states an outcome in prose, as an upper bound, and never changes the
  reply; a turn answered from the fallback prompt (`assembly.PromptReport`)
  is not counted
  ([lifecycle metrics](../../operations/monitoring/lifecycle-metrics.md)).
- **Residuals.** Only the turn's own changes are stated: the menu close's
  revision cancel, the save-time refold and REST edits change facts that no
  statement reports. One response that retracts a confirmed symptom and
  proposes a revised statement says no "no longer confirmed", and a decline
  of that revision then leaves the case unverified with no clause. A
  turn that leaves a hold onto VERIFIED and newly sets a backstop leg
  states no cause (a revision confirmed or declined, a finding withdrawn).
  A save-time fold that failed and was swallowed leaves the next
  turn's snapshot stale. A root swapped for another with the leg set
  throughout states nothing.

**The unbound re-checks** (#2555): the notice names the record's unbound
re-checks not yet narrated (`narrated_turn` None) while the record's problem is
VERIFIED, whatever turn recorded them, so a re-check recorded during a
revision hold is told on the first narrated turn after the hold ends. It
renders once per narration, at the first entry's place with the last entry's
pool, from a stored record only; once the turn record is created, each row
named on a line it kept is marked narrated. The decider logs nothing once the
stored record marks every unbound row told. The mark is
carried while the row stays unbound, so a row is told once per continuous
unbound stretch; a failed write or commit discards the marks with the record.
Nothing is marked any other way (ruled 2026-11-13: mark nothing, tell once):
a still-unbound row with `narrated_turn` None, in a backfilled record or one
stored before this rule, is named once on the next verified narrated turn
(five per line, the cap applying), then marked.

**Rationale**: Disposition actions happen last to ensure all state is consistent before case becomes immutable. Gate milestones are applied from the LLM's structured output alongside progress milestones; the new stage's prompt takes effect on the next turn.

### 1.4.1 Verifying the problem statement: three outcomes

Gate 1 confirms a problem *statement*; it does not confirm the problem. Checking
the statement against the evidence has three outcomes, and
`InvestigationProgress.problem_status` records which one the case is in. Its one
writer is `core/investigation/problem_status.py` (INV-44); `symptom_verified` is
its derived boolean view.

| Status | Meaning | Cause work | Close | Resolve |
|---|---|---|---|---|
| `unverified` | confirmed, not yet evidenced (Zone 1) | refused | yes | no |
| `verified` | the evidence shows the stated symptom | accepted | yes | per readiness |
| `revision_pending` | the problem is real, the statement inaccurate; a revision awaits the user | **staged** | the user's own close cancels the revision | no |
| `invalidated` | the reported symptom was never present: a false alarm | refused | engine-offered, `closed_false_alarm` | never |

**(a) Verified.** The LLM's justified `symptom_verified` claim, backed by cited
symptom evidence (the step-2b review), moves `unverified → verified`. Cause work
is accepted from then on, and the gates read the status the turn ENDS with, so
one turn can verify, form hypotheses, emit the chain and identify the cause.

While the problem is VERIFIED, no hypothesis stands and a causal_evidence row no hypothesis holds is on record, the DIAGNOSIS focus, while the cause is not identified, says so and asks for the hypothesis and its chain this turn.

**(b) Inaccurate statement.** The LLM sends
`verification_updates.revised_problem_statement` with the symptom evidence that
shows the problem as revised. The guard (`revision_refusal`) requires that
evidence and a basis, refuses a revision that restates the current statement or
a cause (the statement describes what is OBSERVED, never why), refuses wording
the user already declined, and refuses once the statement has been acted on — a
cause identified and uncontested, a fix *verified*, or a mitigation verified and
still holding or declared stable and still effective, as the case record reads
them (#3053 S3d-4: after a bound relapse, or a declaration F5 voids, the bar
lifts; an accepted fix that failed does not bar it: that is when a mis-statement
surfaces). When the mitigation cannot be read, the guard refuses with "the case
record could not be read this turn". The
case moves to `revision_pending`, and the engine presents the revision on every
pending turn with a confirm/clarify pair keyed on its wording (INV-45). Cause
work arriving while it waits is staged on the revision with the evidence ids its
refs resolve against. On a click or a bare "yes" — read by the disposition
gate's own grammar, before the LLM call — the revision commits: description,
`symptom_statement` and the causal graph's PROBLEM node (re-texted in place, so
chains keep their anchor) change together, open symptom needs are superseded,
the status becomes `verified`, and
the staged work replays through the normal apply path. Any offer the replay
makes carries its same-turn guard and card into the confirmation turn, so the
"yes" that confirmed the statement never executes it. A decline returns the
case to where it was, records the wording, and tells the model which staged
work it discarded.

**(c) False alarm.** The LLM sends `verification_updates.problem_invalidated`
with `symptom_absence_evidence` from where and when the symptom was reported. Such
a row re-checks nothing, so it names no `rechecks`, also when its data is uploaded
after a mitigation or a fix (#3734).
"Not happening right now" is not a false alarm, and neither is missing data. The
guard refuses it once the problem was acted on (the same bar as (b)), while the
case record holds a bound row showing the problem present after the mitigation
("the problem was observed present after the mitigation (turn p)", #3053), or
when a cause was confirmed eliminated (a `causal_absence` row bound to the
case's cause, #1906 D1): each proves the problem existed. It also refuses a
finding whose every cited row is a re-check made at or after the first dated
mitigation or fix attempt: such a row shows the problem gone after a change, not
that it was never there (#3734). The case moves
to `invalidated`, the engine offers the close once (INV-46), and resolution is
not eligible. Declined, the case holds: no hypotheses, updates, chains,
solutions or mitigations, and no mitigation or solution signal is accepted;
housekeeping, repair patterns and the stall counter pause. The decline is a
fact about the finding: an answer on the offer record whose premise is the
finding's turn (#2379; read by `problem_status.false_alarm_close_declined_at`),
whoever opened the close: the engine, the model, or the user's own status-menu
pick, since each derives the same `closed_false_alarm` reason from the same
finding (#1889). It lapses when the finding is withdrawn, edited away or
replaced, so it lasts exactly as long as the premise it is about. While it stands, a transition the model proposes is
refused whatever its target (a `resolved` would pivot to this close), the model
is told the user declined at turn N and may propose a close only when the user
directs it, and the turn's follow-ups gain one **Close as false alarm** card:
the status menu's own `status_transition` intent, appended to the model's
suggestions, never replacing them. A bare "no" is answered with what the hold
is and what moves it, and the same card; the prompt's false-alarm block, which
renders on every stage, carries the declined line. Two exits: new
evidence of a different problem (a revision, which withdraws the engine's close
offer), or the user disputing the finding (`invalidation_withdrawn`, back to
where the problem stood before the finding — `verified` if it was, since nothing
refuted that verification). The dispute, like an edit, takes back a pending
false-alarm close whoever proposed it: the engine, the model, or the user's own
close from the status menu (`_close_on_explicit_intent`, which derives
`closed_false_alarm` on an invalidated case and carries no signature). A
revision is the exit limited to the engine's own close. On the turn the finding
is made, the engine's signed offer is the one the user answers even when the
model proposed a transition beside it (INV-43's same-turn rule, #1885): replaced
by the model's, it lost the signature, so a decline recorded nothing. Should an
engine offer lapse later in the decision cycle (the final recompute's lapse,
#2636), the drop is reported against the lapse (the loop-bound note above). (On a chat
turn section 0b withdraws a pending close before the model is called, so the
revision gate's refusal of an unsigned close is reached only where the apply
step meets the close still standing; it is the backstop there, not a chat-path
refusal.)

A `causal_absence` row is judged against the turn's own verification, after the
step-2b review and again after step 2c: on a problem not verified when the turn
ends it is held as `symptom_absence`, and one held after 2b is restored when 2c
ends the turn verified (a withdrawn finding). A row held while a revision waits
is judged again when the user answers it (#2550): an answer that leaves the
problem verified (a confirmation, or a decline or close back to `verified`)
restores it; one back to `unverified` or `invalidated` keeps it `symptom_absence`.

**A user's edit.** Editing the description during an investigation goes
through the same writer (`edit_statement`), so the three stores stay aligned,
and supersedes the open symptom needs. An edit is the user's word, not
evidence: it never verifies, and a verified problem stays verified (the user
sharpened wording the evidence already showed). On a false alarm the finding
was about the old wording, so the edit clears it, returns the problem to
`unverified` and withdraws any pending false-alarm close, whoever proposed it. An empty edit, one longer
than the PROBLEM node holds (500 characters), or one made while a revision
waits is refused.

Every change is recorded in `problem_verification.statement_history`, opening
with the statement Gate 1 confirmed; the resolution and closure summaries show
"Originally reported as" when the statement was revised. The case read
(`GET /cases/{id}/ui`) carries the same `problem_verification` in every state
from INVESTIGATING on (contract 11.3.0), so a resolved or closed case still
says where its statement stood: `invalidated` with the finding on a false
alarm, and `original_problem_statement` once a revision or an edit changed
it. A case closed from INQUIRY confirmed no statement and carries none.

### 1.5 Manual Case Action Requests

**Purpose**: Allow users to manually request case actions for practical scenarios (urgent issues, external resolutions, etc.)

**Core Principle**: Manual case actions follow the same confirmation pattern as natural progression - **all case actions require explicit user confirmation**.

---

#### 1.5.1 UI Component: Case Action Dropdown

**Location**: Case header (collapsed view)

**Behavior**:

- Shows current status with dropdown indicator
- Displays only **forward transitions** (case actions are irreversible)
- Dispositions (RESOLVED, CLOSED) have dropdown disabled

**Available Options by Status**:

| Current Status | Dropdown Options |
|---------------|------------------|
| INQUIRY       | Closed |
| INVESTIGATING | Closed |
| RESOLVED      | *(disabled - disposition)* |
| CLOSED        | *(disabled - disposition)* |

**API Support**: No direct API - uses the existing turn endpoint

---

#### 1.5.2 Request Flow

**Step 1: User Initiates Request**

User selects new status from dropdown → Frontend shows confirmation modal:

```text
⚠️ Request Case Action

This will ask the agent to transition the case to [NEW_STATUS].

Are you sure you want to proceed?

[Cancel]  [Continue]
```

**API Call**: None yet - just frontend modal

---

**Step 2: Submit Request via Chat (Structured Intent)**

User confirms modal → Frontend sends a turn submission carrying a structured intent payload (NOT plain text):

```typescript
POST /api/v1/cases/{case_id}/turns
Body (multipart/form-data):
  query: ""                          // empty — intent is in the structured fields
  intent_type: "status_transition"
  intent_data: '{
    "from_state": "investigating",
    "to_state": "closed",
    "user_confirmed": true
  }'
```

**API Endpoint**: `POST /api/v1/cases/{case_id}/turns`

- **Purpose**: Submit a turn — query text, attachments, and/or structured intent.
- **Auth**: Requires a bearer token.
- **Returns**: `TurnResponse` with the agent's reply.

The structured-intent route was introduced in the 2026-02-09 bug fix
(`milestone_engine/engine.py` `MilestoneEngine._process_turn_impl`, `intent_type == "status_transition"`)
when `intent_type="status_transition"` was added as an explicit dispatch path. Earlier
versions used a plain-text system-generated message ("[User requested to change case
status to X]") submitted to `/queries`. That mechanism is deprecated for dropdown flows;
the structured payload is unambiguous and skips the LLM's intent classification.

---

##### Step 3: Engine Validates and Responds

The engine's `status_transition` handler (in `_process_turn_impl`) branches by target
status. Each branch honors the User-Agent Handshake — none of them auto-execute.

**→ INVESTIGATING (from INQUIRY)**: **refused.** INVESTIGATING is not a
user-selectable case action — it is legal, and Gate 1 performs it, but it is
earned by a problem statement the user has confirmed, which the DB CHECK
`cases_description_required_for_investigation` makes structural. A request
cannot make that true, so the engine raises rather than pretending.

The menu no longer offers it (`USER_SELECTABLE_ACTIONS`); the refusal closes
the same door to older clients and direct API callers. This branch previously
accepted the request and fell through to the LLM on an injected synthetic
message ("I want to start a formal investigation to find the root cause") —
which read to the model as established problem-solving intent and pulled a
problem statement out of a case that had none, while the reply correctly said
none could be stated.

Users still ask for an investigation the way §1.2's natural flow always had
them ask: by saying so, or by the agent proposing one. Gate 1 performs the edge.

**→ CLOSED (from INQUIRY or INVESTIGATING)**: the engine opens a close offer (basis
`menu`) directly, returns a closure-readiness summary plus the canonical Yes/No confirmation
pair. The transition fires only when the user confirms on the next turn.

**→ RESOLVED (from INVESTIGATING)**: **refused**, like INVESTIGATING above and for
the same kind of reason: RESOLVED is earned, not picked. The readiness bar (a
qualifying `causal_absence_evidence` row and a `symptom_absence_evidence` row at or
after it) earns it, the engine or the model offers it
(INV-43), and the user confirms that offer. `earned_edge_refusal`, derived from
`USER_SELECTABLE_ACTIONS`, refuses the pick with a 422 at the service boundary and
again in the engine before any state is touched; see *Why RESOLVED left the status
menu*. (This branch used to run the three-way READY / SUGGEST_CLOSE / NEEDS_INFO
readiness check on the pick; the same readiness check now decides whether the offer
is made.)

Either accepted branch leaves the case in INVESTIGATING this turn with the proposal
held pending. The user has the next-turn confirmation step to accept, decline, or
refine.

---

**Step 4: User Confirms (3 Options)**

**Option A: Click [✅ Yes]**

- Frontend sends system-generated message: `"Yes"`
- Agent immediately transitions status
- Agent responds with acknowledgment

**Option B: Click [❌ No]**

- Frontend sends system-generated message: `"No"`
- Agent cancels request, stays in current status
- Agent asks what user wants to do next

**Option C: Type qualified answer**

- User types: "Not 30%, more like 50%, and started 3 hours ago"
- Agent refines understanding
- Agent presents confirmation question again with updated context

**API Call for all options**:

```typescript
POST /api/v1/cases/{case_id}/turns
Body (multipart/form-data):
  query: "Yes"                       // the card's `payload`, or the user's typed message
  intent_type, intent_data           // button only: the card's `intent` (§1.5.3)
```

---

**Step 5: Agent Executes Transition**

If user confirmed (Option A or refined via Option C), agent:

1. **Sets status** to new value
2. **Initializes required state** (e.g., creates `ProblemVerification` for INVESTIGATING)
3. **Records case action** in `action_history`
4. **Responds with acknowledgment** and next steps

**Example response** (INQUIRY → INVESTIGATING):

```text
"Understood. Transitioning to formal investigation now.

Based on our discussion, the problem is:
'Database queries timing out in production, affecting 50% of requests
since 3 hours ago'

Let me start by checking that against the evidence. Can you share the
timeout errors from the application logs?"
```

The next step asks for the evidence that verifies the symptom. It does not ask
for the scope: which services and users are affected are facts the agent picks
up from the evidence as they appear, and it never waits on them (#1880).

**Backend updates**:

- `case.state = CaseState.INVESTIGATING`
- `case.problem_verification = ProblemVerification(symptom_statement=...)`
- `case.action_history.append(CaseAction(...))`

---

#### 1.5.3 Confirmation UI Pattern

**Visual Design** (in chat conversation):

```text
┌─────────────────────────────────────────────────┐
│ Agent:                                   2:45 PM│
│                                                 │
│ You've requested to move to investigation.      │
│                                                 │
│ Based on our conversation, the problem is:      │
│ "Database queries timing out in production,     │
│ affecting 30% of requests"                      │
│                                                 │
│ Is this what you want me to investigate?        │
│                                                 │
│ ┌─────────┐  ┌─────────┐                       │
│ │ ✅ Yes  │  │ ❌ No   │                       │
│ └─────────┘  └─────────┘                       │
│                                                 │
│ 💡 Tip: Click a button or type to clarify      │
└─────────────────────────────────────────────────┘
```

**Confirmation actions are rendered as DECIDE suggestions** with `intent` metadata. The
resolve, close and revision pairs are derived from the open offer by the offer projection
(`offer_projection.project_offers`, #2379) when the reply is composed, never stored, so a
pair always names the offer open on the case:

```python
# Resolution confirmation suggestions carry intent for deterministic routing
{
    "label": "Yes, mark as resolved",
    "action_type": "DECIDE",
    "payload": "Yes, the issue is resolved. Please mark this case as resolved.",
    "intent": {
        "type": "confirmation",
        "confirmation_value": True,
        # The offer this card presents: the open offer's proposal_id,
        # random and minted at open (a Gate-1 card carries
        # gate1_offer_key(statement)).
        "proposal_id": "9f2c41d07ab3e865",
    },
}
```

**Click flow**: Frontend sends `payload` as query text AND `intent` as `QueryIntent` metadata,
forwarded verbatim. This routes through `IntentType.CONFIRMATION` → the deterministic
answer to the open offer (section 0b), bypassing the tool loop and pattern matching entirely. The engine
executes the click only when its `proposal_id` names the offer standing when it arrives; any
other click is answered with that offer again and executes nothing (#1812).

**Typed responses** (user types instead of clicking) fall back to `confirmation_token_class()` (consent is "not `None`"),
read through `pending_gate_verdict()`: only a reply that is, as a whole, one bare consent token
for the proposal's target executes (#1783). A consent-shaped reply that says more is re-asked with these cards;
what the gate consumes and what it sends on as a normal turn is stated under *Pending transition confirmation* above.

---

#### 1.5.4 Case Action Confirmation Examples

**INQUIRY → INVESTIGATING**

```python
# Agent validation
if not case.inquiry.proposed_problem_statement:
    # Missing problem - ask first
    return "Before we can investigate, what problem are we trying to solve?"
else:
    # Present confirmation
    return f"""You've requested to move to investigation.

    The problem is: {case.inquiry.proposed_problem_statement}

    Is this what you want me to investigate?

    [✅ Yes]  [❌ No]"""
```

**INVESTIGATING → RESOLVED**

Before presenting the confirmation, the system runs `assess_resolution_readiness(case)` which checks for root cause + solution. Three outcomes:

- **READY** — Root cause and solution present. System shows what's on record and asks user to confirm.
- **NEEDS_INFO** — Partially ready (e.g., root cause but no solution). System asks user to provide the missing piece: a request, not an offer, with no confirmation chips (#2408).
- **SUGGEST_CLOSE** — No root cause, no solution, no evidence. The LLM-emit branch opens a CLOSE offer instead and emits the close confirmation pair. If the issue was actually fixed, the user can provide root cause and solution to reopen the resolve path.

```python
readiness = assess_resolution_readiness(case)

if readiness.verdict == "suggest_close":
    # Pivot: offer CLOSED instead of RESOLVED, emit close confirmation pair
    open_disposition_offer(case, kind=CLOSE, basis=MODEL, summary=readiness.message)
    return readiness.message

if readiness.verdict == "needs_info":
    remember_resolve_request(case, readiness.missing)  # no offer, no chips
    return readiness.message  # Asks for missing root cause or solution

# READY — show what's on record and ask for confirmation
return f"""You've indicated this issue is resolved.

Here's what I have on record:
- **Root cause**: {case.root_cause_conclusion.root_cause}
- **Solution**: {the confirming attempt's description} (carried out turn {t}), else the latest solution's title when the engine did not make it, else its own text, else its display title

Is this correct? Once you confirm, I'll mark the case as resolved.

What will happen:
- This is irreversible — the case becomes read-only
- No further evidence submission or investigation will be possible
- You can still ask questions about this case
- Archive the case from Dashboard when you are done

[✅ Yes, mark as resolved]  [❌ No, continue investigating]"""
```

**INVESTIGATING → CLOSED**

Before presenting the confirmation, the system runs `assess_closure_readiness(case)` which checks for resolution-grade content. Three outcomes:

- **SUGGEST_RESOLVE** — Case has root cause + solution on record (resolution-grade). Both the UI-dropdown branch and the LLM-emit branch open a RESOLVED offer instead and emit the resolve confirmation pair (the dropdown branch not while the user's resolve decline stands, #2360). Closing would discard resolution attribution; the engine reconciles intent against case content. Symmetric to `ResolutionReadiness.SUGGEST_CLOSE`.
- **HAS_SUBSTANCE** — Case has investigation work (evidence / hypotheses / partial findings) but is missing one of root cause / solution. Closing is the right disposition; the engine surfaces a summary of what was accomplished.
- **TRIVIAL** — Case has no investigation data. The engine confirms close with a minimal-data warning.

```python
closure = assess_closure_readiness(case)

if closure.verdict == "suggest_resolve":
    # Pivot: offer RESOLVED instead of CLOSED, emit resolve confirmation pair
    open_disposition_offer(case, kind=RESOLVE, basis=MENU, summary=closure.message)
    return closure.message  # "Case qualifies for resolved — mark resolved instead?"

# HAS_SUBSTANCE / TRIVIAL — offer CLOSED with the summary message
open_disposition_offer(case, kind=CLOSE, basis=MENU, summary=closure.message)
```

```python
# Agent confirms closure with consequences
return f"""You've requested to close this case without resolution.

Problem: {case.problem_verification.symptom_statement}
Current findings: {case.working_conclusion.summary if exists else "Limited data"}

Here's what will happen when I close this case:

- This is irreversible — the case becomes read-only
- No further evidence submission or investigation will be possible
- You can still ask questions about this case
- Archive the case from Dashboard when you are done"""
# The engine derives closure_reason (derive_closure_reason); the user is not asked for one.
```

**INQUIRY → CLOSED**

```python
# Agent confirms inquiry-only closure with consequences
return f"""You've requested to close this case without investigation.

Here's what will happen:

- This is irreversible — the case becomes read-only
- The case will remain on your list until archived from the Dashboard

Close this case?

[✅ Yes, close]  [❌ No, keep open]"""
```

**Ambiguous "close this case" (NLP pattern)**

When a user types "close this case" during INVESTIGATING without specifying resolved or closed, the system asks for clarification. No offer is opened — we don't know the user's intent yet. Their next message routes through the standard pattern matching (resolve_patterns or abandonment_patterns).

```python
# No offer opened — just ask for clarification
return """You'd like to close this case. Before I do, I need to know:

- **Resolved** — The problem is fixed. I'll document the solution.
- **Closed** — The investigation is ending without a solution
  (abandoned, escalated, or mitigation was sufficient).

Which would you like?"""
```

---

#### 1.5.5 API Summary

All manual case actions use **existing endpoints** - no new APIs required:

| Action | Endpoint | Method | Form fields |
|--------|----------|--------|------|
| Submit case action request | `/api/v1/cases/{case_id}/turns` | POST | `intent_type`: `status_transition`, with the `intent_data` of §1.5.2 Step 2 |
| User clicks Yes or No button | `/api/v1/cases/{case_id}/turns` | POST | `query`: the card's `payload`; `intent_type`, `intent_data`: the card's `intent` (§1.5.3) |
| User types qualified answer | `/api/v1/cases/{case_id}/turns` | POST | `query`: the user's typed message |

**All messages appear in conversation history** - full audit trail maintained.

---

#### 1.5.6 Design Rationale

**Why dropdown menu instead of pure chat?**

- **Discoverability**: Users see available case actions
- **Clarity**: Visual indicator of current status + forward-only options
- **Efficiency**: One click vs composing message
- **Removes ambiguity**: "Let's investigate" could mean many things

**Why agent confirmation instead of direct case action?**

- **Consistency**: Same pattern as natural progression (all case actions require confirmation)
- **Safety**: Agent can validate prerequisites and catch mistakes
- **Context**: Agent ensures mutual understanding before transition
- **Audit**: Full conversation record of why the case action occurred

**Why buttons + typed fallback?**

- **Efficiency**: Most cases are simple yes/no
- **Flexibility**: User can elaborate when needed
- **Natural**: Matches existing confirmation pattern in natural progression

---

### 1.6 Agent Role Constraints

The agent is an **ADVISOR**, not an executor — it suggests, asks, recommends, and explains, but never runs commands, accesses systems, or makes infrastructure changes itself. This constraint is enforced as a behavioral rule with a vocabulary constraint (banned/required phrase table).

See **[Agent Behavioral Rules — Rule 3: Advisor Role](./agent-behavioral-rules.md#rule-3-advisor-role)** for the full banned/required phrase table, rationale, and prompt-injection text.

---

### 1.7 Post-Terminal Lifecycle

When a case reaches a disposition (RESOLVED or CLOSED), the investigation engine stops but the case remains interactive until archived. The post-terminal lifecycle defines two **interaction modes** — no new database fields required.

#### 1.7.1 Case Interaction Modes

```text
┌─────────────┐   terminal    ┌──────────────┐   user        ┌──────────┐
│   ACTIVE    │──transition──►│   TERMINAL   │──archives───► │ ARCHIVED │──retention──► removed
│             │               │              │               │          │   expires
└─────────────┘               └──────────────┘               └──────────┘
 Evidence ✓                    Evidence ✗                      No interaction
 Milestones ✓                  Q&A over case data ✓            Not in default list
 Agent turns ✓                 View/download reports ✓         Reports: viewable if
 Full investigation            Regenerate summary ✓              unarchived
                               Runbook generation ✓
                                 (RESOLVED only)
```

**Derivation logic** (no new stored field):

```python
@property
def is_terminal(self) -> bool:
    """Case has reached a disposition (RESOLVED or CLOSED)."""
    return self.status in [CaseState.RESOLVED, CaseState.CLOSED]
```

#### 1.7.2 Terminal Mode

**Purpose**: Allow users to ask questions about the completed investigation, manage the summary report, and generate runbooks. The agent answers from existing case data only — no new investigation. The summary report can be regenerated at any time before archival.

**Behavior**:

- `_process_turn_impl()` short-circuits before intent detection and milestone processing
- Routes to **TERMINAL_TEMPLATE** prompt with `TerminalResponse` schema
- The template instructs the LLM: answer questions using existing case data, do not propose new actions or data requests
- Agent has read access to: messages, evidence, hypotheses, solutions, action_history, auto-generated summary
- Agent can NOT: accept new evidence, update milestones, propose transitions
- Agent CAN: explain what happened, clarify evidence, interpret timeline, extract lessons learned

**Terminal tool set** (#1964): the Q&A turn runs the tool loop with `tool_choice="auto"`, offered the registered tools in `TERMINAL_QA_TOOLS` (`milestone_engine/terminal_turns.py`): read-only lookups of this case's record and the knowledge base.

| Tool | Offered | Why |
|------|---------|-----|
| `search_file` | yes | Reads one of the case's uploaded files: the read access to evidence above. A file under the vectorization size floor is readable no other way. The terminal prompt renders no evidence block and no uploads, so the tool's own miss error is what names the ids: every file it can read, the file-backed evidence rows by `evidence_id` and the uploads no evidence row records by `file_id`. |
| `case_evidence_search` | yes | Reads the case's vectorized evidence. |
| `kb_qa` | yes | Reads the knowledge base, the reason terminal Q&A has had tools since 3c6c8c5c8. |
| `find_entity`, `list_top_entities` | yes, when `FAULTMAVEN_ENTITY_REGISTRY` registers them | Read the case's entity registry. |
| `deep_analysis` | no | A new model analysis of a raw file is new investigation. |
| `web_search` | no | Brings in material that is neither the case's record nor the knowledge base, and sends case text outside the deployment. |
| `vectorize_file`, `reclassify_evidence` | no | They write. |

The prompt's tools line, the `tools=` the loop sends and the loop's system message all come from that one set. The system message is a short read-only one (`_build_da_system_instruction(..., terminal=True)`): it repeats the template's CANNOT list and gives one line per offered tool, with none of the investigating message's question routing or evidence-search mandates. The loop executes only tools it offered: a call naming any other tool gets a tool error listing the offered set (this dispatch gate holds on every turn). On a terminal turn the loop also skips reactive vectorization, which would write the case's vectors and its `Evidence.vectorized` flag. Proactive vectorization runs only on directed-analysis turns (`force_tool_use=True`), and a terminal turn is not one. When none of the set is registered, no tools are sent and the turn takes the non-tool path.

**Three interaction scenarios**:

1. **User asks to regenerate the report** → Pattern matching triggers `_handle_report_regeneration`, which renders the summary with `ReportGenerationService.render_reports` **synchronously** (deterministic, from case fields — no LLM call) and embeds the rendered markdown inline in the chat reply. The substance gate is re-applied for CLOSED so low-substance cases can't be regenerated into existence by clicking around. The new version (up to `MAX_REGENERATIONS`) is marked current, and its row commits in the turn's one commit (#1882): a regenerate turn that fails consumes no slot.
2. **User accepts runbook suggestion** (RESOLVED only) → Pattern matching triggers `RunbookCreator.handle_runbook_creation()`: evaluates readiness + deduplication synchronously, then kicks off `ConversionService.convert_from_case()` as a **fire-and-forget background task** that first waits for the turn's commit (a gate in the turn's `TurnCommitPlan`; a turn that fails starts no conversion, #1882). The chat reply returns immediately ("Creating a runbook draft from this case. It will appear in the case creator's **Knowledge Base > Drafts** in the Dashboard once generation finishes."), and a `role="system"` completion message is appended to the case transcript when the background task finishes (success: names the new draft; no-drafts or exception: states that nothing was saved and points at manual authoring in the Knowledge Base). That row is a SYSTEM_NOTICE rendered to every reader of the case, in the copilot (since copilot#209) and the Dashboard alike — see §1.7.3. The Dashboard *Knowledge Base > Drafts* tab is the persistent surface.
3. **User asks questions about the case** → Agent answers via the LLM with TERMINAL_TEMPLATE.

**Implementation in milestone engine**:

```python
async def _process_turn_impl(self, case, user_message, ...):
    ...
    # 0a. Terminal case handling — Q&A and report regeneration only
    if case.is_terminal:
        return await self._process_terminal_turn(case, user_message, metadata)

    # Normal investigation flow...
```

**Report regeneration**: The summary report is auto-generated at closure time and rendered inline in the closure-turn chat reply. The DECIDE *"Regenerate &lt;type&gt; summary"* affordance is the only chat-side path — free-typed paraphrases like *"give me a recap"* route to Q&A and never produce a persisted Report. Each regeneration adds a version (up to `MAX_REGENERATIONS`) and marks it current. Where the affordance appears depends on whether initial generation succeeded; see *Where it's offered* in §1.7.3 below.

**API-level enforcement** (`submit_turn` endpoint):

| Input                    | Terminal case behavior           |
| ------------------------ | -------------------------------- |
| Text query only          | Allowed — routed to terminal Q&A |
| Files or pasted content  | Rejected — 409 Conflict          |
| Status transition intent | Rejected — 409 Conflict          |

**Archived cases**: All interaction rejected with 409 Conflict. Archived cases are hidden from default list but remain accessible via "Include archived" filter.

#### 1.7.3 Auto-Generated Terminal Summary

When a case reaches a terminal state, the system synchronously generates a lightweight summary report. There is exactly **one summary per case**, persisted as a `Report` row and viewed through two surfaces: the chat (rendered inline on the closure-confirmation turn) and the Dashboard `ReportTab` (persistent view). Both surfaces show the same record.

**Two summary types**:

| Case Status | Report Type | Content Focus |
|-------------|-------------|---------------|
| RESOLVED | `RESOLUTION_SUMMARY` | What the problem was, root cause, the causal map (when established over a non-trivial graph — §4.5.0), solution applied, confirming evidence, timeline, milestones reached, whether a mitigation was inserted |
| CLOSED | `CLOSURE_SUMMARY` | What the problem was, investigation state at closure, approaches attempted, closure reason, leading hypotheses with confidence, mitigation status, the fixes on record (applied, proposed, reported or suggested), recommendation for next investigator (closed_insufficient_evidence and closed_restatement_held closes) |

**Generation approach**:

- Rendered deterministically from case fields (hypotheses, solutions, evidence, milestones, timestamps) by `ReportGenerationService.render_reports` — no LLM call.
- Stored as `Report` with `auto_generated=True` (distinguishes from user-requested reports), **in the turn's one commit**: the row rides the same transaction as the CLOSED/RESOLVED state it summarises (#1882), so a summary row never exists for a terminal state that did not commit, and a turn whose commit fails leaves neither.
- **Synchronous**: the closure-turn agent reply waits for the render and then embeds the rendered markdown inline. A render failure is caught and the closure still commits (owner ruling on #1882, INV-13), but the chat reply embeds a status-aware failure note (*"Resolution summary generation did not complete..."* / *"Closure summary generation did not complete..."*) and the regen affordance is offered **on the same ack-turn** for immediate retry. The "regen would be noise next to the inline summary" rationale only applies on the success path; on the failure path there is no inline summary, so offering regen alongside the failure note is the right UX. See *Where it's offered* below.
- Each regeneration adds a version (up to `MAX_REGENERATIONS`), marked current.

**Substance gate** (`should_generate_terminal_summary()` in `terminal_transitions.py`):

RESOLVED transitions always generate — a confirmed solution is meaningful content by definition. CLOSED transitions are gated on **investigation substance**: at least one of `evidence > 0`, `hypotheses > 0`, or `completed_milestones > 0`.

The gate is intentionally **substance-only**. Conversation depth (`message_count`) is *not* a signal: terminal Q&A turns inflate it, so including it would let post-closure chat flip the verdict. The three substance signals are naturally frozen in CLOSED state (the API rejects new evidence/transitions), so the gate is stable across the terminal lifetime without needing a snapshot field. The case description is also excluded — creation-time metadata, not investigation output.

**Pre-close confirmation prompt**: the confirmation prompt that asks *"are you sure?"* before a terminal transition speaks only to the irreversibility of closing — it does not mention the summary. Conditional promises ("a summary will be generated *if*…") would muddy the decision; the summary is a downstream Dashboard artifact and the only chat-side reference to it is the DECIDE regen affordance offered after closure (when applicable).

**Skip-reason surfacing**: when a closed case fails the substance gate and has no Report row, `terminal_summary_skip_reason(case)` in `terminal_transitions.py` returns a human-readable note. The case UI adapter populates the Dashboard Report tab with `status="skipped"` and this derived note. The closure-turn chat reply also embeds the skip note inline so the user gets the explanation where they are.

**Regeneration**:

- **Where it's offered**:
  - *Success path*: regen is **not** on the closure-acknowledgment turn (the freshly-generated summary is rendered inline above; a regen card alongside it would be noise). It's offered on subsequent terminal Q&A turns via `_resolved_suggestions` (RESOLVED) or `_closed_suggestions` (CLOSED, when the substance gate would PASS).
  - *Failure path*: regen **is** offered on the closure-acknowledgment turn itself — synchronous generation raised an exception, no summary was rendered inline, so the "noise" rationale doesn't apply. `_select_ack_follow_ups` in `milestone_engine/terminal_replies.py` selects the right set: minimal suggestions on success (`_resolved_ack_suggestions` / `[]`), full Q&A-turn suggestions on failure (`_resolved_suggestions` / `_closed_suggestions`). For CLOSED, failure implies the substance gate had already PASSED (otherwise generation would have been skipped, not attempted), so `_closed_suggestions` reliably returns the regen affordance.
- **Strict gating**: regeneration re-applies the same substance check. Low-substance closures can't be regenerated into existence by clicking around; the gate is one-way and consistent.
- **Free text routes to Q&A**: the regen handler is reached only via the DECIDE suggestion's precomposed payload (exact-match). Free-typed paraphrases like *"give me a recap"* or *"new summary please"* route to terminal Q&A, where the prompt instructs the agent not to produce a competing summary and instead redirect to the existing summary + regen affordance. This keeps the rule clean: typing never produces a persisted Report side effect; clicking always does.

**Runbook generation — chat-side trigger + completion notification** (RESOLVED only):

The runbook affordance on the RESOLVED ack-turn is a separate downstream artifact, not a summary. Clicking it routes via the same exact-match dispatch (`_RUNBOOK_CREATION_PATTERNS`, read by `terminal_card_action` in `milestone_engine/terminal_turns.py`, which `TerminalTurnHandler` dispatches on) to `RunbookCreator.handle_runbook_creation` (`milestone_engine/runbook_creation.py`), which runs two pre-flight gates synchronously: content readiness (`assess_runbook_readiness` — does the case have a root cause + actionable solution?) and deduplication against the published-runbook corpus (`RunbookKnowledgeBase`, scoped to the case owner — see `runbook-dedup.md`). On `NOT_READY`, the chat reply explains why and no draft is created. On `SIMILAR_FOUND` (a ≥ 0.70 best-chunk match), the turn STOPS: the candidate is named by title and score — stated as overlap, never as coverage — no draft is created, and a *"Generate a new runbook anyway"* DECIDE affordance (`_RUNBOOK_CONFIRM_PATTERNS`, also read by `terminal_card_action` → `dedup_confirmed=True`) makes the choice answerable on the next turn. On proceed (no match, or explicit confirmation, or a dedup-failure caveat — the case is runbook-worthy and only the duplicate check is uncertain), the conversion runs as a **fire-and-forget background task** (`RunbookCreator._run_runbook_conversion`); the chat reply returns immediately ("Creating a runbook draft from this case. It will appear in the case creator's **Knowledge Base > Drafts** in the Dashboard once generation finishes. You can also create runbooks in your own **Knowledge Base**."). Every persisted draft text is rendered to every reader of the case (creator, driver, read-only teammate), so each is true for all of them: the draft is always in the case creator's Drafts, and no text says "your" about it (#1947). The dedup caveat prepended to this reply is a statement of fact ("…so the draft may duplicate a runbook already in the knowledge base"), never a question, because conversion has already started. The already-exists reply reads "A runbook for this case already exists in the case creator's Knowledge Base (under Drafts until it is verified)." — a verified draft leaves the Drafts tab.

**Reachability rule.** Every action or place a message names must be reachable by its reader at the moment they read it. This is the rule the whole runbook flow's copy is written against, and it is enforced by a property test over both the turn responses and the notifications (`test_runbook_completion_and_summary_failure.py`): any affordance label appearing in a turn's text must appear in that same turn's `suggested_follow_ups`.

Applied to the kickoff reply: it promises **no in-chat notification**; it names **no chat affordance** — "Generate runbook from this case" is suppressed on this very turn (`runbook_already_exists=True`), and exact-match dispatch on the DECIDE payload means the label is not typeable either — and it draws **no failure inference from the draft's absence**, since `_persist_job` runs only after the pipeline finishes and nothing is written to Drafts while the conversion is in flight. The Dashboard create/edit path (`POST /knowledge/runbooks/create` plus the Drafts editor) is what the reply offers instead: reachable independently of any turn's suggestion set, and therefore still reachable after a conversion that failed silently. The suppression is per-turn — the runbook affordance returns on subsequent terminal Q&A turns, where the idempotence guard answers a repeat click with a clean "already exists" rather than a second draft.

When the background task finishes (success, no-drafts, or exception), it appends a `role="system"` message to `case.messages` with the outcome. The append is concurrency-safe (acquires the per-case lock from `_case_locks`) and best-effort (notification-write failures are logged but never propagate). **This notification is a durable record, not a delivered message.** The row is a SYSTEM_NOTICE that both the copilot (since copilot#209) and the Dashboard render to every reader of the case. There is no push channel for case messages, so it appears when the transcript is next loaded, not on the turn that started the conversion.

**The notice is rendered to every reader (copilot#209), and the reachability rule is applied against the Dashboard surface, not against chat.** The Dashboard renders the case transcript, but it has **no suggestion-chip UI at all** and **no case-to-runbook trigger of its own** — so a notification may name neither. What a Dashboard reader can reach is the Knowledge Base: the **Drafts** tab to view a draft, and the *write a runbook from the template* form to author one by hand. The three notices are written to that budget:

| Outcome | Notice |
|---|---|
| Success | *"The runbook draft **X** is ready in the case creator's **Knowledge Base > Drafts** in the Dashboard."* |
| No drafts | *"Runbook generation finished without producing a draft, so nothing was saved for this case. You can write one yourself in the Dashboard under **Knowledge Base**."* |
| Exception | *"Runbook generation failed, so no draft was created for this case. You can write one yourself in the Dashboard under **Knowledge Base**."* |

The two unhappy notices say plainly that nothing was saved — "completed" would let the reader keep waiting — and offer manual authoring, which is a weaker remedy than the conversion they were promised but the only one on their screen. Note the nav label is **"Knowledge Base"**, not "Knowledge"; copy that says the latter names a section the reader will not find.

The chat-side dispatcher — the single live case-to-runbook trigger — uses the shared `CaseConversionRequest.from_case` factory for case-data extraction, so the case-to-runbook input shape is single-sourced. See `document-to-runbook-conversion.md` for the full conversion pipeline.

---

## 2. Mitigation as an Insert

There is **one opportunistic INVESTIGATING flow** — no prospective path fork, no
merge. The former `mitigation_first` vs `root_cause` path selection (Gate 2), the
post-mitigation choice (Gate 3), and the urgency-based path recommender are all
**removed**. This section is the canonical home for both the design rationale and
the resulting behavior; the resolved design decisions are in §2.5.

### 2.1 Two orthogonal axes (why the fork was wrong)

The single fork conflated two independent questions:

- **Axis A — Certainty.** Do we know the cause? the solution? Tracked by the
  engine-derived assessment variables `cause_state` and `solution_state`. Drives
  whether diagnostic *labor* (hypothesis formulation, causal evidence-needs) is
  needed.
- **Axis B — Mitigation gap.** Is something hurting *now* that we cannot fully
  resolve this session? Drives whether a **mitigation** is inserted.

The two axes are independent. The old fork forced an Axis-B answer ("mitigate
first") that wrongly *implied* an Axis-A answer ("cause unknown, RCA deferred") —
which is what trapped self-naming-error cases (the cause is in the log; forbidding
the agent from recording it left the case permanently pre-mitigation).

**Diagnostic-machinery rule (replaces the entire path-conditional RCA ban):** run
hypothesis formulation + evidence-needs **iff the cause is uncertain**
(`cause_state ∈ {UNKNOWN, CANDIDATES}`) — *not* because a mitigation was or
wasn't inserted. When `cause_state == IDENTIFIED`, skip straight to solution work.
This rule is prompt-guided in the unified INVESTIGATION block; the engine no longer
hard-rejects hypothesis / causal-evidence emission by stage or path.

### 2.2 The unified flow

```text
INQUIRY ──confirm problem (Gate 1)──▶ INVESTIGATING ─────────────────▶ RESOLVED / CLOSED
                                  │
                                  │  opportunistically record what we learn:
                                  │   symptom_verified, cause_state, solution_state, solution_feasible
                                  │
                                  ├─(Axis-B gap detected, any turn)─▶ [MITIGATION insert]
                                  │        propose → accept → verify → return to flow
                                  │
                                  └─(CLOSE available at ANY point: abandon, or data/impl. limit)
```

A **mitigation** is an *optional inserted sub-activity*
that buys time when an Axis-B gap exists. A case is described retrospectively as
**direct** (no mitigation) or **mitigated** (`progress.mitigation is not
None`) — descriptions of what happened, not paths chosen upfront. The
INQUIRY → INVESTIGATING transition requires **Gate 1 only** (problem-statement
confirmation); there is no second gate before investigating.

> **Methodology alignment.** In the
> [Two-Dimensional Hypothesis Methodology](./two-dimensional-hypothesis-methodology.md),
> a mitigation *is* a **temporary state interception** (R8) on the causal ladder,
> and the two axes here map directly onto its *why-stopping rule*: **Axis A
> (certainty / feasibility)** sets how deep diagnosis descends before a node is
> accepted as the stopping point (`rca_infeasible` caps the ladder at the deepest
> controllable rung); **Axis B (impact-now gap)** decides whether an intermediate
> rung is intercepted *temporarily* en route. See methodology §7.5.

### 2.3 Mitigation triggers and forwarding

A mitigation is proposed when an Axis-B gap exists. The first and most common
assessment point is immediately after `symptom_verified` (the same point the old
Gate 2 fired) — the agent asks "is there an impact-now gap that can't close this
session?" and, if so, *proposes* a mitigation (user accepts → insert; declines
→ continue). The assessment is **re-evaluable** — a mitigation can also be
proposed later (RCA stalls, situation deteriorates). It is never an irreversible
commitment.

The three triggering circumstances each leave a *different* thing unresolved,
which determines the forwarding path **after** the mitigation verifies (this is
the answer to "what happens after mitigation?" — it is **not** uniformly "continue
to RCA"; that was only row 1 of the old Gate-3 assumption):

| Trigger for inserting a mitigation | cause_state | solution_state | Forwarding after mitigation |
|---|---|---|---|
| **(1)** cause unknown / multiple candidates needing different fixes | UNKNOWN / CANDIDATES | UNKNOWN | **RCA** — hypothesis formulation + evidence-needs |
| **(2)** cause known, solution unclear / multiple complex options | IDENTIFIED | CANDIDATES (reserved) | **Solution deliberation** (follow-on; reuses hypothesis machinery) |
| **(3)** cause + solution known, implementation takes time | IDENTIFIED | SELECTED, `solution_feasible=DEFERRED` | **Handoff / schedule** — CLOSE-with-documented-solution, unless a gone⇒gone confirmation stands (then RESOLVED; see §Decision 2) |

If **no** Axis-B gap exists (cause known, solution known, implementable now), the
flow is **direct**: verify → propose solution → accept → verify → RESOLVED. No
mitigation, no hypothesis machinery. (This is the case the old model trapped.)

**Single insert, never a dead-end.** The engine models **one** mitigation per
investigation (forward-only). If the first mitigation doesn't stabilize, the
flow stays open to user-led action: the agent acknowledges it didn't work, may
propose an alternative *in prose / as a fresh proposed action*, and the case
continues opportunistically (or closes). The single-record constraint is a
data-model simplification, not a cap on remediation attempts (INV-24).

**Close-anytime.** CLOSE is always available from any point in the flow — the user
may abandon, or progress may be blocked by data limits (can't obtain the evidence)
or implementation limits (fix can't be applied here). This is the existing
INVESTIGATING → CLOSED disposition handshake, now reachable without a path gate.

### 2.3.1 Derived stage label

The UI stage label is a pure derived view over the action-compliance gates
(redesign R4), not a driver:

- `mitigation.accepted ∧ ¬mitigation.verified ∧ no mitigation.disposition` → **"Mitigating"**
- `solution_accepted ∧ ¬solution_verified` → **"Resolving"**
- else → **"Investigating"** (sub-phase distinguished by `symptom_verified` /
  `cause_state`, not by the stage enum)

The one definition of a settled mitigation is `mitigation_settled_of`
(verified once, or disposed of, forward-only; #3053 Q2). The operator list
calls it on the stored gates; the stage, `cause_assurance.mitigation_settled`,
the progress monitor and the disposition writer read it through
`MitigationRecord.settled`, the property readers with a loaded record use.

### 2.4 Diagnostic Feasibility (Advisory Signal)

Root cause analysis is sometimes infeasible — not because of urgency, but because of **boundary constraints**: the system is a black box, is being decommissioned, or has a known intractable condition where a workaround is the accepted permanent strategy.

The `rca_infeasible` field on `ProblemVerification` captures this as an **advisory signal** — a boolean set by the LLM, during verification or later, paired with a rationale string explaining why.

#### 2.4.1 How It's Set

The LLM evaluates diagnostic feasibility during INQUIRY/verification when it detects:

- **Uncontrollable external dependencies**: 3rd-party SaaS APIs where internal telemetry is inaccessible
- **Deprecated/EOL systems**: Systems scheduled for decommission where RCA engineering hours are wasted
- **Known intractable conditions**: Transient jitters, flaky behaviors where retry/workaround is accepted policy
- **User explicitly declines RCA**: User states "just need a workaround" or "don't want to debug this"

The LLM sets `rca_infeasible=True` and populates `rca_infeasible_rationale` with the reason. To take it back it sends `False` with what changed in the rationale, which clears both. An answer without a rationale erases nothing: `False` alone changes nothing, and `True` alone keeps a stored rationale (#3734).

#### 2.4.2 What It Does NOT Do

- **Does not select a path.** There is no path fork to influence (unified opportunistic flow).
- **Does not force closure.** The user can always request RCA even when the signal is set.
- **Does not skip hypothesis formulation.** Even for external dependencies, lightweight hypotheses have diagnostic value (e.g., "the 503s correlate with our request rate exceeding their undocumented limit" is testable).

#### 2.4.3 What It Does: Post-Mitigation Behavior

The signal's effect is narrow and specific — when a mitigation has been verified but the cause remains uncertain, it changes whether the agent pushes RCA or offers closure:

| `rca_infeasible` | Post-mitigation agent behavior |
| --- | --- |
| `False` (default) | Agent pushes toward RCA: *"The mitigation is working. Now let's investigate the root cause to prevent recurrence."* |
| `True` | Agent proposes closure, leading with the mitigation's record (`mitigation_line` over the record's `mitigation`, #2100, #3140 S4c-2a): *"The problem was observed relieved after the mitigation (turn 7). Since [rationale], shall we close this case?"*, or *"The user reported the mitigation stable (turn 7). …"* on a declaration. Uses User-Agent Handshake — user must confirm. |

The close is not offered on a case that confirms a resolution (closure readiness SUGGEST_RESOLVE, both absence legs): there the resolve offer is the one the case warrants, made by the resolution backstop (INV-43) or by the model's own RESOLVED proposal. Every engine opener reads closure readiness before choosing its target (#1885).

If `rca_infeasible=True` but the user says "actually, let's dig deeper" — the agent proceeds with RCA. The signal is advisory, not binding.

#### 2.4.4 Terminal State

Cases closed via this path use the existing terminal state:

- `status = CLOSED`
- `closure_reason = "closed_rca_infeasible"`: the rationale ranks it above `mitigation_sufficient`, which also holds on this path (the documented mitigation is preserved on the closed case). Its reply and report label assert nothing about the mitigation; the mitigation's record follows them (§4.4, "What a closure says about a mitigation").

`RESOLVED` remains pristine — it always means a permanent fix with verified root cause. See §4.5.1 for runbook generation.

### 2.5 Design decisions and open follow-ons

The unified flow was ratified with the following decisions (resolved 2026-06-05):

1. **Solution-space deliberation reuses the hypothesis / evidence-needs machinery.** Candidate solutions are enumerated, compared, and selected through the same propose/evidence/converge loop that drives causal hypotheses, rather than a parallel structure — a dedicated structure is introduced only if a clear advantage emerges. This is the genuinely under-built surface today: the current SOLUTION stage assumes a *single obvious fix* to propose-and-verify and has no notion of deliberating across a solution space (trade-offs, workaround-vs-permanent, design choices). `solution_state = CANDIDATES` is the reserved hook for this; the deliberation-loop design (what "evidence" means for a solution choice, and how `solution_state` advances UNKNOWN→CANDIDATES→SELECTED) is the highest-value follow-on work.
2. **Deferred-implementation disposition is CLOSE-with-documented-solution — unless the cause is already counterfactually confirmed** (forwarding row 3 in §2.3) — no third terminal state unless analytics genuinely need to separate "resolved-pending-impl" from "abandoned." The documented root cause + selected fix are preserved on the closed case (`closure_reason = solution_deferred`). The reason and the offer say the root cause is documented, so both need an identified cause: a likelihood alone (`working_conclusion`) licenses a fix and is not enough (`cause_claim`, #3668); such a close takes the next reason that holds.

   The exception is **resolve preservation** (INV-37). `solution_feasible` is written by the LLM and reset by the engine only by the deferral refusal (INV-49), so the DEFERRED flag outlives the deferral: a case can carry it while a resolution confirmation (gone⇒gone: a qualifying `causal_absence` row and a `symptom_absence` row at or after it) arrives on a later turn. That case is resolution-grade, and closing it would record it unresolved and discard the attribution. The engine-side proposer therefore consults `assess_closure_readiness` and proposes **RESOLVED** on `SUGGEST_RESOLVE`, exactly as the LLM-proposal path and the confirm-time guard already did — deferred implementation says *when* the remaining work lands, not whether the cause was found. Trigger is `_resolution_confirmed`, the same bar `assess_resolution_readiness` uses for READY; a merely stabilized case has `symptom_absence` without the cause row and correctly does not pivot.
3. **One mitigation record for now** (forward-only), but the flow must stay open to user-led action so a non-mitigating insert is never a dead-end (§2.3; INV-24). Multiple structured mitigation records are a possible future extension.
4. **`cause_state = CANDIDATES` is derived** from the active-hypothesis count (≥2 ACTIVE hypotheses), not a second stored field — coupled to the prompt change that forces hypothesis emission under uncertainty (they ship together; see §1.4.1 and INV-22). A derived signal over an unreliable producer is worse than the boolean it replaced, so the derivation and the prompt mandate are not separable.
5. **Resolution-gate interaction** (`solution_verified` ↔ the absence-evidence end-state) is revisited *after* this redesign rather than folded in — see the resolution-gate notes and the loop-bound (same-turn offer) guard in §1.2.

Parse-time robustness for malformed LLM structured output (the general never-500 backstop) is a separate layer, specified in [error-handling-and-recovery.md §3.4](./error-handling-and-recovery.md#34-never-500-backstop-for-parse-time-validation-errors).

---

## 3. Turn Progress Tracking

### 3.1 Evidence Milestone Validation

The LLM structured output is the **sole authority** for milestone advancement.
When the LLM claims a milestone has been reached (via the `milestones` field in
its response schema), the evidence processor validates the claim against the
case's evidence. It does NOT independently advance milestones. `ResponseApplier`
step 2b reviews the claims `llm_claimable_milestones` admits (engine-derived
milestones such as `root_cause_identified` are excluded) and reverts every
unsupported one: the milestone leaves the turn's completed milestones, and the
symptom claim is withdrawn through `unverify_problem`.

**Design Decision (Issue A)**: The evidence processor was previously a
keyword-based discovery layer that parsed LLM-generated analysis text to find
milestones. This created a dual pathway for advancement and was fragile. It is
now validation-only.

```python
def validate_milestone_claims(
    case: Case,
    milestones_claimed: List[str],
    reasoning: Optional[EvidenceTrail] = None,
) -> List[MilestoneValidationResult]:
    """
    Validate that LLM milestone claims are supported by evidence.

    This does NOT advance milestones. It counts the current turn's evidence
    in each claim's expected categories and, when that falls short, the
    evidence collected on the turns cited as turn references ("turn_N") in
    evidence_trail.evidence_analyzed.

    Called: by ResponseApplier step 2b, which reverts every claim this
    finds unsupported
    """
    cited_turns = turn_references(reasoning)  # "turn_N" entries only

    for milestone in milestones_claimed:
        expectations = MILESTONE_EVIDENCE_EXPECTATIONS[milestone]

        # The current turn's evidence first; cited turns only when it falls short
        relevant = current_turn_evidence_ids(case, expectations)
        if len(relevant) < expectations["min_evidence"]:
            # Adds only evidence not already counted (a cited turn may be this one)
            relevant += cited_turn_evidence_ids(
                case, cited_turns, expectations, exclude=relevant
            )

        if len(relevant) < expectations["min_evidence"]:
            log_warning(
                f"Milestone '{milestone}' claimed with {len(relevant)} relevant evidence "
                f"(expected >= {expectations['min_evidence']})"
            )  # the result is invalid; the caller reverts the milestone

# PROGRESS_MILESTONE_EVIDENCE_EXPECTATIONS and the gate-milestone triggers
# are canonical in investigation-data-models.md §1.2 "Progress Milestone
# Evidence Expectations". See that table for min_evidence counts, expected
# categories per progress milestone, and the four gate-milestone triggers.
```

**Evidence Classification**:

Evidence is created after LLM evaluation with a specific category assigned.
See [Evidence Model](./evidence-driven-investigation-framework.md#5-evidence-model) for the canonical specification.

| Category | Description | Used In Stage |
| --- | --- | --- |
| `SYMPTOM_EVIDENCE` | Data showing the problem exists (verifies symptoms, scope, timeline, changes) | every stage |
| `CAUSAL_EVIDENCE` | Data explaining why the problem happened (requires hypothesis to exist) | every stage |
| `SYMPTOM_ABSENCE_EVIDENCE` | Confirmation the symptom is gone — after a workaround (cause may persist), or after the fix, where it is the problem leg of a resolution | MITIGATION, TREATMENT |
| `CAUSAL_ABSENCE_EVIDENCE` | Confirmation the root cause is eliminated after the fix (the cause leg; RESOLVED also needs the symptom row at or after it) | TREATMENT; MITIGATION for a permanent fix's result |

### 3.2 Turn Recording and Progress Detection

```python
async def record_turn(
    case: Case,
    user_message: str,
    agent_response: str
) -> TurnProgress:
    """Record turn and detect progress"""

    # Capture state before
    progress_before = case.progress.dict()
    evidence_count_before = len(case.evidence)

    # Process turn (agent work happens here)

    # Capture state after
    progress_after = case.progress.dict()
    evidence_count_after = len(case.evidence)

    # Detect state changes (gate signals and progress indicators)
    # NOTE: the mitigation pair (mitigation_accepted/mitigation_verified) are
    # LLM emission symbols that materialize into the single progress.mitigation
    # record. cause_state is engine-derived, so it is not boolean-diffed here —
    # the recompute reports its own rising edge instead, and the engine appends
    # "root_cause_identified" to this turn's milestones on the turn cause_state
    # newly reaches IDENTIFIED. The name is the one the derived
    # CaseProgress.completed_milestones map already uses, so the per-turn list
    # and the case-level snapshot share one vocabulary. Without that append the
    # per-turn readers (the transparency counter above all) key on a name that
    # engine-derivation stopped producing — see INV-35.
    STAGE_GATE_MILESTONES = {"mitigation_accepted", "mitigation_verified", "mitigation_disposed", "solution_accepted", "solution_verified"}
    PROGRESS_INDICATORS = {"symptom_verified", "solution_proposed"}

    all_changed = [
        key for key in progress_before
        if isinstance(progress_before[key], bool)
        and progress_before[key] == False
        and progress_after[key] == True
    ]

    # Gate milestone changes trigger stage recomputation
    stage_gate_completed = [k for k in all_changed if k in STAGE_GATE_MILESTONES]

    # Progress milestone changes are recorded but do NOT affect stage
    indicators_completed = [k for k in all_changed if k in PROGRESS_INDICATORS]

    milestones_completed = all_changed  # Both types are recorded in turn history

    # Detect evidence added
    evidence_added = []
    if evidence_count_after > evidence_count_before:
        new_evidence = case.evidence[evidence_count_before:]
        evidence_added = [e.evidence_id for e in new_evidence]

    # Detect hypotheses generated this turn
    hypotheses_count_before = len([h for h in case.hypotheses.values() if h.created_at < turn_start_time])
    hypotheses_count_after = len(case.hypotheses)
    hypotheses_generated = hypotheses_count_after - hypotheses_count_before

    # Detect solutions proposed this turn
    solutions_count_before = len([s for s in case.solutions if s.proposed_at < turn_start_time])
    solutions_count_after = len(case.solutions)
    solutions_proposed = solutions_count_after - solutions_count_before

    # Determine if progress made (broadened definition)
    progress_made = check_if_progress_made(metadata)

    # ============================================================
    # PROGRESS DEFINITION (for turns_without_progress counter)
    # ============================================================
    #
    # Progress IS made when ANY of the following occur:
    #
    # STRUCTURAL ARTIFACTS:
    # - Gate milestone transitions False → True (e.g., solution_accepted)
    # - Progress milestone transitions False → True (e.g., symptom_verified)
    # - Evidence is added to the case
    # - New hypothesis is generated
    # - Hypothesis state changes (ACTIVE → VALIDATED/REFUTED)
    # - ProposedAction is created (agent proposed something actionable)
    # - User confirms problem statement or path selection
    # - Files uploaded
    # - Case action occurred (phase transition or disposition change)
    #
    # INVESTIGATIVE BEHAVIORS (a skilled troubleshooter gathering data IS progressing):
    # - TurnOutcome.DATA_REQUESTED — agent asking for specific data
    # - TurnOutcome.HYPOTHESIS_TESTED — hypothesis evaluated this turn
    # - TurnOutcome.DATA_PROVIDED — user responded with requested data
    # - hypothesis_evidence_links_applied > 0 — evidence linked to hypotheses
    #
    # Progress is NOT made when:
    # - Pure CONVERSATION with no structural or investigative activity
    # - Agent repeats previous information
    # - Conversation is off-topic or circular
    #
    # RATIONALE: The old definition only counted structural artifacts, causing
    # premature stagnation detection when the agent was actively investigating
    # (requesting data, testing hypotheses, linking evidence). A copilot that
    # is actively gathering information should not be penalized.

    # Create turn record
    turn = TurnProgress(
        turn_number=case.current_turn,
        milestones_completed=milestones_completed,
        evidence_added=evidence_added,
        progress_made=progress_made,
        # Updated logic: Robust outcome determination based on milestones, evidence, hypotheses
        outcome=self._determine_turn_outcome(case, metadata, outcome_override="conversation")
    )

    case.turn_history.append(turn)
    case.current_turn += 1

    # Track turns without progress
    if progress_made:
        case.turns_without_progress = 0
    else:
        case.turns_without_progress += 1

    # Progress monitoring (replaces old stagnation detection)
    # After N investigative turns without a milestone completing, the
    # ProgressMonitor activates transparent mode — surfacing what milestone
    # is pending and what evidence would advance it. Also checks for agent
    # state repair patterns (hypothesis deadlock, anchoring, etc.).
    # See: docs/architecture/investigation-engine/progress-transparency.md

    return turn


def determine_turn_outcome(case: Case, progress_made: bool) -> TurnOutcome:
    """
    Determine turn outcome classification.

    Checked AFTER milestone detection and evidence processing.
    Used for LLM observability and metrics (not workflow control).
    """

    # Disposition action
    if case.is_terminal:
        return TurnOutcome.CASE_RESOLVED if case.state == CaseState.RESOLVED else TurnOutcome.OTHER

    # Milestone completed
    if any(milestone_completed_this_turn(case)):
        return TurnOutcome.MILESTONE_COMPLETED

    # Hypothesis validated
    if any(h.tested_at == case.current_turn for h in case.hypotheses.values()):
        return TurnOutcome.HYPOTHESIS_TESTED

    # Evidence provided
    if any(e.collected_at_turn == case.current_turn for e in case.evidence):
        return TurnOutcome.DATA_PROVIDED

    # Agent requested data
    if agent_requested_data_this_turn(case):
        return TurnOutcome.DATA_REQUESTED

    # Conversation only
    return TurnOutcome.CONVERSATION
```

### 3.3 Diagnostic Reasoning Requirements

The agent must demonstrate context-specific diagnostic reasoning — grounded in this case's evidence — before suggesting any action, mitigation, or hypothesis during INVESTIGATING. The reasoning structure (OBSERVATION → ANALYSIS → CONCLUSION), confidence calibration and prohibited patterns are canonical in:

See **[Agent Behavioral Rules — Rule 2: Evidence-Grounded](./agent-behavioral-rules.md#rule-2-evidence-grounded)**.

**Scope note**: The requirement applies to all agent suggestions during INVESTIGATING state (mitigation proposals, hypothesis generation, diagnostic/solution suggestions, data requests). INQUIRY state (problem statement refinement) is exempt because investigation hasn't started yet.

---

## 4. Supported Case Lifecycles

This section outlines all possible case lifecycles and their associated milestones.

### 4.1 Inquiry-Only Lifecycle (No Investigation)

**User Goal**: Ask a quick question or get clarification without starting a formal investigation.
**Flow**: `INQUIRY` → `CLOSED`

#### Workflow Steps

1. **User Inquiry**: User asks a question (e.g., "How do I check logs?").
2. **Agent Response**: Agent answers the question.
3. **Closure**: User leaves or explicitly closes the session.

#### Milestones

- None (Investigation milestones do not start).

---

### 4.2 (Retired)

A runbook-matched case follows §4.3 (Direct Investigation), or §4.4 (Mitigated Investigation) when the matched Cause's `mitigation` intervention is applied first, as the DIAGNOSIS prompt instructs when impact is severe. The same-turn path this section described was never completed, and was removed (#2482).

---

### 4.3 Direct Investigation (no mitigation)

**User Goal**: Diagnose an issue, find the root cause, and fix it permanently — with no impact-now gap that requires a mitigation detour.
**Flow**: `INQUIRY` → `INVESTIGATING` → `RESOLVED`

This is the common case: cause known or discoverable, solution implementable now.

#### Workflow Steps & Milestones

**Phase 1: Inquiry**

- **Goal**: Establish problem statement.
- **Transition Trigger**: User confirms problem statement (Gate 1) and decides to investigate.

**Phase 2: Investigation** (one opportunistic flow)

- Agent verifies symptoms using evidence
  - Progress indicator: `symptom_verified` (LLM sets when symptoms confirmed)
- Diagnostic machinery runs **iff the cause is uncertain** (`cause_state ∈ {UNKNOWN, CANDIDATES}`):
  - Agent forms hypotheses, tests against evidence; when ≥2 plausible causes remain active the engine derives `cause_state=CANDIDATES`
  - When a single cause is established (or the error is self-naming), the engine records `cause_state=IDENTIFIED`. For self-naming errors this can happen as early as turn 1 — the engine records the cause it legitimately knows; it is never path-stripped.
  - Hypothesis-before-causal-evidence ordering is prompt guidance in the unified INVESTIGATION block (a causal claim presupposes a hypothesis to attach to)
- Agent proposes a concrete solution action
  - Progress indicator: `solution_proposed`; assessment: `solution_state=SELECTED` (`solution_feasible=NOW`)
- **Solution accepted → "Resolving"** (inference-based)
  - User complies with the proposed solution → gate milestone `solution_accepted`
  - If user questions or refuses → continues investigating, agent refines approach
- **Resolution verification** (iterative)
  - Agent verifies whether the fix worked from submitted data
  - If fix worked → agent proposes resolution via User-Agent Handshake
  - If fix failed → extended investigation: failure analysis → gap identification → targeted data request → new hypothesis → revised fix; escalation when no viable options remain

**Phase 3: Resolution**

- **Transition Trigger**: User confirms fix worked via User-Agent Handshake → gate milestone `solution_verified`
- **State**: `RESOLVED`.

---

### 4.4 Mitigated Investigation (impact-now gap)

**User Goal**: Stop active impact quickly, then continue the investigation.
**Trigger**: An Axis-B mitigation gap — something is hurting now that can't be fully resolved this session. The agent *proposes* a mitigation in-prompt (no path is chosen upfront); the user accepts or declines.

A mitigation is an **insert** into the same unified flow, not a separate path
(§2.3). After it verifies, forwarding depends on what is still unresolved (§2.3
forwarding table): cause uncertain → RCA; cause known / solution unclear →
solution deliberation; cause + solution known but deferred → CLOSE-with-documented-solution (or RESOLVED when a gone⇒gone confirmation already stands — §Decision 2).

#### Mitigated → RESOLVED

**Flow**: `INQUIRY` → `INVESTIGATING` (mitigation insert, then RCA + permanent fix) → `RESOLVED`

**Gate signals / record**:

- `mitigation_accepted` (LLM emission) → materializes `mitigation.accepted`: user acknowledged executing the proposed mitigation.
- `mitigation_verified` (LLM emission) → materializes `mitigation.verified` + `completed_at_turn` when a problem-bound re-check shows the problem relieved after the attempt (#2100); `mitigation_disposition` records the user's declaration (`declared_stable`) or the stall's choice (`proceed_unmitigated`). Either way the case continues opportunistically (the "Mitigating" label clears).
- `solution_accepted`: user acknowledged executing the permanent solution → "Resolving".
- `solution_verified`: permanent fix validated (User-Agent Handshake) → RESOLVED.

#### Mitigated → CLOSED

**Flow**: `INQUIRY` → `INVESTIGATING` (mitigation insert) → `CLOSED`

The user decides the mitigation is sufficient (or RCA is infeasible, see §2.4) and does not pursue a permanent fix. Two paths lead here:

1. **Agent-proposed** (when `rca_infeasible=True` and the cause remains uncertain): after the mitigation verifies, the agent proposes closure via User-Agent Handshake instead of pushing RCA.
2. **User-initiated** (any case): the user closes via UI at any time (close-anytime, §2.3).

**Closure**: `CaseState.CLOSED` with `closure_reason="mitigation_sufficient"` (`closed_rca_infeasible` on the agent-proposed path, which needs the rationale). The documented mitigation (and any partial findings) is preserved on the closed case.

**What a closure says about a mitigation** (#2100, D3.3/D5.3). The engine's closure texts state the record, from one composer (`narration.offers.mitigation_line`, over the outcome record's `mitigation`, #3140 S4c-2a), never a verdict the record does not hold; the decide-time propose-close calls it over `cause_assurance.mitigation_observation` (`terminal_transitions.mitigation_closure_line`). It speaks to no particular reader. It states each fact that holds, in this order:

1. the user's declaration: "the user reported the mitigation stable (turn D)";
2. the bound relief: "the problem was observed relieved after the mitigation (turn N)", or "after the mitigation and a later fix" when a dated SOLUTION ran after the attempt's turn, by the relief's. When the relief row's own coverage has a stated year, zoned or local (the scan pairs no start of another class, #3341), runs forward, spans at least a minute and ends by the time the row was recorded, ", and the data it cites covers about 5 minutes" follows (rounded half up, then minutes under 2 hours, hours under 2 days, then days; a naive timestamp is read as UTC). An instant, a year the parser supplied, an unclassified source or future-dated coverage names the turn only. No message clock is read;
3. a bound persistence beside a relief in another turn: "the problem was seen again at turn M" (", before that relief" when a later relief holds). A persistence with no relief reads "the problem was still present after the mitigation (turn M)" (#3120), and so does a relief and a persistence in the same turn, in place of both, with no relief clause or data window: the record cannot order them (#3053 S3d-6);
4. the stall's proceed: "the investigation went on before the mitigation was verified (turn P)";
5. with none of these: "a mitigation was applied (turn A); the record ties no re-check to it". The mitigation's read credits a re-check only through a row bound to the problem, so the line asserts nothing about rows that read does not consume; what the problem was last observed as, verifying rows included, is the "Last observed" line's to say (#3299). A stored `verified` with no bound row reads this way (the record is read as stored). An attempt with no execution turn reads "a mitigation was applied; its attempt is undated, so no re-check can be tied to it": no bound row is read against it, so F5 cannot apply to it either.

"stabilized" appears in none of them. Where the line goes, by reason:

- **replaces the reply**: `mitigation_sufficient` ("Case closed — <line>; root-cause analysis was deferred.");
- **follows the reason's reply**: `closed_rca_infeasible`, `solution_deferred`, `closed_restatement_held`, `closed_insufficient_evidence`;
- **omitted**: `inquiry_only` (no record can exist), `closed_false_alarm` (the problem was not present) and `resolution_declined` (the fix was confirmed).

The closed reply's line is one text, composed from the record alone (`narration.replies.closure_statement`: the closure's reason, the cause's identification leg, the attempts, `reported_change_turns` and the mitigation line; #3140 S4c-2a), and `GET /cases/{case_id}` publishes it as `outcome.closure.statement`: null on a record below shape 7, until `fm-backfill-case-outcome` rewrites it. It speaks to no particular reader: a `resolution_declined` close reads "Case closed — the fix was confirmed to work; the case was not marked resolved.", and a line naming what the case keeps says it is "recorded in the case", since the closure summary can be skipped, can fail or can be absent.

The report's Mitigation Status section renders in a closure summary (not a declined close's) whenever the outcome record holds an accepted mitigation, an accepted MITIGATION action ran, or a MITIGATION action is pending (#3140 S4c-2b), a false alarm with nothing to list excepted. It opens with the line when the record holds the mitigation, a false alarm's excepted, then lists the fixes applied and, under "Proposed, not recorded as executed:", the pending mitigations (each through its `Solution`, else by its description), then the fixes still proposed, as the resolution summary's fix section selects them (§4.5.0, *Solution Applied*; #3140 S4b-2): a superseded or rejected proposal, a pending DIAGNOSTIC, or a restatement of an applied fix, is not listed, and no content is listed twice (a pending mitigation an applied fix states shows as that applied entry). With no mitigation on the record and no accepted MITIGATION action, it opens with "No mitigation was recorded as executed.": the one section a closed case lists a pending mitigation in. With no `ProposedAction`, the line is followed by the solutions under "Solutions Proposed", noting that the mitigation's action was not recorded. A `resolution_declined` close renders no Mitigation Status. What the record holds decides whether a closure summary states a fix, never the reason it closed on (#3653): a fix that ran or is still proposed is stated on every close: in Mitigation Status when that section renders, else in the resolution summary's fix section (§4.5.0, *Solution Applied*), whose Proposed Solution says it was not recorded as executed, and is listed there beside a fix that was; never in both. What registered as no fix follows under its own heading, a declined close excepted: "Changes Reported", what the user reported carrying out (INV-49), with the turn, and "Fixes Suggested, Cause Not Established", the pending fixes M5 downgraded. A false alarm's problem was never present, so it states what ran or was reported, and no proposal. The report reads the mitigation and the milestones off the terminal record (`mitigation`, `milestones_shown`; #3140 S4b-1) and composes the line from its `mitigation` (S4c-2a), as the closed reply and the rca-infeasible propose-close do: the line states the mitigation's current disposition, not its relief and persistence history (#3119). A report with no terminal record, a resolution summary included, says the milestones it reached are not listed and lists its solutions under "Solutions Proposed", saying the record was unavailable (a declined close, in place of its fix), logged and counted on `case_outcome_write_failures_total{at="read"}`. A closure reason has three labels, each one table in `lifecycle.py` for its surface (#3213 S5a): the closure summary's sentence `CLOSURE_REASON_LABELS`, the report's and `CaseDetail.outcome.closure.label`; the name `CLOSURE_REASON_TITLES` (`closure.title`); and the compact form `CLOSURE_REASON_SHORT_LABELS` (`closure.short_label`). `CaseDetail.outcome.solution_label` states the solution row from the record alone (`SOLUTION_LABELS`). Every section of a closure summary reads one reason, the record's `closure.reason`, else the column (#3140 S4c-1). A `closed_insufficient_evidence` close whose record identifies a cause (`cause_claim`: a validated chain or a conclusion, never a likelihood alone, #3668) and holds no SUCCEEDED window (#2419) has a Data Boundary saying "A root cause was identified; no fix of it was confirmed to work." with no candidate or data lists, and a Recommendation to start from the identified cause. The report's closure label for `mitigation_sufficient` is "Closed — a mitigation was applied; root-cause analysis deferred", and its milestones list "mitigation verified" only while that verdict holds (a stored verdict with no bound row is read as stored). The rca-infeasible propose-close leads with it (§2.4.3). The LLM-driven close keeps the model's own prose; the rule binds the engine's lines.

**Post-terminal**: agent offers runbook generation only for RESOLVED cases (§4.5.1); CLOSED cases get the closure summary only.

#### Mitigation Is Iterative, Forward-Only

A mitigation is not assumed one-shot. The agent may adjust its approach and propose multiple attempts until the problem is seen relieved or the user declares it stable; each accepted attempt is recorded in `action_attempts`. The `mitigation` record itself is **single and forward-only** (INV-24): `accepted` / `verified` / `disposition` are never reset, and `completed_at_turn` is stamped once, by the derived verdict or a `declared_stable` disposition, with the turn whose response carried it (a replayed one's hold turn, #2537): the boundary for up-weighting pre-mitigation evidence in later RCA. If a mitigation fails to stabilize, the flow stays open to user-led action — the agent acknowledges it didn't work and may propose an alternative in prose, or the user closes (§2.3, the no-dead-end rule).

#### How the System Distinguishes Outcomes (Retrospectively)

The retrospective shape is **direct** vs **mitigated**, derived from
`progress.mitigation is None`:

| Field | Mitigated → RESOLVED | Mitigated → CLOSED | Direct → RESOLVED |
| ----- | ------------------- | ------------------- | ----------------- |
| `mitigation` present | Yes | Yes | No |
| `mitigation.accepted` / `.verified` | True / True | True / True, or `disposition` `declared_stable` | n/a |
| `solution_accepted` / `solution_verified` | True / True | False / False | True / True |
| `cause_state` | IDENTIFIED | May be UNKNOWN/CANDIDATES | IDENTIFIED |
| `CaseState` | RESOLVED | CLOSED | RESOLVED |
| `closure_reason` | None | `mitigation_sufficient` | None |
| **Knowledge artifact** | **Runbook** | **Closure Summary only** | **Runbook** |

`closure_reason` is `None` for all RESOLVED cases — resolution itself is the
categorization. Only CLOSED cases carry a `closure_reason` value (`inquiry_only`,
`closed_false_alarm`, `resolution_declined`, `solution_deferred`, `closed_rca_infeasible`,
`mitigation_sufficient`, `closed_restatement_held`, or
`closed_insufficient_evidence`). `derive_closure_reason` (in
`terminal_transitions.py`) picks the most specific reason first: `inquiry_only`
when the case never left INQUIRY; `closed_false_alarm` when the evidence showed
the reported symptom was never present (`problem_status` INVALIDATED —
[§ Verifying the problem statement](#141-verifying-the-problem-statement-three-outcomes));
`resolution_declined` when the fix was confirmed to work and the user declined to
mark it resolved (a resolve decline stands, #2360). A direct REST close
(`POST /cases/{id}/close`) of a case on which a close would pivot to the resolve
offer (INV-37, `close_pivots_to_resolve`, a pending check included) is that
decline: `execute_user_closure` answers the resolve offer `declined` (the open
one, or the one the pivot would open) before deriving, so it closes as
`resolution_declined` (#2418);
`solution_deferred`
when the cause is identified and a fix documented, whether or not it was applied
(#2421); `closed_rca_infeasible` when RCA
was declared infeasible with a rationale; `mitigation_sufficient` when a
mitigation is verified by a bound re-check and still holding, or declared stable
by the user, unless a re-check bound to the problem sees it present after the
declaration as its latest observation (F5, ruled 2026-11-07: a persistence in
the declaration's turn or before it stays the user's call, and a later relief
restores the reason); `closed_restatement_held` when the restatement guard held
every unsettled root (#1195); otherwise `closed_insufficient_evidence`. It no
longer keys on the `INSUFFICIENT_EVIDENCE` verification-status cell (see
[Insufficient-Evidence Handling §3.5](./insufficient-evidence-handling.md)),
which a case stuck at symptom verification never reaches.

---

### 4.5 Post-Terminal Operations

After a case reaches RESOLVED or CLOSED, the system auto-generates a terminal summary. For resolved cases, the user may additionally request runbook generation.

#### 4.5.0 Auto-Generated Terminal Summary

**Trigger**: Synchronous on terminal transition (both RESOLVED and CLOSED). The closure-turn agent reply waits for the render and embeds the rendered markdown inline. A render failure is caught — the state transition still commits — but the chat reply tells the user generation didn't complete and the regen affordance is offered on the same ack turn for retry.

**Implementation**: `TerminalTurnHandler.auto_generate_report()` (`milestone_engine/terminal_turns.py`) calls `ReportGenerationService.render_reports()` (deterministic, no write, no LLM call) and adds the row to the turn's `TurnCommitPlan`, so it commits with the terminal state in the turn's one commit (#1882). It returns either the rendered markdown (success), a skip note (gate FAIL), or a failure note (render error). The closure-turn reply is composed by `_compose_terminal_reply()` which appends the return value to the deterministic status line. Called from three places: the explicit-confirmation path, the dropdown-resolution path, and the end-of-turn LLM-driven transition path.

**Substance gate** (`should_generate_terminal_summary()` in `terminal_transitions.py`): RESOLVED always generates — a verified solution is meaningful content by definition. CLOSED requires `evidence > 0` OR `hypotheses > 0` OR `completed_milestones > 0`. The gate is substance-only by design — conversation depth (`message_count`) is intentionally not a signal, since terminal Q&A inflates it and would let the verdict flip after closure. The three substance signals are naturally frozen in CLOSED state, so the gate is stable across the terminal lifetime without a snapshot field.

**Summary types**:

| Case Status | Report Type | Content Structure |
|-------------|-------------|-------------------|
| RESOLVED | `RESOLUTION_SUMMARY` | Problem Statement (with its status at close, for a verified problem), Root Cause (from validated hypotheses; lists the cause's co-necessary conditions when the graph carries an AND-set), Causal Map (gated), Solution Applied (the executed fix — see below), Confirming Evidence, Timeline, Milestones Reached, Mitigation (if any) |
| CLOSED | `CLOSURE_SUMMARY` | Problem Statement (with its status at close, for a verified problem), Investigation State (milestones/evidence/hypotheses counts), Closure Reason, Leading Hypotheses (top 5 by confidence), the fixes (Mitigation Status when a mitigation is accepted or pending, otherwise Solution Applied and Proposed Solution), Changes Reported and Fixes Suggested, Cause Not Established (after either; each section only when the record holds something for it; §4.4, #3653), Timeline, Recommendation (closed_insufficient_evidence and closed_restatement_held closes) |

**Heading** (#3299): a summary opens with `# Resolution Summary` or `# Closure Summary`, then `**Case:** {title}`; `CaseReport.title` keeps the title lists show.

> **Status at close (#3299).** The outcome record states the problem's *last observation*, not a verdict: over every row bound to the problem and its verifying rows (a verifying row is a present reading), the latest turn of the data, and what that turn's rows show — gone, present, or both. It credits no action, so no window's exclusion applies and no turn bounds it, the verifying turn included; where it and a window name the same relief turn they cite the same row (`_relief_row`), and every row it cites is chosen by a key that does not depend on the order the case's evidence was loaded in. One turn cannot order two readings (#3053 S3d-6), so a turn holding both is stated as both. The record holds `last_observed_turn`, `last_observed_gone_row_id`, `last_observed_present_row_id` (either row may be absent), derived fresh on every fold (shape 8); no `holds` field. A terminal summary of a VERIFIED problem prints, directly under the statement in force and before any "Originally reported as" line, exactly one of: "Last observed at turn N: no longer present (`row`)." / "Last observed at turn N: present (`row`)." / "Last observed at turn N: that turn's data shows the problem both present (`row`) and no longer present (`row`)." / "The record binds no observation to this problem." (no verifying row and no bound row). It says nothing of "still" or "again", and whether a fix or mitigation held remains the Resolution, Mitigation and Closure sections' to say.

Where the last observation is the mitigation's relief turn, `problem.last_observed_gone_row_id` is `mitigation.relief_row_id`: both are `_relief_row`'s choice. An unverified problem, a false alarm or no terminal record gets no line, and so does a record below shape 8, logged and counted until `fm-backfill-case-outcome` refolds it.

**Solution Applied** reports what was *done*, not everything that was said. The engine mints one `Solution` per LLM fix proposal and never stamps its lifecycle fields, so `case.solutions` accumulates every re-proposal of one remediation (fm#1091), and one fix proposed twice in the same words is two rows (#2410). The section therefore lists fixes, not rows (#3140 S4b-2): the outcome record's attempts (accepted SOLUTION actions) and its accepted MITIGATION actions (`accepted_mitigation_ids`, #3216 S6b; a record without them lists the attempts alone), each while its action reads accepted, in acceptance order (an undated acceptance last), one entry per content: the action's `description` and `commands`, the key `solution_outcome` correlates on. The record's attempts and the accepted mitigations are one read, `executed_actions` (`case/domain/models/solution.py`), which the knowledge harvest and the conversion gate read too (#3140 S4c-2b). Each renders through its first `Solution` of that content, else under the action's description. A superseded, rejected or engine-downgraded proposal never ran and is not listed here (a closure summary names some of them under their own headings, below). A **standing proposal** — the first matching `Solution` of each pending SOLUTION's content, unless an applied action has that content, and each `Solution` no action matches, once per content — renders under **Proposed Solution**, in `case.solutions` order, with a note that no fix was recorded as executed (beside a window-0 attempt seen to succeed or relapse, the note says what was seen before any fix, in the per-turn record's window copy, *State Update Timing*), whenever no *permanent* fix (an attempted SOLUTION, even one listed as the mitigation of its text) was executed. That last condition is the load-bearing one: offer supersession covers SOLUTION offers only, so a pending SOLUTION beside an accepted stop-gap is the real fix still outstanding (it must be shown), while a pending SOLUTION beside an accepted SOLUTION is the model restating the executed fix (it must not). This section differs in a closure summary, a declined close's and a false alarm's excepted (#3653): the case closed unresolved, so the executed fix did not settle it, and a pending SOLUTION of other content is shown beside it; a `Solution` no action matches still is not, since it may restate the executed fix (Mitigation Status, when it renders instead, does list one). Because a `Solution` no action matches stays a proposal, one that restates the accepted mitigation shows once as applied and once as proposed (a known cost, kept by the S4c-2 copy ruling, Q5). A pending MITIGATION is no proposed fix: a non-declined closure summary lists it under Mitigation Status, and a resolution summary or a `resolution_declined` close lists it nowhere, as a superseded proposal is not listed (#3140 S4c-2b, ruling Q1/Q2). A pending DIAGNOSTIC, which the engine refused as a fix, is in neither section, and its `Solution` is not re-listed as one no action matches (Q3). A closure summary that is not a declined close's states it under its own heading (#3653, `_unregistered_fixes`): "Changes Reported" when the user reported carrying it out, else, for a fix M5 downgraded and not for a false alarm, "Fixes Suggested, Cause Not Established". A case with **no `ProposedAction` rows at all** records no action that ran, so its solutions render under **Solutions Proposed** with a note saying so, never as applied (the over-claim #787 refuses at `terminal_transitions`): that no accepted action was recorded, or, when the record holds a mitigation, that the mitigation's action was not recorded; with no terminal record, the record's note is the one shown.

Summaries are built from case data fields (hypotheses, solutions, evidence, milestones, timestamps). Stored as `CaseReport` records with `auto_generated=True`. Duration is calculated from `created_at` to `resolved_at` or `closed_at`.

**Causal Map** (`core/investigation/causal_map.py`): a fenced mermaid flowchart serialized deterministically from the persisted causal graph (`CausalNode`/`CausalEdge` rows) — engine-derived, never LLM-authored, so it can only depict structure the investigation established. Node glyphs carry state (✓ validated, ○ not established, ✗ refuted); solid arrows leave only VALIDATED causes; the legend is exported alongside the renderer so diagram and key cannot drift. **Resolution summaries only** (product decision — a closed case's map would read as a conclusion the case never reached, even when a `solution_deferred` close carries an established cause). Gated: renders only when the cause is established (the terminal record's grade, the one the assurance note reads, MECHANISTIC or above; no grade, no map) over a non-trivial, connected graph — size thresholds and label rules live as constants in `causal_map.py`, and the rendered chain must reach the problem anchor. Below the gate the section is omitted entirely; a rendering error also omits the section (fail-closed) and never blocks generation. **Self-contradiction valve** (fm#1091): the map is also withheld when a node it would stamp ✓ validated is the chain root of a hypothesis the same report lists as **Refuted** — the map is the half that asserts a cause produced the problem, so a document must never draw as established a statement it refutes three sections later. The engine cannot tell at render time which axis is right, so it withholds the picture rather than pick one; `faultmaven_causal_map_suppressed_contradiction_total` counts it, and stays at zero while the attach-time 1:1 chain↔hypothesis rule (methodology §7.8.1) holds.

**Report type enum** (`ReportType` in `case/domain/owned_models/report.py`):

- `RESOLUTION_SUMMARY` — auto-generated for resolved cases (always generated)
- `CLOSURE_SUMMARY` — auto-generated for closed cases (subject to substance gate)
- `RUNBOOK` — user-requested via ConversionService (see §4.5.1)

**Dashboard**: `ReportTab` is view-only — displays auto-generated summaries with formatted markdown rendering and download. No manual generate button. If no summary was generated for a closed case (substance gate FAIL), the tab surfaces a derived skip-reason note (via `terminal_summary_skip_reason()` in `terminal_transitions.py`). If the gate PASSed but no Report row exists (generation failed), the tab surfaces a "regenerate from Copilot" note. RESOLVED cases always have a summary.

**Two views, one record**: The chat and the Dashboard show the same `CaseReport` row. The chat renders it once at the moment of generation (and again on each regeneration); the Dashboard renders it persistently. Each regeneration adds a version and marks it current; both views show the current one.

**API endpoints:**

- `GET /api/v1/cases/{case_id}/reports` — List generated reports
- `GET /api/v1/cases/{case_id}/reports/{report_id}/download` — Download report
- `POST /api/v1/cases/{case_id}/reports` — Regenerate (requires terminal state)

#### 4.5.1 Runbook Generation (Knowledge Flywheel)

**Eligibility**: RESOLVED cases only. CLOSED cases are not eligible regardless of `closure_reason` — they lack the confirmed root-cause-to-solution chain that a future investigator can apply. On subsequent terminal Q&A turns, a CLOSED case offers "Regenerate closure summary" when the substance gate would PASS (independent of whether the Report row currently exists — the same affordance handles both re-roll and failed-generation retry). For low-substance closures, no suggestion is offered — there's nothing to summarize.

**Design**: Suggest first, evaluate on acceptance. The agent always offers a DECIDE suggestion at resolution time. Readiness assessment and deduplication happen only when the user accepts — not upfront. This avoids wasted computation and gives the user a clear accept/decline choice.

**Trigger flow (Copilot)**:

```text
User confirms resolution
    → Agent offers DECIDE suggestion: "Would you like me to create a runbook?"
    → User accepts
        → System evaluates readiness + deduplication
        → Possible outcomes:
            SUCCESS           → Draft created, user redirected to Dashboard
            NOT_SUITABLE      → "Not enough data for a quality runbook" (no draft)
            SIMILAR_FOUND     → "Similar runbook exists: {title} ({score}% best-chunk
                                match)" — stated as overlap, not coverage. No draft;
                                a "Generate a new runbook anyway" affordance is
                                offered, and only that explicit confirmation creates
                                one
            GENERATION_FAILED → "Generation failed, try again later"
    → User declines or ignores
        → No evaluation, no side effects
```

**Trigger flow (Dashboard)**:

Users can also generate runbooks from the copilot UI on resolved cases. The generated draft appears in the Dashboard KB page Drafts tab. The same readiness + dedup evaluation applies.

**Readiness assessment** (`assess_runbook_readiness()` in `terminal_transitions.py`):

Maps case data to the 7 canonical runbook sections and checks coverage.

| Verdict | Condition | Outcome |
|---------|-----------|---------|
| `READY` | Problem + root cause + actionable solution + at most 1 enrichment gap | Draft generated |
| `NEEDS_ENRICHMENT` | Critical sections OK, but 2+ enrichment sections thin | Draft generated with quality warning |
| `NOT_SUITABLE` | Missing problem definition or root cause with actionable fix | `NOT_SUITABLE` outcome — no draft |

**Deduplication** (`RunbookKnowledgeBase` vector search over the published-runbook corpus, scoped to the case owner — see `runbook-dedup.md`):

| Best-chunk similarity | Verdict | Outcome |
|------------|---------|---------|
| ≥70% | `SIMILAR_FOUND` | No draft on this turn — the candidate is named by title and score (overlap, never a coverage claim); a "Generate a new runbook anyway" affordance creates one on explicit confirmation |
| <70% | No conflict | Draft generated normally |
| Dedup failed/skipped | `SUGGEST_WITH_CAVEATS` | Draft generated, with the "could not check for duplicates" caveat stated |

**Workflow** (canonical path via `ConversionService`, triggered after user accepts):

1. The chat-side dispatcher (`RunbookCreator.handle_runbook_creation`) builds a `CaseConversionRequest` via `CaseConversionRequest.from_case(case, scope="personal")` — case data (solutions, root cause, hypotheses, evidence) — and runs `ConversionService.convert_from_case` as a fire-and-forget background task. There is no case-conversion HTTP endpoint: the former `POST /knowledge/convert-from-case` was removed in Phase 5.1 ([document-to-runbook-conversion.md](../knowledge-and-ai/document-to-runbook-conversion.md))
2. LLM generates canonical runbook (YAML frontmatter + 7 markdown sections) using `CONVERSION_SYSTEM_PROMPT`
3. `RunbookValidator` checks structure; `QualityScorer` evaluates completeness, clarity, actionability (0-100 score)
4. Draft created in `draft` status in the case owner's personal KB, for the owner to verify
5. User edits draft → re-validates → verifies → ingests into ChromaDB vector DB
6. Verified runbook is chunked by `ContentChunker` (structure-aware markdown splits at every H1-H4 heading, 100-3000 chars, no fixed overlap — measured on the shipped pack: median 1726 chars), embedded (BGE-M3, 1024 dims), indexed for future similarity search. The "512 tokens with 50-token overlap" figure this line used to quote describes the *planned* evidence chunking, not KB chunking, which has never had a token budget or an overlap

**Canonical runbook sections**: Problem Definition, Diagnostic Steps, Mitigation, Root Cause Resolution, Verification, Prevention, Sources.

**API endpoints** (the draft's lifecycle; generation itself has no endpoint):

- `PUT /api/v1/knowledge/conversions/{id}/drafts/{draft_id}` — Edit draft (re-validates)
- `POST /api/v1/knowledge/conversions/{id}/drafts/{draft_id}/verify` — Verify → ingest into vector DB
- `DELETE /api/v1/knowledge/conversions/{id}/drafts/{draft_id}` — Soft delete draft

#### 4.5.2 Knowledge Suggestion Extraction — Removed (#1897)

There is no second case→knowledge workflow. The knowledge-suggestion extraction
(`POST /cases/{case_id}/extract-knowledge` into a platform-admin review queue
that published at global scope) was removed whole, with no replacement: a
resolved case becomes knowledge only through runbook generation (§4.5.1), into
the owner's personal scope.

#### 4.5.3 Cross-Frontend Linking

The copilot links to dashboard for operations that require richer UI:

| Copilot Action                                | Dashboard URL                                      |
|-----------------------------------------------|----------------------------------------------------|
| "View in Dashboard" (after report generated)  | `{DASHBOARD_URL}/cases/{caseId}?tab=report`        |

Dashboard `CaseTabs` reads the `tab` query parameter to auto-select the correct tab on load.

#### 4.5.5 Archival

Independent of post-terminal operations. User can archive any terminal case via the Dashboard case detail page. Archived cases are hidden from the default list but remain accessible via "Include archived" filter.

---

### 4.6 Abandoned / Escalated Investigation

**User Goal**: Investigation stalled or handed off to human expert.
**Flow**: `INQUIRY` → `INVESTIGATING` → `CLOSED`

#### Workflow Steps

1. **Investigation Starts**: Gates and progress indicators partially set.
2. **Stall/Escalation**:
    - Agent cannot find root cause (no viable options — communicates limitations and suggests escalation).
    - User stops responding.
    - User explicitly requests escalation.
    - User closes after a mitigation without pursuing RCA (the documented mitigation is preserved on the closed case).
3. **Closure**: Case marked `CLOSED` with an engine-derived `closure_reason` naming why it ended — a case whose mitigation relieved the symptom closes as `mitigation_sufficient`, one that established nothing as `closed_insufficient_evidence`.

#### Milestones

- Partial progress: `symptom_verified`; `cause_state` may be UNKNOWN/CANDIDATES/IDENTIFIED; `solution_proposed`.
- The mitigation record may be present (`accepted`/`verified`) if a mitigation was performed.
- `working_conclusion`: Summary of findings up to the point of closure.
- `action_attempts`: Complete record of all mitigation and solution actions attempted.
