"""Unit tests for ``solution_outcome`` (#3140 S4c-2b).

A ``Solution`` and its ``ProposedAction`` are created together from one LLM
proposal (identical ``description``/``commands``). The engine never stamps
``applied_at``/``verified_at``/``effectiveness`` on the Solution, so the
outcome is read off the matching actions: APPLIED when one ran
(``executed_actions``: the record's attempts and the accepted mitigations),
FAILED by ``main``'s rule. These tests pin that correlation so the
runbook-conversion boundary can drop a failed fix's commands. The oracle is
``main``'s ``classify_solution_outcome`` at ``8f4976019``
(``report_outcome_cases_3140.observe``).
"""

from __future__ import annotations

import json

import pytest

from faultmaven.modules.case.contracts import (
    AttemptOutcome,
    CaseOutcome,
    InvestigationActionType,
    ProposedAction,
    Solution,
    SolutionOutcome,
    SolutionType,
    solution_outcome,
)
from tests.unit.modules.report import report_outcome_cases_3140 as corpus

pytestmark = pytest.mark.unit

_ORACLE = json.loads(corpus.OUTCOME_ORACLE.read_text())


def _solution(desc: str | None, commands: list[str] | None = None) -> Solution:
    return Solution(
        solution_type=SolutionType.CONFIG_CHANGE,
        title="Solution: fix",
        immediate_action=desc,
        commands=commands or [],
    )


def _action(
    desc: str,
    commands: list[str],
    state: str,
    *,
    action_type: InvestigationActionType = InvestigationActionType.SOLUTION,
    turn: int = 1,
) -> ProposedAction:
    action = ProposedAction(
        case_id="case-1",
        action_type=action_type,
        description=desc,
        commands=commands,
        proposed_in_turn=turn,
    )
    action.state = state
    return action


def _outcome(sol: Solution, actions: list) -> SolutionOutcome:
    """``sol``'s outcome under the record the fold writes: an attempt per
    accepted SOLUTION, and the accepted MITIGATIONs' ids."""
    accepted = [a for a in actions if a.state == "accepted"]
    attempts = [
        AttemptOutcome(action_id=a.action_id)
        for a in accepted
        if a.action_type == InvestigationActionType.SOLUTION
    ]
    mitigations = [
        a.action_id
        for a in accepted
        if a.action_type == InvestigationActionType.MITIGATION
    ]
    return solution_outcome(
        sol,
        actions,
        CaseOutcome.model_construct(
            attempts=attempts, accepted_mitigation_ids=mitigations
        ),
    )


