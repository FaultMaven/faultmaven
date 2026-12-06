"""#3299: the outcome record holds the problem's latest re-check, and a
terminal summary states it under the problem statement, whatever the
statement's wording.

The fixtures are the census's cells over the dev DB's 159 terminal cases
(the plan on #3299): the latest bound re-check gone, present or none, on a
verified problem, and an unverified one. ``case_4250ec340c1a``'s shape is a
row: absences at T7 and T8 that no other record field holds. Round 1 (I1-I3,
N1, N2): a present row in an attempt's own turn is not read, the read starts
after the verifying data, the relief row is the mitigation's, a relapse says
so, and a problem no row showed says that. No live LLM.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import pytest

from faultmaven.cli.backfill_case_outcome import needs_record
from faultmaven.core.investigation import lifecycle_metrics
from faultmaven.core.investigation.outcome import compute_case_outcome
from faultmaven.core.investigation.terminal_transitions import (
    _execute_resolved_transition,
    execute_user_closure,
)
from faultmaven.modules.case.contracts import (
    CaseState,
    EvidenceCategory,
    InvestigationActionType,
    ProblemStatus,
    ProposedAction,
    WritePoint,
)
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.case_builders import investigating_case
from tests.unit.core.investigation.bound_rows import (
    bound_evidence,
    bound_row,
    ensure_subjects,
    mitigated,
    upload,
)

pytestmark = pytest.mark.unit

GONE = EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE
PRESENT = EvidenceCategory.SYMPTOM_EVIDENCE
STALE = (
    "The billing-exporter service on metrics-01 has remained unavailable since "
    "the 06:20 maintenance window; the outage is ongoing."
)
_STATUS = "**Status at close:** "
_NONE = _STATUS + "the record holds no re-check of this problem after it was verified."


def _case(*, status=ProblemStatus.VERIFIED, statement=STALE):
    return investigating_case(description=statement, problem_status=status)


def _close(case, turn: int):
    case.current_turn = turn
    execute_user_closure(case, "u")
    assert case.progress.outcome.folded_under.is_terminal, "premise: a terminal fold"
    return case


def _closed(rows, *, status=ProblemStatus.VERIFIED, statement=STALE):
    """A closed case: its verifying row at T1, then one bound re-check per
    ``(category, turn)``. Returns the case and the re-checks' ids."""
    case = _case(status=status, statement=statement)
    ensure_subjects(case)
    ids = [bound_row(case, category, turn=turn).evidence_id for category, turn in rows]
    _close(case, max([turn for _c, turn in rows] + [1]) + 1)
    return case, ids


def _closure(case) -> str:
    svc = object.__new__(ReportGenerationService)
    return asyncio.run(svc._generate_closure_summary(case, {"duration": "1h"}))


def _resolution(case) -> str:
    svc = object.__new__(ReportGenerationService)
    return asyncio.run(svc._generate_resolution_summary(case, {}))


def _gone(turn, row):
    return f"{_STATUS}last re-checked at turn {turn}; the problem was no longer present (`{row}`)."


def _present(turn, row, again=False):
    was = "present again" if again else "still present"
    return f"{_STATUS}last re-checked at turn {turn}; the problem was {was} (`{row}`)."


def _status_line(report: str) -> str | None:
    return next((x for x in report.splitlines() if x.startswith(_STATUS)), None)


# ---------------------------------------------------------------------------
# The census cells, as the record holds them and the summary states them
# ---------------------------------------------------------------------------


def test_4250_absences_no_other_field_holds_read_gone():
    """``case_4250ec340c1a``: the service back up at T7 and T8, held by no
    resolution, mitigation or attempt field; the summary said nothing."""
    case, (t7, t8) = _closed([(GONE, 7), (GONE, 8)])
    record = case.progress.outcome
    held = {*record.resolution.problem_row_ids, *record.resolution.confirmed_row_ids}
    assert not ({t7, t8} & held or record.mitigation or record.attempts), "premise"

    problem = record.problem
    assert (problem.recheck_gone_turn, problem.recheck_gone_row_id) == (8, t8)
    assert (problem.recheck_present_turn, problem.recheck_present_row_id) == (
        None,
        None,
    )
    assert problem.recheck_holds
    report = _closure(case)
    assert _status_line(report) == _gone(8, t8)
    assert (
        report.index(STALE)
        < report.index(_STATUS)
        < report.index("\n## ", report.index(STALE))
    )


