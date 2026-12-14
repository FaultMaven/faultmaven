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
  progress monitor's false-verdict line) and D (the held-open withdrawal)
  each name clause (b) and give both meanings; A, B and D ask for the datum
  (INV-48: a record of how the state was issued or set, by what act or
  change), and none asks whether a corrected state returns.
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
from faultmaven.core.investigation.narration.notices import render_notice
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

#: Wording that reads an open why as a state that comes back.
RECURRENCE = re.compile(
    r"recur|return|persist|comes back|re-?creat|reappear|intercept", re.IGNORECASE
)
#: The two meanings of an open why, as A and D state them.
NO_ROW_YET = "no row yet shows how the state came to be"
MECHANISM = "a row shows a mechanism producing it again"
#: The datum A, B and D ask for (INV-48), never a recurrence.
ASK = "Ask once for a record of how it was issued or set, by what act or change"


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
    """The annotation alone, on a validated root whose hypothesis marked it
    false on the turn it was posited (``case_4250ec340c1a`` turn 3)."""
    case, root, _hyp = _open_chain_case()
    root.metadata["root_terminal"] = False
    _recompute_cause_state_from_chain(case)
    assert case.progress.cause_identification_held_open, "premise"
    line = next(
        line
        for line in _build_causal_graph_block(case).splitlines()
        if root.node_id in line and "its WHY is open" in line
    )
    cue = _flat(line[line.index(" — its WHY is open") :])

    assert cue.startswith("— its WHY is open (ROOT-CAUSE TEST, clause b)")
    assert NO_ROW_YET in cue and MECHANISM in cue
    assert ASK in cue
    # The re-send, citing the row recorded since the root, or a root it deepens, was posited (INV-48).
    assert (
        "causal_evidence row recorded since this root, or a root it deepens, was posited"
        in cue
    )
    assert "root_is_terminal true, citing that row in terminal_basis_evidence_ids" in (
        cue
    )
    assert "re-root this hypothesis onto the mechanism a row shows" in cue
    assert not RECURRENCE.search(cue), cue


def test_b_the_downgrade_reason_states_clause_b_on_the_record():
    reason = WHY_OPEN_DOWNGRADE_REASON
    assert len(reason) <= 500  # ProposedAction.downgrade_reason
    assert "ROOT-CAUSE TEST, clause b" in reason
    assert "no row yet showed how the state came to be" in reason
    assert ASK in reason
    assert "intercepts a recurring" not in reason
    assert not RECURRENCE.search(reason), reason
    assert "a WORKAROUND proposal restores service" in reason
    assert reason.endswith("if they have, report it as IF_CARRIED_OUT says.")


def test_c_a_false_verdict_is_offered_both_routes():
    case = _stalled_case(held_open=True, root=NodeState.VALIDATED, verdict=False)
    text = _flat(_injection(case))

    assert "why-stopping verdict is false (ROOT-CAUSE TEST, clause b)" in text
    assert "re-root the hypothesis onto a mechanism a row shows" in text
    assert "re-send root_is_terminal true citing the causal_evidence row" in text
    assert "which says a mechanism produces" not in text
    assert not RECURRENCE.search(text), text


def test_d_the_held_open_withdrawal_states_clause_b_on_the_record():
    (notice,) = render_notice(
        NoticeCode.SOLUTION_OFFER_WITHDRAWN, {"held_open": True}, None, []
    )

    assert "its why is open (ROOT-CAUSE TEST, clause b)" in notice
    assert NO_ROW_YET in notice and MECHANISM in notice
    assert ASK in notice
    assert "recorded since the root, or a root it deepens, was posited" in notice
    assert "root_is_terminal true, citing in terminal_basis_evidence_ids" in notice
    assert "re-root onto the mechanism a row shows" in notice
    assert not RECURRENCE.search(notice), notice
    # Its WORKAROUND route is B's, which #3063 set.
    assert _workaround_sentence(notice) == _workaround_sentence(
        WHY_OPEN_DOWNGRADE_REASON
    )
