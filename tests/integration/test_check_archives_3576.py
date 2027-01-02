"""``fm-archive-cases`` checks the archives of the marked cases, writes a new one for
a case that needs it, and removes what no row names (#3576).

The databases, the storage, the gate and the steps are those of
``test_archive_cases_3576.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import shutil
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import insert

from faultmaven.config.tenant_context import set_current_enterprise_id
from faultmaven.infrastructure.concurrency.inflight import (
    CaseArchiveInProgress,
    hold_case,
    tombstone_key,
)
from faultmaven.modules.case.domain.services import case_archiving
from faultmaven.modules.case.domain.services.case_archiving import _Later
from faultmaven.modules.case.infrastructure.archiving.archive import (
    CONTENT,
    MANIFEST,
    TEXT,
    Archive,
    verify_archive,
)
from tests.integration.test_archive_cases_3576 import (
    DAY,
    INSTANT,
    NOW,
    _alone,
    _delete,
    _erasure,
    _gone,
    _Redis,
    _refused,
    _time,
    here,  # noqa: F401 - a fixture
)
from tests.integration.test_deletion_mark_triggers import _TABLES
from tests.integration.test_deletion_records import db  # noqa: F401 - a fixture

pytestmark = [pytest.mark.integration]

ALL = sorted([CONTENT, MANIFEST, TEXT])


async def _marked(here, trimmed=False, checked=None, **of_it):  # noqa: F811
    """A case that the job archived, its id."""
    case, at = await here.case(**of_it), of_it.get("enterprise", 0)
    bound = here.enterprises[at]
    set_current_enterprise_id(bound)
    end = await here.archiver.archive(
        case, bound, here.now.date() - DAY, accept_missing=False
    )
    set_current_enterprise_id(here.db.enterprise)
    assert end.kind == "archived"
    if trimmed:
        await _trim(here, case)
    check = "UPDATE case_archives SET checked_at = :n WHERE case_id = :c"
    await here.rows(check, n=checked, c=case)
    return case


async def _trim(here, case):  # noqa: F811
    trim = "UPDATE case_archives SET trimmed_at = :n WHERE case_id = :c"
    await here.rows(trim, n=here.now, c=case)


async def _undo(here, case):  # noqa: F811
    await here.rows("DELETE FROM case_archives WHERE case_id = :c", c=case)
    undo = "UPDATE cases SET archived_at = NULL, archive_undone_at = :n, "
    await here.rows(undo + "version = version + 1 WHERE case_id = :c", n=NOW, c=case)


def _folder(here, case, enterprise=0):  # noqa: F811
    return here.backend.storage_root / here.enterprises[enterprise] / case / "archive"


#: Said of a new archive that took the uploads as they are.
NOT_COMPARED = "; its uploads were not compared"


def _stored(here, case):  # noqa: F811
    """The names of the objects of each archive in storage, by its id."""
    found = {}
    for path in _folder(here, case).rglob("*"):
        if path.is_file():
            found.setdefault(path.parent.name, []).append(path.name)
    return {id: sorted(names) for id, names in found.items()}


async def _rows(here, case):  # noqa: F811
    """Each archive's id and when it was checked, the newest last."""
    of_it = "SELECT archive_id, checked_at FROM case_archives WHERE case_id = :c "
    rows = await here.rows(of_it + "ORDER BY written_at, archive_id", c=case)
    return [(id, at and _time(at)) for id, at in rows]


async def _is_good(here, case):  # noqa: F811
    """The archive that counts, whole, uploads included."""
    of_it = "SELECT archive_id, manifest_hash FROM case_archives WHERE case_id = :c "
    rows = await here.rows(of_it + "ORDER BY written_at DESC, archive_id DESC", c=case)
    archive = Archive(rows[0][0], here.enterprises[0], case, rows[0][1], NOW)
    check = await verify_archive(here.files, archive)
    return not (check.own or check.uploads)


async def _all_else(here, case):  # noqa: F811
    """Every row of the case but those of its archives, and its uploads."""
    rows = []
    for name in ("cases", "uploaded_files", "case_messages"):
        columns = ", ".join(c.name for c in _TABLES[name].columns)
        query = f"SELECT {columns} FROM {name} WHERE case_id = :c"  # noqa: S608
        rows.append(await here.rows(query, c=case))
    files = _folder(here, case).parent.rglob("*")
    return rows, sorted(p for p in files if p.is_file() and "archive" not in p.parts)


