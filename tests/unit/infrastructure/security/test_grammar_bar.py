"""The secret grammar's acceptance bar (#3268; the owner's ruling of
2026-12-04 on Queue #2853, item c), on the realistic corpus
(``grammar_corpus.py``). ``grammar_baseline.json`` is a golden file: what
the grammar on ``main`` reads in each corpus text, written by
``python -m tests.eval.secret_grammar.grammar_bar capture``.

1. each text's covered characters, per set, equal the baseline's;
2. every marked secret is covered, but the rows ``known`` to leak;
3. no negative gets a secret-typed span and no ``clear`` part is covered,
   but the rows ``known`` to over-redact;
4. each text's failing replace shapes are the baseline's, per set, and
   those are the ones named in ``NOT_IDEMPOTENT_ON_MAIN``;
5. the baseline is current for the corpus.

So a grammar PR that changes any reading recaptures in the same PR, and the
JSON diff is the change a review reads. The capture is the gate: once
``origin/main`` is an ancestor of ``HEAD``, it compares the new reading with
``origin/main``'s grammar's reading of the same, current corpus texts, and
refuses, unless each is named: a text that loses a character (on a marked
row a loss of edge delimiters only is accepted), a text failing in a
replace shape it did not fail in with main's grammar, and a key of
``origin/main``'s committed baseline no longer in the corpus. Parallel
grammar PRs fail in the merge queue after the first merges: rebase, then
recapture. ``known`` is strict too: a row that no longer fails is pruned
with its fix, a ``(named limit: …)`` row only with the doc's limit. CI
never calls git: the gate's tests run its compare in process (``reading``,
``gate``, ``settle``) and give ``capture`` a stand-in for git.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
import subprocess
import types

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    NETWORK_ADDRESS_PATTERNS,
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    RedactionSpan,
    find_redaction_spans,
    redact_spans,
)
from tests.eval.secret_grammar import grammar_bar
from tests.eval.secret_grammar.grammar_bar import (
    UsageError,
    capture,
    named,
    reading,
    settle,
)
from tests.unit.infrastructure.security.grammar_corpus import (
    ROWS,
    closed_value_loss,
    corpus_texts,
    covered,
    crc,
    excusable,
    failing_shapes,
    occurrences,
    placeholder,
    tokenizes,
)
from tests.unit.infrastructure.security.test_secret_patterns_1980 import _GL
from tests.utils import regex_only_sanitizer

pytestmark = [pytest.mark.unit, pytest.mark.security]

BASELINE = json.loads(
    pathlib.Path(__file__).with_name("grammar_baseline.json").read_text()
)
SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}
TEXTS = {crc(text): text for text in corpus_texts()}
ADDRESSES = {p.entity_type for p in NETWORK_ADDRESS_PATTERNS}
RECAPTURE = (
    "the reading changed: python -m tests.eval.secret_grammar.grammar_bar capture"
)

#: Main's own idempotency failures: each with its issue, the sets it fails
#: in and the replace shapes it fails in there.
NOT_IDEMPOTENT_ON_MAIN = {
    f"git clone https://glpat-{_GL}@gitlab.com/acme/app.git": (
        "#3270",
        ("secret", "sanitizer"),
        ["marker"],
    ),
}


def _spans(pairs) -> list:
    return [RedactionSpan(a, b, "") for a, b in pairs]


def _differing(name: str, patterns) -> list:
    """Each corpus text whose covered characters are not the baseline's."""
    return [
        TEXTS[key]
        for key, pairs in BASELINE["spans"][name].items()
        if covered(_spans(pairs)) != covered(find_redaction_spans(TEXTS[key], patterns))
    ]


@pytest.mark.parametrize("name", SETS)
def test_every_text_reads_as_the_baseline_records(name):
    """Per text and per set, the set of character indices any span covers,
    exactly, in both directions: the ruled bar ("no value character lost").
    Span boundaries and entity types are not compared, so a span split,
    merged or retyped over the same characters passes."""
    assert _differing(name, SETS[name]) == [], RECAPTURE


def _settle_unmasked(text, patterns, candidates, scanned):
    return secret_patterns._merge(candidates, text)


#: Test 1's positive control: each reading switched off loses a realistic
#: row, named by a fragment of it.
LAYERS = [
    ("suffix phase", None, None, "fake-redis-pass-09"),
    (
        "swallowed-key view",
        "_swallowed",
        lambda t, p, spans: (spans, []),
        "sentinelPassword",
    ),
    ("decoded reading", "_DECODED_LEVELS", 0, '\\"password\\":\\"correct horse'),
    ("masked rounds", "_settle", _settle_unmasked, "login user=bob password="),
]


@pytest.mark.parametrize("layer,attribute,value,fragment", LAYERS)
def test_each_reading_switched_off_loses_a_named_row(
    layer, attribute, value, fragment, monkeypatch
):
    [row] = [r.text for r in ROWS if fragment in r.text]
    assert row not in _differing("secret", SECRET_PATTERNS)
    patterns = SECRET_PATTERNS
    if attribute is None:
        patterns = tuple(p for p in SECRET_PATTERNS if not p.suffix)
    else:
        monkeypatch.setattr(secret_patterns, attribute, value)
    assert row in _differing("secret", patterns), layer
    main = covered(_spans(BASELINE["spans"]["secret"][crc(row)]))
    assert main - covered(find_redaction_spans(row, patterns)), layer  # a loss


def _decoded_row() -> str:
    [row] = [r.text for r in ROWS if '\\"password\\":\\"correct horse' in r.text]
    return row


def test_the_capture_refuses_an_unnamed_loss_and_writes_nothing(tmp_path, monkeypatch):
    """The gate's positive control, in process: the decoded reading off
    loses a marked secret; the compare refuses it until it is named, and a
    reason holding brackets and quotes is written as given."""
    row, reason = _decoded_row(), 'ruled [a] {b} "c"'
    texts = {crc(row): row}
    base = reading(secret_patterns, [row])
    monkeypatch.setattr(secret_patterns, "_DECODED_LEVELS", 0)
    new = reading(secret_patterns, [row])
    out = tmp_path / "baseline.json"
    assert settle(out, base, new, texts, {}, "base") == [("accepted_losses", crc(row))]
    assert not out.exists()
    names = {"accepted_losses": {crc(row): reason}}
    assert settle(out, base, new, texts, names, "base") == []
    written = json.loads(out.read_text())
    assert written["accepted_losses"] == {crc(row): reason}
    assert written["base"] == "base"


