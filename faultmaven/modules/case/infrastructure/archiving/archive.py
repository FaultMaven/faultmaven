"""Write, check, read and remove a case's archive in storage (#3576).

Nothing here writes a row: ``marking.py`` records what :func:`write_archive`
returns. The form is in
``docs/architecture/data-and-storage/case-archiving.md``.

No error of this module holds a file's name, a key or a text of the case.
"""

import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from faultmaven.exceptions import CaseStorageError, ServiceError
from faultmaven.infrastructure.persistence.database import transaction_settings
from faultmaven.infrastructure.persistence.models import CaseArchiveModel
from faultmaven.modules.case.infrastructure.archiving.content import (
    ArchiveContentError,
    _parse,
    _time,
    build_case_content,
    refuse_account_ids,
)
from faultmaven.modules.case.infrastructure.archiving.content_list import CASE_CONTENT
from faultmaven.modules.case.infrastructure.archiving.readable_text import (
    TEXT_LAYOUT,
    readable_text,
)

ARCHIVE_FORMAT = 1
MANIFEST, CONTENT, TEXT = "manifest.json", "content.json", "case.txt"

#: Room for more than ten thousand uploads.
MANIFEST_LIMIT_BYTES = 8 * 1024 * 1024

#: Of the stored text. No archive with a larger one is written, and none is read
#: for a record: a request holds all of it in memory.
TEXT_LIMIT_BYTES = 32 * 1024 * 1024

#: How long the writer waits for its table locks, all of them together. It holds
#: some while it waits for the next, so this is below PostgreSQL's
#: ``deadlock_timeout`` (1 s by default): the writer gives up before the database
#: would end a migration that waits for those.
_LOCK_WAIT_MS = 800

#: What is wrong with an object that a manifest names.
MISSING, DIFFERS = "missing", "differs"

#: What a reader uses of the manifest's entries, an upload's by its status.
_OBJECT = {"key": str, "size": int, "sha256": str}
_UPLOAD = {
    "stored": {"file_id": str, **_OBJECT},
    "missing": {"file_id": str, "key": str},
    "no_key": {"file_id": str, "key": type(None)},
}


class ArchiveReadError(Exception):
    """The archive cannot be read or checked by this program, or is damaged."""

    def __init__(self, archive_id: str | None, why: str):
        self.archive_id = archive_id
        super().__init__(f"archive {archive_id}: {why}")


class UploadsMissingError(ArchiveContentError):
    """Uploads of the case are not in storage."""

    def __init__(self, file_ids: list[str]):
        self.file_ids = file_ids
        super().__init__(f"not in storage: {', '.join(file_ids)}")


class UploadsAlteredError(ArchiveContentError):
    """Uploads differ from those of the archive to be replaced. It says which."""


class ArchiveStorage(Protocol):
    """What this module needs of storage: ``FileStorageService`` has it. An
    object that is not there is None; every failure is raised."""

    def archive_key(
        self, enterprise_id: str, case_id: str, archive_id: str, name: str
    ) -> str: ...

    def is_case_key(
        self, enterprise_id: str, case_id: str, key: str, *, upload: bool = False
    ) -> bool: ...

    async def store_archive_object(
        self, enterprise_id: str, case_id: str, key: str, data: bytes, content_type: str
    ) -> None: ...

    async def delete_archive_object(
        self, enterprise_id: str, case_id: str, key: str
    ) -> None: ...

    async def list_archive_keys(
        self, enterprise_id: str, case_id: str
    ) -> list[str]: ...

    async def answer(self) -> None: ...

    async def read_case_object(
        self, enterprise_id: str, case_id: str, key: str
    ) -> bytes | None: ...

    async def case_object_size(
        self, enterprise_id: str, case_id: str, key: str
    ) -> int | None: ...


@dataclass(frozen=True)
class Archive:
    """One finished archive, by the columns of ``case_archives``."""

    archive_id: str
    enterprise_id: str
    case_id: str
    manifest_hash: str
    written_at: datetime


