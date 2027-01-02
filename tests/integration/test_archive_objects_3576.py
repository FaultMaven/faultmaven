"""A case's archive in storage: written, checked and read (#3576).

Each test has the program's own engine, on SQLite and on PostgreSQL (CI's
postgres job) in a schema of its own, and one full case with uploads. Storage is
a directory, and for its errors also S3 with a client in memory.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import event, insert, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.util import await_only

from faultmaven.exceptions import ServiceError
from faultmaven.infrastructure.persistence import database
from faultmaven.infrastructure.persistence.db_errors import sqlstate
from faultmaven.infrastructure.storage.filesystem import FilesystemStorageBackend
from faultmaven.modules.agent.jobs.storage_cleanup import cleanup_orphaned_files
from faultmaven.modules.case.infrastructure.archiving import archive as archiving
from faultmaven.modules.case.infrastructure.archiving.archive import (
    CONTENT,
    DIFFERS,
    MANIFEST,
    MISSING,
    TEXT,
    Archive,
    ArchiveCheck,
    ArchiveReadError,
    read_archive,
    read_text,
    verify_archive,
    write_archive,
)
from faultmaven.modules.case.infrastructure.archiving.content import (
    ArchiveContentError,
    build_case_content,
)
from faultmaven.modules.case.infrastructure.archiving.readable_text import (
    readable_text,
)
from faultmaven.modules.evidence.domain.services.file_storage_service import (
    FileStorageService,
)
from tests.integration.test_deletion_mark_triggers import (  # noqa: F401 - world: fixture
    _TABLES,
    Base,
    _World,
    world,
)

pytestmark = [pytest.mark.integration]

_POSTGRES = pytest.param(
    "postgresql",
    marks=[
        pytest.mark.postgres,
        pytest.mark.skipif(
            not os.environ.get("DATABASE_URL", "").startswith("postgresql"),
            reason="PostgreSQL-only; set DATABASE_URL to a PG instance to run.",
        ),
    ],
)
on_postgresql = pytest.mark.parametrize("kept", [_POSTGRES], indirect=True)
_NEEDS_BOTO3 = pytest.mark.skipif(
    getattr(importlib.util.find_spec("boto3"), "origin", None) is None,
    reason="boto3 is a cloud-only dependency",
)
INTACT = ArchiveCheck({}, {})
NAME = "passwords of Zoë.txt"


class _Watched(FilesystemStorageBackend):
    """Keeps what was asked of it, and how many bodies it gave are in use."""

    def __init__(self, root):
        super().__init__(str(root))
        self.stored, self.read, self.stop = [], [], None
        self.in_use = self.most_in_use = 0

    async def store_file(self, key, data, *args, **kwargs):
        if self.stop and self.stop[0] == len(self.stored):
            raise self.stop[1]
        self.stored.append(key)
        return await super().store_file(key, data, *args, **kwargs)

    async def retrieve_file(self, key):
        self.read.append(key)
        data = await super().retrieve_file(key)
        return data if data is None else _Body(data, self)


class _Body(bytes):
    def __new__(cls, data, backend):
        body = super().__new__(cls, data)
        body.backend = backend
        backend.in_use += 1
        backend.most_in_use = max(backend.most_in_use, backend.in_use)
        return body

    def __del__(self):
        self.backend.in_use -= 1


class _Kept:
    """A database with one case, and storage with its two uploads."""

    def __init__(self, engine, root):
        self.engine, self.world, self.ids = engine, _World(engine), {}
        self.backend = _Watched(root)
        self.storage = FileStorageService(backend=self.backend)

    @property
    def case(self) -> tuple[str, str]:
        return self.ids["enterprise_id"], self.ids["case_id"]

    async def fill(self) -> None:
        self.ids["enterprise_id"] = f"ent_{uuid4().hex[:8]}"
        for name in ("enterprises", "organizations", "users"):
            row = self.world.row(name, self.ids)
            await self.world.run(insert(_TABLES[name]).values(row))
        await self.world.seed(self.ids)
        self.uploads = {await self.upload(b"first"): b"first"}
        self.uploads[await self.upload(b"\xff second")] = b"\xff second"
        self.backend.stored.clear()

    async def upload(self, data: bytes) -> str:
        stored = await self.storage.store_file(data, NAME, *self.case, "text/plain")
        return await self.row(stored["storage_key"])

    async def row(self, key: str | None, name: str = NAME) -> str:
        """A row of ``uploaded_files``, and its id."""
        file_id = f"file_{uuid4().hex[:12]}"
        fixed = {"file_id": file_id, "storage_ref": key, "filename": name}
        row = self.world.row("uploaded_files", dict(self.ids), **fixed)
        await self.world.run(insert(_TABLES["uploaded_files"]).values(row))
        return file_id

    async def write(self, storage=None, **options) -> Archive:
        case, storage = self.case[::-1], storage or self.storage
        return (await write_archive(self.engine, storage, *case, **options))[0]

    def key(self, archive: Archive, name: str) -> str:
        return f"{'/'.join(self.case)}/archive/{archive.archive_id}/{name}"

    def path(self, key: str):
        return self.backend.storage_root / key

    async def manifest(self, archive: Archive) -> dict:
        return json.loads(self.path(self.key(archive, MANIFEST)).read_bytes())

    async def replaced(self, archive: Archive, data: bytes) -> Archive:
        """The archive whose manifest is ``data`` and whose row says so."""
        self.path(self.key(archive, MANIFEST)).write_bytes(data)
        return Archive(
            **vars(archive) | {"manifest_hash": hashlib.sha256(data).hexdigest()}
        )


@pytest.fixture(params=["sqlite", _POSTGRES])
async def kept(request, tmp_path, monkeypatch):
    on_pg = request.param == "postgresql"
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_engine_bounds", None)
    # The orphan sweep opens one on this engine.
    monkeypatch.setattr(database, "_session_factory", None)
    schema = f"archive_{uuid4().hex[:8]}"
    url = f"sqlite+aiosqlite:///{tmp_path / 'kept.db'}"
    owner = None
    if on_pg:
        url = os.environ["DATABASE_URL"]
        owner = create_async_engine(url)
        async with owner.begin() as conn:
            await conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
        connect_args = database.pg_connect_args
        monkeypatch.setattr(
            database,
            "pg_connect_args",
            lambda *a: connect_args(*a) | {"server_settings": {"search_path": schema}},
        )
    engine = database.get_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        kept = _Kept(engine, tmp_path / "files")
        kept.schema = schema
        await kept.fill()
        yield kept
    finally:
        await engine.dispose()
        if owner:
            async with owner.begin() as conn:
                await conn.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
            await owner.dispose()


# ------------------------------------------------------------ what is written


async def test_the_manifest_names_every_object_with_its_hash(kept):
    before = datetime.now(timezone.utc)
    archive = await kept.write()
    names = (CONTENT, TEXT, MANIFEST)
    assert kept.backend.stored == [kept.key(archive, name) for name in names]
    assert (archive.enterprise_id, archive.case_id) == kept.case
    assert before <= archive.written_at <= datetime.now(timezone.utc)

    data = kept.path(kept.key(archive, MANIFEST)).read_bytes()
    manifest = json.loads(data)
    assert archive.manifest_hash == hashlib.sha256(data).hexdigest()
    assert data.decode() == json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    assert datetime.fromisoformat(manifest.pop("snapshot_at")) >= before
    assert manifest.pop("content_list") == archiving.CASE_CONTENT

    def measured(data: bytes) -> dict:
        return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    content, page = (
        kept.path(kept.key(archive, name)).read_bytes() for name in names[:2]
    )
    refs = {
        row["file_id"]: row["storage_ref"]
        for row in json.loads(content)["tables"]["uploaded_files"]
    }
    seeded = kept.ids["file_id"]
    uploads = [{"file_id": seeded, "key": None, "status": "no_key"}] + [
        {"file_id": i, "key": refs[i], "status": "stored", **measured(body)}
        for i, body in kept.uploads.items()
    ]
    assert manifest == {
        "format": 1,
        "text_layout": 1,
        "archive_id": archive.archive_id,
        "enterprise_id": kept.case[0],
        "case_id": kept.case[1],
        "objects": {
            CONTENT: {"key": kept.key(archive, CONTENT), **measured(content)},
            TEXT: {"key": kept.key(archive, TEXT), **measured(page)},
        },
        "uploads": sorted(uploads, key=lambda upload: upload["file_id"]),
    }
    assert await verify_archive(kept.storage, archive) == INTACT
    assert kept.backend.most_in_use == 1
    assert await read_archive(kept.storage, archive) == (content, page.decode())

    # A second one is beside it, with the same content.
    again = await kept.write()
    assert await verify_archive(kept.storage, archive) == INTACT
    assert (await read_archive(kept.storage, again))[0] == content


async def test_the_manifests_list_builds_the_same_content_again(kept):
    archive = await kept.write()
    content, _ = await read_archive(kept.storage, archive)
    listed = (await kept.manifest(archive))["content_list"]
    async with archiving._one_state(kept.engine, kept.case[0]) as conn:
        built = await build_case_content(conn, *kept.case[::-1], listed)
    assert built.data == content


async def test_an_upload_with_no_key_and_one_that_is_gone_are_told_apart(kept):
    lost, there = kept.uploads
    archive = await kept.write()
    entries = {e["file_id"]: e for e in (await kept.manifest(archive))["uploads"]}
    kept.path(entries[lost]["key"]).unlink()
    assert await verify_archive(kept.storage, archive) == ArchiveCheck(
        {}, {lost: MISSING}
    )

    later = await kept.write(accept_missing=True)
    entries = {e["file_id"]: e for e in (await kept.manifest(later))["uploads"]}
    assert {i: entry["status"] for i, entry in entries.items()} == {
        kept.ids["file_id"]: "no_key",
        lost: "missing",
        there: "stored",
    }
    assert set(entries[lost]) == {"file_id", "key", "status"}
    # Nothing is wrong with this one, and it says what it never held.
    found = await verify_archive(kept.storage, later)
    assert found == ArchiveCheck({}, {}, never_held=[lost])


@pytest.mark.parametrize(
    "key",
    [
        "{e}/case_other/2026-01-02/0123456789ab_a.log",
        "ent_other/{c}/2026-01-02/0123456789ab_a.log",
        "{e}/{c}x/a.log",
        "{e}/{c}/archive/another/content.json",
        "{e}/{c}/./archive/another/content.json",
        "{e}/{c}//archive/another/content.json",
        "{e}/{c}/x/../../case_other/a.log",
        "{e}/{c}/",
        "/{e}/{c}/a.log",
    ],
)
async def test_an_uploads_key_that_is_not_the_cases_stops_the_archive(kept, key):
    key = key.format(e=kept.case[0], c=kept.case[1])
    file_id = await kept.row(key)
    with pytest.raises(ArchiveContentError) as refused:
        await kept.write()
    assert str(refused.value) == (
        f"the key of {file_id} is not one of the case's uploads"
    )
    assert key not in kept.backend.read
    assert kept.backend.stored == []
    for call in (kept.storage.read_case_object, kept.storage.case_object_size):
        if "archive/" not in key or "./" in key or "//" in key:
            with pytest.raises(ServiceError, match="not one of case"):
                await call(*kept.case, key)


async def test_an_id_that_is_not_its_own_prefix_owns_no_key(kept):
    """``a.b`` and ``a_b`` would share one."""
    ids_of_others = [("ent.a", "case_1"), ("ent_a", "case/1"), ("", "case_1")]
    # Where an id with nothing usable in it is written.
    ids_of_others += [("unknown", "case_1"), ("ent_a", "unknown")]
    for ids in ids_of_others:
        key = kept.storage.archive_key(*ids, "x", CONTENT)
        assert not kept.storage.is_case_key(*ids, key)
        with pytest.raises(ServiceError):
            await kept.storage.store_archive_object(*ids, key, b"", "text/plain")
    assert kept.backend.stored == []


async def test_only_an_archives_objects_are_written_and_never_a_sidecar(kept):
    upload = f"{'/'.join(kept.case)}/2026-01-02/0123456789ab_a.log"
    sidecar = kept.storage.archive_key(*kept.case, "x", f"{CONTENT}.meta.json")
    for key in (upload, sidecar):
        with pytest.raises(ServiceError, match="Not a key of an archive's object"):
            await kept.storage.store_archive_object(*kept.case, key, b"", "text/plain")


# ------------------------------------------------------------ what stops it


@pytest.mark.parametrize("stop", [OSError("x"), asyncio.CancelledError()])
@pytest.mark.parametrize("written", [0, 1, 2])
async def test_a_stop_before_an_object_leaves_nothing_that_verifies(
    kept, monkeypatch, written, stop
):
    """The same attempt, first whole and then stopped."""
    archive_id = uuid4()
    monkeypatch.setattr(archiving, "uuid4", lambda: archive_id)
    monkeypatch.setattr(archiving, "_time", lambda _: "then")
    archive = await kept.write()
    assert await verify_archive(kept.storage, archive) == INTACT
    for key in kept.backend.stored:
        kept.path(key).unlink()
    kept.backend.stored.clear()

    kept.backend.stop = (written, stop)
    with pytest.raises((ServiceError, asyncio.CancelledError)):
        await kept.write()
    assert [key.rpartition("/")[2] for key in kept.backend.stored] == (
        [CONTENT, TEXT][:written]
    )
    assert await verify_archive(kept.storage, archive) == ArchiveCheck(
        {MANIFEST: MISSING}, {}
    )
    with pytest.raises(ArchiveReadError, match=f"{MANIFEST} missing"):
        await read_archive(kept.storage, archive)


async def test_what_the_case_holds_can_stop_it_before_anything_is_written(
    kept, monkeypatch
):
    await kept.world.run(
        text("UPDATE evidence SET metadata = :doc").bindparams(
            doc=json.dumps({"who": kept.ids["user_id"]})
        )
        if kept.engine.dialect.name == "sqlite"
        else "UPDATE evidence SET metadata = "
        f"""jsonb_build_object('who', '{kept.ids["user_id"]}')"""
    )
    with pytest.raises(ArchiveContentError, match="account id in evidence.metadata"):
        await kept.write()
    await kept.world.run("UPDATE evidence SET metadata = '{}'")
    monkeypatch.setattr(archiving, "MANIFEST_LIMIT_BYTES", 5000)
    with pytest.raises(ArchiveContentError, match="manifest is over its size limit"):
        await kept.write()
    monkeypatch.undo()
    monkeypatch.setattr(archiving, "TEXT_LIMIT_BYTES", 500)
    with pytest.raises(ArchiveContentError, match="text is over its size limit"):
        await kept.write()
    monkeypatch.undo()
    await kept.world.run("ALTER TABLE cases RENAME COLUMN title TO heading")
    with pytest.raises(ArchiveContentError, match=r"not there: cases\.title"):
        await kept.write()
    assert kept.backend.stored == []


async def test_the_writer_and_the_record_have_one_limit(kept, monkeypatch):
    """Of the stored bytes, which are more than the characters."""
    await kept.world.run(
        update(_TABLES["cases"]).values(title="\u00e9\u2028\U0001f4a5 is down")
    )
    archive = await kept.write()
    size = kept.path(kept.key(archive, TEXT)).stat().st_size
    page = await read_text(kept.storage, archive)
    assert len(page) < len(page.encode()) == size

    monkeypatch.setattr(archiving, "TEXT_LIMIT_BYTES", size)
    assert await read_text(kept.storage, await kept.write()) == page

    monkeypatch.setattr(archiving, "TEXT_LIMIT_BYTES", size - 1)
    kept.backend.stored.clear()
    with pytest.raises(ArchiveContentError, match="text is over its size limit"):
        await kept.write()
    assert kept.backend.stored == []
    with pytest.raises(ArchiveReadError, match="the text is too large"):
        await read_text(kept.storage, archive)


# ------------------------------------------------------------ what is found


async def test_a_changed_byte_or_size_is_found_in_every_object(kept):
    archive = await kept.write()
    first, _ = kept.uploads
    manifest = await kept.manifest(archive)
    (upload,) = (e["key"] for e in manifest["uploads"] if e["file_id"] == first)
    for key, found in (
        (kept.key(archive, MANIFEST), ArchiveCheck({MANIFEST: DIFFERS}, {})),
        (kept.key(archive, CONTENT), ArchiveCheck({CONTENT: DIFFERS}, {})),
        (kept.key(archive, TEXT), ArchiveCheck({TEXT: DIFFERS}, {})),
        (upload, ArchiveCheck({}, {first: DIFFERS})),
    ):
        whole = kept.path(key).read_bytes()
        for changed in (whole[:-1] + b"\x00", whole + b" "):
            kept.path(key).write_bytes(changed)
            kept.backend.read.clear()
            assert await verify_archive(kept.storage, archive) == found
            if len(changed) != len(whole) and not key.endswith(MANIFEST):
                assert key not in kept.backend.read
            if found.own:
                with pytest.raises(ArchiveReadError, match=f"{[*found.own][0]} diff"):
                    await read_archive(kept.storage, archive)
        kept.path(key).write_bytes(whole)
        assert await verify_archive(kept.storage, archive) == INTACT
    kept.path(kept.key(archive, TEXT)).unlink()
    found = await verify_archive(kept.storage, archive)
    assert found == ArchiveCheck({TEXT: MISSING}, {})


def _changed(manifest: dict, **fields) -> dict:
    """The manifest's objects with these fields of the text's entry changed."""
    entry = manifest["objects"][TEXT] | fields
    return {"objects": manifest["objects"] | {TEXT: entry}}


def _without(manifest: dict, field: str) -> dict:
    entry = {k: v for k, v in manifest["objects"][TEXT].items() if k != field}
    return {"objects": manifest["objects"] | {TEXT: entry}}


async def test_a_manifest_that_cannot_be_used_is_refused(kept, monkeypatch):
    archive = await kept.write()
    manifest = await kept.manifest(archive)
    other = f"{kept.case[0]}/case_other/a.log"
    upload = next(e for e in manifest["uploads"] if e["status"] == "stored")

    async def refused(archive: Archive, why: str) -> None:
        for use in (read_archive, verify_archive, read_text):
            kept.backend.read.clear()
            with pytest.raises(ArchiveReadError, match=why) as refusal:
                await use(kept.storage, archive)
            assert kept.backend.read == [kept.key(archive, MANIFEST)]
            assert refusal.value.__cause__ is None
            assert refusal.value.__suppress_context__ or not refusal.value.__context__

    for change, why in (
        ({"format": 2}, "an unknown format"),
        ({"case_id": "case_other"}, "not of this case"),
        ({"enterprise_id": "ent_other"}, "not of this case"),
        ({"archive_id": "another"}, "not of this case"),
        ({"uploads": [upload | {"key": other}]}, "not of this case"),
        (_changed(manifest, key=other), "not of this case"),
        # The record would hand out the content.
        (_changed(manifest, **manifest["objects"][CONTENT]), "not of this case"),
        ({"case_id": None}, "not of this case"),
    ):
        data = json.dumps(manifest | change).encode()
        await refused(await kept.replaced(archive, data), why)

    # The row's hash is right and the form is not.
    objects = manifest["objects"]
    for data in (b"", b"{", b"\xff\xfe\xff", b"[]", b"null", b"[" * 100_000):
        await refused(await kept.replaced(archive, data), "of no known form")
    for change in (
        {"objects": None},
        {"objects": []},
        {"objects": {}},
        {"objects": {CONTENT: objects[CONTENT]}},
        {"objects": objects | {"more": objects[TEXT]}},
        {"objects": objects | {TEXT: "case.txt"}},
        _changed(manifest, size="ten"),
        _changed(manifest, size=True),
        _changed(manifest, sha256=None),
        _changed(manifest, key=7),
        *(_without(manifest, field) for field in objects[TEXT]),
        {"uploads": None},
        {"uploads": {}},
        {"uploads": [None]},
        {"uploads": [{}]},
        {"uploads": [upload | {"status": "lost"}]},
        {"uploads": [upload | {"status": []}]},
        {"uploads": [upload | {"key": None}]},
        {"uploads": [upload | {"status": "no_key"}]},
        *(
            {"uploads": [{k: v for k, v in upload.items() if k != field}]}
            for field in upload
        ),
    ):
        data = json.dumps(manifest | change).encode()
        await refused(await kept.replaced(archive, data), "of no known form")
    for field in ("objects", "uploads"):
        data = json.dumps({k: v for k, v in manifest.items() if k != field}).encode()
        await refused(await kept.replaced(archive, data), "of no known form")

    # The manifest is right and the text is no text.
    kept.path(kept.key(archive, TEXT)).write_bytes(b"\xff" * 10)
    change = _changed(manifest, **archiving._measured(b"\xff" * 10))
    odd = await kept.replaced(archive, json.dumps(manifest | change).encode())
    for use in (read_archive, read_text):
        with pytest.raises(ArchiveReadError, match="not UTF-8") as refusal:
            await use(kept.storage, odd)
        assert refusal.value.__suppress_context__ and not refusal.value.__cause__
    kept.path(kept.key(archive, TEXT)).write_text(
        readable_text(kept.path(kept.key(archive, CONTENT)).read_bytes())
    )

    whole = await kept.replaced(archive, json.dumps(manifest).encode())
    assert await verify_archive(kept.storage, whole) == INTACT
    wrong = Archive(**vars(whole) | {"manifest_hash": archive.manifest_hash})
    with pytest.raises(ArchiveReadError, match=f"{MANIFEST} differs"):
        await read_archive(kept.storage, wrong)
    # Over the limit, it is not even downloaded.
    monkeypatch.setattr(archiving, "MANIFEST_LIMIT_BYTES", 5000)
    kept.backend.read.clear()
    with pytest.raises(ArchiveReadError, match=f"{MANIFEST} differs"):
        await read_archive(kept.storage, whole)
    assert kept.backend.read == []


# ------------------------------------------------------------ storage's errors


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads through any mode")
async def test_a_directory_that_cannot_be_read_is_an_error_not_a_lost_file(kept):
    archive = await kept.write()
    upload = (await kept.manifest(archive))["uploads"]
    (day,) = {kept.path(e["key"]).parent for e in upload if e["key"]}
    day.chmod(0)
    try:
        for call in (kept.write(), verify_archive(kept.storage, archive)):
            with pytest.raises(ServiceError, match="PermissionError") as failed:
                await call
            assert NAME not in repr(failed.value)
    finally:
        day.chmod(0o755)
    assert await verify_archive(kept.storage, archive) == INTACT


async def test_storage_that_is_not_there_is_an_error_not_lost_files(kept):
    """A volume that is not mounted, by its directory."""
    archive = await kept.write()
    entries = (await kept.manifest(archive))["uploads"]
    key = next(entry["key"] for entry in entries if entry["key"])
    root = kept.backend.storage_root
    away = root.rename(root.with_name("away"))
    for call in (
        kept.write(),
        verify_archive(kept.storage, archive),
        read_archive(kept.storage, archive),
        # Not "not found" for the readers of an upload, nor for the sweep.
        kept.storage.retrieve_file(key),
        kept.storage.read_sidecar(key),
    ):
        with pytest.raises(ServiceError, match="NotADirectoryError"):
            await call
        assert not root.exists()
    away.rename(root)
    assert await verify_archive(kept.storage, archive) == INTACT


@_NEEDS_BOTO3
async def test_an_s3_error_is_an_error_not_a_lost_file(kept):
    from botocore.exceptions import ClientError

    from faultmaven.infrastructure.storage.s3 import S3StorageBackend

    class Client:
        """S3's answers: a HEAD has no code but the status."""

        def __init__(self):
            self.held, self.fault = {}, None

        def _look(self, key: str, *, head: bool) -> bytes:
            if self.fault:
                raise ClientError({"Error": {"Code": self.fault[head]}}, "x")
            if key not in self.held:
                code = "404" if head else "NoSuchKey"
                raise ClientError({"Error": {"Code": code}}, "x")
            return self.held[key]

        def put_object(self, *, Key, Body, **_):
            self.held[Key] = Body

        def head_object(self, *, Bucket, Key):
            return {"ContentLength": len(self._look(Key, head=True))}

        def get_object(self, *, Bucket, Key):
            body = self._look(Key, head=False)
            return {"Body": type("Body", (), {"read": lambda _: body})()}

    client = Client()
    with patch("boto3.client", return_value=client):
        backend = S3StorageBackend(bucket_name="b", prefix="evidence")
    storage = FileStorageService(backend=backend)
    for row in (await kept.manifest(await kept.write()))["uploads"]:
        if row["key"]:
            client.put_object(Key=f"evidence/{row['key']}", Body=b"x")
    archive = await kept.write(storage)
    assert await verify_archive(storage, archive) == INTACT
    held = {key for key in client.held if "/archive/" in key}
    assert len(held) == 3

    for get, head in (("AccessDenied", "403"), ("NoSuchBucket", "404")):
        client.fault = (get, head)
        for call in (
            kept.write(storage),
            verify_archive(storage, archive),
            read_archive(storage, archive),
        ):
            with pytest.raises(ServiceError, match="ClientError"):
                await call
    client.fault = None
    assert {key for key in client.held if "/archive/" in key} == held
    for key in held:
        client.held.pop(key)
    assert await verify_archive(storage, archive) == ArchiveCheck(
        {MANIFEST: MISSING}, {}
    )


