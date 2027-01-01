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
from faultmaven.modules.case.contracts import (
    ArchivingEnd,
    ArchivingStopped,
    MarkedCase,
)
from tests.unit.cli.test_finish_deletes_cli import _settings

pytestmark = pytest.mark.unit

TODAY = datetime.now(timezone.utc)
YESTERDAY = TODAY - timedelta(days=1)


class _Archiver:
    """The cases that are due with the end each has, those with no end time, and the
    marked ones with the end of their check, last checked ``since``."""

    def __init__(self):
        self.due, self.no_end, self.archived = {}, [], []
        self.marked, self.since, self.checked = {}, YESTERDAY, []
        self.undone = {}
        self.trims, self.cleared, self.trimmed = {}, ArchivingEnd("cleared"), []
        self.clear_again = {}  # when each trimmed case was cleared last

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

    async def marked_cases(self, enterprise_id):
        written = TODAY - timedelta(days=61)
        return [
            MarkedCase(
                True, self.since, id, enterprise_id, id in self.trims and written
            )
            for id in self.marked | self.trims
        ] + [
            MarkedCase(True, TODAY, id, enterprise_id, written, written, at)
            for id, at in self.clear_again.items()
        ]

    async def trim(self, case_id, enterprise_id, *, remove):
        self.trimmed.append((case_id, remove))
        end = self.trims[case_id]
        only_compared = end.kind == "trimmed" and not remove
        return ArchivingEnd("trimmable") if only_compared else end

    async def clear(self, case_id, enterprise_id):
        return self.cleared

    async def check(self, case_id, enterprise_id, *, renew, accept_missing, wrong=""):
        self.checked.append((case_id, renew, accept_missing))
        if case_id in self.trims or case_id in self.clear_again:
            return ArchivingEnd("renewed" if wrong else "good", wrong)
        end = self.marked[case_id]
        if end.kind in ("renewed", "refused") and not renew:
            return ArchivingEnd("bad", "why")
        return end

    async def undone_cases(self, enterprise_id, since):
        return list(self.undone)

    async def clear_undone(self, case_id, enterprise_id):
        return self.undone[case_id]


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
    failed = ArchivingEnd("failed", "a storage error")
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


def test_the_report_has_the_checks(deployment, monkeypatch, capsys):
    deployment.archiver.marked = {
        "case_1": ArchivingEnd("good"),
        "case_2": ArchivingEnd("renewed", "case.txt missing"),
        "case_3": ArchivingEnd("refused", "uploads that are not in storage: file_1"),
        "case_4": ArchivingEnd("damaged", "case.txt differs"),
        "case_5": ArchivingEnd("later"),
    }
    deployment.archiver.since = TODAY - timedelta(days=3)
    deployment.settings.case.archiving_start_date = None  # it checks all the same
    assert _main(monkeypatch) == 1
    assert capsys.readouterr().out.splitlines()[2:] == [
        "Archives checked: Good: 1  Not good: 2  New: 1  Damaged: 1  Later: 1  "
        "Refused: 1  Failed: 0  Left by the time: 0",
        "The archive not checked for longest: 3 days",
        "Case case_2: its archive was not good and a new one was written, "
        "case.txt missing",
        "Case case_3: its archive is not good, why; "
        "refused, uploads that are not in storage: file_1",
        "Case case_4: its archive, the only copy, is not good, case.txt differs",
    ]


def test_the_report_has_the_trims(deployment, monkeypatch, capsys):
    """Without ``--trim`` nothing is removed: the cases are named."""
    deployment.archiver.trims = {
        "case_1": ArchivingEnd("trimmed"),
        "case_2": ArchivingEnd("trimmed"),
        "case_3": ArchivingEnd("later"),
    }
    assert _main(monkeypatch) == 0
    assert deployment.archiver.trimmed == [(f"case_{n}", False) for n in (1, 2, 3)]
    assert capsys.readouterr().out.splitlines()[1:] == [
        "Trimmed: 0  Would be trimmed: 2  Not good: 0  Later: 1  Refused: 0  "
        "Failed: 0  Left by a limit: 0",
        "Case case_1: would be trimmed",
        "Case case_2: would be trimmed",
        "Archives checked: Good: 3  Not good: 0  New: 0  Damaged: 0  Later: 0  "
        "Refused: 0  Failed: 0  Left by the time: 0",
    ]

    deployment.archiver.trims["case_4"] = ArchivingEnd("bad", "case.txt differs")
    deployment.archiver.cleared = ArchivingEnd("failed", "traces was not cleared")
    assert _main(monkeypatch, "--trim", "--limit", "1") == 1
    assert deployment.archiver.trimmed[3:] == [("case_1", True)]
    assert capsys.readouterr().out.splitlines()[1:3] == [
        "Trimmed: 1  Would be trimmed: 0  Not good: 0  Later: 0  Refused: 0  "
        "Failed: 0  Left by a limit: 3",
        "Other stores of trimmed cases: Cleared: 0  Later: 0  Failed: 1  Left: 0",
    ]


