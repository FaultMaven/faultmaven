"""A fix of a validated root whose origin is declared unknown can be confirmed
(#3382, Run B, ``case_af71661f6c1d``).

A validated root with no ``True`` why-stopping verdict holds identification
open (#2036): the case can close, never resolve. ``False`` meant two things,
a row shows a mechanism that produces the state again, or no row shows how
the state came to be. In the stored case the user fixed the unit, the problem
went, and nobody could say how the unit came to be copied; the engine kept
asking for provenance until the reply limit.

The verdict now carries its meaning (``root_origin_why``). With
``origin_unknown``, given at a turn after the root was posited, the root:

- licenses a fix of it (M5's ``origin_open`` leg), which kinds remediation;
- joins the confirmation pool's last root leg, binding a re-check through its
  own state rows;
- reads READY once its fix is confirmed, the record lines naming it with the
  origin stated open and the recurrence risk;
- is never identified, never stamped CONFIRMED, and every surface reading
  ``cause_identification_leg`` still reads none.

``mechanism_shown`` and a ``False`` with no why hold the case as before: the
renewed credential of #2036 must not read READY.
"""

import pytest

from faultmaven.core.investigation.causal_graph.projection import (
    origin_declared_root_ids,
)
from faultmaven.core.investigation.cause_assurance import (
    FIX_SUCCEEDED,
    SUBJECT_CAUSE,
    _cause_pool,
    cause_recheck_status,
    confirm_root_from_resolution_absence,
    fix_windows,
    origin_open_pool_root_ids,
    origin_open_root_ids,
    subject_index,
)
from faultmaven.core.investigation.cause_identification import (
    cause_identification_leg,
)
from faultmaven.core.investigation.milestone_engine.chain_emission import (
    _record_verdict_on_root,
)
from faultmaven.core.investigation.milestone_engine.response_application import (
    FIX_CAUSE_AT_START_KEY,
    _kind_accepted_fixes,
)
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    _solution_cause_validated,
    fix_cause,
    licence_subject,
    registers_by_name,
    solution_licence_leg,
    upgrade_downgraded_fix,
)
from faultmaven.core.investigation.milestone_engine.terminal_proposals import (
    _maybe_propose_deferred_close,
)
from faultmaven.core.investigation.narration.codes import DECISIONS_KEY, OfferCode
from faultmaven.core.investigation.narration.notices import empty_pool_text
from faultmaven.core.investigation.narration.offers import render_offer
from faultmaven.core.investigation.outcome import compute_case_outcome
from faultmaven.core.investigation.progress_monitor import (
    ProgressMonitor,
    _changed_then_problem_gone,
)
from faultmaven.core.investigation.prompts.context_builder.causal_graph_block import (
    _root_recovery_reasons,
)
from faultmaven.core.investigation.schemas import HypothesisToAdd, HypothesisUpdate
from faultmaven.core.investigation.terminal_transitions import (
    ResolutionReadiness,
    assess_resolution_readiness,
    resolution_record_lines,
)
from faultmaven.modules.case.contracts import (
    CauseState,
    EvidenceCategory,
    EvidenceStance,
    HypothesisState,
    InvestigationActionType,
    NodeEvidenceLink,
    NodeState,
    ProblemStatus,
    ProposedAction,
    RecheckReason,
    RootOriginWhy,
    SolutionFeasible,
    WritePoint,
)
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.unit.core.investigation.narrated import narrated
from tests.unit.core.investigation.prompts.test_resolution_model_text_3140_s4c4 import (
    _render,
)
from tests.unit.core.investigation.test_cause_leg_cited_basis_2557 import (
    _mirror as _approle_mirror,
)
from tests.unit.core.investigation.test_cause_leg_state_rows_3382 import (
    _fix,
    _gone,
    _recheck,
    _remediated,
)
from tests.unit.core.investigation.test_cause_leg_state_rows_3382 import (
    test_every_reader_of_a_recheck_agrees as every_reader_agrees,
)
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    VERIFYING_ID,
    _eid,
    _identified_case,
    _recompute_at,
    _row,
)
from tests.utils import terminal_verdict

