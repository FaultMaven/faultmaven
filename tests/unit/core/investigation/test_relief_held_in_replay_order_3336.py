"""#3336, #3337: a relief answer on a revision hold is held and decided in the
replay's own order.

While a revision is open no response writes the relief record: a decline and
the three mitigation signals, bare or beside solutions, are held in their
turn's bundle and applied by the unchanged gate writers at the replay, each
stamped with its own turn. A hold that ends without a replay (the revision
declined, the menu close's intent, the REST close), or a bundle the replay
drops, applies them through ``apply_held_relief``. Each end state below is
computed from the same responses on live turns, never typed. Driven through
the real apply path, ``confirm_revision`` and the end paths; no live LLM.

Invariant 2, as amended: a held ``mitigation_verified`` is derived from the
bound rows on record when it is decided, dated at its own turn, so it matches
the live turns when no bound row is recorded between the two.
"""

import pytest

from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.config.tenant_context import set_current_enterprise_id
from faultmaven.core.investigation.cause_assurance import has_actionable_solution
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    apply_held_relief_all,
    is_relief_offer,
)
from faultmaven.core.investigation.milestone_engine.statement_revision import (
    confirm_revision,
)
from faultmaven.core.investigation.narration.codes import DECISIONS_KEY, NoticeCode
from faultmaven.core.investigation.problem_status import (
    decline_revision,
    pending_revision,
)
from faultmaven.core.investigation.prompts.context_builder.assembly import (
    relief_declined_line,
)
from faultmaven.core.investigation.schemas import (
    MilestoneUpdates,
    ProblemVerificationUpdate,
)
from faultmaven.modules.case.contracts import (
    AnswerVia,
    CaseState,
    EvidenceCategory,
    MitigationRecord,
    MitigationRefusalReason,
    OfferBasis,
    ProblemStatus,
    Solution,
    SolutionType,
)
from faultmaven.modules.case.domain.services.case_service import CaseService
from faultmaven.modules.case.infrastructure.case_repository import (
    InMemoryCaseRepository,
)
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.unit.core.investigation import (
    test_problem_statement_revision_and_false_alarm as revision,
)
from tests.unit.core.investigation.test_mitigation_record_2100 import (
    _feedback,
    _pending,
    _relief,
)
from tests.unit.core.investigation.test_refutation_needs_data_1911 import (
    _DSU,
    _engine,
)
from tests.unit.core.investigation.test_relief_decline_on_record_3332 import (
    _OFFER,
    _config_change,
    _confirm,
    _declined_line,
    _dg,
    _mitigations,
    _prompt,
    _turn,
    _workaround,
)
from tests.unit.modules.case.test_case_driver_1898 import (
    CASE_ID,
    CREATOR,
    DRIVER,
    ENTERPRISE,
    _Accounts,
    _Shares,
    _Teams,
)
from tests.unit.modules.case.test_rest_close_declines_resolution_2418 import _close

pytestmark = pytest.mark.unit

_OPEN = 4  # the turn the revision is proposed on; steps run from it
N, D, A = {}, {"relief": "declined"}, {"mitigation_accepted": True}
U = {"relief": "unavailable"}
V = {"mitigation_verified": True}
_HELD = (
    "held with the revised problem statement, not recorded: decided in turn "
    "order, under the same gates as on any turn, when the user answers the "
    "revision. Do not send them again."
)


def _m0(turn: int = 3):
    (offer,) = _mitigations(_pending()[0])
    offer.proposed_in_turn = turn
    return offer


def _w2():
    return _workaround("fail over to region b")


def _offers(*make):
    return lambda case: case.proposed_actions.extend(m() for m in make)


def _accepted_record(case):
    case.progress.mitigation = MitigationRecord(proposed_at_turn=2, accepted=True)


def _attempted(case):
    """An accepted record whose MITIGATION ran at 3: the attempt is dated."""
    _accepted_record(case)
    offer = _m0()
    offer.state, offer.accepted_in_turn = "accepted", 3
    case.proposed_actions.append(offer)


