"""One closure label table and one bound closure reason (#3140 stage S4c-1,
#2419, #2421).

The report kept its own label table, read from the raw column, which said
what the reason's predicate does not know: ``solution_deferred`` "implementation
deferred" (#2421), ``closed_insufficient_evidence`` "insufficient evidence to
establish the problem or its cause", and, for a close whose record identified
a cause, a Data Boundary saying no single cause could be grounded and a
Recommendation naming "the most promising lead" (#2419). The labels are now
one table in ``lifecycle.py`` (``CLOSURE_REASON_LABELS``), with the copy
ruled on #3140; the report binds one reason (the record's, else the column)
for every section; ``GET /cases/{id}`` publishes ``outcome.closure``. Built
on the report corpus (``report_outcome_cases_3140``) and S4a's
(``published_milestones_cases_2615``). No live LLM.
"""

from __future__ import annotations

import asyncio
import logging
from functools import cache
from types import SimpleNamespace

import pytest

from faultmaven.core.investigation import lifecycle_metrics
from faultmaven.core.investigation.narration.replies import closure_statement
from faultmaven.models.api_models import CaseDetail
from faultmaven.modules.case import contracts
from faultmaven.modules.case.contracts import (
    AttemptOutcome,
    ClosureReason,
    EvidenceNeed,
    FixWindowRecord,
    FixWindowState,
    NeedObtainability,
    NeedPurpose,
    NeedState,
    WritePoint,
)
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.unit.modules.case import published_milestones_cases_2615 as s4a
from tests.unit.modules.report import report_outcome_cases_3140 as corpus

pytestmark = pytest.mark.unit

_INSUFFICIENT = ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE
_DEFERRED = ClosureReason.SOLUTION_DEFERRED
#: The copy ruled by consensus on #3140 (S4c-1).
_DEFERRED_LABEL = "Closed — cause identified and a fix documented; not resolved"
_INSUFFICIENT_LABEL = "Closed — not resolved"
_BOUNDARY = "A root cause was identified; no fix of it was confirmed to work."
_FOLLOW_UP = (
    "A follow-up should start from the identified cause: apply a fix for it "
    "and confirm the problem is gone."
)
_BOUNDARY_HEADING = "## Data Boundary — Why This Remains Unresolved\n"


@cache
def _saved(name: str):
    if name in corpus.ALL:
        return corpus.build(name)
    return s4a.build(name)


def _case(name: str):
    return _saved(name).model_copy(deep=True)


def _report(case) -> str:
    svc = object.__new__(ReportGenerationService)
    return asyncio.run(svc._generate_closure_summary(case, {}))


def _section(report: str, heading: str) -> str:
    """The text under ``heading``, up to the next section."""
    return report.split(heading, 1)[1].split("\n## ")[0].strip()


def _with_record(case, **update):
    """``case`` with its stored record's fields replaced: ``reason`` (the
    closure's), ``leg`` (the cause's identification leg), ``attempts``."""
    record = case.progress.outcome
    changes = {}
    if "reason" in update:
        changes["closure"] = record.closure.model_copy(
            update={"reason": update["reason"]}
        )
    if "leg" in update:
        changes["cause"] = record.cause.model_copy(
            update={"identification_leg": update["leg"]}
        )
    if "attempts" in update:
        changes["attempts"] = list(update["attempts"])
    case.progress.outcome = record.model_copy(update=changes)
    return case


def _identified(attempts=(), leg="chain"):
    """#2419's shape: a CLOSED ``closed_insufficient_evidence`` case, with a
    candidate in play and an outstanding discriminating need, whose stored
    terminal record holds an identification leg and ``attempts``."""
    case = _case("relapsed_closed")
    record = case.progress.outcome
    assert record.folded_under.is_terminal and record.closure.reason == _INSUFFICIENT
    assert case.closure_reason == _INSUFFICIENT, "premise: the column agrees"
    hypothesis = next(iter(case.hypotheses.values()))
    case.evidence_needs.append(
        EvidenceNeed(
            need_id="eneed_000000000001",
            case_id=case.case_id,
            purpose=NeedPurpose.CAUSAL_VERIFICATION,
            request_text="the pool's wait histogram during an incident",
            rationale="it separates the candidates",
            state=NeedState.PENDING,
            obtainability=NeedObtainability.OBTAINABLE,
            motivating_hypothesis_ids=[hypothesis.hypothesis_id],
            created_at_turn=2,
        )
    )
    return _with_record(case, leg=leg, attempts=attempts)


