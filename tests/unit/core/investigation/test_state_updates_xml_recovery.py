"""fm#1753: a ``state_updates`` that arrives as the model's leaked parameter form.

``claude-opus-5`` can return the schema tool's ``state_updates`` as the string
``<parameter name="K">VALUE``: one open tag, no closer, the value running to the
end. The provider ends the argument at the model's first inner
``</parameter>``, so any later state field arrives as a top-level argument. The
engine used to coerce the string to ``{}`` (the body then validated ``clean``)
and dropped the turn's state. It is now recovered on all three parse paths,
with leaked siblings lifted back in, unless the provider reported the response
cut at ``max_tokens``; every coercion is counted on
``faultmaven_schema_state_updates_repairs_total``.
"""

import ast
import inspect
import json
import logging
from typing import Annotated
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BeforeValidator

from faultmaven.core.investigation.milestone_engine import structured_output as so
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.milestone_engine.response_synthesis import (
    RESPONSE_EMPTY_TEXT,
    is_agent_response_synthesized,
)
from faultmaven.core.investigation.milestone_engine.structured_output import (
    _normalize_state_updates,
    _parse_nested_json,
    _parse_schema_tool_call,
    _parse_text_as_schema,
    _recover_leaked_parameter,
)
from faultmaven.core.investigation.reliability_metrics import STATE_UPDATES_REPAIRS
from faultmaven.core.investigation.schemas import (
    InvestigationResponse_Diagnosis,
    TerminalResponse,
)
from faultmaven.infrastructure.llm.providers import StopReason
from faultmaven.infrastructure.llm.providers.base import LLMResponse, ToolCall
from tests.model_content import disabled_redaction, vetted

pytestmark = pytest.mark.unit

# args.state_updates of a real claude-opus-5 TerminalResponse capture,
# 2026-09-29. One tag, no closing </parameter>: the value runs to the end.
REAL_SAMPLE = '\n<parameter name="final_summary_update">RESOLVED — Disk exhaustion on api-3 /var volume.\n\nROOT CAUSE: An unrotated debug log on api-3 grew unbounded and filled the /var volume to 100%, causing write failures and the observed production error spike. The log path was not covered by logrotate, so the file was never truncated or aged out.\n\nRESOLUTION: The debug log was rotated and the oversized file deleted to reclaim space. Logrotate was then enabled for that log path to prevent unbounded growth going forward.\n\nVERIFICATION: /var utilization on api-3 returned to 41%. Error stream clean for 2 hours post-fix with no recurrence.\n\nOPEN FOLLOW-UPS (non-blocking):\n- Confirm the logrotate config persists across deploys / config-management runs (drift risk).\n- Evaluate whether debug-level logging should be enabled in production for this service at all.\n- Audit sibling API hosts for the same uncovered log path — if debug logging was set fleet-wide, they share the same failure trajectory.\n- Add a /var disk-utilization alert (~80% threshold) for earlier warning.'
SAMPLE_TEXT = REAL_SAMPLE.split('">', 1)[1].strip()

# args of a second real claude-opus-5 TerminalResponse capture, 2026-09-29:
# documentation_links, a state field, leaked to the TOP level of the arguments.
LEAKED_SIBLING_ARGS = {
    "agent_response": "Case closed. Here's the wrap-up for the record.\n\n**What happened:** `api-3` began returning errors because the `/var` volume hit 100% utilization. The culprit was a debug log that had been left enabled and was never registered with logrotate, so it grew unbounded until writes to `/var` failed.\n\n**What fixed it:** The oversized log was rotated and the stale copy deleted, reclaiming the volume down to **41% utilization**. A logrotate policy was then put in place for that log so it can't grow unbounded again.\n\n**Verification:** Disk sitting steady at 41% and the error stream has been clean for **2 hours** post-fix — long enough to confirm this wasn't a transient recovery.\n\n**Worth considering before you move on:** the fix addresses `api-3` specifically. If the same debug logging was enabled across other API hosts (or was turned on for a past investigation and never turned off fleet-wide), those nodes are on the same clock and will fail the same way. A quick check of `/var` usage and logrotate coverage on the sibling nodes, plus a disk-utilization alert threshold around 80%, would turn this from a fix into a prevention.",
    "state_updates": '\n<parameter name="final_summary_update">RESOLVED — Disk exhaustion on api-3 /var volume.\n\nROOT CAUSE: An unrotated debug log on api-3 grew unbounded and filled the /var volume to capacity, causing write failures and the resulting production error stream. The log had no logrotate policy covering it.\n\nRESOLUTION: Rotated the oversized debug log and deleted the stale file, reclaiming space. Enabled logrotate for the log to prevent unbounded growth going forward.\n\nVERIFICATION: /var volume utilization returned to 41% and held steady. Error stream clean for 2 hours following the fix, confirming sustained recovery rather than a transient dip.\n\nFOLLOW-UP (not performed, recommended): Audit sibling API hosts for the same debug logging and missing logrotate coverage — they may be on the same failure trajectory. Add a disk-utilization alert (~80% threshold) on /var to catch recurrence before exhaustion.',
    "documentation_links": [],
}
LEAKED_SIBLING_TEXT = LEAKED_SIBLING_ARGS["state_updates"].split('">', 1)[1].strip()

SCHEMA = "TerminalResponse"
DROP_EVENT = "structured_output_state_updates_dropped"

# A non-text field's value nested past the JSON decoder's recursion limit.
TOO_DEEP = '<parameter name="documentation_links">' + "[" * 1200


def _body(state_updates, **extra) -> dict:
    return {"agent_response": "x", "state_updates": state_updates, **extra}


