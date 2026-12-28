"""The ChromaDB client must not fail open to a local PersistentClient under cloud (#901).

The provider used to answer an unreachable ChromaDB server with a WARNING and a
``PersistentClient`` inside the calling pod. On the #629 flip rehearsal that let
``kb_seed`` write 91 runbooks' vectors into an ephemeral Job container, log
``failed=0`` and exit 0 — while the shared server held zero vectors and the
Postgres rows landed in the shared database. Last of the fail-open trio after
#885 (container init) and #893/#895 (FakeRedis).

A named server that is unusable is refused in every mode
(``ChromaUnavailableError``, a ``DeploymentCoherenceError``, so the same
boot-refusal path as the Redis gate, #3582). Cloud refuses to name none too;
there standalone's intended backend is the ``PersistentClient``.

Settings are the REAL ``FaultMavenSettings``: a stand-in's ``is_cloud`` is
truthy in both modes, which would let the standalone half of each pair pass
against a dead gate.
"""

import traceback
from types import SimpleNamespace

import chromadb
import pytest

from faultmaven.container.providers.infrastructure import _create_chromadb_client
from faultmaven.infrastructure.chroma_client import (
    ChromaUnavailableError,
    is_external_chroma_configured,
)
from tests.chroma_clients import closed_at_teardown
from tests.unit.container.conftest import make_chroma_settings as _settings

pytestmark = [pytest.mark.unit, pytest.mark.security]


class _ExplodingHttpClient:
    """Stand-in for an unreachable server: construction raises, like the real
    HttpClient does on connect timeout."""

    def __init__(self, *args, **kwargs):
        raise ValueError("[Errno 110] Connection timed out")


# --------------------------------------------------------------------------- #
# Cloud: refusal
# --------------------------------------------------------------------------- #


def test_cloud_unreachable_server_refuses_instead_of_falling_back(monkeypatch):
    monkeypatch.setattr(chromadb, "HttpClient", _ExplodingHttpClient)
    settings = _settings(cloud=True, chromadb_url="http://chromadb:8000")
    assert settings.is_cloud is True

    with pytest.raises(ChromaUnavailableError, match="PersistentClient") as refused:
        _create_chromadb_client(settings, "./data/ignored", "KB")
    assert "unusable: http://chromadb:8000: ValueError." in str(refused.value)


def test_cloud_without_chromadb_url_refuses(monkeypatch):
    """The quiet path — no URL, no probe, straight to PersistentClient — must
    refuse too, not just the probe-failure path."""

    def _must_not_be_called(*args, **kwargs):  # pragma: no cover - the assertion
        raise AssertionError("HttpClient must not be probed when no URL is set")

    monkeypatch.setattr(chromadb, "HttpClient", _must_not_be_called)
    settings = _settings(cloud=True, chromadb_url="")

    with pytest.raises(ChromaUnavailableError, match="CHROMADB_URL"):
        _create_chromadb_client(settings, "./data/ignored", "KB")


def test_cloud_legacy_storage_type_refuses():
    """A legacy VECTOR_STORAGE_TYPE deselects the external server even with a
    URL set — under cloud that is the same refusal, not a silent local store."""
    settings = _settings(
        cloud=True, chromadb_url="http://chromadb:8000", vector_storage_type="inmemory"
    )

    with pytest.raises(ChromaUnavailableError):
        _create_chromadb_client(settings, "./data/ignored", "KB")


def test_skip_service_checks_cannot_skip_the_gate_under_cloud(monkeypatch):
    """SKIP_SERVICE_CHECKS must not buy a cloud pod its way past the vector
    store — same principle as the Redis skip gate (#895): the skip branch goes
    THROUGH the gate, not around it."""

    def _must_not_be_called(*args, **kwargs):  # pragma: no cover - the assertion
        raise AssertionError("no client may be built when skipping")

    monkeypatch.setattr(chromadb, "HttpClient", _must_not_be_called)
    settings = _settings(cloud=True, chromadb_url="http://chromadb:8000")
    settings.server.skip_service_checks = True

    with pytest.raises(ChromaUnavailableError, match="SKIP_SERVICE_CHECKS"):
        _create_chromadb_client(settings, "./data/ignored", "KB")


def test_skip_service_checks_still_skips_under_standalone():
    """Standalone keeps the skip: no client, downstream stores register
    disabled — dev and CI ergonomics depend on it."""
    settings = _settings(cloud=False)
    settings.server.skip_service_checks = True

    assert _create_chromadb_client(settings, "./data/ignored", "KB") is None


