"""The terminal cases the report's closure summary and confirming evidence are
compared on (#3140 stage S4b-1), and their capture.

Every case is built by the suite's builders and the engine's own steps, then
saved through a real write path, which folds its record: a turn's commit
(``commit_turn_plan``), the REST close (``CaseService.close_case``), the
engine's confirmation turn (RESOLVED) or the backfill's first record. No
record is written by hand. The corpus holds S4a's terminal cases
(``published_milestones_cases_2615``): the RESOLVED case, a REST close under
every ``ClosureReason`` and a closed relapse; and, here: a RESOLVED case and
a declined close with a mitigation beside their absence rows, a case resolved
before #1906 2a (its rows bind to nothing, its record the backfill's), #2500's
two-root shape, a RESOLVED write with a cause leg and no problem leg, three
cases with accepted actions and their Solutions (#3140 S4b-2: #2410's
restated fix, a stop-gap beside the pending fix, and a Mitigation Status
over superseded, pending and restating rows), and three cases that read no
terminal record (``UNREAD``).

``render`` is the two summaries with their timestamps masked: the resolution
summary, which holds the fix and its confirming evidence, and the closure
summary. Its output on ``main`` is ``report_outcome_oracle_3140.json``,
captured by running ``capture_all`` with this file copied into a ``git
archive`` extract of ``main`` at ``78b0e8669``, never typed by hand::

    git archive 78b0e8669 | tar -x -C <scratch>
    cp tests/unit/modules/report/report_outcome_cases_3140.py \\
        <scratch>/tests/unit/modules/report/
    cd <scratch> && python -c "from tests.unit.modules.report import \\
        report_outcome_cases_3140 as c; c.capture_all()"

``observe`` is what the knowledge harvest and the conversion gate read of a
case (#3140 S4c-2b), on the corpus and on ``MATRIX``; its output on ``main``
at ``8f4976019`` is ``solution_outcome_oracle_3140.json``, captured the same
way with ``c.capture_outcomes(lambda s, actions, record:
classify_solution_outcome(s, actions))``.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from unittest.mock import patch

from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.config.tenant_context import set_current_enterprise_id
from faultmaven.core.investigation import outcome as outcome_module
from faultmaven.core.investigation.terminal_transitions import (
    _execute_resolved_transition,
)
from faultmaven.modules.case.contracts import (
    AttemptOutcome,
    CaseOutcome,
    CaseState,
    ClosureReason,
    EvidenceCategory,
    InvestigationActionType,
    MitigationRecord,
    ProposedAction,
    Solution,
    SolutionType,
    WritePoint,
)
from faultmaven.modules.case.domain.services.case_service import CaseService
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.unit.core.investigation.test_declined_resolution_binds_the_model_1895 import (
    _engine as _turn_engine,
)
from tests.unit.core.investigation.test_declined_resolution_binds_the_model_1895 import (
    _turn as _engine_turn,
)
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    _accept,
)
from tests.unit.core.investigation.test_resolution_backstop_turn import (
    _case as _backstop_case,
)
from tests.unit.core.investigation.test_resolution_backstop_turn import (
    _confirmed_case,
)
from tests.unit.modules.case import published_milestones_cases_2615 as s4a

ORACLE = Path(__file__).with_name("report_outcome_oracle_3140.json")

#: The commit ``capture_all`` reads ``main`` at.
MAIN_AT = "78b0e8669"

_CAUSE_GONE_LINE = "the old cron entry is gone"
_SOLUTION = InvestigationActionType.SOLUTION
_MITIGATION = InvestigationActionType.MITIGATION
_DIAGNOSTIC = InvestigationActionType.DIAGNOSTIC


def _mitigated(case):
    """``case`` with a mitigation accepted at turn 0, before its rows."""
    _accept(case, InvestigationActionType.MITIGATION, 0)
    case.progress.mitigation = MitigationRecord(proposed_at_turn=0, accepted=True)
    return case


async def _offered(case):
    """The backstop's resolve offer on ``case``, opened by a turn."""
    engine = _turn_engine()
    await _engine_turn(engine, case, "errors gone")
    assert case.offer_record.open.kind == "resolve", "premise: offered"
    return engine


