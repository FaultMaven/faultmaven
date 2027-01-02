"""#3734: a correction of the problem statement found while a mitigation is in flight.

The guards of ``problem_status`` admit a revision and a false-alarm finding until the
mitigation settles (INV-45, INV-46). The MITIGATION reply schema had no field for
either, so both were dropped. Each reply here is a dict read by the schema of the
stage the case is in, as a model's reply is. No live LLM.
"""

from unittest.mock import AsyncMock

import pytest

from faultmaven.core.investigation.cause_assurance import mitigation_observation
from faultmaven.core.investigation.problem_status import (
    invalidation_refusal,
    pending_revision,
)
from faultmaven.core.investigation.prompts.templates.assembly import (
    get_prompt_for_case,
)
from faultmaven.core.investigation.schemas import (
    InvestigationResponse_Diagnosis,
    InvestigationResponse_Mitigation,
)
from faultmaven.modules.case.contracts import (
    Case,
    ClosureReason,
    EvidenceCategory,
    InvestigationActionType,
    InvestigationStage,
    MitigationRecord,
    ProblemStatus,
    ProposedAction,
)
from tests.unit.core.investigation.bound_rows import (
    bound_row,
    bound_to_add,
    mitigated,
    upload,
)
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


def _in_mitigation(attempt: int = 4) -> Case:
    """A verified problem and a mitigation carried out at ``attempt``; now turn 5."""
    case = _case(ProblemStatus.VERIFIED)
    mitigated(case, attempt=attempt)
    case.current_turn = 5
    assert case.current_stage == InvestigationStage.MITIGATION
    return case


def _in_treatment() -> Case:
    """The same problem with a fix carried out at turn 4, and no mitigation."""
    case = _in_mitigation()
    case.progress.mitigation = None
    case.proposed_actions[:] = [
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.SOLUTION,
            description="raise the gateway timeout",
            proposed_in_turn=4,
            state="accepted",
            accepted_in_turn=4,
        )
    ]
    case.progress.solution_accepted = True
    assert case.current_stage == InvestigationStage.TREATMENT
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


def _said_to_be_revised(case: Case) -> list[str]:
    """The rows the prompt says are the revised statement's; [] with no line."""
    head = "ROWS OF THE REVISED STATEMENT: "
    lines = get_prompt_for_case(case, "what now?").splitlines()
    (said,) = [ln for ln in lines if ln.startswith(head)] or [head + "."]
    return [i for i in said[len(head) :].split(".")[0].split(", ") if i]


async def _reply(engine, case: Case, sent: dict) -> dict:
    """Apply ``sent`` as the reply of a MITIGATION turn."""
    assert case.current_stage == InvestigationStage.MITIGATION
    schema = InvestigationResponse_Mitigation.MitigationStateUpdate
    return await _apply(engine, case, schema.model_validate(sent))


async def _turn(
    engine, case: Case, message: str, sent: dict | None = None, **intent
) -> tuple:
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
        case=case, user_message=message, redaction_ctx=None, **intent
    )
    return asked[0] if asked else None, result


_CLOSE = {
    "intent_type": "status_transition",
    "intent_data": {"to_state": "closed"},
}


async def _answer(engine, case: Case, how: str) -> Case:
    """The user's next turn: "yes" or "no" to the revision, or the menu close."""
    case.current_turn += 1
    message, intent = ("", _CLOSE) if how == "close" else (how, {})
    _, result = await _turn(engine, case, message, **intent)
    assert pending_revision(case) is None, "premise: the revision is answered"
    return result["case_updated"]


def _notices(case: Case) -> str:
    return "\n".join(case.turn_history[-1].system_notices)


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
    applies both, each once, and the case returns to DIAGNOSIS. The re-check
    names the row the prompt says is the revised statement's."""
    engine, case = _engine(), _in_mitigation()
    schema, _ = await _turn(
        engine,
        case,
        "here is the gateway log",
        {**_revision(), "solutions_to_add": [_WORKAROUND]},
    )
    assert schema is InvestigationResponse_Mitigation
    assert case.solutions == []
    (shown,) = _said_to_be_revised(case)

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


@pytest.mark.parametrize("with_the_verdict", [{}, {"rca_infeasible": False}])
async def test_a_cause_found_out_of_reach_during_mitigation_offers_the_close(
    with_the_verdict,
):
    """The flag must stand by the turn the mitigation is verified: the engine
    offers the close on that turn only (lifecycle §2.4). A bare ``false`` sent
    with the verdict takes nothing back."""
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
    sent = {**_relief(case), "verification_updates": with_the_verdict}
    await _reply(engine, case, sent)
    assert case.offer_record.open.closure_reason == ClosureReason.CLOSED_RCA_INFEASIBLE


# --- an answer about the mitigation on record, held beside a workaround -----------


async def _held_beside_a_workaround(engine, answer: dict) -> Case:
    """A revision and a WORKAROUND at 5, ``answer`` at 6, all held."""
    case = _in_mitigation()
    await _turn(
        engine, case, "the log", {**_revision(), "solutions_to_add": [_WORKAROUND]}
    )
    case.current_turn = 6
    await _turn(engine, case, "after the change", answer or _relief(case))
    record = case.progress.mitigation
    assert not record.verified and record.disposition is None, "premise: held"
    return case


