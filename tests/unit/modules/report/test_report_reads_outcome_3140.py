"""The closure summary and the confirming evidence read the case's outcome
record (#3140 stage S4b-1, #2500).

``_fix_and_confirming_evidence`` qualified a causal_absence row by the
confirm-stamp's rows and the re-derived cause leg, or, with no leg, by the
polarity fallback (``confirming_polarity_rows``), which cited an unnamed row
from a fix nobody confirmed (#2500). It now qualifies exactly the record's
``resolution.confirmed_row_ids``, which a ``resolution_declined`` close also
mints (shape 6). ``_generate_closure_summary`` reads the record's
``milestones_shown``, ``closure.statement`` and ``mitigation``. A missing,
open-folded or (for a declined close) older-shape record is logged, counted
and renders nothing in its place. The corpus (``report_outcome_cases_3140``)
is built through the real write paths, and ``main``'s output on it is the
oracle. No live LLM.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from functools import cache

import pytest

from faultmaven.cli.backfill_case_outcome import needs_record
from faultmaven.core.investigation import (
    cause_assurance,
    lifecycle_metrics,
    terminal_transitions,
)
from faultmaven.core.investigation import outcome as outcome_module
from faultmaven.core.investigation.narration.offers import mitigation_sentence
from faultmaven.core.investigation.outcome import compute_case_outcome
from faultmaven.modules.case.contracts import (
    CURRENT_OUTCOME_SHAPE,
    CaseState,
    ClosureReason,
    EvidenceCategory,
    WritePoint,
)
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.unit.architecture.test_outcome_derivation_census_2615 import FIELDS
from tests.unit.modules.report import report_outcome_cases_3140 as corpus

pytestmark = pytest.mark.unit

ORACLE = json.loads(corpus.ORACLE.read_text())
_ABSENCE = EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE
_CITED = "- **[causal absence evidence]** "
#: The Investigation State line with no record (ruled by consensus on #3147).
_NO_MILESTONES = (
    "The case's outcome record was unavailable when this summary was written, "
    "so the milestones the case reached, if any, are not listed."
)


@cache
def _saved(name: str):
    return corpus.build(name)


def _case(name: str):
    """The corpus case ``name`` as saved, a fresh copy per read."""
    return _saved(name).model_copy(deep=True)


def _svc() -> ReportGenerationService:
    return object.__new__(ReportGenerationService)


def _section(case) -> str:
    """The case's Confirming Evidence section, as its report renders it."""
    report = corpus.render(case)["report"]
    if "## Confirming Evidence" not in report:
        return ""
    return report.split("## Confirming Evidence")[1].split("\n## ")[0]


def _absence_rows(case, ids) -> list:
    rows = {e.evidence_id: e for e in case.evidence}
    return [rows[i] for i in ids if i in rows and rows[i].category == _ABSENCE]


# ---------------------------------------------------------------------------
# The oracle: main's report, but for the stated differences
# ---------------------------------------------------------------------------


def _without_citation(report: str, text: str) -> str:
    """``report`` less the one causal_absence citation holding ``text``, with
    the uncited count one higher."""
    lines = report.split("\n")
    (hit,) = [
        i for i, line in enumerate(lines) if line.startswith(_CITED) and text in line
    ]
    del lines[hit]

    def bump(match: re.Match) -> str:
        n = int(match[1]) + 1
        return f"_{n} additional evidence item{'s' if n != 1 else ''} collected"

    return re.sub(
        r"_(\d+) additional evidence items? collected", bump, "\n".join(lines), 1
    )


#: The cases whose report loses one citation on the head, the row's text and
#: why: the polarity fallback's rows on a case resolved before 2a (ruling Q6),
#: #2500's unnamed row, and a cause row with no problem leg beside it, which
#: the record's RESOLVED rule (``outcome._resolution``) leaves out.
_DROPPED = {
    "resolved_pre_2a": corpus._CAUSE_GONE_LINE,
    "resolved_two_roots_2500": corpus._CAUSE_GONE_LINE,
    "resolved_cause_leg_only": "the projected token audience now reads",
}


def test_the_oracle_holds_every_case():
    assert set(ORACLE) == set(corpus.ALL)
    assert {e["state"] for e in ORACLE.values()} == {"resolved", "closed"}
    reasons = {e["closure_reason"] for e in ORACLE.values()} - {None}
    assert reasons == {r.value for r in ClosureReason}


