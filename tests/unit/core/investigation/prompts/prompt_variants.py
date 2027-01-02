"""The texts model calls send on a case that holds nothing (#3709), for
``test_prompt_text_3709.py`` and ``scripts/compare_prompt_renders.py``.

``python -m tests.unit.core.investigation.prompts.prompt_variants DIR`` writes each of
``texts()`` to a file in DIR, and their sizes in tokens to ``tokens.json``.
"""

from __future__ import annotations

import json
import pathlib
import sys
from types import SimpleNamespace
from unittest.mock import patch

from freezegun import freeze_time

from faultmaven.container.providers.services import _create_investigation_tools
from faultmaven.core.investigation.milestone_engine.terminal_turns import (
    TERMINAL_QA_TOOLS,
)
from faultmaven.core.investigation.milestone_engine.tool_messages import (
    FINISH_GATHERING_TOOL,
    _build_da_system_instruction,
    _build_finish_gathering_tool,
)
from faultmaven.core.investigation.prompts import fence
from faultmaven.core.investigation.prompts.templates import fallback
from faultmaven.core.investigation.prompts.templates.assembly import (
    get_prompt_for_case,
)
from faultmaven.core.investigation.prompts.templates.investigation import (
    SAVE_BEFORE_ANSWERING,
    SCHEMA_INSTRUCTIONS,
)
from faultmaven.core.investigation.schemas import (
    InquiryResponse,
    InvestigationResponse_Diagnosis,
    InvestigationResponse_Mitigation,
    InvestigationResponse_Treatment,
    TerminalResponse,
)
from faultmaven.modules.case.contracts import CaseState
from faultmaven.utils.schema_converter import pydantic_to_openai_tools
from tests.case_builders import inquiry_case, investigating_case
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN, NO_TOOLS
from tests.unit.core.investigation.prompts import evidence_fill_cases_3683 as cases
from tests.unit.core.investigation.prompts import (
    test_prompt_tools_are_given_tools_1934 as matrix,
)

#: The reply schema each stage's calls send.
SCHEMAS = {
    "inquiry": InquiryResponse,
    "symptom": InvestigationResponse_Diagnosis,
    "cause": InvestigationResponse_Diagnosis,
    "mitigation": InvestigationResponse_Mitigation,
    "treatment": InvestigationResponse_Treatment,
    "terminal": TerminalResponse,
}


def _compact(sent) -> str:
    return json.dumps(sent, separators=(",", ":"), ensure_ascii=False)


def _tool_definitions() -> dict[str, str]:
    """The tools the loop can offer, those behind a flag included."""
    classes = {
        **matrix._DEFAULT_TOOLS,
        **matrix._ENTITY_TOOLS,
        **matrix._RECLASSIFY_TOOLS,
    }
    registry = _create_investigation_tools(
        SimpleNamespace(**{k: matrix._bare(c) for k, c in classes.items()}),
        knowledge_service=SimpleNamespace(
            admitted_generations=matrix.admit_every_parent
        ),
    )
    tools = [
        {"type": "function", "function": t.get_schema()}
        for t in registry.get_all_tools()
    ]
    return {
        tool["function"]["name"]: _compact(tool)
        for tool in tools + _build_finish_gathering_tool()
    }


def _case_in(state: CaseState):
    fields = {"case_id": "case_3683aaaaaaaa", "current_turn": 3}
    if state == CaseState.INQUIRY:
        return inquiry_case(**fields)
    a_case = investigating_case(**fields)
    if state == CaseState.INVESTIGATING:
        return a_case
    ended = "resolved_at" if state == CaseState.RESOLVED else "closed_at"
    return a_case.model_copy(update={"state": state, ended: cases.NOW})


def prompts() -> dict[str, dict[str, str]]:
    """The prompts by row (stage and mode, or template and case state) and tool set."""
    out = {
        f"{stage}/{mode}": {
            tools: cases.fixed_prompt(stage, mode, tools) for tools in cases.TOOL_SETS
        }
        for stage in cases.STAGES
        for mode in cases.MODES
    }
    with (
        freeze_time(cases.NOW),
        patch.object(fence, "mint_token", lambda: cases.TOKEN),
        patch.object(fallback, "mint_token", lambda: cases.TOKEN),
    ):
        for state in CaseState:
            ended = state in (CaseState.RESOLVED, CaseState.CLOSED)
            given = DEFAULT_GIVEN & TERMINAL_QA_TOOLS if ended else DEFAULT_GIVEN
            builds = {"fallback": fallback.get_fallback_prompt_for_case}
            if ended:
                builds["terminal"] = get_prompt_for_case
            for name, build in builds.items():
                out[f"{name}/{state.value}"] = {
                    tools: build(_case_in(state), "What next?", given_tools=given_tools)
                    for tools, given_tools in (("default", given), ("none", NO_TOOLS))
                }
    return out


def texts() -> dict[str, dict[str, str]]:
    """``prompts()``, and what is sent beside them or added to them."""
    return prompts() | {
        "tool message": {
            **{
                stage: _build_da_system_instruction(
                    sorted(
                        DEFAULT_GIVEN & TERMINAL_QA_TOOLS
                        if stage == "terminal"
                        else DEFAULT_GIVEN
                    ),
                    model.__name__,
                    terminal=stage == "terminal",
                )
                for stage, model in SCHEMAS.items()
            },
            "gathering": _build_da_system_instruction(
                sorted(DEFAULT_GIVEN), FINISH_GATHERING_TOOL, gathering=True
            ),
        },
        "added to a prompt": {
            "the answer after gathering": SAVE_BEFORE_ANSWERING,
            "a schema in the prompt": SCHEMA_INSTRUCTIONS,
        },
        "schema": {
            stage: _compact(pydantic_to_openai_tools(model)[0])
            for stage, model in SCHEMAS.items()
        },
        "tool definition": _tool_definitions(),
    }


def main(target: str) -> None:
    tokens = {}
    for row, columns in texts().items():
        for column, text in columns.items():
            name = f"{row}__{column}".replace("/", "_").replace(" ", "-")
            pathlib.Path(target, f"{name}.txt").write_text(text)
            tokens[name] = cases.count(text)
    pathlib.Path(target, "tokens.json").write_text(json.dumps(tokens, indent=1))


if __name__ == "__main__":
    from tests import offline_tiktoken

    offline_tiktoken.install()
    main(sys.argv[1])
