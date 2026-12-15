"""#3431: a byte-identical re-paste is THIS turn's submission in the prompt.

Per-case content-hash dedup hands a re-submission the row an earlier turn
minted, and that row keeps its minted turn (its citable name, #1207). The
prompt used to key "what this turn carried" on that minted turn alone, so a
re-paste turn rendered no item ``fresh_this_turn``, no item
``identical_to_prior_upload_at_turn``, and the newest OTHER upload first. The
model then took that other upload for the paste, or called the paste
unreadable and asked for it again — on two sim cases, for up to six turns.

These drive the real ``InvestigationService.process_turn`` with the paste the
turns route builds, and render ``<evidence_collected>`` from the case the engine
is handed, at the moment it is handed it.
"""

import hashlib
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from faultmaven.core.investigation.prompts.context_builder.evidence import (
    _build_evidence_context,
)
from faultmaven.core.investigation.prompts.fence import PromptFence, mint_token
from faultmaven.core.investigation.prompts.templates.fallback import (
    _fallback_stub_block,
)
from faultmaven.core.investigation.prompts.templates.tool_text import NO_TOOLS
from faultmaven.core.investigation.schemas import Attachment, TurnPayload
from faultmaven.models.api import DataType
from faultmaven.models.api_models import IntentType, QueryIntent
from faultmaven.modules.agent.domain.services.investigation_service.service import (
    InvestigationService,
)
from faultmaven.modules.case.api.routes.dependencies import resolve_paste_source_meta
from faultmaven.modules.case.domain.models.evidence import (
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
    UploadedFile,
)

pytestmark = pytest.mark.unit

PASTE = "NAME READY STATUS\norder-processing-7d9 1/1 Running\n"
PASTE_ID = "file_aaaaaaaaaaaa"  # pasted at turn 2
LATER_ID = "file_bbbbbbbbbbbb"  # another paste, turn 3: the newest upload
PASTE_TURN, LATER_TURN, CURRENT = 2, 3, 4


class _Preprocessing:
    """The extractor's real hash of the content, so the same bytes dedup."""

    async def classify_and_extract(
        self, content, filename, source_metadata=None, *, principal
    ):
        return SimpleNamespace(
            summary="Pod listing.",
            structural_index="order-processing-7d9 1/1 Running",
            detailed_data_type=DataType.UNSTRUCTURED_TEXT,
            content_hash=hashlib.sha256(content.encode("utf-8")).hexdigest(),
            coverage_start_ts=None,
            coverage_end_ts=None,
            coverage_source=None,
            extraction_method="structure_extraction",
            extraction_metadata={},
        )


def _paste_row(file_id: str, turn: int, text: str) -> UploadedFile:
    return UploadedFile(
        file_id=file_id,
        filename=f"pasted-content-2026121{turn}T000000.txt",
        size_bytes=len(text),
        content_type="text/plain",
        content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        uploaded_at_turn=turn,
        uploaded_at=datetime.now(timezone.utc),
        uploaded_by="user_123",
        upload_source="text_paste",
        storage_ref=f"ref/{file_id}",
        data_type="unstructured_text",
        structural_index=f"extract of {file_id}: {text}",
    )


def _re_paste(query=None) -> TurnPayload:
    """What the turns route builds for ``pasted_content`` (no ``query``)."""
    meta, prefix = resolve_paste_source_meta("paste", None)
    return TurnPayload(
        query=query,
        attachments=[
            Attachment(
                content=PASTE.encode("utf-8"),
                filename=f"{prefix}20261214T000400.txt",
                content_type="text/plain",
                source_metadata=meta,
            )
        ],
        intent=QueryIntent(type=IntentType.CONVERSATION),
    )


@pytest.fixture
def seen(mock_milestone_engine):
    """The prompt's view of the case, rendered when the engine is handed it."""
    captured: dict = {}
    delegate = mock_milestone_engine._process_turn

    async def spy(*, case, user_message, attachments=None, **kwargs):
        captured["block"] = _build_evidence_context(case)
        captured["stub"] = _fallback_stub_block(
            case, PromptFence(mint_token()), NO_TOOLS
        )
        captured["user_message"] = user_message
        captured["attachments"] = attachments
        return await delegate(
            case=case,
            user_message=user_message,
            attachments=attachments,
            intent_type=kwargs.get("intent_type"),
            intent_data=kwargs.get("intent_data"),
            user_id=kwargs.get("user_id"),
        )

    mock_milestone_engine.process_turn = AsyncMock(side_effect=spy)
    return captured


