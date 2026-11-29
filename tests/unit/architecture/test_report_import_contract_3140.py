"""Pin 1 for the report (#2615, #3140 S4b-2): the import contract over the
report and the names its two ignored imports carry.

Contract 17 in ``.importlinter`` forbids the report, directly or through
other modules, the modules that derive a case's outcome, but for two
declared sources of the assurance grade, which the record does not hold
(ruling D4): the report's own import of ``cause_assurance`` (the
``_assurance_note``) and ``causal_map``'s (the causal map the report
renders). ``lint-imports`` holds the contract KEPT; an ignored import hides
every name it carries from it, so this test pins those names. A new name
through either import, an ``import`` statement of either module (which
carries every name), or a change to the contract's pairs fails here.
"""

from __future__ import annotations

import ast
import configparser
from pathlib import Path

import pytest

from tests.source_tree import parse_file

pytestmark = [pytest.mark.unit, pytest.mark.architecture]

_ROOT = Path(__file__).resolve().parents[3]
_REPORT = "faultmaven.modules.report.domain.services.report_generation_service"
_CA = "faultmaven.core.investigation.cause_assurance"
_MAP = "faultmaven.core.investigation.causal_map"

#: (importer, imported) -> the names the import may take.
PAIRS = {
    (_REPORT, _CA): {"grade_cause_assurance"},
    (_MAP, _CA): {
        "deepened_past_root_ids",
        "grade_cause_assurance",
        "stands_as_validated_root",
    },
    # Not ignored, but the route to causal_map's: what the report renders.
    (_REPORT, _MAP): {"CAUSAL_MAP_LEGEND", "render_causal_map"},
}


def _path(module: str) -> Path:
    return _ROOT / (module.replace(".", "/") + ".py")


def _taken(tree: ast.AST, imported: str) -> tuple[set[str], list[str]]:
    """The names ``tree`` takes from ``imported``, and every import that
    takes the module itself (``import m``, ``from parent import m``)."""
    parent, _, leaf = imported.rpartition(".")
    names: set[str] = set()
    whole: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == imported:
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module == parent:
            whole += [f"line {node.lineno}" for a in node.names if a.name == leaf]
        elif isinstance(node, ast.Import):
            whole += [
                f"line {node.lineno}"
                for alias in node.names
                if alias.name == imported or imported.startswith(alias.name + ".")
            ]
    return names, whole


@pytest.mark.parametrize("pair", sorted(PAIRS), ids=lambda pair: pair[0])
def test_each_declared_import_takes_only_its_names(pair):
    importer, imported = pair
    names, whole = _taken(parse_file(_path(importer)), imported)
    assert not whole, f"{importer} imports {imported} whole: {whole}"
    assert names == PAIRS[pair]


def test_the_contract_ignores_exactly_the_two_declared_imports():
    parser = configparser.ConfigParser()
    parser.read(_ROOT / ".importlinter")
    (contract,) = [
        parser[s]
        for s in parser.sections()
        if parser[s].get("source_modules", "").split() == [_REPORT]
    ]
    assert contract["type"] == "forbidden"
    assert contract["allow_indirect_imports"] == "false"
    assert set(contract["forbidden_modules"].split()) == {
        _CA,
        "faultmaven.core.investigation.causal_graph.disconfirmation",
        "faultmaven.core.investigation.terminal_transitions",
    }
    ignored = {
        tuple(line.split(" -> "))
        for line in contract["ignore_imports"].strip().splitlines()
    }
    assert ignored == {(_REPORT, _CA), (_MAP, _CA)}


@pytest.mark.parametrize(
    "source, names, whole",
    [
        (f"from {_CA} import grade_cause_assurance, cause_pool_empty_reason", 2, 0),
        (f"import {_CA}", 0, 1),
        ("import faultmaven.core.investigation", 0, 1),
        ("from faultmaven.core.investigation import cause_assurance", 0, 1),
    ],
    ids=["a-second-name", "import-module", "import-parent", "from-parent"],
)
def test_a_wider_import_is_seen(source, names, whole):
    found, imports = _taken(ast.parse(source), _CA)
    assert (len(found), len(imports)) == (names, whole)
