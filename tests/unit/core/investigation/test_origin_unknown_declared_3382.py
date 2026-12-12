"""A root whose origin is declared unknown is asked for provenance no more
(#3382, Run B, ``case_af71661f6c1d``).

A validated root with no ``True`` why-stopping verdict holds identification
open (#2036). ``False`` meant two things: a row shows a mechanism that
produces the state again, or no row shows how the state came to be. In the
stored case the user fixed the unit, the problem went, nobody could say how
the unit came to be copied, and the engine asked for provenance until the
reply limit.

The verdict now carries its meaning (``root_origin_why``). With
``origin_unknown`` the root is DECLARED (``origin_declared_root_ids``): every
text that would ask how its state came to be stops asking, and says the case
can close with the change documented. It licenses nothing, is never
identified, and never resolves the case (the Fable ruling's stop rule cut the
licence and pool legs; the honest close is its own change). A null why keeps
the declaration (the strict schema sends the field null on every entry);
``mechanism_shown``, ``true`` or a re-root withdraws it.
"""

import pathlib
import re

import pytest

from faultmaven.core.investigation.causal_graph.projection import (
    origin_declared_root_ids,
)
from faultmaven.core.investigation.cause_assurance import _cause_pool
from faultmaven.core.investigation.milestone_engine.chain_emission import (
    _record_verdict_on_root,
)
from faultmaven.core.investigation.milestone_engine.response_application import (
    ORIGIN_DECLARED_DOWNGRADE_REASON,
    WHY_OPEN_DOWNGRADE_REASON,
    m5_downgrade_reason,
)
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    solution_licence_leg,
)
from faultmaven.core.investigation.milestone_engine.statement_revision import (
    REPLAY_TURN_KEY,
)
from faultmaven.core.investigation.narration.notices import empty_pool_text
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
)
from faultmaven.modules.case.contracts import (
    CauseState,
    EvidenceCategory,
    InvestigationActionType,
    ProblemStatus,
    ProposedAction,
    RootOriginWhy,
    WritePoint,
    hold_is_all_declared,
)
from tests.unit.core.investigation.test_cause_leg_cited_basis_2557 import (
    _mirror as _approle_mirror,
)
from tests.unit.core.investigation.test_cause_leg_state_rows_3382 import (
    _gone,
    _recheck,
    _remediated,
)
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    VERIFYING_ID,
    _eid,
    _identified_case,
    _recompute_at,
    _row,
)

pytestmark = pytest.mark.unit

_PUSH = ("re-send root_is_terminal true", "citing the causal_evidence row")
_STALL = "root_cause_identified"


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


def _second_root(case, root, hyp, why, distinct=True):
    """A second validated root, its own hypothesis standing on it, marked
    ``False`` with ``why``: a distinct cause, or a duplicate emission."""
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
    return other


def _carried_out(case, turn=4):
    """Run B's shape: the fix M5 downgraded to a DIAGNOSTIC naming no target,
    reported done."""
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


def _record(case):
    return compute_case_outcome(None, case, at=WritePoint.CYCLE)


# ---------------------------------------------------------------------------
# 1. The declaration licenses nothing and resolves nothing
# ---------------------------------------------------------------------------


def test_a_declared_root_is_declared_never_identified_and_licenses_nothing():
    case, root, _hyp = _held_case()
    assert origin_declared_root_ids(case) == {root.node_id}
    assert _record(case).cause.origin_declared_root_ids == [root.node_id]
    assert not root.is_identified_root
    assert solution_licence_leg(case) is None
    assert _cause_pool(case)[0] == frozenset()


def test_a_fix_and_a_state_recheck_still_do_not_resolve_it():
    """Resolution stays held: the honest close is its own change (#3382)."""
    case, root, _hyp = _held_case()
    _remediated(case, root)
    _recheck(case, _eid("pool_log"))
    assert assess_resolution_readiness(case).verdict != ResolutionReadiness.READY


