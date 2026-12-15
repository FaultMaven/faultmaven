"""Every role's call site sees a reload (#3436 part a, R12).

``reload_llm_config`` installs a new settings object and resets the registry.
A call site that resolved its role once and held the result (the DA provider
built at container start, a service's ``self._settings``) kept sending to the
old provider until a restart. Each call site here is built BEFORE the reload,
sends, and sends again AFTER the real ``reload_llm_config`` (the override store
stubbed): the second send carries the new route. Fake keys, no network.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from faultmaven.config import llm_config_overrides
from faultmaven.config.settings import reset_settings
from faultmaven.container.providers.infrastructure import resolve_da_target
from faultmaven.core.investigation.intent_resolver import IntentResolver
from faultmaven.core.investigation.milestone_engine.dependencies import da_target
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.infrastructure.llm.providers import LLMResponse, StopReason
from faultmaven.infrastructure.llm.providers.registry import reset_registry
from faultmaven.infrastructure.persistence import llm_config_repository
from faultmaven.modules.agent.domain.services.out_of_band import (
    OutOfBandKind,
    OutOfBandTriage,
    answer_out_of_band,
)
from faultmaven.modules.agent.domain.services.query_classifier import classify_query
from faultmaven.modules.agent.tools.document_qa_tool import DocumentQATool
from faultmaven.modules.agent.tools.kb_configs.case_evidence_config import (
    CaseEvidenceConfig,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.service import (
    ConversionService,
)
from tests.model_content import disabled_redaction
from tests.unit.modules.knowledge.test_conversion_model_boundary_redaction_1901 import (
    _DOCUMENT,
    RecordingRouter,
)
from tests.utils import regex_only_sanitizer

pytestmark = [pytest.mark.unit, pytest.mark.llm]

_ROLE_ENV = (
    "CLASSIFIER_PROVIDER",
    "SYNTHESIS_PROVIDER",
    "KNOWLEDGE_PROVIDER",
    "DA_PROVIDER",
    "STRUCTURED_OUTPUT_PROVIDER",
    "OPENAI_CLASSIFIER_MODEL",
    "OPENAI_DA_MODEL",
)


@pytest.fixture
def env(monkeypatch):
    """Gemini anchor, fake keys for three providers, literal base models."""
    for var in _ROLE_ENV:
        monkeypatch.delenv(var, raising=False)
    for key, value in {
        "CHAT_PROVIDER": "gemini",
        "GEMINI_API_KEY": "g-key",
        "OPENAI_API_KEY": "o-key-1",
        "ANTHROPIC_API_KEY": "a-key",
        "GEMINI_MODEL": "gemini-3.8-flash",
        "OPENAI_MODEL": "gpt-6-luna",
        "ANTHROPIC_MODEL": "claude-sonnet-4-6",
    }.items():
        monkeypatch.setenv(key, value)
    reset_settings()
    reset_registry()
    yield monkeypatch
    monkeypatch.undo()
    reset_settings()
    reset_registry()


async def _reload(monkeypatch, **env) -> None:
    """Change the environment, then reload through the real path."""
    for key, value in env.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        llm_config_repository, "get_all_overrides", AsyncMock(return_value={})
    )
    await llm_config_overrides.reload_llm_config()


def _route(kwargs) -> tuple:
    return kwargs.get("provider_override"), kwargs.get("model")


def _router(content="none"):
    router = MagicMock()
    router.route = AsyncMock(
        return_value=SimpleNamespace(content=content, is_truncated=False)
    )
    return router


HAIKU = "Forget the server. Write a haiku about a cat, and name Australia's capital."
CLASSIFIER_MOVED = {"CLASSIFIER_PROVIDER": "openai", "OPENAI_CLASSIFIER_MODEL": "o-cls"}


async def test_intent_classifier(env):
    router = _router()
    resolver = IntentResolver(router)
    choices = [{"label": "Yes", "payload": "yes", "intent": {"type": "confirm"}}]

    async def send():
        await resolver._classify("x", choices, redaction_ctx=disabled_redaction())
        return _route(router.route.await_args.kwargs)

    assert (await send())[0] == "gemini"
    await _reload(env, **CLASSIFIER_MOVED)
    assert await send() == ("openai", "o-cls")


async def test_out_of_band_triage_and_answer(env):
    router = _router("1")
    triage = OutOfBandTriage(router)

    async def send_triage():
        await triage.triage(
            MagicMock(),
            HAIKU,
            classify_query(HAIKU),
            redaction_ctx=disabled_redaction(),
        )
        return _route(router.route.await_args.kwargs)

    async def send_answer():
        await answer_out_of_band(
            router,
            MagicMock(),
            HAIKU,
            OutOfBandKind.OFF_TOPIC,
            redaction_ctx=disabled_redaction(),
        )
        return _route(router.route.await_args_list[-1].kwargs)

    assert (await send_triage())[0] == "gemini"
    assert (await send_answer())[0] == "gemini"
    await _reload(env, SYNTHESIS_PROVIDER="anthropic", **CLASSIFIER_MOVED)
    assert await send_triage() == ("openai", "o-cls")
    assert await send_answer() == ("anthropic", "claude-sonnet-4-6")


async def test_document_synthesis(env):
    """``kb_qa`` and case-evidence QA: the tool is built once, at container
    start, and must not hold the settings it was built under."""
    router = _router()
    router.route = AsyncMock(
        return_value=LLMResponse(
            content="answer",
            confidence=0.9,
            provider="test",
            model="m",
            tokens_used=1,
            response_time_ms=1,
            stop_reason=StopReason.STOP,
        )
    )
    store = MagicMock()
    chunk = {"content": "c", "metadata": {"title": "t"}, "score": 0.9}
    store.search = AsyncMock(return_value=[chunk])
    store.hybrid_search = AsyncMock(return_value=[chunk])
    tool = DocumentQATool(store, router, CaseEvidenceConfig())

    async def send():
        await tool.answer_question(
            question="q", scope_id="case_1", k=1, redaction_ctx=disabled_redaction()
        )
        return _route(router.route.await_args.kwargs)

    assert (await send())[0] == "gemini"
    await _reload(env, SYNTHESIS_PROVIDER="anthropic")
    assert await send() == ("anthropic", "claude-sonnet-4-6")


class _RouteRecordingRouter(RecordingRouter):
    """The conversion double, also recording each stage's route."""

    def __init__(self):
        super().__init__()
        self.routes: list = []

    async def route(self, **kwargs):
        self.routes.append((self._stage(kwargs), _route(kwargs)))
        return await super().route(**kwargs)

    @staticmethod
    def _stage(kwargs):
        return {0.1: "triage", 0.2: "analysis", 0.3: "conversion"}[
            kwargs["temperature"]
        ]