async def _resolved_from(case):
    """``case`` resolved by accepting the backstop's offer in a turn."""
    engine = await _offered(case)
    await _engine_turn(
        engine,
        case,
        "yes",
        intent_type="confirmation",
        intent_data={"value": True, "proposal_id": case.offer_record.open.proposal_id},
    )
    assert case.state == CaseState.RESOLVED, "premise: resolved"
    return case


async def _declined_from(case):
    engine = await _offered(case)
    await _engine_turn(engine, case, "no")
    assert case.offer_record.open is None, "premise: declined"
    return case


async def _resolved_mitigated():
    return await s4a._committed(await _resolved_from(_mitigated(_confirmed_case())))


async def _declined_mitigated():
    case = await _declined_from(_mitigated(_confirmed_case()))
    return await s4a._rest_closed(case, ClosureReason.RESOLUTION_DECLINED)


def _unbind(case) -> None:
    """Every row's recorded subject removed, as no row recorded before #1906
    2a carries one."""
    for row in case.evidence:
        (row.metadata or {}).pop("fix_verification", None)


async def _resolved_pre_2a():
    """The RESOLVED case as a case resolved before #1906 2a is stored: its
    rows name nothing they re-check, a second unnamed causal_absence row
    beside the confirmation, and no record; its first record is the
    backfill's (a fold over no prior, which mints)."""
    case = await s4a._committed(await _resolved_from(_confirmed_case()))
    _unbind(case)
    extra = _backstop_case(absence=EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE)
    row = next(
        e
        for e in extra.evidence
        if e.category == EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE
    ).model_copy(update={"summary": _CAUSE_GONE_LINE})
    (row.metadata or {}).pop("fix_verification", None)
    case.evidence.append(row)
    case.progress.outcome = outcome_module.compute_case_outcome(
        None, case, at=WritePoint.BACKFILL
    )
    return case


async def _cause_leg_only():
    """A RESOLVED write over a cause leg with no problem leg: two bound cause
    rows (the stamp records one), no symptom row re-checked; resolved through
    the RESOLVED
    transition's executor (readiness never reads READY on it, so no offer
    opens), then saved through a turn's commit."""
    from tests.unit.core.investigation.bound_rows import bound_row
    from tests.unit.core.investigation.test_resolution_backstop_turn import _FILE_ID

    case = _backstop_case(absence=EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE)
    bound_row(
        case,
        EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE,
        turn=1,
        summary="the projected token audience now reads sts.amazonaws.com",
        collected_by="user",
        source_file_id=_FILE_ID,
    )
    _execute_resolved_transition(case, case.effective_driver_id)
    assert case.state == CaseState.RESOLVED, "premise: resolved"
    return await s4a._committed(case)


C_B_LINE = "pg_stat_activity: 12 of 100 slots used"


