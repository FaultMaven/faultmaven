"""The outcome publishes the closure's title and short label and the solution
row (#3213, #2615 stage S5a).

The record's outcome published one label per closure reason, the closure
summary's sentence, so the copilot kept ``CLOSURE_DISPLAY_INFO`` and the
dashboard ``CLOSURE_REASON_DISPLAY`` and derived its solution row itself. Now
``CaseDetail.outcome.closure`` carries ``title`` and ``short_label`` beside
``label``, and ``CaseDetail.outcome.solution_label`` the solution row, read
from the record alone. The strings are the clients' own, captured offline
from their ``origin/main`` into ``client_closure_strings_3213.json`` (never
typed); "Inquiry only" in ``title`` is the one chosen on #3213. No live LLM.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path

import pytest

from faultmaven.models.api_models import CaseDetail, CaseOutcomeView
from faultmaven.modules.case import contracts
from faultmaven.modules.case.contracts import (
    CLOSURE_REASON_SHORT_LABELS,
    CLOSURE_REASON_TITLES,
    SOLUTION_LABELS,
    CaseState,
    ClosureReason,
    SolutionRow,
    closure_reason_table,
)
from faultmaven.modules.case.domain.models.lifecycle import member_table
from tests.unit.modules.case import published_milestones_cases_2615 as s4a
from tests.unit.modules.report import report_outcome_cases_3140 as corpus

pytestmark = pytest.mark.unit

_CLIENTS = json.loads(
    (Path(__file__).with_name("client_closure_strings_3213.json")).read_text()
)
_COPILOT = _CLIENTS["copilot_closure_display_info"]
_DASHBOARD = _CLIENTS["dashboard_closure_reason_display"]
_SOLUTION_ROW = _CLIENTS["dashboard_solution_row"]
_DECLINED = ClosureReason.RESOLUTION_DECLINED


@cache
def _saved(name: str):
    if name in corpus.ALL:
        return corpus.build(name)
    return s4a.build(name)


def _case(name: str):
    return _saved(name).model_copy(deep=True)


def _outcome(case) -> dict:
    return CaseDetail.from_case(case).model_dump(mode="json")["outcome"]


# ---------------------------------------------------------------------------
# The tables: exhaustive, and the clients' strings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "table",
    [CLOSURE_REASON_TITLES, CLOSURE_REASON_SHORT_LABELS],
    ids=["title", "short"],
)
def test_every_closure_reason_has_a_title_and_a_short_label(table):
    assert set(table) == set(ClosureReason)
    partial = {k: v for k, v in table.items() if k != ClosureReason.INQUIRY_ONLY}
    with pytest.raises(ValueError, match="inquiry_only"):
        closure_reason_table(partial)


def test_the_solution_row_has_a_label_for_each_state():
    """``SOLUTION_LABELS`` is a ``member_table`` over ``SolutionRow``: a table
    missing a state is refused when the module is imported."""
    assert set(SOLUTION_LABELS) == set(SolutionRow)
    assert {r.value for r in SolutionRow} == {"verified", "confirmed", "not_verified"}
    partial = {k: v for k, v in SOLUTION_LABELS.items() if k != SolutionRow.CONFIRMED}
    with pytest.raises(ValueError, match="confirmed"):
        member_table(SolutionRow, partial, noun="a solution-row")


def test_the_short_labels_are_the_copilots():
    assert set(_COPILOT) == {r.value for r in ClosureReason}, "capture premise"
    assert {r.value: v for r, v in CLOSURE_REASON_SHORT_LABELS.items()} == {
        k: v["shortLabel"] for k, v in _COPILOT.items()
    }


def test_the_titles_are_the_clients_with_inquiry_only_chosen():
    """Both clients render one set of names; they disagree on ``inquiry_only``
    alone, and ``title`` takes the dashboard's sentence case for it."""
    titles = {r.value: v for r, v in CLOSURE_REASON_TITLES.items()}
    assert titles == _DASHBOARD
    copilot = {k: v["label"] for k, v in _COPILOT.items()}
    differs = {k for k in titles if titles[k] != copilot[k]}
    assert differs == {"inquiry_only"}, "the one chosen string"
    assert copilot["inquiry_only"] == "Inquiry Only"
    assert titles["inquiry_only"] == "Inquiry only"


def test_the_solution_labels_are_the_dashboards():
    assert SOLUTION_LABELS[SolutionRow.VERIFIED] == _SOLUTION_ROW["solution_verified"]
    assert (
        SOLUTION_LABELS[SolutionRow.CONFIRMED] == _SOLUTION_ROW["resolution_declined"]
    )
    assert SOLUTION_LABELS[SolutionRow.NOT_VERIFIED] == _SOLUTION_ROW["neither"]


def test_the_tables_are_exported_by_the_case_contract():
    from faultmaven.modules.case.domain.models import lifecycle

    assert contracts.CLOSURE_REASON_TITLES is lifecycle.CLOSURE_REASON_TITLES
    assert (
        contracts.CLOSURE_REASON_SHORT_LABELS is lifecycle.CLOSURE_REASON_SHORT_LABELS
    )
    assert contracts.SOLUTION_LABELS is lifecycle.SOLUTION_LABELS