def _damage(path, how):
    if how == "missing":
        path.unlink()
    elif how == "size":
        path.write_bytes(path.read_bytes() + b" ")
    else:
        path.write_bytes(path.read_bytes()[::-1])


async def _check(here, case, archiver=None, renew=True):  # noqa: F811
    set_current_enterprise_id(here.enterprises[0])
    check = (archiver or here.archiver).check
    return await check(case, here.enterprises[0], renew=renew, accept_missing=False)


# ------------------------------------------------------------- what is good


@pytest.mark.parametrize("trimmed", [False, True])
async def test_a_good_archive_is_read_as_its_kind_needs_and_gets_the_time(
    here, trimmed  # noqa: F811
):
    case = await _marked(here, trimmed)
    before, here.now = await _all_else(here, case), NOW + DAY
    here.steps.seen.clear()
    run = await here.run()
    assert (dict(run.checks), run.failed, run.wrong) == ({"good": 1}, False, {})
    read = {step for step in here.steps.seen if step.startswith(("read ", "upload"))}
    assert read == {f"read {name}" for name in (ALL if trimmed else [MANIFEST])}
    ((_, checked),) = await _rows(here, case)
    assert checked == here.now
    assert await _all_else(here, case) == before
    assert not await here.held(case)


async def test_a_trim_that_lands_in_a_check_leaves_it_unchecked(here):  # noqa: F811
    """Its content and its text were not read."""
    case = await _marked(here)

    async def trim():
        await _trim(here, case)

    here.steps["checked"] = trim
    assert (await _check(here, case)).kind == "later"
    assert [at for _, at in await _rows(here, case)] == [None]


async def test_a_case_that_was_undone_since_the_list_was_read(here):  # noqa: F811
    case = await _marked(here)
    await _undo(here, case)
    assert (await _check(here, case, renew=False)).kind == "later"


@pytest.mark.parametrize("how", ["missing", "size", "content"])
@pytest.mark.parametrize("name", ALL)
async def test_an_untrimmed_case_gets_a_new_archive(here, name, how):  # noqa: F811
    case = await _marked(here, checked=NOW)
    ((old, _),) = await _rows(here, case)
    _damage(_folder(here, case) / old / name, how)
    before, here.now = await _all_else(here, case), NOW + DAY

    run = await here.run()

    if how == "content" and name != MANIFEST:  # its size is right, and is all it asks
        assert (dict(run.checks), run.failed) == ({"good": 1}, False)
        return
    assert (run.checks["renewed"], run.failed) == (1, True)
    what = f"{name} {'missing' if how == 'missing' else 'differs'}"
    what += NOT_COMPARED if name == MANIFEST else ""
    assert run.wrong == {
        case: f"its archive was not good and a new one was written, {what}"
    }
    assert await _all_else(here, case) == before
    # The old row stays, and the newest counts, from now on.
    ids = [id for id, _ in await _rows(here, case)]
    assert ids[0] == old and len(ids) == 2 and await _is_good(here, case)
    written = "SELECT written_at FROM case_archives WHERE archive_id = :a"
    assert _time((await here.rows(written, a=ids[1]))[0][0]) == here.now
    set_current_enterprise_id(here.enterprises[0])
    ((checked, since, *_),) = await here.archiver.marked_cases(here.enterprises[0])
    assert (checked, since) == (False, here.now)
    run = await here.run()
    assert (dict(run.checks), run.failed) == ({"good": 1}, False)


@pytest.mark.parametrize("how", ["missing", "size", "content"])
@pytest.mark.parametrize("name", ALL)
async def test_a_trimmed_case_is_reported_until_it_is_good(
    here, name, how
):  # noqa: F811
    case = await _marked(here, trimmed=True)
    rows = await _rows(here, case)
    path = _folder(here, case) / rows[0][0] / name
    kept = path.read_bytes()
    _damage(path, how)
    stored = _stored(here, case)
    what = f"{name} {'missing' if how == 'missing' else 'differs'}"
    for _ in range(2):
        run = await here.run()
        assert (dict(run.checks), run.failed) == ({"damaged": 1}, True)
        assert run.wrong == {case: f"its archive, the only copy, is not good, {what}"}
        assert (await _rows(here, case), _stored(here, case)) == (rows, stored)
    path.write_bytes(kept)
    run = await here.run()
    assert (dict(run.checks), run.failed) == ({"good": 1}, False)


