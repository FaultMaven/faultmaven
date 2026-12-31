"""No log line holds a file's name; one about a stored object names its key up to
the generated id (#3614, principles §7 "What a log line may hold", rules 1 and 3).

Each test puts :data:`MARKER` in a file's name, also where the name comes as a
reference or in a content type, drives one group of sites, and renders every record, ``DEBUG`` included, through the chain's formatter.
"""

import http.server
import io
import json
import logging
import re
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.core.investigation import evidence_processor
from faultmaven.core.investigation.milestone_engine import (
    evidence_need_updates,
    hypothesis_updates,
    milestone_inference,
    response_application,
)
from faultmaven.core.investigation.milestone_engine.turn_records import (
    REFUSED_EVIDENCE_SLOT,
)
from faultmaven.core.investigation.schemas import (
    Attachment,
    EvidenceQualityIssue,
    HypothesisEvidenceLinkToAdd,
)
from faultmaven.exceptions import ConflictError, NotFoundError, ServiceError
from faultmaven.infrastructure.logging.config import (
    FaultMavenLogger,
    build_log_formatter,
)
from faultmaven.infrastructure.storage import s3
from faultmaven.infrastructure.storage.filesystem import FilesystemStorageBackend
from faultmaven.models.api import SourceMetadata
from faultmaven.modules.agent.domain.services.investigation_service import (
    attachments,
    reclassification,
)
from faultmaven.modules.agent.jobs import storage_cleanup
from faultmaven.modules.agent.jobs.storage_cleanup import cleanup_orphaned_files
from faultmaven.modules.agent.tools.deep_analysis_tool import DeepAnalysisTool
from faultmaven.modules.agent.tools.reclassify_evidence_tool import (
    ReclassifyEvidenceTool,
)
from faultmaven.modules.agent.tools.search_file_tool import SearchFileTool
from faultmaven.modules.agent.tools.vectorize_file_tool import VectorizeFileTool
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
from faultmaven.utils.loggable_key import (
    loggable_key,
    loggable_media_type,
    loggable_ref,
)
from tests.case_builders import inquiry_case
from tests.unit.core.investigation import test_hypothesis_dedup as dedup
from tests.unit.modules.agent.tools.test_reclassify_evidence_tool import _enable_flag
from tests.unit.modules.agent.tools.test_search_file_tool import context  # noqa: F401
from tests.unit.modules.knowledge.test_conversion_path_containment import (  # noqa: F401
    _real_service,
    real_db,
)
from tests.unit.modules.knowledge.test_document_preprocessor_existing_runbook import (
    _app_with_real_service,
)
from tests.unit.modules.knowledge.test_upload_document_scope_gate import _client
from tests.unit.modules.preprocessing.extraction_stubs import CrimeScene
from tests.unit.modules.preprocessing.uncertain_classifier import uncertain_classifier

pytestmark = [pytest.mark.unit, pytest.mark.security]

MARKER = "zqxmarker3614"
NAME = f"{MARKER}.log"
CASE_KEY = "ent_1/case_1/2026-01-01/0123456789ab"
KEY = f"{CASE_KEY}_{NAME}"
MIME = f'image/png; name="{MARKER}.png"'
UNKNOWN = f"<unrecognized reference, {len(NAME)} characters>"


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


@pytest.mark.parametrize(
    "ref",
    ["ev_0123456789ab", "file_0123456789ab", "new_index_2", REFUSED_EVIDENCE_SLOT],
)
def test_a_reference_is_named_only_in_a_form_we_mint(ref):
    assert loggable_ref(ref) == ref
    for other in (f"{ref}\n", f"{ref} {NAME}", f"[{ref}]", ref.upper(), NAME, "", None):
        size = len(str(other))
        assert loggable_ref(other) == f"<unrecognized reference, {size} characters>"


@pytest.mark.parametrize(
    "text",
    [
        "ev_payroll-outage",
        "ev_0123456789abc",
        "file_payroll.log",
        "file_0123456789abc",
        "new_index_payroll",
        "new_index_1234",
        "ev_refused_payroll",
    ],
)
def test_a_text_that_only_begins_as_a_reference_is_named_by_its_length(text):
    assert loggable_ref(text) == f"<unrecognized reference, {len(text)} characters>"


def test_a_content_type_is_named_without_its_parameters():
    assert loggable_media_type(MIME) == "image/png"
    assert loggable_media_type("text/markdown") == "text/markdown"
    for other in (f'name="{NAME}"', f"image/png {NAME}", "", None):
        size = len(other or "")
        said = f"<unrecognized content type, {size} characters>"
        assert loggable_media_type(other) == said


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
    stored = await service.store_file(b"x", NAME, "ent_1", "case_1", MIME)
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


