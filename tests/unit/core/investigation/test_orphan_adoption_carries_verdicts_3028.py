"""The orphan pass carries a root's standing why-stopping verdict to the root it
moves the hypothesis onto, with the rows and turn it was given with (#3028).

Driven through the real apply path. The hypothesis stands on a two-node stub
whose root is worded differently; an emitted chain whose root restates the
hypothesis is adopted, and the stub is pruned.
"""

from __future__ import annotations

import asyncio

import pytest

from faultmaven.core.investigation.cause_assurance import (
    _names_the_cause,
    _standing_heads,
    terminal_floor,
)
from faultmaven.core.investigation.schemas import (
    CausalEdgeToAdd,
    CausalNodeToAdd,
    HypothesisToAdd,
    HypothesisUpdate,
    NodeEvidenceLinkToAdd,
)
from faultmaven.modules.case.contracts import (
    CauseState,
    HypothesisCategory,
    HypothesisState,
    NodeState,
)
from tests.unit.core.investigation.test_chain_emission_wiring import (
    _case as emission_case,
)
from tests.unit.core.investigation.test_m5_recovery_1679 import _meta, _Updates
from tests.unit.core.investigation.test_terminal_root_identification_2036 import (
    _CAUSE,
    _basis_row,
    _engine,
)
from tests.unit.core.investigation.test_unanchored_root_feedback_3029 import (
    _CHAIN,
    _OTHER_CAUSE,
)

pytestmark = pytest.mark.unit

_NOT_QUALIFYING = "root_terminal_not_qualifying"
_STUB = CausalNodeToAdd(statement=_OTHER_CAUSE, node_type="root", produces="D")


def _turn(case, **fields) -> list[str]:
    """One turn through the real apply path; the codes of the notices it decided."""
    metadata = _meta()
    asyncio.run(
        _engine().responses._apply_investigation_updates(
            case, _Updates(**fields), metadata
        )
    )
    return [d["code"] for d in metadata.get("outcome_decisions", [])]


def _next_turn(case, **fields) -> list[str]:
    case.current_turn += 1
    return _turn(case, **fields)


def _given(verdict: bool, *rows: str) -> dict:
    return {"root_is_terminal": verdict, "terminal_basis_evidence_ids": list(rows)}


def _emit(verdict: bool, *, ref: str | None = "new_index_0", nodes=(_STUB,)):
    """A new hypothesis naming ``ref``, its verdict citing a row of that turn,
    beside ``nodes``: the case, the hypothesis and the cited row."""
    case = emission_case()
    case.hypotheses = {}
    row = _basis_row(case, case.current_turn)
    add = HypothesisToAdd(
        statement=_CAUSE,
        category=HypothesisCategory.CONFIG,
        likelihood=0.6,
        rationale="r",
        root_node_ref=ref,
        **_given(verdict, row),
    )
    _turn(case, hypotheses_to_add=[add], causal_nodes_to_add=list(nodes))
    ((_, hyp),) = case.hypotheses.items()
    return case, hyp, row


def _root(case, hyp):
    return case.causal_nodes[hyp.root_node_id]


def _record(root) -> tuple:
    """The standing verdict, the rows it cites and the turn it was given."""
    return (
        root.root_terminal,
        root.metadata.get("root_terminal_evidence_ids"),
        root.metadata.get("root_terminal_turn"),
    )


def _send(case, hyp, verdict: bool, *rows: str) -> list[str]:
    update = HypothesisUpdate(hypothesis_id=hyp.hypothesis_id, **_given(verdict, *rows))
    return _next_turn(case, hypotheses_to_update=[update])


@pytest.mark.parametrize(
    ("verdict", "same_turn"),
    [(True, True), (True, False), (False, False)],
    ids=["true-this-turn", "true-on-an-earlier-turn", "cited-false"],
)
def test_the_adopted_root_holds_the_old_roots_verdict(verdict, same_turn):
    if same_turn:
        restating = CausalNodeToAdd(statement=_CAUSE, node_type="root", produces="D")
        case, hyp, row = _emit(verdict, nodes=(_STUB, restating))
        given = case.current_turn
    else:
        case, hyp, row = _emit(verdict)
        given = case.current_turn
        assert _next_turn(case, causal_nodes_to_add=_CHAIN) == []
    root = _root(case, hyp)
    assert root.statement == _CAUSE
    assert _record(root) == (verdict, [row], given)
    assert _OTHER_CAUSE not in {n.statement for n in case.causal_nodes.values()}


