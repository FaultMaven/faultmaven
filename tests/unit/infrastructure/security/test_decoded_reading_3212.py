"""#3212: the decoded reading. Where a text holds a JSON-escaped quote, each
JSON string literal holding an escaped quote is decoded and read by the same
grammar, its spans mapped back to the raw text and settled with the raw
reading's. The raw reading (``secret_patterns._read``, main's) is unchanged,
so these tests compare against it in this tree: P1 never less than it, P2
nested secrets read, P3 mapped spans on escape boundaries, P4 idempotency on
both real replace shapes, and ``may_match`` clearing only texts with no
span."""

from __future__ import annotations

import json
import random
import re

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.redaction import DataSanitizer
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    may_match,
)
from faultmaven.modules.knowledge.domain.services.preparation import (
    redact_sensitive_content,
)
from tests.unit.infrastructure.security.test_secret_patterns_1980 import (
    _JWT,
    _SK,
    NEGATIVE,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]

BS = "\\"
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


def _raw(text: str, patterns) -> list:
    """Main's reading: the raw reading alone, in this tree."""
    return secret_patterns._read(text, patterns, [], set())


def _nest(obj, depth: int, **dumps) -> str:
    """``obj`` as JSON, then held as a string ``depth`` times, as a container
    log writes a JSON line."""
    text = json.dumps(obj, **dumps)
    for _ in range(depth):
        text = json.dumps({"log": text})
    return text


# --- the corpora: glued, plain and realistic nested --------------------------

_KEYS = ["password", "db_password", "failed_password", "token", "api_key", "secretId",
         "password2", "pwd", "secret", "Authorization", "user", "token_type",
         "client_secret", "PGPASSWORD"]  # fmt: skip
_QUOTES = ['"', "'", BS + '"', BS + "'", BS * 3 + '"', BS * 2 + '"', "`", ""]
_SEPARATORS = [": ", ":", "=", " = ", " => ", ":\n    ", ": |\n    "]
_SECRETS = ["hunter2", "a b", "hun" + BS * 3 + '"ter2', "C:" + BS + "x" + BS, "x" + BS,
            "a`b", _SK, _JWT, "S3cr3t!x"]  # fmt: skip
_OTHERS = ["${DB_PASS}", "<DB_PASS>", "null", "0", "520", "12345", "false", "",
           "10.0.0.5", "Bearer abc123def456ghi789", "?", "********", "<PASSWORD_ab12>",
           "[REDACTED:password]", "Abc", "/x"]  # fmt: skip
_TAILS = ["", " ", ",", ", ", "}", '}"}', BS + "n", "\n", ".", "`", "` then", ";", ")",
          BS + '"', '"', BS + "n  ", " x", "10.0.0.5", ",{", BS + '",', BS + '""',
          BS + '"}', BS + '""' + ",", BS + "t"]  # fmt: skip
_PREFIXES = ["", "", '{"log":"', "msg=", '{"msg":"x ', BS + "n", 'echo "', "export "]


def _glued(seed: int, n: int = 600) -> list:
    """Keys, key and value quotes, separators, values and tails glued 1 to 3
    at a time, behind a prefix that may open a JSON string (the design
    critique's glued fuzz and the strict glue fuzz, together)."""
    rng, out = random.Random(f"3212-glued-{seed}"), []
    for _ in range(n):
        prefix = rng.choice(_PREFIXES)
        text = prefix + ("{" if rng.random() < 0.3 else "")
        for _ in range(rng.randint(1, 3)):
            kq, vq = rng.choice(_QUOTES), rng.choice(_QUOTES)
            text += kq + rng.choice(_KEYS) + kq + rng.choice(_SEPARATORS) + vq
            text += rng.choice(_SECRETS + _OTHERS)
            text += (vq if rng.random() < 0.85 else "") + rng.choice(_TAILS)
        out.append(text + ('"}' if prefix.startswith("{") else ""))
    return out


