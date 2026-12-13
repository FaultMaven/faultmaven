"""The symptom-verification procedure renders where the symptom is not
verified (#3405).

It left DIAGNOSIS's cached stage instructions, where it read on every
DIAGNOSIS turn, for the per-turn tail. There it follows the focus line on a
DIAGNOSIS turn whose record does not show the symptom verified: Zone 1, and
the two problem holds, whose way out is a re-verified symptom. A verified
turn never carries it, and no other stage or processing mode did on main.
"""

from __future__ import annotations

import pytest

from faultmaven.config.settings import get_settings
from faultmaven.core.investigation.prompts.templates.assembly import (
    get_prompt_for_case,
)
from faultmaven.core.investigation.prompts.templates.diagnosis import (
    zone_1_procedure,
)
from faultmaven.infrastructure.llm.prompt_cache import CACHE_BOUNDARY
from faultmaven.modules.case.contracts import MitigationRecord, ProblemStatus
from tests.case_builders import investigating_case
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN

_HEADING = "VERIFYING THE SYMPTOM (Zone 1)"


def _prompt(monkeypatch, status, *, stage="diagnosis", mode=None, tools=DEFAULT_GIVEN):
    monkeypatch.setattr(get_settings().model_context, "prompt_target_tokens", 10**6)
    case = investigating_case(statement="Checkout requests fail", current_turn=2)
    case.progress.problem_status = status
    if stage == "mitigation":
        case.progress.mitigation = MitigationRecord(proposed_at_turn=1, accepted=True)
    elif stage == "treatment":
        case.progress.solution_accepted = True
    assert case.current_stage.value == stage, "premise"
    prompt = get_prompt_for_case(
        case, "what next?", given_tools=tools, processing_mode=mode
    )
    assert CACHE_BOUNDARY in prompt, "premise: the main template"
    return prompt


@pytest.mark.parametrize(
    "status",
    [
        ProblemStatus.UNVERIFIED,
        ProblemStatus.REVISION_PENDING,
        ProblemStatus.INVALIDATED,
    ],
)
@pytest.mark.parametrize("tools", [frozenset(), DEFAULT_GIVEN], ids=["none", "default"])
def test_an_unverified_diagnosis_turn_carries_it_once_in_the_tail(
    monkeypatch, status, tools
):
    prompt = _prompt(monkeypatch, status, tools=tools)
    prefix, tail = prompt.split(CACHE_BOUNDARY, 1)

    assert tail.count(zone_1_procedure(tools)) == 1
    assert _HEADING not in prefix


def test_a_verified_diagnosis_turn_does_not_carry_it(monkeypatch):
    assert _HEADING not in _prompt(monkeypatch, ProblemStatus.VERIFIED)


@pytest.mark.parametrize("stage", ["mitigation", "treatment"])
@pytest.mark.parametrize(
    "status", [ProblemStatus.REVISION_PENDING, ProblemStatus.INVALIDATED]
)
def test_a_hold_at_a_later_stage_does_not_carry_it(monkeypatch, stage, status):
    """Main showed it in DIAGNOSIS's stage instructions only."""
    assert _HEADING not in _prompt(monkeypatch, status, stage=stage)


@pytest.mark.parametrize("mode", ["knowledge_query", "agent_meta"])
def test_a_mode_turn_does_not_carry_it(monkeypatch, mode):
    """These modes skip stage dispatch, so main never showed it on them."""
    assert _HEADING not in _prompt(monkeypatch, ProblemStatus.UNVERIFIED, mode=mode)
