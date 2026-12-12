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

Each of those surfaces now carries one constant, ``HOLD_ASK_ONCE_EXIT``: ask
once, and when the user cannot supply it, say the cause is not established
and which record would establish it. No surface offers a close: an
insufficient-evidence close is capture-on-close only (§5.4), and #3386 words
the user's own close.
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
)
from faultmaven.core.investigation.prompts.templates.blocks import (
    _ROOT_CAUSE_TEST_BLOCK,
)
from faultmaven.modules.case.contracts import (
    InvestigationStage,
    PoolEmptyReason,
    ProblemStatus,
)
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    _identified_case,
    _recompute_at,
)

pytestmark = pytest.mark.unit

_PROVENANCE = "state came to be"


def _held(verdict):
    """The root validated, its why-stopping verdict ``verdict``:
    identification held open."""
    case, root, _hyp = _identified_case()
    root.metadata.clear()
    root.record_root_terminal(verdict, None, 3)
    _recompute_at(case, 5)
    case.progress.cause_identification_held_open = True
    return case, root


def _stall(case):
    return ProgressMonitor._held_open_pending_text(case, "root_cause_identified")


def _surfaces(case) -> dict:
    """Every held surface that names the provenance route, as it renders."""
    params = {
        "problem_row_ids": ["ev_symptom"],
        "cause_row_ids": [],
        "why": "none can confirm the cause while its why is open",
        "pool_roots": True,
        "fix_dated": True,
    }
    outcome = SimpleNamespace(
        problem=SimpleNamespace(status=ProblemStatus.VERIFIED),
        unbound_rechecks=[
            SimpleNamespace(
                evidence_id="ev_gone",
                uncited=True,
                narrated_turn=None,
                after_mitigation=False,
            )
        ],
        cause=None,
    )
    held = SimpleNamespace(
        pool_empty_reason=PoolEmptyReason.HELD_OPEN,
        held_open_root_ids=["cn_root"],
        identification_leg=None,
    )
    return {
        "graph note": _RECOVERY_NOTES[_WHY_OPEN],
        "stall text": _stall(case),
        "empty pool (held)": empty_pool_text(held),
        "empty pool (pool roots)": unbound_lines(params, outcome)[0][0],
    }


@pytest.mark.parametrize("verdict", [False, None], ids=["false", "pending"])
def test_every_surface_naming_provenance_carries_the_exit(verdict):
    case, _root = _held(verdict)
    for name, text in _surfaces(case).items():
        assert text and _PROVENANCE in text, f"premise: {name} names provenance"
        assert HOLD_ASK_ONCE_EXIT in text, name


def test_the_stall_text_carries_the_exit_once_with_both_verdicts():
    case, root = _held(False)
    twin = root.model_copy(deep=True)
    twin.node_id = "cn_00000000twin"
    twin.metadata.clear()
    case.causal_nodes[twin.node_id] = twin
    for hyp in list(case.hypotheses.values()):
        other = hyp.model_copy(deep=True)
        other.hypothesis_id = "hyp_00000000twin"
        other.root_node_id = twin.node_id
        case.hypotheses[other.hypothesis_id] = other
        break
    text = _stall(case)
    assert "is false" in text and "is pending" in text, "premise: both lines"
    assert text.count(HOLD_ASK_ONCE_EXIT) == 1


@pytest.mark.parametrize("verdict", [False, None], ids=["false", "pending"])
def test_no_held_surface_offers_a_close(verdict):
    """§5.4: the engine never nudges toward an insufficient-evidence close."""
    case, _root = _held(verdict)
    for name, text in _surfaces(case).items():
        assert "close" not in text.lower(), name


def test_the_exit_is_the_static_doctrine_s():
    assert "nothing more is asked" in _ROOT_CAUSE_TEST_BLOCK
    assert "nothing more is asked" in HOLD_ASK_ONCE_EXIT


def test_a_held_injection_has_no_generic_evidence_ask():
    case, _root = _held(False)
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
