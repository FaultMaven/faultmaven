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

from faultmaven.core.investigation.cause_assurance import terminal_floor
from faultmaven.core.investigation.milestone_engine.cause_state import (
    _recompute_cause_state_from_chain,
)
from faultmaven.core.investigation.narration.notices import HOLD_ASK_ONCE_EXIT
from faultmaven.core.investigation.prompts.context_builder.causal_graph_block import (
    _build_causal_graph_block,
)
from faultmaven.core.investigation.schemas import (
    CausalNodeToAdd,
    HypothesisUpdate,
)
from faultmaven.modules.case.contracts import (
    CauseState,
    EvidenceStance,
    NodeEvidenceLink,
    NodeType,
)
from tests.unit.core.investigation.bound_rows import upload
from tests.unit.core.investigation.narrated import narrated
from tests.unit.core.investigation.test_terminal_verdict_cites_data_2036 import (
    _ATTACH,
    _REFUSED,
    _apply,
    _d6_case,
    _mark_terminal,
    _row,
)

pytestmark = pytest.mark.unit

_MECHANISM = "the secret_id was issued once with a fixed 90-day TTL; nothing renews it"


def _reroot(case, hyp, cited, *, produces, turn=6, statement=_MECHANISM):
    """Re-root ``hyp`` onto a new root producing ``produces``, its verdict
    ``true`` citing ``cited``, in one response at ``turn``."""
    case.current_turn = turn
    return _apply(
        case,
        causal_nodes_to_add=[
            CausalNodeToAdd(
                statement=statement, node_type=NodeType.ROOT, produces=produces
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


def _new_root(case, hyp, statement=_MECHANISM):
    node = case.causal_nodes[hyp.root_node_id]
    assert node.statement == statement
    return node


def test_a_deepened_root_may_cite_the_rows_since_the_root_it_deepens():
    case, root, hyp = _d6_case()
    ttl = _row(case, 5, "secret_id_ttl=2160h; no later secret_id issued")
    meta = _reroot(case, hyp, [ttl], produces=root.node_id)
    new = _new_root(case, hyp)
    assert root.metadata["deepened_to"] == new.node_id
    assert new.metadata["deepened_from"] == [root.node_id]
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
    assert "deepened_from" not in new.metadata
    assert terminal_floor(case, new) == 6
    assert new.root_terminal is not True
    assert f"was posited (turn 6)" in "\n".join(narrated(case, meta))


def test_the_ask_once_exit_states_the_rows_decide():
    """The exit never ends on "not established" while a row decides it: the
    rows on record decide, and once re-rooted, a validated mechanism no cited
    row shows re-produced is the identified cause (#3382)."""
    exit_ = HOLD_ASK_ONCE_EXIT
    assert "nothing more is asked" in exit_
    assert "the rows on record decide" in exit_
    assert "once re-rooted" in exit_
    assert "is the identified cause" in exit_
    assert "Proving that nothing else renews or writes it is not asked" in exit_
    assert "not established" not in exit_
    assert not exit_.endswith(".")


def test_a_deepening_of_a_deepening_reaches_the_first_root():
    """Transitive: A deepened onto B, B onto C; C's floor is A's first attach."""
    case, root, hyp = _d6_case()
    _reroot(case, hyp, [], produces=root.node_id)
    middle = _new_root(case, hyp)
    top = "the rotation job was never put in place for this secret_id"
    ttl = _row(case, 5, "secret_id_ttl=2160h; no later secret_id issued")
    _reroot(case, hyp, [ttl], produces=middle.node_id, turn=8, statement=top)
    new = _new_root(case, hyp, top)
    assert middle.metadata["deepened_to"] == new.node_id
    assert new.metadata["deepened_from"] == [middle.node_id]
    assert terminal_floor(case, new) == _ATTACH
    assert new.metadata["root_terminal_evidence_ids"] == [ttl]


def test_the_graph_line_names_the_floor_of_a_deepened_root():
    case, root, hyp = _d6_case()
    _reroot(case, hyp, [], produces=root.node_id)
    new = _new_root(case, hyp)
    (line,) = [
        ln
        for ln in _build_causal_graph_block(case).splitlines()
        if ln.lstrip().startswith(new.node_id)
    ]
    assert f"(posited turn 6, deepening a root posited turn {_ATTACH})" in line


def test_the_held_note_ends_its_exit_before_the_next_note():
    """A root marked non-terminal on one support is held for its why and for
    its grounding: the exit is closed with a full stop, so the grounding note
    after it is not read as its clause."""
    case, root, hyp = _d6_case()
    root.evidence_links = root.evidence_links[:1]
    case.current_turn = 6
    _apply(
        case,
        hypotheses_to_update=[
            HypothesisUpdate(hypothesis_id=hyp.hypothesis_id, root_is_terminal=False)
        ],
    )
    (line,) = [
        ln
        for ln in _build_causal_graph_block(case).splitlines()
        if ln.lstrip().startswith(root.node_id)
    ]
    assert HOLD_ASK_ONCE_EXIT + ". — " in line, line


def test_a_root_deepened_twice_keeps_both_lineages():
    """The designed hand-off: a root one hypothesis deepened past becomes
    another's root, and that hypothesis deepens it again. Both new roots keep
    the floor of the root they deepen: the second deepening overwrites the old
    root's ``deepened_to``, and each new root's ``deepened_from`` keeps its edge."""
    case, root, hyp = _d6_case()
    _reroot(case, hyp, [], produces=root.node_id, statement="B: issued once")
    b = _new_root(case, hyp, "B: issued once")
    case.current_turn = 7
    h2 = hyp.model_copy(
        update={"hypothesis_id": "hyp_second", "root_node_id": None, "path": []}
    )
    case.hypotheses[h2.hypothesis_id] = h2
    _apply(
        case,
        hypotheses_to_update=[
            HypothesisUpdate(hypothesis_id=h2.hypothesis_id, root_node_ref=root.node_id)
        ],
    )
    assert h2.root_node_id == root.node_id, "premise: H2 anchors on the old root"
    _reroot(case, h2, [], produces=root.node_id, turn=9, statement="C: no rotation")
    c = _new_root(case, h2, "C: no rotation")
    assert root.metadata["deepened_to"] == c.node_id
    assert b.metadata["deepened_from"] == c.metadata["deepened_from"] == [root.node_id]
    assert terminal_floor(case, b) == terminal_floor(case, c) == _ATTACH
    case.current_turn = 10
    row = _row(case, 5, "secret_id_ttl=2160h; no later secret_id issued")
    _mark_terminal(case, hyp, [row])
    assert b.root_terminal is True
    (line,) = [
        ln
        for ln in _build_causal_graph_block(case).splitlines()
        if ln.lstrip().startswith(b.node_id)
    ]
    assert f"deepening a root posited turn {_ATTACH}" in line


def test_a_refused_row_routes_an_older_datum_through_a_fresh_reading_never_a_copy():
    """A copy of an older row would pass the floor it exists to enforce; a
    fresh reading of its source is an observation made since the root. The
    refusal of a row read before the root says so (#3382 moved it there from
    the hold's exit, which no longer asks for a true verdict)."""
    case, root, hyp = _d6_case()
    stale = _row(case, 2, "TTL read at turn 2")
    meta = _mark_terminal(case, hyp, [stale])
    text = "\n".join(narrated(case, meta))
    assert "its source is read again" in text
    assert "never copied" in text
    assert "recorded again as a new row" not in text


def test_the_older_row_from_a_re_read_source_still_does_not_count_alone():
    """The fresh reading counts (``test_a_row_recorded_after_the_attach_from_an
    _early_upload_qualifies``); the row read before the root was posited, from
    the same upload, cited alone, is still refused."""
    case, root, hyp = _d6_case()
    early = upload(case, 1, "bundle")
    stale = _row(case, 2, "TTL read at turn 2 from the bundle", source_file_id=early)
    meta = _mark_terminal(case, hyp, [stale])
    assert root.root_terminal is not True
    assert f"Root {root.node_id} {_REFUSED}" in "\n".join(narrated(case, meta))


def test_a_deepening_recorded_by_deepened_to_alone_still_widens_the_floor():
    """A deepening stored before ``deepened_from`` existed, or recorded by a
    pod on the previous image mid-rollout, carries only ``deepened_to``."""
    case, root, hyp = _d6_case()
    _reroot(case, hyp, [], produces=root.node_id)
    new = _new_root(case, hyp)
    del new.metadata["deepened_from"]
    assert terminal_floor(case, new) == _ATTACH


def test_deepened_to_keeps_its_stored_shape():
    """A previous-image pod reads ``deepened_to`` as one id during a rollout."""
    case, root, hyp = _d6_case()
    _reroot(case, hyp, [], produces=root.node_id)
    assert isinstance(root.metadata["deepened_to"], str)
