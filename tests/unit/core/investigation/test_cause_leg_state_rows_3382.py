"""A post-fix cause re-check also binds through the root's own state rows
(#3382, amending the #2557 strict-citation rule).

The terminal verdict cites how the root state came to be (#2036 D6). When
that is a past act (a ticket, a person's edit), the cited row is a record of
the act, which no check can see "gone": in the stored case
(``case_8889fae2d03d``) the root's verdict cited only the 2024 change ticket,
the user applied the fix and the problem went, and no honest re-check could
confirm the cause, so the case ran to the reply limit with no resolve offer.

A re-check therefore also binds when it names one of the root's own STATE
rows: a non-engine causal_evidence row whose node SUPPORTS links all land on
the standing root of that one cause (no rung, no deepened-past root),
observed before the fix of the window reading it, and only in a window
kinded remediation whose targets include the root. Window 0, an unkinded
window and an interception keep the cited-basis-only read.

The fixture mirrors the stored case: the root (the local unit's ExecStart
names a path the package no longer installs) SUPPORTS-linked to three state
rows, its verdict citing a ticket row linked neutral.
"""

import pytest

from faultmaven.core.investigation.causal_graph.disconfirmation import failed_fix_of
from faultmaven.core.investigation.cause_assurance import (
    FIX_FAILED,
    FIX_SUCCEEDED,
    SUBJECT_CAUSE,
    SUBJECT_UNBOUND,
    carried_fix_windows,
    cause_recheck_status,
    confirm_root_from_resolution_absence,
    confirming_window,
    fix_windows,
    subject_index,
    unbound_post_fix_rows,
)
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    _flag_unbound_post_fix_rows,
)
from faultmaven.core.investigation.terminal_transitions import (
    ResolutionReadiness,
    assess_resolution_readiness,
    resolution_record_lines,
)
from faultmaven.modules.case.contracts import (
    CausalEdge,
    CausalNode,
    CauseState,
    EvidenceCategory,
    EvidenceStance,
    InvestigationActionType,
    NodeEvidenceLink,
    NodeState,
    NodeType,
    ProposedAction,
    RecheckReason,
    ValidationMethod,
    cause_row_shortlist,
)
from tests.unit.core.investigation.bound_rows import hold_by_mechanism
from tests.unit.core.investigation.narrated import narrated, recheck_texts
from tests.unit.core.investigation.test_cause_leg_cited_basis_2557 import (
    _mirror as _approle_mirror,
)
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    _HYP_ID,
    _ROOT_ID,
    VERIFYING_ID,
    _eid,
    _identified_case,
    _recompute_at,
    _row,
)
from tests.utils import terminal_verdict

pytestmark = pytest.mark.unit

_CAUSAL = EvidenceCategory.CAUSAL_EVIDENCE
_CAUSE_GONE = EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE
_GONE = EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE
_PRESENT = EvidenceCategory.SYMPTOM_EVIDENCE

_RUNG_ID = "cn_000000003382"


def _link(node, row, stance=EvidenceStance.SUPPORTS, turn=4):
    node.evidence_links.append(
        NodeEvidenceLink(
            evidence_id=row.evidence_id,
            stance=stance,
            reasoning="bears on it",
            linked_at_turn=turn,
        )
    )


def _stored_case():
    """The root, its two state rows from the base fixture (SUPPORTS-linked to
    it alone), and the ticket its verdict cites (linked neutral): the past act
    the state came from. Identified at 5."""
    case, root, hyp = _identified_case()
    ticket = _row(
        "ticket",
        _CAUSAL,
        4,
        "CHG-12804 (2024): copied the packaged unit to /etc/systemd/system by hand",
    )
    case.evidence.append(ticket)
    _link(root, ticket, EvidenceStance.NEUTRAL)
    root.metadata.update(terminal_verdict(ticket.evidence_id))
    _recompute_at(case, 5)
    assert case.progress.cause_state == CauseState.IDENTIFIED, "premise"
    subjects = subject_index(case)
    assert subjects.pool_roots == {root.node_id}, "premise: the pool"
    assert subjects.citations[root.node_id] == {ticket.evidence_id}, "premise"
    return case, root, ticket


