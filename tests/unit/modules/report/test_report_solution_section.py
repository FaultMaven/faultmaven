"""The report's fix sections list what was DONE, from the record, once per
fix (#3140 S4b-2, #2410).

The engine mints one ``Solution`` per LLM fix proposal and never stamps its
lifecycle fields, so ``case.solutions`` accumulates every re-proposal of the
same remediation (fm#1091). The report classified every row by content, so
one executed fix the model proposed twice in the same words was listed twice
under "Solution Applied" (#2410), and Mitigation Status listed every row,
superseded ones included.

Now the report lists one entry per fix: the record's attempts and the
accepted mitigations, the first action of each content, each through its
first content-matched ``Solution``; then the matched ``Solution`` of each
pending SOLUTION's content, unless it restates an applied one, and each
``Solution`` no action matches, once per content (ruling R2). A pending
MITIGATION is listed under Mitigation Status, through its ``Solution`` or by
its description (#3140 S4c-2b, ruling Q1/Q2), and a pending DIAGNOSTIC
nowhere (Q3). With no terminal record, or no
``ProposedAction``, the solutions are listed as proposed, saying why (G2,
D1b, ruling R1). The closed shapes below are those of the
dev-DB cases the S4b-2 Mitigation Status table pins (#3140, round 125).
"""

from datetime import UTC, datetime

import pytest

from faultmaven.core.investigation.outcome import compute_case_outcome
from faultmaven.core.investigation.terminal_transitions import (
    _execute_closed_transition,
)
from faultmaven.modules.case.contracts import (
    NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
    AttemptOutcome,
    ClosureReason,
    FixWindowRecord,
    FixWindowState,
    MitigationRecord,
    WritePoint,
)
from faultmaven.modules.case.domain.models.case import Case
from faultmaven.modules.case.domain.models.conclusion import (
    ConfidenceLevel,
    RootCauseConclusion,
)
from faultmaven.modules.case.domain.models.lifecycle import CaseState
from faultmaven.modules.case.domain.models.problem import InquiryData
from faultmaven.modules.case.domain.models.solution import (
    InvestigationActionType,
    ProposedAction,
    Solution,
    SolutionType,
)
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.unit.core.investigation.bound_rows import mitigated
from tests.unit.core.investigation.test_refutation_needs_data_1911 import (
    _case as _investigating_case,
)

pytestmark = pytest.mark.unit

_SOLUTION = InvestigationActionType.SOLUTION
_MITIGATION = InvestigationActionType.MITIGATION
_DIAGNOSTIC = InvestigationActionType.DIAGNOSTIC
#: The action ``bound_rows.mitigated`` accepts.
_REPLICA = "route orders to the replica"
_NO_ACTION = (
    "_No accepted action was recorded for this case, so whether any of these "
    "was applied is not stated here._"
)
_NO_RECORD = (
    "_The outcome record was unavailable, so whether any of these was "
    "accepted or applied is not stated here._"
)
_NO_MITIGATION_ACTION = (
    "_The mitigation's action was not recorded, so which of these, if any, "
    "it was is not stated here._"
)
_NOTES = (_NO_RECORD, _NO_MITIGATION_ACTION, _NO_ACTION)


def _resolved_case() -> Case:
    case = Case(
        case_id="case_aa0000000002",
        user_id="user_x",
        enterprise_id="org_x",
        title="Checkout OOMKills",
        description="checkout-api is OOM-killed since v2.14.0.",
        state=CaseState.INVESTIGATING,
        created_at=datetime(2026, 8, 18, 10, 0, 0, tzinfo=UTC),
        inquiry=InquiryData(
            proposed_problem_statement="checkout-api is OOM-killed",
            problem_statement_confirmed=True,
        ),
    )
    case.root_cause_conclusion = RootCauseConclusion(
        root_cause="An unbounded cache met a lowered memory limit",
        mechanism="the cache grows past the 512Mi cgroup limit",
        confidence_level=ConfidenceLevel.CONFIDENT,
        likelihood=0.8,
    )
    terminal_at = datetime(2026, 8, 18, 12, 0, 0, tzinfo=UTC)
    object.__setattr__(case, "state", CaseState.RESOLVED)
    object.__setattr__(case, "resolved_at", terminal_at)
    object.__setattr__(case, "closed_at", terminal_at)
    return case


def _solution(description: str, title: str = "Solution: SolutionType.CONFIG_CHANGE"):
    return Solution(
        solution_type=SolutionType.CONFIG_CHANGE,
        title=title,
        immediate_action=description,
    )


def _action(
    case_id: str,
    description: str,
    state: str,
    turn: int,
    action_type: InvestigationActionType = _SOLUTION,
    accepted_in_turn: int | None = None,
) -> ProposedAction:
    if state == "accepted" and accepted_in_turn is None:
        accepted_in_turn = turn
    return ProposedAction(
        case_id=case_id,
        action_type=action_type,
        description=description,
        proposed_in_turn=turn,
        state=state,
        accepted_in_turn=accepted_in_turn,
    )


def _folded(case: Case) -> Case:
    """``case`` with the record its RESOLVED write folds."""
    case.progress.outcome = compute_case_outcome(None, case, at=WritePoint.RESOLVED)
    return case


