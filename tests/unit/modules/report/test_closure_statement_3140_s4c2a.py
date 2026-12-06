"""The record's reader-neutral closure statement (#3140 stage S4c-2a, #2615).

The chat's closing line was assembled from the record's reason, leg and
attempts, the stored ``closure.statement`` and a raw read of the case's
actions (``reported_change_turns(case)``); the report printed the stored
statement, whose prose went stale when the copy changed ("you reported the
mitigation stable" to every reader). Now the record carries the reported
turns (``CaseOutcome.reported_change_turns``, shape 7, derived on every
fold), every reader composes the mitigation line from ``record.mitigation``
(``mitigation_line``), and one composer states the closing line from the
record alone (``closure_statement``), which ``GET /cases/{id}`` publishes at
``outcome.closure.statement``: null on a record below shape 7, which the
backfill rewrites. The copy is the ruling's C1-C3. Built on the report
corpus (``report_outcome_cases_3140``). No live LLM.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from faultmaven.core.investigation import outcome as outcome_module
from faultmaven.core.investigation import terminal_transitions
from faultmaven.core.investigation.cause_assurance import subject_index
from faultmaven.core.investigation.milestone_engine.terminal_replies import (
    _terminal_confirmation_response,
)
from faultmaven.core.investigation.narration.offers import (
    MITIGATION_DECLARED,
    mitigation_line,
    mitigation_sentence,
)
from faultmaven.core.investigation.narration.replies import closure_statement
from faultmaven.core.investigation.narration.statement import (
    Change,
    OutcomeChange,
    _mitigation_clause,
    _rca_close,
)
from faultmaven.core.investigation.outcome import compute_case_outcome
from faultmaven.models.api_models import CaseDetail, CaseOutcomeView
from faultmaven.modules.case.contracts import (
    CaseOutcome,
    ClosureReason,
    MitigationOutcome,
    WritePoint,
)
from tests.unit.modules.report.test_closure_labels_3140_s4c1 import (
    _CLOSED,
    _case,
    _identified,
    _Poisoned,
    _report,
    _section,
)

pytestmark = pytest.mark.unit

_DECLINED = ClosureReason.RESOLUTION_DECLINED
_SUFFICIENT = ClosureReason.MITIGATION_SUFFICIENT
_DECLARED = MitigationOutcome(
    attempt_turn=6, disposition="declared_stable", disposition_turn=7
)


def _api(case) -> dict:
    return CaseDetail.from_case(case).model_dump(mode="json")["outcome"]


def _statement(case):
    closure = _api(case)["closure"]
    return None if closure is None else closure["statement"]


def _set(case, **update):
    """``case`` with its stored record's fields replaced: the closure's
    ``reason`` and ``statement``, and the record's own ``shape``,
    ``mitigation``, ``reported_change_turns`` and ``attempts``."""
    record = case.progress.outcome
    closure = {k: update.pop(k) for k in ("reason", "statement") if k in update}
    if closure:
        update["closure"] = record.closure.model_copy(update=closure)
    case.progress.outcome = record.model_copy(update=update)
    return case


def _bare_closed(reason: ClosureReason):
    """A closed case whose record holds ``reason``, no identification leg, no
    attempt, no mitigation and no reported change."""
    case = _set(
        _case("closed_insufficient_evidence"),
        reason=reason,
        mitigation=None,
        attempts=[],
        reported_change_turns=[],
    )
    record = case.progress.outcome
    case.progress.outcome = record.model_copy(
        update={"cause": record.cause.model_copy(update={"identification_leg": None})}
    )
    return case


# ---------------------------------------------------------------------------
# The shape guard
# ---------------------------------------------------------------------------


def test_the_statement_is_null_below_shape_7_and_set_at_it():
    """A shape-6 record holds no reported turns (they read []), so its line
    could say "It was not carried out in the case." of a reported change:
    null until the backfill rewrites it."""
    case = _set(_case("closed_solution_deferred"), shape=6)
    assert _api(case)["closure"]["reason"] == "solution_deferred", "premise"
    assert _statement(case) is None
    case = _set(case, shape=7)
    assert _statement(case) == (
        "Case closed — cause identified and a fix is on record. It was not "
        "carried out in the case."
    )


# ---------------------------------------------------------------------------
# Pin 6: every closure reason's statement, in the ruled copy (C1, C3)
# ---------------------------------------------------------------------------


_BARE = {
    ClosureReason.INQUIRY_ONLY: "Case closed without investigation.",
    ClosureReason.CLOSED_FALSE_ALARM: (
        "Case closed as a false alarm — the reported problem was not present. "
        "The evidence is recorded in the case."
    ),
    ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE: (
        "Case closed — insufficient evidence to ground a cause. Residual "
        "candidates and the missing data are recorded in the case."
    ),
    ClosureReason.CLOSED_RESTATEMENT_HELD: (
        "Case closed — a cause was supported by the evidence but never stated "
        "distinctly from the problem. The candidates and what the cause still "
        "needs are recorded in the case."
    ),
    ClosureReason.RESOLUTION_DECLINED: (
        "Case closed — the fix was confirmed to work; the case was not marked "
        "resolved."
    ),
    ClosureReason.SOLUTION_DEFERRED: (
        "Case closed — cause identified and a fix is on record. It was not "
        "carried out in the case."
    ),
    ClosureReason.CLOSED_RCA_INFEASIBLE: (
        "Case closed — the root cause is not reachable for this problem."
    ),
    ClosureReason.MITIGATION_SUFFICIENT: (
        "Case closed — a mitigation was applied; root-cause analysis was " "deferred."
    ),
}


def test_the_table_names_every_reason():
    assert set(_BARE) == set(ClosureReason)


@pytest.mark.parametrize("reason", list(ClosureReason), ids=lambda r: r.value)
def test_each_reasons_statement_is_the_ruled_copy(reason):
    case = _bare_closed(reason)
    assert _statement(case) == _BARE[reason]
    assert "you " not in _BARE[reason].lower()
    assert "closure summary" not in _BARE[reason]


# ---------------------------------------------------------------------------
# One mitigation line, from the record
# ---------------------------------------------------------------------------


def _observation(**fields) -> SimpleNamespace:
    """A ``MitigationObservation`` as ``mitigation_observation`` returns it."""
    base = dict(
        attempt_turn=6,
        relief_turn=None,
        present_turn=None,
        holding=True,
        relief_row_id=None,
        span=None,
        fix_before_relief=False,
        disposition=None,
        disposition_turn=None,
    )
    return SimpleNamespace(**{**base, **fields})


_SPAN = "the problem was observed relieved after the mitigation (turn 7), and the "
_BRANCHES = {
    "declared": (
        _observation(disposition="declared_stable", disposition_turn=7),
        "the user reported the mitigation stable (turn 7)",
    ),
    "relieved": (
        _observation(relief_turn=7),
        "the problem was observed relieved after the mitigation (turn 7)",
    ),
    "later_fix": (
        _observation(relief_turn=7, fix_before_relief=True),
        "the problem was observed relieved after the mitigation and a later "
        "fix (turn 7)",
    ),
    "span_89.5s": (
        _observation(relief_turn=7, span=timedelta(seconds=89.5)),
        f"{_SPAN}data it cites covers about 1 minute",
    ),
    "span_7170s": (
        _observation(relief_turn=7, span=timedelta(seconds=7170)),
        f"{_SPAN}data it cites covers about 2 hours",
    ),
    "span_172800s": (
        _observation(relief_turn=7, span=timedelta(seconds=172800)),
        f"{_SPAN}data it cites covers about 2 days",
    ),
    "still_present": (
        _observation(present_turn=8),
        "the problem was still present after the mitigation (turn 8)",
    ),
    "relief_and_persistence_in_one_turn": (
        _observation(relief_turn=8, present_turn=8, holding=False),
        "the problem was still present after the mitigation (turn 8)",
    ),
    "seen_again": (
        _observation(relief_turn=7, present_turn=9, holding=False),
        "the problem was observed relieved after the mitigation (turn 7); the "
        "problem was seen again at turn 9",
    ),
    "seen_again_before_relief": (
        _observation(relief_turn=9, present_turn=7, holding=True),
        "the problem was observed relieved after the mitigation (turn 9); the "
        "problem was seen again at turn 7, before that relief",
    ),
    "proceeded": (
        _observation(disposition="proceed_unmitigated", disposition_turn=8),
        "the investigation went on before the mitigation was verified (turn 8)",
    ),
    "no_recheck": (
        _observation(),
        "a mitigation was applied (turn 6); no re-check bound to the problem "
        "is on record after it",
    ),
    "undated": (
        _observation(attempt_turn=None),
        "a mitigation was applied; its attempt is undated, so no re-check can "
        "be tied to it",
    ),
}


@pytest.mark.parametrize("branch", sorted(_BRANCHES))
def test_the_line_from_the_record_is_the_line_from_the_case(monkeypatch, branch):
    """The record's ``mitigation`` (as the fold writes it) composes the line
    ``mitigation_closure_line`` states from the case, on every clause and at
    the span's rounding boundaries."""
    seen, line = _BRANCHES[branch]
    monkeypatch.setattr(outcome_module, "mitigation_observation", lambda *a: seen)
    monkeypatch.setattr(terminal_transitions, "mitigation_observation", lambda c: seen)
    case = _case("closed_mitigation_sufficient")
    record = outcome_module._mitigation(case, subject_index(case))
    assert mitigation_line(record) == line
    assert terminal_transitions.mitigation_closure_line(case) == line


