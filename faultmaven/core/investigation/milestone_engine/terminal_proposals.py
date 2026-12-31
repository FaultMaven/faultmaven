import logging
from datetime import (
    UTC,
    datetime,
)

from faultmaven.core.investigation.cause_assurance import (
    interception_relief,
    mitigation_attempt_turn,
    mitigation_holds,
    pending_symptom_check,
    subject_index,
)
from faultmaven.core.investigation.cause_identification import (
    CauseClaim,
    cause_claim,
    cause_identification_leg,
)
from faultmaven.core.investigation.lifecycle_metrics import (
    engine_proposed_resolution_total,
    evidence_need_status_changed_total,
)
from faultmaven.core.investigation.narration.codes import NoticeCode, OfferCode
from faultmaven.core.investigation.offers import awaiting_request_recheck
from faultmaven.core.investigation.problem_status import problem_on_hold
from faultmaven.core.investigation.terminal_transitions import (
    open_disposition_offer,
    resolution_record_lines,
)
from faultmaven.modules.case.contracts import (
    TERMINAL_HYPOTHESIS_STATES,
    Case,
    CaseState,
    InvestigationActionType,
    NeedPurpose,
    NeedState,
    OfferBasis,
    OfferKind,
    ProblemStatus,
    SolutionFeasible,
    fix_identity,
    is_workaround_downgrade,
)

from .stage_gates import (
    _solution_cause_validated,
    record_decision,
    registers_by_name,
)

logger = logging.getLogger(__name__)


def _failed(case: "Case", turn: int, subjects) -> bool:
    """INV-49: a run at ``turn`` failed once the problem was seen present
    after it (final, as a window reads it)."""
    return (
        interception_relief(case, turn, subjects, until_next_fix=False)[1] is not None
    )


def _seen_working(case: "Case", turn: int, subjects, mitigations: list) -> bool:
    """INV-49: a run at ``turn`` is seen working when it has not failed and
    the problem was seen gone at or after it in a reading no mitigation may
    account for: each mitigation ran after that reading's turn, or before
    the run and shown not holding before it."""
    if _failed(case, turn, subjects):
        return False
    later = [m for m in mitigations if m is not None and m >= turn]
    for ran in mitigations:
        # Before the run: present over (ran, turn], no relief after that.
        if (
            ran is not None
            and ran < turn
            and mitigation_holds(*interception_relief(case, ran, subjects, until=turn))
        ):
            return False
    relief, _ = interception_relief(
        case, turn, subjects, until_next_fix=False, until=min(later, default=None)
    )
    return relief is not None


