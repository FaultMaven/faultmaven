"""#3362: a shape's portion that can print a literal is not a placeholder,
whatever reference it sits in (``_prints_a_literal``). Beside #3015's
backtick and ``$(`` rule, a ``{{…}}`` template with a rendering stage (one
that starts with a quote, or with ``print``, ``printf``, ``println`` or
``default``) holding a word character, outside printf verbs, between its
first and last quote. A quoted string in any other stage names a key, a
template or a message, and stays a reference.

Every refused form was a warning on ``origin/main``; every warning here was
one too. The rule and its named limits are Fable's step 3 ruling under the
owner's delegation."""

from __future__ import annotations

import json

import pytest

from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    _is_placeholder,
    _prints_a_literal,
    find_security_hazards,
)
from tests.wallclock import assert_linear_growth

pytestmark = pytest.mark.unit


def _verdict(content: str) -> str:
    errors, warnings = find_security_hazards(content)
    return "error" if errors else ("warning" if warnings else "none")


#: The fuzz's real forms (``direction_fuzz.SHAPES["renders"]``).
RENDERED = [
    '{{"hunter2"}}',
    "{{'hunter2'}}",
    '{{.Values.pw|default"s3cret"}}',
    '{{printf"hunter2"}}',
    "<$(echo${IFS}hunter2)>",
    "<`printf${IFS}hunter2`>",
    "<`cat${IFS}s`>",
    '{{default"s3cret".Values.pw}}',
    "{{pw|default('s3cret')}}",
    '{{print"hunter2"}}',
    '{{println"hunter2"}}',
    '{{printf"%s""hunter2"}}',
    '{{"hunter2"|b64enc}}',
    '{{("hunter2")}}',
    '{{\\"hunter2\\"}}',
    '{{required"msg".Values.pw|default"s3cret"}}',
    "{{`hunter2`}}",
    '<{{"hunter2"}}>',
]

#: Beside the fuzz's: a percent-encoded literal with a digit or letter left
#: over, and a string's escaped quote, which arrives decoded (the stretch
#: between a stage's outermost quotes is judged; Fable's ruling on #3373).
RENDERED_TOO = [
    '{{"%70%61%73%73"}}',
    '{{"p%40ss"}}',
    '{{"\\"hunter2"}}',
    '{{"\\"hunter2\\""}}',
    '{{.Values.pw|default"\\"s3cret"}}',
    "{{'\\'hunter2'}}",
]

#: References: the fuzz's controls, and the words the rule lists inside
#: other words or out of their stage's head (case-sensitive, as the engines).
REFERENCES = [
    "{{token}}",
    "<password>",
    "{{.Values.pw}}",
    "{{.Values.pw|quote}}",
    '{{printf"%s".Values.pw}}',
    "<$(cat${IFS}s)>",
    '{{index.Values"pw"}}',
    '{{include"x.tpl".}}',
    '{{required"msg".Values.pw}}',
    "{{lookup('env','DB_PASSWORD')}}",
    '{{env"DB_PASSWORD"}}',
    '{{secrets["pw"]}}',
    '{{.Files.Get"secret.txt"}}',
    '{{index.Values(printf"%s""key")}}',
    '{{.Values.pw|default""}}',
    '{{""|default.Values.pw}}',
    '{{"%s"}}',
    '{{""}}',
    '<"hunter2">',
    "<'x'>",
    '{{printfoo"x"}}',
    '{{.Values.default"x"}}',
    "{{.default}}",
    '{{.Values.pw|trimSuffix"-"}}',
    "{{.Values.printf}}",
    '{{.print"x"}}',
    '{{$default"x"}}',
    '{{Printf"x"}}',
    '{{DEFAULT"x"}}',
    '{{index.Values"default"}}',
    '{{index.Values"p\\"w"}}',
    '{{default"\\"".Values.pw}}',
    '{{printf"\\"%s\\"".Values.pw}}',
    '{{printf"%s"(.Values.pw|default"")}}',
    '{{pw|default("",true)}}',
]

_SLOTS = ["https://u:{t}@h", "postgres://u:{t}@db/x"]


@pytest.mark.parametrize("slot", _SLOTS)
@pytest.mark.parametrize("form", RENDERED + RENDERED_TOO)
def test_a_form_that_renders_a_literal_is_refused(form, slot):
    assert _verdict(slot.format(t=form)) == "error"


@pytest.mark.parametrize("slot", _SLOTS)
@pytest.mark.parametrize("form", REFERENCES)
def test_a_reference_stays_a_placeholder(form, slot):
    assert _verdict(slot.format(t=form)) == "warning"