_COMPACT = {"separators": (",", ":")}
_OTHER_VALUES = ["bob", True, None, 3, "a b", [1, 2]]


def _render(obj: dict, rng: random.Random) -> str:
    """``obj`` as JSON (default, compact or indented), a Python repr, logfmt
    (values quoted or bare), YAML-like lines or dotenv."""
    style = rng.randrange(6)
    if style == 0:
        return json.dumps(obj, **rng.choice([{}, _COMPACT, {"indent": 2}]))
    if style == 1:
        return repr(obj)
    if style == 2:
        return " ".join(f"{k}={json.dumps(v)}" for k, v in obj.items())
    if style == 3:
        return " ".join(f"{k}={v}" for k, v in obj.items())
    if style == 4:
        return "\n".join(f"{k}: {json.dumps(v)}" for k, v in obj.items())
    return "\n".join(f'{k.upper()}="{v}"' for k, v in obj.items())


def _plain(seed: int, n: int = 400) -> list:
    """A secret that starts with what an exemption reads whole, then a mark,
    then more, under a secret key, rendered one level deep at most."""
    rng, out = random.Random(f"3212-plain-{seed}"), []
    shapes = ["no", "true", "null", "${X}", "<a>", "?", "$1", "****", "1234", "/x",
              "ns/nm", "expired", "hun"]  # fmt: skip
    marks = ['"', "'", "`", ",", ".", "}", ";", "", BS + "n", " ", BS]
    for _ in range(n):
        obj: dict = {}
        for _ in range(rng.randint(1, 3)):
            if rng.random() < 0.6:
                value = rng.choice(shapes) + rng.choice(marks)
                obj[rng.choice(_KEYS[:9])] = value + rng.choice([" way", "ter2", ""])
            else:
                obj[rng.choice(["user", "msg", "n"])] = rng.choice(_OTHER_VALUES)
        text = _render(obj, rng)
        out.append(json.dumps({"log": text}) if rng.random() < 0.5 else text)
    return out


def _nested(seed: int, n: int = 400) -> list:
    """Realistic output: a rendered object held 1 to 3 times in a JSON log
    line, a JSON string or a logfmt field."""
    rng, out = random.Random(f"3212-nested-{seed}"), []
    secrets = ["hunter2", "correct horse battery", 'hun"ter2', "C:\\x\\y", "a`b", _SK]
    keys = ["password", "token", "api_key", "secretId", "client_secret", "user", "msg"]
    for _ in range(n):
        obj = {}
        for key in rng.choices(keys, k=3):
            pool = _OTHER_VALUES + ([] if key in ("user", "msg") else secrets)
            obj[key] = rng.choice(pool)
        text = _render(obj, rng)
        for _ in range(rng.randint(1, 3)):
            wrap = rng.randrange(3)
            if wrap == 0:
                text = json.dumps({"log": text, "stream": "stdout"})
            else:
                text = ("ts=1 msg=" if wrap == 1 else "") + json.dumps(text)
        out.append(text)
    return out


def _escaped_negatives() -> list:
    """Every negative line escaped once and twice, and held in a JSON string
    at depths 1 and 2."""
    return [
        form
        for line in NEGATIVE
        for form in (
            json.dumps(line)[1:-1],
            json.dumps(json.dumps(line))[1:-1],
            json.dumps({"log": line}),
            json.dumps({"log": json.dumps({"msg": line})}),
        )
    ]


def _corpus(seed: int) -> list:
    return _glued(seed) + _plain(seed) + _nested(seed)


# --- P1: never less than main ------------------------------------------------


@pytest.mark.parametrize("seed", _SEEDS)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_every_character_the_raw_reading_covers_stays_covered(name, seed):
    patterns = _SETS[name]
    lost, added = [], 0
    for text in _corpus(seed) + (_escaped_negatives() if seed == 1 else []):
        main = _covered(_raw(text, patterns), text)
        new = _covered(find_redaction_spans(text, patterns), text)
        if main - new:
            lost.append(text)
        added += bool(new - main)
    assert lost == []
    assert added > 50  # the decoded reading reads something in each corpus