def _rec(case) -> dict:
    """Invariant 2's fields: the relief record."""
    mit = case.progress.mitigation
    return {
        "declined": case.progress.relief_declined_in_turn,
        "mitigation": mit and (mit.accepted, mit.verified, mit.disposition),
        "offers": [
            (a.description, a.action_type.value, a.state, a.declined_in_turn)
            + (a.accepted_in_turn, a.reported_done_in_turn, a.unavailable_in_turn)
            for a in case.proposed_actions
            if is_relief_offer(a)
        ],
    }


def _dsu(step, first: bool):
    sols, ms = step
    dsu = revision._revision_turn_with_cause_work() if first else _DSU()
    dsu.solutions_to_add = [make() for make in sols]
    dsu.milestones = MilestoneUpdates(**ms) if ms else None
    return dsu


async def _live(pre, steps, mid=None):
    engine, (case, _shown) = _engine(), _pending()
    case.proposed_actions.clear()
    pre(case)
    for i, (sols, ms) in enumerate(steps):
        if i == 1 and mid:
            mid(case)
        await _turn(engine, case, _OPEN + i, solutions=[s() for s in sols], **ms)
    return case


async def _hold(pre, steps, mid=None):
    """The steps on a hold the first one opens. Each hold turn writes no
    relief-record field. Returns the engine, the case and each turn's meta."""
    engine, case = revision._engine(), revision._case()
    pre(case)
    before, metas = _rec(case), []
    for i, step in enumerate(steps):
        if i == 1 and mid:
            mid(case)
        case.current_turn = _OPEN + i
        metas.append(await revision._apply(engine, case, _dsu(step, i == 0)))
        assert pending_revision(case) is not None, "premise: on hold"
        assert _rec(case) == before
    return engine, case, metas


S = {  # name: (pre, steps[, mid]); "N" first: the hold opens bare
    "R1": (_offers(), [((_config_change,), A), ((_workaround,), N), ((), D)]),
    "R5": (_offers(), [((_workaround,), N), ((), D)]),
    "#3337/E2": (_offers(_dg, _dg), [((_config_change,), D | A)]),
    "INV-49": (_offers(_dg), [((_config_change,), D | A)]),
    "E1": (_offers(_dg, lambda: _dg(stamped=3)), [((_config_change,), D | A)]),
    "E3": (_offers(_dg, _dg), [((_config_change,), A), ((), D)]),
    "E3b": (_offers(lambda: _m0(5)), [((_config_change,), A), ((), D)]),
    "R4": (_offers(), [((_workaround,), D | A)]),
    "3332 hold decline": (_offers(lambda: _m0(5)), [((), D)]),
    "3332 item 1": (_offers(lambda: _m0(5)), [((_workaround,), D | A)]),
    "3332 finding 4": (_offers(), [((_config_change,), D | A)]),
    "3332 delta 3": (_accepted_record, [((), N), ((_workaround,), D | A)]),
    "S1": (_offers(_m0), [((), N), ((), D), ((), A)]),
    "S2": (_offers(_m0), [((), N), ((), D), ((_workaround,), A)]),
    "S3": (_offers(_dg), [((), N), ((), D), ((), A)]),
    "S4": (_offers(), [((), N), ((_workaround,), A), ((), D)]),
    "S5": (_offers(_m0), [((), N), ((), D)]),
    "S6": (_offers(_m0), [((), N), ((), D), ((_workaround,), N), ((), D)]),
    "S7": (_offers(_m0), [((), N), ((), A), ((), D)]),
    "S8": (_offers(), [((), N), ((_workaround,), N), ((), D | A)]),
    "S9": (_offers(_m0), [((), N), ((_config_change,), D | A)]),
    "S10": (_offers(_dg, _dg), [((), N), ((), D), ((_config_change,), A)]),
    "S11": (_offers(_m0), [((), N), ((_workaround,), D), ((), D)]),
    "S12": (_offers(_dg), [((), N), ((), A), ((), D)]),
    "S13": (_offers(_m0), [((), N), ((), D), ((), A | V)]),
    "S14": (_offers(), [((), N), ((_workaround,), N), ((), D), ((_w2,), A)]),
    "S15": (_offers(), [((), N), ((_workaround,), N), ((), A), ((), D)]),
    "S16": (_offers(_m0), [((), N), ((_workaround,), A), ((), V), ((), D)]),
    "S17": (_offers(_dg), [((), N), ((_workaround,), N), ((), A), ((), D)]),
    "C2": (_offers(_m0), [((), N), ((_config_change,), D | {"solution_accepted": 1})]),
    "C3": (_offers(_m0), [((), N), ((_config_change,), {"solution_accepted": 1}), ((), D)]),
    "C4": (_offers(_dg), [((), N), ((), D), ((_config_change,), {"solution_accepted": 1})]),
    "C5": (
        _offers(_m0),
        [((), N), ((_workaround,), A | {"mitigation_disposition": "proceed_unmitigated"}), ((), D)],
    ),
    "C6": (_offers(_m0), [((), N), ((), D), ((), {"mitigation_disposition": "proceed_unmitigated"})]),
    # relief unavailable (#3425): one offer, decided in live order
    "U1": (_offers(_m0), [((), N), ((_workaround,), N), ((), U)]),
    "U2": (_offers(_m0), [((), N), ((), U)]),
    "U3": (_offers(_m0), [((), N), ((), U), ((_workaround,), A)]),
    "U4": (_offers(_m0), [((), N), ((), D), ((_workaround,), N), ((), U)]),
    "U5": (_offers(_m0), [((), N), ((), U), ((), D)]),
    "U6": (_offers(_m0), [((), N), ((_workaround,), U)]),
    "U7": (_offers(), [((), N), ((_workaround,), N), ((), U)]),
}  # fmt: skip


