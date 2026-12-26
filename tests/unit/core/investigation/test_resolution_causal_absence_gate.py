"""RESOLVED requires gone ⇒ gone confirmed, not just a solution row.

A case where service was only STABILIZED (failover / workaround / traffic-shift
— which produce symptom_absence while the cause persists), or where the
permanent fix is deferred, must CLOSE with the findings documented, not RESOLVE.
The discriminator is the pair: a ``causal_absence_evidence`` row (the cause is
confirmed eliminated) AND a ``symptom_absence_evidence`` row at or after it (the
reported problem went with it, #1906). See investigation-flow-redesign.md §11 /
intent-resolution.md §8.

Motivated by the pg-primary-hw-failover scenario: failover restored writes
(symptom_absence) but the NVMe was still dead (no causal_absence) — yet the case
RESOLVED under the old ``has_solution``-on-any-row gate.
"""

from types import SimpleNamespace

from faultmaven.core.investigation.cause_assurance import ENGINE_EVIDENCE_AUTHOR
from faultmaven.core.investigation.terminal_transitions import (
    ClosureReadiness,
    ResolutionReadiness,
    assess_closure_readiness,
    assess_resolution_readiness,
)
from faultmaven.modules.case.contracts import (
    EvidenceCategory,
    EvidenceStance,
    ProblemStatus,
    SolutionType,
)
from tests.unit.core.investigation.bound_rows import (
    SUPPORT_ID,
    VERIFYING_ID,
    bound_row,
    ensure_subjects,
)

#: Both legs of a resolution confirmation: the cause gone, the problem gone.
CONFIRMED = (
    EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE,
    EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE,
)


def _case(*, cats=(), solutions=1, cause=True):
    """A stand-in case; its absence rows are bound to the subject they
    re-check (#1906 D1), so each one means a confirmation."""
    case = SimpleNamespace(
        problem_verification=SimpleNamespace(symptom_statement="writes failing"),
        root_cause_conclusion=(
            SimpleNamespace(root_cause="NVMe hardware failure") if cause else None
        ),
        working_conclusion=None,
        solutions=[
            SimpleNamespace(
                title="failover",
                solution_type=SolutionType.WORKAROUND,
                immediate_action=None,
            )
            for _ in range(solutions)
        ],
        evidence=[],
        hypotheses={},
        progress=SimpleNamespace(
            completed_milestones=[], problem_status=ProblemStatus.VERIFIED
        ),
    )
    for c in cats:
        if c in CONFIRMED:
            bound_row(case, c, turn=6)
        else:
            case.evidence.append(SimpleNamespace(category=c))
    return case


class TestResolutionGate:
    def test_ready_only_when_both_absence_legs(self):
        r = assess_resolution_readiness(_case(cats=[*CONFIRMED]))
        assert r.verdict == ResolutionReadiness.READY

    def test_stabilized_symptom_absence_only_is_not_ready(self):
        # The pg-failover shape: symptom restored, cause persists.
        r = assess_resolution_readiness(
            _case(
                cats=[
                    EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE,
                    EvidenceCategory.CAUSAL_EVIDENCE,
                ]
            )
        )
        assert r.verdict == ResolutionReadiness.NEEDS_INFO
        # asks the user to fill the documentation gap (confirmation it's
        # resolved) and offers Close as the fallback for a stabilized case
        assert "confirmation the problem is now resolved" in r.missing
        assert "close" in r.message.lower()

    def test_solution_row_without_absence_is_not_ready(self):
        # A solution on record but no causal_absence must NOT resolve (the old
        # has_solution gate would have said READY here).
        r = assess_resolution_readiness(
            _case(cats=[EvidenceCategory.CAUSAL_EVIDENCE], solutions=1)
        )
        assert r.verdict == ResolutionReadiness.NEEDS_INFO

    def test_thin_case_suggests_close(self):
        r = assess_resolution_readiness(_case(cats=[], solutions=0, cause=False))
        assert r.verdict == ResolutionReadiness.SUGGEST_CLOSE

    def test_substance_without_solution_still_asks(self):
        # Cause + evidence but no solution and no causal_absence -> ask (not close).
        r = assess_resolution_readiness(
            _case(cats=[EvidenceCategory.CAUSAL_EVIDENCE], solutions=0, cause=True)
        )
        assert r.verdict == ResolutionReadiness.NEEDS_INFO