pytestmark = pytest.mark.unit

_ORIGIN_OPEN_LINE = "how it came to be was not established, so it can recur"


def _held_case(why=RootOriginWhy.ORIGIN_UNKNOWN, verdict_turn=3):
    """The base fixture's root validated with ``False`` and ``why``, given at
    ``verdict_turn`` (the root was posited at 1), recomputed at 5."""
    case, root, hyp = _identified_case()
    root.metadata.clear()
    root.record_root_terminal(False, None, verdict_turn, why)
    _recompute_at(case, 5)
    assert case.progress.cause_state == CauseState.CANDIDATES, "premise: not IDENTIFIED"
    assert case.progress.cause_identification_held_open, "premise: held open"
    return case, root, hyp


def _verdict(case):
    return assess_resolution_readiness(case).verdict


# ---------------------------------------------------------------------------
# 1. Origin unknown: licensed, confirmable, never identified
# ---------------------------------------------------------------------------


def test_an_origin_unknown_root_licenses_its_fix_and_joins_the_pool():
    case, root, _hyp = _held_case()
    assert origin_open_root_ids(case) == {root.node_id}
    assert solution_licence_leg(case) == "origin_open"
    assert _solution_cause_validated(case)
    assert cause_identification_leg(case) is None
    assert _cause_pool(case)[0] == {root.node_id}
    cause = fix_cause(case)
    assert cause.licence_ids == (root.node_id,)
    assert root.node_id in cause.reference_ids


def test_a_state_recheck_after_its_fix_reads_ready_and_states_the_origin_open():
    case, root, _hyp = _held_case()
    _remediated(case, root)
    row = _recheck(case, _eid("pool_log"))

    assert subject_index(case).subject(row) == SUBJECT_CAUSE
    window = fix_windows(case)[-1]
    assert row in window.confirmed_cause_rows and window.state == FIX_SUCCEEDED
    assert _verdict(case) == ResolutionReadiness.READY
    lines = resolution_record_lines(case)
    assert root.statement[:40] in lines and _ORIGIN_OPEN_LINE in lines
    assert "no root cause on record" not in lines


def test_it_is_never_identified_stamped_or_runbook_ready():
    case, root, _hyp = _held_case()
    _remediated(case, root)
    _recheck(case, _eid("pool_log"))
    _recompute_at(case, 7)
    assert _verdict(case) == ResolutionReadiness.READY, "premise"
    assert not root.is_identified_root
    assert case.progress.cause_state != CauseState.IDENTIFIED
    assert not confirm_root_from_resolution_absence(case)
    assert not getattr(case.progress, "runbook_conversion_ready", False)


def test_the_resolution_summary_states_the_origin_open():
    """Read from the outcome record the report reads (#3140): the cause the
    fix removed, never an identified root cause."""
    case, root, _hyp = _held_case()
    record = compute_case_outcome(None, case, at=WritePoint.CYCLE)
    assert record.cause.origin_open_root_ids == [root.node_id]
    text = "".join(ReportGenerationService._origin_open_lines(case, record))
    assert "## Cause Fixed (origin not established)" in text
    assert root.statement in text and "it can recur" in text
    assert "## Root Cause" not in text
    root.metadata["root_terminal_why"] = RootOriginWhy.MECHANISM_SHOWN.value
    record = compute_case_outcome(None, case, at=WritePoint.CYCLE)
    assert ReportGenerationService._origin_open_lines(case, record) == []


