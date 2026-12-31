"""The request sweep (``request_sweep.py``) with the database unreachable."""

import pytest

from tests.integration.api.request_sweep import (
    booted,  # noqa: F401 - the fixture `send` asks for
    operations,
    send,  # noqa: F401 - a fixture
    sweep_operation,
)

pytestmark = [pytest.mark.integration, pytest.mark.security]


@pytest.mark.parametrize("path, method", operations())
def test_no_line_holds_what_a_client_sent(send, path, method):  # noqa: F811
    sweep_operation(send, path, method, unreachable="database")
