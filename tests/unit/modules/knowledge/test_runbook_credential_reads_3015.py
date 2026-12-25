"""A keyed credential value is judged as the ruled placeholder grammar (#3015).

Invariant: a keyed credential value (``password = "…"`` and its kin) is cleared
only when it is a placeholder in the stated grammar or is built only of
references (after one leading ``Bearer``/``Basic``, separators between), judged
lexically after a plain unescape. A value holding a backtick, or a ``$(``
and ``echo`` or ``printf`` as a whole word in any case, ``<<`` or ``$((``, is
refused, whatever reference the ``$(`` sits in; a ``-`` is part of a word only
between word characters, and a braced parameter's operator characters (the
``-`` of ``${E-``) are a blank, its name and subscript scanned. A placeholder word or bare ``$name`` holding a digit,
outside upper-case names with digits, is refused.

The ruling: https://github.com/FaultMaven/faultmaven/issues/3015#issuecomment-7269318295
— the plain pairwise unescape removes a backslash-newline and maps ``\\x`` to
``x`` (an escaped blank stays a blank); a bare ``$name`` is letters and
underscores in any case, or upper-case letters, digits and underscores. The
rule is lexical, a heuristic for the accidental leak, not a boundary: its
stated limits are pinned below. A braced default or a pattern substitution
(``${X/pat/…}``) holds a literal when its operand prints one, or is not a
whole-value placeholder word and holds a word outside a reference or a bare
read touching the next (``${X:-$PREFIX$SUFFIX}``, as at the top level); the
shape check refuses it too.

Mutation: revert ``_value_is_placeholder`` to the anchored match alone and the
CLEARED cases fail; drop ``_braced_default_holds_literal`` and the braced
defaults are cleared again; restore ``\\w`` in a placeholder word or the bare
arm and the LOOKALIKES are cleared.
"""

from __future__ import annotations

import random

import pytest

from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)
from tests.wallclock import assert_linear_growth

pytestmark = [pytest.mark.unit, pytest.mark.knowledge_base, pytest.mark.security]

RULING = "https://github.com/FaultMaven/faultmaven/issues/3015#issuecomment-7269318295"


def _refused(value: str) -> bool:
    errors, _ = find_security_hazards(f'password = "{value}"')
    return bool(errors)


