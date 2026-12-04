"""#3231: a quoted value whose first word alone has an exemption's shape (a
status word, a reference, a count or port, a k8s ref, a path) was exempt
whole: the run arm of ``_not_the_whole_value`` ends at the first blank, so
``{"password": "no way out"}`` stayed in clear.

Main's reading is unchanged. One pass (``secret_patterns._first_words``)
reads each such value again with its first character written ``!``, at each
decoded level too, and what it reads past the first word is joined once,
after ``c2324f74``'s result, never fed into a round. Main's reading here is
that result in this tree (``_main``), pinned against ``c2324f74``'s module
span for span (``test_the_reading_without_the_pass_is_c2324f74s``): P1 never
less than it, its types standing; P2 the issue's rows and every class the
pass adds are read; P3 every exemption the critique named stays; P4 a second
pass changes nothing; and the pass is never fed into a round."""

from __future__ import annotations

import hashlib
import json
import random

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.redaction import DataSanitizer
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
)
from faultmaven.modules.knowledge.domain.services.preparation import (
    redact_sensitive_content,
)
from tests.unit.infrastructure.security.test_decoded_reading_3212 import _corpus
from tests.unit.infrastructure.security.test_decoded_swallowed_keys_3229 import (
    _escaped,
)
from tests.unit.infrastructure.security.test_swallowed_keys_3229 import _swallowing

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}
_SEEDS = (1, 2)


@pytest.fixture(scope="module")
def sanitizer() -> DataSanitizer:
    return DataSanitizer()


def _spans(text: str, patterns) -> list:
    """``find_redaction_spans``, each span inside ``text``, in order, apart."""
    spans = find_redaction_spans(text, patterns)
    assert all(0 <= s.start < s.end <= len(text) for s in spans)
    assert all(a.end <= b.start for a, b in zip(spans, spans[1:]))
    return spans


def _covered(spans) -> set:
    return {i for s in spans for i in range(s.start, s.end)}


def _main(text: str, patterns) -> list:
    """The reading of ``c2324f74``: this tree without the first-word pass."""
    spans = secret_patterns._swallowed(
        text, patterns, secret_patterns._find(text, patterns, 0)
    )
    with secret_patterns.decoding_kept():
        decoded = secret_patterns._swallowed_decoded(text, patterns, 0)
        return secret_patterns._joined(text, patterns, spans, decoded)


def _nest(text: str, depth: int) -> str:
    """``text`` as a JSON log line's ``log`` value, ``depth`` levels deep."""
    for _ in range(depth):
        text = json.dumps({"log": text})
    return text


# --- the corpus: quoted values after every key form, raw and escaped ---------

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
        out += [text, json.dumps(text)[1:-1], json.dumps(json.dumps(text))[1:-1]]
        out += [_nest(text, 1), _nest(text, 2)]
    return out


def _texts(seed: int) -> list:
    return (
        _quoted(seed)
        + _corpus(seed)[::3]
        + _swallowing(seed, 150)
        + _escaped(seed, 100)
    )


# --- the refactor: without the pass, c2324f74's reading ----------------------

#: SHA-256 of every span (start, end, type) over ``_texts(1)``, captured by
#: running ``c2324f74``'s module (its ``find_redaction_spans``), never typed.
_ON_C2324F74 = {
    "secret": "adaf247cbd47e2823f3d57764bfdfa39092debdd4cbe30085bff7d0006882596",
    "sanitizer": "b5d8ddbd031269ef722adc6f38f1b7520fbb5ec760f2dc9db3c7f358400199b0",
}


def _digest(rows) -> str:
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


@pytest.mark.parametrize("name", sorted(_SETS))
def test_the_reading_without_the_pass_is_c2324f74s(name):
    """Main's reading is ``c2324f74``'s, span for span: the pass fed into
    one of its rounds (the raw reading's, the decoded reading's) changes it
    here."""
    patterns = _SETS[name]
    spans = [
        [(s.start, s.end, s.entity_type) for s in _main(t, patterns)] for t in _texts(1)
    ]
    assert _digest(spans) == _ON_C2324F74[name]


# --- P1: never less than c2324f74, its types standing -------------------------


@pytest.mark.parametrize("seed", _SEEDS)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_every_character_c2324f74_covers_stays_covered(name, seed):
    """And a span holding one of its spans keeps the first one's type, and
    the result is main's joined with the pass's, once, after it."""
    patterns = _SETS[name]
    lost, retyped, added = [], [], 0
    for text in _texts(seed):
        main, new = _main(text, patterns), _spans(text, patterns)
        if _covered(main) - _covered(new):
            lost.append(text)
        added += bool(_covered(new) - _covered(main))
        for span in new:
            held = [m for m in main if span.start <= m.start and m.end <= span.end]
            if held and held[0].entity_type != span.entity_type:
                retyped.append(text)
        raw = secret_patterns._find(text, patterns, 0)
        first = secret_patterns._first_words(text, patterns, 0, raw)
        assert new == secret_patterns._joined(text, patterns, main, first), text
    assert lost == []
    assert retyped == []
    assert added >= 10  # the pass reads something in each corpus


