"""The outcome record holds the cause's grade and the accepted mitigations
(#3216 S6a, stage S6 of #2615).

Every fold writes ``cause.grade`` (``grade_cause_assurance``),
``cause.overclaims`` (``conclusion_overclaims`` under it) and
``accepted_mitigation_ids`` at shape 11, fresh, never carried. No reader reads
them yet (S6b): the report, its causal map and the ``/ui`` response recompute,
so each renders the same for a record below shape 11, or one an older pod saved
without them, as for the full record (the round condition's S6a half). The
cases are the report corpus (``report_outcome_cases_3140``), built through the
real write paths. No live LLM.
"""

from __future__ import annotations

import pytest

from faultmaven.cli.backfill_case_outcome import needs_record
from faultmaven.core.investigation.causal_map import render_causal_map
from faultmaven.core.investigation.cause_assurance import (
    conclusion_overclaims,
    grade_cause_assurance,
)
from faultmaven.core.investigation.outcome import compute_case_outcome
from faultmaven.modules.case.contracts import (
    CaseOutcome,
    CauseAssuranceGrade,
    ConfidenceLevel,
    InvestigationActionType,
    ProposedAction,
    RootCauseConclusion,
    WritePoint,
)
from faultmaven.modules.case.domain.services.case_ui_adapter import (
    transform_case_for_ui,
)
from tests.unit.core.investigation.prompts.test_fix_verification_record_2811 import (
    _ADDED_BY_SHAPE,
)
from tests.unit.modules.report import report_outcome_cases_3140 as corpus
from tests.unit.modules.report.test_report_reads_outcome_3140 import _case

pytestmark = pytest.mark.unit

_MITIGATION = InvestigationActionType.MITIGATION


def _deciders(case) -> tuple:
    grade = grade_cause_assurance(case)
    return grade, conclusion_overclaims(case.root_cause_conclusion, grade)


def _stripped(record: CaseOutcome, shape: int) -> CaseOutcome:
    """``record`` without shape 11's fields, stamped ``shape``: at 10, as a
    shape-10 pod wrote it; at 11, as a shape-10 pod saved a shape-11 record
    without folding it (it parses the record, keeps its shape and drops the
    keys it does not know when it dumps it)."""
    raw = record.model_dump(mode="json")
    raw["shape"] = shape
    for section, field in _ADDED_BY_SHAPE[11]:
        (raw if section is None else raw[section]).pop(field)
    return CaseOutcome.model_validate(raw)


@pytest.mark.parametrize("name", sorted(corpus.CASES))
def test_the_saved_record_holds_the_deciders_grade_and_overclaim(name):
    case = _case(name)
    record = case.progress.outcome
    assert record.shape == 11
    assert (record.cause.grade, record.cause.overclaims) == _deciders(case)


def test_the_corpus_reaches_every_grade():
    grades = {_case(name).progress.outcome.cause.grade for name in corpus.CASES}
    assert grades == set(CauseAssuranceGrade)


@pytest.mark.parametrize(
    "name, grade",
    [
        ("closed_false_alarm", CauseAssuranceGrade.NO_ROOT),
        ("closed_solution_deferred", CauseAssuranceGrade.MECHANISTIC),
        ("resolved", CauseAssuranceGrade.CONFIRMED),
    ],
)
def test_a_verified_conclusion_overclaims_under_any_grade_but_confirmed(name, grade):
    case = _case(name)
    case.root_cause_conclusion = RootCauseConclusion(
        root_cause="the cron entry",
        confidence_level=ConfidenceLevel.VERIFIED,
        likelihood=0.9,
        mechanism="it fires twice",
    )
    folded = compute_case_outcome(case.progress.outcome, case, at=WritePoint.WRITE)
    assert (folded.cause.grade, folded.cause.overclaims) == _deciders(case)
    assert folded.cause.grade == grade
    assert folded.cause.overclaims is (grade != CauseAssuranceGrade.CONFIRMED)


