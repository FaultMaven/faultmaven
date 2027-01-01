"""``fm-undo-case-archiving`` makes an archived case the live case it was, or changes
nothing, and the daily run removes what it left (#3576).

The databases, the storage, the gate and the steps are those of
``test_archive_cases_3576.py``.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from faultmaven.config.tenant_context import set_current_enterprise_id
from faultmaven.exceptions import CaseRecordError
from faultmaven.infrastructure.concurrency.inflight import (
    CaseArchiveInProgress,
    hold_case,
)
from faultmaven.modules.case.contracts import (
    ArchivingStopped,
    MessageRowKind,
    append_message_row,
)
from faultmaven.modules.case.domain.services.archiving_undo import ArchivingUndo
from faultmaven.modules.case.domain.services.case_service import CaseService
from faultmaven.modules.case.infrastructure.archiving.archive import (
    CONTENT,
    MANIFEST,
    TEXT,
)
from tests.integration.test_archive_cases_3576 import (
    ARCHIVED,
    DAY,
    INSTANT,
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
    _lapse,
    _leftover,
    _marked,
    _rows,
    _stored,
    _trim,
)
from tests.integration.test_deletion_mark_triggers import _TABLES, _World
from tests.integration.test_deletion_records import db  # noqa: F401 - a fixture

pytestmark = [pytest.mark.integration]


async def _undo(here, case, archiver=None, enterprise=0):  # noqa: F811
    set_current_enterprise_id(here.enterprises[enterprise])
    undo = ArchivingUndo(archiver or here.archiver).undo
    return await undo(case, here.enterprises[enterprise], "tester@host")


async def _look(here, case):  # noqa: F811
    set_current_enterprise_id(here.enterprises[0])
    return await ArchivingUndo(here.archiver).look(case, here.enterprises[0])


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
    assert end == ("undone", f"it was undone; archives removed: {removed}")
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


async def test_who_undid_it_is_recorded(here):  # noqa: F811
    case = await _marked(here)
    ids = [id for id, _ in await _rows(here, case)]
    marked_at, here.now = here.now, here.now + DAY
    await _undo(here, case)
    ((user, enterprise, kind, success, details, at),) = await _audits(here, case)
    assert (user, enterprise, bool(success)) == (None, here.enterprises[0], True)
    assert (kind, _time(at)) == ("case_archiving_undone", here.now)
    assert json.loads(details) == {
        "archive_ids": ids,
        "archived_at": str(marked_at),
        "tool": "fm-undo-case-archiving",
        "actor": "tester@host",
    }


async def test_a_look_says_since_when_and_until_when_and_writes_nothing(
    here,  # noqa: F811
):
    case, _ = await _bad(here)
    marked_at, here.now = here.now, here.now + DAY
    assert (await _check(here, case)).kind == "renewed"  # its 60 days start again
    before, ids = await _whole(here, case), {id for id, _ in await _rows(here, case)}
    end = await _look(here, case)
    until = here.now + 60 * DAY
    said = f"archived {marked_at}, can be trimmed from {until}, archives: "
    assert end == ("good", said + " ".join(sorted(ids))) and len(ids) == 2
    assert await _whole(here, case) == before
    live = await here.case()
    assert await _look(here, live) == ("cleared", "it is not archived")


# ------------------------------------------------------------------- refusals


async def _no_row(here, case):  # noqa: F811
    await here.rows("DELETE FROM case_archives WHERE case_id = :c", c=case)


async def _elsewhere(here, case):  # noqa: F811
    move = "UPDATE {} SET enterprise_id = :e WHERE case_id = :c"
    for name in ("case_archives", "uploaded_files", "cases"):
        await here.rows(move.format(name), e=here.enterprises[1], c=case)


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

#: The steps of the undo of a case, up to the commit and from it on.
BEFORE = ["lock", "gate", "case", "unmark", "unname", "audit", "commit"]
AFTER = ["committed", "remove", "unnamed lock", "unnamed case", "unnamed list"]
AFTER += ["unnamed gate", "unnamed remove"]


async def _two_archives(here):  # noqa: F811
    """An archived case with an archive that a row names, and one that none does."""
    case = await _marked(here)
    ((named, _),) = await _rows(here, case)
    return case, named, _leftover(here, case)


async def test_the_steps_are_these_and_a_turn_is_refused_at_each(here):  # noqa: F811
    case, *_ = await _two_archives(here)
    here.steps.seen.clear()
    await _undo(here, case)
    assert list(dict.fromkeys(here.steps.seen)) == [*BEFORE, *AFTER]

    for step in (*BEFORE, *AFTER):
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


async def test_a_gate_that_lapses_under_the_lock_changes_nothing(here):  # noqa: F811
    case = await _marked(here)
    before = await _whole(here, case)

    async def lapse():
        await _lapse(here, case)

    here.steps["gate"] = lapse
    assert (await _undo(here, case)).kind == "later"
    assert await _whole(here, case) == before


# ----------------------------------------------------------------- failures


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


@pytest.mark.parametrize("broken", ["objects", "list", "one"])
async def test_what_storage_did_not_remove_is_said_until_it_is_gone(
    here, broken  # noqa: F811
):
    case, named, left = await _two_archives(here)
    here.backend.broken = {
        "objects": {CONTENT, TEXT, MANIFEST},
        "list": {"list"},
        "one": {left},
    }[broken]
    end = await _undo(here, case)
    removed, may_be_left = {
        "objects": ("none", " ".join([named, left])),
        "list": (named, "not known"),
        "one": (named, left),
    }[broken]
    said = f"; archives removed: {removed}; may be left in storage: {may_be_left}"
    assert end == ("failed", "it was undone" + said)
    live = "SELECT archived_at FROM cases WHERE case_id = :c"
    assert await here.rows(live, c=case) == [(None,)]
    end = await _undo(here, case)
    assert end.kind == "failed" and end.reason.startswith("it is not archived")
    here.backend.broken = set()
    assert (await _undo(here, case)).kind == "cleared"
    assert _stored(here, case) == {}
    assert len(await _audits(here, case)) == 1


# ------------------------------------------------------------- the daily run


async def test_the_daily_run_removes_what_an_undo_left(here):  # noqa: F811
    """For 30 days, each case bound to its own enterprise, in the time that is left."""
    cases = [await _marked(here, enterprise=n) for n in (0, 1)]
    for n, case in enumerate(cases):
        assert (await _undo(here, case, enterprise=n)).kind == "undone"
    here.now += 30 * DAY
    mine, theirs = [_folder_of(here, case, n) for n, case in enumerate(cases)]

    run = await here.run(max_seconds=0)
    assert (run.undone, run.failed) == ({"left": 2}, False)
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
    assert (await here.run()).undone == {"later": 1, "cleared": 1}
    await lease.release()

    here.now += INSTANT
    assert (await here.run()).undone == {}
    here.now -= INSTANT
    assert not (await here.run(None)).failed  # without a start date too
    assert not mine.exists()


def _folder_of(here, case, enterprise):  # noqa: F811
    """An object of an archive that an undo left of the case."""
    folder = here.backend.storage_root / here.enterprises[enterprise] / case
    path = folder / "archive" / "0b9f1f0e-6a5c-4c83-9d0e-2f3a4b5c6d7e" / TEXT
    path.parent.mkdir(parents=True)
    path.write_text("left")
    return path