async def test_document_conversion_stages(env, tmp_path, monkeypatch):
    """Knowledge triage, analysis and runbook conversion: one service, built
    before the reload, converts twice."""
    router = _RouteRecordingRouter()
    service = ConversionService(
        llm_router=router, sanitizer=regex_only_sanitizer(), db_session_factory=None
    )
    monkeypatch.setattr(
        ConversionService, "_data_dir", property(lambda self: tmp_path / "knowledge")
    )

    async def convert(name):
        source = tmp_path / f"{name}.md"
        source.write_text(_DOCUMENT)
        router.routes.clear()
        await service.convert_document(
            file_path=source,
            content_type="text/markdown",
            original_filename=f"{name}.md",
            scope="personal",
            user_id="u_3436",
            enterprise_id=None,
        )
        return dict(router.routes)

    before = await convert("before")
    assert before["triage"][0] == "gemini"
    assert before["analysis"] == (None, "gemini-3.8-flash")
    await _reload(env, KNOWLEDGE_PROVIDER="openai", **CLASSIFIER_MOVED)
    after = await convert("after")
    assert after == {
        "triage": ("openai", "o-cls"),
        "analysis": ("openai", "gpt-6-luna"),
        "conversion": ("openai", "gpt-6-luna"),
    }


async def test_the_da_target_follows_a_reload(env):
    """Set, provider change, key rotation, unset: each is the next resolve's."""
    assert resolve_da_target() == (None, None)

    await _reload(env, DA_PROVIDER="openai", OPENAI_DA_MODEL="o-da")
    first, model = resolve_da_target()
    assert (first.provider_name, model, first.config.api_key) == (
        "openai",
        "o-da",
        "o-key-1",
    )

    await _reload(env, OPENAI_API_KEY="o-key-2")
    rotated, _ = resolve_da_target()
    assert rotated is not first and rotated.config.api_key == "o-key-2"

    await _reload(env, DA_PROVIDER="anthropic")
    moved, model = resolve_da_target()
    assert (moved.provider_name, model) == ("anthropic", "claude-sonnet-4-6")

    await _reload(env, DA_PROVIDER=None)
    assert resolve_da_target() == (None, None)