@pytest.mark.parametrize(
    "schema, state_updates, expected",
    [
        (
            TerminalResponse,
            '\n<parameter name="final_summary_update">[1] disk full on api-3',
            {"final_summary_update": "[1] disk full on api-3"},
        ),
        (
            TerminalResponse,
            '<parameter name="final_summary_update">42',
            {"final_summary_update": "42"},
        ),
        (
            TerminalResponse,
            '<parameter name="final_summary_update">true',
            {"final_summary_update": "true"},
        ),
        (
            TerminalResponse,
            '<parameter name="final_summary_update">null',
            {"final_summary_update": "null"},
        ),
        (
            TerminalResponse,
            '\n<parameter name="final_summary_update">Fixed in server.xml:\n'
            '<Connector port="8080"/>\n</Service>\n</Server>',
            {
                "final_summary_update": 'Fixed in server.xml:\n<Connector port="8080"/>'
                "\n</Service>\n</Server>"
            },
        ),
        (
            TerminalResponse,
            '<parameter name="documentation_links">["https://x"]',
            {"documentation_links": ["https://x"]},
        ),
        (
            InvestigationResponse_Diagnosis,
            '<parameter name="milestones">{"symptom_verified": true}',
            {"milestones": {"symptom_verified": True}},
        ),
    ],
    ids=[
        "text-keeps-leading-json",
        "text-keeps-number",
        "text-keeps-true",
        "text-keeps-null",
        "text-keeps-trailing-closers",
        "list-field-decodes-json",
        "object-field-decodes-json",
    ],
)
def test_recovers_the_leaked_parameter(schema, state_updates, expected):
    assert _recover_leaked_parameter(_body(state_updates), schema) == expected


@pytest.mark.parametrize(
    "schema, state_updates",
    [
        (TerminalResponse, '<parameter name="final_summary_update">x</parameter>'),
        (TerminalResponse, '<parameter name="agent_response">x'),
        (
            InvestigationResponse_Diagnosis,
            '<parameter name="milestones"><parameter name="symptom_verified">true',
        ),
        (
            TerminalResponse,
            '<parameter name="final_summary_update">A'
            '<parameter name="documentation_links">[]',
        ),
        (TerminalResponse, 'Here: <parameter name="final_summary_update">x'),
        (TerminalResponse, "Root cause: disk"),
        (TerminalResponse, '{"final_summary_update": "x'),
        (TerminalResponse, "<parameter name='final_summary_update'>x"),
    ],
    ids=[
        "a-closer-never-occurs",
        "not-a-state-field",
        "nested-tag",
        "nested-tag-on-a-text-field",
        "text-before-the-tag",
        "prose",
        "truncated-json",
        "single-quoted-name",
    ],
)
def test_declines_everything_else(schema, state_updates):
    body = _body(state_updates, documentation_links=["https://y"])
    before = json.loads(json.dumps(body))
    assert _recover_leaked_parameter(body, schema) is None
    assert body == before  # a declined recovery lifts nothing


@pytest.mark.parametrize(
    "value, kept",
    [
        ("", ""),
        ("see wiki", "see wiki"),
        ("https://docs.example/runbook", "https://docs.example/runbook"),
        (TOO_DEEP.split(">", 1)[1], "[" * 1200),
    ],
    ids=["list-field-empty", "list-field-not-json", "url", "nested-too-deep"],
)
def test_keeps_an_undecodable_value_raw_and_lifts_the_siblings(value, kept):
    """fm#1823: a K the field rejects and JSON cannot decode keeps its raw text,
    so the ladder costs K alone and the leaked siblings are still lifted."""
    body = _body(
        '<parameter name="documentation_links">' + value,
        final_summary_update="S",
    )
    assert _recover_leaked_parameter(body, TerminalResponse) == {
        "documentation_links": kept,
        "final_summary_update": "S",
    }


def test_lifts_a_leaked_state_sibling_out_of_the_top_level():
    body = _body(
        '\n<parameter name="final_summary_update">S', documentation_links=["https://y"]
    )
    assert _recover_leaked_parameter(body, TerminalResponse) == {
        "final_summary_update": "S",
        "documentation_links": ["https://y"],
    }
    assert "documentation_links" not in body


def test_lifts_a_leaked_sibling_whatever_its_value():
    """The ladder, not the lift, decides what an invalid sibling costs."""
    body = _body(
        '\n<parameter name="final_summary_update">S', documentation_links="https://y"
    )
    assert _recover_leaked_parameter(body, TerminalResponse) == {
        "final_summary_update": "S",
        "documentation_links": "https://y",
    }
    assert "documentation_links" not in body


def test_never_lifts_a_top_level_schema_field():
    body = _body('\n<parameter name="final_summary_update">S', suggested_follow_ups=[])
    assert _recover_leaked_parameter(body, TerminalResponse) == {
        "final_summary_update": "S"
    }
    assert body["suggested_follow_ups"] == []


class _Counters:
    """The metrics shim is a no-op unless prometheus is enabled, so read the
    increments off patched counters, as the neighbouring tests do."""

    def __init__(self, repairs, validations):
        self._repairs, self._validations = repairs, validations

    def repairs(self):
        return [c.kwargs for c in self._repairs.labels.call_args_list]

    def outcomes(self):
        return [c.kwargs for c in self._validations.labels.call_args_list]


@pytest.fixture
def counters(monkeypatch):
    repairs, validations = MagicMock(), MagicMock()
    monkeypatch.setattr(so, "schema_state_updates_repairs_total", repairs)
    monkeypatch.setattr(so, "schema_validation_total", validations)
    return _Counters(repairs, validations)