async def test_the_orphan_sweep_leaves_the_archive(kept):
    """Also of a case that it does not pass over, as no row names an archive of it."""
    archive = await kept.write()
    rows = text("DELETE FROM case_archives WHERE case_id = :c")
    await kept.world.run(rows.bindparams(c=kept.case[1]))
    entries = (await kept.manifest(archive))["uploads"]
    refs = {entry["key"] for entry in entries if entry["key"]}
    orphan = (await kept.storage.store_file(b"x", NAME, *kept.case, "text/plain"))[
        "storage_key"
    ]
    long_ago = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat()
    for key in (*refs, orphan):
        sidecar = {"linked": False, "uploaded_at": long_ago}
        kept.path(f"{key}.meta.json").write_text(json.dumps(sidecar))
    swept = await cleanup_orphaned_files(kept.storage, 1, False, refs)
    assert swept["deleted"] == 1
    assert not kept.path(orphan).exists()
    assert await verify_archive(kept.storage, archive) == INTACT


# ------------------------------------------------------------ what is told


async def test_nothing_told_holds_a_files_name_or_a_text_of_the_case(kept, caplog):
    secret = "Zoë said so"
    await kept.world.run(
        text("UPDATE case_messages SET content = :c").bindparams(c=secret)
    )
    outside = await kept.row(f"ent_other/x/{NAME}")
    caplog.set_level(logging.DEBUG)
    told = []

    async def failing(call) -> None:
        with pytest.raises((ArchiveContentError, ArchiveReadError, ServiceError)) as e:
            await call
        assert e.value.__cause__ is None
        assert e.value.__suppress_context__ or not e.value.__context__
        told.append(f"{e.value!r} {getattr(e.value, 'details', '')}")

    await failing(kept.write())
    await kept.world.run(
        f"DELETE FROM uploaded_files WHERE file_id = '{outside}'"  # noqa: S608
    )
    archive = await kept.write()
    await verify_archive(kept.storage, archive)
    entries = (await kept.manifest(archive))["uploads"]
    key = next(entry["key"] for entry in entries if entry["key"])
    kept.path(key).unlink()
    # A link out of the storage: the backend's own error has the key.
    kept.path(key).symlink_to("/etc/hostname")
    await failing(kept.write())
    await failing(verify_archive(kept.storage, archive))
    kept.path(kept.key(archive, TEXT)).write_text("x")
    await failing(read_archive(kept.storage, archive))
    await failing(kept.storage.read_case_object(*kept.case, f"x/{NAME}"))

    # The program's own lines: at this level the SQLite driver logs values.
    ours = [r for r in caplog.records if r.name.startswith("faultmaven")]
    told += [f"{record.getMessage()} {vars(record)}" for record in ours]
    assert any(archive.archive_id in line for line in told)
    assert any("Retrieved file" in line for line in told)
    words = (secret, "Zoë", "passwords")
    assert [line for line in told if any(word in line for word in words)] == []