#: The heuristic's boundary, pinned as it is (``_prints_a_literal``'s named
#: limits): not open work.
NAMED_LIMITS = [
    # cleared: a literal given to any other function, a filter argument other
    # than default's, an unclosed quote
    ('{{tpl"hunter2".}}', "warning"),
    ('{{coalesce.Values.pw"hunter2"}}', "warning"),
    ('{{or.Values.pw"hunter2"}}', "warning"),
    ('{{upper"hunter2"}}', "warning"),
    ("{{pw|d('x')}}", "warning"),
    ('{{.Values.pw|trimPrefix"v"}}', "warning"),
    ('{{.Values.pw|default"s3cret}}', "warning"),
    # cleared: a literal made only of printf verbs, which a percent-encoded
    # byte with a letter for its second digit also is
    ('{{"%x%y"}}', "warning"),
    ('{{default"%1a%2B".Values.pw}}', "warning"),
    ('{{"%6a%6b%6c"}}', "warning"),
    ('{{"%123456789x"}}', "warning"),
    # refused though a reference: a key quoted inside a rendering stage, and a
    # Go raw-string key (a backtick)
    ('{{default(index.Values"a").Values.b}}', "error"),
    ('{{printf"%s"(index.Values"pw")}}', "error"),
    ('{{printf"%s"(default"".Values.b)}}', "error"),
    ("{{.Values.pw|default\"s3cret'}}", "error"),
    ("{{index.Values`pw`}}", "error"),
]


@pytest.mark.parametrize("form, verdict", NAMED_LIMITS)
def test_the_named_limits_hold_as_stated(form, verdict):
    assert _verdict(f"https://u:{form}@h") == verdict


@pytest.mark.parametrize("form", ['{{"a|b"|quote}}', '{{.a|"x"}}'])
def test_a_stage_is_split_at_a_bar_outside_quotes(form):
    """``"a|b"`` is one head literal; ``"x"`` heads its own stage."""
    assert _verdict(f"https://u:{form}@h") == "error"


@pytest.mark.parametrize(
    "form, verdict",
    [
        ('{{"hun{ter2"}}', "error"),
        ('{{.Values.pw|default"{s3cret"}}', "error"),
        ('<{{"hun{ter2"}}>', "error"),
        ('{{"{{hunter2"}}', "error"),
        ('{{index.Values"a{b"}}', "warning"),
    ],
)
def test_a_template_is_read_as_the_placeholder_vocabulary_reads_it(form, verdict):
    """A template is ``{{`` to the first ``}}``, a ``{`` inside included, as
    ``_SHAPE_PLACEHOLDER_RE`` and ``_CLOSED_REFERENCE_RE`` read it."""
    assert _verdict(f"https://u:{form}@h") == verdict


@pytest.mark.parametrize(
    "content, verdict",
    [
        ('{"url": "https://u:{{\\"hunter2\\"}}@h"}', "error"),
        ('{"url": "https://u:{{index.Values\\"pw\\"}}@h"}', "warning"),
        ('curl "https://u:{{\\"hunter2\\"}}@h"', "error"),
        (json.dumps({"url": 'https://u:{{"\\"hunter2"}}@h'}), "error"),
        ('curl "https://u:{{\\"\\\\\\"hunter2\\"}}@h"', "error"),
    ],
)
def test_an_escaped_quote_is_read_as_the_quote_it_stands_for(content, verdict):
    assert _verdict(content) == verdict


def test_a_backslash_left_after_the_unescape_is_literal():
    """The text is read after ``_prints_a_literal``'s unescape, so ``\\\\``
    is one literal backslash: it escapes no quote, and the ``|`` after the
    string still starts a stage."""
    assert _prints_a_literal('{{.Values.pw|trimSuffix"\\\\"|default"s3cret"}}')
    assert not _prints_a_literal('{{.Values.pw|trimSuffix"\\\\"|quote}}')


@pytest.mark.parametrize(
    "content, verdict",
    [
        ("password = \"{{ .Values.pw | default 's3cret' }}\"", "error"),
        ('token = "{{.Values.pw}}"', "warning"),
    ],
)
def test_the_keyed_vocabulary_is_unmoved(content, verdict):
    assert _verdict(content) == verdict


@pytest.mark.parametrize(
    "unit",
    ['"a', "%0", "{{", "{", "{{}", "|", '"\\', '"\\\\', "''", "((", '"', '\'"a"|'],
    ids=[
        "quote-word",
        "verbs",
        "openers",
        "braces",
        "unclosed-openers",
        "bars",
        "escapes",
        "escaped-quotes",
        "empty-quotes",
        "parens",
        "quotes",
        "quoted-stages",
    ],
)
@pytest.mark.parametrize("closed", [True, False], ids=["closed", "unclosed"])
def test_reading_a_template_grows_linearly(unit, closed):
    assert_linear_growth(
        _is_placeholder,
        lambda n: "{{" + unit * n + ("}}" if closed else ""),
        small=256,
        label=f"_is_placeholder on {unit!r} x n",
    )
