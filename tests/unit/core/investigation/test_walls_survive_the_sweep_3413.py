"""A declared wall on an engine-inferred need survives the silence sweep (#3413).

``sweep_silent_inferred_needs`` retires an inferred need that has gone
``_INFERRED_NEED_SILENCE_TURNS`` turns without being surfaced. Surfacing
withholds a need the model declared UNOBTAINABLE, so a wall on an inferred need
always went silent and was swept. The sweep's supersede then revoked the wall:
the verification-status rollup and the close record lost it, and the next
repeat of the refused ask minted a fresh need that reached the user again.

Each test drives ``_apply_turn_response``, the step of ``process_turn`` that
runs the sweep, on a turn whose response changes nothing. The silence gap is
the sweep's own threshold, so the UNKNOWN case is the positive control: the
same need with no declaration IS swept on the same turn.
"""

import pytest

from faultmaven.core.investigation.evidence_need_linking import (
    _INFERRED_NEED_SILENCE_TURNS,
)
from faultmaven.core.investigation.milestone_engine.turn_application import (
    _apply_turn_response,
)
from faultmaven.core.investigation.schemas import InvestigationResponse_Diagnosis
from faultmaven.core.investigation.verification_status import _declared_wall
from faultmaven.modules.case.contracts import (
    EvidenceNeed,
    Hypothesis,
    HypothesisCategory,
    HypothesisGenerationMode,
    HypothesisState,
    NeedObtainability,
    NeedPurpose,
    NeedState,
    ProblemStatus,
    TurnOutcome,
)
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.unit.core.investigation import (
    test_problem_statement_revision_and_false_alarm as revision,
)

pytestmark = pytest.mark.unit

_HYP = "hyp_00000000a11a"
_ASKED_AT = 10
_SWEEP_REASON = "engine-inferred ask not surfaced for"
_REQUEST = "app-02 systemd unit-enablement audit history around the reboot"


def _case(obtainability: NeedObtainability, hyp_state=HypothesisState.ACTIVE):
    """One candidate whose only discriminator is an inferred need the model
    later motivated (the update path merges motivators onto inferred needs).
    The turn is the first on which the sweep's silence gap is met."""
    case = revision._case(ProblemStatus.VERIFIED)
    case.hypotheses[_HYP] = Hypothesis(
        hypothesis_id=_HYP,
        statement="the reboot left chronyd disabled on app-02",
        category=HypothesisCategory.CONFIG,
        state=hyp_state,
        generation_mode=HypothesisGenerationMode.OPPORTUNISTIC,
        rationale="r",
        generated_at_turn=_ASKED_AT,
    )
    case.evidence_needs.append(
        EvidenceNeed(
            case_id=case.case_id,
            purpose=NeedPurpose.CAUSAL_VERIFICATION,
            request_text=_REQUEST,
            rationale="r",
            state=NeedState.PENDING,
            obtainability=obtainability,
            engine_inferred=True,
            surfaced_turns=[_ASKED_AT],
            created_at_turn=_ASKED_AT,
            motivating_hypothesis_ids=[_HYP],
        )
    )
    case.current_turn = _ASKED_AT + _INFERRED_NEED_SILENCE_TURNS
    return case


async def _turn(case):
    engine = revision._engine()
    metadata = {**revision._meta(), "outcome": TurnOutcome.CONVERSATION}
    case_updated, _ = await _apply_turn_response(
        engine.deps.hypothesis_manager,
        engine.deps.progress_monitor,
        engine.deps.state_validator,
        engine.responses,
        engine.transitions,
        attachments=None,
        case=case,
        metadata=metadata,
        response_obj=InvestigationResponse_Diagnosis(
            agent_response="Noted.", state_updates={}
        ),
        upload_report=None,
        user_message="nothing new",
    )
    (need,) = case_updated.evidence_needs
    return case_updated, need


def _close_record(case) -> str:
    svc = ReportGenerationService.__new__(ReportGenerationService)
    return "".join(
        svc._insufficient_evidence_boundary_block(case, list(case.hypotheses.values()))
    )


@pytest.mark.parametrize(
    "obtainability", [NeedObtainability.UNKNOWN, NeedObtainability.OBTAINABLE]
)
async def test_a_silent_undeclared_inferred_need_is_swept(obtainability):
    """Positive control: at this gap the sweep fires on the turn path."""
    _, need = await _turn(_case(obtainability))
    assert need.state == NeedState.SUPERSEDED
    assert need.superseded_reason.startswith(_SWEEP_REASON)


async def test_a_declared_wall_survives_the_silence_sweep():
    case = _case(NeedObtainability.UNOBTAINABLE)
    assert _declared_wall(case)

    case_updated, need = await _turn(case)

    assert need.state == NeedState.PENDING
    assert need.obtainability == NeedObtainability.UNOBTAINABLE
    assert need.superseded_reason is None
    assert _declared_wall(case_updated)
    record = _close_record(case_updated)
    assert "declared unobtainable" in record
    assert _REQUEST in record


async def test_a_wall_still_ends_when_its_motivator_goes_terminal():
    """The legitimate terminal: the candidate it separated is gone, so the
    question is moot and the wall is revoked."""
    _, need = await _turn(
        _case(NeedObtainability.UNOBTAINABLE, hyp_state=HypothesisState.RETIRED)
    )
    assert need.state == NeedState.SUPERSEDED
    assert not need.superseded_reason.startswith(_SWEEP_REASON)
    assert need.obtainability == NeedObtainability.UNKNOWN
