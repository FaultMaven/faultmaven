"""M5 is judged on the cause the turn ends with, in both directions (#3039 R1).

A fix a response proposes is a SOLUTION exactly when the licence holds on the
turn's final state, and a downgrade reason is true of that state. Every
licence read of a live ``solution_accepted`` decision is made on that state;
accepting a pending SOLUTION reads no licence, on any turn.

Each row runs through the real apply path (``_apply_investigation_updates``,
chain emission not stubbed); the whole-turn rows also run the turn's final
recompute. A parity row asserts the same end record as a control whose cause
was identified one turn earlier. No model call.
"""

from __future__ import annotations

import asyncio

import pytest

from faultmaven.core.investigation.milestone_engine import stage_gates
from faultmaven.core.investigation.milestone_engine.cause_state import (
    _recompute_cause_state_from_chain,
)
from faultmaven.core.investigation.milestone_engine.response_application import (
    ASSESSMENT_RECOMPUTED_KEY,
    NO_CAUSE_DOWNGRADE_REASON,
    WHY_OPEN_DOWNGRADE_REASON,
)
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    M5_DOWNGRADED_KEY,
    NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
    _solution_cause_validated,
)
from faultmaven.core.investigation.milestone_engine.turn_application import (
    _final_recompute,
)
from faultmaven.core.investigation.schemas import (
    CausalNodeToAdd,
    EvidenceStance,
    HypothesisUpdate,
    MilestoneUpdates,
    NodeEvidenceLinkToAdd,
    SolutionToAdd,
)
from faultmaven.modules.case.contracts import (
    CausalNode,
    CauseState,
    EvidenceCategory,
    Hypothesis,
    HypothesisCategory,
    HypothesisGenerationMode,
    HypothesisState,
    InvestigationActionType,
    NodeState,
    NodeType,
    ProblemStatus,
    ProposedAction,
    SolutionType,
    ValidationMethod,
)
from tests.unit.core.investigation import (
    test_cause_work_requires_verified_problem as cw,
)
from tests.unit.core.investigation import test_solution_attempts_2105 as attempts
from tests.unit.core.investigation.narrated import narrated
from tests.unit.core.investigation.test_m5_recovery_1679 import (
    _case,
    _fix,
    _meta,
    _Updates,
)
from tests.unit.core.investigation.test_terminal_root_identification_2036 import (
    _basis_row,
    _chain_case,
    _engine,
    _open_chain_case,
)

pytestmark = pytest.mark.unit

_SOL = InvestigationActionType.SOLUTION
_DIAG = InvestigationActionType.DIAGNOSTIC
_LICENCE_LINE = "targets a root cause that is no longer established"


# --- fixtures --------------------------------------------------------------


def _held():
    """A root validated on two supports, its why open: last turn's recompute
    stored the hold, so M5 at the mint reads no licence."""
    case, root, hyp = _open_chain_case()
    _recompute_cause_state_from_chain(case)
    assert case.progress.cause_identification_held_open is True, "premise"
    assert not _solution_cause_validated(case), "premise"
    return case, root, hyp


def _identified():
    """The same case with the root marked terminal: identified."""
    case, root, hyp = _chain_case()
    _recompute_cause_state_from_chain(case)
    assert case.progress.cause_state == CauseState.IDENTIFIED, "premise"
    return case, root, hyp


def _terminal(case, hyp):
    """The verdict that identifies the cause this turn, citing a causal row."""
    basis = _basis_row(case, case.current_turn, "terminal")
    return [
        HypothesisUpdate(
            hypothesis_id=hyp.hypothesis_id,
            root_is_terminal=True,
            terminal_basis_evidence_ids=[basis],
        )
    ]


def _reopened(case, hyp):
    """A verdict that something produces the root again: the hold returns."""
    basis = _basis_row(case, case.current_turn, "reopen")
    return [
        HypothesisUpdate(
            hypothesis_id=hyp.hypothesis_id,
            root_is_terminal=False,
            terminal_basis_evidence_ids=[basis],
        )
    ]