class TestClosureSuggestResolveSymmetry:
    def test_suggest_resolve_only_with_both_absence_legs(self):
        # close request on a case with cause + solution + both absence legs -> pivot
        r = assess_closure_readiness(
            _case(cats=[*CONFIRMED, EvidenceCategory.CAUSAL_EVIDENCE])
        )
        assert r.verdict == ClosureReadiness.SUGGEST_RESOLVE

    def test_stabilized_case_does_not_pivot_to_resolve(self):
        # cause + solution but only symptom_absence -> closing is correct, no pivot
        r = assess_closure_readiness(
            _case(
                cats=[
                    EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE,
                    EvidenceCategory.CAUSAL_EVIDENCE,
                ]
            )
        )
        assert r.verdict != ClosureReadiness.SUGGEST_RESOLVE


class TestCauseStateAuthoritative:
    """The gate must read the authoritative engine-derived ``cause_state``
    (CauseState.IDENTIFIED), not only the ``root_cause_conclusion`` /
    ``working_conclusion`` proxies. The LLM may leave the documented conclusion
    empty even when the cause IS identified — the k8s-pvc gate failure: with
    cause_state=IDENTIFIED + causal_absence + a solution, the empty
    root_cause_conclusion made the gate read 'no root cause' and stall.
    """

    @staticmethod
    def _identified_case(cats):
        from faultmaven.modules.case.contracts import CauseState

        case = SimpleNamespace(
            problem_verification=SimpleNamespace(symptom_statement="pvc pending"),
            root_cause_conclusion=None,  # LLM left the documented conclusion empty
            working_conclusion=SimpleNamespace(statement="x", likelihood=0.167),
            solutions=[SimpleNamespace(title="fix storageclass")],
            evidence=[],
            hypotheses={},
            progress=SimpleNamespace(
                completed_milestones=[],
                cause_state=CauseState.IDENTIFIED,
                problem_status=ProblemStatus.VERIFIED,
            ),
        )
        for c in cats:
            if c in CONFIRMED:
                bound_row(case, c, turn=6)
            else:
                case.evidence.append(SimpleNamespace(category=c))
        return case

    def test_identified_with_both_absence_legs_is_ready(self):
        # k8s-pvc shape: cause known via cause_state, both absence rows
        # recorded, solution on record, but root_cause_conclusion empty -> READY.
        r = assess_resolution_readiness(self._identified_case([*CONFIRMED]))
        assert r.verdict == ResolutionReadiness.READY

    def test_identified_without_absence_asks_only_confirmation(self):
        # cause known + solution but no causal_absence -> NEEDS_INFO, and the
        # ONLY missing essential is the confirmation (root cause is NOT missing).
        r = assess_resolution_readiness(
            self._identified_case([EvidenceCategory.CAUSAL_EVIDENCE])
        )
        assert r.verdict == ResolutionReadiness.NEEDS_INFO
        assert "root cause" not in r.missing
        assert "confirmation the problem is now resolved" in r.missing

    def test_closure_suggest_resolve_uses_cause_state(self):
        # close request on a resolution-grade case (cause_state IDENTIFIED +
        # solution + both absence legs) pivots to resolve even with empty
        # root_cause_conclusion.
        r = assess_closure_readiness(self._identified_case([*CONFIRMED]))
        assert r.verdict == ClosureReadiness.SUGGEST_RESOLVE


class TestProposedTransitionCaseNormalization:
    """LLMs emit inconsistent case ('RESOLVED' vs 'resolved'); the engine's
    edge check compares against lowercase CaseState values, so to_state must be
    normalized at parse time or a valid resolve proposal is spuriously rejected.
    """

    def test_uppercase_to_state_normalized(self):
        from faultmaven.core.investigation.schemas import ProposedTransition

        assert ProposedTransition(to_state="RESOLVED").to_state == "resolved"
        assert ProposedTransition(to_state=" Closed ").to_state == "closed"


class TestTheAbsencePairIsSufficient:
    """The two absence rows alone are the resolution bar. Requiring a separate
    SolutionToAdd record on top blocked the out-of-band path: the user reports a
    verbal fix -> agent records the absence rows (file-backed) but no
    solution record -> gate said missing=['solution'] -> stuck-loop -> wrongly
    CLOSED (case_e5f5849b9e4d, the rate-limit out-of-band scenario).
    """

    def test_both_absence_rows_without_any_solution_record_are_ready(self):
        # Out-of-band: both absence rows recorded, cause known, NO solution row.
        r = assess_resolution_readiness(_case(cats=[*CONFIRMED], solutions=0))
        assert r.verdict == ResolutionReadiness.READY

    def test_no_absence_still_asks_for_essentials(self):
        # Without causal_absence the documentation-gap-fill ask still fires.
        r = assess_resolution_readiness(
            _case(cats=[EvidenceCategory.CAUSAL_EVIDENCE], solutions=0)
        )
        assert r.verdict == ResolutionReadiness.NEEDS_INFO
        assert "confirmation the problem is now resolved" in r.missing


