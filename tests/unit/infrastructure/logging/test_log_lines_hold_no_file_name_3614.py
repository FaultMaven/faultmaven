"""No log line holds a file's name; one about a stored object names its key up to
the generated id (#3614, principles §7 "What a log line may hold", rules 1 and 3).

Each test puts :data:`MARKER` in a file's name, drives one group of sites, and
renders every record, ``DEBUG`` included, through the chain's formatter.
"""

import io
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.core.investigation.schemas import Attachment
from faultmaven.exceptions import ConflictError, ServiceError
from faultmaven.infrastructure.logging.config import build_log_formatter
from faultmaven.infrastructure.storage import s3
from faultmaven.infrastructure.storage.filesystem import FilesystemStorageBackend
from faultmaven.models.api import SourceMetadata
from faultmaven.modules.agent.domain.services.investigation_service import attachments
from faultmaven.modules.agent.jobs.storage_cleanup import cleanup_orphaned_files
from faultmaven.modules.agent.tools.search_file_tool import SearchFileTool
from faultmaven.modules.evidence.domain.services.file_storage_service import (
    SIDECAR_SUFFIX,
    FileStorageService,
)
from faultmaven.modules.knowledge.domain.services.conversion_service import (
    pipeline,
    runbook_scan,
)
from faultmaven.modules.knowledge.domain.services.conversion_service import (
    service as conversion,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.errors import (
    ConversionRejectedError,
)
from faultmaven.modules.preprocessing import preprocessing_service as ps
from faultmaven.utils import runbook_id
from faultmaven.utils.loggable_key import loggable_key
from tests.case_builders import inquiry_case
from tests.unit.modules.agent.tools.test_search_file_tool import context  # noqa: F401
from tests.unit.modules.knowledge.test_conversion_path_containment import (  # noqa: F401
    _real_service,
    real_db,
)
from tests.unit.modules.knowledge.test_upload_document_scope_gate import _client
from tests.unit.modules.preprocessing.extraction_stubs import CrimeScene
from tests.unit.modules.preprocessing.uncertain_classifier import uncertain_classifier

pytestmark = [pytest.mark.unit, pytest.mark.security]

MARKER = "zqxmarker3614"
NAME = f"{MARKER}.log"
CASE_KEY = "ent_1/case_1/2026-01-01/0123456789ab"
KEY = f"{CASE_KEY}_{NAME}"


@pytest.fixture
def lines(caplog):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="faultmaven")
    formatter = build_log_formatter("json", False, io.StringIO())

    def render(*events: str) -> list[str]:
        """Every line, none with the marker; each of ``events`` is on one."""
        rendered = [formatter.format(record) for record in caplog.records]
        assert not [line for line in rendered if MARKER in line]
        for event in events:
            assert any(event in json.loads(line)["event"] for line in rendered), event
        return rendered

    return render


def test_a_minted_key_is_named_up_to_its_generated_id():
    """Fed by the key's own generator: a change of its format fails here."""
    service = FileStorageService(backend=MagicMock())
    stored, key = service._generate_storage_key("ent_1", "case-1", f"a_b {NAME}")
    named = key[: -len(stored)] + stored[:12]
    assert loggable_key(key) == named
    assert loggable_key(key + SIDECAR_SUFFIX) == f"{named} (sidecar)"
    prefix = service._case_prefix("ent_1", "case-1")
    assert loggable_key(prefix) == prefix == "ent_1/case-1/"


@pytest.mark.parametrize(
    "key",
    [
        f"{CASE_KEY}_a/{NAME}",
        f"../{KEY}",
        f"{MARKER} x/case_1/2026-01-01/0123456789ab_a",
        f"ent_1/case_1/2026-01-01/{NAME}",
        f"{MARKER}/\n",
        NAME,
        "",
        None,
    ],
)
def test_any_other_key_is_named_by_its_length(key):
    size = len(key or "")
    assert loggable_key(key) == f"<unrecognized storage key, {size} characters>"
    assert loggable_key("ent_1/") == "ent_1/"


def _s3(monkeypatch):
    held = {}
    client = MagicMock()
    client.put_object.side_effect = lambda **kw: held.update({kw["Key"]: kw["Body"]})
    client.get_object.side_effect = lambda **kw: {"Body": io.BytesIO(held[kw["Key"]])}
    monkeypatch.setattr(s3, "BOTO3_AVAILABLE", True)
    monkeypatch.setattr(s3, "BotoConfig", MagicMock())
    monkeypatch.setattr(s3, "boto3", MagicMock(client=lambda **_: client))
    return s3.S3StorageBackend(bucket_name="b", prefix="evidence")


