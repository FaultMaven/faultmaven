"""M1's terminal clause: a cause is identified, concluded and resolved only at a
root its hypothesis marked terminal (#2036).

The engine used to identify the cause as soon as the deepest emitted root
validated. A validated root proves the cause holds and produces D (R7 clause
a), not that nothing the user controls produces it in turn (clause b), so the
model concluded at an expired credential. Separately, a resolution was READY on
any causal_absence row, even with no cause identified at all, so a renewed
issuer read as "the cause removed".

These pins hold the one definition ("the cause" = a validated root marked
terminal) at each place the engine decides it:

- identification (``cause_state``) and the backstop legs;
- the conclusion mirror;
- the cause leg of a resolution (a row counts only once the case's cause is
  posited, and none while the cause is held open);
- the confirmation stamp;
- the verdict's transport onto the root its entry named;
- what the model is told while held.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from faultmaven.core.investigation.causal_graph.rcc import (
    retract_stale_engine_rcc,
    synthesize_rcc_from_validated_root,
)
from faultmaven.core.investigation.cause_assurance import (
    cause_elimination_rows,
    confirm_root_from_resolution_absence,
)
from faultmaven.core.investigation.cause_identification import (
    cause_identification_leg,
)
from faultmaven.core.investigation.milestone_engine.cause_state import (
    _recompute_cause_state_from_chain,
)
from faultmaven.core.investigation.milestone_engine.chain_emission import (
    _apply_chain_emission,
    record_root_verdict,
)
from faultmaven.core.investigation.milestone_engine.response_application import (
    WHY_OPEN_DOWNGRADE_REASON,
)
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    _withdraw_unlicensed_solution_offers,
)
from faultmaven.core.investigation.prompts.context_builder.causal_graph_block import (
    _build_causal_graph_block,
)
from faultmaven.core.investigation.root_position import deepened_past_root_ids
from faultmaven.core.investigation.schemas import (
    CausalNodeToAdd,
    HypothesisToAdd,
    HypothesisUpdate,
)
from faultmaven.core.investigation.terminal_transitions import (
    ResolutionReadiness,
    assess_resolution_readiness,
)
from faultmaven.modules.case.contracts import (
    CausalEdge,
    CauseState,
    ConfidenceLevel,
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
    HypothesisCategory,
    HypothesisState,
    InvestigationActionType,
    NodeState,
    NodeType,
    ProblemStatus,
    ProposedAction,
    RootCauseConclusion,
    WorkingConclusion,
)
from tests.unit.core.investigation.bound_rows import (
    VERIFYING_ID,
    bound_evidence,
    ensure_subjects,
)
from tests.unit.core.investigation.narrated import narrated
from tests.unit.core.investigation.test_cause_leg_state_rows_3382 import (
    _fix as _state_fix,
)
from tests.unit.core.investigation.test_chain_cause_state import (
    _FILE_ID,
    _chain_case,
    _eid,
    _root,
)

pytestmark = pytest.mark.unit


def _open_chain_case():
    """A root validated on two independent supports whose why is open: a row
    shows the secret_id's fixed TTL with no rotation job, and the root's
    verdict cites it (``root_terminal`` false, #3382)."""
    case, root, hyp = _no_verdict_chain_case()
    root.record_root_terminal(False, [_basis_row(case, 1, "mechanism")], 3)
    return case, root, hyp


def _no_verdict_chain_case():
    """A root validated on two independent supports whose hypothesis has given
    no why-stopping verdict."""
    case, root, hyp = _chain_case()
    root.metadata.clear()
    return case, root, hyp


def _basis_row(case, turn: int, label: str = "basis") -> str:
    """A causal_evidence row recorded at ``turn``, for a verdict to cite (D6)."""
    row = Evidence(
        evidence_id=_eid(f"{label}-{turn}"),
        summary="secret_id issued by hand with a fixed TTL; no rotation job",
        primary_purpose="diagnosis",
        category=EvidenceCategory.CAUSAL_EVIDENCE,
        source_type=EvidenceSourceType.LOGS,
        source_file_id=_FILE_ID,
        collected_by="llm",
        collected_at_turn=turn,
        collected_at=datetime.now(UTC),
    )
    case.evidence.append(row)
    return row.evidence_id


def _absence(category: EvidenceCategory, turn: int, summary: str) -> Evidence:
    """A post-fix row naming what it re-checks (#1906 D1): the chain root's
    own support, or the row that showed the problem."""
    return bound_evidence(
        category,
        turn=turn,
        evidence_id=_eid(f"{category.value}-{turn}-{summary}"),
        rechecks=(
            _eid("ev_root_support")
            if category == EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE
            else VERIFYING_ID
        ),
        summary=summary,
        primary_purpose="post-fix check",
        collected_by="user",
        source_file_id=_FILE_ID,
    )


def _renewal_rows(case, turn: int) -> None:
    """What the #2036 runs recorded after a renewed credential: the issuer and
    the certificate seen back, and the reported 503s gone."""
    ensure_subjects(case)
    case.evidence += [
        _absence(
            EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE,
            turn,
            "vault-pki ClusterIssuer Ready=True again; client certificate renewed",
        ),
        _absence(
            EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE,
            turn,
            "api-gateway calls to user-service return 200; no certificate_expired",
        ),
    ]


# ---------------------------------------------------------------------------
# Identification
# ---------------------------------------------------------------------------


def test_a_validated_root_whose_why_is_open_is_held():
    case, root, hyp = _open_chain_case()
    _recompute_cause_state_from_chain(case)
    assert root.node_state.value == "validated"
    assert case.progress.cause_state == CauseState.CANDIDATES
    assert case.progress.cause_identification_held_open is True
    # No conclusion names an open root as the root cause...
    assert case.root_cause_conclusion is None
    # ...but the cause still holds: its hypothesis reads VALIDATED (#695).
    assert hyp.state == HypothesisState.VALIDATED


def test_a_validated_root_with_no_verdict_is_identified():
    """#3382: an origin no row shows is a follow-up, never a hold. Only a
    cited mechanism holds a validated root."""
    case, root, _hyp = _no_verdict_chain_case()
    _recompute_cause_state_from_chain(case)
    assert root.root_terminal is None
    assert case.progress.cause_state == CauseState.IDENTIFIED
    assert case.progress.cause_identification_held_open is False
    assert case.root_cause_conclusion is not None


def test_an_uncited_not_terminal_holds_nothing():
    """A ``false`` stored with no cited row reads as no verdict: a hold is a
    claim about the user's system, so it rests on a row (#3382)."""
    case, root, _hyp = _no_verdict_chain_case()
    root.metadata["root_terminal"] = False
    assert root.root_terminal is None and not root.re_produced
    _recompute_cause_state_from_chain(case)
    assert case.progress.cause_state == CauseState.IDENTIFIED


def test_the_same_rows_resolve_a_root_with_no_verdict():
    """#3382: the renewal rows that a held root refuses confirm a root no
    mechanism holds, once its fix is registered: with no cited basis, a
    re-check binds through the root's own state rows, in the window of a
    remediation of it (#3383)."""
    case, root, _hyp = _no_verdict_chain_case()
    _recompute_cause_state_from_chain(case)
    fix_turn = case.current_turn + 1
    _state_fix(case, fix_turn, "remediation", [root.node_id])
    _renewal_rows(case, turn=fix_turn + 1)
    case.current_turn = fix_turn + 1
    assert cause_elimination_rows(case)
    assert assess_resolution_readiness(case).verdict == ResolutionReadiness.READY


def test_marking_the_root_terminal_identifies_it():
    case, root, _hyp = _open_chain_case()
    root.record_root_terminal(True, [_eid("ev_root_support")], case.current_turn)
    _recompute_cause_state_from_chain(case)
    assert case.progress.cause_state == CauseState.IDENTIFIED
    assert case.progress.cause_identification_held_open is False
    assert case.root_cause_conclusion is not None


def test_the_mirror_names_only_a_terminal_root():
    """At the mirror's own boundary: it has callers besides the recompute, so
    the recompute's hold does not cover it."""
    case, root, _hyp = _open_chain_case()
    _recompute_cause_state_from_chain(case)
    assert synthesize_rcc_from_validated_root(case) is False
    assert case.root_cause_conclusion is None

    # A mirror minted while the root was marked terminal is retracted when the
    # verdict is withdrawn.
    root.record_root_terminal(True, [_eid("ev_root_support")], case.current_turn)
    assert synthesize_rcc_from_validated_root(case) is True
    root.record_root_terminal(
        False, [_basis_row(case, case.current_turn, "job")], case.current_turn
    )
    assert retract_stale_engine_rcc(case) is True
    assert case.root_cause_conclusion is None


def test_a_root_marked_not_terminal_stays_held():
    case, root, _hyp = _no_verdict_chain_case()
    root.record_root_terminal(False, [_basis_row(case, 5, "job")], 5)
    _recompute_cause_state_from_chain(case)
    assert case.progress.cause_state == CauseState.CANDIDATES
    assert case.progress.cause_identification_held_open is True


def test_no_backstop_names_a_held_cause_as_known():
    """A conclusion or a likelihood naming the open root would assert as the
    root what the chain says is not yet the root."""
    case, _root_node, hyp = _open_chain_case()
    _recompute_cause_state_from_chain(case)
    case.root_cause_conclusion = RootCauseConclusion(
        root_cause="the AppRole secret_id expired",
        mechanism="the issuer cannot log in to Vault",
        confidence_level=ConfidenceLevel.VERIFIED,
        likelihood=0.9,
    )
    case.working_conclusion = WorkingConclusion(
        statement=hyp.statement, reasoning="r", likelihood=0.9
    )
    assert cause_identification_leg(case) is None


# ---------------------------------------------------------------------------
# The cause leg of a resolution
# ---------------------------------------------------------------------------


def test_a_held_case_does_not_resolve_on_a_renewal():
    case, _root_node, _hyp = _open_chain_case()
    _recompute_cause_state_from_chain(case)
    _renewal_rows(case, turn=case.current_turn)
    assert cause_elimination_rows(case) == []
    assert assess_resolution_readiness(case).verdict != ResolutionReadiness.READY


def test_the_same_rows_resolve_a_terminal_root():
    """The contrast: with the root marked terminal, the same rows confirm."""
    case, root, _hyp = _open_chain_case()
    root.record_root_terminal(True, [_eid("ev_root_support")], case.current_turn)
    _recompute_cause_state_from_chain(case)
    _renewal_rows(case, turn=case.current_turn)
    assert cause_elimination_rows(case)
    assert assess_resolution_readiness(case).verdict == ResolutionReadiness.READY


def test_rows_from_before_the_cause_was_posited_do_not_confirm_it():
    """The deepened chain: a renewal at turn 5, under the expiry, then the
    hypothesis re-rooted at turn 7 onto what produced it. The turn-5 rows
    observed the renewal, not the deeper cause removed."""
    case, old_root, hyp = _chain_case()
    _renewal_rows(case, turn=5)
    deeper = _root(
        "cn_000000000002",
        support_labels=["ev_root_support", "ev_root_support_b"],
        statement="nothing rotates the secret_id",
    )
    deeper.metadata["root_attached_turn"] = 7
    case.causal_nodes[deeper.node_id] = deeper
    case.causal_edges.append(
        CausalEdge(cause_node_id=deeper.node_id, effect_node_id=old_root.node_id)
    )
    hyp.root_node_id = deeper.node_id
    case.current_turn = 8
    _recompute_cause_state_from_chain(case)
    assert case.progress.cause_state == CauseState.IDENTIFIED
    assert cause_elimination_rows(case) == []

    _renewal_rows(case, turn=8)
    assert [e.collected_at_turn for e in cause_elimination_rows(case)] == [8]


def test_with_no_rooted_hypothesis_every_row_counts():
    """With no hypothesis rooted on the cause, no turn bounds the cause leg:
    an out-of-band fix still resolves on the output of the checks. The root
    itself stays identified, the cause the rows name (#1906 D1)."""
    case, root_node, hyp = _chain_case()
    root_node.node_state = NodeState.VALIDATED
    hyp.root_node_id = None
    case.progress.cause_identification_held_open = False
    _renewal_rows(case, turn=2)
    assert cause_elimination_rows(case)


# ---------------------------------------------------------------------------
# The confirmation stamp
# ---------------------------------------------------------------------------


def test_the_stamp_never_confirms_an_open_root():
    case, root, _hyp = _open_chain_case()
    _recompute_cause_state_from_chain(case)
    case.progress.cause_identification_held_open = False  # stamp's own check
    _renewal_rows(case, turn=case.current_turn)
    assert confirm_root_from_resolution_absence(case) is False

    root.record_root_terminal(True, [_eid("ev_root_support")], case.current_turn)
    assert confirm_root_from_resolution_absence(case) is True


# ---------------------------------------------------------------------------
# The verdict lands on the root its entry named
# ---------------------------------------------------------------------------


def _emission_case():
    from tests.unit.core.investigation.test_chain_emission_wiring import (
        _case as emission_case,
    )
    from tests.unit.core.investigation.test_chain_emission_wiring import _hyp

    case = emission_case()
    hyp = _hyp()
    case.hypotheses = {hyp.hypothesis_id: hyp}
    return case, hyp


def _emit(case, hyp, *, nodes, ref, entry, created):
    entry.root_node_ref = ref  # the ref travels on the entry, as on the wire
    metadata = {
        "hypotheses_generated": [hyp.hypothesis_id] if created else [],
        "hyp_root_refs": {hyp.hypothesis_id: ref} if ref else {},
    }
    record_root_verdict(metadata, hyp.hypothesis_id, entry)
    _apply_chain_emission(
        case,
        SimpleNamespace(
            causal_nodes_to_add=nodes, causal_edges_to_add=[], node_evidence_links=[]
        ),
        metadata,
    )


def _node(statement, produces):
    return SimpleNamespace(
        statement=statement, node_type=NodeType.ROOT, produces=produces, and_group=None
    )


def test_a_verdict_lands_on_the_root_its_entry_named():
    case, hyp = _emission_case()
    _emit(
        case,
        hyp,
        nodes=[_node("the AppRole secret_id expired", "D")],
        ref="new_index_0",
        entry=SimpleNamespace(
            root_is_terminal=False,
            terminal_basis_evidence_ids=[_basis_row(case, 1, "mechanism")],
        ),
        created=True,
    )
    root = case.causal_nodes[hyp.root_node_id]
    assert root.root_terminal is False

    # A verdict-only update applies to the hypothesis's current root, on a
    # later turn: a true lifts a cited false only on a row recorded after it.
    case.current_turn += 1
    basis = _basis_row(case, case.current_turn)
    _emit(
        case,
        hyp,
        nodes=[],
        ref=None,
        entry=SimpleNamespace(
            root_is_terminal=True, terminal_basis_evidence_ids=[basis]
        ),
        created=False,
    )
    assert root.root_terminal is True
    assert root.metadata["root_terminal_evidence_ids"] == [basis]


def test_a_verdict_sent_with_a_declined_re_root_is_dropped():
    """The engine keeps the old root when the new chain does not reach D; the
    verdict described the new root, so it must not land on the old one."""
    case, hyp = _emission_case()
    _emit(
        case,
        hyp,
        nodes=[_node("the AppRole secret_id expired", "D")],
        ref="new_index_0",
        entry=SimpleNamespace(root_is_terminal=None),
        created=True,
    )
    old_root = case.causal_nodes[hyp.root_node_id]
    _emit(
        case,
        hyp,
        nodes=[_node("nothing rotates the secret_id", None)],  # reaches nothing
        ref="new_index_0",
        entry=SimpleNamespace(
            root_is_terminal=True,
            terminal_basis_evidence_ids=[_basis_row(case, case.current_turn)],
        ),
        created=False,
    )
    assert hyp.root_node_id == old_root.node_id
    assert old_root.root_terminal is None


def test_re_rooting_stamps_when_the_cause_was_posited():
    """Re-rooting onto an OLDER node (a standing orphan) dates the cause from
    the re-root, not from when the node was first emitted."""
    case, hyp = _emission_case()
    _emit(
        case,
        hyp,
        nodes=[_node("the AppRole secret_id expired", "D")],
        ref="new_index_0",
        entry=SimpleNamespace(root_is_terminal=None),
        created=True,
    )
    old_root_id = hyp.root_node_id
    orphan = _root("cn_00000000000f", statement="nothing rotates the secret_id")
    orphan.generated_at_turn = 2
    case.causal_nodes[orphan.node_id] = orphan
    case.causal_edges.append(
        CausalEdge(cause_node_id=orphan.node_id, effect_node_id=old_root_id)
    )
    case.current_turn = 7
    _emit(
        case, hyp, nodes=[], ref=orphan.node_id, entry=SimpleNamespace(), created=False
    )
    assert hyp.root_node_id == orphan.node_id
    assert orphan.root_attached_turn == 7


# ---------------------------------------------------------------------------
# What the model is told while held
# ---------------------------------------------------------------------------


def test_the_graph_asks_the_why_on_a_held_root():
    case, root, _hyp = _open_chain_case()
    _recompute_cause_state_from_chain(case)
    line = next(
        line
        for line in _build_causal_graph_block(case).splitlines()
        if root.node_id in line
    )
    assert "its WHY is open (ROOT-CAUSE TEST, clause b)" in line
    assert "RE-ROOT this hypothesis onto that mechanism" in line


def test_m5_recovery_names_the_why_when_the_cause_is_held():
    assert len(WHY_OPEN_DOWNGRADE_REASON) <= 500  # ProposedAction.downgrade_reason
    assert "ROOT-CAUSE TEST, clause b" in WHY_OPEN_DOWNGRADE_REASON
    assert "WORKAROUND" in WHY_OPEN_DOWNGRADE_REASON
    # A user who already ran it reports it by the cue, not by a mitigation
    # (#3039 re-run: mitigation_accepted cannot name a downgraded fix).
    assert "if they have, report it as IF_CARRIED_OUT says" in (
        WHY_OPEN_DOWNGRADE_REASON
    )

    case, _root_node, hyp = _open_chain_case()
    _recompute_cause_state_from_chain(case)
    case.working_conclusion = WorkingConclusion(
        statement=hyp.statement, reasoning="r", likelihood=0.9
    )
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.SOLUTION,
            description="generate a fresh secret_id",
            proposed_in_turn=case.current_turn,
        )
    )
    metadata: dict = {}
    assert _withdraw_unlicensed_solution_offers(case, metadata=metadata) == 1
    assert "a mechanism that produces its state again (ROOT-CAUSE TEST" in (
        "\n".join(narrated(case, metadata))
    )


