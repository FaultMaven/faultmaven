"""Two refusals the same response's step 2c can overtake, rendered after the
record (#3468): the false-alarm withdrawal's (``WITHDRAWAL_REFUSED``) and the
user's hypothesis action held under a false alarm
(``HYPOTHESIS_ACTION_HELD``). No notice from either states a problem status
the turn's record does not hold. The texts pinned as ``main``'s were read off
``origin/main`` ``24a0bcb3d``. No live LLM: the engine's generator is stubbed.
"""

import pytest

from faultmaven.core.investigation.narration.codes import NoticeCode
from faultmaven.core.investigation.narration.notices import render_notice
from faultmaven.core.investigation.problem_status import invalidate_problem
from faultmaven.core.investigation.schemas import ProblemVerificationUpdate
from faultmaven.modules.case.contracts import (
    EvidenceCategory,
    Hypothesis,
    HypothesisCategory,
    HypothesisGenerationMode,
    HypothesisState,
    ProblemStatus,
)
from tests.unit.core.investigation.test_problem_statement_revision_and_false_alarm import (
    _DSU,
    _apply,
    _case,
    _engine,
    _evidence,
    _respond,
    _revision_update,
    _row,
    _with,
)

pytestmark = pytest.mark.unit

_REFUSED = "FALSE-ALARM WITHDRAWAL NOT ACCEPTED: "
# ``main``'s two texts.
_NONE_STANDS = _REFUSED + "no false-alarm finding stands."
_NO_BASIS = (
    _REFUSED + "say what the user said that disputes the finding (withdrawal_basis)."
)
_SAME_RESPONSE = (
    _REFUSED + "the same response also stated a false-alarm finding, which "
    "stands; withdraw it only on what the user says disputes it (withdrawal_basis)."
)
_HELD = "The user's hypothesis action was not applied: the reported problem "
_FOUND_NOT_PRESENT = _HELD + "was found not present."  # ``main``'s
_BEGAN = _HELD + "stood as not present when the turn began"


def _invalidated():
    case = _case()
    absent = _with(case, _evidence(EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE, "a"))
    invalidate_problem(case, evidence_ids=absent, basis="the alert misfired")
    return case


def _withdrawn(basis: str | None = None, **more) -> ProblemVerificationUpdate:
    return ProblemVerificationUpdate(
        invalidation_withdrawn=True, withdrawal_basis=basis, **more
    )


def _refusals(meta: dict) -> list[str]:
    return [n for n in meta["system_notices"] if n.startswith(_REFUSED)]


class TestWithdrawalRefused:
    async def test_a_withdrawal_beside_its_own_finding_states_the_finding(self):
        """(a) Kills a renderer reading its param alone: no finding stood when
        the withdrawal was read, and the record ends INVALIDATED."""
        engine, case = _engine(), _case()
        meta = await _apply(
            engine,
            case,
            _DSU(
                evidence_to_add=[_row(EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE, "a1")],
                verification_updates=_withdrawn(
                    problem_invalidated=True,
                    invalidation_evidence_ids=["new_index_0"],
                    invalidation_basis="no errors in the window",
                ),
            ),
        )
        assert case.progress.problem_status == ProblemStatus.INVALIDATED
        assert case.progress.outcome.problem.status == ProblemStatus.INVALIDATED
        assert _refusals(meta) == [_SAME_RESPONSE]

    async def test_a_withdrawal_with_no_finding_is_mains_text(self):
        """(b) Kills the same-response variant rendered whatever the record
        says, and a refusal no longer recorded."""
        engine, case = _engine(), _case()
        meta = await _apply(
            engine, case, _DSU(verification_updates=_withdrawn("the user disputes"))
        )
        assert case.progress.problem_status == ProblemStatus.UNVERIFIED
        assert _refusals(meta) == [_NONE_STANDS]

    async def test_a_basisless_withdrawal_of_a_standing_finding_asks_its_basis(self):
        """(c) Kills the same mutations as (b), and a renderer branching on the
        record alone (it would read the same-response variant here)."""
        engine, case = _engine(), _invalidated()
        meta = await _apply(engine, case, _DSU(verification_updates=_withdrawn()))
        assert case.progress.problem_status == ProblemStatus.INVALIDATED
        assert _refusals(meta) == [_NO_BASIS]

    async def test_a_finding_held_under_a_revision_still_lacks_its_basis(self):
        """(d) Kills a renderer branching on the record alone: the finding
        stood, and the record ends REVISION_PENDING, where it would read "no
        false-alarm finding stands"."""
        engine, case = _engine(), _invalidated()
        revision = _revision_update("new_index_0")
        meta = await _apply(
            engine,
            case,
            _DSU(
                evidence_to_add=[_row(EvidenceCategory.SYMPTOM_EVIDENCE, "s1")],
                verification_updates=_withdrawn(
                    revised_problem_statement=revision.revised_problem_statement,
                    revision_evidence_ids=revision.revision_evidence_ids,
                    revision_basis=revision.revision_basis,
                ),
            ),
        )
        assert case.progress.outcome.problem.status == ProblemStatus.REVISION_PENDING
        assert _refusals(meta) == [_NO_BASIS]