# ---------------------------------------------------------------------------
# 2. Must not admit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("why", [RootOriginWhy.MECHANISM_SHOWN, None])
def test_a_false_verdict_without_origin_unknown_holds_the_case(why):
    case, root, _hyp = _held_case(why=why)
    assert origin_open_root_ids(case) == set()
    assert solution_licence_leg(case) is None
    assert _cause_pool(case)[0] == frozenset()
    _remediated(case, root)
    _recheck(case, _eid("pool_log"))
    assert _verdict(case) == ResolutionReadiness.NEEDS_INFO


def test_origin_unknown_given_in_the_turn_the_root_was_posited_is_no_leg():
    """The why must have been asked for: a verdict at the root's first attach
    turn reads as ``mechanism_shown``."""
    case, root, _hyp = _held_case(verdict_turn=1)
    assert not root.origin_unknown
    assert origin_open_root_ids(case) == set()


def _second_root(case, root, hyp, why, distinct=True):
    """A second validated root, its own hypothesis standing on it, marked
    ``False`` with ``why``: a distinct cause, or a duplicate emission of this
    one (one cause)."""
    other = root.model_copy(deep=True)
    other.node_id = "cn_00000000other"
    if distinct:
        other.statement = (
            "the exporter binary was removed by an unattended package upgrade"
        )
    other.metadata = {}
    other.record_root_terminal(False, None, 3, why)
    case.causal_nodes[other.node_id] = other
    second = hyp.model_copy(deep=True)
    second.hypothesis_id = "hyp_00000000other"
    second.root_node_id = other.node_id
    case.hypotheses[second.hypothesis_id] = second


def test_a_second_validated_root_without_origin_unknown_blocks_the_leg():
    """Even of the same cause: every validated held root must be declared."""
    case, root, hyp = _held_case()
    _second_root(case, root, hyp, None, distinct=False)
    assert origin_open_root_ids(case) == set()


def test_two_distinct_causes_both_origin_unknown_are_no_leg():
    """Distinct causes are an unarbitrated contest: the engine never guesses
    which one the fix removed."""
    case, root, hyp = _held_case()
    _second_root(case, root, hyp, RootOriginWhy.ORIGIN_UNKNOWN)
    assert all(
        case.causal_nodes[n].origin_unknown
        for n in case.causal_nodes
        if n.startswith("cn_0") and case.causal_nodes[n].node_type.value == "root"
    ), "premise"
    assert origin_open_root_ids(case) == set()
    assert solution_licence_leg(case) is None


def test_an_interception_never_confirms_an_origin_unknown_root():
    case, root, _hyp = _held_case()
    _fix(case, 6, "interception", [])
    _gone(case)
    _recheck(case, _eid("pool_log"))
    assert _verdict(case) == ResolutionReadiness.NEEDS_INFO


def test_the_renewed_credential_of_2036_still_reads_no_offer():
    """The AppRole mirror: a root marked ``False`` (no why), a new secret_id
    written and read back. No origin-open leg, so nothing confirms."""
    case, *_rest = _approle_mirror()
    assert origin_open_root_ids(case) == set()
    assert _verdict(case) != ResolutionReadiness.READY


# ---------------------------------------------------------------------------
# 3. The writer and the schema
# ---------------------------------------------------------------------------


def test_the_writer_records_the_why_with_a_false_verdict_only():
    case, root, hyp = _held_case(why=None)
    case.current_turn = 6
    _record_verdict_on_root(case, hyp, False, [], {}, RootOriginWhy.ORIGIN_UNKNOWN)
    assert root.metadata["root_terminal_why"] == "origin_unknown"
    assert root.origin_unknown
    # A false re-sent with the field null keeps the declaration and its turn.
    case.current_turn = 8
    _record_verdict_on_root(case, hyp, False, [], {})
    assert root.origin_unknown and root.metadata["root_terminal_turn"] == 6
    _record_verdict_on_root(case, hyp, False, [], {}, RootOriginWhy.MECHANISM_SHOWN)
    assert not root.origin_unknown


