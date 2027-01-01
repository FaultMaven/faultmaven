"""A replay deletes again what a restore brought back, and nothing else (#3566).

On the databases and record stores of ``test_finish_deletes_3566.py``: the real
stores of a composed container, then one made store at a time.
"""

from __future__ import annotations

import asyncio
import json
import time
from uuid import uuid4

import pytest
from sqlalchemy import insert, text

from faultmaven.api.middleware.idempotency import case_index_key
from faultmaven.config.idempotency_key import IDEMPOTENCY_ENTRY_PREFIX
from faultmaven.config.tenant_context import (
    get_current_enterprise_id,
    set_current_enterprise_id,
)
from faultmaven.infrastructure.concurrency.inflight import hold_case
from faultmaven.infrastructure.deletion_records.base import BeforeStart
from faultmaven.infrastructure.knowledge.knowledge_vector_store import KB_COLLECTION
from faultmaven.infrastructure.security.case_redaction import CaseRedactionContext
from faultmaven.infrastructure.tasks.replay_deletes import (
    Replay,
    ReplayStopped,
    replay_deletes,
)
from faultmaven.modules.case.domain.services.case_erasure import session_pointer_key
from faultmaven.modules.knowledge.domain.services import document_deletion
from tests.integration.test_deletion_mark_triggers import _TABLES
from tests.integration.test_deletion_records import (  # noqa: F401 - fixtures
    _POSTGRESQL,
    _REQUIRES_BOTO3,
    _record,
    bucket,
    db,
)
from tests.integration.test_document_delete_order_3566 import (  # noqa: F401
    DISCARDED,
    KEPT,
    order,
)
from tests.integration.test_finish_deletes_3566 import (  # noqa: F401
    GONE,
    _Eraser,
    composed,
    here,
)
from tests.integration.test_finish_deletes_3566 import KEPT as CASE_KEPT

pytestmark = [pytest.mark.integration]

OBJECTS = [pytest.param("object", marks=_REQUIRES_BOTO3)]
IN_OBJECTS = pytest.mark.parametrize("here", OBJECTS, indirect=True)
DONE = ("requested", "completed")


async def replay(here, start=None):  # noqa: F811
    finishers = {"case": here.service}
    if knowledge := getattr(here, "knowledge", None):
        finishers["document"] = knowledge
    listed = await here.records.list_completed()
    return await replay_deletes(listed, finishers, start)


async def completed(here, id, kind="document", enterprise=None, **ids):  # noqa: F811
    """Store a ``completed`` as the enterprise it names."""
    enterprise, before = enterprise or here.enterprises[0], get_current_enterprise_id()
    set_current_enterprise_id(enterprise)
    named = {"kind": kind, "state": "completed", "ids": ids}
    await here.records.write(_record(enterprise, id, uuid4().hex, **named))
    set_current_enterprise_id(before)


