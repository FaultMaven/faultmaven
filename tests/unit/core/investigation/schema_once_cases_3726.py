"""Recorded turns sent through the real engine, router, registry and dispatch
(#3726), and what ``main`` sent for them.

``schema_once_oracle_3726.json`` holds ``captured()`` as ``main`` gave it at
006714ab0: run there, with this file copied into a ``git archive`` extract of that
commit, by ``python -m tests.unit.core.investigation.schema_once_cases_3726
OUT.json``. Nothing in it is typed by hand.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import pathlib
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from freezegun import freeze_time

from faultmaven.core.investigation.milestone_engine import turn_generation
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.prompts import fence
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
from faultmaven.utils.token_estimation import estimate_tokens
from tests.eval.prompt_composition import replay, scores
from tests.model_content import disabled_redaction
from tests.unit.core.investigation.test_answer_after_gathering_3625 import (
    _SEARCH_TOOL,
    FINISH,
    SEARCH,
    _answer,
    _response,
)

ORACLE = pathlib.Path(__file__).with_name("schema_once_oracle_3726.json")
#: How the reply schema's text starts.
SCHEMA_TEXT = "You MUST respond with valid JSON matching this exact schema:"
#: One that holds a file cut at the item cap, and seven shown by name only.
TURN = 20


class KeepsText(AzureProvider):
    """A receiver not known to show its model a strict format's schema."""


RECEIVERS = {"shown": AzureProvider, "keeps": KeepsText}
SCENARIOS = ("gathers", "no tools", "terminal")


def count(text: str) -> int:
    return estimate_tokens(text, provider=replay.PROVIDER, model=replay.MODEL)


async def _sent(scenario: str, receiver: type) -> list[dict]:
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


def sent(scenario: str, receiver: str) -> list[dict]:
    """What the adapter received, request by request."""
    return asyncio.run(_sent(scenario, RECEIVERS[receiver]))


def _digest(text: str) -> int:
    """A number, because the secret scan flags quoted hashes."""
    return int(hashlib.sha256(text.encode()).hexdigest()[:12], 16)


def described(request: dict) -> dict:
    """One request: its text before the schema's, the schema's, and its size."""
    before, found, after = (request["prompt"] or "").partition(SCHEMA_TEXT)
    return {
        "text": _digest(before + json.dumps(request.get("messages"), default=str)),
        "schema": _digest(found + after) if found else None,
        "tokens": count(request["prompt"] or ""),
        "files": scores.files_shown(before, replay.case_at(TURN)) if before else {},
    }


def captured() -> dict:
    """``main`` sent every receiver the same."""
    return {name: [described(r) for r in sent(name, "keeps")] for name in SCENARIOS}


if __name__ == "__main__":
    from tests import offline_tiktoken

    offline_tiktoken.install()
    pathlib.Path(sys.argv[1]).write_text(json.dumps(captured(), indent=1) + "\n")
