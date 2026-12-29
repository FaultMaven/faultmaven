"""The rule on what a check can show renders on every investigating turn that
reasons about evidence (#3597).

FaultMaven asked for a plain HTTP request to a port that speaks another
protocol, then read its failure as a fault. No prompt text said that a check
a healthy target fails too is evidence of nothing. These tests pin that the
rule is rendered, once, where it applies. They do not show that a model
follows it.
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
    "as a fault, work out what a healthy target would return. A check that fails "
    "there too (an HTTP request to a non-HTTP port) counts neither for nor against "
    "a cause. The operation the user reported failing, run again, shows whether "
    "the problem remains."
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


@pytest.mark.parametrize("tools", sorted(_TOOLS))
@pytest.mark.parametrize("mode", ["knowledge_query", "agent_meta"])
def test_a_turn_that_waives_the_block_does_not_state_it(monkeypatch, mode, tools):
    prompt = _prompt(monkeypatch, "diagnosis", _TOOLS[tools], mode)
    assert "What a check can show" not in prompt
