"""``create-user`` prints what the API refused, and advice that fits (#3559)."""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
STUBS = r"""
docker() { echo api; }; is_running() { true; }; print_header() { :; }
print_error() { echo "E: $1"; }; print_info() { echo "I: $1"; }
curl() { if [[ "$*" == *register* ]]; then printf '%s\n%s' "$BODY" "$CODE"; fi; }
"""
SCRIPTS = pytest.mark.parametrize(
    "script", ["faultmaven.sh", "scripts/faultmaven-dev.sh"]
)


def _answer(cwd, script, code, body, stubs=""):
    """What the command prints after the call, blank lines dropped."""
    source = (ROOT / script).read_text()
    cut = re.search(r"^(?:cmd_)?create_user\(\) \{\n.*?^\}\n", source, re.S | re.M)[0]
    done = subprocess.run(
        ["bash", "-c", f"set -e\n{STUBS}\n{stubs}\n{cut}\n{cut.split('(')[0]}"],
        input="kim\n\n\n\nyes\n",
        env={"PATH": os.environ["PATH"], "CODE": str(code), "BODY": body},
        cwd=cwd,
        capture_output=True,
        text=True,
    )

    assert (done.returncode, done.stderr) == (1, "")
    _, _, answer = done.stdout.partition("Creating user via API...\n")
    return [line for line in answer.splitlines() if line]


@pytest.mark.parametrize(
    ("code", "body", "message", "advice"),
    [
        (409, {"detail": "K", "conflict_reason": "duplicate_email"}, "K", "email"),
        (409, {"detail": "K exists"}, "K exists", "different username"),
        (422, {"detail": "K is reserved"}, "K is reserved", None),
        (
            422,
            {"detail": "V", "errors": [{"msg": "Not an email"}]},
            "Not an email",
            None,
        ),
    ],
)
@SCRIPTS
def test_a_refusal_is_printed(tmp_path, script, code, body, message, advice):
    error, *info = _answer(tmp_path, script, code, json.dumps(body))

    assert error == f"E: {message}"
    assert len(info) == (advice is not None) and (advice or "") in "".join(info)


@pytest.mark.parametrize("code", [409, 422])
@pytest.mark.parametrize(
    ("body", "stub"),
    [
        ("<html>K</html>", ""),
        ("[1]", ""),
        ("{}", ""),
        ('{"detail": null}', ""),
        ('{"detail": " "}', ""),
        ('{"detail": {"a": 1}}', ""),
        ('{"detail": "K"}', "python3() { echo 'not found' >&2; return 127; }"),
    ],
)
@SCRIPTS
def test_an_unreadable_refusal_is_printed_raw(tmp_path, script, body, stub, code):
    answer = _answer(tmp_path, script, code, body, stub)

    assert answer == [f"E: Failed to create user (HTTP {code})", "Response:", body]