def test_no_mitigation_states_no_line():
    assert mitigation_line(None) is None


def test_the_case_record_clause_and_the_rca_close_read_the_ruled_copy():
    """C2: the per-turn **Case record:** declaration and the rca-infeasible
    close's replay match read the reader-neutral phrase."""
    clause = _mitigation_clause(
        Change(OutcomeChange.MITIGATION_DECLARED, mitigation=_DECLARED)
    )
    assert clause == "the user reported the mitigation stable (turn 7)"
    assert MITIGATION_DECLARED == "the user reported the mitigation stable"
    said = _rca_close({"closure_line": mitigation_line(_DECLARED)}, ())
    assert (OutcomeChange.MITIGATION_DECLARED, None) in said


# ---------------------------------------------------------------------------
# The record's reported turns
# ---------------------------------------------------------------------------


def _reported_case():
    from tests.unit.core.investigation.test_user_reported_changes_3039 import (
        _reported_case,
    )

    return _reported_case()


def test_a_non_minting_fold_refreshes_the_reported_turns():
    case = _reported_case()
    (action,) = [a for a in case.proposed_actions if a.reported_done_in_turn]
    action.reported_done_in_turn = None
    prior = compute_case_outcome(None, case, at=WritePoint.CYCLE)
    assert prior.reported_change_turns == [], "premise"
    action.reported_done_in_turn = 5
    folded = compute_case_outcome(prior, case, at=WritePoint.WRITE)
    assert folded.reported_change_turns == [5]
    action.reported_done_in_turn = None
    assert (
        compute_case_outcome(folded, case, at=WritePoint.WRITE).reported_change_turns
        == []
    )


