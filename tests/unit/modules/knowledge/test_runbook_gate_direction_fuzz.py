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
        if item.context.startswith("cell:"):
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
    return list(fuzz.CTX.items()) + cells


def _no_fixed_finding_shares_the_tokens_line(make) -> bool:
    lines = make("\0").split("\n")
    at = next(i for i, line in enumerate(lines) if "\0" in line)
    for token in ("xxx", fuzz.R24, ""):
        if fuzz.verdict(make(token).split("\n")[at]).count("\n"):
            return False  # two messages on the token's line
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
        if not _no_fixed_finding_shares_the_tokens_line(make)
    ]
    assert not bad
    # Positive control: a fixed credential on the token's line is caught.
    assert not _no_fixed_finding_shares_the_tokens_line(
        lambda t: f"https://u:{t}@h https://v:hunter2@h2"
    )


#: The placeholder remainders, pinned: widening the class is an edit here too.
_PLACEHOLDER_REMAINDERS_SHA = (
    "158b4ba0a64d2473108787e3d524ba822be907ff78e91d27d905f15a218235eb"
)


def test_the_placeholder_classes_are_the_generators_own():
    pinned = "\x1e".join(sorted(fuzz.PLACEHOLDER_REMAINDERS)).encode()
    assert hashlib.sha256(pinned).hexdigest() == _PLACEHOLDER_REMAINDERS_SHA
    assert fuzz.PLACEHOLDER_REMAINDERS < set(fuzz.REM)
    real = {"hunter2", "Pr0dPassw0rd", fuzz.R24, fuzz.R40, "$uperS3cret", "!Pr0dPass"}
    assert not real & fuzz.PLACEHOLDER_REMAINDERS
    assert fuzz.NO_CREDENTIAL_CONTEXTS == set(fuzz.CTX) - {"twourl"}
    assert set(fuzz.CELL_TOKENS) <= set(fuzz.REM)


# --- the verdict and its direction -----------------------------------------------

_REAL_URL = "https://u:Pr0dPassw0rd@h"
_PLACEHOLDER_URL = "https://u:<password>@h"


def test_an_error_and_its_warning_are_one_finding():
    error = fuzz.verdict(_REAL_URL)
    warning = fuzz.verdict(_PLACEHOLDER_URL)
    assert error.startswith("E\t") and warning.startswith("W\t")
    assert fuzz._findings(error).keys() == fuzz._findings(warning).keys()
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
    accepted, refused = fuzz.gate([move], {fuzz.name(key): "named"}, 0, 0, True)
    assert not accepted and "owner ruling required" in refused[0]


def test_a_finding_dropped_beside_one_kept_is_lenient():
    both = fuzz.verdict(
        _REAL_URL + "\nexport AWS_SECRET_ACCESS_KEY=" + "aB3dE5gH7jK9" * 3 + "abcd"
    )
    one = fuzz.verdict(_REAL_URL)
    assert both.count("\n") == 1 and one.count("\n") == 0
    assert fuzz.direction(both, one) == "lenient"


# --- the capture's gate -----------------------------------------------------------


def _move(identity: str, direction: str, placeholder: bool) -> fuzz.Move:
    return fuzz.Move(identity, "old", "new", direction, placeholder)


def test_capture_refuses_an_unnamed_move_and_accepts_a_named_one():
    strict = _move("url\x1fghp_\x1fxxx", "strict", True)
    accepted, refused = fuzz.gate([strict], {}, 0, 0, True)
    assert refused and "not named" in refused[0]
    key = fuzz.name(strict.identity)
    accepted, refused = fuzz.gate([strict], {key: "the plan names it"}, 0, 0, True)
    assert not refused
    assert accepted[key]["direction"] == "strict"
    assert accepted[key]["reason"] == "the plan names it"


def test_capture_takes_a_named_lenient_move_only_on_a_placeholder():
    placeholder = _move("url\x1fghp_\x1fxxx", "lenient", True)
    real = _move("url\x1fghp_\x1fhunter2", "lenient", False)
    names = {fuzz.name(m.identity): "named" for m in (placeholder, real)}
    accepted, refused = fuzz.gate([placeholder, real], names, 0, 0, True)
    assert list(accepted) == [fuzz.name(placeholder.identity)]
    assert len(refused) == 1 and "owner ruling required" in refused[0]


def test_capture_refuses_an_extension_beside_a_product_change():
    assert fuzz.gate([], {}, 5, 0, True)[1]
    assert fuzz.gate([], {}, 0, 5, True)[1]
    assert not fuzz.gate([], {}, 5, 5, False)[1]


def test_a_name_matching_no_move_is_a_usage_error():
    with pytest.raises(fuzz.UsageError):
        fuzz.gate([], {"deadbeef": "why"}, 0, 0, False)
    with pytest.raises(fuzz.UsageError):
        fuzz.named(["deadbeef"])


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
    assert fuzz._changed() is None
    monkeypatch.setenv("EVENT_NAME", "pull_request")
    monkeypatch.setenv("PR_BASE", "")
    monkeypatch.delenv("MQ_BASE", raising=False)
    assert fuzz._changed() is None