#: Cleared on ``main``, refused now: a placeholder word or a bare ``$name``
#: holding a digit (outside upper-case names) is a secret.
LOOKALIKES = [
    "examplehunter2",
    "example-Pr0d",
    "your-Pr0dT0ken9",
    "placeholder1",
    "$uperS3cret",
    "$uperS3cret}",
    "$dbPassword2",  # a stated cost
    "$Password1",
    "$_a2",
    "$P1a",
    "${X:-$uperS3cret}",
    "${X:-$dbPassword2}",
]
#: Refused, literals first: on ``main`` too, but for the braced defaults (a
#: whole ``${…}`` cleared there). The ``echo``/``printf`` rows are the ruled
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
    "Bearer $dbToken2",
    "xxx1",
    "$USER:hunter2",
    "$tr0ng$ecret",
    "$uper$ecret",
    "$PASS$WORD",
    "$X!@#%^&*-+=",
    "Bea$(x)rer $T",
    "Basic ${X}abc",
    "$(s3cretpw",
    "$(echo hunter2)",
    "$(Echo hunter2)",
    "$(PRINTF hunter2)",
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
    "$((1+1))",
    # The stated cost: echo or printf as a whole word anywhere, in any case.
    "$(cat /run/echo)",
    "$(grep echo f)",
    "$(cat echo.txt)",
    "$(cat ECHO.md)",
    "$(kubectl -n echo get secret x)",
    # Echo or printf as a whole word behind any command start, assignment,
    # prefix word, option, path or escape: an escaped blank stays a blank.
    "$(eval echo\\ hunter2)",
    "$(true\necho hunter2)",
    "$(`echo hunter2`)",
    "$({ echo hunter2; })",
    "$(if true; then echo hunter2; fi)",
    "$(for i in 1; do echo hunter2; done)",
    "$(if false; then :; else echo hunter2; fi)",
    "$(time echo hunter2)",
    "$(exec echo hunter2)",
    "$(exec -a x echo hunter2)",
    "$(command echo hunter2)",
    "$(builtin echo hunter2)",
    "$(eval echo hunter2)",
    "$(nohup echo hunter2)",
    "$(sudo echo hunter2)",
    "$(env echo hunter2)",
    "$(env -i echo hunter2)",
    "$(A=1 echo hunter2)",
    "$(env A=1 B=2 echo hunter2)",
    "$(! echo hunter2)",
    "$(time -p echo hunter2)",
    "$(command -p echo hunter2)",
    "$(env -i A=1 echo hunter2)",
    "$(sudo -u root echo hunter2)",
    "$(case a in (a) echo hunter2;; esac)",
    "$(\\echo hunter2)",
    "$(ech\\o hunter2)",
    "$(\\\\echo hunter2)",
    "$(ec\\\nho hunter2)",
    "$(A=${B} echo hunter2)",
    "$(env A=${B} echo hunter2)",
    "$(A=${B} printf hunter2)",
    "$(A=${B}x echo hunter2)",
    "$(sudo -u ${U} echo hunter2)",
    "$(sudo -u a}b echo hunter2)",
    "$(A={x} echo hunter2)",
    "$(A=x\\ y echo hunter2)",
    "$(sudo -u a\\ b echo hunter2)",
    "$(A=a}b echo hunter2)",
    "$(/usr/bin/printf hunter2)",
    "$(./echo hunter2)",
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
    "${$:-hunter2}",
    "${@:-hunter2}",
    "${#:-hunter2}",
    "${-:-hunter2}",
    "${*:-hunter2}",
    # A braced default whose operand holds a literal beside a read.
    "${X:-$$hunter2}",
    "${X:-\\$hunter2}",
    "${X:-$uper$ecret}",
    # A braced default whose operand prints a literal.
    "${X:-$(echo hunter2)}",
    "${X:-$(Echo hi)}",
    "${X:+$(printf hunter2)}",
    "${X:-$((0x68756e74657232))}",
    "${X:-$(cat <<<hunter2)}",
    # A substitution that prints a literal inside another reference, and a
    # backtick anywhere: the whole value is scanned.
    "Bearer <$(echo hunter2)>",
    "Bearer {{ $(echo hunter2) }}",
    "Bearer ${{ $(echo hunter2) }}",
    "Bearer ${X/a/$(echo hunter2)}",
    "${A}<$(printf hunter2)>",
    "Bearer {{ $((0x68)) }}",
    "Bearer <`echo hunter2`>",
    "Bearer ${X:-<$(echo hunter2)>}",
    "$(`cat /run/secrets/db`)",
    # A default's operator does not join echo into a word.
    "$(${E:-echo} hunter2)",
    "Bearer $(${E-printf} hunter2)",
    "$(${A[0]:=echo} hunter2)",
    # Only the operator is a blank: a parameter's name and subscript are read.
    "$(${A[$(echo hunter2)]-x})",
    "Bearer $(cat ${K[$(printf hunter2)]:-/f})",
    "$(cat ${A[$(echo hunter2)]-f})",
    "$(${A[<<<hunter2]-cat})",
    "$(${A[echo hunter2]-x})",
    "$(${A[1<<2]-x})",
    "$(${echo:-cat} hunter2)",
    "$(${printf:=cat} hunter2)",
    # A pattern substitution's replacement is an operand.
    "Bearer ${X//?/hunter2}",
    "Bearer ${X/#/hunter2}",
    "${A}${X/*/hunter2}",
    # An operand may hold a brace; a positional read is one digit.
    "${PW:-s3cr{t}",
    "${X:-{hunter2}",
    "${X:=s3cr{t}",
    "${X:-{a}",
    "Bearer ${X:-$1234567}",
    "${DB_PASS:-$PREFIX$SUFFIX}",
]
#: Refused on ``main``, cleared now: each reads the secret, none holds it.
CLEARED = [
    "$(cat /run/secrets/db)",
    "$(kubectl create token sa)",
    "Bearer $TOKEN",
    "Bearer ${TOKEN}",
    "Bearer {{ token }}",
    "Bearer <token>",
    "Bearer $dbToken",
    "Bearer $DBpass",
    "Bearer $TOKEN2",
    "Bearer $DB_PASSWORD2",
    "$USER:$PASS",
    "$USER1:$PASS1",
    "$TOKEN2:$PASS",
    "${A}${B}",
    "$(cat $(dirname $0)/pw)",
    "$(vault kv get -field=pw secret/db)",
    "${{ secrets.DB_PASSWORD }}",  # a GitHub Actions read
    "$(hunter2)",  # the ruled grammar's cost: any closed $(…) is a reference
    "$(kubectl get secret echo-server -o name)",  # not echo as a whole word
    "$(my-echo)",
    "$(a\\\necho b)",  # the backslash-newline joins aecho
    "$(echo\\\n-server)",  # and echo-server
    "$(cat ${DIR-/etc}/pw)",  # an operator is a blank, never a word
    "$(cat ${E-x}echo-server)",
    "$(cat ${A[0]-/f})",
]
#: Cleared on ``main`` and still: whole-value placeholders and braced reads.
UNCHANGED_CLEARED = [
    "$DB_PASSWORD",
    "$DB_PASSWORD2",
    "$dbPassword",
    "$SuperSecret",  # a stated cost
    "$TOKEN}",
    "$_2",
    "$3}",
    "<pw>",
    "{{ pw }}",
    "example",
    "your-key",
    "changeme",
    "XXX",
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
    "${X:-$DB2}",
    "${X:-$FALLBACK}",
    "${X:-$dbPassword}",
    "${X:-$Fallback}",
    "${X:-$1:$dbPassword}",
    "${X:-$Fallback/$2}",
    "${PW:-changeme}",
    "${PW:-your-password}",
    "${PW:-xxx}",
    "${PW:-example}",
    "${PW:-REDACTED}",
    "${PW:-TODO}",
    "${PW:-placeholder}",
    # A brace inside the braces.
    "${X/a/{}",
    "${a{b}",
    "${X/a/$FALLBACK}",
    "${X//a/}",
]