@dataclass(frozen=True)
class ArchiveCheck:
    """Each object that is :data:`MISSING` or :data:`DIFFERS` now: the archive's
    own by name, the uploads by file id. When the manifest is one, nothing else
    could be checked and it is the only one.

    ``never_held`` has the file ids of the uploads that the manifest itself names
    as missing when it was written, and ``returned`` those of them that are in
    storage now: storage that was not there then can look like that. ``manifest``
    is the one that was read."""

    own: dict[str, str]
    uploads: dict[str, str]
    never_held: list[str] = field(default_factory=list)
    returned: list[str] = field(default_factory=list)
    manifest: dict = field(default_factory=dict, repr=False, compare=False)


async def write_archive(
    engine: AsyncEngine,
    storage: ArchiveStorage,
    case_id: str,
    enterprise_id: str,
    *,
    archive_id: str | None = None,
    accept_missing: bool = False,
    archived: dict[str, str | None] | None = None,
) -> tuple[Archive, tuple[str, ...]]:
    """Write a new archive of the case, its manifest last. Returns it, and the uploads
    that it has and ``archived`` names as missing.

    Whatever stops it leaves objects whose manifest's hash was not returned. A
    caller that gave the ``archive_id`` can remove them (:func:`remove_archive`). An
    error of the database or of storage is raised as it is.

    Raises:
        ArchiveContentError: the case as it is cannot be archived. It is an
            ``UploadsMissingError`` for uploads that are not in storage, unless the
            caller does ``accept_missing`` ones, and an ``UploadsAlteredError`` for
            those that are not as :func:`archived_uploads`. Nothing was written.
    """
    case, archive_id = (enterprise_id, case_id), archive_id or str(uuid4())
    # Before the snapshot: it holds all that was committed until then.
    snapshot_at = datetime.now(timezone.utc)
    async with _one_state(engine, enterprise_id) as conn:
        content = await build_case_content(conn, case_id, enterprise_id, CASE_CONTENT)
        if content.missing:
            raise ArchiveContentError(f"not there: {', '.join(content.missing)}")
        await refuse_account_ids(
            conn, case_id, enterprise_id, CASE_CONTENT, content.data
        )
    rows = _parse(content.data)["tables"]["uploaded_files"]
    uploads = [await _upload(storage, case, row) for row in rows]
    was = archived or {}
    held = {e["file_id"]: e["sha256"] for e in uploads if "sha256" in e}
    if altered := [id for id in held if was.get(id) not in (None, held[id])]:
        raise UploadsAlteredError(f"uploads that differ: {' '.join(altered)}")
    returned = tuple(id for id in held if id in was and was[id] is None)
    missing = [entry["file_id"] for entry in uploads if entry["status"] == "missing"]
    if missing and not accept_missing:
        raise UploadsMissingError(missing)

    page = readable_text(content.data).encode()
    if len(page) > TEXT_LIMIT_BYTES:
        raise ArchiveContentError("the text is over its size limit")
    files = {
        CONTENT: (content.data, "application/json"),
        TEXT: (page, "text/plain; charset=utf-8"),
    }
    keys = {n: storage.archive_key(*case, archive_id, n) for n in (*files, MANIFEST)}
    manifest = {
        "format": ARCHIVE_FORMAT,
        "archive_id": archive_id,
        "enterprise_id": enterprise_id,
        "case_id": case_id,
        "snapshot_at": _time(snapshot_at),
        "objects": {
            name: {"key": keys[name], **_measured(data)}
            for name, (data, _) in files.items()
        },
        "uploads": uploads,
        "text_layout": TEXT_LAYOUT,
        "content_list": CASE_CONTENT,
    }
    last = json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    if len(last) > MANIFEST_LIMIT_BYTES:
        raise ArchiveContentError("the manifest is over its size limit")
    files[MANIFEST] = (last, "application/json")
    for name, (data, content_type) in files.items():
        await storage.store_archive_object(*case, keys[name], data, content_type)
    manifest_hash = _measured(last)["sha256"]
    now = datetime.now(timezone.utc)
    return Archive(archive_id, *case, manifest_hash, now), returned