def _window(state, turn=None) -> FixWindowRecord:
    return FixWindowRecord(fix_turn=turn, state=state, observed=True)


# ---------------------------------------------------------------------------
# One table, two ruled labels
# ---------------------------------------------------------------------------


def test_the_labels_are_one_table_in_the_case_module():
    from faultmaven.modules.case.domain.models import lifecycle

    labels = lifecycle.CLOSURE_REASON_LABELS
    assert contracts.CLOSURE_REASON_LABELS is labels
    assert set(labels) == set(ClosureReason)
    assert not hasattr(ReportGenerationService, "_CLOSURE_REASON_LABELS")
    assert labels[_DEFERRED] == _DEFERRED_LABEL
    assert labels[_INSUFFICIENT] == _INSUFFICIENT_LABEL


def test_2421_the_solution_deferred_report_says_not_resolved():
    case = _case("closed_solution_deferred")
    assert case.progress.outcome.closure.reason == _DEFERRED, "premise"
    report = _report(case)
    assert _section(report, "## Closure Reason\n") == _DEFERRED_LABEL
    assert "implementation deferred" not in report


_CLOSED = sorted(
    name for name in corpus.CASES if name.startswith(("closed_", "relapsed_closed"))
)


@pytest.mark.parametrize("name", _CLOSED)
def test_the_report_and_the_api_state_one_label(name):
    """Every closed case's report line and ``outcome.closure.label`` are the
    table's entry for the record's reason."""
    case = _case(name)
    reason = case.progress.outcome.closure.reason
    label = contracts.CLOSURE_REASON_LABELS[reason]
    assert _section(_report(case), "## Closure Reason\n") == label
    closure = CaseDetail.from_case(case).model_dump(mode="json")["outcome"]["closure"]
    statement = closure_statement(case.progress.outcome)
    assert closure == {
        "reason": reason.value,
        "label": label,
        "title": contracts.CLOSURE_REASON_TITLES[reason],
        "short_label": contracts.CLOSURE_REASON_SHORT_LABELS[reason],
        "statement": statement,
    }


# ---------------------------------------------------------------------------
# #2419: a closed_insufficient_evidence close whose record identified a cause
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "attempts",
    [
        [],
        [AttemptOutcome(action_id="a", kind="interception", accepted_in_turn=12)],
        [
            AttemptOutcome(
                action_id="a",
                kind="remediation",
                accepted_in_turn=9,
                window=_window(FixWindowState.FAILED, 9),
            )
        ],
    ],
    ids=["no_attempt", "workaround", "failed_fix"],
)
def test_2419_the_report_says_the_cause_was_identified(attempts):
    report = _report(_identified(attempts))
    assert _section(report, "## Closure Reason\n") == _INSUFFICIENT_LABEL
    boundary = _section(report, _BOUNDARY_HEADING)
    assert boundary == _BOUNDARY
    assert _section(report, "## Recommendation\n") == _FOLLOW_UP
    assert "Candidates still in play" not in report
    assert "Outstanding discriminating data" not in report
    assert "most promising lead" not in report
    assert "could not ground" not in report and "be grounded" not in report


