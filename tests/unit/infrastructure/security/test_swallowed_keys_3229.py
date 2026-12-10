"""#3229: a value run does not stop at a separator, so it can swallow the
next secret's key (``db_password=abc,password: hunter2`` covers
``abc,password:``), and no masked round reads a key inside a span. One view
of the text is read too: each span's part before the last trigger in it is
blanked (``secret_patterns._swallowed``), and what that view reads is merged
into main's result afterwards, never fed back into a round.

Main's reading is ``secret_patterns._find``, 54376f4aa's code unchanged
(``_main``; the reference tests pin it span for span): P1 never less than it, P2 swallowed secrets read,
P3 idempotency on both real replace shapes, P4 exempt neighbours add
nothing, the raw reading's types stand, and P5 one extra read at most."""

from __future__ import annotations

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

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}
_SEEDS = (1, 2, 3)


@pytest.fixture(scope="module")
def sanitizer() -> DataSanitizer:
    return DataSanitizer()


def _covered(spans, text: str) -> set:
    """The positions ``spans`` cover, each span inside ``text``, in order,
    apart: a position set alone misses a span at -1 or past the end."""
    assert all(0 <= s.start < s.end <= len(text) for s in spans)
    assert all(a.end <= b.start for a, b in zip(spans, spans[1:]))
    return {i for s in spans for i in range(s.start, s.end)}


def _main(texts: list, patterns, monkeypatch) -> list:
    """Main's spans of each text: this tree's reading without the view."""
    return [secret_patterns._find(text, patterns, 0) for text in texts]


# --- the swallowing corpus: keys glued after values by any glue ---------------

_KEYS = ["password", "db_password", "token", "secret", "api_key", "PGPASSWORD", "pwd",
         "failed_password", "password2", "old_password", "Authorization",
         "AWS_SECRET_ACCESS_KEY", "aws_secret_access_key"]  # fmt: skip
_SEPS = ["=", ": ", ":", " = ", '": ', "=>", " ", "= ", '="', ': "']
_ATOMS = ["no", "yes", "true", "null", "0", "1234", "${X}", "<pw>", "{{", "${{", "$(cat",
          "/x)", "}}", "way", "out", "hunter2", "S3cret!", "***", "?", "n/a", "3306",
          "/home/app", "ns/name", ":pwd", "%s", "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
          "postgres://u:pw9x@db/x", "redis://:hunter2pw@cache:6379", "10.0.0.5",
          "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefghij", "mysql", "-phunter2", '-p"',
          "-p", "[REDACTED:password]", "<PASSWORD_ab12cd34>", "abc", "x1", "Bearer",
          "a b", "AKIAABCDEFGHIJKLMNOP", "xoxb-1234-5678-abcdef", "-abcdef)",
          "-----BEGIN PRIVATE KEY-----", "defghijklmnopqrstuvwxyz012345", "\u0130",
          "\u017fecret"]  # fmt: skip
_GLUE = ["", " ", " ", " ", '"', "'", '"', ",", ",", ";", ";", "&", "|", ".", ")", "}",
         "]", "\n", '\\"', "\\n", "\\t", "\\r", ": ", "=", "`", "!", "{", "[", "(", "?",
         "+", "/", "@", "\\n@"]  # fmt: skip
_PRE = ["", "", "", "mysql -u root ", '{"', "- ", "export ", "--", "10.0.0.5", '{"cmd": "',
        '{"log":"', 'sh -c "']  # fmt: skip


def _swallowing(seed: int, n: int = 700) -> list:
    """Keys, separators and values, each glued to the next by any glue (the
    design critique's fuzz)."""
    rng, out = random.Random(f"3229-swallowing-{seed}"), []
    for _ in range(n):
        parts = []
        for _ in range(rng.randint(1, 4)):
            parts.append(rng.choice(_PRE) + rng.choice(_KEYS) + rng.choice(_SEPS))
            for _ in range(rng.randint(1, 5)):
                parts.append(rng.choice(_GLUE) + rng.choice(_ATOMS))
            parts.append(rng.choice(_GLUE) + rng.choice(_GLUE))
        out.append("".join(parts))
    return out


