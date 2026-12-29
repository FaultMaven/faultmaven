"""The store for the record of a delete (ADR-022, #3566): one list of behaviours,
passed by every adapter, and the count of the marked deletes.

The database adapter runs on SQLite, and on PostgreSQL (CI's postgres job) as a
role row security applies to. The object store is a server on a loopback port.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import re
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import ANY
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import insert, make_url, text
from sqlalchemy.ext.asyncio import create_async_engine

from faultmaven.api.dependencies import deletion_records_status
from faultmaven.config.settings import (
    DeletionRecordsSettings,
    DeletionReplaySettings,
)
from faultmaven.config.tenant_context import (
    get_current_enterprise_id,
    set_current_enterprise_id,
)
from faultmaven.container.providers.infrastructure import create_deletion_records
from faultmaven.infrastructure.deletion_records.base import (
    DeletionRecord,
    DeletionRecordsError,
    Subject,
)
from faultmaven.infrastructure.deletion_records.database import DatabaseDeletionRecords
from faultmaven.infrastructure.deletion_records.marked import Marked, count_marked
from faultmaven.infrastructure.persistence import database
from tests.integration.security.conftest import (
    _execute,
    alembic_on,
    create_limited_role,
    database_of_its_own,
    drop_limited_role,
    limited_url,
)
from tests.integration.test_deletion_mark_triggers import _TABLES, _World
from tests.utils import reset_settings_singleton

pytestmark = [pytest.mark.integration]

_PG = os.environ.get("DATABASE_URL", "").startswith("postgresql")
_BOTO3 = importlib.util.find_spec("boto3")
_REQUIRES_BOTO3 = pytest.mark.skipif(
    _BOTO3 is None or _BOTO3.origin is None, reason="boto3 is a cloud-only dependency"
)
_POSTGRESQL = pytest.param(
    "postgresql",
    marks=[
        pytest.mark.postgres,
        pytest.mark.security,
        pytest.mark.skipif(not _PG, reason="set DATABASE_URL to a PG instance"),
    ],
)
_GRANT = "EXECUTE ON FUNCTION public.deletion_marks_older_than(interval)"


async def _reopen(monkeypatch, url: str) -> None:
    """Point the application's engine at ``url``."""
    await database.close_database()
    monkeypatch.setenv("DATABASE_URL", url)
    reset_settings_singleton()


@asynccontextmanager
async def _database(kind, tmp_path, monkeypatch):
    enterprise, before = f"ent_{uuid4().hex[:8]}", get_current_enterprise_id()
    owner, role = os.environ.get("DATABASE_URL"), f"fm_rec_{uuid4().hex[:8]}"
    if kind == "sqlite":
        owner = f"sqlite+aiosqlite:///{tmp_path / 'records.db'}"
        url = owner
        result = alembic_on(owner, "upgrade head")
        assert result.returncode == 0, result.stderr
    else:
        await create_limited_role(owner, role, "fm_rec_pw")
        await _execute(owner, f"GRANT {_GRANT} TO {role}")
        url = limited_url(owner, role, "fm_rec_pw")
    await _reopen(monkeypatch, url)
    set_current_enterprise_id(enterprise)
    yield SimpleNamespace(kind=kind, owner=owner, role=role, enterprise=enterprise)
    await database.close_database()
    set_current_enterprise_id(before)
    monkeypatch.undo()
    reset_settings_singleton()
    if kind == "postgresql":
        await drop_limited_role(owner, role)


@pytest.fixture(params=["sqlite", _POSTGRESQL])
async def db(request, tmp_path, monkeypatch):
    """The application's engine on a migrated database, bound to a new enterprise."""
    async with _database(request.param, tmp_path, monkeypatch) as db:
        yield db