@pytest.mark.parametrize("value", LOOKALIKES)
def test_a_placeholder_lookalike_holding_a_digit_is_refused(value):
    assert _refused(value)


@pytest.mark.parametrize("value", REFUSED)
def test_a_value_holding_or_printing_a_literal_is_refused(value):
    assert _refused(value)


@pytest.mark.parametrize("value", CLEARED + UNCHANGED_CLEARED)
def test_a_value_built_of_references_is_cleared(value):
    errors, warnings = find_security_hazards(f'password = "{value}"')

    assert errors == []
    assert warnings == [
        "Security: a password on line 1 (PASSWORD) is a placeholder or holds no "
        "credential (not blocking)"
    ]


#: The ruling's stated limits (RULING): the rule is lexical, so these stay
#: refused although each only reads ...
STAYS_REFUSED = [
    "`cat /run/secrets/db`",  # a backtick read
    "$(cat /run/secrets/db",  # an unclosed $(
    "$(cat $(dirname $(pwd))/pw)",  # nested three deep
]
#: ... and these are cleared although each can print a literal: an assembled
#: spelling, text a command re-evaluates, another printing command.
OUT_OF_SCOPE_CLEARED = [
    "$(e${Z}cho hunter2)",
    "$(e$()cho hunter2)",
    "$(/bin/ech? hunter2)",
    "$(eval e\\\\cho hunter2)",
    "$(print hunter2)",
    "$(yes hunter2)",
    "$(expr hunter2)",
    "$(basename hunter2)",
]


@pytest.mark.parametrize("value", STAYS_REFUSED)
def test_a_stated_limit_stays_refused(value):
    assert _refused(value), RULING


def test_the_inner_quote_form_is_cleared():
    """The string ends at its own quote, so a ``'`` inside is part of the
    substitution, which only reads; one that prints a literal is refused."""
    line = (
        "password = \"$(kubectl get secret db -o jsonpath='{.data.pw}' | base64 -d)\""
    )

    assert find_security_hazards(line)[0] == []
    assert _refused("$(kubectl get secret 'db' && echo hunter2)")


@pytest.mark.parametrize("value", OUT_OF_SCOPE_CLEARED)
def test_an_out_of_scope_spelling_is_cleared(value):
    assert not _refused(value), RULING


#: What a generated substitution is built of: the word in several cases and its
#: near misses, and every separator, escape and brace the bypasses used. The
#: oracle's domain: closed substitutions, nested at most once, no quotes, alone
#: or inside a reference (``_WRAPPERS``; inside ``{{…}}`` and ``${X:-…}``
#: with no ``}`` in them).
_PIECES = ["echo", "Echo", "PRINTF", "printf", "eCHo", "echo-x", "my-echo", "echoer"]
_PIECES += ["x", "A=", "-p", "-", ":-", "/", "./", " ", "\t", "\n", ";", "|", "&"]
_PIECES += ["${E", "${A[0]", "${A[", "[", "]", "=", "?", "+", "!"]
_PIECES += ["{", "}", "${B}", "`", "\\", "\\\n", "\\ ", "\\\t", "<", "$", "(", ")"]
_WRAPPERS = ["{}", "Bearer {}", "<{}>", "{{{{ {} }}}}", "${{X:-{}}}"]


def _generated_substitution(rng: random.Random) -> str:
    wrapper = rng.choice(_WRAPPERS)
    pieces = [p for p in _PIECES if "}" not in p or wrapper.count("{") < 3]
    inner, depth = "", 0
    for _ in range(rng.randint(1, 8)):
        piece = rng.choice(pieces)
        if (piece == "(" and depth) or (piece == ")" and not depth):
            continue
        depth += {"(": 1, ")": -1}.get(piece, 0)
        inner += piece
    return wrapper.format(f"$({inner}{')' * depth})")


