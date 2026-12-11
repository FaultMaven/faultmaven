"""#3231: a quoted value whose first word alone has an exemption's shape (a
status word, a reference, a count or port, a k8s ref, a path) was exempt
whole: the run arm of ``_not_the_whole_value`` let an opening quote start a
run that ended at the first blank, so ``{"password": "no way out"}`` stayed
in clear.

#3272 judges every keyed value whole, after one extent capture: a quoted
value's content, a list's, or the run without its trailing punctuation. A
first word exempts nothing, a quote that delimits a closed value delimits it
before any tail (`.`, a mark a pass wrote, the next item), and a quoted value
that is, whole, one spaced expression stays a reference. The rows are
#3259's (``6511ae7b``), carried over where this reading gives theirs; a row
it reads otherwise is in its own list."""

from __future__ import annotations

import json
import random

import pytest

from faultmaven.infrastructure.security.redaction import DataSanitizer
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from faultmaven.modules.knowledge.domain.services.preparation import (
    redact_sensitive_content,
)
from tests.unit.infrastructure.security.grammar_corpus import (
    covered,
    failing_shapes,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}


@pytest.fixture(scope="module")
def sanitizer() -> DataSanitizer:
    return DataSanitizer()


def _spans(text: str, patterns) -> list:
    """``find_redaction_spans``, each span inside ``text``, in order, apart."""
    spans = find_redaction_spans(text, patterns)
    assert all(0 <= s.start < s.end <= len(text) for s in spans)
    assert all(a.end <= b.start for a, b in zip(spans, spans[1:]))
    return spans


def _nest(text: str, depth: int) -> str:
    """``text`` as a JSON log line's ``log`` value, ``depth`` levels deep."""
    for _ in range(depth):
        text = json.dumps({"log": text})
    return text


def _escaped(text: str, depth: int) -> str:
    """``text`` JSON-escaped ``depth`` times, without the outer quotes."""
    for _ in range(depth):
        text = json.dumps(text)[1:-1]
    return text


# --- the fuzz: quoted values after every key form, raw and escaped -----------

_KEYS = ["password", "db_password", "token", "secret", "api_key", "PGPASSWORD", "pwd",
         "failed_password", "password2", "--password", "secret_key", "msg"]  # fmt: skip
_SEPS = ["=", ": ", ":", " = ", '": ', "=>", " ", '": "', ": '", '="', ': "', ' "',
         "='", ":\n    ", "=\n", ": |\n    ", " => "]  # fmt: skip
_ATOMS = ["no", "yes", "true", "null", "0", "1234", "${X}", "<pw>", "{{", "${{", "$(cat",
          "}}", "way", "hunter2", "***", "?", "n/a", "3306", "3306:3306", "/home/app",
          "ns/name", ":pwd", "%s", "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
          "10.0.0.5", "mysql", "-phunter2", "[REDACTED:password]", "<PASSWORD_ab12>",
          "not", "changed", "<XXXXXX>", "~/src", "[path]", "$1", "{{ a }}", "$(x)",
          "no.", "no:", "(no)", "<a b>", "$(curl -H token:abc)", '$(cat "$F")',
          '{{ a | d(\\"x\\") }}', "user=app,", "no "]  # fmt: skip
_GLUE = ["", " ", " ", " ", '"', "'", '"', "'", ",", ";", ".", ")", "}", "]", "\n",
         '\\"', "\\n", ": ", "=", "|", "`", "!", "{", "[", '" ', '",', '"}', "' ",
         "\t", "\\'", "'\"", "#", "\x0b", "\x85", "\u2028", "\u3000"]  # fmt: skip
_PRE = ["", "", "mysql -u root ", '{"', "- ", "export ", "--", "10.0.0.5", '{"cmd": "',
        'sh -c "', "    ", "  - ", "[", "# "]  # fmt: skip


def _quoted(seed: int, n: int = 300) -> list:
    """Keys, separators, then shape words, quotes and words glued by any glue,
    each raw, JSON-escaped once and twice, and held in a log line 1-2 deep
    (the design critique's differential fuzz)."""
    rng, out = random.Random(f"3231-quoted-{seed}"), []
    for _ in range(n):
        parts = []
        for _ in range(rng.randint(1, 3)):
            parts.append(rng.choice(_PRE) + rng.choice(_KEYS) + rng.choice(_SEPS))
            for _ in range(rng.randint(1, 6)):
                parts.append(rng.choice(_GLUE) + rng.choice(_ATOMS))
            parts.append(rng.choice(_GLUE) + rng.choice(_GLUE))
        text = "".join(parts)
        out += [text, _escaped(text, 1), _escaped(text, 2)]
        out += [_nest(text, 1), _nest(text, 2)]
    return out


