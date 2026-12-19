"""#3180: the YAML block lists and JSON arrays of strings over lines
(``_list_regions``, ``_list_reads``). The rows here are the specification
``case-scoped-pii-redaction.md`` points to, and ``item_stands`` owns whether
``_list_regions`` may read a block item. Each named limit's rows are in ``COSTS``,
under its name."""

from __future__ import annotations

import dataclasses
import itertools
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

NEGATIVES = [
    ("steps:\n- mysql -uroot -pS3cret\n- echo done", ["S3cret"]),
    ("- run `kubectl logs mysql -previous`\n- next", ["revious`"]),
    ("- echo mysql, -pS3cret\n- x", ["S3cret"]),
    ("- [mysql, -pS3cret]\n- x", ["S3cret"]),
    ("- mysql\n- -p3306", []),
    ("- grep\n- -pS3cret", []),
    ('[\n "ls",\n "-pS3cret"\n]', []),
    ("- mysql\n  - -pS3cret", []),
    ("- mysql\n\n- -pS3cret", []),
    ("- mysql is the client\n- -pfoo is a flag", []),
    ("- mysql\n- -p[REDACTED]", []),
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
    ("- mysql\n- -pS3cret\n    ", ["S3cret"]),
    ("command:\n  - mysqladmin\n  - -pS3cret\n    ", ["S3cret"]),
    ("- mysql\n- -pS3cret\n\n    ", ["S3cret"]),
    ("- mysql\n- -pS3cret\n  \r", ["S3cret"]),
    ("command:\r\n  - mysqladmin\r\n  - -pS3cret\r\n    \r\n", ["S3cret"]),
    ("- mysql\n- -pS3cret\n\r\r\n ", ["S3cret"]),
    ('mysql "x -pS3cret\n- mysql\n- -pQq7', ["S3cret", "Qq7"]),
    # #3480: an exempt `-p` item before the password is stepped over.
    ("args:\n  - mysql\n  - -p3306\n  - -pS3cret", ["S3cret"]),
    ('args:\n  - mysql\n  - "-p3306"\n  - "-pS3cret"', ["S3cret"]),
    ('[\n  "mysql",\n  "-p3306",\n  "-pS3cret"\n]', ["S3cret"]),
    ('[\n  "mysql",\n  "-p${PW}",\n  "-pS3cret"\n]', ["S3cret"]),
    # Inside a JSON string, at a decoded level (#3471)
    ('{"x": "- mysql\\n- -pS3cret"}', ["S3cret"]),
    (
        '{"config.json": "{\\n  \\"cmd\\": [\\n    \\"mysql\\",\\n    \\"-pS3cret\\"\\n  ]\\n}"}',
        ["S3cret"],
    ),
]
COSTS = [
    # Limit: a command split over `command:` and `args:`
    ("command:\n- mysql\nargs:\n- -pS3cret", []),
    # Limit: a sequence opened on its parent's dash
    ("- - mysql\n  - -pS3cret", []),
    # Limit: a comment line between items
    ("- mysql\n# c\n- -pS3cret", []),
    # Limit: a blank line between items
    ("- mysql\n\n- -pS3cret", []),
    # Limit: a block-scalar or flow item, or a bare dash, between
    ("- mysql\n- [x]\n- -pS3cret", []),
    # Limit: a list split across log records or behind a per-line prefix (#3514)
    ('{"log":"- mysql\\n"}\n{"log":"- -pS3cret\\n"}\n', []),
    ("2026-12-19T10:00:00Z - mysql\n2026-12-19T10:00:01Z - -pS3cret\n", []),
    # Limit: bare argument lines, one to a line
    ("    Command:\n      mysql\n      -uroot\n      -pS3cret\n", []),
    # Limit: an item behind a prefix, such as a diff's or a plan's `+`
    (
        '      + command = [\n          + "mysql",\n          + "-pS3cret",\n        ]\n',
        [],
    ),
    ("         command:\n         - mysqladmin\n+        - -pS3cret\n", []),
    # Limit: an array continued with a backslash
    ('HEALTHCHECK CMD ["mysqladmin", "ping", \\\n     "-pS3cret"]\n', []),
    # Limit: a tab after an item's dash
    ("-\tmysql\n-\t-pS3cret", []),
    # Limit: an anchored, tagged or alias item
    ("- mysql\n- &pw -pS3cret", []),
    ("- mysql\n- !!str -pS3cret", []),
    ("- mysql\n- *alias\n- -pS3cret", []),
    # Limit: an array element that is no string
    ('[\n "mysql",\n 1,\n "-pS3cret"\n]', []),
    # Limit: an array holding another blank
    ('["mysql",\n\x0c"-pS3cret"]', []),
    # Limit: a single-quoted array or a flow sequence over lines
    ("['mysql',\n '-pS3cret']", []),
    ("command: [mysqladmin, ping,\n  -pS3cret]", []),
    # Limit: a double-quoted item continued over lines
    ('- mysql\n- "-pS3\n  cret"', []),
    # Limit: a block list with a lone `\r` between two items
    ("command:\r  - mysql\r  - -pS3cret\r", []),
    # Limit: a block list whose first item follows another line break on its line
    ("x\r- mysql\n- -pS3cret\n", []),
    ("x\u2028- mysql\n- -pS3cret\n", []),
    ("x\x85- mysql\n- -pS3cret\n", []),
    # Limit: an array with no `\n` between its brackets
    ('x\n["mysql",\r"-pS3cret"]', []),
    # Limit: an item after which `item_stands` is false
    ("- mysql\n- -pS3cret\n \r ", []),
    ("- mysql\n- -pS3cret\n\r \n", []),
    # Limit: an item holding a `\r`
    ("- mysql\n- -pS3\rcret", []),
    # Limit: an item holding another YAML line break
    ("- mysql\n- -pS3\u2028cret", []),
    # Limit: prose items
    ("- mysql\n- -press enter", ["ress enter"]),
    ("- mysqldump\n- -pretty print the output", ["retty print the output"]),
    ("- run mysql\n- -pS3cret is wrong", ["S3cret is wrong"]),
]


