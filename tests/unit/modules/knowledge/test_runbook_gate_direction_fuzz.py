"""#3296 G1: the runbook gate's direction fuzz (``tests/eval/runbook_gate/
direction_fuzz.py``) and the baseline it commits. The whole fuzz runs in CI
only on a change to a file the gate loads or to the tool (``ci``, in the
Code Quality job). Here: the baseline was captured on the gate source the
tree has, so a change to any file the gate loads fails until ``capture``
runs; a sample of texts, every shipped body and every #3295 row still take
their recorded verdicts (a check that the verdicts recorded are this gate's,
not coverage); the tool's compare, in process; and when CI judges."""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
import sys

import pytest

from tests.eval.runbook_gate import direction_fuzz as fuzz

pytestmark = pytest.mark.unit


@pytest.fixture(scope="module")
def baseline() -> dict:
    return json.loads(fuzz.BASELINE.read_text())


@pytest.fixture(scope="module")
def generated() -> list:
    return fuzz.items()


@pytest.fixture(scope="module")
def committed(baseline, generated) -> dict:
    return fuzz._by_identity(generated, baseline)


# --- the baseline is this generator's, read by this gate --------------------------


def test_the_baseline_was_read_on_this_generator(baseline, generated):
    """The digest covers each text's identity and text, in order: a swapped
    or edited entry changes it, which a count would not see."""
    assert baseline["texts"] == len(generated)
    assert baseline["digest"] == fuzz.digest(generated)
    swapped = generated[:]
    swapped[0], swapped[1] = swapped[1], swapped[0]
    assert fuzz.digest(swapped) != baseline["digest"]


def test_the_counts_a_review_reads_are_the_encoded_verdicts(baseline, generated):
    table = baseline["signatures"]
    verdicts = fuzz.decode(baseline["verdicts"], table)
    assert fuzz.encode(verdicts, table) == baseline["verdicts"]
    assert fuzz.per_context(generated, verdicts, table) == baseline["per_context"]


def test_the_baseline_was_captured_on_this_gate(baseline):
    """Every ``faultmaven`` file the gate loads, by path and bytes: a change
    to any of them may move a verdict, which only the whole fuzz can tell."""
    assert baseline["gate_source"] == fuzz.gate_source(), (
        "a file the gate loads changed since the baseline: run "
        "`python -m tests.eval.runbook_gate.direction_fuzz capture` "
        "(after another such PR merged: rebase first, then capture)"
    )


def _sample(generated: list) -> list:
    """Each (prefix, context) pair and each (remainder, context) pair once,
    and every URL cell with every token: a check that the recorded verdicts
    are this gate's (a baseline edited by hand), not coverage; a move can
    live in one remainder, one class of prefixes and one context."""
    by_key = {(i.context, i.prefix, i.remainder): i for i in generated}
    prefixes = sorted({c for p in fuzz.PRE for c in fuzz._cased(p)})
    chosen = {}
    for context in fuzz.CTX:
        for n, prefix in enumerate(prefixes):
            item = by_key[(context, prefix, fuzz.REM[n % len(fuzz.REM)])]
            chosen[item.identity] = item
        for n, remainder in enumerate(fuzz.REM):
            item = by_key[(context, prefixes[n % len(prefixes)], remainder)]
            chosen[item.identity] = item
    for item in generated:
        if item.context.startswith(("cell:", "shape:")):
            chosen[item.identity] = item
    return list(chosen.values())


def test_the_gate_gives_the_sample_its_baseline_verdict(generated, committed):
    """The recorded verdicts are what this gate gives."""
    sample = _sample(generated)
    found = fuzz.judge([i.text for i in sample], 1)
    moved = [
        i.identity.replace("\x1f", " | ")
        for i, verdict in zip(sample, found)
        if committed[i.identity] != verdict
    ]
    assert not moved, f"{len(moved)} moved, e.g. {moved[:5]}: run capture"


def test_the_gate_gives_every_body_and_row_its_baseline_verdict(baseline):
    new = fuzz.reading([], 1)
    old = {k: baseline["signatures"][v] for k, v in baseline["fixed"].items()}
    assert {k: new["signatures"][v] for k, v in new["fixed"].items()} == old


# --- the generator's contexts ------------------------------------------------------


def _contexts() -> list:
    cells = [(n, lambda t, tp=tp: tp.replace("{t}", t)) for n, tp in fuzz._cells()]
    shapes = [
        (n, lambda t, tp=fuzz.shape_template(n): tp.replace("{t}", t))
        for n in sorted({n for n, _, _ in fuzz._shape_cells()})
    ]
    return [
        (n, make)
        for n, make in list(fuzz.CTX.items()) + cells + shapes
        if n not in _FIXED_ERROR_OF_ANOTHER_TYPE
    ]


#: Contexts whose token's line holds a fixed real detection of another type,
#: glued to the URL so that only the set's masked round finds it (#3296 G2a,
#: Fable's ruling change 4: a merged span's head that no shape on its own
#: finds). Its error is its own type's; the token's finding is the URL's.
_FIXED_ERROR_OF_ANOTHER_TYPE = {"shape:masked:0", "shape:masked:1"}
_URL_TYPES = {"CREDENTIAL_URL", "DATABASE_URL"}


def _types(messages: set) -> set:
    return {kind for m in messages for _, kind, _ in fuzz.triples(m)}