def _apply(case, eng=None, **fields) -> dict:
    metadata = _meta()
    asyncio.run(
        (eng or _engine()).responses._apply_investigation_updates(
            case, _Updates(**fields), metadata
        )
    )
    return metadata


def _whole_turn(case, **fields) -> dict:
    """The apply, then the turn's final recompute (``_final_recompute``)."""
    eng = _engine()
    metadata = _apply(case, eng, **fields)
    asyncio.run(_final_recompute(eng.responses, case, metadata))
    return metadata


def _next_turn(case) -> None:
    case.current_turn += 1


def _accept(ref=None, **kw) -> MilestoneUpdates:
    return MilestoneUpdates(solution_accepted=True, accepted_action_ref=ref, **kw)


def _solution(case, description, **kw) -> ProposedAction:
    action = ProposedAction(
        case_id=case.case_id,
        action_type=_SOL,
        description=description,
        proposed_in_turn=case.current_turn - 1,
        **kw,
    )
    case.proposed_actions.append(action)
    return action


def _record(case, metadata) -> dict:
    """The end record a parity row compares, with turns relative to this
    turn and ids replaced by their position."""
    turn = case.current_turn
    ids = {a.action_id: f"a{i}" for i, a in enumerate(case.proposed_actions)}

    def rel(value):
        return None if value is None else value - turn

    notices = "\n".join(narrated(case, metadata))
    return {
        "actions": [
            (
                a.description,
                a.action_type,
                a.state,
                a.superseded_reason,
                rel(a.accepted_in_turn),
                rel(getattr(a, "registered_in_turn", None)),
                rel(a.reported_done_in_turn),
                a.fix_kind,
                a.target_ids,
                a.target_named,
                a.licence_ids,
                a.downgrade_reason,
            )
            for a in case.proposed_actions
        ],
        "attempts": [ids.get(x.action_id) for x in case.action_attempts],
        "milestones": sorted(
            m for m in metadata["milestones_completed"] if m != "root_cause_identified"
        ),
        "solution_accepted": case.progress.solution_accepted,
        "solution_proposed": case.progress.solution_proposed,
        "not_registered": "not registered" in notices,
        "downgraded_fix_clause": "is a downgraded fix" in notices,
    }


# --- B t4 replayed (the reproduction) and the single-turn row -------------


def test_b_t4_replayed():
    """``case_4c77413f93b3`` turn 4: the turn starts validated and held open;
    one response marks the root terminal citing a causal row and proposes the
    fix."""
    case, root, hyp = _held()
    metadata = _apply(
        case, hypotheses_to_update=_terminal(case, hyp), solutions_to_add=_fix()
    )
    notices = "\n".join(narrated(case, metadata))
    (action,) = case.proposed_actions
    assert "root_cause_identified" in metadata["milestones_completed"]
    assert case.progress.cause_state == CauseState.IDENTIFIED
    assert (action.action_type, action.state, action.downgrade_reason) == (
        _SOL,
        "pending",
        None,
    )
    assert action.licence_ids == [root.node_id]
    assert "owngrad" not in notices