@pytest.mark.parametrize("trimmed", [False, True])
async def test_a_manifest_that_cannot_be_used_is_not_good(
    here, trimmed, caplog  # noqa: F811
):
    """Its hash is right, and its format is none that this program knows."""
    case = await _marked(here, trimmed)
    path = _folder(here, case) / (await _rows(here, case))[0][0] / MANIFEST
    path.write_text(json.dumps(json.loads(path.read_text()) | {"format": 2}))
    given = {"h": hashlib.sha256(path.read_bytes()).hexdigest(), "c": case}
    await here.rows(
        "UPDATE case_archives SET manifest_hash = :h WHERE case_id = :c", **given
    )
    run = await here.run()
    assert run.checks["damaged" if trimmed else "renewed"] == 1
    said = "an unknown format" + ("" if trimmed else NOT_COMPARED)
    assert run.wrong[case].endswith(said)
    assert (
        f"Uploads of case {case} were archived uncompared" in caplog.text
    ) != trimmed


@pytest.mark.parametrize("db", ["sqlite"], indirect=True)
async def test_a_manifest_that_storage_fails_to_give_is_no_useless_one(
    here,  # noqa: F811
):
    """Of the reads, the third is for the uploads: no new archive takes the altered
    one because what was archived could not be read."""
    case, reads = await _marked(here), itertools.count(1)
    query = "SELECT storage_ref FROM uploaded_files WHERE case_id = :c"
    upload = here.backend.storage_root / (await here.rows(query, c=case))[0][0]
    _damage(upload, "content")
    _damage(_folder(here, case) / (await _rows(here, case))[0][0] / TEXT, "missing")

    async def read():
        here.steps[f"read {MANIFEST}"] = read
        if next(reads) == 3:
            raise ConnectionError("s3://secret-host")

    here.steps[f"read {MANIFEST}"] = read
    run = await here.run()
    said = f"its archive is not good, {TEXT} missing; failed, a storage error"
    assert (run.wrong, next(reads)) == ({case: said}, 4)
    assert len(await _rows(here, case)) == len(_stored(here, case)) == 1


@pytest.mark.parametrize("db", ["sqlite"], indirect=True)
async def test_a_manifest_without_an_upload_was_compared(here, caplog):  # noqa: F811
    case = await _marked(here, upload=False)
    _damage(_folder(here, case) / (await _rows(here, case))[0][0] / TEXT, "missing")
    run = await here.run()
    said = f"its archive was not good and a new one was written, {TEXT} missing"
    assert run.wrong == {case: said} and "uncompared" not in caplog.text


async def test_a_marked_case_without_a_row_loses_nothing(here):  # noqa: F811
    """What a database that lost the row leaves. It is reported, as it gets a new
    archive. What no row names then stays until the next new one."""
    case = await _marked(here)
    ((old, _),) = await _rows(here, case)
    await here.rows("DELETE FROM case_archives WHERE case_id = :c", c=case)
    run = await here.run()
    said = "its archive was not good and a new one was written, it has none"
    assert (run.wrong, run.failed) == ({case: said + NOT_COMPARED}, True)
    ((new, _),) = await _rows(here, case)
    assert _stored(here, case) == {old: ALL, new: ALL}
    assert not (await here.run()).failed
    assert set(_stored(here, case)) == {old, new}

    _damage(_folder(here, case) / new / TEXT, "size")
    assert (await here.run()).checks["renewed"] == 1
    assert set(_stored(here, case)) == {id for id, _ in await _rows(here, case)}
    assert old not in _stored(here, case)


async def test_a_row_of_another_enterprise_does_not_count(here):  # noqa: F811
    """Row security hides it, so nothing is removed: SQLite reads it, and it names."""
    case = await _marked(here)
    ((old, _),) = await _rows(here, case)
    move = "UPDATE case_archives SET enterprise_id = :e WHERE case_id = :c"
    await here.rows(move, e=here.enterprises[1], c=case)
    run = await here.run()
    assert run.checks["renewed"] == 1
    assert run.wrong[case].endswith(NOT_COMPARED)
    assert len(_stored(here, case)) == 2 and old in _stored(here, case)
    assert await _is_good(here, case)