# ------------------------------------------------------------ one state


@on_postgresql
async def test_the_tables_are_locked_before_the_snapshot_is_taken(kept):
    """What is committed until the lock is asked for is in the archive, though
    the program's engine runs a query in each transaction it begins."""
    other = create_async_engine(
        os.environ["DATABASE_URL"],
        connect_args={"server_settings": {"search_path": kept.schema}},
    )
    changed = []

    async def change() -> None:
        async with other.begin() as conn:
            await conn.exec_driver_sql("UPDATE cases SET title = 'changed'")
        changed.append(True)

    @event.listens_for(kept.engine.sync_engine, "before_cursor_execute")
    def _before(conn, cursor, statement, *_):
        if statement.startswith("LOCK TABLE"):
            await_only(change())

    try:
        content, _ = await read_archive(kept.storage, await kept.write())
    finally:
        await other.dispose()
    assert changed == [True]
    assert json.loads(content)["tables"]["cases"][0]["title"] == "changed"


@on_postgresql
async def test_a_migration_started_later_waits_for_the_writer(kept, monkeypatch):
    other = create_async_engine(
        os.environ["DATABASE_URL"],
        connect_args={"server_settings": {"search_path": kept.schema}},
    )
    migration = (
        "ALTER TABLE {} ADD COLUMN later text DEFAULT 'x'",
        "ALTER TABLE {} ALTER {} TYPE text USING 'changed'",
    )
    tables = {"cases": "title", "case_messages": "content", "turn_receipts": "state"}
    refused = []

    async def migrate(table: str, column: str) -> None:
        async with other.begin() as conn:
            await conn.exec_driver_sql("SET LOCAL lock_timeout = '50ms'")
            for statement in migration:
                await conn.exec_driver_sql(statement.format(table, column))

    async def build(*args):
        for table, column in tables.items():
            with pytest.raises(DBAPIError) as waited:
                await migrate(table, column)
            refused.append(sqlstate(waited.value))
        return await build_case_content(*args)

    monkeypatch.setattr(archiving, "build_case_content", build)
    try:
        archive = await kept.write()
        assert refused == ["55P03"] * 3
        content, _ = await read_archive(kept.storage, archive)
        assert b"changed" not in content and b"later" not in content
        # The writer keeps none of its locks.
        await migrate("cases", "title")
    finally:
        await other.dispose()