async def two_roots_ready():
    """#2500's shape through the real apply, READY: #2487's two-root cluster
    (R1, the hypothesis's root, and R2 on its line, both count-held terminal
    on one support each), fixed at 6, c_b (re-checking R2's support) and a
    bound relief at 7, a second fix at 9 and an unnamed causal_absence row at
    10. Returns the case and R1."""
    from faultmaven.core.investigation.terminal_transitions import (
        ResolutionReadiness,
        assess_resolution_readiness,
    )
    from faultmaven.modules.case.contracts import (
        CausalEdge,
        CausalNode,
        NodeState,
        NodeType,
        ValidationMethod,
    )
    from tests.unit.core.investigation.bound_rows import VERIFYING_ID
    from tests.unit.core.investigation.test_fix_verification_subjects_1906 import (
        _CAUSE_GONE,
        _GONE,
        _obs,
        _record,
    )
    from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
        _identified_case,
    )
    from tests.unit.core.investigation.test_refutation_needs_data_1911 import (
        _engine,
    )
    from tests.utils import terminal_verdict

    case, r1, _hyp = _identified_case()
    r2_links, r1.evidence_links = r1.evidence_links[1:], r1.evidence_links[:1]
    r1.metadata.update(terminal_verdict(r1.evidence_links[0].evidence_id))
    r2 = CausalNode(
        metadata=terminal_verdict(r2_links[0].evidence_id),
        node_id="cn_00000000d00b",
        statement="every checkout worker blocks waiting on a postgres slot",
        node_type=NodeType.ROOT,
        node_state=NodeState.CANDIDATE,
        validation_method=ValidationMethod.NONE,
        belief=0.5,
        actionable=True,
        evidence_links=r2_links,
        generated_at_turn=1,
    )
    case.causal_nodes[r2.node_id] = r2
    problem_id = next(
        n.node_id for n in case.causal_nodes.values() if n.node_type == NodeType.PROBLEM
    )
    case.causal_edges += [
        CausalEdge(cause_node_id=r2.node_id, effect_node_id=problem_id),
        CausalEdge(cause_node_id=r1.node_id, effect_node_id=r2.node_id),
    ]
    eng = _engine()
    await _record(eng, case, 5)
    _accept(case, InvestigationActionType.SOLUTION, 6)
    await _record(
        eng,
        case,
        7,
        _obs(_CAUSE_GONE, C_B_LINE, r2_links[0].evidence_id),
        _obs(_GONE, "checkout 200 again", VERIFYING_ID),
    )
    _accept(case, InvestigationActionType.SOLUTION, 9)
    await _record(eng, case, 10, _obs(_CAUSE_GONE, _CAUSE_GONE_LINE))
    readiness = assess_resolution_readiness(case)
    assert readiness.verdict == ResolutionReadiness.READY, "premise: READY"
    return case, r1


async def _two_roots():
    """``two_roots_ready``, resolved through the RESOLVED transition's
    executor (the stamp records c_b on R1 and narrows the pool), with the
    conclusion's ``evidence_basis`` then emptied (#2500: the category
    fallback), saved through a turn's commit."""
    case, _r1 = await two_roots_ready()
    _execute_resolved_transition(case, case.effective_driver_id)
    assert case.state == CaseState.RESOLVED, "premise: resolved"
    case.root_cause_conclusion.evidence_basis = []
    return await s4a._committed(case)


#: The fix the corpus's Solution states (#3140 S4b-2).
FIX = "Set the provider ClientIDList to sts.amazonaws.com."


def _proposed(case, text: str, kind, state: str, turn: int, solution=True):
    """An action proposed at ``turn`` (accepted that turn) and, with
    ``solution``, the ``Solution`` minted beside it (#3140 S4b-2)."""
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=kind,
            description=text,
            proposed_in_turn=turn,
            accepted_in_turn=turn if state == "accepted" else None,
            state=state,
        )
    )
    if solution:
        case.solutions.append(
            Solution(
                solution_type=SolutionType.CONFIG_CHANGE,
                title=f"Proposed at turn {turn}",
                immediate_action=text,
            )
        )


async def _resolved_applied():
    """An accepted SOLUTION whose fix the model proposed twice in the same
    words (#2410), beside a superseded and a pending one, resolved."""
    case = _confirmed_case()
    case.solutions[0].immediate_action = FIX
    case.solutions.append(case.solutions[0].model_copy())
    _proposed(case, "Re-register the OIDC provider", _SOLUTION, "superseded", 0)
    _proposed(case, FIX, _SOLUTION, "accepted", 0, solution=False)
    _proposed(case, "Pin the projected audience", _SOLUTION, "pending", 1)
    return await s4a._committed(await _resolved_from(case))


async def _resolved_stop_gap():
    """An accepted MITIGATION and the permanent fix still pending, resolved."""
    case = _mitigated(_confirmed_case())
    case.proposed_actions.clear()
    case.solutions[0].immediate_action = FIX
    _proposed(case, "Restart the data-processor pods", _MITIGATION, "accepted", 0)
    _proposed(case, FIX, _SOLUTION, "pending", 0, solution=False)
    return await s4a._committed(await _resolved_from(case))