def test_a_fixed_error_of_another_type_leaves_the_tokens_finding_its_own():
    """The fixed part's messages are one error, not a URL's, the same for
    every token; the token adds one URL message: a warning for a placeholder,
    an error for a real one."""
    for context in _FIXED_ERROR_OF_ANOTHER_TYPE:
        make = fuzz.shape_template(context).replace
        readings = {t: _messages(make("{t}", t)) for t in ("xxx", fuzz.R24, "hunter2")}
        fixed = set.intersection(*readings.values())
        assert len(fixed) == 1 and next(iter(fixed)).startswith("E")
        assert not _types(fixed) & _URL_TYPES
        placeholder = readings["xxx"] - fixed
        real = readings[fuzz.R24] - fixed
        assert len(placeholder) == len(real) == 1
        assert next(iter(placeholder)).startswith("W")
        assert next(iter(real)).startswith("E")
        assert _types(placeholder) == _types(real) <= _URL_TYPES


#: Contexts whose token's line holds a fixed placeholder URL the gate reads on
#: its own since #3303 (a list's first URL; Fable's ruling B/C): it may give
#: warnings there, never an error, and the token adds one message at most. A
#: placeholder token's warning of the fixed URL's type is the same message
#: there, so it moves unseen; the ruling reads the class whole.
_FIXED_URL_ON_THE_TOKENS_LINE = {"list_ref2", "list_ref2b"}


def _messages(text: str) -> set:
    return set(fuzz.verdict(text).split("\n")) - {""}


def _no_fixed_finding_shares_the_tokens_line(make, fixed_url=False) -> bool:
    lines = make("\0").split("\n")
    at = next(i for i, line in enumerate(lines) if "\0" in line)
    fixed = _messages(make("").split("\n")[at]) if fixed_url else set()
    if any(m.startswith("E") for m in fixed):
        return False  # a fixed error on the token's line
    for token in ("xxx", fuzz.R24, ""):
        if len(_messages(make(token).split("\n")[at]) - fixed) > 1:
            return False  # two messages of the token's on its line
    rest = "\n".join(l for i, l in enumerate(make("xxx").split("\n")) if i != at)
    return all(
        fuzz.finding(line.split("\t", 1)[1], line[0] == "E")[0] == "shape"
        for line in fuzz.verdict(rest).split("\n")
        if line
    )


def test_no_fixed_finding_shares_the_tokens_line():
    """The gate names a shape finding by its lines and a keyed one by its
    pattern alone, so a context's fixed part gives no keyed finding, and the
    token's line gives one message at most whatever the token."""
    bad = [
        n
        for n, make in _contexts()
        if not _no_fixed_finding_shares_the_tokens_line(
            make, n in _FIXED_URL_ON_THE_TOKENS_LINE
        )
    ]
    assert not bad
    assert _FIXED_URL_ON_THE_TOKENS_LINE <= {n for n, _ in _contexts()}
    # Positive control: a fixed credential on the token's line is caught.
    for fixed_url in (False, True):
        assert not _no_fixed_finding_shares_the_tokens_line(
            lambda t: f"https://u:{t}@h https://v:hunter2@h2", fixed_url
        )


#: The placeholder remainders, pinned: widening the class is an edit here too.
_PLACEHOLDER_REMAINDERS_SHA = (
    "6c427687495476dedbaf00a33dae88b3deac23d36b74f1b3553129c6e2f8cff9"
)


def test_the_placeholder_classes_are_the_generators_own():
    pinned = "\x1e".join(sorted(fuzz.PLACEHOLDER_REMAINDERS)).encode()
    assert hashlib.sha256(pinned).hexdigest() == _PLACEHOLDER_REMAINDERS_SHA
    assert fuzz.PLACEHOLDER_REMAINDERS < set(fuzz.REM)
    real = {"hunter2", "Pr0dPassw0rd", fuzz.R24, fuzz.R40, "$uperS3cret", "!Pr0dPass"}
    assert not real & fuzz.PLACEHOLDER_REMAINDERS
    assert fuzz.NO_CREDENTIAL_CONTEXTS == set(fuzz.CTX) - {"twourl", "atslash"}
    assert set(fuzz.CELL_TOKENS) <= set(fuzz.REM)
    for shape, (templates, placeholders, reals) in fuzz.SHAPES.items():
        assert templates and reals and not set(placeholders) & set(reals), shape
        assert all("{t}" in template for template in templates), shape


# --- the verdict and its direction -----------------------------------------------

_REAL_URL = "https://u:Pr0dPassw0rd@h"
_PLACEHOLDER_URL = "https://u:<password>@h"


def test_an_error_and_its_warning_are_one_finding():
    error = fuzz.verdict(_REAL_URL)
    warning = fuzz.verdict(_PLACEHOLDER_URL)
    assert error.startswith("E\t") and warning.startswith("W\t")
    assert {f[1:] for f in fuzz.triples(error)} == {
        f[1:] for f in fuzz.triples(warning)
    }
    assert fuzz.direction(error, warning) == "lenient"
    assert fuzz.direction(warning, error) == "strict"
    assert fuzz.direction(error, "") == "lenient"
    assert fuzz.direction("", warning) == "strict"


def test_one_of_two_detections_on_a_line_weakened_is_lenient():
    """The gate gives one message per type and level: two URLs on one line,
    one of them turned placeholder, keep the error and gain a warning."""
    old = fuzz.verdict("https://u:hunter2@h https://v:Pr0dPassw0rd@h2")
    new = fuzz.verdict("https://u:hunter2@h https://v:<password>@h2")
    assert old.count("\n") == 0 and new.count("\n") == 1
    assert fuzz.direction(old, new) == "lenient"
    assert fuzz.direction(new, old) == "strict"


def test_every_name_is_unique(generated, baseline):
    identities = [i.identity for i in generated] + list(baseline["fixed"])
    assert len({fuzz.name(i) for i in identities}) == len(identities)