async def _resolution(case: Case) -> str:
    return await ReportGenerationService()._generate_resolution_summary(
        case, {"duration": "38 minutes"}
    )


def _section(report: str, heading: str) -> str:
    start = report.index(heading)
    return report[start : report.index("\n## ", start + 1)]


# ---------------------------------------------------------------------------
# The resolution summary
# ---------------------------------------------------------------------------


async def test_only_the_executed_fix_is_reported_as_applied():
    """The live shape from fm#1091: one superseded proposal, one accepted, one
    still pending. Exactly the accepted one is the fix."""
    case = _resolved_case()
    superseded, applied, pending = (
        "Restore the limit to 1Gi and bound the cache",
        "Bound orderSummaryCache and restore the limit to 1Gi, deploy rev 11",
        "Bound the cache at 50,000 entries and restore the limit to 1Gi",
    )
    case.solutions = [_solution(s) for s in (superseded, applied, pending)]
    case.proposed_actions = [
        _action(case.case_id, superseded, "superseded", 4),
        _action(case.case_id, applied, "accepted", 5),
        _action(case.case_id, pending, "pending", 7),
    ]

    summary = await _resolution(_folded(case))

    assert "## Solution Applied" in summary
    assert applied in summary
    # A superseded proposal was never run — reporting it as applied is the
    # over-claim the runbook boundary already refuses.
    assert superseded not in summary
    # A proposal still pending at resolution is not the applied fix either.
    assert pending not in summary
    # One numbered entry, not three.
    assert "**1. Config change**" in summary
    assert "**2. Config change**" not in summary


async def test_2410_one_executed_fix_proposed_twice_is_listed_once():
    """#2410's shape: the model proposed the fix twice in the same words, so
    two rows match the one accepted action; the user ran it once."""
    case = _resolved_case()
    fix = "Roll back order-processing to v2.1.2"
    case.solutions = [_solution(fix), _solution(fix)]
    case.proposed_actions = [_action(case.case_id, fix, "accepted", 6)]

    section = _section(await _resolution(_folded(case)), "## Solution Applied")

    assert section.count(fix) == 1
    assert "**2." not in section


async def test_pending_fix_still_shows_when_only_a_stop_gap_was_executed():
    """An accepted MITIGATION is an executed action, and offer supersession
    never touches mitigations — so the permanent fix pending beside it is a
    distinct remediation, not a restatement of the stop-gap. Dropping it
    would delete the actual fix from the summary."""
    case = _resolved_case()
    stop_gap = "Restart the checkout-api pods to stop the bleeding"
    permanent = "Bound orderSummaryCache and restore the memory limit to 1Gi"
    case.solutions = [_solution(stop_gap), _solution(permanent)]
    case.proposed_actions = [
        _action(case.case_id, stop_gap, "accepted", 2, action_type=_MITIGATION),
        _action(case.case_id, permanent, "pending", 6),
    ]

    summary = await _resolution(_folded(case))

    assert stop_gap in _section(summary, "## Solution Applied")
    proposed = _section(summary, "## Proposed Solution")
    assert permanent in proposed
    assert "_The permanent fix below was proposed but not recorded" in proposed
    # Order: what was done, then what is still outstanding.
    assert summary.index("## Solution Applied") < summary.index("## Proposed Solution")


async def test_standing_proposal_is_labeled_a_proposal_when_nothing_was_executed():
    # Instrumented, but the fix was never run: the summary shows it as the
    # standing proposal rather than claiming it was applied.
    case = _resolved_case()
    fix = "Bound the cache and restore the limit"
    case.solutions = [_solution(fix)]
    case.proposed_actions = [_action(case.case_id, fix, "pending", 5)]

    summary = await _resolution(_folded(case))

    assert "## Proposed Solution" in summary
    assert "## Solution Applied" not in summary
    assert "No fix was recorded as executed" in summary
    assert fix in summary


async def test_only_never_executed_proposals_yields_no_fix_section():
    # Every proposal was superseded or rejected: there is nothing honest to put
    # under either heading, so the section is omitted (the report still renders).
    case = _resolved_case()
    rejected = "Restart the pod and hope"
    case.solutions = [_solution(rejected)]
    case.proposed_actions = [_action(case.case_id, rejected, "rejected", 3)]

    summary = await _resolution(_folded(case))

    assert "## Solution Applied" not in summary
    assert "## Proposed Solution" not in summary
    assert rejected not in summary
    assert "## Root Cause" in summary
    assert "## Timeline" in summary


async def test_applied_entries_are_one_per_fix_in_acceptance_order():
    """Proposed in one order, accepted in the other, an undated acceptance
    last; a second accepted action of the same content is the same fix
    (#2410); an accepted action that matches no Solution is listed by its
    description."""
    case = _resolved_case()
    first, second, bare = "Raise the pool to 100", "Add a pgbouncer", "Drain node-7"
    case.solutions = [_solution(second), _solution(first)]
    case.proposed_actions = [
        _action(case.case_id, bare, "accepted", 2, action_type=_MITIGATION),
        _action(case.case_id, second, "accepted", 3, accepted_in_turn=8),
        _action(case.case_id, first, "accepted", 4, accepted_in_turn=5),
        _action(case.case_id, first, "accepted", 6, accepted_in_turn=7),
    ]
    case.proposed_actions[0].accepted_in_turn = None

    section = _section(await _resolution(_folded(case)), "## Solution Applied")

    assert section.rstrip("\n").split("\n\n")[1:] == [
        "**1. Config change**",
        first,
        "**2. Config change**",
        second,
        "**3.**",
        bare,
    ]


