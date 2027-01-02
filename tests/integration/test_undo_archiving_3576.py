"""``fm-undo-case-archiving`` makes an archived case a live case again, or changes
nothing (#3576). Either way every archive of the case stays as it was.

The databases, the storage, the gate and the steps are those of
``test_archive_cases_3576.py``. What both databases do alike runs on SQLite alone.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import create_async_engine

from faultmaven.config.tenant_context import set_current_enterprise_id
from faultmaven.exceptions import CaseArchivedError, CaseRecordError
from faultmaven.infrastructure.concurrency.inflight import CaseDeleteGate, hold_case
from faultmaven.infrastructure.persistence.database import (
    close_database,
    get_db_session,
)
from faultmaven.modules.agent.jobs.storage_cleanup import cleanup_orphaned_files
from faultmaven.modules.case.contracts import MessageRowKind, append_message_row
from faultmaven.modules.case.domain.models.case import ARCHIVED_DESCRIPTION
from faultmaven.modules.case.domain.services.archiving_undo import ArchivingUndo
from faultmaven.modules.case.domain.services.case_service import CaseService
from faultmaven.modules.case.infrastructure.archiving import marking
from faultmaven.modules.case.infrastructure.archiving.archive import MANIFEST, TEXT
from tests.deletion_records import RecordsInMemory
from tests.integration.modules.knowledge.test_kb_orphan_sweep_postgres_1982 import (
    _PW,
    _create_maintenance_role,
)
from tests.integration.security.conftest import drop_role_sql, limited_url
from tests.integration.test_archive_cases_3576 import (
    DAY,
    INSTANT,
    _delete,
    _gone,
    _refused,
    _time,
    _turn,
    here,  # noqa: F401 - a fixture
)
from tests.integration.test_check_archives_3576 import (
    _check,
    _damage,
    _folder,
    _lapse,
    _leftover,
    _marked,
    _rows,
    _stored,
    _trim,
)
from tests.integration.test_deletion_mark_triggers import _TABLES, _World
from tests.integration.test_deletion_records import (
    _reopen,
    db,  # noqa: F401 - a fixture
)
from tests.integration.test_trim_cases_3576 import on_sqlite

pytestmark = [pytest.mark.integration]

#: The steps of an undo. The last is the one just after its commit.
STEPS = ["lock", "gate", "case", "unmark", "audit", "commit", "committed"]


def _undoes(here):  # noqa: F811
    return ArchivingUndo(CaseDeleteGate(here.redis), lambda: here.now)


async def _undo(here, case, enterprise=0):  # noqa: F811
    bound = here.enterprises[enterprise]
    set_current_enterprise_id(bound)
    return await _undoes(here).undo(case, bound, "tester@host")


async def _look(here, case):  # noqa: F811
    set_current_enterprise_id(here.enterprises[0])
    return await _undoes(here).look(case, here.enterprises[0])


async def _table(here, name, case, key="case_id"):  # noqa: F811
    columns = [c.name for c in _TABLES[name].columns]
    query = f"SELECT {', '.join(columns)} FROM {name} WHERE {key} = :c"  # noqa: S608
    rows = await here.rows(query, c=case)
    return sorted((dict(zip(columns, row)) for row in rows), key=str)


async def _archives(here, case):  # noqa: F811
    """The rows of its archives, and every object under the case's prefix."""
    files = (p for p in _folder(here, case).parent.rglob("*") if p.is_file())
    objects = {path: path.read_bytes() for path in files}
    return await _table(here, "case_archives", case), objects


async def _whole(here, case):  # noqa: F811
    """All that an undo which changes nothing has to leave."""
    audit = await _table(here, "user_audit_log", case, "resource_id")
    return await _table(here, "cases", case), audit, await _archives(here, case)


async def _was_undone(here, case, before):  # noqa: F811
    """Whether the mark, the time, the version and the audit row say that it was
    undone. They say so together, or nothing was changed."""
    now = await _whole(here, case)
    if now == before:
        return False
    ((was,), no_audit, archives), ((row,), audit, archives_now) = before, now
    assert (no_audit, len(audit), archives_now) == ([], 1, archives)
    assert _time(row["archive_undone_at"]) == here.now
    changed = {"archived_at": None, "version": was["version"] + 1}
    changed["archive_undone_at"] = row["archive_undone_at"]
    assert row == was | changed
    return True