@on_postgresql
async def test_the_writer_gives_up_and_a_migration_it_waits_for_goes_on(kept):
    """The migration then asks for a table that the waiting writer holds."""
    other = create_async_engine(
        os.environ["DATABASE_URL"],
        connect_args={"server_settings": {"search_path": kept.schema}},
    )
    try:
        async with other.begin() as conn:
            await conn.exec_driver_sql("ALTER TABLE uploaded_files ADD later text")
            writer = asyncio.create_task(kept.write())
            waits = "SELECT count(*) FROM pg_locks WHERE NOT granted AND relation = "
            async with other.connect() as watcher:
                await watcher.execution_options(isolation_level="AUTOCOMMIT")
                while not writer.done():
                    if await watcher.scalar(
                        text(f"{waits} to_regclass('uploaded_files')")
                    ):
                        break
            await conn.exec_driver_sql("ALTER TABLE cases ADD later text")
            with pytest.raises(DBAPIError) as gave_up:
                await writer
            assert sqlstate(gave_up.value) == "55P03"
        assert kept.backend.stored == []
        # Its connection is not left with the transaction open.
        assert await verify_archive(kept.storage, await kept.write()) == INTACT
    finally:
        await other.dispose()


@on_postgresql
@pytest.mark.parametrize("interval", [0, 7])
async def test_the_servers_bounds_hold_and_nothing_stays_behind(
    kept, monkeypatch, interval
):
    names = ("statement_timeout", "client_connection_check_interval")
    names += ("app.current_enterprise_id", "lock_timeout", "transaction_isolation")
    query = text(
        "SELECT pg_backend_pid(), "
        + ", ".join(f"current_setting('{name}', true)" for name in names)
    )
    if interval:
        # The setting is off by default. The listener is built with the engine.
        bounds = replace(
            database.active_database_bounds(),
            client_connection_check_interval_ms=interval * 1000,
        )
        monkeypatch.setattr(database, "pg_bounds", lambda *_: bounds)
        monkeypatch.setattr(database, "_engine", None)
        await kept.engine.dispose()
        kept.engine = database.get_engine(os.environ["DATABASE_URL"])

    async def outside() -> tuple:
        async with kept.engine.connect() as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            return tuple((await conn.execute(query)).one())

    before = await outside()
    async with kept.engine.begin() as conn:
        ordinary = (await conn.execute(query)).one()
    async with archiving._one_state(kept.engine, "ent_x") as conn:
        inside = (await conn.execute(query)).one()
    assert inside[1:3] == ordinary[1:3]
    assert inside[1] != before[1]
    assert (inside[2] != before[2]) is bool(interval)
    assert inside[3] == "ent_x"
    assert inside[0] == before[0]
    assert await outside() == before

    # An engine that the program did not make has no bounds of its own.
    other = create_async_engine(os.environ["DATABASE_URL"])
    async with archiving._one_state(other, "ent_x") as conn:
        assert (await conn.execute(query)).one()[1:4] == (*before[1:3], "ent_x")
    await other.dispose()
    await kept.engine.dispose()