class TestClosurePivotMatchesResolutionBar:
    """SUGGEST_RESOLVE (close-request pivot) must use the SAME bar as
    assess_resolution_readiness READY: the two absence rows. Otherwise a close
    request on an out-of-band case (both rows, no solution record) wrongly
    closes while a resolve request on the same case resolves — the asymmetry the
    'resolved is a safe special case of closed' rule forbids.
    """

    def test_close_pivots_to_resolve_with_both_absence_rows_no_solution(self):
        r = assess_closure_readiness(_case(cats=[*CONFIRMED], solutions=0))
        assert r.verdict == ClosureReadiness.SUGGEST_RESOLVE

    def test_close_does_not_pivot_without_causal_absence(self):
        # stabilized (symptom_absence, no causal_absence) -> close is correct
        r = assess_closure_readiness(
            _case(cats=[EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE], solutions=1)
        )
        assert r.verdict != ClosureReadiness.SUGGEST_RESOLVE


class TestConfirmationRowQualification:
    """INV-30 gate side (#656): the READY bar and the close→resolve pivot
    count only QUALIFYING absence rows (``resolution_confirmation_rows``) —
    non-engine-authored and newer than the latest failed-fix disconfirmation.
    Regression: before the shared predicate, the ENGINE's own M6 failed-fix
    DISCONFIRMATION row satisfied "confirmation the problem is now resolved",
    so a case whose fix had just FAILED read resolution-READY.
    """

    @staticmethod
    def _absence(
        *,
        collected_by="llm",
        turn=6,
        evidence_id="ev_a",
        category=EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE,
    ):
        # Bound (#1906 D1): it names the row it re-checks, which
        # ``_case_with`` puts on the case (``ensure_subjects``).
        return SimpleNamespace(
            category=category,
            collected_by=collected_by,
            collected_at_turn=turn,
            evidence_id=evidence_id,
            rechecks_evidence_id=(
                SUPPORT_ID
                if category == EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE
                else VERIFYING_ID
            ),
        )

    @staticmethod
    def _symptom_absence(*, turn=6, evidence_id="ev_s", collected_by="llm"):
        return TestConfirmationRowQualification._absence(
            collected_by=collected_by,
            turn=turn,
            evidence_id=evidence_id,
            category=EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE,
        )

    def test_engine_m6_disconfirmation_row_is_not_ready(self):
        # Even with the problem leg on record: the engine's row is no cause leg.
        case = _case(cats=[])
        case.evidence = [
            self._absence(collected_by="engine"),
            self._symptom_absence(),
        ]
        ensure_subjects(case)
        r = assess_resolution_readiness(case)
        assert r.verdict == ResolutionReadiness.NEEDS_INFO
        assert "confirmation the problem is now resolved" in r.missing

    def test_engine_m6_disconfirmation_row_does_not_pivot_close(self):
        case = _case(cats=[])
        case.evidence = [
            self._absence(collected_by="engine"),
            self._symptom_absence(),
        ]
        ensure_subjects(case)
        r = assess_closure_readiness(case)
        assert r.verdict != ClosureReadiness.SUGGEST_RESOLVE

    @staticmethod
    def _with_failed_fix_window(premature_turn, fresh_turn=None):
        """A premature confirmation (both legs), an ENGINE-known failed-fix
        disconfirmation (M6 row at turn 5, REFUTES-linked as minted), and
        optionally a fresh post-failure confirmation (both legs)."""
        case = _case(cats=[])
        disconfirm = SimpleNamespace(
            category=EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE,
            collected_by="engine",
            collected_at_turn=5,
            evidence_id="ev_failed",
        )
        rows = [
            TestConfirmationRowQualification._absence(
                turn=premature_turn, evidence_id="ev_premature"
            ),
            TestConfirmationRowQualification._symptom_absence(
                turn=premature_turn, evidence_id="ev_premature_s"
            ),
            disconfirm,
        ]
        if fresh_turn is not None:
            rows.append(
                TestConfirmationRowQualification._absence(
                    turn=fresh_turn, evidence_id="ev_fresh"
                )
            )
            rows.append(
                TestConfirmationRowQualification._symptom_absence(
                    turn=fresh_turn, evidence_id="ev_fresh_s"
                )
            )
        case.evidence = rows
        ensure_subjects(case)
        case.causal_nodes["cn_1"] = SimpleNamespace(
            evidence_links=[
                SimpleNamespace(stance=EvidenceStance.REFUTES, evidence_id="ev_failed")
            ]
        )
        return case

    def test_premature_row_from_failed_fix_window_is_not_ready(self):
        case = self._with_failed_fix_window(premature_turn=4)
        r = assess_resolution_readiness(case)
        assert r.verdict == ResolutionReadiness.NEEDS_INFO

    def test_fresh_confirmation_after_failed_fix_is_ready(self):
        case = self._with_failed_fix_window(premature_turn=4, fresh_turn=6)
        r = assess_resolution_readiness(case)
        assert r.verdict == ResolutionReadiness.READY

    def test_same_turn_confirmation_as_the_failure_is_ready(self):
        # The mixed "first fix failed, second fix worked" single turn: the
        # confirmation lands at the SAME turn as the M6 row and must qualify.
        case = self._with_failed_fix_window(premature_turn=4, fresh_turn=5)
        r = assess_resolution_readiness(case)
        assert r.verdict == ResolutionReadiness.READY