class TestSolutionOutcome:
    def test_accepted_action_is_applied(self):
        sol = _solution("bump memory", ["kubectl set resources y"])
        actions = [_action("bump memory", ["kubectl set resources y"], "accepted")]
        assert _outcome(sol, actions) == SolutionOutcome.APPLIED

    def test_superseded_action_is_failed(self):
        sol = _solution("restart pod", ["kubectl delete pod x"])
        actions = [_action("restart pod", ["kubectl delete pod x"], "superseded")]
        assert _outcome(sol, actions) == SolutionOutcome.FAILED

    def test_rejected_action_is_failed(self):
        # Defensive: no engine path currently sets a ProposedAction to "rejected",
        # but the state is in the model's vocabulary, so a rejected fix must never
        # surface as remediation if one is ever introduced.
        sol = _solution("restart pod", ["kubectl delete pod x"])
        actions = [_action("restart pod", ["kubectl delete pod x"], "rejected")]
        assert _outcome(sol, actions) == SolutionOutcome.FAILED

    def test_earlier_executed_solution_stays_applied(self):
        # Regression guard: an earlier executed (accepted) SOLUTION must NOT be
        # demoted just because a later SOLUTION exists — executed-then-failed is
        # indistinguishable from one step of a compound remediation, so both
        # executed fixes stay APPLIED (never wrongly drop a fix the user ran).
        a = _solution("restart pod", ["kubectl delete pod x"])
        b = _solution("bump memory", ["kubectl set resources y"])
        actions = [
            _action("restart pod", ["kubectl delete pod x"], "accepted", turn=1),
            _action("bump memory", ["kubectl set resources y"], "accepted", turn=3),
        ]
        assert _outcome(a, actions) == SolutionOutcome.APPLIED
        assert _outcome(b, actions) == SolutionOutcome.APPLIED

    def test_executed_solution_with_later_superseded_offer_stays_applied(self):
        # Regression guard: an executed fix A plus a later never-run (superseded)
        # SOLUTION offer B — A must stay APPLIED (not blocked/dropped), B is FAILED.
        a = _solution("restart pod", ["kubectl delete pod x"])
        b = _solution("bump memory", ["kubectl set resources y"])
        actions = [
            _action("restart pod", ["kubectl delete pod x"], "accepted", turn=1),
            _action("bump memory", ["kubectl set resources y"], "superseded", turn=3),
        ]
        assert _outcome(a, actions) == SolutionOutcome.APPLIED
        assert _outcome(b, actions) == SolutionOutcome.FAILED

    def test_diagnostic_downgraded_accepted_is_failed(self):
        # A SOLUTION the engine downgraded to DIAGNOSTIC (M5/3D) still creates a
        # Solution carrying the commands; if its DIAGNOSTIC action is accepted on
        # resolution it must NOT be laundered as remediation.
        sol = _solution("tail the logs", ["kubectl logs x"])
        actions = [
            _action(
                "tail the logs",
                ["kubectl logs x"],
                "accepted",
                action_type=InvestigationActionType.DIAGNOSTIC,
                turn=1,
            )
        ]
        assert _outcome(sol, actions) == SolutionOutcome.FAILED

    def test_pending_action_is_proposed(self):
        sol = _solution("restart pod", ["kubectl delete pod x"])
        actions = [_action("restart pod", ["kubectl delete pod x"], "pending")]
        assert _outcome(sol, actions) == SolutionOutcome.PROPOSED

    def test_no_matching_action_is_proposed(self):
        sol = _solution("restart pod", ["kubectl delete pod x"])
        actions = [_action("something else", ["true"], "superseded")]
        assert _outcome(sol, actions) == SolutionOutcome.PROPOSED

    def test_empty_actions_is_proposed(self):
        sol = _solution("restart pod", ["kubectl delete pod x"])
        assert _outcome(sol, []) == SolutionOutcome.PROPOSED

    def test_accepted_wins_over_superseded_sibling(self):
        # Two same-content actions (a re-proposal): if any was executed, the
        # solution counts as applied — the classifier biases to inclusion so a
        # real fix is never wrongly dropped.
        sol = _solution("bump memory", ["cmd"])
        actions = [
            _action("bump memory", ["cmd"], "superseded"),
            _action("bump memory", ["cmd"], "accepted"),
        ]
        assert _outcome(sol, actions) == SolutionOutcome.APPLIED

    def test_commands_must_match_not_just_description(self):
        # Same description, different commands → not the same proposal.
        sol = _solution("restart pod", ["kubectl delete pod A"])
        actions = [_action("restart pod", ["kubectl delete pod B"], "superseded")]
        assert _outcome(sol, actions) == SolutionOutcome.PROPOSED

    def test_solution_without_correlatable_content_is_proposed(self):
        # A longterm-fix-only solution carries no description/commands to match
        # an action on → surfaced as an unconfirmed proposal, never dropped.
        sol = Solution(
            solution_type=SolutionType.CONFIG_CHANGE,
            title="Solution: fix",
            longterm_fix="Migrate to a connection pool",
        )
        actions = [_action("anything", ["cmd"], "superseded")]
        assert _outcome(sol, actions) == SolutionOutcome.PROPOSED


# ---------------------------------------------------------------------------
# The oracle: main's classification, but for an accepted action the record
# does not hold
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(corpus.ALL))
def test_each_corpus_case_reads_what_main_did(name):
    """The outcomes, ``has_actionable_solution`` and the harvest's blocks."""
    assert (
        corpus.observe(corpus.build(name), solution_outcome) == _ORACLE["corpus"][name]
    )


def test_the_corpus_oracle_holds_each_outcome():
    """A positive control: the comparison above covers every outcome."""
    seen = {o for entry in _ORACLE["corpus"].values() for o in entry["outcomes"]}
    assert seen == {o.value for o in SolutionOutcome}
    assert set(_ORACLE["corpus"]) == set(corpus.ALL)


@pytest.mark.parametrize("name", sorted(corpus.MATRIX))
def test_each_matrix_cell_changes_only_an_applied_the_record_does_not_hold(name):
    """Amendment 1: ``main``'s FAILED rule is kept. An accepted SOLUTION on an
    absent or stale record reads PROPOSED, surfaced and never dropped (with a
    superseded sibling too), and an accepted MITIGATION too, since the record
    holds its id (#3216 S6b), not its type."""
    state, _, record, _ = corpus.MATRIX[name]
    main = SolutionOutcome(_ORACLE["matrix"][name])
    unheld = state == "accepted" and record in ("absent", "stale")
    want = SolutionOutcome.PROPOSED if unheld and main == "applied" else main
    assert solution_outcome(*corpus._cell(*corpus.MATRIX[name])) == want
    assert set(_ORACLE["matrix"]) == set(corpus.MATRIX)