def _fix(case, turn, kind, targets) -> ProposedAction:
    action = ProposedAction(
        case_id=case.case_id,
        action_type=InvestigationActionType.SOLUTION,
        description="set ExecStart to the installed binary, reload, restart",
        proposed_in_turn=turn - 1,
        accepted_in_turn=turn,
        state="accepted",
        target_ids=list(targets),
        fix_kind=kind,
    )
    case.proposed_actions.append(action)
    case.progress.solution_accepted = True
    return action


def _gone(case, turn=7):
    case.evidence.append(
        _row("gone", _GONE, turn, "target health=up; service active (running)")
    )


def _recheck(case, named, turn=7, label="recheck"):
    row = _row(label, _CAUSE_GONE, turn, "the unit now names /usr/bin", rechecks=named)
    case.evidence.append(row)
    case.current_turn = turn
    return row


def _remediated(case, root):
    _fix(case, 6, "remediation", [root.node_id])
    _gone(case)


def _verdict(case):
    return assess_resolution_readiness(case).verdict


# ---------------------------------------------------------------------------
# 1. The stored case: a re-check of the root's state confirms the cause
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("label", ["pool_log", "pool_metric"])
def test_a_recheck_of_a_state_row_confirms_the_cause(label):
    case, root, _ticket = _stored_case()
    _remediated(case, root)
    row = _recheck(case, _eid(label))

    assert subject_index(case).subject(row) == SUBJECT_CAUSE
    window = fix_windows(case)[-1]
    assert row in window.confirmed_cause_rows and window.state == FIX_SUCCEEDED
    assert recheck_texts(case) == [(row, None)]
    assert _verdict(case) == ResolutionReadiness.READY


def test_a_recheck_of_the_cited_ticket_still_confirms():
    case, root, ticket = _stored_case()
    _remediated(case, root)
    row = _recheck(case, ticket.evidence_id)
    assert row in fix_windows(case)[-1].confirmed_cause_rows
    assert _verdict(case) == ResolutionReadiness.READY


def test_the_bindable_rows_list_the_state_rows_before_the_cited_basis():
    """Before a remediation of the root nothing but the cited basis can
    confirm, so it is all that is listed; once one is recorded, the root's
    state rows lead."""
    case, root, ticket = _stored_case()
    assert subject_index(case).state_rows == {}
    _problem, cause = subject_index(case).bindable_rows()
    assert [e.evidence_id for e in cause] == [ticket.evidence_id]
    _remediated(case, root)
    _problem, cause = subject_index(case).bindable_rows()
    assert [e.evidence_id for e in cause] == [
        _eid("pool_log"),
        _eid("pool_metric"),
        ticket.evidence_id,
    ]
    assert subject_index(case).state_rows[_ROOT_ID] == {
        _eid("pool_log"),
        _eid("pool_metric"),
    }


def test_an_unbound_recheck_is_told_the_state_rows_and_the_basis():
    """A re-check naming the root's consequence (linked to a rung as well)
    binds to nothing; the feedback names what would: the root's state rows
    first, then the cited basis."""
    case, root, ticket = _stored_case()
    _remediated(case, root)
    consequence = _row("consequence", _CAUSAL, 4, "checkout pods restart")
    case.evidence.append(consequence)
    rung = CausalNode(
        node_id=_RUNG_ID,
        statement="the pool starves",
        node_type=NodeType.INTERMEDIATE,
        node_state=NodeState.VALIDATED,
        validation_method=ValidationMethod.EMPIRICAL,
        belief=0.9,
        actionable=False,
        generated_at_turn=3,
    )
    case.causal_nodes[_RUNG_ID] = rung
    case.causal_edges.append(
        CausalEdge(cause_node_id=root.node_id, effect_node_id=_RUNG_ID)
    )
    _link(root, consequence)
    _link(rung, consequence)
    row = _recheck(case, consequence.evidence_id)

    assert subject_index(case).subject(row) == SUBJECT_UNBOUND
    assert _verdict(case) == ResolutionReadiness.NEEDS_INFO
    meta: dict = {}
    assert _flag_unbound_post_fix_rows(case, meta)
    text = "\n".join(narrated(case, meta))
    assert (
        f"causal_absence rows: one of {_eid('pool_log')}, {_eid('pool_metric')} "
        f"(the root cause's state) or {ticket.evidence_id} (the cited basis of "
        "the root cause)."
    ) in text