def test_cloud_reachable_server_returns_the_http_client(monkeypatch):
    """The gate must be able to PASS: with a reachable server, cloud gets the
    HttpClient and no refusal — proves the refusal branch is reachable-only.

    The sentinel carries the ``_server._session`` ``build_http_client`` sets
    its request timeout on (#2056); a client without one is refused."""
    sentinel = SimpleNamespace(_server=SimpleNamespace(_session=SimpleNamespace()))
    monkeypatch.setattr(chromadb, "HttpClient", lambda **kwargs: sentinel)
    settings = _settings(cloud=True, chromadb_url="http://chromadb:8000")

    client = _create_chromadb_client(settings, "./data/ignored", "KB")

    assert client is sentinel


# --------------------------------------------------------------------------- #
# Standalone: a named server, or the local client
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("url", "tried"),
    [
        ("http://chromadb:8000", ("http://chromadb:8000", 8000, False)),
        ("https://hunter2:hunter2@chromadb", ("https://chromadb:443", 443, True)),
        ("//chromadb:8000/hunter2", ("http://chromadb:8000", 8000, False)),
        ("http://[::1]:8001", ("http://[::1]:8001", 8001, False)),
    ],
)
def test_standalone_unusable_server_is_refused(
    monkeypatch, tmp_path, caplog, url, tried
):
    asked = []

    def _http_client(host, port, ssl, **_):
        asked.append((host, port, ssl))
        raise ValueError(f"Connection to {url} timed out")

    monkeypatch.setattr(chromadb, "HttpClient", _http_client)
    settings = _settings(cloud=False, chromadb_url=url)

    with caplog.at_level("DEBUG"):
        with pytest.raises(ChromaUnavailableError) as refused:
            _create_chromadb_client(settings, str(tmp_path / "chroma"), "KB")

    message = str(refused.value)
    assert message.startswith(
        "CHROMADB_URL names a ChromaDB server that could not be used at startup "
        f"({tried[0]}: ValueError)."
    )
    said = "".join(traceback.format_exception(refused.value)) + caplog.text
    assert "hunter2" not in said and asked == [tried]
    assert "set CHROMADB_URL blank to run on the local store" in message
    assert not (tmp_path / "chroma").exists()


@pytest.mark.parametrize("cloud", [False, True])
@pytest.mark.parametrize(
    "url",
    [
        "chroma.internal:8001",
        "127.0.0.1:52377",
        "http//127.0.0.1:8001",
        "chroma.internal",
        "http://:8001",
        "http://chroma.internal:hunter2",
        "http://chroma.internal:99999",
        "http://u:hunter2/x@chroma.internal:8001",
        "http://hunter2:12/34@chroma.internal:8001",
    ],
)
def test_a_url_that_cannot_be_read_is_refused_and_dials_none(monkeypatch, url, cloud):
    """``localhost`` was dialled for a URL without a host, and its silence blamed."""

    def _dialled(**kwargs):
        raise AssertionError(f"dialled {kwargs['host']}")

    monkeypatch.setattr(chromadb, "HttpClient", _dialled)
    settings = _settings(cloud=cloud, chromadb_url=url)

    with pytest.raises(ChromaUnavailableError) as refused:
        _create_chromadb_client(settings, "./data/ignored", "KB")

    assert str(refused.value) == (
        "CHROMADB_URL cannot be read as a server's address and options. Write it "
        'as http://host:port, with any "/", "?", "#", "@" or "%" in a user name or '
        "password percent-encoded."
    )
    assert "hunter2" not in "".join(traceback.format_exception(refused.value))


def test_standalone_without_url_gets_persistent_client(tmp_path):
    settings = _settings(cloud=False, chromadb_url="")

    client = closed_at_teardown(
        _create_chromadb_client(settings, str(tmp_path / "chroma"), "KB")
    )

    assert client is not None
    assert (tmp_path / "chroma").exists()


# --------------------------------------------------------------------------- #
# The shared predicate — the dispatch site and the coherence gate read this
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("url", "storage_type", "expected"),
    [
        ("http://chromadb:8000", "chromadb", True),
        ("http://chromadb:8000", "chroma", True),
        ("http://chromadb:8000", "ChromaDB", True),  # case-insensitive
        ("", "chromadb", False),
        ("   ", "chromadb", False),
        ("http://chromadb:8000", "inmemory", False),
        ("http://chromadb:8000", "", False),
    ],
)
def test_is_external_chroma_configured(url, storage_type, expected):
    settings = _settings(cloud=True, chromadb_url=url, vector_storage_type=storage_type)
    assert is_external_chroma_configured(settings) is expected
