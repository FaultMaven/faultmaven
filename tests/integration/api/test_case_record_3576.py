"""``GET /cases/{case_id}/record``: the record of an archived case (#3576).

The real routes, handlers, ``CaseService``, case repository and archive writer,
on SQLite and on PostgreSQL (CI's postgres job), over the database and storage of
``test_archive_objects_3576``. Nothing marks a case yet, so a test does.
"""

import io
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import event, insert, text, update

from faultmaven.api.exception_handlers import (
    get_exception_handlers,
    http_exception_handler,
)
from faultmaven.api.v1.auth_dependencies import require_authentication
from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.config.tenant_context import set_current_enterprise_id
from faultmaven.exceptions import DatabaseTimeout, DatabaseUnavailable
from faultmaven.infrastructure.logging.config import build_log_formatter
from faultmaven.infrastructure.persistence import database
from faultmaven.modules.case.api.routes.dependencies import (
    _di_get_case_service_dependency,
)
from faultmaven.modules.case.api.routes.router import router as case_router
from faultmaven.modules.case.contracts import CaseState
from faultmaven.modules.case.domain.services import case_service
from faultmaven.modules.case.domain.services.case_service import CaseService
from faultmaven.modules.case.infrastructure.archiving import archive as archiving
from faultmaven.modules.case.infrastructure.archiving.archive import (
    CONTENT,
    MANIFEST,
    TEXT,
    write_archive,
)
from faultmaven.modules.case.infrastructure.sessionless_case_repository import (
    SessionlessCaseRepository,
)
from tests.deletion_records import RecordsInMemory
from tests.integration.modules.case.case_roundtrip_guard import roundtrip_fixtures
from tests.integration.test_archive_objects_3576 import (  # noqa: F401 - kept: fixture
    _TABLES,
    kept,
)
from tests.unit.modules.case.test_case_driver_1898 import _Accounts, _Shares, _Teams

pytestmark = [pytest.mark.integration, pytest.mark.security]

MARKED_AT = datetime(2026, 12, 1, 3, 4, 5, tzinfo=timezone.utc)
OTHERS = ("teammate", "leaver", "outsider", "stranger")
NOT_FOUND = (404, "CASE_NOT_FOUND")
NO_RECORD = (404, "CASE_RECORD_NOT_FOUND")
UNAVAILABLE = (503, "CASE_RECORD_UNAVAILABLE")