_STABLE = {"milestones": {"mitigation_disposition": "declared_stable"}}


@pytest.mark.parametrize("how", ["no", "close"])
@pytest.mark.parametrize("answer", [_STABLE, None], ids=["declared", "verified"])
async def test_an_answer_about_the_accepted_mitigation_outlives_a_held_workaround(
    answer, how
):
    engine = _engine()
    case = await _held_beside_a_workaround(engine, answer)
    case = await _answer(engine, case, how)

    record = case.progress.mitigation
    if answer:
        assert (record.disposition, record.disposition_at_turn) == (
            "declared_stable",
            6,
        )
    else:
        assert (record.verified, record.completed_at_turn) == (True, 6)
    assert case.current_stage == InvestigationStage.DIAGNOSIS
    assert case.solutions == [], "the workaround went with the revision"
    assert "not recorded: held with a workaround" not in _notices(case)


async def test_the_replay_keeps_it_when_the_workaround_s_turn_is_dropped():
    engine = _engine()
    case = await _held_beside_a_workaround(engine, _STABLE)
    staged = pending_revision(case).staged
    staged[0].updates["solutions_to_add"][0]["solution_type"] = "x"
    case = await _answer(engine, case, "yes")

    record = case.progress.mitigation
    assert (record.disposition, record.disposition_at_turn) == ("declared_stable", 6)


async def test_the_notice_names_only_what_is_discarded():
    """An acceptance held beside it may name the discarded workaround."""
    engine = _engine()
    both = {"milestones": {"mitigation_accepted": True, **_STABLE["milestones"]}}
    case = await _held_beside_a_workaround(engine, both)
    case = await _answer(engine, case, "no")

    assert case.progress.mitigation.disposition == "declared_stable"
    assert "SYSTEM: mitigation_accepted from turn 6 not recorded" in _notices(case)


@pytest.mark.parametrize(
    "answer, named",
    [
        (_STABLE, "mitigation_disposition declared_stable"),
        ({"milestones": {"relief": "unavailable"}}, "relief unavailable"),
    ],
    ids=["declared", "unavailable"],
)
async def test_an_offer_not_yet_accepted_keeps_nothing_held_beside_a_workaround(
    answer, named
):
    """The record alone is no mitigation the answer can be about: the answer may
    name the discarded workaround, and the offer still awaits one."""
    engine, case = _engine(), _in_mitigation()
    case.progress.mitigation = MitigationRecord(proposed_at_turn=4)
    (offer,) = case.proposed_actions
    offer.state, offer.accepted_in_turn = "pending", None
    sent = {**_revision(), "solutions_to_add": [_WORKAROUND]}
    await _turn(engine, case, "the log", sent)
    case.current_turn = 6
    await _turn(engine, case, "about the workaround", answer)
    case = await _answer(engine, case, "no")

    assert case.progress.mitigation == MitigationRecord(proposed_at_turn=4)
    assert [a.state for a in case.proposed_actions] == ["pending"]
    assert (
        f"SYSTEM: {named} from turn 6 not recorded: held with a workaround that "
        "was discarded with the revision."
    ) in _notices(case)


# --- which statement's row a re-check names while a revision waits ----------------


@pytest.mark.parametrize("build", [_in_mitigation, _in_treatment])
async def test_the_prompt_names_the_revised_statement_s_rows(build):
    engine, case = _engine(), build()
    assert _said_to_be_revised(case) == [], "no revision waits"
    await _turn(engine, case, "here is the gateway log", _revision())
    assert pending_revision(case) is not None

    revised = _said_to_be_revised(case)
    assert revised == list(pending_revision(case).evidence_ids) != []
    assert not set(revised) & set(case.problem_verification.verifying_evidence_ids)
    case.proposed_actions.clear()
    assert _said_to_be_revised(case) == [], "nothing was changed yet"


async def test_the_prompt_names_only_the_symptom_rows_the_revision_cites():
    """A row of another category cannot have shown the problem."""
    engine, case = _engine(), _in_mitigation()
    sent = _revision()
    sent["evidence_to_add"].append(_sent(_row(_GONE, "a1")))
    sent["verification_updates"]["revision_evidence_ids"].append("new_index_1")
    await _turn(engine, case, "here is the gateway log", sent)

    shown, gone = pending_revision(case).evidence_ids
    assert {e.category for e in case.evidence if e.evidence_id == gone} == {_GONE}
    assert _said_to_be_revised(case) == [shown]


