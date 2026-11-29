"""The cases the API's and the UI adapter's milestone reads are compared on
(#2615 stage S4a, #2609), and their capture.

Every case is built by the suite's builders and the engine's own steps, then
saved through a real write path, which folds its record: a turn's commit
(``commit_turn_plan``) or the REST close (``CaseService.close_case``). The
RESOLVED case resolves through the engine's confirmation turn. No record is
written by hand. The corpus holds the open phases, the RESOLVED case, a REST
close under every ``ClosureReason``, a stalled case (the transparency block)
and two cases whose verified mitigation relapsed (``RELAPSED``). Two more
read no current record (``UNREAD``): a case whose record is removed after its
save (stored before the record existed), and a case saved after a fold that
raised, so its stored record is the previous save's.

``render`` reads what the API and the UI adapter publish about a case's
milestones and closure: ``CaseDetail.from_case``'s ``milestones_completed``
and ``closure_reason``, ``CaseSummary.from_case``'s ``closure_reason``, and
``transform_case_for_ui``'s milestone fields for the case's phase. Its output
on ``main`` is ``published_milestones_oracle_2615.json``, captured by running
``capture_all`` with this file copied into a ``git archive`` extract of
``main`` at ``9e50bf1b00``, never typed by hand::

    git archive 9e50bf1b00 | tar -x -C <scratch>
    cp tests/unit/modules/case/published_milestones_cases_2615.py \\
        <scratch>/tests/unit/modules/case/
    cd <scratch> && python -c "from tests.unit.modules.case import \\
        published_milestones_cases_2615 as c; c.capture_all()"
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.config.tenant_context import set_current_enterprise_id
from faultmaven.core.investigation import outcome as outcome_module
from faultmaven.core.investigation.milestone_engine.turn_commit import (
    TurnCommitPlan,
    commit_turn_plan,
)
from faultmaven.core.investigation.terminal_transitions import derive_closure_reason
from faultmaven.models.api_models import CaseDetail, CaseSummary
from faultmaven.modules.case.contracts import (
    CaseState,
    ClosureReason,
    EvidenceCategory,
    ProblemStatus,
)
from faultmaven.modules.case.domain.models.turn import TurnOutcome, TurnProgress
from faultmaven.modules.case.domain.services.case_service import CaseService
from faultmaven.modules.case.domain.services.case_ui_adapter import (
    transform_case_for_ui,
)
from faultmaven.modules.case.infrastructure.case_repository import (
    InMemoryCaseRepository,
)
from tests.case_builders import inquiry_case, investigating_case
from tests.unit.core.investigation.test_declined_resolution_binds_the_model_1895 import (
    _engine as _turn_engine,
)
from tests.unit.core.investigation.test_declined_resolution_binds_the_model_1895 import (
    _offered_then_declined,
)
from tests.unit.core.investigation.test_declined_resolution_binds_the_model_1895 import (
    _turn as _engine_turn,
)
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    _identified_case,
)
from tests.unit.core.investigation.test_mitigation_record_2100 import (
    _accepted,
    _relief,
)
from tests.unit.core.investigation.test_mitigation_record_2100 import (
    _turn as _apply_turn,
)
from tests.unit.core.investigation.test_problem_statement_revision_and_false_alarm import (
    _case as _statement_case,
)
from tests.unit.core.investigation.test_resolution_backstop_turn import (
    _confirmed_case,
)
from tests.unit.core.investigation.test_restatement_held_disposition_1195 import (
    _restatement_held_case,
)

ORACLE = Path(__file__).with_name("published_milestones_oracle_2615.json")

#: The commit ``capture_all`` reads ``main`` at.
MAIN_AT = "9e50bf1b00"


class _Copies(InMemoryCaseRepository):
    """Loads a copy, as a database does."""

    async def get(self, case_id):
        stored = await super().get(case_id)
        return stored.model_copy(deep=True) if stored is not None else None


async def _committed(case):
    """``case`` saved through a turn's commit, read back as loaded."""
    set_current_enterprise_id(case.enterprise_id)
    try:
        repository = _Copies()
        await commit_turn_plan(repository, case, TurnCommitPlan())
        return await repository.get(case.case_id)
    finally:
        set_current_enterprise_id(STANDALONE_ENTERPRISE_ID)