async def _with_archives(here):  # noqa: F811
    """An archived case whose first archive was replaced, and with one in storage that
    no row names."""
    case = await _marked(here)
    _damage(_folder(here, case) / (await _rows(here, case))[0][0] / TEXT, "content")
    _damage(_folder(here, case) / (await _rows(here, case))[0][0] / MANIFEST, "size")
    assert (await _check(here, case)).kind == "renewed"
    _leftover(here, case)
    return case


# ------------------------------------------------------- however an undo ends


@pytest.mark.parametrize("how", ["error", "no answer since", "stopped"])
async def test_it_is_undone_whole_or_not_at_all_and_no_archive_changes(
    here, how  # noqa: F811
):
    for step in STEPS:
        case = await _with_archives(here)
        before = await _whole(here, case)

        async def down():
            raise _refused("server closed the connection")

        async def happens():
            if how == "stopped":
                undoing.cancel()
                await asyncio.sleep(0)
            if how == "no answer since":
                here.steps["lock"] = down
            await down()

        here.steps[step] = happens
        undoing = asyncio.create_task(_undo(here, case))
        (end,) = await asyncio.gather(undoing, return_exceptions=True)
        here.steps.clear()

        undone = await _was_undone(here, case, before)
        assert undone == (step == "committed"), step
        if how == "stopped":
            assert isinstance(end, asyncio.CancelledError), step
        elif how == "no answer since" and step in ("commit", "committed"):
            assert end.kind == "failed" and "could not be read" in end.reason, step
        elif undone:
            assert end.kind == "undone", step
        else:
            assert end.kind == "failed" and "nothing was changed" in end.reason, step
        assert not await here.held(case), step
        # A second run ends what the first did not, and does no harm where it did.
        again = await _undo(here, case)
        assert again.kind == ("live" if undone else "undone"), step
        assert await _was_undone(here, case, before), step


@on_sqlite
async def test_an_undo_by_another_is_not_taken_for_its_own(here):  # noqa: F811
    """Its commit did not land, and another command undid it before it could look."""
    case = await _marked(here)

    async def another():
        await _lapse(here, case)
        here.now += INSTANT
        assert (await _undo(here, case)).kind == "undone"

    async def fails():
        here.steps["lock"] = another
        raise _refused()

    here.steps["commit"] = fails
    assert (await _undo(here, case)).kind == "failed"
    assert len(await _table(here, "user_audit_log", case, "resource_id")) == 1


@on_sqlite
async def test_the_steps_are_these(here):  # noqa: F811
    case = await _with_archives(here)
    here.steps.seen.clear()
    assert (await _undo(here, case)).kind == "undone"
    assert here.steps.seen == STEPS


@on_sqlite
@pytest.mark.parametrize("happens", [_turn, _delete, _gone, _trim, _undo])
async def test_it_gives_way_to_what_comes_once_its_gate_has_lapsed(
    here, happens  # noqa: F811
):
    case, states = await _with_archives(here), []

    async def first():
        await _lapse(here, case)
        await happens(here, case)
        states.append(await _whole(here, case))

    here.steps["lock"] = first
    assert (await _undo(here, case)).kind == "later"
    assert [await _whole(here, case)] == states


@pytest.mark.parametrize("step", ["gate", "case", "unmark"])
async def test_no_writer_gets_in_once_it_has_the_row(here, step):  # noqa: F811
    """A trim, a delete's mark and a turn all write the case's row, or lock it."""
    case, refused = await _with_archives(here), []

    async def write():
        quick = {"server_settings": {"lock_timeout": "100"}}
        args = {"timeout": 0} if here.db.kind == "sqlite" else quick
        engine = create_async_engine(here.db.owner, connect_args=args)
        update = "UPDATE cases SET title = title WHERE case_id = :c"
        try:
            await _World(engine).run(update, {"c": case})
        except Exception as error:  # noqa: BLE001
            refused.append(str(error))
        await engine.dispose()

    here.steps[step] = write
    assert (await _undo(here, case)).kind == "undone"
    assert "lock" in refused[0]


# ------------------------------------------------------------------- refusals


async def _elsewhere(here, case):  # noqa: F811
    move = "UPDATE {} SET enterprise_id = :e WHERE case_id = :c"
    for name in ("case_archives", "uploaded_files", "cases"):
        await here.rows(move.format(name), e=here.enterprises[1], c=case)


@on_sqlite
@pytest.mark.parametrize("happens", [_trim, _delete, _gone, _elsewhere])
async def test_what_is_refused_is_not_changed(here, happens):  # noqa: F811
    case = await _with_archives(here)
    await happens(here, case)
    before = await _whole(here, case)
    look = await _look(here, case)
    assert (look.kind, await _undo(here, case)) == ("refused", look)
    assert ("trimmed" in look.reason) == (happens is _trim)
    assert await _whole(here, case) == before and not await here.held(case)