def _repair(name: str) -> dict:
    return {"schema": SCHEMA, "repair": name}


def _drop_warnings(caplog) -> list:
    return [r for r in caplog.records if r.getMessage().startswith(DROP_EVENT)]


def _tool_call(state_updates=..., **extra) -> ToolCall:
    args = {"agent_response": "Resolved.", **extra}
    if state_updates is not ...:
        args["state_updates"] = state_updates
    return ToolCall(
        id="c1",
        type="function",
        function={"name": "TerminalResponse", "arguments": json.dumps(args)},
    )


def test_tool_call_recovers_real_sample(counters):
    parsed = _parse_schema_tool_call(_tool_call(REAL_SAMPLE), TerminalResponse)
    assert parsed.state_updates.final_summary_update == SAMPLE_TEXT
    assert counters.repairs() == [_repair("xml_recovered")]
    assert counters.outcomes() == [{"schema": SCHEMA, "outcome": "clean"}]


def test_tool_call_lifts_the_real_leaked_sibling(counters, caplog):
    call = ToolCall(
        id="c1",
        type="function",
        function={
            "name": "TerminalResponse",
            "arguments": json.dumps(LEAKED_SIBLING_ARGS),
        },
    )
    with caplog.at_level(logging.WARNING, logger=so.logger.name):
        parsed = _parse_schema_tool_call(call, TerminalResponse)
    assert parsed.state_updates.final_summary_update == LEAKED_SIBLING_TEXT
    # The sample's leaked value is [], the field's default too: that it was SET
    # is what shows it landed in state_updates rather than being dropped.
    assert parsed.state_updates.documentation_links == []
    assert "documentation_links" in parsed.state_updates.model_fields_set
    assert not [
        r
        for r in caplog.records
        if r.getMessage() == "structured_output_dropped_field"
        and getattr(r, "field", None) == "documentation_links"
    ]
    assert counters.repairs() == [_repair("xml_recovered")]
    assert counters.outcomes() == [{"schema": SCHEMA, "outcome": "clean"}]


def test_tool_call_never_recovers_a_cut_response(counters, caplog):
    with caplog.at_level(logging.WARNING, logger=so.logger.name):
        parsed = _parse_schema_tool_call(
            _tool_call(REAL_SAMPLE), TerminalResponse, cut=True
        )
    assert parsed.state_updates.final_summary_update is None
    assert counters.repairs() == [_repair("string_dropped")]
    (warning,) = _drop_warnings(caplog)
    assert warning.cut is True
    assert SAMPLE_TEXT[:40] not in warning.getMessage()


@pytest.mark.parametrize("state_updates", ["\n", ""], ids=["newline", "empty"])
def test_tool_call_a_cut_blank_state_updates_is_lost_state(
    counters, caplog, state_updates
):
    """What the provider cut could have carried state, so even a blank value
    counts as ``string_dropped`` and warns; only an uncut blank is
    ``absent_defaulted``."""
    with caplog.at_level(logging.WARNING, logger=so.logger.name):
        parsed = _parse_schema_tool_call(
            _tool_call(state_updates), TerminalResponse, cut=True
        )
    assert parsed.state_updates.model_fields_set == set()
    assert counters.repairs() == [_repair("string_dropped")]
    (warning,) = _drop_warnings(caplog)
    assert warning.cut is True


def test_tool_call_other_string_is_dropped_counted_and_logged_without_content(
    counters, caplog
):
    secret = "not xml at all"
    with caplog.at_level(logging.WARNING, logger=so.logger.name):
        parsed = _parse_schema_tool_call(_tool_call(secret), TerminalResponse)
    assert parsed.state_updates.final_summary_update is None
    assert counters.repairs() == [_repair("string_dropped")]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == _drop_warnings(caplog) and len(warnings) == 1
    (warning,) = warnings
    assert secret not in warning.getMessage()
    assert "TerminalResponse" in warning.getMessage()
    assert (warning.schema, warning.length, warning.cut) == (
        "TerminalResponse",
        len(secret),
        False,
    )


def test_tool_call_too_deep_value_is_dropped_not_raised(counters):
    parsed = _parse_schema_tool_call(_tool_call(TOO_DEEP), TerminalResponse)
    assert parsed.state_updates.final_summary_update is None
    assert parsed.state_updates.documentation_links == []
    assert parsed.state_updates.model_fields_set == set()
    # K is kept raw (#1823), so the recovery stands and only K is reset.
    assert counters.repairs() == [_repair("xml_recovered")]


def test_tool_call_absent_state_updates_is_defaulted_and_counted(counters):
    parsed = _parse_schema_tool_call(_tool_call(), TerminalResponse)
    assert parsed.state_updates.final_summary_update is None
    assert counters.repairs() == [_repair("absent_defaulted")]


def test_tool_call_dict_state_updates_unchanged_and_uncounted(counters):
    parsed = _parse_schema_tool_call(
        _tool_call({"final_summary_update": "done"}), TerminalResponse
    )
    assert parsed.state_updates.final_summary_update == "done"
    assert counters.repairs() == []