async def remove_archive(
    storage: ArchiveStorage, case_id: str, enterprise_id: str, archive_id: str
) -> None:
    """Remove what was written of an archive that no row names, by its own keys."""
    for name in (MANIFEST, TEXT, CONTENT):
        key = storage.archive_key(enterprise_id, case_id, archive_id, name)
        await storage.delete_archive_object(enterprise_id, case_id, key)


async def stored_archives(
    storage: ArchiveStorage, case_id: str, enterprise_id: str
) -> set[str]:
    """The ids of the archives of which storage lists an object. Only a key that is
    one of this case's archives, spelled as it is written, counts."""
    ids = set()
    for key in await storage.list_archive_keys(enterprise_id, case_id):
        *_, archive_id, name = f"//{key}".split("/")
        try:
            formed = str(UUID(archive_id)) == archive_id
        except ValueError:
            continue
        own = storage.archive_key(enterprise_id, case_id, archive_id, name)
        if formed and key == own and name in (MANIFEST, TEXT, CONTENT):
            ids.add(archive_id)
    return ids


async def archived_uploads(
    storage: ArchiveStorage, archive: Archive
) -> dict[str, str | None]:
    """The hash of each upload that the archive names, by file id, and None for one
    that was missing. ``ArchiveReadError`` when its manifest cannot be used."""
    manifest, wrong = await _manifest(storage, archive)
    if wrong:
        raise ArchiveReadError(archive.archive_id, f"{MANIFEST} {wrong}")
    named = [entry for entry in manifest["uploads"] if entry["key"] is not None]
    return {entry["file_id"]: entry.get("sha256") for entry in named}


async def own_damage(
    storage: ArchiveStorage, archive: Archive, *, in_full: bool
) -> str:
    """Which of the archive's own three objects are missing or differ, in words, or
    "". The manifest is always read; the content and the text only ``in_full``, and
    otherwise their sizes are compared. An object that storage failed to read is
    "not read" beside one that is not good; without one, its error is raised."""
    try:
        manifest, wrong = await _manifest(storage, archive)
    except ArchiveReadError as error:
        return str(error)
    found, unread = [f"{MANIFEST} {wrong}"] if wrong else [], []
    for name, entry in sorted(manifest.get("objects", {}).items()):
        try:
            if in_full:
                wrong = await _wrong(storage, archive, entry)
            else:
                size = await storage.case_object_size(
                    archive.enterprise_id, archive.case_id, entry["key"]
                )
                wrong = MISSING if size is None else DIFFERS
                wrong = "" if size == entry["size"] else wrong
        except CaseStorageError as error:
            wrong = "not read"
            unread.append(error)
        if wrong:
            found.append(f"{name} {wrong}")
    if unread and len(unread) == len(found):
        raise unread[0]
    return ", ".join(found)


async def verify_archive(storage: ArchiveStorage, archive: Archive) -> ArchiveCheck:
    """Look at every object the manifest names, one at a time. Of an upload that it
    names as missing only the size is asked for; one that has no key is not named.

    An error of storage is raised: it says nothing about the object.

    Raises:
        ArchiveReadError: the manifest is not one this program can use.
    """
    manifest, wrong = await _manifest(storage, archive)
    if wrong:
        return ArchiveCheck({MANIFEST: wrong}, {})
    check = ArchiveCheck({}, {}, manifest=manifest)
    case = (archive.enterprise_id, archive.case_id)
    for name, entry in manifest["objects"].items():
        if wrong := await _wrong(storage, archive, entry):
            check.own[name] = wrong
    for entry in manifest["uploads"]:
        if entry["status"] == "missing":
            check.never_held.append(entry["file_id"])
            if await storage.case_object_size(*case, entry["key"]) is not None:
                check.returned.append(entry["file_id"])
        elif entry["status"] == "stored" and (
            wrong := await _wrong(storage, archive, entry)
        ):
            check.uploads[entry["file_id"]] = wrong
    return check


