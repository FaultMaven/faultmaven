"""A Tier 1 worker pays for the finder's expressions before ``working`` (#3475).

An expression compiled on first use is CPU inside the 2 s work bound, so a loaded
server would answer the timeout preview for milliseconds of work. The finder and
the extractor compile theirs at import, which is the worker's start; the work
compiles only the expression that finds its own stand-ins, spelled for the file.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

_REPO = Path(__file__).resolve().parents[4]

#: Each row, read alone by a cold worker, reaches a reader of its own: a pair,
#: a command line, JSON in a value, a YAML block, a next line, a URL, SQL.
ROWS = {
    "plain": "db_password: hunter2secret\nport: 5432\n",
    "command": 'cmd: mysql -u root "unclosed -phunter2secret\n',
    "escaped": 'payload={\\"password\\": \\"hunter2secret\\"}\n',
    "block": "script: |\n  args:\n    - mysql\n    - -phunter2secret\n",
    "next-line": "notes: |\n  creds:\n    password:\n      hunter2secret\n",
    "url-and-sql": (
        "dsn: postgres://app:hunter2secret@db/app\n"
        "init: ALTER USER app IDENTIFIED BY 'hunter2secret'\n"
    ),
}

#: Run in a fresh interpreter over one row: the worker's request step returns
#: ``work``, and every regex compile while ``work()`` runs is recorded, from
#: any frame; a compile under the counter shows it counts.
_SCRIPT = """
import json, re, sys
from re import _compiler
from faultmaven.modules.preprocessing import extraction_worker
from faultmaven.modules.preprocessing.extractors.config_extractor import (
    StructuredConfigExtractor,
)
name = StructuredConfigExtractor.__module__ + ":StructuredConfigExtractor"
work = extraction_worker._extract({"extractor": name, "parts": [sys.stdin.read()]}, None)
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
print(json.dumps([compiled, result.file_extract, len(counted)]))
"""


def test_the_work_step_compiles_only_its_own_stand_in():
    """Each row in a cold worker of its own, all started at once."""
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
        stdout, _ = run.communicate(ROWS[row], timeout=120)
        assert run.returncode == 0, row
        compiled, extract, control = json.loads(stdout.splitlines()[-1])

        assert control == 1, row
        assert [c.split("_")[0] for c in compiled] == ["REDACTED"], (row, compiled)
        assert "hunter2" not in extract and "[REDACTED]" in extract, row