async def _run(mock_milestone_engine, repo, case, user_id, payload, *, cited=False):
    service = InvestigationService(
        milestone_engine=mock_milestone_engine, case_repository=repo
    )
    service.preprocessing_service = _Preprocessing()
    case.user_id = user_id
    case.current_turn = CURRENT - 1
    case.uploaded_files = [
        _paste_row(PASTE_ID, PASTE_TURN, PASTE),
        _paste_row(LATER_ID, LATER_TURN, "a different paste\nwith other lines\n"),
    ]
    if cited:
        # The reported cases were INVESTIGATING, the paste already cited.
        case.evidence = [
            Evidence(
                evidence_id="ev_aaaaaaaaaaaa",
                source_file_id=PASTE_ID,
                summary="order-processing pod is Running",
                category=EvidenceCategory.SYMPTOM_EVIDENCE,
                source_type=EvidenceSourceType.LOGS,
                collected_at=datetime.now(timezone.utc),
                collected_by="user_123",
                collected_at_turn=PASTE_TURN,
                primary_purpose="pod state",
            )
        ]
    await repo.save(case)
    return await service.process_turn(
        case_id=case.case_id, user_id=user_id, payload=payload
    )


def _tag(block: str, file_id: str) -> str:
    return next(line for line in block.splitlines() if f'file_id="{file_id}"' in line)


@pytest.mark.parametrize(
    "query", [None, "I can't get that"], ids=["implicit query", "typed message"]
)
async def test_the_re_paste_is_named_as_this_turns_submission(
    mock_milestone_engine,
    mock_case_repository,
    sample_case,
    sample_user_id,
    seen,
    query,
):
    await _run(
        mock_milestone_engine,
        mock_case_repository,
        sample_case,
        sample_user_id,
        _re_paste(query),
    )

    assert seen["attachments"][0]["file_id"] == PASTE_ID  # dedup reused the row
    assert seen["attachments"][0]["is_novel"] is False
    block = seen["block"]
    repasted = _tag(block, PASTE_ID)
    assert 'fresh_this_turn="true"' in repasted
    assert f'identical_to_prior_upload_at_turn="{PASTE_TURN}"' in repasted
    assert 'label="pasted text (turn 2)"' in repasted  # its name does not move
    later = _tag(block, LATER_ID)
    assert "fresh_this_turn" not in later
    assert "identical_to_prior_upload_at_turn" not in later
    # This turn's item leads; the newer upload is history behind it.
    assert block.index(f'file_id="{PASTE_ID}"') < block.index(f'file_id="{LATER_ID}"')


async def test_a_cited_re_paste_is_named_and_rendered_in_the_floor(
    mock_milestone_engine, mock_case_repository, sample_case, sample_user_id, seen
):
    """The re-pasted item already backs an Evidence row: the floor still names
    it as this turn's submission, with its content, ahead of the rows."""
    await _run(
        mock_milestone_engine,
        mock_case_repository,
        sample_case,
        sample_user_id,
        _re_paste(),
        cited=True,
    )

    block = seen["block"]
    floor = block[: block.index("<evidence ")]
    repasted = _tag(floor, PASTE_ID)
    assert repasted.lstrip().startswith("<uploaded_file")
    assert 'fresh_this_turn="true"' in repasted
    assert f'identical_to_prior_upload_at_turn="{PASTE_TURN}"' in repasted
    assert "order-processing-7d9 1/1 Running" in floor
    row = next(l for l in block.splitlines() if "<evidence " in l and PASTE_ID in l)
    assert 'fresh_this_turn="true"' in row


async def test_the_fallback_stub_names_the_re_paste(
    mock_milestone_engine, mock_case_repository, sample_case, sample_user_id, seen
):
    """The degraded prompt names this turn's uploads; a re-paste is one."""
    await _run(
        mock_milestone_engine,
        mock_case_repository,
        sample_case,
        sample_user_id,
        _re_paste(),
    )

    assert PASTE_ID in seen["stub"]
    assert LATER_ID not in seen["stub"]


async def test_a_new_paste_is_unchanged(
    mock_milestone_engine, mock_case_repository, sample_case, sample_user_id, seen
):
    """The control: different bytes mint a new row, fresh and unmarked, and the
    earlier paste is not."""
    payload = _re_paste()
    payload.attachments[0].content = b"something else entirely\n"

    await _run(
        mock_milestone_engine,
        mock_case_repository,
        sample_case,
        sample_user_id,
        payload,
    )

    new_id = seen["attachments"][0]["file_id"]
    assert new_id not in (PASTE_ID, LATER_ID)
    assert 'fresh_this_turn="true"' in _tag(seen["block"], new_id)
    assert "identical_to_prior_upload_at_turn" not in seen["block"]
    assert "fresh_this_turn" not in _tag(seen["block"], PASTE_ID)
