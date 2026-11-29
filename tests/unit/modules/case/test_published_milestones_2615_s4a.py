"""The API and the UI adapter publish the record's shown milestones (#2615
stage S4a, #2609, ruling Q3 (a)).

``CaseDetail.milestones_completed`` published the raw
``progress.completed_milestones``, so a closed case whose verified mitigation
relapsed listed "mitigation verified" while its report left it out. It and the
UI adapter's three reads now read ``progress.outcome.milestones_shown``. The
corpus (``published_milestones_cases_2615``) is built through the real write
paths, and ``main``'s output on it is the oracle: every case but a relapse
publishes what it did. ``closure_reason`` stays on the stored column (the
census's ``CLOSURE_REASON_COLUMN_READS``). No live LLM.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from functools import cache

import pytest

from faultmaven.core.investigation import lifecycle_metrics, terminal_transitions
from faultmaven.core.investigation.outcome import (
    compute_case_outcome,
    record_case_outcome,
)
from faultmaven.core.investigation.terminal_transitions import (
    should_generate_terminal_summary,
    shown_milestones,
)
from faultmaven.models.api_models import CaseDetail
from faultmaven.modules.case.contracts import CaseState, ClosureReason, WritePoint
from faultmaven.modules.case.domain.services.case_ui_adapter import (
    _MILESTONE_DESCRIPTIONS,
    transform_case_for_ui,
)
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.case_builders import investigating_case
from tests.unit.architecture.test_outcome_derivation_census_2615 import FIELDS
from tests.unit.modules.case import published_milestones_cases_2615 as corpus

pytestmark = pytest.mark.unit

ORACLE = json.loads(corpus.ORACLE.read_text())
_VERIFIED = "mitigation_verified"


@cache
def _saved(name: str):
    return corpus.build(name)


def _case(name: str):
    """The corpus case ``name`` as saved, a fresh copy per read."""
    return _saved(name).model_copy(deep=True)


# ---------------------------------------------------------------------------
# #2609: a relapsed verified mitigation is published as the report lists it
# ---------------------------------------------------------------------------


def test_2609_a_closed_relapse_publishes_the_reports_milestones():
    """Accepted at 6, verified at 7 by a bound relief, seen present again at
    9, then closed through the REST close: ``milestones_completed`` leaves
    out ``mitigation_verified``, as the report's Investigation State does,
    and the UI's count agrees."""
    case = _case("relapsed_closed")
    assert _VERIFIED in case.progress.completed_milestones, "premise: raw flag"
    assert case.state == CaseState.CLOSED, "premise"

    published = CaseDetail.from_case(case).milestones_completed

    assert published == ["mitigation_accepted", "symptom_verified"]
    assert published == shown_milestones(case)
    svc = object.__new__(ReportGenerationService)
    report = asyncio.run(svc._generate_closure_summary(case, {}))
    assert "2 milestones reached: mitigation accepted, symptom verified." in report
    ui = transform_case_for_ui(case)
    assert ui.resolution_summary.milestones_completed == len(published)


def test_2609_an_open_relapse_publishes_the_same_list_on_both_reads():
    case = _case("relapsed_investigating")
    assert _VERIFIED in case.progress.completed_milestones, "premise: raw flag"

    published = CaseDetail.from_case(case).milestones_completed
    progress = transform_case_for_ui(case).progress

    assert _VERIFIED not in published
    assert progress.completed_stage_gates == ["mitigation_accepted"]
    assert {*progress.completed_indicators, *progress.completed_stage_gates} == set(
        published
    )


# ---------------------------------------------------------------------------
# Every other case publishes what main did
# ---------------------------------------------------------------------------


def test_the_oracle_holds_every_case_and_every_closure_reason():
    assert set(ORACLE) == set(corpus.ALL)
    reasons = {entry["closure_reason"] for entry in ORACLE.values()}
    assert {r.value for r in ClosureReason} <= reasons
    assert {entry["state"] for entry in ORACLE.values()} == {s.value for s in CaseState}


@pytest.mark.parametrize("name", sorted(corpus.CASES))
def test_a_case_with_no_relapse_publishes_what_main_did(name):
    assert corpus.render(_case(name)) == ORACLE[name]