async def test_a_proposal_restated_by_two_pending_actions_is_listed_once():
    case = _resolved_case()
    fix = "Bound the cache and restore the limit"
    case.solutions = [_solution(fix)]
    case.proposed_actions = [
        _action(case.case_id, fix, "pending", 4),
        _action(case.case_id, fix, "pending", 6),
    ]

    proposed = _section(await _resolution(_folded(case)), "## Proposed Solution")

    assert proposed.count(fix) == 1


async def test_a_solution_no_action_matches_stays_the_proposal():
    """Ruling R2: an uncorrelated row is a standing proposal, as before; the
    permanent fix must not vanish beside an executed stop-gap."""
    case = _resolved_case()
    stop_gap, permanent = "Restart the pods", "Bound the cache at 50,000 entries"
    case.solutions = [_solution(permanent)]
    case.proposed_actions = [
        _action(case.case_id, stop_gap, "accepted", 2, action_type=_MITIGATION)
    ]

    summary = await _resolution(_folded(case))

    assert stop_gap in _section(summary, "## Solution Applied")
    assert permanent in _section(summary, "## Proposed Solution")


async def test_two_unmatched_rows_of_one_fix_are_one_proposal():
    """Ruling R2's rows, once per content (#2410's rule)."""
    case = _resolved_case()
    stop_gap, permanent = "Restart the pods", "Bound the cache at 50,000 entries"
    case.solutions = [_solution(permanent), _solution(permanent)]
    case.proposed_actions = [
        _action(case.case_id, stop_gap, "accepted", 2, action_type=_MITIGATION)
    ]

    proposed = _section(await _resolution(_folded(case)), "## Proposed Solution")

    assert proposed.count(permanent) == 1


async def test_unmatched_rows_with_no_content_are_each_a_proposal():
    """A row with no text and no commands (its fix in ``longterm_fix``) has no
    content key to share, so none restates another: each stays a proposal
    (ruling R2)."""
    case = _resolved_case()
    fixes = ["Drain node-7", "Cordon node-7"]
    case.solutions = [
        Solution(
            solution_type=SolutionType.CONFIG_CHANGE,
            title=fix,
            immediate_action="",
            longterm_fix=fix,
        )
        for fix in fixes
    ]
    case.proposed_actions = [
        _action(
            case.case_id, "Restart the pods", "accepted", 2, action_type=_MITIGATION
        )
    ]

    proposed = _section(await _resolution(_folded(case)), "## Proposed Solution")

    assert [p for p in proposed.split("\n\n") if p.startswith("**")] == [
        f"**1. {fixes[0]}**",
        f"**2. {fixes[1]}**",
    ]


@pytest.mark.parametrize("state", ["superseded", "rejected"])
async def test_an_attempt_whose_action_no_longer_reads_accepted_is_not_listed(state):
    """The record's attempt is listed only while its action reads accepted."""
    case = _resolved_case()
    fix = "Bound the cache and restore the limit"
    case.solutions = [_solution(fix)]
    case.proposed_actions = [_action(case.case_id, fix, "accepted", 5)]
    _folded(case)
    assert case.progress.outcome.attempts, "premise: attempted"
    case.proposed_actions[0].state = state

    assert "## Solution Applied" not in await _resolution(case)


async def test_a_solution_restating_the_applied_mitigation_is_still_permanent():
    """The attempted SOLUTION is one entry with the mitigation of its text,
    but it ran, so a pending fix beside it restates it and is not the
    permanent fix still outstanding."""
    case = _resolved_case()
    fix, other = "Raise the pool to 100", "Add a pgbouncer"
    case.solutions = [_solution(fix), _solution(other)]
    case.proposed_actions = [
        _action(case.case_id, fix, "accepted", 3, action_type=_MITIGATION),
        _action(case.case_id, fix, "accepted", 5),
        _action(case.case_id, other, "pending", 6),
    ]

    summary = await _resolution(_folded(case))

    assert _section(summary, "## Solution Applied").count(fix) == 1
    assert "## Proposed Solution" not in summary and other not in summary


async def test_a_case_with_no_proposed_action_lists_its_solutions_as_proposed():
    """D1b (#3140): nothing records that a specific action ran, so the
    solutions are not stated as applied (#787's refusal)."""
    case = _resolved_case()
    fix = "Bound the cache and restore the limit"
    case.solutions = [_solution(fix)]

    summary = await _resolution(_folded(case))

    proposed = _section(summary, "## Solutions Proposed")
    assert proposed.split("\n\n")[1:3] == [_NO_ACTION, "**1. Config change**"]
    assert fix in proposed
    assert "## Solution Applied" not in summary


