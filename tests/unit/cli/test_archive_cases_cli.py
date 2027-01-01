"""``fm-archive-cases``: its refusals, its report and its exit codes (#3576)."""

from __future__ import annotations

import asyncio
import os
import signal
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from faultmaven.cli import archive_cases as cli
from faultmaven.config.deployment_coherence import DeploymentCoherenceError
from faultmaven.infrastructure.tasks import archive_cases as task
from faultmaven.modules.case.contracts import ArchivingEnd, ArchivingStopped
from tests.unit.cli.test_finish_deletes_cli import _settings

pytestmark = pytest.mark.unit

TODAY = datetime.now(timezone.utc)
YESTERDAY = TODAY - timedelta(days=1)


class _Archiver:
    """The cases that are due with the end each has, and those with no end time."""

    def __init__(self):
        self.due, self.no_end, self.archived = {}, [], []

    async def without_an_end(self, enterprise_id):
        return self.no_end

    async def due_cases(self, enterprise_id, *, now, start):
        for case_id in self.due:
            yield case_id, YESTERDAY

    async def archive(self, case_id, enterprise_id, start, *, accept_missing):
        self.archived.append((case_id, start, accept_missing))
        end = self.due[case_id]
        if isinstance(end, Exception):
            raise end
        return await end() if callable(end) else end


@pytest.fixture
def deployment(monkeypatch):
    """What the command composes, with one enterprise."""
    made = SimpleNamespace(
        settings=_settings(list_access_key_id=None, list_secret_access_key=None),
        archiver=_Archiver(),
        initialize=AsyncMock(),
        role=AsyncMock(),
        enterprises=AsyncMock(return_value=["ent_1"]),
    )
    made.settings.case.archiving_start_date = date(2026, 1, 1)
    container = SimpleNamespace(
        initialize=made.initialize,
        get_case_service=lambda: SimpleNamespace(archiver=made.archiver),
    )
    monkeypatch.setattr("faultmaven.container.container", container)
    monkeypatch.setattr(
        "faultmaven.config.settings.get_settings", lambda: made.settings
    )
    guard = "faultmaven.infrastructure.persistence.rls_role_guard"
    monkeypatch.setattr(f"{guard}.assert_app_db_role_enforces_rls", made.role)
    monkeypatch.setattr(task, "_open_enterprises", made.enterprises)
    monkeypatch.setattr(cli, "require_persistent_database_or_exit", lambda: None)
    monkeypatch.setattr(cli._log_chain, "install_command_logging", lambda: None)
    monkeypatch.setattr(cli, "run_with_container", asyncio.run)
    return made


def _main(monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["fm-archive-cases", *argv])
    with pytest.raises(SystemExit) as end:
        cli.main()
    return end.value.code


async def _not_coherent(*_, **__):
    raise DeploymentCoherenceError("the role does not enforce row security")


@pytest.mark.parametrize(
    "wrong, why",
    [
        ("standalone", "DEPLOYMENT_MODE=cloud"),
        ("skip", "SKIP_SERVICE_CHECKS"),
        ("storage", "STORAGE_BACKEND=s3"),
        ("role", "row security"),
    ],
)
def test_it_refuses_and_reads_nothing(deployment, monkeypatch, capsys, wrong, why):
    settings = deployment.settings
    if wrong == "standalone":
        settings.case.archiving_start_date = None  # refused before with one
        settings.deployment_mode = "standalone"
    elif wrong == "skip":
        settings.server.skip_service_checks = True
    elif wrong == "storage":
        settings.providers.storage_backend = "filesystem"
    else:
        deployment.role.side_effect = _not_coherent
    assert _main(monkeypatch) == 1
    assert why in capsys.readouterr().err
    deployment.enterprises.assert_not_awaited()


