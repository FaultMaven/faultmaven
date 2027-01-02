"""#3726: a model that is shown the reply schema in ``response_format`` is not sent
it again as text, and the answer after a gathering step, which can open no file,
gives the room to the case's files. Every other receiver, and every other step,
is sent what it was before.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from freezegun import freeze_time

from faultmaven.core.investigation.milestone_engine import turn_generation
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.prompts import fence
from faultmaven.core.investigation.prompts.context_builder import evidence
from faultmaven.infrastructure.llm.providers.azure_provider import AzureProvider
from faultmaven.infrastructure.llm.providers.base import ProviderConfig
from faultmaven.infrastructure.llm.providers.registry import (
    ProviderRegistry,
    ProviderState,
)
from faultmaven.infrastructure.llm.router import LLMRouter
from faultmaven.models.interfaces import ToolResult
from faultmaven.modules.agent.tools.base import KbCitations
from faultmaven.modules.case.contracts import CaseState
from faultmaven.utils import model_context
from faultmaven.utils.token_estimation import estimate_tokens
from tests.eval.prompt_composition import replay, scores
from tests.model_content import disabled_redaction
from tests.unit.core.investigation.prompts.test_prompt_composition_set_3647 import (
    _files,
    _output,
)
from tests.unit.core.investigation.test_answer_after_gathering_3625 import (
    _SEARCH_TOOL,
    FINISH,
    SEARCH,
    _answer,
    _response,
)

pytestmark = pytest.mark.unit

#: How the reply schema's text starts.
SCHEMA_TEXT = "You MUST respond with valid JSON matching this exact schema:"
#: The tokens of a diagnosis reply's schema.
ROOM = 16_545
RANK = (scores.ABSENT, scores.GROUPED, scores.NAMED, scores.CUT, scores.WHOLE)
#: One that holds a file cut at the item cap, and seven shown by name only.
TURN = 20


class KeepsText(AzureProvider):
    """A receiver not known to show its model a strict format's schema."""


SCENARIOS = ("gathers", "no tools", "terminal")


def _count(text: str) -> int:
    return estimate_tokens(text, provider=replay.PROVIDER, model=replay.MODEL)


async def _sent(scenario: str, receiver: type) -> list[dict]:
    """A recorded turn through the real engine, router, registry and dispatch: what
    the adapter received, request by request."""
    provider = receiver(
        ProviderConfig(
            name="azure",
            api_key="test-key-not-real",
            base_url="https://example.services.ai.azure.com/openai/v1",
            models=[replay.MODEL],
            default_model=replay.MODEL,
        )
    )
    script = [_response(SEARCH), _response(FINISH)] if scenario == "gathers" else []
    provider._generate = AsyncMock(side_effect=[*script, _answer()])
    llm = ProviderRegistry(settings=None)
    llm._providers, llm._fallback_chain = {"azure": provider}, ["azure"]
    llm._provider_states = {"azure": ProviderState(name="azure")}
    llm._initialized = True
    tools = MagicMock()
    tools.get_all_tools.return_value = []
    tools.execute_tool = AsyncMock(
        return_value=ToolResult(success=True, data="labels: app=frontend")
    )
    moment = replay.case_at(TURN)
    if scenario == "terminal":
        ended = {"state": CaseState.RESOLVED, "resolved_at": datetime.now(timezone.utc)}
        moment = moment._replace(case=moment.case.model_copy(update=ended))
    with (
        patch("faultmaven.infrastructure.llm.router.get_registry", return_value=llm),
        patch(
            "faultmaven.config.role_routing.resolve_role",
            lambda *a, **k: SimpleNamespace(
                provider="azure", model=replay.MODEL, pinned=False, own_model=False
            ),
        ),
        patch.object(fence, "mint_token", lambda: replay.FENCE),
        patch.object(
            turn_generation,
            "_route_toolless_turn_single_shot",
            lambda *a, **k: scenario != "gathers",
        ),
        patch.object(turn_generation, "_should_force_tools", lambda *a, **k: False),
        freeze_time(moment.now, real_asyncio=True),
    ):
        router = LLMRouter()
        engine = MilestoneEngine(
            llm_provider=router, repository=MagicMock(), investigation_tools=tools
        )
        generator = engine.generator
        generator.build_da_tool_schemas = lambda allowed: [_SEARCH_TOOL]
        generator.given_tools = lambda allowed: frozenset({"search_file"})
        generator.build_tool_context = AsyncMock(
            return_value=SimpleNamespace(kb_citations=KbCitations())
        )
        await turn_generation._generate_turn_response(
            tools,
            router,
            MagicMock(),
            generator,
            case=moment.case,
            redaction_ctx=disabled_redaction(),
            intent_data={"query_mode": "directed_analysis"},
            user_id="user_1",
            user_message=moment.message,
            bare_resolve_decline=False,
        )
    return [call.kwargs for call in provider._generate.await_args_list]