def _texts(seed: int) -> list:
    return _corpus(seed) + _swallowing(seed)


# --- P1: never less than main ------------------------------------------------


@pytest.mark.parametrize("seed", _SEEDS)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_every_character_main_covers_stays_covered(name, seed, monkeypatch):
    patterns, texts = _SETS[name], _texts(seed)
    lost, added = [], 0
    for text, main in zip(texts, _main(texts, patterns, monkeypatch)):
        old, new = _covered(main, text), _covered(
            find_redaction_spans(text, patterns), text
        )
        if old - new:
            lost.append(text)
        added += bool(new - old)
    assert lost == []
    # The view reads something in each corpus (25 texts in seed 2 since an
    # opened string's rest is read without it, #3272).
    assert added > 20


# --- P2: a swallowed secret is read ------------------------------------------

#: Every glue the design critique found the boundary set misses, and that set.
_GLUES = [",", ";", "&", "|", "=", "?", "+", "/", ":", ")", "}", "]", "(", '"', "'",
          "%20", "\\x20", '\\"', "<br>", ">", "#", "!", "@", "`", "*", "~", "^", "$",
          "%", "{", "[", "\\n", "\\t", "\\r"]  # fmt: skip

#: (text, the secret the view must cover: its last occurrence).
SWALLOWED = [
    *[(f"db_password=abc{glue}password: hunter2 ok", "hunter2") for glue in _GLUES],
    ('"failed_password" => "false"10.0.0.5failed_password: x y', "x"),
    # The view is the whole text: a value on the next line is still read.
    ("db_password=abc,password=\nhunter2", "hunter2"),
    ("token=abc;token: bcd;token: cde;token: hunter2 ok", "hunter2"),
    # A key a character or two into its span: the stand-in takes the outer
    # key's separator too (#3229's own row 3).
    ("token=x1;token: hunter2 ok", "hunter2"),
    ("db_password=ab,password: hunter2 ok", "hunter2"),
    # A key glued by a word character back to its span's start, the span the
    # outer key's whole value run: its separator is blanked (#3311).
    ("db_password=abc.password: hunter2 ok", "hunter2"),
    ("db_password=abc_password: hunter2 ok", "hunter2"),
    ("db_password=abc-password: hunter2 ok", "hunter2"),
    ("db_password=abc1password: hunter2 ok", "hunter2"),
    ("pwd=a;pwd: zz ok", "zz"),
    ("token=;token: zz ok", "zz"),
    # An escape or a percent-encoded byte before the key is a boundary, as
    # ``,`` is: ``\n`` does not glue its ``n`` to ``password``.
    *[
        (f"password=a{glue}password: 4821", "4821")
        for glue in ("\\n", "\\t", "\\r", "\\\\n", "%0A", "%2C", ",")
    ],
    ('{"log":"x password=a\\npassword: 4821"}', "4821"),
    # Case-folding letters: `İ` lower-cases to two characters.
    *[
        (f"user={c}lker db_password=abc,password: hunter2 ok", "hunter2")
        for c in ("\u0130", "\u0131", "\u017f", "\u212a")
    ],
]


def _holds(text: str, secret: str, spans) -> bool:
    at = text.rindex(secret)
    return set(range(at, at + len(secret))) <= _covered(spans, text)


@pytest.mark.parametrize("text,secret", SWALLOWED)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_swallowed_secret_is_read(name, text, secret, monkeypatch):
    patterns = _SETS[name]
    [main] = _main([text], patterns, monkeypatch)
    assert not _holds(text, secret, main)  # main left it in clear
    assert _holds(text, secret, find_redaction_spans(text, patterns))


