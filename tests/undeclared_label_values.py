"""A metric label value outside its declared set fails the test that passed it (#2749).

Most producers catch every exception around ``.labels()``, so the shim's raise
alone would not be seen. Each value is therefore also recorded here, and the
autouse fixture in ``tests/conftest.py`` fails the test it belongs to, with
metrics on or off.
"""

from faultmaven.infrastructure.shims import metrics

#: The test whose protocol is running, set by ``pytest_runtest_protocol``.
current_test = ""

#: (test, message), stamped when the value is recorded: one a background task
#: records after its test was checked is not the next test's.
_recorded: list[tuple[str, str]] = []


def _record(message: str) -> None:
    _recorded.append((current_test, message))


def install() -> None:
    """Turn the shim's strict mode on for this process."""
    metrics.undeclared_value_recorder = _record


def take(test: str) -> list[str]:
    """Remove and return what *test* recorded."""
    mine = [message for stamp, message in _recorded if stamp == test]
    _recorded[:] = [entry for entry in _recorded if entry[0] != test]
    return mine