async def test_the_database_refuses_it_for_a_trimmed_case_too(here):  # noqa: F811
    case, at = await _marked(here, trimmed=True), here.now
    set_current_enterprise_id(here.enterprises[0])
    with pytest.raises(CaseArchivedError):
        async with get_db_session() as session:
            key = (here.enterprises[0], case)
            await marking.clear_mark(session, key, at, "tester@host", at)
    assert await _table(here, "user_audit_log", case, "resource_id") == []


@on_sqlite
async def test_a_case_in_use_and_redis_that_is_down(here):  # noqa: F811
    case = await _marked(here)
    before = await _whole(here, case)
    lease = await hold_case(here.redis, (here.enterprises[0], case))
    assert (await _undo(here, case)).kind == "later"
    assert (await _look(here, case)).kind == "undoable"  # it takes no gate
    await lease.release()
    here.redis.down = True
    assert (await _undo(here, case)).kind == "failed"
    here.redis.down = False
    assert await _whole(here, case) == before


# ------------------------------------------------------------- what comes back


async def _reads(here, case):  # noqa: F811
    """What the service and the repository answer for the case, and for the lists."""
    user = here.creators[here.enterprises[0]]
    service = CaseService(here.repository, archive_storage=here.files)
    loaded = await here.repository.get(case)
    with pytest.raises(CaseRecordError, match="NOT_FOUND"):
        await service.read_record(case, user)
    found = [
        await here.repository.list(user_id=user),
        await here.repository.search("vault", user_id=user),
        await service.list_user_cases(user),
    ]
    return (
        loaded.model_dump(exclude={"version", "archive_undone_at"}),
        [([c.case_id for c in cases], total) for cases, total in found],
        await service.count_user_cases(user),
    )


async def test_the_case_is_served_as_before_the_mark(here):  # noqa: F811
    case, other = await here.case(), await here.case(DAY)
    set_current_enterprise_id(here.enterprises[0])
    reads = await _reads(here, case)
    await here.run()
    marked_at, here.now = here.now, here.now + DAY
    assert (await _undo(here, case)).kind == "undone"
    assert await _reads(here, case) == reads
    assert reads[1][0] == ([other, case], 2)

    (audit,) = await _table(here, "user_audit_log", case, "resource_id")
    assert (audit["user_id"], audit["enterprise_id"]) == (None, here.enterprises[0])
    assert audit["event_type"] == "case_archiving_undone"
    assert json.loads(audit["details"]) == {
        "tool": "fm-undo-case-archiving",
        "archived_at": str(marked_at),
        "actor": "tester@host",
    }


@on_sqlite
async def test_a_look_says_since_when_until_when_and_which_archives(
    here,  # noqa: F811
):
    case = await _marked(here)
    marked_at, here.now = here.now, here.now + DAY
    _damage(_folder(here, case) / (await _rows(here, case))[0][0] / TEXT, "missing")
    assert (await _check(here, case)).kind == "renewed"  # its 60 days start again
    before = await _whole(here, case)
    ids = " ".join(sorted(id for id, _ in await _rows(here, case)))
    end = await _look(here, case)
    for said in (marked_at, here.now + 60 * DAY, ids):
        assert str(said) in end.reason
    assert await _whole(here, case) == before
    await _undo(here, case)
    end = await _look(here, case)
    assert end.kind == "live" and ids in end.reason


# ------------------------------------------------------------ archived again