@pytest.mark.parametrize("world", [_POSTGRES], indirect=True)
async def test_the_writer_sets_the_enterprise_that_row_security_asks_for(
    world, tmp_path  # noqa: F811
):
    """As the deployed role, on a connection bound to no enterprise."""
    engine = create_async_engine(world.engine.url)
    storage = FileStorageService(backend=FilesystemStorageBackend(str(tmp_path)))
    key = world.other["case_id"], world.other["enterprise_id"]
    try:
        archive, _ = await write_archive(engine, storage, *key)
        content, _ = await read_archive(storage, archive)
        assert all(json.loads(content)["tables"].values())
        with pytest.raises(ArchiveContentError, match="no such case"):
            await write_archive(engine, storage, key[0], "ent_other")
    finally:
        await engine.dispose()


# ------------------------------------------------------------ the readable text


async def test_no_text_of_the_case_can_pass_for_a_heading_or_a_speaker(kept):
    breaks = ["\n", "\r", "\r\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85"]
    breaks += ["\u2028", "\u2029"]
    fake = "# Report 9" + "".join(f"{b}## User 9" for b in breaks)
    columns = {
        "cases": ["title", "description"],
        "case_messages": ["content"],
        "uploaded_files": ["filename"],
        "evidence": ["summary"],
        "hypotheses": ["statement"],
        "solutions": ["title", "description"],
        "reports": ["title", "content"],
    }
    for name, names in columns.items():
        sets = ", ".join(f"{column} = :fake" for column in names)
        await kept.world.run(
            text(f"UPDATE {name} SET {sets}").bindparams(fake=fake)  # noqa: S608
        )
    archive = await kept.write()
    content, page = await read_archive(kept.storage, archive)
    assert readable_text(content) == page
    lines = page.splitlines()
    assert page.split("\n") == [*lines, ""]
    # 3 files, of which the evidence has one.
    assert sum("## User 9" in line for line in lines) == 13 * len(breaks)
    own = [line for line in lines if line and not line.startswith("    ")]
    assert own == [
        *("# Case", "Title:", "Description:", "State:", "# Conversation"),
        "## User, turn 0",
        *("# File 1", "Name:", "# File 2", "Name:", "# File 3", "Name:"),
        *("# Evidence 1", "Summary:", "From the file:"),
        *("# Hypothesis 1", "Statement:", "State:"),
        *("# Proposed solution 1", "Title:", "Description:"),
        *("# Report 1", "Version:", "Title:", "Content:"),
    ]


