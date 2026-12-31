"""Every column of ``cases``, and every string field of the outcome's record, is
classed: what the emptied row of a trimmed case does with it (#3576). The row in
a database: ``tests/integration/test_emptied_case_row_3576.py``.

A failure here asks one question of what was added: can it hold words about the
case? Then it does not stay. Answer it in ``emptied_row.py``, or in ``CODES``.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from types import NoneType
from typing import Literal, get_args, get_origin

import pytest
from pydantic import BaseModel

from faultmaven.infrastructure.persistence.models import CaseModel
from faultmaven.modules.case.domain.models.progress import InvestigationProgress
from faultmaven.modules.case.infrastructure.archiving.emptied_row import (
    CASE_ROW,
    OUTCOME_TEXTS,
    PROGRESS_KEPT,
    emptied_case_row,
)

pytestmark = pytest.mark.unit

#: The strings that stay: ids of rows, and words of a fixed vocabulary.
CODES = set("""
    root_cause_method
    outcome.problem.verifying_row_ids
    outcome.problem.last_observed_gone_row_id
    outcome.problem.last_observed_present_row_id
    outcome.cause.identified_root_ids
    outcome.cause.held_root_ids
    outcome.cause.fallen_root_ids
    outcome.cause.held_open_root_ids
    outcome.cause.contested_root_ids
    outcome.cause.confirmation_root_ids
    outcome.cause.cited_basis
    outcome.cause.recheck
    outcome.cause.uncited.cited_row_ids
    outcome.cause.uncited.state_row_ids
    outcome.attempts.action_id
    outcome.attempts.target_ids
    outcome.attempts.window.cause_row_ids
    outcome.attempts.window.confirmed_cause_row_ids
    outcome.attempts.window.problem_row_ids
    outcome.attempts.window.cited_basis
    outcome.attempts.window.disconfirmation.cause_row_id
    outcome.attempts.window.disconfirmation.problem_row_id
    outcome.demotions.hypothesis_id
    outcome.demotions.action_id
    outcome.demotions.root_id
    outcome.demotions.cause_row_id
    outcome.demotions.problem_row_id
    outcome.resolution.cause_row_ids
    outcome.resolution.problem_row_ids
    outcome.resolution.pending_check_need_id
    outcome.resolution.unrechecked_row_ids
    outcome.resolution.confirmed_row_ids
    outcome.unbound_rechecks.evidence_id
    outcome.bindable.problem_row_ids
    outcome.bindable.cause_row_ids
    outcome.bindable.state_row_ids
    outcome.mitigation.relief_row_id
    outcome.mitigation.disposition
    outcome.accepted_mitigation_ids
    outcome.milestones_shown
    outcome.disagreements
    """.split())


def string_fields(annotation, path: str) -> set[str]:
    """The paths under ``annotation`` that can hold any string, keys of a
    dictionary too. A type this does not know fails."""
    if annotation is str:
        return {path}
    if get_origin(annotation) is Literal:
        return set()
    if args := get_args(annotation):
        return set().union(*(string_fields(a, path) for a in args))
    if issubclass(annotation, BaseModel):
        return set().union(
            *(
                string_fields(field.annotation, f"{path}.{name}")
                for name, field in annotation.model_fields.items()
            )
        )
    known = (Enum, int, float, datetime, NoneType)
    assert issubclass(annotation, known), f"{path}: can {annotation} hold a string?"
    return set()


def text_fields(excluded=OUTCOME_TEXTS, path="outcome") -> set[str]:
    """The paths of ``OUTCOME_TEXTS``."""
    if isinstance(excluded, set):
        return {f"{path}.{name}" for name in excluded}
    return set().union(
        *(
            text_fields(inner, path if name == "__all__" else f"{path}.{name}")
            for name, inner in excluded.items()
        )
    )


def test_every_string_that_stays_in_the_progress_is_classed_once():
    fields = InvestigationProgress.model_fields
    found = set().union(
        *(string_fields(fields[name].annotation, name) for name in PROGRESS_KEPT)
    )
    assert found == CODES | text_fields()
    assert not CODES & text_fields()


def test_every_column_of_the_row_is_classed_once_and_the_function_sets_the_others():
    named = [column for columns in CASE_ROW.values() for column in columns]
    assert sorted(named) == sorted(CaseModel.__table__.columns.keys())

    values = emptied_case_row({"current_turn": 0, "metadata": "{}", "progress": "{}"})
    assert values.keys() == {*CASE_ROW["null"], *CASE_ROW["{}"], *CASE_ROW["set"]} | {
        "updated_at"  # as itself
    }
    assert values["updated_at"] is CaseModel.__table__.c.updated_at
