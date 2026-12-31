"""What ``run_server``'s options do about a proxy in front: the idle keep-alive
outlasts its own (infra#377), and its headers never name the peer (#3635)."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
import uvicorn

from faultmaven.config.settings import ServerSettings
from faultmaven.server import run_server

pytestmark = pytest.mark.unit

NGINX_UPSTREAM_KEEPALIVE_S = 60


def test_default_exceeds_ingress_nginx_upstream_keepalive():
    assert (
        ServerSettings.model_fields["timeout_keep_alive"].default
        > NGINX_UPSTREAM_KEEPALIVE_S
    )


def _options(**settings):
    """What ``run_server`` hands uvicorn under these server settings."""
    server = ServerSettings(**settings)
    with (
        patch("faultmaven.config.settings.get_settings") as get,
        patch("uvicorn.run") as run,
        # The configuration gates and the launcher migration have tests of their own.
        patch("faultmaven.bootstrap.configuration_gates.validate_configuration"),
    ):
        get.return_value = SimpleNamespace(
            server=server, run_startup_migrations=False, is_cloud=False
        )
        run_server()
    return run.call_args.kwargs


@pytest.mark.parametrize("workers", [1, 3])
def test_run_passes_timeout_keep_alive(workers):
    kwargs = _options(workers=workers, timeout_keep_alive=90)
    assert kwargs["timeout_keep_alive"] == 90
    assert kwargs["workers"] == workers


async def test_the_peer_the_app_sees_is_the_sockets(monkeypatch):
    """uvicorn's default believes a loopback peer's ``X-Forwarded-For``; only
    ``PROTECTION_TRUSTED_PROXIES`` decides whose headers are believed."""
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    seen = []

    async def app(scope, receive, send):
        seen.append((scope["client"], scope["scheme"]))

    config = uvicorn.Config(app, **{**_options(), "factory": False})
    config.load()
    headers = [(b"x-forwarded-for", b"free text"), (b"x-forwarded-proto", b"https")]
    peer = ("127.0.0.1", 4711)
    scope = {"type": "http", "client": peer, "scheme": "http", "headers": headers}
    await config.loaded_app(scope, None, None)

    assert seen == [(peer, "http")]
