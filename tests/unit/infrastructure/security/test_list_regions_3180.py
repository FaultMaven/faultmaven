"""#3180 PR 2a: a MySQL client's `-p` password in a list written one element
per line, a YAML block list or a JSON array of strings over lines, is read by
the argument-list rule (``_listed``). These rows are the specification
``case-scoped-pii-redaction.md`` points to: negatives first, then the
positives, then the costs, each pinned so a change is a decision."""

from __future__ import annotations

import dataclasses
import json
import random

import pytest
import yaml

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    ARGUMENT_LIST_PATTERNS,
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from faultmaven.modules.preprocessing.extractors import config_extractor
from tests.unit.infrastructure.security.grammar_corpus import covered, failing_shapes
from tests.unit.infrastructure.security.test_secret_patterns_1980 import _UNGATED

pytestmark = [pytest.mark.unit, pytest.mark.security]

SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}

#: Each read as main reads it: no other item or line break taken.
NEGATIVES = [
    ("steps:\n- mysql -uroot -pS3cret\n- echo done", ["S3cret"]),
    ("- run `kubectl logs mysql -previous`\n- next", ["revious`"]),
    ("- echo mysql, -pS3cret\n- x", ["S3cret"]),  # a client inside an item
    ("- [mysql, -pS3cret]\n- x", ["S3cret"]),
    ("- mysql\n- -p3306", []),
    ("- grep\n- -pS3cret", []),
    ('[\n "ls",\n "-pS3cret"\n]', []),
    ("- mysql\n  - -pS3cret", []),  # another indentation
    ("- mysql\n\n- -pS3cret", []),  # a blank line between
    ("- mysql is the client\n- -pfoo is a flag", []),
    ("- mysql\n- -p[REDACTED]", []),
    # An item followed, past blank lines, by a deeper line that is no comment,
    # or by a line led by another YAML line break, is never read in part.
    ("- mysql\n- -pS3cret\n  continued", []),
    ("- mysql\n- -pS3cret\n\n  - continued", []),
    ("- mysql\n- -pS3cret\n\r  continued", []),
    ("- mysql\n- -pS3cret\n \r \n  continued", []),
    ("- mysql\n- -pS3cret\n\x85  continued", []),
    ("- mysql\n- -pS3cret\n\u2028  continued", []),
    ("- mysql\n- -pS3cret\n\u2029  continued", []),
    ("- mysql\n- -pS3\u2028cret", []),
]
POSITIVES = [
    ("command:\n  - mysqladmin\n  - -uroot\n  - -pS3cret", ["S3cret"]),
    ('[\n  "mysqladmin",\n  "-uroot",\n  "-pS3cret"\n]', ["S3cret"]),
    ('"Cmd": ["mysql",\n "-uroot",\n "-pS3cret"],', ["S3cret"]),
    ("args:\n  - mysql\n  - -h\n  - db\n  - -pS3cret\n", ["S3cret"]),
    ("command:\r\n  - mysqladmin\r\n  - -uroot\r\n  - -pS3cret\r\n", ["S3cret"]),
    ("- mysql\n- -pa,b", ["a,b"]),
    ("- mysql\n- -pa]b", ["a]b"]),
    ("- mysql\n- -pS3c}ret", ["S3c}ret"]),
    ("- mysql\n- -pS3cret # pw", ["S3cret"]),
    ("- mysql\n- '-pS3 cret'", ["S3 cret"]),
    ('- mysql\n- "-pS3 #cret"', ["S3 #cret"]),
    ("- mysql\n- a]b\n- -pQq7", ["Qq7"]),
    ("- mysql\n- select a from t where b = '[1]'\n- -pQq7", ["Qq7"]),
    ("- mysql\n- --init-command=SET x={a}\n- -pQq7", ["Qq7"]),
    ("- mysql\n- -p3306,S3cret", ["3306,S3cret"]),
    ("- mysql\n- -p<X>,S3cret", ["<X>,S3cret"]),
    ("- mysql\n- -p${PW}]S3cret", ["${PW}]S3cret"]),
    ("- MYSQL.EXE\n- -pS3cret", ["S3cret"]),
    ("- mysql\n- 10.0.0.5\n- -pS3cret", ["S3cret"]),
    # An array's `[` under a blank or a list line; two arrays; an item with a
    # deeper line after it, after the `-p` one; a no-break space in a plain
    # item; `\r` before a line end.
    ('\n["mysql",\n "-pS3cret"]', ["S3cret"]),
    (
        'healthcheck:\n\n  test: ["CMD", "mysqladmin", "ping",\n  "-pS3cret"]',
        ["S3cret"],
    ),
    ('["mysql",\n "-pA1"]\n\n["mysql",\n "-pB2"]', ["A1", "B2"]),
    ('[\n "a",\r\r\n "mysql",\n "-pS3cret"\n]', ["S3cret"]),
    ("- mysql\n- -pS3cret\n- x\n  continued", ["S3cret"]),
    ("- mysql\n- -h\xa0db\n- -pS3cret", ["S3cret"]),
    ("- mysql\n- -pS3cret\r", ["S3cret"]),
    # The text's end, as the `_AFTER_ITEM` comment states it: the item is read.
    ("- mysql\n- -pS3cret\n    ", ["S3cret"]),
    ("command:\n  - mysqladmin\n  - -pS3cret\n    ", ["S3cret"]),
    ("- mysql\n- -pS3cret\n\n    ", ["S3cret"]),
    ("- mysql\n- -pS3cret\n  \r", ["S3cret"]),
    ("command:\r\n  - mysqladmin\r\n  - -pS3cret\r\n    \r\n", ["S3cret"]),
    ("- mysql\n- -pS3cret\n\r\r\n ", ["S3cret"]),
    # #3355: a line of two parses beside a list keeps its second reading.
    ('mysql "x -pS3cret\n- mysql\n- -pQq7', ["S3cret", "Qq7"]),
]
#: Unread, as on main, or read as the one-line rule reads the same list.
COSTS = [
    ("command:\n- mysql\nargs:\n- -pS3cret", []),
    ("- - mysql\n  - -pS3cret", []),
    ("- mysql\n# c\n- -pS3cret", []),
    ('{"x": "- mysql\\n- -pS3cret"}', []),
    ("-\tmysql\n-\t-pS3cret", []),
    ("- mysql\n- &pw -pS3cret", []),
    ("- mysql\n- !!str -pS3cret", []),
    ("- mysql\n- *alias\n- -pS3cret", []),
    ('[\n "mysql",\n 1,\n "-pS3cret"\n]', []),
    # Named limits: lists over lines in other spellings; a `"` item going on;
    # an array, or a text, whose only line breaks are lone `\r`.
    ("['mysql',\n '-pS3cret']", []),
    ("command: [mysqladmin, ping,\n  -pS3cret]", []),
    ('- mysql\n- "-pS3\n  cret"', []),
    ("command:\r  - mysql\r  - -pS3cret\r", []),
    ('x\n["mysql",\r"-pS3cret"]', []),
    # Where a `\r` is followed by a space or a tab, the line cannot be placed
    # and the run ends before the item (the `_AFTER_ITEM` comment).
    ("- mysql\n- -pS3cret\n \r ", []),
    ("- mysql\n- -pS3cret\n\r \n", []),
    ("- mysql\n- -press enter", ["ress enter"]),
    ("- mysqldump\n- -pretty print the output", ["retty print the output"]),
    ("- run mysql\n- -pS3cret is wrong", ["S3cret is wrong"]),
]