@pytest.mark.parametrize("actions", [True, False], ids=["actions", "no-actions"])
async def test_with_no_record_the_section_says_the_record_was_unavailable(actions):
    """G2 (#3140): no derivation stands in for the record, and its note wins
    over D1b's when the actions are missing too."""
    case = _resolved_case()
    fix = "Bound the cache and restore the limit"
    case.solutions = [_solution(fix)]
    if actions:
        case.proposed_actions = [_action(case.case_id, fix, "accepted", 5)]

    summary = await _resolution(case)

    proposed = _section(summary, "## Solutions Proposed")
    assert proposed.split("\n\n")[1] == _NO_RECORD
    assert fix in proposed and _NO_ACTION not in summary
    assert "## Solution Applied" not in summary


# ---------------------------------------------------------------------------
# The closure summary: a declined close's fix, and Mitigation Status
# ---------------------------------------------------------------------------


def _mitigated_case(*rows: tuple[str, str, InvestigationActionType, int]) -> Case:
    """A verified problem with ``bound_rows.mitigated``'s mitigation accepted
    at 6 and relieved at 7, then one action and its ``Solution`` per row
    ``(text, state, type, turn)`` (an accepted one accepted that turn)."""
    case = _investigating_case()
    mitigated(case, attempt=6, relief=7)
    case.solutions = []
    for text, state, kind, turn in rows:
        case.proposed_actions.append(_action(case.case_id, text, state, turn, kind))
        case.solutions.append(_solution(text, title=f"Fix: {text}"))
    return case


async def _closed(case: Case, reason: ClosureReason) -> str:
    """The closure summary of ``case`` closed through the close executor,
    which folds the terminal record."""
    _execute_closed_transition(case, "user", reason)
    return await ReportGenerationService()._generate_closure_summary(case, {})


def _entries(section: str) -> list[str]:
    """The section's entry titles, and the proposed list's label, in order."""
    return [p for p in section.split("\n\n") if p.startswith("**")]


async def test_mitigation_status_lists_the_applied_then_the_proposed():
    """``case_3c6851be0c1b``'s shape: the accepted mitigation (6), a
    superseded diagnostic (8) and an accepted solution (11) give the two
    applied entries in acceptance order, and the superseded row drops; a
    pending fix follows under the label."""
    case = _mitigated_case(
        ("Pin the auth pool size", "superseded", _DIAGNOSTIC, 8),
        ("Rotate the signing key", "accepted", _SOLUTION, 10),
        ("Add a second gateway", "pending", _SOLUTION, 12),
    )
    case.solutions.insert(0, _solution(_REPLICA, title=f"Fix: {_REPLICA}"))
    case.proposed_actions[2].accepted_in_turn = 11

    report = await _closed(case, ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE)

    assert _entries(_section(report, "## Mitigation Status")) == [
        f"**1. Fix: {_REPLICA}**",
        "**2. Fix: Rotate the signing key**",
        "**Proposed, not recorded as executed:**",
        "**1. Fix: Add a second gateway**",
    ]
    assert "Pin the auth pool size" not in report


@pytest.mark.parametrize(
    "restated",
    [_MITIGATION, _DIAGNOSTIC],
    ids=["case_9f5eee387914", "case_b4306c61d5ee"],
)
async def test_a_pending_restatement_of_an_applied_fix_is_not_proposed(restated):
    """G1 (#3140): a pending action (a mitigation, or an engine-downgraded
    diagnostic) whose content matches the accepted mitigation is that fix,
    not a second one still proposed; it is not superseded, so only the
    content rule drops it. Its two rows render once, as applied."""
    case = _mitigated_case(
        ("Point checkout at the replica", "superseded", _SOLUTION, 4),
        (_REPLICA, "pending", restated, 5),
        ("Add a read-only replica", "pending", _MITIGATION, 7),
    )
    case.solutions.insert(2, _solution(_REPLICA, title=f"Fix: {_REPLICA}"))

    report = await _closed(case, ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE)

    assert _entries(_section(report, "## Mitigation Status")) == [
        f"**1. Fix: {_REPLICA}**",
        "**Proposed, not recorded as executed:**",
        "**1. Fix: Add a read-only replica**",
    ]


async def test_2410_mitigation_status_and_a_declined_close_list_one_entry():
    """#2410 on the closure summary: two rows of the accepted mitigation's
    text are one Mitigation Status entry, and two of an accepted solution's
    one entry under a declined close's Solution Applied."""
    case = _mitigated_case()
    case.solutions = [_solution(_REPLICA, title=f"Fix: {_REPLICA}")] * 2
    status = _section(
        await _closed(case, ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE),
        "## Mitigation Status",
    )
    assert _entries(status) == [f"**1. Fix: {_REPLICA}**"]

    fix = "Rotate the signing key"
    case = _mitigated_case((fix, "accepted", _SOLUTION, 8))
    case.solutions.append(_solution(fix, title=f"Fix: {fix}"))
    report = await _closed(case, ClosureReason.RESOLUTION_DECLINED)
    # The mitigation, with no Solution of its text, by its description.
    assert _entries(_section(report, "## Solution Applied")) == [
        "**1.**",
        f"**2. Fix: {fix}**",
    ]
    assert "## Mitigation Status" not in report


# ---------------------------------------------------------------------------
# Every close states the fix its record holds (#3653)
# ---------------------------------------------------------------------------

_DEFERRED = "Set the pool limit to 200 and reload"


