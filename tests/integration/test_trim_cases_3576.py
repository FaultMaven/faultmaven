"""``fm-archive-cases --trim`` removes the live data of a case that its archive holds,
all of it or none (#3576).

The databases, the storage, the gate and the steps are those of
``test_archive_cases_3576.py``. A *moment* is a point just before a statement, a
commit or a call to a store, and the one just after a commit.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import CheckConstraint, event, insert, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.util import await_only

from faultmaven.config.tenant_context import set_current_enterprise_id
from faultmaven.container.providers.services import case_store_erasers
from faultmaven.infrastructure.concurrency.inflight import hold_case, tombstone_key
from faultmaven.infrastructure.persistence.database import get_db_session, get_engine
from faultmaven.modules.case.domain.models.archiving import (
    ArchivingEnd,
    ArchivingStopped,
)
from faultmaven.modules.case.domain.services.case_archiving import KEPT_BY_THE_TRIM
from faultmaven.modules.case.domain.services.case_service import CaseService
from faultmaven.modules.case.infrastructure.archiving import content, trimming
from faultmaven.modules.case.infrastructure.archiving.archive import (
    CONTENT,
    MANIFEST,
    TEXT,
)
from faultmaven.modules.case.infrastructure.archiving.content_list import CASE_CONTENT
from faultmaven.modules.case.infrastructure.archiving.emptied_row import (
    emptied_case_row,
)
from tests.integration.test_archive_cases_3576 import (
    DAY,
    INSTANT,
    NOW,
    SECRET,
    _Redis,
    _refused,
    _time,
    here,  # noqa: F401 - a fixture
)
from tests.integration.test_check_archives_3576 import (
    ALL,
    NOT_COMPARED,
    _damage,
    _folder,
    _rows,
    _stored,
    _ticks,
)
from tests.integration.test_deletion_mark_triggers import (
    _BY_CASE_ID,
    _JOINS,
    _TABLES,
    _cascades_from,
)
from tests.integration.test_deletion_records import db  # noqa: F401 - a fixture

pytestmark = [pytest.mark.integration]

#: Every table with rows of a case that go with it, from the models.
TABLES = (_BY_CASE_ID | _JOINS | {"cases"}) - {"case_archives"}
STORES = [
    "llm_traces",
    "session_pointers",
    "runbook_conversion",
    "uploads",
    "case_vectors",
    "pii_redaction_registry",
    "idempotency_replays",
]
CLEARED = [name for name in STORES if name not in KEPT_BY_THE_TRIM]


#: What these show is the same on both databases.
on_sqlite = pytest.mark.parametrize("db", ["sqlite"], indirect=True)


class _Eraser:
    """Records the cases it was called for. ``fails_for``: a case, or every one."""

    def __init__(self, store_name, calls, erase=None):
        self.store_name, self.calls, self.erase = store_name, calls, erase
        self.fails_for = None

    async def erase_case(self, case_id, enterprise_id):
        if self.fails_for in ("every one", case_id):
            raise ConnectionError(f"http://secret-host/{case_id}")
        self.calls.append((self.store_name, case_id))
        return await self.erase(case_id, enterprise_id) if self.erase else 1


@pytest.fixture
async def trims(here):  # noqa: F811
    """``here`` with the erasers of a case's delete, that of the uploads the real one."""
    here.calls = []
    real = {"uploads": here.files.erase_case}
    here.erasers = [_Eraser(name, here.calls, real.get(name)) for name in STORES]
    service = CaseService(here.repository, store_erasers=here.erasers)
    here.archiver.erasers = CaseService.archiver.fget(
        SimpleNamespace(
            archive_storage=None, delete_gate=None, store_erasers=service.store_erasers
        )
    ).erasers
    return here


async def _full(here, days=60, *, enterprise=0):  # noqa: F811
    """A case with a row in every table, archived that many days before ``now``."""
    ended = (100 + days) * DAY
    bound, case = here.enterprises[enterprise], await here.case(
        ended, enterprise=enterprise
    )
    ids = {"case_id": case, "enterprise_id": bound, "effect": uuid4().hex[:12]}
    ids["user_id"] = here.creators[bound]
    described = "UPDATE cases SET description = 'd' WHERE case_id = :c"
    await here.rows(described, c=case)
    uploads = "SELECT file_id FROM uploaded_files WHERE case_id = :c"
    ((ids["file_id"],),) = await here.rows(uploads, c=case)
    run, row = here.world.run, here.world.row
    for table in _TABLES["cases"].metadata.sorted_tables:
        if (name := table.name) not in TABLES - {"cases", "uploaded_files"}:
            continue
        fixed = {"created_at": here.now - ended} if name == "case_messages" else {}
        if name == "causal_nodes":  # the other end of the edge
            await run(insert(table).values(row(name, dict(ids), node_id=ids["effect"])))
        if name == "evidence":  # one that no link names
            await run(insert(table).values(row(name, dict(ids), summary="no link")))
        if name == "causal_edges":
            fixed = {"effect_node_id": ids["effect"]}
        await run(insert(table).values(row(name, ids, **fixed)))
    set_current_enterprise_id(bound)
    now, here.now = here.now, here.now - days * DAY
    start = (here.now - DAY).date()
    end = await here.archiver.archive(case, bound, start, accept_missing=False)
    here.now = now
    set_current_enterprise_id(here.db.enterprise)
    assert end.kind == "archived", end
    return case


