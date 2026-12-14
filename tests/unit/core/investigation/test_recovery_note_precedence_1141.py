"""#1141, #2059: a root under more than one hold carries the recovery note of
each, concatenated in one declared order (``_root_recovery_reasons``): a MECE
contest, then an open WHY, then a refused verdict's ask (#2036 D6, render
only), then the restatement hold, then a grounding-bar reason. Every note says
what still blocks the root: the WHY note alone would say a count-held root is
identified once its why is answered (#2059), and the contest's alone would hide
that a contested root's why is open too.

The old code chose by the order of a four-way dict merge, and its comment
called the populations "disjoint by construction". Since #2036 added the open
WHY they are not: why_open overlaps the MECE contest and both the grounding and
the restatement holds. The first block below builds those overlaps from the
suite's own fixtures; the oracle pins that the leading note is the merge's old
choice, and that no real case logs a collision; the table pins the declared
pairs' notes, and that a root in a pair disjoint by definition is logged
rather than resolved silently.
"""

import logging
from types import SimpleNamespace

import pytest

from faultmaven.core.investigation.causal_graph import support
from faultmaven.core.investigation.causal_graph.clusters import (
    mece_contested_root_ids,
)
from faultmaven.core.investigation.causal_graph.projection import held_open_root_ids
from faultmaven.core.investigation.causal_graph.support import (
    BLOCK_REASON_COUNT,
    BLOCK_REASON_HEDGED,
    BLOCK_REASON_MIRROR,
    BLOCK_REASON_RESTATEMENT,
    restatement_held_root_ids,
    root_support_block_reasons,
)
from faultmaven.core.investigation.milestone_engine.cause_state import (
    _recompute_cause_state_from_chain,
)
from faultmaven.core.investigation.narration.notices import HOLD_ASK_ONCE_EXIT
from faultmaven.core.investigation.outcome import narration_outcome
from faultmaven.core.investigation.prompts.context_builder import (
    causal_graph_block as cgb,
)
from tests.unit.core.investigation.test_mece_arbitration import (
    _SPECIMEN,
    _specimen_case,
)
from tests.utils import terminal_verdict

pytestmark = pytest.mark.unit

_COLLISION_EVENT = "recovery_note_population_collision"
_WHY_NOTE_FRAGMENT = "its WHY is open"
_MECE_NOTE_FRAGMENT = "MUTUALLY-EXCLUSIVE"
_RESTATING = (
    "cn_00000000000a",
    "hyp_0000000000aa",
    "checkout orders failing with 500s",
    ["ev_a1", "ev_a2"],
)
_ONE_SUPPORT = (
    "cn_00000000000a",
    "hyp_0000000000aa",
    "the deploy removed the connection release call so pool "
    "connections leak until exhaustion",
    ["ev_a1"],
)
# A second count-held root, on its own node id, to stand beside _RESTATING.
_ONE_SUPPORT_B = (
    "cn_00000000000b",
    "hyp_0000000000bb",
    "connection pool max size undersized for current checkout load",
    ["ev_b1"],
)


def _built(members, *, root_terminal="keep"):
    """A specimen case with every root's terminal verdict set (or popped),
    its derived state recomputed as the engine does."""
    case = _specimen_case(members=members)
    for member in members:
        node = case.causal_nodes[member[0]]
        if root_terminal is None:
            node.metadata.pop("root_terminal", None)
        elif root_terminal is True:
            node.metadata.update(
                terminal_verdict(*(link.evidence_id for link in node.evidence_links))
            )
        elif root_terminal != "keep":
            node.metadata["root_terminal"] = root_terminal
    _recompute_cause_state_from_chain(case)
    return case


def _old_merge(case):
    """The four-way merge ``_build_causal_graph_block`` used before #1141,
    copied from main."""
    return {
        **root_support_block_reasons(case),
        **dict.fromkeys(restatement_held_root_ids(case), BLOCK_REASON_RESTATEMENT),
        **dict.fromkeys(held_open_root_ids(case), cgb._WHY_OPEN),
        **dict.fromkeys(mece_contested_root_ids(case), cgb._MECE_CONTESTED),
    }