def test_a_new_idempotency_failure_is_refused_until_named(tmp_path, monkeypatch):
    text = "10.0.0.5mysql -phunter2"
    texts, out = {crc(text): text}, tmp_path / "baseline.json"
    base = reading(secret_patterns, [text])
    monkeypatch.setattr(secret_patterns, "_settle", _settle_unmasked)
    new = reading(secret_patterns, [text])
    loss = {"accepted_losses": {crc(text): "ruled"}}
    refused = settle(out, base, new, texts, loss, "base")
    assert refused == [("accepted_not_idempotent", crc(text))] and not out.exists()
    names = {**loss, "accepted_not_idempotent": {crc(text): "#1"}}
    assert settle(out, base, new, texts, names, "base") == []
    assert json.loads(out.read_text())["accepted_not_idempotent"] == {crc(text): "#1"}


def test_a_name_that_matches_nothing_is_a_usage_error(tmp_path):
    text = _decoded_row()
    texts, out = {crc(text): text}, tmp_path / "baseline.json"
    base = reading(secret_patterns, [text])
    for kind in grammar_bar.KINDS:
        with pytest.raises(UsageError):
            settle(out, base, base, texts, {kind: {crc(text): "x"}}, "base")
    assert not out.exists()
    for value in ("abc", "abc=", "=reason", "abc=  "):
        with pytest.raises(UsageError):
            named([value], "--accept-loss")
    assert named(["abc=a=b [c]"], "--accept-loss") == {"abc": "a=b [c]"}


#: The suffix phase switched off in a grammar's source (``_read``).
_SUFFIX_PHASE = "    if not suffixed:\n        return spans"


def _git(monkeypatch, *, ancestor=True, committed=None):
    """``grammar_bar``'s git, stood in: ``origin/main`` is this tree's grammar
    and its committed baseline ``committed``; the ref ``lossy`` is this
    grammar with its suffix phase switched off."""
    source = (grammar_bar.REPO / grammar_bar.GRAMMAR).read_text()
    assert source.count(_SUFFIX_PHASE) == 1
    shas = {"origin/main": "a" * 40, "lossy": "b" * 40}
    sources = {shas["origin/main"]: source}
    sources[shas["lossy"]] = source.replace(
        _SUFFIX_PHASE, _SUFFIX_PHASE.replace("not suffixed", "True")
    )
    calls = []

    def run(*args):
        calls.append(args)
        code, out = 0, ""
        if args[0] == "merge-base":
            code = 0 if ancestor else 1
        elif args[0] == "rev-parse":
            out = shas[args[2].split("^")[0]]
        elif args[0] == "log":
            out = "subject"
        elif args[1].startswith("origin/main:"):
            code, out = (1, "") if committed is None else (0, json.dumps(committed))
        else:
            out = sources[args[1].split(":")[0]]
        return subprocess.CompletedProcess(args, code, out, "")

    monkeypatch.setattr(grammar_bar, "_run", run)
    return calls


def test_the_capture_reads_an_edited_row_on_its_new_text(tmp_path, monkeypatch):
    """An edited row, one character appended: its old key leaves main's
    committed baseline and is refused until named, and its new text is read
    against main's grammar, so the loss the suffix phase off carries is
    refused too."""
    [row] = [r.text for r in ROWS if "fake-redis-pass-09" in r.text]
    edited, out = row + "x", tmp_path / "baseline.json"
    _git(monkeypatch, committed={"spans": {"secret": {crc(row): []}}})
    removed = {"removed_rows": {crc(row): "edited"}}
    assert capture("lossy", {}, out, [edited]) == 1
    assert capture("lossy", removed, out, [edited]) == 1 and not out.exists()
    loss = {"accepted_losses": {crc(edited): "ruled"}}
    assert capture("lossy", {**removed, **loss}, out, [edited]) == 0
    written = json.loads(out.read_text())
    assert written["removed_rows"] == {crc(row): "edited"}
    assert written["accepted_losses"] == {crc(edited): "ruled"}
    assert written["base"] == "a" * 40 + " subject"


def test_the_capture_refuses_a_stale_base(tmp_path, monkeypatch):
    out = tmp_path / "baseline.json"
    calls = _git(monkeypatch, ancestor=False)
    assert capture("worktree", {}, out, [_decoded_row()]) == 1
    assert not out.exists() and [c[0] for c in calls] == ["merge-base"]


def test_a_marked_rows_opening_bracket_and_quote_are_excusable():
    """``excusable`` at a span's start: main's ``['correct`` read as the
    whole secret gives up ``['`` only; a span that drops the secret's first
    character is not excused, and an unmarked text gets no excuse."""
    [row] = [r for r in ROWS if r.text == "password: ['correct horse battery']"]
    main = _spans(BASELINE["spans"]["secret"][crc(row.text)])
    at, size = row.text.index(row.secrets[0]), len(row.secrets[0])
    for start, excused in ((at, True), (at + 1, False)):
        gone = covered(main) - covered([RedactionSpan(start, at + size, "")])
        assert gone and (gone <= excusable(row.text, main, row.secrets)) is excused
    assert excusable(row.text, main, ()) == set()


def test_fuzz_seeds_extend():
    """``--fuzz`` adds seeds; not given, seed 12; given bare, none."""
    parse = grammar_bar.arguments
    assert parse(
        ["diff", "--base", "x", "--fuzz", "12", "--fuzz", "13", "21"]
    ).fuzz == [
        12,
        13,
        21,
    ]
    assert parse(["diff", "--base", "x"]).fuzz == [12]
    assert parse(["diff", "--base", "x", "--fuzz"]).fuzz == []
    assert parse(["diff", "--base", "x"]).words == list(grammar_bar.WORD_SEEDS)
    assert parse(["diff", "--base", "x", "--words", "7"]).words == [7]
    assert not parse(["diff", "--base", "x"]).strict


def test_the_words_texts_are_unchanged_by_their_labels():
    """An address before a key is a value now (#3276); the texts are as
    they were, so a seed reads what it read."""
    texts = "\x00".join(i.text for s in (12, 13) for i in grammar_bar.words(s, 300))
    assert hashlib.sha256(texts.encode()).hexdigest() == (  # hashed before the change
        "f43d82bb5019ae9f00145271160d78c4aa9f0020906cb107c0e0cc6ad4b98213"
    )
    prefixed = [i for i in grammar_bar.words(13, 300) if i.text.startswith("10.0.0.5")]
    assert prefixed and all(i.labels[:8] == "v" * 8 for i in prefixed)


def test_a_lost_address_before_a_key_fails(capsys):
    """Positive control: a text whose only loss is the address before an
    added key fails, as a value."""
    item = grammar_bar._labelled(
        [("k", "password"), ("s", "="), ("v", "abc"), ("g", ";"), ("v", "10.0.0.5"),
         ("k", "DB_PASS"), ("s", "="), ("v", "xyz")]
    )  # fmt: skip
    at = item.text.index("10.0.0.5")
    run = [RedactionSpan(9, len(item.text), "PASSWORD")]
    base = _reading(item.text, lambda i: False, run)
    head = _reading(
        item.text,
        lambda i: False,
        [
            RedactionSpan(9, at, "PASSWORD"),
            RedactionSpan(at + 8, len(item.text), "PASSWORD"),
        ],
    )
    assert grammar_bar.compare_words(base, head, [item])
    assert "lost: " in capsys.readouterr().out