def test_a_text_without_an_escaped_quote_is_read_raw():
    """No ``\\"``, no decoded reading: main's spans exactly."""
    texts = [t for seed in _SEEDS for t in _corpus(seed) if BS + '"' not in t]
    assert len(texts) > 500
    for patterns in _SETS.values():
        for text in texts:
            assert find_redaction_spans(text, patterns) == _raw(text, patterns)


# --- P2: nested secrets are read ---------------------------------------------

#: (text, each secret the decoded reading must cover whole).
NESTED = [
    ('{"log":"{\\"password\\":\\"correct horse\\"}"}', ["correct horse"]),
    ('{"msg":"login user=bob password=\\"correct horse\\""}', ["correct horse"]),
    ('{"args":["--password=\\"Abc\\"","S3cr3tQ"]}', ["Abc", "S3cr3tQ"]),
    # `\u002f`, which the URL shapes do not read raw (#3291 reads `\/`).
    ('{\\"url\\":\\"redis:\\u002f\\u002fbob:hunter2pw@db\\"}', ["bob:hunter2pw"]),
    *[
        (_nest({"password": "correct horse", "user": "bob"}, d), ["correct horse"])
        for d in (1, 2, 3, 4)
    ],
    (_nest({"password": "correct horse"}, 2, indent=2), ["correct horse"]),
    # `\uXXXX` in the key and in the value, `\n` inside a value.
    ('{"log":"{\\"pass\\u0077ord\\":\\"correct horse\\"}"}', ["correct horse"]),
    ('{"log":"{\\"password\\":\\"corr\\u0065ct horse\\"}"}', ["corr\\u0065ct horse"]),
    ('{"log":"password: \\"x\\"\\ntoken: hunter2tok"}', ["hunter2tok"]),
    # A key the raw run swallows: the decoded `\n` ends that run.
    ('{"log":"\\"db_password\\" = abc\\ndb_password = hunter2"}', ["abc", "hunter2"]),
    # A window cut mid-literal: its first line starts inside the literal;
    # cut after the literal's last escape, its first quote closes it; and a
    # line whose first quote is escaped may still open a literal later.
    ('password\\":\\"hunter2\\"}","stream":"stdout"}', ["hunter2"]),
    ('}"}, {"log":"{\\"token\\":\\"t0ken-v4lue\\"}"}', ["t0ken-v4lue"]),
    ('grep \\"user\\" log; echo "{\\"password\\":\\"p w\\"}"', ["p w"]),
    # A cut window inverts no other line: each line starts again.
    (
        'x\\"}","a":"b"}\n{"log":"{\\"token\\":\\"t0ken-v4lue\\"}"}',
        ["t0ken-v4lue"],
    ),
    ('{"x": "[\\"mysql\\", \\"-pS3cret\\"]"}', ["S3cret"]),
]


@pytest.mark.parametrize("text,secrets", NESTED)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_nested_secret_is_read(name, text, secrets):
    covered = _covered(find_redaction_spans(text, _SETS[name]), text)
    for secret in secrets:
        at = text.index(secret)
        assert set(range(at, at + len(secret))) <= covered, secret


def test_main_left_the_nested_secrets_in_clear():
    """The reason for the pass: main's reading leaves each of these in clear."""
    for text, secrets in NESTED[:1] + NESTED[3:9]:
        main = _covered(_raw(text, SANITIZER_PATTERNS), text)
        at = text.index(secrets[0])
        assert not set(range(at, at + len(secrets[0]))) <= main, text


