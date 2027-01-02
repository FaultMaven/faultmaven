"""``fm-undo-case-archiving`` makes an archived case the live case it was, or changes
nothing, and the daily run removes what it left (#3576). Of its archives only the one
goes that the case was compared with and found equal to.

The databases, the storage, the gate and the steps are those of
``test_archive_cases_3576.py``. What both databases do alike runs on SQLite alone.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from faultmaven.config.tenant_context import set_current_enterprise_id
from faultmaven.exceptions import CaseRecordError
from faultmaven.infrastructure.concurrency.inflight import (
    CaseArchiveInProgress,
    CaseDeleteGate,
    hold_case,
)
from faultmaven.infrastructure.persistence.database import (
    close_database,
    get_db_session,
    get_engine,
)
from faultmaven.modules.agent.jobs.storage_cleanup import cleanup_orphaned_files
from faultmaven.modules.case.contracts import (
    ArchivingStopped,
    MessageRowKind,
    append_message_row,
)
from faultmaven.modules.case.domain.models.case import ARCHIVED_DESCRIPTION
from faultmaven.modules.case.domain.services.archiving_undo import ArchivingUndo
from faultmaven.modules.case.domain.services.case_service import CaseService
from faultmaven.modules.case.infrastructure.archiving import marking, trimming
from faultmaven.modules.case.infrastructure.archiving.archive import (
    CONTENT,
    MANIFEST,
    TEXT,
    archive_that_counts,
    read_archive,
    write_archive,
)
from faultmaven.modules.case.infrastructure.archiving.content_list import CASE_CONTENT
from tests.deletion_records import RecordsInMemory
from tests.integration.modules.knowledge.test_kb_orphan_sweep_postgres_1982 import (
    _PW,
    _create_maintenance_role,
)
from tests.integration.security.conftest import drop_role_sql, limited_url
from tests.integration.test_archive_cases_3576 import (
    ARCHIVED,
    DAY,
    INSTANT,
    SECRET,
    _alone,
    _delete,
    _gone,
    _hand_off,
    _Redis,
    _refused,
    _time,
    _turn,
    here,  # noqa: F401 - a fixture
)
from tests.integration.test_check_archives_3576 import (
    ALL,
    _bad,
    _check,
    _damage,
    _folder,
    _lapse,
    _leftover,
    _marked,
    _remove,
    _rows,
    _stored,
    _trim,
)
from tests.integration.test_deletion_mark_triggers import _TABLES, _World
from tests.integration.test_deletion_records import (
    _POSTGRESQL,
    _reopen,
    db,  # noqa: F401 - a fixture
)
from tests.integration.test_emptied_case_row_3576 import _turns
from tests.integration.test_trim_cases_3576 import _full, _of_case, on_sqlite

pytestmark = [pytest.mark.integration]


async def _undo(here, case, archiver=None, enterprise=0, look=False):  # noqa: F811
    set_current_enterprise_id(here.enterprises[enterprise])
    undo = ArchivingUndo(archiver or here.archiver).undo
    return await undo(case, here.enterprises[enterprise], "tester@host", look=look)


async def _look(here, case):  # noqa: F811
    return await _undo(here, case, look=True)


async def _all_rows(here, case, but=()):  # noqa: F811
    """Every row of every table that names the case, as it is stored."""
    found = {}
    for name, table in _TABLES.items():
        for key in {"case_id", "resource_id"} & set(table.columns.keys()):
            columns = [c.name for c in table.columns]
            query = f"SELECT {', '.join(columns)} FROM {name} "  # noqa: S608
            rows = await here.rows(f"{query} WHERE {key} = :c", c=case)
            kept = [{k: str(v) for k, v in zip(columns, r)} for r in rows]
            found[name] = sorted(
                str({k: v for k, v in row.items() if f"{name}.{k}" not in but})
                for row in kept
            )
    return found


async def _whole(here, case):  # noqa: F811
    """What an undo that does not go through must leave: rows and storage."""
    return await _all_rows(here, case), _stored(here, case)


async def _audits(here, case):  # noqa: F811
    query = "SELECT user_id, enterprise_id, event_type, success, details, created_at "
    return await here.rows(
        f"{query} FROM user_audit_log WHERE resource_id = :c", c=case
    )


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
    changes = {"version", "archive_undone_at"}
    return (
        loaded.model_dump(exclude=changes),
        [([c.case_id for c in cases], total) for cases, total in found],
        await service.count_user_cases(user),
    )


async def test_the_case_is_served_as_before_the_mark(here):  # noqa: F811
    case, other = await here.case(turns=[here.now - 99 * DAY]), await here.case(DAY)
    set_current_enterprise_id(here.enterprises[0])
    changes = ("cases.version", "cases.archive_undone_at")
    rows, reads = await _all_rows(here, case, changes), await _reads(here, case)
    await here.run()
    left = _leftover(here, case)  # a later run that was killed wrote it
    ((named, _),) = await _rows(here, case)
    version = (await here.repository.get(case)).version
    here.now += DAY

    end = await _undo(here, case)

    removed = " ".join([named, left])
    assert end[:2] == ("undone", f"it was undone; archives removed: {removed}")
    assert await _reads(here, case) == reads
    assert reads[1][0] == ([other, case], 2)
    now = await _all_rows(here, case, changes)
    audit = now.pop("user_audit_log"), rows.pop("user_audit_log")
    assert now == rows and list(map(len, audit)) == [1, 0]
    assert (_stored(here, case), await here.held(case)) == ({}, False)
    loaded = await here.repository.get(case)
    assert loaded.version == version + 1
    assert _time(loaded.archive_undone_at) == here.now

    # It takes a turn, and is archived again 90 days after the undo, not before.
    append_message_row(loaded, MessageRowKind.USER_TURN, "again", turn_number=2)
    loaded.messages[-1]["created_at"] = (here.now - INSTANT).isoformat()
    await here.repository.save(loaded)
    here.now += 90 * DAY - INSTANT
    assert (await here.run(only=case)).due == 0
    here.now += INSTANT
    assert (await here.run(only=case)).ends == {"archived": 1}
    assert await here.state(case) == ARCHIVED


@on_sqlite
async def test_who_undid_it_is_recorded(here):  # noqa: F811
    case = await _marked(here)
    ((archive, _),) = await _rows(here, case)
    marked_at, here.now = here.now, here.now + DAY
    await _undo(here, case)
    ((user, enterprise, kind, success, details, at),) = await _audits(here, case)
    assert (user, enterprise, bool(success)) == (None, here.enterprises[0], True)
    assert (kind, _time(at)) == ("case_archiving_undone", here.now)
    assert json.loads(details) == {
        "archive_id": archive,
        "archives_kept": "",
        "archived_at": str(marked_at),
        "tool": "fm-undo-case-archiving",
        "actor": "tester@host",
    }


@on_sqlite
async def test_a_look_says_since_when_and_until_when_and_writes_nothing(
    here,  # noqa: F811
):
    case, _ = await _bad(here)
    marked_at, here.now = here.now, here.now + DAY
    assert (await _check(here, case)).kind == "renewed"  # its 60 days start again
    before, ((old, _), (new, _)) = await _whole(here, case), await _rows(here, case)
    end = await _look(here, case)
    until = here.now + 60 * DAY
    said = f"archived {marked_at}, can be trimmed from {until}, an undo removes "
    said += f"archives: {new}; archives kept: {old} (not compared)"
    assert end[:2] == ("good", said)
    assert await _whole(here, case) == before
    live = await here.case()
    assert (await _look(here, live))[:2] == ("cleared", "it is not archived")


# ------------------------------------------------------------------- refusals


async def _no_row(here, case):  # noqa: F811
    await here.rows("DELETE FROM case_archives WHERE case_id = :c", c=case)


async def _elsewhere(here, case):  # noqa: F811
    move = "UPDATE {} SET enterprise_id = :e WHERE case_id = :c"
    for name in ("case_archives", "uploaded_files", "cases"):
        await here.rows(move.format(name), e=here.enterprises[1], c=case)


@on_sqlite
@pytest.mark.parametrize(
    "happens, why",
    [
        (_trim, "trimmed"),
        (_delete, "being deleted"),
        (_gone, "no such case"),
        (_elsewhere, "no such case"),
        (_no_row, "no archive of it is recorded"),
    ],
)
async def test_what_is_refused_is_not_changed(here, happens, why):  # noqa: F811
    case = await _marked(here)
    _leftover(here, case)
    await happens(here, case)
    before = await _whole(here, case)
    for end in (await _look(here, case), await _undo(here, case)):
        assert end.kind == "refused" and why in end.reason
    assert await _whole(here, case) == before
    assert not await here.held(case)


async def test_why_the_code_asks_whether_the_case_is_trimmed(here):  # noqa: F811
    """The database refuses to clear the mark only while the row is there."""
    case = await _marked(here, trimmed=True)
    clear = "UPDATE cases SET archived_at = NULL WHERE case_id = :c"
    with pytest.raises(IntegrityError, match="case_trimmed"):
        await here.rows(clear, c=case)
    await _no_row(here, case)
    await here.rows(clear, c=case)  # an emptied case, live


# ------------------------------------------- a case whose content is gone


async def _with_turns(here, asides=(), **fields):  # noqa: F811
    """An archived case with a message and two turns."""
    case = await here.case(turns=[here.now - 101 * DAY])
    set_current_enterprise_id(here.enterprises[0])
    loaded = await here.repository.get(case)
    update = {"turn_history": _turns(1, 2, asides=asides), "current_turn": 2}
    await here.repository.save(loaded.model_copy(update=update | fields))
    assert (await here.run(only=case)).ends == {"archived": 1}
    return case


async def _emptied(here, case):  # noqa: F811
    """By the trim's own steps, from its locks on, less the comparison."""
    set_current_enterprise_id(here.enterprises[0])
    async with get_db_session() as session:
        archive = await archive_that_counts(session, here.enterprises[0], case)
        locked = await trimming.lock_rows(session, case)
        await trimming.remove_rows(session, archive, locked, here.now)
    return archive.archive_id