class _Restored:
    """The composed stores, what a restore puts in each, and what is in them."""

    def __init__(self, here, container):  # noqa: F811
        self.here, self.get = here, container.get_service
        self.case, self.document = "case_1a2b3c", str(uuid4())

    async def database(self):
        """The case with a conversion; the document with its share, draft and
        conversion; and one more draft, of a document not published yet."""
        here, enterprise = self.here, self.here.enterprises[0]
        self.case = await here.case(marked=False, records=())
        ids = {"enterprise_id": enterprise, "user_id": here.creators[enterprise]}
        self.pending, own = str(uuid4()), dict(ids)
        job = {"scope": "personal", "source_type": "document"}
        for name, fixed in (
            ("uploaded_files", {"upload_source": "conversion_source"}),
            ("conversion_jobs", {**job, "case_id": self.case}),
            ("knowledge_items", {"item_id": self.document}),
            ("uploaded_files", {"upload_source": "conversion_source"}),
            ("conversion_jobs", job),
            ("conversion_drafts", {"knowledge_item_id": self.document}),
            ("uploaded_files", {"upload_source": "conversion_source"}),
            ("conversion_jobs", job),
            ("conversion_drafts", {"id": self.pending, "knowledge_item_id": None}),
        ):
            if name == "uploaded_files":  # another conversion begins
                ids = dict(own)
            row = here.world.row(name, ids, **fixed)
            await here.world.run(insert(_TABLES[name]).values(row))

    async def files(self):
        files = self.get("file_storage_service")
        await files.store_file(b"x", "a.log", self.enterprise, self.case, "text/plain")

    async def vectors(self):
        self.get("case_vector_store").client.create_collection(f"case_{self.case}")
        kb = self.get("knowledge_vector_store").client
        of = [{"parent_document_id": self.document}, {"parent_document_id": "live"}]
        kb.get_or_create_collection(KB_COLLECTION).add(
            ids=["gone#0", "live#0"],
            embeddings=[[0.1] * 4] * 2,
            metadatas=of,
            documents=["c"] * 2,
        )

    async def redis(self):
        redis, entry = self.get("redis_client"), f"{IDEMPOTENCY_ENTRY_PREFIX}k-12345678"
        for case in (self.case, "case_live"):
            await self.get("session_store").set(session_pointer_key(case), case)
            await redis.set(f"{CaseRedactionContext.REDIS_KEY_PREFIX}:{case}", "pii")
            index = case_index_key(IDEMPOTENCY_ENTRY_PREFIX, case)
            await redis.zadd(index, {f"{entry}-{case}": time.time() + 900})
            await redis.set(f"{entry}-{case}", "answer")

    async def left(self):
        """Everything of the two subjects, in every store."""
        tables = "cases resource_shares conversion_jobs conversion_drafts"
        found = []
        for name in f"{tables} knowledge_items uploaded_files".split():
            query = (
                f"SELECT count(*) FROM {name} WHERE enterprise_id = :e"  # noqa: S608
            )
            found += [name] * (await self.here.rows(query, e=self.enterprise))[0][0]
        prefix = f"{self.enterprise}/{self.case}/"
        found += await self.get("file_storage_service").backend.list_keys(prefix=prefix)
        found += [
            c.name
            for c in self.get("case_vector_store").client.list_collections()
            if self.case in c.name
        ]
        kb = self.get("knowledge_vector_store").client
        chunks = kb.get_or_create_collection(KB_COLLECTION)
        found += chunks.get(where={"parent_document_id": self.document})["ids"]
        redis = await self.get("redis_client").keys(f"*{self.case}*")
        # The delete's own tombstone lapses by itself.
        return found + [k for k in redis if not k.startswith("case-deleting:")]


STORES = ("database", "files", "vectors", "redis")


@IN_OBJECTS
@pytest.mark.parametrize("restored", [*((s,) for s in STORES), STORES], ids=str)
async def test_what_a_restore_brought_back_is_gone(
    here, composed, reset_container, restored  # noqa: F811
):
    """Each store restored alone, and all of them. Without the database, the
    enterprise has no row either."""
    here.service, _ = await composed()
    here.knowledge = reset_container.get_knowledge_service()
    here.service.deletion_records = here.records
    here.knowledge._deletion_records = here.records
    world = _Restored(here, reset_container)
    database = "database" in restored
    world.enterprise = here.enterprises[0] if database else "ent_gone"
    for store in restored:
        await getattr(world, store)()
    ids = {"drafts": [world.pending]} if database else {}
    await completed(here, world.case, "case", world.enterprise)
    await completed(here, world.document, enterprise=world.enterprise)
    await completed(here, "never_published", enterprise=world.enterprise, **ids)
    assert await world.left()

    assert await replay(here, BeforeStart()) == Replay(replayed=3)

    assert await world.left() == []
    if "vectors" in restored:
        kb = world.get("knowledge_vector_store").client
        assert kb.get_collection(KB_COLLECTION).get()["ids"] == ["live#0"]
    if "redis" in restored:
        assert len(await world.get("redis_client").keys("*case_live*")) >= 4
    assert await replay(here) == Replay(replayed=3)


@IN_OBJECTS
async def test_an_archive_that_lands_after_a_delete_goes_with_the_next_pass(
    here, composed, reset_container  # noqa: F811
):
    """Archiving that had lost the gate writes its objects after the delete cleared
    the stores for the last time (#3576)."""
    here.service, _ = await composed()
    here.service.deletion_records = here.records
    files = reset_container.get_service("file_storage_service")
    enterprise = here.enterprises[0]
    case, live = [await here.case(marked=False, records=()) for _ in range(2)]
    creator = here.creators[enterprise]
    assert await here.service.hard_delete_case(case, creator) == "deleted"
    for each in (case, live):
        key = files.archive_key(enterprise, each, str(uuid4()), "content.json")
        await files.store_archive_object(enterprise, each, key, b"x", "text/plain")
    assert await files.list_archive_keys(enterprise, case)

    assert await replay(here) == Replay(replayed=1)

    assert await files.list_archive_keys(enterprise, case) == []
    assert len(await files.list_archive_keys(enterprise, live)) == 1