# Builders, not cases: collection must run no engine code.
_CASES = {
    "C+D: contested roots, none terminal": lambda: _built(
        _SPECIMEN, root_terminal=None
    ),
    "C+A: counted root, non-terminal": lambda: _built(
        [_ONE_SUPPORT], root_terminal=False
    ),
    "C+B: restating root, non-terminal": lambda: _built(
        [_RESTATING], root_terminal=False
    ),
    "A only": lambda: _built([_ONE_SUPPORT], root_terminal=True),
    "B only": lambda: _built([_RESTATING], root_terminal=True),
    "D only": lambda: _built(_SPECIMEN),
    "C only": lambda: _built([_SPECIMEN[0]], root_terminal=None),
    "A+B: a count-held root beside a restatement-held root": lambda: _built(
        [_ONE_SUPPORT_B, _RESTATING]
    ),
}


def _reasons(case):
    """The selector over the case's record (#2811 S2b-2a)."""
    return cgb._root_recovery_reasons(case, narration_outcome(case))


def _root_line(block, node_id):
    return next(line for line in block.splitlines() if line.strip().startswith(node_id))


def _collisions(caplog):
    return [r for r in caplog.records if getattr(r, "event", None) == _COLLISION_EVENT]


#: A held root's why-open note, as it renders while the record holds
#: identification open: the hold's ask-once exit follows it (#3382).
_HELD_WHY_NOTE = cgb._RECOVERY_NOTES[cgb._WHY_OPEN] + ". " + HOLD_ASK_ONCE_EXIT + "."


# 1. C and D: the contest's note, then the open WHY's
def test_a_contested_root_whose_why_is_open_renders_both_notes():
    case = _CASES["C+D: contested roots, none terminal"]()
    ids = {m[0] for m in _SPECIMEN}
    assert held_open_root_ids(case) == ids  # the WHY hold stands on all three
    assert mece_contested_root_ids(case) == ids
    assert _reasons(case) == {i: [cgb._MECE_CONTESTED, cgb._WHY_OPEN] for i in ids}
    block = cgb._build_causal_graph_block(case)
    assert block.count(_MECE_NOTE_FRAGMENT) == 3
    assert block.count(_WHY_NOTE_FRAGMENT) == 3
    for node_id in ids:
        assert _root_line(block, node_id).endswith(
            cgb._RECOVERY_NOTES[cgb._MECE_CONTESTED] + _HELD_WHY_NOTE
        )


# 2. C and A (#2059): the count hold still blocks the root, so its note follows
def test_a_count_held_root_under_the_why_hold_renders_both_notes():
    case = _CASES["C+A: counted root, non-terminal"]()
    node_id = _ONE_SUPPORT[0]
    assert root_support_block_reasons(case) == {node_id: BLOCK_REASON_COUNT}
    assert node_id in held_open_root_ids(case)
    assert _reasons(case) == {node_id: [cgb._WHY_OPEN, BLOCK_REASON_COUNT]}
    line = _root_line(cgb._build_causal_graph_block(case), node_id)
    assert line.endswith(_HELD_WHY_NOTE + cgb._RECOVERY_NOTES[BLOCK_REASON_COUNT])


# 3. C and B (#2059)
def test_a_restatement_held_root_under_the_why_hold_renders_both_notes():
    case = _CASES["C+B: restating root, non-terminal"]()
    node_id = _RESTATING[0]
    assert restatement_held_root_ids(case) == {node_id}
    assert node_id in held_open_root_ids(case)
    assert _reasons(case) == {node_id: [cgb._WHY_OPEN, BLOCK_REASON_RESTATEMENT]}
    line = _root_line(cgb._build_causal_graph_block(case), node_id)
    assert line.endswith(_HELD_WHY_NOTE + cgb._RECOVERY_NOTES[BLOCK_REASON_RESTATEMENT])


