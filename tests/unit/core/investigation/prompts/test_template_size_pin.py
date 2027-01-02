"""The investigating templates are pinned at their measured size.

The fixed template is what every turn sends before the case's own content,
and the prompt target is one jar: whatever the template takes, the case
loses. It grew from about 17.7k tokens (July, when #612 confirmed the 32k
target) to about 27.7k with no decision taken, until the case's own room
at the default was a few thousand tokens and a mid-length case reached the
starvation fallback within about 2k of the default (#3395 follow-up).

Each investigating rendering is pinned within a narrow band under a
ceiling, so growth fails here and becomes a decision, and a cut banks its
saving by lowering the ceiling. The reply schema sent beside the prompt
has a ceiling too (#3709). One inequality, read from the declared
defaults, ties the largest rendering to the room the case needs beside it.
The ceilings are absolute, not a ratio of the default: a ratio would hand
the template more room whenever the default rises.
"""

from __future__ import annotations

import json

import pytest
from freezegun import freeze_time

from faultmaven.config.settings import (
    ModelContextSettings,
    PromptBudgetSettings,
    get_settings,
)
from faultmaven.core.investigation.prompts.templates.assembly import (
    get_prompt_for_case,
)
from faultmaven.modules.case.contracts import (
    CauseState,
    MitigationRecord,
    ProblemStatus,
)
from faultmaven.utils.schema_converter import pydantic_to_openai_tools
from tests.case_builders import investigating_case
from tests.unit.core.investigation.prompts.prompt_variants import SCHEMAS

#: The default tools plus the entity and reclassify tools: the largest
#: rendering, so the one the inequality reads.
_EVERY_TOOL = frozenset(
    {
        "search_file",
        "deep_analysis",
        "kb_qa",
        "case_evidence_search",
        "vectorize_file",
        "web_search",
        "find_entity",
        "list_top_entities",
        "reclassify_evidence",
    }
)
_TOOLS = {"no-tools": frozenset(), "every-tool": _EVERY_TOOL}

#: Ceilings in tokens (``len // 4``): the sizes measured after #3709's cuts,
#: then raised about 123 for #3697's rule on when to name an output, and
#: MITIGATION's for the correction of the problem statement (#3734).
#: Lower one when a cut lands; raising one is the decision this file exists to
#: surface. DIAGNOSIS is pinned on a symptom-verified case too: Zone 1's
#: procedure renders in the per-turn tail only until the symptom is verified
#: (#3405), and the squeezed late turns are verified ones. MITIGATION and TREATMENT
#: are pinned with the cause identified (``-identified``) and not: their text ends
#: with the cause rules while cause work is live (#3711).
CEILINGS = {
    ("diagnosis", "no-tools"): 25_044,
    ("diagnosis", "every-tool"): 26_023,
    ("diagnosis-verified", "no-tools"): 24_536,
    ("diagnosis-verified", "every-tool"): 25_378,
    ("mitigation", "no-tools"): 20_235,
    ("mitigation", "every-tool"): 20_744,
    ("mitigation-identified", "no-tools"): 17_650,
    ("mitigation-identified", "every-tool"): 18_159,
    ("treatment", "no-tools"): 22_929,
    ("treatment", "every-tool"): 23_440,
    ("treatment-identified", "no-tools"): 20_344,
    ("treatment-identified", "every-tool"): 20_854,
}
#: The same for each reply schema, as the tool that is sent. Every investigating
#: stage sends the one of ``symptom`` (#3711).
SCHEMA_CEILINGS = {
    "inquiry": 2_346,
    "symptom": 12_416,
    "terminal": 931,
}
#: How far under its ceiling a rendering may sit before the ceiling must be
#: lowered to bank the cut.
_BAND = 150
#: What the case needs beside the largest rendering at the default target:
#: the worst stored turn's reserve (2,317 tokens measured over the dev
#: corpus) plus the standing facts reserved since #3413 (at most 836 tokens a
#: case on the dev and replay corpora), both rounded up: an upper bound, as
#: the two maxima need not fall on one turn. Conditional tail text a minimal
#: case does not render (up to about 104 tokens on stored cases) is inside it.
CASE_ROOM_NEEDED = 3_200


def _size(stage: str, tools: frozenset, monkeypatch) -> int:
    """The prompt for a minimal case at ``stage``, with the target lifted so
    the number is the template's size, never the fallback's."""
    monkeypatch.setattr(get_settings().model_context, "prompt_target_tokens", 10**6)
    case = investigating_case(statement="Checkout requests fail", current_turn=2)
    if stage == "diagnosis-verified":
        case.progress.problem_status = ProblemStatus.VERIFIED
        stage = "diagnosis"
    elif stage.endswith("-identified"):
        case.progress.cause_state = CauseState.IDENTIFIED
        stage = stage.removesuffix("-identified")
    if stage == "mitigation":
        case.progress.mitigation = MitigationRecord(proposed_at_turn=1, accepted=True)
    elif stage == "treatment":
        case.progress.solution_accepted = True
    assert case.current_stage.value == stage, "premise: the stage from the gates"
    with freeze_time("2026-01-01T00:00:00Z"):
        prompt = get_prompt_for_case(case, "hi", given_tools=tools)
    assert "CURRENT CASE" in prompt, "premise: the main template, not the fallback"
    return len(prompt) // 4


@pytest.mark.parametrize(
    "stage, tools", sorted(CEILINGS), ids=[f"{s}-{t}" for s, t in sorted(CEILINGS)]
)
def test_each_investigating_template_holds_its_measured_size(stage, tools, monkeypatch):
    size = _size(stage, _TOOLS[tools], monkeypatch)
    ceiling = CEILINGS[stage, tools]

    assert size <= ceiling, (
        f"{stage}/{tools} grew to {size} tokens, past its ceiling {ceiling}. "
        "Template growth comes out of the case's room at the default target: "
        "cut elsewhere, or raise the ceiling as a decision "
        "(prompt-token-budget-allocation.md §7)."
    )
    assert size >= ceiling - _BAND, (
        f"{stage}/{tools} shrank to {size} tokens: lower its ceiling to bank "
        "the cut."
    )


@pytest.mark.parametrize("stage", SCHEMA_CEILINGS)
def test_each_reply_schema_stays_under_its_ceiling(stage):
    size = len(json.dumps(pydantic_to_openai_tools(SCHEMAS[stage]))) // 4
    assert size <= SCHEMA_CEILINGS[stage], (
        f"The {stage} schema grew to {size} tokens, past its ceiling "
        f"{SCHEMA_CEILINGS[stage]}. Every turn of the stage sends it: cut "
        "elsewhere in it, or raise the ceiling as a decision."
    )


def test_the_default_target_leaves_the_case_its_room_beside_the_largest_template():
    """Read from the declared defaults, not the environment: the default
    target, less the margin, the starvation bar and the largest pinned
    rendering, must leave the room the worst stored turn's reserve needs."""
    target = ModelContextSettings.model_fields["prompt_target_tokens"].default
    budget = PromptBudgetSettings.model_fields
    margin = budget["overhead_margin_tokens"].default
    min_viable = budget["min_viable_tokens"].default

    room = target - margin - min_viable - max(CEILINGS.values())

    assert room >= CASE_ROOM_NEEDED, (
        f"At the default target the case has {room} tokens beside the largest "
        f"template, under the {CASE_ROOM_NEEDED} its worst stored reserve needs."
    )