# --- a value exempt by its first word alone is read --------------------------

#: Every blank ``\\s`` reads on a line: the run arm ends at each.
_BLANKS = [" ", "\x0b", "\x0c", "\x85", "\u2028", "\u3000"]

#: (text, the value read: the span's text). The issue's five rows first.
READ = [
    ('{"password": "no way out"}', "no way out"),
    ('PASSWORD="yes it is"', "yes it is"),
    ('{"db_password": "1234 abcd"}', "1234 abcd"),
    ('{"password": "${X} rest"}', "${X} rest"),
    ('{"password": "no, way out"}', "no, way out"),
    # Every key and separator form: single quotes, dotenv, YAML on the next
    # line, `=` then the next line, `=>`, flags, a suffixed key.
    ("password: 'no way out'", "no way out"),
    ("export DB_PASSWORD='true story bro'", "true story bro"),
    ('"password":"no way out"', "no way out"),
    ('password:\n    "no way out"\n', "no way out"),
    ('password=\n"no way out"\n', "no way out"),
    ('"password" => "no way out",', "no way out"),
    ('cmd --password "no way out" run', "no way out"),
    ('--password="no way out"', "no way out"),
    ('mysql --password="no way" db', "no way"),
    ('password2: "no way out"', "no way out"),
    # Trailing punctuation after the closing quote, and after the word.
    ('PASSWORD="no way out";', "no way out"),
    ('password: "no way out"),', "no way out"),
    ('password: "no! way"', "no! way"),
    # Each shape: a count, a reference, a bind, a port, a path, a k8s ref, a
    # masked run, a spaced expression with more after its closer.
    ('failed_password: "3 times today"', "3 times today"),
    ('password: "? or else"', "? or else"),
    ('password: "%s and"', "%s and"),
    ('password: "*** stars here"', "*** stars here"),
    ('pwd: "/home/app dir"', "/home/app dir"),
    ('pwd: "~/src dir"', "~/src dir"),
    ('token: "ns/name more"', "ns/name more"),
    ('password: "${{ secrets.X }} extra"', "${{ secrets.X }} extra"),
    ('password: "{{ a }} hunter2 {{ b }}"', "{{ a }} hunter2 {{ b }}"),
    ('password: "$(vault read x) y"', "$(vault read x) y"),
    ('password: "$(echo $(x))"', "$(echo $(x))"),  # nested: read, as MySQL reads
    # Quoted status prose and two spaced expressions: the stated new class.
    ('password: "not provided"', "not provided"),
    ('password: "changed 2 days ago"', "changed 2 days ago"),
    ('password: "{{ a }}{{ b }}"', "{{ a }}{{ b }}"),
    ('password: "{{ x }} y"', "{{ x }} y"),
    ('password: "{{ a }}-{{ b }}"', "{{ a }}-{{ b }}"),
    ('password: "{{ a }} {{ b }}"', "{{ a }} {{ b }}"),
    ('password: "$(cat /x) $(cat /y)"', "$(cat /x) $(cat /y)"),
    (
        'password: "$(vault read -field=pw secret/db) extra"',
        "$(vault read -field=pw secret/db) extra",
    ),
    # One spaced expression whose opening word main did not read as a
    # reference: read, as on main (the spike's F5).
    *[
        (f'password: "{v}"', v)
        for v in (
            "$(/usr/local/bin/fetch-secret --name db)",
            "$(./get-pw.sh x)",
            "$(Get-Secret -Name db)",
            "$(/bin/echo s3cr3t)",
            "{{Hunter2 x}}",
        )
    ],
    # A whole exemption with a blank or punctuation inside the quotes: no
    # longer exempt (#3259 kept these two).
    ('password: "no "', "no "),
    ('password: "no ,"', "no ,"),
    # Every blank the run arm stops at.
    *[(f'password: "no{b}way out"', f"no{b}way out") for b in _BLANKS],
    # Decoded levels 1 and 2.
    (_nest('{"password": "no way out"}', 1), "no way out"),
    (_nest('{"password": "no way out"}', 2), "no way out"),
    # A log level after the closing `"}` is no mark a pass wrote: marks are
    # matched in the case a pass writes them.
    ('{"password":"no way out"}[ERROR] login failed', "no way out"),
    # Read by main already: the MySQL family's quoted arguments.
    ("mysql -u root -p'no way out' db", "no way out"),
    ('mysqldump -p"yes it is" db', "yes it is"),
    # #3231's limits, closed by #3272: the quote delimits the value before a
    # `.`, inside a quoted log field, and before a mark or a bracketed word.
    ('password: "no way out".', "no way out"),
    ('{"log": "password: \'no way out\'"}', "no way out"),
    ('{"password":"no way out"}[info]', "no way out"),
    ('{"password":"no way out"}[REDACTED]', "no way out"),
    ('{"password":"no way out"}[PASSWORD_REDACTED]', "no way out"),
    ('{"password":"no way out"}[REDACTED:password]', "no way out"),
    # What a pass wrote first in a quoted value exempts nothing (#3272): the
    # value is judged whole (`"<a> b c"` is the stated over-read).
    ('password: "<PASSWORD_ab12cd34> rest"', "<PASSWORD_ab12cd34> rest"),
    ('password: "<pw> rest"', "<pw> rest"),
    ('password: "[REDACTED:password] x"', "[REDACTED:password] x"),
    ('token: "[REDACTED:api_key] - api_key "', "[REDACTED:api_key] - api_key "),
    ('password: "<a> b c"', "<a> b c"),
    # An unterminated quote is a run, judged whole (`"no` is no status word).
    ('password: "no way out', '"no'),
    ('secret: "? x\\"y', '"?'),
    # Over-read, stated (#3272): a quote nested in a quoted spaced expression
    # closes the quoted value, so the value is the run it ends in.
    ('password: "$(echo "a b")"', '"$(echo "a'),
    ('password: "{{ include "db.password" . }}"', '"{{ include "db.password"'),
    (
        'password: "{{ .Values.pw | default "x y" }}"',
        '"{{ .Values.pw | default "x',
    ),
    (
        'export PGPASSWORD="$(kubectl get secret db -o jsonpath="{.data.password}"'
        ' | base64 -d)"',
        '"$(kubectl get secret db -o jsonpath="{.data.password}"',
    ),
    ('password: "$(cat "$FILE")"', '"$(cat "$FILE")"'),
]