async def _archive_of_what_is_there(here, case):  # noqa: F811
    """What the daily run wrote of an emptied case that had lost its row."""
    set_current_enterprise_id(here.enterprises[0])
    of_it = {"archive_id": str(uuid4()), "accept_missing": False}
    archive = await write_archive(
        get_engine(), here.files, case, here.enterprises[0], **of_it
    )
    async with get_db_session() as session:
        await marking.record_archive(session, archive, here.now)


@on_sqlite
@pytest.mark.parametrize("asides", [(), (1, 2)])  # the second leaves no turn to count
@pytest.mark.parametrize(
    "rows", ["none", "an older one", "one written since", "its own, as it was"]
)
async def test_a_case_without_its_content_is_trimmed_whatever_its_rows_say(
    here, rows, asides  # noqa: F811
):
    case = await _with_turns(here, asides)
    if rows == "an older one":
        ((old, _),) = await _rows(here, case)
        text = _folder(here, case) / old / TEXT
        kept = text.read_bytes()
        text.unlink()
        assert (await _check(here, case)).kind == "renewed"
        text.write_bytes(kept)
    if rows == "its own, as it was":
        only_copy = await _put_back(here, case, "case_archives")
    else:
        only_copy = await _emptied(here, case)
        assert (await here.run()).checks == {"good": 1}  # while its row is there
        of_it = {"a": only_copy}
        await here.rows("DELETE FROM case_archives WHERE archive_id = :a", **of_it)
    turn = "SELECT current_turn FROM cases WHERE case_id = :c"
    assert await here.rows(turn, c=case) == [(0 if asides else 2,)]
    if rows == "one written since":
        await _archive_of_what_is_there(here, case)
    left = _leftover(here, case)
    before = await _whole(here, case)
    assert len(await _rows(here, case)) == (rows != "none")
    assert {only_copy, left} <= set(before[1])

    said = "its archive, the only copy, is not good, "
    said += "no archive's row says that the case is trimmed"
    for days in (1, 1, 60):  # at the last, the trim takes each that has a row
        here.now += days * DAY
        run = await here.run(trim=True)
        assert (run.checks, run.wrong) == ({"damaged": 1}, {case: said})
        assert run.failed and not run.clears
        assert run.trims == ({"later": 1} if days == 60 and rows != "none" else {})
    for end in (await _look(here, case), await _undo(here, case)):
        assert end.kind == "refused" and "it is trimmed" in end.reason
    await _remove(here, case)
    assert await _whole(here, case) == before


