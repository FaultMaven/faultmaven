"""An answer written after gathering is given ``ANSWER_SECONDS`` a call (#3625).

Where tools switch a model's reasoning off, a call without tools writes the
answer, and that call reasons: about a quarter of the measured ones ran past the
shipped 30 s base timeout. The attempt was cut there, asked once more, cut again,
and the turn failed with nothing saved, though most of its time was left.

The rig is #2319's: the real engine, router, registry and dispatch over a stub
adapter, on a virtual clock. Each pin names the mutant it fails on.
"""

import asyncio
import json

import pytest

from faultmaven.core.investigation.milestone_engine import generation
from faultmaven.core.investigation.milestone_engine.tool_messages import (
    FINISH_GATHERING_TOOL,
)
from faultmaven.infrastructure.llm.providers import StopReason
from faultmaven.infrastructure.llm.providers.base import LLMResponse, ToolCall
from tests.integration.core.virtual_time.test_tool_loop_deadline_handoff_2319 import (  # noqa: F401 - autouse fixtures
    HANG,
    RETRY_EXHAUSTED,
    _no_metering,
    _no_network,
    _virtual_clocks,
    adapter,
    build_router,
    run_turn,
    sends,
)
from tests.wallclock import virtual_now

pytestmark = [pytest.mark.integration, pytest.mark.llm]

BASE = 30.0


def _reply(content="", *calls):
    return LLMResponse(
        content=content,
        confidence=0.95,
        provider="stub",
        model="stub-model",
        tokens_used=1,
        response_time_ms=1,
        stop_reason=StopReason.TOOL_CALLS if calls else StopReason.UNKNOWN,
        tool_calls=[
            ToolCall(
                id=f"call_{name}",
                type="function",
                function={"name": name, "arguments": "{}"},
            )
            for name in calls
        ]
        or None,
    )


def gathers_then_answers(answer_after, *, gather_after=0.0, disables=True):
    """A provider whose loop sends take ``gather_after`` and whose answers take
    ``answer_after`` seconds."""
    stub = adapter("openai")

    async def _generate(**kwargs):
        if kwargs.get("tools"):
            stub.sends.append(("tool_loop", virtual_now()))
            await asyncio.sleep(gather_after)
            return _reply("", FINISH_GATHERING_TOOL)
        stub.sends.append(("single", virtual_now()))
        await asyncio.sleep(answer_after)
        return _reply(json.dumps({"agent_response": "Allow the frontend."}))

    stub._generate = _generate
    stub.tools_disable_reasoning = lambda model=None: disables
    return stub


async def turn(monkeypatch, stub, *, base=BASE, overrides=None, agent_timeout=120.0):
    router = build_router(monkeypatch, [stub], request_timeout=base)
    monkeypatch.setattr(
        router.settings.llm, "provider_timeout_overrides", overrides or {}
    )
    return await run_turn(
        router,
        agent_timeout=agent_timeout,
        fallback_prompt_builder=lambda gathered, **kw: "why is node-3 NotReady?",
    )


@pytest.mark.asyncio
class TestTheAnswerIsGivenItsTime:
    async def test_an_answer_longer_than_the_base_timeout_is_kept(self, monkeypatch):
        """45 s against the shipped 30 s base: answered on the first call. On
        ``8d16c0e08`` both calls are cut and the turn fails. Mutant: no
        ``allow_call_time`` around the answer's send."""
        stub = gathers_then_answers(45.0)

        outcome = await turn(monkeypatch, stub)

        assert outcome.code == "answered"
        assert outcome.elapsed == pytest.approx(45.0)
        assert len(sends(stub, "single")) == 1

    async def test_a_hung_answer_is_cut_and_asked_once_more(self, monkeypatch):
        """Cut at ``ANSWER_SECONDS``, asked once more, then a coded failure
        inside the turn. Mutant: the answer's calls unbounded."""
        stub = gathers_then_answers(HANG)

        outcome = await turn(monkeypatch, stub)

        assert outcome.code == RETRY_EXHAUSTED
        assert len(sends(stub, "single")) == 2
        assert outcome.elapsed == pytest.approx(2 * generation.ANSWER_SECONDS + 2)

    async def test_a_gathering_send_keeps_the_base_timeout(self, monkeypatch):
        """A search that hangs is cut at 30 s, as before, and the answer is
        still written. Mutant: ``allow_call_time`` around the whole step."""
        stub = gathers_then_answers(45.0, gather_after=HANG)

        outcome = await turn(monkeypatch, stub)

        assert sends(stub, "tool_loop") == [0.0]
        assert sends(stub, "single") == [pytest.approx(BASE)]
        assert outcome.code == "answered"

    async def test_slow_gathering_leaves_a_whole_answer(self, monkeypatch):
        """Gathering that spends all it may still leaves the slowest measured
        answer its time. Mutant: the reserve below ``ANSWER_SECONDS``."""
        stub = gathers_then_answers(45.0, gather_after=HANG)

        outcome = await turn(monkeypatch, stub, base=600.0)

        assert outcome.code == "answered"
        assert outcome.elapsed < 120.0

    async def test_a_providers_own_override_is_kept(self, monkeypatch):
        """The operator's entry for this provider decides, below the answer's
        time too. Mutant: the longer time taken over an override."""
        stub = gathers_then_answers(45.0)

        outcome = await turn(monkeypatch, stub, overrides={"openai": 35})

        assert outcome.code == RETRY_EXHAUSTED
        assert sends(stub, "single") == [0.0, pytest.approx(37.0)]

    async def test_a_longer_base_timeout_is_not_shortened(self, monkeypatch):
        """Mutant: ``ANSWER_SECONDS`` replaces the base instead of raising it."""
        stub = gathers_then_answers(70.0)

        outcome = await turn(monkeypatch, stub, base=90.0)

        assert outcome.code == "answered"
        assert outcome.elapsed == pytest.approx(70.0)

    async def test_the_fallback_ladder_keeps_the_base_timeout(self, monkeypatch):
        """A model whose loop answers for itself: its hung single-shot fallback
        is cut at the base. Mutant: the longer time on every structured call."""
        stub = gathers_then_answers(HANG, gather_after=HANG, disables=False)

        outcome = await turn(monkeypatch, stub)

        assert outcome.elapsed == pytest.approx(2 * BASE)
