"""``check_readings`` opens the four investigating response schemas (#3597).

A model writes its structured response in the schema's order. With
``agent_response`` first, what a check supports was settled while the reply was
written, or after it. ``check_readings`` is the model's working on its checks,
sent as the first property so it is written before the reply. Nothing reads it:
a bad value costs only itself wherever the rest of the response can be read, and
no dump carries it.

What the order does to a model's answer needs a live model; these pin the order
and that the field costs nothing.
"""

import json
import sys
import traceback
from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.core.investigation import schemas
from faultmaven.core.investigation.llm_error_handler import LLMErrorHandler, RetryConfig
from faultmaven.core.investigation.milestone_engine.affordances import (
    _schema_prompt_instruction,
)
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.milestone_engine.generation import (
    STRUCTURED_OUTPUT_MAX_TOKENS,
    STRUCTURED_OUTPUT_MAX_TOKENS_CEILING,
)
from faultmaven.core.investigation.milestone_engine.response_synthesis import (
    is_agent_response_synthesized,
    state_drop_of,
)
from faultmaven.core.investigation.milestone_engine.structured_output import (
    _parse_schema_tool_call,
)
from faultmaven.core.investigation.schemas import (
    InquiryResponse,
    InvestigationResponse_Diagnosis,
    InvestigationResponse_General,
    InvestigationResponse_Mitigation,
    InvestigationResponse_Treatment,
    OpenCaseResponse,
    StateDrop,
    TerminalResponse,
)
from faultmaven.infrastructure.llm.providers import StopReason
from faultmaven.infrastructure.llm.providers.base import LLMResponse, ToolCall
from faultmaven.infrastructure.llm.structured_output_capability import (
    StructuredOutputCapability,
    create_strategy_for_capability,
)
from faultmaven.utils.schema_converter import (
    pydantic_to_openai_tools,
    pydantic_to_strict_openai_tools,
)
from faultmaven.utils.serialization import to_json_compatible
from tests.case_builders import investigating_case
from tests.model_content import disabled_redaction

pytestmark = pytest.mark.unit

INVESTIGATING = [
    InvestigationResponse_Diagnosis,
    InvestigationResponse_Mitigation,
    InvestigationResponse_Treatment,
    InvestigationResponse_General,
]
MARK = "zz-check-reading-mark"
READING = {
    "check": f"curl of the orders API with no token {MARK}",
    "healthy_result": f"401: the API wants a token {MARK}",
    "result": f"401, as in the run before the change {MARK}",
    "shows": f"The API answers; no fault is shown {MARK}",
}
JOURNAL = {"entry_type": "finding", "content": "The orders API answers 401."}
REPLY = {
    "agent_response": "The 401 shows the API is up. Run it again with a token.",
    "state_updates": {
        "milestones": {"symptom_verified": True},
        "journal_entries": [JOURNAL],
    },
}


# --- The order -----------------------------------------------------------------


def _prompt_text_schema(model) -> dict:
    text = _schema_prompt_instruction(model.model_json_schema())
    return json.loads(text.split("```json\n")[1].split("\n```")[0])


FORMS = {
    "json_schema": lambda m: m.model_json_schema(),
    "tool": lambda m: pydantic_to_openai_tools(m)[0]["function"]["parameters"],
    "strict": lambda m: pydantic_to_strict_openai_tools(m)[0]["function"]["parameters"],
    "prompt_text": _prompt_text_schema,
}


@pytest.mark.parametrize("model", INVESTIGATING)
@pytest.mark.parametrize("form", FORMS)
def test_a_provider_is_sent_the_field_first_and_the_reply_next(form, model):
    schema = FORMS[form](model)
    assert list(schema["properties"])[:2] == ["check_readings", "agent_response"]
    if form == "strict":
        assert schema["required"][:2] == ["check_readings", "agent_response"]


@pytest.mark.parametrize("model", [InquiryResponse, TerminalResponse, OpenCaseResponse])
def test_the_other_responses_do_not_carry_the_field(model):
    assert next(iter(model.model_json_schema()["properties"])) == "agent_response"
    assert "check_readings" not in model.model_fields


# --- A value costs nothing -----------------------------------------------------


def _parse(model, args, *, cut=False):
    call = ToolCall(
        id="c1",
        type="function",
        function={"name": model.__name__, "arguments": json.dumps(args)},
    )
    return _parse_schema_tool_call(call, model, cut=cut)


def _nested(levels) -> list:
    return json.loads("[" * levels + "]" * levels)


