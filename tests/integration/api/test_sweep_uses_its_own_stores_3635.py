"""The sweep's app runs on the stores the sweep named and on a registry of model
providers of its own, whatever this process built before it, and none of them
outlives it (#3635, #3626)."""

import pytest
from anyio.from_thread import start_blocking_portal

from faultmaven.container import container
from faultmaven.infrastructure import redis_client
from faultmaven.infrastructure.llm.providers import registry
from faultmaven.infrastructure.persistence import database
from faultmaven.infrastructure.storage import factory
from tests.integration.api.request_sweep import (
    _Operation,
    app,
    booted,  # noqa: F401 - the fixture `send` asks for
    send,  # noqa: F401 - a fixture
)

pytestmark = [pytest.mark.integration, pytest.mark.security]


@pytest.fixture(scope="module", autouse=True)
def built_before():
    """What another file can leave: each store built over the process's own paths,
    and a registry that found no provider."""
    with start_blocking_portal() as portal:
        portal.call(container.initialize)
    factory.get_storage_backend()
    database.get_session_factory()
    registry._registry = registry.ProviderRegistry()
    registry._registry._initialized = True
    yield str(database.get_engine().url)
    assert factory._storage_backend is None
    assert database._engine is None
    assert redis_client._fakeredis_server is None
    assert registry._registry is None
    assert not container.is_initialized


def test_the_sweeps_app_uses_the_stores_the_sweep_named(send, built_before):
    path = "/api/v1/cases/{case_id}/evidence/{evidence_id}/classification"
    operation = _Operation(app, path, "PATCH")
    send.fresh(path, operation.rows)
    answer, _ = send({"method": "PATCH", **operation.request()})

    assert answer.status_code == 200, answer.text
    assert str(database.get_engine().url) != built_before
    assert registry.get_registry().get_available_providers()
