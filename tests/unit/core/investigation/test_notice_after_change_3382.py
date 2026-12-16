"""Every per-turn surface of the identification hold states its ask-once exit
(#3382, Run B).

In ``case_af71661f6c1d`` the root validated with its why open. The user
carried out the fix and the problem was checked gone, yet every turn's
surfaces named the provenance route with no exit:
- the graph note ended "The cause is not identified until one of them is
  done";
- the stall text gave two routes and a generic "name specific files …
  commands" evidence ask;
- the post-fix empty-pool lines said "re-send root_is_terminal true citing
  how its state came to be".

So the model asked for provenance until the reply limit, although the static
doctrine says "When the user cannot obtain that, nothing more is asked".

Since #3382's root fix, provenance holds nothing: a validated root is held
only while a cited row shows a mechanism producing its state again. Every
held surface carries one constant, ``HOLD_ASK_ONCE_EXIT``: ask once what
drives that mechanism, and when the user cannot say, ask nothing more. No
surface offers a close: an insufficient-evidence close is capture-on-close
only (§5.4), and #3386 words the user's own close.
"""

from types import SimpleNamespace

import pytest

from faultmaven.core.investigation.narration.notices import (
    HOLD_ASK_ONCE_EXIT,
    empty_pool_text,
    unbound_lines,
)
from faultmaven.core.investigation.progress_monitor import ProgressMonitor
from faultmaven.core.investigation.prompts.context_builder.causal_graph_block import (
    _RECOVERY_NOTES,
    _WHY_OPEN,
    _build_causal_graph_block,
)
from faultmaven.core.investigation.prompts.templates.blocks import (
    _ROOT_CAUSE_TEST_BLOCK,
)
from faultmaven.modules.case.contracts import (
    InvestigationStage,
    PoolEmptyReason,
    ProblemStatus,
)
from tests.unit.core.investigation.bound_rows import hold_by_mechanism
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    _identified_case,
    _recompute_at,
)

pytestmark = pytest.mark.unit


def _held():
    """The root validated, a cited row showing a mechanism that produces its
    state again: identification held open."""
    case, root, _hyp = _identified_case()
    root.metadata.clear()
    hold_by_mechanism(case, root, turn=3)
    _recompute_at(case, 5)
    assert case.progress.cause_identification_held_open is True, "premise"
    return case, root


def _stall(case):
    return ProgressMonitor._held_open_pending_text(case, "root_cause_identified")


_PARAMS = {
    "problem_row_ids": ["ev_symptom"],
    "cause_row_ids": [],
    "why": "the root cause has no row a re-check binds to yet",
    "pool_roots": True,
    "fix_dated": True,
}


def _unbound(held=True, rows=(("ev_gone", True),)):
    """An unbound re-check notice's inputs: the pool has roots, none cited."""
    outcome = SimpleNamespace(
        problem=SimpleNamespace(status=ProblemStatus.VERIFIED),
        unbound_rechecks=[
            SimpleNamespace(
                evidence_id=evidence_id,
                uncited=uncited,
                narrated_turn=None,
                after_mitigation=False,
            )
            for evidence_id, uncited in rows
        ],
        cause=SimpleNamespace(identification_held_open=held),
    )
    return dict(_PARAMS), outcome


def _root_line(case, root_id) -> str:
    """The root's line in the causal graph block, as the prompt renders it."""
    block = _build_causal_graph_block(case)
    return next(line for line in block.splitlines() if root_id in line)


def _surfaces(case, root_id) -> dict:
    """Every held surface, as it renders."""
    params, outcome = _unbound()
    held = SimpleNamespace(
        pool_empty_reason=PoolEmptyReason.HELD_OPEN,
        held_open_root_ids=["cn_root"],
        identification_leg=None,
    )
    return {
        "graph note": _root_line(case, root_id),
        "stall text": _stall(case),
        "empty pool (held)": empty_pool_text(held),
        "empty pool (pool roots)": unbound_lines(params, outcome)[0][0],
    }


def test_every_held_surface_carries_the_exit():
    case, root = _held()
    for name, text in _surfaces(case, root.node_id).items():
        assert text, f"premise: {name} renders"
        assert HOLD_ASK_ONCE_EXIT in text, name


def test_no_held_surface_asks_for_provenance():
    """#3382: how the state came to be is a follow-up, never what the hold
    waits on."""
    case, root = _held()
    for name, text in _surfaces(case, root.node_id).items():
        assert "came to be" not in text, name
        assert "how it was issued or set" not in text, name