@pytest.mark.parametrize("text,value", READ)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_value_exempt_by_its_first_word_is_read(name, text, value):
    at, spans = text.index(value), _spans(text, _SETS[name])
    assert [text[s.start : s.end] for s in spans if s.start <= at < s.end] == [value]


#: (text, the secret read): a key found only through ``_swallowed``'s view.
_SWALLOWING = [
    ('user=app,db_password=abc,password="no hunter2"', "hunter2"),
    ('token=abc,token: "yes it is"', "yes it is"),
]
SWALLOWED = [(_nest(t, d), v) for t, v in _SWALLOWING for d in (0, 1, 2)]


@pytest.mark.parametrize("text,secret", SWALLOWED)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_value_in_the_swallowed_view_is_read(name, text, secret):
    at = text.index(secret)
    assert covered(_spans(text, _SETS[name])) >= set(range(at, at + len(secret)))


#: A quoted value holding a key, or a provider token, is read whole as its
#: own key's value (#3259 typed these by the span inside). The two nested ones
#: end at the outer `"}"}`: at the raw level the value is a run, whose span
#: keeps its trailing punctuation (#3272; main ended them at `"}`, and failed
#: the bare `[REDACTED]` shape there).
HELD = [
    ('token: "no way password=hunter2 x"', [(8, 33, "TOKEN")]),
    (
        'token: "no way ghp_abcdefghijklmnopqrstuvwxyz0123456789 x"',
        [(8, 57, "TOKEN")],
    ),
    (_nest('DB_PASSWORD="true way"', 2), [(33, 54, "PASSWORD")]),
    (_nest('token="${X}, way"', 2), [(27, 49, "TOKEN")]),
]


@pytest.mark.parametrize("text,spans", HELD)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_value_holding_a_key_is_read_whole(name, text, spans):
    found = _spans(text, _SETS[name])
    assert [(s.start, s.end, s.entity_type) for s in found] == spans


# --- what is exempt whole stays exempt ---------------------------------------

