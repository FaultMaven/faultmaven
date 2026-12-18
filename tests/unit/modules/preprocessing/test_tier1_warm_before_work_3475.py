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

#: Each row, read alone by a cold worker, and the grammar path it must reach
#: there (``_REACHED``), so dropping that path's warm-up from ``prepare``
#: fails the row: a plain pair (a keyed scan); a suffix key and the added
#: words (the added families' lines); a MySQL line whose strict and open
#: parses differ (the open set's reading); a value holding JSON-escaped quotes
#: (the decoded reading; a parsed JSON string arrives unescaped); a block
#: scalar holding a list and a block value (the list items, a block match); a
#: key whose value is on the next line (a line-scope match).
ROWS = {
    "plain": ("db_password: hunter2secret\nport: 5432\n", ["_keyed_matches"]),
    "suffix-and-added": (
        "password_old: abc123xyz\nclientSecret: q8Zr2kLm\n"
        "DB_PASS: s3cr3tvalue\npasscode: 991234\n",
        ["_lines_holding"],
    ),
    "mysql-open": ('cmd: mysql -u root "unclosed -pS3cret\n', ["_reading"]),
    "escaped": ('payload={\\"password\\": \\"hunter2secret\\"}\n', ["_decoding"]),
    "block-scalar": (
        "script: |\n  args:\n    - mysql\n    - -phunter2\n"
        "  token: |\n    abcdef0123456789\n",
        ["_block_items", "_block_matches"],
    ),
    "line-scope": (
        "notes: |\n  creds:\n    password:\n      hunter2secret\n",
        ["_line_matches"],
    ),
}
SECRETS = ("hunter2", "abc123xyz", "q8Zr2kLm", "s3cr3tvalue", "991234", "S3cret")

#: Run in a fresh interpreter over one row: builds the extractor (which must
#: compile none of the grammar), has the worker's request step return
#: ``work``, and counts every regex compile while ``work()`` runs, from any
#: frame, and each path of ``_REACHED`` the work reached; a compile under the
#: counter shows it counts.
_SCRIPT = """
import json, re, sys
from re import _compiler
from faultmaven.infrastructure.security import secret_patterns as sp
from faultmaven.modules.preprocessing import extraction_worker
from faultmaven.modules.preprocessing.extractors.config_extractor import (
    StructuredConfigExtractor,
)
StructuredConfigExtractor()
built, reached = len(sp._TWINS), {}
opened = lambda a, r: any(v[1] and v[1][0] is a[1] for v in sp._OPEN_SETS.values())
_REACHED = {
    "_keyed_matches": lambda a, r: True,
    "_lines_holding": lambda a, r: bool(r),
    "_reading": opened,
    "_decoding": lambda a, r: True,
    "_block_items": lambda a, r: bool(r[0]),
    "_block_matches": lambda a, r: bool(r),
    "_line_matches": lambda a, r: bool(r),
}
def watch(name, when, f):
    def watched(*args):
        result = f(*args)
        if when(args, result):
            reached[name] = reached.get(name, 0) + 1
        return result
    setattr(sp, name, watched)
for name, when in _REACHED.items():
    watch(name, when, getattr(sp, name))
name = StructuredConfigExtractor.__module__ + ":StructuredConfigExtractor"
work = extraction_worker._extract({"extractor": name, "parts": [sys.stdin.read()]}, None)
reached.clear()
compile_, counted = _compiler.compile, []
def counting(*args, **kwargs):
    counted.append(str(args[0])[:80])
    return compile_(*args, **kwargs)
_compiler.compile = counting
try:
    result = work()
finally:
    _compiler.compile = compile_
compiled = list(counted)
counted.clear()
_compiler.compile = counting
re.compile("a control the counter must see, #3475")
_compiler.compile = compile_
print(json.dumps([built, compiled, sorted(reached), result.file_extract, len(counted)]))
"""


def test_the_work_step_compiles_nothing_after_working():
    """Each row in a cold worker of its own, the six started at once."""
    runs = {
        row: subprocess.Popen(
            [sys.executable, "-c", _SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            cwd=_REPO,
        )
        for row in ROWS
    }
    for row, run in runs.items():
        stdout, _ = run.communicate(ROWS[row][0], timeout=120)
        assert run.returncode == 0, row
        built, compiled, reached, extract, control = json.loads(stdout.splitlines()[-1])

        assert control == 1, row
        assert built == 0, row  # the API builds every extractor: no cost
        assert set(ROWS[row][1]) <= set(reached), row  # the row reaches its path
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