@pytest.mark.parametrize("name", sorted(set(corpus.CASES) - set(_DROPPED)))
def test_a_case_with_a_current_record_reports_what_main_did(name):
    assert corpus.render(_case(name)) == ORACLE[name]


@pytest.mark.parametrize("name", sorted(_DROPPED))
def test_a_stated_difference_drops_one_citation(name):
    want = dict(ORACLE[name])
    want["report"] = _without_citation(want["report"], _DROPPED[name])
    assert corpus.render(_case(name)) == want


@pytest.mark.parametrize("name", sorted(corpus.UNREAD))
def test_a_case_with_no_terminal_record_reports_no_outcome_from_it(name):
    """``main`` derived; the head reads no record: it lists no milestones,
    says why, and cites no causal_absence row."""
    want = dict(ORACLE[name])
    report = want["report"]
    for line in [line for line in report.split("\n") if line.startswith(_CITED)]:
        report = _without_citation(report, line[len(_CITED) :])
    want["report"] = re.sub(
        r"\d+ milestones? reached: [^\n]*\.",
        _NO_MILESTONES,
        report,
    )
    assert want != ORACLE[name], "premise: main rendered an outcome"
    assert corpus.render(_case(name)) == want


def test_the_cause_leg_with_no_problem_leg_keeps_only_the_stamp():
    """Unreachable through the offer (readiness needs both legs): a RESOLVED
    write over two bound cause rows and no problem leg holds the stamped row
    alone, so the report drops the other."""
    case = _case("resolved_cause_leg_only")
    resolution = case.progress.outcome.resolution
    assert len(resolution.cause_row_ids) == 2 and not resolution.problem_row_ids
    stamped = [e.evidence_id for e in cause_assurance.confirmation_stamp_rows(case)]
    assert resolution.confirmed_row_ids == stamped


# ---------------------------------------------------------------------------
# A declined close cites the confirmation it declined, from the record
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["closed_resolution_declined", "closed_resolution_declined_mitigated"]
)
def test_a_declined_close_cites_its_confirming_rows_from_the_record(name):
    case = _case(name)
    resolution = case.progress.outcome.resolution
    legs = [*resolution.cause_row_ids, *resolution.problem_row_ids]
    assert resolution.confirmed_row_ids == legs, "minted at the close"
    cited = _absence_rows(case, resolution.confirmed_row_ids)
    assert cited, "premise: a causal_absence row confirmed"
    assert all(e.summary in _section(case) for e in cited)

    resolution.confirmed_row_ids = []
    assert not any(e.summary in _section(case) for e in cited)


def test_a_later_save_carries_the_declined_close_s_rows():
    """A fresh derivation that reads no problem leg (its row's recorded
    subject removed) would mint none; the carried list stands, and the
    disagreement is kept."""
    case = _case("closed_resolution_declined")
    record = case.progress.outcome
    carried = list(record.resolution.confirmed_row_ids)
    (problem_id,) = record.resolution.problem_row_ids
    row = next(e for e in case.evidence if e.evidence_id == problem_id)
    row.metadata.pop("fix_verification")
    fresh = compute_case_outcome(None, case, at=WritePoint.CLOSED)
    assert fresh.resolution.confirmed_row_ids != carried, "premise: fresh differs"

    folded = compute_case_outcome(record, case, at=WritePoint.WRITE)
    assert folded.resolution.confirmed_row_ids == carried
    assert "resolution.confirmed_row_ids" in folded.disagreements


# ---------------------------------------------------------------------------
# #2500: no polarity fallback
# ---------------------------------------------------------------------------


def test_a_case_resolved_before_2a_cites_the_stamp_and_no_unbound_row():
    """Its rows bind to nothing, so its cause leg is empty: the record holds
    the stamp's row, and the unnamed row the polarity fallback cited is
    left out."""
    case = _case("resolved_pre_2a")
    resolution = case.progress.outcome.resolution
    assert resolution.cause_row_ids == [], "premise: no row binds"
    stamped = cause_assurance.confirmation_stamp_rows(case)
    assert [e.evidence_id for e in stamped] == resolution.confirmed_row_ids
    section = _section(case)
    assert stamped[0].summary in section
    assert corpus._CAUSE_GONE_LINE not in section