def _refuse_deferral_over_applied_fix(case: "Case", metadata: dict) -> None:
    """#3039, #3300 (INV-49): DEFERRED becomes NOW on a verified problem, with
    one notice and no offer touched, when some run is seen working and no fix
    blocks. A fix is its wording (``fix_identity``), borne by each SOLUTION
    and DIAGNOSTIC downgraded from one (not a workaround); each
    ``accepted_in_turn`` and ``reported_done_in_turn`` on a bearer dates a run,
    never re-dated, merged or inferred (``_failed``, ``_seen_working``, against
    the accepted MITIGATION and each reported workaround). A fix blocks while
    it has no run seen working and a bearer not superseded dates no run, or a
    run not failed; a bearer superseded by a later turn's proposal never
    blocks, and its runs count (one superseded in its own turn blocks). The
    notice names the newest run seen working, on the registered route when
    its fix has an accepted bearer, and by its ACTION_ID when that registers
    it (``registers_by_name``, #3039 R2). Live cycle only, at its step 1, before
    ``_maybe_propose_deferred_close`` reads the same state."""
    if case.progress.solution_feasible != SolutionFeasible.DEFERRED:
        return
    # VERIFIED excludes both hold statuses (``PROBLEM_ON_HOLD``).
    if case.progress.problem_status != ProblemStatus.VERIFIED:
        return
    runs, open_fixes, registered = [], set(), {}
    subjects = subject_index(case)
    for a in case.proposed_actions:
        if a.action_type != InvestigationActionType.SOLUTION and not (
            a.action_type == InvestigationActionType.DIAGNOSTIC
            and a.downgrade_reason
            and not is_workaround_downgrade(a)
        ):
            continue
        key = fix_identity(a.description)
        if a.state == "accepted":
            registered[key] = a
        dated = [
            t for t in (a.accepted_in_turn, a.reported_done_in_turn) if t is not None
        ]
        runs += [(t, key, a) for t in dated]
        # Superseded in its own turn: a sibling of the response asserted it.
        asserted = a.state != "superseded" or (
            a.superseded_reason == "reproposal"
            and a.superseded_in_turn == a.proposed_in_turn
        )
        if asserted and (
            not dated or not all(_failed(case, t, subjects) for t in dated)
        ):
            open_fixes.add(key)
    mitigations = [mitigation_attempt_turn(case)] + [
        a.reported_done_in_turn
        for a in case.proposed_actions
        if is_workaround_downgrade(a)
    ]
    working = [r for r in runs if _seen_working(case, r[0], subjects, mitigations)]
    if not working or open_fixes - {key for _, key, _ in working}:
        return
    turn, key, newest = max(working, key=lambda run: run[0])
    newest = registered.get(key, newest)
    case.progress.solution_feasible = SolutionFeasible.NOW
    record_decision(
        metadata,
        NoticeCode.DEFERRAL_REFUSED,
        action_id=newest.action_id,
        description=" ".join((newest.description or "").split())[:200],
        turn=turn,
        accepted=key in registered,
        by_name=registers_by_name(case, newest),
    )