async def _put_back(here, case, *tables):  # noqa: F811
    """Trim the case, then put its rows of these tables back from before the trim.
    Returns the id of its archive."""
    async with here.world.engine.begin() as conn:
        rows = {
            name: [
                dict(row)
                for row in (
                    await conn.execute(
                        select(_TABLES[name]).where(_TABLES[name].c.case_id == case)
                    )
                ).mappings()
            ]
            for name in tables
        }
    archive_id = await _emptied(here, case)
    async with here.world.engine.begin() as conn:
        for name in sorted(tables):  # case_archives first: the others are refused
            table = _TABLES[name]
            if name == "cases":
                mine = update(table).where(table.c.case_id == case)
                await conn.execute(mine.values(rows[name][0]))
                continue
            await conn.execute(delete(table).where(table.c.case_id == case))
            await conn.execute(insert(table), rows[name])
    return archive_id


@on_sqlite
@pytest.mark.parametrize("asides", [(), (1, 2)])
async def test_a_case_whose_own_row_was_put_back_keeps_its_archive(
    here, asides  # noqa: F811
):
    """Nothing says that it was trimmed, so the undo goes by the comparison. Beside it
    a case all of whose rows were put back: it has its content, and is undone."""
    rows = ("cases", "case_archives")
    case, whole = await _with_turns(here, asides), await _with_turns(here, asides)
    only_copy = await _put_back(here, case, *rows)
    await _put_back(here, whole, *rows, "case_messages", "uploaded_files")
    trimmed = "SELECT trimmed_at FROM case_archives WHERE case_id = :c"
    assert await here.rows(trimmed, c=case) == [(None,)]
    kept = f"archives kept: {only_copy} (the case's content differs from it)"
    assert kept in (await _look(here, case)).reason
    assert (await _undo(here, case))[:2] == ("failed", f"it was undone; {kept}")
    assert _stored(here, case) == {only_copy: ALL}
    assert (await _undo(here, whole)).kind == "undone"
    assert _stored(here, whole) == {}


async def test_a_trimmed_case_is_known_by_the_words_its_row_has(here):  # noqa: F811
    """These, not the constant: another wording must still know the rows that have it."""
    case = await _with_turns(here)
    words = "This case is archived. Its content is not shown here."
    emptied = "UPDATE cases SET description = :d, metadata = '{}' WHERE case_id = :c"
    assert (await _look(here, case)).kind == "good"
    await here.rows(emptied, d=words, c=case)
    assert "it is trimmed" in (await _look(here, case)).reason


