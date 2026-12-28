"""``faultmaven.sh`` says which build each running container uses."""

import os
import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
API = "ghcr.io/faultmaven/faultmaven:latest"
DASHBOARD = "ghcr.io/faultmaven/faultmaven-dashboard:latest"

# Answers for the image ID a container runs. Asked about a tag, it answers with
# another revision: the tag has moved since the container was created.
DOCKER = r"""#!/bin/bash
[ -n "$DOCKER_DOWN" ] && { echo "Cannot connect to the Docker daemon" >&2; exit 1; }
case "$*" in
    "compose ps -q api") echo c-api ;;
    "compose ps -q dashboard") echo c-dashboard ;;
    "compose ps --format json") echo '{"State":"running"}' ;;
    "inspect --format {{.Image}} {{.Config.Image}} c-api") echo "sha256:api $API" ;;
    "inspect --format {{.Image}} {{.Config.Image}} c-dashboard") echo "sha256:dash $DASHBOARD" ;;
    "image inspect sha256:api "*revision*) echo "$API_REVISION" ;;
    "image inspect sha256:dash "*revision*) echo be47eb64f7624584 ;;
    "image inspect sha256:"*Created*) echo 2026-12-17T01:40:39.760674958Z ;;
    "image inspect "*) echo ffffffffffffffff ;;
esac
"""
API_BUILD = f"API build: sha-2d2d63f built 2026-12-17T01:40:39Z, started as {API}"
DASHBOARD_BUILD = (
    f"Dashboard build: sha-be47eb6 built 2026-12-17T01:40:39Z, started as {DASHBOARD}"
)


@pytest.fixture
def run(tmp_path):
    def _run(*args, curl_exit=0, **env):
        for name, body in {
            "docker": DOCKER,
            "curl": f"#!/bin/bash\nexit {curl_exit}\n",
        }.items():
            (tmp_path / name).write_text(body)
            (tmp_path / name).chmod(0o755)
        return subprocess.run(
            ["bash", str(ROOT / "faultmaven.sh"), "--no-color", *args],
            env={
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "API": API,
                "DASHBOARD": DASHBOARD,
                "API_REVISION": "2d2d63f290180f9d",
                **env,
            },
            capture_output=True,
            text=True,
        )

    return _run


@pytest.mark.parametrize(
    "args",
    [
        ("version",),
        ("--version",),
        ("-v",),
        ("health",),
        ("restart", "api"),
        ("restart",),
    ],
)
def test_the_running_builds_are_printed(run, args):
    done = run(*args)

    assert (done.returncode, done.stderr) == (0, "")
    assert API_BUILD in done.stdout
    assert DASHBOARD_BUILD in done.stdout
    assert "Unknown flag" not in done.stdout


@pytest.mark.parametrize("revision", ["", "<no value>"])
def test_an_image_built_from_source_is_called_that(run, revision):
    done = run("version", API_REVISION=revision)

    assert (
        "API build: built 2026-12-17T01:40:39Z (locally built — no revision label),"
        f" started as {API}" in done.stdout
    )


def test_version_works_without_docker(run):
    done = run("version", DOCKER_DOWN="1")

    assert (done.returncode, done.stderr) == (0, "")
    assert "FaultMaven CLI v" in done.stdout
    assert "no build to show" in done.stdout


def test_health_reports_every_service_when_one_is_down(run):
    done = run("health", curl_exit=7)

    assert done.returncode == 1
    assert API_BUILD in done.stdout
    assert done.stdout.count("NOT RESPONDING") == 2
    assert "2 service(s) not responding" in done.stdout


def test_dev_health_reports_every_failed_check(tmp_path):
    source = (ROOT / "scripts/faultmaven-dev.sh").read_text()
    check = re.search(r"^health_check\(\) \{\n.*?^\}\n", source, re.S | re.M)[0]
    (tmp_path / "pid").write_text("1")
    stubs = r"""
    print_header() { :; }; is_running() { true; }; ss() { :; }; curl() { return 7; }
    print_success() { echo "S: $1"; }; print_error() { echo "E: $1"; }
    DEFAULT_PORT=1; PID_FILE=pid; LOG_FILE=log
    """
    done = subprocess.run(
        ["bash", "-c", f"set -e\n{stubs}\n{check}\nhealth_check"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )

    assert done.returncode == 1
    assert "E: 4 check(s) failed" in done.stdout