async def test_a_recorded_draft_goes_and_a_conversion_in_use_stays(order):  # noqa: F811
    """The backup holds the drafts, and no row of the documents deleted later."""
    alone, other, shared, idle = [
        (
            await order.add(
                "conversion_jobs",
                source_type="case",
                scope="personal",
                live_case_id=f"case_{n}",
                source_file_id=(
                    await order.add("uploaded_files", upload_source="conversion_source")
                )["file_id"],
            )
        )["id"]
        for n in range(4)
    ]
    first = [await order.draft(job) for job in (alone, other)]
    second = [await order.draft(job) for job in (alone, other)]
    of_shared, of_idle = await order.draft(shared), await order.draft(idle)
    await order.draft(shared, order.id)
    await order.draft(idle, order.id, status="discarded")
    asked = await order.draft(shared)
    # Each record names a conversion that a draft of the other still uses.
    named = {"drafts": [*first, of_shared, of_idle], "conversions": [other]}
    await completed(order, "doc_1", **named)
    named = {"drafts": second, "conversions": [alone, shared]}
    await completed(order, "doc_2", **named)
    await order.records.write(
        _record(order.enterprise, kind="document", ids={"drafts": [asked]})
    )

    assert await replay(order, BeforeStart()) == Replay(replayed=2)

    query = "SELECT id, live_case_id FROM conversion_jobs WHERE enterprise_id = :e"
    jobs = dict(await order.rows(query, e=order.enterprise))
    assert set(jobs) == {order.job, shared, idle}
    assert (jobs[shared], jobs[idle]) == ("case_2", None)
    query = "SELECT id FROM conversion_drafts WHERE enterprise_id = :e"
    drafts = {id for (id,) in await order.rows(query, e=order.enterprise)}
    assert asked in drafts and not drafts & {*first, *second, of_shared, of_idle}
    # The document, its share, its draft and three more; three jobs and sources.
    assert await order.left() == (1, 1, 4, 3, 3)


async def drafts_left(order):  # noqa: F811
    query = "SELECT id FROM conversion_drafts WHERE enterprise_id = :e"
    return {id for (id,) in await order.rows(query, e=order.enterprise)}


async def test_a_recorded_draft_that_a_live_document_names_stays(order):  # noqa: F811
    """Published again while the data was back: only its other draft goes."""
    pending = await order.draft(order.job)
    named = {"drafts": [order.draft_id, pending], "conversions": [order.job]}
    await completed(order, "doc_1", **named)

    assert await replay(order, BeforeStart()) == Replay(replayed=1)

    assert await order.left() == (1, 1, 1, 1, 1) and not await order.marked()
    assert await order.draft_now() == ("verified", True, True)
    # The case's key stays too, when the kept draft is all that a record names.
    await completed(order, "doc_2", drafts=[order.draft_id])
    assert await replay(order, BeforeStart()) == Replay(replayed=2)
    assert await order.draft_now() == ("verified", True, True)
    # Marked, it names no document in use: its text goes with the record's.
    await order.mark(order.id)
    assert await replay(order, BeforeStart()) == Replay(replayed=2)
    assert await order.left() == (1, 1, 0, 0, 0)


async def test_a_recorded_draft_that_a_marked_document_names_goes(order):  # noqa: F811
    """Its conversion stays, for a draft that no record names."""
    live = await order.draft(order.job)
    await completed(order, "doc_1", drafts=[order.draft_id])
    await order.mark(order.id)

    assert await replay(order, BeforeStart()) == Replay(replayed=1)

    assert await drafts_left(order) == {live}
    assert await order.left() == (1, 1, 1, 1, 1)


@pytest.mark.parametrize("own_first", [True, False])
async def test_a_document_that_waits_for_its_replay_keeps_its_draft_until_then(
    order, own_first  # noqa: F811
):
    named = {"drafts": [order.draft_id], "conversions": [order.job]}
    await completed(order, "doc_1", **named)
    await completed(order, order.id)
    listed = await order.records.list_completed()
    listed.sort(key=lambda c: c.subject.id == order.id, reverse=own_first)

    left = []
    for each in listed:
        done = await replay_deletes([each], {"document": order.knowledge})
        assert done == Replay(replayed=1)
        left.append(await order.left())

    assert left == [(0,) * 5 if own_first else (1,) * 5, (0,) * 5]