def _deferring(*rows: tuple[str, str, InvestigationActionType, int]) -> Case:
    """``_mitigated_case`` without its mitigation."""
    case = _investigating_case()
    for text, state, kind, turn in rows:
        case.proposed_actions.append(_action(case.case_id, text, state, turn, kind))
        case.solutions.append(_solution(text, title=f"Fix: {text}"))
    return case


async def test_3653_a_deferred_close_with_no_mitigation_states_its_fix():
    """The closure label says the fix is documented; the summary names it, as
    a proposal not recorded as executed. A superseded one stays out."""
    case = _deferring(
        ("Restart the pool nightly", "superseded", _SOLUTION, 3),
        (_DEFERRED, "pending", _SOLUTION, 4),
    )

    report = await _closed(case, ClosureReason.SOLUTION_DEFERRED)

    section = _section(report, "## Proposed Solution")
    assert _entries(section) == [f"**1. Fix: {_DEFERRED}**"]
    assert "No fix was recorded as executed" in section
    assert "when the case closed" in section
    assert "## Mitigation Status" not in report
    assert "Restart the pool nightly" not in report


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "pending"])
async def test_3653_a_deferred_close_with_a_mitigation_lists_its_fix_once(accepted):
    row = (_DEFERRED, "pending", _SOLUTION, 9)
    case = (
        _mitigated_case(row)
        if accepted
        else _deferring((_REPLICA, "pending", _MITIGATION, 6), row)
    )

    report = await _closed(case, ClosureReason.SOLUTION_DEFERRED)

    status = _section(report, "## Mitigation Status")
    assert report.count(f"Fix: {_DEFERRED}**") == 1
    assert f"Fix: {_DEFERRED}**" in status.split("**Proposed, not recorded")[1]
    assert "## Proposed Solution" not in report


async def test_3653_a_deferred_close_lists_an_executed_fix_as_applied():
    case = _deferring((_DEFERRED, "accepted", _SOLUTION, 4))

    report = await _closed(case, ClosureReason.SOLUTION_DEFERRED)

    assert _entries(_section(report, "## Solution Applied")) == [
        f"**1. Fix: {_DEFERRED}**"
    ]
    assert "## Proposed Solution" not in report


async def test_3653_a_deferred_close_after_an_executed_fix_states_both():
    """The first fix ran and did not settle the case; the one proposed after
    it is what the close defers."""
    case = _deferring(
        ("Restart the pool", "accepted", _SOLUTION, 3),
        (_DEFERRED, "pending", _SOLUTION, 6),
    )

    report = await _closed(case, ClosureReason.SOLUTION_DEFERRED)

    assert _entries(_section(report, "## Solution Applied")) == [
        "**1. Fix: Restart the pool**"
    ]
    proposed = _section(report, "## Proposed Solution")
    assert _entries(proposed) == [f"**1. Fix: {_DEFERRED}**"]
    assert "proposed but not recorded as executed" in proposed.replace("\n", " ")


async def test_3653_a_deferred_close_with_no_action_lists_its_solutions_once():
    case = _deferring()
    case.solutions = [_solution(_DEFERRED, title=f"Fix: {_DEFERRED}")]

    report = await _closed(case, ClosureReason.SOLUTION_DEFERRED)

    assert _NO_ACTION in _section(report, "## Solutions Proposed")
    assert report.count(f"Fix: {_DEFERRED}**") == 1


#: The closes that leave the problem open and take no fix section of their own.
_UNRESOLVED = [
    ClosureReason.SOLUTION_DEFERRED,
    ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE,
    ClosureReason.CLOSED_RCA_INFEASIBLE,
    ClosureReason.CLOSED_RESTATEMENT_HELD,
    ClosureReason.MITIGATION_SUFFICIENT,
]


@pytest.mark.parametrize("reason", _UNRESOLVED)
async def test_3653_the_record_decides_not_the_reason(reason):
    """A fix that ran and one still proposed are stated on every such close,
    each once and each as what it is."""
    case = _deferring(
        ("Restart the pool", "accepted", _SOLUTION, 3),
        (_DEFERRED, "pending", _SOLUTION, 6),
    )

    report = await _closed(case, reason)

    assert _entries(_section(report, "## Solution Applied")) == [
        "**1. Fix: Restart the pool**"
    ]
    assert _entries(_section(report, "## Proposed Solution")) == [
        f"**1. Fix: {_DEFERRED}**"
    ]
    assert report.count(f"Fix: {_DEFERRED}**") == 1


@pytest.mark.parametrize("reason", _UNRESOLVED)
async def test_3653_a_close_whose_case_holds_no_fix_has_no_fix_section(reason):
    report = await _closed(_deferring(), reason)
    assert "## Solution" not in report and "## Proposed Solution" not in report


@pytest.mark.parametrize("reason", _UNRESOLVED)
async def test_3653_a_fix_only_proposed_is_stated_as_not_executed(reason):
    report = await _closed(_deferring((_DEFERRED, "pending", _SOLUTION, 4)), reason)
    section = _section(report, "## Proposed Solution")
    assert _entries(section) == [f"**1. Fix: {_DEFERRED}**"]
    assert "No fix was recorded as executed" in section