EXEMPT = [
    # Quoted spaced references, the closer glued to the closing quote.
    'password: "${{ secrets.X }}"',
    'token: "{{ .Values.auth.token }}"',
    'password: "{{ .Values.pw }}"',
    "password: '{{ db_password }}'",
    'password: "$(vault read secret/x)"',
    'password: "$(cat /x)"',
    'password: "${{ secrets.DB_PASSWORD }}"',
    'password: "$(cat /run/secrets/pw)"',
    # Closed quoted placeholders followed by punctuation.
    'password="true".',
    'password: "<your-password>".',
    """echo "password='${DB_PASS}'" """,
    # Whole quoted values, and unquoted status words and counts.
    'password: "${DB_PASS}"',
    'password: "${DB_PASSWORD}"',
    'failed_password: "0"',
    'password: "null"',
    'password: "true"',
    'password: "required"',
    'password: "<your password here>"',
    'pwd: "/home/app"',
    "password: no",
    "failed_password: 3",
    # What a pass wrote, the whole value: a second pass reads nothing.
    'password: "<PASSWORD_ab12cd34>"',
    'password: "<PASSWORD_0123456789abcdef>"',
    'password: "[REDACTED:password]"',
    'password: "<XXXXXXXX>"',
    # No secret key.
    'msg: "no way out"',
    # A spaced expression paired with its closer, quotes nested inside it.
    'password: "{{ a | default(\\"x\\") }}"',
    'mysql -p"$(vault read \\"x\\")" db',
]


#: A quote the line leaves unpaired, seen from a client inside a quoted
#: string, is a run character of the client's words (#3355): `S3cret` is read
#: past the string's close, an over-read where the client sits in the string.
_P_PAST_A_CLOSE = [
    ('run "mysql -u root" -pS3cret db', ["S3cret"]),
    (
        'password: "a mysql -u root password: x" -pS3cret',
        ["a mysql -u root password: x", "S3cret"],
    ),
    ('run "mysql -u root password: x" -pS3cret', ['x"', "S3cret"]),
    (
        'secret: "no mysql -u root password: x" -pS3cret db',
        ['"no mysql -u root password: x"', "S3cret"],
    ),
]
#: `S3cret` is read here, as on main.
_P_READ = ['token: "no mysql" -pS3cret']
#: `S3cret` is read here, as on main.
_P_AFTER_KEYED = ['PASSWORD="yes it is" mysqldump -uroot -pS3cret db']


@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_p_password_after_a_quoted_command_is_read(name):
    patterns = _SETS[name]
    for text, read in _P_PAST_A_CLOSE:
        spans = _spans(text, patterns)
        assert [text[s.start : s.end] for s in spans] == read
    for text in _P_READ + _P_AFTER_KEYED:
        at = text.index("S3cret")
        assert covered(_spans(text, patterns)) >= set(range(at, at + len("S3cret")))


@pytest.mark.parametrize("text", EXEMPT)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_what_is_exempt_whole_stays_exempt(name, text):
    assert _spans(text, _SETS[name]) == []


# --- a second pass changes nothing -------------------------------------------

#: The review of #3259: main's span takes a closing quote, and a candidate
#: closed at a later quote past what the first pass wrote.
_STABLE = [
    '{"password": "$(curl -H token:abc)", "user": "bob"}',
    "export PASSWORD='$(get --token=abc)' USER='bob'",
    "PASSWORD='{{ PWD\\\":}}'\t'",
    "PASSWORD='{{ PWD\\\":}}'\\t'",
]


def test_a_second_pass_changes_nothing_on_either_replace_shape(sanitizer):
    """The sanitizer's keyed ``<TYPE_digest>`` (``redaction.py``) and the
    knowledge marker ``[REDACTED:type]`` (``preparation.py``)."""
    changed = []
    rows = [t for t, _ in READ + SWALLOWED + HELD] + EXEMPT + _STABLE
    for text in _quoted(1) + rows:
        for path in (
            lambda x: sanitizer.apply_regex_redaction(x, {}),
            lambda x: redact_sensitive_content(x)[0],
        ):
            once = path(text)
            if path(once) != once:
                changed.append(text)
    assert changed == []


#: The spike's two fuzz texts a second pass changed (seed 13, made small).
#: I1: what one pass wrote opens a quoted value whose quotes the pass made
#: delimit; it is still the value's first word. I2: a marker a pass wrote
#: after the closing `"}` (`[REDACTED:ip_address]`) is not the next item.
_I1 = 'token":"apikey:s" "}s://u:' + "x@6"
_I2 = 'password: "no way"}10.0.0.5'