#: Fed into the raw reading's rounds, the pass's span types a span holding
#: main's ``hunter2`` (a password) or a GitHub token as a token; fed into the
#: decoded reading's, a value read 2 deep loses the tail one placeholder covers.
_FED_BACK = [
    ('token: "no way password=hunter2 x"', [(8, 33, "PASSWORD")]),
    (
        'token: "no way ghp_abcdefghijklmnopqrstuvwxyz0123456789 x"',
        [(8, 57, "GITHUB_TOKEN")],
    ),
    (_nest('DB_PASSWORD="true way"', 2), [(33, 54, "PASSWORD")]),
    (_nest('token="${X}, way"', 2), [(27, 49, "TOKEN")]),
]


@pytest.mark.parametrize("text,spans", _FED_BACK)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_the_pass_is_never_fed_into_a_round(name, text, spans):
    found = _spans(text, _SETS[name])
    assert [(s.start, s.end, s.entity_type) for s in found] == spans


# --- P2: a value exempt by its first word alone is read ----------------------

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
    ('password: "no way out".', '"no way out".'),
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
    # Quoted status prose: the stated new class.
    ('password: "not provided"', "not provided"),
    ('password: "changed 2 days ago"', "changed 2 days ago"),
    # Every blank the run arm stops at.
    *[(f'password: "no{b}way out"', f"no{b}way out") for b in _BLANKS],
    # A quote closed inside a value run, and decoded levels 1 and 2.
    ('{"log": "password: \'no way out\'"}', "'no way out'\"}"),
    (_nest('{"password": "no way out"}', 1), "no way out"),
    (_nest('{"password": "no way out"}', 2), "no way out"),
]


@pytest.mark.parametrize("text,value", READ)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_value_exempt_by_its_first_word_is_read(name, text, value):
    patterns = _SETS[name]
    at = text.index(value)
    assert not _covered(_main(text, patterns)) & set(range(at, at + len(value)))
    spans = _spans(text, patterns)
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
    patterns, at = _SETS[name], text.index(secret)
    held = set(range(at, at + len(secret)))
    assert not _covered(_main(text, patterns)) >= held
    assert _covered(_spans(text, patterns)) >= held


def test_a_set_of_shapes_alone_takes_no_pass(monkeypatch):
    """The runbook gate's set names no value, so the pass never reads."""
    shapes = tuple(p for p in SECRET_PATTERNS if not p.names_a_value)
    monkeypatch.setattr(secret_patterns, "_FIRST_WORD", None)  # read: it raises
    for text in ('{"password": "no way out"}', _nest('{"token": "yes it is"}', 2)):
        assert secret_patterns._first_words(text, shapes, 0, []) == []


# --- P3: what is exempt whole stays exempt -----------------------------------

EXEMPT = [
    # Quoted spaced references, the closer glued to the closing quote.
    'password: "${{ secrets.X }}"',
    'token: "{{ .Values.auth.token }}"',
    "password: '{{ db_password }}'",
    'password: "$(vault read secret/x)"',
    # Closed quoted placeholders followed by punctuation.
    'password="true".',
    'password: "<your-password>".',
    """echo "password='${DB_PASS}'" """,
    # Whole quoted values, and unquoted status words and counts.
    'password: "${DB_PASS}"',
    'failed_password: "0"',
    'password: "null"',
    'password: "true"',
    'password: "<your password here>"',
    "password: no",
    "failed_password: 3",
    # What a pass wrote, alone or first: a second pass reads it as main does.
    'password: "<PASSWORD_ab12cd34>"',
    'password: "[REDACTED:password]"',
    'password: "<XXXXXXXX>"',
    'password: "<PASSWORD_ab12cd34> rest"',
    'password: "<pw> rest"',
    'password: "[REDACTED:password] x"',
    # No secret key, an unterminated quote, a quote an escape keeps open.
    'msg: "no way out"',
    'password: "no way out',
    'secret: "? x\\"y',
    # A whole exemption, then blanks or punctuation.
    'password: "no "',
    'password: "no ,"',
    # A spaced expression paired with its closer, quotes nested inside it.
    'export PGPASSWORD="$(kubectl get secret db -o jsonpath="{.data.password}"'
    ' | base64 -d)"',
    'password: "{{ a | default(\\"x\\") }}"',
    'password: "$(cat "$FILE")"',
    'mysql -p"$(vault read \\"x\\")" db',
    # Read by main already: the MySQL family's quoted arguments.
    "mysql -u root -p'no way out' db",
    'mysqldump -p"yes it is" db',
]


@pytest.mark.parametrize("text", EXEMPT)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_what_is_exempt_whole_reads_as_c2324f74(name, text):
    patterns = _SETS[name]
    assert _spans(text, patterns) == _main(text, patterns)


# --- P4: a second pass changes nothing ---------------------------------------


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
    for text in _quoted(1) + [t for t, _ in READ + SWALLOWED] + EXEMPT + _STABLE:
        for path in (
            lambda x: sanitizer.apply_regex_redaction(x, {}),
            lambda x: redact_sensitive_content(x)[0],
        ):
            once = path(text)
            if path(once) != once:
                changed.append(text)
    assert changed == []
