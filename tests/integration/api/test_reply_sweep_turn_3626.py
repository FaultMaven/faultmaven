"""The reply sweep: no line a turn writes holds a value the model supplied (#3626).

The request sweep's counterpart: a scripted reply that holds a marker is answered
to a turn of the booted app at ``DEBUG``. The places come from the response
schemas and from the parameters of the tools the turn offers, so a new field is
swept with no edit here. Each place of a schema is marked in a turn of each case
that asks for it: which code handles a place depends on the case's stage too. A place that :func:`_decides` names
has a turn of its own; one turn holds all the others of a schema, each with a
marker that no other has.
"""

import copy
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
    UNDECLARED,
    UNIT,
    _key,
    _places,
    _resolved,
    _value,
    booted,  # noqa: F401 - the fixture `send` asks for
    send,  # noqa: F401 - a fixture
)

pytestmark = [pytest.mark.integration, pytest.mark.security]


def _investigating(**progress):
    return {
        "cases": {"progress": json.dumps({"problem_status": "verified"} | progress)}
    }


#: The rows of a case in each state, and while investigating in each stage, and the
#: schema its turn asks a reply in.
CASES = {
    "inquiry": (
        schemas.InquiryResponse,
        {"cases": {"state": "inquiry", "inquiry": "{}"}},
    ),
    "terminal": (schemas.TerminalResponse, SETTLED),
    "diagnosis": (schemas.InvestigationResponse, _investigating()),
    "mitigation": (
        schemas.InvestigationResponse,
        _investigating(mitigation={"accepted": True}),
    ),
    "treatment": (
        schemas.InvestigationResponse,
        _investigating(solution_accepted=True),
    ),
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
REFERENCE = re.compile("_(id|ids|ref)$")
#: Names of texts no schema closes that our code compares: with names it knows, or
#: (the last three) with a text the case holds, seeded or from this reply.
COMPARED = {"to_state", "cause", "effect", "statement", "description", "root_cause"}
#: The unit of a marker of its own: hexadecimal holds neither end of it, so no two
#: units overlap and a slice of the marker names one place.
OWN = re.compile("q[0-9a-f]{2,}z")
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


def _decides(schema, at):
    """Whether the text at ``at`` is marked alone: its name is a :data:`REFERENCE`
    or in :data:`COMPARED`, or its schema lists the values it may hold."""
    name = str(at[-1] or at[-2])
    if REFERENCE.search(name) or name in COMPARED:
        return True
    for step in at:
        if step == UNDECLARED:
            return False
        schema = _resolved(schema)
        schema = schema["items"] if step == 0 else schema["properties"][step]
    return bool({"enum", "const"} & _resolved(schema).keys())


def _merged(plain, documents):
    """What ``plain`` becomes with the marked place of each of ``documents``."""
    marked = [document for document in documents if document != plain]
    if not marked:
        return plain
    if isinstance(plain, dict):
        keys = dict.fromkeys(key for document in marked for key in document)
        return {
            key: _merged(plain.get(key), [d.get(key, plain.get(key)) for d in marked])
            for key in keys
        }
    if isinstance(plain, list):  # the unmarked item, then the marked one
        return [*plain, _merged(plain[0], [document[1] for document in marked])]
    (value,) = marked
    return value


def _beside(document, other, at):
    """Whether ``document`` took ``other``'s marked item too, beside its own in the
    first list on the way to ``at``."""
    for step in at:
        if step == 0:
            document.append(other[-1])
            return True
        document, other = document[step], other[step]
    return False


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
    """Runs one turn of a case; who logged a line that held a marker, and its unit."""
    model = _Model()
    monkeypatch.setattr(LLMRouter, "route", lambda _, *a, **k: model.route(*a, **k))
    # A third of a turn's time, and the same each time.
    for schema in {schema for schema, _ in CASES.values()}:
        published = schema.model_json_schema()
        monkeypatch.setattr(
            schema, "model_json_schema", lambda p=published, **_: copy.deepcopy(p)
        )

    def run(name, reply, call=None, unit=re.compile(UNIT)):
        schema, rows = CASES[name]
        send.fresh(QUESTION["url"], rows)
        model.reply, model.call = reply, call
        model.asked.clear()
        answer, lines = send(QUESTION)
        # Not vacuous: the turn asked for this schema, and stood.
        assert answer.status_code == 200, answer.text
        assert model.asked == {schema.__name__}
        return {(at, u) for at, line in lines for u in unit.findall(line.lower())}

    run.model = model
    return run


def test_every_stage_is_swept():
    assert {stage.value for stage in InvestigationStage} <= set(CASES)


@pytest.mark.parametrize("name", CASES)
def test_no_line_holds_a_field_of_a_reply(turn, name):
    declared = CASES[name][0].model_json_schema()
    plain = _document(declared)
    places = list(dict.fromkeys(_places("", declared)))
    alone = [at for at in places if _decides(declared, at)]
    own = {f"q{n:02x}z": at for n, at in enumerate(places) if at not in alone}
    documents = [_document(declared, at, unit * 4) for unit, at in own.items()]
    found = turn(name, _merged(plain, documents), unit=OWN)
    held = {(logged, own[unit]) for logged, unit in found}
    for at in alone:
        sent = [_document(declared, at, MARKER)]
        if REFERENCE.search(str(at[-1] or at[-2])):
            # A slot, too; and a journal entry that stands without its reference.
            slot = f"new_index_{MARKER}"
            slotted = _document(declared, at, slot, entry_type="blocker")
            if not _beside(sent[0], slotted, at):
                sent.append(slotted)
        held |= {(who, at) for reply in sent for who, _ in turn(name, reply)}
    assert held == set()


def test_no_line_holds_what_a_reply_calls_a_tool_with(turn):
    name = "diagnosis"
    reply = _document(CASES[name][0].model_json_schema())
    turn(name, reply)
    assert "search_file" in turn.model.tools
    calls = {
        (MARKER, "{}"): "a name no tool has",
        ("search_file", "{}", MARKER): "the id",
        ("search_file", MARKER): "text that is no document",
    }
    for tool, parameters in turn.model.tools.items():
        for at in _places("", parameters):
            for member in (0, -1):
                arguments = json.dumps(_document(parameters, at, MARKER, member))
                calls[tool, arguments] = f"{tool} {at} {member}"
    held = {
        (logged, given)
        for call, given in calls.items()
        for logged, _ in turn(name, reply, _call(*call))
    }
    assert held == set()
