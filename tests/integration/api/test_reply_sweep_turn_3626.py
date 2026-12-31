"""The reply sweep: no line a turn writes holds a value the model supplied (#3626).

The request sweep's counterpart: a scripted reply, with a marker in one place at
a time, is answered to a turn of the booted app at ``DEBUG``. The places come
from the response schemas and from the parameters of the tools the turn offers,
so a new field is swept with no edit here.
"""

import json
import re

import pytest

from faultmaven.core.investigation import schemas
from faultmaven.infrastructure.llm.providers.base import LLMResponse, ToolCall
from faultmaven.infrastructure.llm.router import LLMRouter
from faultmaven.modules.case.contracts import InvestigationStage
from tests.integration.api.request_sweep import (
    LIVE,
    MARKER,
    REPLY,
    SCHEMAS,
    SETTLED,
    SIGNED,
    UNIT,
    _key,
    _places,
    _value,
    booted,  # noqa: F401 - the fixture `send` asks for
    send,  # noqa: F401 - a fixture
)

pytestmark = [pytest.mark.integration, pytest.mark.security]


def _investigating(**progress):
    return {
        "cases": {"progress": json.dumps({"problem_status": "verified"} | progress)}
    }


#: Every schema a turn asks a reply in, and the rows of a case that gets it.
CASES = {
    schemas.InquiryResponse: {"cases": {"state": "inquiry", "inquiry": "{}"}},
    schemas.TerminalResponse: SETTLED,
    schemas.InvestigationResponse_Diagnosis: _investigating(),
    schemas.InvestigationResponse_Mitigation: _investigating(
        mitigation={"accepted": True}
    ),
    schemas.InvestigationResponse_Treatment: _investigating(solution_accepted=True),
}
QUESTION = {
    "method": "POST",
    "url": f"/api/v1/cases/{_key('cases')}/turns",
    "headers": SIGNED,
    "data": {"query": "Why is the disk full?"},
}
#: What a field that refers to a row names, by the field's name.
ROW_OF = {
    "hypotheses": "hypothesis_id hypothesis_id_ref",
    "evidence": "evidence_id evidence_id_ref",
    "evidence_needs": "need_id evidence_need_id",
    "causal_nodes": "node_ref survivor_node_ref",
    "uploaded_files": "file_id source_file_id",
}
NAMES = {name: _key(table) for table, names in ROW_OF.items() for name in names.split()}
#: And what a field takes where only one value keeps the rest of its record.
NAMES |= {"cause": "new_index_0", "effect": "D", "action_type": "EVIDENCE"}


def _filled(schema, member):
    """``schema`` with every field required and every flag set, a closed set
    narrowed to one of its members: the reply that runs the most code."""
    if isinstance(schema, list):
        return [_filled(part, member) for part in schema]
    if not isinstance(schema, dict):
        return schema
    schema = {key: _filled(part, member) for key, part in schema.items()}
    if isinstance(schema.get("properties"), dict):
        schema["required"] = list(schema["properties"])
    if schema.get("type") == "boolean":
        schema["const"] = True
    if isinstance(schema.get("enum"), list):
        schema["enum"] = [schema["enum"][member]]
    return schema


def _document(schema, at=None, text=None, member=-1, **given):
    """A document of ``schema`` with ``text`` at ``at``, and in each list on the
    way there an unmarked item before the marked one."""
    schema = _filled(schema, member)
    SCHEMAS.update(schema.get("$defs", {}))
    LIVE.update(NAMES | given)
    document = marked = _value("", schema, at, text)
    plain = _value("", schema)
    for step in at or ():
        if step not in plain and step != 0:
            break
        if step == 0:
            marked.insert(0, plain[0])
        marked, plain = marked[-1 if step == 0 else step], plain[step]
    return document


class _Model:
    """Answers a turn's call with the tool call scripted, once, then its reply."""

    def __init__(self):
        self.reply, self.call, self.asked, self.tools = {}, None, set(), {}

    async def route(self, *_args, tools=(), **_kwargs):
        offered = {tool["function"]["name"]: tool["function"] for tool in tools or ()}
        answer = next((name for name in offered if hasattr(schemas, name)), None)
        content, calls = json.dumps(REPLY), None
        if answer:
            self.asked.add(answer)
            self.tools |= {
                n: t["parameters"] for n, t in offered.items() if n != answer
            }
            call, self.call = self.call, None
            if call is None or len(offered) == 1:
                call = _call(answer, json.dumps(self.reply))
            content, calls = "", [call]
        return LLMResponse(
            content=content,
            tool_calls=calls,
            **{"confidence": 1.0, "provider": "local", "model": "none"},
            **{"tokens_used": 2, "response_time_ms": 1},
        )


def _call(name, arguments, call_id="call_1"):
    function = {"name": name, "arguments": arguments}
    return ToolCall(id=call_id, type="function", function=function)


@pytest.fixture
def turn(send, monkeypatch):  # noqa: F811
    """Runs one turn of a case; the lines that held the marker, by who logged."""
    model = _Model()
    monkeypatch.setattr(LLMRouter, "route", lambda _, *a, **k: model.route(*a, **k))

    def run(schema, reply, call=None):
        send.fresh(QUESTION["url"], CASES[schema])
        model.reply, model.call = reply, call
        model.asked.clear()
        answer, lines = send(QUESTION)
        # Not vacuous: the turn asked for this schema, and stood.
        assert answer.status_code == 200, answer.text
        assert model.asked == {schema.__name__}
        return {logged for logged, line in lines if UNIT in line.lower()}

    run.model = model
    return run


def _swept(schema):
    """The places of ``schema``, but those a schema before it has too."""
    places = {}
    for each in CASES:
        document = each.model_json_schema()
        SCHEMAS.clear()
        SCHEMAS.update(document.get("$defs", {}))
        own = dict.fromkeys(_places("", document))
        if each is schema:
            return [at for at in own if at not in places]
        places |= own


def test_every_schema_a_turn_asks_for_is_swept():
    asked = {schemas.get_schema_for_stage(stage) for stage in InvestigationStage}
    assert asked <= set(CASES)


@pytest.mark.parametrize("schema", CASES, ids=lambda schema: schema.__name__)
def test_no_line_holds_a_field_of_a_reply(turn, schema):
    declared = schema.model_json_schema()
    turn(schema, _document(declared))
    held = set()
    for at in _swept(schema):
        sent = [(MARKER, {})]
        if re.search("_(id|ids|ref)$", str(at[-1] or at[-2])):
            # A slot, too; and a journal entry that stands without its reference.
            sent.append((f"new_index_{MARKER}", {"entry_type": "blocker"}))
        for text, given in sent:
            found = turn(schema, _document(declared, at, text, **given))
            held |= {(logged, at) for logged in found}
    assert held == set()


def test_no_line_holds_what_a_reply_calls_a_tool_with(turn):
    schema = schemas.InvestigationResponse_Diagnosis
    reply = _document(schema.model_json_schema())
    turn(schema, reply)
    assert "search_file" in turn.model.tools
    calls = {
        "a name no tool has": _call(MARKER, "{}"),
        "the id": _call("search_file", "{}", call_id=MARKER),
        "text that is no document": _call("search_file", MARKER),
    }
    for name, parameters in turn.model.tools.items():
        for at in _places("", parameters):
            for member in (0, -1):
                arguments = json.dumps(_document(parameters, at, MARKER, member))
                calls[f"{name} {at} {member}"] = _call(name, arguments)
    held = {
        (logged, given)
        for given, call in calls.items()
        for logged in turn(schema, reply, call)
    }
    assert held == set()
