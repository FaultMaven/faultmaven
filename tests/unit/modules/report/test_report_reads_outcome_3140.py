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
oracle. S4b-2: the fix sections and Mitigation Status list the record's
attempts and the accepted mitigations, once per fix (#2410), the pending
actions' Solutions, and the Solutions no action matches, once per content;
the oracle is ``main``'s at ``78b0e8669``, with S4b-1 merged, and S4b-2's
differences are stated case by case. No live LLM.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import logging
import re
import sys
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
    SolutionOutcome,
    WritePoint,
    solution_outcome,
)
from faultmaven.modules.case.domain.services.case_ui_adapter import (
    transform_case_for_ui,
)
from faultmaven.modules.report.domain.services import report_generation_service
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


_NO_ACTION = (
    "_No accepted action was recorded for this case, so whether any of these "
    "was applied is not stated here._"
)
_NO_RECORD = (
    "_The outcome record was unavailable, so whether any of these was "
    "accepted or applied is not stated here._"
)
_ENTRY = re.compile(r"(?m)^\*\*\d+\.")


def _section_span(report: str, heading: str) -> tuple[int, int]:
    start = report.index(heading)
    return start, report.index("\n## ", start) + 1


def _renumbered(entries) -> str:
    return "".join(f"**{i}.{entry}" for i, entry in enumerate(entries, 1))


def _entries(report: str, heading: str) -> tuple[str, list[str]]:
    """The section ``heading``'s text before its first numbered entry, and
    each entry with its number removed."""
    head, *entries = _ENTRY.split(report[slice(*_section_span(report, heading))])
    return head, entries


def _replaced(report: str, heading: str, text: str) -> str:
    start, end = _section_span(report, heading)
    return report[:start] + text + report[end:]


def _as_proposed(note: str):
    """D1b, G2: the solutions under "Solutions Proposed", the note saying why."""
    return lambda report, case: report.replace(
        "## Solution Applied\n\n", f"## Solutions Proposed\n\n{note}\n\n", 1
    )


def _listed_once(report: str, case) -> str:
    """#2410: one entry per executed action, not per row restating it."""
    head, entries = _entries(report, "## Solution Applied")
    once = list(dict.fromkeys(entries))
    assert len(once) < len(entries), "premise: main listed it twice"
    return _replaced(report, "## Solution Applied", head + _renumbered(once))


def _by_description(case) -> str:
    """D1: the case's accepted actions, none matching a Solution, each listed
    under its description, in acceptance order."""
    accepted = [a for a in case.proposed_actions if a.state == "accepted"]
    accepted.sort(key=lambda a: a.accepted_in_turn)
    return _renumbered(f"**\n\n{a.description}\n\n" for a in accepted)


def _applied_beside_the_proposal(report: str, case) -> str:
    """D1: the accepted mitigation is listed under its description; the
    Solution no action matches stays the proposal (ruling R2), now beside
    an executed stop-gap."""
    at = report.index("## Proposed Solution")
    applied = "## Solution Applied\n\n" + _by_description(case)
    return (report[:at] + applied + report[at:]).replace(
        "_No fix was recorded as executed; this was the standing proposal when "
        f"the case {case.state.value}._",
        "_The permanent fix below was proposed but not recorded as executed._",
    )


def _status_by_description(report: str, case) -> str:
    """D3: the accepted mitigation follows the closure line."""
    head, entries = _entries(report, "## Mitigation Status")
    assert not entries, "premise: main listed no solution"
    return _replaced(report, "## Mitigation Status", head + _by_description(case))


def _two_fixes_by_description(report: str, case) -> str:
    """D1: the record's two attempts, neither matching a Solution, where
    ``main`` listed no fix."""
    at = report.index("## Confirming Evidence")
    applied = "## Solution Applied\n\n" + _by_description(case)
    return report[:at] + applied + report[at:]


def _status_rows(applied: list[int], proposed: list[int]):
    """D3, as the S4b-2 evidence table states it: ``main``'s Mitigation
    Status rows, by position, as the applied entries, then the proposed
    under their label; every other row drops."""

    def rewrite(report: str, case) -> str:
        head, rows = _entries(report, "## Mitigation Status")
        text = head + _renumbered(rows[i - 1] for i in applied)
        text += "**Proposed, not recorded as executed:**\n\n"
        text += _renumbered(rows[i - 1] for i in proposed)
        return _replaced(report, "## Mitigation Status", text)

    return rewrite