def test_both_hypothesis_entries_carry_the_why():
    for model in (HypothesisToAdd, HypothesisUpdate):
        field = model.model_fields["root_origin_why"]
        assert field.default is None
        assert "origin_unknown" in field.description
    assert (
        "mechanism_shown" in HypothesisToAdd.model_fields["root_origin_why"].description
    )


# ---------------------------------------------------------------------------
# 4. The notice
# ---------------------------------------------------------------------------


def _carried_out(case, turn=4):
    """Run B's shape: the fix downgraded to a DIAGNOSTIC, naming no target,
    reported done; the problem re-checked gone after it."""
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.DIAGNOSTIC,
            description="set ExecStart to the installed binary, reload, restart",
            proposed_in_turn=turn,
            reported_done_in_turn=turn + 1,
            state="pending",
            downgrade_reason="M5: the cause is not established",
        )
    )


def test_the_notice_asks_for_provenance_until_a_change_and_a_recheck():
    case, _root, _hyp = _held_case(why=RootOriginWhy.MECHANISM_SHOWN)
    before = ProgressMonitor._held_open_pending_text(case, "root_cause_identified")
    assert "re-send root_is_terminal true citing" in before
    _carried_out(case)
    assert (
        ProgressMonitor._held_open_pending_text(case, "root_cause_identified") == before
    ), "a change alone, the problem not re-checked: unchanged"
    _gone(case, turn=6)
    after = ProgressMonitor._held_open_pending_text(case, "root_cause_identified")
    assert "root_origin_why origin_unknown" in after
    assert "re-send root_is_terminal true citing" not in after


def test_a_mitigation_carried_out_does_not_move_the_notice():
    case, _root, _hyp = _held_case(why=RootOriginWhy.MECHANISM_SHOWN)
    before = ProgressMonitor._held_open_pending_text(case, "root_cause_identified")
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.MITIGATION,
            description="restart the exporter",
            proposed_in_turn=4,
            accepted_in_turn=5,
            state="accepted",
        )
    )
    _gone(case, turn=6)
    assert (
        ProgressMonitor._held_open_pending_text(case, "root_cause_identified") == before
    )


def test_an_origin_unknown_root_is_told_what_it_leaves():
    case, _root, _hyp = _held_case()
    text = ProgressMonitor._held_open_pending_text(case, "root_cause_identified")
    assert "origin is declared unknown" in text
    assert "root_is_terminal true" not in text


def test_run_b_the_carried_out_diagnostic_registers_by_name_as_a_remediation():
    """The stored shape: M5 downgraded the fix to a DIAGNOSTIC naming no target
    (the root's why was open), the user carried it out. Once the origin is
    declared unknown, naming its ACTION_ID registers it (#3039 R2) on the
    ``origin_open`` licence, and run against that cause it kinds remediation
    of the root, so its window reads the root's state rows."""
    case, root, _hyp = _held_case()
    diagnostic = ProposedAction(
        case_id=case.case_id,
        action_type=InvestigationActionType.DIAGNOSTIC,
        description="set ExecStart to the installed binary, reload, restart",
        proposed_in_turn=4,
        reported_done_in_turn=5,
        state="pending",
        downgrade_reason="M5: the cause is not established",
    )
    case.proposed_actions.append(diagnostic)
    case.current_turn = 6
    assert registers_by_name(case, diagnostic)
    leg = solution_licence_leg(case)
    metadata: dict = {FIX_CAUSE_AT_START_KEY: fix_cause(case)}
    upgrade_downgraded_fix(case, diagnostic, metadata, leg, licence_subject(case, leg))
    assert diagnostic.action_type == InvestigationActionType.SOLUTION
    assert diagnostic.licence_ids == [root.node_id]
    diagnostic.state, diagnostic.accepted_in_turn = "accepted", 6
    _kind_accepted_fixes(case, metadata, [diagnostic.action_id])
    assert diagnostic.fix_kind == "remediation"
    assert diagnostic.target_ids == [root.node_id]
    _gone(case, turn=7)
    _recheck(case, _eid("pool_log"), turn=7)
    assert _verdict(case) == ResolutionReadiness.READY