def test_the_uncited_why_under_an_unkinded_fix_names_the_cited_basis_alone():
    """A state re-check under an unkinded fix is inside its window but cannot
    confirm there, so its why names only what can: the cited basis, never
    the row it just re-checked."""
    case, _root, ticket = _stored_case()
    _fix(case, 6, None, [])
    _gone(case)
    row = _recheck(case, _eid("pool_log"))
    assert recheck_texts(case) == [
        (
            row,
            "it re-checks a row that does not bind to the root cause; name one of "
            f"{ticket.evidence_id} (the cited basis)",
        )
    ]


def test_a_state_recheck_in_window_zero_is_told_it_confirms_nothing():
    """With no dated fix, a re-check of a state row binds to nothing and gets
    the unbound feedback naming the cited basis (#2557's line)."""
    case, _root, ticket = _stored_case()
    _gone(case)
    row = _recheck(case, _eid("pool_log"))
    assert subject_index(case).subject(row) == SUBJECT_UNBOUND
    metadata: dict = {}
    _flag_unbound_post_fix_rows(case, metadata)
    text = "\n".join(narrated(case, metadata))
    assert f"{row.evidence_id} confirm nothing" in text
    assert ticket.evidence_id in text and "the root's state" not in text


# ---------------------------------------------------------------------------
# 2. What a state row is not (S2): a row a rung or a deepened-past root shares
# ---------------------------------------------------------------------------


def test_a_row_also_linked_to_a_rung_is_no_state_row():
    case, root, _ticket = _stored_case()
    rung = CausalNode(
        node_id=_RUNG_ID,
        statement="the pool starves",
        node_type=NodeType.INTERMEDIATE,
        node_state=NodeState.VALIDATED,
        validation_method=ValidationMethod.EMPIRICAL,
        belief=0.9,
        actionable=False,
        generated_at_turn=3,
    )
    case.causal_nodes[_RUNG_ID] = rung
    _link(rung, case.evidence[1])  # pool_log
    _remediated(case, root)
    assert subject_index(case).state_rows[_ROOT_ID] == {_eid("pool_metric")}
    row = _recheck(case, _eid("pool_log"))
    assert subject_index(case).subject(row) == SUBJECT_UNBOUND
    assert _verdict(case) == ResolutionReadiness.NEEDS_INFO


@pytest.mark.parametrize("which", ["relief", "consequence"])
def test_the_approle_relief_and_consequence_stay_unbound(which):
    """#2557's stored case: the relief read-back and the login failure are each
    also linked to the deepened-past secret_id root, so neither is a state
    row of the final root, and a re-check of either still confirms nothing."""
    case, final, relief, login, ttl = _approle_mirror()
    _fix(case, 6, "remediation", [final.node_id])
    assert subject_index(case).state_rows[final.node_id] == {ttl.evidence_id}
    case.evidence.append(_row("gone_ar", _GONE, 7, "503s at 0.0/s"))
    row = _recheck(case, (relief if which == "relief" else login).evidence_id, 8)
    assert subject_index(case).subject(row) == SUBJECT_UNBOUND
    assert _verdict(case) == ResolutionReadiness.NEEDS_INFO


# ---------------------------------------------------------------------------
# 3. Where a state row binds (S3, S4)
# ---------------------------------------------------------------------------