@on_sqlite
@pytest.mark.parametrize("lost", ["the row", "its time"])
async def test_how_an_operator_repairs_the_rows_of_a_trimmed_case(
    here, lost  # noqa: F811
):
    """These are the steps that ``case-archiving.md`` gives, and what comes without the
    first: an operator does them by hand, and no command of this program does."""
    case = await _with_turns(here)
    if lost == "the row":
        only_copy = await _emptied(here, case)
        row = "SELECT manifest_hash, written_at FROM case_archives WHERE case_id = :c"
        ((manifest, written),) = await here.rows(row, c=case)
        await _no_row(here, case)
        here.now += DAY
        await _archive_of_what_is_there(here, case)
        here.now += DAY
    else:
        ((only_copy, _),) = await _rows(here, case)
        await _put_back(here, case, "case_archives")

    async def repair():
        if lost == "its time":
            return await _trim(here, case)
        back = "INSERT INTO case_archives (archive_id, enterprise_id, case_id, "
        back += "manifest_hash, written_at, trimmed_at) VALUES (:a, :e, :c, :m, :w, :t)"
        of_it = {"a": only_copy, "e": here.enterprises[0], "c": case, "m": manifest}
        await here.rows(back, w=_time(written), t=here.now, **of_it)

    text = _folder(here, case) / only_copy / TEXT
    kept = text.read_bytes()
    text.write_bytes(kept.swapcase())  # only the look of a trimmed case finds it
    if lost == "the row":
        await repair()
        for _ in range(2):
            here.now += DAY
            run = await here.run()  # the later row counts: nothing reads the only copy
            assert (run.checks, run.wrong) == ({"later": 1}, {})
        await _no_row(here, case)
    await repair()
    assert (await _check(here, case)).kind == "damaged"
    text.write_bytes(kept)
    assert (await _check(here, case))[:2] == ("good", "")
    assert (await _undo(here, case)).kind == "refused"
    # Until then no run cleared the other stores of it: this one does.
    of_it = "SELECT cleared_at FROM case_archives WHERE case_id = :c"
    assert await here.rows(of_it, c=case) == [(None,)]
    run = await here.run(trim=True)
    assert (run.clears, run.wrong) == ({"cleared": 1}, {})
    assert _time((await here.rows(of_it, c=case))[0][0]) == here.now


@on_sqlite
@pytest.mark.parametrize("like", ["description", "metadata"])
async def test_a_case_with_its_content_gets_an_archive_for_a_lost_row(
    here, like  # noqa: F811
):
    """Also one that is like an emptied case in one thing: its user wrote the text
    that such a case shows, or its row was written with the column's default."""
    fields = {"description": ARCHIVED_DESCRIPTION} if like == "description" else {}
    case = await _with_turns(here, **fields)
    if like == "metadata":
        await here.rows("UPDATE cases SET metadata = '{}' WHERE case_id = :c", c=case)
    await _no_row(here, case)
    assert "no archive of it" in (await _undo(here, case)).reason
    assert (await here.run()).checks["renewed"] == 1
    assert (await _undo(here, case)).kind == "undone"


@on_sqlite
async def test_a_case_in_use_and_a_store_that_is_down(here):  # noqa: F811
    case = await _marked(here)
    before = await _whole(here, case)
    lease = await hold_case(here.redis, (here.enterprises[0], case))
    assert (await _undo(here, case)).kind == "later"
    await lease.release()
    here.redis.down = True
    with pytest.raises(ArchivingStopped, match="Redis"):
        await _undo(here, case)
    here.redis.down = False
    assert await _whole(here, case) == before
    assert (await _undo(here, case)).kind == "undone"


# ------------------------------------------------- what comes between the steps

#: The steps of the undo of a case, up to the commit and from it on. Before them it
#: reads the manifest of the archive that counts.
BEFORE = ["lock", "gate", "case", "content", "unmark", "unname", "audit", "commit"]
AFTER = ["committed", "remove", "unnamed lock", "unnamed case", "unnamed list"]
AFTER += ["unnamed gate", "unnamed remove"]


async def _two_archives(here):  # noqa: F811
    """An archived case with an archive that a row names, and one that none does."""
    case = await _marked(here)
    ((named, _),) = await _rows(here, case)
    return case, named, _leftover(here, case)


@on_sqlite
async def test_the_steps_are_these_and_a_turn_is_refused_at_each(here):  # noqa: F811
    case, *_ = await _two_archives(here)
    here.steps.seen.clear()
    await _undo(here, case)
    first = [f"size {MANIFEST}", f"read {MANIFEST}"]
    assert list(dict.fromkeys(here.steps.seen)) == [*first, *BEFORE, *AFTER]

    for step in (*first, *BEFORE, *AFTER):
        case, *_ = await _two_archives(here)
        refused = []

        async def turn():
            with pytest.raises(CaseArchiveInProgress):
                await hold_case(here.redis, (here.enterprises[0], case))
            refused.append(step)

        here.steps[step] = turn
        assert (await _undo(here, case)).kind == "undone"
        assert refused == [step]
        await (await hold_case(here.redis, (here.enterprises[0], case))).release()


@on_sqlite
async def test_an_undo_stopped_before_a_step_is_finished_by_the_next(
    here,  # noqa: F811
):
    for step in (*BEFORE, *AFTER):
        for finish in (_undo, None):
            case, named, left = await _two_archives(here)
            before = await _whole(here, case)

            async def stop():
                undoing.cancel()
                await asyncio.sleep(0)

            here.steps[step] = stop
            undoing = asyncio.create_task(_undo(here, case))
            with pytest.raises(asyncio.CancelledError):
                await undoing

            assert not await here.held(case), step
            committed = step in AFTER
            if not committed:
                assert await _whole(here, case) == before, step
            elif step in ("committed", "remove"):
                assert _stored(here, case) == before[1], step
            if finish:
                end = await finish(here, case)
                assert end.kind == ("cleared" if committed else "undone"), step
            elif committed:
                run = await here.run(only=case)
                assert (run.undone, run.failed) == ({"cleared": 1}, False), step
            else:
                continue
            assert (_stored(here, case), await _rows(here, case)) == ({}, []), step
            assert len(await _audits(here, case)) == 1, step


