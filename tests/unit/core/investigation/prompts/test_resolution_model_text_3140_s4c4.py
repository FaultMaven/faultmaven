"""Pin 6's model half for ``ResolutionReason`` (#3140 S4c-4, rulings D1 and
D2): every member renders to the model as its value
(``RESOLUTION_MODEL_TEXT``), on one line after the legs and before the needs
of the ``<fix_verification>`` block, wherever the legs print. The label is
the one new model-facing string; ``missing`` is not printed. A member the map
lacks raises into the block's guard: the block is the declared omitted line,
counted.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from faultmaven.core.investigation.narration.fix_verification import (
    CLOSE_TAG,
    OMITTED,
    OPEN_TAG,
    READINESS_LABEL,
    CaseIdentity,
    content_by_id,
    render_fix_verification,
)
from faultmaven.core.investigation.narration.needs import NeedsView
from faultmaven.core.investigation.narration.prompt_state import RESOLUTION_MODEL_TEXT
from faultmaven.core.investigation.outcome import narration_outcome
from faultmaven.core.investigation.prompts.context_builder import (
    narration_fold as fold_module,
)
from faultmaven.core.investigation.prompts.context_builder.fix_verification_block import (
    build_fix_verification_block,
)
from faultmaven.core.investigation.prompts.templates.assembly import (
    RESOLVE_DECLINED_LINE,
)
from faultmaven.modules.case.contracts import (
    EvidenceCategory,
    ResolutionReason,
    ResolutionVerdict,
    WritePoint,
)
from tests.case_builders import with_declined_offer
from tests.unit.core.investigation.prompts.fix_verification_cases_2811 import build
from tests.unit.core.investigation.prompts.test_fix_verification_1906 import _prompt
from tests.unit.core.investigation.prompts.test_fix_verification_record_2811 import (
    _fresh,
)

pytestmark = pytest.mark.unit

_NEEDS_HEADER = "Outstanding symptom-verification needs"
_LEGS = "Resolution legs (RESOLVED needs both):"

#: The verdict readiness returns beside each member.
_VERDICT = {
    ResolutionReason.FALSE_ALARM: ResolutionVerdict.SUGGEST_CLOSE,
    ResolutionReason.PENDING_CHECK: ResolutionVerdict.NEEDS_INFO,
    ResolutionReason.CONFIRMED: ResolutionVerdict.READY,
    ResolutionReason.NOTHING_ON_RECORD: ResolutionVerdict.SUGGEST_CLOSE,
    ResolutionReason.FIX_OFF_CAUSE: ResolutionVerdict.NEEDS_INFO,
    ResolutionReason.FIX_FAILED: ResolutionVerdict.NEEDS_INFO,
    ResolutionReason.DOCUMENTATION_GAPS: ResolutionVerdict.NEEDS_INFO,
}


def _render(case, outcome=None) -> list[str]:
    outcome = narration_outcome(case) if outcome is None else outcome
    lines = render_fix_verification(
        outcome,
        CaseIdentity.of(case),
        lambda item_id: content_by_id(case, item_id),
        _fresh(case, outcome),
        lambda: NeedsView.of(case),
    )
    return [] if lines is None else list(lines)


def _readiness(lines: list[str]) -> str:
    """The readiness line, checked to sit between the legs and the needs."""
    (at,) = [i for i, line in enumerate(lines) if line.startswith(READINESS_LABEL)]
    assert lines[at - 1].startswith("  - problem: ")
    assert lines[at + 1].startswith(_NEEDS_HEADER)
    return lines[at]


# ---------------------------------------------------------------------------
# Every member, and the positive control
# ---------------------------------------------------------------------------


def test_every_resolution_reason_has_its_model_rendering():
    assert RESOLUTION_MODEL_TEXT == {r: r.value for r in ResolutionReason}


@pytest.mark.parametrize("reason", list(ResolutionReason))
async def test_each_reason_prints_its_values_on_a_treatment_record(reason):
    case = await build("N:held_pending")
    outcome = narration_outcome(case)
    resolution = outcome.resolution.model_copy(
        update={"reason": reason, "verdict": _VERDICT[reason]}
    )
    lines = _render(case, outcome.model_copy(update={"resolution": resolution}))
    assert _readiness(lines) == (
        f"{READINESS_LABEL} {_VERDICT[reason].value}, {reason.value}"
    )


@pytest.fixture
def failures(monkeypatch) -> list:
    counted: list = []
    monkeypatch.setattr(
        fold_module,
        "case_outcome_write_failures_total",
        SimpleNamespace(
            labels=lambda at: SimpleNamespace(inc=lambda: counted.append(at))
        ),
    )
    return counted


async def test_a_reason_without_a_rendering_omits_the_block_counted(
    monkeypatch, failures
):
    case = await build("N:invalidated")
    assert narration_outcome(case).resolution.reason == ResolutionReason.FALSE_ALARM
    assert build_fix_verification_block(case).startswith(OPEN_TAG), "premise"
    monkeypatch.delitem(RESOLUTION_MODEL_TEXT, ResolutionReason.FALSE_ALARM)
    assert build_fix_verification_block(case) == f"{OPEN_TAG}\n{OMITTED}\n{CLOSE_TAG}"
    assert failures == [WritePoint.NARRATION]


# ---------------------------------------------------------------------------
# The same-turn combinations
# ---------------------------------------------------------------------------


async def test_an_off_cause_reason_beside_the_failing_fix_leg():
    lines = _render(await build("R:off_cause_attempt"))
    readiness = _readiness(lines)
    assert readiness == f"{READINESS_LABEL} needs_info, fix_off_cause"
    previous = lines[lines.index(readiness) - 1]
    assert previous.startswith("  - problem: the latest fix was seen failing at turn")


async def test_a_false_alarm_in_treatment_beside_the_legs_and_the_held_mark():
    case = await build("N:invalidated")
    lines = _render(case)
    assert _LEGS in lines
    assert _readiness(lines) == f"{READINESS_LABEL} suggest_close, false_alarm"
    assert any("(holds the resolution offer until answered" in x for x in lines)


async def test_a_confirmed_resolution_under_a_standing_decline():
    case = await build("T:interception_seen_gone")
    with_declined_offer(case, kind="resolve", basis="backstop")
    assert narration_outcome(case).resolution.declined_stands, "premise"
    prompt = _prompt(case)
    assert RESOLVE_DECLINED_LINE in prompt
    assert f"\n{READINESS_LABEL} ready, confirmed\n{_NEEDS_HEADER}" in prompt


async def test_documentation_gaps_print_their_codes_and_not_missing():
    """``T:no_dated_fix`` with no symptom row on record: readiness asks for
    the check that showed the problem (``no_symptom_row``)."""
    case = await build("T:no_dated_fix")
    case.evidence = [
        e for e in case.evidence if e.category != EvidenceCategory.SYMPTOM_EVIDENCE
    ]
    case.problem_verification.verifying_evidence_ids = []
    resolution = narration_outcome(case).resolution
    block = "\n".join(_render(case))
    assert _readiness(block.splitlines()) == (
        f"{READINESS_LABEL} needs_info, documentation_gaps; "
        "gaps: problem_unrechecked, no_symptom_row"
    )
    # ``missing``'s user-addressed phrase is on the record, not in the block.
    assert "confirmation the problem is now resolved" in resolution.missing
    assert "confirmation the problem is now resolved" not in block


# ---------------------------------------------------------------------------
# The stages: the line prints exactly where the legs print
# ---------------------------------------------------------------------------


async def test_a_mitigation_dated_alone_prints_no_legs_and_no_line():
    lines = _render(await build("M:relieved"))
    assert lines[1].startswith("The engine's record of the mitigation")
    assert _LEGS not in lines
    assert not any(line.startswith(READINESS_LABEL) for line in lines)


async def test_a_mitigation_with_nothing_dated_shows_no_block():
    case = await build("M:relieved")
    outcome = narration_outcome(case).model_copy(
        update={"mitigation": None, "attempts": []}
    )
    assert _render(case, outcome) == []


async def test_treatment_with_no_attempts_prints_the_legs_and_the_line():
    lines = _render(await build("T:no_dated_fix"))
    assert "Fix attempts: none recorded" in lines
    assert _readiness(lines) == (
        f"{READINESS_LABEL} needs_info, documentation_gaps; gaps: problem_unrechecked"
    )