class _Bucket(BaseHTTPRequestHandler):
    """An S3-compatible bucket: ``writer`` may only create, ``lister`` only read,
    two keys a page. ``server.answer`` replaces every answer with a status and the
    page an ordinary web server sends, and ``server.silent`` with nothing.
    ``server.cut`` ends every listing early, and ``server.name`` is its Name.
    ``server.checksum`` is returned in place of the one sent. ``server.read``
    gives the status, the body and, for one that is cut off, the length announced for
    a read of an object. It sends the checksum stored, as a store does."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        pass

    def _reply(self, status: int, body="", checksum="", length=None) -> None:
        self.send_response(status)
        # An open connection would leave its thread to a later test's count of them.
        self.send_header("Connection", "close")
        self.send_header("ETag", f'"{hashlib.md5(body.encode()).hexdigest()}"')
        if checksum:
            self.send_header("x-amz-checksum-sha256", checksum)
        self.send_header("Content-Length", str(length or len(body.encode())))
        self.end_headers()
        self.wfile.write(body.encode())

    def _refused(self, key_id: str) -> bool:
        self.server.requests += 1
        if self.server.silent:
            self.server.released.wait(30)
            self.close_connection = True
        elif self.server.answer:
            page = "<html><body>Hello</body></html>"
            self._reply(self.server.answer, page)
        elif f"Credential={key_id}/" not in self.headers["Authorization"]:
            self._reply(403)
        else:
            return False
        return True

    def do_PUT(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self._refused("writer"):
            return
        digest = base64.b64encode(hashlib.sha256(body).digest()).decode()
        create_only = self.headers["If-None-Match"] == "*"
        if not create_only or self.headers["x-amz-checksum-sha256"] != digest:
            self._reply(400)
        elif self.path in self.server.objects:
            self._reply(412, "<Error><Code>PreconditionFailed</Code></Error>")
        else:
            self.server.objects[self.path] = body.decode()
            self.server.checksums[self.path] = digest
            self._reply(200, checksum=self.server.checksum or digest)

    def do_GET(self) -> None:
        if self._refused("lister"):
            return
        if stored := self.server.objects.get(self.path):
            status, body, length = self.server.read(self.path, stored)
            checksum = status == 200 and self.server.checksums.get(self.path)
            self._reply(status, body, checksum, length)
            return
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        start = int(query.get("continuation-token", 0))
        keys = sorted(unquote(k).removeprefix("/bucket/") for k in self.server.objects)
        keys = [k for k in keys if k.startswith(query["prefix"])]
        page = f"<Name>{self.server.name}</Name>" + "".join(
            f"<Contents><Key>{k}</Key></Contents>" for k in keys[start : start + 2]
        )
        more = self.server.cut or len(keys) > start + 2
        if more and not self.server.cut:
            page += f"<NextContinuationToken>{start + 2}</NextContinuationToken>"
        page += f"<IsTruncated>{str(more).lower()}</IsTruncated>"
        self._reply(200, f"<ListBucketResult>{page}</ListBucketResult>")


@pytest.fixture
def bucket():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Bucket)
    server.objects, server.requests = {}, 0
    server.name, server.cut, server.checksum = "bucket", False, None
    server.answer, server.silent, server.released = None, False, threading.Event()
    server.checksums = {}
    server.read = lambda key, stored: (200, stored, None)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.released.set()
    server.shutdown()
    server.server_close()


def _object_store(server, **changes):
    from faultmaven.infrastructure.deletion_records import object_store

    settings = {
        "endpoint": f"http://127.0.0.1:{server.server_port}",
        "bucket": "bucket",
        "access_key_id": "writer",
        "secret_access_key": "unused",
        "list_access_key_id": "lister",
        "list_secret_access_key": "unused",
    }
    return object_store.ObjectStoreDeletionRecords(
        DeletionRecordsSettings(**{**settings, **changes})
    )


@pytest.fixture(
    params=["sqlite", _POSTGRESQL, pytest.param("object", marks=_REQUIRES_BOTO3)]
)
async def store(request, bucket, tmp_path, monkeypatch):
    """An adapter, the bodies it stored, and a way to make it refuse."""
    if request.param == "object":

        async def bodies():
            return [json.loads(body) for body in bucket.objects.values()]

        async def refuse():
            bucket.answer = 403

        yield SimpleNamespace(
            records=_object_store(bucket), bodies=bodies, refuse=refuse, enterprise="e1"
        )
        return

    async with _database(request.param, tmp_path, monkeypatch) as db:

        async def bodies():
            rows = await _execute(
                db.owner,
                "SELECT ids FROM deletion_records WHERE enterprise_id = :e",
                params={"e": db.enterprise},
            )
            return [json.loads(b) if isinstance(b, str) else b for (b,) in rows]

        async def refuse():
            withdrawn = f"REVOKE INSERT, SELECT ON deletion_records FROM {db.role}"
            if db.kind == "sqlite":
                withdrawn = "ALTER TABLE deletion_records RENAME TO gone"
            await _execute(db.owner, withdrawn)

        yield SimpleNamespace(
            records=DatabaseDeletionRecords(),
            bodies=bodies,
            refuse=refuse,
            enterprise=db.enterprise,
        )


def _record(enterprise="e1", id="", attempt="a1", state="requested", **more):
    subject = {"kind": "case", "id": id or uuid4().hex, "enterprise_id": enterprise}
    subject["kind"] = more.pop("kind", "case")
    values = {"subject": subject, "attempt_id": attempt, "state": state}
    return DeletionRecord(**{**values, "requested_by": "u1", **more})


async def test_the_first_record_of_a_state_is_kept_whole(store):
    assert store.records.last_write == (None, None)
    first = _record(store.enterprise, counts={"blobs": 2}, ids={"evidence": ["ev_1"]})
    await store.records.write(first)
    again = _record(store.enterprise, first.subject.id, counts={"blobs": 9})
    await store.records.write(again)  # confirmed, and changes nothing

    assert await store.bodies() == [
        {
            "record_id": first.record_id,
            "subject": first.subject.model_dump(),
            "attempt_id": "a1",
            "state": "requested",
            "created_at": first.created_at.isoformat().replace("+00:00", "Z"),
            "requested_by": "u1",
            "counts": {"blobs": 2},
            "ids": {"evidence": ["ev_1"]},
        }
    ]
    assert store.records.last_write.outcome == "written"


async def test_the_list_is_every_subject_requested_once(store):
    """A ``completed`` leaves none out: the row's commit after it can fail."""
    write, e = store.records.write, store.enterprise
    pending = [_record(e) for _ in range(5)]
    done = _record(e)
    for record in (
        *pending,
        _record(e, pending[0].subject.id, "a2"),
        done,
        _record(e, done.subject.id, "a2"),
        _record(e, done.subject.id, "a2", "completed"),
        # A document may have the id of a case that is gone.
        document := _record(e, done.subject.id, kind="document"),
        _record(e, state="completed"),
    ):
        await write(record)

    requested = await store.records.list_requested()

    def key(subject: Subject):
        return (subject.kind, subject.id, subject.enterprise_id)

    expected = [r.subject for r in (*pending, done, document)]
    assert sorted(requested, key=key) == sorted(expected, key=key)