def test_2500_the_two_root_shape_cites_c_b_and_not_the_unnamed_row():
    """#2500's shape through the real apply and the RESOLVED transition:
    with ``evidence_basis`` empty, ``main`` cited the unnamed row beside c_b;
    the record holds c_b alone of the two."""
    case = _case("resolved_two_roots_2500")
    assert not case.root_cause_conclusion.evidence_basis, "premise: the fallback"
    confirmed = _absence_rows(case, case.progress.outcome.resolution.confirmed_row_ids)
    assert [e.summary for e in confirmed] == [corpus.C_B_LINE]
    section = _section(case)
    assert corpus.C_B_LINE in section
    assert corpus._CAUSE_GONE_LINE not in section
    assert corpus._CAUSE_GONE_LINE in ORACLE["resolved_two_roots_2500"]["report"]


# ---------------------------------------------------------------------------
# The closure summary reads the record
# ---------------------------------------------------------------------------


def _raise(*_args, **_kwargs):
    raise AssertionError("a derivation was called")


_DERIVATIONS = [
    (cause_assurance, "cause_elimination_rows"),
    (cause_assurance, "confirmation_stamp_rows"),
    (cause_assurance, "mitigation_observation"),
    (terminal_transitions, "shown_milestones"),
    (terminal_transitions, "mitigation_closure_line"),
    (outcome_module, "compute_case_outcome"),
]


def _forbid_derivations(monkeypatch) -> None:
    """Every derivation the two sections read before #3140 raises: called
    once the case is built, since building it runs them."""
    for module, name in _DERIVATIONS:
        monkeypatch.setattr(module, name, _raise)


def test_a_relapsed_mitigations_summary_reads_the_records_milestones_and_line(
    monkeypatch,
):
    """Verified, then seen present again, then closed: the summary lists the
    record's shown milestones (no ``mitigation_verified``) and states its
    closure line, with every derivation raising."""
    case = _case("relapsed_closed")
    record = case.progress.outcome
    assert "mitigation_verified" in case.progress.completed_milestones, "premise"
    assert "mitigation_verified" not in record.milestones_shown
    _forbid_derivations(monkeypatch)

    report = asyncio.run(_svc()._generate_closure_summary(case, {}))

    shown = ", ".join(m.replace("_", " ") for m in record.milestones_shown)
    assert f"milestones reached: {shown}." in report
    status = report.split("## Mitigation Status")[1]
    assert mitigation_sentence(record.closure.statement) in status


# ---------------------------------------------------------------------------
# No terminal record: logged, counted, nothing in its place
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


def _shape_5(name: str):
    """The case with its record as a shape-5 writer stored it: a declined
    close's list empty (the release window before the backfill)."""
    case = _case(name)
    record = case.progress.outcome
    resolution = record.resolution.model_copy(update={"confirmed_row_ids": []})
    case.progress.outcome = record.model_copy(
        update={"shape": 5, "resolution": resolution}
    )
    return case


_UNREAD = {
    **{name: lambda name=name: _case(name) for name in corpus.UNREAD},
    "declined_shape_5": lambda: _shape_5("closed_resolution_declined"),
}


@pytest.mark.parametrize("name", sorted(_UNREAD))
def test_no_terminal_record_is_logged_counted_and_qualifies_nothing(
    monkeypatch, caplog, name
):
    case = _UNREAD[name]()
    counter = _Counted()
    monkeypatch.setattr(lifecycle_metrics, "case_outcome_write_failures_total", counter)
    logger = "faultmaven.modules.report.domain.services.report_generation_service"

    with caplog.at_level(logging.WARNING, logger=logger):
        section = _section(case)

    warned = [
        r for r in caplog.records if r.name == logger and r.levelno == logging.WARNING
    ]
    assert len(warned) == 1 and case.case_id in warned[0].getMessage()
    assert counter.at == [WritePoint.READ]
    assert _CITED not in section


def test_a_shape_5_resolved_record_still_reads(monkeypatch):
    """The older-shape rule is the declined close's: shape 6 changed only
    its list."""
    case = _shape_5("resolved")
    case.progress.outcome.resolution.confirmed_row_ids = list(
        _case("resolved").progress.outcome.resolution.confirmed_row_ids
    )
    counter = _Counted()
    monkeypatch.setattr(lifecycle_metrics, "case_outcome_write_failures_total", counter)
    assert _CITED in _section(case)
    assert counter.at == []