# ---------------------------------------------------------------------------
# Through the real apply path (the update channel, the hold's breadth, the
# orphan pass, the bound's preferences, M5 at proposal time)
# ---------------------------------------------------------------------------


def _engine():
    from faultmaven.core.investigation.hypothesis_manager import HypothesisManager
    from tests.unit.core.investigation.test_m5_recovery_1679 import _make_engine

    eng = _make_engine()
    eng.deps.hypothesis_manager = HypothesisManager()  # for hypotheses_to_add
    return eng


def _turn(case, **fields):
    import asyncio

    from tests.unit.core.investigation.test_m5_recovery_1679 import _meta, _Updates

    asyncio.run(
        _engine().responses._apply_investigation_updates(
            case, _Updates(**fields), _meta()
        )
    )


def test_a_verdict_only_update_lands_on_the_hypothesis_root():
    """D6 is a floor: the root's own support, recorded since it was posited,
    qualifies as the cited basis."""
    case, root, hyp = _no_verdict_chain_case()
    support = _eid("ev_root_support")
    _turn(
        case,
        hypotheses_to_update=[
            HypothesisUpdate(
                hypothesis_id=hyp.hypothesis_id,
                root_is_terminal=True,
                terminal_basis_evidence_ids=[support],
            )
        ],
    )
    assert root.root_terminal is True
    assert root.metadata["root_terminal_evidence_ids"] == [support]
    assert case.progress.cause_state == CauseState.IDENTIFIED