async def _share(here, case):  # noqa: F811
    row = "INSERT INTO resource_shares (share_id, resource_type, resource_id, "
    row += "scope_type, scope_id, enterprise_id) VALUES (:c, 'case', :c, 'team', "
    await here.rows(row + "'t1', :e)", c=case, e=here.enterprises[0])


async def _job(here, case):  # noqa: F811
    other = here.another_job(_Redis(decode_responses=True))
    await _alone(here, case, other)
    await _check(here, case, other)


@on_sqlite
@pytest.mark.parametrize("happens", [_turn, _delete, _gone, _share, _job, _trim])
async def test_what_comes_first_when_the_gate_has_lapsed(here, happens):  # noqa: F811
    """Until the row is locked the undo gives way. Once it is committed the case is
    live whatever comes, and the archive that its row named is gone."""
    for step in ("lock", "committed", "unnamed lock", "unnamed list"):
        case, named, left = await _two_archives(here)

        async def now():
            await _lapse(here, case)
            if step != "lock" and happens is _trim:
                return  # there is no row that it could trim
            await happens(here, case)
            states.append(await _whole(here, case))

        states = []
        here.steps[step] = now
        end = await _undo(here, case)
        if step == "lock":
            assert end.kind == "later"
            assert await _whole(here, case) == states[0]
            continue
        assert "it was undone" in end.reason, step
        assert named not in _stored(here, case), step
        # What no row named goes only under the gate: with the job, with a delete that
        # was seen, or later, which it says.
        assert (left in _stored(here, case)) == (happens is not _job), step
        seen = happens in (_delete, _gone) and step != "unnamed list"
        done = happens is _job or seen
        assert end.kind == ("undone" if done else "failed"), step


@pytest.mark.parametrize("step", BEFORE[1:])
async def test_no_writer_gets_in_while_the_row_is_locked(here, step):  # noqa: F811
    """A trim, a delete's mark and a turn all write the case's row, or lock it."""
    case, *_ = await _two_archives(here)
    refused = []

    async def write():
        quick = {"server_settings": {"lock_timeout": "100"}}
        args = {"timeout": 0} if here.db.kind == "sqlite" else quick
        engine = create_async_engine(here.db.owner, connect_args=args)
        update = (
            f"UPDATE cases SET title = title WHERE case_id = '{case}'"  # noqa: S608
        )
        try:
            await _World(engine).run(update)
        except Exception as error:  # noqa: BLE001
            refused.append(str(error))
        await engine.dispose()

    here.steps[step] = write
    assert (await _undo(here, case)).kind == "undone"
    assert "lock" in refused[0]


@on_sqlite
async def test_a_gate_that_lapses_under_the_lock_changes_nothing(here):  # noqa: F811
    case = await _marked(here)
    before = await _whole(here, case)

    async def lapse():
        await _lapse(here, case)

    here.steps["gate"] = lapse
    assert (await _undo(here, case)).kind == "later"
    assert await _whole(here, case) == before


# ----------------------------------------------------------------- failures


@on_sqlite
@pytest.mark.parametrize("step", BEFORE)
async def test_an_error_before_the_commit_changes_nothing(
    here, caplog, step  # noqa: F811
):
    case, *_ = await _two_archives(here)
    before = await _whole(here, case)

    async def fail():
        raise _refused()

    here.steps[step] = fail
    # At "gate" it is Redis that fails.
    if step == "gate":
        with pytest.raises(ArchivingStopped, match="Redis"):
            await _undo(here, case)
    else:
        assert (await _undo(here, case)).kind == "failed"
        assert f"The archiving of case {case} was not undone" in caplog.text
    assert await _whole(here, case) == before
    assert not await here.held(case)
    assert (await _undo(here, case)).kind == "undone"


async def test_a_commit_whose_answer_was_lost(here):  # noqa: F811
    """It landed: it is looked up, and the undo goes on."""
    case, *_ = await _two_archives(here)

    async def lost():
        raise _refused("server closed the connection")

    here.steps["committed"] = lost
    assert (await _undo(here, case)).kind == "undone"
    assert (_stored(here, case), await _rows(here, case)) == ({}, [])


@on_sqlite
@pytest.mark.parametrize("landed", [False, True])
async def test_a_commit_of_which_nothing_can_be_read(here, landed):  # noqa: F811
    """Nothing is removed, and the gate is not let go: the commit can still land."""
    case, *_ = await _two_archives(here)
    before = _stored(here, case)

    async def lost():
        async def down():
            raise _refused("the database is gone")

        here.steps["lock"] = down
        raise _refused("server closed the connection")

    here.steps["committed" if landed else "commit"] = lost
    with pytest.raises(ArchivingStopped, match="the database"):
        await _undo(here, case)
    assert _stored(here, case) == before and await here.held(case)
    assert (await _undo(here, case)).kind == "later"
    await _lapse(here, case)
    assert (await _undo(here, case)).kind == ("cleared" if landed else "undone")
    assert _stored(here, case) == {}