async def test_a_case_whose_objects_a_failed_delete_cleared(here, caplog):  # noqa: F811
    """It is marked and has a row. Its upload is gone too, so it is refused, every
    day, until an operator accepts that."""
    case = await _marked(here)
    ((file_id,),) = await here.rows(
        "SELECT file_id FROM uploaded_files WHERE case_id = :c", c=case
    )
    shutil.rmtree(_folder(here, case).parent)
    for _ in range(2):
        run = await here.run()
        lost = f"its archive is not good, {MANIFEST} missing; "
        lost += f"refused, uploads that are not in storage: {file_id}"
        assert (run.wrong, run.failed) == ({case: lost}, True)
        assert (_stored(here, case), len(await _rows(here, case))) == ({}, 1)
    assert "archived uncompared" not in caplog.text  # nothing was archived yet
    run = await here.run(only=case, accept_missing=True)
    assert (run.checks["renewed"], run.failed) == (1, True)
    assert not (await here.run()).failed


# --------------------------------------------------------- the order, and the time


def _ticks(checks):
    """A timer and the seconds after which so many checks were begun."""
    return {"timer": itertools.count().__next__, "max_seconds": checks + 0.5}


async def test_the_one_checked_longest_ago_is_first_over_all_enterprises(
    here,  # noqa: F811
):
    days = (3, 5, None, 2, 4, 6)  # the third was never checked
    cases = {
        day: await _marked(here, checked=day and NOW - day * DAY, enterprise=n % 2)
        for n, day in enumerate(days)
    }
    run = await here.run(**_ticks(4))
    assert (dict(run.checks), run.failed) == ({"good": 4, "left": 2}, False)
    assert run.oldest_unchecked == NOW - 3 * DAY
    seen = {day: (await _rows(here, case))[0][1] for day, case in cases.items()}
    assert {day for day, at in seen.items() if at == NOW} == {None, 6, 5, 4}


async def test_an_archive_not_checked_for_seven_days_fails_the_run(here):  # noqa: F811
    await _marked(here, checked=NOW - 7 * DAY)
    assert not (await here.run(max_seconds=0)).failed
    here.now += INSTANT
    run = await here.run(max_seconds=0)
    assert (run.failed, run.wrong, dict(run.checks)) == (True, {}, {"left": 1})
    assert not (await here.run()).failed


async def test_no_upload_is_read_before_every_other_case_was_looked_at(
    here,  # noqa: F811
):
    """The case that fails was checked longest ago every day."""
    bad = await _marked(here, checked=NOW - 3 * DAY)
    for _ in range(2):
        await _marked(here, checked=NOW - DAY)
    _damage(_folder(here, bad) / (await _rows(here, bad))[0][0] / TEXT, "missing")
    run = await here.run(**_ticks(3))
    assert (run.checks["good"], run.checks["left"], run.failed) == (2, 1, True)
    assert run.wrong == {bad: f"its archive is not good, {TEXT} missing"}
    here.steps.seen.clear()
    assert (await here.run()).checks["renewed"] == 1
    seen = here.steps.seen
    last = len(seen) - seen[::-1].index("checked")
    assert seen.count("checked") == 2 and seen.index("upload") > last


async def test_it_checks_without_a_start_date_too(here):  # noqa: F811
    case = await _marked(here)
    _damage(_folder(here, case) / (await _rows(here, case))[0][0] / TEXT, "size")
    run = await here.run(None)
    assert (run.counting, run.checks["renewed"], run.failed) == (True, 1, True)
    assert await _is_good(here, case)


# ------------------------------------------------------------------ failures


async def test_failing_cases_keep_no_other_from_its_turn(here):  # noqa: F811
    """However many there are, due or marked, and wherever they stand in the order:
    at both ends, and in front of the others that need a new archive."""
    order = "fail good lost lost lost new good new fail fail".split()
    cases = [await _marked(here, checked=NOW - (20 - n) * DAY) for n in range(10)]
    of = {
        kind: [c for c, k in zip(cases, order, strict=True) if k == kind]
        for kind in order
    }
    for case in of["lost"] + of["new"]:
        _damage(_folder(here, case) / (await _rows(here, case))[0][0] / TEXT, "size")
    due = [await here.case() for _ in range(3)]
    # Of "lost" and the due ones only the uploads cannot be read.
    here.backend.broken = {*of["fail"], *(f"{c}/2" for c in of["lost"] + due)}
    run = await here.run()
    assert (dict(run.ends), run.stopped) == ({"failed": 3}, "")
    assert dict(run.checks) == {"failed": 6, "good": 2, "bad": 5, "renewed": 2}
    bad, failed = f"its archive is not good, {TEXT} differs", "failed, a storage error"
    new = f"its archive was not good and a new one was written, {TEXT} differs"
    assert run.wrong == (
        dict.fromkeys(due + of["fail"], failed)
        | dict.fromkeys(of["lost"], f"{bad}; {failed}")
        | dict.fromkeys(of["new"], new)
    )
    here.backend.broken = set()
    for case, kind in zip(cases, order, strict=True):
        rows = 2 if kind == "new" else 1  # an error is never a missing object
        assert len(await _rows(here, case)) == len(_stored(here, case)) == rows


