"""#3249: a ``state_updates`` that arrives as a JSON object with the response leaked after it.

``claude-sonnet-5-5`` can write the schema tool's ``state_updates`` as the
string ``{STATE},"evidence_trail":{…},"suggested_follow_ups":[…]}``: the state
object, closed, then the response's other top-level fields, while the tool
input itself holds only ``agent_response`` and ``state_updates``. The engine
dropped the string as ``string_dropped`` and marked the turn's state lost. It
is now recovered, counted ``json_recovered``, with those fields lifted back
where the arguments lack them. Every other string drops as before, and the drop
warning names its structural ``form``, never its content.
"""

import json
import logging
from unittest.mock import MagicMock

import pytest

from faultmaven.core.investigation.milestone_engine import structured_output as so
from faultmaven.core.investigation.milestone_engine.response_synthesis import (
    state_drop_of,
)
from faultmaven.core.investigation.milestone_engine.structured_output import (
    STATE_UPDATES_DROP_FORMS,
    _normalize_state_updates,
    _parse_schema_tool_call,
    _recover_leaked_json,
)
from faultmaven.core.investigation.schemas import (
    InvestigationResponse_Diagnosis,
    StateDrop,
)
from faultmaven.infrastructure.llm.providers.base import ToolCall

pytestmark = pytest.mark.unit

SCHEMA = InvestigationResponse_Diagnosis
DROP_EVENT = "structured_output_state_updates_dropped"

# The shape of two sonnet-5-5 captures, trimmed: two state fields, then the
# response's evidence_trail and suggested_follow_ups written inside the string.
STATE = {
    "working_conclusion": {
        "summary": "The issuer lost Vault access when its AppRole secret ID expired.",
        "likelihood": 0.9,
    },
    "milestones": {"symptom_verified": True},
}
TRAIL = {
    "evidence_analyzed": [],
    "conclusions": [
        {
            "observation": "One secret ID with a 90-day TTL, none since",
            "inference": "Its expiry caused the login failures",
            "confidence": 0.9,
        }
    ],
}
FOLLOW_UPS = [
    {"label": "Ask about rotating the secret ID", "action_type": "FREE_SPEECH"}
]
FORM_A = (
    json.dumps(STATE)
    + ',"evidence_trail":'
    + json.dumps(TRAIL)
    + ',"suggested_follow_ups":'
    + json.dumps(FOLLOW_UPS)
    + "}"
)


@pytest.fixture
def repairs(monkeypatch):
    counter = MagicMock()
    monkeypatch.setattr(so, "schema_state_updates_repairs_total", counter)
    return lambda: [c.kwargs["repair"] for c in counter.labels.call_args_list]


def _tool_call(args: dict) -> ToolCall:
    return ToolCall(
        id="c1",
        type="function",
        function={"name": SCHEMA.__name__, "arguments": json.dumps(args)},
    )


def _drop_warnings(caplog) -> list:
    return [r for r in caplog.records if r.getMessage().startswith(DROP_EVENT)]


def test_tool_call_recovers_the_state_and_lifts_the_leaked_fields(repairs, caplog):
    """The defect: on main this input parsed with empty state, a drop warning
    and the WHOLE mark."""
    call = _tool_call({"agent_response": "Found it.", "state_updates": FORM_A})
    with caplog.at_level(logging.WARNING, logger=so.logger.name):
        parsed = _parse_schema_tool_call(call, SCHEMA)
    state = parsed.state_updates
    assert state.model_fields_set == {"working_conclusion", "milestones"}
    assert state.working_conclusion.likelihood == 0.9
    assert state.milestones.symptom_verified is True
    assert parsed.evidence_trail.conclusions[0].confidence == 0.9
    assert [f.label for f in parsed.suggested_follow_ups] == [FOLLOW_UPS[0]["label"]]
    assert repairs() == ["json_recovered"]
    assert _drop_warnings(caplog) == []
    assert state_drop_of(parsed) is None


