"""Pins for ``_schema_rules`` and ``_schema_text``: see their docstrings for the
rationale. The gate keys on the schema's shape (``evidence_trail``
present), so these tests drive the helper with the REAL model schemas.

Run:
    pytest tests/unit/core/investigation/test_schema_prompt_instruction.py -v
"""

from __future__ import annotations

import json

import pytest

from faultmaven.core.investigation.milestone_engine.affordances import (
    _schema_rules,
    _schema_text,
)
from faultmaven.core.investigation.prompts.templates.investigation import (
    SCHEMA_INSTRUCTIONS,
)
from faultmaven.core.investigation.schemas import (
    InquiryResponse,
    InvestigationResponse_Diagnosis,
    TerminalResponse,
)


def _instruction(schema: dict) -> str:
    """The end of the prompt of a receiver that needs the schema as text."""
    return _schema_rules(schema) + _schema_text(schema)


@pytest.mark.unit
class TestSchemaPromptInstruction:
    def test_investigation_schema_gets_field_documentation(self):
        schema = InvestigationResponse_Diagnosis.model_json_schema()
        text = _instruction(schema)
        assert SCHEMA_INSTRUCTIONS in text
        assert "You MUST respond with valid JSON" in text
        assert json.dumps(schema, indent=2) in text

    def test_inquiry_schema_omits_field_documentation(self):
        """InquiryResponse has no evidence_trail / milestones / outcome —
        "outcome: …" against that schema is a contradiction."""
        text = _instruction(InquiryResponse.model_json_schema())
        assert SCHEMA_INSTRUCTIONS not in text
        assert "You MUST respond with valid JSON" in text

    def test_terminal_schema_omits_field_documentation(self):
        text = _instruction(TerminalResponse.model_json_schema())
        assert SCHEMA_INSTRUCTIONS not in text
        assert "You MUST respond with valid JSON" in text

    def test_terminal_schema_carries_no_follow_up_quota(self):
        """The inherited field description used to say "2-4 contextual
        follow-up actions" — reaching terminal prompts through the dumped
        schema JSON even with SCHEMA_INSTRUCTIONS gated off."""
        description = TerminalResponse.model_json_schema()["properties"][
            "suggested_follow_ups"
        ]["description"]
        assert "2-4" not in description
        assert "Leave empty" in description