@pytest.mark.parametrize("trimmed", [False, True])
@pytest.mark.parametrize(
    "damaged, unread",
    [(TEXT, CONTENT), (CONTENT, TEXT), (None, CONTENT), (None, f"{CONTENT} {TEXT}")],
)
async def test_an_object_that_is_not_read_hides_no_damage(
    here, trimmed, damaged, unread, caplog  # noqa: F811
):
    """Whichever is first. Without damage it is an error, and nothing is written."""
    case = await _marked(here, trimmed)
    ((old, _),) = await _rows(here, case)
    if damaged:
        _damage(_folder(here, case) / old / damaged, "missing")
    here.backend.broken = {f"{old}/{name}" for name in unread.split()}
    run = await here.run()
    what = f"{damaged} missing, {unread} not read"
    if damaged == CONTENT:
        what = f"{unread} not read, {damaged} missing"
    if not damaged:
        ends, said = {"failed": 1}, "failed, a storage error"
    elif trimmed:
        said = f"its archive, the only copy, is not good, {what}"
        ends = {"damaged": 1}
    else:
        said = f"its archive was not good and a new one was written, {what}"
        ends = {"bad": 1, "renewed": 1}
    assert (dict(run.checks), run.wrong) == (ends, {case: said})
    assert (run.stopped, run.failed) == ("", True)
    assert len(await _rows(here, case)) == (2 if "renewed" in ends else 1)
    assert "secret-host" not in caplog.text and old not in caplog.text


@pytest.mark.parametrize("trimmed", [False, True])
async def test_a_cancel_in_the_look_is_no_object_that_is_not_read(
    here, trimmed  # noqa: F811
):
    """It comes at the second object, with the damage of the first one found."""
    case = await _marked(here, trimmed)
    rows = await _rows(here, case)
    _damage(_folder(here, case) / rows[0][0] / TEXT, "missing")

    async def stop():
        run.cancel()
        await asyncio.sleep(0)

    here.steps[f"{'read' if trimmed else 'size'} {CONTENT}"] = stop
    run = asyncio.create_task(here.run())
    with pytest.raises(asyncio.CancelledError):
        await run
    assert not await here.held(case)
    assert await _rows(here, case) == rows


@pytest.mark.parametrize("database_too", [False, True])
@pytest.mark.parametrize("marked", [False, True])
async def test_storage_that_is_gone_ends_the_run_at_the_first_case(
    here, marked, database_too  # noqa: F811
):
    """The database is asked first, so it is named when both have failed."""
    cases = [await (_marked(here) if marked else here.case()) for _ in range(2)]
    root = here.backend.storage_root
    away = root.rename(root.with_name("away"))

    async def down():
        raise _refused("the database is gone")

    if database_too:
        here.steps["answer"] = down
    run = await here.run()
    away.rename(root)
    store = "the database" if database_too else "the file storage"
    assert (run.stopped, run.failed) == (store, True)
    assert list(run.wrong.values()) == ["the run ended at this case"]
    assert not run.ends and not run.checks
    for case in cases:
        assert await _is_good(here, case) if marked else not await _rows(here, case)


@pytest.mark.parametrize("marked", [False, True])
@pytest.mark.parametrize("what", ["list", "remove"])
async def test_what_storage_will_not_remove_does_not_stop_the_case(
    here, marked, what, caplog  # noqa: F811
):
    case = (await _bad(here))[0] if marked else await here.case()
    named = {id for id, _ in await _rows(here, case)}
    for id in set(_stored(here, case)) - named:
        shutil.rmtree(_folder(here, case) / id)
    left = sorted([_leftover(here, case), _leftover(here, case)])
    here.backend.broken = {"list" if what == "list" else left[0]}
    run = await here.run()
    assert run.ends["archived"] + run.checks["renewed"] == 1 and not run.stopped
    assert await _is_good(here, case)
    rows = {id for id, _ in await _rows(here, case)}
    stays = left if what == "list" else left[:1]  # the other one is still removed
    assert set(_stored(here, case)) == rows | set(stays)
    lines = [r for r in caplog.records if r.name == case_archiving.__name__]
    said = {
        "list": f"The archives of case {case} could not be listed",
        "remove": f"Archive {left[0]} of case {case}, which no row names, may be left",
    }
    assert [(line.getMessage(), line.exc_info) for line in lines] == [
        (said[what], None)
    ]