async def _rest_closed(case, reason: ClosureReason):
    """``case`` saved through a turn's commit, then closed through the REST
    close, read back as loaded; its derived reason is ``reason``."""
    set_current_enterprise_id(case.enterprise_id)
    try:
        repository = _Copies()
        await commit_turn_plan(repository, case, TurnCommitPlan())
        await CaseService(repository).close_case(case.case_id, case.effective_driver_id)
        closed = await repository.get(case.case_id)
    finally:
        set_current_enterprise_id(STANDALONE_ENTERPRISE_ID)
    assert closed.state == CaseState.CLOSED, "premise: closed"
    assert closed.closure_reason == reason, f"premise: {closed.closure_reason}"
    return closed


async def _verified():
    """A verified problem, a mitigation accepted at 6 and verified at 7 by a
    bound relief, through the real response application. Returns the engine,
    the case and the verifying row's id."""
    eng, case, shown = await _accepted()
    await _apply_turn(eng, case, 7, _relief(case, 7, shown), mitigation_verified=True)
    assert case.progress.mitigation.verified, "premise: verified"
    return eng, case, shown


async def _relapsed():
    """``_verified``, then a bound re-check at 9 that sees the problem
    present again (#2609's shape, as PR #2607's reviewer probed it)."""
    eng, case, shown = await _verified()
    present = EvidenceCategory.SYMPTOM_EVIDENCE
    await _apply_turn(eng, case, 9, _relief(case, 9, shown, category=present))
    assert "mitigation_verified" in case.progress.completed_milestones, "premise"
    return case


async def _rca_infeasible():
    _eng, case, _shown = await _verified()
    case.problem_verification.rca_infeasible = True
    case.problem_verification.rca_infeasible_rationale = "the vendor API is opaque"
    return case


def _deferred():
    """The cause identified and a fix documented, never applied."""
    case, _root, _hyp = _identified_case()
    case.progress.solution_proposed = True
    return case


def _stalled():
    """An identified cause, then six investigative turns with no milestone:
    the transparency block names the pending one."""
    case, _root, _hyp = _identified_case()
    start = case.current_turn
    case.turn_history.extend(
        TurnProgress(
            turn_number=start + n,
            outcome=TurnOutcome.DATA_REQUESTED,
            progress_made=False,
        )
        for n in range(1, 7)
    )
    case.current_turn = start + 6
    return case


async def _declined():
    _engine, case, _result = await _offered_then_declined()
    return case


async def _resolved():
    """The backstop's resolve offer, accepted through a confirmation turn."""
    case = _confirmed_case()
    engine = _turn_engine()
    await _engine_turn(engine, case, "errors gone")
    await _engine_turn(
        engine,
        case,
        "yes",
        intent_type="confirmation",
        intent_data={"value": True, "proposal_id": case.offer_record.open.proposal_id},
    )
    assert case.state == CaseState.RESOLVED, "premise: resolved"
    return case


def _inquiry():
    return inquiry_case(user_id="u", enterprise_id="o", statement="checkout is slow")


async def _open(build):
    case = build()
    return await _committed(await case if asyncio.iscoroutine(case) else case)


async def _closed(build, reason: ClosureReason):
    case = build()
    case = await case if asyncio.iscoroutine(case) else case
    return await _rest_closed(case, reason)


_R = ClosureReason

