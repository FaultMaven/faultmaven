"""What a log line shows of a value from outside our code: what our code resolved
it to, else its kind and its length (#3635, principles section 7 "Who decides")."""

import asyncio
import logging
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import Request
from starlette.datastructures import Headers

from faultmaven.api.exception_handlers import _declared_names
from faultmaven.api.middleware import client_ip
from faultmaven.api.middleware.client_ip import (
    loggable_addresses,
    parse_trusted_proxies,
)
from faultmaven.api.middleware.logging import _loggable_length
from faultmaven.infrastructure.concurrency.owned_claim import take_claim
from faultmaven.infrastructure.persistence import database
from faultmaven.modules.auth.domain.services.oauth_service import (
    _loggable_redirect_uri,
)
from faultmaven.modules.auth.infrastructure.repositories import (
    sso_personal_enterprise_repository as enterprises,
)
from faultmaven.modules.auth.infrastructure.sso.workos_provider import (
    loggable_organization_id,
)
from faultmaven.modules.knowledge.api.conversion_routes import CONVERSION_ALLOWED_TYPES
from faultmaven.utils.loggable_key import (
    MEDIA_TYPES,
    loggable_media_type,
    loggable_member,
)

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


@pytest.mark.parametrize("entry", ["10.0.0.1", "1", "[fe80::1%" + "z" * 999])
@pytest.mark.parametrize("entries", [1_000, 100_000])
def test_a_long_forwarding_header_costs_a_fixed_number_of_parses(
    entry, entries, monkeypatch
):
    parsed = Mock(side_effect=client_ip._parse_address)
    monkeypatch.setattr(client_ip, "_parse_address", parsed)
    header = ",".join([entry] * entries)

    shown = loggable_addresses(header)

    others = entries - 5 if entry == "10.0.0.1" else entries
    assert shown.endswith(f"{others} other entries")
    assert parsed.call_count <= client_ip._ENTRIES_READ

    parsed.reset_mock()
    proxies = parse_trusted_proxies(["10.0.0.0/8"])
    request = Mock(headers=Headers({"x-forwarded-for": header}))
    request.client.host = "10.0.0.9"
    assert client_ip.resolve_client_ip(request, proxies) == "10.0.0.9"
    assert parsed.call_count <= client_ip._ENTRIES_READ + 1


def test_five_addresses_past_the_bound_show_as_a_count():
    header = "not one," * client_ip._ENTRIES_READ + "10.0.0.1"

    assert loggable_addresses(header) == "33 other entries"


def test_a_forwarded_address_is_one_key_whatever_its_zone():
    """The limiter's key and every line: a zone is text the client wrote."""
    proxies = parse_trusted_proxies(["10.0.0.0/8", "fe80::9"])

    def resolved(peer, forwarded):
        request = Mock(headers=Headers({"x-forwarded-for": forwarded}))
        request.client.host = peer
        return client_ip.resolve_client_ip(request, proxies)

    hops = ("fe80::1", "fe80::1%a-name", "[fe80::1%another]:443", "FE80::0001%1")
    assert {resolved("10.0.0.9", hop) for hop in hops} == {"fe80::1"}
    # The socket peer is the kernel's: as it is, zone included.
    assert resolved("fe80::1%eth0", "") == "fe80::1%eth0"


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


def test_a_media_type_is_named_only_as_one_the_code_declares():
    assert loggable_media_type("Text/Markdown; charset=utf-8") == "text/markdown"
    for other in ("a-name/of-hers", "application/x-ann", "text/plain-ann"):
        said = f"<unrecognized content type, {len(other)} characters>"
        assert loggable_media_type(other) == said
    # What a conversion accepts stays readable on its lines.
    assert set(CONVERSION_ALLOWED_TYPES) <= MEDIA_TYPES


async def test_no_line_names_a_claim_by_its_key(caplog):
    """The store fails after the claim is taken: its renewal, then its release."""
    waits = iter([None])

    async def interval():
        if next(waits, "done"):
            await asyncio.Event().wait()

    store = Mock(set=AsyncMock(return_value=True))
    store.eval = AsyncMock(side_effect=ConnectionError("refused"))
    claim = await take_claim(
        store,
        "turn:a-clients-own-key",
        ttl_seconds=5,
        purpose="keyed turns",
        backstop="none",
        renew=interval,
    )
    while store.eval.await_count == 0:
        await asyncio.sleep(0)
    await claim.release()

    assert caplog.messages == [
        "Could not renew the claim of keyed turns: ConnectionError",
        "Could not release the claim of keyed turns: ConnectionError",
    ]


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


@pytest.mark.parametrize(
    "key, value, shown",
    [
        ("enterprises.slug", "p-0a1b2c3d4e5f", "p-0a1b2c3d4e5f"),
        ("unknown", "p-0a1b2c3d4e5f", "p-0a1b2c3d4e5f"),
        (enterprises._MAPPING_KEY, "org_01HQZX9K3P4M5N6R7S8T9V0W1X", ...),
        (
            enterprises._MAPPING_KEY,
            "p-acme-example",
            "<unrecognized organization id, 14 characters>",
        ),
    ],
)
async def test_a_collision_shows_our_slug_and_resolves_the_providers_id(
    key, value, shown, monkeypatch
):
    repository = enterprises.SessionlessSSOPersonalEnterpriseRepository()
    collision = enterprises.PersonalTenantCollision(key, value)
    for name, answer in {
        "_write": AsyncMock(side_effect=enterprises.IntegrityError("", {}, OSError())),
        "get": AsyncMock(return_value=None),
        "_diagnose_collision": AsyncMock(return_value=collision),
    }.items():
        monkeypatch.setattr(repository, name, answer)
    logger = Mock()
    monkeypatch.setattr(enterprises, "logger", logger)

    with pytest.raises(enterprises.PersonalTenantCollision):
        await repository.provision(
            provider="workos",
            provider_user_id="u",
            provider_org_id="o",
            name="n",
            slug="s",
        )

    said = logger.error.call_args.kwargs
    assert said["colliding_key"] == key
    assert said["colliding_value"] == (value if shown is ... else shown)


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