def _main(text: str, patterns, monkeypatch) -> list:
    with monkeypatch.context() as patched:
        patched.setattr(secret_patterns, "_list_regions", lambda *_: [])
        return find_redaction_spans(text, patterns)


@pytest.mark.parametrize("text, values", NEGATIVES + POSITIVES + COSTS)
@pytest.mark.parametrize("name", sorted(SETS))
def test_a_list_over_lines_is_read_whole_once(text, values, name):
    patterns = SETS[name]
    spans = find_redaction_spans(text, patterns)
    assert [
        text[s.start : s.end] for s in spans if s.entity_type == "PASSWORD"
    ] == values
    assert failing_shapes(text, patterns, redact_spans) == []
    if name == "sanitizer":
        assert find_redaction_spans(text, _UNGATED) == spans


@pytest.mark.parametrize("text, values", NEGATIVES)
def test_a_negative_reads_as_main_reads_it(text, values, monkeypatch):
    for patterns in SETS.values():
        assert find_redaction_spans(text, patterns) == _main(
            text, patterns, monkeypatch
        )


_UNGATED_SECRET = tuple(
    dataclasses.replace(p, triggers=(), scope="text", hint=None)
    for p in SECRET_PATTERNS
)


@pytest.mark.parametrize(
    "blank", ["\xa0", "\x0c", "\x0b", "\u3000", "\x1c", "\x85", "\u2028", "\r", "\t"]
)
def test_an_array_and_the_climb_to_its_opener_take_the_same_blanks(blank):
    """Any blank between an array's `[` and the trigger's line: the array
    read takes JSON's own blanks, as the climb to its `[` does, so the gated
    scan reads it as the ungated one does, in both sets."""
    for text in (
        f'[\n{blank}"a",\n "mysql",\n "-pS3cret"]',
        f'[{blank}\n "mysql",\n "-pS3cret"]',
        f'["a",{blank}"b",\n "mysql",\n "-pS3cret"]',
        f'test: ["CMD",\n "x",{blank}\n "mysqladmin",\n "-pS3cret"]',
        f'[\n "a"{blank},\n "mysql", "-pS3cret"\n]',
    ):
        for gated, ungated in (
            (SANITIZER_PATTERNS, _UNGATED),
            (SECRET_PATTERNS, _UNGATED_SECRET),
        ):
            assert find_redaction_spans(text, gated) == find_redaction_spans(
                text, ungated
            ), text