_HYP = "hyp_0000000000aa"


async def _hypothesis_action(update: ProblemVerificationUpdate | None, *rows):
    """A hypothesis action on a false alarm standing at turn start, the
    response carrying ``update``; returns the case and the turn's notices."""
    engine, case = _engine(), _invalidated()
    case.hypotheses[_HYP] = Hypothesis(
        hypothesis_id=_HYP,
        statement="the orders pool is capped",
        category=HypothesisCategory.DATABASE,
        state=HypothesisState.ACTIVE,
        generation_mode=HypothesisGenerationMode.OPPORTUNISTIC,
        rationale="r",
        generated_at_turn=2,
    )
    _respond(engine, _DSU(evidence_to_add=list(rows), verification_updates=update))
    await engine.process_turn(
        case=case,
        user_message="",
        intent_type="hypothesis_action",
        intent_data={"hypothesis_id": _HYP, "action": "validate"},
        redaction_ctx=None,
    )
    # The action stays unapplied whatever the response did.
    assert case.hypotheses[_HYP].state == HypothesisState.ACTIVE
    notices = case.turn_history[-1].system_notices
    return case, [n for n in notices if n.startswith(_HELD)]


class TestHypothesisActionHeld:
    async def test_a_finding_kept_is_mains_text(self):
        """(e) Kills a variant other than ``main``'s under INVALIDATED, and a
        refusal no longer recorded."""
        case, held = await _hypothesis_action(None)
        assert case.progress.problem_status == ProblemStatus.INVALIDATED
        assert held == [_FOUND_NOT_PRESENT]

    async def test_a_finding_the_response_withdrew_no_longer_stands(self):
        """(f) Kills a renderer reading no record: the same response withdrew
        the finding, and the record ends UNVERIFIED."""
        case, held = await _hypothesis_action(_withdrawn("the user has tickets"))
        assert case.progress.outcome.problem.status == ProblemStatus.UNVERIFIED
        assert held == [
            _BEGAN + ". That finding no longer stands; if the user still wants "
            "the action, ask them to send it again."
        ]

    async def test_a_finding_held_under_a_revision_is_not_asked_again(self):
        """(g) Kills a renderer reading no record, and the withdrawn variant
        under a revision: the finding is held, not gone."""
        case, held = await _hypothesis_action(
            _revision_update("new_index_0"),
            _row(EvidenceCategory.SYMPTOM_EVIDENCE, "s1"),
        )
        assert case.progress.outcome.problem.status == ProblemStatus.REVISION_PENDING
        assert held == [
            _BEGAN + ", and that finding is held while the revised statement "
            "awaits the user's answer."
        ]
        assert "send it again" not in held[0]

    async def test_a_revision_after_the_withdrawal_holds_no_finding(self):
        """(h) Kills a held variant read off REVISION_PENDING alone: the same
        response withdrew the finding, then revised the statement, so a
        decline restores UNVERIFIED and no finding is held."""
        revision = _revision_update("new_index_0")
        case, held = await _hypothesis_action(
            _withdrawn(
                "the user has tickets",
                revised_problem_statement=revision.revised_problem_statement,
                revision_evidence_ids=revision.revision_evidence_ids,
                revision_basis=revision.revision_basis,
            ),
            _row(EvidenceCategory.SYMPTOM_EVIDENCE, "s1"),
        )
        assert case.progress.outcome.problem.status == ProblemStatus.REVISION_PENDING
        assert case.problem_verification.invalidation is None
        assert held == [
            _BEGAN + ". That finding no longer stands; if the user still wants "
            "the action, ask them to send it again."
        ]


class TestNoOutcomeFallbacks:
    """With no record to read, each states only what held when it was
    decided. Kills a renderer that reads the outcome unguarded, and one that
    falls back on a present-tense status."""

    def test_the_withdrawal_refusal(self):
        stood = render_notice(NoticeCode.WITHDRAWAL_REFUSED, {"stood": True}, None, [])
        assert stood == [_NO_BASIS]
        (fallback,) = render_notice(
            NoticeCode.WITHDRAWAL_REFUSED, {"stood": False}, None, []
        )
        assert fallback == (
            _REFUSED + "no false-alarm finding stood when the withdrawal was read."
        )

    def test_the_hypothesis_action_held(self):
        held = render_notice(NoticeCode.HYPOTHESIS_ACTION_HELD, {}, None, [])
        assert held == [_BEGAN + "."]
