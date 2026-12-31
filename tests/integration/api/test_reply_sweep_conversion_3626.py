"""The reply sweep of a document's conversion (``test_reply_sweep_turn_3626.py``
sweeps a turn): the marker is in one place at a time of what the model answers
to the conversion's triage and analysis (#3626)."""

import json

import pytest
from sqlalchemy import update

from faultmaven.infrastructure.llm.providers.base import LLMResponse, StopReason
from faultmaven.infrastructure.llm.router import LLMRouter
from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.infrastructure.persistence.models import ConversionDraftModel
from faultmaven.modules.knowledge.domain.models.conversion import (
    AnalysisResult,
    FailureModeAnalysis,
    TriageResult,
    generate_runbook_id,
)
from tests.integration.api.request_sweep import (
    KNOWLEDGE,
    MARKER,
    REPLY,
    RUNBOOK,
    SCHEMAS,
    SIGNED,
    SOURCE,
    UNIT,
    _places,
    _value,
    booted,  # noqa: F401 - the fixture `send` asks for
    send,  # noqa: F401 - a fixture
)

pytestmark = [pytest.mark.integration, pytest.mark.security]

UPLOAD = {
    "method": "POST",
    "url": f"{KNOWLEDGE}/convert",
    "headers": SIGNED,
    "data": {"scope": "personal"},
    "files": [("file", ("source.md", SOURCE.encode()))],
}
#: The runbook the model writes, with the marker in its title.
WRITTEN = RUNBOOK.replace("Redis Out of Memory", MARKER)
#: How the runbook's own model call ends, each with lines of its own: a draft is
#: made; the id was taken before the call, or while it ran; the reply is cut at
#: the output limit; the call fails.
ENDS = ["drafted", "taken before", "taken during", "cut", "failed"]


async def _take(reply):
    """Another draft, the seeded one, now holds the id this reply mints."""
    held = generate_runbook_id(FailureModeAnalysis(**reply["failure_modes"][0]))
    async with get_db_session() as session:
        await session.execute(update(ConversionDraftModel).values(runbook_id=held))
        await session.commit()


@pytest.mark.parametrize("end", ENDS)
def test_no_line_holds_a_field_of_a_reply(send, monkeypatch, end):  # noqa: F811
    reached = []

    async def route(_router, *_args, response_format=None, **_kwargs):
        if end == ("taken before" if response_format else "taken during"):
            await _take(reply)
        if not response_format:
            reached.append(end)
            if end == "failed":
                raise RuntimeError("the provider refused")
        cut = end == "cut" and not response_format
        return LLMResponse(
            content=json.dumps(reply) if response_format else WRITTEN,
            stop_reason=StopReason.MAX_TOKENS if cut else StopReason.STOP,
            **{"confidence": 1.0, "provider": "local", "model": "none"},
            **{"tokens_used": 2, "response_time_ms": 1},
        )

    monkeypatch.setattr(LLMRouter, "route", route)
    held = set()
    for model in (TriageResult, AnalysisResult):
        schema = model.model_json_schema()
        SCHEMAS.update(schema.get("$defs", {}))
        for at in (None, *_places("", schema)):
            send.fresh(UPLOAD["url"])
            reply = REPLY | _value("", schema, at, MARKER) | {"is_actionable": True}
            answer, lines = send(UPLOAD)
            assert answer.status_code < 500, answer.text
            held |= {(logged, at) for logged, line in lines if UNIT in line.lower()}
    # Not vacuous: only a taken id is refused before the runbook is asked for.
    assert bool(reached) is (end != "taken before")
    assert held == set()