def _shape_6(record: CaseOutcome) -> CaseOutcome:
    """``record`` as a shape-6 writer stored it: no ``reported_change_turns``."""
    raw = record.model_dump(mode="json")
    raw["shape"] = 6
    raw.pop("reported_change_turns")
    return CaseOutcome.model_validate(raw)


def test_the_shape_7_step_is_the_identity_and_the_fold_fills_the_turns():
    case = _reported_case()
    old = _shape_6(compute_case_outcome(None, case, at=WritePoint.CYCLE))
    assert old.reported_change_turns == [], "premise: loads with the default"
    assert outcome_module._shape_7(old, case, None, []) is old
    folded = compute_case_outcome(old, case, at=WritePoint.BACKFILL)
    assert (folded.shape, folded.reported_change_turns) == (8, [5])


# ---------------------------------------------------------------------------
# The API: outcome.closure.statement, from the record alone (pin 2)
# ---------------------------------------------------------------------------


_REPORTED_2419 = (
    "Case closed — a root cause was identified; no fix of it was confirmed. "
    "The user reported carrying out a proposed action (turn 5); it was not "
    "registered as a fix of the identified cause. The problem was observed "
    "relieved after the mitigation (turn 7); the problem was seen again at "
    "turn 9."
)


def test_2419_with_a_reported_change_states_the_records_turns():
    """#3039's shape on #2419's: the record's turns, read through a case on
    which every attribute but ``progress.outcome`` raises, so no
    ``proposed_actions`` read."""
    case = _set(_identified(), reported_change_turns=[5])
    assert not any(
        a.reported_done_in_turn for a in case.proposed_actions
    ), "premise: only the record holds the report"
    view = CaseOutcomeView.from_case(_Poisoned(case))
    assert view.closure.statement == _REPORTED_2419
    assert _statement(case) == _REPORTED_2419