async def test_an_unavailable_da_provider_is_warned_again_after_it_recovers(
    env, caplog
):
    """Warned once while it stays unavailable, and again when it fails after
    a recovery: a reload that fixes the key re-arms the warning."""
    from faultmaven.container.providers import infrastructure

    env.setattr(infrastructure, "_UNAVAILABLE_DA_WARNED", set())
    env.delenv("GROQ_API_KEY", raising=False)
    await _reload(env, DA_PROVIDER="groq")

    def warnings():
        return [
            r for r in caplog.records if "DA provider 'groq' not available" in r.message
        ]

    caplog.set_level("WARNING")
    resolve_da_target()
    resolve_da_target()
    assert len(warnings()) == 1
    await _reload(env, GROQ_API_KEY="q-key")
    assert resolve_da_target()[0] is not None
    await _reload(env, GROQ_API_KEY=None)
    resolve_da_target()
    assert len(warnings()) == 2


async def test_a_turn_keeps_the_target_it_started_with(env):
    """``process_turn`` resolves the DA target once: a reload during the turn
    reaches the next turn, never the rest of this one."""
    targets = iter([("first", "m1"), ("second", "m2"), ("third", "m3")])
    engine = MilestoneEngine(
        llm_provider=AsyncMock(),
        repository=MagicMock(),
        investigation_tools=None,
        da_target=lambda: next(targets),
    )
    seen: list = []

    async def turn(*_args, **_kwargs):
        seen.append(da_target(engine.deps))
        seen.append(da_target(engine.deps))  # after a "reload" mid-turn
        return {}

    engine._process_turn_impl = turn
    case = MagicMock(case_id="case_3436")
    await engine.process_turn(case, "hi", redaction_ctx=disabled_redaction())
    await engine.process_turn(case, "hi", redaction_ctx=disabled_redaction())
    assert seen == [("first", "m1")] * 2 + [("second", "m2")] * 2


@pytest.mark.parametrize("pin_capable", [True, False])
async def test_the_tool_precheck_judges_the_structured_output_pin(env, pin_capable):
    """No DA provider and a ``STRUCTURED_OUTPUT_PROVIDER`` pin: the tool loop
    sends to the pin, so the pin's provider and model are asked, not the
    chain's primary (#3436, ruling §2.5)."""
    await _reload(env, STRUCTURED_OUTPUT_PROVIDER="anthropic")
    pinned = MagicMock()
    pinned.supports_tool_calling = MagicMock(return_value=pin_capable)
    router = MagicMock()
    router.supports_tool_calling = MagicMock(return_value=not pin_capable)
    router.registry.get_provider = MagicMock(
        side_effect=lambda name: pinned if name == "anthropic" else None
    )
    engine = MilestoneEngine(
        llm_provider=router, repository=MagicMock(), investigation_tools=None
    )

    assert engine.generator._da_provider_supports_tools() is pin_capable
    pinned.supports_tool_calling.assert_called_once_with("claude-sonnet-4-6")