@pytest.mark.parametrize("model", INVESTIGATING)
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(None, id="null"),
        pytest.param(5, id="number"),
        pytest.param("The 401 is expected.", id="prose"),
        pytest.param(READING, id="object"),
        pytest.param([READING, 5], id="entry_not_an_object"),
        pytest.param([READING, {"check": "ping"}], id="entry_missing_texts"),
        pytest.param([{**READING, "shows": ["x"]}], id="entry_wrong_type"),
        pytest.param(
            [{**READING, "result": "x" * schemas._MAX_CHECK_READINGS_CHARS}],
            id="oversized",
        ),
        # What the body's own JSON parse would refuse, on any field.
        pytest.param([{**READING, "result": "bad \ud83d"}], id="lone_surrogate"),
        pytest.param(_nested(250), id="nested_past_the_validator"),
        pytest.param(_nested(600), id="nested_past_a_recursive_walk"),
    ],
)
def test_a_bad_value_is_read_as_null_and_costs_nothing(model, value):
    without = _parse(model, REPLY)
    parsed = _parse(model, {"check_readings": value, **REPLY})

    assert without.check_readings is None and parsed.check_readings is None
    assert parsed.model_dump() == without.model_dump()
    assert parsed.agent_response == REPLY["agent_response"]
    assert parsed.state_updates.milestones.symptom_verified is True
    assert state_drop_of(parsed) is None


def test_nesting_fails_the_response_only_where_the_body_does_not_parse():
    """Around the limit: the reply, or the error of ``json.loads`` on the body."""
    replies = 0
    limit = sys.getrecursionlimit()
    for levels in range(limit - 90, limit):
        body = {"check_readings": "@", **REPLY}
        text = json.dumps(body).replace('"@"', "[" * levels + "]" * levels)
        call = ToolCall(
            id="c1",
            type="function",
            function={"name": "InvestigationResponse_Diagnosis", "arguments": text},
        )
        try:
            parsed = _parse_schema_tool_call(call, InvestigationResponse_Diagnosis)
        except RecursionError as exc:
            frames = [f.name for f in traceback.extract_tb(exc.__traceback__)]
            assert "loads" in frames, f"{levels} levels: {frames}"
        else:
            replies += parsed.agent_response == REPLY["agent_response"]
    assert replies > 0


# --- The response's other fields leaked into it --------------------------------

LIST = json.dumps([READING])
MEMBERS = json.dumps(REPLY)[1:-1]
TAG = '<parameter name="{}">'
XML_REPLY = "</check_readings>\n" + TAG.format("agent_response") + "Leaked."
XML_STATE = TAG.format("state_updates") + json.dumps(REPLY["state_updates"])


@pytest.mark.parametrize("model", INVESTIGATING)
@pytest.mark.parametrize("end", ["", "}"], ids=["brace_outside", "brace_inside"])
@pytest.mark.parametrize("first", [LIST, "null", '{"a": 1}'])
def test_fields_leaked_as_json_members_are_given_back(model, end, first):
    parsed = _parse(model, {"check_readings": f"{first},{MEMBERS}{end}"})

    assert parsed.model_dump() == _parse(model, REPLY).model_dump()
    assert parsed.check_readings is None and state_drop_of(parsed) is None


@pytest.mark.parametrize("closer", ["", "</parameter>"])
def test_a_reply_leaked_as_one_parameter_is_given_back(closer):
    args = {"check_readings": LIST + XML_REPLY + closer}
    alone = _parse(InvestigationResponse_Diagnosis, args)
    args["state_updates"] = REPLY["state_updates"]
    beside = _parse(InvestigationResponse_Diagnosis, args)

    assert alone.agent_response == beside.agent_response == "Leaked."
    assert beside.state_updates.milestones.symptom_verified is True


def test_state_leaked_as_one_parameter_is_given_back():
    args = {"check_readings": LIST + "</check_readings>" + XML_STATE}
    parsed = _parse(
        InvestigationResponse_Diagnosis, {"agent_response": "Kept.", **args}
    )

    assert parsed.agent_response == "Kept." and state_drop_of(parsed) is None
    assert parsed.state_updates.milestones.symptom_verified is True


def test_a_leaked_field_never_replaces_one_already_there():
    leaked = {"agent_response": "Leaked.", "milestones": {"symptom_verified": False}}
    text = LIST + "," + json.dumps(leaked)[1:]
    parsed = _parse(InvestigationResponse_Diagnosis, {"check_readings": text, **REPLY})

    assert parsed.agent_response == REPLY["agent_response"]
    assert parsed.state_updates.milestones.symptom_verified is True


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(LIST + XML_REPLY + "</parameter>" + XML_STATE, id="two_params"),
        pytest.param(LIST[:-1] + "," + MEMBERS, id="list_not_closed"),
        pytest.param(LIST + "," + MEMBERS + "}}", id="members_do_not_parse"),
    ],
)
def test_state_lost_in_the_field_is_marked(text):
    parsed = _parse(InvestigationResponse_Diagnosis, {"check_readings": text})

    assert parsed.agent_response == ""  # named by the engine, one frame up
    assert state_drop_of(parsed) is StateDrop.WHOLE


@pytest.mark.parametrize("text", ["The milestones hold.", LIST[:-1], LIST])
def test_a_string_with_nothing_leaked_marks_no_loss(text):
    args = {"check_readings": text, "agent_response": "Kept."}
    parsed = _parse(InvestigationResponse_Diagnosis, args)

    assert parsed.agent_response == "Kept." and state_drop_of(parsed) is None