def test_a_client_glued_to_an_address_is_read_in_the_first_pass():
    """The address masked, the client is a command word (#1980): the region
    read reads the masked text too, so a second pass finds nothing more."""
    text = "- 10.0.0.5mysql\n- -pS3cret"
    spans = find_redaction_spans(text, SANITIZER_PATTERNS)
    assert [text[s.start : s.end] for s in spans] == ["10.0.0.5", "S3cret"]
    assert failing_shapes(text, SANITIZER_PATTERNS, redact_spans) == []


# --- a seeded fuzz -------------------------------------------------------------

_WORDS = [
    "mysql", "mysqladmin", "/usr/bin/mysqldump", "MYSQL.EXE", "mariadb", "-uroot",
    "-h", "db", "-p3306", "-p<X>", "-p[REDACTED]", "-pS3cret", "-pa,b", "-pa]b",
    "-p${PW}", "-p", "--password=hunter2", "10.0.0.5", "10.0.0.5mysql", "token: x",
    "password=a b", "AKIAIOSFODNN7EXAMPLE", "-pS3 cret", "it's", 'say "hi"', "a\\b",
    "İ", "-p$(cat /x)", "x, -pA", "mysql, -pZ", "-p10.0.0.5", "a #b", "-pQ #r",
    "mysql,'x",
]  # fmt: skip
_AROUND = ["", "host: 10.0.0.5\n", "password: hunter2\n", "mysql -pW1x\n", "- x\n"]


_SPELLINGS = (
    lambda word: word,
    lambda word: "'" + word.replace("'", "''") + "'",
    lambda word: json.dumps(word, ensure_ascii=False),
)