def _maybe_propose_deferred_close(case: "Case", metadata: dict) -> None:
    """Deferred-implementation disposition (redesign §3.1 row 3 / §6 Q2).

    When the cause + fix are known but the fix cannot be applied or verified
    this session (``solution_feasible == DEFERRED`` — e.g. it needs an
    out-of-band change request, a maintenance window, or another team), the
    case should reach a DISPOSITION with the solution documented rather than
    be held open waiting indefinitely (the failure mode observed in validation
    run 2). Which disposition depends on the case; see the pivot below.

    The engine proposes the disposition DETERMINISTICALLY: the LLM does not
    reliably drive to a disposition on its own when implementation is deferred.
    The user still confirms via the standard disposition handshake, and the
    documented root cause + solution are preserved either way
    (``closure_reason=solution_deferred`` on the close branch).

    Which disposition is proposed follows ``assess_closure_readiness``, the same
    resolve-preservation pivot the LLM-proposal path and the confirm-time INV-37
    guard apply. Its trigger is a QUALIFYING COUNTERFACTUAL CONFIRMATION —
    ``_resolution_confirmed``, gone=>gone (the cause-gone and problem-gone
    rows), the same bar
    ``assess_resolution_readiness`` uses for READY — NOT merely "a root cause
    and a solution are on record" (that phrasing survives in
    ``assess_closure_readiness``'s own summary line and is stale there too).
    Deferred implementation is a statement about WHEN the remaining work lands,
    not about whether the cause was found, so it must not cost a confirmed case
    its attribution.

    The proposal's rationale is recorded as its code (``OfferCode.DEFERRED_*``)
    and rendered after the cycle's record, for the response composer to show
    below the LLM's reply — an engine-proposed disposition has to say why it is
    on the table.
    """
    p = case.progress
    if problem_on_hold(case):
        # A revision awaiting re-confirmation or a false alarm: no engine
        # offer may compete with the question the case is waiting on.
        return
    if p.solution_feasible != SolutionFeasible.DEFERRED:
        return
    # Only meaningful once a fix is actually on record.
    if not (p.solution_proposed or case.solutions):
        return
    # INV-32: a deferred disposition needs the licence the fix offer needed
    # (the M5 wrapper, verbatim). Solution records are monotone, so without
    # this gate a case whose cause fell THIS turn (offer just withdrawn
    # license_lost, feedback telling the LLM to re-ground) would be proposed
    # for closure citing the disconfirmed cause in the same breath.
    if not _solution_cause_validated(case):
        return
    # Don't clobber an in-flight handshake: the slot holds one offer, and a
    # remembered resolution request is step 0's to decide (#2408).
    if case.offer_record.open is not None or awaiting_request_recheck(case):
        return
    # Defense in depth, and stricter than the `is_terminal` check it replaces:
    # the proposal target is now STATE-DEPENDENT. "closed" was a legal edge
    # from any state, so hardcoding it made this guard free; "resolved" is NOT
    # a legal edge from INQUIRY (LEGAL_TRANSITIONS — resolution requires
    # investigation work). A proposal that cannot execute leaves its offer
    # open, so every later confirm turn would fail the same way. Only the INVESTIGATING pipeline calls this today; the guard
    # keeps that assumption true if another caller is ever added.
    if case.state != CaseState.INVESTIGATING:
        return

    from faultmaven.core.investigation.terminal_transitions import (
        assess_closure_readiness,
    )

    # Resolve preservation (INV-37), the SAME choice the other two disposition
    # paths already make: the LLM-proposal path pivots CLOSED->RESOLVED on
    # SUGGEST_RESOLVE, and the confirm-time guard pivots a pending CLOSE the
    # same way unless the user declined that resolution (#2360), which also
    # silences this proposer (``open_disposition_offer`` refuses under the decline). This
    # proposer used to offer CLOSED unconditionally, so it was the one path that
    # could offer "close this case without resolution" on a case its OWN
    # eligibility scored resolvable.
    # Deferred implementation says WHEN the fix lands, not that the cause went
    # unfound, so it must not cost an attributable case its resolution.
    #
    # Scope of the evidence, stated precisely: case_fa29e0023b85 ended with
    # disposition_eligibility {resolved: ready, closed: suggests_alternative},
    # but that column is recomputed at every save, so it describes the FINAL
    # turn — after the user reported applying the fix — not the five earlier
    # turns on which this function offered the close pair. The defect this
    # fixes is therefore path INCONSISTENCY (one proposer disagreeing with the
    # other two), not a reconstructed history of that case. What kept those
    # five turns going is the re-proposal loop, which is a separate concern.
    # An offer answered on this turn (a decline, a question, a long
    # non-answer, a contradicting status pick) quiets this proposer for the
    # rest of it, whatever the offer's kind: offering now would put an offer
    # back in front of a user who just acted on one, or substitute a DIFFERENT
    # target (this proposer's SUGGEST_RESOLVE pivot offers RESOLVED) into a
    # channel they were mid-answer on. The writer holds that quiet
    # (``offers.open_offer``, the turn quiet); an offer the user only asked
    # about returns on the next turn.
    closure = assess_closure_readiness(case)
    # A decline POSTPONES the offer until the case changes underneath it
    # (fm#1122: five identical offers against five explicit declines), and the
    # record's rule decides when: ``open_disposition_offer`` refuses while a standing
    # decline binds it, until a solution or confirmation the decline never saw
    # is recorded (ruling 3). Never a decline count: counting declines and
    # giving up would be the engine steering toward abandonment (D4
    # soft-collapse).
    if closure.verdict == closure.SUGGEST_RESOLVE:
        if pending_symptom_check(case) is not None:
            # A check the model asked for after the fix is still unanswered
            # (#1906 D5.2, ruling 4): no offer this turn. Not the CLOSE
            # branch either, whose "can't be finished and verified" close is
            # false on a confirmed case.
            return
        kind = OfferKind.RESOLVE
        # Purpose-written, NOT `closure.message`. That text is a pivot-FROM-a-
        # close ("Closing would close it without marking it resolved; the
        # confirmed fix stays on record"), which is coherent on the LLM path —
        # where a close was actually requested — and incoherent here, where the
        # engine proposed this turn's disposition unprompted. Reusing it would
        # presuppose a close the user never asked for and would never state the
        # deferred-implementation reason: the same prose/affordance incoherence
        # this function is being fixed to stop producing.
        # The record's rows, not a claim stronger than them (#1906 D5.1).
        record_lines = resolution_record_lines(case)
        leg = cause_identification_leg(case)
    else:
        # The close says "the root cause and fix are documented" and records
        # ``solution_deferred``, "cause identified": claims a likelihood does
        # not support, though it licenses the fix (#3668, ``cause_claim``;
        # ``_fix_documented_not_applied`` and ``offers._premise_gone`` read
        # the same).
        if cause_claim(cause_identification_leg(case)) is not CauseClaim.IDENTIFIED:
            return
        kind = OfferKind.CLOSE

    record = open_disposition_offer(case, kind=kind, basis=OfferBasis.DEFERRED)
    if record is None:
        return
    case.offer_record = record
    # Rendered below the model's reply, after the cycle's record (#2636): an
    # engine-proposed disposition has to say why it is on the table.
    if kind == OfferKind.RESOLVE:
        record_decision(
            metadata,
            OfferCode.DEFERRED_RESOLVE,
            proposal_id=record.open.proposal_id,
            record_lines=record_lines,
            verdict=closure.verdict,
            identification_leg=leg,
        )
    else:
        record_decision(
            metadata,
            OfferCode.DEFERRED_CLOSE,
            proposal_id=record.open.proposal_id,
            verdict=closure.verdict,
        )
    logger.info(
        f"Proposed {kind.value.upper()} offer for case {case.case_id} "
        f"(solution_feasible=DEFERRED; closure_verdict={closure.verdict}; "
        f"the documented root cause and solution are preserved either way)"
    )