class _ObjectStore(http.server.BaseHTTPRequestHandler):
    """Just enough of S3 for the adapter: one object, whatever its key."""

    def _answer(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = b"x" if self.command == "GET" else b""
        self.send_response(204 if self.command == "DELETE" else 200)
        self.send_header("Content-Length", str(len(body)))
        if self.command == "PUT":
            self.wfile.write(b"".join(self._headers_buffer) + b"not a header\r\n")
            self._headers_buffer = []
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_PUT = do_HEAD = do_DELETE = _answer

    def log_message(self, *args):
        pass


@pytest.mark.parametrize("pinned", [True, False])
async def test_the_libraries_under_the_s3_adapter(lines, caplog, monkeypatch, pinned):
    """Unpinned is the control: each pin names a logger that wrote the name."""
    pytest.importorskip("boto3", reason="boto3 is a cloud-only dependency")
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "testing")
    pins = ("botocore", "urllib3", "urllib3.connection")
    for name in (*pins, "boto3", "s3transfer"):
        caplog.set_level(logging.NOTSET, logger=name)
    if pinned:
        FaultMavenLogger.quiet_noisy_third_party_loggers()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ObjectStore)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        backend = s3.S3StorageBackend(
            "bucket", endpoint_url=f"http://127.0.0.1:{server.server_port}"
        )
        await backend.store_file(KEY, b"x")
        assert await backend.retrieve_file(KEY) == b"x"
        assert await backend.delete_file(KEY)
    finally:
        server.shutdown()
        server.server_close()
    if pinned:
        lines("Stored file", "Retrieved file", "Deleted file")
        return
    named = {(r.name, r.levelname) for r in caplog.records if MARKER in r.getMessage()}
    assert ("urllib3.connection", "WARNING") in named
    assert {name.split(".")[0] for name, _ in named} == {"botocore", "urllib3"}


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


async def test_the_orphan_sweep(lines, monkeypatch):
    monkeypatch.setattr(
        storage_cleanup, "load_archived_case_ids", AsyncMock(return_value=set())
    )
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
            Attachment(content=b"\x89PNG\x00", filename=NAME, content_type=MIME),
            user_id="u1",
            turn_number=1,
        )

    stored, _ = await upload(service), await upload(service)
    result = await service.classify_and_extract("x", NAME, principal="u1")
    unhashed = result.model_copy(update={"content_hash": ""})
    await upload(MagicMock(classify_and_extract=AsyncMock(return_value=unhashed)))
    await attachments._mark_turn_uploads_linked(storage, [stored] * 3)
    rendered = lines(
        "skipping UTF-8 decode",
        "Duplicate upload",
        "No content_hash",
        "mark_linked returned False",
        "mark_linked timed out",
        "mark_linked failed",
    )
    assert any('"content_type": "image/png"' in line for line in rendered)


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


async def test_a_file_name_passed_to_a_tool_as_a_reference(
    lines, context
):  # noqa: F811
    """The answer still quotes it; a lookup that fails reaches the last arm."""
    params = {"evidence_id": NAME, "query": "timeout"}
    tool = SearchFileTool(storage_service=MagicMock())
    answered = await tool.execute_with_context(params, context)
    assert NAME in answered.error
    reclassifier = MagicMock(
        reclassify_in_turn=AsyncMock(side_effect=NotFoundError("Evidence", NAME))
    )
    with _enable_flag(True):
        answered = await ReclassifyEvidenceTool(reclassifier).execute_with_context(
            {"evidence_id": NAME, "data_type": "logs_and_errors"}, context
        )
    assert NAME in answered.error
    context.in_memory_case.find_uploaded_file = MagicMock(side_effect=RuntimeError)
    for tool in (tool, DeepAnalysisTool(MagicMock()), VectorizeFileTool(MagicMock())):
        assert not (await tool.execute_with_context(params, context)).success
    lines(
        f"search_file: evidence {UNKNOWN} not found",
        f"reclassify_evidence: not found for {UNKNOWN}",
        f"search_file failed for {UNKNOWN}",
        f"Deep analysis failed for evidence {UNKNOWN}",
        f"vectorize_file failed for {UNKNOWN}",
    )


async def test_a_file_name_in_a_response_as_a_reference(lines):
    case, manager = dedup._case(), MagicMock()
    standing = dedup._add_hyp(case, "pool exhausted", dedup.HypothesisCategory.DATABASE)
    link = HypothesisEvidenceLinkToAdd(
        hypothesis_id_ref=standing.hypothesis_id,
        evidence_id_ref=NAME,
        stance="supports",
        reasoning="r",
    )
    hypothesis_updates._apply_hypothesis_evidence_links(manager, case, [link], {})
    need = SimpleNamespace(
        need_id="eneed_0123456789ab",
        motivating_hypothesis_ids=[],
        fulfilling_evidence_ids=[NAME, "new_index_0"],
    )
    slots = {"evidence_slots": [REFUSED_EVIDENCE_SLOT]}
    evidence_need_updates._apply_evidence_need_updates(case, [need], slots, 5)
    assert response_application._journal_evidence_id(case, NAME, {}) is None
    assert not milestone_inference._source_file_resolves(case, NAME)
    trail = SimpleNamespace(evidence_analyzed=[f"turn_{NAME}"])
    evidence_processor.validate_milestone_claims(case, [], trail)
    issue = EvidenceQualityIssue(
        evidence_id=NAME, issue_type="corrupted", severity="minor", description="d"
    )
    updates = dedup._DSU(evidence_quality_issues=[issue])
    await dedup._engine().responses._apply_investigation_updates(
        case, updates, dedup._meta()
    )
    lines(
        f"Cannot resolve reference '{UNKNOWN}' to evidence ID '{UNKNOWN}'",
        f"dangling evidence ID(s) on evidence_need_update for case {case.case_id}: "
        f"['{UNKNOWN}', 'ev_refused']",
        f"without its evidence reference '{UNKNOWN}'",
        f"Evidence source_file_id {UNKNOWN} does not resolve",
        "Invalid turn reference format: <unrecognized reference",
        f"Evidence quality issue detected: {UNKNOWN}, minor (issue_type_len=9)",
    )