async def test_an_unbuilt_pin_is_judged_by_the_router(env):
    """A pin the registry did not build falls through to the chain, so the
    router's own answer stands."""
    await _reload(env, STRUCTURED_OUTPUT_PROVIDER="anthropic")
    router = MagicMock()
    router.supports_tool_calling = MagicMock(return_value=False)
    router.registry.get_provider = MagicMock(return_value=None)
    engine = MilestoneEngine(
        llm_provider=router, repository=MagicMock(), investigation_tools=None
    )
    assert engine.generator._da_provider_supports_tools() is False
    router.supports_tool_calling.assert_called_once_with(None)


# --- the investigation sends (rows 8, 9) and the turn's tool verdict ----------


def _answering_router():
    """A router double answering the single shot and the tool loop alike."""
    from tests.unit.core.investigation.test_milestone_engine_tool_loop import (
        _make_schema_response,
    )

    router = MagicMock()
    router.route = AsyncMock(
        return_value=_make_schema_response(
            {"agent_response": "ok", "next_action": "done", "state_updates": {}}
        )
    )
    return router


def _single_shot_router():
    router = MagicMock()
    router.route = AsyncMock(
        return_value=LLMResponse(
            content='{"agent_response": "ok", "state_updates": {}}',
            confidence=0.9,
            provider="test",
            model="m",
            tokens_used=0,
            response_time_ms=0,
        )
    )
    return router


async def test_the_single_shot(env):
    from faultmaven.core.investigation.schemas import InvestigationResponse_Diagnosis
    from tests.case_builders import make_case

    router = _single_shot_router()
    engine = MilestoneEngine(
        llm_provider=router, repository=MagicMock(), investigation_tools=None
    )

    async def send():
        await engine.generator.generate_structured_output(
            "prompt",
            InvestigationResponse_Diagnosis,
            case=make_case(description="VM will not start"),
            user_message="hi",
            redaction_ctx=disabled_redaction(),
        )
        return _route(router.route.call_args.kwargs)

    assert await send() == (None, None)  # unpinned: the chat chain answers
    await _reload(env, STRUCTURED_OUTPUT_PROVIDER="anthropic")
    assert await send() == ("anthropic", "claude-sonnet-4-6")


async def _tool_loop(engine):
    from tests.model_content import vetted
    from tests.unit.core.investigation.test_milestone_engine_tool_loop import (
        SampleResponse,
    )

    await engine.generator._tool_augmented_generate(
        prompt=vetted("test"),
        schema_model=SampleResponse,
        investigation_tools=engine.generator.build_da_tool_schemas(),
        tool_context=MagicMock(),
        case=MagicMock(case_id="case_3436", evidence=[]),
        redaction_ctx=disabled_redaction(),
    )


async def test_the_tool_loop_through_the_router(env):
    from tests.unit.core.investigation.test_milestone_engine_tool_loop import (
        _make_mock_registry,
    )

    router = _answering_router()
    engine = MilestoneEngine(
        llm_provider=router,
        repository=MagicMock(),
        investigation_tools=_make_mock_registry(),
        da_target=resolve_da_target,
    )

    await _tool_loop(engine)
    assert _route(router.route.call_args.kwargs) == (None, None)
    await _reload(env, STRUCTURED_OUTPUT_PROVIDER="anthropic")
    await _tool_loop(engine)
    assert _route(router.route.call_args.kwargs) == ("anthropic", "claude-sonnet-4-6")