@pytest.mark.parametrize(
    "named, how, verified",
    [
        (["revised"], "yes", True),
        (["confirmed"], "yes", False),
        (["revised", "confirmed"], "yes", True),
        (["revised", "confirmed"], "no", True),
    ],
)
async def test_a_re_check_counts_for_the_statement_whose_row_it_names(
    named, how, verified
):
    """A re-check of the old symptom says nothing of a different problem."""
    engine, case = _engine(), _in_mitigation()
    (confirmed,) = case.problem_verification.verifying_evidence_ids
    await _turn(engine, case, "here is the gateway log", _revision())
    (revised,) = _said_to_be_revised(case)

    case.current_turn = 6
    ids = {"revised": revised, "confirmed": confirmed}
    rows = [_relief(case, ids[n])["evidence_to_add"][0] for n in named]
    await _turn(
        engine, case, "after the change", {"evidence_to_add": rows, **_VERIFIED}
    )
    case = await _answer(engine, case, how)
    assert case.progress.mitigation.verified is verified


# --- a re-check made after a change is no proof of a false alarm ------------------


def _never_there(*rows) -> dict:
    """A false alarm citing ``rows``, sent beside the verdict on the mitigation."""
    return {
        "evidence_to_add": [_sent(row) for row in rows],
        "verification_updates": {
            "problem_invalidated": True,
            "invalidation_evidence_ids": [f"new_index_{i}" for i in range(len(rows))],
            "invalidation_basis": "no timeout is in the log",
        },
        **_VERIFIED,
    }


@pytest.mark.parametrize("attempt", [4, 5], ids=["earlier", "this_turn"])
async def test_a_relief_row_alone_does_not_make_a_false_alarm(attempt):
    case = _in_mitigation(attempt)
    meta = await _reply(_engine(), case, _never_there(bound_to_add(case, turn=5)))

    assert case.progress.problem_status == ProblemStatus.VERIFIED
    assert case.progress.mitigation.verified is True
    assert "a re-check after a change shows the problem gone" in "\n".join(
        meta["system_notices"]
    )


async def test_a_row_from_the_reported_window_still_makes_one():
    case = _in_mitigation()
    window = _row(_GONE, "a1")
    await _reply(_engine(), case, _never_there(bound_to_add(case, turn=5), window))
    assert case.progress.problem_status == ProblemStatus.INVALIDATED


async def test_data_of_the_reported_window_sent_after_the_change_is_no_re_check():
    """Whole turns. Sent with ``rechecks`` it reads as a relief, and the refusal
    says what to change; sent again without, it makes the false alarm."""
    engine, case = _engine(), _in_mitigation()
    (shown,) = case.problem_verification.verifying_evidence_ids
    window = _row(_GONE, "a1").model_copy(
        update={"source_file_id": upload(case, 5), "rechecks": shown}
    )
    sent = _never_there(window)
    del sent["milestones"]
    await _turn(engine, case, "the log of that hour", sent)
    assert case.progress.problem_status == ProblemStatus.VERIFIED
    assert "is no re-check: send it without `rechecks`" in _notices(case)

    case.current_turn = 6
    sent["evidence_to_add"][0]["rechecks"] = None
    await _turn(engine, case, "it is the log of that hour", sent)
    assert case.progress.problem_status == ProblemStatus.INVALIDATED


async def test_a_symptom_row_cited_beside_a_relief_row_does_not_make_one():
    case = _in_mitigation()
    shown = _row(_SHOWN, "s1")
    await _reply(_engine(), case, _never_there(bound_to_add(case, turn=5), shown))
    assert case.progress.problem_status == ProblemStatus.VERIFIED


async def test_the_earlier_of_two_changes_counts():
    """A mitigation at 4, the problem re-checked gone at 5, a fix at 6."""
    case = _in_mitigation()
    row = bound_row(case, turn=5)
    (fix,) = _in_treatment().proposed_actions
    fix.accepted_in_turn = 6
    case.proposed_actions.append(fix)
    assert "a re-check after a change" in invalidation_refusal(
        case, [row.evidence_id], "no timeout"
    )


async def test_a_re_check_after_a_fix_alone_does_not_make_one_either():
    case = _in_treatment()
    row = bound_row(case, turn=5)
    case.proposed_actions[0].accepted_in_turn = 6
    assert invalidation_refusal(case, [row.evidence_id], "no timeout") is None
    case.proposed_actions[0].accepted_in_turn = 5
    assert "a re-check after a change" in invalidation_refusal(
        case, [row.evidence_id], "no timeout"
    )


# --- whether the cause is out of reach: an empty answer erases nothing ------------


_WHY = "the vendor shows nothing of its side"


@pytest.mark.parametrize(
    "flag, why, stored",
    [
        (False, None, (True, _WHY)),
        (False, "  ", (True, _WHY)),
        (False, "the vendor opened its log", (False, None)),
        (True, "the vendor is gone", (True, "the vendor is gone")),
        (True, None, (True, _WHY)),
        (True, "  ", (True, _WHY)),
    ],
)
async def test_an_empty_answer_does_not_erase_the_recorded_judgement(flag, why, stored):
    engine, case = _engine(), _in_mitigation()
    for answer, rationale in ((True, _WHY), (flag, why)):
        sent = {"rca_infeasible": answer, "rca_infeasible_rationale": rationale}
        await _reply(engine, case, {"verification_updates": sent})
    pv = case.problem_verification
    assert (pv.rca_infeasible, pv.rca_infeasible_rationale) == stored
