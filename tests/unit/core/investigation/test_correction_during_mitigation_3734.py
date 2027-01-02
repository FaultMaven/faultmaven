"""#3734: a correction of the problem statement found while a mitigation is in flight.

The guards of ``problem_status`` admit a revision and a false-alarm finding until the
mitigation settles (INV-45, INV-46). The MITIGATION reply schema had no field for
either, so both were dropped. Each reply here is a dict read by the schema of the
stage the case is in, as a model's reply is. No live LLM.
"""

from unittest.mock import AsyncMock

import pytest

from faultmaven.core.investigation.cause_assurance import mitigation_observation
from faultmaven.core.investigation.problem_status import pending_revision
from faultmaven.core.investigation.schemas import (
    InvestigationResponse_Diagnosis,
    InvestigationResponse_Mitigation,
)
from faultmaven.modules.case.contracts import (
    Case,
    ClosureReason,
    EvidenceCategory,
    InvestigationStage,
    ProblemStatus,
)
from tests.unit.core.investigation.bound_rows import bound_to_add, mitigated
from tests.unit.core.investigation.test_problem_statement_revision_and_false_alarm import (
    REVISED,
    STATEMENT,
    _apply,
    _case,
    _engine,
    _row,
)

pytestmark = pytest.mark.unit

_SHOWN, _GONE = (
    EvidenceCategory.SYMPTOM_EVIDENCE,
    EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE,
)
_VERIFIED = {"milestones": {"mitigation_verified": True}}
_WORKAROUND = {
    "solution_type": "workaround",
    "description": "shed a third of the /orders traffic",
    "estimated_impact": "fewer timeouts",
    "risks": "some orders are refused",
}


def _in_mitigation() -> Case:
    """A verified problem and a mitigation carried out at turn 4; now turn 5."""
    case = _case(ProblemStatus.VERIFIED)
    mitigated(case, attempt=4)
    case.current_turn = 5
    assert case.current_stage == InvestigationStage.MITIGATION
    return case


def _sent(row) -> dict:
    return row.model_dump(mode="json")


def _revision() -> dict:
    return {
        "evidence_to_add": [_sent(_row(_SHOWN, "s1"))],
        "verification_updates": {
            "revised_problem_statement": REVISED,
            "revision_evidence_ids": ["new_index_0"],
            "revision_basis": "timeouts with normal database latency",
        },
    }


def _false_alarm() -> dict:
    return {
        "evidence_to_add": [_sent(_row(_GONE, "a1"))],
        "verification_updates": {
            "problem_invalidated": True,
            "invalidation_evidence_ids": ["new_index_0"],
            "invalidation_basis": "the latency alert read the wrong database",
        },
    }


_WITHDRAWN = {
    "verification_updates": {
        "invalidation_withdrawn": True,
        "withdrawal_basis": "customers reported slow checkouts in that hour",
    }
}


def _relief(case: Case, rechecks: str | None = None) -> dict:
    """The problem re-checked gone this turn, and the verdict it backs."""
    row = bound_to_add(case, turn=case.current_turn, rechecks=rechecks)
    return {"evidence_to_add": [_sent(row)], **_VERIFIED}


async def _reply(engine, case: Case, sent: dict) -> dict:
    """Apply ``sent`` as the reply of a MITIGATION turn."""
    assert case.current_stage == InvestigationStage.MITIGATION
    schema = InvestigationResponse_Mitigation.MitigationStateUpdate
    return await _apply(engine, case, schema.model_validate(sent))


async def _turn(engine, case: Case, message: str, sent: dict | None = None) -> tuple:
    """A whole turn: ``sent`` is read by the schema the engine asked the model
    to fill, which is returned with the turn's result."""
    asked = []

    async def model(prompt, schema_model, *args, **kwargs):
        asked.append(schema_model)
        why = {name: "the gateway log" for name in (sent or {}).get("milestones", {})}
        return schema_model.model_validate(
            {
                "agent_response": "Noted.",
                "evidence_trail": {"milestone_justifications": why},
                "state_updates": sent or {},
            }
        )

    engine.generator.generate_structured_output = AsyncMock(side_effect=model)
    result = await engine.process_turn(
        case=case, user_message=message, redaction_ctx=None
    )
    (schema,) = asked
    return schema, result


async def test_a_revision_found_during_mitigation_is_offered():
    case = _in_mitigation()
    await _reply(_engine(), case, _revision())

    assert case.progress.problem_status == ProblemStatus.REVISION_PENDING
    assert pending_revision(case).text == REVISED
    assert case.description == STATEMENT, "the user has not confirmed it"
    assert case.current_stage == InvestigationStage.MITIGATION


