"""When the API runs the passes that finish a stopped delete (#3566). What a pass
does is ``tests/integration/test_finish_deletes_3566.py``."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI

from faultmaven.bootstrap import lifespan
from faultmaven.config.settings import get_settings
from faultmaven.infrastructure.concurrency.teardown import cancel_and_wait
from faultmaven.infrastructure.observability.apm_integration import apm_integration
from faultmaven.infrastructure.tasks import finish_deletes as module

pytestmark = pytest.mark.unit


class _Records:
    """Lists nothing, after failing ``failures`` times."""

    def __init__(self, adapter="database", failures=0):
        self.adapter, self.failures, self.listed = adapter, failures, 0
        self.again = asyncio.Event()

    async def list_requested(self):
        self.listed += 1
        if self.listed <= self.failures:
            raise ConnectionError("db.internal:5432 refused")
        self.again.set()
        return []


async def test_a_pass_runs_at_once_and_again_after_one_that_failed(monkeypatch, caplog):
    assert module.INTERVAL_SECONDS == 300
    monkeypatch.setattr(module, "INTERVAL_SECONDS", 0)
    records = _Records(failures=1)
    task = module.start_finishing_deletes(records, {})
    await asyncio.wait_for(records.again.wait(), 10)
    await cancel_and_wait(task)

    assert task.cancelled() and records.listed >= 2
    assert "The deletes were not listed: ConnectionError" in caplog.text
    assert "db.internal" not in caplog.text


@pytest.mark.parametrize(
    "adapter, skip",
    [("database", False), ("database", True), ("object_store", False), (None, False)],
)
async def test_the_api_runs_the_passes_only_over_the_table(
    monkeypatch, caplog, adapter, skip
):
    """Through the lifespan's own start and stop, with ``RUN_SCHEDULER`` off; and
    never under ``SKIP_SERVICE_CHECKS``."""
    caplog.set_level("INFO")
    monkeypatch.setenv("RUN_SCHEDULER", "false")
    settings = get_settings().model_copy(deep=True)
    assert settings.server.run_scheduler is False
    settings.server.skip_service_checks = skip
    for step in ("_preload_models", "_bootstrap_kb_step", "decompose_application"):
        monkeypatch.setattr(lifespan, step, AsyncMock())
    monkeypatch.setattr(apm_integration, "start_background_export", lambda: None)
    app = FastAPI()
    records = _Records(adapter) if adapter else None
    app.state.deletion_records = records
    app.state.case_service = SimpleNamespace()
    app.state.knowledge_service = SimpleNamespace()
    given, start = [], module.start_finishing_deletes
    monkeypatch.setattr(
        module, "start_finishing_deletes", lambda r, f: given.append(f) or start(r, f)
    )

    await lifespan._start_serving(app, settings)
    task = getattr(app.state, "finish_deletes_task", None)
    said = "SKIP_SERVICE_CHECKS=true: unfinished deletes are left"
    assert caplog.text.count(said) == skip
    if adapter != "database" or skip:
        assert task is None
        return
    assert given == [
        {"case": app.state.case_service, "document": app.state.knowledge_service}
    ]
    assert records.listed == 0  # started, and the start did not wait for it
    await asyncio.wait_for(records.again.wait(), 10)
    stops = dict(lifespan._serving_stops(app))
    await stops["Stopping the finisher of deletes"]()
    assert task.cancelled() and not hasattr(app.state, "finish_deletes_task")


async def test_a_finisher_that_cannot_start_does_not_stop_the_api(monkeypatch, caplog):
    for step in ("_preload_models", "_bootstrap_kb_step"):
        monkeypatch.setattr(lifespan, step, AsyncMock())
    monkeypatch.setattr(apm_integration, "start_background_export", lambda: None)
    settings = get_settings().model_copy(deep=True)
    settings.server.skip_service_checks = False
    await lifespan._start_serving(FastAPI(), settings)  # with nothing composed
    assert "Unfinished deletes are not finished (non-fatal)" in caplog.text


async def test_the_composition_gives_both_deletes_the_records(reset_container):
    await reset_container.initialize()
    records = reset_container.get_service("deletion_records")
    assert records.adapter == "database"
    assert reset_container.get_case_service().deletion_records is records
    assert reset_container.get_knowledge_service()._deletion_records is records