@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_marker_first_in_a_quoted_value_reads_the_same_twice(name, depth):
    """In every replace shape. Main failed the bare ``[REDACTED]`` one
    (#3257): the span ``apikey:s"`` covered the quote that closes the value,
    and a second pass paired the quotes anew; ``[REDACTED]`` is now a mark."""
    text = _escaped(_I1, depth)
    assert failing_shapes(text, _SETS[name], redact_spans) == []


def test_a_marker_after_the_closing_quote_reads_the_same_twice():
    assert failing_shapes(_I2, SANITIZER_PATTERNS, redact_spans) == []


#: A quote that does not close on its line is a run character of the
#: command's words, and an exempt glued `-p` is skipped (#3355): the read goes
#: on to the next `-p`. ``'no`` is judged as the unclosed argument's bare value.
_UNCLOSED = [
    ("""mysql "-p'no way out' -pOther db""", ["Other"]),
    ('mysql -u root "unclosed -pS3cret', ["S3cret"]),
    ("mysql -p3306 -pS3cret", ["S3cret"]),
    ("mysql -pno! -pS3cret", ["S3cret"]),
    ("mysql -p$(cat /x) -pS3cret", ["S3cret"]),
    ("[mysql, -p$(mysql -p'QC0'), -p$(cat mysql), -pX]", ["QC0", "X]"]),
]
#: Each row's spans, as on main.
_P_AS_MAIN = [
    ("mysql -u root -pS3cret db", ["S3cret"]),
    ("mysql -p'S3cret x' db", ["S3cret x"]),
    ("mysql -p[REDACTED] -pS3cret db", ["S3cret"]),
    ('mysql -e "x mysql -pA" -pB', ['A"', "B"]),
]
#: A closed value's quote, which main's run swallowed, leaves a later quote
#: unpaired (ruling 7): it is a run character, so the `-p` after it is read.
_P_AFTER_A_CLOSED_VALUE = [
    ('mysql -e "token: x" " -pS3cret', ["x", "S3cret"]),
    ('mysql "PASSWORD=x" " -phunter2', ["x", "hunter2"]),
    ("mysql -e 'token: x' ' -pS3cret", ["x", "S3cret"]),
    ('mysql -e "x" " -pS3cret', ["S3cret"]),
]


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("text, read", _P_AFTER_A_CLOSED_VALUE)
def test_a_p_after_a_closed_values_stray_quote_is_read(name, text, read):
    assert [text[s.start : s.end] for s in _spans(text, _SETS[name])] == read


def test_a_balanced_line_reads_the_p_main_lost():
    text = '10.0.0.5mysql -e "token: x" -pS3cret'
    spans = _spans(text, _SETS["sanitizer"])
    assert [text[s.start : s.end] for s in spans] == ["10.0.0.5", "x", "S3cret"]


@pytest.mark.parametrize("name", sorted(_SETS))
def test_an_unclosed_quote_and_an_exempt_p_are_read_past(name):
    for text, read in _UNCLOSED + _P_AS_MAIN:
        spans = _spans(text, _SETS[name])
        assert [text[s.start : s.end] for s in spans] == read
        assert failing_shapes(text, _SETS[name], redact_spans) == []


#: The preprocessor's `[REDACTED]` (``config_extractor.py``, ``utils.py``)
#: after a closing quote is a mark a pass wrote, so the quote delimits the
#: value before it: the value is read, and a second pass changes nothing.
_PREPROCESSED = [
    ('password: "no way"}[REDACTED] x', "no way"),
    ('{"password":"yes it is"}[REDACTED]', "yes it is"),
]


@pytest.mark.parametrize("text,value", _PREPROCESSED)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_the_preprocessors_mark_is_a_tail_and_a_second_pass_changes_nothing(
    name, text, value
):
    assert [text[s.start : s.end] for s in _spans(text, _SETS[name])] == [value]
    assert failing_shapes(text, _SETS[name], redact_spans) == []


#: `[REDACTED]` is a mark (#3272): a `-p` value the preprocessor marked is
#: read past, as every other mark (main read it).
_P_MARKED = ["mysql -u root -p[REDACTED] db", 'mysql -u root "-p[REDACTED]" db']


@pytest.mark.parametrize("text", _P_MARKED)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_p_value_the_preprocessor_marked_is_a_mark(name, text):
    assert _spans(text, _SETS[name]) == []
    assert failing_shapes(text, _SETS[name], redact_spans) == []