def test_a_key_already_present_is_never_overwritten():
    rest = {
        "agent_response": "leaked",  # a response field the arguments hold
        "suggested_follow_ups": [],  # likewise
        "milestones": {},  # a state field the object holds
        "missing_critical_data": ["gateway cert status"],  # one it lacks
        "not_a_field": 1,
    }
    body = {
        "agent_response": "kept",
        "suggested_follow_ups": FOLLOW_UPS,
        "state_updates": json.dumps(STATE) + "," + json.dumps(rest)[1:],
    }
    state = _recover_leaked_json(body, SCHEMA)
    assert state == {**STATE, "missing_critical_data": ["gateway cert status"]}
    assert body["agent_response"] == "kept"
    assert body["suggested_follow_ups"] == FOLLOW_UPS
    assert "not_a_field" not in body


@pytest.mark.parametrize(
    "rest",
    ["", "  ", ',"evidence_trail":{', " trailing prose", '}"x"'],
    ids=["blank", "whitespace", "rest-unparsed", "prose-after", "stray-closer"],
)
def test_a_rest_that_does_not_parse_keeps_the_state_and_lifts_nothing(rest):
    body = {"agent_response": "x", "state_updates": json.dumps(STATE) + rest}
    assert _recover_leaked_json(body, SCHEMA) == STATE
    assert set(body) == {"agent_response", "state_updates"}


def test_a_cut_response_is_never_recovered(repairs, caplog):
    call = _tool_call({"agent_response": "Found it.", "state_updates": FORM_A})
    with caplog.at_level(logging.WARNING, logger=so.logger.name):
        parsed = _parse_schema_tool_call(call, SCHEMA, cut=True)
    assert parsed.state_updates.model_fields_set == set()
    assert parsed.evidence_trail is None
    assert repairs() == ["string_dropped"]
    (warning,) = _drop_warnings(caplog)
    assert warning.form == "json_object_trailing_unparsed"
    assert state_drop_of(parsed) is StateDrop.WHOLE


# Each string, its form, and main's verdict on it (captured by running main's
# _normalize_state_updates on it): dropped to {} as string_dropped, marked WHOLE
# when it could have carried a state field.
NEGATIVES = [
    (
        '{"note": "pods checked"}, "evidence_trail": {}}',
        "json_object_trailing_unparsed",
        StateDrop.WHOLE,
    ),
    ('[{"summary": "a"}], "evidence_trail": {}}', "json_non_object", StateDrop.WHOLE),
    ('{"evidence_to_add": [{"summary": "a"', "json_unclosed", StateDrop.WHOLE),
    (
        '```json\n{"milestones": {"symptom_verified": true}}\n```',
        "fenced",
        StateDrop.WHOLE,
    ),
    (
        '<parameter name="evidence_to_add">\n<parameter name="0">x',
        "leaked_parameter_nested",
        StateDrop.WHOLE,
    ),
    ('<parameter name="no_such_field">x', "leaked_parameter_other", None),
    ("none", "text", None),
]


@pytest.mark.parametrize(
    "text, form, mark", NEGATIVES, ids=[row[1] for row in NEGATIVES]
)
def test_every_other_string_drops_as_on_main_and_logs_only_its_form(
    repairs, caplog, text, form, mark
):
    body = {"agent_response": "x", "state_updates": text}
    with caplog.at_level(logging.WARNING, logger=so.logger.name):
        out, drop = _normalize_state_updates(body, SCHEMA)
    assert (out, drop) == ({"agent_response": "x", "state_updates": {}}, mark)
    assert repairs() == ["string_dropped"]
    (warning,) = _drop_warnings(caplog)
    assert warning.form == form
    logged = warning.getMessage() + json.dumps(warning.__dict__, default=str)
    assert text not in logged
    assert not any(len(part) > 3 and part in logged for part in text.split('"'))


def test_the_forms_are_a_closed_set_each_reached():
    assert {row[1] for row in NEGATIVES} == set(STATE_UPDATES_DROP_FORMS)