def test_a_lenient_move_on_a_text_the_gate_refused_is_never_a_placeholders():
    """A prefix and a placeholder remainder can be a literal password: the
    class admits ``pg | apikey | ""``, but the gate refuses it."""
    key = "pg\x1fapikey\x1f"
    old = fuzz.verdict("postgres://app:apikey@db:5432/app")
    assert old.startswith("E\t") and fuzz.placeholder_class("pg", "apikey", "")
    (move,) = fuzz.moves({key: old}, {key: ""}, {key: True})
    assert move.direction == "lenient" and not move.placeholder
    accepted, refused = fuzz.gate([move], _names(fuzz.name(key)), 0, 0, True)
    assert not accepted and "owner ruling required" in refused[0]


def test_a_finding_dropped_beside_one_kept_is_lenient():
    both = fuzz.verdict(
        _REAL_URL + "\nexport AWS_SECRET_ACCESS_KEY=" + "aB3dE5gH7jK9" * 3 + "abcd"
    )
    one = fuzz.verdict(_REAL_URL)
    assert both.count("\n") == 1 and one.count("\n") == 0
    assert fuzz.direction(both, one) == "lenient"


def _shape(level: str, lines: str, kind: str = "CREDENTIAL_URL") -> str:
    """A shape message as the gate words it, on ``lines`` (``line 4``, ...)."""
    if level == "E":
        return (
            f"E\tSecurity: hardcoded credential: a URL with a password on {lines} "
            f"({kind}). Replace it with a placeholder such as <PASSWORD>, and "
            "rotate the credential."
        )
    return (
        f"W\tSecurity: a URL with a password on {lines} ({kind}) is a placeholder "
        "or holds no credential (not blocking)"
    )


def _sig(*messages: str) -> str:
    return "\n".join(sorted(messages))


def test_a_finding_is_a_level_type_and_line_in_each_form_the_gate_writes():
    assert fuzz.triples(_shape("E", "line 4")) == {("E", "CREDENTIAL_URL", "4")}
    assert fuzz.triples(_shape("W", "lines 4, 9 and 12", "DATABASE_URL")) == {
        ("W", "DATABASE_URL", line) for line in ("4", "9", "12")
    }
    assert fuzz.triples(_shape("E", "lines 1, 2 and 40 more")) == {
        ("E", "CREDENTIAL_URL", line) for line in ("1", "2", "+40")
    }
    keyed = fuzz.verdict('password = "Pr0dPassw0rd"')
    assert keyed and all(t[2] == "-" for t in fuzz.triples(keyed))
    # the gate's own words, on every form it writes
    many = "\n".join(f"https://u{i}:Pr0dPassw0rd@h" for i in range(14))
    assert ("E", "CREDENTIAL_URL", "+4") in fuzz.triples(fuzz.verdict(many))


def test_a_line_list_worded_otherwise_is_no_move():
    one = _sig(_shape("E", "lines 1 and 2"))
    two = _sig(_shape("E", "line 1"), _shape("E", "line 2"))
    assert one != two and not fuzz.moves({"k": one}, {"k": two}, {"k": True})


def test_each_class_of_move():
    error, warning = _shape("E", "line 1"), _shape("W", "line 1")
    kept = _shape("E", "line 2")
    assert fuzz.direction(_sig(warning), _sig(error)) == "strict"
    assert fuzz.direction("", _sig(warning)) == "strict"
    retyped = _shape("E", "line 1", "DATABASE_URL")
    assert fuzz.direction(_sig(error), _sig(retyped)) == "retype"
    # an error that is a warning of its type and line, beside an error kept
    # on the token's line (line 2): its own credential is still refused
    token = frozenset({"2"})
    assert (
        fuzz.direction(_sig(error, kept), _sig(warning, kept), token)
        == "weakened-beside-own-error"
    )
    # the weakened line the token's, or no token (a body, a row): lenient
    assert fuzz.direction(_sig(error, kept), _sig(warning, kept)) == "lenient"
    assert fuzz.direction(
        _sig(error, kept), _sig(warning, kept), frozenset({"1", "2"})
    ) == ("lenient")
    # no error kept, another line, another type, or a dropped warning: lenient
    assert fuzz.direction(_sig(error), _sig(warning)) == "lenient"
    assert fuzz.direction(_sig(error, kept), _sig(_shape("W", "line 3"), kept)) == (
        "lenient"
    )
    assert (
        fuzz.direction(
            _sig(error, kept), _sig(_shape("W", "line 1", "DATABASE_URL"), kept)
        )
        == "lenient"
    )
    assert fuzz.direction(_sig(warning, kept), _sig(kept)) == "lenient"
    assert fuzz.direction(_sig(error, kept), _sig(kept)) == "lenient"
    # an error dropped beside a warning it already had is not weakened
    assert fuzz.direction(_sig(error, kept, warning), _sig(kept, warning)) == (
        "lenient"
    )


def test_a_credential_leaving_the_errors_is_never_retype_or_weakened():
    """A move is ``retype`` only on a numbered line, one gone finding to one
    added, of a type the line lacked; it is weakened only beside a credential
    error the text keeps (#3303 Q2, #3296: its own detection)."""
    keyed = fuzz.verdict('password = "Pr0dPassw0rd"')
    destructive = fuzz.verdict("rm -rf /")
    assert keyed.startswith("E\t") and destructive.startswith("E\t")
    assert fuzz.direction(keyed, destructive) == "lenient"
    credential, database = _shape("E", "line 1"), _shape("E", "line 1", "DATABASE_URL")
    assert (
        fuzz.direction(
            _sig(credential, _shape("W", "line 1", "DATABASE_URL")), _sig(database)
        )
        == "lenient"
    )
    third = _shape("E", "line 1", "AWS_ACCESS_KEY")
    assert fuzz.direction(_sig(credential, database), _sig(third)) == "lenient"
    url = "https://u:Pr0dPassw0rd@h"
    old = fuzz.verdict(f"rm -rf /\n{url}")
    new = fuzz.verdict("rm -rf /\nhttps://u:<password>@h")
    assert fuzz.direction(old, new) == "lenient"