def _maybe_propose_confirmed_resolution(case: "Case", metadata: dict) -> None:
    """Open the RESOLVED handshake on a case whose cause is CONFIRMED gone
    (INV-43).

    The counterpart of Gate 1's engine-owned presentation, on the other end of
    the lifecycle. Gate 1 stopped depending on prompt compliance in #1607: the
    engine composes the standing problem statement and its confirm/refine pair
    on EVERY Gate-1-pending turn, so the affordance is on screen by
    construction. The RESOLVED handshake had no such backstop. Its three
    openers were the LLM's ``proposed_transition``, the user asking, and
    ``_maybe_propose_deferred_close`` — and that last one fires only on
    ``solution_feasible == DEFERRED``, which is the case where the fix has
    NOT been applied. The ordinary shape — fix applied in session, user
    confirms it worked, the model records the ``causal_absence_evidence`` row
    and omits the transition the COMPLETION prompt tells it to co-emit —
    reached no opener at all. ``assess_resolution_readiness`` read READY,
    ``disposition_eligibility.resolved`` persisted ``ready``, and the turn
    shipped whatever follow-ups the model happened to emit. Left to stall, the
    case then fell through to the mid-investigation correctives and was asked
    to restate the problem it had already confirmed resolved.

    So this proposes; it never executes. INV-03 is untouched — the user
    confirms on a later turn through the same handshake every other
    disposition uses. #722's "a proposal is never confirmed by the message that
    produced it" holds here by ORDERING rather than by a flag: the call site is
    past ``_check_automatic_transitions``, so this turn's confirm check is
    already behind us when the offer is made.

    The trigger is the resolution bar itself, ``assess_resolution_readiness``
    READY — gone=>gone: a QUALIFYING ``causal_absence_evidence`` row and a
    ``symptom_absence_evidence`` row at or after it, with no check the model
    asked for after the fix still unanswered (``pending_symptom_check``,
    #1906 D5.2: the reply would be asking for what the offer claims). Not a
    second, looser reading of "looks finished": a stabilized case carries
    ``symptom_absence`` and is correctly left alone, and the engine's own M6
    failed-fix rows are excluded by ``resolution_confirmation_rows``.

    Re-nag discipline is fm#1122's, and the record's: a declined resolve offer,
    whoever opened it, binds every engine and model resolve offer
    (``offers.binding_decline``), so a user who declines "mark this resolved"
    is not asked again until a solution or confirmation the decline never saw
    is recorded, and on that turn this offers again.
    """
    if problem_on_hold(case):
        return
    # This is what makes it a BACKSTOP: the call site runs it last, after every
    # other opener, so anything they opened is open here and this returns. On
    # a case that is both DEFERRED and confirmed, the deferred proposer's own
    # SUGGEST_RESOLVE pivot has already offered RESOLVED with the more specific
    # out-of-band rationale. (No request check: step 0 ended any request
    # carried into this turn, and one step 2 sets this turn means NEEDS_INFO,
    # which the READY check below excludes.)
    if case.offer_record.open is not None:
        return
    if case.state != CaseState.INVESTIGATING:
        return
    # An offer answered on this turn, whatever became of it (withdrawn on a
    # question, declined, contradicted), quiets this backstop for the rest of
    # it: the channel was the user's this turn, and opening a different
    # target into it is how a "yes" meant for the offer they were reading
    # lands on the one the engine substituted underneath it. The writer holds
    # that quiet (``offers.open_offer``, the turn quiet).

    from faultmaven.core.investigation.terminal_transitions import (
        ResolutionReadiness,
        assess_resolution_readiness,
        pending_check_params,
    )

    if not getattr(case, "progress", None):
        return

    readiness = assess_resolution_readiness(case)
    if readiness.verdict != ResolutionReadiness.READY:
        check = readiness.pending_check
        if check is not None and not metadata.get("resolution_needs_info_first_pass"):
            # Held by a check the model asked for after the fix (#1906 D5.2):
            # the model is told, on every stage (the ``<fix_verification>``
            # block renders only after DIAGNOSIS), unless step 2 already
            # answered its ``resolved`` with the same need.
            record_decision(
                metadata,
                NoticeCode.PENDING_CHECK,
                **pending_check_params(case, check, proposed=False),
            )
            metadata["resolution_pending_check"] = check.need_id
        return

    # The "still open until you confirm" clause is load-bearing, not padding.
    # Composing this prose sets ``gate_prose_appended``, which SUPPRESSES the
    # INV-40 over-claim notice — and the contract for that suppression is that
    # the gate notice "already frames the real (not-yet-terminal) state". This
    # branch fires in the one state where a model is most likely to have
    # narrated "Case resolved." in the same turn: it thinks the fix worked, and
    # omitting the structured field is exactly the failure this backstop
    # catches. Implying the case is still open (an offer phrased as a question)
    # is what its two siblings do, and it is too weak HERE, where the sentence
    # directly above it may be a false completion claim this prose has to
    # contradict rather than merely sit beside.
    # READY is a confirmed ELIMINATION, which is not the same as a confirmed
    # CAUSE: ``assess_resolution_readiness`` deliberately does not require a
    # root-cause record (INV-41 names this the ``none`` leg). Naming the root
    # or "recording the attribution" on such a case names something the case
    # does not hold — and because composing this prose suppresses the INV-40
    # over-claim notice, nothing downstream would correct it. This is the one
    # opener with no model involvement, so the claim would be entirely
    # engine-authored. Either way the offer states only what its rows show
    # (#1906 D5.1).
    leg = cause_identification_leg(case)
    record_lines = resolution_record_lines(case)
    record = open_disposition_offer(
        case, kind=OfferKind.RESOLVE, basis=OfferBasis.BACKSTOP
    )
    if record is None:
        return
    case.offer_record = record
    # Rendered below the model's reply, after the cycle's record (#2636). An
    # engine-proposed disposition has to say why it is on the table — the
    # deferred sibling shipped a bare confirm/decline pair for exactly as long
    # as its prose had no reader (fm#1122).
    record_decision(
        metadata,
        OfferCode.BACKSTOP_RESOLVE,
        proposal_id=record.open.proposal_id,
        record_lines=record_lines,
        reason=readiness.reason,
        identification_leg=leg,
    )
    # The turn's ``transition_compliance`` line reports the verdict only when
    # something proposed; recording it here keeps an engine-opened handshake
    # as self-explaining in the logs as an LLM-opened one.
    metadata["resolution_readiness_verdict"] = readiness.verdict
    metadata["resolution_readiness_missing"] = readiness.missing
    engine_proposed_resolution_total.inc()
    logger.info(
        f"Proposed RESOLVED transition for case {case.case_id} "
        f"(engine backstop: resolution readiness is READY and no other "
        f"opener proposed it this turn; pending user confirmation)"
    )


