"""What a log line shows of a value from outside our code: what our code resolved
it to, else its kind and its length (#3635, principles section 7 "Who decides")."""

import logging
from unittest.mock import Mock

import pytest
from fastapi import Request

from faultmaven.api.exception_handlers import _declared_names
from faultmaven.api.middleware.client_ip import loggable_addresses
from faultmaven.api.middleware.logging import _loggable_length
from faultmaven.infrastructure.persistence import database
from faultmaven.modules.auth.domain.services.oauth_service import (
    _loggable_redirect_uri,
)
from faultmaven.modules.auth.infrastructure.sso.workos_provider import (
    loggable_organization_id,
)
from faultmaven.utils.loggable_key import loggable_member

pytestmark = [pytest.mark.unit, pytest.mark.security]


@pytest.mark.parametrize(
    "header, shown",
    [
        (None, "none"),
        ("", "none"),
        ("203.0.113.9", "203.0.113.9"),
        ("203.0.113.9:4711, [2001:DB8::1]:80", "203.0.113.9, 2001:db8::1"),
        ("fe80::1%a-name", "fe80::1"),
        ("a name, 203.0.113.9, another", "203.0.113.9, 2 other entries"),
        ("not an address", "1 other entries"),
        (
            ", ".join(f"10.0.0.{n}" for n in range(1, 9)),
            "10.0.0.1, 10.0.0.2, 10.0.0.3, 10.0.0.4, 10.0.0.5, 3 other entries",
        ),
    ],
)
def test_a_forwarding_header_is_its_addresses_and_a_count(header, shown):
    assert loggable_addresses(header) == shown


@pytest.mark.parametrize(
    "header, shown",
    [(None, "none"), ("17", 17), ("a name", "invalid"), ("9" * 5000, "invalid")],
)
def test_a_content_length_is_a_number_or_invalid(header, shown):
    assert _loggable_length(header) == shown


def test_a_member_is_itself_and_any_other_value_its_length():
    assert loggable_member("active", ("active", "archived")) == "active"
    other = loggable_member("a secret", ("active", "archived"))
    assert other == "<unrecognized value, 8 characters>"


CHROME = f"https://{'a' * 32}.chromiumapp.org/"
FIREFOX = f"https://{'0f' * 20}.extensions.allizom.org"


@pytest.mark.parametrize(
    "uri, shown",
    [
        (CHROME, f"{CHROME.rstrip('/')}, {len(CHROME)} characters"),
        (FIREFOX, f"{FIREFOX}, {len(FIREFOX)} characters"),
        (f"{CHROME}ann", f"<https scheme, {len(CHROME) + 3} characters>"),
        ("https://ann.example/cb?token=x", "<https scheme, 30 characters>"),
        ("chrome-extension://ann/", "<chrome-extension scheme, 23 characters>"),
        ("javascript:ann()", "<another scheme, 16 characters>"),
        ("https://[ann", "<unparseable redirect URI, 12 characters>"),
        ("", "<another scheme, 0 characters>"),
    ],
)
def test_a_redirect_uri_is_its_scheme_and_a_shipped_host(uri, shown):
    assert _loggable_redirect_uri(uri) == shown


def test_an_organization_id_is_shown_only_in_the_providers_grammar():
    minted = "org_01HQZX9K3P4M5N6R7S8T9V0W1X"

    assert loggable_organization_id(minted) == minted
    for other in ("Acme Corp", "org_acme", f"{minted}x", "p-acme-example"):
        shown = loggable_organization_id(other)
        assert shown == f"<unrecognized organization id, {len(other)} characters>"


def test_a_request_with_no_route_declares_only_its_parts():
    request = Request({"type": "http", "headers": []})

    assert _declared_names(request) == {"body", "query", "path", "header", "cookie"}


def test_an_engine_line_shows_no_credential(caplog, monkeypatch):
    monkeypatch.setattr(database, "_engine", None)
    stop = Mock(side_effect=ZeroDivisionError)
    monkeypatch.setattr(database, "create_async_engine", stop)
    caplog.set_level(logging.INFO, logger=database.__name__)

    with pytest.raises(ZeroDivisionError):
        database.get_engine("postgresql+asyncpg://db.example/app?password=zq7xzq7x")

    said = "\n".join(caplog.messages)
    assert "Creating async engine for: " in said
    assert "zq7xzq7x" not in said