class TestTheProblemLegIsRequired:
    """#1906: the cause shown removed is half of gone ⇒ gone. A service shown
    running again with the corrected ExecStart, the scrape target the user
    reported down not yet checked, read resolution-READY and the engine told
    the user "the problem went with it". RESOLVED needs the reported problem
    observed gone at or after the cause was observed removed."""

    _row = staticmethod(TestConfirmationRowQualification._absence)
    _symptom = staticmethod(TestConfirmationRowQualification._symptom_absence)

    def _case_with(self, *rows):
        case = _case(cats=[])
        case.evidence = list(rows)
        ensure_subjects(case)
        return case

    def test_the_cause_leg_alone_is_not_ready(self):
        r = assess_resolution_readiness(self._case_with(self._row(turn=5)))
        assert r.verdict == ResolutionReadiness.NEEDS_INFO
        assert "confirmation the problem is now resolved" in r.missing

    def test_the_cause_leg_alone_asks_for_the_original_problem(self):
        r = assess_resolution_readiness(self._case_with(self._row(turn=5)))
        assert "Confirmation the original problem is gone" in r.message
        # Not the generic ask that would have the user re-confirm the fix.
        assert "Confirmation it's resolved" not in r.message

    def test_without_a_cause_leg_the_generic_ask_stands(self):
        r = assess_resolution_readiness(
            _case(cats=[EvidenceCategory.CAUSAL_EVIDENCE], solutions=1)
        )
        assert "Confirmation it's resolved" in r.message
        assert "Confirmation the original problem is gone" not in r.message

    def test_the_cause_leg_alone_does_not_pivot_close(self):
        r = assess_closure_readiness(self._case_with(self._row(turn=5)))
        assert r.verdict != ClosureReadiness.SUGGEST_RESOLVE

    def test_a_symptom_row_before_the_cause_was_removed_does_not_count(self):
        # A mitigation's relief at turn 3, the cause removed at turn 5: nothing
        # shows the problem gone once the cause is gone.
        r = assess_resolution_readiness(
            self._case_with(self._symptom(turn=3), self._row(turn=5))
        )
        assert r.verdict == ResolutionReadiness.NEEDS_INFO

    def test_a_symptom_row_at_the_same_turn_counts(self):
        # "Fixed the path, and the target is UP": one turn, both observations.
        r = assess_resolution_readiness(
            self._case_with(self._row(turn=5), self._symptom(turn=5))
        )
        assert r.verdict == ResolutionReadiness.READY

    def test_a_symptom_row_after_the_cause_was_removed_counts(self):
        r = assess_resolution_readiness(
            self._case_with(self._row(turn=5), self._symptom(turn=6))
        )
        assert r.verdict == ResolutionReadiness.READY

    def test_the_earliest_cause_row_anchors_the_problem_leg(self):
        # The cause re-checked at 5 and again at 7; the target checked at 6.
        r = assess_resolution_readiness(
            self._case_with(
                self._row(turn=5, evidence_id="ev_a5"),
                self._symptom(turn=6),
                self._row(turn=7, evidence_id="ev_a7"),
            )
        )
        assert r.verdict == ResolutionReadiness.READY

    def test_an_engine_authored_symptom_row_does_not_count(self):
        r = assess_resolution_readiness(
            self._case_with(
                self._row(turn=5),
                self._symptom(turn=5, collected_by=ENGINE_EVIDENCE_AUTHOR),
            )
        )
        assert r.verdict == ResolutionReadiness.NEEDS_INFO

    def test_the_problem_leg_alone_is_not_ready(self):
        r = assess_resolution_readiness(self._case_with(self._symptom(turn=5)))
        assert r.verdict == ResolutionReadiness.NEEDS_INFO