def _grade_unrecorded(report: str, case) -> str:
    """#3216 S6b (ruled): with no terminal record, the Root Cause section
    states its grade was not recorded, where ``main`` graded the graph."""
    cause = f"## Root Cause\n\n{case.root_cause_conclusion.root_cause}\n\n"
    note = "_Assurance: not recorded for this case._\n\n"
    return report.replace(cause, cause + note, 1)


#: How each case's report differs from ``main``'s (#3140 S4b-2). Absent: the
#: same. ``closed_mitigated_fixes`` drops row 1 (superseded) and row 4 (a
#: pending restatement of the applied mitigation, G1).
_STATED = {
    **dict.fromkeys(
        (
            "closed_resolution_declined",
            "resolved",
            "resolved_cause_leg_only",
            "resolved_pre_2a",
        ),
        _as_proposed(_NO_ACTION),
    ),
    **dict.fromkeys(corpus.UNREAD, _as_proposed(_NO_RECORD)),
    "unread_resolved_no_record": lambda report, case: _grade_unrecorded(
        _as_proposed(_NO_RECORD)(report, case), case
    ),
    "resolved_applied": _listed_once,
    "resolved_mitigated": _applied_beside_the_proposal,
    "closed_resolution_declined_mitigated": _applied_beside_the_proposal,
    **dict.fromkeys(
        ("closed_mitigation_sufficient", "closed_rca_infeasible", "relapsed_closed"),
        _status_by_description,
    ),
    "resolved_two_roots_2500": _two_fixes_by_description,
    "closed_mitigated_fixes": _status_rows(applied=[2], proposed=[3]),
}


def test_the_oracle_holds_every_case():
    assert set(ORACLE) == set(corpus.ALL)
    assert {e["state"] for e in ORACLE.values()} == {"resolved", "closed"}
    reasons = {e["closure_reason"] for e in ORACLE.values()} - {None}
    assert reasons == {r.value for r in ClosureReason}
    assert set(_STATED) <= set(corpus.ALL)


#: #3140 S4c-1: the two labels ruled on #3140, on every case that shows one.
_RELABELLED = {
    "Closed — cause identified and fix documented, implementation deferred": (
        "Closed — cause identified and a fix documented; not resolved"
    ),
    "Closed — insufficient evidence to establish the problem or its cause": (
        "Closed — not resolved"
    ),
}


#: #3299: each case whose verified problem's terminal record states its last
#: observation, by what that turn shows. Absent: no line. A relief pasted with
#: the verifying row (turn 1) shows both; a verifying row alone, present.
_OBSERVED = {
    **dict.fromkeys(
        (
            "closed_mitigated_fixes",
            "closed_mitigation_sufficient",
            "closed_rca_infeasible",
            "resolved_two_roots_2500",
        ),
        "gone",
    ),
    **dict.fromkeys(
        (
            "relapsed_closed",
            "closed_solution_deferred",
            "resolved_cause_leg_only",
            "resolved_pre_2a",
        ),
        "present",
    ),
    **dict.fromkeys(
        (
            "closed_resolution_declined",
            "closed_resolution_declined_mitigated",
            "resolved",
            "resolved_applied",
            "resolved_mitigated",
            "resolved_stop_gap",
        ),
        "both",
    ),
    "closed_restatement_held": "none",
}


def _observed(report: str, name: str, case) -> str:
    """#3299: the H1 names the summary and the case follows it; then the
    problem's last observation directly under the statement in force, before
    any "Originally reported as" line."""
    head, rest = report.split("\n", 1)
    kind, title = head.removeprefix("# ").split(": ", 1)
    report = f"# {kind}\n\n**Case:** {title}\n{rest}"
    if name not in _OBSERVED:
        return report
    p = case.progress.outcome.problem
    turn, gone, present = (
        p.last_observed_turn,
        p.last_observed_gone_row_id,
        p.last_observed_present_row_id,
    )
    line = {
        "none": "The record binds no observation to this problem.",
        "gone": f"Last observed at turn {turn}: no longer present (`{gone}`).",
        "present": f"Last observed at turn {turn}: present (`{present}`).",
        "both": f"Last observed at turn {turn}: that turn's data shows the problem "
        f"both present (`{present}`) and no longer present (`{gone}`).",
    }[_OBSERVED[name]]
    statement = (
        f"## Problem Statement\n\n{case.description or 'No description provided.'}\n\n"
    )
    at = report.index(statement) + len(statement)
    return f"{report[:at]}{line}\n\n{report[at:]}"