def test_the_stall_text_carries_the_exit_once_with_two_held_roots():
    case, root = _held()
    twin = root.model_copy(deep=True)
    twin.node_id = "cn_00000000twin"
    twin.metadata.clear()
    hold_by_mechanism(case, twin, turn=3, label="twin mechanism")
    case.causal_nodes[twin.node_id] = twin
    for hyp in list(case.hypotheses.values()):
        other = hyp.model_copy(deep=True)
        other.hypothesis_id = "hyp_00000000twin"
        other.root_node_id = twin.node_id
        case.hypotheses[other.hypothesis_id] = other
        break
    _recompute_at(case, 5)
    text = _stall(case)
    assert text.count(HOLD_ASK_ONCE_EXIT) == 1


def test_no_held_surface_offers_a_close():
    """§5.4: the engine never nudges toward an insufficient-evidence close."""
    case, root = _held()
    for name, text in _surfaces(case, root.node_id).items():
        assert "close" not in text.lower(), name


def test_the_exit_is_the_static_doctrine_s():
    assert "nothing more is asked" in _ROOT_CAUSE_TEST_BLOCK
    assert "nothing more is asked" in HOLD_ASK_ONCE_EXIT


def test_a_held_injection_has_no_generic_evidence_ask():
    case, _root = _held()
    injection = ProgressMonitor()._build_prompt_injection(
        stage=InvestigationStage.DIAGNOSIS,
        milestone_name="root_cause_identified",
        milestone_info={"description": "Validate a hypothesis"},
        investigative_turns=5,
        repair=None,
        pending_text=_stall(case),
    )
    assert HOLD_ASK_ONCE_EXIT in injection
    assert "name specific files" not in injection
    generic = ProgressMonitor()._build_prompt_injection(
        stage=InvestigationStage.DIAGNOSIS,
        milestone_name="solution_proposed",
        milestone_info={"description": "Propose a fix"},
        investigative_turns=5,
        repair=None,
    )
    assert "name specific files" in generic


def test_the_pool_roots_route_carries_no_exit_outside_the_hold():
    """An identified root with no row to re-check yet is not held:
    "say the cause is not established" would deny the record."""
    lines = unbound_lines(*_unbound(held=False))
    assert lines and not any(HOLD_ASK_ONCE_EXIT in line for line, _ids in lines)


@pytest.mark.parametrize("pool_roots", [True, False], ids=["pool_roots", "held_reason"])
def test_the_exit_is_once_per_notice(pool_roots):
    params, outcome = _unbound(rows=(("ev_uncited", True), ("ev_unnamed", False)))
    params["pool_roots"] = pool_roots
    outcome.cause.pool_empty_reason = PoolEmptyReason.HELD_OPEN
    outcome.cause.held_open_root_ids = ["cn_root"]
    outcome.cause.identification_leg = None
    lines = unbound_lines(params, outcome)
    assert len(lines) == 2, "premise: both lines"
    text = "\n".join(line for line, _ids in lines)
    assert text.count(HOLD_ASK_ONCE_EXIT) == 1
    assert HOLD_ASK_ONCE_EXIT in lines[-1][0]


def test_a_contested_hold_still_asks_for_discriminating_evidence():
    case, _root = _held()
    assert "discriminate" not in _stall(case)
    case.progress.cause_identification_contested = True
    text = _stall(case)
    assert HOLD_ASK_ONCE_EXIT in text
    assert "evidence that would discriminate between them" in text


def test_a_why_open_root_beside_an_identified_cause_carries_no_exit():
    """``held_open_root_ids`` keeps a why-open root while another
    hypothesis's root is identified; the record then holds nothing open, and
    "say the cause is not established" would deny it."""
    case, root, hyp = _identified_case()
    _recompute_at(case, 5)
    other = root.model_copy(deep=True)
    other.node_id = "cn_00000000other"
    other.metadata.clear()
    hold_by_mechanism(case, other, turn=4, label="other mechanism")
    case.causal_nodes[other.node_id] = other
    second = hyp.model_copy(deep=True)
    second.hypothesis_id = "hyp_00000000other"
    second.root_node_id = other.node_id
    case.hypotheses[second.hypothesis_id] = second
    _recompute_at(case, 5)
    line = _root_line(case, other.node_id)
    assert "its WHY is open" in line, "premise: the why-open note renders"
    assert HOLD_ASK_ONCE_EXIT not in line