def test_one_response_verifies_hypothesizes_identifies_and_proposes_the_fix():
    """The 2026-10-06 ruling's single-turn row."""
    eng, case = cw._engine(), cw._case(ProblemStatus.UNVERIFIED)
    asyncio.run(
        cw._apply(
            eng,
            case,
            cw._DSU(
                milestones=MilestoneUpdates(symptom_verified=True),
                evidence_to_add=[
                    cw._row(EvidenceCategory.SYMPTOM_EVIDENCE, "s1"),
                    cw._row(EvidenceCategory.CAUSAL_EVIDENCE, "a1"),
                    cw._row(EvidenceCategory.CAUSAL_EVIDENCE, "a2"),
                ],
                hypotheses_to_add=[
                    cw._hypothesis(
                        root_node_ref="new_index_0",
                        terminal_basis_evidence_ids=["new_index_2"],
                    )
                ],
                causal_nodes_to_add=[
                    CausalNodeToAdd(statement=cw._CAUSE, node_type="root", produces="D")
                ],
                node_evidence_links=[
                    NodeEvidenceLinkToAdd(
                        node_ref="new_index_0",
                        evidence_id_ref=f"new_index_{i}",
                        stance=EvidenceStance.SUPPORTS,
                        reasoning="the cache grows with every order",
                    )
                    for i in (1, 2)
                ],
                solutions_to_add=[
                    SolutionToAdd(
                        description="bound orderSummaryCache to 10k entries",
                        solution_type=SolutionType.CONFIG_CHANGE,
                        estimated_impact="memory flat",
                        risks="low",
                    )
                ],
            ),
            cw._Response("500s on POST /checkout in the gateway log"),
        )
    )
    assert case.progress.cause_state == CauseState.IDENTIFIED
    (action,) = case.proposed_actions
    assert (action.action_type, action.state, action.downgrade_reason) == (
        _SOL,
        "pending",
        None,
    )


# --- the downgrade on the final state ------------------------------------


def test_why_still_open_at_turn_end_downgrades_with_the_why_reason():
    case, _root, _hyp = _held()
    _apply(case, solutions_to_add=_fix())
    (action,) = case.proposed_actions
    assert (action.action_type, action.downgrade_reason) == (
        _DIAG,
        WHY_OPEN_DOWNGRADE_REASON,
    )


def test_no_cause_at_turn_end_downgrades_with_the_no_cause_reason():
    case = _case(leading_likelihood=0.3, stale_wc=0.3)
    case.progress.cause_identification_held_open = True  # last turn's, stale
    _apply(case, solutions_to_add=_fix())
    (action,) = case.proposed_actions
    assert case.progress.cause_identification_held_open is False
    assert (action.action_type, action.downgrade_reason) == (
        _DIAG,
        NO_CAUSE_DOWNGRADE_REASON,
    )


def test_a_workaround_downgrade_is_untouched():
    case, _root, hyp = _held()
    case.evidence = [
        e for e in case.evidence if e.category != EvidenceCategory.SYMPTOM_EVIDENCE
    ]
    _apply(
        case,
        hypotheses_to_update=_terminal(case, hyp),
        solutions_to_add=[
            SolutionToAdd(
                description="restart the unit",
                solution_type=SolutionType.WORKAROUND,
                estimated_impact="relief",
                risks="low",
            )
        ],
    )
    (action,) = case.proposed_actions
    assert (action.action_type, action.downgrade_reason) == (
        _DIAG,
        NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
    )


def test_a_standing_pending_solution_is_superseded_by_the_licensed_one():
    """INV-32 at the re-judge."""
    case, _root, hyp = _held()
    old = _solution(case, "rotate the secret by hand")
    _apply(case, hypotheses_to_update=_terminal(case, hyp), solutions_to_add=_fix())
    new = case.proposed_actions[-1]
    assert (old.state, old.superseded_reason) == ("superseded", "reproposal")
    assert (new.action_type, new.state) == (_SOL, "pending")
    assert case.progress.solution_proposed is True


def test_a_restated_standing_fix_mints_nothing():
    """#2105 at the re-judge."""
    case, _root, hyp = _held()
    standing = _solution(case, _fix()[0].description)
    _apply(case, hypotheses_to_update=_terminal(case, hyp), solutions_to_add=_fix())
    assert case.proposed_actions == [standing]
    assert standing.state == "pending"


# --- the acceptance on the final state (rows 1-11) ------------------------


