"""#3709: each adapter sends a reply schema without the title pydantic makes for
each property (the key, spelled as words), and with the titles of the classes.

The request is the one a turn makes: the schema as the tool loop's tool, and as the
single-shot answer's ``response_format``, forced tool or prompt text.
"""

from __future__ import annotations

import json
import re

import pytest

from faultmaven.core.investigation.milestone_engine.affordances import (
    _schema_prompt_instruction,
)
from faultmaven.core.investigation.milestone_engine.tool_messages import (
    _build_schema_tool,
)
from faultmaven.core.investigation.schemas import (
    InquiryResponse,
    InvestigationResponse_Diagnosis,
    InvestigationResponse_Mitigation,
    InvestigationResponse_Treatment,
    TerminalResponse,
)
from faultmaven.infrastructure.llm.structured_output_capability import (
    StructuredOutputMode,
)
from faultmaven.utils.schema_converter import response_schema
from tests.unit.infrastructure.llm.test_router_knobs_never_reach_a_provider import (
    _BY_LABEL,
    _LABELS,
    _TOOLS_ON_THE_WIRE,
    _direct,
    _provider,
)
from tests.utils import sockets_refused

pytestmark = [pytest.mark.unit, pytest.mark.llm]

MODELS = [
    InquiryResponse,
    InvestigationResponse_Diagnosis,
    InvestigationResponse_Mitigation,
    InvestigationResponse_Treatment,
    TerminalResponse,
]
_TITLE = re.compile(r'"title"\s*:\s*"([^"]*)"')


@pytest.fixture(autouse=True)
def _no_network():
    with sockets_refused():
        yield


def _titles(node) -> set[str]:
    """Every schema title in a request body, those in prompt text included."""
    if isinstance(node, str):
        return set(_TITLE.findall(node))
    if isinstance(node, list):
        return set().union(*map(_titles, node))
    if isinstance(node, dict):
        own = {node["title"]} if isinstance(node.get("title"), str) else set()
        return own.union(*map(_titles, node.values()))
    return set()


def _class_titles(model) -> set[str]:
    return {model.__name__, *model.model_json_schema().get("$defs", ())}


def _single_shot(provider, model) -> dict:
    """The request of ``generate_structured_output``'s non-tool path."""
    schema = response_schema(model)
    strategy = provider.get_structured_output_strategy(
        schema, provider.config.default_model
    )
    if strategy.mode == StructuredOutputMode.FUNCTION_CALLING:
        return {"tools": _build_schema_tool(model, provider), "tool_choice": "required"}
    told = strategy.include_schema_in_prompt
    return {
        "prompt": "What next?" + (_schema_prompt_instruction(schema) if told else ""),
        "response_format": strategy.response_format,
    }


@pytest.mark.parametrize("model", MODELS, ids=lambda model: model.__name__)
@pytest.mark.parametrize(
    "path, label",
    [("tool_loop", label) for label in sorted(_TOOLS_ON_THE_WIRE)]
    + [("single_shot", label) for label in _LABELS],
)
async def test_only_classes_have_a_title(mock_aiohttp_session, path, label, model):
    target = _BY_LABEL[label]
    provider = _provider(target)
    if path == "tool_loop":
        call = {
            "messages": [{"role": "user", "content": "What next?"}],
            "tools": _build_schema_tool(model, provider),
            "tool_choice": "auto",
        }
    else:
        call = _single_shot(provider, model)
    prompt = call.pop("prompt", "")
    call = {key: value for key, value in call.items() if value is not None}
    sent = await _direct(target, mock_aiohttp_session, prompt, call)
    body = json.loads(json.dumps(sent[-1]["json"]))

    # Not vacuous: the schema is in the request.
    assert "agent_response" in json.dumps(body)
    titles = _titles(body)
    assert titles - _class_titles(model) == set()
    # Gemini's tool dialect drops every title.
    assert bool(titles) is ((path, label) != ("tool_loop", "gemini"))