def test_a_re_root_update_carries_its_verdict_to_the_new_root():
    """The deepen turn: the verdict lands on the new root, the root deepened
    past is a rung while the chain stands (its cited hold kept, #3382), and
    the new root is dated from this turn."""
    case, old_root, hyp = _open_chain_case()
    case.current_turn = 7
    basis = _basis_row(case, 7)
    _turn(
        case,
        causal_nodes_to_add=[
            CausalNodeToAdd(
                statement="nothing rotates the secret_id",
                node_type="root",
                produces=old_root.node_id,
            )
        ],
        hypotheses_to_update=[
            HypothesisUpdate(
                hypothesis_id=hyp.hypothesis_id,
                root_node_ref="new_index_0",
                root_is_terminal=True,
                terminal_basis_evidence_ids=[basis],
            )
        ],
    )
    new_root = case.causal_nodes[hyp.root_node_id]
    assert new_root.node_id != old_root.node_id
    assert new_root.root_terminal is True
    assert new_root.root_attached_turn == 7
    assert old_root.re_produced, "the row it cites still shows the mechanism"
    assert old_root.node_id in deepened_past_root_ids(case)


@pytest.mark.parametrize(
    "status", [ProblemStatus.UNVERIFIED, ProblemStatus.REVISION_PENDING]
)
def test_a_verdict_is_refused_with_the_rest_of_the_cause_work(status):
    """Before the problem is verified, or while a revision awaits the user, a
    verdict-only update on an already-rooted hypothesis records nothing, even
    one citing a qualifying row."""
    case, root, hyp = _no_verdict_chain_case()
    case.progress.problem_status = status
    _turn(
        case,
        hypotheses_to_update=[
            HypothesisUpdate(
                hypothesis_id=hyp.hypothesis_id,
                root_is_terminal=True,
                terminal_basis_evidence_ids=[_eid("ev_root_support")],
            )
        ],
    )
    assert root.root_terminal is None
    assert "root_terminal" not in root.metadata