@pytest.mark.parametrize(
    "leg, attempts",
    [
        (None, []),
        ("chain", [AttemptOutcome(window=_window(FixWindowState.SUCCEEDED))]),
    ],
    ids=["no_leg", "succeeded_window"],
)
def test_2419_without_a_leg_or_with_a_succeeded_window_keeps_the_lists(leg, attempts):
    report = _report(_identified(attempts, leg=leg))
    boundary = _section(report, _BOUNDARY_HEADING)
    assert _BOUNDARY not in report and _FOLLOW_UP not in report
    assert "**Candidates still in play:**" in boundary
    assert "**Outstanding discriminating data:**" in boundary
    assert "most promising lead" in _section(report, "## Recommendation\n")


# ---------------------------------------------------------------------------
# One bound reason: the record's, else the column
# ---------------------------------------------------------------------------


def test_every_section_reads_the_records_reason(monkeypatch):
    """The column says closed_insufficient_evidence; the record
    solution_deferred. The label, the boundary, the Recommendation and
    Mitigation Status's argument all read the record's."""
    case = _with_record(_case("relapsed_closed"), reason=_DEFERRED)
    assert case.closure_reason == _INSUFFICIENT, "premise: the column differs"
    seen = []
    real = ReportGenerationService._mitigation_status

    def spy(self, case, record, reason):
        seen.append(reason)
        return real(self, case, record, reason)

    monkeypatch.setattr(ReportGenerationService, "_mitigation_status", spy)
    report = _report(case)
    assert _section(report, "## Closure Reason\n") == _DEFERRED_LABEL
    assert "## Data Boundary" not in report and "## Recommendation" not in report
    assert seen == [_DEFERRED]


def test_a_declined_column_under_another_record_reason_renders_no_declined_block():
    """The column says resolution_declined; the record solution_deferred. The
    closure summary renders the record's label and none of the declined
    close's confirming evidence; its solutions, with no action to say which
    ran, are listed as the deferred close lists them (#3653)."""
    case = _with_record(_case("closed_resolution_declined"), reason=_DEFERRED)
    assert case.closure_reason == ClosureReason.RESOLUTION_DECLINED, "premise"
    report = _report(case)
    assert _section(report, "## Closure Reason\n") == _DEFERRED_LABEL
    for heading in ("Confirming Evidence", "Solution Applied"):
        assert f"## {heading}" not in report
    assert report.count("## Solutions Proposed") == 1


def test_a_record_with_no_reason_reads_the_column_and_logs_it(caplog):
    case = _with_record(_case("closed_solution_deferred"), reason=None)
    logger = "faultmaven.modules.report.domain.services.report_generation_service"
    with caplog.at_level(logging.WARNING, logger=logger):
        report = _report(case)
    assert _section(report, "## Closure Reason\n") == _DEFERRED_LABEL
    assert any(
        "no closure reason on the record" in r.getMessage()
        and case.case_id in r.getMessage()
        for r in caplog.records
    )


class _Counted:
    """The write-failure counter's ``at`` labels, in order."""

    def __init__(self) -> None:
        self.at: list = []

    def labels(self, *, at):
        self.at.append(at)
        return self

    def inc(self) -> None:
        pass


_DECLINED = ClosureReason.RESOLUTION_DECLINED
_OLDER = "a declined close's older record"


def _resolution_summary(case) -> str:
    svc = object.__new__(ReportGenerationService)
    return asyncio.run(svc._generate_resolution_summary(case, {}))


@pytest.mark.parametrize(
    "name, reason, render, guarded",
    [("relapsed_closed", _DECLINED, _report, True),
     ("relapsed_closed", _DECLINED, _resolution_summary, True),
     ("closed_resolution_declined", _INSUFFICIENT, _resolution_summary, False)],
    ids=["record_declined:closure", "record_declined:resolution",
         "column_declined:resolution"],
)  # fmt: skip
def test_the_older_shape_guard_reads_the_records_reason(
    monkeypatch, caplog, name, reason, render, guarded
):
    """A shape-5 record of a CLOSED case: the declined close's guard (no
    confirmed rows, logged and counted) applies when the record's reason is
    resolution_declined, whatever the column says, and not otherwise. The
    column direction runs through the resolution summary, which reaches the
    guard whatever the reason; the closure summary reaches it only on a
    declined reason."""
    case = _with_record(_case(name), reason=reason)
    assert (case.closure_reason == _DECLINED) is not guarded, "premise"
    case.progress.outcome = case.progress.outcome.model_copy(update={"shape": 5})
    counter = _Counted()
    monkeypatch.setattr(lifecycle_metrics, "case_outcome_write_failures_total", counter)
    logger = "faultmaven.modules.report.domain.services.report_generation_service"
    with caplog.at_level(logging.WARNING, logger=logger):
        render(case)
    older = [r for r in caplog.records if _OLDER in r.getMessage()]
    assert len(older) == (1 if guarded else 0)
    # #3299: below shape 8 the problem's last observation is unread too.
    assert counter.at == [WritePoint.READ] * (2 if guarded else 1)