async def test_the_archive_of_the_next_archiving_counts(here):  # noqa: F811
    """For the record, the checks and the trim. Nobody is served the one before, and no
    run looks at it, while the case is live and after."""
    case = await here.case()
    set_current_enterprise_id(here.enterprises[0])
    await here.run()
    ((old, checked),) = await _rows(here, case)
    here.now += DAY
    assert (await _undo(here, case)).kind == "undone"
    _, objects = await _archives(here, case)

    user = here.creators[here.enterprises[0]]
    service = CaseService(here.repository, archive_storage=here.files)
    loaded = await here.repository.get(case)
    append_message_row(loaded, MessageRowKind.USER_TURN, "said since", turn_number=1)
    loaded.messages[-1]["created_at"] = (here.now - INSTANT).isoformat()
    await here.repository.save(loaded)
    here.now += 90 * DAY - INSTANT
    run = await here.run(trim=True)
    assert (run.due, run.trims, run.checks, run.failed) == (0, {}, {}, False)
    with pytest.raises(CaseRecordError, match="NOT_FOUND"):
        await service.read_record(case, user)

    here.now += INSTANT
    run = await here.run()
    assert (run.ends, run.checks) == ({"archived": 1}, {"good": 1})
    _, (new, _) = await _rows(here, case)
    assert dict(await _rows(here, case)) == {old: checked, new: here.now}
    assert "said since" in (await service.read_record(case, user)).text
    here.now += 60 * DAY - INSTANT
    assert (await here.run(trim=True)).trims == {}
    here.now += INSTANT
    assert (await here.run(trim=True)).trims == {"trimmed": 1}
    trimmed = await _table(here, "case_archives", case)
    assert {r["archive_id"]: bool(r["trimmed_at"]) for r in trimmed} == {
        old: False,
        new: True,
    }
    assert "said since" in (await service.read_record(case, user)).text
    assert (await _archives(here, case))[1].items() >= objects.items()
    assert (await _undo(here, case)).kind == "refused"


def _upload(here, case, enterprise=0):  # noqa: F811
    """Where the upload of the case is."""
    files = _folder(here, case, enterprise).parent.rglob("*")
    files = [p for p in files if p.is_file() and "archive" not in p.parts]
    (upload,) = [path for path in files if path.suffix != ".json"]
    return upload


@on_sqlite
async def test_an_upload_altered_since_is_not_archived(here, caplog):  # noqa: F811
    """The archive before knows its hash. Where that cannot be used, it says so."""
    case, other = await _marked(here), await _marked(here)
    for each in (case, other):
        assert (await _undo(here, each)).kind == "undone"
    was = (upload := _upload(here, case)).read_bytes()
    _damage(upload, "content")
    ((unread, _),) = await _rows(here, other)
    _damage(_folder(here, other) / unread / MANIFEST, "content")
    file_id = (await _table(here, "uploaded_files", case))[0]["file_id"]
    before = await _archives(here, case)
    here.now += 91 * DAY
    run = await here.run()
    assert run.ends == {"refused": 1, "archived": 1} and run.failed
    assert file_id in run.wrong[case] and "not compared" in run.wrong[other]
    assert f"Case {other} was archived, its uploads uncompared" in caplog.text
    assert await _archives(here, case) == before
    upload.write_bytes(was)
    run = await here.run()
    assert (run.ends, run.wrong) == ({"archived": 1}, {})


@on_sqlite
@pytest.mark.parametrize("answer", ["given", "lost"])
async def test_an_upload_that_was_missing_and_is_back_is_named(
    here, caplog, answer  # noqa: F811
):
    """Nobody can say whether it is the one that was lost. One that the case got while
    it was live is none of these. The same when the commit landed without an answer."""
    case = await here.case()
    upload, lost = _upload(here, case), await _table(here, "uploaded_files", case)
    upload.unlink()
    run = await here.run(only=case, accept_missing=True)
    assert run.ends == {"archived": 1}
    assert (await _undo(here, case)).kind == "undone"
    await here.upload(here.enterprises[0], case)
    here.now += 91 * DAY
    assert (await here.run()).ends == {"refused": 1}  # it is still missing
    upload.write_bytes(b"something else")

    async def lost_answer():
        raise _refused()

    if answer == "lost":
        here.steps["committed"] = lost_answer
    run = await here.run()
    assert "committed" not in here.steps
    assert run.ends == {"archived": 1} and run.failed
    said = f"uploads {lost[0]['file_id']} "
    assert f"its {said}were not compared" in run.wrong[case]
    assert f"Case {case} was archived, its {said}" in caplog.text
    run = await here.run()
    assert (run.checks, run.wrong) == ({"good": 1}, {})


# ------------------------------------------ a trimmed case whose row is lost