async def test_the_enterprises_with_a_record_are_listed_with_all_their_ids(store):
    write, e = store.records.write, store.enterprise
    for record in (
        _record(e, e, kind="enterprise", ids={"accounts": ["u1"]}),
        _record(e, e, "a2", kind="enterprise", ids={"accounts": ["u2"]}),
        _record(e),
        _record(e, state="completed", kind="document"),
    ):
        await write(record)
    (asked,) = await store.records.list_erasures()
    assert (asked.subject.kind, asked.subject.id) == ("enterprise", e)
    assert (asked.completed, asked.unread) == (False, False)
    assert asked.ids == {"accounts": {"u1", "u2"}}

    gone = {"accounts": ["u1"], "invitations-e2": ["i1"]}
    await write(_record(e, e, "a3", "completed", kind="enterprise", ids=gone))
    (ended,) = await store.records.list_erasures()
    assert ended.completed and ended.ids["accounts"] == {"u1", "u2"}
    assert ended.ids["invitations-e2"] == {"i1"}


async def test_the_completed_are_listed_once_with_the_ids_a_document_names(store):
    write, e = store.records.write, store.enterprise
    ids = {"drafts": ["d1"], "conversions": ["j1"]}
    gone, doc = uuid4().hex, uuid4().hex  # the records outlive the test
    for record in (
        _record(e, gone, state="completed", ids={"drafts": ["not-read"]}),
        _record(e, gone, "a2", "completed"),
        _record(e, doc, kind="document", state="completed", ids=ids),
        _record(e, doc, "a2", "completed", kind="document", ids={"drafts": ["d2"]}),
        _record(e, kind="document"),
    ):
        await write(record)

    listed = {c.subject.id: c for c in await store.records.list_completed()}

    assert set(listed) == {gone, doc} and not listed[gone].ids
    assert listed[doc].ids == {"drafts": {"d1", "d2"}, "conversions": {"j1"}}
    assert not listed[doc].unread
    await store.refuse()
    with pytest.raises(Exception):  # noqa: B017 - each store's own error
        await store.records.list_completed()


_NO_KEY = "<Error><Code>NoSuchKey</Code></Error>"
_NO_BUCKET = "<Error><Code>NoSuchBucket</Code></Error>"