def test_a_root_only_row_observed_at_the_fix_turn_does_not_confirm():
    """A read-back recorded with the fix (the relief's own result) is linked to
    the root alone, but its data is not from before the fix: a re-check of it
    stays in the window and confirms nothing (S3)."""
    case, root, _ticket = _stored_case()
    _fix(case, 6, "remediation", [root.node_id])
    readback = _row("readback", _CAUSAL, 6, "service active after the restart")
    case.evidence.append(readback)
    _link(root, readback, turn=6)
    _gone(case)
    row = _recheck(case, readback.evidence_id)
    window = fix_windows(case)[-1]
    assert row not in window.confirmed_cause_rows
    assert window.state != FIX_SUCCEEDED
    assert _verdict(case) == ResolutionReadiness.NEEDS_INFO


def test_an_interception_never_confirms_through_a_state_row():
    case, _root, _ticket = _stored_case()
    _fix(case, 6, "interception", [])
    _gone(case)
    _recheck(case, _eid("pool_log"))
    assert _verdict(case) == ResolutionReadiness.NEEDS_INFO


def test_a_fallen_root_a_cited_mechanism_re_produces_has_no_state_rows():
    """The fallen leg carries the root the case recorded as identified, so it
    can serve a root that fell (here REFUTED) whose standing ``false`` cites a
    mechanism. A state shown gone from such a root comes back: a re-check of
    its state row in a remediation of it confirms nothing (M1, #3382)."""
    case, root, _ticket = _stored_case()
    hold_by_mechanism(case, root, turn=5)
    root.node_state = NodeState.REFUTED
    assert subject_index(case).pool_roots == {root.node_id}, "premise: fallen"
    _remediated(case, root)
    row = _recheck(case, _eid("pool_log"))

    assert subject_index(case).subject(row) == SUBJECT_UNBOUND
    assert row not in fix_windows(case)[-1].confirmed_cause_rows
    assert _verdict(case) == ResolutionReadiness.NEEDS_INFO


def test_window_zero_never_confirms_through_a_state_row():
    """No dated fix: the state re-check may be a diagnosis-time exclusion."""
    case, _root, _ticket = _stored_case()
    _gone(case)
    _recheck(case, _eid("pool_log"))
    assert _verdict(case) == ResolutionReadiness.NEEDS_INFO


def test_an_unkinded_fix_never_confirms_through_a_state_row():
    case, _root, _ticket = _stored_case()
    _fix(case, 6, None, [])
    _gone(case)
    row = _recheck(case, _eid("pool_log"))
    assert row not in fix_windows(case)[-1].confirmed_cause_rows
    assert _verdict(case) == ResolutionReadiness.NEEDS_INFO


def test_a_fix_of_another_root_never_confirms_through_this_roots_state():
    case, _root, _ticket = _stored_case()
    other = CausalNode(
        node_id="cn_00000000338b",
        statement="the pgbouncer pool is too small",
        node_type=NodeType.ROOT,
        node_state=NodeState.CANDIDATE,
        validation_method=ValidationMethod.NONE,
        belief=0.3,
        actionable=True,
        generated_at_turn=3,
    )
    case.causal_nodes[other.node_id] = other
    _fix(case, 6, "remediation", [other.node_id])
    _gone(case)
    row = _recheck(case, _eid("pool_log"))
    assert row not in fix_windows(case)[-1].confirmed_cause_rows
    assert _verdict(case) == ResolutionReadiness.NEEDS_INFO


# ---------------------------------------------------------------------------
# 4. A state re-check can still fail the fix
# ---------------------------------------------------------------------------


def test_a_state_recheck_then_the_problem_seen_again_fails_the_window():
    case, root, _ticket = _stored_case()
    _fix(case, 6, "remediation", [root.node_id])
    _recheck(case, _eid("pool_log"))
    case.evidence.append(
        _row("again", _PRESENT, 8, "checkout returns 503 again", rechecks=VERIFYING_ID)
    )
    case.current_turn = 8
    window = fix_windows(case)[-1]
    assert window.state == FIX_FAILED
    assert window.disconfirms_cause
    assert _verdict(case) == ResolutionReadiness.NEEDS_INFO