def test_the_fields_are_derived_never_carried_from_the_prior():
    """A prior holding another grade, overclaim and mitigation list: the fold
    writes the case's own, and counts no disagreement."""
    case = _case("closed_solution_deferred")
    record = case.progress.outcome
    stale = record.model_copy(
        update={
            "cause": record.cause.model_copy(
                update={"grade": CauseAssuranceGrade.CONFIRMED, "overclaims": True}
            ),
            "accepted_mitigation_ids": ["act_stale"],
        }
    )
    folded = compute_case_outcome(stale, case, at=WritePoint.WRITE)
    assert _deciders(case) == (CauseAssuranceGrade.MECHANISTIC, False), "premise"
    assert (folded.cause.grade, folded.cause.overclaims) == _deciders(case)
    assert folded.accepted_mitigation_ids == []
    assert folded.disagreements == record.disagreements


@pytest.mark.parametrize("shape", [10, 11])
def test_a_record_without_the_fields_is_selected_and_the_next_fold_restores_them(
    shape,
):
    """At 10, a record a shape-10 pod wrote; at 11, one a shape-10 pod saved
    without folding (``runbook_creation``'s save, or a fold that raised). A
    simulation: the test cannot run a shape-10 pod's code, so it drops the
    keys from the dump as that pod's dump does."""
    case = _case("resolved_mitigated")
    full = case.progress.outcome
    assert full.accepted_mitigation_ids, "premise: an accepted mitigation"
    case.progress.outcome = _stripped(full, shape)
    held = case.progress.outcome
    assert held.shape == shape
    assert (held.cause.grade, held.cause.overclaims) == (None, None)
    assert held.accepted_mitigation_ids is None, "absent, never read as none"
    assert needs_record(case)

    for at in (WritePoint.BACKFILL, WritePoint.WRITE):
        folded = compute_case_outcome(held, case, at=at)
        assert folded.shape == 11
        assert folded.cause.grade == full.cause.grade
        assert folded.cause.overclaims == full.cause.overclaims
        assert folded.accepted_mitigation_ids == full.accepted_mitigation_ids
    case.progress.outcome = folded
    assert not needs_record(case)


@pytest.mark.parametrize("name", sorted(corpus.CASES))
def test_the_readers_render_the_same_for_a_record_without_the_fields(name):
    """The round condition, S6a's half: the report (with its causal map), the
    causal map and the ``/ui`` response for a shape-10 record and a stripped
    shape-11 record equal the full record's, which the oracle test pins to
    ``main``'s."""
    full = _case(name)
    want = (
        corpus.render(full),
        render_causal_map(full),
        transform_case_for_ui(full).model_dump(mode="json"),
    )
    for shape in (10, 11):
        case = _case(name)
        case.progress.outcome = _stripped(case.progress.outcome, shape)
        got = (
            corpus.render(case),
            render_causal_map(case),
            transform_case_for_ui(case).model_dump(mode="json"),
        )
        assert got == want, shape


def test_the_accepted_mitigations_are_listed_in_proposal_order():
    """Only an accepted MITIGATION: a pending, superseded or rejected one, and
    an accepted SOLUTION, are not."""
    case = _case("resolved_mitigated")
    (kept,) = case.proposed_actions

    def action(kind, state: str, turn: int) -> ProposedAction:
        return ProposedAction(
            case_id=case.case_id,
            action_type=kind,
            description=f"{kind.value} {state} {turn}",
            proposed_in_turn=turn,
            state=state,
        )

    first = action(_MITIGATION, "accepted", 0)
    last = action(_MITIGATION, "accepted", 3)
    case.proposed_actions = [
        first,
        action(_MITIGATION, "pending", 1),
        kept,
        action(_MITIGATION, "superseded", 1),
        action(_MITIGATION, "rejected", 2),
        action(InvestigationActionType.SOLUTION, "accepted", 2),
        last,
    ]
    folded = compute_case_outcome(case.progress.outcome, case, at=WritePoint.WRITE)
    assert folded.accepted_mitigation_ids == [
        first.action_id,
        kept.action_id,
        last.action_id,
    ]