@pytest.fixture
async def three(bucket):
    """The ``completed`` of two documents, the first with two."""
    records = _object_store(bucket)
    for id, attempt in (("cut", "a1"), ("cut", "a2"), ("whole", "a1")):
        named = {"kind": "document", "state": "completed", "ids": {"drafts": ["d1"]}}
        await records.write(_record("e1", id, attempt, **named))
    return records


@_REQUIRES_BOTO3
@pytest.mark.parametrize(
    "answer",
    [
        lambda body: (200, body.replace("e1", "e2"), None),
        lambda body: (200, body[:20], None),
        lambda body: (200, "", None),
        lambda body: (404, _NO_KEY, None),
    ],
    ids=["altered", "cut", "emptied", "missing"],
)
async def test_an_answer_about_one_record_marks_its_own_document(bucket, three, answer):
    bucket.read = lambda key, body: (
        answer(body) if "/cut/a1" in key else (200, body, None)
    )
    listed = {c.subject.id: c for c in await three.list_completed()}
    assert listed["cut"].unread and not listed["whole"].unread
    assert listed["cut"].ids == listed["whole"].ids == {"drafts": {"d1"}}


@_REQUIRES_BOTO3
@pytest.mark.parametrize(
    "first, second, end",
    [
        ("damaged", "whole", "read"),
        ("short", "whole", "read"),
        ("short", "short", "raised"),
        ("damaged", "short", "raised"),
        ("short", "damaged", "unread"),
    ],
)
async def test_a_body_that_does_not_arrive_whole_is_read_again_once(
    bucket, three, first, second, end
):
    """``short``: the connection breaks in the middle. The second read decides."""
    reads = []

    def read(key, body):
        if "/cut/a1" not in key:
            return 200, body, None
        reads.append(key)
        ways = {"damaged": (body[:20], None), "short": (body[:20], len(body))}
        return 200, *ways.get((first, second)[len(reads) - 1], (body, None))

    bucket.read = read
    if end == "raised":
        with pytest.raises(Exception, match="IncompleteRead"):
            await three.list_completed()
    else:
        listed = {c.subject.id: c for c in await three.list_completed()}
        assert listed["cut"].unread == (end == "unread")
    assert len(reads) == 2


@_REQUIRES_BOTO3
async def test_a_record_that_is_no_record_marks_its_own_document(bucket, three):
    key, *_ = [key for key in bucket.objects if "/cut/a1" in key]
    bucket.objects[key], bucket.checksums[key] = '{"record_id": "', ""
    listed = {c.subject.id: c for c in await three.list_completed()}
    assert listed["cut"].unread and not listed["whole"].unread


@_REQUIRES_BOTO3
@pytest.mark.parametrize(
    "answer",
    [
        *((status, "", None) for status in (401, 403, 404, 500, 503)),
        (404, _NO_BUCKET, None),
    ],
    ids=str,
)
async def test_any_other_answer_to_a_read_is_the_stores(bucket, three, answer):
    """At once: only the client's own second try, after a 5xx."""
    reads = []

    def read(key, body):
        reads.append("/cut/a1" in key)
        return answer if reads[-1] else (200, body, None)

    bucket.read = read
    with pytest.raises(Exception):  # noqa: B017 - the client's own
        await three.list_completed()
    assert sum(reads) == (2 if answer[0] >= 500 else 1)


async def test_a_write_the_store_did_not_confirm_raises(store):
    await store.refuse()
    record = _record(store.enterprise)

    with pytest.raises(DeletionRecordsError) as refusal:
        await store.records.write(record)
    assert record.subject.id not in str(refusal.value)
    assert store.records.last_write.outcome == "unconfirmed"
    with pytest.raises(Exception):  # noqa: B017 - each store's own error
        await store.records.list_requested()


async def test_a_record_joins_the_callers_transaction(db):
    records = DatabaseDeletionRecords()
    kept, undone = _record(db.enterprise), _record(db.enterprise)
    async with database.get_db_session() as session:
        await records.write(kept, session=session)
    with pytest.raises(ZeroDivisionError):
        async with database.get_db_session() as session:
            await records.write(undone, session=session)
            1 / 0
    assert await records.list_requested() == [kept.subject]