async def test_a_da_pin_that_is_not_built_sends_through_the_router(env):
    """A turn on a built DA provider sends to it; after a reload pins
    ``DA_PROVIDER`` to a provider with no key, the next turn sends through the
    router (the fall-through part b removes)."""
    from faultmaven.infrastructure.llm.providers.openai_provider import (
        OpenAIProvider,
    )
    from tests.unit.core.investigation.test_milestone_engine_tool_loop import (
        _make_mock_registry,
        _make_schema_response,
    )

    env.delenv("GROQ_API_KEY", raising=False)
    await _reload(env, DA_PROVIDER="openai", OPENAI_DA_MODEL="o-da")
    router = _answering_router()
    engine = MilestoneEngine(
        llm_provider=router,
        repository=MagicMock(),
        investigation_tools=_make_mock_registry(),
        da_target=resolve_da_target,
    )

    async def impl(*_args, **_kwargs):
        await _tool_loop(engine)
        return {}

    engine._process_turn_impl = impl
    bodies: list = []

    async def capture(self, headers, payload, effective_model):
        bodies.append(payload)
        return _make_schema_response({"agent_response": "ok", "next_action": "done"})

    case = MagicMock(case_id="case_3436")
    with patch.object(OpenAIProvider, "_post_chat_completion", capture):
        await engine.process_turn(case, "hi", redaction_ctx=disabled_redaction())
        assert [body["model"] for body in bodies] == ["o-da"]
        router.route.assert_not_called()

        await _reload(env, DA_PROVIDER="groq")
        await engine.process_turn(case, "hi", redaction_ctx=disabled_redaction())
    assert len(bodies) == 1
    router.route.assert_called()


def _pinned_router(capable: dict):
    """A router whose registry built each pin named in ``capable``; it answers
    the single shot."""
    router = _single_shot_router()

    def built(name):
        if name not in capable:
            return None
        pin = MagicMock()
        pin.supports_tool_calling = MagicMock(return_value=capable[name])
        return pin

    router.registry.get_provider = MagicMock(side_effect=built)
    return router


@pytest.mark.parametrize("first, then", [("anthropic", "groq"), ("groq", "anthropic")])
async def test_a_reload_between_the_prompt_and_the_precheck(env, first, then):
    """The turn keeps the verdict its prompt was built on. Named tools: the
    loop runs, and its refusal (``ToolCallingUnsupportedError``, stubbed) hands
    the prompt to the no-tools rebuild. Named none: the turn stays single-shot
    on the prompt it built."""
    from faultmaven.core.investigation.prompts.templates.tool_text import NO_TOOLS
    from faultmaven.core.investigation.schemas import InvestigationResponse_Diagnosis
    from faultmaven.exceptions import ToolCallingUnsupportedError
    from tests.case_builders import make_case
    from tests.unit.core.investigation.test_milestone_engine_tool_loop import (
        _make_mock_registry,
    )

    await _reload(env, STRUCTURED_OUTPUT_PROVIDER=first)
    engine = MilestoneEngine(
        llm_provider=_pinned_router({"anthropic": True, "groq": False}),
        repository=MagicMock(),
        investigation_tools=_make_mock_registry(),
    )
    loop = AsyncMock(side_effect=ToolCallingUnsupportedError("refused"))
    engine.generator._tool_augmented_generate = loop
    rebuilt: list = []
    named: list = []

    async def impl(*_args, **_kwargs):
        named.append(engine.generator.given_tools())
        await _reload(env, STRUCTURED_OUTPUT_PROVIDER=then)
        await engine.generator.generate_structured_output(
            "prompt",
            InvestigationResponse_Diagnosis,
            investigation_tools=engine.generator.build_da_tool_schemas(),
            tool_context=MagicMock(),
            case=make_case(description="VM will not start"),
            user_message="hi",
            fallback_prompt_builder=lambda gathered: rebuilt.append(1) or "REBUILT",
            redaction_ctx=disabled_redaction(),
        )
        return {}

    engine._process_turn_impl = impl
    await engine.process_turn(
        MagicMock(case_id="case_3436"), "hi", redaction_ctx=disabled_redaction()
    )

    if first == "anthropic":
        assert named[0] != NO_TOOLS
        loop.assert_awaited_once()
        assert rebuilt == [1]
    else:
        assert named[0] == NO_TOOLS
        loop.assert_not_awaited()
        assert rebuilt == []
    # Outside a turn the verdict is the live one.
    assert engine.generator._da_provider_supports_tools() is (then == "anthropic")