@pytest.mark.parametrize("adapter", ["filesystem", "s3"])
async def test_a_file_stored_read_and_deleted(lines, monkeypatch, tmp_path, adapter):
    backend = (
        FilesystemStorageBackend(str(tmp_path))
        if adapter == "filesystem"
        else _s3(monkeypatch)
    )
    service = FileStorageService(backend=backend)
    stored = await service.store_file(b"x", NAME, "ent_1", "case_1", "text/plain")
    key = stored["storage_key"]
    assert MARKER in key, "the stored key is unchanged"
    assert await service.mark_linked(key)
    assert await service.retrieve_file(key) == b"x"
    assert await service.delete_file(key)
    rendered = lines("Stored file", "Retrieved file", "Deleted file")
    for event in ("Stored file", "Retrieved file", "Deleted file", "delete_file"):
        assert any(
            event in line and key.split(f"_{NAME}")[0] in line for line in rendered
        )


async def test_a_failing_or_refusing_backend(lines, tmp_path):
    backend = MagicMock()
    for method in ("store_file", "retrieve_file", "delete_file"):
        setattr(backend, method, AsyncMock(side_effect=RuntimeError(KEY)))
    service = FileStorageService(backend=backend)
    with pytest.raises(ServiceError):
        await service.store_file(b"x", NAME, "ent_1", "case_1", "text/plain")
    await service._write_sidecar(
        storage_key=KEY, case_id="case_1", enterprise_id="ent_1", linked=False
    )
    assert not await service.mark_linked(KEY)
    for call in (service.retrieve_file, service.delete_file):
        with pytest.raises(ServiceError):
            await call(KEY)
    with pytest.raises(ValueError):
        FilesystemStorageBackend(str(tmp_path))._get_full_path(f"../{NAME}")
    lines("store_file failed", "write_sidecar failed", "Refusing storage key")


async def test_the_orphan_sweep(lines):
    old = "2020-01-01T00:00:00+00:00"
    sidecars = [{}, {"uploaded_at": "never"}, *[{"uploaded_at": old}] * 4]
    keys = [f"{CASE_KEY[:-1]}{n}_{NAME}" for n in range(7)]
    storage = MagicMock()
    storage.survey_sidecars = AsyncMock(return_value=(keys, [KEY + SIDECAR_SUFFIX]))
    storage.read_sidecar = AsyncMock(side_effect=[RuntimeError(KEY), *sidecars] * 2)
    storage.delete_file = AsyncMock(side_effect=[True, True, RuntimeError(KEY)])
    for dry_run in (False, True):
        await cleanup_orphaned_files(
            storage=storage, ttl_hours=1, dry_run=dry_run, referenced_refs={keys[3]}
        )
    rendered = lines(
        "no corresponding file",
        "Unreadable sidecar",
        "missing uploaded_at",
        "unparseable",
        "Sidecar drift",
        "would delete orphan",
        "Deleted orphan",
        "Failed to delete orphan",
    )
    assert any("Deleted orphan" in x and keys[4][:36] in x for x in rendered)


async def test_an_attachment(lines):
    case = inquiry_case(case_id="case_aabb11223344", enterprise_id="ent_1")
    storage = MagicMock(
        store_file=AsyncMock(return_value={"storage_key": KEY}),
        mark_linked=AsyncMock(side_effect=[False, TimeoutError(), RuntimeError(KEY)]),
    )
    service = ps.PreprocessingService(
        classifier=uncertain_classifier(), logs_extractor=CrimeScene()
    )

    async def upload(preprocessing):
        return await attachments._preprocess_attachment(
            storage,
            preprocessing,
            case,
            Attachment(content=b"\x89PNG\x00", filename=NAME, content_type="image/png"),
            user_id="u1",
            turn_number=1,
        )

    stored, _ = await upload(service), await upload(service)
    result = await service.classify_and_extract("x", NAME, principal="u1")
    unhashed = result.model_copy(update={"content_hash": ""})
    await upload(MagicMock(classify_and_extract=AsyncMock(return_value=unhashed)))
    await attachments._mark_turn_uploads_linked(storage, [stored] * 3)
    lines(
        "skipping UTF-8 decode",
        "Duplicate upload",
        "No content_hash",
        "mark_linked returned False",
        "mark_linked timed out",
        "mark_linked failed",
    )