@pytest.mark.parametrize("name", list(S))
async def test_a_hold_then_its_confirmation_ends_as_the_same_live_turns(name):
    live = await _live(*S[name])
    engine, case, _metas = await _hold(*S[name])
    await _confirm(engine, case, _OPEN + len(S[name][1]))
    assert _rec(case) == _rec(live)


async def test_a_re_worded_revision_keeps_the_held_decline_in_order():
    """Probe b7: the revision is re-worded mid-hold; the decline held before
    it is still decided at its turn."""
    steps = [((), N), ((), D), ((_workaround,), N)]
    live = await _live(_offers(_m0), steps)
    engine, case, _metas = await _hold(_offers(_m0), steps[:2])
    case.current_turn = 6
    reword = _DSU(
        evidence_to_add=[revision._row(EvidenceCategory.SYMPTOM_EVIDENCE, "s9")],
        verification_updates=ProblemVerificationUpdate(
            revised_problem_statement="Checkout requests time out after 30s for EU users",
            revision_evidence_ids=["new_index_0"],
            revision_basis="the gateway log shows only EU requests time out",
        ),
        solutions_to_add=[_workaround()],
    )
    await revision._apply(engine, case, reword)
    assert pending_revision(case).text.startswith("Checkout"), "premise: re-worded"
    await _confirm(engine, case, 7)
    assert _rec(case) == _rec(live)


# ---------------------------------------------------------------------------
# What a hold renders and says
# ---------------------------------------------------------------------------


async def test_the_hold_names_held_answers_as_held_beside_the_pending_offer():
    engine, case, metas = await _hold(_offers(_m0), [((), N), ((), D), ((), A)])
    (offer,) = _mitigations(case)

    assert [ln for ln in _feedback(metas[1]).splitlines() if "held" in ln] == [
        f"SYSTEM: relief declined {_HELD}"
    ]
    prompt = _prompt(case).splitlines()
    assert _declined_line("\n".join(prompt)) == []
    end = prompt.index("</pending_action>")
    assert f"ACTION_ID: {offer.action_id}" in prompt[:end]
    assert prompt[end - 2].startswith("MILESTONE_TO_SET: mitigation_accepted")
    assert prompt[end - 1].startswith("IF_UNAVAILABLE: ")  # #3425
    assert prompt[end + 1] == (
        "HELD WITH THE REVISION: turn 5: relief declined; turn 6: "
        "mitigation_accepted. Not on the record. They are decided in this order "
        "when the user answers the revised statement. Do not send them again."
    )


