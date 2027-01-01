"""A turn's ``sources``: the runbooks its reply cites, and history keeps them.

- the save turns what the engine reported into published sources, each new this
  turn, and persists them with the assistant row; the turn response reads the
  same list, and so does the case telemetry;
- ``GET .../messages`` publishes them typed, and a stored source that no longer
  validates costs that citation, never the message.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from faultmaven.core.investigation.kb_prompt import TURN_METADATA_KB_PROMPTED
from faultmaven.models.api_models import TurnResponse
from faultmaven.models.case_ui import ProblemVerificationData
from faultmaven.modules.agent.domain.services.investigation_service.turn_bookkeeping import (
    _kb_sources,
    _record_turn_kb_sources,
    cited_runbook_ids,
)
from faultmaven.modules.agent.domain.services.investigation_service.turn_messages import (
    _append_turn_messages,
)
from faultmaven.modules.case.contracts import MESSAGE_METADATA_KB_SOURCES, CaseState
from faultmaven.modules.case.domain.models.case import Case
from faultmaven.modules.case.domain.models.problem import (
    ProblemStatus,
)
from faultmaven.modules.case.domain.services.case_service import CaseService
from tests.case_builders import inquiry_case

pytestmark = pytest.mark.unit


def _entry(doc: str, excerpt: str = "Rotate the logs before resizing.") -> dict:
    return {
        "title": f"Runbook {doc}",
        "summary": excerpt,
        "score": 0.7,
        "type": "runbook",
        "parent_document_id": doc,
        "trigger": "symptom",
    }


def _case(*, current_turn: int = 3, messages=None) -> Case:
    case = inquiry_case(
        case_id="case_aabb11223344",
        title="Disk full",
        description="d",
        enterprise_id="ent_1",
        current_turn=current_turn,
    )
    if messages is not None:
        case.messages = messages
    return case


def _assistant_row(turn: int, kb_sources=None) -> dict:
    metadata = {"progress_made": True}
    if kb_sources is not None:
        metadata[MESSAGE_METADATA_KB_SOURCES] = kb_sources
    return {
        "message_id": f"m-{turn}-a",
        "turn_number": turn,
        "role": "assistant",
        "content": f"answer {turn}",
        "created_at": datetime.now(UTC),
        "metadata": metadata,
    }


def _published(*entries: dict) -> list[dict]:
    return [s.model_dump(mode="json") for s in _kb_sources(list(entries))]


# ---------------------------------------------------------------------------
# What the save records
# ---------------------------------------------------------------------------


class TestTheTurnRecordsWhatItsReplyCites:
    def test_the_report_becomes_published_sources_and_leaves_turn_meta(self):
        turn_meta = {TURN_METADATA_KB_PROMPTED: [_entry("rb_a")]}
        _record_turn_kb_sources(turn_meta)

        assert TURN_METADATA_KB_PROMPTED not in turn_meta
        (source,) = turn_meta[MESSAGE_METADATA_KB_SOURCES]
        assert {k: v for k, v in source.items() if v is not None} == {
            "type": "knowledge_base",
            "content": "Rotate the logs before resizing.",
            "confidence": 0.7,
            "metadata": {
                "document_id": "rb_a",
                "title": "Runbook rb_a",
                "trigger": "symptom",
                "status": None,
                "last_updated": None,
            },
            "new_this_turn": True,
        }

    @pytest.mark.parametrize(
        "written, published",
        [("stale", "stale"), ("Draft", "draft"), ("looks fine to me", None)],
    )
    def test_a_source_carries_its_runbooks_status_and_date(self, written, published):
        """#3685. A status outside the vocabulary is text from an upload."""
        entry = {**_entry("rb_a"), "status": written, "last_updated": "2026-06-24"}
        (source,) = _published(entry)
        assert source["metadata"]["status"] == published
        assert source["metadata"]["last_updated"] == "2026-06-24"

    @pytest.mark.parametrize(
        "written, published",
        [
            ("2026-06-24T10:00:00Z", "2026-06-24"),
            ("by Jane Doe, 5 Elm Street", None),
            ("", None),
            (None, None),
        ],
    )
    def test_only_a_date_is_kept_as_the_date(self, written, published):
        (source,) = _published({**_entry("rb_a"), "last_updated": written})
        assert source["metadata"]["last_updated"] == published

    def test_nothing_cited_records_nothing(self):
        for turn_meta in ({}, {TURN_METADATA_KB_PROMPTED: []}):
            _record_turn_kb_sources(turn_meta)
            assert MESSAGE_METADATA_KB_SOURCES not in turn_meta
            assert cited_runbook_ids(turn_meta) == []

    def test_each_cited_runbook_is_counted_once(self):
        """Two sections of one runbook, and one with no id to count."""
        entries = [_entry("rb_b"), _entry("rb_a"), _entry("rb_b", "More."), _entry("")]
        turn_meta = {TURN_METADATA_KB_PROMPTED: entries}
        _record_turn_kb_sources(turn_meta)
        assert cited_runbook_ids(turn_meta) == ["rb_b", "rb_a"]

    def test_the_response_field_defaults_to_empty(self):
        response = TurnResponse(
            agent_response="ok",
            turn_number=1,
            milestones_completed=[],
            case_state=CaseState.INQUIRY,
            progress_made=False,
        )
        assert response.sources == []