def _block(rng: random.Random, words: list) -> str:
    """``words`` as a block list, each item plain, `'` or `"` quoted, and
    at times a deeper line after one item."""
    indent, end = rng.choice(["", "  ", "    "]), rng.choice(["\n", "\r\n", "\r\r\n"])
    items = [
        f"{indent}- {rng.choice(_SPELLINGS)(word)}{rng.choice(['', '', ' # note'])}"
        for word in words
    ]
    if rng.random() < 0.2:
        items.insert(rng.randrange(1, len(items) + 1), indent + "  goes on")
    return rng.choice(["", "command:" + end]) + end.join(items)


def _array(rng: random.Random, words: list) -> str:
    """``words`` as a JSON array, a line break before or after any comma."""
    elements = [json.dumps(w, ensure_ascii=False) for w in words]
    breaks = [rng.choice([", ", ",\n  ", "\n  , ", ",\n\n  "]) for _ in words]
    body = "".join(e + b for e, b in zip(elements, breaks))[: -len(breaks[-1])]
    return (
        rng.choice(["", "\n"])
        + rng.choice(["", '"Cmd": '])
        + "["
        + rng.choice(["\n  ", ""])
        + body
        + "\n]"
    )


def _fuzzed(seed: str, count: int) -> list:
    rng = random.Random(seed)
    texts = []
    for _ in range(count):
        words = [rng.choice(_WORDS) for _ in range(rng.randint(2, 6))]
        lists = "\n\n".join(
            rng.choice([_block, _array])(rng, words[: len(words) - n])
            for n in range(rng.choice([1, 1, 2]))
        )
        texts.append(rng.choice(_AROUND) + lists + "\n" + rng.choice(_AROUND))
    return texts


def test_lists_over_lines_are_idempotent_gated_alike_and_ask_twice(monkeypatch):
    """Each fuzzed list: idempotent in every replace shape, the gated scan
    equal to the ungated one, every span main reads standing, no line break
    added. Every region read is given the caller's ``twice``: a call asks it
    at most once, reads as it would unasked where it is granted, and is None
    exactly where it was asked and refused."""
    given, real = [], secret_patterns.find_redaction_spans

    def asking(text, patterns, twice=None):
        if patterns is ARGUMENT_LIST_PATTERNS:
            given.append(twice is not None)
        return real(text, patterns, twice)

    monkeypatch.setattr(secret_patterns, "find_redaction_spans", asking)
    faults, read, parted = [], 0, 0
    for text in _fuzzed("3180-lists", 400):
        for patterns in SETS.values():
            spans, asked = real(text, patterns), []
            main = _main(text, patterns, monkeypatch)
            added = covered(spans) - covered(main)
            read += bool(added)
            granted = real(text, patterns, lambda: asked.append(1) or True)
            refused = real(text, patterns, lambda: False)
            parted += bool(asked)
            if (
                failing_shapes(text, patterns, redact_spans)
                or not all(
                    any(s.start <= m.start and m.end <= s.end for s in spans)
                    for m in main
                )
                or any(text[i] in "\r\n" for i in added)
                or granted != spans
                or len(asked) > 1
                or (refused is None) != bool(asked)
            ):
                faults.append(text)
        if real(text, _UNGATED) != real(text, SANITIZER_PATTERNS):
            faults.append(("gated", text))
    assert faults == [] and all(given), faults[:3]
    assert read > 50 and parted > 5  # it reads lists, and some part


def test_the_region_reads_second_reading_asks_the_callers_twice():
    """A list item opening a quote it never closes has two parses: the
    region read's second reading is asked of ``twice`` as a direct one's is,
    once a call in all, and a refusal leaves the text unread (None)."""
    for text in ("- mysql,'x\n- -pS3cret", "mysql \"x -pA1\n- mysql,'x\n- -pS3cret"):
        for grant in (False, True):
            asked: list = []
            spans = find_redaction_spans(
                text, SECRET_PATTERNS, lambda: asked.append(1) or grant
            )
            assert asked == [1]
            assert (
                spans is None
                if not grant
                else "S3cret" in [text[s.start : s.end] for s in spans]
            )


