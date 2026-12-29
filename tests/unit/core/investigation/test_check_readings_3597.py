"""``check_readings`` opens the four investigating response schemas (#3597).

A model writes its structured response in the schema's order. With
``agent_response`` first, what a check supports was settled while the reply was
written, or after it. ``check_readings`` is the model's working on its checks,
sent as the first property so it is written before the reply. Nothing reads it:
every parse path drops the top-level key whatever its value, once the arguments
have parsed to an object, and no dump carries it.

What the order does to a model's answer needs a live model; these pin the order,
and that a response with the field is read as the same response without it.
"""

import copy
import json
from functools import partial
from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.core.investigation.milestone_engine.affordances import (
    _schema_prompt_instruction,
)
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.milestone_engine.generation import (
    STRUCTURED_OUTPUT_MAX_TOKENS,
    STRUCTURED_OUTPUT_MAX_TOKENS_CEILING,
)
from faultmaven.core.investigation.milestone_engine.response_synthesis import (
    RESPONSE_TRUNCATED_TEXT,
    RESPONSE_WITHHELD_TEXT,
    is_agent_response_synthesized,
    state_drop_of,
)
from faultmaven.core.investigation.milestone_engine.structured_output import (
    _parse_schema_tool_call,
    _parse_text_as_schema,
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
)
from faultmaven.utils.schema_converter import (
    pydantic_to_openai_tools,
    pydantic_to_strict_openai_tools,
)
from faultmaven.utils.serialization import to_json_compatible
from tests.case_builders import investigating_case
from tests.model_content import disabled_redaction
from tests.unit.core.investigation.test_refusal_reduced_retry_1770 import (
    _engine,
    _queue,
    _reply,
    _turn,
)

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


# --- A response with the field is read as the one without it -------------------

STATE = json.dumps(REPLY["state_updates"])
#: The field's value, as the JSON text a model sends.
VALUES = {
    "prose": json.dumps('200 {"status": "ok"}, 3 milestones'),
    "encoded_list": json.dumps(json.dumps([READING])),
    "response_leaked": json.dumps(
        json.dumps([READING]) + ',"agent_response":"Leaked.","state_updates":' + STATE
    ),
    "parameter_tag": json.dumps('<parameter name="agent_response">Leaked.'),
    "number": "3",
    "bool": "true",
    "object": '{"a": 1}',
    "bad_list": '[1, "x", {"check": 3}]',
    "long_digits": json.dumps("[" + "9" * 5000 + "]"),
    "lone_surrogate": '[{"check": "bad \\ud83d"}]',
    "nested_200": "[" * 200 + "]" * 200,
    "large_list": json.dumps([READING] * 300),
}
#: The rest of the response, by how it comes out.
WHOLE_REPLY = '"agent_response": "The reply."'
REST = {
    "whole": [WHOLE_REPLY, f'"state_updates": {STATE}'],
    "no_reply": [f'"state_updates": {STATE}'],
    "nothing": [],
    "state_lost": [WHOLE_REPLY, '"state_updates": "{\\"milestones\\": {\\"sym"'],
    "state_pruned": [
        WHOLE_REPLY,
        '"state_updates": {"evidence_need_updates": [{"state": "fulfilled"}]}',
    ],
    "state_recovered": [
        WHOLE_REPLY,
        '"state_updates": ' + json.dumps(STATE + ',"evidence_trail": null}'),
    ],
    "refused_by_the_schema": [WHOLE_REPLY, '"suggested_follow_ups": 7'],
}


def _tool_call(model, arguments):
    return ToolCall(
        id="c1",
        type="function",
        function={"name": model.__name__, "arguments": arguments},
    )


async def _by_tool_call(model, body, cut):
    return _parse_schema_tool_call(_tool_call(model, body), model, cut=cut)


async def _by_text(model, body, cut):
    return _parse_text_as_schema(f"Here:\n```json\n{body}\n```\n", model, cut=cut)


async def _by_single_shot(model, body, cut):
    reply = _reply(stop=StopReason.MAX_TOKENS if cut else StopReason.TOOL_CALLS)
    reply.tool_calls = [_tool_call(model, body)]
    engine = _engine()
    engine.deps.llm_provider.route = AsyncMock(return_value=reply)
    return await engine.generator._generate_structured_output_inner(
        prompt="why 401?", schema_model=model, redaction_ctx=disabled_redaction()
    )


async def _outcome(parse, model, members, cut):
    try:
        parsed = await parse(model, "{" + ", ".join(members) + "}", cut)
    except Exception as exc:
        return type(exc)
    return (
        parsed.model_dump(),
        state_drop_of(parsed),
        is_agent_response_synthesized(parsed),
    )