@pytest.mark.parametrize("reason", _UNRESOLVED)
async def test_3653_a_close_with_no_action_lists_its_solutions(reason):
    case = _deferring()
    case.solutions = [_solution(_DEFERRED, title=f"Fix: {_DEFERRED}")]
    report = await _closed(case, reason)
    assert _NO_ACTION in _section(report, "## Solutions Proposed")
    assert report.count(f"Fix: {_DEFERRED}**") == 1


async def test_3653_a_solution_no_action_matches_is_not_beside_an_executed_fix():
    """It may be the executed fix in other words (fm#1091): never stated as a
    permanent fix still to do."""
    case = _deferring(("Restart the pool", "accepted", _SOLUTION, 3))
    case.solutions.append(_solution("Restart the connection pool", title="Fix: again"))
    report = await _closed(case, ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE)
    assert "## Solution Applied" in report
    assert "## Proposed Solution" not in report and "Fix: again" not in report


def _refused(*, reported=None, reason="its root cause was not established"):
    """A fix M5 refused: the usual one where no cause was identified."""
    case = _deferring((_DEFERRED, "pending", _DIAGNOSTIC, 4))
    (action,) = case.proposed_actions
    action.downgrade_reason, action.reported_done_in_turn = reason, reported
    return case


@pytest.mark.parametrize("reason", [*_UNRESOLVED, ClosureReason.CLOSED_FALSE_ALARM])
async def test_3653_a_reported_change_is_named_as_what_the_user_reported(reason):
    """It registered as no fix, so it is neither applied nor proposed."""
    report = await _closed(_refused(reported=6), reason)
    section = _section(report, "## Changes Reported")
    assert _entries(section) == [f"**1. Fix: {_DEFERRED}**"]
    assert "Reported at turn 6." in section
    assert "not registered as a fix" in section.replace("\n", " ")
    for heading in ("## Solution Applied", "## Proposed Solution", "## Fixes Sugg"):
        assert heading not in report


@pytest.mark.parametrize("reason", _UNRESOLVED)
async def test_3653_a_refused_fix_is_named_as_one_whose_cause_was_not_established(
    reason,
):
    report = await _closed(_refused(), reason)
    section = _section(report, "## Fixes Suggested, Cause Not Established")
    assert _entries(section) == [f"**1. Fix: {_DEFERRED}**"]
    assert "not recorded as executed" in section
    assert "## Changes Reported" not in report


async def test_3653_a_false_alarm_names_no_refused_fix():
    report = await _closed(_refused(), ClosureReason.CLOSED_FALSE_ALARM)
    assert _DEFERRED not in report


async def test_3653_a_diagnostic_or_refused_workaround_is_no_suggested_fix():
    diagnostic = _refused(reason=None)
    workaround = _refused(reason=NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON)
    for case in (diagnostic, workaround):
        report = await _closed(case, ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE)
        assert _DEFERRED not in report


async def test_3653_a_refused_fix_since_offered_is_listed_once():
    case = _refused()
    case.proposed_actions.append(
        _action(case.case_id, _DEFERRED, "pending", 7, _SOLUTION)
    )
    report = await _closed(case, ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE)
    assert "## Proposed Solution" in report and "## Fixes Suggested" not in report
    assert report.count(f"Fix: {_DEFERRED}**") == 1


async def test_3653_a_false_alarm_with_a_mitigation_proposes_nothing():
    """The section that renders does not change what a false alarm says."""
    case = _deferring(
        (_REPLICA, "pending", _MITIGATION, 3), (_DEFERRED, "pending", _SOLUTION, 5)
    )
    report = await _closed(case, ClosureReason.CLOSED_FALSE_ALARM)
    assert _DEFERRED not in report and _REPLICA not in report
    assert "No mitigation was recorded" not in report


async def test_3653_a_false_alarm_states_what_ran_and_proposes_nothing():
    """The problem was never present: a change the user made stays on record,
    and no fix is left to propose."""
    case = _deferring(
        ("Restart the pool", "accepted", _SOLUTION, 3),
        (_DEFERRED, "pending", _SOLUTION, 6),
    )

    report = await _closed(case, ClosureReason.CLOSED_FALSE_ALARM)

    assert _entries(_section(report, "## Solution Applied")) == [
        "**1. Fix: Restart the pool**"
    ]
    assert _DEFERRED not in report


async def test_3653_a_false_alarm_with_no_action_lists_no_solution():
    case = _deferring()
    case.solutions = [_solution(_DEFERRED, title=f"Fix: {_DEFERRED}")]
    report = await _closed(case, ClosureReason.CLOSED_FALSE_ALARM)
    assert _DEFERRED not in report


# ---------------------------------------------------------------------------
# The three notes, each on its shape, in both summaries (G2, D1b, ruling R1)
# ---------------------------------------------------------------------------

_SHAPES = {
    "no-record": _NO_RECORD,
    "mitigation-no-action": _NO_MITIGATION_ACTION,
    "no-action": _NO_ACTION,
}
_FIX = "Bound the cache and restore the limit"


async def _resolution_of(shape: str) -> str:
    case = _resolved_case()
    case.solutions = [_solution(_FIX)]
    if shape != "no-action":
        case.progress.mitigation = MitigationRecord(proposed_at_turn=1, accepted=True)
    if shape != "no-record":
        _folded(case)
    return await _resolution(case)