async def test_the_text_tells_which_report_counts(kept):
    await kept.world.run("DELETE FROM reports")
    for version, current in ((1, False), (2, False), (3, True)):
        row = kept.world.row(
            "reports",
            dict(kept.ids),
            report_id=f"report_{version}",
            title=f"title {version}",
            content="the same",
            version=version,
            is_current=current,
            generated_at=datetime(2026, 1, version, tzinfo=timezone.utc),
        )
        await kept.world.run(insert(_TABLES["reports"]).values(row))
    _, page = await read_archive(kept.storage, await kept.write())
    told = [part.split()[:6] for part in page.split("# Report ")[1:]]
    assert told == [
        ["1", "Version:", "1,", "replaced", "Title:", "title"],
        ["2", "Version:", "2,", "replaced", "Title:", "title"],
        ["3", "Version:", "3,", "current", "Title:", "title"],
    ]


@pytest.mark.parametrize("state", ["proposed", "implemented", "verified"])
async def test_the_text_does_not_say_what_became_of_a_solution(kept, state):
    """The row does not know it: nothing sets what its state is made from."""
    await kept.world.run(
        text(
            "UPDATE solutions SET state = :state, title = 'a title', "
            "description = 'a description'"
        ).bindparams(state=state)
    )
    content, page = await read_archive(kept.storage, await kept.write())
    (row,) = json.loads(content)["tables"]["solutions"]
    assert row["state"] == state
    section = page.partition("# Proposed solution 1\n")[2].partition("\n# ")[0]
    lines = [line.strip() for line in section.splitlines() if line]
    assert lines == ["Title:", "a title", "Description:", "a description"]


async def test_the_text_has_the_conversation_in_order_and_no_account(kept):
    when = datetime(2026, 1, 2, tzinfo=timezone.utc)
    author = kept.ids["user_id"]
    await kept.world.run("DELETE FROM case_messages")
    for number, (role, content, minutes) in enumerate(
        [("assistant", "an answer", 1), ("user", "a question", 1), ("system", "x", 0)]
    ):
        row = kept.world.row(
            "case_messages",
            dict(kept.ids),
            message_id=f"msg_{number}",
            role=role,
            content=content,
            turn_number=minutes,
            author_id=author,
            created_at=when + timedelta(minutes=minutes),
        )
        await kept.world.run(insert(_TABLES["case_messages"]).values(row))
    content, page = await read_archive(kept.storage, await kept.write())
    assert author in content.decode()
    assert author not in page
    talk = page.partition("# Conversation\n\n")[2].partition("# File 1")[0]
    assert talk == (
        "## System, turn 0\n\n    x\n\n"
        "## User, turn 1\n\n    a question\n\n"
        "## Assistant, turn 1\n\n    an answer\n\n"
    )