def _h_shape(*, control: bool):
    """A fix downgraded at an earlier turn, then re-proposed with an
    acceptance naming the old DIAGNOSTIC's ACTION_ID (``_if_carried_out``'s
    route)."""
    case, _root, hyp = _held()
    _apply(case, solutions_to_add=_fix())
    old = case.proposed_actions[-1]
    _next_turn(case)
    if control:
        _apply(case, hypotheses_to_update=_terminal(case, hyp))
        _next_turn(case)
        updates = {}
    else:
        updates = {"hypotheses_to_update": _terminal(case, hyp)}
    metadata = _apply(
        case, solutions_to_add=_fix(), milestones=_accept(old.action_id), **updates
    )
    return case, old, metadata


def test_row1_h_an_acceptance_naming_the_old_copy_registers_the_new_solution():
    case, old, metadata = _h_shape(control=False)
    new = case.proposed_actions[-1]
    assert (new.action_type, new.state, new.accepted_in_turn) == (
        _SOL,
        "accepted",
        case.current_turn,
    )
    assert (old.state, old.superseded_reason, old.reported_done_in_turn) == (
        "superseded",
        "stale_pending",
        None,
    )
    record = _record(case, metadata)
    assert record["not_registered"] is False
    control, _old, control_md = _h_shape(control=True)
    assert record == _record(control, control_md)


def _d_shape(start, *, updates):
    case, root, hyp = start()
    old = _solution(
        case,
        "rotate the secret by hand",
        state="superseded",
        superseded_reason="reproposal",
        superseded_in_turn=case.current_turn - 1,
        licence_ids=[root.node_id],  # recorded at its mint (#2036 D2.3)
    )
    metadata = _apply(case, milestones=_accept(old.action_id), **updates(case, hyp))
    return case, old, metadata


def test_row2_d_a_superseded_reproposal_registers_on_the_turn_that_identifies():
    case, old, metadata = _d_shape(
        _held, updates=lambda c, h: {"hypotheses_to_update": _terminal(c, h)}
    )
    assert (old.state, old.accepted_in_turn, old.reported_done_in_turn) == (
        "accepted",
        case.current_turn,
        None,
    )
    assert len(case.action_attempts) == 1
    record = _record(case, metadata)
    assert record["not_registered"] is False
    control, _old, control_md = _d_shape(_identified, updates=lambda c, h: {})
    assert record == _record(control, control_md)


def test_row3_d_licensed_mid_apply_and_lost_at_turn_end_is_refused():
    case, old, metadata = _d_shape(
        _identified, updates=lambda c, h: {"hypotheses_to_update": _reopened(c, h)}
    )
    assert not _solution_cause_validated(case), "premise: lost at turn end"
    notices = "\n".join(narrated(case, metadata))
    assert (old.state, old.accepted_in_turn) == ("superseded", None)
    assert old.reported_done_in_turn == case.current_turn
    assert case.action_attempts == []
    assert _LICENCE_LINE in notices


@pytest.mark.parametrize("identify", [True, False], ids=["grant", "loss"])
def test_row2_3_the_deferred_decision_reads_one_predicate(monkeypatch, identify):
    """Change 2: the licence the deferred decision reads is the withdrawal's
    predicate; the mid-apply one (``_license_holds``) is never read after the
    recompute."""
    after_recompute = []
    holds = stage_gates._license_holds

    def spy(case, metadata):
        after_recompute.append(bool(metadata.get(ASSESSMENT_RECOMPUTED_KEY)))
        return holds(case, metadata)

    monkeypatch.setattr(stage_gates, "_license_holds", spy)
    verdict = _terminal if identify else _reopened
    start = _held if identify else _identified
    case, old, _metadata = _d_shape(
        start, updates=lambda c, h: {"hypotheses_to_update": verdict(c, h)}
    )
    assert (old.state == "accepted") is identify, "premise"
    assert True not in after_recompute


def _e_shape(start, *, identify: bool):
    case, _root, hyp = start()
    case.progress.solution_accepted = True
    updates = {"hypotheses_to_update": _terminal(case, hyp)} if identify else {}
    return case, _apply(case, solutions_to_add=_fix(), milestones=_accept(), **updates)