@pytest.mark.parametrize("db", [_POSTGRESQL], indirect=True)
async def test_a_publish_that_commits_meanwhile_is_seen(order, db):  # noqa: F811
    """It holds its draft, and no lock on the conversion."""
    pending = await order.draft(order.job)
    await completed(order, "doc_1", drafts=[pending], conversions=[order.job])
    publish = "UPDATE conversion_drafts SET knowledge_item_id = :i WHERE id = :d"
    async with order.world.engine.begin() as other:
        await other.execute(text(publish), {"i": order.id, "d": pending})
        replaying = asyncio.create_task(replay(order, BeforeStart()))
        await order.waiting(1)
    assert await replaying == Replay(replayed=1)
    assert await drafts_left(order) == {order.draft_id, pending}


@pytest.mark.parametrize("state", ["pending", "discarded", "published", "unknown"])
async def test_a_start_waits_for_the_drafts_that_a_record_names(
    order, monkeypatch, state  # noqa: F811
):
    """The document has no row, and its drafts could not be deleted."""
    status = "discarded" if state == "discarded" else "draft"
    draft = await order.draft(order.job, status=status)
    named = order.draft_id if state == "published" else draft
    await completed(order, "doc_1", drafts=[named])

    async def failing(session, *_):
        raise PermissionError("DELETE")

    monkeypatch.setattr(document_deletion, "delete_recorded_drafts", failing)
    if state == "unknown":
        monkeypatch.setattr(document_deletion, "recorded_draft_in_use", failing)
    if state in ("pending", "unknown"):
        with pytest.raises(ReplayStopped, match="doc_1 could not be closed"):
            await replay(order, BeforeStart())
    else:
        assert await replay(order, BeforeStart()) == Replay(failed=1)
    assert await replay(order) == Replay(failed=1)
    assert draft in await drafts_left(order)


@IN_OBJECTS
@pytest.mark.parametrize("before_start", [True, False])
@pytest.mark.parametrize("kind", ["case", "document"])
async def test_a_record_that_is_not_confirmed_ends_the_pass(
    order, bucket, monkeypatch, kind, before_start  # noqa: F811
):
    """At the first, with no second try and no probe. The store lists and reads."""
    if kind == "case":
        for _ in range(2):
            await order.case(marked=False, records=DONE)
    else:
        for id in (order.id, await order.document()):
            await completed(order, id)
    bucket.checksum = "AAAA"
    writes, write = [], order.records.write

    async def counted(record, **kwargs):
        writes.append(record.subject.id)
        await write(record, **kwargs)

    monkeypatch.setattr(order.records, "write", counted)
    with pytest.raises(ReplayStopped, match="^a record cannot be written: .*Deletion"):
        await replay(order, BeforeStart() if before_start else None)

    assert len(writes) == 1
    assert len(order.eraser.cleared) + order.store.runs.total() == 1


async def test_only_a_completed_is_replayed(order):  # noqa: F811
    """Asked for and never marked: the case and the document stay whole."""
    case = await order.case(marked=False)
    await order.records.write(_record(order.enterprise, order.id, kind="document"))

    assert await replay(order, BeforeStart()) == await replay(order) == Replay()

    assert await order.left() == (1, 2, 1, 1, 1) and not order.store.runs
    assert await order.left_of_case(case) == CASE_KEPT and not order.eraser.cleared
    await completed(order, order.id)
    await completed(order, case, "case")
    assert await replay(order) == Replay(replayed=2)
    assert await order.left() == (0, 0, 0, 0, 0)


@pytest.fixture
def traces(here):  # noqa: F811
    """The trace store, cleared first."""
    traces = _Eraser()
    traces.store_name = "llm_traces"
    here.service.store_erasers = (traces, here.eraser)
    return traces


@pytest.mark.parametrize("before_start", [True, False])
async def test_a_subject_that_fails_stays_marked_and_the_others_go(
    here, caplog, before_start  # noqa: F811
):
    """Before a start this is not a reason to stop."""
    broken, *others = [await here.case(marked=False, records=DONE) for _ in range(3)]
    here.eraser.broken.add(broken)

    done = await replay(here, BeforeStart() if before_start else None)

    assert done == Replay(replayed=2, failed=1)
    assert [await here.left(c) for c in others] == [GONE, GONE]
    assert await here.left(broken) == CASE_KEPT
    assert await here.service.marked_for_deletion(here.enterprises[0]) == {broken}
    assert caplog.text.count(f"case {broken} was not replayed: ConnectionError") == 2
    # Each failure was followed by a question about a case that does not exist.
    assert sum(c.startswith("probe_") for c in here.eraser.cleared) == 2
    assert "secret-host" not in caplog.text
    here.eraser.broken.clear()
    assert await replay(here) == Replay(replayed=3)
    assert await here.left(broken) == GONE