async def _closed_mitigated_fixes():
    """The verified mitigation (accepted at 6) closed mitigation_sufficient,
    beside the rows a Mitigation Status listed: a superseded diagnostic's,
    the mitigation's, a pending fix's and a pending restatement of the
    mitigation's."""
    case = await s4a._verified_case(s4a._verified)
    mitigation = case.proposed_actions[0].description
    _proposed(case, "Raise the primary's pool", _DIAGNOSTIC, "superseded", 3)
    case.solutions.append(case.solutions[0].model_copy(update={"title": "Replica"}))
    case.solutions[-1].immediate_action = mitigation
    _proposed(case, "Add a second replica", _SOLUTION, "pending", 8)
    _proposed(case, mitigation, _MITIGATION, "pending", 9)
    return await s4a._rest_closed(case, ClosureReason.MITIGATION_SUFFICIENT)


async def _no_record():
    case = await s4a.CASES["resolved"]()
    case.progress.outcome = None
    return case


async def _declined_no_record():
    case = await s4a.CASES["closed_resolution_declined"]()
    case.progress.outcome = None
    return case


def _raises(*_args, **_kwargs):
    raise RuntimeError("the fold raised")


async def _declined_raised_fold():
    """A declined close whose close-time folds raised: the stored record is
    the last open save's (``folded_under`` INVESTIGATING)."""
    case = await _declined_from(_confirmed_case())
    set_current_enterprise_id(case.enterprise_id)
    try:
        repository = s4a._Copies()
        await s4a.commit_turn_plan(repository, case, s4a.TurnCommitPlan())
        with patch.object(outcome_module, "compute_case_outcome", _raises):
            await CaseService(repository).close_case(
                case.case_id, case.effective_driver_id
            )
        closed = await repository.get(case.case_id)
    finally:
        set_current_enterprise_id(STANDALONE_ENTERPRISE_ID)
    assert closed.closure_reason == ClosureReason.RESOLUTION_DECLINED, "premise"
    return closed


#: S4a's terminal cases, by name.
_S4A = {
    name: build
    for name, build in {**s4a.CASES, **s4a.RELAPSED}.items()
    if name == "resolved" or name.startswith(("closed_", "relapsed_closed"))
}

#: The cases that read a current terminal record.
CASES = {
    **_S4A,
    "resolved_mitigated": _resolved_mitigated,
    "closed_resolution_declined_mitigated": _declined_mitigated,
    "resolved_pre_2a": _resolved_pre_2a,
    "resolved_two_roots_2500": _two_roots,
    "resolved_cause_leg_only": _cause_leg_only,
    # #3140 S4b-2: accepted actions with their Solutions.
    "resolved_applied": _resolved_applied,
    "resolved_stop_gap": _resolved_stop_gap,
    "closed_mitigated_fixes": _closed_mitigated_fixes,
}

#: The cases that read no terminal record.
UNREAD = {
    "unread_resolved_no_record": _no_record,
    "unread_declined_no_record": _declined_no_record,
    "unread_declined_raised_fold": _declined_raised_fold,
}

ALL = {**CASES, **UNREAD}


def build(name: str):
    """The case ``name`` as saved."""
    return asyncio.run(ALL[name]())


_STAMP = re.compile(r"^(- \*\*(?:Created|Resolved|Closed):\*\*) .*$", re.MULTILINE)


_MERMAID = re.compile(r"```mermaid\n(.*?)```", re.DOTALL)


def _sorted_map(match: re.Match) -> str:
    """A causal map's lines sorted: the map orders one turn's edges by their
    ids, which each build mints afresh (not this stage's section)."""
    return "```mermaid\n" + "".join(sorted(match[1].splitlines(True))) + "```"


def render(case) -> dict:
    """The report of ``case``, its timestamps masked and its causal map's
    lines sorted."""
    svc = object.__new__(ReportGenerationService)
    if case.state == CaseState.RESOLVED:
        text = asyncio.run(svc._generate_resolution_summary(case, {}))
    else:
        text = asyncio.run(svc._generate_closure_summary(case, {}))
    return {
        "state": case.state.value,
        "closure_reason": case.closure_reason,
        "report": _MERMAID.sub(_sorted_map, _STAMP.sub(r"\1 <t>", text)),
    }