@_REQUIRES_BOTO3
@pytest.mark.parametrize("fault", [{"answer": 500}, {"silent": True}], ids=str)
async def test_an_object_store_that_fails_or_hangs_raises(bucket, monkeypatch, fault):
    from faultmaven.infrastructure.deletion_records import object_store

    assert object_store.TIMEOUTS == {"connect_timeout": 3, "read_timeout": 5}
    monkeypatch.setitem(object_store.TIMEOUTS, "read_timeout", 0.2)
    vars(bucket).update(fault)
    records = _object_store(bucket)
    with pytest.raises(DeletionRecordsError):
        await records.write(_record())
    assert bucket.requests == 2
    assert records.last_write.outcome == "unconfirmed"


@_REQUIRES_BOTO3
@pytest.mark.parametrize("answer, why", [(200, "no such checksum"), (412, "Client")])
async def test_an_ordinary_web_server_stores_and_lists_nothing(bucket, answer, why):
    bucket.answer = answer
    records = _object_store(bucket)
    with pytest.raises(DeletionRecordsError, match=why):
        await records.write(_record())
    assert records.last_write.outcome == "unconfirmed"
    with pytest.raises(Exception):  # noqa: B017 - a 412 is the client's own error
        await records.list_requested()


@_REQUIRES_BOTO3
async def test_a_write_answered_with_another_checksum_is_unconfirmed(bucket):
    other = hashlib.sha256(b"other").digest()
    bucket.checksum = base64.b64encode(other).decode()
    records = _object_store(bucket)
    with pytest.raises(DeletionRecordsError, match="no such checksum"):
        await records.write(_record())
    assert records.last_write.outcome == "unconfirmed"


@_REQUIRES_BOTO3
@pytest.mark.parametrize("fault", [{"name": "other"}, {"cut": True}], ids=str)
async def test_a_listing_that_is_not_the_whole_bucket_raises(bucket, fault):
    vars(bucket).update(fault)
    with pytest.raises(DeletionRecordsError):
        await _object_store(bucket).list_requested()


@_REQUIRES_BOTO3
@pytest.mark.parametrize(
    "stray",
    [
        "case/",
        "case/e1/c1/",
        "case/e1/c1/a1",
        "case/e1/c1/a1.json",
        "case/e1/c1/a1.started.json",
        "case/e1/c1/a1.completed.json.bak",
        "case/e1/c1/old/a1.completed.json",
        "team/e1/c1/a1.completed.json",
    ],
)
async def test_a_stray_key_is_passed_over_and_counted(bucket, caplog, stray):
    records = _object_store(bucket)
    await records.write(record := _record(id="c1"))
    bucket.objects[f"/bucket/records/v1/{stray}"] = ""
    bucket.objects["/bucket/records/v1/another"] = ""

    caplog.set_level("DEBUG", logger="faultmaven")
    caplog.clear()
    assert await records.list_requested() == [record.subject]
    assert [m for name, _, m in caplog.record_tuples if name.startswith("faultm")] == [
        "2 keys listed are not deletion records"
    ]


@_REQUIRES_BOTO3
async def test_two_enterprises_do_not_share_an_object(bucket):
    records = _object_store(bucket)
    first, second = _record("e1", "c1"), _record("e2", "c1")
    for record in (first, second):
        await records.write(record)
    assert len(bucket.objects) == 2
    listed = await records.list_requested()
    assert {s.enterprise_id for s in listed} == {"e1", "e2"}


@_REQUIRES_BOTO3
def test_the_tenancy_chooses_the_adapter_and_a_job_may_name_no_store():
    def built(tenancy, **store):
        records = DeletionRecordsSettings(**store)
        providers = SimpleNamespace(tenant_provider=tenancy)
        return create_deletion_records(
            SimpleNamespace(providers=providers, deletion_records=records)
        )

    store = {"endpoint": "http://127.0.0.1", "bucket": "b", "access_key_id": "k"}
    assert built("single").adapter == "database"
    assert built("multi", **store, secret_access_key="s").adapter == "object_store"
    assert built("multi", **store) is None
    store["secret_access_key"] = "s"
    for unusable in (
        {"endpoint": "records.example.com"},
        {"endpoint": "http://a_b"},
        {"region": "us east"},
    ):
        assert built("multi", **{**store, **unusable}) is None


@_REQUIRES_BOTO3
@pytest.mark.parametrize("secret", [None, " "])
async def test_listing_without_its_own_key_says_what_is_missing(bucket, secret):
    records = _object_store(bucket, list_secret_access_key=secret)
    with pytest.raises(DeletionRecordsError, match="DELETION_RECORDS_LIST_ACCESS_KEY"):
        await records.list_requested()
    assert bucket.requests == 0