@pytest.mark.parametrize(
    "then", ["in use", "storage goes", "the run ends before", "the run ends at it"]
)
async def test_a_bad_archive_is_named_from_the_first_look_on(here, then):  # noqa: F811
    bad = await _marked(here, checked=NOW - 2 * DAY)
    other = await _marked(here, checked=NOW - DAY)
    _damage(_folder(here, bad) / (await _rows(here, bad))[0][0] / TEXT, "missing")
    said, leases = f"its archive is not good, {TEXT} missing", []

    async def use():
        leases.append(await hold_case(here.redis, (here.enterprises[0], bad)))

    async def down():
        here.steps["answer"] = down
        raise _refused("the database is gone")

    async def storage_goes():
        here.backend.broken = {""}

    async def first_look():
        here.steps["case"] = down

    if then == "in use":
        here.steps["checked"] = use
        ends, wrong = {"bad": 1, "good": 1, "later": 1}, {bad: said}
    elif then == "storage goes":  # in the look, with the damage found
        here.steps[f"size {CONTENT}"] = storage_goes
        said = f"{said}, {CONTENT} not read"
        ends, wrong = {"bad": 1}, {bad: said, other: "the run ended at this case"}
    elif then == "the run ends before":
        here.steps["case"] = first_look
        ends, wrong = {"bad": 1}, {bad: said, other: "the run ended at this case"}
    else:
        here.steps["unnamed lock"] = down
        ends = {"bad": 1, "good": 1}
        wrong = {bad: f"{said}; the run ended at this case"}
    run = await here.run()
    assert (dict(run.checks), run.wrong, run.failed) == (ends, wrong, True)
    stops = {"in use": "", "storage goes": "the file storage"}
    assert run.stopped == stops.get(then, "the database")


@pytest.mark.parametrize("store", ["Redis", "the database"])
async def test_a_store_that_ends_the_run_is_told_before_storage(
    here, store, caplog  # noqa: F811
):
    case = await _marked(here)
    _damage(_folder(here, case) / (await _rows(here, case))[0][0] / TEXT, "missing")

    async def down():
        here.backend.broken = {""}
        if store == "Redis":
            here.redis.down = True
            return
        here.steps["lock"] = here.steps["answer"] = down
        raise _refused("the database is gone")

    here.steps["gate" if store == "Redis" else "record"] = down
    with caplog.at_level(logging.ERROR):
        run = await here.run()
    said = f"its archive is not good, {TEXT} missing; the run ended at this case"
    assert (run.stopped, run.wrong) == (store, {case: said})
    lines = [r for r in caplog.records if r.name == case_archiving.__name__]
    said = [(line.getMessage(), line.exc_info) for line in lines]
    assert said == [(f"Objects of an archive of case {case} may be left", None)]


async def test_a_line_about_a_check_has_classes_alone(here, caplog):  # noqa: F811
    case = await _marked(here)

    async def fail():
        raise _refused()

    here.steps["case"] = fail
    with caplog.at_level(logging.DEBUG, logger="faultmaven"):
        run = await here.run()
    assert run.wrong == {case: "failed, an error, which the log has"}
    (line,) = [r for r in caplog.records if r.name == case_archiving.__name__]
    assert line.exc_info is None and line.getMessage().startswith(
        f"Archive of case {case} was not checked: "
    )
    assert "passwords" not in caplog.text and "canceling" not in caplog.text


# ------------------------------------------------- something else at each step

#: The steps of a check that writes a new archive. At "gate" the row is locked.
STEPS = ["case", "size case.txt", "unnamed lock", "unnamed list", "unnamed gate"]
STEPS += ["unnamed remove", "content", "upload", TEXT, "lock"]


async def _bad(here):  # noqa: F811
    """A marked case whose archive is not good, and with one that no row names."""
    case = await _marked(here)
    _damage(_folder(here, case) / (await _rows(here, case))[0][0] / CONTENT, "missing")
    return case, _leftover(here, case)


def _leftover(here, case):  # noqa: F811
    """What a run that was killed wrote of an archive, its id."""
    left = _folder(here, case) / str(uuid4())
    left.mkdir(parents=True)
    for name in (CONTENT, TEXT):
        (left / name).write_text("left")
    return left.name


async def _lapse(here, case):  # noqa: F811
    await here.redis.delete(tombstone_key((here.enterprises[0], case)))