# ---------------------------------------------------------------------------
# The API: CaseDetail.outcome
# ---------------------------------------------------------------------------


def test_2419_the_api_publishes_the_closure_of_an_identified_cause():
    case = _identified()
    outcome = CaseDetail.from_case(case).model_dump(mode="json")["outcome"]
    assert outcome == {
        "closure": {
            "reason": _INSUFFICIENT.value,
            "label": _INSUFFICIENT_LABEL,
            "title": "Insufficient evidence",
            "short_label": "Insufficient Evidence",
            "statement": (
                "Case closed — a root cause was identified; no fix of it was "
                "confirmed. No fix was recorded as carried out in the case. The problem was "
                "observed relieved after the mitigation (turn 7); the problem was "
                "seen again at turn 9."
            ),
        },
        "solution_label": "Not verified",
    }


def test_a_case_with_no_record_has_no_outcome():
    case = _case("unread_declined_no_record")
    assert case.progress.outcome is None, "premise"
    assert CaseDetail.from_case(case).model_dump(mode="json")["outcome"] is None


@pytest.mark.parametrize(
    "name", ["investigating_identified", "inquiry", "unread_declined_raised_fold"]
)
def test_no_closure_without_a_terminal_closed_record(name):
    """An open case's record holds the reason a close would have now; a
    CLOSED case whose terminal fold raised holds no terminal record. Neither
    publishes a closure."""
    case = _case(name)
    record = case.progress.outcome
    assert record is not None and not record.folded_under.is_terminal, "premise"
    outcome = CaseDetail.from_case(case).model_dump(mode="json")["outcome"]
    assert outcome == {"closure": None, "solution_label": "Not verified"}


def test_a_resolved_case_publishes_no_closure():
    """A RESOLVED case's record, even one holding a closure reason, is not a
    CLOSED fold."""
    case = _case("resolved")
    assert CaseDetail.from_case(case).model_dump(mode="json")["outcome"] == {
        "closure": None,
        "solution_label": "Verified",
    }
    case = _with_record(case, reason=_DEFERRED)
    assert case.progress.outcome.folded_under.value == "resolved", "premise"
    outcome = CaseDetail.from_case(case).model_dump(mode="json")["outcome"]
    assert outcome == {"closure": None, "solution_label": "Verified"}


class _Poisoned:
    """A case on which every attribute read raises but ``progress.outcome``."""

    def __init__(self, case) -> None:
        object.__setattr__(
            self, "progress", SimpleNamespace(outcome=case.progress.outcome)
        )

    def __getattribute__(self, name: str):
        if name == "progress":
            return object.__getattribute__(self, name)
        raise AssertionError(f"the outcome view read case.{name}")


@pytest.mark.parametrize(
    "name",
    [*_CLOSED, "resolved", "investigating_identified", "unread_declined_no_record"],
)
def test_the_outcome_view_reads_the_record_alone(name):
    """Pin 2: the view is built from ``progress.outcome`` and nothing else."""
    from faultmaven.models.api_models import CaseOutcomeView

    case = _case(name)
    assert CaseOutcomeView.from_case(_Poisoned(case)) == CaseOutcomeView.from_case(case)