def test_the_residual_a_root_only_relief_row_before_the_fix_binds():
    """INV-48's residual for #3382: nothing judges what a row says, so a relief
    read-back linked to the root alone and observed before the remediation
    is one of its state rows, and a re-check of it confirms, as ruled."""
    case, root, _ticket = _stored_case()
    readback = _row("early_readback", _CAUSAL, 5, "service active after a restart")
    case.evidence.append(readback)
    _link(root, readback, turn=5)
    _remediated(case, root)
    row = _recheck(case, readback.evidence_id)
    assert row in fix_windows(case)[-1].confirmed_cause_rows
    assert _verdict(case) == ResolutionReadiness.READY


def test_a_state_confirmation_reaches_the_record_lines_and_the_stamp():
    """Past READY, the readers of a confirmed row bind it the same way: the
    offer's record line names the root, and the confirm-stamp at the RESOLVED
    handshake links the row to it."""
    case, root, _ticket = _stored_case()
    _remediated(case, root)
    row = _recheck(case, _eid("pool_log"))
    assert _verdict(case) == ResolutionReadiness.READY, "premise"
    assert subject_index(case).addresses(row, {root.node_id})
    lines = resolution_record_lines(case)
    assert root.statement[:40] in lines and "no root cause on record" not in lines
    assert confirm_root_from_resolution_absence(case)
    assert row.evidence_id in {
        link.evidence_id
        for link in root.evidence_links
        if link.stance == EvidenceStance.SUPPORTS
    }


def test_a_readback_of_an_earlier_fix_is_no_state_row():
    """Two remediations of the root, at 6 and 10. A root-only row observed at
    7 is the first fix's read-back: no state row for either fix (S3 dates a
    state row before the root's FIRST fix), so a re-check of it confirms
    nothing."""
    case, root, _ticket = _stored_case()
    _fix(case, 6, "remediation", [root.node_id])
    between = _row("between", _CAUSAL, 7, "unit reloaded after the first edit")
    case.evidence.append(between)
    _link(root, between, turn=7)
    _gone(case, turn=8)
    row = _recheck(case, between.evidence_id, turn=8)
    _fix(case, 10, "remediation", [root.node_id])
    case.current_turn = 10
    assert between.evidence_id not in subject_index(case).state_rows[root.node_id]
    for window in fix_windows(case)[1:]:
        assert row not in window.confirmed_cause_rows


def test_a_fix_of_a_cluster_sibling_never_confirms_through_this_roots_state():
    """Two pool roots of one cause (a duplicate emission), each its own
    hypothesis. A remediation targets the sibling only: a re-check of a row
    linked to this root alone confirms nothing, since the fix never ran
    against it (S4: a state row binds to its own root, never through the
    cluster)."""
    case, root, _ticket = _stored_case()
    hyp = next(iter(case.hypotheses.values()))
    sibling = root.model_copy(deep=True)
    sibling.node_id = "cn_00000000sibl"
    case.causal_nodes[sibling.node_id] = sibling
    twin = hyp.model_copy(deep=True)
    twin.hypothesis_id = "hyp_0000000sibl"
    twin.root_node_id = sibling.node_id
    case.hypotheses[twin.hypothesis_id] = twin
    own = _row("own", _CAUSAL, 4, "max_connections = 20 in postgresql.conf")
    case.evidence.append(own)
    _link(root, own)
    _recompute_at(case, 5)
    assert subject_index(case).pool_roots == {root.node_id, sibling.node_id}
    _fix(case, 6, "remediation", [sibling.node_id])
    _gone(case)
    row = _recheck(case, own.evidence_id)
    assert subject_index(case).subject(row) == SUBJECT_UNBOUND
    assert row not in fix_windows(case)[-1].confirmed_cause_rows
    # Once a later fix targets this root, its state rows exist, and the
    # sibling's window still does not read them.
    _fix(case, 9, "remediation", [root.node_id])
    case.current_turn = 9
    assert own.evidence_id in subject_index(case).state_rows[root.node_id]
    sibling_window = next(w for w in fix_windows(case) if w.fix_turn == 6)
    assert row not in sibling_window.confirmed_cause_rows