@pytest.mark.parametrize(
    "forced, values", [((0, None), ["A1", "B2"]), ((0, 1), []), ((9, 22), ["A1", "B2"])]
)
def test_a_nested_read_maps_only_to_the_items_it_touches(forced, values, monkeypatch):
    """A nested span maps to the item holding its start, never through
    index -1; one not inside one item closes every `-p` item it touches."""
    text, real = "- mysql\n- -pA1\n- -pB2", secret_patterns.find_redaction_spans

    def forcing(line, patterns, twice=None):
        if patterns is not ARGUMENT_LIST_PATTERNS:
            return real(line, patterns, twice)
        return [
            secret_patterns.RedactionSpan(forced[0], forced[1] or len(line), "PASSWORD")
        ]

    monkeypatch.setattr(secret_patterns, "find_redaction_spans", forcing)
    assert [text[s.start : s.end] for s in real(text, SECRET_PATTERNS)] == values


# --- one pass, at any length ------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "- mysql\n" + "- -uroot\n" * 1998 + "- -pS3cret",
        "[\n" + '"mysql",\n' + '"-uroot",\n' * 1998 + '"-pS3cret"\n]',
        "- mysql\n- -pS3cret\n\n" * 2000,
    ],
)
def test_two_thousand_items_are_read_in_one_pass(text, monkeypatch):
    reads, real = [], secret_patterns.find_redaction_spans

    def counted(text, patterns, twice=None):
        reads.append(patterns is ARGUMENT_LIST_PATTERNS)
        return real(text, patterns, twice)

    monkeypatch.setattr(secret_patterns, "find_redaction_spans", counted)
    spans = real(text, SECRET_PATTERNS)
    assert [text[s.start : s.end] for s in spans] == ["S3cret"] * text.count("S3cret")
    assert reads.count(True) == 1  # the raw read: nothing masked in an item


# --- parity with the config extractor --------------------------------------------


def _parity_texts() -> list:
    rows = [t for t, _ in NEGATIVES + POSITIVES + COSTS]
    rng = random.Random("3180-parity")
    return rows + [
        _block(rng, rng.choices(_WORDS, k=rng.randint(2, 6))) for _ in range(300)
    ]


def test_each_block_list_reads_as_the_config_extractor_reads_it():
    """``ConfigExtractor._list_spans`` reads a parsed list as one JSON list
    (the oracle): each block list region, parsed, gives the spans the region
    read gives its `-p` items, item for item. An item that is no `-p` value
    is the raw reading's (``_list_reads``)."""
    extractor, compared, differ = config_extractor.StructuredConfigExtractor(), 0, []
    for text in _parity_texts():
        for region in secret_patterns._list_regions(text, SECRET_PATTERNS):
            first, last = region[0][0], text.find("\n", region[-1][1])
            lines = text[text.rfind("\n", 0, first) + 1 : last % (len(text) + 1)]
            try:
                items = yaml.safe_load(lines)
            except yaml.YAMLError:
                continue
            if not isinstance(items, list) or any(
                text[a:b] != item for (a, b), item in zip(region, items)
            ):
                continue  # a JSON array, or an item YAML decodes
            spans = extractor._list_spans(items, config_extractor._Grammar(), {})
            oracle = {k: v for k, v in spans.items() if items[k].startswith("-p")}
            got: dict = {}
            for s in secret_patterns._list_reads(text, text, [region], lambda: True):
                k = next(k for k, (a, b) in enumerate(region) if a <= s.start < b)
                got[k] = got.get(k, ()) + (
                    (s.start - region[k][0], s.end - region[k][0]),
                )
            compared += bool(oracle)
            if got != oracle:
                differ.append((text, got, oracle))
    assert differ == [] and compared > 30, (differ[:3], compared)