async def test_a_false_alarm_found_during_mitigation_holds_until_disputed():
    """The finding offers the close; the mitigation's answers are refused while it
    stands; the user's dispute ends it. The stage is MITIGATION throughout."""
    engine, case = _engine(), _in_mitigation()
    await _reply(engine, case, _false_alarm())
    assert case.progress.problem_status == ProblemStatus.INVALIDATED
    assert case.offer_record.open.closure_reason == ClosureReason.CLOSED_FALSE_ALARM

    case.current_turn = 6
    meta = await _reply(engine, case, _relief(case))
    assert not case.progress.mitigation.verified
    assert "mitigation_verified NOT ACCEPTED" in "\n".join(meta["system_notices"])

    case.current_turn = 7
    await _reply(engine, case, _WITHDRAWN)
    assert case.progress.problem_status == ProblemStatus.VERIFIED
    assert case.offer_record.open is None
    assert case.current_stage == InvestigationStage.MITIGATION


async def test_what_waits_on_the_revision_is_applied_once_when_it_is_confirmed():
    """Whole turns. A workaround sent with the revision and a
    ``mitigation_verified`` sent while it waits are held; the user's "yes"
    applies both, each once, and the case returns to DIAGNOSIS."""
    engine, case = _engine(), _in_mitigation()
    schema, _ = await _turn(
        engine,
        case,
        "here is the gateway log",
        {**_revision(), "solutions_to_add": [_WORKAROUND]},
    )
    assert schema is InvestigationResponse_Mitigation
    assert case.solutions == []
    (shown,) = pending_revision(case).evidence_ids

    case.current_turn = 6
    await _turn(engine, case, "this is after the change", _relief(case, shown))
    assert not case.progress.mitigation.verified
    assert [set(b.updates) for b in pending_revision(case).staged] == [
        {"solutions_to_add"},
        {"milestones"},
    ]

    case.current_turn = 7
    schema, result = await _turn(engine, case, "yes")
    case = result["case_updated"]
    assert schema is InvestigationResponse_Diagnosis, "the mitigation has settled"
    assert case.description == REVISED
    assert case.progress.problem_status == ProblemStatus.VERIFIED
    (held,) = case.solutions
    assert held.immediate_action == _WORKAROUND["description"]
    assert case.progress.mitigation.verified is True
    assert mitigation_observation(case).relief_turn == 6
    done = [m for t in case.turn_history for m in t.milestones_completed]
    assert done.count("mitigation_verified") == 1


@pytest.mark.parametrize("correction", [_revision, _false_alarm])
@pytest.mark.parametrize("settled", ["verified", "declared_stable"])
async def test_a_settled_mitigation_still_refuses_a_correction(settled, correction):
    engine, case = _engine(), _in_mitigation()
    await _reply(
        engine,
        case,
        (
            _relief(case)
            if settled == "verified"
            else {"milestones": {"mitigation_disposition": "declared_stable"}}
        ),
    )
    assert case.current_stage == InvestigationStage.DIAGNOSIS, "premise: settled"

    case.current_turn = 6
    schema = InvestigationResponse_Diagnosis.DiagnosisStateUpdate
    meta = await _apply(engine, case, schema.model_validate(correction()))
    assert case.progress.problem_status == ProblemStatus.VERIFIED
    assert "against the current statement" in "\n".join(meta["system_notices"])


@pytest.mark.parametrize("sent", [{}, {"verification_updates": None}])
async def test_a_reply_without_a_correction_changes_nothing_else(sent):
    case = _in_mitigation()
    await _reply(_engine(), case, {**_relief(case), **sent})
    assert case.progress.problem_status == ProblemStatus.VERIFIED
    assert case.progress.mitigation.verified is True
    assert case.offer_record.open is None


async def test_a_cause_found_out_of_reach_during_mitigation_offers_the_close():
    """The flag must stand by the turn the mitigation is verified: the engine
    offers the close on that turn only (lifecycle §2.4)."""
    engine, case = _engine(), _in_mitigation()
    await _reply(
        engine,
        case,
        {
            "verification_updates": {
                "rca_infeasible": True,
                "rca_infeasible_rationale": "the vendor shows nothing of its side",
            }
        },
    )
    case.current_turn = 6
    await _reply(engine, case, _relief(case))
    assert case.offer_record.open.closure_reason == ClosureReason.CLOSED_RCA_INFEASIBLE