def test_strict_accepts_no_class(capsys):
    """Under ``strict`` a lost run's tail fails too."""
    item = grammar_bar._labelled(
        [("k", "password"), ("s", "="), ("v", "abc"), ("g", ";"), ("k", "DB_PASS"),
         ("s", "="), ("v", "xyz")]
    )  # fmt: skip
    tail = [RedactionSpan(9, item.text.rindex("xyz"), "PASSWORD")]
    base = _reading(item.text, lambda i: False, tail)
    value = _reading(item.text, lambda i: False, [RedactionSpan(9, 12, "PASSWORD")])
    assert not grammar_bar.compare_words(base, value, [item])
    assert grammar_bar.compare_words(base, value, [item], strict=True)
    assert "lost: " in capsys.readouterr().out


def _leaks(row, patterns) -> bool:
    spans = find_redaction_spans(row.text, patterns)
    return bool(occurrences(row.text, row.secrets) - covered(spans))


@pytest.mark.parametrize("name", SETS)
def test_every_marked_secret_is_covered(name):
    leaking = [r.text for r in ROWS if r.secrets and _leaks(r, SETS[name])]
    known = [r.text for r in ROWS if r.secrets and r.known]
    assert [text for text in leaking if text not in known] == []
    assert [text for text in known if text not in leaking] == []  # now covered


def _over_redacts(row, patterns) -> bool:
    spans = [
        span
        for span in find_redaction_spans(row.text, patterns)
        if span.entity_type not in ADDRESSES
    ]
    if not row.secrets and spans:
        return True
    return bool(covered(spans) & occurrences(row.text, row.clear))


@pytest.mark.parametrize("name", SETS)
def test_no_negative_is_redacted(name):
    over = [r.text for r in ROWS if _over_redacts(r, SETS[name])]
    known = [r.text for r in ROWS if not r.secrets and r.known]
    assert [text for text in over if text not in known] == []
    assert [text for text in known if text not in over] == []  # now clear


def _not_idempotent(texts, patterns) -> dict:
    """CRC to the replace shapes each text fails in, the texts failing one."""
    failing = {crc(t): failing_shapes(t, patterns, redact_spans) for t in texts}
    return {key: shapes for key, shapes in failing.items() if shapes}


@pytest.mark.parametrize("name", SETS)
def test_idempotency_is_as_the_baseline_records(name):
    measured = _not_idempotent(TEXTS.values(), SETS[name])
    assert measured == BASELINE["not_idempotent"][name], RECAPTURE


@pytest.mark.parametrize("name", SETS)
def test_mains_idempotency_failures_are_named(name):
    failing = {
        TEXTS[key]: shapes for key, shapes in BASELINE["not_idempotent"][name].items()
    }
    named_here = {
        text: shapes
        for text, (_, sets, shapes) in NOT_IDEMPOTENT_ON_MAIN.items()
        if name in sets
    }
    assert failing == named_here


def test_a_shape_newly_failing_on_a_failing_text_is_refused(tmp_path):
    """Idempotency is compared per replace shape: a text main fails in one
    shape is refused when it fails in another too, not when it fails in the
    same shapes or in none."""
    text = _decoded_row()
    key, texts = crc(text), {crc(text): text}
    base = reading(secret_patterns, [text])
    for name in grammar_bar.SETS:
        base["not_idempotent"][name] = {key: ["bare"]}
    for shapes, refused in (
        (["bare", "placeholder"], True),
        (["bare"], False),
        (None, False),
    ):
        new = json.loads(json.dumps(base))
        for name in grammar_bar.SETS:
            new["not_idempotent"][name] = {key: shapes} if shapes else {}
        found = settle(tmp_path / "baseline.json", base, new, texts, {}, "base")
        assert found == ([("accepted_not_idempotent", key)] if refused else []), shapes


def test_diff_refuses_a_shape_newly_failing_on_a_failing_text(capsys):
    """``_compare`` compares per replace shape too: a head that newly fails
    ``placeholder`` on a text the base fails in ``bare`` only is refused, and
    the new shape is printed. Base and head are stand-ins (#3272 left no text
    failing ``bare`` alone): each changes its shape on a second pass only
    when given its own pattern sets, its own tuples, so the test fails if
    ``_compare`` judges one with the other's patterns."""
    text = 'token_old=password2="a b c"'

    def stand_in(failing: str) -> types.SimpleNamespace:
        secret, sanitizer = tuple(list(SECRET_PATTERNS)), tuple(
            list(SANITIZER_PATTERNS)
        )

        def redact(text, patterns, replace):
            own = patterns is secret or patterns is sanitizer
            if own and replace.__name__ == failing:
                return text + "."  # a second pass changes this shape
            return redact_spans(text, patterns, replace)

        return types.SimpleNamespace(
            SECRET_PATTERNS=secret,
            SANITIZER_PATTERNS=sanitizer,
            find_redaction_spans=find_redaction_spans,
            redact_spans=redact,
        )

    base, head = stand_in("bare"), stand_in("placeholder")
    assert failing_shapes(text, base.SECRET_PATTERNS, base.redact_spans) == ["bare"]
    assert grammar_bar._compare(base, head, [(text, text, None)], quote=True)
    assert f"replace shape: {text!r} (placeholder)" in capsys.readouterr().out


def test_the_keyed_placeholder_has_redactions_shape():
    """``placeholder`` writes what ``DataSanitizer._hashed_placeholder``
    writes: the same prefix and length (16 hex digits)."""
    span = RedactionSpan(0, 7, "PASSWORD")
    product = regex_only_sanitizer()._hashed_placeholder("PASSWORD", "hunter2")
    ours = placeholder(span, "hunter2")
    assert ours[: len("<PASSWORD_")] == product[: len("<PASSWORD_")] == "<PASSWORD_"
    assert len(ours) == len(product) and ours.endswith(">")


def test_without_the_masked_rounds_a_glued_client_is_not_idempotent(monkeypatch):
    """Test 4's positive control: a client glued to an address."""
    text = "10.0.0.5mysql -phunter2"
    assert _not_idempotent([text], SANITIZER_PATTERNS) == {}
    monkeypatch.setattr(secret_patterns, "_settle", _settle_unmasked)
    assert list(_not_idempotent([text], SANITIZER_PATTERNS)) == [crc(text)]