def _of_case(name):
    """The WHERE clause of the case's rows, from the models."""
    if name not in _JOINS:
        return "case_id = :c"
    ((key, parent),) = (
        (c, t)
        for c, t in _cascades_from(_TABLES[name]).items()
        if t in _BY_CASE_ID - {"evidence"}
    )
    return f"{key} IN (SELECT {key} FROM {parent} WHERE case_id = :c)"


async def _live(here, case):  # noqa: F811
    """Every row of the case in every table."""
    found = {}
    async with here.world.engine.connect() as conn:
        for name in sorted(TABLES):
            query = select(_TABLES[name]).where(text(_of_case(name)))
            found[name] = sorted(map(repr, await conn.execute(query, {"c": case})))
    return found


async def _times(here, case):  # noqa: F811
    """When the newest archive says that the case was trimmed, and cleared."""
    of_it = "SELECT trimmed_at, cleared_at FROM case_archives WHERE case_id = :c "
    row = (await here.rows(of_it + "ORDER BY written_at DESC", c=case))[0]
    return tuple(at and _time(at) for at in row)


def _files(here, case):  # noqa: F811
    """The bytes of every object under the case's prefix: uploads, and archives."""
    paths = _folder(here, case).parent.rglob("*")
    return {str(p): p.read_bytes() for p in paths if p.is_file()}


async def _trim(here, case, remove=True, archiver=None):  # noqa: F811
    set_current_enterprise_id(here.enterprises[0])
    return await (archiver or here.archiver).trim(
        case, here.enterprises[0], remove=remove
    )


async def _whole_or_trimmed(here, case, before):  # noqa: F811
    """Whether it is trimmed. It is that to the last row, or as it was."""
    live, (trimmed, _) = await _live(here, case), await _times(here, case)
    if not trimmed:
        assert live == before
        return False
    assert {name for name, rows in live.items() if rows} == {"cases"}
    return True


# -------------------------------------------------------------- what it does


def test_the_case_of_these_tests_has_every_table_with_case_data():
    assert {*trimming.TRIMMED_TABLES} | {"cases"} == TABLES
    assert {*CASE_CONTENT["tables"], *trimming.WITHOUT_A_COPY} == TABLES


async def test_a_run_trims_what_was_archived_60_days_ago(trims):
    here = trims
    case, other = await _full(here), await _full(here, enterprise=1)
    young = await _full(here, days=60)
    later = "UPDATE case_archives SET written_at = :n WHERE case_id = :c"
    await here.rows(later, n=NOW - 60 * DAY + INSTANT, c=young)
    cases = (case, other, young)
    before = {c: await _live(here, c) for c in cases}
    files = {c: _files(here, c) for c in (case, young)}
    assert all(all(rows.values()) for rows in before.values())
    columns = [c.name for c in _TABLES["cases"].columns]
    row = f"SELECT {', '.join(columns)} FROM cases WHERE case_id = :c"  # noqa: S608
    was = dict(zip(columns, (await here.rows(row, c=case))[0], strict=True))

    run = await here.run()

    assert (dict(run.trims), sorted(run.trimmable)) == (
        {"trimmable": 2},
        sorted([case, other]),
    )
    assert not (run.failed or run.clears or here.calls)
    assert {c: await _live(here, c) for c in cases} == before

    run = await here.run(trim=True)

    assert (dict(run.trims), run.trimmable) == ({"trimmed": 2}, [])
    assert (dict(run.clears), run.failed, run.wrong) == ({"cleared": 2}, False, {})
    for c in cases:
        assert await _whole_or_trimmed(here, c, before[c]) == (c != young)
    assert await _times(here, case) == (NOW, NOW)
    # Its own row, and no more of it than the function that empties it names.
    now = dict(zip(columns, (await here.rows(row, c=case))[0], strict=True))
    changed = {name for name in columns if now[name] != was[name]}
    emptied = emptied_case_row({"current_turn": 1, "metadata": {}, "progress": {}})
    assert {"description", "inquiry", "version"} <= changed <= {*emptied, "version"}
    assert now["version"] == was["version"] + 1
    # The archive and the uploads are as they were, byte for byte.
    assert {c: _files(here, c) for c in (case, young)} == files
    assert {n for n, c in here.calls if c == case} == {*CLEARED}
    assert not await here.held(case)
    run = await here.run()
    assert (dict(run.checks), run.failed) == ({"good": 3}, False)


@pytest.mark.parametrize("start", [None, (NOW + DAY).date()])
async def test_without_a_start_or_before_it_nothing_is_trimmed(trims, start):
    case = await _full(trims)
    before = await _live(trims, case)
    run = await trims.run(start, trim=True)
    assert (run.trims, run.failed) == (Counter(), False)
    assert not await _whole_or_trimmed(trims, case, before)


async def test_a_runbook_made_from_the_case_stays(trims):
    """Its job has a source of its own, which is no upload of the case."""
    here, case = trims, await _full(trims)
    ids = {"case_id": case, "enterprise_id": here.enterprises[0]}
    ids["user_id"] = here.creators[here.enterprises[0]]
    source = here.world.row("uploaded_files", ids, case_id=None)
    job = here.world.row(
        "conversion_jobs",
        ids,
        source_file_id=source["file_id"],
        source_type="case",
        scope="personal",
        live_case_id=case,
    )
    await here.world.run(insert(_TABLES["uploaded_files"]).values(source))
    await here.world.run(insert(_TABLES["conversion_jobs"]).values(job))
    assert (await here.run(trim=True)).clears == Counter(cleared=1)
    of_it = "SELECT live_case_id FROM conversion_jobs WHERE case_id = :c"
    assert await here.rows(of_it, c=case) == [(case,)]
    await here.rows("DELETE FROM conversion_jobs WHERE case_id = :c", c=case)


