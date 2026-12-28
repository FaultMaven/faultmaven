"""A named Redis or ChromaDB that does not answer ends the start (#3582).

The process itself is the subject: outside production a failed composition is
tolerated, and the API then serves a partial app. So the real server and the real
operator commands run in clean children, each with one variable naming a loopback
port that was bound and closed.
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from faultmaven.config.deployment_coherence import StoreUnavailableError
from faultmaven.config.settings import reset_settings
from tests.child_process import assert_no_child_refusals, child_env

pytestmark = pytest.mark.integration

_NAMED = {
    "REDIS_URL": {"REDIS_URL": "redis://:hunter2@127.0.0.1:{port}/0"},
    "REDIS_HOST": {"REDIS_HOST": "127.0.0.1", "REDIS_PORT": "{port}"},
    "CHROMADB_URL": {"CHROMADB_URL": "http://127.0.0.1:{port}"},
}
_SERVER = ["-m", "faultmaven.server"]
#: Cloud settings that pass every check of the configuration.
_CLOUD = {
    "DEPLOYMENT_MODE": "cloud",
    "TENANT_PROVIDER": "multi",
    "AUTH_MODE": "oauth",
    "OAUTH_ENABLED": "true",
    "JWT_PRIVATE_KEY": "unused",
    "JWT_PUBLIC_KEY": "unused",
    "DATABASE_URL": "postgresql+asyncpg://fm@127.0.0.1:1/fm",
    "REDIS_URL": "redis://:hunter2@127.0.0.1:{port}/0",
    "CHROMADB_URL": "http://127.0.0.1:{port}",
    "STORAGE_BACKEND": "s3",
    "S3_BUCKET_NAME": "evidence",
    # Without a key, boto3 asks the cloud's metadata address for one.
    "AWS_ACCESS_KEY_ID": "unused",
    "AWS_SECRET_ACCESS_KEY": "unused",
    "WORKOS_API_KEY": "unused",
    "WORKOS_CLIENT_ID": "unused",
    "WORKOS_REDIRECT_URI": "https://api.example.com/callback",
    "DELETION_RECORDS_ENDPOINT": "http://127.0.0.1:1",
    "DELETION_RECORDS_BUCKET": "records",
    "DELETION_RECORDS_ACCESS_KEY_ID": "unused",
    "DELETION_RECORDS_SECRET_ACCESS_KEY": "unused",
    "DELETION_RECORDS_LIST_ACCESS_KEY_ID": "unused",
    "DELETION_RECORDS_LIST_SECRET_ACCESS_KEY": "unused",
}


def _run(arguments: list[str], settings: dict[str, str]) -> tuple[int, str]:
    """The exit code and the whole output of ``python arguments``."""
    # Not tmp_path: its name holds "test", which selects the test environment.
    root = Path(tempfile.mkdtemp(prefix="fm-3582-"))
    try:
        with socket.socket() as named:
            named.bind(("127.0.0.1", 0))
            port = named.getsockname()[1]
            env = child_env(
                root,
                CONFIG_PRESET="none",
                CHAT_PROVIDER="gemini",
                GEMINI_API_KEY="unused",
                **{name: value.format(port=port) for name, value in settings.items()},
            )
        # Closed: nothing answers, and the child's guard lets it be asked.
        done = subprocess.run(
            [sys.executable, *arguments],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert_no_child_refusals(done.stderr)
        return done.returncode, done.stdout + done.stderr
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _command(module: str, *arguments: str) -> list[str]:
    code = f"import sys; from faultmaven.cli.{module} import main; main()"
    return ["-c", code, *arguments]


@pytest.mark.parametrize("environment", ["development", "production"])
@pytest.mark.parametrize("variable", list(_NAMED))
def test_the_server_process_exits_and_says_why(variable, environment):
    origins = '["https://app.example.com"]'  # production refuses the wildcard
    code, output = _run(
        _SERVER,
        {
            "ENVIRONMENT": environment,
            "CORS_ALLOW_ORIGINS": origins,
            **_NAMED[variable],
        },
    )

    assert code == 3, output[-3000:]
    assert f"{variable} names a " in output, output[-3000:]
    assert f"or set {variable} blank to run on the local store" in output
    assert "hunter2" not in output


def test_the_server_process_says_when_a_url_cannot_be_read():
    code, output = _run(_SERVER, {"CHROMADB_URL": "127.0.0.1:{port}"})

    assert code == 3, output[-3000:]
    assert "CHROMADB_URL cannot be read as a server's address and options." in output
    assert "could not be used" not in output


@pytest.mark.parametrize("variable", list(_NAMED))
async def test_the_container_never_tolerates_it(
    variable, reset_container, monkeypatch, tmp_path
):
    """In development it logs other failures and stays half composed, for the
    caller to go on with."""
    with socket.socket() as named:
        named.bind(("127.0.0.1", 0))
        port = named.getsockname()[1]
    for name, value in {
        "ENVIRONMENT": "development",
        "SKIP_SERVICE_CHECKS": "false",
        "PROTECTION_ENABLED": "false",
        "SANITIZE_PII": "false",
        "CHROMADB_KB_PERSIST_DIR": str(tmp_path / "kb"),
        "CHROMADB_EVIDENCE_PERSIST_DIR": str(tmp_path / "evidence"),
        **_NAMED[variable],
    }.items():
        monkeypatch.setenv(name, value.format(port=port))
    reset_settings()

    with pytest.raises(StoreUnavailableError, match=f"^{variable} names a "):
        await reset_container.initialize()


@pytest.mark.parametrize("variable", list(_NAMED))
def test_a_wipe_verification_fails(variable):
    command = _command("wipe_deployment", "--verify")
    code, output = _run(command, _NAMED[variable])

    assert code == 5, output[-3000:]
    assert f"{variable} names a " in output, output[-3000:]
    assert (
        f"set {variable} blank to run on the local store. For a wipe, make the "
        "server usable and re-run: with the variable blank this command inspects the "
        "local store and never reaches that server."
    ) in output
    assert "hunter2" not in output


def test_a_pass_over_the_stopped_deletes_is_refused():
    """``fm-finish-deletes`` runs only on cloud settings, which keep their message."""
    pytest.importorskip("boto3", reason="boto3 is a cloud-only dependency")
    code, output = _run(_command("finish_deletes"), _CLOUD)

    assert code == 1, output[-3000:]
    assert "External ChromaDB is required under DEPLOYMENT_MODE=cloud" in output
    assert "Refusing to run: " in output and "hunter2" not in output


@pytest.mark.parametrize(
    ("settings", "said"),
    [
        (_NAMED["REDIS_HOST"], "REDIS_HOST names a Redis server"),
        (
            {"REDIS_HOST": _NAMED["REDIS_URL"]["REDIS_URL"], "LOG_LEVEL": "DEBUG"},
            "REDIS_HOST is not a host name or an IP address alone.",
        ),
    ],
)
def test_a_command_that_composes_the_container_is_refused(settings, said):
    command = _command("promote_platform_admin", "admin")
    code, output = _run(command, settings)

    assert code == 1, output[-3000:]
    assert said in output and "hunter2" not in output, output[-3000:]