def _without_the_relapsed_verify(entry: dict) -> dict:
    """``main``'s output on a relapsed case, less ``mitigation_verified``."""
    want = copy.deepcopy(entry)
    want["milestones_completed"].remove(_VERIFIED)
    ui = want["ui"]
    if "progress" in ui:
        ui["progress"]["completed_stage_gates"].remove(_VERIFIED)
    else:
        ui["resolution_summary.milestones_completed"] -= 1
    return want


@pytest.mark.parametrize("name", sorted(corpus.RELAPSED))
def test_a_relapsed_case_publishes_main_less_the_relapsed_verify(name):
    assert corpus.render(_case(name)) == _without_the_relapsed_verify(ORACLE[name])


def test_a_case_with_no_record_publishes_none_where_main_published_the_raw_list():
    """``main`` published the live raw list; the head publishes the record's,
    and there is none: no milestones, so the stalled case's transparency
    names the first DIAGNOSIS milestone pending."""
    want = copy.deepcopy(ORACLE["unread_no_record"])
    assert want["milestones_completed"], "premise: main published milestones"
    want["milestones_completed"] = []
    progress = want["ui"]["progress"]
    progress["completed_indicators"] = progress["completed_stage_gates"] = []
    want["ui"]["progress_transparency"].update(
        pending_milestone="symptom_verified",
        milestone_description=_MILESTONE_DESCRIPTIONS["symptom_verified"],
    )

    assert corpus.render(_case("unread_no_record")) == want


def test_a_case_saved_after_a_raised_fold_publishes_the_prior_folds_list():
    """``main`` published the live raw list, with the fix documented after
    the last fold that stored; the head publishes that fold's list, without
    it (#2615 P13: every reader reads the last saved record)."""
    case = _case("unread_stale_record")
    assert case.progress.solution_proposed, "premise: documented after the fold"
    assert "solution_proposed" not in case.progress.outcome.milestones_shown
    want = copy.deepcopy(ORACLE["unread_stale_record"])
    want["milestones_completed"].remove("solution_proposed")
    want["ui"]["progress"]["completed_indicators"].remove("solution_proposed")

    assert corpus.render(case) == want


# ---------------------------------------------------------------------------
# The summary gate keeps its raw read (critique point 4)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted({**corpus.CASES, **corpus.RELAPSED}))
def test_the_raw_and_shown_lists_are_non_empty_together(name):
    """``should_generate_terminal_summary`` counts the raw list, part of its
    content predicate: on a current record the shown list drops only a
    relapsed ``mitigation_verified``, whose ``mitigation_accepted`` it keeps,
    so the gate's milestone leg reads the same either way (``UNREAD`` holds
    no current record)."""
    case = _case(name)
    raw = case.progress.completed_milestones
    shown = case.progress.outcome.milestones_shown
    assert bool(raw) == bool(shown)
    assert set(shown) <= set(raw)


def test_the_summary_gate_reads_substance_on_a_closed_relapse():
    assert should_generate_terminal_summary(_case("relapsed_closed"))


# ---------------------------------------------------------------------------
# A case with no record publishes no milestones, and says so
# ---------------------------------------------------------------------------


class _Counted:
    """The write-failure counter's ``at`` labels, in order."""

    def __init__(self) -> None:
        self.at: list = []

    def labels(self, *, at):
        self.at.append(at)
        return self

    def inc(self) -> None:
        pass


@pytest.mark.parametrize(
    "name", ["unread_no_record", "closed_mitigation_sufficient", "inquiry"]
)
def test_a_case_with_no_record_is_logged_and_counted_once_per_read(
    monkeypatch, caplog, name
):
    """No fallback to the raw list (ruling Q6): a missing record is a
    defect, logged with the case id and counted on
    ``case_outcome_write_failures_total{at="read"}``, once per read: the
    detail, and the UI transform, which reads the list once for both its
    progress and its transparency."""
    case = _case(name)
    case.progress.outcome = None
    counter = _Counted()
    monkeypatch.setattr(lifecycle_metrics, "case_outcome_write_failures_total", counter)
    reads = 1 if case.state == CaseState.INQUIRY else 2

    with caplog.at_level(logging.WARNING, logger="faultmaven.models.api_models"):
        assert CaseDetail.from_case(case).milestones_completed == []
        transform_case_for_ui(case)

    warned = [
        r
        for r in caplog.records
        if r.name == "faultmaven.models.api_models" and r.levelno == logging.WARNING
    ]
    assert len(warned) == reads
    assert all(case.case_id in r.getMessage() for r in warned)
    assert counter.at == [WritePoint.READ] * len(warned)