@pytest.mark.parametrize(
    "text",
    [
        '{"log":"{\\"password\\":\\"<DB_PASS>\\"}"}',
        '{"log":"{\\"password\\":\\"${DB_PASS}\\",\\"token\\":null}"}',
        '{"log":"{\\"failed_password\\":520}"}',
        # An undefined escape, a short `\u`, a lone surrogate: kept raw.
        '{"log":"{\\"msg\\":\\"C:\\x \\u12 \\ud800 done\\"}"}',
    ],
)
def test_a_decoded_value_an_exemption_covers_is_not_read(text):
    assert find_redaction_spans(text, SANITIZER_PATTERNS) == []


def test_a_raw_type_stands_when_a_decoded_span_takes_it_in():
    """A value the raw reading typed keeps its type, so its placeholder:
    the decoded span over this API key (``\\\"sk-…\\\"10.0.0.5``) is a
    token's, the raw one an API key's."""
    text = '\\"token\\": \\\\\\"' + _SK + '\\\\\\"10.0.0.5'
    [span] = find_redaction_spans(text, SANITIZER_PATTERNS)
    assert text[span.start : span.end].count(_SK) == 1
    assert span.entity_type == "API_KEY"
    for patterns in _SETS.values():
        for text in _corpus(1):
            raw = _raw(text, patterns)
            for span in find_redaction_spans(text, patterns):
                held = [r for r in raw if span.start <= r.start < span.end]
                assert not held or span.entity_type == held[0].entity_type


def test_a_decoded_chain_past_the_rounds_redacts_its_lines_whole(monkeypatch):
    """The decoded reading on the masked text, while it adds, is capped at
    ``_MAX_MASKED_ROUNDS``: a chain still growing there is redacted line by
    line, whole, as ``_settle`` fails closed. No real text was found to need
    it (a search peaked at three rounds), so the chain is built: each round
    adds one more span."""
    text = 'token=\\"x\\" ' + "a " * 30 + "\nnext line"
    calls = []

    def chain(view, patterns, level):
        calls.append(level)
        at = 12 + 2 * len(calls)
        return [(at, -(at + 1), len(patterns), "TOKEN", True)]

    monkeypatch.setattr(secret_patterns, "_decoded_candidates", chain)
    spans = find_redaction_spans(text, SANITIZER_PATTERNS)
    assert calls == [0] * secret_patterns._MAX_MASKED_ROUNDS
    assert [(s.start, s.end) for s in spans] == [(0, text.index("\n"))]


def test_a_chain_adding_two_spans_a_round_past_the_rounds_is_redacted(monkeypatch):
    """The same cap, with two spans added in each round: the spans still
    growing are ordered by their candidates (a ``RedactionSpan`` has no
    order), and every line they touch is redacted whole."""
    text = 'token=\\"x\\" ' + "a " * 30 + "\nnext line " + "b " * 30
    second = text.index("\n") + 12
    calls = []

    def chain(view, patterns, level):
        calls.append(level)
        at = 12 + 2 * len(calls)
        return [
            (second + 2 * len(calls), -(second + 2 * len(calls) + 1), 0, "TOKEN", True),
            (at, -(at + 1), 0, "TOKEN", True),
        ]

    monkeypatch.setattr(secret_patterns, "_decoded_candidates", chain)
    spans = find_redaction_spans(text, SANITIZER_PATTERNS)
    assert calls == [0] * secret_patterns._MAX_MASKED_ROUNDS
    held = {i for s in spans for i in range(s.start, s.end)}
    assert held >= {i for i, c in enumerate(text) if c != "\n"}


def test_past_the_levels_a_text_is_read_raw():
    """``_DECODED_LEVELS`` (4): a secret five levels deep is read as main reads
    it, which is not at all."""
    text = _nest({"password": "correct horse"}, secret_patterns._DECODED_LEVELS + 1)
    assert find_redaction_spans(text, SANITIZER_PATTERNS) == []


# --- P3: mapped spans start and end on escape boundaries ---------------------