def test_a_line_listed_in_one_and_counted_in_the_other_is_compared_fairly():
    """The gate lists ten lines, then counts: a line added above shifts the
    listed ones, which is strict, and a count that falls is lenient."""
    urls = [f"https://u{i}:Pr0dPassw0rd@h" for i in range(14)]
    old = fuzz.verdict("\n".join(["x"] + urls))
    new = fuzz.verdict("\n".join(["https://v:Pr0dPassw0rd@h"] + urls))
    assert "more" in old and "more" in new
    assert fuzz.direction(old, new) == "strict"
    assert fuzz.direction(new, old) == "lenient"
    fewer = fuzz.verdict("\n".join(["x"] + urls[:-1]))
    assert fuzz.direction(old, fewer) == "lenient"
    assert set(fuzz.DIRECTIONS) == {
        "strict",
        "retype",
        "weakened-beside-own-error",
        "lenient",
    }


def _gate_internals_named(source: str) -> set:
    from faultmaven.modules.knowledge.domain.services import runbook_validator

    private = {n for n in vars(runbook_validator) if n.startswith("_")}
    private -= {n for n in private if n.startswith("__")}
    return {n for n in private if re.search(rf"(?<![\w.]){re.escape(n)}\b", source)}


def test_the_tool_names_no_gate_internal():
    """The verdict clears every cache the gate holds without naming one, and
    no tool file names a private name of the gate, so retiring one is no tool
    change (#3303 ruling, Q2)."""
    for path in fuzz.TOOL:
        source = (fuzz.REPO / path).read_text()
        assert not _gate_internals_named(source), path
        assert set(re.findall(r"runbook_validator\.(\w+)", source)) <= {
            "find_security_hazards"
        }
    # Positive control: a name the gate holds today is caught.
    assert _gate_internals_named("reads _masks beside it") == {"_masks"}


# --- the capture's gate -----------------------------------------------------------


def _move(identity: str, direction: str, placeholder: bool) -> fuzz.Move:
    return fuzz.Move(identity, "old", "new", direction, placeholder)


def _names(*keys: str, reason: str = "named") -> fuzz.Names:
    return fuzz.named([f"{key}={reason}" for key in keys])


_NONE = fuzz.Names({}, [])


def test_capture_refuses_an_unnamed_move_and_accepts_a_named_one():
    strict = _move("url\x1fghp_\x1fxxx", "strict", True)
    accepted, refused = fuzz.gate([strict], _NONE, 0, 0, True)
    assert refused and "not named" in refused[0]
    key = fuzz.name(strict.identity)
    names = _names(key, reason="the plan names it")
    accepted, refused = fuzz.gate([strict], names, 0, 0, True)
    assert not refused
    assert accepted[key]["direction"] == "strict"
    assert accepted[key]["reason"] == "the plan names it"


def test_capture_takes_a_named_lenient_move_only_on_a_placeholder():
    placeholder = _move("url\x1fghp_\x1fxxx", "lenient", True)
    real = _move("url\x1fghp_\x1fhunter2", "lenient", False)
    names = _names(*(fuzz.name(m.identity) for m in (placeholder, real)))
    accepted, refused = fuzz.gate([placeholder, real], names, 0, 0, True)
    assert list(accepted) == [fuzz.name(placeholder.identity)]
    assert len(refused) == 1 and "owner ruling required" in refused[0]


def test_capture_refuses_an_extension_beside_a_product_change():
    assert fuzz.gate([], _NONE, 5, 0, True)[1]
    assert fuzz.gate([], _NONE, 0, 5, True)[1]
    assert not fuzz.gate([], _NONE, 5, 5, False)[1]


def test_a_name_matching_no_move_is_a_usage_error():
    with pytest.raises(fuzz.UsageError):
        fuzz.gate([], _names("deadbeef", reason="why"), 0, 0, False)
    with pytest.raises(fuzz.UsageError):
        fuzz.named(["deadbeef"])


def test_a_selector_accepts_its_class_in_the_contexts_it_globs():
    moves = [
        _move("cell:database:sep1:user:host\x1f\x1fxxx", "strict", True),
        _move("cell:database:sep2:user:host\x1f\x1fxxx", "strict", True),
        _move("cell:database:sep2:none:host\x1f\x1fxxx", "retype", True),
    ]
    names = fuzz.named(["strict:cell:database:*=#3303 plan, empty users"])
    accepted, refused = fuzz.gate(moves, names, 0, 0, True)
    assert len(refused) == 1 and "retype move not named" in refused[0]
    (record,) = accepted.values()
    assert record["moves"] == 2 and record["reason"] == "#3303 plan, empty users"
    assert record["real"] == 0
    assert record["names"] == fuzz._names_digest(
        [fuzz.name(m.identity) for m in moves[:2]]
    )
    # a name is read before a selector
    names = fuzz.named(
        [f"{fuzz.name(moves[0].identity)}=by name", "strict:cell:*=by class"]
    )
    accepted, refused = fuzz.gate(moves[:2], names, 0, 0, True)
    assert accepted[fuzz.name(moves[0].identity)]["reason"] == "by name"
    assert accepted["strict:cell:*"]["moves"] == 1
    # a selector whose every move a name took is a usage error
    names = fuzz.named(
        [f"{fuzz.name(moves[0].identity)}=by name", "strict:cell:database:sep1*=x"]
    )
    with pytest.raises(fuzz.UsageError, match="takes no move"):
        fuzz.gate(moves[:2], names, 0, 0, True)


