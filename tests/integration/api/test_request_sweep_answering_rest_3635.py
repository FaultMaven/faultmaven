"""The request sweep (``request_sweep.py``) of every other operation, with every store answering."""

import pytest

from tests.integration.api.request_sweep import (
    CASES,
    KNOWLEDGE,
    booted,  # noqa: F401 - the fixture `send` asks for
    operations,
    send,  # noqa: F401 - a fixture
    sweep_operation,
)

pytestmark = [pytest.mark.integration, pytest.mark.security]


@pytest.mark.parametrize("path, method", operations(but=(KNOWLEDGE, CASES)))
def test_no_line_holds_what_a_client_sent(send, path, method):  # noqa: F811
    sweep_operation(send, path, method, unreachable=None)