def test_every_reader_of_a_recheck_agrees_on_an_origin_open_root():
    """The agreement property (#3383's ``test_every_reader_of_a_recheck_agrees``)
    on an origin-open root: it cites nothing, so it binds through its state
    rows alone, inside its remediation's window."""

    def origin_open_remediated():
        case, root, _hyp = _held_case()
        _fix(case, 6, "remediation", [root.node_id])
        return case

    every_reader_agrees(origin_open_remediated)


# ---------------------------------------------------------------------------
# 5. Every reader of the hold reads the origin-open leg as the leg it is
# ---------------------------------------------------------------------------


def test_the_licence_needs_the_problem_verified():
    case, _root, _hyp = _held_case()
    case.progress.problem_status = ProblemStatus.UNVERIFIED
    assert origin_open_root_ids(case) == set()
    assert solution_licence_leg(case) is None


def test_the_fix_verification_block_names_the_roots_state_rows():
    """The block's re-check clause speaks on an origin-open pool (the hold
    silences it otherwise): its state rows are what confirms."""
    case, root, _hyp = _held_case()
    _remediated(case, root)
    _recompute_at(case, 7)
    text = "\n".join(_render(case))
    assert f"re-check the root's state: {_eid('pool_log')}" in text


def test_the_graph_block_note_stops_asking_for_provenance():
    case, root, _hyp = _held_case()
    outcome = compute_case_outcome(None, case, at=WritePoint.CYCLE)
    assert _root_recovery_reasons(case, outcome)[root.node_id] == ["origin_open"]
    root.metadata["root_terminal_why"] = RootOriginWhy.MECHANISM_SHOWN.value
    outcome = compute_case_outcome(None, case, at=WritePoint.CYCLE)
    assert _root_recovery_reasons(case, outcome)[root.node_id] == ["why_open"]


def test_the_deferred_close_says_no_root_cause_is_recorded():
    """A deferred fix licensed on an origin-open root still gets the CLOSE
    offer, in words that record no root cause."""
    case, _root, _hyp = _held_case()
    case.progress.solution_feasible = SolutionFeasible.DEFERRED
    case.progress.solution_proposed = True
    metadata: dict = {}
    _maybe_propose_deferred_close(case, metadata)
    assert case.offer_record is not None and case.offer_record.open is not None
    (entry,) = [
        e for e in metadata[DECISIONS_KEY] if e["code"] == OfferCode.DEFERRED_CLOSE
    ]
    text = render_offer(entry["code"], entry["params"])
    assert "no root cause is recorded" in text
    assert "root cause and fix are documented" not in text


def test_two_distinct_origin_unknown_causes_are_declared_not_confirmable():
    """No leg (two causes), so no confirmation clause; both declared, so no
    provenance push."""
    case, root, hyp = _held_case()
    _second_root(case, root, hyp, RootOriginWhy.ORIGIN_UNKNOWN)
    text = ProgressMonitor._held_open_pending_text(case, "root_cause_identified")
    assert "origin is declared unknown" in text
    assert "A fix of it is confirmed" not in text
    assert "re-send root_is_terminal true" not in text


def test_a_read_carried_out_or_a_problem_seen_again_does_not_move_the_notice():
    case, _root, _hyp = _held_case(why=RootOriginWhy.MECHANISM_SHOWN)
    before = ProgressMonitor._held_open_pending_text(case, "root_cause_identified")
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.DIAGNOSTIC,
            description="show the unit's ExecStart",
            proposed_in_turn=4,
            accepted_in_turn=5,
            state="accepted",
        )
    )
    _gone(case, turn=6)
    assert (
        ProgressMonitor._held_open_pending_text(case, "root_cause_identified") == before
    ), "a read is no fix of the root"
    _carried_out(case, turn=6)
    _gone(case, turn=8)
    case.evidence.append(
        _row(
            "again", EvidenceCategory.SYMPTOM_EVIDENCE, 9, "503s", rechecks=VERIFYING_ID
        )
    )
    assert (
        ProgressMonitor._held_open_pending_text(case, "root_cause_identified") == before
    ), "the problem seen again after the fix"