class TestTheProblemLegIsAnchoredOnTheFix:
    """The problem leg counts from the fix, not from the cause re-check: the
    recorded execution of the latest fix, or the earliest cause row when the
    fix was made out of band. A user may check the symptom before the cause,
    and both are after the fix (PR #1928 review)."""

    _row = staticmethod(TestConfirmationRowQualification._absence)
    _symptom = staticmethod(TestConfirmationRowQualification._symptom_absence)

    @staticmethod
    def _executed(turn, action_type="solution"):
        return SimpleNamespace(
            state="accepted",
            action_type=SimpleNamespace(value=action_type),
            accepted_in_turn=turn,
        )

    def _case_with(self, *rows, actions=()):
        case = _case(cats=[])
        case.evidence = list(rows)
        case.proposed_actions = list(actions)
        ensure_subjects(case)
        return case

    def test_the_symptom_checked_before_the_cause_counts_after_a_recorded_fix(self):
        # Fix run at 4, "the target is UP" at 5, "the config reads 100" at 6.
        r = assess_resolution_readiness(
            self._case_with(
                self._symptom(turn=5),
                self._row(turn=6),
                actions=[self._executed(4)],
            )
        )
        assert r.verdict == ResolutionReadiness.READY

    def test_without_a_fix_record_the_cause_row_anchors(self):
        # An out-of-band fix leaves no execution record: the same order then
        # has nothing placing the symptom check after the fix.
        r = assess_resolution_readiness(
            self._case_with(self._symptom(turn=5), self._row(turn=6))
        )
        assert r.verdict == ResolutionReadiness.NEEDS_INFO

    def test_a_symptom_row_before_the_recorded_fix_does_not_count(self):
        # A mitigation's relief at 3, the fix run at 4, the cause gone at 5.
        r = assess_resolution_readiness(
            self._case_with(
                self._symptom(turn=3),
                self._row(turn=5),
                actions=[self._executed(4)],
            )
        )
        assert r.verdict == ResolutionReadiness.NEEDS_INFO

    def test_a_mitigation_is_not_the_fix(self):
        # An executed MITIGATION at 2 does not move the anchor before its relief.
        r = assess_resolution_readiness(
            self._case_with(
                self._symptom(turn=3),
                self._row(turn=5),
                actions=[self._executed(2, action_type="mitigation")],
            )
        )
        assert r.verdict == ResolutionReadiness.NEEDS_INFO

    def test_a_fix_recorded_after_the_cause_row_does_not_move_the_anchor_later(self):
        # The cause re-checked at 5, the execution stamped at 7, the target at 6.
        r = assess_resolution_readiness(
            self._case_with(
                self._row(turn=5),
                self._symptom(turn=6),
                actions=[self._executed(7)],
            )
        )
        assert r.verdict == ResolutionReadiness.READY

    def test_a_symptom_row_inside_a_failed_fix_window_does_not_count(self):
        # Fix A run at 3 and disconfirmed by M6 at 5 (engine row); fix B made
        # out of band, its cause re-checked at 6. The "looks stable" row at 4
        # is from fix A's window: the anchor never falls before the failure.
        case = self._case_with(
            self._symptom(turn=4, evidence_id="ev_stable_4"),
            SimpleNamespace(
                category=EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE,
                collected_by="engine",
                collected_at_turn=5,
                evidence_id="ev_failed",
            ),
            self._row(turn=6, evidence_id="ev_fix_b"),
            actions=[self._executed(3)],
        )
        r = assess_resolution_readiness(case)
        assert r.verdict == ResolutionReadiness.NEEDS_INFO