@on_sqlite
@pytest.mark.parametrize("broken", ["objects", "list", "one"])
async def test_what_storage_did_not_remove_is_said_until_it_is_gone(
    here, broken  # noqa: F811
):
    case, named, left = await _two_archives(here)

    async def breaks():  # its manifest was read by then
        here.backend.broken = {
            "objects": {CONTENT, TEXT, MANIFEST},
            "list": {"list"},
            "one": {left},
        }[broken]

    here.steps["committed"] = breaks
    end = await _undo(here, case)
    removed, may_be_left = {
        "objects": ("none", " ".join([named, left])),
        "list": (named, "not known"),
        "one": (named, left),
    }[broken]
    said = f"; archives removed: {removed}; may be left in storage: {may_be_left}"
    assert end[:2] == ("failed", "it was undone" + said)
    live = "SELECT archived_at FROM cases WHERE case_id = :c"
    assert await here.rows(live, c=case) == [(None,)]
    end = await _undo(here, case)
    assert end.kind == "failed" and end.reason.startswith("it is not archived")
    here.backend.broken = set()
    assert (await _undo(here, case)).kind == "cleared"
    assert _stored(here, case) == {}
    assert len(await _audits(here, case)) == 1


# ------------------------------------------- archives that an undo keeps

DIFFERS = "the case's content differs from it"


def _upload(here, case, enterprise=0):  # noqa: F811
    """Where the upload of the case is."""
    paths = _folder(here, case, enterprise).parent.rglob("*")
    (upload,) = (
        path
        for path in paths
        if path.is_file() and "archive" not in path.parts and path.suffix != ".json"
    )
    return upload


async def _kept(here, case):  # noqa: F811
    """Undo it, and have its archives kept: a message landed after the mark."""
    await _turn(here, case)
    ids = " ".join(sorted(id for id, _ in await _rows(here, case)))
    end = await _undo(here, case)
    assert end[:2] == ("failed", f"it was undone; archives kept: {ids} ({DIFFERS})")


@on_sqlite
@pytest.mark.parametrize("table", sorted(CASE_CONTENT["tables"]))
async def test_a_case_that_differs_in_any_table_keeps_its_archives(
    here, table  # noqa: F811
):
    """Rows of it that are not there, however that came about. None is in a list of
    signs: what is found equal alone loses its archive."""
    case = await _full(here, 0)
    ((archive, _),) = await _rows(here, case)
    change = f"DELETE FROM {table} WHERE {_of_case(table)}"  # noqa: S608
    if table == "cases":
        change = "UPDATE cases SET title = 'new' WHERE case_id = :c"
    await here.rows(change, c=case)
    before = await _whole(here, case)
    kept = f"archives kept: {archive} ({DIFFERS})"

    end = await _look(here, case)
    assert end.kind == "good"
    assert end.reason.endswith(f"an undo removes archives: none; {kept}")
    assert await _whole(here, case) == before
    assert (await _undo(here, case))[:2] == ("failed", f"it was undone; {kept}")

    rows, stored = await _whole(here, case)
    assert (stored, rows["case_archives"]) == (before[1], before[0]["case_archives"])
    live = "SELECT archived_at FROM cases WHERE case_id = :c"
    assert await here.rows(live, c=case) == [(None,)]
    ((*_, details, _),) = await _audits(here, case)
    said = json.loads(details)
    assert (said["archive_id"], said["archives_kept"]) == ("", DIFFERS)
    for table in before[0].keys() - {"cases", "user_audit_log"}:
        assert rows[table] == before[0][table]


@on_sqlite
async def test_what_may_change_in_an_archived_case_is_no_difference(
    here,  # noqa: F811
):
    """A driver's release, an unshare, a reassignment, and an upload that is lost."""
    case = await here.case()
    await _share(here, case)
    await _hand_off(here, case)
    assert (await here.run()).ends == {"archived": 1}
    await here.rows("DELETE FROM resource_shares WHERE resource_id = :c", c=case)
    ids = {"enterprise_id": here.enterprises[0], "user_id": str(uuid4())}
    await here.world.run(insert(_TABLES["users"]).values(here.world.row("users", ids)))
    moved = "UPDATE cases SET driver_id = NULL, user_id = :u, version = version + 1 "
    await here.rows(moved + "WHERE case_id = :c", u=ids["user_id"], c=case)
    _upload(here, case).unlink()
    assert (await _undo(here, case)).kind == "undone"
    assert (_stored(here, case), await _rows(here, case)) == ({}, [])


async def test_what_an_undo_kept_stays_named_and_in_storage(here):  # noqa: F811
    """Until the case is deleted: for the daily run, for a second undo, and for the
    undo of a later archiving, which removes the one archive that it compared."""
    case = await _marked(here)
    ((old, _),) = await _rows(here, case)
    await _kept(here, case)
    left, kept = _leftover(here, case), f"it is not archived; archives kept: {old}"
    assert (await _look(here, case))[:2] == ("cleared", kept)
    run = await here.run()
    assert (run.undone, run.failed) == ({"cleared": 1}, False)
    assert left not in _stored(here, case) and _stored(here, case) == {old: ALL}
    end = await _undo(here, case)
    assert end[:2] == ("cleared", f"{kept}; archives removed: none")

    here.now += 90 * DAY - INSTANT
    assert (await here.run()).due == 0
    here.now += INSTANT
    run = await here.run()
    assert (run.ends, run.wrong) == ({"archived": 1}, {})
    _, (new, _) = await _rows(here, case)
    would = f"an undo removes archives: {new}; archives kept: {old} (not compared)"
    assert (await _look(here, case)).reason.endswith(would)
    end = await _undo(here, case)
    said = f"it was undone; archives kept: {old} (not compared); "
    said += f"archives removed: {new}"
    assert end[:2] == ("undone", said)
    ids = [id for id, _ in await _rows(here, case)]
    assert (ids, _stored(here, case)) == ([old], {old: ALL})
    audits = sorted(await _audits(here, case), key=lambda row: str(row[-1]))
    assert json.loads(audits[-1][4])["archive_id"] == new

    gate, uploads = CaseDeleteGate(here.redis), AsyncMock(store_name="uploads")
    uploads.erase_case = here.files.erase_case
    service = CaseService(
        here.repository,
        delete_gate=gate,
        store_erasers=[uploads],
        deletion_records=RecordsInMemory(),
    )
    creator = here.creators[here.enterprises[0]]
    assert await service.hard_delete_case(case, creator) == "deleted"
    assert (_stored(here, case), await _rows(here, case)) == ({}, [])