def _states(text: str) -> dict:
    return scores.files_shown(text, replay.case_at(TURN))


@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_only_a_receiver_shown_the_schema_is_spared_its_text(scenario):
    shown = await _sent(scenario, AzureProvider)
    kept = await _sent(scenario, KeepsText)

    before, found, text = kept[-1]["prompt"].partition(SCHEMA_TEXT)
    assert found and "agent_response" in text
    answer = shown[-1]
    assert SCHEMA_TEXT not in answer["prompt"]
    shape = answer["response_format"]["json_schema"]
    assert shape["strict"] is True and "agent_response" in json.dumps(shape["schema"])
    # Nothing else differs, but for the answer after a gathering step.
    assert shown[:-1] == kept[:-1]
    assert (answer["prompt"] == before) is (scenario != "gathers")


async def test_the_room_goes_to_the_files_of_the_answer_after_gathering():
    answer = (await _sent("gathers", AzureProvider))[-1]["prompt"]
    kept = (await _sent("gathers", KeepsText))[-1]["prompt"]

    assert _count(answer) <= _count(kept), "never a larger request"
    before, after = _states(kept.partition(SCHEMA_TEXT)[0]), _states(answer)
    assert set(before.values()) == {scores.WHOLE, scores.CUT, scores.NAMED}
    assert set(after.values()) == {scores.WHOLE}
    files = {f.file_id: f for f in replay.case_at(TURN).case.uploaded_files}
    (cut,) = (i for i, state in before.items() if state == scores.CUT)
    assert len(files[cut].structural_index) == 5_285


def _grown(moment, room=ROOM):
    """The prompt's growth in tokens, and each file's state without and with it."""
    build = lambda **kw: replay.prompt_for(
        moment, processing_mode="directed_analysis", **kw
    )
    plain, roomy = build(), build(files_room=room)
    states = [list(scores.files_shown(p, moment).values()) for p in (plain, roomy)]
    return _count(roomy) - _count(plain), *states


@pytest.mark.parametrize("room", [300, 2_983, ROOM])
@pytest.mark.parametrize(
    "sizes",
    [[30_000, 5_000, 900], [1_500] * 60, [9_000] * 12, [15_000] * 3 + [700] * 90],
    ids=["one over the limit", "many small", "many cut", "mixed"],
)
def test_no_file_is_shown_worse_and_the_room_is_not_exceeded(sizes, room):
    moment = _files(*[_output(turn, n) for turn, n in enumerate(sizes, start=1)])
    growth, before, after = _grown(moment, room)
    assert all(RANK.index(b) <= RANK.index(a) for b, a in zip(before, after))
    assert growth <= room
    assert room < ROOM or after != before


def test_a_cut_file_is_shown_whole_up_to_four_item_caps(monkeypatch):
    moment = _files(_output(1, 14_000), _output(2, 17_500))
    assert _grown(moment)[1:] == ([scores.CUT] * 2, [scores.WHOLE, scores.CUT])
    monkeypatch.setattr(evidence, "EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM", 5_000)
    assert _grown(moment)[2] == [scores.WHOLE] * 2


def test_the_previous_turns_cut_file_is_first_then_the_smallest():
    moment = _files(_output(1, 9_000), _output(2, 6_000), _output(3, 14_000))
    shown = [_grown(moment, room)[2] for room in range(1_000, 12_000, 500)]
    order = [scores.WHOLE in s and s.index(scores.WHOLE) for s in shown]
    assert next(i for i in order if i is not False) in (1, 2)
    full = [tuple(s) for s in shown if s[2] == scores.WHOLE]
    assert full[0] == (scores.CUT, scores.CUT, scores.WHOLE)
    assert (scores.CUT, scores.WHOLE, scores.WHOLE) in full


def test_a_small_window_clamps_the_room(monkeypatch):
    moment = _files(*[_output(turn, 9_000) for turn in range(1, 13)])
    plain = _count(replay.prompt_for(moment, processing_mode="directed_analysis"))
    resolve = model_context.resolve_model_budget
    for left in (0, 4_000):
        monkeypatch.setattr(
            model_context,
            "resolve_model_budget",
            lambda *a, **kw: dataclasses.replace(
                resolve(*a, **kw), prompt_budget=plain + left
            ),
        )
        growth, *_ = _grown(moment)
        assert growth <= left
        assert (growth > 2_000) is (left > 0)