# ---------------------------------------------------------------------------
# 6. Three facts, one definition each: the declaration, the leg, the pool
#    being the leg; every reader agrees (Fable ruling, review round 3)
# ---------------------------------------------------------------------------

_PUSH = ("re-send root_is_terminal true", "citing the causal_evidence row")


def _leg_standing():
    case, _root, _hyp = _held_case()
    return case


def _revision_pending():
    case, _root, _hyp = _held_case()
    case.progress.problem_status = ProblemStatus.REVISION_PENDING
    return case


def _two_declared_causes():
    case, root, hyp = _held_case()
    _second_root(case, root, hyp, RootOriginWhy.ORIGIN_UNKNOWN)
    return case


def _declared_beside_undeclared():
    case, root, hyp = _held_case()
    _second_root(case, root, hyp, None, distinct=False)
    return case


@pytest.mark.parametrize(
    "shape",
    [
        _leg_standing,
        _revision_pending,
        _two_declared_causes,
        _declared_beside_undeclared,
    ],
    ids=lambda f: f.__name__,
)
def test_every_reader_agrees_on_the_declaration_and_the_pool(shape):
    case = shape()
    declared = origin_declared_root_ids(case)
    pool = origin_open_pool_root_ids(case)
    assert declared, "premise: a declared root"
    outcome = compute_case_outcome(None, case, at=WritePoint.CYCLE)
    assert set(outcome.cause.origin_declared_root_ids) == declared
    assert set(outcome.cause.origin_open_root_ids) == pool
    # The graph block: a declared root is never asked for provenance, and is
    # told how its fix confirms exactly while the pool is its leg.
    reasons = _root_recovery_reasons(case, outcome)
    for root in declared:
        expected = "origin_open" if root in pool else "origin_declared"
        assert expected in reasons[root] and "why_open" not in reasons[root], root
    # The stall text, where every validated root is declared.
    if shape is not _declared_beside_undeclared:
        text = ProgressMonitor._held_open_pending_text(case, "root_cause_identified")
        assert not any(push in text for push in _PUSH)
        assert ("A fix of it is confirmed" in text) == bool(pool)
    # The empty-pool line never asks for provenance on a declared root.
    line = empty_pool_text(outcome.cause) or ""
    if any(push in line for push in _PUSH):
        assert not any(root in line for root in declared), line


@pytest.mark.parametrize(
    "shape", [_leg_standing, _revision_pending], ids=lambda f: f.__name__
)
def test_the_hold_lifts_exactly_where_the_pool_is_the_leg(shape):
    case = shape()
    pool = origin_open_pool_root_ids(case)
    root = next(iter(origin_declared_root_ids(case)))
    _fix(case, 6, "remediation", [root])
    row = _recheck(case, _eid("pool_log"))
    whys = {e.evidence_id: why for e, why in cause_recheck_status(case)}
    held = whys.get(row.evidence_id)
    assert (held is not None and held.reason == RecheckReason.HELD_OPEN) == (not pool)


def test_only_the_definitions_read_the_leg_and_the_node_flag():
    """The leg is called only by M5's licence, ``_cause_pool`` and the
    pool-is-leg definition; the node flag is read only by the two
    definitions (the leg and the declaration)."""
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parents[4] / "faultmaven"
    leg_calls, flag_reads = set(), set()
    for path in root.rglob("*.py"):
        text = path.read_text()
        rel = path.relative_to(root).as_posix()
        if re.search(r"(?<!def )origin_open_root_ids\(", text):
            leg_calls.add(rel)
        if re.search(r"\]\.origin_unknown\b|\bnode\.origin_unknown\b", text):
            flag_reads.add(rel)
    assert leg_calls == {
        "core/investigation/cause_assurance.py",
        "core/investigation/milestone_engine/stage_gates.py",
    }
    assert flag_reads <= {
        "core/investigation/cause_assurance.py",
        "core/investigation/causal_graph/projection.py",
    }