async def test_a_trimmed_case_is_never_archived_again(trims):
    """What the trim found wrong is acted on later: the case was trimmed since."""
    case = await _full(trims)
    assert (await _trim(trims, case)).kind == "trimmed"
    files = _files(trims, case)
    given = {"renew": True, "accept_missing": True, "wrong": "what was found"}
    end = await trims.archiver.check(case, trims.enterprises[0], **given)
    assert end.kind == "later"
    assert (await _trim(trims, case)).kind == "later"
    assert (_files(trims, case), len(await _rows(trims, case))) == (files, 1)


# ------------------------------------------------ stopped, or failed, anywhere


class _Moments:
    """Calls ``happens(n, what)`` at each moment of the application, once armed."""

    def __init__(self, here, monkeypatch):  # noqa: F811
        self.seen, self.happens = None, None
        self.engine, steps = get_engine().sync_engine, here.steps.come

        async def come(name):
            await steps(name)
            if name.startswith(("read ", "size ", "upload", "gate", "remove")):
                await self.come(name)

        monkeypatch.setattr(here.steps, "come", come, raising=False)
        event.listen(self.engine, "before_cursor_execute", self.statement)
        commit = self.engine.dialect.do_commit

        def do_commit(connection):
            await_only(self.come("commit"))
            commit(connection)
            await_only(self.come("committed"))

        monkeypatch.setattr(self.engine.dialect, "do_commit", do_commit)

    def statement(self, conn, cursor, statement, *_):
        await_only(self.come(" ".join(statement.split())))

    async def come(self, what):
        if self.happens:
            self.seen.append(what)
            await self.happens(len(self.seen), what)

    def arm(self, happens):
        self.seen, self.happens = [], happens


@pytest.fixture
def moments(trims, monkeypatch):
    made = _Moments(trims, monkeypatch)
    yield made
    event.remove(made.engine, "before_cursor_execute", made.statement)


async def test_a_run_stopped_anywhere_leaves_the_case_whole_or_trimmed(trims, moments):
    """Stopped as SIGTERM stops it, at each moment in turn until it is trimmed."""
    here, case = trims, await _full(trims)
    before, files = await _live(here, case), _files(here, case)
    for stop_at in range(1, 1000):

        async def stop(n, what):
            if n == stop_at:
                moments.happens = None
                run.cancel()
                await asyncio.sleep(0)

        moments.arm(stop)
        run = asyncio.create_task(_trim(here, case))
        with pytest.raises(asyncio.CancelledError):
            await run
        assert _files(here, case) == files
        if await _whole_or_trimmed(here, case, before):
            break
    assert moments.seen[-1] == "committed" and len(moments.seen) == stop_at
    deleted = [s for s in moments.seen if s.startswith("DELETE FROM")]
    assert len(deleted) == len(TABLES) - 1

    assert (await _times(here, case))[1] is None and here.calls == []
    run = await here.run(trim=True)
    assert (dict(run.clears), run.failed) == ({"cleared": 1}, False)
    assert await _times(here, case) == (NOW, NOW)


async def test_an_error_anywhere_leaves_the_case_whole_or_trimmed(trims, moments):
    """At each moment in turn. The commit's own error is looked up, not guessed."""
    here, case = trims, await _full(trims)
    before = await _live(here, case)
    for fail_at in range(1, 1000):

        async def fail(n, what):
            if n == fail_at:
                moments.happens = None
                raise _refused()

        moments.arm(fail)
        try:
            end = await _trim(here, case)
        except ArchivingStopped as error:
            assert (error.store, moments.seen[-1]) == ("Redis", "gate")
            end = ArchivingEnd("failed")
        what, last = moments.seen[-1], len(moments.seen) < fail_at
        if last or what == "committed":
            trimmed = await _whole_or_trimmed(here, case, before)
            assert (end.kind == "trimmed") is trimmed, what
            if trimmed:
                break
        else:
            assert end.kind == "failed", what
            assert not await _whole_or_trimmed(here, case, before), what
    assert what == "committed"
    assert sum(s.startswith("DELETE FROM") for s in moments.seen) == len(TABLES) - 1


@pytest.mark.parametrize("landed", [False, True])
async def test_a_commit_that_cannot_be_looked_up_ends_the_run(
    trims, moments, landed, caplog
):
    here, case = trims, await _full(trims)
    before = await _live(here, case)
    at, lost = "committed" if landed else "commit", []

    async def lose(n, what):
        if what == at and any("SET trimmed_at" in s for s in moments.seen[-3:]):
            lost.append(n)
        if lost:
            raise _refused()

    moments.arm(lose)
    run = await here.run(trim=True)
    moments.happens = None
    assert (run.stopped, run.failed) == ("the database", True)
    assert run.wrong == {case: "the run ended at this case"}
    assert f"Whether case {case} was trimmed could not be read" in caplog.text
    assert await _whole_or_trimmed(here, case, before) is landed
    # No write got in while the commit could still land, and the next run goes on.
    key = tombstone_key((here.enterprises[0], case))
    assert await here.redis.delete(key)
    run = await here.run(trim=True)
    assert (dict(run.clears), run.failed) == ({"cleared": 1}, False)
    assert await _whole_or_trimmed(here, case, before)


# ------------------------------------------------------- another connection