def test_row4_e_an_unnamed_acceptance_after_a_fix_names_what_stands():
    case, metadata = _e_shape(_held, identify=True)
    notices = "\n".join(narrated(case, metadata))
    assert "set accepted_action_ref to new_index_0" in notices
    control, control_md = _e_shape(_identified, identify=False)
    assert _record(case, metadata) == _record(control, control_md)


def test_row5_c_no_downgraded_fix_clause_beside_an_upgraded_fix():
    case, _root, hyp = _held()
    metadata = _apply(
        case,
        hypotheses_to_update=_terminal(case, hyp),
        solutions_to_add=_fix(),
        milestones=MilestoneUpdates(mitigation_accepted=True),
    )
    notices = "\n".join(narrated(case, metadata))
    assert "'mitigation_accepted' was not registered" in notices
    assert "is a downgraded fix" not in notices
    assert case.proposed_actions[-1].action_type == _SOL


def test_row5_c_the_clause_beside_a_fix_still_down_routes_from_the_final_state():
    case, _root, _hyp = _held()
    metadata = _apply(
        case,
        solutions_to_add=_fix(),
        milestones=MilestoneUpdates(mitigation_accepted=True),
    )
    copy = case.proposed_actions[-1]
    notices = "\n".join(narrated(case, metadata))
    assert f"DIAGNOSTIC {copy.action_id} is a downgraded fix" in notices
    assert f"set solution_accepted with accepted_action_ref {copy.action_id}" in (
        notices
    )


async def _lost_pin(*, licence_down_mid_apply: bool):
    eng, case = attempts._identified()
    await attempts._turn(
        eng, case, 5, solutions_to_add=[attempts._fix(attempts._FIRST)]
    )
    (first,) = attempts._solutions(case)
    if licence_down_mid_apply:
        attempts._license_down(case)
    metadata = await attempts._turn(
        eng,
        case,
        6,
        solutions_to_add=[attempts._fix(attempts._RESTART, SolutionType.RESTART)],
        milestones=attempts._accepted(),
    )
    return case, first, metadata


async def test_row6_licence_down_mid_apply_and_up_at_turn_end_registers_the_new_fix():
    case, first, metadata = await _lost_pin(licence_down_mid_apply=True)
    new = case.proposed_actions[-1]
    assert (new.action_type, new.state, new.accepted_in_turn) == (_SOL, "accepted", 6)
    assert (first.state, first.superseded_reason, first.accepted_in_turn) == (
        "superseded",
        "reproposal",
        None,
    )
    assert [a.action_id for a in case.action_attempts] == [new.action_id]
    control, _first, control_md = await _lost_pin(licence_down_mid_apply=False)
    assert _record(case, metadata) == _record(control, control_md)


@pytest.mark.parametrize("reported_in", [None, "this_message", "previous_message"])
def test_row7_same_response_acceptance_through_the_whole_turn(reported_in):
    case, root, hyp = _held()
    metadata = _whole_turn(
        case,
        hypotheses_to_update=_terminal(case, hyp),
        solutions_to_add=_fix(),
        milestones=_accept("new_index_0", accepted_fix_reported_in=reported_in),
    )
    (action,) = case.proposed_actions
    dated = reported_in == "previous_message"
    assert (action.action_type, action.state) == (_SOL, "accepted")
    # #2427: dated to the previous turn, registered at this one.
    assert action.accepted_in_turn == case.current_turn - dated
    assert action.registered_in_turn == (case.current_turn if dated else None)
    assert action.reported_done_in_turn is None
    assert action.licence_ids == [root.node_id]
    record = _record(case, metadata)
    record["outcome"] = metadata["outcome"]

    control, _root, _hyp = _identified()
    control_md = _whole_turn(
        control,
        solutions_to_add=_fix(),
        milestones=_accept("new_index_0", accepted_fix_reported_in=reported_in),
    )
    control_record = _record(control, control_md)
    control_record["outcome"] = control_md["outcome"]
    assert record == control_record


