"""``text_budget.fixed_text_like`` mints a closed set only (#1998 P2a, #2033 F1).

The tool loop cuts a result after redaction (minted case text), so the marker
it joins is minted beside it, as text with no case content. That claim is
checked, not trusted: any other text (a runbook title, a user's note) raises,
minted context or not, and needs a real mint at its own call site.
"""

from __future__ import annotations

import pytest

from faultmaven.core.investigation.milestone_engine.text_budget import (
    FIXED_TEXTS,
    TOOL_RESULT_TRUNCATED_MARKER,
    fixed_text_like,
)
from faultmaven.infrastructure.security.model_content import (
    SOURCE_NON_CASE,
    provenance,
)
from tests.model_content import vetted

pytestmark = [pytest.mark.unit, pytest.mark.security]

OUTSIDE = {
    "a user's words": "raw user alice@example.com",
    "a runbook title as a marker": "\n[truncated: Rotate the db-01 password]",
    "a marker with text after it": TOOL_RESULT_TRUNCATED_MARKER + " 10.0.0.1",
    "nothing": "",
}


def test_the_set_is_what_the_caller_passes():
    assert FIXED_TEXTS == {TOOL_RESULT_TRUNCATED_MARKER}


def test_the_marker_is_minted_beside_minted_text():
    minted = fixed_text_like(vetted("a tool result"), TOOL_RESULT_TRUNCATED_MARKER)
    assert minted == TOOL_RESULT_TRUNCATED_MARKER
    assert provenance(minted) == (SOURCE_NON_CASE, False)
    assert provenance(vetted("a tool result") + minted) is not None


def test_the_marker_stays_plain_beside_plain_text():
    out = fixed_text_like("a formatter's text", TOOL_RESULT_TRUNCATED_MARKER)
    assert out == TOOL_RESULT_TRUNCATED_MARKER and type(out) is str


@pytest.mark.parametrize("name", sorted(OUTSIDE))
@pytest.mark.parametrize("beside", ["minted", "plain"])
def test_any_other_text_raises(name, beside):
    text = vetted("a tool result") if beside == "minted" else "a formatter's text"
    with pytest.raises(ValueError, match="needs a real mint") as raised:
        fixed_text_like(text, OUTSIDE[name])
    # The refusal names the rule, never the text it refused.
    assert "alice" not in str(raised.value) and "10.0.0.1" not in str(raised.value)


def test_a_non_str_is_refused():
    with pytest.raises(ValueError):
        fixed_text_like(vetted("x"), None)