def test_a_carried_false_holds_the_cause_until_a_later_row_lifts_it():
    """The adopted root arrives with the two supports that validate it."""
    case, hyp, _row = _emit(False)
    case.current_turn += 1
    supports = []
    for label, summary in (
        ("audit", "vault audit log: secret_id lookup denied, ttl expired"),
        ("cron", "issuer controller log: renewal last ran before the expiry window"),
    ):
        supports.append(_basis_row(case, case.current_turn, label))
        case.evidence[-1].summary = summary
    links = [
        NodeEvidenceLinkToAdd(
            node_ref="new_index_0",
            evidence_id_ref=ref,
            stance="supports",
            reasoning="bears on it",
        )
        for ref in supports
    ]
    _turn(case, causal_nodes_to_add=_CHAIN, node_evidence_links=links)
    root = _root(case, hyp)
    assert root.node_state == NodeState.VALIDATED and root.re_produced
    assert case.progress.cause_state == CauseState.CANDIDATES
    later = _basis_row(case, case.current_turn + 1, "stopped")
    _send(case, hyp, True, later)
    assert _record(root) == (True, [later], case.current_turn)
    assert case.progress.cause_state == CauseState.IDENTIFIED


def test_only_a_cited_row_that_neither_stands_nor_qualifies_is_told():
    """The carried row predates the adopted root's floor, and still stands."""
    case, hyp, row = _emit(True)
    given = case.current_turn
    _next_turn(case, causal_nodes_to_add=_CHAIN)
    root = _root(case, hyp)
    assert terminal_floor(case, root) > given, "premise"

    assert _send(case, hyp, True, row) == []
    assert _record(root) == (True, [row], given)

    unrelated = _basis_row(case, given, "unrelated")
    assert _send(case, hyp, True, unrelated) == [_NOT_QUALIFYING]
    assert _record(root) == (True, [row], given)

    new = _basis_row(case, case.current_turn + 1, "new")
    assert _send(case, hyp, True, new) == []
    assert _record(root) == (True, [row, new], given)


@pytest.mark.parametrize("verdict", [True, False])
def test_a_deepening_carries_nothing(verdict):
    """The adopted chain runs through the old root, which keeps only a cited
    ``false`` (INV-48)."""
    case, hyp, _row = _emit(verdict)
    old = _root(case, hyp)
    above = CausalNodeToAdd(statement=_CAUSE, node_type="root", produces=old.node_id)
    _next_turn(case, causal_nodes_to_add=[above])
    assert old.node_id in hyp.path and hyp.root_node_id != old.node_id
    assert _root(case, hyp).root_terminal is None
    assert old.root_terminal is (None if verdict else False)


def test_a_refuted_roots_verdict_is_not_carried():
    case, hyp, _row = _emit(True)
    old = _root(case, hyp)
    refuting = _basis_row(case, case.current_turn + 1, "refuting")
    link = NodeEvidenceLinkToAdd(
        node_ref=old.node_id,
        evidence_id_ref=refuting,
        stance="refutes",
        reasoning="the firewall dropped nothing",
    )
    _next_turn(case, node_evidence_links=[link])
    assert old.node_state == NodeState.REFUTED and old.root_terminal is True, "premise"
    _next_turn(case, causal_nodes_to_add=_CHAIN)
    assert _root(case, hyp).statement == _CAUSE
    assert _root(case, hyp).root_terminal is None


def test_an_adopted_roots_own_verdict_is_kept():
    """The restating root stands open, so unadopted, with a verdict recorded on
    it directly; the edge that links it to the problem comes a turn later."""
    open_root = CausalNodeToAdd(statement=_CAUSE, node_type="root")
    case, hyp, _row = _emit(True, nodes=(_STUB, open_root))
    orphan = next(n for n in case.causal_nodes.values() if n.statement == _CAUSE)
    own = _basis_row(case, case.current_turn, "own")
    orphan.record_root_terminal(False, [own], case.current_turn)
    kept = _record(orphan)
    _next_turn(
        case, causal_edges_to_add=[CausalEdgeToAdd(cause=orphan.node_id, effect="D")]
    )
    assert hyp.root_node_id == orphan.node_id
    assert _record(orphan) == kept


def test_a_retired_hypothesiss_adopted_root_is_named_by_the_carried_true():
    case, hyp, _row = _emit(True)
    hyp.state = HypothesisState.RETIRED
    _next_turn(case, causal_nodes_to_add=_CHAIN)
    root, heads = _root(case, hyp), _standing_heads(case)
    assert root.statement == _CAUSE and root.node_id not in heads
    assert _names_the_cause(root.node_id, root, heads, count_held=False)


@pytest.mark.parametrize("verdict", [True, False])
def test_a_verdict_waiting_for_the_orphan_pass_is_recorded_on_the_root_it_gives(
    verdict,
):
    case, hyp, row = _emit(verdict, ref=None, nodes=_CHAIN)
    assert _record(_root(case, hyp)) == (verdict, [row], case.current_turn)
