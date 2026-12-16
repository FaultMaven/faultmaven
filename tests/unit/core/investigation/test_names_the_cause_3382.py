"""The cause pool and the resolution confirm-stamp admit only a root something
names as the case's cause (#3382, ``cause_assurance._names_the_cause``).

#3382 lifted the provenance-row requirement only where a standing hypothesis
already names the root. A validated root a retired or refuted hypothesis left
behind is named by nothing, so it still needs its cited ``true``, as on
main; otherwise a re-check binds to it and the stamp can confirm and harvest
the cause the investigation set aside. A count-held root (one observation
short of VALIDATED, INV-29) is named by a cited ``true`` or by being the
sole root any standing hypothesis heads, so the user's gone⇒gone handshake
still completes its bar when the model gave no verdict, and never while a
cited mechanism re-produces it.
"""

from __future__ import annotations

import pytest

from faultmaven.core.investigation.cause_assurance import (
    _pool_legs,
    confirm_root_from_resolution_absence,
    subject_index,
)
from faultmaven.modules.case.contracts import (
    EvidenceCategory,
    HypothesisState,
    InvestigationActionType,
    NodeState,
    ProposedAction,
)
from tests.unit.core.investigation import test_chain_cause_state as chain
from tests.unit.core.investigation.bound_rows import hold_by_mechanism
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    _add_sibling_chain,
    _identified_case,
    _recompute_at,
)
from tests.utils import terminal_verdict

pytestmark = pytest.mark.unit


def _clear_verdict(node) -> None:
    node.metadata.pop("root_terminal", None)
    node.metadata.pop("root_terminal_evidence_ids", None)


# ---------------------------------------------------------------------------
# A validated root its hypothesis no longer names
# ---------------------------------------------------------------------------


def _set_aside(end: HypothesisState, *, cited_true: bool):
    """A validated root whose hypothesis is ``end``, beside another standing
    candidate cause."""
    case, root, hyp = _identified_case()
    _clear_verdict(root)
    if cited_true:
        root.metadata.update(terminal_verdict(root.evidence_links[0].evidence_id))
    _add_sibling_chain(case)
    hyp.state = end
    _recompute_at(case, 6)
    assert root.node_state == NodeState.VALIDATED, "premise"
    return case, root


def test_a_root_its_hypothesis_set_aside_is_no_cause_without_a_cited_true():
    """Retired, not refuted: a refuted hypothesis's root is refuted with it."""
    case, root = _set_aside(HypothesisState.RETIRED, cited_true=False)
    assert root.is_identified_root, "premise: node-local"
    assert _pool_legs(case)[0] == set()
    assert subject_index(case).pool_roots == frozenset()
    assert confirm_root_from_resolution_absence(case) is False


def test_a_root_its_hypothesis_set_aside_stays_a_cause_on_its_cited_true():
    """As on main: a cited true names the root whatever stands."""
    case, root = _set_aside(HypothesisState.RETIRED, cited_true=True)
    assert root.node_id in _pool_legs(case)[0]


# ---------------------------------------------------------------------------
# INV-29: a count-held root
# ---------------------------------------------------------------------------


def _remediated_count_held(*, held: bool):
    """The sole standing root, count-held, with no verdict (or held by a
    cited mechanism); a remediation of it and a re-check of its support."""
    case, root, _hyp = chain._count_held_case()
    _clear_verdict(root)
    if held:
        hold_by_mechanism(case, root, turn=2)
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.SOLUTION,
            description="release the leaked connections",
            proposed_in_turn=2,
            accepted_in_turn=3,
            state="accepted",
            target_ids=[root.node_id],
            fix_kind="remediation",
        )
    )
    case.progress.solution_accepted = True
    case.evidence.append(
        chain.bound_evidence(
            EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE,
            turn=4,
            evidence_id=chain._eid("ev_leak_gone"),
            rechecks=chain._eid("ev_only_sup"),
            summary="connections no longer leak",
            source_file_id=chain._FILE_ID,
        )
    )
    case.current_turn = 4
    return case, root


def test_the_sole_count_held_root_with_no_verdict_is_confirmed():
    case, root = _remediated_count_held(held=False)
    assert _pool_legs(case)[1] == {root.node_id}
    assert confirm_root_from_resolution_absence(case) is True
    assert root.node_state == NodeState.VALIDATED


def test_a_count_held_root_a_cited_mechanism_re_produces_is_not_confirmed():
    case, root = _remediated_count_held(held=True)
    assert _pool_legs(case)[1] == set()
    assert confirm_root_from_resolution_absence(case) is False


def test_two_standing_count_held_roots_with_no_cited_true_hold_nothing():
    """Neither is the sole root a standing hypothesis heads, so neither is
    named; the licence governs a fix instead."""
    root_a = chain._root(
        "cn_0000000000c1",
        support_label="ev_cha",
        statement="deploy removed the connection release call so connections leak",
    )
    root_b = chain._root("cn_0000000000c2", support_label="ev_chb")
    case = chain._case(
        nodes=[root_a, root_b],
        evidence=[chain._evidence("ev_cha"), chain._evidence("ev_chb")],
    )
    d = chain.seed_problem_node(case)
    case.causal_edges = [
        chain.CausalEdge(cause_node_id=n.node_id, effect_node_id=d.node_id)
        for n in (root_a, root_b)
    ]
    hyps = [
        chain._hyp(root_a.node_id),
        chain._hyp(root_b.node_id, hypothesis_id="hyp_000000000002"),
    ]
    case.hypotheses = {h.hypothesis_id: h for h in hyps}
    for node in (root_a, root_b):
        _clear_verdict(node)
    chain._recompute_cause_state_from_chain(case)
    assert {root_a.node_state, root_b.node_state} == {NodeState.INCONCLUSIVE}
    assert _pool_legs(case)[1] == set()


@pytest.mark.parametrize("path", [[], ["cn_0000000000c9"]])
def test_a_rival_standing_hypothesis_with_no_root_leaves_no_sole_head(path):
    """A rival cause still open, unrooted (headed by its path's first node,
    or by nothing yet), means the count-held root is not the sole head."""
    case, root = _remediated_count_held(held=False)
    rival = chain._hyp(None, hypothesis_id="hyp_000000000002")
    rival.path = list(path)
    case.hypotheses[rival.hypothesis_id] = rival
    assert _pool_legs(case)[1] == set()
    assert confirm_root_from_resolution_absence(case) is False


def test_an_unrooted_hypothesis_headed_by_its_path_names_no_count_held_root():
    """Only a rooted hypothesis names its root (its verdict lands there): one
    whose path merely starts at the root is a rival, not a name."""
    case, root = _remediated_count_held(held=False)
    (hyp,) = case.hypotheses.values()
    hyp.root_node_id = None
    hyp.path = [root.node_id]
    assert _pool_legs(case)[1] == set()
    assert confirm_root_from_resolution_absence(case) is False