def test_the_work_is_linear_in_depth(monkeypatch):
    """A level below the text reads once per round of the text's: a secret
    four levels deep costs one reading per level and round, never 2^depth."""
    calls: dict = {}
    find = secret_patterns._find

    def counted(text, patterns, level, *plain):
        calls[level] = calls.get(level, 0) + 1
        return find(text, patterns, level, *plain)

    monkeypatch.setattr(secret_patterns, "_find", counted)
    text = _nest({"password": "correct horse", "user": "bob"}, 4)
    assert find_redaction_spans(text, SANITIZER_PATTERNS)
    assert calls == {0: 1, 1: 2, 2: 2, 3: 2, 4: 2}


#: A JSON escape; the backslash of an undefined one is text.
_ESCAPE = re.compile(r'\\(?:u[0-9a-fA-F]{4}|["\\/bfnrt])')


@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_mapped_span_starts_and_ends_on_escape_boundaries(name):
    patterns, checked = _SETS[name], 0
    for text in _corpus(1) + [t for t, _ in NESTED]:
        inside = set()
        for start, end in secret_patterns._literals(text):
            for escape in _ESCAPE.finditer(text, start, end):
                inside.update(range(escape.start() + 1, escape.end()))
        for first, negative_last, *_ in secret_patterns._decoded_candidates(
            text, patterns, 0
        ):
            assert first not in inside and -negative_last not in inside, text
            checked += 1
    assert checked > 300


# --- P4: a second pass changes nothing ---------------------------------------


def test_a_second_pass_changes_nothing_on_either_replace_shape(sanitizer):
    """The sanitizer's keyed ``<TYPE_digest>`` (``redaction.py``) and the
    knowledge marker ``[REDACTED:type]`` (``preparation.py``), each on its
    own output, the literals now holding placeholders included."""
    changed = []
    texts = [t for seed in _SEEDS for t in _corpus(seed)] + _escaped_negatives()
    for text in texts + [t for t, _ in NESTED]:
        for path in (
            lambda x: sanitizer.apply_regex_redaction(x, {}),
            lambda x: redact_sensitive_content(x)[0],
        ):
            once = path(text)
            if path(once) != once:
                changed.append(text)
    assert changed == []


# --- may_match clears only a text with no span -------------------------------


@pytest.mark.parametrize("name", sorted(_SETS))
def test_may_match_clears_only_escaped_text_with_no_span(name):
    patterns = _SETS[name]
    texts = _escaped_negatives() + _nested(1) + _glued(1) + [t for t, _ in NESTED]
    cleared = [t for t in texts if not may_match(t, patterns)]
    assert len(cleared) > 100
    assert [t for t in cleared if find_redaction_spans(t, patterns)] == []
    # A decoded literal's trigger counts: `redis:\u002f\u002f` holds none.
    url = NESTED[3][0]
    assert not secret_patterns._may_match_raw(url, patterns)
    assert may_match(url, patterns)


# --- #3355: two decoded values on one line -----------------------------------


def _escaped(text: str, depth: int) -> str:
    """``text`` held as a JSON string body ``depth`` times."""
    for _ in range(depth):
        text = json.dumps(text)[1:-1]
    return text


#: A decoded value cut at a JSON ``\n`` (``;x``) masks ``-p``'s quote: read
#: all at once, ``'correct horse`` was left in clear and ``db'`` taken.
_CUT = "mysql " + BS + '"secret' + BS + '": ;x -p' + "'correct horse" + BS + "ndb'"


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize(
    "depth,spans",
    [(0, [(18, 20), (23, 41)]), (1, [(22, 24), (27, 46)]), (2, [(30, 32), (35, 56)])],
)
def test_a_value_after_a_cut_decoded_value_is_read_whole(name, depth, spans):
    """The ``-p`` value whole, its closing quote clear, at each depth."""
    text = _escaped(_CUT, depth)
    found = find_redaction_spans(text, _SETS[name])
    assert [(s.start, s.end) for s in found] == spans


