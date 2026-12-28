"""The orphan pass does not take a hypothesis off a root that holds a standing
why-stopping verdict (#3028).

Driven through the real apply path. The hypothesis stands on a two-node stub
whose root is worded differently; a second emitted chain's root restates the
hypothesis, which T1 would adopt, pruning the stub root with its verdict. An
adoption through the old root is a deepening, pinned in
``test_fix_targets_2036.py``.
"""

from __future__ import annotations

import pytest

from faultmaven.core.investigation.schemas import (
    CausalNodeToAdd,
    HypothesisToAdd,
    HypothesisUpdate,
)
from faultmaven.modules.case.contracts import HypothesisCategory
from tests.unit.core.investigation.test_chain_emission_wiring import (
    _case as emission_case,
)
from tests.unit.core.investigation.test_terminal_root_identification_2036 import (
    _CAUSE,
    _basis_row,
)
from tests.unit.core.investigation.test_unanchored_root_feedback_3029 import (
    _CHAIN,
    _OTHER_CAUSE,
    _turn,
)

pytestmark = pytest.mark.unit

_STUB = CausalNodeToAdd(statement=_OTHER_CAUSE, node_type="root", produces="D")
_RESTATING = CausalNodeToAdd(statement=_CAUSE, node_type="root", produces="D")


def _emit(verdict: bool | None, *, cited: bool = True, chain_later: bool = False):
    """A new hypothesis naming the stub root, with ``verdict`` on it, beside the
    root restating it (emitted on the next turn when ``chain_later``)."""
    case = emission_case()
    case.hypotheses = {}
    given = {}
    if verdict is not None:
        rows = [_basis_row(case, case.current_turn)] if cited else []
        given = {"root_is_terminal": verdict, "terminal_basis_evidence_ids": rows}
    add = HypothesisToAdd(
        statement=_CAUSE,
        category=HypothesisCategory.CONFIG,
        likelihood=0.6,
        rationale="r",
        root_node_ref="new_index_0",
        **given,
    )
    nodes = [_STUB] if chain_later else [_STUB, _RESTATING]
    notices = _turn(case, hypotheses_to_add=[add], causal_nodes_to_add=nodes)
    if chain_later:
        case.current_turn += 1
        notices = _turn(case, causal_nodes_to_add=_CHAIN)
    ((_, hyp),) = case.hypotheses.items()
    return case, hyp, notices


def _node(case, statement):
    return next(
        (n for n in case.causal_nodes.values() if n.statement == statement), None
    )


@pytest.mark.parametrize(
    ("verdict", "chain_later"),
    [(True, False), (True, True), (False, False)],
    ids=["true-this-turn", "true-on-an-earlier-turn", "cited-false"],
)
def test_a_root_holding_a_verdict_is_kept_and_the_orphan_is_told(verdict, chain_later):
    case, hyp, notices = _emit(verdict, chain_later=chain_later)
    root = case.causal_nodes[hyp.root_node_id]
    assert root.statement == _OTHER_CAUSE
    assert root.root_terminal is verdict
    assert _node(case, _CAUSE) is not None
    (notice,) = notices
    assert notice.startswith("Unlinked causal chain(s)")
    assert f"- chain root '{_CAUSE}' ~ hypothesis '{_CAUSE}'" in notice


def test_the_models_own_ref_still_moves_the_hypothesis():
    """The notice asks for a re-root; the model's answer to it is honoured."""
    case, hyp, _notices = _emit(True)
    orphan = _node(case, _CAUSE)
    update = HypothesisUpdate(
        hypothesis_id=hyp.hypothesis_id, root_node_ref=orphan.node_id
    )
    assert _turn(case, hypotheses_to_update=[update]) == []
    assert hyp.root_node_id == orphan.node_id
    assert _node(case, _OTHER_CAUSE) is None


@pytest.mark.parametrize("verdict", [None, True], ids=["no-verdict", "refused-verdict"])
def test_a_root_with_no_standing_verdict_is_still_adopted_over(verdict):
    """A ``true`` citing nothing is refused and records nothing, so it holds the
    stub no more than no verdict does."""
    case, hyp, notices = _emit(verdict, cited=False)
    assert case.causal_nodes[hyp.root_node_id].statement == _CAUSE
    assert _node(case, _OTHER_CAUSE) is None
    assert not any(n.startswith("Unlinked") for n in notices)