def test_an_explicit_not_terminal_holds_a_root_with_one_support():
    """The model saying something produces the state holds identification
    whatever the root's evidence: one support is the #2036 shape too."""
    case, root, _hyp = _open_chain_case()
    root.evidence_links = root.evidence_links[:1]
    root.record_root_terminal(False, [_basis_row(case, 5, "job")], 5)
    _recompute_cause_state_from_chain(case)
    assert root.node_state.value != "validated"
    assert case.progress.cause_identification_held_open is True
    case.root_cause_conclusion = RootCauseConclusion(
        root_cause="the AppRole secret_id expired",
        mechanism="the issuer cannot log in to Vault",
        confidence_level=ConfidenceLevel.VERIFIED,
        likelihood=0.9,
    )
    assert cause_identification_leg(case) is None
    _renewal_rows(case, turn=case.current_turn)
    assert cause_elimination_rows(case) == []


def test_a_verdict_waits_for_the_orphan_pass_to_give_its_root():
    """A hypothesis sent flat, beside a chain that restates it: T1 attaches the
    chain after chain emission, and the verdict lands there."""
    from faultmaven.core.investigation.milestone_engine.chain_emission import (
        _nudge_ambiguous_orphan_chains,
    )

    case, hyp = _emission_case()
    case.current_turn = 2  # the restating chain is emitted early...
    metadata = {"hypotheses_generated": [hyp.hypothesis_id], "hyp_root_refs": {}}
    record_root_verdict(
        metadata,
        hyp.hypothesis_id,
        SimpleNamespace(
            root_is_terminal=True,
            terminal_basis_evidence_ids=[_basis_row(case, 5)],
        ),
    )
    _apply_chain_emission(
        case,
        SimpleNamespace(
            causal_nodes_to_add=[_node(hyp.statement, "D")],
            causal_edges_to_add=[],
            node_evidence_links=[],
        ),
        metadata,
    )
    assert hyp.root_node_id is None
    case.current_turn = 5  # ...and T1 attaches it later
    _nudge_ambiguous_orphan_chains(case, metadata)
    assert hyp.root_node_id is not None
    root = case.causal_nodes[hyp.root_node_id]
    assert root.root_terminal is True
    assert root.generated_at_turn == 2
    assert root.root_attached_turn == 5