#: A URL glued after another's host, by an escaped newline or a quote: since
#: #3303 a URL span ends at its last ``@``, so no host swallows the next
#: scheme, and each password is read without the view.
GLUED_AFTER_A_HOST = [
    (
        '{"log":"redis://:hunter2pw@cache:6379\\nAuthorization='
        'redis://:hunter2pw@cache:6379"}',
        "hunter2pw",
    ),
    ('redis://:pw1@cache:6379"redis://:hunter2@cache:6379', "hunter2"),
]


@pytest.mark.parametrize("text,secret", GLUED_AFTER_A_HOST)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_url_glued_after_a_host_is_read_without_the_view(
    name, text, secret, monkeypatch
):
    [main] = _main([text], _SETS[name], monkeypatch)
    assert _holds(text, secret, main)


def test_a_secret_after_an_exempt_quoted_value_stays_read():
    """#3231's interaction: the exempt ``"no way"`` is no run here, and the
    next key's secret stays read."""
    text = 'password="no way",db_password= hunter2'
    assert _holds(text, "hunter2", find_redaction_spans(text, SECRET_PATTERNS))


#: The review of #3246: texts on which a bare ``XX…X`` blank was read as a
#: secret (an AWS key's shape, with its key name) and lost a character main
#: covers, or redacted the key name.
_REVIEWED = [
    'AWS_SECRET_ACCESS_KEY=\\"-abcdef)xoxb-1234-5678-abcdef -----BEGIN PRIVATE KEY\\"',
    'AWS_SECRET_ACCESS_KEY\\":defghijklmnopqrstuvwxyz012345/-----BEGIN PRIVATE KEY-----'
    "\\n@",
    "AWS_SECRET_ACCESS_KEY=a1b2c3d4e5f6g7h8i9j0,k1l2m3n4o5p6q7r8s9t0,token: hunter2 ok",
    "AWS_SECRET_ACCESS_KEY=https://ci.example.com/artifacts/build/release/latest/k8s/"
    "manifest.yaml",
]


#: Delta 2 of #3246: the view's spans, fed back into main's rounds, changed
#: what its decoded reading read and left ``\thunter2`` in clear.
_FED_BACK = [
    'password=a,password = SECRET_KEY=\\" \\"\\thunter2',
    'password=abcd,password = SECRET_KEY=\\" \\"\\thunter2',
    '-+AWS_SECRET_ACCESS_KEY=\\": \\"1\\txoxb-:hunter2',
]


@pytest.mark.parametrize("text", _FED_BACK)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_the_view_never_changes_what_main_reads(name, text, monkeypatch):
    patterns = _SETS[name]
    [main] = _main([text], patterns, monkeypatch)
    assert _covered(main, text) <= _covered(find_redaction_spans(text, patterns), text)
    assert _holds(text, "hunter2", find_redaction_spans(text, patterns))


@pytest.mark.parametrize("text", _REVIEWED)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_nothing_is_read_from_the_stand_in(name, text, monkeypatch):
    """Main's coverage, or more, never the key name."""
    patterns = _SETS[name]
    main = _covered(_main([text], patterns, monkeypatch)[0], text)
    new = _covered(find_redaction_spans(text, patterns), text)
    key = range(text.index("AWS"), text.index("AWS") + len("AWS_SECRET_ACCESS_KEY"))
    assert main <= new
    assert not (new - main) & set(key)


# --- P3: a second pass changes nothing ---------------------------------------


def test_a_second_pass_changes_nothing_on_either_replace_shape(sanitizer):
    """The sanitizer's keyed ``<TYPE_digest>`` (``redaction.py``) and the
    knowledge marker ``[REDACTED:type]`` (``preparation.py``)."""
    changed = []
    texts = [t for seed in _SEEDS for t in _swallowing(seed)] + _corpus(1)
    # A view span glued to one of main's (a lone closing quote) joins it.
    glued = [
        'mysql --password=\\"")api_key="-)x\\": \\"ab1|api_key=" PGPASSWORD:S3cret! '
    ]
    for text in texts + glued + [t for t, _ in SWALLOWED]:
        for path in (
            lambda x: sanitizer.apply_regex_redaction(x, {}),
            lambda x: redact_sensitive_content(x)[0],
        ):
            once = path(text)
            if path(once) != once:
                changed.append(text)
    assert changed == []