def test_the_baseline_is_current_for_the_corpus():
    """An edited or added row fails here: capture again."""
    assert re.fullmatch(r"[0-9a-f]{40} \S.*", BASELINE["base"])  # sha subject
    assert set(BASELINE["accepted_losses"]) <= set(TEXTS)
    assert set(BASELINE["accepted_not_idempotent"]) <= set(TEXTS)
    assert not set(BASELINE["removed_rows"]) & set(TEXTS)
    for name in SETS:
        assert set(BASELINE["spans"][name]) == set(TEXTS), RECAPTURE
        assert set(BASELINE["not_idempotent"][name]) <= set(TEXTS)
    assert len(TEXTS) >= 750
    assert sum(bool(s) for s in BASELINE["spans"]["secret"].values()) >= 300
    assert (
        sum(not r.secrets for r in ROWS) >= 60
        and sum(bool(r.secrets) for r in ROWS) >= 60
    )


# --- the words fuzz (#3276 part A) -------------------------------------------


def _mains(patterns) -> tuple:
    """Main's reading: every pattern but the family the table adds (#3276),
    whose others are main's, byte for byte
    (``test_every_pattern_main_reads_is_byte_identical_to_mains``)."""
    return tuple(p for p in patterns if not p.added)


def _reading(text: str, keep, extra=()) -> types.SimpleNamespace:
    """Main's reading (``_mains``), except on ``text``: its spans there
    clipped to the indices ``keep`` admits, plus ``extra``. Twins are read
    by main's own."""

    def spans(t, patterns):
        found = find_redaction_spans(t, _mains(patterns))
        if t != text:
            return found
        kept = [i for s in found for i in range(s.start, s.end) if keep(i)]
        return [RedactionSpan(i, i + 1, "SECRET") for i in kept] + list(extra)

    return types.SimpleNamespace(
        SECRET_PATTERNS=SECRET_PATTERNS,
        SANITIZER_PATTERNS=SANITIZER_PATTERNS,
        find_redaction_spans=spans,
    )


@pytest.mark.parametrize(
    "pieces,twins",
    [
        # Fable's shape (#3276 7499430790): once class 5, until main read the
        # key before a private key's header (#3352); now main covers
        # `hunter2` with every twin, so a loss there is no class.
        (
            [("k", "X_PASS"), ("s", "="), ("v", "abc"), ("g", ","), ("k", "password2"),
             ("s", ": "), ("v", "10.0.0.5"), ("k", "passcode"), ("s", "="),
             ("v", "10.0.0.5"), ("v", "-----BEGIN PRIVATE KEY-----"), ("v", "hunter2")],
            None,
        ),
        # A flag's twins are flags: `--user_token` is no flag on main.
        (
            [("g", "--"), ("k", "passcode"), ("s", " "), ("v", "10.0.0.5"),
             ("k", "token2"), ("s", ": "), ("v", "12345")],
            "token, api-key, password",
        ),
        # A value every twin covers.
        ([("k", "DB_PASS"), ("s", "="), ("v", "hunter2")], None),
    ],
)  # fmt: skip
def test_a_lost_value_is_class_5_only_where_two_twins_leave_it_clear(
    pieces, twins, capsys
):
    item = grammar_bar._labelled(pieces)
    value = item.text.rindex(pieces[-1][1])
    end = len(item.text)
    base = _reading(item.text, lambda i: True, [RedactionSpan(value, end, "SECRET")])
    head = _reading(item.text, lambda i: not value <= i < end)
    assert grammar_bar.compare_words(base, head, [item]) is (twins is None)
    out = capsys.readouterr().out
    assert (f"accepted (class 5: {twins} clear on main)" in out) is (twins is not None)


def test_a_twin_replaces_one_added_key_at_a_time_in_its_form():
    """A flag key's twins are flags; the other added key keeps its text."""
    item = grammar_bar._labelled(
        [("g", "--"), ("k", "passcode"), ("s", " "), ("v", "abc"), ("g", " "),
         ("k", "DB_PASS"), ("s", "="), ("v", "xyz")]
    )  # fmt: skip
    read = []

    def spans(t, patterns):
        read.append(t)
        return []

    base = types.SimpleNamespace(find_redaction_spans=spans)
    assert grammar_bar._twin_clear(base, SECRET_PATTERNS, item, {len(item.text) - 1})
    assert read[:3] == [
        f"--{twin} abc DB_PASS=xyz" for twin in ("token", "api-key", "password")
    ]
    assert read[3:] == [f"--passcode abc {t}=xyz" for t in grammar_bar._TWINS]


def test_a_lost_key_or_glue_is_accepted_only_as_another_keys_runs_tail(capsys):
    """Main's run from `password=` over the next key is a tail; a span main
    starts at the lost glue itself is not."""
    item = grammar_bar._labelled(
        [("k", "password"), ("s", "="), ("v", "abc"), ("g", ";"), ("k", "DB_PASS"),
         ("s", "="), ("v", "xyz")]
    )  # fmt: skip
    tail = [RedactionSpan(9, item.text.rindex("xyz"), "PASSWORD")]
    assert grammar_bar._a_runs_tail(tail, item, item.text.index(";"))
    assert grammar_bar._a_runs_tail(tail, item, item.text.index("DB_PASS"))
    own = [RedactionSpan(12, 13, "PASSWORD")]
    assert not grammar_bar._a_runs_tail(own, item, 12)
    glue = item.text.index(";")
    none = _reading(item.text, lambda i: False)
    base = _reading(
        item.text, lambda i: False, [RedactionSpan(glue, glue + 1, "SECRET")]
    )
    assert grammar_bar.compare_words(base, none, [item])
    assert "lost: " in capsys.readouterr().out
    base = _reading(item.text, lambda i: False, tail)
    value = _reading(item.text, lambda i: False, [RedactionSpan(9, 12, "PASSWORD")])
    assert not grammar_bar.compare_words(base, value, [item])
    assert "accepted (glue, key, separator)" in capsys.readouterr().out


def test_every_words_text_holds_a_word_part_a_adds():
    texts = grammar_bar.words(12, 50)
    assert len(texts) == 150
    assert all(grammar_bar.holds_an_added_word(item) for item in texts)
    bare = grammar_bar._labelled([("k", "password"), ("s", "="), ("v", "x")])
    with pytest.raises(UsageError):
        grammar_bar.compare_words(None, None, [bare])


@pytest.mark.parametrize("sep", ['": "', '\\": \\"', ": '"])
def test_a_run_from_the_quote_that_opens_a_value_is_a_tail(sep):
    """Main's quoted run starts at its opening quote, escaped or not: a tail;
    one from another separator character is not."""
    item = grammar_bar._labelled(
        [("k", "password"), ("s", sep), ("v", "abc"), ("g", " "), ("k", "DB_PASS"),
         ("s", "="), ("v", "xyz")]
    )  # fmt: skip
    key, end = item.text.index("DB_PASS"), item.text.rindex("xyz")
    quote = len("password") + len(sep) - (2 if sep.startswith("\\") else 1)
    assert grammar_bar._a_runs_tail([RedactionSpan(quote, end, "PASSWORD")], item, key)
    colon = item.text.index(":")
    assert not grammar_bar._a_runs_tail(
        [RedactionSpan(colon, end, "PASSWORD")], item, key
    )