def test_a_metrics_error_never_fails_the_read(monkeypatch):
    class _Broken:
        def labels(self, **_kw):
            raise RuntimeError("the registry")

    case = _case("unread_no_record")
    monkeypatch.setattr(
        lifecycle_metrics, "case_outcome_write_failures_total", _Broken()
    )
    assert CaseDetail.from_case(case).milestones_completed == []


def test_no_fold_takes_the_read_point():
    """``WritePoint.READ`` names a case read, which folds nothing: the fold
    refuses it, and a record write at it stores nothing."""
    case = _case("investigating_identified")
    prior = case.progress.outcome
    with pytest.raises(ValueError, match="READ"):
        compute_case_outcome(prior, case, at=WritePoint.READ)
    assert record_case_outcome(case, at=WritePoint.READ) is False
    assert case.progress.outcome is prior


# ---------------------------------------------------------------------------
# Partial pin 2: the census's raw fields are not read
# ---------------------------------------------------------------------------


class _Poisoned:
    """``target`` with each name in ``poisoned`` raising on read, and each
    name in ``wrapped`` answered by its wrapper."""

    def __init__(self, target, poisoned, **wrapped) -> None:
        object.__setattr__(self, "_target", target)
        object.__setattr__(self, "_poisoned", frozenset(poisoned))
        object.__setattr__(self, "_wrapped", wrapped)

    def __getattribute__(self, name: str):
        if name in object.__getattribute__(self, "_poisoned"):
            raise AssertionError(f"read the raw field {name}")
        wrapped = object.__getattribute__(self, "_wrapped")
        if name in wrapped:
            return wrapped[name]
        return getattr(object.__getattribute__(self, "_target"), name)

    def __setattr__(self, name: str, value) -> None:
        setattr(object.__getattribute__(self, "_target"), name, value)


def _poisoned(case, *, allowed=frozenset()):
    """``case`` with the census's ``FIELDS`` raising on the case, its
    progress and its mitigation, but ``allowed``."""
    fields = set(FIELDS) - set(allowed)
    progress = case.progress
    mitigation = progress.mitigation
    if mitigation is not None:
        mitigation = _Poisoned(mitigation, fields)
    return _Poisoned(
        case, fields, progress=_Poisoned(progress, fields, mitigation=mitigation)
    )


def _unwrapped(case):
    if isinstance(case, _Poisoned):
        return object.__getattribute__(case, "_target")
    return case


_EVERY = sorted(corpus.ALL)


@pytest.mark.parametrize("name", _EVERY)
def test_case_detail_reads_no_raw_outcome_field(name):
    """``closure_reason`` is its declared column read; every other census
    field raises."""
    case = _case(name)
    want = CaseDetail.from_case(case)
    assert CaseDetail.from_case(_poisoned(case, allowed={"closure_reason"})) == want


@pytest.mark.parametrize("name", _EVERY)
def test_the_ui_adapter_reads_no_raw_outcome_field(monkeypatch, name):
    """Every phase. The Report tab's note reads the summary gate, a content
    predicate the census declares (``CONTENT_ACCESSORS``), on the case
    itself."""
    real = terminal_transitions.terminal_summary_skip_reason
    monkeypatch.setattr(
        terminal_transitions,
        "terminal_summary_skip_reason",
        lambda case: real(_unwrapped(case)),
    )
    case = _case(name)
    want = transform_case_for_ui(case)
    assert transform_case_for_ui(_poisoned(case)) == want


def test_the_poisoned_case_raises_on_a_raw_read():
    """A positive control: the raw list and the mitigation's flag raise."""
    case = _poisoned(_case("investigating_mitigation_verified"))
    with pytest.raises(AssertionError, match="completed_milestones"):
        case.progress.completed_milestones
    with pytest.raises(AssertionError, match="verified"):
        case.progress.mitigation.verified
    with pytest.raises(AssertionError, match="closure_reason"):
        _poisoned(investigating_case()).closure_reason