def test_a_declared_stable_mitigation_sufficient_close_speaks_to_no_one():
    case = _set(_case("closed_mitigation_sufficient"), mitigation=_DECLARED)
    assert _api(case)["closure"]["reason"] == _SUFFICIENT.value, "premise"
    assert _statement(case) == (
        "Case closed — the user reported the mitigation stable (turn 7); "
        "root-cause analysis was deferred."
    )


def test_a_declined_close_states_the_ruled_line():
    case = _case("closed_resolution_declined")
    assert _api(case)["closure"]["reason"] == _DECLINED.value, "premise"
    assert _statement(case) == _BARE[_DECLINED]


@pytest.mark.parametrize(
    "name, solution_label",
    [("investigating_identified", "Not verified"), ("resolved", "Verified")],
)
def test_no_statement_without_a_closure(name, solution_label):
    assert _api(_case(name)) == {"closure": None, "solution_label": solution_label}


# ---------------------------------------------------------------------------
# One text: the chat line, the API and the report's mitigation sentence
# ---------------------------------------------------------------------------


#: The reasons whose line states the mitigation (``terminal_status_line``).
_LINED = {
    ClosureReason.MITIGATION_SUFFICIENT,
    ClosureReason.CLOSED_RCA_INFEASIBLE,
    ClosureReason.SOLUTION_DEFERRED,
    ClosureReason.CLOSED_RESTATEMENT_HELD,
    ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE,
}


@pytest.mark.parametrize("name", _CLOSED)
def test_the_chat_line_the_api_and_the_report_state_one_text(name):
    case = _case(name)
    record = case.progress.outcome
    statement = _statement(case)
    assert statement is not None
    assert _terminal_confirmation_response(case) == statement
    line = mitigation_line(record.mitigation)
    reason = record.closure.reason
    if line is None or reason not in _LINED:
        return
    if reason == ClosureReason.MITIGATION_SUFFICIENT:
        assert statement == f"Case closed — {line}; root-cause analysis was deferred."
    else:
        assert statement.endswith(f" {mitigation_sentence(line)}")
    status = _section(_report(case), "## Mitigation Status\n")
    assert status.split("\n")[0] == mitigation_sentence(line)


def test_a_stored_you_reported_statement_is_read_by_no_one():
    """A record stored with the old copy in ``closure.statement``: the chat
    line, the API and the report compose from its ``mitigation``."""
    case = _set(
        _case("closed_mitigation_sufficient"),
        mitigation=_DECLARED,
        statement="you reported the mitigation stable (turn 7)",
    )
    chat = _terminal_confirmation_response(case)
    published = _statement(case)
    status = _section(_report(case), "## Mitigation Status\n")
    assert "the user reported the mitigation stable (turn 7)" in chat
    assert published == chat
    assert status.startswith("The user reported the mitigation stable (turn 7).")
    for text in (chat, published, status):
        assert "you reported" not in text.lower()