@pytest.mark.parametrize(
    "pre,sep,flag",
    [("--", " ", True), ("me@example.com--", ": ", False), ("--", "=", False),
     ("", " ", False)],
)  # fmt: skip
def test_a_key_is_a_flag_only_after_dashes_with_a_blank_separator(pre, sep, flag):
    item = grammar_bar._labelled(
        [("g", pre), ("k", "PASSCODE"), ("s", sep), ("v", "abc")]
    )
    key = next(re.finditer(r"k+", item.labels))
    assert grammar_bar._a_flag(item, key) is flag


def _main_grammar() -> types.SimpleNamespace:
    """Main's grammar for the bar: this one's sets without the families the
    table adds (``_mains``), read by this module's functions."""
    return types.SimpleNamespace(
        SECRET_PATTERNS=_mains(SECRET_PATTERNS),
        SANITIZER_PATTERNS=_mains(SANITIZER_PATTERNS),
        find_redaction_spans=find_redaction_spans,
        redact_spans=secret_patterns.redact_spans,
    )


def test_a_run_from_a_piece_in_value_position_is_a_tail():
    """Seed 101's texts (the #3276 part A review): `auth_token` is mysql's
    `-p` value, so its run's tail over the escaped `\\n` is a tail."""
    item = grammar_bar.words(101, 854)[2560]
    assert "mysql -pauth_token=" in item.text
    assert not grammar_bar.compare_words(_main_grammar(), secret_patterns, [item])


def test_a_run_from_a_key_out_of_value_position_is_no_tail():
    item = grammar_bar._labelled(
        [("k", "password"), ("s", "="), ("v", "abc"), ("g", ";"), ("k", "DB_PASS"),
         ("s", "="), ("v", "xyz")]
    )  # fmt: skip
    glue = item.text.index(";")
    assert not grammar_bar._a_runs_tail(
        [RedactionSpan(0, glue + 1, "PASSWORD")], item, glue
    )
    client = grammar_bar._labelled(
        [("c", "mysql"), ("g", " -p"), ("k", "auth_token"), ("s", "="), ("v", "x"),
         ("g", ";"), ("k", "DB_PASS"), ("s", "="), ("v", "xyz")]
    )  # fmt: skip
    glue, key = client.text.index(";"), client.text.index("auth_token")
    assert grammar_bar._a_runs_tail(
        [RedactionSpan(key, glue + 1, "TOKEN")], client, glue
    )


#: The part A review's finding 1: the added key's run swallows `token`, and
#: the swallowed view reads its value from after the escaped opening quote,
#: as main does with any key in the added key's place.
_DELIMITED = [
    ("k", "DB_PASS"), ("s", ': \\"'), ("v", "a@b.com"), ("k", "pwd2"), ("s", ": "),
    ("v", "Q9"), ("g", '\\", \\"'), ("k", "token"), ("s", '\\": \\"'), ("v", "10.0.0.5"),
    ("k", "password2"), ("s", ": "), ("v", "12345"), ("g", '\\"'),
]  # fmt: skip


def _losing(lost) -> types.SimpleNamespace:
    """This grammar, but leaving the characters ``lost`` in clear."""
    return types.SimpleNamespace(
        SECRET_PATTERNS=SECRET_PATTERNS,
        SANITIZER_PATTERNS=SANITIZER_PATTERNS,
        redact_spans=secret_patterns.redact_spans,
        find_redaction_spans=lambda t, p: [
            RedactionSpan(i, i + 1, "SECRET")
            for s in find_redaction_spans(t, p)
            for i in range(s.start, s.end)
            if i not in lost
        ],
    )


def test_a_lost_delimiter_of_a_closed_value_is_accepted(capsys):
    """The second build lost the escaped quote before `10.0.0.5` here; the
    added reading joined last loses nothing, and a reading that loses only
    that delimiter is accepted. The quote opens a value closed at the text's
    end, so it is a closed value's delimiter (#3272), the class read first."""
    item = grammar_bar._labelled(_DELIMITED)
    main = _main_grammar()
    assert not grammar_bar.compare_words(main, secret_patterns, [item], strict=True)
    quote = item.text.index('\\"10.0.0.5')
    capsys.readouterr()
    assert not grammar_bar.compare_words(main, _losing(range(quote, quote + 2)), [item])
    assert "accepted (a closed value (#3272)): " in capsys.readouterr().out


def test_a_lost_delimiter_is_refused_where_its_value_is_lost_too():
    item = grammar_bar._labelled(_DELIMITED)
    quote = item.text.index('\\"10.0.0.5')
    head = _losing(range(quote, quote + 3))  # the escaped quote and the value's `1`
    main, edges = _main_grammar(), set(range(quote, quote + 2))
    for patterns in (SECRET_PATTERNS, SANITIZER_PATTERNS):
        old = _mains(patterns)
        assert grammar_bar._edges_hold(
            main, secret_patterns, old, patterns, item, edges
        )
        assert not grammar_bar._edges_hold(main, head, old, patterns, item, edges)
    assert grammar_bar.compare_words(main, head, [item])


# --- #3272's classes: a closed value, and -p after an unclosed quote ----------


def _at(text: str, part: str, kind: str = "PASSWORD") -> RedactionSpan:
    at = text.index(part)
    return RedactionSpan(at, at + len(part), kind)


def test_a_closed_value_loses_its_delimiters_and_mains_run_past_its_close():
    text = '"PASSWORD=no way out", "user=bob"'
    main = [_at(text, 'no way out", "user=bob"')]
    close = text.index('", ')
    assert closed_value_loss(text, main, [_at(text, "no way out")]) == set(
        range(close, len(text))
    )
    # A reading that ends at no close is no closed value.
    assert closed_value_loss(text, main, [_at(text, "no")]) == set()
    # Main's span need not hold the reading: one that starts at the close
    # still read past it (the lists fuzz, seed 12); one after it did not.
    listed = '{"cmd": "PGPASSWORD: [" " ,-phunter2 ,x"]}'
    head, close = [_at(listed, "[")], listed.index('" "')
    past = [_at(listed, '" " ,-phunter2 ,x"')]
    assert closed_value_loss(listed, past, head) == set(
        range(close, close + len('" " ,-phunter2 ,x"'))
    )
    after = [_at(listed, "-phunter2")]
    assert closed_value_loss(listed, after, head) == set()
    curly = "password: \u201cno way out\u201d"
    assert closed_value_loss(
        curly, [_at(curly, "\u201cno")], [_at(curly, "no way out")]
    ) == {curly.index("\u201c")}
    # A closed value the reading exempts leaves no span, so no close is
    # located and nothing is excused: such a row fails the bar (ruling 8).
    exempt = '"secret=null"}{Qab,cd9'
    assert closed_value_loss(exempt, [_at(exempt, 'null"}{Qab,cd9')], []) == set()
    # A span of main's that starts inside the reading is another key's value
    # in the string: what it read past the close is not excused.
    inner = '"PASSWORD=PGPASSWORD: ["]""S3cretQ9 x'
    main = [_at(inner, "PGPASSWORD:"), _at(inner, '["]""S3cretQ9')]
    close = inner.index('"]""')
    assert closed_value_loss(inner, main, [_at(inner, "PGPASSWORD: [")]) == set(
        range(close, close + 4)
    )


