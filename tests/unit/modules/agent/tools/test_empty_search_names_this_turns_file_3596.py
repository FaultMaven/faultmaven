"""#3596: an empty ``search_file`` answer says when it did not read this turn's file.

The model searched an older file for what the user had just pasted, got "No
matches found.", and told the user the paste did not hold it. When the turn
brought stored files and none of them is the file searched, the answer now
begins with a field that lists them. Every one of their ids must reach the
model, so those tests read the answer as the tool loop relays it: formatted,
redacted and cut. Every other answer is what it was before, byte for byte.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from faultmaven.core.investigation.milestone_engine.generation import (
    StructuredOutputGenerator,
)
from faultmaven.infrastructure.security.case_redaction import CaseRedactionContext
from faultmaven.infrastructure.security.redaction import DataSanitizer
from faultmaven.models.interfaces import ToolResult
from faultmaven.modules.agent.tools.base import ToolContext
from faultmaven.modules.agent.tools.search_file_tool import SearchFileTool
from faultmaven.modules.case.contracts import (
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
    UploadedFile,
)
from tests.case_builders import investigating_case
from tests.model_content import disabled_redaction

pytestmark = pytest.mark.unit

FORMATS = pytest.mark.parametrize("output_format", ["excerpts", "count"])

NOW = 5
OLD, NEW, NEW_2 = "file_aaaaaaaaaaaa", "file_bbbbbbbbbbbb", "file_cccccccccccc"
OLD_EV, NEW_EV = "ev_aaaaaaaaaaaa", "ev_bbbbbbbbbbbb"

FIELD = "uploaded_this_turn_not_read_by_this_search"

#: The ``suggestion`` for a miss in ``CONTENT`` before #3596.
CONTENT = b"alpha beta\nalpha beta\n"
BEFORE = "No matches found. File contains these terms: alpha, beta"


def _file(file_id: str, turn: int, *, stored: bool = True, **over) -> UploadedFile:
    fields = {
        "file_id": file_id,
        "filename": f"{file_id[-1]}.log",
        "size_bytes": len(CONTENT),
        "uploaded_at_turn": turn,
        "upload_source": "file_upload",
        "storage_ref": f"evidence/{file_id}" if stored else None,
    }
    return UploadedFile(**{**fields, **over})


def _row(evidence_id: str, file_id: str) -> Evidence:
    return Evidence(
        evidence_id=evidence_id,
        source_file_id=file_id,
        summary="s",
        category=EvidenceCategory.SYMPTOM_EVIDENCE,
        source_type=EvidenceSourceType.LOGS,
        primary_purpose="Test",
        collected_at_turn=1,
        collected_by="llm",
    )


def _case(*new_files: UploadedFile, rows: tuple[Evidence, ...] = ()):
    """An older file with its evidence row, and what this turn brought."""
    return investigating_case(
        statement="Checkout requests fail",
        current_turn=NOW,
        uploaded_files=[_file(OLD, 1), *new_files],
        evidence=[_row(OLD_EV, OLD), *rows],
    )


async def _answer(
    case,
    id_: str,
    fmt: str,
    *,
    query="zzz",
    search_type="keyword",
    content=CONTENT,
    reloaded=False,
) -> ToolResult:
    storage = AsyncMock()
    storage.retrieve_file = AsyncMock(return_value=content)
    repo = AsyncMock()
    repo.get = AsyncMock(return_value=case)
    result = await SearchFileTool(storage_service=storage).execute_with_context(
        {
            "evidence_id": id_,
            "query": query,
            "search_type": search_type,
            "output_format": fmt,
        },
        ToolContext(
            session_id="s",
            case_id=case.case_id,
            enterprise_id="o",
            user_id="u",
            case_repository=repo,
            in_memory_case=None if reloaded else case,
            redaction_ctx=disabled_redaction(),
        ),
    )
    assert result.success, result.error
    return result


async def _search(*args, **kwargs) -> dict:
    return (await _answer(*args, **kwargs)).data


async def _relayed(result: ToolResult) -> str:
    """The answer as the model reads it: the tool loop's own formatting, the
    real redaction, and the loop's cut."""
    loop = StructuredOutputGenerator
    redacted, _ = await loop._redact_tool_result(
        loop._format_tool_result(result, "search_file"),
        CaseRedactionContext(case_id="case_3596", sanitizer=DataSanitizer()),
    )
    text = str.__str__(redacted)
    if len(text) > loop.TOOL_RESULT_MAX_CHARS:
        text = loop._truncate_tool_result(text, "search_file")[0]
    return text


def _before(id_: str, label: str, fmt: str) -> str:
    """The whole empty answer as it was before #3596, serialized as the model
    reads it, so key order counts."""
    head = {
        "evidence_id": id_,
        "label": label,
        "search_type": "keyword",
        "query": "zzz",
        "output_format": fmt,
    }
    counts = (
        {"results_count": 0, "total_matches": 0, "truncated": False, "results": []}
        if fmt == "excerpts"
        else {
            "match_count": 0,
            "results_count": 0,
            "truncated": False,
            "matched_lines": [],
        }
    )
    tail = {
        "vocabulary": {"patterns": [], "frequent_tokens": ["alpha", "beta"]},
        "suggestion": BEFORE,
    }
    return json.dumps({**head, **counts, **tail})