@pytest.mark.parametrize(
    "state_updates, expected, repair",
    [
        (REAL_SAMPLE, SAMPLE_TEXT, "xml_recovered"),
        ("not xml", None, "string_dropped"),
        ([1], None, "non_object_dropped"),
        ([], None, "absent_defaulted"),
        ("", None, "absent_defaulted"),
        (0, None, "absent_defaulted"),
    ],
    ids=["recovered", "dropped", "non-empty-list", "empty-list", "blank", "zero"],
)
def test_text_path(counters, state_updates, expected, repair):
    text = json.dumps({"agent_response": "Resolved.", "state_updates": state_updates})
    parsed = _parse_text_as_schema(text, TerminalResponse)
    assert parsed.state_updates.final_summary_update == expected
    assert counters.repairs() == [_repair(repair)]


def _llm(content: str = "", *, stop_reason: StopReason, tool_calls=None):
    return LLMResponse(
        content=content,
        confidence=0.9,
        provider="test",
        model="test-model",
        tokens_used=10,
        response_time_ms=5,
        tool_calls=tool_calls,
        stop_reason=stop_reason,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state_updates, stop_reason, expected, repair",
    [
        (REAL_SAMPLE, StopReason.STOP, SAMPLE_TEXT, "xml_recovered"),
        ("not xml at all", StopReason.STOP, None, "string_dropped"),
        (REAL_SAMPLE, StopReason.MAX_TOKENS, None, "string_dropped"),
        ([1], StopReason.STOP, None, "non_object_dropped"),
        ([], StopReason.STOP, None, "absent_defaulted"),
    ],
    ids=["recovered", "dropped", "cut-never-recovered", "non-empty-list", "empty-list"],
)
async def test_single_shot_path(counters, state_updates, stop_reason, expected, repair):
    from faultmaven.infrastructure.llm.structured_output_capability import (
        StructuredOutputCapability,
        StructuredOutputMode,
        StructuredOutputStrategy,
    )

    content = json.dumps(
        {"agent_response": "Resolved.", "state_updates": state_updates}
    )
    provider = MagicMock()
    provider.route = AsyncMock(return_value=_llm(content, stop_reason=stop_reason))
    provider.get_structured_output_strategy = MagicMock(
        return_value=StructuredOutputStrategy(
            capability=StructuredOutputCapability.BEST_EFFORT,
            mode=StructuredOutputMode.JSON_OBJECT,
            include_schema_in_prompt=True,
            response_format={"type": "json_object"},
        )
    )
    repo = MagicMock()
    repo.save = AsyncMock()
    engine = MilestoneEngine(
        llm_provider=provider, repository=repo, investigation_tools=MagicMock()
    )
    parsed = await engine.generator._generate_structured_output_inner(
        "p", TerminalResponse, redaction_ctx=disabled_redaction()
    )
    assert parsed.state_updates.final_summary_update == expected
    assert counters.repairs() == [_repair(repair)]