def test_it_needs_no_key_that_lists_the_deletion_records(deployment, monkeypatch):
    """Its settings have none, and a case that is due is archived."""
    deployment.archiver.due = {"case_1": ArchivingEnd("archived")}
    assert _main(monkeypatch) == 0
    assert deployment.archiver.archived == [("case_1", date(2026, 1, 1), False)]
    deployment.role.assert_awaited_once_with(is_multi_tenant=True)


def test_the_report_has_the_counts_and_each_case_that_needs_someone(
    deployment, monkeypatch, capsys
):
    failed = ArchivingEnd("failed", "a storage error", storage_failed=True)
    deployment.archiver.due = {
        "case_1": ArchivingEnd("archived"),
        "case_2": ArchivingEnd("later"),
        "case_3": ArchivingEnd("refused", "uploads that are not in storage: file_1"),
        "case_4": failed,
    }
    deployment.archiver.no_end = ["case_5"]
    assert _main(monkeypatch) == 1
    assert capsys.readouterr().out.splitlines() == [
        "Enterprises: 1  Due: 4  Archived: 1  Later: 1  Refused: 1  Failed: 1  "
        "Left by a limit: 0",
        "The oldest that waits: due 1 days ago",
        "Case case_5: finished, but without an end time",
        "Case case_3: refused, uploads that are not in storage: file_1",
        "Case case_4: failed, a storage error",
    ]


@pytest.mark.parametrize(
    "due, no_end, start, enterprises, code",
    [
        ({}, [], True, 1, 0),
        ({"c": ArchivingEnd("later")}, [], True, 1, 0),
        ({"c": ArchivingEnd("refused", "why")}, [], True, 1, 1),
        ({"c": ArchivingEnd("failed", "why")}, [], True, 1, 1),
        ({"c": ArchivingStopped("Redis")}, [], True, 1, 1),
        ({}, ["c"], True, 1, 1),
        ({}, [], True, 0, 1),
        # It only counts.
        ({"c": None}, [], False, 1, 0),
        ({}, [], False, 0, 0),
        ({}, ["c"], False, 1, 1),
    ],
)
def test_exit_codes(
    deployment, monkeypatch, capsys, due, no_end, start, enterprises, code
):
    deployment.archiver.due, deployment.archiver.no_end = due, no_end
    deployment.enterprises.return_value = ["ent_1"][:enterprises]
    if not start:
        deployment.settings.case.archiving_start_date = None
    assert _main(monkeypatch) == code
    said = capsys.readouterr()
    assert ("Nothing is archived: no start date is set." in said.out) == (not start)
    stopped = any(isinstance(end, ArchivingStopped) for end in due.values())
    assert ("Redis failed" in said.err) == stopped
    assert ("Case c: the run ended at this case" in said.out) == stopped
    if not start:
        assert deployment.archiver.archived == []


def test_a_named_case(deployment, monkeypatch, capsys):
    ends = {"case_1": ArchivingEnd("archived"), "case_2": ArchivingEnd("archived")}
    deployment.archiver.due = ends
    assert _main(monkeypatch, "--case", "case_2", "--accept-missing-uploads") == 0
    assert deployment.archiver.archived == [("case_2", date(2026, 1, 1), True)]
    assert "not found" not in capsys.readouterr().out

    assert _main(monkeypatch, "--case", "case_3") == 0
    assert "Case case_3: not due, or not found\n" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv", [["--accept-missing-uploads"], ["--limit", "0"], ["--minutes", "-1"]]
)
def test_usage_errors(deployment, monkeypatch, argv):
    assert _main(monkeypatch, *argv) == 2
    deployment.initialize.assert_not_awaited()


def test_sigterm_ends_the_run_and_what_it_holds_is_let_go(
    deployment, monkeypatch, capsys
):
    let_go = []

    async def archiving():
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.Event().wait()
        finally:
            let_go.append(True)

    deployment.archiver.due = {"case_1": archiving, "case_2": ArchivingEnd("archived")}
    assert _main(monkeypatch) == 1
    assert let_go == [True] and len(deployment.archiver.archived) == 1
    assert "ended by a signal" in capsys.readouterr().err
