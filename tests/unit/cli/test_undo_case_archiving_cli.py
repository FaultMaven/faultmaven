"""``fm-undo-case-archiving``: its refusals, what it prints, its exit codes (#3576)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from faultmaven.cli import undo_case_archiving as cli
from faultmaven.cli._tenant import EnterpriseRefused
from faultmaven.modules.case.contracts import ArchivingEnd, ArchivingStopped
from faultmaven.modules.case.domain.services.case_archiving import _OutcomeUnknown
from tests.unit.cli.test_archive_cases_cli import (  # noqa: F401 - a fixture
    _not_coherent,
    deployment,
)

pytestmark = pytest.mark.unit

CASE = ["--enterprise-id", "ent_1", "--case", "case_1"]


@pytest.fixture
def undo(deployment, monkeypatch):  # noqa: F811
    made = SimpleNamespace(look=AsyncMock(), undo=AsyncMock(), bind=AsyncMock())
    service = SimpleNamespace(archiving_undo=made)
    container = SimpleNamespace(
        initialize=deployment.initialize, get_case_service=lambda: service
    )
    monkeypatch.setattr("faultmaven.container.container", container)
    monkeypatch.setattr("faultmaven.cli._tenant.bind_and_load_enterprise", made.bind)
    monkeypatch.setattr(cli, "require_persistent_database_or_exit", lambda: None)
    monkeypatch.setattr(cli, "_actor", lambda: "tester@host")
    monkeypatch.setattr(cli._log_chain, "install_command_logging", lambda: None)
    return made


def _main(monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["fm-undo-case-archiving", *argv])
    with pytest.raises(SystemExit) as end:
        cli.main()
    return end.value.code


@pytest.mark.parametrize(
    "kind, code",
    [("undone", 0), ("cleared", 0), ("refused", 1), ("failed", 1), ("later", 1)],
)
def test_it_undoes_as_the_operator_and_says_how_it_ended(
    undo, monkeypatch, capsys, kind, code
):
    undo.undo.return_value = ArchivingEnd(kind, "" if kind == "later" else "why")
    assert _main(monkeypatch, *CASE, "--yes") == code
    undo.bind.assert_awaited_once_with("ent_1")
    undo.undo.assert_awaited_once_with("case_1", "ent_1", "tester@host")
    undo.look.assert_not_awaited()
    why = "it is in use" if kind == "later" else "why"
    assert capsys.readouterr().out == f"Case case_1: {kind}, {why}\n"


@pytest.mark.parametrize("kind, code", [("good", 0), ("cleared", 0), ("refused", 1)])
def test_a_dry_run_only_looks(undo, monkeypatch, capsys, kind, code):
    undo.look.return_value = ArchivingEnd(kind, "why")
    assert _main(monkeypatch, *CASE, "--dry-run") == code
    undo.look.assert_awaited_once_with("case_1", "ent_1")
    undo.undo.assert_not_awaited()
    said = f"Dry run, nothing written. Case case_1: {kind}, why\n"
    assert capsys.readouterr().out == said


@pytest.mark.parametrize("wrong", ["standalone", "skip", "role", "enterprise"])
def test_it_refuses_and_reads_no_case(
    undo, deployment, monkeypatch, capsys, wrong  # noqa: F811
):
    if wrong == "standalone":
        deployment.settings.case.archiving_start_date = None
        deployment.settings.deployment_mode = "standalone"
    elif wrong == "skip":
        deployment.settings.server.skip_service_checks = True
    elif wrong == "role":
        deployment.role.side_effect = _not_coherent
    else:
        undo.bind.side_effect = EnterpriseRefused("No usable enterprise 'ent_1'")
    assert _main(monkeypatch, *CASE, "--yes") == 1
    why = {"role": "row security", "enterprise": "No usable enterprise"}
    assert why.get(wrong, "DEPLOYMENT_MODE=cloud") in capsys.readouterr().err
    undo.undo.assert_not_awaited()


@pytest.mark.parametrize("error", [ArchivingStopped, _OutcomeUnknown])
def test_a_store_that_failed(undo, monkeypatch, capsys, error):
    undo.undo.side_effect = error("the database")
    assert _main(monkeypatch, *CASE, "--yes") == 1
    said = capsys.readouterr().err
    assert "the database failed" in said and "--dry-run whether it was undone" in said


@pytest.mark.parametrize(
    "argv, code",
    [
        (CASE, 1),  # neither --dry-run nor --yes
        ([*CASE, "--dry-run", "--yes"], 2),
        (["--case", "case_1", "--yes"], 2),
        (["--enterprise-id", "ent_1", "--yes"], 2),
    ],
)
def test_usage(undo, deployment, monkeypatch, argv, code):  # noqa: F811
    assert _main(monkeypatch, *argv) == code
    deployment.initialize.assert_not_awaited()


def test_the_help_says_what_is_not_brought_back(undo, monkeypatch, capsys):
    assert _main(monkeypatch, "--help") == 0
    said = " ".join(capsys.readouterr().out.split())
    for lost in ("a driver's release", "an unshare", "a reassignment", "conversion"):
        assert lost in said