def _relabelled(report: str) -> str:
    for old, new in _RELABELLED.items():
        report = report.replace(
            f"## Closure Reason\n\n{old}\n", f"## Closure Reason\n\n{new}\n"
        )
    return report


@pytest.mark.parametrize("name", sorted(corpus.ALL))
def test_each_case_reports_what_main_did_but_for_the_stated_differences(name):
    case = _case(name)
    want = dict(ORACLE[name])
    if name in _STATED:
        want["report"] = _STATED[name](want["report"], case)
        assert want != ORACLE[name], "premise: a stated difference"
    want["report"] = _observed(_relabelled(want["report"]), name, case)
    assert corpus.render(case) == want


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
    # #3299: a shape-5 record's problem last observation is unread too.
    reads = 2 if name == "declined_shape_5" else 1
    assert len(warned) == reads
    assert all(case.case_id in r.getMessage() for r in warned)
    assert counter.at == [WritePoint.READ] * reads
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
    assert counter.at == [WritePoint.READ], "the problem last observation's (#3299)"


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

    # G2 (#3140 S4b-2): a declined close's fix section says the same.
    declined = corpus.render(_case("unread_declined_no_record"))["report"]
    assert declined.count("## Solutions Proposed\n\n" + _NO_RECORD) == 1
    assert "## Solution Applied" not in declined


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
        sections = svc._fix_and_confirming_evidence(
            case, record, ended="r", declined=False
        )
        return "\n".join(sections)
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
# Pin 4 for #3216 S6b: the grade rows read the record alone
# ---------------------------------------------------------------------------

_GRADERS = (
    cause_assurance.grade_cause_assurance,
    cause_assurance.conclusion_overclaims,
)


def _forbid_grading(monkeypatch) -> None:
    """Each grader raises wherever a loaded module binds it: called once the
    case is built, since building it runs them."""
    for grader in _GRADERS:
        for module in list(sys.modules.values()):
            if getattr(module, "__dict__", {}).get(grader.__name__) is grader:
                monkeypatch.setattr(module, grader.__name__, _raise)


def _graded(case) -> tuple:
    """The report (its Root Cause section and causal map) and the ``/ui``
    resolved response."""
    return corpus.render(case), transform_case_for_ui(case).model_dump(mode="json")


@pytest.mark.parametrize("name", sorted(corpus.ALL))
def test_the_grade_rows_render_from_the_record_alone(monkeypatch, name):
    want = _graded(_case(name))
    _forbid_grading(monkeypatch)
    assert _graded(_case(name)) == want


def test_the_graders_raise_wherever_imported(monkeypatch):
    """A positive control: in the module that defines them and in one that
    imports them by name (the record's fold), and the corpus renders a map."""
    case = _case("resolved_two_roots_2500")
    assert "## Causal Map" in corpus.render(case)["report"]
    _forbid_grading(monkeypatch)
    for call in (
        lambda: cause_assurance.grade_cause_assurance(case),
        lambda: cause_assurance.conclusion_overclaims(None, None),
        lambda: compute_case_outcome(None, case, at=WritePoint.WRITE),
    ):
        with pytest.raises(AssertionError, match="a derivation was called"):
            call()


# ---------------------------------------------------------------------------
# Pin 2 for S4b-2: the fix sections read the record and the declared sources
# ---------------------------------------------------------------------------


class _Only:
    """``target`` answering only ``names`` (each a name, or a name and the
    names its value answers); every other read raises."""

    def __init__(self, target, names: dict) -> None:
        object.__setattr__(self, "_target", target)
        object.__setattr__(self, "_names", names)

    def __getattribute__(self, name: str):
        names = object.__getattribute__(self, "_names")
        if name not in names:
            raise AssertionError(f"read {name}")
        value = getattr(object.__getattribute__(self, "_target"), name)
        return value if names[name] is None else _Only(value, names[name])


#: The record, the identity the unread log names, and the two declared
#: sources: the actions (the accepted mitigations, the pending proposals) and
#: the Solutions their text is taken from.
_READS = {
    "progress": {"outcome": None},
    "case_id": None,
    "proposed_actions": None,
    "solutions": None,
}