async def _closure_of(shape: str) -> str:
    """A mitigated close, or with no mitigation a declined close (the one
    close that renders its fixes without one); no action either way."""
    if shape == "no-action":
        case = _investigating_case()
        reason = ClosureReason.RESOLUTION_DECLINED
    else:
        case = _mitigated_case()
        reason = ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE
    case.proposed_actions = []
    case.solutions = [_solution(_FIX)]
    _execute_closed_transition(case, "user", reason)
    if shape == "no-record":
        case.progress.outcome = None
    return await ReportGenerationService()._generate_closure_summary(case, {})


@pytest.mark.parametrize("summary", [_resolution_of, _closure_of])
@pytest.mark.parametrize("shape", sorted(_SHAPES))
async def test_each_note_states_why_on_its_own_shape(summary, shape):
    report = await summary(shape)
    proposed = _section(report, "## Solutions Proposed")
    assert proposed.split("\n\n")[1] == _SHAPES[shape]
    assert _FIX in proposed
    assert [note for note in _NOTES if note in report] == [_SHAPES[shape]]
    assert "## Solution Applied" not in report


# ---------------------------------------------------------------------------
# #3140 S4c-2b: a pending mitigation or diagnostic is no proposed fix (ruled
# Q1-Q3), and the window-0 note (Q4)
# ---------------------------------------------------------------------------

_NONE_RAN = "No mitigation was recorded as executed."
_ROTATE, _GATEWAY, _AUTOMATE = (
    "Rotate the AppRole secret-id",
    "Restart the api-gateway pods",
    "Automate the secret-id rotation",
)


def _pending(case: Case) -> Case:
    """``case_e68e6df4d3ff``'s actions: a pending DIAGNOSTIC, MITIGATION and
    SOLUTION, each with its ``Solution``."""
    for text, kind, turn in (
        (_ROTATE, _DIAGNOSTIC, 5),
        (_GATEWAY, _MITIGATION, 7),
        (_AUTOMATE, _SOLUTION, 9),
    ):
        case.proposed_actions.append(_action(case.case_id, text, "pending", turn, kind))
        case.solutions.append(_solution(text, title=f"Fix: {text}"))
    return case


@pytest.mark.parametrize("summary", ["resolution", "declined"])
async def test_the_proposed_solution_lists_no_pending_mitigation_or_diagnostic(
    summary,
):
    """Q1/Q2, Q3, amendment 3: only the pending SOLUTION is proposed. The
    diagnostic's content stays matched, so its Solution is not re-listed as
    one no action matches, and neither summary renders Mitigation Status."""
    if summary == "resolution":
        report = await _resolution(_folded(_pending(_resolved_case())))
    else:
        case = _pending(_investigating_case())
        report = await _closed(case, ClosureReason.RESOLUTION_DECLINED)

    assert _entries(_section(report, "## Proposed Solution")) == [
        f"**1. Fix: {_AUTOMATE}**"
    ]
    assert _GATEWAY not in report and _ROTATE not in report
    assert "## Mitigation Status" not in report


async def test_a_closed_case_lists_its_pending_mitigation_under_mitigation_status():
    """Q1/Q2: with no mitigation accepted, the section renders for the
    pending one, saying none ran, then lists it before the pending fix."""
    case = _pending(_investigating_case())

    report = await _closed(case, ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE)

    status = _section(report, "## Mitigation Status")
    assert status.split("\n\n")[1] == _NONE_RAN
    assert _entries(status) == [
        "**Proposed, not recorded as executed:**",
        f"**1. Fix: {_GATEWAY}**",
        f"**2. Fix: {_AUTOMATE}**",
    ]
    assert _ROTATE not in report


@pytest.mark.parametrize("on_record", [True, False], ids=["record", "action"])
async def test_none_ran_is_not_said_once_a_mitigation_was_accepted(on_record):
    """Amendment 4: an accepted mitigation on the record, or (the record's
    mitigation removed) an applied MITIGATION action, opens no such line."""
    case = _mitigated_case((_GATEWAY, "pending", _MITIGATION, 8))
    report = await _closed(case, ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE)
    if not on_record:
        case.progress.outcome.mitigation = None
        report = await ReportGenerationService()._generate_closure_summary(case, {})

    status = _section(report, "## Mitigation Status")
    assert _NONE_RAN not in report
    assert _entries(status) == [
        "**1.**",
        "**Proposed, not recorded as executed:**",
        f"**1. Fix: {_GATEWAY}**",
    ]


async def test_a_pending_mitigation_with_no_solution_is_listed_by_description():
    """Review item 1: the pending MITIGATION action itself is listed, so one
    with no ``Solution`` of its content still appears."""
    case = _investigating_case()
    case.solutions = []
    case.proposed_actions = [_action(case.case_id, _GATEWAY, "pending", 7, _MITIGATION)]

    report = await _closed(case, ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE)

    status = _section(report, "## Mitigation Status")
    assert status.rstrip("\n").split("\n\n")[1:] == [
        _NONE_RAN,
        "**Proposed, not recorded as executed:**",
        "**1.**",
        _GATEWAY,
    ]


