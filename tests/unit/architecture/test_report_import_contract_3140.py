"""Pin 1 for the report (#2615, #3140 S4b-2; #3216 S6b): the import contract
over the report.

Contract 17 in ``.importlinter`` forbids the report's domain, directly or
through other modules, the modules that derive a case's outcome. Since #3216
S6b the report and the causal map it renders read the assurance grade off the
record, so the contract ignores no import: ``lint-imports`` holds every route
from the report to ``cause_assurance`` in sight. A declared source that comes
back, as an ignored import, fails here.
"""

from __future__ import annotations

import configparser
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.architecture]

_ROOT = Path(__file__).resolve().parents[3]
_FORBIDDEN = {
    "faultmaven.core.investigation.cause_assurance",
    "faultmaven.core.investigation.causal_graph.disconfirmation",
    "faultmaven.core.investigation.terminal_transitions",
}


def test_the_report_contract_forbids_every_derivation_and_ignores_nothing():
    parser = configparser.ConfigParser()
    parser.read(_ROOT / ".importlinter")
    (contract,) = [
        parser[s]
        for s in parser.sections()
        if parser[s].get("source_modules", "").split()
        == ["faultmaven.modules.report.domain"]
    ]
    assert contract["type"] == "forbidden"
    assert contract["allow_indirect_imports"] == "false"
    assert set(contract["forbidden_modules"].split()) == _FORBIDDEN
    assert "ignore_imports" not in contract
