"""A runbook that reads a credential through references is not refused (#3015).

Invariant: a keyed credential value (``password = "…"`` and its kin) is cleared
only when it holds nothing but references in the strict spelling, separators
and one leading ``Bearer``/``Basic``, with no command substitution that is
arithmetic or can print a literal (``echo``, ``printf``, ``<<``) and no braced
default holding a literal. A braced default holding a literal is refused by
the shape check too. Every other braced form is judged as before.

The inner-quote form (``jsonpath='{…}'``) stays refused: the keyed pattern's
capture stops at the inner quote (the ruling's stated limitation).

Mutation: revert ``_value_is_placeholder`` to the anchored match alone and the
CLEARED cases fail; drop ``_braced_default_holds_literal`` and the braced
defaults are cleared again.
"""

from __future__ import annotations

import pytest

from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)
from tests.wallclock import assert_linear_growth

pytestmark = [pytest.mark.unit, pytest.mark.knowledge_base, pytest.mark.security]


def _refused(value: str) -> bool:
    errors, _ = find_security_hazards(f'password = "{value}"')
    return bool(errors)


#: Refused on ``main``, cleared now: each reads the secret, none holds it.
CLEARED = [
    "$(cat /run/secrets/db)",
    "$(kubectl create token sa)",
    "Bearer $TOKEN",
    "Bearer ${TOKEN}",
    "Bearer {{ token }}",
    "Bearer <token>",
    "$USER:$PASS",
    "${A}${B}",
    "$(cat $(dirname $0)/pw)",
    "$(vault kv get -field=pw secret/db)",
    "${{ secrets.DB_PASSWORD }}",  # a GitHub Actions read
]
#: Cleared on ``main`` and still: whole-value placeholders and braced reads.
UNCHANGED_CLEARED = [
    "$DB_PASSWORD",
    "$dbPassword",
    "<pw>",
    "{{ pw }}",
    "your-key",
    "changeme",
    "${DB_PASS:-$FALLBACK}",
    "${DB_PASS:?unset}",
    "${X:-}",
    "${X:-$(cat f)}",
    "${var.db_password}",
    "${env:DB_PASSWORD}",
    "${ssm:/prod/db/password}",
    "${1}",
    "${!X}",
    "${ARR[0]}",
    "${PW%%suffix}",
    "${PW:0:8}",
]
#: Refused, literals first. The ``echo``/``printf`` rows are the ruled
#: heuristic's costs as much as its catches.
REFUSED = [
    "hunter2-prod",
    "abc123$X",
    "$X-abc123",
    "s3cret$(cat f)",
    "$(cat f)s3cret",
    "Bearer abc123",
    "Bearer abc123$X",
    "Bearer $TOKEN extra1",
    "Bearer $dbToken",
    "$USER:hunter2",
    "$tr0ng$ecret",
    "$uper$ecret",
    "$PASS$WORD",
    "$X!@#%^&*-+=",
    "Bea$(x)rer $T",
    "Basic ${X}abc",
    "$(s3cretpw",
    "$(echo hunter2)",
    "$( echo hunter2)",
    "$(/bin/echo hunter2)",
    "$(true; echo hunter2)",
    "$(cat $(echo hunter2))",
    "$(printf hunter2)",
    "$(echo $ENCODED | base64 -d)",
    "$(printf %s $PW)",
    "$(base64 -d <<< aGk=)",
    "$(cat <<EOF\nhunter2\nEOF\n)",
    "$((0x68756e74657232))",
    "${X:-hunter2}",
    "${X:+hunter2}",
    "${X=hunter2}",
    "${X:-${Y:-hunter2}}",
]


@pytest.mark.parametrize("value", CLEARED + UNCHANGED_CLEARED)
def test_a_value_built_of_references_is_cleared(value):
    errors, warnings = find_security_hazards(f'password = "{value}"')

    assert errors == []
    assert warnings == [
        "Security: Potential hardcoded password (placeholder — not blocking)"
    ]


@pytest.mark.parametrize("value", REFUSED)
def test_a_value_holding_or_printing_a_literal_is_refused(value):
    assert _refused(value)


def test_the_issues_rows_are_cleared_under_their_own_keys():
    for line in ['token = "$(kubectl create token sa)"', 'token = "Bearer $TOKEN"']:
        assert find_security_hazards(line)[0] == [], line


def test_the_inner_quote_form_stays_refused():
    """The ruled limitation: the capture stops at ``'``, leaving ``$(kubectl
    … jsonpath=``, an unclosed substitution, which is refused."""
    line = (
        "password = \"$(kubectl get secret db -o jsonpath='{.data.pw}' " '| base64 -d)"'
    )

    assert find_security_hazards(line)[0] != []


@pytest.mark.parametrize(
    "secret, refused",
    [
        ("${X:-hunter2}", True),
        ("${X:+hunter2}", True),
        ("${X}", False),
        ("${var.db_password}", False),
        ("${DB_PASS:?unset}", False),
        ("${1}", False),
        ("${PW%%x}", False),
    ],
)
def test_the_shape_check_refuses_a_braced_default_holding_a_literal(secret, refused):
    errors, _ = find_security_hazards(f"psql postgres://user:{secret}@db:5432/x")

    assert bool(errors) is refused, errors


#: Each arm's opener, and runs that enter the arm and stop inside it. The
#: test passes on ``main`` too: it guards the new patterns, not a fix.
_GROWTH_UNITS = [
    "${",
    "$((",
    "{{",
    "<",
    "$(",
    "${A:?",
    "${A:-",
    "$(a ",
    "$(a(",
    "{{a",
    "<a",
    "$A",
    "Bearer ",
]
#: The gate's input bound, in characters (``runbook_gate``).
_INPUT_BOUND = 100_000


@pytest.mark.parametrize("unit", _GROWTH_UNITS)
def test_judging_a_keyed_value_grows_linearly(unit):
    top = _INPUT_BOUND // len(unit)
    assert_linear_growth(
        find_security_hazards,
        lambda count: f'password = "{unit * count}"',
        small=top // 64,
        max_escalations=0,
        undecided_repeats=2,
        label=f"find_security_hazards over a keyed run of {unit!r}",
    )