def _verdict_turn(case, hyp, *, ref, nodes):
    """One turn: ``hyp``'s entry names ``ref`` with a qualifying ``True``
    verdict, beside ``nodes``; then the orphan pass, as the engine runs it."""
    from faultmaven.core.investigation.milestone_engine.chain_emission import (
        _nudge_ambiguous_orphan_chains,
    )

    metadata = {
        "hypotheses_generated": [hyp.hypothesis_id],
        "hyp_root_refs": {hyp.hypothesis_id: ref},
    }
    entry = SimpleNamespace(
        root_node_ref=ref,
        root_is_terminal=True,
        terminal_basis_evidence_ids=[_basis_row(case, case.current_turn)],
    )
    record_root_verdict(metadata, hyp.hypothesis_id, entry)
    _apply_chain_emission(
        case,
        SimpleNamespace(
            causal_nodes_to_add=nodes, causal_edges_to_add=[], node_evidence_links=[]
        ),
        metadata,
    )
    rooted_at_emission = hyp.root_node_id
    _nudge_ambiguous_orphan_chains(case, metadata)
    return metadata, rooted_at_emission


def _carries_no_verdict(node) -> bool:
    return node.root_terminal is None and not {
        "root_terminal",
        "root_terminal_evidence_ids",
        "root_terminal_refused_turn",
    } & set(node.metadata)