def render_all() -> dict:
    return {name: render(build(name)) for name in sorted(ALL)}


def capture_all() -> None:
    """Write ``render_all``'s output to the oracle. Refuses a tree whose
    ``faultmaven`` is not its own."""
    import faultmaven

    root = Path(__file__).resolve().parents[4]
    assert (
        Path(faultmaven.__file__).resolve().is_relative_to(root)
    ), f"faultmaven loads from {faultmaven.__file__}, not {root}"
    ORACLE.write_text(json.dumps(render_all(), indent=2, sort_keys=True) + "\n")


OUTCOME_ORACLE = Path(__file__).with_name("solution_outcome_oracle_3140.json")


def _cell(state: str, kind, record: str, sibling: bool):
    """One Solution and its action (``state``, ``kind``), with a superseded
    sibling of its content or not; its record holds the action (``held``: an
    accepted SOLUTION's attempt, or an accepted MITIGATION's id, as the fold
    writes them), holds neither (``stale``) or is None (``absent``)."""
    action = ProposedAction(
        case_id="case_m", action_type=kind, description=FIX, proposed_in_turn=2
    )
    action.state = state
    actions = [action]
    if sibling:
        actions.insert(
            0,
            ProposedAction(
                case_id="case_m",
                action_type=_SOLUTION,
                description=FIX,
                proposed_in_turn=1,
                state="superseded",
            ),
        )
    fold = record == "held" and state == "accepted"
    attempts = [AttemptOutcome(action_id=action.action_id)] if fold else []
    mitigations = [action.action_id] if fold and kind == _MITIGATION else []
    held = (
        None
        if record == "absent"
        else CaseOutcome.model_construct(
            attempts=attempts if kind == _SOLUTION else [],
            accepted_mitigation_ids=mitigations,
        )
    )
    solution = Solution(
        solution_type=SolutionType.CONFIG_CHANGE, title="Fix", immediate_action=FIX
    )
    return solution, actions, held


#: Action state x action type x record x sibling (#3140 S4c-2b, amendment 1).
MATRIX = {
    f"{state}-{kind.value}-{record}{'-sibling' if sibling else ''}": (
        state,
        kind,
        record,
        sibling,
    )
    for state in ("pending", "accepted", "superseded", "rejected")
    for kind in (_SOLUTION, _MITIGATION, _DIAGNOSTIC)
    for record in ("held", "stale", "absent")
    for sibling in (False, True)
}


def observe(case, outcome_of) -> dict:
    """Each Solution's ``outcome_of(solution, actions, record)``,
    ``has_actionable_solution`` and the harvest's blocks
    (``CaseConversionRequest.from_case``)."""
    from faultmaven.core.investigation.cause_assurance import (
        has_actionable_solution,
    )
    from faultmaven.modules.knowledge.domain.models.conversion import (
        CaseConversionRequest,
    )

    request = CaseConversionRequest.from_case(case)
    record = case.progress.outcome
    return {
        "outcomes": [
            outcome_of(s, case.proposed_actions, record).value for s in case.solutions
        ],
        "actionable": has_actionable_solution(case),
        "applied": request.applied_solutions,
        "proposed": request.proposed_solutions,
    }


def observe_all(outcome_of) -> dict:
    return {
        "corpus": {name: observe(build(name), outcome_of) for name in sorted(ALL)},
        "matrix": {
            name: outcome_of(*_cell(*cell)).value for name, cell in MATRIX.items()
        },
    }


def capture_outcomes(outcome_of) -> None:
    """Write ``observe_all(outcome_of)`` to ``OUTCOME_ORACLE``."""
    import faultmaven

    root = Path(__file__).resolve().parents[4]
    assert Path(faultmaven.__file__).resolve().is_relative_to(root)
    OUTCOME_ORACLE.write_text(
        json.dumps(observe_all(outcome_of), indent=2, sort_keys=True) + "\n"
    )