def test_row8_a_deferred_acceptance_refused_at_turn_end_stamps_the_declared_turn():
    case, _root, _hyp = _held()
    metadata = _apply(
        case,
        solutions_to_add=_fix(),
        milestones=_accept("new_index_0", accepted_fix_reported_in="previous_message"),
    )
    (copy,) = case.proposed_actions
    notices = "\n".join(narrated(case, metadata))
    assert (copy.action_type, copy.state) == (_DIAG, "pending")
    assert copy.reported_done_in_turn == case.current_turn - 1
    assert case.action_attempts == []
    assert "not registered" in notices


async def test_row9_a_replayed_bundle_keeps_todays_outcome():
    """The bundle mints the re-send under the licence down at confirmation and
    its own recompute restores it: the copy stays the DIAGNOSTIC it was
    minted (the re-judge reads no replayed bundle; #2256 decides the carry)."""
    case, first, _meta_ = await attempts._e3(licence_down=True)
    copy = case.proposed_actions[-1]
    assert _solution_cause_validated(case), "premise: the licence is restored"
    assert (copy.action_type, copy.state) == (_DIAG, "pending")
    assert copy.downgrade_reason
    assert (first.state, first.accepted_in_turn) == ("accepted", 6)


def test_row10_a_fix_accepted_at_the_gates_stays_accepted_when_the_licence_falls():
    """INV-32's standing rule: the M6 machinery, not liveness, judges an
    executed fix."""
    case, _root, hyp = _identified()
    metadata = _whole_turn(
        case,
        hypotheses_to_update=_reopened(case, hyp),
        solutions_to_add=_fix(),
        milestones=_accept("new_index_0"),
    )
    assert not _solution_cause_validated(case), "premise: lost at turn end"
    (action,) = case.proposed_actions
    assert (action.action_type, action.state) == (_SOL, "accepted")
    assert "SOLUTION_OFFER_WITHDRAWN" not in str(metadata.get("outcome_decisions"))


def _named_restatement(start, *, identify: bool):
    case, root, hyp = start()
    standing = _solution(case, _fix()[0].description)
    fix = _fix()[0].model_copy(update={"node_ref": root.node_id})
    updates = {"hypotheses_to_update": _terminal(case, hyp)} if identify else {}
    metadata = _apply(case, solutions_to_add=[fix], **updates)
    return case, root, standing, metadata


def test_row11_a_re_judged_restatement_names_the_standing_fix_once():
    case, root, standing, metadata = _named_restatement(_held, identify=True)
    assert case.proposed_actions == [standing]
    assert (standing.target_ids, standing.target_named) == ([root.node_id], True)
    control, _root, _standing, control_md = _named_restatement(
        _identified, identify=False
    )
    assert _record(case, metadata) == _record(control, control_md)
    ((copy_id, _solution_id),) = metadata[M5_DOWNGRADED_KEY]
    assert copy_id not in "\n".join(narrated(case, metadata))


def _accepted_restatement(start, *, identify: bool):
    case, root, hyp = start()
    standing = _solution(case, _fix()[0].description, licence_ids=[root.node_id])
    updates = {"hypotheses_to_update": _terminal(case, hyp)} if identify else {}
    metadata = _apply(
        case, solutions_to_add=_fix(), milestones=_accept("new_index_0"), **updates
    )
    return case, standing, metadata


def test_row11_an_acceptance_of_a_re_judged_restatement_registers_the_standing_fix():
    """The kept action takes the copy's slot, so ``new_index_0`` names it."""
    case, standing, metadata = _accepted_restatement(_held, identify=True)
    assert case.proposed_actions == [standing]
    assert (standing.state, standing.accepted_in_turn) == (
        "accepted",
        case.current_turn,
    )
    control, _standing, control_md = _accepted_restatement(_identified, identify=False)
    assert _record(case, metadata) == _record(control, control_md)