@pytest.mark.parametrize("why", [RootOriginWhy.MECHANISM_SHOWN, None])
def test_a_false_without_origin_unknown_is_not_declared(why):
    case, _root, _hyp = _held_case(why=why)
    assert origin_declared_root_ids(case) == set()


def test_the_renewed_credential_of_2036_still_reads_no_offer():
    case, *_rest = _approle_mirror()
    assert origin_declared_root_ids(case) == set()
    assert assess_resolution_readiness(case).verdict != ResolutionReadiness.READY


# ---------------------------------------------------------------------------
# 2. The writer: the floor, a null why, withdrawal, the replay clock
# ---------------------------------------------------------------------------


def test_a_declaration_in_the_posit_turn_counts_once_re_sent_later():
    """The why must have been asked for: a declaration at the root's first
    attach turn does not count, and a later re-send (null why, as the strict
    schema sends it) carries it past the floor."""
    case, root, hyp = _held_case(verdict_turn=1)
    assert not root.origin_unknown
    case.current_turn = 6
    _record_verdict_on_root(case, hyp, False, [], {})
    assert root.origin_unknown and root.metadata["root_terminal_turn"] == 6


def test_a_null_why_keeps_the_declaration_and_explicit_routes_withdraw_it():
    case, root, hyp = _held_case(why=None)
    case.current_turn = 6
    _record_verdict_on_root(case, hyp, False, [], {}, RootOriginWhy.ORIGIN_UNKNOWN)
    assert root.origin_unknown
    case.current_turn = 8
    _record_verdict_on_root(case, hyp, False, [], {})
    assert root.origin_unknown and root.metadata["root_terminal_turn"] == 6
    _record_verdict_on_root(case, hyp, False, [], {}, RootOriginWhy.MECHANISM_SHOWN)
    assert not root.origin_unknown
    _record_verdict_on_root(case, hyp, False, [], {}, RootOriginWhy.ORIGIN_UNKNOWN)
    _record_verdict_on_root(case, hyp, True, [_eid("pool_log")], {})
    assert "root_terminal_why" not in root.metadata


def test_a_replayed_declaration_is_dated_by_its_emission_turn():
    """Staged in a revision hold at 1, replayed at 6: dated 1, the posit
    turn, so it does not count (one clock with the root's attach, #2537)."""
    case, root, hyp = _held_case(why=None)
    case.current_turn = 6
    _record_verdict_on_root(
        case, hyp, False, [], {REPLAY_TURN_KEY: 1}, RootOriginWhy.ORIGIN_UNKNOWN
    )
    assert root.metadata["root_terminal_turn"] == 1
    assert not root.origin_unknown


def test_the_schema_states_the_meaning_and_the_null_rule():
    for model in (HypothesisToAdd, HypothesisUpdate):
        description = model.model_fields["root_origin_why"].description
        assert "null leaves the why on record unchanged" in description
    add = HypothesisToAdd.model_fields["root_origin_why"].description
    assert "close with the change documented, not resolve" in add
    assert "mechanism_shown, root_is_terminal true, or re-root" in add


# ---------------------------------------------------------------------------
# 3. Every text that would ask provenance reads the declaration
# ---------------------------------------------------------------------------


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
    "shape, all_declared",
    [
        (lambda: _held_case()[0], True),
        (_revision_pending, True),
        (_two_declared_causes, True),
        (_declared_beside_undeclared, False),
    ],
    ids=["declared", "revision_pending", "two_declared", "beside_undeclared"],
)
def test_no_text_asks_a_declared_root_for_provenance(shape, all_declared):
    case = shape()
    declared = origin_declared_root_ids(case)
    assert declared, "premise"
    record = _record(case)
    reasons = _root_recovery_reasons(case, record)
    for root in declared:
        assert "origin_declared" in reasons[root] and "why_open" not in reasons[root]
    text = ProgressMonitor._held_open_pending_text(case, _STALL)
    assert "origin is declared unknown" in text
    if all_declared:
        assert not any(push in text for push in _PUSH)
    line = empty_pool_text(record.cause) or ""
    if any(push in line for push in _PUSH):
        assert not any(root in line for root in declared), line


