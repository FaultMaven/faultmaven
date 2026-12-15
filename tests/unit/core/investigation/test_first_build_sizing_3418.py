"""A send through the LLM router is sized for the route it asks for (#3418).

The router names no provider or model, so every prompt build behind it used to
resolve as an unknown model: the configured target, no hard ceiling, and the
``len // 4`` estimator. ``prompt_sizing_identity`` now resolves the route the
engine asks the router for (``resolve_role(llm, "structured_output")``): the
``STRUCTURED_OUTPUT_PROVIDER`` pin and its model, else the chat provider and its
base model. The engine's first build, the tool loop without a DA provider, the
terminal Q&A build, ``/admin/config/status`` and ``/debug/llm-providers`` all
read it. Every test drives the real ``LLMRouter``; no model is called.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.config.role_routing import resolve_role
from faultmaven.config.settings import LLMProvider, get_settings
from faultmaven.core.investigation.milestone_engine import generation
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.prompts.templates import assembly as templates
from faultmaven.core.investigation.schemas import (
    InvestigationResponse_Diagnosis,
    TerminalResponse,
)
from faultmaven.exceptions import ToolCallingUnsupportedError
from faultmaven.infrastructure.llm.router import LLMRouter
from faultmaven.utils.model_context import prompt_sizing_identity
from faultmaven.utils.token_estimation import estimate_tokens
from tests.case_builders import investigating_case
from tests.model_content import disabled_redaction, vetted
from tests.unit.core.investigation.test_milestone_engine_tool_loop import (
    SampleResponse,
    _make_schema_response,
)

pytestmark = pytest.mark.unit

CLAUDE = "claude-sonnet-4-6"  # registry: 200,000 window, 8,000 reserve
# Counts differently under the two estimators: cl100k packs runs of a
# repeated character, ``len // 4`` does not.
PROBE = "x" * 4_000


def _route(
    monkeypatch,
    provider: LLMProvider,
    *,
    so: LLMProvider | None = None,
    da: LLMProvider | None = None,
    **models: str,
) -> None:
    llm = get_settings().llm
    monkeypatch.setattr(llm, "provider", provider)
    monkeypatch.setattr(llm, "structured_output_provider", so)
    monkeypatch.setattr(llm, "da_provider", da)
    for field, value in models.items():
        monkeypatch.setattr(llm, field, value)


def _windows(monkeypatch, overrides: dict) -> None:
    monkeypatch.setattr(get_settings().model_context, "window_overrides", overrides)


@pytest.fixture
def builds(monkeypatch) -> list:
    """Each prompt build's resolved budget and counter."""
    seen: list = []
    real = templates._assemble_allocated

    def spy(case, build_ctx, render, resolved, margin, min_viable, count, *a, **kw):
        seen.append(SimpleNamespace(resolved=resolved, count=count))
        return real(
            case, build_ctx, render, resolved, margin, min_viable, count, *a, **kw
        )

    monkeypatch.setattr(templates, "_assemble_allocated", spy)
    return seen


def _engine(investigation_tools=None) -> MilestoneEngine:
    repo = MagicMock()
    repo.save = AsyncMock(side_effect=lambda c, **_: c)
    repo.get = AsyncMock(side_effect=lambda cid: None)
    return MilestoneEngine(LLMRouter(), repo, investigation_tools=investigation_tools)


def _case(**kw):
    return investigating_case(statement="checkout 500s", current_turn=4, **kw)


async def _turn(engine, case=None):
    engine.generator.generate_structured_output = AsyncMock(
        return_value=InvestigationResponse_Diagnosis.model_validate(
            {"agent_response": "Checking the pool.", "state_updates": {}}
        )
    )
    return await engine.process_turn(
        case=case or _case(), user_message="what now?", redaction_ctx=None
    )


# --- the first build ----------------------------------------------------------


async def test_the_first_build_behind_the_router_is_sized_for_the_chat_model(
    monkeypatch, builds
):
    _route(monkeypatch, LLMProvider.ANTHROPIC, anthropic_model=CLAUDE)
    await _turn(_engine())

    first = builds[0]
    assert first.resolved.window_known is True
    assert first.resolved.prompt_budget == 200_000 - 8_000
    assert first.resolved.model == CLAUDE
    assert first.count(PROBE) == estimate_tokens(PROBE, "anthropic", CLAUDE)
    # Positive control: the probe tells the estimators apart.
    assert first.count(PROBE) != len(PROBE) // 4


async def test_an_uncurated_chat_model_keeps_the_target_and_no_ceiling(
    monkeypatch, builds
):
    """The other side of the same resolution: a model nobody curated is still
    an unknown window, as §10 says, and counts by ``len // 4``."""
    _route(monkeypatch, LLMProvider.LOCAL, local_model="house-model-7b")
    await _turn(_engine())

    first = builds[0]
    assert first.resolved.window_known is False
    assert first.resolved.prompt_budget is None
    assert first.count(PROBE) == len(PROBE) // 4


