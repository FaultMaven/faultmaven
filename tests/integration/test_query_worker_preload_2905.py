"""The app's boot keeps the default preload: it starts the query worker
(``query_worker_stub`` in the real one's place) and waits for ``ready``, and
its shutdown reaps the worker (#2905)."""

import os
import signal
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from faultmaven.config.settings import get_settings, reset_settings
from faultmaven.infrastructure import query_embedder
from faultmaven.infrastructure.llm.providers.registry import reset_registry
from faultmaven.main import app
from tests.unit.infrastructure import query_worker_stub

pytestmark = [pytest.mark.integration]


def test_the_default_preload_starts_the_query_worker_and_shutdown_reaps_it(
    unshared_app_boot, monkeypatch, tmp_path
):
    monkeypatch.setattr(query_embedder, "_QUERY_WORKER", query_worker_stub.__name__)
    monkeypatch.setenv("FM_QUERY_STUB", "echo")
    monkeypatch.setenv("FM_QUERY_GATE", str(tmp_path / "gate"))
    with patch.dict(os.environ):
        os.environ.pop("PRELOAD_MODELS", None)  # the session's opt-out
        reset_settings()
        reset_registry()
        try:
            with TestClient(app) as client:
                worker = query_embedder._current
                preload = get_settings().embedding.preload_models
                ready = worker._start.done() and worker._start.exception() is None
                proc = worker.proc
                assert client.get("/health").status_code == 200
        finally:
            reset_settings()
            reset_registry()

    assert preload == ["BAAI/bge-m3"]
    assert ready and proc is not None
    assert proc.returncode == -signal.SIGKILL
    assert query_embedder._current is None
