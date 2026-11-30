"""Pin 6's user half for ``ResolutionReason`` (#3140 S4c-3, ruling Q4): every
member has a ``readiness_message`` rendering. ``CONFIRMED`` renders ``""``, its
one exemption (a confirmed resolution asks for nothing); every other member
renders text. A member added with no branch raises, so it cannot ship with no
user text. The model half is S4c-4's.
"""

from __future__ import annotations

from enum import StrEnum

import pytest

from faultmaven.core.investigation.narration.offers import readiness_message
from faultmaven.modules.case.contracts import ResolutionReason

#: The params a member's text names (``_required``), the rest none.
_PARAMS = {
    ResolutionReason.PENDING_CHECK: {"request_text": "the latest error rate"},
    ResolutionReason.FIX_OFF_CAUSE: {"off_cause_turn": 3},
    ResolutionReason.DOCUMENTATION_GAPS: {"missing": ["solution"]},
}


@pytest.mark.parametrize("reason", list(ResolutionReason))
def test_every_resolution_reason_has_its_user_text(reason):
    text = readiness_message(reason, **_PARAMS.get(reason, {}))

    if reason == ResolutionReason.CONFIRMED:
        assert text == ""
    else:
        assert text.strip(), reason


def test_an_unrendered_member_raises():
    """A positive control: a member the renderer has no branch for."""

    class _Added(StrEnum):
        NEW = "a_new_reason"

    with pytest.raises(ValueError, match="no readiness message"):
        readiness_message(_Added.NEW)
