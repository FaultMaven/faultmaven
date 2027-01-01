"""Every fixed text a model call can carry, by the call that carries it (#3709).

Rendered on a case that holds nothing, so what a text says is not case data. The
size ledger counts these texts, the named-things check reads them, and
``scripts/compare_prompt_renders.py`` writes them for two commits.

``python -m tests.unit.core.investigation.prompts.prompt_variants DIR`` writes each
text to a file in DIR, and their sizes to ``tokens.json``. With ``--ledger`` for DIR it writes the counts to
``prompt_ledger.json`` and leaves the record of the last full read as it is.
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

LEDGER = cases.HERE / "prompt_ledger.json"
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
    """Each tool as the loop offers it, the ones behind a flag included."""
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


def tool_message(stage: str) -> str:
    return _build_da_system_instruction(
        sorted(DEFAULT_GIVEN), SCHEMAS[stage].__name__, terminal=stage == "terminal"
    )


def _terminal_tools() -> frozenset[str]:
    return DEFAULT_GIVEN & TERMINAL_QA_TOOLS


def texts() -> dict[str, dict[str, str]]:
    """Each text by its row and its column: what is sent, and the tools, the
    stage or the tool it is sent for."""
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
            sets = {
                "default": _terminal_tools() if ended else DEFAULT_GIVEN,
                "none": NO_TOOLS,
            }
            for name, build in {
                "fallback": fallback.get_fallback_prompt_for_case,
                **({"terminal": get_prompt_for_case} if ended else {}),
            }.items():
                out[f"{name}/{state.value}"] = {
                    tools: build(_case_in(state), "What next?", given_tools=given)
                    for tools, given in sets.items()
                }
    out["tool message"] = {
        stage: tool_message(stage) for stage in SCHEMAS if stage != "terminal"
    }
    out["tool message"]["gathering"] = _build_da_system_instruction(
        sorted(DEFAULT_GIVEN), FINISH_GATHERING_TOOL, gathering=True
    )
    out["tool message"]["terminal"] = _build_da_system_instruction(
        sorted(_terminal_tools()), TerminalResponse.__name__, terminal=True
    )
    out["added to a prompt"] = {
        "the answer after gathering": SAVE_BEFORE_ANSWERING,
        "a schema in the prompt": SCHEMA_INSTRUCTIONS,
    }
    out["schema"] = {
        stage: _compact(pydantic_to_openai_tools(model)[0])
        for stage, model in SCHEMAS.items()
    }
    out["tool definition"] = _tool_definitions()
    return out


def merged(items: dict) -> dict:
    """*items* with the names of equal values joined in one entry."""
    names: list[tuple[list[str], object]] = []
    for name, value in items.items():
        for known, held in names:
            if held == value:
                known.append(name)
                break
        else:
            names.append(([name], value))
    return {", ".join(known): value for known, value in names}


def counts() -> dict[str, dict[str, int]]:
    return {
        row: {column: cases.count(text) for column, text in merged(columns).items()}
        for row, columns in merged(texts()).items()
    }


def main(target: str) -> None:
    if target == "--ledger":
        ledger = json.loads(LEDGER.read_text())
        ledger["tokens"] = counts()
        LEDGER.write_text(json.dumps(ledger, indent=1) + "\n")
        return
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