async def test_the_steps_are_these_and_a_turn_is_refused_at_each(here):  # noqa: F811
    case, _ = await _bad(here)
    here.steps.seen.clear()
    assert (await _check(here, case)).kind == "renewed"
    seen = [step for step in dict.fromkeys(here.steps.seen) if step in STEPS]
    assert seen == STEPS

    case, _ = await _bad(here)
    refused = []

    async def turn():
        with pytest.raises(CaseArchiveInProgress):
            await hold_case(here.redis, (here.enterprises[0], case))
        refused.append(True)

    here.steps.update(dict.fromkeys([*STEPS, "gate", "record"], turn))
    assert (await _check(here, case)).kind == "renewed"
    assert len(refused) == len(STEPS) + 2

    lease = await hold_case(here.redis, (here.enterprises[0], case))
    assert (await _check(here, case)).kind == "later"
    await lease.release()


@pytest.mark.parametrize(
    "happens",
    [_lapse, _delete, _gone, _undo, _erasure, _trim],
    ids=lambda f: f.__name__,
)
async def test_what_lands_once_the_gate_lapsed_is_not_written_over(
    here, happens  # noqa: F811
):
    for step in STEPS + ["gate"] * (happens is _lapse):
        case, left = await _bad(here)
        ((named, _),) = await _rows(here, case)

        async def now():
            await _lapse(here, case)
            await happens(here, case)

        here.steps[step] = now
        end = await _check(here, case)

        trimmed = happens is _trim and step == "case"
        assert end.kind == ("damaged" if trimmed else "later"), step
        rows = [id for id, _ in await _rows(here, case)]
        assert rows == ([] if happens in (_gone, _undo) else [named]), step
        # Nothing but the one without a row is ever removed, and only under the gate.
        early = step in STEPS[: STEPS.index("unnamed remove")]
        assert set(_stored(here, case)) == ({named, left} if early else {named}), step
        opened = "UPDATE enterprises SET deleting_since = NULL WHERE enterprise_id = :e"
        await here.rows(opened, e=here.enterprises[0])


async def test_a_second_run_at_each_step_leaves_one_new_archive(here):  # noqa: F811
    for step in STEPS:
        case, _ = await _bad(here)
        ((old, _),) = await _rows(here, case)

        async def now():
            await _lapse(here, case)
            other = here.another_job(here.redis)
            assert (await _check(here, case, other)).kind == "renewed"

        here.steps[step] = now
        end = await _check(here, case)
        assert end.kind == ("good" if step == "case" else "later"), step
        rows = [id for id, _ in await _rows(here, case)]
        assert rows[0] == old and len(rows) == 2, step
        assert set(_stored(here, case)) == set(rows), step
        assert await _is_good(here, case), step


@pytest.mark.parametrize("marked", [False, True])
async def test_an_archive_about_to_be_recorded_is_not_removed(
    here, marked
):  # noqa: F811
    """The gate lapses after the first run asked for it. The second then waits for the
    case's row, and finds the archive named."""
    case = (await _bad(here))[0] if marked else await here.case()
    work, second = _check if marked else _alone, []

    async def now():
        await _lapse(here, case)
        seen = len(here.steps.seen)
        other = here.another_job(here.redis)
        second.append(asyncio.create_task(work(here, case, other)))
        async with asyncio.timeout(20):
            while "unnamed lock" not in here.steps.seen[seen:]:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)  # let it ask for the lock

    here.steps["record"] = now
    assert (await work(here, case)).kind == ("renewed" if marked else "archived")
    first = [id for id, _ in await _rows(here, case)][-1]
    # It had found the old one not good before the first committed.
    assert (await second[0]).kind == ("renewed" if marked else "later")
    assert _stored(here, case)[first] == ALL
    assert await _is_good(here, case)


# ------------------------------------------- archives that no row names


