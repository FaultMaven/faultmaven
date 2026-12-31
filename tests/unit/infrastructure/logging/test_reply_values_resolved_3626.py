"""What the reply sweeps (``test_reply_sweep_turn_3626.py`` and
``test_reply_sweep_conversion_3626.py``) do not show: two lines about a model's
reply that they do not run, and what a line still shows of a value our code
resolved (#3626, principles section 7 "Who decides")."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.core.investigation.causal_graph import clusters, ingestion
from faultmaven.core.investigation.milestone_engine.stage_gates import _refuse_fix_ref
from faultmaven.core.investigation.milestone_engine.structured_output import (
    _log_dropped_fields,
)
from faultmaven.core.investigation.schemas import TerminalResponse
from faultmaven.modules.knowledge.domain.services.conversion_service import draft_slots
from tests import log_guard
from tests.unit.core.investigation import test_cause_conjuncts as conjuncts

pytestmark = [pytest.mark.unit, pytest.mark.security]

GROUP = "grumbelow-and-gatekeeper"
RUNBOOK_ID = "redis-grumbelow-kills"


@pytest.fixture
def logged(caplog):
    caplog.set_level(logging.DEBUG)
    return lambda event: next(
        vars(record) | {"line": record.getMessage()}
        for record in caplog.records
        if event in (record.getMessage(), getattr(record, "event", ""))
    )


def test_a_group_joining_validated_causes_is_named_by_length(logged):
    case, d = conjuncts._conjunction_case(and_group=None)
    conjuncts._hypothesis_for(
        case, d, conjuncts._B, conjuncts._LIMIT, "hyp_0000000000bb"
    )
    conjuncts._recompute_cause_state_from_chain(case)
    log_guard.note(GROUP)
    ingestion.ingest_emitted_chain(
        case,
        nodes_to_add=[],
        edges_to_add=[
            conjuncts._EmittedEdge(cause, conjuncts._M, GROUP)
            for cause in (conjuncts._A, conjuncts._B)
        ],
        node_evidence=[],
        current_turn=6,
    )

    fields = logged("causal_and_set_late_grouping")
    assert fields["and_group_len"] == len(GROUP)
    assert fields["effect_node_id"] == conjuncts._M
    assert clusters._normalize_and_group(GROUP) == GROUP  # stored as it was


async def test_a_case_drafts_own_id_is_named_by_its_case(logged, monkeypatch):
    """The id is made from the title the model wrote."""
    held = AsyncMock(side_effect=[(RUNBOOK_ID, "draft_0a1b2c3d4e5f"), None])
    monkeypatch.setattr(draft_slots, "_find_live_draft_owning", held)
    log_guard.note(RUNBOOK_ID)
    claimed = await draft_slots.claim_case_draft_slot(
        MagicMock(), "5d3c1a52-07a4-4f0b-8a5f-6a1f0c2b9e11", RUNBOOK_ID, "case_aabb1122"
    )

    assert claimed.startswith(RUNBOOK_ID)
    assert logged("case_draft_id_disambiguated")["case_id"] == "case_aabb1122"


def test_a_ref_shows_an_id_of_ours_and_the_model_reads_its_own_words(logged, caplog):
    for ref, shown in (
        ("act_0a1b2c3d4e5f", "act_0a1b2c3d4e5f"),
        ("the restart", "<unrecognized id, 11 characters>"),
    ):
        caplog.clear()
        metadata = {}
        log_guard.note(ref)
        case = SimpleNamespace(case_id="case_0a1b2c3d4e5f")
        _refuse_fix_ref(case, metadata, ref, "no action on this case")
        assert f"accepted_action_ref {shown} names" in caplog.text
        assert f"accepted_action_ref {ref} names" in str(metadata)


def test_a_dropped_field_keeps_its_name_where_the_schema_has_it(logged, caplog):
    """A field emitted a level too high or too low, beside one nobody declared."""
    raw = {"final_summary_update": "x", "grumbelow": 1, "state_updates": {}}
    raw["state_updates"]["agent_response"] = "x"
    _log_dropped_fields(raw, None, TerminalResponse)

    assert [(record.level, record.field) for record in caplog.records] == [
        ("top", "final_summary_update"),
        ("top", "<unrecognized value, 9 characters>"),
        ("state_updates", "agent_response"),
    ]
