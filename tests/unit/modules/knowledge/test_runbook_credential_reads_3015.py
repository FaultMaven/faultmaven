"""A runbook that reads a credential through references is not refused (#3015).

Invariant: a keyed credential value (``password = "…"`` and its kin) is cleared
only when it holds nothing but references in the strict spelling, separators
and one leading ``Bearer``/``Basic``, with no command substitution that can
print a literal and no braced default holding a literal.

The ruled rule: a closed ``$(…)`` can print a literal when, after the pairwise
unescape and the joining of backslash-newlines, it holds ``echo`` or ``printf``
as a whole word, ``<<`` or ``$((``. A heuristic for the accidental leak, not a
boundary: other printing commands (``print``, ``yes``, ``expr``) are out of
scope. A braced default holds a literal when its operand is not a whole-value
placeholder and holds a word character outside a reference (a ``$…`` read
never after ``$`` or a backslash), a bare read touches the next, or a
reference prints one; the shape check refuses it too. Every other braced form
is judged as before.

The inner-quote form (``jsonpath='{…}'``) stays refused: the keyed pattern's
capture stops at the inner quote (the ruling's stated limitation). Any closed
``$(…)`` is a reference, so ``$(hunter2)`` is cleared, and a file named
``echo`` refuses (``$(cat /run/echo)``): stated costs.

Mutation: revert ``_value_is_placeholder`` to the anchored match alone and the
CLEARED cases fail; drop ``_braced_default_holds_literal`` and the braced
defaults are cleared again.
"""

from __future__ import annotations

import random
import re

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
    "$(hunter2)",  # the ruled grammar's cost: any closed $(…) is a reference
    "$(kubectl get secret echo-server -o name)",  # not echo as a whole word
    "$(my-echo)",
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
    # A default whose operand is a variable read or a placeholder word.
    "${X:-$1}",
    "${X:-$dbPassword}",
    "${X:-$Fallback}",
    "${X:-$1:$dbPassword}",  # not whole-value placeholders: the operand regex
    "${X:-$Fallback/$2}",
    "${PW:-changeme}",
    "${PW:-your-password}",
    "${PW:-example}",
    "${PW:-xxx}",
    "${PW:-REDACTED}",
    "${PW:-TODO}",
    "${PW:-placeholder}",
    # A brace inside the braces.
    "${X/a/{}",
    "${X:-{a}",
    "${a{b}",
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
    # The stated cost: echo or printf as a whole word anywhere, a file name too.
    "$(cat /run/echo)",
    "$(grep echo f)",
    "$(cat echo.txt)",
    # Every bypass the review and its deltas found: echo/printf as a whole word
    # behind any command start, assignment, prefix word, option, path or escape.
    "$(true\necho hunter2)",
    "$(`echo hunter2`)",
    "$({ echo hunter2; })",
    "$(if true; then echo hunter2; fi)",
    "$(for i in 1; do echo hunter2; done)",
    "$(if false; then :; else echo hunter2; fi)",
    "$(! echo hunter2)",
    "$(time echo hunter2)",
    "$(exec echo hunter2)",
    "$(command echo hunter2)",
    "$(env echo hunter2)",
    "$(\\echo hunter2)",
    "$(ech\\o hunter2)",
    "$(A=1 echo hunter2)",
    "$(env A=1 B=2 echo hunter2)",
    "$(builtin echo hunter2)",
    "$(eval echo hunter2)",
    "$(nohup echo hunter2)",
    "$(sudo echo hunter2)",
    "$(sudo -u root echo hunter2)",
    "$(command -p echo hunter2)",
    "$(env -i echo hunter2)",
    "$(time -p echo hunter2)",
    "$(exec -a x echo hunter2)",
    "$(case a in (a) echo hunter2;; esac)",
    "$(A=${B} echo hunter2)",
    "$(env A=${B} echo hunter2)",
    "$(A=${B} printf hunter2)",
    "$(sudo -u ${U} echo hunter2)",
    "$(A={x} echo hunter2)",
    "$(A=x\\ y echo hunter2)",
    "$(sudo -u a\\ b echo hunter2)",
    "$(A=a}b echo hunter2)",
    "$(A=${B}x echo hunter2)",
    "$(sudo -u a}b echo hunter2)",
    "$(/usr/bin/printf hunter2)",
    "$(./echo hunter2)",
    "$(\\\\echo hunter2)",
    "$(ec\\\nho hunter2)",
    # A braced default holding a literal, whatever the parameter.
    "${X:-hunter2}",
    "${X:+hunter2}",
    "${X=hunter2}",
    "${X:-${Y:-hunter2}}",
    "${1:-hunter2}",
    "${10:-hunter2}",
    "${ARR[0]:-hunter2}",
    "${X[@]:-hunter2}",
    "${!X:-hunter2}",
    "${!:-hunter2}",
    "${?:-hunter2}",
    "${#:-hunter2}",
    "${$:-hunter2}",
    "${-:-hunter2}",
    "${@:-hunter2}",
    "${*:-hunter2}",
    # A braced default whose operand holds a literal beside a read.
    "${X:-$$hunter2}",
    "${X:-\\$hunter2}",
    "${X:-$uper$ecret}",
    # A braced default whose operand prints a literal.
    "${X:-$(echo hunter2)}",
    "${X:+$(printf hunter2)}",
    "${X:-$((0x68756e74657232))}",
    "${X:-$(cat <<<hunter2)}",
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