def test_a_member_literal_is_its_value_alone():
    text = '{"password":true,"token":null}'
    assert closed_value_loss(text, [_at(text, 'true,"token":null}')], []) == set(
        range(text.index("true"), len(text))
    )
    other = '{"password":truex,"t":1}'
    assert closed_value_loss(other, [_at(other, 'truex,"t":1}')], []) == set()
    # A literal its member does not end, as the grammar reads it, is a run.
    run = '{"password":true,S3cret}'
    assert closed_value_loss(run, [_at(run, "true,S3cret}")], []) == set()
    # After `": `, and escaped, where the grammar reads the literal decoded.
    spaced = '{"password": 12345,"x":1}'
    assert closed_value_loss(
        spaced, [_at(spaced, '12345,"x":1}')], [_at(spaced, "12345")]
    ) == set(range(spaced.index(',"x"'), len(spaced)))
    escaped = '{\\"password\\":true,\\"client_secret\\":\\"a b\\"}'
    lost = 'true,\\"client_secret\\":\\"'
    assert closed_value_loss(
        escaped, [_at(escaped, lost + "a b")], [_at(escaped, "a b")]
    ) == set(range(escaped.index(lost), escaped.index(lost) + len(lost)))
    escaped_run = '{\\"password\\":true,S3cret}'
    assert (
        closed_value_loss(escaped_run, [_at(escaped_run, "true,S3cret}")], []) == set()
    )


def _reads_only_abc() -> types.SimpleNamespace:
    """A head that reads `abc` and nothing else, in any text."""

    def spans(t, patterns):
        return [_at(t, "abc")] if "abc" in t else []

    return types.SimpleNamespace(
        SECRET_PATTERNS=SECRET_PATTERNS,
        SANITIZER_PATTERNS=SANITIZER_PATTERNS,
        find_redaction_spans=spans,
    )


_OPENED = [("g", '"'), ("k", "DB_PASS"), ("s", "="), ("v", "abc")]


@pytest.mark.parametrize(
    "after,fails",
    [
        # Unkeyed, glue before it: the next item, a named limit.
        ([("g", '", "'), ("v", "me@example.com")], False),
        # Keyed where main reads no value on its own (no blank after `:`).
        ([("g", '", '), ("k", "db_pass"), ("s", ":"), ("v", "none")], False),
        # Keyed where main reads one: a lost secret.
        ([("g", '", '), ("k", "token"), ("s", "="), ("v", "S3cretQ9")], True),
        # A client's -p place is never unkeyed.
        ([("g", '" mysql -p'), ("v", "S3cretQ9")], True),
    ],
)
def test_a_value_past_a_close_is_accepted_only_where_its_place_is_not_read(
    after, fails, capsys
):
    """``_its_place_is_read`` (#3272): the head here reads nothing but
    `abc`, so main's reading of the value's own place decides."""
    item = grammar_bar._labelled(_OPENED + after)
    start = item.text.index("abc")
    base = _reading(
        item.text, lambda i: False, [RedactionSpan(start, len(item.text), "PASSWORD")]
    )
    assert grammar_bar.compare_words(base, _reads_only_abc(), [item]) is fails
    out = capsys.readouterr().out
    assert ("lost: " in out) is fails
    assert ("a closed value (#3272)" in out) is not fails


def _escaped(text: str, depth: int) -> str:
    for _ in range(depth):
        text = json.dumps(text)[1:-1]
    return text


@pytest.mark.parametrize("depth", [0, 1, 2, 3])
@pytest.mark.parametrize(
    "line, whole",
    [
        ("mysql -u root -pS3cret", True),
        ("mysql \"a b\" -p'x y'", True),
        ('mysql -e "a\\"b" x', True),
        ("mysql -e 'a\\' b", True),  # `'…'` is literal: its `\\` escapes nothing
        ('"a \'b" c', True),  # an apostrophe inside a pair
        ("it's", False),
        ('mysql -u root "unclosed -pS3cret', False),
        ('mysql -e "token: x" " -pS3cret', False),
        ("mysql \"-p'no way out' -pOther db", False),
        ('"a" \\"b', False),  # an escaped quote outside a pair
        # A `'` with no backslash is of every depth: it never fixes the depth.
        ("mysql -e 'x' -p\"a b\"", True),
        ("'a' \"b\"", True),
        ('\'x \\" y\' "b"', True),
        ('it\'s "b"', False),
        ("'a' \"b", False),
    ],
)
def test_a_line_tokenizes_under_one_quote_form_at_one_escape_level(line, whole, depth):
    """``tokenizes`` (#3355): read once at some escape depth, a line
    tokenizes as its unescaped form does, at every depth."""
    assert tokenizes(_escaped(line, depth)) is whole


def test_a_line_mixing_escape_depths_does_not_tokenize():
    """At no depth do all the quotes pair: one of another depth outside a
    pair does not tokenize, nor does a deeper one that cannot open."""
    inner = _escaped('"a b"', 1)  # `\"a b\"`
    assert tokenizes('{"log": "' + inner + '"}')  # the inner pair is content
    assert not tokenizes(inner + ' "x')  # a depth-0 quote outside a pair
    assert not tokenizes("x " + _escaped('"a', 2) + ' "b"')  # depth 2 first
    assert tokenizes("")


def _reader(part: str, only_from: str = ""):
    """A stub grammar: it covers ``part``, where it first occurs, in a text
    that starts with ``only_from``, else nothing."""

    def read(text: str) -> list:
        if not part or part not in text or not text.startswith(only_from):
            return []
        return [_at(text, part)]

    return read