NEW = "case_messages (message_id, case_id, enterprise_id, role, content, created_at)"
ANY = "SELECT {0} FROM {1} WHERE case_id = :c ORDER BY {0} LIMIT 1"
MESSAGE = ANY.format("message_id", "case_messages")
UNLINKED = "SELECT evidence_id FROM evidence WHERE case_id = :c AND summary = 'no link'"
LINK = (
    "hypothesis_evidence (hypothesis_id, evidence_id, enterprise_id, relationship_type)"
)
#: What another connection does in one transaction, as the API and its jobs do.
WRITERS = {
    "insert": [f"INSERT INTO {NEW} VALUES (:new, :c, :e, 'user', 'late', :n)"],
    "update": ["UPDATE evidence SET summary = 'late' WHERE case_id = :c"],
    "delete": [f"DELETE FROM case_messages WHERE message_id = ({MESSAGE})"],
    "link": [
        f"INSERT INTO {LINK} SELECT hypothesis_id, ({UNLINKED}), :e, 'supports' "
        "FROM hypotheses WHERE case_id = :c"
    ],
    "unlink": [
        f"DELETE FROM causal_node_evidence WHERE {_of_case('causal_node_evidence')}"
    ],
    "release": ["UPDATE cases SET driver_id = NULL WHERE case_id = :c"],
    "title": ["UPDATE cases SET title = 'late' WHERE case_id = :c"],
    "turn": [
        "UPDATE cases SET version = version + 1, current_turn = 9 WHERE case_id = :c",
        f"INSERT INTO {NEW} VALUES (:new, :c, :e, 'user', 'late', :n)",
    ],
    "the case's delete": ["UPDATE cases SET deleting_since = :n WHERE case_id = :c"],
    "an account's deletion": [
        "UPDATE evidence SET collected_by = NULL WHERE case_id = :c",
        "UPDATE cases SET driver_id = NULL WHERE case_id = :c",
    ],
    "a reassignment": [
        "UPDATE cases SET user_id = :u, version = version + 1 WHERE case_id = :c"
    ],
}
#: Those that leave every value an archive holds as it was.
HARMLESS = {"release", "an account's deletion", "a reassignment"}

#: The first statement of each part of the transaction.
PARTS = {
    "the case's lock": "SELECT 1 FROM cases",
    "the other locks": "SELECT case_actions.case_id",
    "the comparison": "LEFT JOIN case_archives",
    "the deletes": "DELETE FROM",
    "its own row": "UPDATE cases SET",
    "the record": "UPDATE case_archives SET trimmed_at",
    "the commit": "commit",
}


@pytest.mark.parametrize(
    "held_open, level",
    [(False, "READ COMMITTED"), (True, "READ COMMITTED"), (True, "REPEATABLE READ")],
)
@pytest.mark.parametrize("writer", WRITERS)
async def test_what_another_connection_writes_is_never_lost(
    trims, moments, writer, held_open, level
):
    """It begins at each part of the transaction and is committed at once, or once the
    trim has ended. A case that is trimmed has lost nothing its archive lacks."""
    here = trims
    sqlite = here.db.kind == "sqlite"
    if sqlite and held_open:
        pytest.skip("SQLite has one writer at a time, and no such level")
    options = {"connect_args": {"timeout": 0}} if sqlite else {"isolation_level": level}
    engine = create_async_engine(here.db.owner, **options)
    ends, effects = {}, {}
    for part, begins in PARTS.items():
        begins = "BEGIN IMMEDIATE" if sqlite and not ends else begins
        case = await _full(here)
        before = await _live(here, case)
        given = {"c": case, "e": here.enterprises[0], "n": NOW, "new": uuid4().hex}
        given["u"] = here.creators[here.enterprises[0]]
        ended, tasks, seen = asyncio.Event(), [], []

        async def write():
            async with engine.begin() as conn:
                changed = 0
                for statement in WRITERS[writer]:
                    names = {k: v for k, v in given.items() if f":{k}" in statement}
                    done = await conn.execute(text(statement), names)
                    changed += done.rowcount
                if held_open:
                    await ended.wait()
            return changed

        async def begin(n, what):
            seen.append(what.startswith(("BEGIN IMMEDIATE", "SELECT 1 FROM cases")))
            if tasks or begins not in what or not any(seen):
                return
            tasks.append(asyncio.create_task(write()))
            # Long enough to be done, or to wait for a lock that the trim has.
            await asyncio.wait(tasks, timeout=0.3)

        moments.arm(begin)
        ends[part] = kind = (await _trim(here, case)).kind
        moments.happens = None
        ended.set()
        (effect,) = await asyncio.gather(*tasks, return_exceptions=True)
        effects[part] = effect

        live, (trimmed, _) = await _live(here, case), await _times(here, case)
        assert bool(trimmed) is (kind == "trimmed"), (part, kind, effect)
        if trimmed:
            left = {name for name, rows in live.items() if rows}
            assert left == {"cases"}, (part, effect)
            refused = isinstance(effect, Exception) or effect == 0
            only_marks = writer in HARMLESS | {"the case's delete"}
            assert refused or only_marks, (part, effect)
        else:
            lost = [n for n in TABLES if len(live[n]) < len(before[n])]
            allowed = {"delete": ["case_messages"], "unlink": ["causal_node_evidence"]}
            assert lost in ([], allowed.get(writer)), (part, effect)
    await engine.dispose()

    first = ends["the case's lock"]
    if held_open:  # the lock it has is not waited for, or it has none that matters
        assert first == "later" or writer in HARMLESS, ends
    else:
        whole = {"the case's delete": "later"}.get(writer, "bad")
        assert first == ("trimmed" if writer in HARMLESS else whole), ends
    # From the other locks on, nothing of it lands before the trim has.
    for part in [*PARTS][2:]:
        assert ends[part] == "trimmed", (part, ends, effects)