def test_a_body_or_a_row_is_taken_by_its_name_only():
    """So the record holds its identity (#3303 ruling, Q3: by name)."""
    row = _move("row:URL_MUST_NOT_MATCH[3]@abc", "strict", False)
    with pytest.raises(fuzz.UsageError, match="matches no move"):
        fuzz.gate([row], fuzz.named(["strict:*=plan"]), 0, 0, True)
    accepted, refused = fuzz.gate([row], _names(fuzz.name(row.identity)), 0, 0, True)
    assert not refused
    assert accepted[fuzz.name(row.identity)]["identity"] == row.identity


def test_a_selector_records_how_many_of_its_moves_are_real():
    real = _move("esc_x\x1fghp_\x1fhunter2", "lenient", False)
    placeholder = _move("esc_x\x1fghp_\x1fxxx", "lenient", True)
    names = fuzz.named(["lenient:esc_x=#3303 Q1, issuecomment-7512708994"])
    accepted, refused = fuzz.gate([real, placeholder], names, 0, 0, True)
    assert not refused
    record = accepted["lenient:esc_x"]
    assert (record["moves"], record["real"]) == (2, 1)


def test_a_selector_matching_nothing_or_malformed_is_a_usage_error():
    move = _move("url\x1fghp_\x1fxxx", "strict", True)
    with pytest.raises(fuzz.UsageError):
        fuzz.gate([move], fuzz.named(["lenient:url=why"]), 0, 0, False)
    with pytest.raises(fuzz.UsageError):
        fuzz.gate([move], fuzz.named(["strict:pg=why"]), 0, 0, False)
    for value in ("loose:url=why", "strict:=why", "strict:url="):
        with pytest.raises(fuzz.UsageError):
            fuzz.named([value])


def test_a_lenient_move_on_a_real_credential_needs_a_posted_ruling():
    """The tool records the owner's ruling and never makes one: a lenient move
    on a text that is not a placeholder's is taken only by a reason citing a
    posted ruling, by name or by selector."""
    real = _move("esc_x\x1fghp_\x1fhunter2", "lenient", False)
    for reason in ("the plan names it", "#3303 Q1", "issuecomment-1", "comment 12"):
        for names in (
            _names(fuzz.name(real.identity), reason=reason),
            fuzz.named([f"lenient:esc_x={reason}"]),
        ):
            accepted, refused = fuzz.gate([real], names, 0, 0, True)
            assert not accepted and "owner ruling required" in refused[0]
    for reason in (
        "#3303 Q1, issuecomment-7512708994",
        "ruled in #3303 comment 7512708994",
    ):
        for names in (
            _names(fuzz.name(real.identity), reason=reason),
            fuzz.named([f"lenient:esc_x={reason}"]),
        ):
            accepted, refused = fuzz.gate([real], names, 0, 0, True)
            assert accepted and not refused


def test_an_accept_file_holds_one_value_a_line(tmp_path):
    path = tmp_path / "accept.txt"
    path.write_text("# #3303\n\n  # cells\nstrict:cell:*=plan\n abc=why \n")
    assert fuzz.accept_file(str(path)) == ["strict:cell:*=plan", "abc=why"]


def test_a_name_given_twice_with_two_reasons_is_a_usage_error():
    assert fuzz.named(["abc=why", "abc=why"]).names == {"abc": "why"}
    with pytest.raises(fuzz.UsageError):
        fuzz.named(["abc=ruled issuecomment-123456789", "abc=plan"])


def test_the_classes_judge_a_text_wholly():
    assert fuzz.placeholder_class("url", "ghp_", "xxx")
    assert not fuzz.placeholder_class("url", "ghp_", "hunter2")
    assert not fuzz.placeholder_class("twourl", "ghp_", "xxx")
    assert fuzz.placeholder_class("cell:credential:sep0:user:host", "", "<token>")
    assert not fuzz.placeholder_class("cell:credential:sep0:user:host", "", fuzz.R24)


# --- when CI judges every text ----------------------------------------------------


def test_ci_judges_every_text_on_a_gate_or_tool_change_or_an_unknown_diff():
    """The files CI filters on are the ones ``gate_source`` hashes, read the
    same way, so the two cannot drift."""
    gate = fuzz.gate_files()
    assert "faultmaven/modules/knowledge/domain/services/runbook_validator.py" in gate
    assert all(path.startswith("faultmaven/") for path in gate)
    assert fuzz.must_judge(None, gate)
    assert fuzz.must_judge(["docs/x.md", gate[0]], gate)
    assert fuzz.must_judge(["tests/eval/runbook_gate/rows_3293.py"], gate)
    assert not fuzz.must_judge([], gate)
    assert not fuzz.must_judge(["docs/x.md", "faultmaven/main.py"], gate)


def test_ci_reads_no_diff_outside_a_pull_request_or_a_merge_group(monkeypatch):
    monkeypatch.setenv("EVENT_NAME", "push")
    monkeypatch.setenv("PR_BASE", "abc")
    assert fuzz._base() is None and fuzz._changed(None) is None
    monkeypatch.setenv("EVENT_NAME", "pull_request")
    monkeypatch.setenv("PR_BASE", "")
    monkeypatch.delenv("MQ_BASE", raising=False)
    assert fuzz._base() is None


# --- a change's baseline against its base's (``settled``, #3296 G2a) ------------