#: Twenty cut values on one line; then after a decoded-only value, which shifts
#: each one's place on the line by one; then with a third decoded value
#: between ``;x`` and ``-p``.
_PASSWORD = "x " + BS + '"password' + BS + '": ' + BS + '"hunter2abc' + BS + '" '
_THIRD = _CUT.replace(";x -p", ";x " + BS + '"token' + BS + '": zz9 -p')
_MANY = {
    "aligned": " ".join([_CUT] * 20),
    "shifted": _PASSWORD + " ".join([_CUT] * 20),
    "third": " ".join([_THIRD] * 20),
}


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("depth", [0, 1])
@pytest.mark.parametrize("row", sorted(_MANY))
def test_every_value_after_a_cut_decoded_value_on_a_line_is_read(name, depth, row):
    """Every copy's ``correct horse``, however many share the line."""
    text = _escaped(_MANY[row], depth)
    covered = _covered(find_redaction_spans(text, _SETS[name]), text)
    starts = [m.start() for m in re.finditer("correct horse", text)]
    assert len(starts) == 20
    assert [at for at in starts if not set(range(at, at + 13)) <= covered] == []


def _blocked(*values: tuple[str, str]) -> str:
    """``_CUT`` with ``;x`` then each of ``values`` (a key and its value)
    before ``-p``: a blocker apiece the cut value's quote must not mask."""
    keyed = "".join(BS + '"' + key + BS + '": ;' + v + " " for key, v in values)
    return _CUT.replace(";x -p", ";x " + keyed + "-p")


#: Three and four blockers before ``-p``; then one decoded value ahead of
#: three blockers, and ten mixed copies on one line, raw values among them.
_B3 = _blocked(("token", "y"), ("password", "z"))
_B4 = _blocked(("token", "y"), ("password", "z"), ("api_key", "w"))
_RAW = "token=abc123def " + _CUT
_BLOCKED = {
    "four blockers": (" ".join([_B4] * 8), 8),
    "a value, then three blockers": (_PASSWORD + " ".join([_B3] * 8), 8),
    "mixed": (
        " ".join([_CUT, _B3, _THIRD, _RAW, _B4, _CUT, _B3, _B4, _THIRD, _CUT]),
        10,
    ),
}


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize("row", sorted(_BLOCKED))
def test_a_cut_value_is_read_whole_behind_blockers(name, depth, row):
    """Every copy's ``correct horse``: the read cut at a line break is written
    after the blockers' values settle, so it cannot cut ``-p``'s quote."""
    base, copies = _BLOCKED[row]
    text = _escaped(base, depth)
    covered = _covered(find_redaction_spans(text, _SETS[name]), text)
    starts = [m.start() for m in re.finditer("correct horse", text)]
    assert len(starts) == copies
    assert [at for at in starts if not set(range(at, at + 13)) <= covered] == []


#: The seed-6 critique text, where a staged-only reading lost ``\\\",[path]``.
_SEED_6 = (
    "- db_password: =3306:3306'yes" + BS * 6 + "n<PASSWORD_ab12>]" + BS * 3
    + '"sh -c ' + BS * 3 + '"api_key: ' + BS * 3 + '" [REDACTED:password]&str)'
    + BS * 3 + '"]{' + BS * 3 + '"password: ' + BS * 3 + '" 3306:3306['
    + "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefghij $(cat" + BS * 3 + '",[path] }'
)  # fmt: skip


@pytest.mark.parametrize("name", sorted(_SETS))
def test_the_seed_6_text_keeps_its_path_covered(name):
    """Its 11 characters ending in ``[path]`` stay covered."""
    at = _SEED_6.index("[path]") - 5
    covered = _covered(find_redaction_spans(_SEED_6, _SETS[name]), _SEED_6)
    assert set(range(at, at + 11)) <= covered