async def _reply_row(case: Case, turn_meta: dict) -> dict:
    """The agent's row as the turn appends it (the turn's one commit stores
    that same row)."""
    _append_turn_messages(
        agent_response_text="Rotate the logs first.",
        turn_meta=turn_meta,
        updated_case=case,
    )
    return case.messages[-1]


class TestTheRowAndTheResponseShareOneList:
    async def test_the_row_carries_the_sources(self):
        row = await _reply_row(_case(), {TURN_METADATA_KB_PROMPTED: [_entry("rb_a")]})

        (stored,) = row["metadata"][MESSAGE_METADATA_KB_SOURCES]
        assert stored["metadata"]["document_id"] == "rb_a"
        assert stored["new_this_turn"] is True
        assert TURN_METADATA_KB_PROMPTED not in row["metadata"]

    async def test_a_turn_that_cites_none_stores_none(self):
        row = await _reply_row(_case(), {})
        assert MESSAGE_METADATA_KB_SOURCES not in row["metadata"]

    def test_the_turn_response_reads_the_recorded_list(self):
        import inspect

        from faultmaven.modules.agent.domain.services.investigation_service import (
            turn_response,
        )

        src = inspect.getsource(turn_response._build_turn_response)
        assert "turn_meta.get(MESSAGE_METADATA_KB_SOURCES)" in src
        assert "_kb_sources(" not in src


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------


def _user_row(turn: int) -> dict:
    return {
        "message_id": f"m-{turn}-u",
        "turn_number": turn,
        "role": "user",
        "content": "disk is full",
        "created_at": datetime.now(UTC),
        "metadata": {},
    }


async def _history(case: Case):
    repo = AsyncMock()
    repo.get = AsyncMock(return_value=case)
    service = CaseService(
        case_repository=repo, session_store=AsyncMock(), max_cases_per_user=50
    )
    response = await service.get_case_messages_enhanced(case_id=case.case_id, limit=100)
    return response.messages


class TestHistoryPublishesThem:
    async def test_the_stored_sources_come_back_typed_and_not_twice(self):
        stored = _published(_entry("rb_a"))
        stored[0]["new_this_turn"] = True
        case = _case(messages=[_user_row(3), _assistant_row(3, stored)])

        user, assistant = await _history(case)

        assert user.sources is None
        assert [s.metadata["document_id"] for s in assistant.sources] == ["rb_a"]
        assert assistant.sources[0].new_this_turn is True
        assert assistant.metadata == {"progress_made": True}

    async def test_a_row_stored_before_the_push_was_removed_still_reads(self):
        """Such rows hold the ``root_cause`` trigger and ``also_pushed``."""
        stored = _published({**_entry("rb_a"), "trigger": "root_cause"})
        stored[0]["metadata"]["also_pushed"] = True
        stored[0]["new_this_turn"] = False
        _, assistant = await _history(
            _case(messages=[_user_row(3), _assistant_row(3, stored)])
        )
        (source,) = assistant.sources
        assert source.metadata["trigger"] == "root_cause"
        assert source.new_this_turn is False

    async def test_a_row_without_them_publishes_none(self):
        case = _case(messages=[_user_row(3), _assistant_row(3)])
        _, assistant = await _history(case)
        assert assistant.sources is None

    async def test_an_unreadable_source_costs_the_citation_not_the_message(self):
        good = _published(_entry("rb_a"))[0]
        bad = {"type": "not-a-source-type", "content": "x"}
        case = _case(messages=[_user_row(3), _assistant_row(3, [bad, good])])

        messages = await _history(case)

        assert [m.role for m in messages] == ["user", "assistant"]
        assert [s.metadata["document_id"] for s in messages[1].sources] == ["rb_a"]


class TestProblemStatusIsAnEnum:
    def test_the_field_is_the_domain_enum_and_serializes_to_its_value(self):
        data = ProblemVerificationData(
            symptom_statement="disk full",
            severity="medium",
            problem_status=ProblemStatus.INVALIDATED,
        )
        assert data.problem_status is ProblemStatus.INVALIDATED
        assert data.model_dump(mode="json")["problem_status"] == "invalidated"

    def test_the_published_schema_names_the_four_values(self):
        schema = ProblemVerificationData.model_json_schema()
        ref = schema["properties"]["problem_status"]["anyOf"][0]["$ref"].rsplit("/", 1)[
            -1
        ]
        assert set(schema["$defs"][ref]["enum"]) == {
            "unverified",
            "verified",
            "revision_pending",
            "invalidated",
        }