_SETTLED = [
    fuzz.Item("url", "ghp_", "xxx", "https://u:ghp_xxx@h"),
    fuzz.Item("url", "ghp_", "hunter2", "https://u:ghp_hunter2@h"),
]


def _baseline(verdicts: list, accepted: dict) -> dict:
    table = sorted(set(verdicts))
    return {
        "texts": len(_SETTLED),
        "digest": fuzz.digest(_SETTLED),
        "signatures": table,
        "verdicts": fuzz.encode(verdicts, table),
        "fixed": {},
        "accepted": accepted,
    }


def _record(item: fuzz.Item, direction: str, reason: str) -> dict:
    where = item.identity.replace("\x1f", " | ")
    return {
        fuzz.name(item.identity): {
            "identity": where,
            "direction": direction,
            "reason": reason,
        }
    }


_E, _W = fuzz.verdict(_REAL_URL), fuzz.verdict(_PLACEHOLDER_URL)
_RULED = "Fable's ruling, issuecomment-7579530409"


def test_a_baseline_whose_moves_are_accepted_as_capture_records_them_is_settled():
    base = _baseline([_W, _E], {})
    assert fuzz.settled(base, _baseline([_W, _E], {}), _SETTLED, False, False) == []
    strict = _record(_SETTLED[0], "strict", "the plan names it")
    assert fuzz.settled(base, _baseline([_E, _E], strict), _SETTLED, False, False) == []
    lenient = _record(_SETTLED[1], "lenient", _RULED)
    assert (
        fuzz.settled(base, _baseline([_W, _W], lenient), _SETTLED, False, False) == []
    )


def test_a_move_the_baseline_does_not_accept_is_refused():
    base = _baseline([_W, _E], {})
    refused = fuzz.settled(base, _baseline([_E, _E], {}), _SETTLED, False, False)
    assert len(refused) == 1 and "not named" in refused[0]


def test_a_move_recorded_with_another_direction_is_refused():
    base = _baseline([_W, _E], {})
    wrong = _record(_SETTLED[0], "lenient", "the plan names it")
    assert fuzz.settled(base, _baseline([_E, _E], wrong), _SETTLED, False, False)


def test_a_lenient_move_on_a_real_credential_needs_its_ruling_in_the_baseline_too():
    base = _baseline([_W, _E], {})
    unruled = _record(_SETTLED[1], "lenient", "the plan names it")
    refused = fuzz.settled(base, _baseline([_W, _W], unruled), _SETTLED, False, False)
    assert len(refused) == 1 and "owner ruling required" in refused[0]


def test_a_selector_record_must_hold_the_moves_it_took():
    base = _baseline([_W, _E], {})
    taken = fuzz.gate(
        fuzz.moves(
            fuzz._by_identity(_SETTLED, base),
            fuzz._by_identity(_SETTLED, _baseline([_E, _E], {})),
            fuzz._classes(_SETTLED),
        ),
        fuzz.named(["strict:url=the plan names it"]),
        0,
        0,
        False,
    )[0]
    assert fuzz.settled(base, _baseline([_E, _E], taken), _SETTLED, False, False) == []
    taken["strict:url"]["moves"] = 2
    assert fuzz.settled(base, _baseline([_E, _E], taken), _SETTLED, False, False)
    stale = _record(_SETTLED[0], "strict", "a move no longer made")
    assert fuzz.settled(base, _baseline([_W, _E], stale), _SETTLED, False, False)


def test_a_generator_or_tool_change_beside_a_product_change_is_not_settled():
    """As ``capture`` refuses it: a base read on another generator hides every
    generated move, so it is settled only with ``faultmaven/`` unchanged."""
    other = dict(_baseline([_W, _E], {}), digest="0" * 64)
    real_weakened = _baseline([_W, _W], {})
    assert fuzz.settled(other, real_weakened, _SETTLED, True, False)
    assert fuzz.settled(_baseline([_W, _E], {}), real_weakened, _SETTLED, False, True)
    # Positive control: the same base, nothing changed beside it, is refused
    # for the move itself; with the generator alone changed it is no move.
    assert fuzz.settled(_baseline([_W, _E], {}), real_weakened, _SETTLED, True, False)
    assert fuzz.settled(other, real_weakened, _SETTLED, False, False) == [
        fuzz.NO_BASE_GENERATOR
    ]


def _baseline_on(generated: list, verdicts: list) -> dict:
    table = sorted(set(verdicts))
    return {
        "texts": len(generated),
        "digest": fuzz.digest(generated),
        "signatures": table,
        "verdicts": fuzz.encode(verdicts, table),
        "fixed": {},
        "accepted": {},
    }


def test_an_extension_still_compares_the_texts_both_generators_hold():
    """#3366: a base read on the generator less this change's texts gives each
    old verdict its identity, so a shared text that moved is refused, and the
    added text is new, not a move."""
    older = _SETTLED[:1]
    base = _baseline_on(older, [_W])

    def settle(head):
        return fuzz.settled(base, head, _SETTLED, False, False, lambda: older)

    assert settle(_baseline([_W, _E], {})) == []
    refused = settle(_baseline([_E, _E], {}))
    assert len(refused) == 1 and "not named" in refused[0]


def test_a_generator_change_whose_base_generator_cannot_stand_in_is_refused():
    """Never the dummy keys of before #3366, which compared no shared text: no
    base generator, or one that does not reproduce the base's digest, refuses,
    the unchanged and the moved head alike."""
    base = _baseline_on(_SETTLED[:1], [_W])
    stale = [fuzz.Item("url", "ghp_", "xxx", "other")]
    for older in (lambda: None, lambda: stale):
        for head in (_baseline([_W, _E], {}), _baseline([_E, _E], {})):
            assert fuzz.settled(base, head, _SETTLED, False, False, older) == [
                fuzz.NO_BASE_GENERATOR
            ]