async def test_a_file_name_in_a_clients_reclassification(lines):
    case = inquiry_case(case_id="case_aabb11223344", enterprise_id="ent_1")
    with pytest.raises(NotFoundError) as refused:
        await reclassification._handle_file_reclassification(
            MagicMock(),
            MagicMock(),
            case=case,
            file_id=NAME,
            data_type_value="logs_and_errors",
            user_id="u1",
        )
    assert refused.value.resource_id == NAME
    assert str(refused.value) == str(NotFoundError("UploadedFile", NAME))
    lines(f"Processing file reclassification: {UNKNOWN} → logs_and_errors")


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
    for mime in ("text/markdown", MIME):
        _client(service, is_admin=False).post(
            "/api/v1/knowledge/documents",
            data={"title": "T", "document_type": "runbook"},
            files={"file": (f"{MARKER}.png", b"# A runbook", mime)},
        )
    lines(
        "Uploading document: name_len=17, size=11",
        "Invalid file type for runbook upload: image/png (name_len=17)",
    )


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
        await service.convert_document(source, MIME, NAME, "personal", "u1", "ent_1")
    rendered = lines("document_conversion_started", "document analysis (conv")
    assert any('"content_type": "image/png"' in line for line in rendered)


@pytest.mark.parametrize(
    "name, kept",
    [
        (f"Dr. {MARKER} report", ""),
        (f"{MARKER}.PDF", ".pdf"),
        # Its end is not read as the reason, nor too long for the file system.
        ("report.decode", ""),
        ("report.unsupported", ""),
        ("report." + "x" * 300, ""),
    ],
)
def test_a_document_the_parser_cannot_read(lines, name, kept):
    """The temporary file's name holds an allowed extension at most."""
    with _app_with_real_service() as client:
        response = client.post(
            "/api/v1/knowledge/convert",
            data={"scope": "personal"},
            files={"file": (name, b"%PDF-1.4 broken", "application/pdf")},
        )
    lines("document extraction failed for")
    body = response.json()
    assert (response.status_code, body["error_code"]) == (422, "FILE_CORRUPT")
    said = rf"Failed to parse tmp\w+{re.escape(kept)} \(PdfStreamError\)"
    assert re.fullmatch(said, body["detail"])


async def test_the_runbook_scan(lines, monkeypatch, tmp_path, real_db):  # noqa: F811
    kb = tmp_path / "kb"
    monkeypatch.setattr(runbook_id, "KNOWLEDGE_ROOT", kb)
    (kb / "global").mkdir(parents=True)
    (kb / "personal_u1").mkdir()
    outside = tmp_path / "zqxtarget.md"
    outside.write_text("# A runbook\n" + "y" * 300)
    (kb / "global" / f"a-{MARKER}.md").symlink_to(outside)
    (kb / "global" / f"b-{MARKER}.md").mkdir()
    for path in (f"global/c-{MARKER}.md", f"personal_u1/d-{MARKER}.md"):
        (kb / path).write_text("# A runbook\n" + "y" * 300)
    taken = AsyncMock(side_effect=ConflictError("taken"))
    monkeypatch.setattr(runbook_scan, "_persist_job", taken)
    result = await _real_service(real_db).scan_for_runbooks(user_id="u1")
    refused, unreadable, held = result["errors"]
    assert refused == f"a-{MARKER}.md: outside the knowledge folder"
    assert unreadable.startswith(f"b-{MARKER}.md: cannot read")
    assert held.startswith(f"d-{MARKER}.md: runbook id")
    assert f"c-{MARKER}" not in str(result), "a skipped global file is not named"
    assert "zqxtarget" not in str(result) and str(tmp_path) not in str(result)
    size = len(f"a-{MARKER}.md")
    lines(
        f"outside the tree: file 1 of the walk (name_len={size})",
        "scan cannot read file 2 of the walk",
        "Scan skipped global-scope file 3 of the walk",
        f"already taken: file 4 of the walk (name_len={size}), scope=personal",
    )
