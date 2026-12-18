"""A Tier 1 worker pays the secret grammar's compiles before ``working`` (#3475).

The grammar compiled on first use (``_Deferred``, the strict readers' open
twins, the skip union, the list triggers), and in a fresh worker first use was
``extract``: 1.2-1.4 s of CPU inside the 2 s work bound, so a loaded server
answered the timeout preview for milliseconds of work. The worker now has the
extractor ``prepare`` in its request step, under an allowance of its own
(``TIER1_PREPARE_SECONDS``), and the work compiles nothing.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from faultmaven.modules.preprocessing import preprocessing_service as ps

pytestmark = [pytest.mark.unit]

_REPO = Path(__file__).resolve().parents[4]

#: Each reaches a first use of the grammar: a plain pair; a suffix key and
#: the added words; a MySQL command line with an unpaired quote (the open
#: twins); a JSON string with escaped quotes and an escaped-slash URL (the
#: decoded reading); a block scalar holding a list over lines (the list
#: triggers); a key whose value is on the next line (a line-scope read).
ROWS = {
    "plain": "db_password: hunter2secret\nport: 5432\n",
    "suffix-and-added": (
        "password_old: abc123xyz\nclientSecret: q8Zr2kLm\n"
        "DB_PASS: s3cr3tvalue\npasscode: 991234\n"
    ),
    "mysql-unpaired-quote": 'command: mysql -u root "-phunter2 --host db\n',
    "json-escaped": (
        '{"cmd": "run \\"x\\" --password=\\"hunter2\\"",'
        ' "url": "https:\\/\\/user:pa55word@db.example.com\\/app"}\n'
    ),
    "block-scalar": "script: |\n  args:\n    - mysql\n    - -phunter2\n",
    "line-scope": "notes: |\n  creds:\n    password:\n      hunter2secret\n",
}
SECRETS = ("hunter2", "abc123xyz", "q8Zr2kLm", "s3cr3tvalue", "991234", "pa55word")

#: Run in a fresh interpreter: builds the extractor (which must compile none
#: of the grammar), then for each row has the worker's request step return
#: ``work`` and counts every regex compile while ``work()`` runs, from any
#: frame; a compile under the counter shows it counts.
_SCRIPT = """
import json, re, sys
from re import _compiler
from faultmaven.infrastructure.security import secret_patterns
from faultmaven.modules.preprocessing import extraction_worker
from faultmaven.modules.preprocessing.extractors.config_extractor import (
    StructuredConfigExtractor,
)
StructuredConfigExtractor()
out = {"built_twins": len(secret_patterns._TWINS), "rows": {}}
compile_, counted = _compiler.compile, []
def counting(*args, **kwargs):
    counted.append(str(args[0])[:80])
    return compile_(*args, **kwargs)
name = StructuredConfigExtractor.__module__ + ":StructuredConfigExtractor"
for row, content in json.loads(sys.stdin.read()).items():
    work = extraction_worker._extract({"extractor": name, "parts": [content]}, None)
    counted.clear()
    _compiler.compile = counting
    try:
        result = work()
    finally:
        _compiler.compile = compile_
    out["rows"][row] = [list(counted), result.file_extract]
counted.clear()
_compiler.compile = counting
re.compile("a control the counter must see, #3475")
_compiler.compile = compile_
out["control"] = len(counted)
print(json.dumps(out))
"""


def test_the_work_step_compiles_nothing_after_working():
    ran = subprocess.run(
        [sys.executable, "-c", _SCRIPT],
        input=json.dumps(ROWS),
        capture_output=True,
        text=True,
        cwd=_REPO,
        timeout=120,
        check=True,
    )
    out = json.loads(ran.stdout.splitlines()[-1])

    assert out["control"] == 1
    assert out["built_twins"] == 0  # the API builds every extractor: no cost
    for row, (compiled, extract) in out["rows"].items():
        assert compiled == [], row
        assert not [s for s in SECRETS if s in extract], row  # the grammar read it


def test_the_request_step_holds_the_prepare_allowance(monkeypatch):
    """The call's bound, and ``RLIMIT_CPU`` with it, is the sum of the steps:
    the request step's allowance holds ``prepare``'s, the result's does not."""
    monkeypatch.setattr(ps, "TIER1_TRANSFER_BASE_SECONDS", 0.5)
    monkeypatch.setattr(ps, "TIER1_TRANSFER_SECONDS_PER_MB", 0.25)
    monkeypatch.setattr(ps, "TIER1_PREPARE_SECONDS", 7.0)

    phases = ps.tier1_limits(4)[0]

    assert (phases.request, phases.result) == (1.5 + 7.0, 1.5)