async def _tool_loop(*responses: LLMResponse):
    """Drive ``_tool_augmented_generate`` the way test_response_synthesis_1442
    does. A cut response is answered again by the truncation retry, so the
    last response repeats for as long as the loop asks."""
    queue = list(responses)

    async def _generate(**_kwargs):
        return queue.pop(0) if len(queue) > 1 else queue[0]

    provider = AsyncMock()
    provider.route = AsyncMock(side_effect=_generate)
    repo = MagicMock()
    repo.save = AsyncMock()
    engine = MilestoneEngine(
        llm_provider=provider, repository=repo, investigation_tools=MagicMock()
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "search_file",
                "description": "Search files",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]
    return await engine.generator._tool_augmented_generate(
        prompt=vetted("p"),
        schema_model=TerminalResponse,
        investigation_tools=tools,
        tool_context=MagicMock(),
        redaction_ctx=disabled_redaction(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop_reason, expected, repair",
    [
        (StopReason.TOOL_CALLS, SAMPLE_TEXT, "xml_recovered"),
        (StopReason.MAX_TOKENS, None, "string_dropped"),
    ],
    ids=["recovered", "cut-never-recovered"],
)
async def test_tool_loop_schema_call(counters, stop_reason, expected, repair):
    parsed = await _tool_loop(
        _llm(stop_reason=stop_reason, tool_calls=[_tool_call(REAL_SAMPLE)])
    )
    assert parsed.state_updates.final_summary_update == expected
    assert counters.repairs() == [_repair(repair)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop_reason, expected, repair",
    [
        (StopReason.STOP, SAMPLE_TEXT, "xml_recovered"),
        (StopReason.MAX_TOKENS, None, "string_dropped"),
    ],
    ids=["recovered", "cut-never-recovered"],
)
async def test_tool_loop_forced_text_parse(counters, stop_reason, expected, repair):
    """The loop's third parse site: after the nudge, the model still answers in
    text, and that text is parsed as the schema."""
    body = json.dumps({"agent_response": "Resolved.", "state_updates": REAL_SAMPLE})
    parsed = await _tool_loop(
        _llm("I will answer in prose.", stop_reason=StopReason.STOP),
        _llm(body, stop_reason=stop_reason),
    )
    assert parsed.state_updates.final_summary_update == expected
    assert counters.repairs() == [_repair(repair)]


@pytest.mark.parametrize(
    "state_updates",
    [[], 0, False, "", " ", 1.5, True, "[]"],
    ids=[
        "empty-list",
        "zero",
        "false",
        "empty-string",
        "blank-string",
        "float",
        "true",
        "string-decoded-to-empty-list",
    ],
)
def test_tool_call_value_that_cannot_carry_state_is_absent_defaulted_silently(
    counters, caplog, state_updates
):
    """fm#1802: nothing that could have carried a state field was lost, so it
    is counted as ``absent_defaulted``, like ``null``, without a warning; and it
    never fails the turn."""
    with caplog.at_level(logging.WARNING, logger=so.logger.name):
        parsed = _parse_schema_tool_call(_tool_call(state_updates), TerminalResponse)
    assert parsed.state_updates.model_fields_set == set()
    assert counters.repairs() == [_repair("absent_defaulted")]
    assert counters.outcomes() == [{"schema": SCHEMA, "outcome": "clean"}]
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


@pytest.mark.parametrize(
    "state_updates",
    [[{"final_summary_update": "S"}], [1], [{}], "[1]"],
    ids=[
        "list-of-state-object",
        "list-of-number",
        "list-of-empty-object",
        "string-decoded-to-list",
    ],
)
def test_tool_call_non_empty_list_is_dropped_counted_and_warned_not_raised(
    counters, caplog, state_updates
):
    """fm#1802: a non-empty list could have carried state, so it is lost state:
    counted as such and warned once, and the turn no longer fails."""
    with caplog.at_level(logging.WARNING, logger=so.logger.name):
        parsed = _parse_schema_tool_call(_tool_call(state_updates), TerminalResponse)
    assert parsed.state_updates.model_fields_set == set()
    assert counters.repairs() == [_repair("non_object_dropped")]
    assert counters.outcomes() == [{"schema": SCHEMA, "outcome": "clean"}]
    (warning,) = _drop_warnings(caplog)
    assert (warning.schema, warning.type) == (SCHEMA, "list")


_LEAK_S = '<parameter name="final_summary_update">S'
_LEAK_LINKS = '<parameter name="documentation_links">["https://x"]'
_LEAK_LINKS_AS_TEXT = '<parameter name="documentation_links">"https://x"'
_LEAK_MILESTONES = '<parameter name="milestones">{"symptom_verified": true}'
_HYP = {
    "statement": "disk full",
    "category": "database",
    "likelihood": 0.4,
    "rationale": "df shows 100%",
}
_BAD_HYP = {**_HYP, "statement": "net", "likelihood": 500}
_MILESTONES = {"milestones": {"symptom_verified": True}}
_D = InvestigationResponse_Diagnosis


@pytest.mark.parametrize(
    "schema, state_updates, siblings, outcome, kept, reset",
    [
        (
            TerminalResponse,
            _LEAK_S,
            {"documentation_links": "https://x"},
            "pruned",
            {"final_summary_update": "S"},
            ["documentation_links"],
        ),
        (
            TerminalResponse,
            _LEAK_LINKS,
            {"final_summary_update": "[1] disk full on api-3"},
            "clean",
            {
                "documentation_links": ["https://x"],
                "final_summary_update": "[1] disk full on api-3",
            },
            [],
        ),
        (
            TerminalResponse,
            _LEAK_LINKS_AS_TEXT,
            {"final_summary_update": "S"},
            "pruned",
            {"final_summary_update": "S"},
            ["documentation_links"],
        ),
        (
            _D,
            _LEAK_MILESTONES,
            {"hypotheses_to_add": [_HYP, _BAD_HYP]},
            "pruned",
            {**_MILESTONES, "hypotheses_to_add": [_HYP]},
            [],
        ),
        (
            _D,
            _LEAK_MILESTONES,
            {"journal_entries": [{"entry_type": "findng", "content": "disk full"}]},
            "clean",
            {
                **_MILESTONES,
                "journal_entries": [{"entry_type": "finding", "content": "disk full"}],
            },
            [],
        ),
        (
            TerminalResponse,
            {"final_summary_update": "S", "documentation_links": "https://x"},
            {},
            "pruned",
            {"final_summary_update": "S"},
            ["documentation_links"],
        ),
        (
            _D,
            {"hypotheses_to_add": [_HYP], "outcome": "not-a-turn-outcome-value"},
            {},
            "pruned",
            {"hypotheses_to_add": [_HYP]},
            ["outcome"],
        ),
        (
            TerminalResponse,
            {"final_summary_update": "S", "documentation_links": ["https://x"]},
            {},
            "clean",
            {"final_summary_update": "S", "documentation_links": ["https://x"]},
            [],
        ),
        (
            TerminalResponse,
            _LEAK_S,
            {"documentation_links": ["https://x"]},
            "clean",
            {"final_summary_update": "S", "documentation_links": ["https://x"]},
            [],
        ),
        (
            TerminalResponse,
            _LEAK_LINKS,
            {"final_summary_update": "disk full on api-3"},
            "clean",
            {
                "documentation_links": ["https://x"],
                "final_summary_update": "disk full on api-3",
            },
            [],
        ),
    ],
    ids=[
        "leaked-S-bad-links-sibling",
        "leaked-links-sibling-text-like-json-kept",
        "leaked-K-wrong-type-good-sibling",
        "leaked-list-sibling-one-bad-entry",
        "leaked-sibling-enum-typo",
        "dict-S-bad-links",
        "dict-good-hypothesis-bad-outcome",
        "dict-all-valid",
        "leaked-S-good-links-sibling",
        "leaked-links-good-summary-sibling",
    ],
)
def test_tool_call_an_invalid_state_field_costs_that_field_only(
    counters, schema, state_updates, siblings, outcome, kept, reset
):
    """fm#1803: every leaked sibling is lifted, and the ladder decides what an
    invalid one costs, as it does inside a delivered object. A list entry is
    pruned alone, a typo in a property that carries a direct ``enum`` is
    corrected, and any other invalid state field (``outcome`` with any value
    outside its enum included) costs that field and nothing else, never the
    rest of ``state_updates``."""
    parsed = _parse_schema_tool_call(_tool_call(state_updates, **siblings), schema)
    state = parsed.state_updates
    assert state.model_dump(mode="json", exclude_none=True, exclude_defaults=True) == (
        kept
    )
    for field in reset:
        # Deleted, not nulled: the field takes its default and is not "set".
        assert field not in state.model_fields_set
        default = type(state).model_fields[field].get_default(call_default_factory=True)
        assert getattr(state, field) == default
    leaked = isinstance(state_updates, str)
    assert counters.repairs() == (
        [{"schema": schema.__name__, "repair": "xml_recovered"}] if leaked else []
    )
    assert counters.outcomes() == [{"schema": schema.__name__, "outcome": outcome}]


def test_text_path_an_invalid_leaked_sibling_costs_that_field_only(counters):
    text = json.dumps(
        {
            "agent_response": "Resolved.",
            "state_updates": _LEAK_S,
            "documentation_links": "https://x",
        }
    )
    parsed = _parse_text_as_schema(text, TerminalResponse)
    assert parsed.state_updates.final_summary_update == "S"
    assert "documentation_links" not in parsed.state_updates.model_fields_set
    assert counters.repairs() == [_repair("xml_recovered")]
    assert counters.outcomes() == [{"schema": SCHEMA, "outcome": "pruned"}]


def test_non_dict_body_is_returned_unchanged():
    assert _normalize_state_updates([1], TerminalResponse) == ([1], None)


def test_repair_vocabulary_is_pinned():
    tree = ast.parse(inspect.getsource(_normalize_state_updates))
    recorded = {
        node.value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "repair" for t in node.targets)
        and isinstance(node.value, ast.Constant)
    }
    assert recorded, "found no repair literals to pin"
    assert recorded == set(STATE_UPDATES_REPAIRS)