@pytest.mark.parametrize(
    "rows, want",
    [
        ([(GONE, 7)], lambda ids: _gone(7, ids[0])),
        ([(PRESENT, 9)], lambda ids: _present(9, ids[0])),
        ([(GONE, 5), (PRESENT, 6)], lambda ids: _present(6, ids[1], again=True)),
        ([(PRESENT, 5), (GONE, 6)], lambda ids: _gone(6, ids[1])),
        # A same-turn tie reads present (``mitigation_holds``).
        ([(GONE, 7), (PRESENT, 7)], lambda ids: _present(7, ids[1])),
        ([], lambda ids: _NONE),
    ],
    ids=["gone", "present", "relapsed", "recovered", "tie", "none"],
)
def test_each_verified_cell_states_its_latest_recheck(rows, want):
    case, ids = _closed(rows)
    line = want(ids)
    assert _status_line(_closure(case)) == line
    assert _status_line(_resolution(case)) == line


def test_an_unverified_problem_gets_no_line():
    case, _ids = _closed([], status=ProblemStatus.UNVERIFIED)
    assert case.progress.outcome.problem.status == ProblemStatus.UNVERIFIED, "premise"
    assert _status_line(_closure(case)) is None


def test_a_problem_no_row_showed_says_so():
    """N2: VERIFIED with no verifying row: no re-check can bind to it."""
    case = _close(_case(), 3)
    assert not case.progress.outcome.problem.verifying_row_ids, "premise"
    assert _status_line(_closure(case)) == (
        f"{_STATUS}nothing on record showed this problem, so no re-check could "
        "bind to it."
    )


# ---------------------------------------------------------------------------
# Round 1: the reading every window takes (I1), after the verification (I2),
# naming the mitigation's relief row (I3)
# ---------------------------------------------------------------------------


def _paste(case, turn: int) -> str:
    """One upload at ``turn`` holding the problem present (pre-fix lines),
    the cause gone and the problem gone; the gone row's id."""
    bound_row(case, PRESENT, turn=turn)
    bound_row(case, EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE, turn=turn)
    return bound_row(case, GONE, turn=turn).evidence_id


def test_i1_a_fixs_own_turn_present_row_is_not_read_present():
    case = _case()
    ensure_subjects(case)
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.SOLUTION,
            description="raise max_connections to 200",
            proposed_in_turn=5,
            state="accepted",
            accepted_in_turn=6,
        )
    )
    gone = _paste(case, 6)
    case.current_turn = 7
    _execute_resolved_transition(case, case.effective_driver_id)
    assert case.state == CaseState.RESOLVED, "premise: resolved"
    assert _status_line(_resolution(case)) == _gone(6, gone)


def test_i1_a_mitigations_own_turn_agrees_with_its_holding():
    case = _case()
    mitigated(case, attempt=7)
    gone = _paste(case, 7)
    _close(case, 8)
    record = case.progress.outcome
    assert record.mitigation.holding, "premise: the mitigation reads holding"
    assert record.problem.recheck_holds == record.mitigation.holding
    assert _status_line(_closure(case)) == _gone(7, gone)


def test_i2_a_relief_before_later_verifying_data_is_no_recheck():
    """X1 verifies at T1, R re-checks it gone at T3, X2 shows the problem at
    T5 and joins the verifying rows: R is no re-check after verification."""
    case = _case()
    ensure_subjects(case)
    bound_row(case, GONE, turn=3)
    x2 = bound_evidence(
        PRESENT, turn=5, evidence_id="ev_00000000a0b2", rechecks=None,
        source_file_id=upload(case, 5),
    )  # fmt: skip
    case.evidence.append(x2)
    case.problem_verification.verifying_evidence_ids.append(x2.evidence_id)
    _close(case, 6)
    assert _status_line(_closure(case)) == _NONE


