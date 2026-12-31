"""``CASE_ARCHIVING_START_DATE`` is a calendar date or empty, and only a cloud
deployment takes one (#3576). Built as every process builds its settings."""

from datetime import date

import pytest

from faultmaven.config.settings import build_settings
from faultmaven.models.exceptions import ConfigurationError

pytestmark = [pytest.mark.unit]

NAME = "CASE_ARCHIVING_START_DATE"


def _start(monkeypatch, value=None, mode="cloud"):
    monkeypatch.setenv("DEPLOYMENT_MODE", mode)
    monkeypatch.delenv(NAME, raising=False)
    if value is not None:
        monkeypatch.setenv(NAME, value)
    return build_settings().case.archiving_start_date


@pytest.mark.parametrize("mode", ["standalone", "cloud"])
@pytest.mark.parametrize("value", [None, "", "  "])
def test_no_date_is_accepted_everywhere(monkeypatch, value, mode):
    assert _start(monkeypatch, value, mode) is None


def test_the_hosted_service_takes_a_date(monkeypatch):
    assert _start(monkeypatch, " 2027-01-15 ") == date(2027, 1, 15)


def test_any_other_deployment_refuses_one_and_says_what_to_do(monkeypatch):
    with pytest.raises(ConfigurationError) as refused:
        _start(monkeypatch, "2027-01-15", "standalone")
    text = str(refused.value)
    assert NAME in text and "DEPLOYMENT_MODE=cloud" in text and "unset it" in text


@pytest.mark.parametrize(
    "value", ["soon", "2027-13-01", "15.01.2027", "0", "2027-01-15T00:00:00"]
)
def test_anything_but_a_date_fails_startup(monkeypatch, value):
    """``0`` is not "off": read as a Unix time it would be a date in 1970."""
    with pytest.raises(ConfigurationError, match=f"(?s){NAME}.*YYYY-MM-DD"):
        _start(monkeypatch, value)