#: ``loss_classes`` rows (#3355, the review ruling's section 1): a text, what
#: main covers (only in a text starting with the last element, if given),
#: what head covers, and the classes.
_LOSS_CLASS_ROWS = [
    ('mysql -pS3cret"', 'S3cret"', "S3cret", "", ["edge delimiters"]),
    ("mysql -u x -pS3cret", "S3cret", "", "", []),
    # Main read `S3cret` from an earlier client, stepping over the start, on
    # a line that does not tokenize.
    ('mysql -u x mysql"<x y -pS3cret', "S3cret", "", "mysql -u", ["word-end limit"]),
    (
        _escaped('mysql -u x mysql"<x y -pS3cret', 1),
        "S3cret",
        "",
        "mysql -u",
        ["word-end limit"],
    ),
    # On one that does, a value character is never classed (#3379, ruling
    # 1), nor is any loss the word-end limit (ruling 3): the start's own read
    # is the line's.
    ('mysql -u x mysql"<x y" -pS3cret', "S3cret", "", "mysql -u", []),
    (_escaped('mysql -u x mysql"<x y" -pS3cret', 1), "S3cret", "", "mysql -u", []),
    ('mysql -u x mysql"<x y" -pS3cret', 'y" -pS3cret', "S3cret", "mysql -u", []),
    # Main reads it from the start itself, so the start reads it: no class.
    ("echo 'mysql'>log; mysql -u root -pS3cret", "S3cret", "", "", []),
    ('mysql"<x y" -pS3cret', "S3cret", "", "", []),  # no earlier client
    ('mysql -pS3cret y" mysql"<x', "S3cret", "", "", []),  # the start is after
    ('mysql"<x\nmysql -pS3cret', "S3cret", "", "", []),  # on another line
    # Only the closing quote after a value read as closed, past an unpaired
    # quote, is lost: L-C.
    (
        'mysql "x -p\\"S3cret\\"',
        'S3cret\\"',
        "S3cret",
        "",
        ["closed value past an unpaired quote"],
    ),
    ("mysql -u root -pS3cret # it's", "S3cret", "", "", []),
    ('mysql "x -pS3cret', "S3cret", "", "", []),  # a value character
    ('mysql -p\\"S3cret\\"', 'S3cret\\"', "S3cret", "", []),  # it tokenizes
    ('mysql "x -p"S3 cret"', 'S3 cret"', "S3", "", []),  # a value character
]


@pytest.mark.parametrize("text, main, head, only_from, classes", _LOSS_CLASS_ROWS)
def test_a_fuzz_loss_is_classed_or_unclassed(text, main, head, only_from, classes):
    """``loss_classes`` (#3355): edge delimiters alone; the word-end limit;
    a closed value past an unpaired quote (L-C); anything else unclassed."""
    read_base, read_head = _reader(main, only_from), _reader(head)
    old, new = read_base(text), read_head(text)
    gone = covered(old) - covered(new)
    assert gone
    found = grammar_bar.loss_classes(
        secret_patterns, text, old, new, gone, read_base, read_head
    )
    assert found == classes


def _parts(*parts: str):
    """A stub grammar: it covers each of ``parts`` where it first occurs."""

    def read(text: str) -> list:
        return [_at(text, part) for part in parts if part in text]

    return read


#: ``between values`` rows (#3379, the holistic ruling's items 1 and 2): a
#: text, what main covers, what head covers, and whether the loss is the
#: class. The lost run must be, by its own text, blanks and continuations,
#: bare `-p` and `-p` words whole exempt, between two of head's spans on its
#: logical line; a lost value character on a line that tokenizes is never
#: classed.
_BETWEEN_ROWS = [
    ("mysql -pA1 -p3306 -pB2", ["A1 -p3306 -pB2"], ["A1", "B2"], True),
    ("mysql -pA1 -p -pB2", ["A1 -p -pB2"], ["A1", "B2"], True),
    ("mysql -pA1 -p$(cat /x) -pB2", ["A1 -p$(cat /x) -pB2"], ["A1", "B2"], True),
    ('mysql -pA1 "-ptrue" -pB2', ['A1 "-ptrue" -pB2'], ["A1", "B2"], True),
    ("mysql -pA1 x y -pB2", ["A1 x y -pB2"], ["A1", "B2"], False),  # words
    ("mysql -pA1 -pS3cret -pB2", ["A1 -pS3cret -pB2"], ["A1", "B2"], False),
    ("mysql -pA1 password=q9 -pB2", ["A1 password=q9 -pB2"], ["A1", "B2"], False),
    # A reference is exempt only as the whole value (ruling 4).
    ("mysql -pA1 -p$(cat /x)S3 -pB2", ["A1 -p$(cat /x)S3 -pB2"], ["A1", "B2"], False),
    ("mysql -pA1 -p3306", ["A1 -p3306"], ["A1"], False),  # no span after
    ("mysql -p3306 -pB2", ["3306 -pB2"], ["B2"], False),  # no span before
    ("mysql -pA1 -p\n-pB2", ["A1 -p", "-pB2"], ["A1", "B2"], False),  # a newline
    # Past a `\`-newline the second span is on the same logical line; past
    # an escaped backslash and a newline it is not (review finding 2).
    ("mysql -pA1 -p3306 \\\n-pB2", ["A1 -p3306 \\\n-pB2"], ["A1", "B2"], True),
    ("mysql -pA1 -p3306 \\\r\n-pB2", ["A1 -p3306 \\\r\n-pB2"], ["A1", "B2"], True),
    ("mysql -pA1 -p3306 \\\\\n-pB2", ["A1 -p3306 \\\\\n-pB2"], ["A1", "B2"], False),
    # A lost value character (ruling 1): inside a `-p` word's value after a
    # client, on a line that tokenizes; not before a client, nor on a line
    # that does not tokenize.
    ('mysql -p"A1 -p B2"', ["A1 -p B2"], ["A1", "B2"], False),
    ('echo -p"A1 -p B2" mysql', ["A1 -p B2"], ["A1", "B2"], True),
    ('mysql -p"A1 -p B2" "', ["A1 -p B2"], ["A1", "B2"], True),
]


@pytest.mark.parametrize("text, main, head, joined", _BETWEEN_ROWS)
def test_a_join_between_two_values_is_between_values(text, main, head, joined):
    """``between values`` (#3379): the lost run lies between two of head's
    spans on its logical line and is, by its own text, blanks, bare `-p` and
    exempt `-p` words; no value character is lost."""
    read_base, read_head = _parts(*main), _parts(*head)
    old, new = read_base(text), read_head(text)
    gone = covered(old) - covered(new)
    assert gone
    found = grammar_bar.loss_classes(
        secret_patterns, text, old, new, gone, read_base, read_head
    )
    assert found == (["between values"] if joined else [])