def test_the_graph_note_and_stall_text_say_how_the_case_ends():
    case, root, _hyp = _held_case()
    text = ProgressMonitor._held_open_pending_text(case, _STALL)
    assert "close with the change documented" in text
    assert "set root_is_terminal true citing that row" in text


@pytest.mark.parametrize(
    "shape, all_declared",
    [(lambda: _held_case()[0], True), (_declared_beside_undeclared, False)],
    ids=["all_declared", "one_undeclared"],
)
def test_the_downgrade_drops_the_ask_only_when_every_held_root_is_declared(
    shape, all_declared
):
    case = shape()
    record = _record(case)
    assert (
        hold_is_all_declared(
            record.cause.held_open_root_ids, record.cause.origin_declared_root_ids
        )
        == all_declared
    )
    expected = (
        ORIGIN_DECLARED_DOWNGRADE_REASON if all_declared else WHY_OPEN_DOWNGRADE_REASON
    )
    assert m5_downgrade_reason(case) == expected
    assert len(ORIGIN_DECLARED_DOWNGRADE_REASON) <= 500


def test_only_the_declaration_reads_the_node_flag():
    root = pathlib.Path(__file__).resolve().parents[4] / "faultmaven"
    readers = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*.py")
        if re.search(r"\]\.origin_unknown\b|\bnode\.origin_unknown\b", path.read_text())
    }
    assert readers == {"core/investigation/causal_graph/projection.py"}


# ---------------------------------------------------------------------------
# 4. The post-change notice: when the push stops for an undeclared root
# ---------------------------------------------------------------------------


def test_after_a_fix_and_a_recheck_the_notice_offers_the_three_routes():
    case, _root, _hyp = _held_case(why=RootOriginWhy.MECHANISM_SHOWN)
    before = ProgressMonitor._held_open_pending_text(case, _STALL)
    assert "re-send root_is_terminal true citing" in before
    _carried_out(case)
    assert ProgressMonitor._held_open_pending_text(case, _STALL) == before
    _gone(case, turn=6)
    after = ProgressMonitor._held_open_pending_text(case, _STALL)
    # A row on record shows how the state came to be (Run B held one, the
    # change ticket), a mechanism, or none at all.
    assert "set root_is_terminal true citing it" in after
    assert "re-root the hypothesis onto it" in after
    assert "root_origin_why origin_unknown" in after
    assert "close with the change documented" in after
    assert "re-send root_is_terminal true citing" not in after


def test_a_mitigation_or_a_read_carried_out_does_not_move_the_notice():
    case, root, _hyp = _held_case(why=RootOriginWhy.MECHANISM_SHOWN)
    before = ProgressMonitor._held_open_pending_text(case, _STALL)
    for kind, downgraded in (
        (InvestigationActionType.MITIGATION, None),
        (InvestigationActionType.DIAGNOSTIC, None),
    ):
        case.proposed_actions.append(
            ProposedAction(
                case_id=case.case_id,
                action_type=kind,
                description=f"{kind.value} step",
                proposed_in_turn=4,
                accepted_in_turn=5,
                state="accepted",
                downgrade_reason=downgraded,
            )
        )
    _gone(case, turn=6)
    assert ProgressMonitor._held_open_pending_text(case, _STALL) == before
    assert not _changed_then_problem_gone(case, root)


def test_the_problem_seen_again_or_present_at_the_last_turn_is_not_gone():
    case, root, _hyp = _held_case(why=RootOriginWhy.MECHANISM_SHOWN)
    _carried_out(case, turn=4)
    _gone(case, turn=6)
    assert _changed_then_problem_gone(case, root)
    case.evidence.append(
        _row(
            "again", EvidenceCategory.SYMPTOM_EVIDENCE, 6, "503s", rechecks=VERIFYING_ID
        )
    )
    assert not _changed_then_problem_gone(case, root), "present at the same turn"