def test_a_leak_in_a_cut_response_is_not_recovered():
    """The cut can have taken the end of the last value."""
    text = LIST + ',"agent_response": "The 401 is exp"'
    parsed = _parse(InvestigationResponse_Diagnosis, {"check_readings": text}, cut=True)

    assert parsed.agent_response == "" and state_drop_of(parsed) is StateDrop.WHOLE


@pytest.mark.parametrize("value", [[READING], json.dumps([READING])])
def test_a_good_value_is_read_and_no_dump_carries_it(value):
    parsed = _parse(InvestigationResponse_Diagnosis, {"check_readings": value, **REPLY})

    assert [r.model_dump() for r in parsed.check_readings] == [READING]
    for dump in (
        parsed.model_dump_json(),
        json.dumps(parsed.model_dump(mode="json")),
        json.dumps(to_json_compatible(parsed)),
    ):
        assert REPLY["agent_response"] in dump
        assert MARK not in dump and "check_readings" not in dump


async def test_a_turn_stores_and_returns_none_of_it():
    """Through ``process_turn``, with only the model call replaced."""
    reply = _parse(
        InvestigationResponse_Diagnosis, {"check_readings": [READING], **REPLY}
    )
    assert reply.check_readings  # the turn is given it
    repo = MagicMock()
    repo.save = AsyncMock(side_effect=lambda case, **_: case)
    engine = MilestoneEngine(MagicMock(), repo, investigation_tools=MagicMock())
    engine.generator.generate_structured_output = AsyncMock(return_value=reply)

    result = await engine.process_turn(
        case=investigating_case(description="orders API refuses requests"),
        user_message="curl -i https://orders.internal/ gives 401",
        redaction_ctx=disabled_redaction(),
    )

    case = result.pop("case_updated")
    result.pop("redaction_ctx")
    stored = case.model_dump_json()
    # ``repr`` for the commit plan, which the service takes off the result.
    returned = json.dumps(to_json_compatible(result), default=repr)
    assert JOURNAL["content"] in stored  # the turn's updates were applied
    assert REPLY["agent_response"] in returned
    for text in (stored, returned):
        assert MARK not in text and "check_readings" not in text


# --- Output cut off inside the field -------------------------------------------

COMPLETE = json.dumps({"check_readings": [READING], **REPLY})
CUT_BEFORE_THE_REPLY = {
    "in_the_first_key": '{"agent_resp',  # a cut before the reply without the field
    "in_an_entry": COMPLETE[: COMPLETE.index('"healthy_result"') + 30],
    "after_an_entry": COMPLETE[: COMPLETE.index("}") + 1],
}


@pytest.mark.parametrize("fence", ["", "```json\n"], ids=["bare", "fenced"])
@pytest.mark.parametrize("cut", CUT_BEFORE_THE_REPLY)
async def test_a_cut_inside_the_field_gets_a_bigger_cap(cut, fence):
    """Through the real single-shot generation: the cut body is not read as an
    answer, and the call is made again with a raised cap, past the cache."""
    capability = StructuredOutputCapability.BEST_EFFORT
    engine = MilestoneEngine(AsyncMock(), MagicMock(), investigation_tools=None)
    engine.deps.llm_error_handler = LLMErrorHandler(
        RetryConfig(max_retries=3, base_delay_seconds=0.0, max_delay_seconds=0.0)
    )
    engine.deps.llm_provider.get_structured_output_strategy = MagicMock(
        side_effect=lambda schema, model=None: create_strategy_for_capability(
            capability, schema
        )
    )
    sent = []

    async def _route(**kwargs):
        sent.append((kwargs["max_tokens"], kwargs["bypass_cache"]))
        body = fence + CUT_BEFORE_THE_REPLY[cut] if len(sent) == 1 else COMPLETE
        return LLMResponse(
            content=body,
            confidence=0.9,
            provider="p",
            model="m",
            tokens_used=10,
            response_time_ms=1,
            stop_reason=StopReason.UNKNOWN,  # the body alone says it was cut
        )

    engine.deps.llm_provider.route = AsyncMock(side_effect=_route)
    result = await engine.generator._generate_structured_output_inner(
        prompt="why 401?",
        schema_model=InvestigationResponse_Diagnosis,
        redaction_ctx=disabled_redaction(),
    )

    assert result.agent_response == REPLY["agent_response"]
    assert sent == [
        (STRUCTURED_OUTPUT_MAX_TOKENS, False),
        (STRUCTURED_OUTPUT_MAX_TOKENS_CEILING, True),
    ]


def test_partial_tool_input_cut_inside_the_field_is_a_lost_reply():
    """Tool input a provider built can be partial and still parse: a cut before
    the reply leaves nothing, or the readings alone, and both read the same."""
    parses = [
        _parse(InvestigationResponse_Diagnosis, args, cut=True)
        for args in ({}, {"check_readings": [READING, {"check": "pi"}]})
    ]
    for parsed in parses:
        assert parsed.agent_response == ""  # named by the engine, one frame up
        assert not is_agent_response_synthesized(parsed)
        assert state_drop_of(parsed) is StateDrop.WHOLE
    assert parses[0].model_dump() == parses[1].model_dump()