#: ``key before a value`` rows (#3379, the holistic addendum): a text, what
#: main covers, what head covers, and the classes. The lost run must be, by
#: its own text, a key and its separator between optional blanks, followed
#: by a span of head's, and not itself in value position.
_STOP_ROW = 'x mysql\\"<x \\"-p password=y\\\\\\n-p\\"Q r\\"'
_KEY_ROWS = [
    ("x key=VALUE", ["key=VALUE"], ["VALUE"], ["key before a value"]),
    ("mysql -u root password=Q9", [" password=Q9"], ["Q9"], ["key before a value"]),
    # The variant's stop-rule row: main read the key through the quotes.
    (
        _STOP_ROW,
        [' password=y\\\\\\n-p\\"Q r'],
        ['y\\\\\\n-p\\"Q r\\"'],
        ["key before a value"],
    ),
    # Refused: a `-p` value (``_value_lost``), a run in value position, a run
    # holding a value character, a run no span of head's follows.
    ('mysql "-p password=Q9" db', [" password=Q9"], ["Q9"], []),
    ("password: token=def", ["token=def"], ["def"], []),
    (_STOP_ROW, [' password=y\\\\\\n-p\\"Q r'], ['\\\\\\n-p\\"Q r\\"'], []),
    ("x key= ; VALUE", ["key="], ["VALUE"], []),
]


@pytest.mark.parametrize("text, main, head, classes", _KEY_ROWS)
def test_a_lost_key_before_a_value_is_its_class(text, main, head, classes):
    """``key before a value`` (#3379): it reads neither grammar."""

    def unread(t):
        raise AssertionError(t)

    old, new = _parts(*main)(text), _parts(*head)(text)
    gone = covered(old) - covered(new)
    assert gone
    found = grammar_bar.loss_classes(
        secret_patterns, text, old, new, gone, unread, unread
    )
    assert found == classes


#: The holistic ruling's two password rows (#3379, items 1 and 7): at every
#: depth a lost password character on them is a lost value.
_VALUE_FIXTURES = [
    ('mysql "-p "-p -p$(cat /x)S3cret -p"Q \\\nr"', "S3cret"),
    ('mysqldump -u root mysql"<x.sql" -p"Q r" db', "Q r"),
]


@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize("row, secret", _VALUE_FIXTURES)
def test_a_lost_password_on_the_ruling_rows_is_a_lost_value(row, secret, depth):
    text = _escaped(row, depth)
    at = text.index(secret)
    lost = list(range(at, at + len(secret)))
    assert grammar_bar._value_lost(secret_patterns, text, 0, lost)


_TWO_LINES = 'mysql -pA1 -p3306 -pB2\nmysql -u x mysql"<x y -pS3cret'


@pytest.mark.parametrize(
    "text, classes",
    [
        # Each logical line takes its own class (review finding 5).
        (_TWO_LINES, ["between values", "word-end limit"]),
        # A line no class holds leaves the loss unclassed.
        (_TWO_LINES + "\nmysql -pA2 x -pB3", []),
    ],
)
def test_each_logical_line_takes_its_own_class(text, classes):
    """``loss_classes`` (#3379, review finding 5): each logical line holding
    a lost character takes its own class, and every line must take one.
    Main's stub reads `S3cret` from any text but the redirect-form start's."""

    def read_base(t):
        parts = ["A1 -p3306 -pB2", "A2 x -pB3"]
        parts += [] if t.startswith('mysql"<') else ["S3cret"]
        return sorted((_at(t, p) for p in parts if p in t), key=lambda s: s.start)

    read_head = _parts("A1", "B2", "A2", "B3")
    old, new = read_base(text), read_head(text)
    gone = covered(old) - covered(new)
    found = grammar_bar.loss_classes(
        secret_patterns, text, old, new, gone, read_base, read_head
    )
    assert found == classes


@pytest.mark.parametrize(
    "text, at, start",
    [
        ("a\nb", 2, 2),
        ("a \\\nb", 4, 0),
        ("a \\\r\nb \\\nc", 9, 0),
        ("a\nb \\\nc", 6, 2),
        ("a \\\n\nb", 5, 5),
        # An even run is escaped backslashes (review finding 2).
        ("a \\\\\nb", 5, 5),
        ("a \\\\\r\nb", 6, 6),
        ("a \\\\\\\nb", 6, 0),
    ],
)
def test_a_logical_line_runs_back_over_continuations(text, at, start):
    assert grammar_bar._logical_start(text, at) == start


@pytest.mark.parametrize(
    "text, start, end",
    [
        ("a", 0, 1),
        ("a \\\nb\nc", 0, 5),
        ("a \\\r\nb", 0, 6),
        ("a \\\\\nb", 0, 4),
        ("a\nb \\\nc", 2, 7),
    ],
)
def test_a_logical_line_runs_on_over_continuations(text, start, end):
    assert grammar_bar._logical_end(text, start) == end


@pytest.mark.parametrize(
    "line, words",
    [
        ('mysql -p"Q r" db', ["mysql", '-p"Q r"', "db"]),
        ('"-p "-p -p$(cat /x)S3 x', ['"-p "-p', "-p$(cat /x)S3", "x"]),
        ('\\"-p a\\" -p\\"x\\"y', ['\\"-p a\\"', '-p\\"x\\"y']),
        ('-p"a\\"b c" d', ['-p"a\\"b c"', "d"]),  # an escaped quote is content
        ("-p$(a $(b) c", ["-p$(a", "$(b)", "c"]),  # no expression past an opening
        ("-p'a \"b' c", ["-p'a \"b'", "c"]),
        ("-p{{ .Values.pw }} -p$(a \\\nb)", ["-p{{ .Values.pw }}", "-p$(a \\\nb)"]),
    ],
)
def test_a_line_splits_into_shell_words(line, words):
    """``_words`` (#3379): a quote pairs with the same quote after as many
    backslashes, and a spaced expression is one run of its word."""
    assert [line[a:b] for a, b in grammar_bar._words(line)] == words


def test_an_unclassed_fuzz_loss_fails_the_diff(capsys):
    """In a fuzz family (``classed``) an unclassed loss fails the run and is
    printed UNCLASSED; a classed one is printed with its class and does not."""
    lost, kept = "mysql -u x -pS3cret", 'mysql -u x mysql"<x y -pS3cret'

    def base_spans(t, patterns):
        return [_at(t, "S3cret")] if t.startswith("mysql -u") else []

    base = types.SimpleNamespace(
        SECRET_PATTERNS=SECRET_PATTERNS,
        SANITIZER_PATTERNS=SANITIZER_PATTERNS,
        find_redaction_spans=base_spans,
        redact_spans=redact_spans,
        **{
            name: getattr(secret_patterns, name)
            for name in ("_MYSQL_CLIENT", "_PORT", "_STATUS", "_OPENS", "_REFERENCE")
        },
    )
    head = types.SimpleNamespace(
        SECRET_PATTERNS=SECRET_PATTERNS,
        SANITIZER_PATTERNS=SANITIZER_PATTERNS,
        find_redaction_spans=lambda t, patterns: [],
        redact_spans=redact_spans,
    )
    assert not grammar_bar._compare(base, head, [(kept, kept, None)], True, True)
    assert "(word-end limit)" in capsys.readouterr().out
    assert grammar_bar._compare(base, head, [(lost, lost, None)], True, True)
    assert f"lost: {lost!r} (UNCLASSED)" in capsys.readouterr().out