async def read_archive(storage: ArchiveStorage, archive: Archive) -> tuple[bytes, str]:
    """The archive's content and its readable text.

    Raises:
        ArchiveReadError: the manifest is not one this program can use, or an
            object of the archive is missing or differs. The uploads are not
            looked at.
    """
    manifest, wrong = await _manifest(storage, archive)
    if wrong:
        raise ArchiveReadError(archive.archive_id, f"{MANIFEST} {wrong}")
    read = {}
    for name in (CONTENT, TEXT):
        read[name], wrong = await _fetch(storage, archive, manifest["objects"][name])
        if wrong:
            raise ArchiveReadError(archive.archive_id, f"{name} {wrong}")
    return read[CONTENT], _decoded(archive, read[TEXT])


async def archive_that_counts(
    session: AsyncSession, enterprise_id: str, case_id: str
) -> Archive | None:
    """The case's newest archive, or None. Everything that asks which archive of
    a case counts asks here, with the ids of the case it has loaded.

    Raises:
        ArchiveReadError: its row names another enterprise, whose storage is not
            to be read for this case.
    """
    model = CaseArchiveModel
    newest = (
        select(model)
        .where(model.case_id == case_id)
        .order_by(model.written_at.desc(), model.archive_id.desc())
        .limit(1)
    )
    row = (await session.execute(newest)).scalar_one_or_none()
    if row is None:
        return None
    if row.enterprise_id != enterprise_id:
        raise ArchiveReadError(row.archive_id, "a row of another enterprise")
    return Archive(
        row.archive_id, enterprise_id, case_id, row.manifest_hash, row.written_at
    )


async def read_text(storage: ArchiveStorage | None, archive: Archive) -> str:
    """The archive's readable text, by its manifest. Nothing else is read.

    Raises:
        ArchiveReadError: storage failed, the manifest is not one this program can
            use, or the text is missing, differs or is too large.
    """
    try:
        if storage is None:
            raise ServiceError("no file storage")
        manifest, wrong = await _manifest(storage, archive)
        name = MANIFEST
        if not wrong:
            name, entry = TEXT, manifest["objects"][TEXT]
            if entry["size"] > TEXT_LIMIT_BYTES:
                raise ArchiveReadError(archive.archive_id, "the text is too large")
            data, wrong = await _fetch(storage, archive, entry)
        if wrong:
            raise ArchiveReadError(archive.archive_id, f"{name} {wrong}")
        return _decoded(archive, data)
    except ServiceError as error:
        raise ArchiveReadError(archive.archive_id, "storage failed") from error


def _decoded(archive: Archive, text: bytes) -> str:
    try:
        return text.decode()
    except UnicodeDecodeError:  # it holds the text
        raise ArchiveReadError(archive.archive_id, f"{TEXT} is not UTF-8") from None


@asynccontextmanager
async def _one_state(
    engine: AsyncEngine, enterprise_id: str
) -> AsyncIterator[AsyncConnection]:
    """A connection in a transaction that sees one state of the database.

    On PostgreSQL the tables are locked before the first query, which takes the
    snapshot: from then on no migration changes them. The program's engine runs a
    query in every transaction SQLAlchemy begins, so this one is begun by hand,
    and that query, which sets the enterprise and the server's time limits, comes
    after the locks.
    """
    names = sorted(CASE_CONTENT["tables"]) + sorted(
        name
        for name, entry in CASE_CONTENT["left_out_tables"].items()
        if "reached_by" in entry
    )
    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        try:
            if conn.dialect.name == "postgresql":
                for statement in (
                    "BEGIN ISOLATION LEVEL REPEATABLE READ",
                    # It is for each table, and they are locked one by one.
                    f"SET LOCAL lock_timeout = {_LOCK_WAIT_MS // len(names)}",
                    f"LOCK TABLE {', '.join(names)} IN ACCESS SHARE MODE",
                ):
                    await conn.exec_driver_sql(statement)
                await conn.execute(*transaction_settings(engine, enterprise_id))
            else:
                await conn.exec_driver_sql("BEGIN")
            yield conn
            await conn.exec_driver_sql("ROLLBACK")
        except BaseException:
            # The pool would hand it out again with the transaction open.
            await conn.invalidate()
            raise