def test_a_verdict_whose_ref_resolves_to_nothing_is_dropped():
    """#2536: the ref names no node, so the hypothesis stays flat at emission;
    the orphan pass then gives it the restating chain, which the verdict was
    never about."""
    case, hyp = _emission_case()
    _metadata, rooted_at_emission = _verdict_turn(
        case, hyp, ref="new_index_7", nodes=[_node(hyp.statement, "D")]
    )
    assert rooted_at_emission is None
    assert hyp.root_node_id is not None  # the orphan pass attached the chain
    assert _carries_no_verdict(case.causal_nodes[hyp.root_node_id])


def _owner_and_adopter():
    """``owner`` rooted on a root->D chain, and a second, flat hypothesis."""
    from tests.unit.core.investigation.test_chain_emission_wiring import _second_hyp

    case, owner = _emission_case()
    _emit(
        case,
        owner,
        nodes=[_node("NetworkPolicy denies ingress", "D")],
        ref="new_index_0",
        entry=SimpleNamespace(),
        created=True,
    )
    adopter = _second_hyp()
    case.hypotheses[adopter.hypothesis_id] = adopter
    return case, owner, adopter


def test_a_verdict_whose_ref_is_refused_is_dropped():
    """#2536: the ref names a root another hypothesis owns (fm#1091 refuses
    it); the orphan pass then gives the hypothesis a different chain."""
    case, owner, adopter = _owner_and_adopter()
    owned_root = owner.root_node_id
    metadata, rooted_at_emission = _verdict_turn(
        case, adopter, ref=owned_root, nodes=[_node(adopter.statement, "D")]
    )
    assert rooted_at_emission is None
    assert "One cause = one chain" in "\n".join(metadata["system_notices"])
    assert adopter.root_node_id not in (None, owned_root)
    assert _carries_no_verdict(case.causal_nodes[adopter.root_node_id])
    assert _carries_no_verdict(case.causal_nodes[owned_root])