def test_the_short_list_never_cuts_the_cited_basis_away():
    """Five or more state rows still leave room for the cited basis, the rows
    that confirm wherever state rows cannot."""
    state = [f"s{i}" for i in range(6)]
    assert cause_row_shortlist(state, ["c1", "c2", "c3"]) == (
        ["s0", "s1", "s2"],
        ["c1", "c2"],
    )
    assert cause_row_shortlist(state, []) == (state[:5], [])
    assert cause_row_shortlist(["s0"], ["c1", "c2", "c3", "c4", "c5"]) == (
        ["s0"],
        ["c1", "c2", "c3", "c4"],
    )


def test_an_unkinded_window_before_a_remediation_never_reads_state_rows():
    """An unkinded fix at 6, a state re-check at 7, then a remediation of the
    root at 9: the root now has state rows, and the unkinded window still
    reads the cited basis alone."""
    case, root, _ticket = _stored_case()
    _fix(case, 6, None, [])
    _gone(case)
    row = _recheck(case, _eid("pool_log"))
    _fix(case, 9, "remediation", [root.node_id])
    case.current_turn = 9
    assert _eid("pool_log") in subject_index(case).state_rows[root.node_id]
    unkinded = next(w for w in fix_windows(case) if w.fix_turn == 6)
    assert row not in unkinded.confirmed_cause_rows


@pytest.mark.parametrize("newer", ["unkinded", "another_root"])
def test_a_confirmed_window_stays_confirmed_when_a_newer_fix_lands(newer):
    """A state re-check confirmed the remediation at 6. A newer fix at 9,
    unkinded or of another root and not yet observed, leaves that window the
    confirming one: the row still binds, readiness stays READY, and the lists
    stop naming state rows a new re-check could not confirm through."""
    case, root, ticket = _stored_case()
    _remediated(case, root)
    row = _recheck(case, _eid("pool_log"))
    assert _verdict(case) == ResolutionReadiness.READY, "premise"
    if newer == "unkinded":
        _fix(case, 9, None, [])
    else:
        _fix(case, 9, "remediation", ["cn_000000000other"])
    case.current_turn = 9
    assert subject_index(case).subject(row) == SUBJECT_CAUSE
    assert _verdict(case) == ResolutionReadiness.READY
    _problem, cause = subject_index(case).bindable_rows()
    assert [e.evidence_id for e in cause] == [ticket.evidence_id]


@pytest.mark.parametrize("newer", ["unkinded", "another_root"])
def test_a_state_recheck_after_a_newer_fix_is_told_it_confirms_nothing(newer):
    """A remediation of the root at 6, then a newer fix at 9, unkinded or of
    another root. A re-check at 10 naming the root's state row lies in no
    remediation window of the root, so it binds to nothing and the unbound
    feedback names it (as main told a re-check of any row
    that cannot confirm)."""
    case, root, ticket = _stored_case()
    _remediated(case, root)
    if newer == "unkinded":
        _fix(case, 9, None, [])
    else:
        _fix(case, 9, "remediation", ["cn_000000000other"])
    late = _recheck(case, _eid("pool_metric"), turn=10, label="late")
    assert subject_index(case).subject(late) == SUBJECT_UNBOUND
    # An unkinded window binds it by its links, and its why names only the
    # cited basis, never the state row just re-checked.
    for row, why in recheck_texts(case):
        if row is late:
            assert _eid("pool_metric") not in why and ticket.evidence_id in why
    metadata: dict = {}
    _flag_unbound_post_fix_rows(case, metadata)
    assert any(f"{late.evidence_id}" in line for line in narrated(case, metadata))


# ---------------------------------------------------------------------------
# 4. Every reader of a re-check agrees: one seam (``recheck_targets``)
# ---------------------------------------------------------------------------