def test_an_old_text_rewritten_under_its_identity_is_removed_not_compared():
    rewritten = [fuzz.Item("url", "ghp_", "xxx", "https://v:ghp_xxx@h")]
    by_identity = fuzz._old_by_identity(
        _baseline_on(rewritten, [_E]), _SETTLED, lambda: rewritten
    )
    assert by_identity == {f"old\x1f{_SETTLED[0].identity}": _E}


def test_the_base_generator_runs_only_when_the_generator_changed():
    ran = []
    fuzz._old_by_identity(_baseline([_W, _E], {}), _SETTLED, lambda: ran.append(1))
    assert ran == []


def _capture(monkeypatch, tmp_path, base: dict, head_verdicts: list, older) -> tuple:
    """``capture`` over ``_SETTLED`` against ``base`` as origin/main's
    baseline, faultmaven/ unchanged, the head judged ``head_verdicts``."""

    def git(*args):
        if args[0] == "show":
            return _Done(0, json.dumps(base))
        if args[0] == "log":
            return _Done(0, "base-sha subject")
        return _Done(0)

    asked = []
    monkeypatch.setattr(fuzz, "_git", git)
    monkeypatch.setattr(fuzz, "items", lambda: _SETTLED)
    monkeypatch.setattr(
        fuzz, "reading", lambda generated, jobs: _baseline(head_verdicts, {})
    )
    monkeypatch.setattr(fuzz, "generator_at", lambda ref: asked.append(ref) or older)
    out = tmp_path / "baseline.json"
    return fuzz.capture(fuzz.named([]), 1, out), out, asked


def test_capture_compares_an_extension_s_kept_texts_by_origin_main_s_generator(
    monkeypatch, tmp_path
):
    base = _baseline_on(_SETTLED[:1], [_W])
    code, out, asked = _capture(monkeypatch, tmp_path, base, [_W, _E], _SETTLED[:1])
    assert code == 0 and out.exists() and asked == ["origin/main"]
    code, out, _ = _capture(
        monkeypatch, tmp_path / "moved", base, [_E, _E], _SETTLED[:1]
    )
    assert code == 1 and not out.exists()
    code, out, _ = _capture(monkeypatch, tmp_path / "none", base, [_W, _E], None)
    assert code == 1 and not out.exists()


def test_a_base_copy_that_raises_is_none_and_leaves_sys_path(monkeypatch):
    def git(*args):
        return _Done(
            0, "import sys\nsys.path.insert(0, 'x')\nraise RuntimeError('old')\n"
        )

    monkeypatch.setattr(fuzz, "_git", git)
    before = list(sys.path)
    assert fuzz.generator_at("base") is None
    assert sys.path == before


def test_the_generator_at_a_commit_is_that_commit_s_items():
    """``generator_at`` runs the tool's copy at a commit: at the commit that
    holds this file's generator unchanged, it is ``items`` itself, and the
    copy's own ``sys.path`` insert does not outlive it."""
    if fuzz._git("diff", "--quiet", "HEAD", "--", fuzz.TOOL[0]).returncode:
        pytest.skip("the tool differs from HEAD in this working tree")
    before = list(sys.path)
    head = fuzz.generator_at("HEAD")
    assert sys.path == before
    assert head is not None and fuzz.digest(head) == fuzz.digest(fuzz.items())
    assert fuzz.generator_at("0" * 40) is None


def test_overlapping_selectors_are_settled_in_the_order_capture_took_them():
    """The baseline is written with sorted keys; a narrower selector before a
    broader one is read back in capture's order (``order``), not by name."""
    two = [
        fuzz.Item("url", "a", "xxx", "https://u:axxx@h"),
        fuzz.Item("bare", "a", "xxx", "x"),
    ]
    base2 = dict(_baseline([_W, _W], {}), digest=fuzz.digest(two))
    head2 = dict(_baseline([_E, _E], {}), digest=fuzz.digest(two))
    found2 = fuzz.moves(
        fuzz._by_identity(two, base2), fuzz._by_identity(two, head2), fuzz._classes(two)
    )
    names = fuzz.named(["strict:u*=url ones", "strict:*=the rest"])
    head2["accepted"], refused = fuzz.gate(found2, names, 0, 0, False)
    assert not refused and sorted(head2["accepted"]) == ["strict:*", "strict:u*"]
    assert fuzz.settled(base2, head2, two, False, False) == []
    head2["accepted"]["strict:*"]["order"], head2["accepted"]["strict:u*"]["order"] = (
        0,
        1,
    )
    assert fuzz.settled(base2, head2, two, False, False)


def _token_lines_of(context: str, token: str) -> frozenset:
    item = fuzz.Item(context, "", token, "")
    return fuzz.token_lines([item])[item.identity]


def test_a_real_credential_weakened_beside_another_credentials_error_is_lenient():
    """The class is decided by the token's lines (Fable's ruling on PR
    #3357's delta, change 1): in a ``masked`` cell the fixed error is a K8S
    secret's on the token's own line, and in ``twourl`` it is another URL's
    on line 2; either way the token's credential went from error to warning."""
    make = fuzz.shape_template("shape:masked:0").replace
    old, new = fuzz.verdict(make("{t}", "hunter2")), fuzz.verdict(make("{t}", "xxx"))
    lines = _token_lines_of("shape:masked:0", "xxx")
    assert lines == {"1"} and fuzz.direction(old, new, lines) == "lenient"
    assert not fuzz.placeholder_class("shape:masked:0", "", "xxx")
    assert fuzz.placeholder_class("shape:jwt:0", "", "<signature>")
    twourl = fuzz.CTX["twourl"]
    old, new = fuzz.verdict(twourl("Pr0dPassw0rd")), fuzz.verdict(twourl("xxx"))
    lines = _token_lines_of("twourl", "xxx")
    assert lines == {"1"} and fuzz.direction(old, new, lines) == "lenient"


