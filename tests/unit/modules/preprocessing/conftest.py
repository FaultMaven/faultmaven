"""Fixtures for the preprocessing service's tests."""

import asyncio

import pytest

# Bound here, before a test patches ``config.settings.get_settings``: the slot
# wait imports this module lazily, and a first import under the patch keeps the
# stub as its ``get_settings`` for every later test in the process.
import faultmaven.providers.tenancy.factory  # noqa: F401


@pytest.fixture
def spawned(monkeypatch):
    """Every Tier 1 worker the test starts, to read how many ran and how each
    ended (#2637)."""
    processes: list[asyncio.subprocess.Process] = []
    spawn = asyncio.create_subprocess_exec

    async def record(*args, **kwargs):
        processes.append(await spawn(*args, **kwargs))
        return processes[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    return processes