@FORMATS
@pytest.mark.parametrize("id_", [OLD_EV, OLD])
async def test_an_empty_search_of_an_older_file_names_this_turns_file(
    id_, output_format
):
    paste = _file(NEW, NOW, filename="pasted-content-1.txt", upload_source="text_paste")
    data = await _search(_case(paste), id_, output_format)

    assert next(iter(data)) == FIELD
    assert data.pop(FIELD) == [{"file_id": NEW, "label": paste.display_name}]
    # Nothing else in the answer moved, ``suggestion`` included.
    assert json.dumps(data) == _before(id_, "a.log", output_format)


@FORMATS
async def test_every_stored_file_of_this_turn_is_named(output_format):
    unstored = _file("file_dddddddddddd", NOW, stored=False)
    case = _case(_file(NEW, NOW), _file(NEW_2, NOW), unstored)

    data = await _search(case, OLD_EV, output_format)

    assert data[FIELD] == [
        {"file_id": NEW, "label": "b.log"},
        {"file_id": NEW_2, "label": "c.log"},
    ]


@FORMATS
async def test_a_file_submitted_again_this_turn_counts_as_this_turns(output_format):
    again = _file(NEW, 2)
    again.mark_resubmitted(NOW)
    case = _case(rows=(_row(NEW_EV, NEW),))
    case.uploaded_files.append(again)

    data = await _search(case, OLD_EV, output_format)
    assert data[FIELD] == [{"file_id": NEW, "label": "b.log"}]

    # A reloaded case has lost the mark, so the tool does not claim to know.
    reloaded = await _search(case, OLD_EV, output_format, reloaded=True)
    assert json.dumps(reloaded) == _before(OLD_EV, "a.log", output_format)


#: File names the redactor reads as a secret and its value.
SECRET_LIKE = ["=".join(("token", "abc.log")), ": ".join(("PASSWORD", "rotated.txt"))]


@FORMATS
@pytest.mark.parametrize("searched", ["a.log", *SECRET_LIKE])
@pytest.mark.parametrize(
    "first, second", [SECRET_LIKE, SECRET_LIKE[::-1]], ids=["token", "password"]
)
async def test_the_ids_reach_the_model_whatever_the_labels(
    first, second, searched, output_format
):
    case = _case(_file(NEW, NOW, filename=first), _file(NEW_2, NOW, filename=second))
    case.uploaded_files[0].filename = searched

    text = await _relayed(await _answer(case, OLD_EV, output_format))

    assert "abc.log" not in text, "premise: the redactor ran on the labels"
    assert NEW in text and NEW_2 in text


@FORMATS
async def test_the_ids_reach_the_model_past_a_vocabulary_longer_than_the_cut(
    output_format,
):
    paths = "\n".join(f"open /srv/{i}/{'d' * 300}/x.log failed" for i in range(40))
    result = await _answer(
        _case(_file(NEW, NOW), _file(NEW_2, NOW)),
        OLD_EV,
        output_format,
        content=paths.encode(),
    )
    cap = StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS
    assert len(json.dumps(result.data["vocabulary"])) > cap, "premise"

    text = await _relayed(result)

    assert NEW in text and NEW_2 in text


@FORMATS
async def test_the_ids_reach_the_model_past_a_query_longer_than_the_cut(output_format):
    """A regex has no length limit, and the answer repeats it."""
    result = await _answer(
        _case(_file(NEW, NOW), _file(NEW_2, NOW)),
        OLD_EV,
        output_format,
        query="z" * (StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS + 1),
        search_type="regex",
    )

    text = await _relayed(result)

    assert NEW in text and NEW_2 in text


@FORMATS
@pytest.mark.parametrize(
    "new_files, rows, id_, label",
    [
        pytest.param([_file(NEW, NOW)], (), NEW, "b.log", id="this-turns-file-id"),
        pytest.param(
            [_file(NEW, NOW)],
            (_row(NEW_EV, NEW),),
            NEW_EV,
            "b.log",
            id="an-evidence-id-of-this-turns-file",
        ),
        pytest.param(
            [_file(NEW, NOW), _file(NEW_2, NOW)], (), NEW, "b.log", id="one-of-several"
        ),
        pytest.param([], (), OLD_EV, "a.log", id="no-upload-this-turn"),
        pytest.param(
            [_file(NEW, NOW - 1)], (), OLD_EV, "a.log", id="an-earlier-turns-upload"
        ),
        pytest.param(
            [_file(NEW, NOW, stored=False)], (), OLD_EV, "a.log", id="nothing-stored"
        ),
    ],
)
async def test_every_other_empty_answer_is_unchanged(
    new_files, rows, id_, label, output_format
):
    data = await _search(_case(*new_files, rows=rows), id_, output_format)

    assert json.dumps(data) == _before(id_, label, output_format)


@FORMATS
async def test_a_reloaded_case_answers_as_before(output_format):
    data = await _search(_case(_file(NEW, NOW)), OLD_EV, output_format, reloaded=True)

    assert json.dumps(data) == _before(OLD_EV, "a.log", output_format)


@FORMATS
async def test_a_search_with_results_is_unchanged(output_format):
    with_upload = await _search(
        _case(_file(NEW, NOW)), OLD_EV, output_format, query="alpha"
    )
    without = await _search(_case(), OLD_EV, output_format, query="alpha")

    assert with_upload["results_count"] > 0
    assert json.dumps(with_upload) == json.dumps(without)
    assert NEW not in json.dumps(with_upload)