@pytest.mark.parametrize("fault", ["down", "hangs"])
async def test_a_store_that_cannot_be_used_ends_the_pass(
    here, monkeypatch, fault  # noqa: F811
):
    cases, asked = [await here.case(marked=False, records=DONE) for _ in range(2)], []

    async def erase_case(case_id, enterprise_id):
        asked.append(case_id)
        if fault == "hangs":
            await asyncio.Event().wait()
        raise ConnectionError("s3://secret-host")

    monkeypatch.setattr(here.eraser, "erase_case", erase_case)
    named = {"hangs": "TimeoutError"}.get(fault, "ConnectionError")
    with pytest.raises(ReplayStopped, match=f"^a store cannot be used: {named}"):
        await replay(here, BeforeStart(store_seconds=0.05))

    assert len(asked) == 2 and asked[1].startswith("probe_")
    assert [await here.left(c) for c in cases] == [CASE_KEPT] * 2


async def test_a_subject_that_could_not_be_closed_stops_a_start(
    order, monkeypatch  # noqa: F811
):
    case = await order.case(marked=False, records=DONE)

    async def refused(id):
        raise PermissionError("UPDATE")

    for owner, name, id in (
        (order.service.repository, "mark_deleting", case),
        (order.knowledge, "_mark_deleting", order.id),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(owner, name, refused)
            if id == order.id:
                await completed(order, id)
            with pytest.raises(ReplayStopped, match=f"{id} could not be closed"):
                await replay(order, BeforeStart())
            assert (await replay(order)).failed == 1  # the schedule goes on
        await replay(order)
    # With no row there is nothing to serve, so a start goes on.
    monkeypatch.setattr(order.knowledge, "_mark_deleting", refused)
    monkeypatch.setattr(order.service.repository, "mark_deleting", refused)
    assert await replay(order, BeforeStart()) == Replay(failed=2)


async def test_a_trace_store_that_is_down_holds_up_no_start(here, traces):  # noqa: F811
    """Only a case with a row has traces to clear. The first failure is the last call."""
    cases = [await here.case(marked=False, records=DONE) for _ in range(2)]
    await completed(here, "case_gone", "case")
    calls = []

    async def erase_case(case_id, enterprise_id):
        calls.append(case_id)
        raise ConnectionError("traces")

    working, traces.erase_case = traces.erase_case, erase_case
    # On the schedule it fails its case, which stays marked.
    assert await replay(here) == Replay(replayed=1, failed=2)
    assert set(calls) == set(cases)
    calls.clear()

    start = BeforeStart()
    assert await replay(here, start) == Replay(replayed=3)
    assert start.kept_traces == set(cases) and len(calls) == 1
    assert [await here.left(c) for c in cases] == [GONE, GONE]

    traces.erase_case = working
    again = await here.case(marked=False, records=DONE)
    start = BeforeStart()
    assert await replay(here, start) == Replay(replayed=4)
    assert traces.cleared == [again] and not start.kept_traces


async def test_a_case_in_use_is_marked_and_left(here):  # noqa: F811
    case = await here.case(marked=False, records=DONE)
    lease = await hold_case(here.redis, (here.enterprises[0], case))

    assert await replay(here, BeforeStart()) == Replay(later=1)

    assert await here.left(case) == CASE_KEPT and not here.eraser.cleared
    assert await here.service.marked_for_deletion(here.enterprises[0]) == {case}
    await lease.release()
    assert await replay(here) == Replay(replayed=1)


@IN_OBJECTS
async def test_a_record_that_cannot_be_read_still_replays_its_key(
    order, bucket  # noqa: F811
):
    await completed(order, order.id, drafts=["d1"])
    (key,) = bucket.objects
    whole, bucket.objects[key] = bucket.objects[key], "{"  # not its checksum

    assert await replay(order, BeforeStart()) == Replay(failed=1)

    assert await order.left() == (0, 0, 0, 0, 0) and order.store.held == {}
    assert json.loads(whole)["subject"]["id"] == order.id


@IN_OBJECTS
async def test_a_replay_covers_every_enterprise_and_ends_in_its_own(here):  # noqa: F811
    cases = [await here.case(e, marked=False, records=DONE) for e in here.enterprises]
    set_current_enterprise_id("ent_elsewhere")

    assert await replay(here, BeforeStart()) == Replay(replayed=2)

    assert get_current_enterprise_id() == "ent_elsewhere"
    assert [await here.left(c) for c in cases] == [GONE, GONE]
