"""The fixed text of a model call on a case that holds nothing (#3709).

``texts()``: each prompt variant, tool message, reply schema and tool definition. The
size ledger counts them, the named-things check reads them, and
``scripts/compare_prompt_renders.py`` writes them for two commits. ``focus_texts()``:
the focus text of a case in each state that selects one, for the check alone.
``requests()``: the size of each request, for the rule on when it is read again.

Not held here: text that only what a case holds brings in. That is the engine's notes
and feedback, the notes beside the causal graph, the evidence, the needs and the fix's
checks, and the runbook blocks.

``python -m tests.unit.core.investigation.prompts.prompt_variants DIR`` writes each of
``texts()`` to a file in DIR, and their sizes to ``tokens.json``. With ``--ledger`` for
DIR it writes the sizes to ``prompt_ledger.json``.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from freezegun import freeze_time

from faultmaven.container.providers.services import _create_investigation_tools
from faultmaven.core.investigation.milestone_engine.affordances import (
    _schema_prompt_instruction,
)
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
from faultmaven.modules.case.contracts import (
    CaseState,
    EvidenceCategory,
    MitigationRecord,
)
from faultmaven.utils.schema_converter import pydantic_to_openai_tools
from tests.case_builders import inquiry_case, investigating_case
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN, NO_TOOLS
from tests.unit.core.investigation.prompts import evidence_fill_cases_3683 as cases
from tests.unit.core.investigation.prompts import prompt_state_cases_2811 as states
from tests.unit.core.investigation.prompts import (
    test_prompt_tools_are_given_tools_1934 as matrix,
)
from tests.unit.core.investigation.test_why_bar_and_hypothesis_cue_3048 import (
    _case as _cue_case,
)
from tests.unit.core.investigation.test_why_bar_and_hypothesis_cue_3048 import (
    _row as _cue_row,
)

LEDGER = cases.HERE / "prompt_ledger.json"
#: Each request's size when its text was last read in full, written by hand.
READS = cases.HERE / "prompt_reads.json"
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


def tool_message(stage: str, given=DEFAULT_GIVEN) -> str:
    return _build_da_system_instruction(
        sorted(given), SCHEMAS[stage].__name__, terminal=stage == "terminal"
    )


def _terminal_tools() -> frozenset[str]:
    return DEFAULT_GIVEN & TERMINAL_QA_TOOLS


@contextmanager
def _same_each_time():
    with (
        freeze_time(cases.NOW),
        patch.object(fence, "mint_token", lambda: cases.TOKEN),
        patch.object(fallback, "mint_token", lambda: cases.TOKEN),
    ):
        yield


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
    with _same_each_time():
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


#: A case the prompt's focus text is for, by the state that selects it. Each of these
#: states can stand in every investigating stage.
_FOCUS_IN_EVERY_STAGE = {
    "a revised statement": "P:revision_hypotheses",
    "a false alarm": "N:invalidated",
    "a false alarm, its close declined": "P:false_alarm_declined",
    "the resolution just declined": "offer_answered_at_0b",
    "the resolution declined earlier": "P:declined_earlier",
    "the resolution declined, an offer open": "P:declined_offer_open",
    "the resolution declined, a check open": "N:held_pending_declined",
    "no row showed the problem": "P:stale",
}
#: And these in DIAGNOSIS only.
_FOCUS_IN_DIAGNOSIS = {
    "symptom": "gate_one",
    "cause": "offer_answered_at_0b",
    "cause, seen some time ago": "P:stale",
    "solution": "hypothesis_action",
    "fix proposed": "R:fix_failed",
    "no hypothesis stands": None,
}


def focus_cases() -> dict[tuple[str, str], object]:
    """A case for each focus text, by the stage whose schema it is sent with."""

    def built(name):
        return asyncio.run(states.build(name))

    found = {("cause", state): name for state, name in _FOCUS_IN_DIAGNOSIS.items()}
    found = {key: built(name) for key, name in found.items() if name}
    row = _cue_row(EvidenceCategory.CAUSAL_EVIDENCE)
    found["cause", "no hypothesis stands"] = _cue_case(rows=[row])
    for state, name in _FOCUS_IN_EVERY_STAGE.items():
        for stage in ("cause", "mitigation", "treatment"):
            a_case = found[stage, state] = built(name)
            a_case.progress.solution_accepted = stage == "treatment"
            a_case.progress.mitigation = (
                MitigationRecord(proposed_at_turn=1, accepted=True)
                if stage == "mitigation"
                else None
            )
    return found


def focus_texts() -> dict[tuple[str, str], str]:
    return {
        key: states.render(a_case)["focus"] for key, a_case in focus_cases().items()
    }


# --- What one request carries -------------------------------------------------

#: The requests whose fixed text is read as one: the stage of the schema, and the
#: prompt's rows in ``texts()``. Rows together differ by a few words or none.
REQUESTS = {
    "inquiry": ("inquiry", ["inquiry/" + mode for mode in cases.MODES[:3]]),
    "inquiry, about FaultMaven": ("inquiry", ["inquiry/agent_meta"]),
    **{
        stage: (stage, [f"{stage}/triage", f"{stage}/directed_analysis"])
        for stage in cases.STAGES[1:]
    },
    **{
        f"{name}, {asked}": (stages[0], [f"{stage}/{mode}" for stage in stages])
        for name, stages in {
            "diagnosis": ("symptom", "cause"),
            "mitigation": ("mitigation",),
            "treatment": ("treatment",),
        }.items()
        for asked, mode in {
            "a knowledge question": "knowledge_query",
            "about FaultMaven": "agent_meta",
        }.items()
    },
    **{
        f"fallback, {stage}": (stage, [f"fallback/{stage}"])
        for stage in ("inquiry", "symptom", "mitigation", "treatment")
    },
    "fallback, ended": ("terminal", ["fallback/resolved", "fallback/closed"]),
    "terminal": ("terminal", ["terminal/resolved", "terminal/closed"]),
}


def _prompt(row: str, given, **carried) -> str:
    kind, _, of = row.partition("/")
    if kind in cases.STAGES:
        tools = "carried" if carried else "default"
        return cases.fixed_prompt(kind, of, tools, given, **carried)
    with _same_each_time():
        a_case = cases.fixed_case(of) if of in cases.STAGES else _case_in(CaseState(of))
        build = (
            get_prompt_for_case
            if kind == "terminal"
            else fallback.get_fallback_prompt_for_case
        )
        return build(a_case, "What next?", given_tools=given)


def requests() -> dict[str, dict[str, int]]:
    """The size of each request with every tool there is, in each form it is sent:
    with tools; only to gather; and without tools, the schema in the prompt, as the
    answer after gathering and a model without tool calls are asked."""
    # Here, because the script also renders commits that do not have it.
    from faultmaven.utils.schema_converter import response_schema

    definitions = _tool_definitions()
    finish = definitions.pop(FINISH_GATHERING_TOOL)
    every = frozenset(definitions)
    found = {}
    for name, (stage, rows) in REQUESTS.items():
        ended, model = stage == "terminal", SCHEMAS[stage]
        given = every & TERMINAL_QA_TOOLS if ended else every
        offered = [definitions[tool] for tool in sorted(given)]
        schema = _compact(pydantic_to_openai_tools(model)[0])
        gathers = _build_da_system_instruction(
            sorted(given), FINISH_GATHERING_TOOL, gathering=True
        )
        in_prompt = _schema_prompt_instruction(response_schema(model))
        beside = {
            "with tools": [tool_message(stage, given), schema, *offered],
            **({} if ended else {"gathering": [gathers, finish, *offered]}),
            "without tools": [in_prompt],
        }
        sizes = found[name] = {}
        for form, parts in beside.items():
            bare = form == "without tools"
            carried = {"observation_tokens": 1000} if bare else {}
            prompts = [_prompt(r, NO_TOOLS if bare else given, **carried) for r in rows]
            sizes[form] = max(map(cases.count, prompts)) + sum(map(cases.count, parts))
    return found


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
        LEDGER.write_text(json.dumps(counts(), indent=1) + "\n")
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