@pytest.mark.parametrize("older", [False, True])
async def test_a_trimmed_case_whose_row_is_lost_keeps_its_only_copy(
    here, older  # noqa: F811
):
    """Also when the row of an archive from before an undo is left, whose objects are
    good. With its row back, ``trimmed_at`` included, the case is good again."""
    case = await _marked(here)
    if older:
        assert (await _undo(here, case)).kind == "undone"
        here.now += 91 * DAY
        assert (await here.run()).ends == {"archived": 1}
    here.now += 60 * DAY
    assert (await here.run(trim=True)).trims == {"trimmed": 1}
    only_copy, _ = (await _rows(here, case))[-1]
    rows = await _table(here, "case_archives", case)
    (lost,) = [row for row in rows if row["archive_id"] == only_copy]
    of_it = {"a": only_copy}
    await here.rows("DELETE FROM case_archives WHERE archive_id = :a", **of_it)
    before = await _whole(here, case)
    assert len(before[2][0]) == older

    for days in (1, 90):
        here.now += days * DAY
        run = await here.run(trim=True)
        assert (run.due, run.checks, run.clears) == (0, {"damaged": 1}, {})
        assert run.failed and "no archive's row says" in run.wrong[case]
        for end in (await _look(here, case), await _undo(here, case)):
            assert end.kind == "refused" and "trimmed" in end.reason
    assert await _whole(here, case) == before

    table = _TABLES["case_archives"]
    times = {k: _time(v) for k, v in lost.items() if v and k.endswith("_at")}
    await here.world.run(insert(table).values(lost | times))
    run = await here.run(trim=True)
    assert (run.checks, run.wrong) == ({"good": 1}, {})


@pytest.mark.parametrize("like", ["description", "metadata"])
async def test_a_case_that_was_not_trimmed_is_not_taken_for_one(
    here, like  # noqa: F811
):
    """Its user typed the words that a trimmed case shows, and it has no turn, message
    or offer. Or its metadata are the column's default, which no save writes."""
    case = await here.case(upload=False)
    set_current_enterprise_id(here.enterprises[0])
    if like == "description":
        words = {"description": ARCHIVED_DESCRIPTION, "title": ARCHIVED_DESCRIPTION}
        loaded = await here.repository.get(case)
        await here.repository.save(loaded.model_copy(update=words))
    else:
        await here.rows("UPDATE cases SET metadata = '{}' WHERE case_id = :c", c=case)
    assert (await here.run()).ends == {"archived": 1}
    await here.rows("DELETE FROM case_archives WHERE case_id = :c", c=case)
    assert (await here.run()).checks["renewed"] == 1
    assert (await _undo(here, case)).kind == "undone"


# ------------------------------------------------- what removes them in the end


async def test_the_delete_of_the_case_removes_its_archives(here):  # noqa: F811
    case = await _with_archives(here)
    assert (await _undo(here, case)).kind == "undone"
    assert (len(await _rows(here, case)), len(_stored(here, case))) == (2, 3)
    uploads = AsyncMock(store_name="uploads", erase_case=here.files.erase_case)
    service = CaseService(
        here.repository,
        delete_gate=CaseDeleteGate(here.redis),
        store_erasers=[uploads],
        deletion_records=RecordsInMemory(),
    )
    creator = here.creators[here.enterprises[0]]
    assert await service.hard_delete_case(case, creator) == "deleted"
    assert await _archives(here, case) == ([], {})


async def test_the_orphan_sweep_passes_over_what_an_archive_names(
    here, monkeypatch  # noqa: F811
):
    """On PostgreSQL as the sweep's own role: a role that row security applies to
    would not see the rows, and the sweep would take the uploads without a word."""
    cases = [await _marked(here, enterprise=n) for n in (0, 1)]
    live, stray = await here.case(DAY), await here.case(DAY)
    for n, case in enumerate(cases):
        assert (await _undo(here, case, enterprise=n)).kind == "undone"
    uploads = {c: _upload(here, c, int(c == cases[1])) for c in (*cases, live, stray)}
    for case in (*cases, stray):  # their rows are gone
        await here.rows("DELETE FROM uploaded_files WHERE case_id = :c", c=case)
    for path in uploads.values():
        sidecar = {"linked": False, "uploaded_at": "2026-01-01T00:00:00+00:00"}
        path.with_name(f"{path.name}.meta.json").write_text(json.dumps(sidecar))
    if here.db.kind == "postgresql":
        role = f"fm_sweep_{uuid4().hex[:8]}"
        await _create_maintenance_role(here.db.owner, role)
        await _reopen(monkeypatch, limited_url(here.db.owner, role, _PW))
    refs = {str(uploads[live].relative_to(here.backend.storage_root))}
    try:
        swept = await cleanup_orphaned_files(here.files, 1, False, refs)
    finally:
        if here.db.kind == "postgresql":
            await close_database()
            await here.rows(drop_role_sql(role))
    assert (swept["skipped_archived_case"], swept["deleted"]) == (2, 1)
    assert [case for case, path in uploads.items() if not path.exists()] == [stray]
