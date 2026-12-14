"""A declared wall survives the silence sweep and the model's supersede (#3413).

``sweep_silent_inferred_needs`` retires an inferred need that has gone
``_INFERRED_NEED_SILENCE_TURNS`` turns without being surfaced. Surfacing
withholds a need the model declared UNOBTAINABLE, so a wall on an inferred need
always went silent and was swept. The sweep's supersede then revoked the wall:
the verification-status rollup and the close record lost it, and the next
repeat of the refused ask minted a fresh need that reached the user again.

The sweep tests drive ``_apply_turn_response``, the step of ``process_turn``
that runs the sweep, on a turn whose response changes nothing. The silence gap
is the sweep's own threshold, so the UNKNOWN case is the positive control: the
same need with no declaration IS swept on the same turn. Only a wall tied to a
candidate is kept; one with no motivator discriminates nothing and is swept.

The model's own supersede revoked a wall the same way. Replayed live on stored
refusal turns, the model walled the refused need and then, a turn later,
superseded it with "the reporter can't obtain it" (2 of 9 walls), or declared
the wall and superseded in one update (1 of 30). While a motivator is live, a
supersede now leaves the need outstanding and walled; a supersede that also
revokes the declaration, or one on an undeclared need, goes through.

A kept wall is already disposed, so ``<evidence_needs>`` must not list it in
the "STOPPED surfacing" section, which asks the model to dispose of each need
there and offers supersede, the one move that revokes the wall.
"""

import pytest

from faultmaven.core.investigation.evidence_need_linking import (
    _INFERRED_NEED_SILENCE_TURNS,
)
from faultmaven.core.investigation.milestone_engine.turn_application import (
    _apply_turn_response,
)
from faultmaven.core.investigation.prompts.context_builder.evidence_needs import (
    _build_evidence_needs_block,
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


def _case(
    obtainability: NeedObtainability,
    hyp_state=HypothesisState.ACTIVE,
    *,
    motivators=(_HYP,),
    inferred=True,
    surfaced=(_ASKED_AT,),
):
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
            engine_inferred=inferred,
            surfaced_turns=list(surfaced),
            created_at_turn=_ASKED_AT,
            motivating_hypothesis_ids=list(motivators),
        )
    )
    case.current_turn = _ASKED_AT + _INFERRED_NEED_SILENCE_TURNS
    return case


async def _turn(case, *need_updates):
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
            agent_response="Noted.",
            state_updates={"evidence_need_updates": list(need_updates)},
        ),
        upload_report=None,
        user_message="nothing new",
    )
    (need,) = case_updated.evidence_needs
    return case_updated, need


def _supersede(case, **declaration):
    (need,) = case.evidence_needs
    return {
        "need_id": need.need_id,
        "state": "superseded",
        "superseded_reason": "the reporter cannot obtain it",
        **declaration,
    }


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


async def test_a_wall_tied_to_no_candidate_is_swept_and_revoked():
    """Nothing else ends a motivator-less wall, and no candidate's rollup reads
    it, so it keeps the silence GC. Positive control: the same wall with one
    live motivator survives the same turn."""
    _, kept = await _turn(_case(NeedObtainability.UNOBTAINABLE))
    assert kept.state == NeedState.PENDING

    _, need = await _turn(_case(NeedObtainability.UNOBTAINABLE, motivators=()))
    assert need.state == NeedState.SUPERSEDED
    assert need.superseded_reason.startswith(_SWEEP_REASON)
    assert need.obtainability == NeedObtainability.UNKNOWN


@pytest.mark.parametrize("inferred", [True, False], ids=["inferred", "authored"])
def test_a_wall_is_not_listed_among_the_asks_to_dispose_of(inferred):
    """Asked twice and two turns old, so ask-exhausted. Positive control: the
    same need undeclared is listed under the STOPPED header."""

    def block(obtainability):
        case = _case(
            obtainability,
            inferred=inferred,
            surfaced=(_ASKED_AT, _ASKED_AT + 1),
        )
        (need,) = case.evidence_needs
        return need.need_id, _build_evidence_needs_block(case)

    need_id, undeclared = block(NeedObtainability.UNKNOWN)
    assert "STOPPED" in undeclared
    assert need_id in undeclared and _REQUEST in undeclared

    need_id, walled = block(NeedObtainability.UNOBTAINABLE)
    assert need_id not in walled
    assert _REQUEST not in walled
    assert "STOPPED" not in walled


@pytest.mark.parametrize(
    "declaration, standing",
    [
        ({}, NeedObtainability.UNOBTAINABLE),
        ({"obtainability": "unobtainable"}, NeedObtainability.UNKNOWN),
    ],
    ids=["already-walled", "walled-in-the-same-update"],
)
@pytest.mark.parametrize("inferred", [True, False], ids=["inferred", "authored"])
async def test_a_supersede_does_not_end_a_motivated_wall(
    declaration, standing, inferred
):
    """The early turn keeps the silence sweep out of it, so only the model's
    update acts."""
    case = _case(standing, inferred=inferred, surfaced=(_ASKED_AT + 4,))

    case_updated, need = await _turn(case, _supersede(case, **declaration))

    assert need.state == NeedState.PENDING
    assert need.obtainability == NeedObtainability.UNOBTAINABLE
    assert need.superseded_reason is None
    assert _declared_wall(case_updated)
    assert "declared unobtainable" in _close_record(case_updated)


@pytest.mark.parametrize(
    "standing, declaration, motivators",
    [
        (NeedObtainability.UNKNOWN, {}, (_HYP,)),
        (NeedObtainability.UNOBTAINABLE, {"obtainability": "obtainable"}, (_HYP,)),
        (NeedObtainability.UNOBTAINABLE, {}, ()),
    ],
    ids=["undeclared", "declaration-revoked", "no-motivator"],
)
async def test_a_supersede_still_ends_any_other_need(standing, declaration, motivators):
    """Positive controls for the test above, on the same turn path."""
    case = _case(
        standing, inferred=False, motivators=motivators, surfaced=(_ASKED_AT + 4,)
    )

    _, need = await _turn(case, _supersede(case, **declaration))

    assert need.state == NeedState.SUPERSEDED
    assert need.superseded_reason == "the reporter cannot obtain it"
    assert need.obtainability == NeedObtainability.UNKNOWN