@pytest.mark.parametrize("marked", [False, True])
@pytest.mark.parametrize("way", ["stopped", "not removed", "commit not read", "undone"])
async def test_what_a_run_left_goes_with_the_next_archive(
    here, way, marked, caplog  # noqa: F811
):
    case = (await _bad(here))[0] if marked else await here.case()

    async def stop():
        run.cancel()
        await asyncio.sleep(0)

    async def cannot_remove():
        await _lapse(here, case)
        here.backend.broken = {CONTENT, TEXT, MANIFEST}

    async def not_answered():
        async def down():
            raise _refused("the database is gone")

        here.steps["lock"] = down
        raise _refused("server closed the connection")

    named = {id for id, _ in await _rows(here, case)}
    if way == "undone":  # it stopped once it had committed
        if not marked:
            await here.run()
        await _undo(here, case)
        named, here.now = set(), here.now + 91 * DAY
    else:
        step, happens = {
            "stopped": ("lock", stop),
            "not removed": ("gate", cannot_remove),
            "commit not read": ("commit", not_answered),
        }[way]
        here.steps[step] = happens
        run = asyncio.create_task(here.run())
        ended = (await asyncio.gather(run, return_exceptions=True))[0]
        assert isinstance(ended, asyncio.CancelledError) or ended.failed
    assert ("may be left" in caplog.text) == (way == "not removed")
    assert set(_stored(here, case)) > named

    here.backend.broken = set()
    here.steps.clear()
    await _lapse(here, case)  # the one that was not let go
    run = await here.run()
    assert run.ends["archived"] + run.checks["renewed"] == 1
    rows = {id for id, _ in await _rows(here, case)}
    assert set(_stored(here, case)) == rows and len(rows) == len(named) + 1
    assert await _is_good(here, case)


async def _remove(here, case, bound=0):  # noqa: F811
    set_current_enterprise_id(here.enterprises[bound])
    key = (here.enterprises[0], case)
    gate = await here.archiver.gate.begin_archiving(key)
    try:
        await here.archiver.remove_unnamed_archives(key, gate)
    finally:
        await gate.end(deleted=False)


async def test_of_which_cases_an_archive_without_a_row_is_removed(here):  # noqa: F811
    async def no_row(here, case):
        await here.rows("DELETE FROM case_archives WHERE case_id = :c", c=case)

    async def unmarked(here, case):
        undo = "UPDATE cases SET archived_at = NULL WHERE case_id = :c"
        await here.rows(undo, c=case)

    async def other_tenant(here, case):
        """Row security hides the case."""

    kept = [no_row, _trim, _delete, _gone, _erasure]
    if here.db.kind == "postgresql":
        kept.insert(0, other_tenant)
    for happens in (_lapse, unmarked, _undo, *kept):
        case = await _marked(here)
        ((named, _),) = await _rows(here, case)
        left = _leftover(here, case)
        await happens(here, case)
        await _remove(here, case, bound=int(happens is other_tenant))
        stays = {named} if happens is not _undo else set()
        stays |= {left} if happens in kept else set()
        assert set(_stored(here, case)) == stays, happens


async def test_the_listing_is_not_trusted(here, monkeypatch):  # noqa: F811
    """A key that is not exactly one of the case's archives is not removed."""
    case, other = await _marked(here), await _marked(here)
    left, theirs = _leftover(here, case), _leftover(here, other)
    enterprise, folder = here.enterprises[0], _folder(here, case)
    id, longer = str(uuid4()), _folder(here, case + "1") / left
    longer.mkdir(parents=True)
    (longer / CONTENT).write_text("another case")
    for name in (f"{id}/notes.txt", f"{id}/sub/{CONTENT}", f"old/{CONTENT}", CONTENT):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text("not an archive")
    for shape in (id.upper(), id.replace("-", ""), f"{{{id}}}"):
        here.backend.also_lists.append(f"{enterprise}/{case}/archive/{shape}/{TEXT}")
    upload = next(p for p in folder.parent.rglob("*_*") if p.is_file())
    here.backend.also_lists += [
        str(path.relative_to(here.backend.storage_root))
        for path in (upload, longer / CONTENT, _folder(here, other) / theirs / CONTENT)
    ] + [f"{enterprise}/{case}/archive/../../{other}/archive/{theirs}/{TEXT}", "", "/"]
    removed, remove = [], here.backend.delete_file

    async def delete_file(key):
        removed.append(key)
        return await remove(key)

    monkeypatch.setattr(here.backend, "delete_file", delete_file)
    await _remove(here, case)
    of_it = f"{enterprise}/{case}/archive/{left}"
    assert sorted(removed) == [f"{of_it}/{name}" for name in ALL]


async def test_the_gate_is_asked_for_before_each_one(here):  # noqa: F811
    case = await _marked(here)
    left = {_leftover(here, case), _leftover(here, case)}

    async def first():
        async def second():
            await _lapse(here, case)

        here.steps["unnamed gate"] = second

    here.steps["unnamed gate"] = first
    with pytest.raises(_Later):
        await _remove(here, case)
    assert len(left & set(_stored(here, case))) == 1