@pytest.mark.parametrize("step", ["lock", "gate"])
async def test_a_second_job_trims_nothing_twice(trims, step):
    here, case = trims, await _full(trims)
    if here.db.kind == "sqlite" and step == "gate":
        pytest.skip("the second would wait for the one writer that SQLite has")
    other, second = here.another_job(_Redis(decode_responses=True)), []

    async def now():
        second.append(await _trim(here, case, archiver=other))

    here.steps[step] = now
    first = await _trim(here, case)
    assert sorted([first.kind, second[0].kind]) == ["later", "trimmed"]
    assert len(await _rows(here, case)) == 1


async def test_only_the_archive_that_was_read_allows_the_trim(trims):
    """Another is written after it was read: that one counts now, and is young."""
    here, case = trims, await _full(trims)
    before = await _live(here, case)
    other = here.another_job(_Redis(decode_responses=True))

    async def renew():
        given = {"renew": True, "accept_missing": False, "wrong": "why"}
        end = await other.check(case, here.enterprises[0], **given)
        assert end.kind == "renewed"

    here.steps["read content.json"] = renew
    assert (await _trim(here, case)).kind == "later"
    assert not await _whole_or_trimmed(here, case, before)
    of_it = "SELECT count(*) FROM case_archives WHERE trimmed_at IS NULL "
    assert await here.rows(of_it + "AND case_id = :c", c=case) == [(2,)]


async def test_a_case_in_use_or_whose_gate_lapsed_is_left(trims):
    here, case = trims, await _full(trims)
    before, key = await _live(here, case), (here.enterprises[0], case)
    lease = await hold_case(here.redis, key)
    assert (await _trim(here, case)).kind == "later"
    await lease.release()

    async def lapse():
        await here.redis.delete(tombstone_key(key))

    here.steps["gate"] = lapse
    assert (await _trim(here, case)).kind == "later"
    assert not await _whole_or_trimmed(here, case, before)


# ------------------------------------------------- the archive, and the case


#: What a CHECK lets no row change alone: each goes with a state, which is tried.
PAIRED = {
    ("causal_nodes", "refutation_reason"),
    ("evidence_needs", "superseded_reason"),
}


def _others(column, kind, value):
    """Values of that kind that are not this one; of a CHECK's list, each of it."""
    checks = [c for c in column.table.constraints if isinstance(c, CheckConstraint)]
    for check in checks:
        listed = re.search(rf"\b{column.name} IN \(([^)]*)\)", str(check.sqltext))
        if listed:
            return [v for v in re.findall(r"'([^']*)'", listed[1]) if v != value]
    if kind == "time":
        return [(value or NOW) + DAY]
    if kind == "boolean":
        return [not value]
    if kind == "json":  # as JSONB takes it, and as a column of text does
        return [{"another": 1}, '{"another": 1}']
    other = {"tags": ["another"], "text": "another"}
    return [other[kind]] if kind in other else [(value or 0) + 1, 0.25]


async def test_every_kept_value_of_every_table_is_compared(trims):
    """One after the other: changed since the archive, the case is not trimmed. A
    row that comes or goes is among the writes of another connection."""
    here, case, refused = trims, await _full(trims), set()
    for name, entry in CASE_CONTENT["tables"].items():
        table = _TABLES[name]
        async with here.world.engine.connect() as conn:
            row = (select(table).where(text(_of_case(name))), {"c": case})
            was = (await conn.execute(*row)).mappings().first()
            # Found by its key: with another case_id it is no row of the case.
            keys = [*table.primary_key.columns]
            change = update(table).where(*(k == was[k.name] for k in keys))

            async def put(of_it, value):
                try:
                    done = await conn.execute(change.values({of_it: value}))
                except DBAPIError:
                    await conn.rollback()
                    return False
                await conn.commit()
                return done.rowcount == 1

            for of_it, kind in entry["columns"].items():
                if of_it in {k.name for k in keys}:
                    continue
                for other in _others(table.c[of_it], kind, was[of_it]):
                    if changed := await put(of_it, other):
                        break
                if not changed:
                    refused.add((name, of_it))
                    continue
                end = await _trim(here, case)
                differs = ArchivingEnd("bad", "the case's content differs from it")
                assert end == differs, (name, of_it)
                assert await put(of_it, was[of_it]), (name, of_it)
    assert refused == PAIRED | (_keys() if here.db.kind != "sqlite" else set())
    assert (await _trim(here, case)).kind == "trimmed"


def _keys():
    """The columns that name another row, which PostgreSQL checks."""
    return {
        (name, column)
        for name, entry in CASE_CONTENT["tables"].items()
        for column in entry["columns"]
        if _TABLES[name].c[column].foreign_keys
        and not _TABLES[name].c[column].primary_key
    }