async def test_a_window_under_the_target_clamps_the_first_build(monkeypatch):
    """A chat model whose window less its reserve is under the target: the
    build fills to that ceiling, not to the target."""
    from tests.unit.core.investigation.test_evidence_fit_sweep_3252 import (
        HEADS,
        HISTORIES,
    )
    from tests.unit.core.investigation.test_evidence_fit_sweep_3252 import (
        _case as _evidence_case,
    )

    _route(monkeypatch, LLMProvider.ANTHROPIC, anthropic_model=CLAUDE)
    case, _ids = _evidence_case(HEADS["prose"], 1, HISTORIES["plain"], 12, rows=20)
    full = (
        (await _turn(_engine(), case.model_copy(deep=True)))["case_updated"]
        .turn_history[-1]
        .prompt_allocation
    )
    assert full.target_tokens == get_settings().model_context.prompt_target_tokens

    # Room for the clamped build to compact into, well above the template.
    assert full.used_tokens > 28_000
    ceiling = full.used_tokens - 3_000
    _windows(
        monkeypatch,
        {CLAUDE: {"context_window": ceiling + 1_000, "response_reserve": 1_000}},
    )
    record = (
        (await _turn(_engine(), case.model_copy(deep=True)))["case_updated"]
        .turn_history[-1]
        .prompt_allocation
    )

    assert record.target_tokens == ceiling
    assert record.used_tokens <= ceiling
    assert record.fallback_reason == "none"


async def test_a_ceiling_under_the_template_takes_the_minimal_prompt(monkeypatch):
    """The backstop arm on the first build: a ceiling that cannot hold the
    template sends the minimal fallback prompt. With the target clamped to the
    ceiling the arm that fires is starvation (§7); before #3418 the same model
    behind the router got the full 32K prompt and the provider's rejection."""
    _route(monkeypatch, LLMProvider.ANTHROPIC, anthropic_model=CLAUDE)
    _windows(
        monkeypatch, {CLAUDE: {"context_window": 4_000, "response_reserve": 1_000}}
    )
    record = (await _turn(_engine()))["case_updated"].turn_history[-1].prompt_allocation
    assert record.fallback_reason == "starvation"
    assert record.target_tokens == 3_000


# --- the identity is what the send asks for ----------------------------------


class _Sent(BaseException):
    pass


async def _single_shot_send(monkeypatch, engine) -> dict:
    """The keywords the turn's single shot hands the router: intercepted at
    the dispatch, before any router or provider."""
    sent: dict = {}

    def capture(*_args, **kwargs):
        sent.update(kwargs)
        raise _Sent()

    monkeypatch.setattr(generation, "route_model_call", capture)
    with pytest.raises(_Sent):
        await engine.generator.generate_structured_output(
            prompt=vetted("Diagnose."),
            schema_model=SampleResponse,
            investigation_tools=None,
            redaction_ctx=disabled_redaction(),
        )
    return sent


async def test_a_pinned_route_is_what_the_send_asks_for_and_what_is_sized(
    monkeypatch,
):
    _route(
        monkeypatch,
        LLMProvider.ANTHROPIC,
        so=LLMProvider.OPENAI,
        anthropic_model=CLAUDE,
        openai_model="gpt-4o",
    )
    engine = _engine()
    sent = await _single_shot_send(monkeypatch, engine)

    identity = prompt_sizing_identity(engine.deps.llm_provider)
    assert identity == ("openai", "gpt-4o")
    assert (sent["provider_override"], sent["model"]) == identity
    route = resolve_role(get_settings().llm, "structured_output")
    assert identity == (route.provider, route.model)


async def test_an_unpinned_route_asks_for_the_chat_provider_and_is_sized_for_it(
    monkeypatch,
):
    """No pin: the send names no provider and no model, so the chain's first
    provider, the chat provider, answers with the base model the registry
    built it with: the pair the build is sized for."""
    _route(monkeypatch, LLMProvider.ANTHROPIC, anthropic_model=CLAUDE)
    engine = _engine()
    sent = await _single_shot_send(monkeypatch, engine)

    assert sent.get("provider_override") is None
    assert sent.get("model") is None
    assert prompt_sizing_identity(engine.deps.llm_provider) == ("anthropic", CLAUDE)


def test_a_provider_that_names_itself_is_its_own_receiver(monkeypatch):
    _route(monkeypatch, LLMProvider.ANTHROPIC, anthropic_model=CLAUDE)
    raw = SimpleNamespace(
        provider_name="openai", config=SimpleNamespace(default_model="gpt-4o")
    )
    assert prompt_sizing_identity(raw) == ("openai", "gpt-4o")
    # A name that is not a string (a mock's attribute) names nothing.
    assert prompt_sizing_identity(MagicMock()) == ("anthropic", CLAUDE)


# --- the tool loop through the router ----------------------------------------