# --- P4: an exempt neighbour adds nothing ------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "db_password=abc,password: <DB_PASS>",
        "db_password=abc,failed_password: 3",
        "db_password=abc,password: ${PW} ok",
    ],
)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_an_exempt_value_after_a_swallowed_key_adds_nothing(name, text, monkeypatch):
    patterns = _SETS[name]
    assert (
        find_redaction_spans(text, patterns) == _main([text], patterns, monkeypatch)[0]
    )


# --- types: the raw reading's stand ------------------------------------------


@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_raw_span_keeps_its_type(name, monkeypatch):
    """A span holding a raw span is typed as the first it holds. Without
    ``_typed_as`` on the view's spans some are retyped (the positive
    control)."""

    def retyped() -> list:
        found = []
        for text in _texts(1):
            raw = secret_patterns._read(text, patterns, [], set())
            for span in find_redaction_spans(text, patterns):
                held = [r for r in raw if r.start < span.end and span.start < r.end]
                if held and held[0].entity_type != span.entity_type:
                    found.append(text)
        return found

    patterns = _SETS[name]
    assert retyped() == []
    monkeypatch.setattr(secret_patterns, "_typed_as", lambda spans, raw: spans)
    assert retyped() != []


# --- P5: one view per text ---------------------------------------------------


@pytest.mark.parametrize(
    "text,reads",
    [
        ("password=hunter2 a,b,c;d|e", 1),  # no trigger inside a span
        ("2024-01-01 INFO served in 12ms status=200", 1),  # no span
        ("db_password=abc.password: hunter2 ok", 2),  # a word-joined key (#3311)
        ("db_password=abc,password: hunter2 ok", 2),
        ("password=abc" + ",token: abc" * 500, 2),  # a glued chain
        ("password=" + "token:x," * 500 + " ok", 2),  # keyed cells in one value
        ("pwd=pwd:x\n" * 500, 2),  # a key starting each line's value: one read (#3311)
    ],
)
def test_a_text_is_read_again_once_at_most(text, reads, monkeypatch):
    calls = []
    read = secret_patterns._read

    def counted(*args):
        calls.append(args[0])
        return read(*args)

    monkeypatch.setattr(secret_patterns, "_read", counted)
    find_redaction_spans(text, SANITIZER_PATTERNS)
    assert len(calls) == reads
    # The second view (#3311) reads lines of the text, ``_BETWEEN`` between.
    joins = len(secret_patterns._BETWEEN) * text.count("\n")
    assert all(len(view) <= len(text) + joins for view in calls)


# --- the read budget charges the view -----------------------------------------


def test_a_text_that_takes_the_view_is_charged_three_times(monkeypatch):
    """``read_units`` counts a text three times when it can take the view, at
    each level: the view and the second view (#3311) read it again. Every
    text that takes one in the corpora is charged so."""
    text = "db_password=abc,password: hunter2 ok"
    assert secret_patterns.read_units(text) == 3 * len(text)
    # One key trigger, or overlapping ones, or addresses: as on main.
    for one in ("password=hunter2 a", "Proxy-Authorization: Basic dXNlcjpwYXNz",
                "host 10.0.0.5 and 10.0.0.6"):  # fmt: skip
        assert secret_patterns.read_units(one) == len(one)
    viewed = []
    read = secret_patterns._read

    def recording(view, *args):
        viewed.append(view)
        return read(view, *args)

    monkeypatch.setattr(secret_patterns, "_read", recording)
    undercharged, taken = [], 0
    for text in _texts(1):
        viewed.clear()
        find_redaction_spans(text, SANITIZER_PATTERNS)
        if any(len(v) == len(text) and v != text for v in viewed):
            taken += 1
            if secret_patterns.read_units(text) < 3 * len(text):
                undercharged.append(text)
    assert taken > 50
    assert undercharged == []