async def test_the_notice_keeps_the_solutions_clause_and_names_a_disposition():
    steps = [((_workaround,), A | {"mitigation_disposition": "declared_stable"})]
    _engine_, _case, (meta,) = await _hold(_offers(), steps)
    assert [ln for ln in _feedback(meta).splitlines() if "held" in ln] == [
        "SYSTEM: mitigation_accepted, mitigation_disposition declared_stable "
        f"{_HELD} The solutions this response proposed are held until the user "
        "confirms the revised problem statement, then applied under the same "
        "gates as any proposal (a permanent fix still needs an established "
        "cause). Do not re-propose them."
    ]


async def test_the_line_names_no_turn_for_an_offer_minted_after_the_decline():
    """D4: a replay mints at the confirmation turn (S6), so the offer's turn
    is named only when it is not after the decline's."""
    engine, case, _metas = await _hold(*S["S6"])
    await _confirm(engine, case, 8)
    assert relief_declined_line(case) == (
        "RELIEF DECLINED: the user declined relief at turn 7, the relief "
        "offered: drain the primary and serve reads from cache"
    )


# ---------------------------------------------------------------------------
# Ends without a replay
# ---------------------------------------------------------------------------


async def _end(engine, case, how: str) -> tuple:
    """End the hold by ``how``: the revision declined or the menu close through
    ``process_turn``, the REST close through ``CaseService.close_case``, the
    route's one call. Returns the case and the end turn's notices."""
    case.current_turn += 1
    if how == "rest":
        repository = InMemoryCaseRepository()
        service = CaseService(
            repository,
            team_service=_Teams({"t1": {CREATOR, DRIVER}}),
            share_repository=_Shares({CASE_ID: {"t1"}}, []),
            account_reader=_Accounts(),
        )
        set_current_enterprise_id(ENTERPRISE)
        try:
            return await _close((service, repository), case), ""
        finally:
            set_current_enterprise_id(STANDALONE_ENTERPRISE_ID)
    await engine.process_turn(
        case=case,
        user_message="no" if how == "decline" else "",
        redaction_ctx=None,
        **(
            {}
            if how == "decline"
            else {
                "intent_type": "status_transition",
                "intent_data": {"to_state": "closed"},
            }
        ),
    )
    assert pending_revision(case) is None, "premise: the revision is answered"
    return case, "\n".join(case.turn_history[-1].system_notices)


_ENDS = ["decline", "menu", "rest"]


@pytest.mark.parametrize("how", _ENDS)
async def test_a_held_decline_rejects_the_pre_hold_offer_at_its_own_turn(how):
    engine, case, _metas = await _hold(_offers(_m0), [((), N), ((), D)])
    (offer,) = _mitigations(case)
    offer.commands = ["kubectl patch svc orders --replica"]
    case.solutions = [
        Solution(
            solution_type=SolutionType.WORKAROUND,
            title="Fix: route orders",
            immediate_action=_OFFER,
            commands=offer.commands,
        )
    ]
    case, _notices = await _end(engine, case, how)

    (offer,) = _mitigations(case)
    assert (offer.state, offer.declined_in_turn) == ("rejected", 5)
    assert case.progress.relief_declined_in_turn == 5
    assert not has_actionable_solution(case)
    if how == "rest":
        report = await ReportGenerationService()._generate_closure_summary(case, {})
        assert _OFFER not in report


@pytest.mark.parametrize("how", _ENDS)
@pytest.mark.parametrize("name", ["S1", "S3", "S7", "S13"])
async def test_held_answers_end_as_live_without_a_replay(name, how):
    """A bare acceptance of a pre-hold offer registers at its own turn, and a
    decline and an acceptance keep their order."""
    live = await _live(*S[name])
    engine, case, _metas = await _hold(*S[name])
    case, _notices = await _end(engine, case, how)
    assert _rec(case) == _rec(live)


@pytest.mark.parametrize("how", ["decline", "menu"])
@pytest.mark.parametrize("pre", [_m0, _dg])
async def test_an_answer_held_after_a_discarded_workaround_is_not_recorded(pre, how):
    """The menu close's line is read after its card is declined (#3343)."""
    engine, case, _metas = await _hold(
        _offers(pre), [((), N), ((_workaround,), N), ((), A)]
    )
    before = _rec(case)
    case, notices = await _end(engine, case, how)
    if how == "menu":
        case.current_turn += 1
        await engine.process_turn(case=case, user_message="no", redaction_ctx=None)
        notices = "\n".join(case.turn_history[-1].system_notices)

    assert _rec(case) == before
    assert (
        "SYSTEM: mitigation_accepted from turn 6 not recorded: held with a "
        "workaround that was discarded with the revision. Send it again if it "
        "still holds."
    ) in notices