def test_i2_an_absence_dated_before_the_verifying_data_is_no_recheck():
    case = _case()
    ensure_subjects(case, turn=4)
    bound_row(case, GONE, turn=6, source_file_id=upload(case, 2, "earlier"))
    _close(case, 7)
    assert _status_line(_closure(case)) == _NONE


def test_i3_the_relief_row_is_the_mitigations():
    """Two reliefs at T7: the one whose vouched coverage ends latest (C10),
    the same row the mitigation names, whatever their order."""
    at = datetime(2026, 11, 7, 8, 0, tzinfo=timezone.utc)

    def covered(end):
        start = end - timedelta(minutes=30)
        return dict(coverage_start_ts=start, coverage_end_ts=end)

    case = _case()
    mitigated(case, attempt=6)
    vouched = dict(coverage_source="iso8601", collected_at=at)
    latest = bound_row(case, GONE, turn=7, **vouched, **covered(at))
    bound_row(case, GONE, turn=7, **vouched, **covered(at - timedelta(hours=1)))
    _close(case, 8)
    record = case.progress.outcome
    assert record.mitigation.relief_row_id == latest.evidence_id, "premise"
    assert record.problem.recheck_gone_row_id == latest.evidence_id


def test_the_line_does_not_depend_on_the_statements_wording():
    neutral = "Requests to the checkout API return HTTP 503."
    case, (row,) = _closed([(GONE, 4)], statement=neutral)
    assert _status_line(_closure(case)) == _gone(4, row)


def test_the_h1_names_the_summary_and_the_case_follows_it():
    case, _ids = _closed([])
    case.title = "Billing-exporter Has Remained Unavailable"
    for render, kind in ((_closure, "Closure"), (_resolution, "Resolution")):
        head = render(case).split("\n## ")[0]
        assert head == f"# {kind} Summary\n\n**Case:** {case.title}\n"


# ---------------------------------------------------------------------------
# An older record: logged and counted, no line; the backfill's refold fills it
# ---------------------------------------------------------------------------


class _Counted:
    def __init__(self) -> None:
        self.at: list = []

    def labels(self, *, at):
        self.at.append(at)
        return self

    def inc(self) -> None:
        pass


def _shape_7(case):
    """The record as a shape-7 writer stored it: no re-check fields."""
    raw = case.progress.outcome.model_dump(mode="json")
    raw["shape"] = 7
    for field in (
        "gone_turn",
        "gone_row_id",
        "present_turn",
        "present_row_id",
        "holds",
    ):
        raw["problem"].pop(f"recheck_{field}")
    return type(case.progress.outcome).model_validate(raw)


def test_a_shape_7_record_is_logged_counted_and_gets_no_line(monkeypatch, caplog):
    case, _ids = _closed([(GONE, 7), (GONE, 8)])
    case.progress.outcome = _shape_7(case)
    counter = _Counted()
    monkeypatch.setattr(lifecycle_metrics, "case_outcome_write_failures_total", counter)
    logger = "faultmaven.modules.report.domain.services.report_generation_service"
    with caplog.at_level(logging.WARNING, logger=logger):
        report = _closure(case)
    assert _status_line(report) is None
    assert counter.at == [WritePoint.READ]
    assert any("problem re-check" in r.getMessage() for r in caplog.records)


def test_the_backfill_refold_fills_the_recheck_and_mints_nothing():
    case, (_t7, t8) = _closed([(GONE, 7), (GONE, 8)])
    current = case.progress.outcome
    stored = _shape_7(case)
    assert not stored.problem.recheck_holds, "premise: loads with the default"
    case.progress.outcome = stored
    assert needs_record(case), "the backfill refolds it"
    folded = compute_case_outcome(stored, case, at=WritePoint.BACKFILL)
    assert folded == current
    assert (folded.problem.recheck_gone_row_id, folded.problem.recheck_holds) == (
        t8,
        True,
    )
    rest = {"shape", "problem"}
    assert folded.model_dump(exclude=rest) == stored.model_dump(exclude=rest)