def _two_causes():
    """Root R (the base fixture, its state rows pool_log and pool_metric) and
    a distinct root A with its own two supports, whose verdict cites
    pool_metric: a row cited by A and a state row of R."""
    case, r, _ticket = _stored_case()
    hyp = next(iter(case.hypotheses.values()))
    a = r.model_copy(deep=True)
    a.node_id = "cn_0000000000aa"
    a.statement = "the checkout pool size was raised without a matching limit"
    a.evidence_links = []
    for label, turn, text in (
        ("a1", 3, "checkout config pool_size=40 since the deploy"),
        ("a2", 4, "deploy diff raises pool_size from 10 to 40"),
    ):
        row = _row(label, _CAUSAL, turn, text)
        case.evidence.append(row)
        _link(a, row)
    a.metadata = dict(terminal_verdict(_eid("pool_metric")))
    case.causal_nodes[a.node_id] = a
    other = hyp.model_copy(deep=True)
    other.hypothesis_id = "hyp_00000000aa"
    other.root_node_id = a.node_id
    case.hypotheses[other.hypothesis_id] = other
    _recompute_at(case, 5)
    assert subject_index(case).pool_roots == {r.node_id, a.node_id}, "premise"
    return case, r, a


def test_a_row_cited_by_one_root_and_state_of_another_binds_to_the_citer_alone():
    """R remediated at 6, A at 9, pool_metric re-checked at 10: outside every
    remediation window of R, so it binds by A's citation alone, and no reader
    (the confirm-stamp's ``addresses``, the record lines' grouping) credits R."""
    case, r, a = _two_causes()
    _fix(case, 6, "remediation", [r.node_id])
    _fix(case, 9, "remediation", [a.node_id])
    _gone(case, turn=10)
    row = _recheck(case, _eid("pool_metric"), turn=10)
    subjects = subject_index(case)
    assert subjects.recheck_targets(row) == {a.node_id}
    assert subjects.subject(row) == SUBJECT_CAUSE
    assert subjects.addresses(row, {a.node_id})
    assert not subjects.addresses(row, {r.node_id})


def _shapes():
    """The fix shapes a re-check can fall in, on the stored case."""

    def remediated():
        case, root, _t = _stored_case()
        _fix(case, 6, "remediation", [root.node_id])
        return case

    def unkinded_then_remediated():
        case, root, _t = _stored_case()
        _fix(case, 6, None, [])
        _fix(case, 9, "remediation", [root.node_id])
        return case

    def remediated_then_unkinded():
        case, root, _t = _stored_case()
        _fix(case, 6, "remediation", [root.node_id])
        _fix(case, 9, None, [])
        return case

    def remediated_then_interception():
        case, root, _t = _stored_case()
        _fix(case, 6, "remediation", [root.node_id])
        _fix(case, 9, "interception", [])
        return case

    def two_remediations():
        case, root, _t = _stored_case()
        _fix(case, 6, "remediation", [root.node_id])
        _fix(case, 9, "remediation", [root.node_id])
        return case

    def two_causes():
        case, r, a = _two_causes()
        _fix(case, 6, "remediation", [r.node_id])
        _fix(case, 9, "remediation", [a.node_id])
        return case

    def window_zero():
        case, _root, _t = _stored_case()
        return case

    return [
        remediated,
        unkinded_then_remediated,
        remediated_then_unkinded,
        remediated_then_interception,
        two_remediations,
        two_causes,
        window_zero,
    ]