async def test_the_discard_note_does_not_ask_to_re_send_a_declined_workaround():
    """Change 8: R5 with the revision declined."""
    engine, case, _metas = await _hold(*S["R5"])
    case, notices = await _end(engine, case, "decline")

    assert case.progress.relief_declined_in_turn == 5
    (note,) = [n for n in notices.splitlines() if "declined the revised" in n]
    assert "proposed solution(s)" not in note
    assert note.endswith(
        "The user declined relief at turn 5: do not re-send the workaround(s) "
        "held before it."
    )


@pytest.mark.parametrize("how", ["decline", "menu", "rest"])
async def test_the_3b_close_offer_stands_down_when_the_hold_ends_for_a_close(
    how,
):
    """A held declaration settles the mitigation; on an RCA-infeasible case
    that opens a close offer (3B). It stands down for a close: the menu
    close's intent opens the user's own offer, which stands when the user
    declines it, and the REST close runs as it would; the revision decline
    opens it (the control)."""
    engine, case, _metas = await _hold(
        _accepted_record, [((), N), ((), {"mitigation_disposition": "declared_stable"})]
    )
    case.problem_verification.rca_infeasible = True
    case.problem_verification.rca_infeasible_rationale = "black-box vendor API"
    case, _notices = await _end(engine, case, how)
    if how == "menu":
        assert case.offer_record.open.basis == OfferBasis.MENU
        case.current_turn += 1
        await engine.process_turn(case=case, user_message="no", redaction_ctx=None)
        assert (case.state, case.offer_record.open) == (CaseState.INVESTIGATING, None)

    assert case.progress.mitigation.disposition == "declared_stable"
    bases = [e.basis for e in case.offer_record.answers] + [
        o.basis for o in [case.offer_record.open] if o is not None
    ]
    assert (OfferBasis.RCA_INFEASIBLE in bases) is (how == "decline")


async def test_a_dropped_bundle_keeps_its_decline_in_order():
    """S2 with a stale shape in the decline's bundle: the replay drops the
    bundle and applies its decline at its place in the order. The dropped
    entry's type is still read: no workaround was discarded."""
    steps = [((), N), ((_config_change,), D), ((_workaround,), A)]
    live = await _live(_offers(_m0), steps)
    engine, case, _metas = await _hold(_offers(_m0), steps)
    pending_revision(case).staged[1].updates["solutions_to_add"][0]["risks"] = []
    meta: dict = {}
    case.current_turn = 7
    await confirm_revision(engine.responses, case, meta, via=AnswerVia.CLICK)
    assert meta["validation_repairs"] == [
        "Staged cause work from turn 5 could not be replayed"
    ]
    assert _rec(case) == _rec(live)


async def test_a_bare_verification_on_a_hold_is_held_and_the_outcome_still_waits():
    """Change 10: the gate no longer sees mitigation_verified while a revision
    is open; the outcome record still reads the hold (``revision_pending``)."""
    engine, case, metas = await _hold(_attempted, [((), N), ((), V)])
    assert "mitigation_verified was not recorded" not in _feedback(metas[1])
    assert f"SYSTEM: mitigation_verified {_HELD}" in _feedback(metas[1])
    refusal = case.progress.outcome.mitigation.refusal_reason
    assert refusal == MitigationRefusalReason.REVISION_PENDING


# ---------------------------------------------------------------------------
# The PR #3342 review
# ---------------------------------------------------------------------------


def _unreadable(case):
    """The decline's bundle (turn 5) also holds a value the schema refuses."""
    pending_revision(case).staged[1].updates["milestones"]["mitigation_accepted"] = "x"


async def test_an_unreadable_answer_at_the_decline_costs_that_answer_alone():
    engine, case, _metas = await _hold(_offers(_m0), [((), N), ((), D | A)])
    _unreadable(case)
    case, _notices = await _end(engine, case, "decline")
    assert _rec(case)["offers"][0][2:4] == ("rejected", 5)
    assert case.progress.relief_declined_in_turn == 5
    assert case.turn_history[-1].validation_repairs == [
        "Held mitigation_accepted from turn 5 could not be read"
    ]