# fm#1822 / fm#1823: the decode before validation is schema-directed. The
# table is driven through _parse_schema_tool_call; each row asserts the
# plan's design column as revision 1 amends it (field: its value on the parsed
# response). A text position keeps a number, a bool, prose and anything only a
# repair makes JSON; a string that is, parsed whole, JSON null, a JSON string,
# an object or an array arrived encoded inside JSON arguments, and is decoded.
_LEAK_LINKS_JSON = '<parameter name="documentation_links">["https://a"]'
_LEAK_LINKS_URL = '<parameter name="documentation_links">https://docs.example/runbook'
_LEAK_LINKS_EMPTY = '<parameter name="documentation_links">'
_LEAK_TEXT = '<parameter name="final_summary_update">'
_DEEP = "[" * 1200
_ENVELOPE = json.dumps(
    {"agent_response": "Case closed.", "state_updates": {"final_summary_update": "S"}}
)


def _su(**fields):
    return {"agent_response": "x", "state_updates": fields}


def _nested(depth: int) -> str:
    return "[" * depth + "]" * depth


_TEXT_FIRST_ROWS = [
    (
        "text-like-list",
        _su(final_summary_update="[1] disk full on api-3"),
        {"final_summary_update": "[1] disk full on api-3"},
    ),
    ("text-number", _su(final_summary_update="42"), {"final_summary_update": "42"}),
    ("text-true", _su(final_summary_update="true"), {"final_summary_update": "true"}),
    # An object or an array a text field rejects costs that field (pruned).
    (
        "text-object",
        _su(final_summary_update='{"a": 1}'),
        {"final_summary_update": None},
    ),
    (
        "text-array",
        _su(final_summary_update='["a","b"]'),
        {"final_summary_update": None},
    ),
    ("text-null", _su(final_summary_update="null"), {"final_summary_update": None}),
    (
        "text-double-encoded",
        _su(final_summary_update='"quoted"'),
        {"final_summary_update": "quoted"},
    ),
    (
        "list-json-string",
        _su(documentation_links='["https://a","https://b"]'),
        {"documentation_links": ["https://a", "https://b"]},
    ),
    (
        "list-stray-closer",
        _su(documentation_links='["https://a"]}'),
        {"documentation_links": ["https://a"]},
    ),
    (
        "list-xml-closer",
        _su(documentation_links='["https://a"]</parameter></invoke>'),
        {"documentation_links": ["https://a"]},
    ),
    (
        "state-updates-json-string",
        {"agent_response": "x", "state_updates": '{"final_summary_update":"[1] disk"}'},
        {"final_summary_update": "[1] disk"},
    ),
    (
        "agent-response-text-like-list",
        {"agent_response": "[1] see below", "state_updates": {}},
        {"agent_response": "[1] see below"},
    ),
    # An answer that decodes to no text is blanked, for the tool loop to
    # synthesize and the text path to refuse (the tests below the table).
    (
        "agent-response-null",
        {"agent_response": "null", "state_updates": {}},
        {"agent_response": ""},
    ),
    (
        "agent-response-envelope",
        {"agent_response": _ENVELOPE, "state_updates": {}},
        {"agent_response": "", "final_summary_update": None},
    ),
    (
        "double-encoded-arguments",
        json.dumps(
            {
                "agent_response": "All good",
                "state_updates": {"final_summary_update": "S"},
            }
        ),
        {"agent_response": "All good", "final_summary_update": "S"},
    ),
    # The leaked value K is raw XML text, not JSON: a text field keeps it
    # verbatim (#1799), whatever JSON it spells.
    (
        "leaked-text-keeps-null",
        {"agent_response": "x", "state_updates": _LEAK_TEXT + "null"},
        {"final_summary_update": "null"},
    ),
    (
        "leaked-text-keeps-number",
        {"agent_response": "x", "state_updates": _LEAK_TEXT + "42"},
        {"final_summary_update": "42"},
    ),
    (
        "leaked-text-keeps-object",
        {"agent_response": "x", "state_updates": _LEAK_TEXT + '{"a": 1}'},
        {"final_summary_update": '{"a": 1}'},
    ),
    # A leaked sibling is a JSON argument like any delivered value.
    (
        "leaked-sibling-null",
        {
            "agent_response": "x",
            "state_updates": _LEAK_LINKS_JSON,
            "final_summary_update": "null",
        },
        {"documentation_links": ["https://a"], "final_summary_update": None},
    ),
    (
        "leaked-links-and-text-like-list-sibling",
        {
            "agent_response": "x",
            "state_updates": _LEAK_LINKS_JSON,
            "final_summary_update": "[1] disk full on api-3",
        },
        {
            "documentation_links": ["https://a"],
            "final_summary_update": "[1] disk full on api-3",
        },
    ),
    (
        "leaked-links-and-number-sibling",
        {
            "agent_response": "x",
            "state_updates": _LEAK_LINKS_JSON,
            "final_summary_update": "42",
        },
        {"documentation_links": ["https://a"], "final_summary_update": "42"},
    ),
    (
        "leaked-text-and-list-sibling-json-string",
        {
            "agent_response": "x",
            "state_updates": _LEAK_S,
            "documentation_links": '["https://y"]',
        },
        {"final_summary_update": "S", "documentation_links": ["https://y"]},
    ),
    (
        "leaked-links-url-keeps-sibling",
        {
            "agent_response": "x",
            "state_updates": _LEAK_LINKS_URL,
            "final_summary_update": "S",
        },
        {"final_summary_update": "S", "documentation_links": []},
    ),
    (
        "leaked-links-empty-keeps-sibling",
        {
            "agent_response": "x",
            "state_updates": _LEAK_LINKS_EMPTY,
            "final_summary_update": "S",
        },
        {"final_summary_update": "S", "documentation_links": []},
    ),
    (
        "leaked-links-too-deep-keeps-sibling",
        {
            "agent_response": "x",
            "state_updates": '<parameter name="documentation_links">' + _DEEP,
            "final_summary_update": "S",
        },
        {"final_summary_update": "S", "documentation_links": []},
    ),
    (
        "leaked-links-too-deep-alone",
        {
            "agent_response": "x",
            "state_updates": '<parameter name="documentation_links">' + _DEEP,
        },
        {"final_summary_update": None, "documentation_links": []},
    ),
    (
        "delivered-links-too-deep",
        _su(documentation_links=_DEEP),
        {"documentation_links": []},
    ),
    (
        "delivered-text-too-deep",
        _su(final_summary_update=_DEEP),
        {"final_summary_update": _DEEP},
    ),
    # #3249: the closed state object leads and the stray brace is a rest that
    # does not parse, so the object is recovered and nothing is lifted.
    (
        "stray-brace-at-the-end",
        {"agent_response": "x", "state_updates": '{"final_summary_update":"S"}}'},
        {"final_summary_update": "S"},
    ),
]