def _the_rule(substitution: str) -> bool:
    """The ruled rule as a character walk, independent of the production
    patterns: drop each backslash of a pair (a backslash-newline whole); a
    backtick refuses; else blank each braced parameter's operator characters,
    keeping its name and subscript (``_operator_span``), split into words of
    word characters, a ``-`` kept only between two, and look for ``echo`` or
    ``printf`` in any case among them, or ``<<`` or ``$((`` in the text (each
    value holds a ``$(``)."""
    plain, i = [], 0
    while i < len(substitution):
        if substitution[i] == "\\" and i + 1 < len(substitution):
            if substitution[i + 1] != "\n":
                plain.append(substitution[i + 1])
            i += 2
        else:
            plain.append(substitution[i])
            i += 1
    text, blanked, i = "".join(plain), [], 0
    while i < len(text):
        span = _operator_span(text, i) if text.startswith("${", i) else None
        blanked.append(text[i : span[0]] + " " if span else text[i])
        i = span[1] if span else i + 1
    text = " " + "".join(blanked) + " "
    words, word = [], ""
    for k in range(1, len(text)):
        if _is_word(text[k]) or (
            text[k] == "-" and _is_word(text[k - 1]) and _is_word(text[k + 1])
        ):
            word += text[k]
        else:
            words.append(word.lower())
            word = ""
    printing = "<<" in text or "$((" in text or {"echo", "printf"} & set(words)
    return "`" in text or bool(printing)


def _is_word(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _operator_span(text: str, i: int):
    """Where the operator of the ``${`` at ``i`` starts and ends, after an
    optional ``!`` or ``#``, a name and an optional ``[…]`` (no braces): an
    optional ``:``, then one of ``-=+?``; None when there is none."""
    k = start = i + 2 + (text[i + 2 : i + 3] in ("!", "#"))
    while k < len(text) and _is_word(text[k]):
        k += 1
    if k == start:
        return None
    close = text.find("]", k) if text[k : k + 1] == "[" else -1
    if close != -1 and not {"{", "}"} & set(text[k:close]):
        k = close + 1
    operator = k
    k += text[k : k + 1] == ":"
    return (operator, k + 1) if text[k : k + 1] in ("-", "=", "+", "?") else None


@pytest.mark.parametrize("seed", range(4))
def test_a_generated_substitution_is_refused_exactly_by_the_rule(seed):
    """Over generated closed substitutions, alone or inside a reference:
    refusal equals the stated rule applied to the plainly unescaped text (not
    the shell's behaviour)."""
    rng = random.Random(seed)
    for _ in range(250):
        substitution = _generated_substitution(rng)
        refused = _refused(substitution)
        # The finder reads an unclosed string's first line on its own, too: one
        # that goes on over a line may be refused where the rule clears it.
        if refused and "\n" in substitution:
            continue
        assert refused is _the_rule(substitution), substitution


def test_the_issues_rows_are_cleared_under_their_own_keys():
    for line in ['token = "$(kubectl create token sa)"', 'token = "Bearer $TOKEN"']:
        assert find_security_hazards(line)[0] == [], line


def test_a_pattern_substitution_is_refused_under_its_own_key():
    assert find_security_hazards('api_key = "${K/*/hunter2}:$U"')[0] != []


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
        ("${X:-$FALLBACK}", False),
        ("${X:-$1:$dbPassword}", False),
        ("${X:-$Fallback/$2}", False),
        ("${PW:-changeme}", False),
        ("${X:-$$hunter2}", True),
        ("${X:-\\$hunter2}", True),
        ("${X:-$uper$ecret}", True),
        ("${X:-$uperS3cret}", True),
        ("${?:-hunter2}", True),
        ("${@:-hunter2}", True),
        ("${X/a/{}", False),
        ("${X:-{a}", True),
        ("${X:-{s3cret}", True),
        ("${X/*/hunter2}", True),
        ("${X:-$SuperSecret}", False),  # the keyed spelling judges an operand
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
        "$A1",
        "$a1",
        "Bearer ",
        "$(\n",
        "`",
        "<$(",
        "-echo",
        "$(; then ",
        "${A[0]:-$a",
        ")",
    )
] + [
    ("${X:-", "\\$", "}"),
    ("${X:-", "$a", "}"),
    ("${X:-", "$a1", "}"),
    ("", "${X/", "}"),
    ("", "${X//a/", "}"),
    ("$(", "${A[", ")"),
    ("$(", "${A[x]-", ")"),
    ("$(", "${A", ")"),
    ("Bearer ", "{{ $(", ""),
    ("$", "A", "a1"),  # one long name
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
