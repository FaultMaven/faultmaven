"""Provider token-extraction (disjoint buckets) and prompt-caching behavior.

Two correctness properties, verified against the real provider ``generate()``
with the HTTP layer mocked:

1. Token buckets are DISJOINT: ``input_tokens`` never includes cached prompt
   tokens (those live in ``cache_read_tokens``), so summing them is correct.
   ``prompt_cache_hit`` — not the overloaded ``cached`` flag — signals a
   provider prompt-cache read.
2. ``cache_prompt`` is consumed only by Anthropic (adds a ``cache_control``
   breakpoint) and is popped by OpenAI-family providers so it can never leak
   into the request body and 400 the call.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from faultmaven.infrastructure.llm.dispatch import send_to_model
from faultmaven.infrastructure.llm.providers.anthropic import AnthropicProvider
from faultmaven.infrastructure.llm.providers.base import ProviderConfig
from faultmaven.infrastructure.llm.providers.gemini import GeminiProvider
from faultmaven.infrastructure.llm.providers.openai_provider import OpenAIProvider
from tests.model_content import vetted, vetted_messages


def _mock_aiohttp_session(response_data: dict):
    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.json = AsyncMock(return_value=response_data)
    mock_response.text = AsyncMock(return_value="")
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=False)

    mock_session = MagicMock()
    mock_session.post = MagicMock(return_value=mock_response)
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=False)
    return mock_session


def _request_body(mock_session) -> dict:
    call = mock_session.post.call_args
    return call.kwargs.get("json") or call[1].get("json")


@pytest.fixture
def anthropic_provider():
    return AnthropicProvider(
        ProviderConfig(
            name="anthropic",
            api_key="test-key",
            base_url="https://api.anthropic.com/v1",
            models=["claude-sonnet-4-6"],
            default_model="claude-sonnet-4-6",
            timeout=30,
            confidence_score=0.9,
        )
    )


@pytest.fixture
def gemini_provider():
    return GeminiProvider(
        ProviderConfig(
            name="gemini",
            api_key="test-key",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            models=["gemini-3.5-flash"],
            default_model="gemini-3.5-flash",
            timeout=30,
            confidence_score=0.9,
        )
    )


@pytest.fixture
def openai_provider():
    return OpenAIProvider(
        ProviderConfig(
            name="openai",
            api_key="test-key",
            base_url="https://api.openai.com/v1",
            models=["gpt-4o"],
            default_model="gpt-4o",
            timeout=30,
            confidence_score=0.9,
        )
    )


@pytest.mark.unit
@pytest.mark.asyncio
class TestAnthropicExtractionAndCaching:
    async def test_disjoint_token_extraction(self, anthropic_provider):
        response_data = {
            "content": [{"type": "text", "text": "hi"}],
            "usage": {
                "input_tokens": 1000,  # Anthropic's input is already UNCACHED
                "output_tokens": 200,
                "cache_read_input_tokens": 500,
                "cache_creation_input_tokens": 100,
            },
        }
        mock_session = _mock_aiohttp_session(response_data)
        with patch("aiohttp.ClientSession", return_value=mock_session):
            result = await send_to_model(anthropic_provider, prompt=vetted("hi"))

        assert result.input_tokens == 1000
        assert result.output_tokens == 200
        assert result.cache_read_tokens == 500
        assert result.cache_write_tokens == 100
        # Disjoint buckets sum to the reported total.
        assert result.tokens_used == 1800
        assert result.prompt_cache_hit is True
        # cached (local LLMResponseCache) must NOT be set by a provider cache read.
        assert result.cached is False

    async def test_cache_prompt_adds_breakpoint_to_system(self, anthropic_provider):
        messages = [
            {"role": "system", "content": "Be helpful."},
            {"role": "user", "content": "Hello"},
        ]
        response_data = {
            "content": [{"type": "text", "text": "hi"}],
            "usage": {"input_tokens": 5, "output_tokens": 5},
        }
        mock_session = _mock_aiohttp_session(response_data)
        with patch("aiohttp.ClientSession", return_value=mock_session):
            await send_to_model(
                anthropic_provider,
                prompt=vetted("ignored"),
                messages=vetted_messages(messages),
                cache_prompt=True,
            )

        body = _request_body(mock_session)
        assert body["system"] == [
            {
                "type": "text",
                "text": "Be helpful.",
                "cache_control": {"type": "ephemeral"},
            }
        ]

    async def test_no_cache_prompt_leaves_system_as_string(self, anthropic_provider):
        messages = [
            {"role": "system", "content": "Be helpful."},
            {"role": "user", "content": "Hello"},
        ]
        response_data = {
            "content": [{"type": "text", "text": "hi"}],
            "usage": {"input_tokens": 5, "output_tokens": 5},
        }
        mock_session = _mock_aiohttp_session(response_data)
        with patch("aiohttp.ClientSession", return_value=mock_session):
            await send_to_model(
                anthropic_provider,
                prompt=vetted("ignored"),
                messages=vetted_messages(messages),
            )

        body = _request_body(mock_session)
        assert body["system"] == "Be helpful."

    async def test_tools_none_kwarg_does_not_crash(self, anthropic_provider):
        # The router always forwards tools as a kwarg (tools=None for non-tool
        # calls). generate() must not iterate None; it should just omit tools.
        response_data = {
            "content": [{"type": "text", "text": "hi"}],
            "usage": {"input_tokens": 5, "output_tokens": 5},
        }
        mock_session = _mock_aiohttp_session(response_data)
        with patch("aiohttp.ClientSession", return_value=mock_session):
            result = await send_to_model(
                anthropic_provider, prompt=vetted("hi"), tools=None
            )

        assert result.content == "hi"
        assert "tools" not in _request_body(mock_session)


@pytest.mark.unit
@pytest.mark.asyncio
class TestGeminiExtractionAndCaching:
    async def test_thinking_tokens_counted_as_output(self, gemini_provider):
        # gemini-3.5-flash (a thinking model) reports thoughtsTokenCount
        # separately from candidatesTokenCount; both are billed at the output
        # rate. They must fold into output_tokens, and the disjoint buckets must
        # sum to totalTokenCount.
        response_data = {
            "candidates": [{"content": {"parts": [{"text": "hi"}]}}],
            "usageMetadata": {
                "promptTokenCount": 1000,  # inclusive of cached content
                "candidatesTokenCount": 200,
                "thoughtsTokenCount": 1500,
                "cachedContentTokenCount": 300,
                "totalTokenCount": 2700,
            },
        }
        mock_session = _mock_aiohttp_session(response_data)
        with patch("aiohttp.ClientSession", return_value=mock_session):
            result = await send_to_model(gemini_provider, prompt=vetted("hi"))

        assert result.cache_read_tokens == 300
        assert result.input_tokens == 700  # 1000 prompt - 300 cached
        assert result.output_tokens == 1700  # 200 candidates + 1500 thoughts
        assert result.tokens_used == 2700
        assert result.prompt_cache_hit is True
        # Disjoint buckets sum to the reported total (no lost thinking tokens).
        assert (
            result.input_tokens + result.output_tokens + result.cache_read_tokens
            == result.tokens_used
        )


@pytest.mark.unit
@pytest.mark.asyncio
class TestOpenAIExtractionAndCaching:
    @pytest.mark.parametrize(
        "details, expected",
        [({"reasoning_tokens": 64}, 64), ({"reasoning_tokens": 0}, 0), (None, None)],
    )
    async def test_reasoning_tokens_are_reported_as_part_of_the_output(
        self, openai_provider, details, expected
    ):
        """No figure is ``None``, never 0 (#3625)."""
        usage = {"prompt_tokens": 10, "completion_tokens": 90, "total_tokens": 100}
        if details is not None:
            usage["completion_tokens_details"] = details
        session = _mock_aiohttp_session(
            {
                "choices": [{"message": {"content": "hi", "role": "assistant"}}],
                "usage": usage,
            }
        )
        with patch("aiohttp.ClientSession", return_value=session):
            result = await send_to_model(openai_provider, prompt=vetted("hi"))

        assert result.thinking_tokens == expected
        assert result.output_tokens == 90

    async def test_cached_tokens_subtracted_from_input(self, openai_provider):
        response_data = {
            "choices": [{"message": {"content": "hi", "role": "assistant"}}],
            "usage": {
                "prompt_tokens": 1000,  # INCLUSIVE of cached on OpenAI
                "completion_tokens": 200,
                "total_tokens": 1200,
                "prompt_tokens_details": {"cached_tokens": 400},
            },
        }
        mock_session = _mock_aiohttp_session(response_data)
        with patch("aiohttp.ClientSession", return_value=mock_session):
            result = await send_to_model(openai_provider, prompt=vetted("hi"))

        # input excludes the cached portion → disjoint from cache_read.
        assert result.input_tokens == 600
        assert result.cache_read_tokens == 400
        assert result.output_tokens == 200
        assert result.tokens_used == 1200
        assert result.prompt_cache_hit is True

    async def test_no_cache_hit(self, openai_provider):
        response_data = {
            "choices": [{"message": {"content": "hi", "role": "assistant"}}],
            "usage": {
                "prompt_tokens": 300,
                "completion_tokens": 50,
                "total_tokens": 350,
            },
        }
        mock_session = _mock_aiohttp_session(response_data)
        with patch("aiohttp.ClientSession", return_value=mock_session):
            result = await send_to_model(openai_provider, prompt=vetted("hi"))

        assert result.input_tokens == 300
        assert result.cache_read_tokens == 0
        assert result.prompt_cache_hit is False

    async def test_cache_prompt_never_leaks_into_body(self, openai_provider):
        response_data = {
            "choices": [{"message": {"content": "hi", "role": "assistant"}}],
            "usage": {"total_tokens": 10},
        }
        mock_session = _mock_aiohttp_session(response_data)
        with patch("aiohttp.ClientSession", return_value=mock_session):
            # cache_prompt=True must be popped, not forwarded — OpenAI rejects
            # unknown body fields with a 400.
            await send_to_model(openai_provider, prompt=vetted("hi"), cache_prompt=True)

        body = _request_body(mock_session)
        assert "cache_prompt" not in body
