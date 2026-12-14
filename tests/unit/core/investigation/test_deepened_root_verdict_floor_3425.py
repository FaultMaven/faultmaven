"""A root a hypothesis is deepened onto answers the why of the root it
deepens, so the rows recorded since that root was posited qualify for its
verdict (#3425, INV-48).

Two runs held the cause open to the end on a Secret ID issued once with a
fixed 90-day TTL: the rows showing the TTL and no renewal were on record, and
the user could not supply the rotation history. The per-turn exit told the
model to say the cause was not established; the doctrine says the rows decide
and a fixed lifetime with no renewal is a mechanism to re-root onto. Re-rooting
then, on the turn the user says they cannot say, posits the new root on a turn
no new row arrives, and the D6 floor refused every row already on record.
"""

from __future__ import annotations

import pytest

from faultmaven.core.investigation.milestone_engine.cause_state import (
    _recompute_cause_state_from_chain,
)
from faultmaven.core.investigation.milestone_engine.chain_emission import (
    terminal_floor,
)
from faultmaven.core.investigation.narration.notices import HOLD_ASK_ONCE_EXIT
from faultmaven.core.investigation.schemas import CausalNodeToAdd, HypothesisUpdate
from faultmaven.modules.case.contracts import (
    CauseState,
    EvidenceStance,
    NodeEvidenceLink,
    NodeType,
)
from tests.unit.core.investigation.narrated import narrated
from tests.unit.core.investigation.test_terminal_verdict_cites_data_2036 import (
    _ATTACH,
    _REFUSED,
    _apply,
    _d6_case,
    _row,
)

pytestmark = pytest.mark.unit

_MECHANISM = "the secret_id was issued once with a fixed 90-day TTL; nothing renews it"


def _reroot(case, hyp, cited, *, produces):
    """Re-root ``hyp`` onto a new root producing ``produces``, its verdict
    ``true`` citing ``cited``, in one response at turn 6."""
    case.current_turn = 6
    return _apply(
        case,
        causal_nodes_to_add=[
            CausalNodeToAdd(
                statement=_MECHANISM, node_type=NodeType.ROOT, produces=produces
            )
        ],
        hypotheses_to_update=[
            HypothesisUpdate(
                hypothesis_id=hyp.hypothesis_id,
                root_node_ref="new_index_0",
                root_is_terminal=True,
                terminal_basis_evidence_ids=cited,
            )
        ],
    )


def _new_root(case, hyp):
    node = case.causal_nodes[hyp.root_node_id]
    assert node.statement == _MECHANISM
    return node


def test_a_deepened_root_may_cite_the_rows_since_the_root_it_deepens():
    case, root, hyp = _d6_case()
    ttl = _row(case, 5, "secret_id_ttl=2160h; no later secret_id issued")
    meta = _reroot(case, hyp, [ttl], produces=root.node_id)
    new = _new_root(case, hyp)
    assert root.metadata["deepened_to"] == new.node_id
    assert new.root_terminal is True
    assert new.metadata["root_terminal_evidence_ids"] == [ttl]
    # The stored first attach does not move: the cause leg reads it.
    assert new.root_first_attached_turn == 6
    assert terminal_floor(case, new) == _ATTACH
    assert _REFUSED not in "\n".join(narrated(case, meta))
    # Supported as the root it deepens was, the cause is identified there.
    new.evidence_links = [
        NodeEvidenceLink(
            evidence_id=link.evidence_id,
            stance=EvidenceStance.SUPPORTS,
            reasoning="bears on the mechanism",
            linked_at_turn=6,
        )
        for link in root.evidence_links
    ]
    _recompute_cause_state_from_chain(case)
    assert case.progress.cause_state == CauseState.IDENTIFIED
    assert case.progress.identified_cause_root_ids == [new.node_id]


def test_a_row_from_before_the_deepened_root_was_posited_is_still_refused():
    case, root, hyp = _d6_case()
    early = _row(case, 3, "the secret_id has a fixed TTL")
    meta = _reroot(case, hyp, [early], produces=root.node_id)
    new = _new_root(case, hyp)
    assert new.root_terminal is not True
    feedback = "\n".join(narrated(case, meta))
    assert f"Root {new.node_id} {_REFUSED}" in feedback
    assert f"was posited (turn {_ATTACH})" in feedback
    assert "recorded at turn 3, before the root, or a root it deepens" in feedback
    assert case.progress.cause_state != CauseState.IDENTIFIED


def test_a_move_to_another_chain_keeps_its_own_floor():
    case, root, hyp = _d6_case()
    ttl = _row(case, 5, "secret_id_ttl=2160h; no later secret_id issued")
    problem = next(
        n for n in case.causal_nodes.values() if n.node_type == NodeType.PROBLEM
    )
    meta = _reroot(case, hyp, [ttl], produces=problem.node_id)
    new = _new_root(case, hyp)
    assert "deepened_to" not in root.metadata
    assert terminal_floor(case, new) == 6
    assert new.root_terminal is not True
    assert f"was posited (turn 6)" in "\n".join(narrated(case, meta))


def test_the_ask_once_exit_states_the_rows_decide():
    """The exit never ends on "not established" while a row decides it: it
    names re-rooting onto a mechanism a row shows, with the verdict in the
    same response, and marking terminal on a row showing how it came to be."""
    exit_ = HOLD_ASK_ONCE_EXIT
    assert "nothing more is asked" in exit_
    assert "the rows on record decide" in exit_
    assert "re-root onto that mechanism" in exit_
    assert "in the same response" in exit_
    assert "Proving that nothing else renews or writes it is not asked" in exit_
    assert exit_.index("Only when no row shows either") < exit_.index(
        "say the cause is not established"
    )
    assert not exit_.endswith(".")
