"""The synthesis budget must agree with the ceiling that actually binds.

``SYNTHESIS_MAX_TOKENS`` is not the real limit on a synthesized answer: the
engine cuts every tool result to ``StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS``.
Text past that is generated, paid for and discarded, and a budget short of it
clips the answer first. Two constants in different modules have to stay in step,
so this pins the agreement in both directions.

The chars/token figure is measured on real synthesis calls: 7285/1774,
5261/1346 and 7729/1970 give 3.91-4.11.
"""

from types import SimpleNamespace

import pytest

from faultmaven.core.investigation.milestone_engine.generation import (
    StructuredOutputGenerator,
)
from faultmaven.infrastructure.llm.truncation import generate_with_truncation_retry
from faultmaven.modules.agent.tools.document_qa_tool import (
    SYNTHESIS_MAX_TOKENS,
    SYNTHESIS_MAX_TOKENS_CEILING,
)

pytestmark = pytest.mark.unit

#: The sparsest measured encoding: the most text the budget can write.
MAX_CHARS_PER_TOKEN = 4.107

#: Slack is right, the encoding varies per answer, but a budget that writes
#: half again as much as is ever accepted is not sized to this pipeline.
MAX_OVERSHOOT = 1.5


def test_the_budget_fills_the_tool_result_cap_and_not_much_more():
    cap = StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS
    reachable = SYNTHESIS_MAX_TOKENS * MAX_CHARS_PER_TOKEN

    assert cap <= reachable <= cap * MAX_OVERSHOOT


async def test_the_retry_ceiling_still_permits_a_retry():
    """A ceiling at or below the budget removes the retry rather than shrinking
    it (#1094), and nothing errors: the answer is just quietly short."""
    caps: list = []

    async def call(max_tokens: int):
        caps.append(max_tokens)
        return SimpleNamespace(content="partial", is_truncated=len(caps) == 1)

    await generate_with_truncation_retry(
        call,
        max_tokens=SYNTHESIS_MAX_TOKENS,
        ceiling=SYNTHESIS_MAX_TOKENS_CEILING,
        label="test",
    )

    assert len(caps) == 2 and caps[1] > caps[0]