def test_a_verdict_follows_a_hand_off_to_the_root_its_entry_named():
    """The owner deepens onto a new root in the same batch, freeing the old one
    for the new hypothesis whose entry named it: its verdict lands there."""
    case, owner, adopter = _owner_and_adopter()
    handed_over = owner.root_node_id
    metadata = {
        "hypotheses_generated": [adopter.hypothesis_id],
        "hyp_root_refs": {
            adopter.hypothesis_id: handed_over,
            owner.hypothesis_id: "new_index_0",
        },
    }
    basis = _basis_row(case, case.current_turn)
    record_root_verdict(
        metadata,
        adopter.hypothesis_id,
        SimpleNamespace(
            root_node_ref=handed_over,
            root_is_terminal=True,
            terminal_basis_evidence_ids=[basis],
        ),
    )
    _apply_chain_emission(
        case,
        SimpleNamespace(
            causal_nodes_to_add=[_node("an egress rule was dropped", "D")],
            causal_edges_to_add=[],
            node_evidence_links=[],
        ),
        metadata,
    )
    assert adopter.root_node_id == handed_over
    assert owner.root_node_id not in (None, handed_over)
    root = case.causal_nodes[handed_over]
    assert root.root_terminal is True
    assert root.metadata["root_terminal_evidence_ids"] == [basis]


_CAUSE = "the AppRole secret_id expired before the issuer renewed it"


def _new_hypothesis_turn(*, verdict_on, add_ref=None, update_ref=None, nodes=None):
    """One turn through the real apply path on a case with no hypothesis: a new
    hypothesis stating ``_CAUSE`` (``add_ref`` on its add item), an update item
    naming it as ``new_index_0`` when ``update_ref`` or the verdict is on it,
    and ``nodes`` (by default a root restating it -> D). The qualifying ``true``
    verdict rides on the entry ``verdict_on`` names. ``add_ref="D"`` names the
    PROBLEM node's own id."""
    from faultmaven.core.investigation.causal_graph.ingestion import (
        seed_problem_node,
    )
    from tests.unit.core.investigation.test_chain_emission_wiring import (
        _case as emission_case,
    )

    case = emission_case()
    case.hypotheses = {}
    if add_ref == "D":
        add_ref = seed_problem_node(case).node_id
    verdict = {
        "root_is_terminal": True,
        "terminal_basis_evidence_ids": [_basis_row(case, case.current_turn)],
    }
    add = HypothesisToAdd(
        statement=_CAUSE,
        category=HypothesisCategory.CONFIG,
        likelihood=0.6,
        rationale="r",
        root_node_ref=add_ref,
        **(verdict if verdict_on == "add" else {}),
    )
    updates = (
        [
            HypothesisUpdate(
                hypothesis_id="new_index_0",
                root_node_ref=update_ref,
                **(verdict if verdict_on == "update" else {}),
            )
        ]
        if update_ref or verdict_on == "update"
        else None
    )
    _turn(
        case,
        hypotheses_to_add=[add],
        hypotheses_to_update=updates,
        causal_nodes_to_add=nodes
        or [CausalNodeToAdd(statement=_CAUSE, node_type="root", produces="D")],
    )
    (hyp,) = case.hypotheses.values()
    assert hyp.root_node_id is not None  # the orphan pass attached the chain
    return case.causal_nodes[hyp.root_node_id]


def test_a_no_ref_verdict_waits_whatever_another_entry_named():
    """The add item's ref resolves to nothing; the verdict comes on an update
    item that named no root, so it is recorded where the orphan pass roots the
    hypothesis (#2536)."""
    root = _new_hypothesis_turn(verdict_on="update", add_ref="new_index_9")
    assert root.root_terminal is True