def test_a_masking_line_weakened_beside_the_tokens_own_error_is_weakened():
    """G2c's class: a sed's line (1) weakens while the credential on the
    token's line (2) keeps its error, whatever its type; the same shape on a
    body or a row, which has no token, is lenient."""
    masking = _shape("E", "line 1"), _shape("W", "line 1")
    own = (
        "E\tSecurity: hardcoded credential: an API key on line 2 (API_KEY). "
        "Replace it with a placeholder such as <API_KEY>, and rotate the credential."
    )
    old, new = _sig(masking[0], own), _sig(masking[1], own)
    lines = _token_lines_of("sed2", "xxx")
    assert lines == {"2"}
    assert fuzz.direction(old, new, lines) == "weakened-beside-own-error"
    assert fuzz.direction(old, new) == "lenient"
    (move,) = fuzz.moves({"body:x": old}, {"body:x": new}, {})
    assert move.direction == "lenient"


def test_a_token_written_across_lines_holds_each_of_them():
    token = "x" * 12 + "\n" + fuzz.R24
    assert _token_lines_of("md", token) == {"2", "3"}
    assert _token_lines_of("cell:credential:sep0:user:host:sed", "xxx") == {"2"}


def test_ci_refuses_when_the_base_is_known_and_its_diff_is_not(monkeypatch):
    monkeypatch.setattr(fuzz, "_base", lambda: "0" * 40)
    monkeypatch.setattr(fuzz, "_changed", lambda base: None)
    monkeypatch.setattr(fuzz, "diff", lambda jobs: 0)
    assert fuzz.ci(1) == 1


def test_a_tool_change_beside_a_product_change_is_not_settled_with_no_move():
    base = _baseline([_W, _E], {})
    assert fuzz.settled(base, _baseline([_W, _E], {}), _SETTLED, True, False) == []
    assert fuzz.settled(base, _baseline([_W, _E], {}), _SETTLED, True, True)


def test_a_selector_record_with_no_order_is_refused_not_a_traceback():
    base = _baseline([_W, _W], {})
    head = _baseline([_E, _E], {})
    head["accepted"] = {
        "strict:url": {"direction": "strict", "reason": "r", "moves": 2, "real": 0}
    }
    (refused,) = fuzz.settled(base, head, _SETTLED, False, False)
    assert "no order" in refused


class _Done:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = ""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def _ci(monkeypatch, event: str, changed: list, git) -> tuple:
    calls = []
    monkeypatch.setenv("EVENT_NAME", event)
    monkeypatch.setattr(fuzz, "_base", lambda: "b" * 40)
    monkeypatch.setattr(fuzz, "_changed", lambda base: changed)
    monkeypatch.setattr(fuzz, "_git", git)
    monkeypatch.setattr(fuzz, "items", lambda: [])
    monkeypatch.setattr(fuzz.BASELINE.__class__, "read_text", lambda self: "{}")
    monkeypatch.setattr(fuzz, "settled", lambda *a: calls.append(a) or [])
    monkeypatch.setattr(fuzz, "diff", lambda jobs: 0)
    return fuzz.ci(1), calls


_PATH = "tests/eval/runbook_gate/direction_baseline.json"


def test_ci_settles_a_moved_baseline_with_the_changes_own_flags(monkeypatch):
    def git(*args):
        return _Done(0, "{}")

    changed = [_PATH, "faultmaven/x.py", "tests/eval/runbook_gate/direction_fuzz.py"]
    code, calls = _ci(monkeypatch, "pull_request", changed, git)
    assert code == 0 and len(calls) == 1 and calls[0][3:5] == (True, True)
    code, calls = _ci(monkeypatch, "pull_request", [_PATH], git)
    assert calls[0][3:5] == (False, False)
    code, calls = _ci(monkeypatch, "merge_group", changed, git)
    assert code == 0 and not calls  # not in a merge group


def test_ci_hands_settled_the_base_s_own_generator(monkeypatch):
    """#3366: ``settled`` receives the base's generator, to call only if it
    needs it, so ``ci`` itself runs no old copy."""
    ran = []
    monkeypatch.setattr(fuzz, "generator_at", lambda ref: ran.append(ref) or [])
    _, calls = _ci(monkeypatch, "pull_request", [_PATH], lambda *a: _Done(0, "{}"))
    assert ran == []
    assert calls[0][5]() == [] and ran == ["b" * 40]


def test_ci_refuses_a_base_baseline_that_exists_and_cannot_be_read(monkeypatch):
    def git(*args):
        return _Done(1, stderr="boom") if args[0] == "show" else _Done(0)

    code, calls = _ci(monkeypatch, "pull_request", [_PATH], git)
    assert code == 1 and not calls

    def absent(*args):
        return _Done(1)

    code, calls = _ci(monkeypatch, "pull_request", [_PATH], absent)
    assert code == 0 and not calls  # no baseline at the base: nothing to settle


def test_a_baseline_read_on_another_generator_is_not_settled():
    base = _baseline([_W, _E], {})
    other = dict(_baseline([_W, _E], {}), digest="0" * 64)
    assert fuzz.settled(base, other, _SETTLED, False, False)