@pytest.mark.parametrize(
    "content",
    [
        {"id": "Payment outage in checkout"},
        {"id": "logs/app.log"},
        {"id": ".."},
        {"id": "report.pdf"},
        {"id": "x" * 129},
        {"attempt": "a1\n"},
        {"requested_by": "someone@example.com"},
        {"requested_by": "john.doe"},
        {"ids": {"evidence": ["logs/app.log"]}},
        {"ids": {"file name": ["ev_1"]}},
        {"counts": {"blobs": "app.log"}},
        {"counts": {"blobs": True}},
        {"created_at": datetime(2026, 12, 27)},
        {"title": "Payment outage"},
    ],
    ids=str,
)
def test_a_record_holds_ids_and_numbers_only(content):
    with pytest.raises(ValidationError) as refusal:
        _record(**content)
    assert not re.search("Payment|app.log|someone|report|doe", str(refusal.value))


@pytest.fixture
async def marked(db):
    """In each of two enterprises: a case and a document marked two hours ago and
    a case marked now. Returns the counts from before."""
    before, enterprises = await count_marked(hours=1), [db.enterprise, uuid4().hex[:8]]
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    engine = create_async_engine(make_url(db.owner))
    world = _World(engine)
    for enterprise in enterprises:
        ids = {"enterprise_id": enterprise}
        for name, since in (
            ("enterprises", None),
            ("organizations", None),
            ("users", None),
            ("cases", old),
            ("knowledge_items", old),
            ("cases", datetime.now(timezone.utc)),
        ):
            fixed = {"deleting_since": since} if since else {}
            ids.pop("case_id", None)
            values = world.row(name, ids, **fixed)
            await world.run(insert(_TABLES[name]).values(values))
    yield before
    for enterprise in enterprises:
        for name in ("cases", "users", "enterprises"):
            await world.run(
                f"DELETE FROM {name} WHERE enterprise_id = :e", {"e": enterprise}
            )
    await engine.dispose()


async def test_the_marks_over_an_hour_are_counted_in_every_enterprise(db, marked):
    expected = Marked(marked.cases + 2, marked.documents + 2)
    assert await count_marked(hours=1) == expected
    if db.kind == "postgresql":  # which this role cannot count for itself
        async with database.get_db_session() as session:
            seen = "SELECT count(*) FROM cases WHERE deleting_since IS NOT NULL"
            assert await session.scalar(text(seen)) == 2


async def test_a_count_that_failed_is_null_and_says_why(db):
    if db.kind == "postgresql":
        reason = "not_granted"
        await _execute(db.owner, f"REVOKE {_GRANT} FROM {db.role}")
    else:
        reason = "query_failed"
        await _execute(db.owner, "ALTER TABLE knowledge_items RENAME TO gone")

    status = await deletion_records_status(
        DatabaseDeletionRecords(), DeletionReplaySettings()
    )
    assert status.model_dump() == {
        "adapter": "database",
        "last_write_at": None,
        "last_write_outcome": None,
        "cases_marked_over_an_hour": None,
        "documents_marked_over_an_hour": None,
        "count_unavailable": reason,
        "enterprises_marked_over_a_day": 0 if db.kind == "sqlite" else ANY,
        "replay_skipped_until": None,
        "replay_skipped_reason": None,
    }


@pytest.mark.postgres
@pytest.mark.security
@pytest.mark.skipif(not _PG, reason="set DATABASE_URL to a PG instance")
async def test_revision_028_grants_the_runtime_role_and_steps_down(monkeypatch):
    lane = os.environ["DATABASE_URL"]
    async with database_of_its_own(lane, "fm_028", runtime_role=True) as url:
        assert alembic_on(url, "upgrade head").returncode == 0
        grantees = (
            "SELECT DISTINCT grantee FROM information_schema.routine_privileges "
            "WHERE routine_name = 'deletion_marks_older_than'"
        )
        owner = make_url(lane).username
        assert {g for (g,) in await _execute(url, grantees)} == {
            owner,
            "faultmaven_app",
        }
        await _reopen(monkeypatch, url)
        try:
            assert await count_marked(hours=1) == Marked(0, 0)
            assert alembic_on(url, "downgrade 13ef220cadf4").returncode == 0
            assert await count_marked(hours=1) == Marked(unavailable="function_missing")
        finally:
            await _reopen(monkeypatch, lane)