# 4. each population alone
def test_each_population_alone_keeps_its_own_note():
    a = _CASES["A only"]()
    assert _reasons(a) == {_ONE_SUPPORT[0]: [BLOCK_REASON_COUNT]}
    b = _CASES["B only"]()
    assert _reasons(b) == {_RESTATING[0]: [BLOCK_REASON_RESTATEMENT]}
    d = _CASES["D only"]()
    assert _reasons(d) == {m[0]: [cgb._MECE_CONTESTED] for m in _SPECIMEN}
    c = _CASES["C only"]()
    assert _reasons(c) == {_SPECIMEN[0][0]: [cgb._WHY_OPEN]}


# 4a. the grounding and restatement holds both non-empty on one case
def test_a_count_hold_and_a_restatement_hold_each_render_on_their_own_root():
    case = _CASES["A+B: a count-held root beside a restatement-held root"]()
    count_id, restating_id = _ONE_SUPPORT_B[0], _RESTATING[0]
    assert root_support_block_reasons(case) == {count_id: BLOCK_REASON_COUNT}
    assert restatement_held_root_ids(case) == {restating_id}
    assert _reasons(case) == {
        count_id: [BLOCK_REASON_COUNT],
        restating_id: [BLOCK_REASON_RESTATEMENT],
    }
    block = cgb._build_causal_graph_block(case)
    assert _root_line(block, count_id).endswith(cgb._RECOVERY_NOTES[BLOCK_REASON_COUNT])
    assert _root_line(block, restating_id).endswith(
        cgb._RECOVERY_NOTES[BLOCK_REASON_RESTATEMENT]
    )


# 5. oracle, and no real case logs a collision
@pytest.mark.parametrize("name", list(_CASES))
def test_the_leading_note_is_the_old_merge_choice_and_logs_no_collision(name, caplog):
    caplog.set_level(logging.ERROR, logger=cgb.logger.name)
    case = _CASES[name]()
    reasons = _reasons(case)
    assert reasons  # a case with no note would pin nothing
    assert {root_id: notes[0] for root_id, notes in reasons.items()} == _old_merge(case)
    cgb._build_causal_graph_block(case)  # the path that runs the selector
    assert _collisions(caplog) == []


# 6. precedence table, including pairs no fixture builds yet
# (population name: the record field for the first two, #2811 S2b-2a, else the
# predicate; the reason its population carries), highest precedence first
_POPULATIONS = [
    (cgb._MECE_POPULATION, cgb._MECE_CONTESTED),
    (cgb._WHY_POPULATION, cgb._WHY_OPEN),
    ("refused_verdict_root_ids", cgb._VERDICT_REFUSED),
    ("restatement_held_root_ids", BLOCK_REASON_RESTATEMENT),
    ("root_support_block_reasons", BLOCK_REASON_COUNT),
]
# Pairs that co-occur, as the indices whose notes render: why_open with
# mece_contested, restates_frame and a grounding reason, and verdict_refused
# with restates_frame and a grounding reason (both notes); verdict_refused with
# why_open renders the WHY note alone (it excludes the WHY hold).
_DECLARED_PAIRS = {
    (0, 1): (0, 1),
    (1, 3): (1, 3),
    (1, 4): (1, 4),
    (2, 3): (2, 3),
    (2, 4): (2, 4),
    (1, 2): (1,),
}
# disjoint by the predicates' definitions
_IMPOSSIBLE_PAIRS = [(0, 3), (0, 4), (3, 4)]


def _patch_populations(monkeypatch, memberships):
    """Point the five populations at the given root ids: ``memberships``
    maps each root id to the population indices it sits in. The first two
    are the record's (#2811 S2b-2a), returned as one; the other three are
    predicates in the selector's namespace."""
    ids = [
        sorted(root_id for root_id, ks in memberships.items() if k in ks)
        for k in range(len(_POPULATIONS))
    ]
    for k, (name, _reason) in enumerate(_POPULATIONS[2:], start=2):
        if name == "root_support_block_reasons":
            monkeypatch.setattr(
                cgb,
                name,
                lambda case, ids=ids[k]: dict.fromkeys(ids, BLOCK_REASON_COUNT),
            )
        else:
            monkeypatch.setattr(cgb, name, lambda case, ids=ids[k]: set(ids))
    return SimpleNamespace(
        cause=SimpleNamespace(contested_root_ids=ids[0], held_open_root_ids=ids[1])
    )