def _maybe_propose_false_alarm_close(case: "Case", metadata: dict) -> None:
    """Offer to close a case whose evidence showed the reported symptom was
    never present — the one close the engine offers on a finding.

    Offered once, on the turn the finding is made. A decline of it, or of a
    close the model or the user opened on the finding, has the finding as its
    premise (#1889): the case then holds until new evidence names a different
    problem or the user disputes the finding, the model's re-proposals are
    refused with the close card appended, and the close stays on the status
    menu. Its basis (``false_alarm``) marks it as the engine's, which INV-45's
    revision gate reads. RESOLVED is never offered — there was nothing to fix.
    """
    if not metadata.get("problem_invalidated_this_turn"):
        return
    if (
        case.is_terminal
        or case.offer_record.open is not None
        or awaiting_request_recheck(case)
    ):
        return
    invalidation = case.problem_verification.invalidation
    record = open_disposition_offer(
        case, kind=OfferKind.CLOSE, basis=OfferBasis.FALSE_ALARM
    )
    if record is None:
        return
    case.offer_record = record
    record_decision(
        metadata,
        OfferCode.FALSE_ALARM_CLOSE,
        proposal_id=record.open.proposal_id,
        rationale=invalidation.rationale,
        problem_status=case.progress.problem_status,
    )
    logger.info(
        "Proposed CLOSED (false alarm) for case %s at turn %s",
        case.case_id,
        case.current_turn,
    )