# ---------------------------------------------------------------------------
# CaseDetail.outcome
# ---------------------------------------------------------------------------

_CLOSED = sorted(
    n for n in corpus.CASES if n.startswith(("closed_", "relapsed_closed"))
)


@pytest.mark.parametrize("name", _CLOSED)
def test_every_closed_record_publishes_its_reasons_title_and_short_label(name):
    case = _case(name)
    reason = case.progress.outcome.closure.reason
    closure = _outcome(case)["closure"]
    assert closure["title"] == CLOSURE_REASON_TITLES[reason]
    assert closure["short_label"] == CLOSURE_REASON_SHORT_LABELS[reason]
    assert closure["label"] == contracts.CLOSURE_REASON_LABELS[reason], "unchanged"


def _projecting_declined():
    """An open record whose projected close is ``resolution_declined``."""
    case = _case("investigating_identified")
    record = case.progress.outcome
    case.progress.outcome = record.model_copy(
        update={"closure": record.closure.model_copy(update={"reason": _DECLINED})}
    )
    return case


@pytest.mark.parametrize(
    "build, closure_null, expected",
    [
        (lambda: _case("resolved"), True, "Verified"),
        (lambda: _case("closed_resolution_declined"), False, "Confirmed to work"),
        (_projecting_declined, True, "Not verified"),
        (lambda: _case("unread_declined_raised_fold"), True, "Not verified"),
        (lambda: _case("closed_solution_deferred"), False, "Not verified"),
        (lambda: _case("investigating_identified"), True, "Not verified"),
    ],
    ids=[
        "resolved_verified",
        "closed_declined",
        "open_projecting_declined",
        "closed_case_open_fold_declined",
        "closed_neither",
        "open_neither",
    ],
)
def test_the_solution_label_reads_the_record(build, closure_null, expected):
    """RESOLVED publishes its row with ``closure`` null; ``Confirmed to work``
    only for a record folded under CLOSED with ``resolution_declined``."""
    outcome = _outcome(build())
    assert outcome["solution_label"] == expected
    assert (outcome["closure"] is None) is closure_null


def test_a_case_with_no_record_has_no_outcome():
    case = _case("unread_resolved_no_record")
    assert case.progress.outcome is None, "premise"
    assert _outcome(case) is None


@pytest.mark.parametrize(
    "name",
    sorted(
        n
        for n in {*corpus.CASES, *s4a.CASES}
        if _saved(n).progress.outcome is not None
        and _saved(n).progress.outcome.folded_under == _saved(n).state
    ),
)
def test_the_row_is_the_one_the_dashboard_derived(name):
    """Where the record is the case's own state's fold, the row equals the
    dashboard's derivation from ``milestones_completed`` and ``closure_reason``
    (``IssueTab.tsx``)."""
    detail = CaseDetail.from_case(_case(name))
    assert detail.outcome.solution_label == _dashboard_row(detail)


def _dashboard_row(detail) -> str:
    """The dashboard's derivation (``IssueTab.tsx``): ``milestones_completed``
    and the ``closure_reason`` column."""
    if "solution_verified" in detail.milestones_completed:
        return _SOLUTION_ROW["solution_verified"]
    if detail.closure_reason == _DECLINED:
        return _SOLUTION_ROW["resolution_declined"]
    return _SOLUTION_ROW["neither"]


def test_a_raised_fold_declined_case_differs_from_the_column_row():
    """A CLOSED ``resolution_declined`` case whose terminal write raised holds
    a record folded under an open state: the server says "Not verified" with
    ``closure`` null, where the dashboard derived "Confirmed to work" from the
    column."""
    case = _case("unread_declined_raised_fold")
    record = case.progress.outcome
    assert case.state == CaseState.CLOSED and case.closure_reason == _DECLINED
    assert record.folded_under == CaseState.INVESTIGATING, "premise: raised"
    detail = CaseDetail.from_case(case)
    assert detail.outcome.model_dump(mode="json") == {
        "closure": None,
        "solution_label": "Not verified",
    }
    assert _dashboard_row(detail) == "Confirmed to work"


@pytest.mark.parametrize(
    "name, poison, expected",
    [
        (
            "resolved",
            {"state": CaseState.CLOSED, "closure_reason": _DECLINED},
            "Verified",
        ),
        (
            "closed_resolution_declined",
            {
                "closure_reason": ClosureReason.SOLUTION_DEFERRED,
                "solution_verified": True,
            },
            "Confirmed to work",
        ),
        (
            "closed_solution_deferred",
            {"closure_reason": _DECLINED, "solution_verified": True},
            "Not verified",
        ),
    ],
    ids=["resolved", "closed_declined", "closed_neither"],
)
def test_the_solution_label_reads_the_record_alone(name, poison, expected):
    """Pin 2: fields outside ``progress.outcome`` set to contradict the record
    leave the record's answer."""
    case = _case(name)
    progress = case.progress.model_copy(
        update={"solution_verified": poison.pop("solution_verified", False)}
    )
    poisoned = case.model_copy(update={**poison, "progress": progress})
    assert CaseOutcomeView.from_case(poisoned).solution_label == expected
