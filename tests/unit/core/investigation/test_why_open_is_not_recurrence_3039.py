"""An open why is not a recurring state (#3039).

The design decides clause (b) of the ROOT-CAUSE TEST on the rows on record: a
causal_evidence row shows how the state came to be, and no row shows a
mechanism that produces it again (two-dimensional-hypothesis-methodology.md
§2 "Root cause", M1). A ``false`` or missing verdict therefore has two
meanings: a row shows a mechanism, or no row yet shows how the state came to
be.

``case_4250ec340c1a``: the model set ``root_is_terminal: false`` on the turn
it posited the root (turn 3), driven by the ROOT-CAUSE TEST's "whether it will
recur … reconciles it", which had no rule for when the user cannot obtain that
evidence. Four engine texts then read every open why as the first meaning, and
after the fix asked, for fifteen replies, whether configuration management
would rewrite the corrected unit, which the user had said no history shows.

- The ROOT-CAUSE TEST asks once for how the state was issued or set, and
  carries the stop rule: when the user cannot obtain it, nothing more is
  asked, and (b) is decided on the rows on record as always.
- A (the why-open graph cue), B (M5's why-open downgrade reason), C (the
  progress monitor's held line) and D (the held-open withdrawal) each name
  clause (b), and none asks whether a corrected state returns.

#3382 removed the two meanings at their root: a validated root is held only
while a cited row shows a mechanism that produces its state again (an
uncited ``false`` is refused, and no verdict holds nothing), so A to D state
that one meaning, route to re-rooting onto the mechanism, and A and C
carry the ask-once exit (``HOLD_ASK_ONCE_EXIT``). That a fix of the held
root intercepts the state is now what a cited row shows, not a reading of an
open why.
"""

from __future__ import annotations

import re

import pytest

from faultmaven.core.investigation.milestone_engine.cause_state import (
    _recompute_cause_state_from_chain,
)
from faultmaven.core.investigation.milestone_engine.response_application import (
    WHY_OPEN_DOWNGRADE_REASON,
)
from faultmaven.core.investigation.narration.codes import NoticeCode
from faultmaven.core.investigation.narration.notices import (
    HOLD_ASK_ONCE_EXIT,
    render_notice,
)
from faultmaven.core.investigation.prompts.context_builder.causal_graph_block import (
    _build_causal_graph_block,
)
from faultmaven.core.investigation.prompts.templates.blocks import (
    _ROOT_CAUSE_TEST_BLOCK,
)
from faultmaven.core.investigation.prompts.templates.investigation import (
    INVESTIGATION_BASE,
)
from faultmaven.modules.case.contracts import NodeState
from tests.unit.core.investigation.test_terminal_root_identification_2036 import (
    _open_chain_case,
)
from tests.unit.core.investigation.test_why_bar_and_hypothesis_cue_3048 import (
    _injection,
    _stalled_case,
)

pytestmark = pytest.mark.unit

#: Wording that asks whether a corrected state comes back.
RECURRENCE = re.compile(
    r"whether[^.]*(recur|return|persist|comes? back|reappear|holds)", re.IGNORECASE
)


def _flat(text: str) -> str:
    return " ".join(text.split())


def _workaround_sentence(text: str) -> str:
    return text[text.index("If the user has not run it") :]


def test_the_root_cause_test_carries_the_stop_rule():
    for text in (_flat(_ROOT_CAUSE_TEST_BLOCK), _flat(INVESTIGATION_BASE)):
        assert (
            "ask once how it was issued or set, its lifetime or limit, and what "
            "renews, rotates, bounds or reconciles it. When the user cannot "
            "obtain that, nothing more is asked; (b) is decided, as always, on "
            "the rows on record." in text
        )
        assert "Whether a corrected state holds over time is not asked." in text
        # RE-ROOT follows a row showing a mechanism, the one (b) names.
        assert "When a row shows such a mechanism, RE-ROOT the hypothesis" in text
        assert "The record decides (b)" in text
        assert not re.search(r"whether it will recur|recurs?\b", text), text


def test_a_the_why_open_cue_states_clause_b_on_the_record():
    """The annotation alone, on a validated root a cited row shows re-produced
    by a mechanism."""
    case, root, _hyp = _open_chain_case()
    _recompute_cause_state_from_chain(case)
    assert case.progress.cause_identification_held_open, "premise"
    line = next(
        line
        for line in _build_causal_graph_block(case).splitlines()
        if root.node_id in line and "its WHY is open" in line
    )
    cue = _flat(line[line.index(" — its WHY is open") :])

    assert cue.startswith("— its WHY is open (ROOT-CAUSE TEST, clause b)")
    assert "a cited row shows a mechanism that produces its state again" in cue
    assert "RE-ROOT this hypothesis onto that mechanism" in cue
    assert "re-send root_is_terminal true citing it" in cue
    assert HOLD_ASK_ONCE_EXIT in cue
    assert not RECURRENCE.search(cue), cue


def test_b_the_downgrade_reason_states_clause_b_on_the_record():
    reason = WHY_OPEN_DOWNGRADE_REASON
    assert len(reason) <= 500  # ProposedAction.downgrade_reason
    assert "ROOT-CAUSE TEST, clause b" in reason
    assert "a cited row showed a mechanism producing its state again" in reason
    assert "Re-root onto that mechanism" in reason
    assert not RECURRENCE.search(reason), reason
    assert "a WORKAROUND proposal restores service" in reason
    assert reason.endswith("if they have, report it as IF_CARRIED_OUT says.")


def test_c_a_held_root_is_offered_its_routes():
    case = _stalled_case(held_open=True, root=NodeState.VALIDATED, verdict=False)
    text = _flat(_injection(case))

    assert "ROOT-CAUSE TEST, clause b" in text
    assert "re-root the hypothesis onto that mechanism" in text
    assert "re-send root_is_terminal true citing it" in text
    assert HOLD_ASK_ONCE_EXIT in text
    assert not RECURRENCE.search(text), text


def test_d_the_held_open_withdrawal_states_clause_b_on_the_record():
    (notice,) = render_notice(
        NoticeCode.SOLUTION_OFFER_WITHDRAWN, {"held_open": True}, None, []
    )

    assert "ROOT-CAUSE TEST, clause b" in notice
    assert "a cited row shows a mechanism that produces its state again" in notice
    assert "Re-root onto that mechanism" in notice
    assert not RECURRENCE.search(notice), notice
    # Its WORKAROUND route is B's, which #3063 set.
    assert _workaround_sentence(notice) == _workaround_sentence(
        WHY_OPEN_DOWNGRADE_REASON
    )