async def _rewrite(here, case, listed):  # noqa: F811
    """Make the case's archive one that was written with that list, whole and right."""
    ((archive, _),) = await _rows(here, case)
    folder = _folder(here, case) / archive
    manifest = json.loads((folder / MANIFEST).read_text())
    set_current_enterprise_id(here.enterprises[0])
    if listed["tables"]:
        async with get_db_session() as session:
            if here.db.kind == "sqlite":
                await session.execute(text("BEGIN IMMEDIATE"))
            of_it = (await session.connection(), case, here.enterprises[0], listed)
            built = await content.build_case_content(*of_it, every_row_is_locked=True)
            data = built.data
    else:
        data = b'{"tables":{}}'
    (folder / CONTENT).write_bytes(data)
    entry = manifest["objects"][CONTENT]
    entry |= {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    (folder / MANIFEST).write_text(json.dumps(manifest | {"content_list": listed}))
    given = {"h": hashlib.sha256((folder / MANIFEST).read_bytes()).hexdigest()}
    set_hash = "UPDATE case_archives SET manifest_hash = :h WHERE case_id = :c"
    await here.rows(set_hash, c=case, **given)


@pytest.mark.parametrize("list_is", ["whole", "short", "empty", "of a lost column"])
async def test_the_archives_own_list_has_to_name_every_table(trims, list_is):
    """Its content is equal by that list, and would hide what the list lacks."""
    here, case = trims, await _full(trims)
    before = await _live(here, case)
    listed = json.loads(json.dumps(CASE_CONTENT))
    if list_is == "short":
        del listed["tables"]["solutions"]
    elif list_is == "empty":
        listed["tables"] = {}
    elif list_is == "of a lost column":
        listed["tables"]["reports"]["columns"]["gone"] = "text"
    await _rewrite(here, case, listed)
    end = await _trim(here, case)
    assert await _whole_or_trimmed(here, case, before) is (list_is == "whole")
    reason = {
        "whole": "",
        "of a lost column": "not in the database: reports.gone",
    }.get(list_is, "it was written with another list of tables")
    assert (end.kind, end.reason) == ("bad" if reason else "trimmed", reason)


@pytest.mark.parametrize("what", ["solutions", "evidence", "cases"])
async def test_rows_that_are_not_the_locked_ones_roll_back(trims, what, monkeypatch):
    """One that row security hides from a statement, or that a cascade takes first."""
    here, case = trims, await _full(trims)
    before, locks = await _live(here, case), trimming.lock_rows

    async def one_more(*given):
        locked = await locks(*given)
        return locked | {what: locked[what] + 1}

    monkeypatch.setattr(trimming, "lock_rows", one_more)
    assert (await _trim(here, case)).kind == "failed"
    monkeypatch.setattr(trimming, "difference", AsyncMock(return_value=""))
    assert (await _trim(here, case)).kind == "failed"  # at the deletes too
    assert not await _whole_or_trimmed(here, case, before)


@pytest.mark.parametrize("how", ["missing", "size", "content"])
@pytest.mark.parametrize("name", ALL)
async def test_a_damaged_archive_is_replaced_and_waits_60_days(trims, name, how):
    """By the check, in the same run: also with its size right, which the daily
    check of an archive does not see."""
    here, case = trims, await _full(trims)
    before = await _live(here, case)
    ((old, _),) = await _rows(here, case)
    _damage(_folder(here, case) / old / name, how)

    run = await here.run(trim=True)

    assert (run.trims, run.failed) == (Counter(bad=1), True)
    assert run.checks == Counter(renewed=1, good=1)
    differs = "missing" if how == "missing" else "differs"
    said = "its archive was not good and a new one was written"
    differs += NOT_COMPARED if name == MANIFEST else ""
    assert run.wrong == {case: f"{said}, {name} {differs}"}
    assert not await _whole_or_trimmed(here, case, before)
    assert len(_stored(here, case)) == 2 and here.calls == []
    here.now += 60 * DAY - INSTANT
    assert (await here.run(trim=True)).trims == Counter()
    here.now += INSTANT
    assert (await here.run(trim=True)).trims == Counter(trimmed=1)
    assert await _whole_or_trimmed(here, case, before)


async def test_a_case_that_differs_gets_a_new_archive_without_trim_too(trims):
    here, case = trims, await _full(trims)
    await here.rows("UPDATE cases SET title = 'late' WHERE case_id = :c", c=case)
    run = await here.run()
    assert (run.trims, run.checks) == (Counter(bad=1), Counter(renewed=1, good=1))
    assert run.wrong[case].endswith("the case's content differs from it")
    assert run.failed and not (await here.run()).failed


async def test_an_upload_decides_as_storage_has_it_now(trims):
    """Lost since, the case is refused and keeps its archive, the only thing that
    knows it. Named as missing and there again, it gets a new archive. Named as
    missing and still so, it does not stop the trim."""
    here, case = trims, await _full(trims)
    before = await _live(here, case)
    of_it = "SELECT storage_ref FROM uploaded_files WHERE case_id = :c"
    path = here.backend.storage_root / (await here.rows(of_it, c=case))[0][0]
    aside = path.with_name("aside")
    path.rename(aside)
    run = await here.run(trim=True, accept_missing=True)
    assert (run.trims, run.failed) == (Counter(refused=1), True)
    assert run.wrong[case].startswith("refused, not trimmed: file_")
    assert len(await _rows(here, case)) == 1

    set_current_enterprise_id(here.enterprises[0])
    given = {"renew": True, "accept_missing": True, "wrong": "it was lost"}
    assert (await here.archiver.check(case, here.enterprises[0], **given)).kind == (
        "renewed"
    )
    here.now += 60 * DAY
    aside.rename(path)
    run = await here.run(trim=True)
    assert run.trims == Counter(bad=1)
    assert "it names as missing and has file_" in run.wrong[case]
    assert len(await _rows(here, case)) == 3
    assert not await _whole_or_trimmed(here, case, before)

    path.rename(aside)
    assert (await here.archiver.check(case, here.enterprises[0], **given)).kind == (
        "renewed"
    )
    here.now += 60 * DAY + INSTANT  # it is the second at that time
    assert (await here.run(trim=True)).trims == Counter(trimmed=1)


@on_sqlite
@pytest.mark.parametrize("days, trim", [(60, True), (60, False), (30, True)])
async def test_an_upload_that_was_altered_is_never_archived_again(trims, days, trim):
    """Not when the archive is damaged too: a new one would take the altered file,
    and the case would be trimmed later. Every run reports both."""
    here, case = trims, await _full(trims, days=days)
    of_it = "SELECT file_id, storage_ref FROM uploaded_files WHERE case_id = :c"
    ((file_id, key),) = await here.rows(of_it, c=case)
    path = here.backend.storage_root / key
    was = path.read_bytes()
    _damage(path, "content")
    ((archive, _),) = await _rows(here, case)
    _damage(_folder(here, case) / archive / TEXT, "missing")
    before, files = await _live(here, case), _files(here, case)
    said = f"its archive is not good, {TEXT} missing; refused, uploads that differ: "
    said += file_id
    if compared := days == 60:
        said = f"refused, not trimmed: {TEXT} missing, {file_id} differs; {said}"

    for _ in range(2):
        run = await here.run(trim=trim, accept_missing=True)
        assert run.trims == (Counter(refused=1) if compared else Counter())
        assert run.checks == Counter(bad=1, refused=1)
        assert (run.wrong, run.failed) == ({case: said}, True)
        assert (_files(here, case), len(await _rows(here, case))) == (files, 1)
        here.now += INSTANT

    # One that is not there is another matter: whoever runs it can accept that.
    path.unlink()
    assert (await here.run(trim=trim)).checks == Counter(bad=1, refused=1)
    assert len(await _rows(here, case)) == 1
    path.write_bytes(was)
    assert (await here.run(trim=trim)).checks["renewed"] == 1
    assert not await _whole_or_trimmed(here, case, before)


# ------------------------------------------------------- the other stores


def test_the_stores_that_a_trim_keeps_are_of_the_real_composition(trims):
    settings = SimpleNamespace(
        server=SimpleNamespace(skip_service_checks=False),
        observability=SimpleNamespace(opik_enabled=False),
    )
    given = dict.fromkeys(
        ("session_store", "case_vector_store", "redis_client"), object()
    )
    given["file_storage_service"] = trims.files
    given["case_vector_store"] = SimpleNamespace(store_name="case_vectors")
    erasers, _ = case_store_erasers(settings=settings, **given)
    names = {eraser.store_name for eraser in erasers}
    assert KEPT_BY_THE_TRIM <= names <= {*STORES}
    archiver = CaseService(trims.repository, store_erasers=erasers).archiver
    assert {e.store_name for e in archiver.erasers} == names - KEPT_BY_THE_TRIM


async def test_ten_clearings_leave_the_archive_and_the_uploads(trims):
    here, case = trims, await _full(trims)
    files = _files(here, case)
    assert (await here.run(trim=True)).clears == Counter(cleared=1)
    for _ in range(10):
        here.now += DAY
        assert (await here.run(trim=True)).clears == Counter(cleared=1)
        assert (await _times(here, case))[1] == here.now
    assert _files(here, case) == files
    assert Counter(name for name, _ in here.calls) == dict.fromkeys(CLEARED, 11)


@pytest.mark.parametrize("store", CLEARED)
async def test_a_store_that_fails_is_cleared_by_the_next_run(trims, store):
    here, case = trims, await _full(trims)
    (eraser,) = [e for e in here.erasers if e.store_name == store]
    eraser.fails_for = case
    run = await here.run(trim=True)
    assert (run.trims, run.clears) == (Counter(trimmed=1), Counter(failed=1))
    assert run.wrong == {case: f"failed, {store} was not cleared"}
    assert (run.failed, run.stopped, run.down) == (True, "", "")
    assert await _times(here, case) == (NOW, None)

    eraser.fails_for = "every one"  # the store itself is down
    run = await here.run(trim=True)
    assert (run.down, run.stopped, run.failed) == (store, "", True)
    assert (run.clears, run.checks) == (Counter(failed=1), Counter(good=1))
    assert await _times(here, case) == (NOW, None)

    eraser.fails_for, here.now = None, NOW + 200 * DAY
    here.calls.clear()
    run = await here.run(trim=True)  # never cleared: also after the 60 days
    assert (run.clears, run.failed) == (Counter(cleared=1), False)
    assert here.calls == [(name, case) for name in CLEARED]
    assert await _times(here, case) == (NOW, here.now)
    assert (await here.run(trim=True)).clears == Counter()


async def _trimmed(here, at, cleared):  # noqa: F811
    """A case trimmed, and its other stores cleared, so many days ago."""
    case, bound = await here.case(upload=False), here.enterprises[0]
    set_current_enterprise_id(bound)
    start = (here.now - DAY).date()
    await here.archiver.archive(case, bound, start, accept_missing=False)
    when = {"t": NOW - at * DAY, "l": cleared and NOW - cleared * DAY}
    change = "SET trimmed_at = :t, cleared_at = :l WHERE case_id = :c"
    await here.rows(f"UPDATE case_archives {change}", c=case, **when)  # noqa: S608
    return case


@on_sqlite
async def test_a_store_that_only_the_clearing_needs_ends_the_clearing_alone(trims):
    here, tried = trims, []
    never, again = await _trimmed(here, 9, None), await _trimmed(here, 9, 2)
    full, due = [await _full(here, days=n) for n in (61, 60)], await here.case()
    traces = here.erasers[0]

    async def down(case, enterprise):
        tried.append(case)
        raise ConnectionError("down")

    traces.erase = down
    run = await here.run(trim=True)

    assert (run.down, run.stopped, run.failed) == (traces.store_name, "", True)
    assert run.wrong == {never: f"failed, {traces.store_name} was not cleared"}
    assert tried[0] == never and len(tried) == 2  # it and the question, no other
    assert (run.ends, run.trims) == (Counter(archived=1), Counter(trimmed=2))
    assert (run.checks, run.clears) == (Counter(good=5), Counter(failed=1, left=3))
    assert await _rows(here, due)
    assert [await _times(here, c) for c in full] == [(NOW, None)] * 2

    traces.erase = None
    here.calls.clear()
    run = await here.run(trim=True)
    assert (run.down, run.failed, run.clears) == ("", False, Counter(cleared=4))
    cleared = list(dict.fromkeys(case for _, case in here.calls))
    assert (cleared[0], {*cleared[1:3]}, cleared[3]) == (never, {*full}, again)


@on_sqlite
@pytest.mark.parametrize("gone", ["the database", "the file storage", "Redis"])
async def test_what_the_archiving_needs_ends_the_run_also_at_a_clearing(trims, gone):
    here, never = trims, await _trimmed(trims, 9, None)
    due = await here.case()

    async def no_answer():
        raise _refused()

    async def fails(case, enterprise):
        if gone == "the database":
            here.steps["answer"] = no_answer
        elif gone == "Redis":
            here.redis.down = True
        else:
            here.backend.broken = {""}
        raise ConnectionError("down")

    here.erasers[0].erase = fails
    run = await here.run(trim=True)
    assert (run.stopped, run.down, run.failed) == (gone, "", True)
    assert run.wrong == {never: "the run ended at this case"}
    assert (run.ends, run.checks) == (Counter(), Counter())
    assert not await _rows(here, due)


# ------------------------------------------------- the order, and the limits


async def test_the_order_and_the_limits_of_each_part(trims):
    """First the cases never cleared. Then the archives, then the trims, the one
    archived first in front, each followed by its clearing. Last, and without a limit
    of cases, the clearing again, the one cleared longest ago in front. A case that
    fails uses none of the limit."""
    here = trims
    days = {"a": 70, "b": 90, "c": 80, "fails": 95}
    cases = {name: await _full(here, days=n) for name, n in days.items()}
    trimmed = {"5": (50, 5), "9": (50, 9), "over": (61, 3)}
    trimmed |= {"later": (2, None), "never": (90, None)}
    for name, times in trimmed.items():
        cases[name] = await _trimmed(here, *times)
    due = await here.case()
    title = "UPDATE cases SET title = 'late' WHERE case_id = :c"
    await here.rows(title, c=cases["fails"])
    here.steps.seen.clear()

    run = await here.run(trim=True, max_cases=1)

    cleared = list(dict.fromkeys(case for _, case in here.calls))
    names = {case: name for name, case in cases.items()}
    assert [names[c] for c in cleared] == ["never", "b", "9", "5"]
    assert run.ends == Counter(archived=1) and await _rows(here, due)
    assert run.trims == Counter(bad=1, trimmed=1, left=2)
    assert run.clears == Counter(left=1, cleared=4)
    seen = here.steps.seen
    assert seen.index("mark") < seen.index("read content.json")

    here.now += DAY
    run = await here.run(trim=True, max_seconds=0)
    assert (run.trims, run.clears) == (Counter(left=2), Counter(left=4))
    run = await here.run(trim=True, only=cases["a"])
    assert (run.trims, run.clears) == (Counter(trimmed=1), Counter(cleared=1))


@on_sqlite
@pytest.mark.parametrize("days, fails", [(7, False), (8, True)])
async def test_the_clearing_again_has_the_time_that_is_left(trims, days, fails):
    """And a run without time for it fails once a case waits for more than 7 days."""
    here, case = trims, await _trimmed(trims, 30, days)
    await here.case()

    # Time for one archive, and the check of both.
    run = await here.run(trim=True, **_ticks(3))
    assert (run.ends, run.checks) == (Counter(archived=1), Counter(good=2))
    assert (run.clears, here.calls) == (Counter(left=1), [])
    assert run.oldest_uncleared == NOW - days * DAY
    assert (run.failed, run.wrong) == (fails, {})
    run = await here.run()  # without ``trim`` nothing is cleared, which is seen too
    assert (run.clears, run.failed) == (Counter(left=1), fails)

    run = await here.run(trim=True, **_ticks(3))
    assert (run.clears, run.failed) == (Counter(cleared=1), False)
    assert run.oldest_uncleared is None and here.calls[0] == (CLEARED[0], case)


async def test_no_line_of_a_run_holds_a_text_of_the_case(trims, moments, caplog):
    """Not of an error at the deletes, which can quote a row."""
    here, case = trims, await _full(trims)

    async def fail(n, what):
        if what.startswith("DELETE FROM"):
            moments.happens = None
            raise _refused(SECRET)

    moments.arm(fail)
    run = await here.run(trim=True)
    assert run.wrong == {case: "failed, an error, which the log has"}
    assert f"Case {case} was not trimmed: OperationalError" in caplog.text
    assert SECRET not in caplog.text + repr(run)