async def _upload(
    storage: ArchiveStorage, case: tuple[str, str], row: dict
) -> dict[str, Any]:
    """What the manifest says of an uploaded file. Its hash is of the stored
    bytes; the row's ``content_hash`` is of the text read from them."""
    entry = {"file_id": row["file_id"], "key": row["storage_ref"]}
    if not entry["key"]:
        return entry | {"key": None, "status": "no_key"}
    if not storage.is_case_key(*case, entry["key"], upload=True):
        raise ArchiveContentError(
            f"the key of {row['file_id']} is not one of the case's uploads"
        )
    data = await storage.read_case_object(*case, entry["key"])
    if data is None:
        return entry | {"status": "missing"}
    return entry | {"status": "stored", **_measured(data)}


def _measured(data: bytes) -> dict[str, Any]:
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


async def _manifest(storage: ArchiveStorage, archive: Archive) -> tuple[dict, str]:
    """The manifest, or what is wrong with it. Its size and then its hash are
    compared before anything in it is used, and then its format, its form and its
    keys: what a reader uses of it is there and of its kind."""
    case = (archive.enterprise_id, archive.case_id)
    key = storage.archive_key(*case, archive.archive_id, MANIFEST)
    expected = {"key": key, "sha256": archive.manifest_hash}
    data, wrong = await _fetch(storage, archive, expected)
    if wrong:
        return {}, wrong
    try:
        manifest = json.loads(data)
        known = manifest.get("format") == ARCHIVE_FORMAT
        formed = known and _is_formed(manifest["objects"], manifest["uploads"])
    except (LookupError, TypeError, ValueError, AttributeError, RecursionError):
        # ``from None``: it can hold a text of the case.
        raise ArchiveReadError(archive.archive_id, "of no known form") from None
    if not formed:
        why = "of no known form" if known else "an unknown format"
        raise ArchiveReadError(archive.archive_id, why)
    ids = ("archive_id", "enterprise_id", "case_id")
    if not (
        all(manifest.get(name) == getattr(archive, name) for name in ids)
        and all(
            entry["key"] == storage.archive_key(*case, archive.archive_id, name)
            for name, entry in manifest["objects"].items()
        )
        and all(
            storage.is_case_key(*case, entry["key"], upload=True)
            for entry in manifest["uploads"]
            if entry["key"] is not None
        )
    ):
        raise ArchiveReadError(archive.archive_id, "not of this case")
    return manifest, ""


def _is_formed(objects: dict, uploads: list) -> bool:
    entries = [(entry, _OBJECT) for entry in objects.values()]
    entries += [(entry, _UPLOAD[entry["status"]]) for entry in uploads]
    return (
        objects.keys() == {CONTENT, TEXT}
        and type(uploads) is list
        and all(
            type(e[name]) is kind for e, form in entries for name, kind in form.items()
        )
    )


async def _fetch(
    storage: ArchiveStorage, archive: Archive, entry: dict
) -> tuple[bytes, str]:
    """The object's bytes, or no bytes and what is wrong with it. One of another
    size, or a manifest over the limit, is not downloaded."""
    where = (archive.enterprise_id, archive.case_id, entry["key"])
    size = await storage.case_object_size(*where)
    if size is None:
        return b"", MISSING
    fits = size == entry["size"] if "size" in entry else size <= MANIFEST_LIMIT_BYTES
    if not fits:
        return b"", DIFFERS
    data = await storage.read_case_object(*where)
    if data is None:
        return b"", MISSING
    if _measured(data)["sha256"] != entry["sha256"]:
        return b"", DIFFERS
    return data, ""


async def _wrong(storage: ArchiveStorage, archive: Archive, entry: dict) -> str:
    """As :func:`_fetch`, without keeping the bytes."""
    return (await _fetch(storage, archive, entry))[1]
