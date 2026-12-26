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
@pytest.mark.parametrize("script", ["faultmaven.sh", "scripts/faultmaven-dev.sh"])
def test_a_refusal_is_printed(tmp_path, script, code, body, message, advice):
    source = (ROOT / script).read_text()
    cut = re.search(r"^(?:cmd_)?create_user\(\) \{\n.*?^\}\n", source, re.S | re.M)[0]
    done = subprocess.run(
        ["bash", "-c", f"set -e\n{STUBS}\n{cut}\n{cut.split('(')[0]}"],
        input="kim\n\n\n\nyes\n",
        env={"PATH": os.environ["PATH"], "CODE": str(code), "BODY": json.dumps(body)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )

    assert done.returncode == 1, done.stderr
    _, _, answer = done.stdout.partition("Creating user via API...\n")
    error, *info = [line for line in answer.splitlines() if line]
    assert error == f"E: {message}"
    assert len(info) == (advice is not None) and (advice or "") in "".join(info)
