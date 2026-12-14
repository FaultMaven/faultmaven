"""What the turn says about an upload whose type is put to the user (#3422).

An upload of 200 lines or more that the classifier cannot type is put to the
user as a choice of types, and the turn runs on a placeholder: the suggested
types and a preview of its first lines. Two statements in that turn were not
facts:

- the implicit query, written in the user's voice when they sent the data
  without a message, said "classified as <type>" with the classifier's guess;
- the preview gave three lines with nothing saying they were the first of
  many, so a paste holding a ``kubectl describe`` and then 144 log lines
  read as the ``describe`` alone.
"""

from __future__ import annotations

import pytest

from faultmaven.core.investigation.schemas import Attachment, TurnPayload
from faultmaven.core.investigation.turn_pipeline import generate_implicit_query
from faultmaven.modules.agent.domain.services.investigation_service import (
    attachments as mod,
)
from faultmaven.modules.agent.domain.services.query_classifier import (
    ProcessingMode,
    QueryClassification,
)
from faultmaven.modules.preprocessing.preprocessing_service import (
    MIN_EXTRACTION_LINES,
    PreprocessingService,
)
from tests.case_builders import investigating_case
from tests.unit.modules.preprocessing.extraction_stubs import CrimeScene
from tests.unit.modules.preprocessing.uncertain_classifier import uncertain_classifier
from tests.unit.test_synthetic_filename_leak import _pasted_file, _real_file

pytestmark = [pytest.mark.unit]


# --- the implicit query ------------------------------------------------------


@pytest.mark.parametrize("uf", [_pasted_file(), _real_file()], ids=["paste", "file"])
def test_an_upload_whose_type_is_asked_is_not_called_classified(uf):
    asked = generate_implicit_query([uf], type_asked=frozenset({uf.file_id}))
    told = generate_implicit_query([uf])

    assert "classified as" not in asked
    assert "classified as logs" in told  # positive control: the same row
    assert asked.endswith("Analyze this data and tell me what you find.")


def test_the_paste_sentence_stays_english_without_a_type():
    uf = _pasted_file()

    assert generate_implicit_query([uf], type_asked=frozenset({uf.file_id})) == (
        "I've pasted some text. Analyze this data and tell me what you find."
    )


async def test_the_turn_passes_the_uploads_whose_type_it_asks(monkeypatch):
    """The wiring: an attachment preprocessed as ``classification_failed``
    reaches ``generate_implicit_query`` as asked; a confident one does not."""
    uf = _pasted_file()

    async def preprocess(*_args, **_kwargs):
        return mod._PreprocessedAttachment(
            uploaded_file=uf, classification_failed=failed
        )

    monkeypatch.setattr(mod, "_preprocess_attachment", preprocess)
    payload = TurnPayload(
        attachments=[
            Attachment(content=b"x", filename=uf.filename, content_type="text/plain")
        ]
    )
    queries = []
    for failed in (True, False):
        _, _, query, _, _ = await mod._preprocess_turn_uploads(
            None,
            None,
            case=investigating_case(),
            case_id="case_x",
            classification=QueryClassification(mode=ProcessingMode.TRIAGE),
            next_turn=1,
            payload=payload,
            processing_mode=None,
            user_id="user_123",
        )
        queries.append(query)

    assert "classified as" not in queries[0]
    assert "classified as logs" in queries[1]


# --- the placeholder's preview -----------------------------------------------


async def test_the_preview_says_it_is_the_first_lines_of_the_upload():
    describe = "Name:         api-gateway-client\nNamespace:    production\n"
    content = describe + "".join(
        f"E1213 16:{i % 60:02d}:03.568834       1 controller.go:167] failed\n"
        for i in range(MIN_EXTRACTION_LINES)
    )
    svc = PreprocessingService(
        classifier=uncertain_classifier(), logs_extractor=CrimeScene()
    )

    result = await svc.classify_and_extract(
        content=content, filename="pasted-content-20261214T041202.txt", principal="u1"
    )

    assert result.extraction_method == "classification_failed"
    total = MIN_EXTRACTION_LINES + 2
    assert f"Preview: the first 3 of {total} lines\nName:" in result.structural_index