@pytest.mark.parametrize("shape", _shapes(), ids=lambda f: f.__name__)
def test_every_reader_of_a_recheck_agrees(shape):
    """A synthetic re-check of every row the case holds, at every window's
    first and last turn and one past it: the subject, ``addresses`` over the
    pool and ``recheck_targets`` agree (P1); a kinded window confirms exactly
    the re-checks it holds that bind against its own targets (P2); no row is
    both cause-bound and reported unbound (P4)."""
    case = shape()
    named = [
        e
        for e in case.evidence
        if e.category not in (_CAUSE_GONE, _GONE) and e.evidence_id != VERIFYING_ID
    ]
    turns = sorted({4, 5, 6, 7, 8, 9, 10, 11})
    rechecks = [
        _row(
            f"x_{e.evidence_id}_{t}",
            _CAUSE_GONE,
            t,
            "re-checked",
            rechecks=e.evidence_id,
        )
        for e in named
        for t in turns
    ]
    case.evidence.extend(rechecks)
    case.current_turn = max(turns)
    subjects = subject_index(case)
    pool = subjects.pool_roots
    for row in rechecks:
        targets = subjects.recheck_targets(row)
        cause = subjects.subject(row) == SUBJECT_CAUSE
        assert cause == bool(targets), row.evidence_id
        if pool:
            assert cause == subjects.addresses(row, pool), row.evidence_id
    for window in fix_windows(case, subjects):
        if window.kind != "remediation":
            continue
        own = pool & set(window.targets)
        for row in rechecks:
            expected = window.holds(subjects.observed(row)) and bool(
                subjects.recheck_targets(row, roots=own, cited=True)
            )
            assert (row in window.confirmed_cause_rows) == expected, row.evidence_id
    windows = carried_fix_windows(case, subjects)
    unbound = {
        u.row.evidence_id for u in unbound_post_fix_rows(case, subjects, windows)
    }
    for row in rechecks:
        if subjects.subject(row) == SUBJECT_CAUSE:
            assert row.evidence_id not in unbound, row.evidence_id
    confirming = confirming_window(case, windows=windows, subjects=subjects)
    confirmed = (
        {e.evidence_id for e in confirming.confirmed_cause_rows}
        if confirming
        else set()
    )
    for row, why in cause_recheck_status(case, subjects=subjects, windows=windows):
        if row.evidence_id in confirmed:
            assert why is None or why.reason != RecheckReason.UNCITED, row.evidence_id


def test_a_state_confirmation_of_one_root_is_never_credited_to_a_root_citing_it():
    """pool_metric is a state row of R and cited by A. R is remediated at 6
    and pool_metric re-checked gone at 7: the row confirms R's window through
    R's state. Read as that window reads it, it re-observes R alone, so the
    confirm-stamp's ``addresses`` never credits A."""
    case, r, a = _two_causes()
    _fix(case, 6, "remediation", [r.node_id])
    _gone(case, turn=7)
    row = _recheck(case, _eid("pool_metric"), turn=7)
    subjects = subject_index(case)
    window = fix_windows(case, subjects)[-1]
    assert row in window.confirmed_cause_rows, "premise: R's state confirms"
    assert subjects.window_targets(row, window) == {r.node_id}
    assert subjects.addresses(row, {r.node_id}, window=window)
    assert not subjects.addresses(row, {a.node_id}, window=window)
    # The record line names R alone, as the stamp reads it, once a cause
    # leg stands (forced here: two distinct causes hold one open).
    case.progress.cause_state = CauseState.IDENTIFIED
    case.progress.cause_identification_contested = False
    case.progress.cause_identification_held_open = False
    lines = resolution_record_lines(case)
    assert r.statement[:30] in lines and a.statement[:30] not in lines


def test_a_failed_fix_of_one_root_is_never_blamed_on_a_root_citing_its_state():
    """As above, then the problem seen again at 8: the failure is R's fix
    (M6 reads it as R's), never a fix of A, which was never fixed."""
    case, r, a = _two_causes()
    _fix(case, 6, "remediation", [r.node_id])
    _recheck(case, _eid("pool_metric"), turn=7)
    case.evidence.append(
        _row("again", _PRESENT, 8, "503s again", rechecks=VERIFYING_ID)
    )
    case.current_turn = 8
    assert failed_fix_of(case, case.hypotheses[_HYP_ID]) is not None, "premise"
    assert failed_fix_of(case, case.hypotheses["hyp_00000000aa"]) is None


def test_same_turn_state_rows_list_in_case_order():
    """Rows from one upload share a turn: the lists order them as the case
    holds them, never by hash order."""
    case, root, _ticket = _stored_case()
    extra = [_row(f"same_{i}", _CAUSAL, 3, f"unit file line {i}") for i in range(4)]
    for row in extra:
        case.evidence.append(row)
        _link(root, row)
    _remediated(case, root)
    listed = [e.evidence_id for e in subject_index(case).state_basis_rows()]
    in_case = [e.evidence_id for e in case.evidence if e.evidence_id in listed]
    in_case.sort(
        key=lambda i: next(
            e.collected_at_turn for e in case.evidence if e.evidence_id == i
        )
    )
    assert listed == in_case