def test_a_verdict_on_an_entry_with_no_ref_is_judged_by_that_entry():
    """The reverse: the verdict comes on the add item, which named no root,
    while the update item's ref resolves to nothing."""
    root = _new_hypothesis_turn(verdict_on="add", update_ref="new_index_9")
    assert root.root_terminal is True


@pytest.mark.parametrize("ref", ["new_index_1", "D"])
def test_a_verdict_whose_ref_names_a_non_root_node_is_dropped(ref):
    """The ref resolves to an intermediate rung or to D, not a ROOT: the
    hypothesis stays flat, and the verdict does not wait for the orphan pass."""
    root = _new_hypothesis_turn(
        verdict_on="add",
        add_ref=ref,
        nodes=[
            CausalNodeToAdd(statement=_CAUSE, node_type="root", produces="new_index_1"),
            CausalNodeToAdd(
                statement="the issuer cannot log in to Vault",
                node_type="intermediate",
                produces="D",
            ),
        ],
    )
    assert _carries_no_verdict(root)


def _two_rooted_hypotheses():
    """Hypothesis A rooted at turn 3, competitor B rooted at turn 6; fix rows
    at turn 4."""
    case, root_a, hyp_a = _chain_case()
    root_a.metadata["root_attached_turn"] = 3
    from tests.unit.core.investigation.test_chain_cause_state import _hyp

    root_b = _root("cn_000000000009", statement="a competitor")
    root_b.metadata["root_attached_turn"] = 6
    case.causal_nodes[root_b.node_id] = root_b
    hyp_b = _hyp(root_b.node_id, hypothesis_id="hyp_000000000009")
    case.hypotheses[hyp_b.hypothesis_id] = hyp_b
    _renewal_rows(case, turn=4)
    return case, hyp_a, root_b


def test_the_bound_reads_the_identified_root_not_a_later_competitor():
    """Even when a model-authored conclusion names the competitor: the
    identified root is the case's cause."""
    case, _hyp_a, _root_b = _two_rooted_hypotheses()
    _recompute_cause_state_from_chain(case)
    assert case.progress.cause_state == CauseState.IDENTIFIED
    case.root_cause_conclusion = RootCauseConclusion(
        root_cause="a competitor",
        mechanism="m",
        confidence_level=ConfidenceLevel.VERIFIED,
        likelihood=0.9,
        validated_hypothesis_id="hyp_000000000009",
    )
    assert [e.collected_at_turn for e in cause_elimination_rows(case)] == [4]


def test_the_bound_reads_the_cause_the_conclusion_names():
    """No identified root: the backstop leg's cause is what the conclusion
    names, so a competitor rooted later does not move the bound. The cause
    rows bind to A, held from VALIDATED by its one support alone (the pool's
    count-held leg, #1906 D1); with no cause in the pool nothing would bind."""
    case, hyp_a, root_b = _two_rooted_hypotheses()
    # One support: A is count-held, not identified; B has no verdict.
    root_a = case.causal_nodes[hyp_a.root_node_id]
    root_a.evidence_links = root_a.evidence_links[:1]
    root_b.metadata.pop("root_terminal", None)
    _recompute_cause_state_from_chain(case)
    assert case.progress.cause_identification_held_open is False
    assert case.progress.cause_state != CauseState.IDENTIFIED
    assert cause_elimination_rows(case) == []  # max: the later competitor
    case.root_cause_conclusion = RootCauseConclusion(
        root_cause="the root cause",
        mechanism="m",
        confidence_level=ConfidenceLevel.VERIFIED,
        likelihood=0.9,
        validated_hypothesis_id=hyp_a.hypothesis_id,
    )
    assert [e.collected_at_turn for e in cause_elimination_rows(case)] == [4]


def test_m5_at_proposal_names_the_why_while_held():
    """The why still open when the turn ends (#3039 R1: M5 reads the final
    state, so the hold is the chain's, not a stored flag)."""
    from tests.unit.core.investigation.test_m5_recovery_1679 import _fix

    case, _root, _hyp = _open_chain_case()
    _recompute_cause_state_from_chain(case)
    assert case.progress.cause_identification_held_open is True, "premise"
    _turn(case, solutions_to_add=_fix())
    assert case.progress.cause_identification_held_open is True, "premise"
    action = case.proposed_actions[-1]
    assert action.action_type == InvestigationActionType.DIAGNOSTIC
    assert action.downgrade_reason == WHY_OPEN_DOWNGRADE_REASON
