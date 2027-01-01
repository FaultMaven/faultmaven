"""What the row of an archived case holds once the case is trimmed (#3576).

Nothing trims a case yet, so nothing calls this. The row gives
``GET /cases/{case_id}`` the answer it gave before, and holds no text of the
case but its title. ``docs/architecture/data-and-storage/case-archiving.md``,
*The trim*.
"""

import json
from collections.abc import Mapping
from typing import Any

from sqlalchemy import Text, cast, literal, null

from faultmaven.infrastructure.persistence.models import CaseModel
from faultmaven.modules.case.domain.models.case import ARCHIVED_DESCRIPTION
from faultmaven.modules.case.domain.models.metadata import turn_fields
from faultmaven.modules.case.domain.models.progress import InvestigationProgress
from faultmaven.modules.case.domain.models.turn import TurnProgress

#: What becomes of every column of ``cases``. A test fails for one not named.
CASE_ROW = {
    "kept": "case_id enterprise_id organization_id user_id driver_id title state "
    "source closure_reason turns_without_progress created_at updated_at "
    "last_activity_at resolved_at closed_at deleting_since archived_at "
    "archive_undone_at use_runbooks use_builtin_runbooks".split(),
    "null": "problem_verification working_conclusion root_cause_conclusion "
    "escalation_state disposition_eligibility investigation_strategy".split(),
    "{}": "inquiry documentation metadata".split(),
    "set": "description current_turn progress".split(),
    "the caller's": ["version"],
}

#: What stays of ``progress``: the outcome's record, and what the pending
#: milestones are read from. An identified cause does not load without its
#: likelihood and method.
PROGRESS_KEPT = {
    "outcome",
    "problem_status",
    "cause_state",
    "root_cause_likelihood",
    "root_cause_method",
    "solution_proposed",
}

#: The texts of the outcome's record, as Pydantic's ``exclude`` takes them. Each
#: is left out, and loads as its field's default. The record's other strings are
#: ids and codes; a test fails for a string field that is neither here nor there.
OUTCOME_TEXTS: dict[str, Any] = {
    "problem": {"statement"},
    "attempts": {"__all__": {"window": {"read_under"}}},
    "resolution": {"missing", "statement"},
    "bindable": {"why"},
    "closure": {"statement"},
}

#: SQL on ``cases c``: the case's content is gone. The row is what ``emptied_case_row``
#: left, both of them written in one statement, and a save never stores such metadata.
#: Or an older row was put back: a turn is saved with its message, and none is left.
IS_EMPTIED = (
    f"c.description = '{ARCHIVED_DESCRIPTION}' AND CAST(c.metadata AS TEXT) = '{{}}' "
    "OR c.current_turn > 0 AND NOT EXISTS "
    "(SELECT 1 FROM case_messages m WHERE m.case_id = c.case_id)"
)


def emptied_case_row(stored: Mapping[str, Any]) -> dict[str, Any]:
    """The values that empty the case's row, for ``update()`` of its table.

    ``stored`` is the row's ``current_turn``, ``metadata`` and ``progress`` as
    either database gives them, JSON parsed or as text. Values that do not load
    as a case raise. The caller sets ``version``.
    """
    columns = CaseModel.__table__.c

    def as_json(value: dict[str, Any]) -> Any:
        # Through text: PostgreSQL's type would store a string as a JSON string.
        return cast(literal(json.dumps(value), Text), columns.progress.type)

    progress = InvestigationProgress(**_parsed(stored["progress"]))
    history = _parsed(stored["metadata"]).get("turn_history") or []
    turns = [TurnProgress(**turn) for turn in history]
    _, investigation_turn = turn_fields(
        [turn.turn_number for turn in turns],
        [turn.is_out_of_band for turn in turns],
        stored["current_turn"],
    )
    return {
        # SQL NULL: None would be stored as a JSON null, which does not load.
        **{name: null() for name in CASE_ROW["null"]},
        **{name: as_json({}) for name in CASE_ROW["{}"]},
        "description": ARCHIVED_DESCRIPTION,
        "current_turn": investigation_turn,
        "progress": as_json(
            progress.model_dump(
                mode="json", include=PROGRESS_KEPT, exclude={"outcome": OUTCOME_TEXTS}
            )
        ),
        # Itself: an UPDATE that does not name it sets it to now.
        "updated_at": columns.updated_at,
    }


def _parsed(value: Any) -> dict[str, Any]:
    return json.loads(value) if isinstance(value, str) else value