@pytest.mark.parametrize("days, code", [(6, 0), (8, 1)])
def test_the_report_has_the_clearing_that_waits(
    deployment, monkeypatch, capsys, days, code
):
    written = TODAY - timedelta(days=days)
    monkeypatch.setattr(task, "CLEARED_FOR", timedelta(days=90))
    deployment.archiver.clear_again = {"case_1": written, "case_2": YESTERDAY}
    deployment.archiver.cleared = ArchivingEnd("later")
    assert _main(monkeypatch, "--trim") == code
    out, err = capsys.readouterr()
    assert out.splitlines()[1::2] == [
        "Other stores of trimmed cases: Cleared: 0  Later: 2  Failed: 0  Left: 0",
        f"The trimmed case not cleared for longest: {days} days",
    ]
    assert err == ""


def test_a_store_that_only_the_clearing_needs_is_named(deployment, monkeypatch, capsys):
    deployment.archiver.clear_again = {"case_1": YESTERDAY, "case_2": YESTERDAY}
    monkeypatch.setattr(task, "CLEARED_FOR", timedelta(days=90))
    down = ArchivingEnd("failed", "traces was not cleared", "traces")
    deployment.archiver.cleared = down
    assert _main(monkeypatch, "--trim") == 1
    out, err = capsys.readouterr()
    assert "Cleared: 0  Later: 0  Failed: 1  Left: 1" in out
    assert "The clearing ended early: traces failed." in err
    assert "The run ended early" not in err


@pytest.mark.parametrize("start", [None, TODAY.date() + timedelta(days=1)])
def test_trim_removes_nothing_before_the_start(deployment, monkeypatch, start):
    deployment.archiver.trims = {"case_1": ArchivingEnd("trimmed")}
    deployment.settings.case.archiving_start_date = start
    assert _main(monkeypatch, "--trim") == 0
    assert deployment.archiver.trimmed == []


@pytest.mark.parametrize(
    "kind, days, code",
    [
        ("good", 9, 0),
        ("later", 6, 0),
        ("later", 8, 1),
        ("renewed", 1, 1),
        ("damaged", 1, 1),
        ("refused", 1, 1),
        ("failed", 1, 1),
    ],
)
def test_exit_codes_of_the_checks(deployment, monkeypatch, kind, days, code):
    reason = "" if kind in ("good", "later") else "why"
    deployment.archiver.marked = {"c": ArchivingEnd(kind, reason)}
    deployment.archiver.since = TODAY - timedelta(days=days)
    assert _main(monkeypatch) == code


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


def test_what_an_undo_left_is_in_the_report(deployment, monkeypatch, capsys):
    deployment.archiver.undone = {"case_1": ArchivingEnd("cleared")}
    assert _main(monkeypatch, "--case", "case_1") == 0
    said = "Undone: Cleared: 1  Later: 0  Failed: 0  Left by the time: 0"
    assert capsys.readouterr().out.splitlines()[1:] == [said]
    deployment.archiver.undone["case_2"] = ArchivingEnd("failed", "a storage error")
    assert _main(monkeypatch) == 1
    assert "Case case_2: failed, a storage error" in capsys.readouterr().out


@pytest.mark.parametrize("start", [True, False])
@pytest.mark.parametrize("at", ["the clean-up", "the counting", "the checks", None])
def test_counts_of_a_run_that_ended_early_do_not_read_as_all(
    deployment, monkeypatch, capsys, at, start
):
    def down(*_, **__):
        raise ArchivingStopped("the file storage")

    if not start:
        deployment.settings.case.archiving_start_date = None
    archiver = deployment.archiver
    archiver.undone = {"case_1": ArchivingEnd("cleared")}
    archiver.marked = {"case_2": ArchivingEnd("good")}
    step = {"the clean-up": "clear_undone", "the counting": "without_an_end"}
    if at:
        monkeypatch.setattr(
            archiver, step.get(at, "check"), AsyncMock(side_effect=down)
        )
    assert _main(monkeypatch) == (1 if at else 0)
    said = capsys.readouterr()
    early = "Ended early: each count is of what the run had seen until then."
    assert (said.out.splitlines()[0] == early) == bool(at)
    assert ("the file storage failed" in said.err) == bool(at)


def test_a_named_case(deployment, monkeypatch, capsys):
    ends = {"case_1": ArchivingEnd("archived"), "case_2": ArchivingEnd("archived")}
    deployment.archiver.due = ends
    assert _main(monkeypatch, "--case", "case_2", "--accept-missing-uploads") == 0
    assert deployment.archiver.archived == [("case_2", date(2026, 1, 1), True)]
    assert "not found" not in capsys.readouterr().out

    assert _main(monkeypatch, "--case", "case_3") == 0
    nothing = "Case case_3: neither due nor archived, or not found\n"
    assert nothing in capsys.readouterr().out

    deployment.archiver.marked = {"case_3": ArchivingEnd("good"), "case_4": None}
    assert _main(monkeypatch, "--case", "case_3", "--accept-missing-uploads") == 0
    assert deployment.archiver.checked == [("case_3", False, True)]
    assert "not found" not in capsys.readouterr().out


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