async def test_an_archive_that_holds_what_the_case_lost_is_kept(
    here,  # noqa: F811
):
    """The case lost its messages, and the trim had it archived again as it was then.
    It is equal to that archive: the first one is the only copy of the messages."""
    case = await here.case(turns=[here.now - 101 * DAY])
    await here.run()
    ((first, _),) = await _rows(here, case)
    was = {p.name: p.read_bytes() for p in (_folder(here, case) / first).iterdir()}
    await here.rows("DELETE FROM case_messages WHERE case_id = :c", c=case)
    here.now += 60 * DAY
    run = await here.run(trim=True)
    assert (run.trims, run.checks["renewed"]) == ({"bad": 1}, 1)
    _, (second, _) = await _rows(here, case)
    would = f"removes archives: {second}; archives kept: {first} (not compared)"
    assert (await _look(here, case)).reason.endswith(would)

    end = await _undo(here, case)
    said = f"it was undone; archives kept: {first} (not compared); "
    assert end[:2] == ("undone", f"{said}archives removed: {second}")
    assert (await here.run()).undone == {"cleared": 1}
    assert [id for id, _ in await _rows(here, case)] == [first]
    assert _stored(here, case) == {first: ALL}
    async with get_db_session() as session:
        archive = await archive_that_counts(session, here.enterprises[0], case)
    content, _ = await read_archive(here.files, archive)
    (message,) = json.loads(content)["tables"]["case_messages"]
    assert message["content"] == SECRET
    now = {p.name: p.read_bytes() for p in (_folder(here, case) / first).iterdir()}
    assert now == was


@on_sqlite
async def test_an_archive_replaced_as_damaged_is_kept_by_an_undo(
    here, caplog  # noqa: F811
):
    """And is what the next archiving compares with. It cannot, and says so once."""
    case = await _marked(here)
    ((old, _),) = await _rows(here, case)
    _damage(_folder(here, case) / old / TEXT, "missing")
    assert (await _check(here, case)).kind == "renewed"
    _, (new, _) = await _rows(here, case)
    end = await _undo(here, case)
    said = f"it was undone; archives kept: {old} (not compared); archives removed: "
    assert end[:2] == ("undone", said + new)
    assert [id for id, _ in await _rows(here, case)] == [old]

    _damage(_folder(here, case) / old / MANIFEST, "content")
    here.now += 90 * DAY
    run = await here.run()
    assert run.wrong == {case: "archived, its uploads were not compared"}
    here.now += DAY
    assert not (await here.run()).wrong
    assert caplog.text.count(f"Uploads of case {case} were archived uncompared") == 1
    assert old in _stored(here, case)


@on_sqlite
@pytest.mark.parametrize("how", ["missing", "content", "storage"])
async def test_an_archive_that_cannot_be_read_is_kept(here, caplog, how):  # noqa: F811
    """The case can be archived again, which says what it could not compare."""
    case = await _marked(here)
    ((old, _),) = await _rows(here, case)
    why = f"archive {old}: {MANIFEST} {'missing' if how == 'missing' else 'differs'}"
    if how == "storage":
        here.backend.broken, why = {MANIFEST}, "storage did not give its manifest"
    else:
        _damage(_folder(here, case) / old / MANIFEST, how)
    before = _stored(here, case)
    said = f"it was undone; archives kept: {old} ({why})"
    assert (await _undo(here, case))[:2] == ("failed", said)
    here.backend.broken = set()
    assert (await here.run()).undone == {"cleared": 1}
    assert _stored(here, case) == before

    here.now += 90 * DAY
    run = await here.run()
    uncompared = f"Uploads of case {case} were archived uncompared"
    assert run.ends == {"archived": 1}
    if how == "storage":
        assert run.wrong == {} and uncompared not in caplog.text
    else:
        assert run.wrong == {case: "archived, its uploads were not compared"}
        assert uncompared in caplog.text
    assert (await _undo(here, case)).kind == "undone"
    assert _stored(here, case) == before


@on_sqlite
async def test_an_upload_altered_since_is_not_archived_beside_the_kept_archive(
    here, caplog  # noqa: F811
):
    case = await _marked(here)
    ((old, _),) = await _rows(here, case)
    await _kept(here, case)
    upload = _upload(here, case)
    was = upload.read_bytes()
    _damage(upload, "content")
    ((file_id,),) = await here.rows(
        "SELECT file_id FROM uploaded_files WHERE case_id = :c", c=case
    )
    here.now += 90 * DAY
    for _ in range(2):
        here.now += DAY
        run = await here.run()
        assert run.wrong == {case: f"refused, uploads that differ: {file_id}"}
        assert (run.ends, run.failed) == ({"refused": 1}, True)
        assert _stored(here, case) == {old: ALL}
    upload.write_bytes(was)
    run = await here.run()
    assert (run.ends, run.wrong) == ({"archived": 1}, {})
    assert "uncompared" not in caplog.text and old in _stored(here, case)