def test_true_or_a_reroot_withdraws_the_declaration():
    case, root, hyp = _held_case()
    case.current_turn = 6
    _record_verdict_on_root(case, hyp, True, [_eid("pool_log")], {})
    assert not root.origin_unknown
    assert "root_terminal_why" not in root.metadata


def test_the_schema_says_a_null_why_keeps_the_declaration():
    for model in (HypothesisToAdd, HypothesisUpdate):
        description = model.model_fields["root_origin_why"].description
        assert "null leaves the why on record unchanged" in description
    assert "mechanism_shown, root_is_terminal true, or re-root" in (
        HypothesisToAdd.model_fields["root_origin_why"].description
    )


async def test_the_summary_with_no_record_never_says_identified(monkeypatch):
    """No record could be read: a validated hypothesis whose root is not
    identified (its origin declared unknown, or its why open) is no root
    cause."""
    case, _root, hyp = _held_case()
    hyp.state = HypothesisState.VALIDATED
    monkeypatch.setattr(
        ReportGenerationService, "_terminal_record", staticmethod(lambda case: None)
    )
    summary = await ReportGenerationService()._generate_resolution_summary(case, {})
    assert "Identified via validated hypothesis" not in summary
    assert "## Cause (not identified)" in summary


def test_a_problem_present_and_gone_at_the_same_turn_is_not_gone():
    case, root, _hyp = _held_case(why=RootOriginWhy.MECHANISM_SHOWN)
    _carried_out(case, turn=4)
    _gone(case, turn=6)
    case.evidence.append(
        _row(
            "again", EvidenceCategory.SYMPTOM_EVIDENCE, 6, "503s", rechecks=VERIFYING_ID
        )
    )
    assert not _changed_then_problem_gone(case, root)


def test_a_pool_from_an_earlier_leg_keeps_the_hold_while_the_leg_stands():
    """A count-held terminal root (pool leg 2) beside the declared root: the
    leg is non-empty, but the pool is not it, so a re-check of the pool's
    cited row stays held open (``origin_open_pool_root_ids``, not the leg)."""
    case, root, hyp = _held_case()
    other = root.model_copy(deep=True)
    other.node_id = "cn_000000000ch2"
    other.statement = "the pooler caps clients at 20 since the 2024 migration"
    one = _row("one", EvidenceCategory.CAUSAL_EVIDENCE, 3, "default_pool_size=20")
    case.evidence.append(one)
    other.evidence_links = [
        NodeEvidenceLink(
            evidence_id=one.evidence_id,
            stance=EvidenceStance.SUPPORTS,
            reasoning="bears on it",
            linked_at_turn=3,
        )
    ]
    other.node_state = NodeState.CANDIDATE
    other.metadata = dict(terminal_verdict(one.evidence_id))
    case.causal_nodes[other.node_id] = other
    second = hyp.model_copy(deep=True)
    second.hypothesis_id = "hyp_000000000ch2"
    second.root_node_id = other.node_id
    case.hypotheses[second.hypothesis_id] = second
    _recompute_at(case, 5)
    assert origin_open_root_ids(case) == {root.node_id}, "premise: the leg"
    assert subject_index(case).pool_roots == {other.node_id}, "premise: leg 2"
    assert origin_open_pool_root_ids(case) == frozenset()
    _fix(case, 6, "remediation", [other.node_id])
    row = _recheck(case, one.evidence_id)
    why = {e.evidence_id: w for e, w in cause_recheck_status(case)}[row.evidence_id]
    assert why is not None and why.reason == RecheckReason.HELD_OPEN
