"""#3299: the outcome record holds the problem's latest re-check, and a
terminal summary states it under the problem statement, whatever the
statement's wording.

The fixtures are the census's cells over the dev DB's 159 terminal cases
(the plan on #3299): the latest bound re-check gone, present or none, on a
verified problem, and an unverified one. ``case_4250ec340c1a``'s shape is a
row: absences at T7 and T8 that no other record field holds. No live LLM.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from faultmaven.cli.backfill_case_outcome import needs_record
from faultmaven.core.investigation import lifecycle_metrics
from faultmaven.core.investigation.outcome import compute_case_outcome
from faultmaven.core.investigation.terminal_transitions import execute_user_closure
from faultmaven.modules.case.contracts import (
    EvidenceCategory,
    ProblemStatus,
    WritePoint,
)
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.case_builders import investigating_case
from tests.unit.core.investigation.bound_rows import bound_row, ensure_subjects

pytestmark = pytest.mark.unit

GONE = EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE
PRESENT = EvidenceCategory.SYMPTOM_EVIDENCE
STALE = (
    "The billing-exporter service on metrics-01 has remained unavailable since "
    "the 06:20 maintenance window; the outage is ongoing."
)
_STATUS = "**Status at close:** "
_NONE = _STATUS + "the record holds no re-check of this problem after it was verified."


def _closed(rows, *, status=ProblemStatus.VERIFIED, statement=STALE):
    """A closed case: its verifying row at T1, then one bound re-check per
    ``(category, turn)``. Returns the case and the re-checks' ids."""
    case = investigating_case(description=statement, problem_status=status)
    ensure_subjects(case)
    ids = [bound_row(case, category, turn=turn).evidence_id for category, turn in rows]
    case.current_turn = max([turn for _c, turn in rows] + [1]) + 1
    execute_user_closure(case, "u")
    assert case.progress.outcome.folded_under.is_terminal, "premise: a terminal fold"
    return case, ids


def _closure(case) -> str:
    svc = object.__new__(ReportGenerationService)
    return asyncio.run(svc._generate_closure_summary(case, {"duration": "1h"}))


def _resolution(case) -> str:
    svc = object.__new__(ReportGenerationService)
    return asyncio.run(svc._generate_resolution_summary(case, {}))


def _gone(turn, row):
    return f"{_STATUS}last re-checked at turn {turn}; the problem was no longer present (`{row}`)."


def _present(turn, row):
    return f"{_STATUS}last re-checked at turn {turn}; the problem was still present (`{row}`)."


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
        ([(GONE, 5), (PRESENT, 6)], lambda ids: _present(6, ids[1])),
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