#: Every case but the relapsed ones, by name: an async builder of the case
#: as saved.
CASES = {
    "inquiry": lambda: _open(_inquiry),
    "investigating_bare": lambda: _open(lambda: investigating_case(current_turn=1)),
    "investigating_identified": lambda: _open(lambda: _identified_case()[0]),
    "investigating_stalled": lambda: _open(_stalled),
    "investigating_mitigation_verified": lambda: _open(
        lambda: _verified_case(_verified)
    ),
    "resolved": lambda: _open(_resolved),
    "closed_inquiry_only": lambda: _closed(_inquiry, _R.INQUIRY_ONLY),
    "closed_false_alarm": lambda: _closed(
        lambda: _statement_case(ProblemStatus.INVALIDATED), _R.CLOSED_FALSE_ALARM
    ),
    "closed_resolution_declined": lambda: _closed(_declined, _R.RESOLUTION_DECLINED),
    "closed_solution_deferred": lambda: _closed(_deferred, _R.SOLUTION_DEFERRED),
    "closed_rca_infeasible": lambda: _closed(_rca_infeasible, _R.CLOSED_RCA_INFEASIBLE),
    "closed_mitigation_sufficient": lambda: _closed(
        lambda: _verified_case(_verified), _R.MITIGATION_SUFFICIENT
    ),
    "closed_restatement_held": lambda: _closed(
        _restatement_held_case, _R.CLOSED_RESTATEMENT_HELD
    ),
    "closed_insufficient_evidence": lambda: _closed(
        lambda: investigating_case(current_turn=1), _R.CLOSED_INSUFFICIENT_EVIDENCE
    ),
}


async def _verified_case(build):
    _eng, case, _shown = await build()
    return case


#: The cases whose verified mitigation relapsed after its verify (#2609).
RELAPSED = {
    "relapsed_investigating": lambda: _open(_relapsed),
    "relapsed_closed": lambda: _relapsed_closed(),
}


async def _relapsed_closed():
    case = await _relapsed()
    return await _rest_closed(case, derive_closure_reason(case))


async def _no_record():
    """The stalled case as saved, its record removed: a case stored before
    the record existed."""
    case = await _open(_stalled)
    case.progress.outcome = None
    return case


def _raises(*_args, **_kwargs):
    raise RuntimeError("the fold raised")


async def _stale_record():
    """An identified cause saved through a turn's commit; then a fix
    documented (``solution_proposed``) and saved again through a turn's
    commit whose fold raised, so the stored record is the first save's."""
    case, _root, _hyp = _identified_case()
    set_current_enterprise_id(case.enterprise_id)
    try:
        repository = _Copies()
        await commit_turn_plan(repository, case, TurnCommitPlan())
        case = await repository.get(case.case_id)
        case.progress.solution_proposed = True
        with patch.object(outcome_module, "compute_case_outcome", _raises):
            await commit_turn_plan(repository, case, TurnCommitPlan())
        return await repository.get(case.case_id)
    finally:
        set_current_enterprise_id(STANDALONE_ENTERPRISE_ID)


#: The cases that read no current record.
UNREAD = {
    "unread_no_record": _no_record,
    "unread_stale_record": _stale_record,
}

#: The whole corpus, by name.
ALL = {**CASES, **RELAPSED, **UNREAD}


def build(name: str):
    """The case ``name`` as saved."""
    return asyncio.run(ALL[name]())


def _dump(model) -> object:
    return None if model is None else model.model_dump(mode="json")


def render(case) -> dict:
    """What the API and the UI adapter publish about ``case``'s milestones and
    closure."""
    detail = CaseDetail.from_case(case)
    ui = transform_case_for_ui(case)
    if case.state == CaseState.INQUIRY:
        published = {}
    elif case.state == CaseState.INVESTIGATING:
        published = {
            "progress": _dump(ui.progress),
            "progress_transparency": _dump(ui.progress_transparency),
        }
    else:
        resolution = ui.resolution_summary
        published = {
            "resolution_summary.milestones_completed": resolution.milestones_completed,
            "reports_available": [_dump(r) for r in ui.reports_available],
        }
    return {
        "state": case.state.value,
        "milestones_completed": detail.milestones_completed,
        "closure_reason": detail.closure_reason,
        "summary_closure_reason": CaseSummary.from_case(case).closure_reason,
        "ui": published,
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