# A JSON-encoded links value nested past the depth bound is not decodable, at
# any depth: neither Pydantic's recursion limit (an error with an empty
# location, from about 200 levels) nor the ladder's deepcopy (from about 500)
# ever sees it. It costs its own field, the sibling S is kept, nothing raises.
_DEPTH_ROWS = [
    row
    for depth in (150, 250, 300, 600, 800, 1200)
    for row in (
        (
            f"delivered-links-depth-{depth}",
            _su(documentation_links=_nested(depth), final_summary_update="S"),
            {"final_summary_update": "S", "documentation_links": []},
        ),
        (
            f"leaked-links-depth-{depth}",
            {
                "agent_response": "x",
                "state_updates": '<parameter name="documentation_links">'
                + _nested(depth),
                "final_summary_update": "S",
            },
            {"final_summary_update": "S", "documentation_links": []},
        ),
    )
]


def _check(parsed, expected):
    for name, want in expected.items():
        owner = parsed if name == "agent_response" else parsed.state_updates
        assert getattr(owner, name) == want, name


def _tool_call_of(args, name: str = "TerminalResponse") -> ToolCall:
    return ToolCall(
        id="c1",
        type="function",
        function={"name": name, "arguments": json.dumps(args)},
    )


@pytest.mark.parametrize(
    "args, expected",
    [r[1:] for r in _TEXT_FIRST_ROWS + _DEPTH_ROWS],
    ids=[r[0] for r in _TEXT_FIRST_ROWS + _DEPTH_ROWS],
)
def test_tool_call_decodes_only_what_the_schema_does_not_take_as_text(args, expected):
    parsed = _parse_schema_tool_call(_tool_call_of(args), TerminalResponse)
    _check(parsed, expected)


# Rows that show each caller passes the schema to the decode, and decodes an
# argument object encoded twice.
_CALLER_ROWS = [
    "text-like-list",
    "text-number",
    "agent-response-text-like-list",
    "leaked-links-and-text-like-list-sibling",
    "leaked-links-url-keeps-sibling",
    "double-encoded-arguments",
]
_CALLER_PARAMS = [r[1:] for r in _TEXT_FIRST_ROWS if r[0] in _CALLER_ROWS]
_CALLER_IDS = [r[0] for r in _TEXT_FIRST_ROWS if r[0] in _CALLER_ROWS]