def _registered_restatement(start, *, identify: bool, by_index: bool = False):
    """A registered fix restated, with an acceptance naming it by its
    ACTION_ID or by the restatement's ``new_index_0``."""
    case, root, hyp = start()
    registered = _solution(
        case,
        _fix()[0].description,
        state="accepted",
        accepted_in_turn=case.current_turn - 1,
        licence_ids=[root.node_id],
    )
    case.progress.solution_accepted = True
    updates = {"hypotheses_to_update": _terminal(case, hyp)} if identify else {}
    metadata = _apply(
        case,
        solutions_to_add=_fix(),
        milestones=_accept("new_index_0" if by_index else registered.action_id),
        **updates,
    )
    return case, registered, metadata


@pytest.mark.parametrize("by_index", [False, True], ids=["action-id", "new-index"])
def test_a_registered_fix_named_beside_its_re_judged_copy_is_absorbed(by_index):
    """The copy bears the fix at the stage gates while the licence reads down
    there (``_newest_fix_bearer``), so the decision waits for the re-judge,
    which puts the kept action in the copy's slot (#2105)."""
    case, registered, metadata = _registered_restatement(
        _held, identify=True, by_index=by_index
    )
    assert case.proposed_actions == [registered]
    assert case.action_attempts == []
    control, _registered, control_md = _registered_restatement(
        _identified, identify=False, by_index=by_index
    )
    assert _record(case, metadata) == _record(control, control_md)


# --- the final recompute (change 4) ----------------------------------------


def test_a_hold_ended_by_housekeeping_upgrades_the_fix_at_the_final_recompute():
    """Housekeeping's retirement spares only validated and count-held roots: a
    hypothesis whose root its own verdict marked non-terminal is retired
    between the apply's recompute and the final one, the hold ends, and the
    working conclusion licenses the fix on the cycle's last state."""
    case = _case(leading_likelihood=0.9, stale_wc=0.9)
    case.causal_nodes["cn_00000000000b"] = CausalNode(
        node_id="cn_00000000000b",
        statement="a rotation job re-issues the bad unit file",
        node_type=NodeType.ROOT,
        node_state=NodeState.CANDIDATE,
        validation_method=ValidationMethod.NONE,
        belief=0.3,
        actionable=True,
        generated_at_turn=3,
        metadata={"root_terminal": False},
    )
    held_by = Hypothesis(
        hypothesis_id="hyp_00000000000b",
        statement="a rotation job re-issues the unit file",
        category=HypothesisCategory.CONFIG,
        state=HypothesisState.ACTIVE,
        generation_mode=HypothesisGenerationMode.OPPORTUNISTIC,
        rationale="r",
        likelihood=0.2,
        generated_at_turn=3,
        root_node_id="cn_00000000000b",
    )
    case.hypotheses[held_by.hypothesis_id] = held_by
    _recompute_cause_state_from_chain(case)  # last turn's stored hold
    assert case.progress.cause_identification_held_open is True, "premise"
    eng = _engine()
    metadata = _apply(
        case,
        eng,
        solutions_to_add=_fix(),
        milestones=MilestoneUpdates(mitigation_accepted=True),
    )
    (action,) = case.proposed_actions
    assert case.progress.cause_identification_held_open is True, "premise"
    assert (action.action_type, action.downgrade_reason) == (
        _DIAG,
        WHY_OPEN_DOWNGRADE_REASON,
    )
    assert "is a downgraded fix" in "\n".join(narrated(case, metadata))

    held_by.state = HypothesisState.RETIRED  # as ``retire_if_aged_out`` does
    asyncio.run(_final_recompute(eng.responses, case, metadata))

    assert case.progress.cause_identification_held_open is False
    assert (action.action_type, action.state, action.downgrade_reason) == (
        _SOL,
        "pending",
        None,
    )
    assert case.progress.solution_proposed is True
    notices = "\n".join(narrated(case, metadata))
    assert "'mitigation_accepted' was not registered" in notices
    assert "is a downgraded fix" not in notices
