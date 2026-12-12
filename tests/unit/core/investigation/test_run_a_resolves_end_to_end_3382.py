"""#3382 Run A end to end: a fix withdrawn before its cause was established,
carried out once the cause is identified and re-checked through the root's
own state, opens the resolve offer.

Stored case ``case_8889fae2d03d``: the fix was offered at T3 and withdrawn
``license_lost`` (its root's why was open); the cause was identified at T6
from a 2024 change ticket; the user carried the fix out at T9 and the
problem went. The case then ran to the reply limit with no resolve offer:
the model could not name the withdrawn fix (no ACTION_ID in the prompt), and
no honest re-check could confirm the cause (the root's verdict cites a past
act). Three fixes compose here: the withdrawn fix is listed and registers by
name (#3385), its re-check binds through the root's state rows (#3383), and
the backstop (INV-43) then offers the resolution.

Every step goes through ``MilestoneEngine.process_turn`` with the model
scripted, and names only ids the turn's prompt shows.
"""

import re
from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.schemas import (
    EvidenceTrail,
    InvestigationResponse_Diagnosis,
    MilestoneJustifications,
)
from faultmaven.core.investigation.terminal_transitions import (
    assess_resolution_readiness,
)
from faultmaven.modules.case.contracts import (
    EvidenceCategory,
    InvestigationActionType,
    OfferBasis,
    OfferKind,
    ProposedAction,
)
from tests.unit.core.investigation.bound_rows import upload
from tests.unit.core.investigation.test_cause_leg_state_rows_3382 import (
    _stored_case,
)
from tests.unit.core.investigation.test_m6_cause_gone_problem_persists_1927 import (
    VERIFYING_ID,
    _eid,
)
from tests.unit.core.investigation.test_resolution_backstop_turn import _make_repo

pytestmark = pytest.mark.unit

_FIX = "Point the local unit's ExecStart at /usr/bin/billing-exporter, reload, restart"


def _run_a():
    """The stored case's shape: the cause identified at 5 from a ticket, and
    the fix offered at 3 and withdrawn ``license_lost`` that turn."""
    case, root, _ticket = _stored_case()
    x = ProposedAction(
        case_id=case.case_id,
        action_type=InvestigationActionType.SOLUTION,
        description=_FIX,
        proposed_in_turn=3,
        state="superseded",
        superseded_in_turn=3,
        superseded_reason="license_lost",
        target_ids=[root.node_id],
        target_named=True,
    )
    case.proposed_actions.append(x)
    return case, root, x


def _row(category, summary, file_id, rechecks) -> dict:
    return {
        "summary": summary,
        "extract": summary,
        "category": category.value,
        "source_type": "logs",
        "source_file_id": file_id,
        "rechecks": rechecks,
    }


async def _turn(engine, case, turn, message, state_updates, justify=None) -> str:
    """Turn ``turn`` answered by the scripted reply; the prompt it was given."""
    case.current_turn = turn
    trail = (
        EvidenceTrail(
            evidence_analyzed=[],
            milestone_justifications=MilestoneJustifications(solution_accepted=justify),
        )
        if justify
        else None
    )
    engine.generator.generate_structured_output = AsyncMock(
        return_value=InvestigationResponse_Diagnosis(
            agent_response="Noted.", state_updates=state_updates, evidence_trail=trail
        )
    )
    await engine.process_turn(case=case, user_message=message, redaction_ctx=None)
    return engine.generator.generate_structured_output.call_args.args[0]


def _section(prompt: str, tag: str) -> str:
    found = re.search(rf"<{tag}>(.*?)</{tag}>", prompt, re.S)
    return found.group(1) if found else ""


async def test_run_a_the_withdrawn_fix_carried_out_and_rechecked_is_offered_resolved():
    case, root, x = _run_a()
    engine = MilestoneEngine(MagicMock(), _make_repo(), investigation_tools=MagicMock())

    # T6: the user reports the change done and pastes its output. The prompt
    # lists the withdrawn fix by its ACTION_ID; the model names it.
    done = upload(case, 6, "post-change status")
    prompt = await _turn(
        engine,
        case,
        6,
        "Done: ExecStart now points at /usr/bin/billing-exporter; reloaded, restarted.",
        {
            "evidence_to_add": [
                _row(
                    EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE,
                    "service active (running); the target reports health=up",
                    done,
                    VERIFYING_ID,
                )
            ],
            "milestones": {
                "solution_accepted": True,
                "accepted_action_ref": x.action_id,
            },
        },
        justify="The user reports carrying out the change and pastes its output.",
    )
    assert f"- {x.action_id} (proposed turn 3): " in _section(prompt, "withdrawn_fixes")
    assert (x.state, x.accepted_in_turn) == ("accepted", 6), "registered by name"
    assert x.fix_kind == "remediation" and x.target_ids == [root.node_id]
    assert case.offer_record.open is None, "premise: the cause leg is still owed"

    # T7: the user pastes the unit; the prompt asks for a re-check of the
    # root's state, naming its state rows; the model re-checks one of them.
    unit = upload(case, 7, "systemctl cat")
    prompt = await _turn(
        engine,
        case,
        7,
        "Here is the unit as it is now.",
        {
            "evidence_to_add": [
                _row(
                    EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE,
                    "the unit's ExecStart now names /usr/bin/billing-exporter",
                    unit,
                    _eid("pool_log"),
                )
            ]
        },
    )
    assert "re-check the root's state: " in _section(prompt, "fix_verification")
    assert _eid("pool_log") in _section(prompt, "fix_verification")

    assert assess_resolution_readiness(case).missing == []
    offer = case.offer_record.open
    assert offer is not None, "the resolve offer opened"
    assert (offer.kind, offer.basis) == (OfferKind.RESOLVE, OfferBasis.BACKSTOP)
