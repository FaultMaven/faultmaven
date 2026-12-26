"""Fixtures for the knowledge module's tests."""

import pytest

from faultmaven.modules.knowledge.domain.services import runbook_validator


@pytest.fixture(autouse=True)
def _no_read_limit_in_the_test_process(monkeypatch):
    """The runbook check's CPU limit also counts garbage collection, which in a
    process holding a whole test session can take seconds and refuse a clean
    body (#3544). The gate's worker processes keep the product's limit."""
    monkeypatch.setattr(runbook_validator, "_READ_SECONDS", 600.0)
