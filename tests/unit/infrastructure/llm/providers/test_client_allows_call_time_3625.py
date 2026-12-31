"""The HTTP client allows a call the time its step asked for (#3625).

The attempt's deadline and the client's own timeout are both built from the
provider's base timeout, so raising only the attempt's leaves the client to cut
the call at the base. A real client against a server this test binds.
"""

import asyncio
import time

import pytest
from aiohttp import web

from faultmaven.exceptions import LLMException
from faultmaven.infrastructure.llm.dispatch import send_to_model
from faultmaven.infrastructure.llm.provider_timeout import (
    allow_call_time,
    client_timeout,
)
from faultmaven.infrastructure.llm.providers.base import ProviderConfig
from faultmaven.infrastructure.llm.providers.openai_provider import OpenAIProvider
from tests.model_content import vetted

pytestmark = [pytest.mark.unit, pytest.mark.llm]

BASE = 0.3
ANSWER_AFTER = 0.9


@pytest.fixture
async def provider():
    async def answer(request):
        await asyncio.sleep(ANSWER_AFTER)
        return web.json_response(
            {
                "model": "gpt-4o",
                "choices": [
                    {"message": {"content": "ok"}, "finish_reason": "stop"},
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }
        )

    app = web.Application()
    app.router.add_post("/v1/chat/completions", answer)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    try:
        yield OpenAIProvider(
            ProviderConfig(
                name="openai",
                api_key="test",
                base_url=f"http://127.0.0.1:{port}/v1",
                models=["gpt-4o"],
                timeout=BASE,
            )
        )
    finally:
        await runner.cleanup()


async def test_the_client_cuts_an_ordinary_call_at_its_own_timeout(provider):
    started = time.monotonic()
    with pytest.raises(LLMException) as cut:
        await send_to_model(provider, prompt=vetted("p"))
    assert cut.value.status_code == 504
    assert f"after {BASE}s" in str(cut.value)
    assert time.monotonic() - started < ANSWER_AFTER


async def test_the_client_allows_the_time_the_step_asked_for(provider):
    with allow_call_time(30.0):
        response = await send_to_model(provider, prompt=vetted("p"))
    assert response.content == "ok"


def test_the_time_asked_for_ends_with_its_block():
    with allow_call_time(50.0):
        assert client_timeout(30.0) == 50.0
        assert client_timeout(90.0) == 90.0
    assert client_timeout(30.0) == 30.0
