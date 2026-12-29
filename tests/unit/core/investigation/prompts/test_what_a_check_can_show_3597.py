"""The rule on what a check can show renders on every investigating turn that
reasons about evidence (#3597).

FaultMaven asked for a plain HTTP request to a port that speaks another
protocol, then read its failure as a fault. No prompt text said that a failure
a healthy target would give too shows no fault. These tests pin that the rule
is rendered, once, where it applies. They do not show that a model follows it.
"""

from __future__ import annotations

import pytest

from faultmaven.config.settings import get_settings
from faultmaven.core.investigation.prompts.templates.assembly import (
    get_prompt_for_case,
)
from faultmaven.infrastructure.llm.prompt_cache import CACHE_BOUNDARY
from faultmaven.modules.case.contracts import MitigationRecord, ProblemStatus
from tests.case_builders import investigating_case
from tests.unit.core.investigation.prompts.test_template_size_pin import _TOOLS

_RULE = (
    "**What a check can show.** Before asking for a check, or reading its failure "
    "as a fault, work out what a healthy target would return. A failure it would "
    "give too (a reset, for HTTP sent to a non-HTTP port) shows no fault. "
    "Re-running what the user reported failing better tests whether the problem "
    "remains."
)
#: Shortened to make room for the rule; it must keep the freedom to answer.
_NO_EVIDENCE = (
    "With no relevant evidence, answer freely: comment, ask for data or suggest steps."
)


def _prompt(monkeypatch, stage: str, tools: frozenset, mode: str | None = None) -> str:
    """The rendered prompt with its line breaks folded, so a re-wrap passes."""
    monkeypatch.setattr(get_settings().model_context, "prompt_target_tokens", 10**6)
    case = investigating_case(statement="Checkout requests fail", current_turn=2)
    if stage == "diagnosis-verified":
        case.progress.problem_status = ProblemStatus.VERIFIED
    elif stage == "mitigation":
        case.progress.mitigation = MitigationRecord(proposed_at_turn=1, accepted=True)
    elif stage == "treatment":
        case.progress.solution_accepted = True
    assert case.current_stage.value == stage.split("-")[0], "premise: the stage"
    prompt = get_prompt_for_case(case, "hi", given_tools=tools, processing_mode=mode)
    assert CACHE_BOUNDARY in prompt, "premise: the main template, not the fallback"
    return " ".join(prompt.split())


@pytest.mark.parametrize("tools", sorted(_TOOLS))
@pytest.mark.parametrize(
    "stage", ["diagnosis", "diagnosis-verified", "mitigation", "treatment"]
)
def test_each_investigating_stage_states_the_rule_once(monkeypatch, stage, tools):
    assert _prompt(monkeypatch, stage, _TOOLS[tools]).count(_RULE) == 1


def test_with_no_evidence_the_model_may_still_answer_freely(monkeypatch):
    assert _prompt(monkeypatch, "diagnosis", frozenset()).count(_NO_EVIDENCE) == 1


@pytest.mark.parametrize("tools", sorted(_TOOLS))
@pytest.mark.parametrize("mode", ["knowledge_query", "agent_meta"])
def test_a_turn_that_waives_the_block_does_not_state_it(monkeypatch, mode, tools):
    prompt = _prompt(monkeypatch, "diagnosis", _TOOLS[tools], mode)
    assert "What a check can show" not in prompt