def _supersede_needs_on_terminal_hypothesis(
    case: "Case", terminal_hyp_id: str, current_turn: int
) -> int:
    """Deterministic engine rule: when a hypothesis reaches a TERMINAL state
    (``REFUTED`` or ``RETIRED``), remove its ID from every need's
    ``motivating_hypothesis_ids``. If the list becomes empty AND the need is
    causal-purpose AND not FULFILLED, mark the need SUPERSEDED.

    Returns the count of needs whose state was flipped to SUPERSEDED.

    Per evidence-needs-design.md §7.4:

    - Needs motivated by multiple hypotheses survive a partial sweep;
      supersession fires only when all motivators are gone.
    - ``symptom_verification`` needs have empty motivating lists by
      design (motivated by the problem statement) — they are exempt
      from this rule.
    - FULFILLED needs are never auto-superseded — they remain as the
      audit trail of what was collected.

    **Both** terminal states are swept, not retirement alone: ``REFUTED`` and
    ``RETIRED`` are equally immutable (``_apply_hypothesis_updates`` refuses to
    revive either) and equally out of the differential
    (``verification_status._residual_candidates``), so a discriminator motivated
    solely by a refuted cause discriminates nothing. Sweeping only retirement
    left those needs PENDING for the life of the case — the staleness leak this
    rule exists to prevent, since nothing else GCs an LLM-authored causal need.

    Wired as an end-of-turn sweep in ``_process_turn_impl`` over **every**
    terminal hypothesis, not a newly-terminal diff. This function is idempotent
    — the first pass removes ``terminal_hyp_id`` from every motivating list, so
    later passes hit the ``continue`` below and change nothing — so re-sweeping
    costs nothing in the steady state and needs no pre-turn snapshot. It also
    self-heals a need that is already carrying a terminal id (one that went
    terminal before this rule existed, or one sitting in the list beside a
    still-active motivator), which a diff could never reach.

    A single integration point covers every terminal write site
    (``hypothesis_manager.py`` low-confidence + anchoring-prevention +
    ``refute_hypothesis``, ``progress_monitor.py`` INCONCLUSIVE → RETIRED, and
    LLM-emitted refutation/retirement here) without threading ``case`` through
    those APIs.

    Persistence rides on the next ``repo.save(case)`` (no scoped repo
    method — needs live on the Case aggregate per Phase 1 §1.5).
    """
    superseded_count = 0
    for need in case.evidence_needs:
        if terminal_hyp_id not in need.motivating_hypothesis_ids:
            continue
        new_motivators = [
            hyp_id
            for hyp_id in need.motivating_hypothesis_ids
            if hyp_id != terminal_hyp_id
        ]
        prior_status = need.state
        if (
            not new_motivators
            and need.purpose == NeedPurpose.CAUSAL_VERIFICATION
            and need.state != NeedState.FULFILLED
        ):
            # Pydantic-frozen behavior: EvidenceNeed isn't frozen, so
            # in-place mutation is allowed and re-validated at save time.
            # The Case domain model's save path runs full validation.
            new_status = NeedState.SUPERSEDED
            new_reason = "all motivating hypotheses are terminal"
            superseded_count += 1
        else:
            new_status = need.state
            new_reason = need.superseded_reason

        # Apply the update. Use object.__setattr__-free path since
        # EvidenceNeed isn't frozen — direct attribute assignment is
        # allowed and re-runs field validators (not the model validator
        # though; the cross-field invariants are checked at save time
        # via Case.model_validate in the repository).
        need.motivating_hypothesis_ids = new_motivators
        need.state = new_status
        need.superseded_reason = new_reason
        need.revoke_obtainability_if_terminal()
        need.updated_at = datetime.now(UTC)

        if new_status == NeedState.SUPERSEDED and prior_status != NeedState.SUPERSEDED:
            try:
                from faultmaven.core.investigation.lifecycle_metrics import (
                    evidence_need_status_changed_total,
                )

                evidence_need_status_changed_total.labels(
                    from_state=prior_status.value, to_state=new_status.value
                ).inc()
            except Exception:
                # Metrics are best-effort; never block lifecycle on them.
                pass

    if superseded_count:
        logger.info(
            f"Superseded {superseded_count} causal-verification need(s) on "
            f"case {case.case_id} after hypothesis {terminal_hyp_id} became "
            f"terminal."
        )
    return superseded_count


def _sweep_needs_for_terminal_hypotheses(case: "Case") -> int:
    """Run the §7.4 supersession rule against every terminal hypothesis.

    The end-of-turn integration point, extracted so tests pin the sweep the
    engine actually runs rather than a replica of it.

    Sweeping the whole terminal set — rather than only the hypotheses that
    turned terminal this turn — is what lets a need already carrying a terminal
    motivator heal itself, and ``_supersede_needs_on_terminal_hypothesis`` is
    idempotent, so repeating the sweep every turn costs nothing once the
    motivating lists are clean.

    Returns the number of needs flipped to SUPERSEDED — 0 in the steady state.
    """
    return sum(
        _supersede_needs_on_terminal_hypothesis(case, h_id, case.current_turn)
        for h_id, h in case.hypotheses.items()
        if h.state in TERMINAL_HYPOTHESIS_STATES
    )