async def _tool_loop(monkeypatch, engine, prompt: str) -> list:
    sends: list = []

    async def answer(*_args, **kwargs):
        sends.append(kwargs)
        return _make_schema_response(
            {"agent_response": "done", "next_action": "continue"}
        )

    monkeypatch.setattr(generation, "route_model_call", answer)
    await engine.generator._tool_augmented_generate(
        prompt=vetted(prompt),
        schema_model=SampleResponse,
        investigation_tools=engine.generator.build_da_tool_schemas(),
        tool_context=MagicMock(),
        redaction_ctx=disabled_redaction(),
    )
    return sends


@pytest.fixture
def tool_engine():
    from tests.unit.core.investigation.test_milestone_engine_tool_loop import (
        _make_mock_registry,
    )

    return _engine(investigation_tools=_make_mock_registry())


async def test_the_tool_loop_without_a_da_provider_refuses_a_head_its_window_cannot_hold(
    monkeypatch, tool_engine
):
    _route(monkeypatch, LLMProvider.ANTHROPIC, anthropic_model=CLAUDE)
    base = "B" * 60_000  # ~15,000 tokens by either count
    # Positive control: the registry's window holds it, and it is sent.
    assert await _tool_loop(monkeypatch, tool_engine, base)

    _windows(
        monkeypatch,
        {CLAUDE: {"context_window": 18_000, "response_reserve": 2_000}},
    )
    with pytest.raises(ToolCallingUnsupportedError, match="cannot fit"):
        await _tool_loop(monkeypatch, tool_engine, base)


async def test_a_da_provider_that_did_not_start_is_sized_as_the_router_route(
    monkeypatch, tool_engine
):
    """``DA_PROVIDER`` set but unavailable resolves no DA provider, and the
    loop sends through the router: it is sized for the router's route, never
    for the DA setting.

    The registry is this test's own, holding no provider: the process-wide
    one is whatever an earlier test in the worker built, and one that built
    openai made this pass or fail by test order."""
    from faultmaven.container.providers.infrastructure import resolve_da_target
    from faultmaven.infrastructure.llm.providers import registry

    monkeypatch.setattr(
        registry,
        "get_registry",
        lambda: SimpleNamespace(get_provider=lambda name: None),
    )
    _route(
        monkeypatch,
        LLMProvider.ANTHROPIC,
        da=LLMProvider.OPENAI,
        anthropic_model=CLAUDE,
    )
    tool_engine.deps.da_target = resolve_da_target
    assert resolve_da_target() == (None, None)
    seen: list = []
    real = tool_engine.generator._resolve_tool_loop_budget

    def spy(provider_name, *, model_name):
        seen.append((provider_name, model_name))
        return real(provider_name, model_name=model_name)

    monkeypatch.setattr(tool_engine.generator, "_resolve_tool_loop_budget", spy)
    await _tool_loop(monkeypatch, tool_engine, "BASE")
    assert seen == [("anthropic", CLAUDE)]


# --- the terminal Q&A build ---------------------------------------------------


async def test_the_terminal_question_build_is_sized_for_the_chat_model(
    monkeypatch, builds
):
    from faultmaven.modules.case.contracts import CaseState

    _route(monkeypatch, LLMProvider.ANTHROPIC, anthropic_model=CLAUDE)
    engine = _engine()
    engine.generator.generate_structured_output = AsyncMock(
        return_value=TerminalResponse.model_validate(
            {"agent_response": "It was the pool.", "state_updates": {}}
        )
    )
    case = _case()
    object.__setattr__(case, "state", CaseState.CLOSED)
    await engine.process_turn(case=case, user_message="why?", redaction_ctx=None)

    assert builds, "the terminal turn built no prompt"
    assert builds[0].resolved.prompt_budget == 200_000 - 8_000
    assert builds[0].count(PROBE) == estimate_tokens(PROBE, "anthropic", CLAUDE)


# --- the two reports ----------------------------------------------------------


async def test_the_debug_route_reports_the_budget_the_engine_applies(
    monkeypatch, builds
):
    import faultmaven.container as container_module
    import faultmaven.main as main

    _route(monkeypatch, LLMProvider.ANTHROPIC, anthropic_model=CLAUDE)
    router = LLMRouter()
    # Defined at module level under the debug gate, which the test
    # environment opens; absent, the attribute error says the route is unmounted.
    endpoint = main.debug_llm_providers
    registry = MagicMock()
    registry.get_fallback_chain.return_value = ["gemini", "anthropic"]
    registry.get_available_providers.return_value = ["gemini", "anthropic"]
    monkeypatch.setattr(LLMRouter, "registry", property(lambda self: registry))
    monkeypatch.setattr(router, "get_provider_status", lambda: {})
    monkeypatch.setattr(container_module.container, "get_llm_provider", lambda: router)
    report = (await endpoint())["prompt_budget"]

    await _turn(_engine())
    applied = builds[0].resolved
    assert report["hard_prompt_budget"] == applied.prompt_budget == 192_000
    assert report["model"] == applied.model == CLAUDE
    # The chain's first provider (gemini, a 1M window) is not what was sized.
    assert report["provider"] == "anthropic"
