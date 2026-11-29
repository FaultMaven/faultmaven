"""``case_evidence_search``'s question, under ``KB_QUERY_MAX_CHARS`` (#3116 B5b).

On ``main`` the question went to the evidence store whole, sanitized and
embedded at any length; ``kb_qa`` already refused one over the limit before any
call. Now ``case_evidence_search`` does too, in ``kb_qa``'s words, and its
schema states the limit.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.models.interfaces import KB_QUERY_MAX_CHARS
from faultmaven.modules.agent.tools.base import ToolContext
from faultmaven.modules.agent.tools.kb_tool_adapter import CaseEvidenceQAAdapter
from tests.model_content import disabled_redaction
from tests.wallclock import assert_linear_growth

pytestmark = pytest.mark.unit


def _context() -> ToolContext:
    return ToolContext(
        session_id="sess_1",
        case_id="case_1",
        enterprise_id="org_1",
        user_id="user_1",
        redaction_ctx=disabled_redaction(),
    )


def _adapter() -> CaseEvidenceQAAdapter:
    return CaseEvidenceQAAdapter(MagicMock(_arun=AsyncMock(return_value="found")))


def _run(coroutine):
    """A coroutine that never suspends, run to its value."""
    try:
        coroutine.send(None)
    except StopIteration as done:
        return done.value
    raise AssertionError("the call suspended")


async def test_a_longer_question_is_refused_with_no_call():
    adapter = _adapter()
    length = KB_QUERY_MAX_CHARS + 1

    result = await adapter.execute_with_context({"question": "a" * length}, _context())

    assert not result.success
    assert result.error == (
        f"Case evidence search not run: the question is {length} characters and "
        f"the limit is {KB_QUERY_MAX_CHARS}. Ask one focused question (a symptom, "
        "an error message, a component), not pasted output. This says nothing "
        "about what the case's evidence holds."
    )
    adapter._wrapped._arun.assert_not_awaited()


async def test_a_question_at_the_limit_runs():
    adapter = _adapter()

    result = await adapter.execute_with_context(
        {"question": "a" * KB_QUERY_MAX_CHARS}, _context()
    )

    assert result.success and result.data == "found"
    adapter._wrapped._arun.assert_awaited_once()


def test_the_schema_states_the_limit():
    question = _adapter().parameters_schema["properties"]["question"]["description"]
    assert question.endswith(f"At most {KB_QUERY_MAX_CHARS} characters.")


@pytest.mark.performance
def test_the_refusal_is_linear_in_the_question():
    """Led by a space, so the strip copies the question: the refusal costs
    that copy and reaches no store at any size."""
    adapter = _adapter()

    def ask(question: str):
        result = _run(adapter.execute_with_context({"question": question}, _context()))
        assert not result.success

    assert_linear_growth(
        ask,
        lambda n: " " + "a" * n,
        small=64 * KB_QUERY_MAX_CHARS,
        step=8,
        max_escalations=0,
        undecided_repeats=2,
        # The strip's copy of a 4 MB question would fault in fresh pages on
        # every call and read as growth (tests/wallclock/growth.py, #1991):
        # benchmark run 46260723498 read 30.8x without this.
        settle_bytes=lambda top: 2 * top,
        label="case_evidence_search's refusal",
    )
    adapter._wrapped._arun.assert_not_called()