async def test_an_accepted_mitigation_restating_an_applied_fix_still_ran():
    """Review item 2: the accepted MITIGATION is one applied entry with the
    earlier accepted SOLUTION of its text, but it ran, so the section does not
    say none was executed (``record.mitigation`` None)."""
    case = _investigating_case()
    case.solutions = []
    case.proposed_actions = [
        _action(case.case_id, "Restart gateway", "accepted", 5),
        _action(case.case_id, "Restart gateway", "accepted", 6, _MITIGATION),
        _action(case.case_id, "Scale gateway", "pending", 7, _MITIGATION),
    ]

    report = await _closed(case, ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE)

    assert case.progress.outcome.mitigation is None, "premise"
    status = _section(report, "## Mitigation Status")
    assert _NONE_RAN not in report
    assert status.rstrip("\n").split("\n\n")[1:] == [
        "**1.**",
        "Restart gateway",
        "**Proposed, not recorded as executed:**",
        "**1.**",
        "Scale gateway",
    ]


async def _status_of(*rows: tuple[str, str, int, InvestigationActionType]) -> str:
    """Mitigation Status of a case with no mitigation on its record, one
    action per row ``(text, state, turn, type)``, closed for insufficient
    evidence."""
    case = _investigating_case()
    case.solutions = []
    case.proposed_actions = [_action(case.case_id, *row) for row in rows]
    report = await _closed(case, ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE)
    assert case.progress.outcome.mitigation is None, "premise"
    return _section(report, "## Mitigation Status").rstrip("\n")


@pytest.mark.parametrize("row", [True, False], ids=["solution-row", "no-row"])
@pytest.mark.parametrize("mitigation_first", [False, True])
async def test_a_pending_mitigation_restating_a_pending_fix_is_listed_once(
    row, mitigation_first
):
    """Delta (A): a pending SOLUTION and a pending MITIGATION of one content.
    The section renders for the mitigation and lists the content once."""
    rows = [(_GATEWAY, "pending", 5, _SOLUTION), (_GATEWAY, "pending", 6, _MITIGATION)]
    case = _investigating_case()
    case.solutions = [_solution(_GATEWAY, title="Fix: X")] if row else []
    case.proposed_actions = [
        _action(case.case_id, *r) for r in (rows[::-1] if mitigation_first else rows)
    ]

    report = await _closed(case, ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE)

    status = _section(report, "## Mitigation Status")
    assert status.split("\n\n")[1] == _NONE_RAN
    assert _entries(status) == [
        "**Proposed, not recorded as executed:**",
        "**1. Fix: X**" if row else "**1.**",
    ]
    assert status.count(_GATEWAY) == 1


async def test_a_pending_mitigation_an_applied_fix_states_is_listed_as_applied():
    """Delta (D): the content renders once, as the applied entry."""
    status = await _status_of(
        (_GATEWAY, "accepted", 5, _SOLUTION), (_GATEWAY, "pending", 6, _MITIGATION)
    )
    assert status.split("\n\n")[1:] == [_NONE_RAN, "**1.**", _GATEWAY]


async def test_an_accepted_mitigation_renders_the_section_with_none_on_the_record():
    """Delta (E): an accepted MITIGATION action ran, so the section renders,
    and says nothing of none being executed."""
    status = await _status_of((_GATEWAY, "accepted", 6, _MITIGATION))
    assert status.split("\n\n")[1:] == ["**1.**", _GATEWAY]


async def test_a_pending_diagnostic_does_not_shadow_a_pending_fix_of_its_content():
    """Amendment 5: pending actions are split by type before the content
    de-duplication."""
    case = _resolved_case()
    case.solutions = [_solution(_AUTOMATE)]
    case.proposed_actions = [
        _action(case.case_id, _AUTOMATE, "pending", 4, _DIAGNOSTIC),
        _action(case.case_id, _AUTOMATE, "pending", 6),
    ]

    assert _AUTOMATE in _section(
        await _resolution(_folded(case)), "## Proposed Solution"
    )


_SEEN = "_No proposed fix was recorded as executed; before any fix was carried out "
_STANDING = "This was the standing proposal when the case resolved._"


@pytest.mark.parametrize(
    "state, note",
    [
        (
            FixWindowState.SUCCEEDED,
            f"{_SEEN}in the case, the cause and the problem were both seen gone. "
            f"{_STANDING}",
        ),
        (
            FixWindowState.FAILED,
            f"{_SEEN}in the case, the problem was seen gone, then seen again "
            f"(turn 5). {_STANDING}",
        ),
        (
            FixWindowState.UNKNOWN,
            "_No fix was recorded as executed; this was the standing proposal "
            "when the case resolved._",
        ),
    ],
)
async def test_the_standing_note_beside_window_0_takes_the_ruled_copy(state, note):
    """Q4: what window 0 saw, in the ruled window copy; a FAILED window 0 is
    a relapse (amendment 6: no relief guard); any other state keeps the
    sentence."""
    case = _resolved_case()
    case.solutions = [_solution(_AUTOMATE)]
    case.proposed_actions = [_action(case.case_id, _AUTOMATE, "pending", 6)]
    _folded(case).progress.outcome.attempts = [
        AttemptOutcome(window=FixWindowRecord(state=state, failure_turn=5))
    ]

    proposed = _section(await _resolution(case), "## Proposed Solution")

    assert proposed.split("\n\n")[1] == note
