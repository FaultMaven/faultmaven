"""#3299: the outcome record states the problem's last observation, and a
terminal summary of a VERIFIED problem prints it under the statement in force.

The amended statement (Fable's ruling on #3299 after #3308's full review):
"over every row bound to the problem and its verifying rows (a verifying row
is a present reading), the latest turn of the data, and what that turn's rows
show — gone, present, or both. It credits no action, so no window's exclusion
applies and no turn bounds it, the verifying turn included". The rows are the
census cells over the dev DB's terminal cases (gone 44, present 39, both 0,
none 69: no verifying row and no bound row), ``case_4250ec340c1a``, the
delta's traces, the X1/X2 case and the accepted consequences. No live LLM.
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
    ProblemStatementRecord,
    ProblemStatus,
    ProposedAction,
    StatementRecordKind,
    WritePoint,
)
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.case_builders import investigating_case
from tests.unit.core.investigation.bound_rows import (
    VERIFYING_ID,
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
NONE = "The record binds no observation to this problem."


def _gone(turn, row):
    return f"Last observed at turn {turn}: no longer present (`{row}`)."


def _present(turn, row):
    return f"Last observed at turn {turn}: present (`{row}`)."


def _both(turn, present, gone):
    return (
        f"Last observed at turn {turn}: that turn's data shows the problem both "
        f"present (`{present}`) and no longer present (`{gone}`)."
    )


def _case(*, status=ProblemStatus.VERIFIED, statement=STALE, verifying_at=1):
    case = investigating_case(description=statement, problem_status=status)
    if verifying_at is not None:
        ensure_subjects(case, turn=verifying_at)
    return case


def _fix(case, turn: int, kind=InvestigationActionType.SOLUTION):
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=kind,
            description="raise max_connections to 200",
            proposed_in_turn=turn - 1,
            state="accepted",
            accepted_in_turn=turn,
        )
    )


def _close(case, turn: int):
    case.current_turn = turn
    execute_user_closure(case, "u")
    assert case.progress.outcome.folded_under.is_terminal, "premise: a terminal fold"
    return case


def _resolve(case, turn: int):
    case.current_turn = turn
    _execute_resolved_transition(case, case.effective_driver_id)
    assert case.state == CaseState.RESOLVED, "premise: resolved"
    return case


def _closure(case) -> str:
    svc = object.__new__(ReportGenerationService)
    return asyncio.run(svc._generate_closure_summary(case, {"duration": "1h"}))


def _resolution(case) -> str:
    svc = object.__new__(ReportGenerationService)
    return asyncio.run(svc._generate_resolution_summary(case, {}))


def _line(report: str) -> str | None:
    """The paragraph after the statement in force, if it states an observation."""
    after = report.split(f"{STALE}\n\n", 1)[1].split("\n", 1)[0]
    return after if after.startswith(("Last observed", "The record binds")) else None


def _row(case, category, turn: int) -> str:
    return bound_row(case, category, turn=turn).evidence_id


# ---------------------------------------------------------------------------
# The census cells
# ---------------------------------------------------------------------------


def test_4250_gone_with_no_other_record_fact():
    """``case_4250ec340c1a``: the service back up at T7 and T8, held by no
    resolution, mitigation or attempt field; the summary said nothing."""
    case = _case()
    t7, t8 = _row(case, GONE, 7), _row(case, GONE, 8)
    record = _close(case, 9).progress.outcome
    held = {*record.resolution.problem_row_ids, *record.resolution.confirmed_row_ids}
    assert not ({t7, t8} & held or record.mitigation or record.attempts), "premise"
    problem = record.problem
    assert (problem.last_observed_turn, problem.last_observed_gone_row_id) == (8, t8)
    assert problem.last_observed_present_row_id is None
    assert _line(_closure(case)) == _gone(8, t8)


def test_present():
    case = _case()
    row = _row(case, PRESENT, 9)
    assert _line(_closure(_close(case, 10))) == _present(9, row)


def test_both():
    """One turn cannot order two readings (#3053 S3d-6): stated as both."""
    case = _case()
    present, gone = _row(case, PRESENT, 6), _row(case, GONE, 6)
    _close(case, 7)
    assert _line(_closure(case)) == _line(_resolution(case)) == _both(6, present, gone)


def test_none_no_verifying_row_and_no_bound_row():
    case = _close(_case(verifying_at=None), 3)
    assert not case.progress.outcome.problem.verifying_row_ids, "premise"
    assert case.progress.outcome.problem.last_observed_turn is None
    assert _line(_closure(case)) == NONE


def test_accepted_a_verifying_row_alone_is_present():
    """Ruled: true, since nothing on record showed the problem gone; no turn
    bounds the read, the verifying turn included."""
    case = _close(_case(verifying_at=2), 3)
    assert _line(_closure(case)) == _present(2, VERIFYING_ID)


def test_an_unverified_problem_gets_no_line():
    case = _case(status=ProblemStatus.UNVERIFIED)
    _row(case, GONE, 4)
    assert _line(_closure(_close(case, 5))) is None


# ---------------------------------------------------------------------------
# The delta's traces, the X1/X2 case and the accepted consequence
# ---------------------------------------------------------------------------


def test_delta_1_a_fixs_own_turn_present_row_is_the_last_observation():
    """Mitigation at T3, relief at T4, a SOLUTION at T6 with a present row
    in its turn: the last observation is present, as the mitigation reads."""
    case = _case()
    mitigated(case, attempt=3)
    _row(case, GONE, 4)
    _fix(case, 6)
    row = _row(case, PRESENT, 6)
    record = _close(case, 7).progress.outcome
    assert (record.mitigation.present_turn, record.mitigation.holding) == (6, False)
    assert _line(_closure(case)) == _present(6, row)


def test_delta_2_a_relief_pasted_with_the_verifying_row_shows_both():
    """One paste at T1: the failure lines that verified it, then recovery."""
    case = _case()
    gone = _row(case, GONE, 1)
    _close(case, 2)
    assert _line(_closure(case)) == _both(1, VERIFYING_ID, gone)


def test_delta_4_the_only_later_row_in_a_fixs_own_turn_is_read():
    case = _case()
    _fix(case, 3)
    row = _row(case, PRESENT, 3)
    assert _line(_closure(_close(case, 4))) == _present(3, row)


def test_delta_5_a_tie_after_an_earlier_relief_is_both():
    case = _case()
    _row(case, GONE, 5)
    present, gone = _row(case, PRESENT, 7), _row(case, GONE, 7)
    assert _line(_closure(_close(case, 8))) == _both(7, present, gone)


def test_x1_x2_later_verifying_data_is_the_last_observation():
    """X1 verifies at T1, R shows it gone at T3, X2 shows it at T5 and joins
    the verifying rows: X2 is the last observation, present."""
    case = _case()
    _row(case, GONE, 3)
    x2 = bound_evidence(
        PRESENT, turn=5, evidence_id="ev_00000000a0b2", rechecks=None,
        source_file_id=upload(case, 5),
    )  # fmt: skip
    case.evidence.append(x2)
    case.problem_verification.verifying_evidence_ids.append(x2.evidence_id)
    assert _line(_closure(_close(case, 6))) == _present(5, x2.evidence_id)


def test_accepted_a_resolution_with_only_a_present_row_in_its_fix_turn():
    """Ruled: true, since nothing on record showed the problem gone."""
    case = _case()
    _fix(case, 6)
    row = _row(case, PRESENT, 6)
    bound_row(case, EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE, turn=6)
    assert _line(_resolution(_resolve(case, 7))) == _present(6, row)


def test_the_relief_row_is_the_mitigations():
    """Two reliefs at T7: the row whose vouched coverage ends latest (C10),
    the one the mitigation names, whatever their order."""
    at = datetime(2026, 11, 7, 8, 0, tzinfo=timezone.utc)

    def covered(end):
        return dict(
            coverage_start_ts=end - timedelta(minutes=30),
            coverage_end_ts=end,
            coverage_source="iso8601_zoned",
            collected_at=at,
        )

    case = _case()
    mitigated(case, attempt=6)
    latest = bound_row(case, GONE, turn=7, **covered(at))
    bound_row(case, GONE, turn=7, **covered(at - timedelta(hours=1)))
    record = _close(case, 8).progress.outcome
    assert record.mitigation.relief_row_id == latest.evidence_id, "premise"
    assert record.problem.last_observed_gone_row_id == latest.evidence_id


def test_the_rows_cited_do_not_depend_on_the_load_order():
    """Evidence loads ``created_at DESC`` while a live case appends: the same
    case folded with its evidence in both orders cites the same rows."""
    at = datetime(2026, 11, 7, 8, 0, tzinfo=timezone.utc)
    case = _case()
    mitigated(case, attempt=6)
    for n in range(3):
        bound_row(case, GONE, turn=7, collected_at=at + timedelta(minutes=n))
        bound_row(case, PRESENT, turn=9, collected_at=at + timedelta(minutes=n))
    _close(case, 10)

    def cited(rows):
        case.evidence = rows
        record = compute_case_outcome(
            case.progress.outcome, case, at=WritePoint.BACKFILL
        )
        p = record.problem
        return (
            p.last_observed_turn,
            p.last_observed_gone_row_id,
            p.last_observed_present_row_id,
            record.mitigation.relief_turn,
            record.mitigation.relief_row_id,
        )

    rows = list(case.evidence)
    forward, backward = cited(rows), cited(rows[::-1])
    assert forward[0] == 9 and forward[3] == 7, "premise: both choices are made"
    assert forward == backward


def _mitigation_status(report: str) -> str:
    return report.split("## Mitigation Status\n\n", 1)[1].split("\n", 1)[0]


def test_a_mitigation_before_verification_ties_no_recheck_to_it():
    """A mitigation at T3, the problem verified at T5 citing a new symptom
    row, no bound row: the problem was last observed present at T5, and the
    mitigation's read, which credits a re-check only through a bound row,
    ties none to it. The two lines agree."""
    case = _case(verifying_at=5)
    mitigated(case, attempt=3)
    report = _closure(_close(case, 6))
    assert _line(report) == _present(5, VERIFYING_ID)
    assert _mitigation_status(report) == (
        "A mitigation was applied (turn 3); the record ties no re-check to it."
    )


def test_a_present_recheck_in_the_mitigations_turn_ties_none_to_it():
    """A verifying row at T1, a mitigation at T6, a bound present re-check at
    T6: the record cannot order the row against the attempt in that turn, so
    the read ties no re-check to it, and the last observation is present."""
    case = _case()
    mitigated(case, attempt=6)
    row = _row(case, PRESENT, 6)
    report = _closure(_close(case, 7))
    assert _line(report) == _present(6, row)
    assert _mitigation_status(report) == (
        "A mitigation was applied (turn 6); the record ties no re-check to it."
    )


# ---------------------------------------------------------------------------
# Wording, the heading, an older record and the backfill
# ---------------------------------------------------------------------------


def test_a_revised_statement_reads_the_observation_before_the_original():
    """The line goes directly under the statement in force, before the one
    originally reported."""
    original = "The billing-exporter is down."
    case = _case()
    case.problem_verification.statement_history.insert(
        0, ProblemStatementRecord(kind=StatementRecordKind.CONFIRMED, text=original)
    )
    row = _row(case, GONE, 4)
    report = _closure(_close(case, 5))
    assert (
        f"{STALE}\n\n{_gone(4, row)}\n\nOriginally reported as: {original}\n" in report
    )


def test_the_line_does_not_depend_on_the_statements_wording():
    neutral = "Requests to the checkout API return HTTP 503."
    case = _case(statement=neutral)
    row = _row(case, GONE, 4)
    report = _closure(_close(case, 5))
    assert f"{neutral}\n\n{_gone(4, row)}\n" in report


def test_the_h1_names_the_summary_and_the_case_follows_it():
    case = _close(_case(), 3)
    case.title = "Billing-exporter Has Remained Unavailable"
    for render, kind in ((_closure, "Closure"), (_resolution, "Resolution")):
        head = render(case).split("\n## ")[0]
        assert head == f"# {kind} Summary\n\n**Case:** {case.title}\n"


class _Counted:
    def __init__(self) -> None:
        self.at: list = []

    def labels(self, *, at):
        self.at.append(at)
        return self

    def inc(self) -> None:
        pass


def _shape_7(case):
    """The record as a shape-7 writer stored it: no observation fields."""
    raw = case.progress.outcome.model_dump(mode="json")
    raw["shape"] = 7
    for field in ("turn", "gone_row_id", "present_row_id"):
        raw["problem"].pop(f"last_observed_{field}")
    return type(case.progress.outcome).model_validate(raw)


def _4250():
    case = _case()
    for turn in (7, 8):
        _row(case, GONE, turn)
    return _close(case, 9)


def test_a_shape_7_record_is_logged_counted_and_gets_no_line(monkeypatch, caplog):
    case = _4250()
    case.progress.outcome = _shape_7(case)
    counter = _Counted()
    monkeypatch.setattr(lifecycle_metrics, "case_outcome_write_failures_total", counter)
    logger = "faultmaven.modules.report.domain.services.report_generation_service"
    with caplog.at_level(logging.WARNING, logger=logger):
        report = _closure(case)
    assert _line(report) is None
    assert counter.at == [WritePoint.READ]
    assert any("problem last observation" in r.getMessage() for r in caplog.records)


def test_the_backfill_refold_fills_the_observation_and_mints_nothing():
    case = _4250()
    current = case.progress.outcome
    stored = _shape_7(case)
    assert stored.problem.last_observed_turn is None, "premise: loads the default"
    case.progress.outcome = stored
    assert needs_record(case), "the backfill refolds it"
    folded = compute_case_outcome(stored, case, at=WritePoint.BACKFILL)
    assert folded == current and folded.problem.last_observed_turn == 8
    rest = {"shape", "problem"}
    assert folded.model_dump(exclude=rest) == stored.model_dump(exclude=rest)