def _settles_a_round(text: str, patterns, monkeypatch) -> list:
    """The ``_settle`` calls on ``text`` in each decoded round of ``_find``."""
    rounds: list = []
    settle, decode = secret_patterns._settle, secret_patterns._decoded_candidates

    def settled(on, *args):
        if on is text and rounds:
            rounds[-1] += 1
        return settle(on, *args)

    def decoded(view, patterns, level):
        if level == 0:
            rounds.append(0)
        return decode(view, patterns, level)

    monkeypatch.setattr(secret_patterns, "_settle", settled)
    monkeypatch.setattr(secret_patterns, "_decoded_candidates", decoded)
    rest = secret_patterns._without_added(patterns)[1]
    assert secret_patterns._find(text, rest, 0)
    return rounds


@pytest.mark.parametrize("name", sorted(_SETS))
def test_one_decoded_value_a_line_is_read_once(name, monkeypatch):
    """No candidate is cut at a line break: one settle a round that adds."""
    line = '{"log":"token=a,' + BS + '"password' + BS + '": ' + BS + '"b' + BS + '"}'
    text = "\n".join([line] * 3)
    assert _settles_a_round(text, _SETS[name], monkeypatch) == [1, 0]


@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_cut_value_beside_another_settles_after_it(name, monkeypatch):
    """``;x`` settles first, then the cut ``'correct``, still uncovered."""
    assert _settles_a_round(_CUT, _SETS[name], monkeypatch)[0] == 2


@pytest.mark.parametrize(
    "body,late",
    [
        ("'correct", True),
        (BS * 3 + '"correct horse', True),
        ("'x", True),
        (";x", False),
        ("'correct horse'", False),
        (BS + '"hunter2abc' + BS + '"', False),
        ("", False),
    ],
)
def test_a_late_read_opens_with_a_quote_it_never_closes(body, late):
    """Past its backslashes, a quote first and no second of it."""
    text = "mysql " + body + " db"
    candidate = (6, -(6 + len(body)), 0, "PASSWORD", True)
    assert secret_patterns._left_open(text, candidate) is late


#: A value whose enabler is itself cut (``'x``): the round's cut reads are
#: written together, so the strict reading's ``-p`` read is not whole; the
#: open reading (#3355) reads ``'x`` as a run character and the value whole.
#: The named limit: a ``'``-quoted value with a JSON newline, whose quotes no
#: view pairs.
_OPEN_ENABLER = (
    "mysql " + BS + '"secret' + BS + '": ' + "'x -p" + BS + '"correct horse'
    + BS + "ndb" + BS + '"'
)  # fmt: skip
_U0027 = _CUT.replace("'", BS + "u0027")


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize("depth", [0, 1, 2])
def test_a_value_whose_enabler_is_cut_is_read_whole(name, depth):
    """Beside a whole copy of ``_CUT``: main read ``correct`` of the second
    and left `` horse`` in clear."""
    text = _escaped(_CUT + " " + _OPEN_ENABLER, depth)
    covered = _covered(find_redaction_spans(text, _SETS[name]), text)
    first, second = [m.start() for m in re.finditer("correct horse", text)]
    assert set(range(first, first + 13)) <= covered
    assert set(range(second, second + 13)) <= covered


@pytest.mark.parametrize("name", sorted(_SETS))
@pytest.mark.parametrize(
    "depth,spans",
    [(0, [(18, 20), (23, 36)]), (1, [(22, 24), (27, 41)]), (2, [(30, 32), (35, 51)])],
)
def test_a_u0027_quoted_value_cut_at_a_newline_is_the_named_limit(name, depth, spans):
    """Read to its first word, main's spans: `` horse`` and on stay clear."""
    text = _escaped(_U0027, depth)
    assert _U0027.count(BS + "u0027") == 2
    found = find_redaction_spans(text, _SETS[name])
    assert [(s.start, s.end) for s in found] == spans
