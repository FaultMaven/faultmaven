"""Azure: Foundry deployments over the resource's OpenAI v1 route.

What is Azure's own is pinned here: the request goes to the configured
resource's ``/openai/v1`` route (whatever spelling of the resource URL the
operator gave), the model id is the deployment name, and the provider is
configured only when both its key and its endpoint are set. Everything else is
:class:`OpenAIProvider`'s, the bearer-token authentication included.
"""

from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from faultmaven.config.llm_validation import validate_llm_provider_credentials
from faultmaven.config.settings import LLMSettings
from faultmaven.infrastructure.llm.dispatch import send_to_model
from faultmaven.infrastructure.llm.providers.azure_provider import (
    AzureProvider,
    v1_base_url,
)
from faultmaven.infrastructure.llm.providers.base import ProviderConfig
from faultmaven.infrastructure.llm.providers.registry import (
    PROVIDER_SCHEMA,
    ProviderRegistry,
    required_env_vars,
)
from faultmaven.infrastructure.llm.structured_output_capability import (
    StructuredOutputCapability,
)
from tests.model_content import vetted

RESOURCE = "https://example-resource.services.ai.azure.com"
ENDPOINT = RESOURCE + "/openai/v1"
_OK = {
    "choices": [
        {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
    ],
    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
}
_AZURE_ENV = ("AZURE_API_KEY", "AZURE_API_BASE", "CHAT_PROVIDER", "CHAT_MODEL")


def _provider(model: str = "gpt-5.6-luna") -> AzureProvider:
    return AzureProvider(
        ProviderConfig(
            name="azure",
            api_key="azure-test-key",
            base_url=ENDPOINT,
            models=[model],
            default_model=model,
            timeout=30,
            confidence_score=0.85,
        )
    )


@pytest.mark.unit
@pytest.mark.llm
class TestTheRequestOnTheWire:
    async def test_the_request_reaches_the_resource_v1_route(
        self, mock_aiohttp_session
    ):
        session = mock_aiohttp_session(_OK)
        with patch("aiohttp.ClientSession", return_value=session):
            response = await send_to_model(
                _provider(), prompt=vetted("hi"), max_tokens=64
            )

        call = session.post.call_args
        assert call.args[0] == f"{ENDPOINT}/chat/completions"
        # The v1 route takes the resource key as a bearer token, and needs
        # no api-version (implicit versioning).
        assert call.kwargs["headers"]["Authorization"] == "Bearer azure-test-key"
        assert "params" not in call.kwargs or not call.kwargs["params"]
        assert call.kwargs["json"]["model"] == "gpt-5.6-luna"
        assert response.content == "ok"
        assert response.provider == "azure"

    @pytest.mark.parametrize(
        "deployment, model",
        [
            ("gpt-5.6-luna", "gpt-5.6-luna"),
            ("gpt-5.4-mini-1", "gpt-5.4-mini"),
            ("gpt-6-luna-1", "gpt-6-luna"),
        ],
    )
    def test_a_model_named_deployment_is_priced_at_the_openai_rate(
        self, deployment, model
    ):
        """Global Standard bills OpenAI's list rate; a suffixed name still matches."""
        from faultmaven.infrastructure.llm.pricing import lookup_rates

        rates = lookup_rates("azure", deployment)
        assert rates is not None
        assert rates == lookup_rates("openai", model)

    def test_a_deployment_named_after_its_model_inherits_its_capability(self):
        assert (
            _provider("gpt-5.6-luna").get_structured_output_capability()
            is StructuredOutputCapability.STRICT
        )


_TOOLS = [{"type": "function", "function": {"name": "f", "parameters": {}}}]


@pytest.mark.unit
@pytest.mark.llm
class TestGpt6LunaDeployment:
    """A deployment named ``gpt-6-luna-1`` gets the request shape its probe
    showed (2026-11-14, ``gpt-6-luna-2026-09-22``). It takes strict
    json_schema and ``max_completion_tokens`` only. It accepts the default
    ``temperature`` only. It 400s on function tools unless
    ``reasoning_effort`` is ``"none"``. And it reasons by default when no
    effort is sent. Before its family was listed, it got none of these: no
    strict schema, no effort at all (so every tool call 400'd), and a
    temperature it refuses."""

    async def _body(self, mock_aiohttp_session, **kwargs):
        session = mock_aiohttp_session(_OK)
        with patch("aiohttp.ClientSession", return_value=session):
            await send_to_model(
                _provider("gpt-6-luna-1"), prompt=vetted("hi"), **kwargs
            )
        return session.post.call_args.kwargs["json"]

    def test_it_is_strict(self):
        assert (
            _provider("gpt-6-luna-1").get_structured_output_capability()
            is StructuredOutputCapability.STRICT
        )

    async def test_a_tool_call_sends_effort_none_and_no_temperature(
        self, mock_aiohttp_session
    ):
        body = await self._body(
            mock_aiohttp_session, tools=_TOOLS, max_tokens=64, temperature=0.2
        )
        assert body["reasoning_effort"] == "none"
        assert "temperature" not in body
        assert body["max_completion_tokens"] == 64 and "max_tokens" not in body

    async def test_a_structured_call_is_capped_low(self, mock_aiohttp_session):
        body = await self._body(
            mock_aiohttp_session, response_format={"type": "json_object"}
        )
        assert body["reasoning_effort"] == "low"

    async def test_a_plain_call_is_capped_none(self, mock_aiohttp_session):
        body = await self._body(mock_aiohttp_session)
        assert body["reasoning_effort"] == "none"

    async def test_inference_on_a_structured_call_is_medium(self, mock_aiohttp_session):
        from faultmaven.infrastructure.llm.providers import ReasoningIntent

        body = await self._body(
            mock_aiohttp_session,
            response_format={"type": "json_object"},
            reasoning_intent=ReasoningIntent.INFERENCE,
        )
        assert body["reasoning_effort"] == "medium"

    async def test_extraction_on_a_plain_call_is_none(self, mock_aiohttp_session):
        from faultmaven.infrastructure.llm.providers import ReasoningIntent

        body = await self._body(
            mock_aiohttp_session, reasoning_intent=ReasoningIntent.EXTRACTION
        )
        assert body["reasoning_effort"] == "none"

    async def test_inference_with_tools_still_sends_none(self, mock_aiohttp_session):
        from faultmaven.infrastructure.llm.providers import ReasoningIntent

        body = await self._body(
            mock_aiohttp_session,
            tools=_TOOLS,
            reasoning_intent=ReasoningIntent.INFERENCE,
        )
        assert body["reasoning_effort"] == "none"

    @pytest.mark.parametrize(
        "model, defaults", [("gpt-6-luna-1", True), ("gpt-6-sol", False)]
    )
    def test_only_the_probed_gpt6_line_is_default_reasoning(self, model, defaults):
        assert AzureProvider._defaults_reasoning(model) is defaults


@pytest.mark.unit
@pytest.mark.llm
class TestConfiguration:
    def _registry(self, monkeypatch, **env):
        for var in _AZURE_ENV:
            monkeypatch.delenv(var, raising=False)
        for var, value in env.items():
            monkeypatch.setenv(var, value)
        return ProviderRegistry(settings=NS(llm=LLMSettings()))

    @pytest.mark.parametrize(
        "endpoint",
        [
            ENDPOINT,
            ENDPOINT + "/",
            RESOURCE,
            RESOURCE + "/",
            RESOURCE + "/openai/",
            # The Model Inference route, which the v1 route replaces.
            RESOURCE + "/models",
            RESOURCE + "/model",
            "  " + RESOURCE + "/  ",
        ],
    )
    def test_every_spelling_of_the_resource_reaches_its_v1_route(self, endpoint):
        assert v1_base_url(endpoint) == ENDPOINT

    def test_the_azure_openai_host_is_handled_the_same_way(self):
        assert v1_base_url("https://example-resource.openai.azure.com/") == (
            "https://example-resource.openai.azure.com/openai/v1"
        )

    def test_an_explicit_other_path_is_kept_and_unset_is_empty(self):
        assert v1_base_url("https://proxy.example/azure/v1/") == (
            "https://proxy.example/azure/v1"
        )
        assert v1_base_url(None) == "" and v1_base_url("  ") == ""

    def test_key_endpoint_and_deployment_build_the_provider(self, monkeypatch):
        registry = self._registry(
            monkeypatch,
            AZURE_API_KEY="k",
            AZURE_API_BASE=ENDPOINT + "/",
            CHAT_PROVIDER="azure",
            CHAT_MODEL="my-deployment",
        )
        config = registry._create_provider_config("azure", PROVIDER_SCHEMA["azure"])
        assert config is not None
        assert config.api_key == "k"
        assert config.base_url == ENDPOINT, "trailing slash stripped"
        assert config.models[0] == "my-deployment"

    def test_a_key_without_an_endpoint_configures_nothing(self, monkeypatch):
        registry = self._registry(monkeypatch, AZURE_API_KEY="k")
        assert (
            registry._create_provider_config("azure", PROVIDER_SCHEMA["azure"]) is None
        )

    def test_the_registry_names_both_required_variables(self):
        assert set(required_env_vars("azure")) == {
            "AZURE_API_KEY",
            "AZURE_API_BASE",
        }


def _gate_settings(**llm):
    return NS(
        llm=NS(chat_provider=NS(value="azure"), chat_model=None, local_url=None, **llm)
    )


@pytest.mark.unit
class TestStartupGate:
    def test_key_and_endpoint_pass(self):
        validate_llm_provider_credentials(
            _gate_settings(azure_api_key="k", azure_base_url=ENDPOINT)
        )

    def test_missing_key_is_refused(self):
        with pytest.raises(ValueError, match="AZURE_API_KEY"):
            validate_llm_provider_credentials(
                _gate_settings(azure_api_key=None, azure_base_url=ENDPOINT)
            )

    def test_missing_endpoint_is_refused(self):
        with pytest.raises(ValueError, match="AZURE_API_BASE"):
            validate_llm_provider_credentials(
                _gate_settings(azure_api_key="k", azure_base_url="  ")
            )


@pytest.mark.unit
class TestDashboardOverride:
    """The key an admin sets from the dashboard reaches the provider (review F1)."""

    def test_the_route_field_is_one_the_applier_accepts(self):
        from faultmaven.config.llm_config_overrides import (
            _ALLOWED_OVERRIDES,
            _API_KEY_FIELDS,
        )
        from faultmaven.config.llm_validation import api_key_field

        field, env_name = api_key_field("azure")
        assert (field, env_name) == ("azure_api_key", "AZURE_API_KEY")
        assert field in _ALLOWED_OVERRIDES and field in _API_KEY_FIELDS

    async def test_a_stored_key_override_lands_on_the_settings(self, monkeypatch):
        from faultmaven.config import llm_config_overrides
        from faultmaven.infrastructure.persistence import llm_config_repository

        async def stored():
            return {"azure_api_key": "from-dashboard"}

        monkeypatch.setattr(llm_config_repository, "get_all_overrides", stored)
        for var in _AZURE_ENV:
            monkeypatch.delenv(var, raising=False)
        settings = NS(llm=LLMSettings())

        await llm_config_overrides.apply_overrides_to_settings(settings)

        assert settings.llm.azure_api_key.get_secret_value() == ("from-dashboard")


@pytest.mark.unit
class TestEveryReaderNeedsTheEndpoint:
    """A key without an endpoint is not "configured" anywhere (review F5/F9)."""

    def test_missing_required_vars_names_the_endpoint(self, monkeypatch):
        from faultmaven.config.llm_validation import missing_required_vars

        for var in _AZURE_ENV:
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("AZURE_API_KEY", "k")
        assert missing_required_vars(LLMSettings(), "azure") == ["AZURE_API_BASE"]
        monkeypatch.setenv("AZURE_API_BASE", ENDPOINT)
        assert missing_required_vars(LLMSettings(), "azure") == []