def _pair_id(pair):
    return f"cn_pair_{pair[0]}{pair[1]}"


def test_declared_pairs_render_their_declared_notes_without_a_log(monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger=cgb.logger.name)
    outcome = _patch_populations(
        monkeypatch, {_pair_id(pair): set(pair) for pair in _DECLARED_PAIRS}
    )
    reasons = cgb._root_recovery_reasons(None, outcome)
    assert len(reasons) == len(_DECLARED_PAIRS)
    for pair, rendered in _DECLARED_PAIRS.items():
        assert reasons[_pair_id(pair)] == [_POPULATIONS[k][1] for k in rendered]
    assert _collisions(caplog) == []


def test_every_impossible_pair_logs_naming_both_populations(monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger=cgb.logger.name)
    outcome = _patch_populations(
        monkeypatch, {_pair_id(pair): set(pair) for pair in _IMPOSSIBLE_PAIRS}
    )
    reasons = cgb._root_recovery_reasons(None, outcome)
    records = _collisions(caplog)
    assert sorted(r.root_id for r in records) == sorted(
        _pair_id(pair) for pair in _IMPOSSIBLE_PAIRS
    )  # one record per root
    for record in records:
        assert record.levelno == logging.ERROR
    by_root = {r.root_id: r for r in records}
    for i, j in _IMPOSSIBLE_PAIRS:
        node_id = _pair_id((i, j))
        assert by_root[node_id].populations == [
            _POPULATIONS[i][0],
            _POPULATIONS[j][0],
        ]
        # still annotated, led by the higher of its two holds: the prompt is built
        assert reasons[node_id][0] == _POPULATIONS[i][1]


def test_a_root_in_every_hold_leads_with_the_contest_note_and_logs_once(
    monkeypatch, caplog
):
    caplog.set_level(logging.ERROR, logger=cgb.logger.name)
    everywhere = "cn_in_every_hold"
    outcome = _patch_populations(monkeypatch, {everywhere: {0, 1, 2, 3, 4}})
    reasons = cgb._root_recovery_reasons(None, outcome)
    # verdict_refused excludes the WHY hold, so its note is not rendered
    assert reasons == {
        everywhere: [_POPULATIONS[k][1] for k in (0, 1, 3, 4)],
    }
    records = _collisions(caplog)
    assert len(records) == 1
    assert records[0].root_id == everywhere
    assert records[0].populations == [
        name for k, (name, _) in enumerate(_POPULATIONS) if k != 2
    ]


# 7. every reason has a note: every BLOCK_REASON_* the support module defines,
# found by inspection so a new one cannot render bare, plus the three reasons
# the selector adds
_BLOCK_REASONS = sorted(
    value
    for name, value in vars(support).items()
    if name.startswith("BLOCK_REASON_") and isinstance(value, str)
)


def test_the_block_reason_scan_finds_the_known_reasons():
    assert {
        BLOCK_REASON_COUNT,
        BLOCK_REASON_MIRROR,
        BLOCK_REASON_HEDGED,
        BLOCK_REASON_RESTATEMENT,
    } <= set(_BLOCK_REASONS)


@pytest.mark.parametrize(
    "reason",
    [*_BLOCK_REASONS, cgb._MECE_CONTESTED, cgb._WHY_OPEN, cgb._VERDICT_REFUSED],
)
def test_every_reason_the_choice_can_return_has_a_note(reason):
    assert reason in cgb._RECOVERY_NOTES
    assert cgb._RECOVERY_NOTES[reason].startswith(" — ")