def test_a_metrics_error_never_fails_the_report(monkeypatch):
    class _Broken:
        def labels(self, **_kw):
            raise RuntimeError("the registry")

    monkeypatch.setattr(
        lifecycle_metrics, "case_outcome_write_failures_total", _Broken()
    )
    assert _NO_MILESTONES in corpus.render(_case("unread_declined_no_record"))["report"]


def test_with_no_record_the_solutions_are_listed_as_proposed():
    """A close whose record is unreadable lists its solutions under
    "Solutions Proposed", saying why, where ``main`` listed them under the
    mitigation; a declined close lists them under its fix, as before."""
    case = _case("closed_mitigation_sufficient")
    case.solutions = list(_case("closed_resolution_declined").solutions)
    case.progress.outcome = None
    report = corpus.render(case)["report"]
    proposed = report.split("## Solutions Proposed\n")[1].split("\n## ")[0]
    assert proposed.startswith(
        "\n_The outcome record was unavailable, so whether any of these was "
        "accepted or applied is not stated here._"
    )
    assert case.solutions[0].title in proposed
    assert "## Mitigation Status" not in report

    declined = corpus.render(_case("unread_declined_no_record"))["report"]
    assert "## Solutions Proposed" not in declined
    assert "## Solution Applied" in declined


# ---------------------------------------------------------------------------
# Partial pin 2: the qualified set and the closure summary's three reads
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
            raise AssertionError(f"read the raw input {name}")
        wrapped = object.__getattribute__(self, "_wrapped")
        if name in wrapped:
            return wrapped[name]
        return getattr(object.__getattribute__(self, "_target"), name)


#: The derivations' inputs the two sections no longer read: the stamp's
#: links and the mitigation the closure line was derived from.
_INPUTS = {"causal_nodes", "causal_edges", "mitigation"}


def _poisoned(case):
    """``case`` with the census's ``FIELDS`` (but ``closure_reason``, the
    declared column read) and ``_INPUTS`` raising on the case and its
    progress; ``progress.outcome`` and the identity fields read through."""
    fields = (set(FIELDS) - {"closure_reason"}) | _INPUTS
    return _Poisoned(case, fields, progress=_Poisoned(case.progress, fields))


def _both_sections(case) -> str:
    svc = _svc()
    if case.state == CaseState.RESOLVED:
        record = svc._terminal_record(case)
        return "\n".join(svc._fix_and_confirming_evidence(case, record, ended="r"))
    return asyncio.run(svc._generate_closure_summary(case, {}))


@pytest.mark.parametrize("name", sorted(corpus.CASES))
def test_the_sections_render_from_the_record_alone(monkeypatch, name):
    case = _case(name)
    want = _both_sections(case)
    _forbid_derivations(monkeypatch)
    assert _both_sections(_poisoned(case)) == want


def test_the_poisoned_case_raises_on_a_raw_read():
    """A positive control."""
    case = _poisoned(_case("relapsed_closed"))
    for read in (
        lambda: case.progress.completed_milestones,
        lambda: case.progress.mitigation,
        lambda: case.causal_nodes,
        lambda: case.progress.cause_identification_held_open,
    ):
        with pytest.raises(AssertionError, match="raw input"):
            read()
    assert case.progress.outcome is not None and case.closure_reason


# ---------------------------------------------------------------------------
# Shape 6: a stored declined close takes its own legs, minting nothing
# ---------------------------------------------------------------------------


def test_a_shape_5_declined_close_is_rewritten_with_its_own_legs():
    """The rows come from the record alone (the step reads the case only for
    the closure statement), and the backfill's fold and a non-minting save
    both keep what it set, so the backfill never skips a record a save
    re-shaped empty."""
    case = _shape_5("closed_resolution_declined")
    old = case.progress.outcome
    legs = [*old.resolution.cause_row_ids, *old.resolution.problem_row_ids]
    assert legs and old.resolution.confirmed_row_ids == [], "premise"
    assert needs_record(case)

    stepped = outcome_module._shape_6(old, case, None, None)
    assert stepped.resolution.confirmed_row_ids == legs
    for at in (WritePoint.BACKFILL, WritePoint.WRITE):
        folded = compute_case_outcome(old, case, at=at)
        assert folded.shape == CURRENT_OUTCOME_SHAPE == 6
        assert folded.resolution.confirmed_row_ids == legs
        assert not folded.disagreements
    case.progress.outcome = folded
    assert not needs_record(case)