async def test_an_unreadable_answer_in_a_dropped_bundle_costs_that_answer_alone():
    engine, case, _metas = await _hold(_offers(_m0), [((), N), ((), D | A)])
    _unreadable(case)
    meta: dict = {}
    case.current_turn = 6
    await confirm_revision(engine.responses, case, meta, via=AnswerVia.CLICK)
    assert case.progress.relief_declined_in_turn == 5
    assert meta["validation_repairs"] == [
        "Staged cause work from turn 5 could not be replayed",
        "Held mitigation_accepted from turn 5 could not be read",
    ]


async def test_a_held_acceptance_on_a_problem_found_never_present_is_refused():
    """The same answer on a live turn on a false-alarm finding registers
    nothing; held over a revision the user declines, it registers nothing
    either. The decline beside it records on both."""

    def _found_never_present():
        engine, case = revision._engine(), revision._case(ProblemStatus.VERIFIED)
        case.proposed_actions.append(_m0())
        case.progress.problem_status = ProblemStatus.INVALIDATED
        return engine, case

    engine, live = _found_never_present()
    live.current_turn = 5
    await revision._apply(engine, live, _DSU(milestones=MilestoneUpdates(**D, **A)))

    engine, case = _found_never_present()
    await revision._apply(engine, case, revision._revision_turn_with_cause_work())
    assert pending_revision(case).prior_status == ProblemStatus.INVALIDATED
    case.current_turn = 5
    await revision._apply(engine, case, _DSU(milestones=MilestoneUpdates(**D, **A)))
    meta: dict = {}
    case.current_turn = 6
    apply_held_relief_all(case, decline_revision(case, via=AnswerVia.CLICK), meta)

    assert case.progress.problem_status == ProblemStatus.INVALIDATED
    assert _rec(case) == _rec(live)
    assert case.progress.relief_declined_in_turn == 5
    assert [(e["code"], e["params"]) for e in meta[DECISIONS_KEY]] == [
        (
            NoticeCode.SIGNALS_ON_INVALIDATED_PROBLEM,
            {"signals": ["mitigation_accepted"]},
        )
    ]


@pytest.mark.parametrize("answer", [A, D | A], ids=["accepted", "declined"])
async def test_the_replay_discards_an_answer_held_after_a_dropped_workaround(answer):
    """A dropped bundle held a workaround: the acceptance a later bundle holds
    may name it, so it is not recorded and the pre-hold offer stays pending.
    A decline beside it is."""
    steps = [((), N), ((_workaround,), N), ((), answer)]
    engine, case, _metas = await _hold(_offers(_m0), steps)
    pending_revision(case).staged[1].updates["solutions_to_add"][0][
        "solution_type"
    ] = "x"
    meta: dict = {}
    case.current_turn = 7
    await confirm_revision(engine.responses, case, meta, via=AnswerVia.CLICK)

    (offer,) = _mitigations(case)
    assert offer.state == ("rejected" if answer is not A else "pending")
    assert case.progress.relief_declined_in_turn == (6 if answer is not A else None)
    assert case.progress.mitigation is None or not case.progress.mitigation.accepted
    assert (
        "SYSTEM: mitigation_accepted from turn 6 not recorded: held with a "
        "workaround that was discarded with the revision. Send it again if it "
        "still holds."
    ) in _feedback(meta)


async def test_a_held_verification_reads_a_bound_row_recorded_after_it():
    """Invariant 2, as amended: the verification held at 5 is decided at the
    replay on the rows then on record, a bound relief recorded at 6 among
    them, and dated at 5."""
    engine, case, _metas = await _hold(_attempted, [((), N), ((), V)])
    case.current_turn = 6
    shown = pending_revision(case).evidence_ids[0]
    await revision._apply(engine, case, _DSU(evidence_to_add=[_relief(case, 6, shown)]))
    assert not case.progress.mitigation.verified, "premise: the hold wrote nothing"
    await _confirm(engine, case, 7)
    record = case.progress.mitigation
    assert (record.verified, record.completed_at_turn) == (True, 5)