@pytest.mark.parametrize("output_format", ["excerpts", "count", "failed", "no storage"])
async def test_search_file(lines, context, output_format):  # noqa: F811
    storage = MagicMock(retrieve_file=AsyncMock(return_value=b"a timeout\n"))
    if output_format == "failed":
        storage.retrieve_file.side_effect = RuntimeError(KEY)
    [upload] = context.in_memory_case.uploaded_files
    upload.filename, upload.storage_ref = NAME, KEY
    tool = SearchFileTool(storage_service=storage)
    if output_format == "no storage":
        tool.storage_service = None
    params = {"evidence_id": "ev_abc", "query": "timeout"}
    await tool.execute_with_context({**params, "output_format": output_format}, context)
    assert any("ev_abc" in line for line in lines("search_file: "))


async def test_preprocessing(lines):
    """Below ``classify_and_extract`` no function is handed the name."""
    service = ps.PreprocessingService(
        classifier=uncertain_classifier(), logs_extractor=CrimeScene()
    )
    page = SourceMetadata(source_type="page_capture")
    for content, meta in (("x", None), ("x\n" * 300, None), ("x\n" * 300, page)):
        await service.classify_and_extract(content, NAME, meta, principal="u1")
    lines("raw passthrough", "Classification failed", "page_capture shape invalid")


def test_a_runbook_upload(lines):
    service = SimpleNamespace(upload_document=AsyncMock(return_value={}))
    for mime in ("text/markdown", "image/png"):
        _client(service, is_admin=False).post(
            "/api/v1/knowledge/documents",
            data={"title": "T", "document_type": "runbook"},
            files={"file": (f"{MARKER}.png", b"# A runbook", mime)},
        )
    lines("Uploading document: name_len=17, size=11", "Invalid file type")


async def test_a_conversion_and_its_retry(lines, monkeypatch, tmp_path):
    source = tmp_path / "tmp1.md"
    source.write_text("text")
    cut = SimpleNamespace(is_truncated=True, content="", finish_reason="length")
    route = MagicMock(model="m", route_kwargs=lambda: {})
    monkeypatch.setattr(conversion, "knowledge_route", lambda: route)
    monkeypatch.setattr(pipeline, "knowledge_route", lambda: route)
    monkeypatch.setattr(pipeline, "route_model_call", AsyncMock(return_value=cut))
    service = _real_service(None)
    service._preprocessor.preprocess = AsyncMock(
        return_value=SimpleNamespace(is_rejected=False, warnings=[], extracted_text="t")
    )
    with pytest.raises(ConversionRejectedError):
        await service.convert_document(
            source, "text/markdown", NAME, "personal", "u1", "ent_1"
        )
    lines("document_conversion_started", "document analysis (conv")


async def test_the_runbook_scan(lines, monkeypatch, tmp_path, real_db):  # noqa: F811
    kb = tmp_path / "kb"
    monkeypatch.setattr(runbook_id, "KNOWLEDGE_ROOT", kb)
    (kb / "global").mkdir(parents=True)
    (kb / "personal_u1").mkdir()
    (kb / "global" / f"a-{MARKER}.md").symlink_to(tmp_path)
    (kb / "global" / f"b-{MARKER}.md").mkdir()
    for path in (f"global/c-{MARKER}.md", f"personal_u1/d-{MARKER}.md"):
        (kb / path).write_text("# A runbook\n" + "y" * 300)
    taken = AsyncMock(side_effect=ConflictError("taken"))
    monkeypatch.setattr(runbook_scan, "_persist_job", taken)
    result = await _real_service(real_db).scan_for_runbooks(user_id="u1")
    assert all(MARKER in error for error in result["errors"]), "the caller has the name"
    assert len(result["errors"]) == 2
    size = len(f"a-{MARKER}.md")
    lines(
        f"outside the tree: file 1 of the walk (name_len={size})",
        "scan cannot read file 2 of the walk",
        "Scan skipped global-scope file 3 of the walk",
        f"already taken: file 4 of the walk (name_len={size}), scope=personal",
    )