def test_a_shape_5_declined_close_keeps_its_milestones_and_line(monkeypatch):
    """Only the qualified set waits for the backfill: the summary lists the
    record's milestones (a declined close renders no Mitigation Status), and
    counts the unreadable confirmation once."""
    case = _shape_5("closed_resolution_declined_mitigated")
    record = case.progress.outcome
    counter = _Counted()
    monkeypatch.setattr(lifecycle_metrics, "case_outcome_write_failures_total", counter)
    report = corpus.render(case)["report"]
    shown = ", ".join(m.replace("_", " ") for m in record.milestones_shown)
    assert record.milestones_shown, "premise"
    assert f"milestones reached: {shown}." in report
    assert counter.at == [WritePoint.READ]
    assert _CITED not in report


def test_a_declined_close_rendered_as_a_resolution_summary_takes_the_gate(
    monkeypatch,
):
    """Either summary type can be requested for a closed case: the gate reads
    the closure reason off the case, not the caller."""
    case = _shape_5("closed_resolution_declined")
    counter = _Counted()
    monkeypatch.setattr(lifecycle_metrics, "case_outcome_write_failures_total", counter)
    report = asyncio.run(_svc()._generate_resolution_summary(case, {}))
    assert counter.at == [WritePoint.READ]
    assert _CITED not in report


def test_shape_6_re_derives_a_stale_closure_statement():
    """A terminal record carries its closure as first written: the step
    replaces a stale statement with the line the case states now, the same
    on every run, and never moves the reason."""
    case = _shape_5("closed_mitigation_sufficient")
    old = case.progress.outcome
    current = old.closure.statement
    assert current, "premise: the case states a line"
    stale = old.model_copy(
        update={"closure": old.closure.model_copy(update={"statement": "stale"})}
    )
    first = outcome_module._shape_6(stale, case, None, None)
    again = outcome_module._shape_6(stale, case, None, None)
    assert first.closure.statement == again.closure.statement == current
    assert first.closure.reason == old.closure.reason
    assert first.resolution == old.resolution
    case.progress.outcome = compute_case_outcome(stale, case, at=WritePoint.BACKFILL)
    assert mitigation_sentence(current) in corpus.render(case)["report"]


def test_a_false_alarm_close_states_no_line_after_the_re_shape():
    """The step stores what a terminal write stores; the report's guard
    still leaves a false alarm's line out."""
    case = _shape_5("closed_false_alarm")
    case.progress.outcome = compute_case_outcome(
        case.progress.outcome, case, at=WritePoint.BACKFILL
    )
    assert "## Mitigation Status" not in corpus.render(case)["report"]
    assert case.progress.outcome.closure.reason == ClosureReason.CLOSED_FALSE_ALARM


@pytest.mark.parametrize(
    "change",
    [
        {"problem_row_ids": []},
        {"confirmed_row_ids": ["ev_kept"]},
    ],
    ids=["no-problem-leg", "already-held"],
)
def test_shape_6_leaves_a_declined_close_without_a_problem_leg_or_with_a_list(
    change,
):
    case = _shape_5("closed_resolution_declined")
    old = case.progress.outcome
    old = old.model_copy(
        update={"resolution": old.resolution.model_copy(update=change)}
    )
    assert outcome_module._shape_6(old, case, None, None).resolution == old.resolution


def test_shape_6_leaves_every_other_records_rows():
    """Not a declined close: its rows stay."""
    case = _case("closed_mitigation_sufficient")
    old = case.progress.outcome
    assert outcome_module._shape_6(old, case, None, None).resolution == old.resolution


def test_shape_6_leaves_an_open_folded_record():
    """A declined close no terminal write folded: the backfill's repair
    mints it instead."""
    case = _case("unread_declined_raised_fold")
    old = case.progress.outcome
    assert outcome_module._shape_6(old, case, None, None) is old