@on_sqlite
@pytest.mark.parametrize("landed", [False, True])
async def test_a_lost_answer_to_an_undo_that_keeps_is_not_guessed(
    here, landed  # noqa: F811
):
    """No row that is gone says that it was committed, though the database answers."""
    case = await _marked(here)
    await _turn(here, case)
    before = _stored(here, case)

    async def lost():
        raise _refused("server closed the connection")

    here.steps["committed" if landed else "commit"] = lost
    with pytest.raises(ArchivingStopped, match="the database"):
        await _undo(here, case)
    assert await here.held(case) and _stored(here, case) == before
    assert len(await _rows(here, case)) == 1
    await _lapse(here, case)
    assert (await _look(here, case)).kind == ("cleared" if landed else "good")
    assert _stored(here, case) == before


@on_sqlite
async def test_an_archive_written_since_the_manifest_was_read_is_left(
    here,  # noqa: F811
):
    case = await _marked(here)
    rows = []

    async def renewed():
        await _archive_of_what_is_there(here, case)
        rows.append(await _whole(here, case))

    here.steps["lock"] = renewed
    assert (await _undo(here, case)).kind == "later"
    assert [await _whole(here, case)] == rows
    assert (await _undo(here, case)).kind == "undone"


@pytest.mark.parametrize("db", [_POSTGRESQL], indirect=True)
async def test_a_row_of_the_case_that_another_holds_is_not_waited_for(
    here,  # noqa: F811
):
    case = await here.case(turns=[here.now - 101 * DAY])
    await here.run()
    before = await _whole(here, case)
    async with here.world.engine.begin() as conn:
        held = select(_TABLES["case_messages"].c.message_id)
        of_it = _TABLES["case_messages"].c.case_id == case
        assert (await conn.execute(held.where(of_it).with_for_update())).all()
        assert (await _look(here, case)).kind == "later"
        assert (await _undo(here, case)).kind == "later"
    assert await _whole(here, case) == before
    assert (await _undo(here, case)).kind == "undone"


async def test_the_orphan_sweep_passes_over_what_a_kept_archive_names(
    here, monkeypatch  # noqa: F811
):
    """On PostgreSQL as the sweep's own role: a role that row security applies to
    would not see the rows, and the sweep would take the uploads without a word."""
    cases = [await _marked(here, enterprise=n) for n in (0, 1)]
    live, stray = await here.case(DAY), await here.case(DAY)
    for n, case in enumerate(cases):
        await here.rows("UPDATE cases SET title = 'new' WHERE case_id = :c", c=case)
        assert (await _undo(here, case, enterprise=n)).kind == "failed"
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


# ------------------------------------------------------------- the daily run


async def test_the_daily_run_removes_what_an_undo_left(here):  # noqa: F811
    """For 30 days, each case bound to its own enterprise. A run that leaves one
    fails: after the 30 days none looks at it again."""
    cases = [await _marked(here, enterprise=n) for n in (0, 1)]
    for n, case in enumerate(cases):
        assert (await _undo(here, case, enterprise=n)).kind == "undone"
    here.now += 30 * DAY
    mine, theirs = [_folder_of(here, case, n) for n, case in enumerate(cases)]

    run = await here.run(max_seconds=0)
    assert (run.undone, run.failed) == ({"left": 2}, True)
    said = ", what an undo left of it was not removed"
    assert run.wrong == {case: f"left{said}" for case in cases}
    here.backend.broken = {cases[0]}
    run = await here.run()
    assert (run.undone, run.failed, run.stopped) == (
        {"cleared": 1, "failed": 1},
        True,
        "",
    )
    assert list(run.wrong) == [cases[0]]
    assert mine.exists() and not theirs.exists()
    here.backend.broken = set()
    lease = await hold_case(here.redis, (here.enterprises[0], cases[0]))
    run = await here.run()
    assert (run.undone, run.failed) == ({"later": 1, "cleared": 1}, True)
    assert run.wrong == {cases[0]: f"later{said}"}
    await lease.release()

    here.now += INSTANT
    assert (await here.run()).undone == {}
    here.now -= INSTANT
    assert not (await here.run(None)).failed  # without a start date too
    assert not mine.exists()


@on_sqlite
async def test_neither_the_archiving_nor_the_checks_take_its_time(
    here,  # noqa: F811
):
    """The time of this run ends with the first case that it archives."""
    case = await _marked(here)
    await _undo(here, case)
    left = _folder_of(here, case, 0)
    await _marked(here)  # one to check
    await here.case()  # one that is due
    here.steps.seen.clear()
    run = await here.run(timer=lambda: 9999 if "mark" in here.steps.seen else 0)
    assert (run.undone, run.ends) == ({"cleared": 1}, {"archived": 1})
    assert run.checks == {"left": 2} and not left.exists()


def _folder_of(here, case, enterprise):  # noqa: F811
    """An object of an archive that an undo left of the case."""
    folder = here.backend.storage_root / here.enterprises[enterprise] / case
    path = folder / "archive" / "0b9f1f0e-6a5c-4c83-9d0e-2f3a4b5c6d7e" / TEXT
    path.parent.mkdir(parents=True)
    path.write_text("left")
    return path