#: What a generated substitution is built of: the word and its near misses,
#: and every separator, escape and brace the bypasses used.
_PIECES = ["echo", "printf", "echo-x", "my-echo", "echoer", "x", "A=", "-p", "/", "./"]
_PIECES += [
    " ",
    "\t",
    "\n",
    ";",
    "|",
    "&",
    "}",
    "{",
    "${B}",
    "`",
    "\\",
    "\\\n",
    "<",
    "$",
]
_UNESCAPE = {" ": "_", "\t": "_", "\n": ""}


def _holds_the_word(substitution: str) -> bool:
    """The ruled rule, written out here: after the pairwise unescape, the word
    ``echo`` or ``printf``, ``<<`` or ``$((``."""
    text = re.sub(
        r"\\(.)", lambda m: _UNESCAPE.get(m[1], m[1]), substitution, flags=re.S
    )
    return re.search(r"<<|\$\(\(|(?<![\w-])(?:echo|printf)(?![\w-])", text) is not None


@pytest.mark.parametrize("seed", range(4))
def test_a_generated_substitution_is_refused_exactly_when_it_holds_the_word(seed):
    """Over generated closed substitutions: one holding the word, ``<<`` or
    ``$((`` is refused, and any other is cleared (it is a reference)."""
    rng = random.Random(seed)
    for _ in range(250):
        inner = "".join(rng.choice(_PIECES) for _ in range(rng.randint(1, 8)))
        substitution = f"$({inner})"
        assert _refused(substitution) is _holds_the_word(substitution), substitution


def test_the_issues_rows_are_cleared_under_their_own_keys():
    for line in ['token = "$(kubectl create token sa)"', 'token = "Bearer $TOKEN"']:
        assert find_security_hazards(line)[0] == [], line


def test_the_inner_quote_form_stays_refused():
    """The ruled limitation: the capture stops at ``'``, leaving ``$(kubectl
    … jsonpath=``, an unclosed substitution, which is refused."""
    line = (
        "password = \"$(kubectl get secret db -o jsonpath='{.data.pw}' | base64 -d)\""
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
        ("${X:-$1}", False),
        ("${X:-$dbPassword}", False),
        ("${X:-$1:$dbPassword}", False),
        ("${X:-$Fallback/$2}", False),
        ("${PW:-changeme}", False),
        ("${X:-$$hunter2}", True),
        ("${X:-\\$hunter2}", True),
        ("${X:-$uper$ecret}", True),
        ("${?:-hunter2}", True),
        ("${@:-hunter2}", True),
        ("${X/a/{}", False),
        ("${X:-{a}", False),
        ("${1:-hunter2}", True),
        ("${ARR[0]:-hunter2}", True),
        ("${X:-$((0x68))}", True),  # a URL's password holds no space
    ],
)
def test_the_shape_check_refuses_a_braced_default_holding_a_literal(secret, refused):
    errors, _ = find_security_hazards(f"psql postgres://user:{secret}@db:5432/x")

    assert bool(errors) is refused, errors


#: Each arm's opener, and runs that enter the arm and stop inside it, alone
#: or inside an operand or a closed ``$(…)``. The test passes on ``main``
#: too: it guards the new patterns, not a fix.
_GROWTH_UNITS = [
    ("", unit, "")
    for unit in (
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
        "$(\n",
        "$(; then ",
        "${A[0]:-$a",
        ")",
    )
] + [
    ("${X:-", "\\$", "}"),
    ("${X:-", "$a", "}"),
    ("$(", "A=1 ", ")"),
    ("$(", "command -p ", ")"),
    ("$(", ") ", ")"),
    ("$(", "\\", ")"),
    ("$(", "\n", ")"),
]
#: The gate's input bound, in characters (``runbook_gate``).
_INPUT_BOUND = 100_000


@pytest.mark.performance  # a real-timing growth check (#2090)
@pytest.mark.parametrize("head, unit, tail", _GROWTH_UNITS)
def test_judging_a_keyed_value_grows_linearly(head, unit, tail):
    top = _INPUT_BOUND // len(unit)
    assert_linear_growth(
        find_security_hazards,
        lambda count: f'password = "{head}{unit * count}{tail}"',
        small=top // 64,
        max_escalations=0,
        undecided_repeats=2,
        label=f"find_security_hazards over a keyed run of {unit!r}",
    )