class _Record:
    """One finished case in the database, and what was asked for to answer."""

    def __init__(self, kept, case, service, app, teams, shares):  # noqa: F811
        self.kept, self.service, self.app = kept, service, app
        self.case_id, self.enterprise = case.case_id, case.enterprise_id
        self.creator, self.driver = case.user_id, case.driver_id
        self.teams, self.shares = teams.members, shares.shares
        self.caller = self.creator
        self.asked: list[str] = []

        @event.listens_for(kept.engine.sync_engine, "before_cursor_execute")
        def _sql(conn, cursor, statement, *_):
            if statement.startswith("SELECT") and "FROM case_archives" in statement:
                self.asked.append("row")

        for name in ("get_file_info", "retrieve_file"):
            self._watch(name)

    def _watch(self, name):
        call = getattr(self.kept.backend, name)

        async def watched(key):
            self.asked.append(key.rpartition("/")[2])
            return await call(key)

        setattr(self.kept.backend, name, watched)

    async def ask(self, path="/record", *, method="GET", as_user=None):
        self.caller = as_user or self.creator
        self.asked.clear()
        transport = httpx.ASGITransport(app=self.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.request(method, f"/api/v1/cases/{self.case_id}{path}")

    async def mark(self, **columns):
        columns = columns or {"archived_at": MARKED_AT}
        sets = ", ".join(f"{name} = :{name}" for name in columns)
        await self.kept.world.run(
            f"UPDATE cases SET {sets} WHERE case_id = :id",  # noqa: S608
            columns | {"id": self.case_id},
        )

    async def archive(self, **columns):
        """Write an archive, and its row; its text."""
        ids = (self.case_id, self.enterprise)
        written = await write_archive(self.kept.engine, self.kept.storage, *ids)
        await self.row(written, **columns)
        return written, self.path(written, TEXT).read_text()

    async def row(self, archive, **columns):
        row = insert(_TABLES["case_archives"]).values(**vars(archive) | columns)
        await self.kept.world.run(row)

    async def drop(self, archive):
        """Its row and its objects, as an undo removes them."""
        await self.kept.world.run(
            text("DELETE FROM case_archives WHERE archive_id = :a").bindparams(
                a=archive.archive_id
            )
        )
        for name in (CONTENT, TEXT, MANIFEST):
            self.path(archive, name).unlink()

    def path(self, archive, name):
        prefix = f"{self.enterprise}/{self.case_id}/archive/{archive.archive_id}"
        return self.kept.path(f"{prefix}/{name}")


@pytest.fixture
async def record(kept, monkeypatch):  # noqa: F811
    monkeypatch.setattr(database, "_session_factory", None)
    enterprise = kept.ids["enterprise_id"]
    set_current_enterprise_id(enterprise)
    creator, driver = kept.ids["user_id"], f"user_{uuid4().hex[:8]}"
    row = kept.world.row("users", {"enterprise_id": enterprise}, user_id=driver)
    await kept.world.run(insert(_TABLES["users"]).values(row))
    organization = kept.ids["organization_id"]
    case = roundtrip_fixtures(enterprise, organization, creator, driver)[0]
    ended = case.created_at + timedelta(hours=1)
    ended = {"state": CaseState.RESOLVED, "resolved_at": ended, "closed_at": ended}
    repository = SessionlessCaseRepository()
    case = await repository.save(case.model_copy(update=ended))

    teams = _Teams({"t1": {creator, driver, "teammate", "leaver"}, "t2": {"other"}})
    shares = _Shares({case.case_id: {"t1", "t2"}}, [])
    service = CaseService(
        repository,
        team_service=teams,
        share_repository=shares,
        account_reader=_Accounts(),
        store_erasers=[kept.storage],
        deletion_records=RecordsInMemory(),
        archive_storage=kept.storage,
    )
    app = FastAPI()
    for exc_type, handler in get_exception_handlers().items():
        app.add_exception_handler(exc_type, handler)
    app.add_exception_handler(HTTPException, http_exception_handler)
    app.include_router(case_router, prefix="/api/v1")
    record = _Record(kept, case, service, app, teams, shares)
    app.dependency_overrides[_di_get_case_service_dependency] = lambda: service
    app.dependency_overrides[require_authentication] = lambda: SimpleNamespace(
        user_id=record.caller, enterprise_id=enterprise, roles=["member"]
    )
    yield record
    set_current_enterprise_id(STANDALONE_ENTERPRISE_ID)


@pytest.fixture
def errors(caplog):
    """The error lines of a read, as the server's log writes them."""
    formatter = build_log_formatter("json", False, io.StringIO())

    def lines():
        found = [r for r in caplog.records if r.levelno >= logging.ERROR]
        caplog.clear()
        return [json.loads(formatter.format(r)) for r in found]

    return lines


def _refusal(answer):
    return answer.status_code, answer.headers.get("x-error-code")


def _is_error(answer, expected):
    """The labelled refusal, with nothing in it that reads as a record."""
    assert _refusal(answer) == expected, answer.text
    assert "text" not in answer.json() and "archived_at" not in answer.json()
    waits = answer.headers.get("Retry-After")
    assert waits == ("60" if expected[0] == 503 else None)


# ------------------------------------------------------------ who may read it


async def test_who_may_read_the_case_reads_its_record_and_nobody_else(record):
    """Each caller beside ``GET /cases/{id}``, before and after the case's
    audience changes."""
    _, page = await record.archive()
    await record.mark()

    async def reads(user) -> bool:
        case, answer = await record.ask("", as_user=user), None
        answer = await record.ask(as_user=user)
        assert _refusal(answer) == _refusal(case), user
        if answer.status_code == 200:
            assert answer.json() == {
                "archived_at": "2026-12-01T03:04:05Z",
                "text": page,
            }
            assert answer.headers["Cache-Control"] == "no-store"
            # The manifest, then the text: each its size and then its bytes.
            assert record.asked == ["row", *[MANIFEST] * 2, *[TEXT] * 2]
            return True
        assert _refusal(answer) == NOT_FOUND
        assert answer.json() == case.json()
        assert record.asked == [], "nothing of the archive is looked at"
        return False

    people = (record.creator, record.driver, *OTHERS, "other")
    may = {user for user in people if await reads(user)}
    assert may == {record.creator, record.driver, "teammate", "leaver", "other"}

    record.teams["t1"].discard("leaver")
    assert (await record.ask("/team-shares/t2", method="DELETE")).status_code == 204
    may = {user for user in people if await reads(user)}
    assert may == {record.creator, record.driver, "teammate"}

    # A caller bound to another enterprise, in a team of the same name.
    set_current_enterprise_id("ent_another")
    assert not await reads("stranger")


async def test_the_text_is_the_archives_and_not_the_live_cases(record):
    _, page = await record.archive()
    assert "    Checkout" in page
    await record.mark(archived_at=MARKED_AT, title="changed since")
    answer = await record.ask()
    assert answer.json()["text"] == page and "changed since" not in page


# ------------------------------------------------------------ there is none


async def test_a_case_that_is_not_archived_has_no_record(record, errors):
    _is_error(await record.ask(), NO_RECORD)
    assert record.asked == []
    # An archive with no mark is not a record.
    await record.archive()
    _is_error(await record.ask(), NO_RECORD)
    assert record.asked == [] and errors() == []


@pytest.mark.parametrize("failure", [DatabaseTimeout, DatabaseUnavailable])
@pytest.mark.parametrize("look", [1, 2])
async def test_a_failure_of_the_database_is_the_databases_503(
    record, errors, monkeypatch, failure, look
):
    """At the first look at the row, and at the second, after a read error."""
    written, _ = await record.archive()
    await record.mark()
    record.path(written, TEXT).write_text("x")
    session, looks = case_service.get_db_session, []

    @asynccontextmanager
    async def failing():
        looks.append(1)
        if len(looks) == look:
            raise failure()
        async with session() as held:
            yield held

    monkeypatch.setattr(case_service, "get_db_session", failing)
    answer = await record.ask()
    assert _refusal(answer) == (503, "DATABASE_UNAVAILABLE")
    assert len(looks) == look
    assert not any(written.archive_id in str(line) for line in errors())


# ------------------------------------------------------------ it cannot be read


def _damaged(name, change):
    async def damage(record, written):
        path = record.path(written, name)
        path.write_bytes(change(path.read_bytes()))

    return damage


async def _of_another_enterprise(record, written):
    ids = {}
    row = record.kept.world.row("enterprises", ids)
    await record.kept.world.run(insert(_TABLES["enterprises"]).values(row))
    archives = _TABLES["case_archives"]
    await record.kept.world.run(update(archives).values(ids))
    # Under its own prefix the other enterprise has the same archive.
    ours = record.path(written, TEXT).parent
    theirs = record.kept.path(f"{ids['enterprise_id']}/{record.case_id}/archive")
    theirs.mkdir(parents=True)
    ours.rename(theirs / written.archive_id)


async def _both_changed(record, written):
    """The manifest names the changed text: only the row's hash tells."""
    text_at, manifest_at = record.path(written, TEXT), record.path(written, MANIFEST)
    data = text_at.read_bytes().replace(b"Checkout", b"checkout")
    manifest = json.loads(manifest_at.read_bytes())
    manifest["objects"][TEXT]["sha256"] = archiving._measured(data)["sha256"]
    text_at.write_bytes(data)
    manifest_at.write_text(json.dumps(manifest))


async def _storage_fails(record, _):
    async def fail(key):
        raise OSError(f"cannot read {key}")

    record.kept.backend.get_file_info = fail


async def _no_storage(record, _):
    record.service.archive_storage = None


async def _no_archive(record, written):
    await record.drop(written)


_DAMAGE = {
    "no archive": _no_archive,
    "text changed": _damaged(TEXT, lambda data: data[:-1] + b"!"),
    "text longer": _damaged(TEXT, lambda data: data + b" "),
    "text emptied": _damaged(TEXT, lambda data: b""),
    "manifest changed": _damaged(MANIFEST, lambda data: data[:-1] + b" "),
    "both changed": _both_changed,
    "a row of another enterprise": _of_another_enterprise,
    "storage fails": _storage_fails,
    "no storage": _no_storage,
}


@pytest.mark.parametrize("damage", _DAMAGE.values(), ids=_DAMAGE)
async def test_a_record_that_cannot_be_read_is_an_error_and_logged_once(
    record, errors, damage
):
    written, page = await record.archive()
    await record.mark()
    assert (await record.ask()).status_code == 200
    await damage(record, written)

    answer = await record.ask()

    _is_error(answer, UNAVAILABLE)
    assert record.asked.count("row") == 2, "it looks once more"
    assert record.asked.count(TEXT) <= 2, "and not at the same archive"
    if damage in (_of_another_enterprise, _no_archive):
        assert record.asked == ["row"] * 2, "its storage is not read"
    if damage is _DAMAGE["text longer"]:
        assert record.asked.count(TEXT) == 1, "its size is read, not its bytes"
    (line,) = errors()
    named = "missing" if damage is _no_archive else written.archive_id
    assert named in line["event"] and record.case_id in line["event"]
    told = json.dumps(line)
    assert "ArchiveReadError" in told, "with its frames"
    for never in ("/archive/", TEXT, MANIFEST, "cannot read", "Checkout"):
        assert never not in told


_UNUSABLE = {
    "not JSON": lambda m: b"{",
    "not UTF-8": lambda m: b"\xff\xfe\xff",
    "a list": lambda m: b"[]",
    "too deep": lambda m: b"[" * 100_000,
    "another format": lambda m: m | {"format": 2},
    "no ids": lambda m: {"format": 1},
    "another case": lambda m: m | {"case_id": "case_other"},
    "no objects": lambda m: m | {"objects": {}},
    "objects a list": lambda m: m | {"objects": []},
    "no size": lambda m: _entry(m, size=None),
    "a size in words": lambda m: _entry(m, size="ten"),
    "no hash": lambda m: _entry(m, sha256=None),
    "another case's key": lambda m: _entry(m, key="ent_other/case_other/a.log"),
    "the content's key": lambda m: _entry(m, **m["objects"][CONTENT]),
}


def _entry(manifest, **changes):
    entry = manifest["objects"][TEXT] | changes
    entry = {k: v for k, v in entry.items() if v is not None}
    return manifest | {"objects": manifest["objects"] | {TEXT: entry}}


async def test_a_manifest_with_the_right_hash_can_be_of_no_use(record, errors):
    written, _ = await record.archive()
    await record.mark()
    manifest = json.loads(record.path(written, MANIFEST).read_bytes())
    archives = _TABLES["case_archives"]
    for name, change in _UNUSABLE.items():
        data = change(manifest)
        data = data if isinstance(data, bytes) else json.dumps(data).encode()
        record.path(written, MANIFEST).write_bytes(data)
        digest = archiving._measured(data)["sha256"]
        await record.kept.world.run(update(archives).values(manifest_hash=digest))
        answer = await record.ask()
        assert _refusal(answer) == UNAVAILABLE, name
        assert record.asked.count(MANIFEST) == 2, name
        assert len(errors()) == 1, name


async def test_a_text_over_the_limit_is_not_loaded(record, monkeypatch):
    _, page = await record.archive()
    await record.mark()
    size = len(page.encode())
    monkeypatch.setattr(archiving, "TEXT_LIMIT_BYTES", size)
    assert (await record.ask()).json()["text"] == page
    monkeypatch.setattr(archiving, "TEXT_LIMIT_BYTES", size - 1)
    _is_error(await record.ask(), UNAVAILABLE)
    assert TEXT not in record.asked


# ------------------------------------------------------------ which one counts


async def test_the_newest_archive_counts_and_then_the_greater_id(record):
    later = MARKED_AT + timedelta(days=1)
    first, _ = await record.archive(written_at=later)
    await record.mark(archived_at=MARKED_AT, title="the second")
    second, _ = await record.archive(written_at=MARKED_AT)

    async def is_the_second() -> bool:
        return "the second" in (await record.ask()).json()["text"]

    assert not await is_the_second()
    archives = _TABLES["case_archives"]
    await record.kept.world.run(update(archives).values(written_at=later))
    assert await is_the_second() is (second.archive_id > first.archive_id)
    where = archives.c.archive_id == first.archive_id
    await record.kept.world.run(
        update(archives).where(where).values(written_at=MARKED_AT)
    )
    assert await is_the_second()


# ------------------------------------------------------------ beside a read


async def _undone(record, written):
    await record.drop(written)
    await record.mark(archived_at=None)
    return NO_RECORD


async def _row_gone(record, written):
    await record.drop(written)
    return UNAVAILABLE


async def _deleted(record, _):
    await record.service.hard_delete_case(record.case_id, record.creator)
    return NOT_FOUND


async def _access_lost(record, written):
    await record.drop(written)
    record.shares.clear()
    return NOT_FOUND


async def _repaired(record, written):
    record.path(written, TEXT).write_text("x")
    await record.mark(archived_at=MARKED_AT, title="the repair")
    await record.archive()
    return 200, None


async def _repaired_with_a_bad_one(record, written):
    record.path(written, TEXT).write_text("x")
    again, _ = await record.archive()
    record.path(again, TEXT).write_text("x")
    return UNAVAILABLE


async def _being_deleted(record, written):
    record.path(written, TEXT).unlink()
    await record.mark(deleting_since=MARKED_AT)
    return UNAVAILABLE


async def _delete_starts(record, written):
    """It clears storage before it marks the case."""
    record.path(written, TEXT).unlink()

    async def deleting(case):
        return case == (record.enterprise, record.case_id)

    record.service.delete_gate = SimpleNamespace(deleting=deleting)
    return UNAVAILABLE


@pytest.mark.parametrize(
    "meanwhile",
    [
        _undone,
        _row_gone,
        _deleted,
        _access_lost,
        _repaired,
        _repaired_with_a_bad_one,
        _being_deleted,
        _delete_starts,
    ],
)
async def test_what_happens_between_the_row_and_the_text_is_no_damage(
    record, errors, meanwhile
):
    written, _ = await record.archive()
    await record.mark()
    look, expected = record.kept.backend.get_file_info, []

    async def once(key):
        record.kept.backend.get_file_info = look
        expected.append(await meanwhile(record, written))
        return await look(key)

    record.kept.backend.get_file_info = once
    answer = await record.ask(as_user="teammate")

    assert [_refusal(answer)] == expected, answer.text
    if answer.status_code == 200:
        assert "the repair" in answer.json()["text"]
    assert errors() == []


async def test_a_delete_leaves_nothing_of_the_archive(record):
    await record.archive()
    await record.archive()
    await record.mark()
    prefix = f"{record.enterprise}/{record.case_id}/"
    count = text("SELECT count(*) FROM case_archives")
    assert len(await record.kept.backend.list_keys(prefix)) == 6
    async with record.kept.engine.connect() as conn:
        before = await conn.scalar(count)

    assert (await record.ask("", method="DELETE")).status_code == 204

    assert await record.kept.backend.list_keys(prefix) == []
    async with record.kept.engine.connect() as conn:
        assert await conn.scalar(count) == before - 2
    _is_error(await record.ask(), NOT_FOUND)