@pytest.mark.parametrize("args, expected", _CALLER_PARAMS, ids=_CALLER_IDS)
def test_text_path_decodes_only_what_the_schema_does_not_take_as_text(args, expected):
    parsed = _parse_text_as_schema(json.dumps(args), TerminalResponse)
    _check(parsed, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("args, expected", _CALLER_PARAMS, ids=_CALLER_IDS)
async def test_single_shot_path_decodes_only_what_the_schema_does_not_take_as_text(
    args, expected
):
    from faultmaven.infrastructure.llm.structured_output_capability import (
        StructuredOutputCapability,
        StructuredOutputMode,
        StructuredOutputStrategy,
    )

    provider = MagicMock()
    provider.route = AsyncMock(
        return_value=_llm(json.dumps(args), stop_reason=StopReason.STOP)
    )
    provider.get_structured_output_strategy = MagicMock(
        return_value=StructuredOutputStrategy(
            capability=StructuredOutputCapability.BEST_EFFORT,
            mode=StructuredOutputMode.JSON_OBJECT,
            include_schema_in_prompt=True,
            response_format={"type": "json_object"},
        )
    )
    repo = MagicMock()
    repo.save = AsyncMock()
    engine = MilestoneEngine(
        llm_provider=provider, repository=repo, investigation_tools=MagicMock()
    )
    parsed = await engine.generator._generate_structured_output_inner(
        "p", TerminalResponse, redaction_ctx=disabled_redaction()
    )
    _check(parsed, expected)


def test_a_json_string_list_of_models_decodes_and_its_text_stays_text():
    """An item's ``statement`` that starts like JSON is text; the list that
    carries it, delivered as a JSON string, is decoded."""
    hyp = {**_HYP, "statement": "[2] pods restarted"}
    args = {
        "agent_response": "x",
        "state_updates": {"hypotheses_to_add": json.dumps([hyp])},
    }
    call = ToolCall(
        id="c1",
        type="function",
        function={
            "name": "InvestigationResponse_Diagnosis",
            "arguments": json.dumps(args),
        },
    )
    parsed = _parse_schema_tool_call(call, InvestigationResponse_Diagnosis)
    added = parsed.state_updates.hypotheses_to_add
    assert [h.statement for h in added] == ["[2] pods restarted"]


@pytest.mark.parametrize("answer", ["null", _ENVELOPE], ids=["null", "envelope"])
def test_text_path_refuses_an_answer_that_decodes_to_no_text(answer):
    """The text path escalates rather than show the user ``null`` or an encoded
    envelope; ``"[1] see below"`` is kept there (the caller rows above)."""
    text = json.dumps({"agent_response": answer, "state_updates": {}})
    with pytest.raises(ValueError, match="empty agent_response"):
        _parse_text_as_schema(text, TerminalResponse)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["null", _ENVELOPE], ids=["null", "envelope"])
async def test_tool_loop_synthesizes_an_answer_that_decodes_to_no_text(answer):
    call = _tool_call_of({"agent_response": answer, "state_updates": {}})
    parsed = await _tool_loop(
        _llm(stop_reason=StopReason.TOOL_CALLS, tool_calls=[call])
    )
    assert parsed.agent_response == RESPONSE_EMPTY_TEXT
    assert is_agent_response_synthesized(parsed)


def test_a_json_string_list_with_a_raw_newline_in_a_string_decodes():
    """Every decode is ``strict=False``, as the outer parse is: a raw newline
    inside a JSON-encoded list's string does not cost the list."""
    raw = (
        '[{"statement": "disk full", "category": "database", "likelihood": 0.4,'
        ' "rationale": "line1\nline2"}]'
    )
    with pytest.raises(json.JSONDecodeError):
        json.loads(raw)  # the strict parse refuses it
    args = {"agent_response": "x", "state_updates": {"hypotheses_to_add": raw}}
    parsed = _parse_schema_tool_call(
        _tool_call_of(args, "InvestigationResponse_Diagnosis"), _D
    )
    added = parsed.state_updates.hypotheses_to_add
    assert [h.rationale for h in added] == ["line1\nline2"]


@pytest.mark.parametrize(
    "need_id, after_parse, validated",
    [("null", None, None), ("0", "0", "new_index_0")],
    ids=["null-is-absent", "digit-stays-text"],
)
def test_an_id_ref_spelled_null_is_absent_and_a_digit_stays_text(
    need_id, after_parse, validated
):
    """A ``"null"`` id is JSON null, not the text ``null``: kept as text, it
    would turn a create into an update of a need that does not exist. ``"0"``
    stays text through the decode, and the ``IdRef`` validator coerces it."""

    def args():
        need = {
            "need_id": need_id,
            "purpose": "symptom_verification",
            "request_text": "q",
            "rationale": "r",
        }
        return _su(evidence_need_updates=[need])

    decoded = _parse_nested_json(args(), _D)
    assert decoded["state_updates"]["evidence_need_updates"][0]["need_id"] == (
        after_parse
    )
    parsed = _parse_schema_tool_call(
        _tool_call_of(args(), "InvestigationResponse_Diagnosis"), _D
    )
    needs = parsed.state_updates.evidence_need_updates
    assert [n.need_id for n in needs] == [validated]


class _NoSchema:
    """A type Pydantic cannot build a schema for."""


def _raise_attribute_error(value):
    return value.no_such_attribute


@pytest.mark.parametrize(
    "annotation",
    [_NoSchema, Annotated[str, BeforeValidator(_raise_attribute_error)]],
    ids=["unbuildable", "validator-raises-attribute-error"],
)
def test_accepts_text_is_total(annotation):
    """Any exception answers "not text", and the value takes the JSON decode."""
    assert so._accepts_text(annotation, "x") is False
    assert so._decode_against('["a"]', annotation) == ["a"]
    assert so._decode_against("prose", annotation) == "prose"