def _fix_sections(case, reason) -> str:
    """The fix section (a resolution, or a declined close) and Mitigation
    Status (a close), as the summaries render them; ``reason``: the stored
    closure reason, a declared column read."""
    svc = _svc()
    record = svc._terminal_record(case)
    parts = []
    if reason in (None, ClosureReason.RESOLUTION_DECLINED):
        parts += svc._fix_section(case, record, "r")
    if reason is not None:
        parts += svc._mitigation_status(case, record, reason)
    return "\n".join(parts)


@pytest.mark.parametrize("name", sorted(corpus.ALL))
def test_the_fix_sections_read_only_the_record_and_the_declared_sources(name):
    case = _case(name)
    want = _fix_sections(case, case.closure_reason)
    assert _fix_sections(_Only(case, _READS), case.closure_reason) == want


def test_the_fix_sections_are_rendered_on_the_corpus():
    """A positive control: the comparison above is over rendered sections."""
    rendered = [_fix_sections(_case(n), _case(n).closure_reason) for n in corpus.ALL]
    for heading in (
        "## Solution Applied",
        "## Proposed Solution",
        "## Solutions Proposed",
        "## Mitigation Status",
        "**Proposed, not recorded as executed:**",
    ):
        assert any(heading in text for text in rendered), heading
    only = _Only(_case("resolved_applied"), _READS)
    for read in (lambda: only.evidence, lambda: only.progress.mitigation):
        with pytest.raises(AssertionError, match="read "):
            read()


def _outcome(case, solution) -> SolutionOutcome:
    return solution_outcome(solution, case.proposed_actions, case.progress.outcome)


def test_an_attempt_the_record_does_not_hold_is_not_listed():
    """Discriminating (critique point 7, review item 6): the action reads
    accepted, but the record holds no attempt of it, so the report does not
    list it as applied, and the pending proposal is no longer a restatement
    of an executed fix (review item 3: ``permanent`` is the applied
    entries'). The harvest reads the same (#3140 S4c-2b): unconfirmed."""
    case = _case("resolved_applied")
    (accepted,) = [a for a in case.proposed_actions if a.state == "accepted"]
    (pending,) = [a for a in case.proposed_actions if a.state == "pending"]
    assert accepted.action_id in {a.action_id for a in case.progress.outcome.attempts}
    assert _outcome(case, case.solutions[0]) == SolutionOutcome.APPLIED, "premise"
    assert corpus.FIX in _fix_sections(case, None)
    assert pending.description not in _fix_sections(case, None), "premise"

    case.progress.outcome.attempts = []

    sections = _fix_sections(case, None)
    assert corpus.FIX not in sections
    assert "## Proposed Solution" in sections and pending.description in sections
    assert _outcome(case, case.solutions[0]) == SolutionOutcome.PROPOSED


def test_an_accepted_mitigation_no_solution_states_is_listed():
    """Discriminating (review item 6), the other way: no row classifies
    APPLIED by content, but the declared source holds an accepted mitigation,
    so it is listed under its description."""
    case = _case("resolved_mitigated")
    (mitigation,) = case.proposed_actions
    assert SolutionOutcome.APPLIED not in {
        _outcome(case, s) for s in case.solutions
    }, "premise: the content classification lists nothing"
    applied = _fix_sections(case, None).split("## Solution Applied\n")[1]
    assert applied.startswith(f"\n**1.**\n\n{mitigation.description}\n")


def test_the_report_names_no_content_classification():
    names = set()
    for node in ast.walk(ast.parse(inspect.getsource(report_generation_service))):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(alias.name for alias in node.names)
    assert {
        "solution_outcome",
        "SolutionOutcome",
        "grade_cause_assurance",
        "conclusion_overclaims",
    }.isdisjoint(names)
    assert "executed_actions" in names, "a positive control"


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
        assert folded.shape == CURRENT_OUTCOME_SHAPE == 11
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
    assert counter.at == [WritePoint.READ] * 2, "and the last observation's (#3299)"
    assert _CITED not in report


def test_a_declined_close_rendered_as_a_resolution_summary_takes_the_gate(
    monkeypatch,
):
    """Either summary type can be requested for a closed case: the gate reads
    the closure reason off the record, not the caller."""
    case = _shape_5("closed_resolution_declined")
    counter = _Counted()
    monkeypatch.setattr(lifecycle_metrics, "case_outcome_write_failures_total", counter)
    report = asyncio.run(_svc()._generate_resolution_summary(case, {}))
    assert counter.at == [WritePoint.READ] * 2, "and the last observation's (#3299)"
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