@pytest.fixture
def schemas_built_once(monkeypatch):
    """Every parse builds its model's JSON schema; hundreds of parses share one."""
    for model in (InvestigationResponse_Diagnosis, InquiryResponse):
        build = partial(copy.deepcopy, model.model_json_schema())
        monkeypatch.setattr(model, "model_json_schema", lambda *_, _b=build, **__: _b())


@pytest.mark.usefixtures("schemas_built_once")
@pytest.mark.parametrize("parse", [_by_tool_call, _by_text, _by_single_shot])
@pytest.mark.parametrize("value", VALUES)
async def test_a_response_with_the_field_reads_as_the_one_without_it(value, parse):
    field = f'"check_readings": {VALUES[value]}'
    for model in (InvestigationResponse_Diagnosis, InquiryResponse):
        for name, rest in REST.items():
            for cut in (False, True):
                without = await _outcome(parse, model, rest, cut)
                for members in ([field, *rest], [*rest, field]):
                    where = f"{model.__name__}, {name}, cut={cut}"
                    assert await _outcome(parse, model, members, cut) == without, where


@pytest.mark.parametrize("parse", [_by_tool_call, _by_text, _by_single_shot])
async def test_the_rests_compared_come_out_in_different_ways(parse):
    """Positive control for the comparison above."""
    model = InvestigationResponse_Diagnosis
    got = {n: await _outcome(parse, model, rest, False) for n, rest in REST.items()}

    assert got["whole"][0]["agent_response"] == "The reply."
    assert got["whole"][0]["state_updates"]["milestones"]["symptom_verified"] is True
    assert got["state_recovered"][0] == got["whole"][0]
    assert got["state_lost"][1] is StateDrop.WHOLE
    assert got["state_pruned"][1] is StateDrop.PARTIAL
    assert isinstance(got["refused_by_the_schema"], type)


# --- A response stopped before its reply ---------------------------------------


@pytest.mark.parametrize("tools", [True, False], ids=["tool_loop", "single_shot"])
@pytest.mark.parametrize(
    "stop, text, drop",
    [
        (StopReason.CONTENT_FILTER, RESPONSE_WITHHELD_TEXT, None),
        (StopReason.MAX_TOKENS, RESPONSE_TRUNCATED_TEXT, StateDrop.WHOLE),
    ],
    ids=["refused", "cut"],
)
async def test_the_readings_alone_end_as_an_empty_answer_does(stop, text, drop, tools):
    """Through ``generate_structured_output``: tool input that holds only the
    readings is named by its stop reason, as ``{}`` is, for as many sends."""
    for args in ({}, {"check_readings": [READING]}):
        model = InvestigationResponse_Diagnosis
        reply = _reply(stop=stop)
        reply.tool_calls = [_tool_call(model, json.dumps(args))]
        engine = _engine()
        send, sent = _queue([reply] * 9)
        if tools:
            engine.deps.da_target()[0]._generate = send
        else:
            engine.deps.llm_provider.route = send

        result = await _turn(engine, model, tools=tools)

        assert result.agent_response == text and is_agent_response_synthesized(result)
        assert state_drop_of(result) is drop
        # The tool loop raises the cap of a cut call once, before it is parsed.
        caps = [STRUCTURED_OUTPUT_MAX_TOKENS]
        if tools and stop is StopReason.MAX_TOKENS:
            caps.append(STRUCTURED_OUTPUT_MAX_TOKENS_CEILING)
        assert [call["max_tokens"] for call in sent] == caps


# --- No dump carries it --------------------------------------------------------


def _with_readings():
    """A response that holds the field, built directly: a parse drops it."""
    reply = InvestigationResponse_Diagnosis.model_validate(
        {"check_readings": [READING], **REPLY}
    )
    assert reply.check_readings[0].model_dump() == READING
    return reply


def test_no_dump_of_a_response_carries_it():
    reply = _with_readings()

    for dump in (
        reply.model_dump_json(),
        json.dumps(reply.model_dump(mode="json")),
        json.dumps(to_json_compatible(reply)),
    ):
        assert REPLY["agent_response"] in dump
        assert MARK not in dump and "check_readings" not in dump


async def test_a_turn_stores_and_returns_none_of_it():
    """Through ``process_turn``, with only the model call replaced."""
    reply = _with_readings()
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
    engine = _engine(StructuredOutputCapability.BEST_EFFORT)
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