def item_stands(text: str, end: int, indent: int) -> bool:
    """Whether the block item whose line ends at ``end`` in ``text``, its
    indentation ``indent`` characters wide, may be read: the rule
    ``_goes_on`` implements (as ``not _goes_on``), written without its
    regexes. This predicate is that rule's owner."""
    at = text.find("\n", end)
    if at < 0:
        return True
    rest = text[at + 1 :]
    while True:
        line, sep, rest = rest.partition("\n")
        if sep and all(c in " \t" for c in line.rstrip("\r")):
            continue
        lead = len(line) - len(line.lstrip(" \t"))
        after = line[lead:]
        if not sep and all(c == "\r" for c in after):
            return True
        if after.startswith("#"):
            return True
        if after[0] not in " \t\r\n\x85\u2028\u2029":
            return lead <= indent
        return False


_TAILS = sorted(
    {"".join(t) for n in range(7) for t in itertools.product(" \t\n\r", repeat=n)}
    | {
        "".join(t)
        for n in range(5)
        for t in itertools.product(" \t\n\r#x\x85\u2028\u2029", repeat=n)
    }
    | {"\n" * j + " " * k + c for j in range(3) for k in range(8) for c in "x#"}
)


@pytest.mark.parametrize(
    "prefix, indent",
    [("- mysql\n- -pS3cret", 0), ("command:\n  - mysqladmin\n  - -pS3cret", 2)],
)
@pytest.mark.parametrize("name", sorted(SETS))
def test_item_stands_is_what_the_code_reads(prefix, indent, name):
    faults = []
    for tail in _TAILS:
        text = prefix + "\n" + tail
        stands = item_stands(text, len(prefix), indent)
        item = secret_patterns._BLOCK_ITEM.match(
            text, text.rindex("\n", 0, len(prefix)) + 1
        )
        assert item is not None and item.end() == len(prefix)
        assert len(item[1]) == indent
        read = [
            text[s.start : s.end]
            for s in find_redaction_spans(text, SETS[name])
            if s.entity_type == "PASSWORD"
        ]
        if (
            read != (["S3cret"] if stands else [])
            or secret_patterns._goes_on(text, item) == stands
        ):
            faults.append(tail)
    assert faults == [] and len(_TAILS) > 12000, faults[:5]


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


def test_read_units_charges_each_item_of_a_list_over_lines(monkeypatch):
    """The charge ``read_units``' docstring states for each list over lines,
    over every row here, plain and under a nesting level."""
    texts = [text for text, _ in NEGATIVES + POSITIVES + COSTS]
    texts += [text + ' x=\\"y\\"' for text in texts]
    charged = 0
    for text in texts:
        levels = [text, *(d[0] for d in secret_patterns._view_levels(text))]
        regions = [
            region
            for level in levels
            for region in secret_patterns._list_regions(level, ARGUMENT_LIST_PATTERNS)
        ]
        items = 2 * sum(b - a + 4 for region in regions for a, b in region)
        base = len(text) * (3 if secret_patterns._may_swallow(text) else 1)
        with_lists = secret_patterns.read_units(text)
        with monkeypatch.context() as patched:
            patched.setattr(secret_patterns, "_list_regions", lambda *_: [])
            without = secret_patterns.read_units(text)
        assert with_lists * base == without * (base + items), text
        charged += items > 0 and '\\"' in text
    assert charged > 0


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
    indent, end = rng.choice(["", "  ", "    "]), rng.choice(["\n", "\r\n", "\r\r\n"])
    items = [
        f"{indent}- {rng.choice(_SPELLINGS)(word)}{rng.choice(['', '', ' # note'])}"
        for word in words
    ]
    if rng.random() < 0.2:
        items.insert(rng.randrange(1, len(items) + 1), indent + "  goes on")
    return rng.choice(["", "command:" + end]) + end.join(items)


def _array(rng: random.Random, words: list) -> str:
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
    assert read > 50 and parted > 5


def test_the_region_reads_second_reading_asks_the_callers_twice():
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
    assert reads.count(True) == 1


# --- parity with the config extractor --------------------------------------------


def _parity_texts() -> list:
    rows = [t for t, _ in NEGATIVES + POSITIVES + COSTS]
    rng = random.Random("3180-parity")
    return rows + [
        _block(rng, rng.choices(_WORDS, k=rng.randint(2, 6))) for _ in range(300)
    ]


def test_each_block_list_reads_as_the_config_extractor_reads_it():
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
                continue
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
