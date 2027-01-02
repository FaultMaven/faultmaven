"""The ``<fix_verification>`` block rendered from the case outcome record
(#2811 S2b-1a and S2b-1b-i, #2615 stage S2).

The block is rendered by ``narration.fix_verification`` from the record, the
case's identity, the text of an action or a need by id (``content_by_id``),
the fresh window verdicts (``FixVerificationFresh``, ruling Q1 (a)) and the
needs pool (``NeedsView``, ruling 2 of 2026-11-17). On every fixture of the
corpus (``fix_verification_cases_2811``) it is byte for byte what ``main``
rendered (``fix_verification_oracle_2811.json``, captured through
``build_fix_verification_block``: at 9b4d0b1e1, and the fixtures S2b-1b-i
adds at 92e98cdbf), but on the one fixture per declared difference, where it
differs exactly as declared. The fifth, the readiness line (#3140 S4c-4), is
shown wherever the legs print: every other comparison takes it out
(``_as_main``) after checking where it printed. #3382 re-rendered three
entries on its branch: ``R:uncited_cited`` and ``T:gone_outside_window`` say
the re-checked row "does not bind to the root cause" in place of "the root's
verdict does not cite"; ``R:uncited_no_citation``, whose fix is now unkinded
(a root with no verdict is identified, so only an unkinded fix leaves it no
row to bind), names no target on its attempt line and gives the no-citation
reason as what a re-check would bind to.
"""

from __future__ import annotations

import dataclasses
import json
import re
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from faultmaven.core.investigation import outcome as outcome_module
from faultmaven.core.investigation.cause_assurance import (
    carried_fix_windows,
    fix_windows,
    pending_symptom_check,
    subject_index,
)
from faultmaven.core.investigation.narration.evidence_needs import CHECKLIST_OMITTED
from faultmaven.core.investigation.narration.fix_verification import (
    CLOSE_TAG,
    DECLINE_STILL_BINDS,
    OMITTED,
    OPEN_TAG,
    READINESS_LABEL,
    CaseIdentity,
    FixVerificationFresh,
    content_by_id,
    render_fix_verification,
)
from faultmaven.core.investigation.narration.needs import NeedsView, NeedView
from faultmaven.core.investigation.outcome import (
    SHAPE_STEPS,
    compute_case_outcome,
    narration_outcome,
)
from faultmaven.core.investigation.prompts.context_builder import (
    fix_verification_block as block_module,
)
from faultmaven.core.investigation.prompts.context_builder import (
    narration_fold as fold_module,
)
from faultmaven.core.investigation.prompts.context_builder.evidence_needs import (
    _build_evidence_needs_block,
)
from faultmaven.core.investigation.prompts.context_builder.fix_verification_block import (
    build_fix_verification_block,
)
from faultmaven.core.investigation.prompts.context_builder.narration_fold import (
    NarrationFold,
)
from faultmaven.core.investigation.prompts.templates import assembly as templates
from faultmaven.modules.case.contracts import (
    CURRENT_OUTCOME_SHAPE,
    CaseOutcome,
    EvidenceCategory,
    NeedState,
    PendingCheckReason,
    ProblemStatus,
    ResolutionReason,
    WritePoint,
)
from tests.unit.core.investigation.bound_rows import VERIFYING_ID, bound_row
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN
from tests.unit.core.investigation.prompts.fix_verification_cases_2811 import (
    CASES,
    DECLARED,
    build,
)

pytestmark = pytest.mark.unit

ORACLE = json.loads(
    (Path(__file__).parent / "fix_verification_oracle_2811.json").read_text()
)
_OMITTED = f"{OPEN_TAG}\n{OMITTED}\n{CLOSE_TAG}"
_DECLARED_FIXTURES = {name for name, _build in DECLARED.values()}
#: The declared fixtures that differ in more than the readiness line, which
#: ``_as_main`` takes out: the poisoned-case read keeps the readiness one.
_DIFFERING_FIXTURES = _DECLARED_FIXTURES - {DECLARED["resolution_readiness"][0]}
_NEEDS_HEADER = "Outstanding symptom-verification needs"


def _as_main(block: str) -> str:
    """``block`` without the readiness line, after checking that it printed
    once, between the last leg line and the needs, exactly where the legs
    print."""
    lines = block.splitlines()
    shown = [i for i, line in enumerate(lines) if line.startswith(READINESS_LABEL)]
    if "Resolution legs (RESOLVED needs both):" not in lines:
        assert not shown
        return block
    (at,) = shown
    assert lines[at - 1].startswith("  - problem: ")
    assert lines[at + 1].startswith(_NEEDS_HEADER)
    return "\n".join(lines[:at] + lines[at + 1 :])


def test_the_oracle_covers_the_corpus():
    assert set(ORACLE) == set(CASES)


@pytest.mark.parametrize("name", sorted(set(CASES) - _DECLARED_FIXTURES))
async def test_the_block_renders_as_main_did(name):
    assert _as_main(build_fix_verification_block(await build(name))) == ORACLE[name]


# ---------------------------------------------------------------------------
# The declared differences, each shown by its fixture, and only those
# ---------------------------------------------------------------------------


def test_the_declared_differences_are_the_plans():
    assert set(DECLARED) == {
        "closure",
        "accepted_in_turn",
        "gone_action",
        "omitted",
        "resolution_readiness",
    }


async def _shows_closure(case, block, want):
    """The record keeps the closure a terminal write folded; the block prints
    no closure, so it renders as ``main`` did."""
    assert "closure" in narration_outcome(case).disagreements
    return block == want == ""


async def _shows_accepted_in_turn(case, block, want):
    """The record's carried turn is printed; the window's verdict is the one
    the deciders read at the action's current turn (the record's FAILED,
    matched by action id, #3046 S3a-2)."""
    assert "executed turn 7: failed at turn 9" in want, "premise: the current turn"
    return _as_main(block) == want.replace("executed turn 7:", "executed turn 6:")


async def _shows_gone_action(case, block, want):
    """The carried FAILED attempt is listed, its action's text gone; every
    other line is ``main``'s."""
    block = _as_main(block)
    extra = [line for line in block.splitlines() if line not in want.splitlines()]
    return (
        len(extra) == 1
        and re.fullmatch(r"  - \[act_\w+\]  — executed turn 6: \w.*", extra[0])
        and [line for line in block.splitlines() if line != extra[0]]
        == want.splitlines()
    )


async def _shows_omitted(case, block, want):
    return block == _OMITTED and want.startswith(OPEN_TAG)


async def _shows_resolution_readiness(case, block, want):
    """The record's readiness, its values after the label, between the legs
    and the needs; every other line is ``main``'s."""
    line = f"{READINESS_LABEL} needs_info, pending_check"
    return block == want.replace(
        f"\n{_NEEDS_HEADER}:", f"\n{line}\n{_NEEDS_HEADER}:", 1
    )


_SHOWS = {
    "closure": _shows_closure,
    "accepted_in_turn": _shows_accepted_in_turn,
    "gone_action": _shows_gone_action,
    "omitted": _shows_omitted,
    "resolution_readiness": _shows_resolution_readiness,
}


@pytest.mark.parametrize("difference", sorted(DECLARED))
async def test_each_declared_difference_is_shown_by_its_fixture(difference):
    name, _build = DECLARED[difference]
    case = await build(name)
    block = build_fix_verification_block(case)
    assert await _SHOWS[difference](case, block, ORACLE[name])


# ---------------------------------------------------------------------------
# Pin 2: the renderer reads the record, the identity, content and fresh alone
# ---------------------------------------------------------------------------

_IDENTITY = {"case_id", "state", "current_stage", "current_turn"}


class _Poisoned:
    """A case on which every attribute read raises but ``allowed``, and
    ``progress.outcome`` when an outcome is given."""

    def __init__(self, case, allowed, outcome=None) -> None:
        object.__setattr__(self, "_case", case)
        object.__setattr__(self, "_allowed", allowed)
        object.__setattr__(self, "progress", SimpleNamespace(outcome=outcome))

    def __getattribute__(self, name: str):
        if name == "progress" and object.__getattribute__(self, name).outcome:
            return object.__getattribute__(self, name)
        if name in object.__getattribute__(self, "_allowed"):
            return getattr(object.__getattribute__(self, "_case"), name)
        raise AssertionError(f"the renderer read case.{name}")


_ID = re.compile(r"(ev|act|eneed|hyp)_[0-9a-f]{12}")


def _no_text(value) -> None:
    """No field of ``fresh`` or ``NeedsView``, nested ones included, is text:
    every string it holds, as a field, a key or a member of any container, is
    an id; an enum member is closed vocabulary."""
    if dataclasses.is_dataclass(value):
        for f in dataclasses.fields(value):
            _no_text(getattr(value, f.name))
    elif isinstance(value, dict):
        for key, nested in value.items():
            _no_text(key)
            _no_text(nested)
    elif isinstance(value, (tuple, list, set, frozenset)):
        for nested in value:
            _no_text(nested)
    elif isinstance(value, str) and not isinstance(value, Enum):
        assert _ID.fullmatch(value), value


class _Text(str):
    """A ``str`` subclass that is not an enum."""


@dataclasses.dataclass(frozen=True)
class _StandIn:
    """A view that holds text where ``NeedsView`` holds ids."""

    texts: object


@pytest.mark.parametrize(
    "texts",
    [
        ["the scrape target, re-read"],
        {"the scrape target, re-read"},
        frozenset({"the scrape target, re-read"}),
        (_Text("eneed_0123456789ab is down"),),
        {"ev_0123456789ab": [_Text("free text")]},
    ],
)
def test_the_text_check_sees_text_in_any_container(texts):
    """The negative control: text inside a list, set, frozenset or a ``str``
    subclass fails the check that ``fresh`` and ``NeedsView`` pass."""
    with pytest.raises(AssertionError):
        _no_text(_StandIn(texts))
    _no_text(_StandIn([NeedState.PENDING, "eneed_0123456789ab"]))


def test_fresh_holds_the_q1_verdicts():
    assert {f.name for f in dataclasses.fields(FixVerificationFresh)} == {
        "fixes",
        "problem_leg",
        "problem_leg_turn",
        "gone_row_ids",
        "mitigation_verify_refused",
    }


def test_the_needs_view_holds_the_rulings_reading():
    """Ruling 2 of 2026-11-17: the pool's own state, read through one typed
    accessor that pin 2 exempts permanently."""
    assert [f.name for f in dataclasses.fields(NeedsView)] == ["needs"]
    assert {f.name for f in dataclasses.fields(NeedView)} == {
        "need_id",
        "purpose",
        "state",
        "priority",
        "obtainability",
        "motivating_hypothesis_ids",
        "outstanding",
        "exhausted",
        "surfaced",
        "times_surfaced",
        "last_surfaced_turn",
    }


def _fresh(case, outcome):
    subjects = subject_index(case)
    windows = carried_fix_windows(case, subjects)
    return block_module._fresh(case, outcome, subjects, windows)


#: What this block's ``content`` reads: actions and needs, never a row.
_TEXTS = {"proposed_actions", "evidence_needs"}


@pytest.mark.parametrize("name", sorted(set(CASES) - _DIFFERING_FIXTURES))
async def test_the_renderer_reads_no_case_field(name):
    case = await build(name)
    if not block_module._shown(case):
        assert ORACLE[name] == ""
        return
    outcome = narration_outcome(case)
    fresh = _fresh(case, outcome)
    needs = NeedsView.of(case)
    _no_text(fresh)
    _no_text(needs)
    poisoned = _Poisoned(case, _IDENTITY, outcome)
    texts = _Poisoned(case, _TEXTS)
    lines = render_fix_verification(
        poisoned.progress.outcome,
        CaseIdentity.of(poisoned),
        lambda item_id: content_by_id(texts, item_id),
        fresh,
        lambda: needs,
    )
    assert _as_main("" if lines is None else "\n".join(lines)) == ORACLE[name]


async def test_a_gone_action_reads_no_row():
    """The carried attempt whose action is gone (``D:gone_action``): its id
    answers None from actions and needs, without a scan of the rows, so the
    block renders on the same reads as every other fixture."""
    case = await build("D:gone_action")
    outcome = narration_outcome(case)
    texts = _Poisoned(case, _TEXTS)
    lines = render_fix_verification(
        outcome,
        CaseIdentity.of(case),
        lambda item_id: content_by_id(texts, item_id),
        _fresh(case, outcome),
        lambda: NeedsView.of(case),
    )
    assert "\n".join(lines) == build_fix_verification_block(case)


# ---------------------------------------------------------------------------
# Shape 3's two facts, each the gate of its line
# ---------------------------------------------------------------------------


def _render(case, outcome: CaseOutcome) -> str:
    lines = render_fix_verification(
        outcome,
        CaseIdentity.of(case),
        lambda item_id: content_by_id(case, item_id),
        _fresh(case, outcome),
        lambda: NeedsView.of(case),
    )
    return "\n".join(lines)


def _resolution(outcome: CaseOutcome, **update) -> CaseOutcome:
    resolution = outcome.resolution.model_copy(update=update)
    return outcome.model_copy(update={"resolution": resolution})


async def test_an_off_cause_attempt_withholds_the_cited_basis():
    """The one attempt is an interception: the off-cause turn is recorded,
    and it alone keeps the cited basis out of the cause leg."""
    case = await build("T:interception_only")
    outcome = narration_outcome(case)
    assert outcome.resolution.off_cause_turn == 3
    assert "the cited basis to re-check" not in _render(case, outcome)
    cleared = _resolution(outcome, off_cause_turn=None)
    assert "  - cause: missing; the cited basis to re-check: ev_" in (
        _render(case, cleared)
    )


async def test_the_off_cause_turn_is_recorded_whatever_readiness_answers():
    """On a false alarm readiness returns before reading the off-cause
    attempt; the record still holds it, and the block withholds the basis as
    ``main`` did, the readiness line naming the false alarm."""
    case = await build("T:interception_only")
    want = build_fix_verification_block(case)
    case.progress.problem_status = ProblemStatus.INVALIDATED
    assert narration_outcome(case).resolution.off_cause_turn == 3
    block = build_fix_verification_block(case)
    assert f"{READINESS_LABEL} suggest_close, false_alarm\n" in block
    assert _as_main(block) == _as_main(want)


@pytest.mark.parametrize("name", ["R:other_cause", "T:no_dated_fix"])
async def test_the_unrechecked_rows_are_recorded(name):
    case = await build(name)
    outcome = narration_outcome(case)
    assert outcome.resolution.unrechecked_row_ids == [VERIFYING_ID]
    line = f"; not re-checked since the fix: {VERIFYING_ID}"
    assert line in _render(case, outcome)
    assert line not in _render(case, _resolution(outcome, unrechecked_row_ids=[]))


async def test_no_row_is_unrechecked_without_the_cause_leg():
    outcome = narration_outcome(await build("R:held_open"))
    assert outcome.resolution.cause_row_ids == [], "premise"
    assert outcome.resolution.unrechecked_row_ids == []


# ---------------------------------------------------------------------------
# The held need's mark, from the record (shape 4)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, reason",
    [
        ("N:held_pending", PendingCheckReason.UNANSWERED),
        ("N:held_exhausted", PendingCheckReason.UNANSWERED),
        ("N:held_fulfilled", PendingCheckReason.FULFILLED_BEFORE_ASK),
    ],
)
async def test_the_held_need_and_its_reason_are_recorded(name, reason):
    case = await build(name)
    resolution = narration_outcome(case).resolution
    held = pending_symptom_check(case)
    assert resolution.pending_check_need_id == held.need_id
    assert resolution.pending_check_reason == reason


async def test_a_false_alarm_keeps_the_held_need():
    """``invalidate_problem``, applied directly (``invalidation_refusal``
    refuses this case while its cause leg stands), supersedes the open symptom
    need; the need FULFILLED on rows from before its ask still holds, and
    readiness answers FALSE_ALARM before it reads it. The record holds it as
    ``main``'s block did (the fixture renders as the oracle)."""
    case = await build("N:invalidated")
    assert case.progress.problem_status == ProblemStatus.INVALIDATED
    superseded, held = case.evidence_needs
    assert superseded.state == NeedState.SUPERSEDED
    assert pending_symptom_check(case) is held
    resolution = narration_outcome(case).resolution
    assert resolution.reason == ResolutionReason.FALSE_ALARM
    assert resolution.pending_check_need_id == held.need_id
    assert resolution.pending_check_reason == PendingCheckReason.FULFILLED_BEFORE_ASK


async def test_no_reason_without_a_held_need():
    resolution = narration_outcome(await build("N:none_stopped")).resolution
    assert resolution.pending_check_need_id is None
    assert resolution.pending_check_reason is None


async def test_the_mark_renders_the_records_reason_and_decline():
    """The mark reads the record alone: its reason gates "predate the ask",
    ``declined_stands`` gates ``DECLINE_STILL_BINDS``, and the held id gates
    the mark and the order."""
    case = await build("N:held_exhausted")
    outcome = narration_outcome(case)
    held = outcome.resolution.pending_check_need_id
    plain = _render(case, outcome)
    assert f"needs:\n  - [{held}] " in plain, "premise: listed first"
    fulfilled = _render(
        case,
        _resolution(
            outcome,
            pending_check_reason=PendingCheckReason.FULFILLED_BEFORE_ASK,
            declined_stands=True,
        ),
    )
    mark = f": the rows it cites predate the ask{DECLINE_STILL_BINDS})"
    assert plain.replace("until answered)", "until answered" + mark) == fulfilled
    released = _render(case, _resolution(outcome, pending_check_need_id=None))
    assert "holds the resolution offer" not in released
    assert "(1 the engine has STOPPED surfacing" in released


async def test_a_need_reads_its_current_text():
    """A need's ``request_text`` can be rewritten (``evidence_need_updates``):
    ``content`` reads it as it stands."""
    case = await build("N:held_pending")
    need = case.evidence_needs[0]
    need.request_text = "the scrape target, re-read"
    assert content_by_id(case, need.need_id).text == "the scrape target, re-read"
    assert f"[{need.need_id}] the scrape target, re-read (holds" in (
        build_fix_verification_block(case)
    )


async def test_a_re_dated_attempt_keeps_its_carried_verdict():
    """The window is read at the action's current turn, not the carried one,
    and the record's FAILED verdict is laid over it, matched by action id
    (#3046 S3a-2); the fresh read alone says it succeeded."""
    case = await build("D:carried_turn")
    outcome = narration_outcome(case)
    (attempt,) = [a for a in outcome.attempts if a.action_id]
    assert attempt.accepted_in_turn == 6, "premise: carried"
    assert fix_windows(case)[-1].state == "succeeded", "premise: the fresh read"
    fix = _fresh(case, outcome).fixes[attempt.action_id]
    assert (fix.state, fix.failure_turn) == ("failed", 9)


# ---------------------------------------------------------------------------
# The fold: once per assembly, its failure omits only the block
# ---------------------------------------------------------------------------


@pytest.fixture
def failures(monkeypatch) -> list:
    counted: list = []
    monkeypatch.setattr(
        fold_module,
        "case_outcome_write_failures_total",
        SimpleNamespace(
            labels=lambda at: SimpleNamespace(inc=lambda: counted.append(at))
        ),
    )
    return counted


def _raise(*_args, **_kwargs):
    raise RuntimeError("probe")


def _rest(prompt: str, block: str) -> str:
    """The prompt without the block, its ``CURRENT_TIME`` line and its fence
    token (drawn per build) masked."""
    fence = re.search(r'fence="([0-9a-f]+)"', prompt).group(1)
    rest = prompt.replace(block, "").replace(fence, "FENCE")
    return re.sub(r"CURRENT_TIME: .*", "CURRENT_TIME:", rest)


#: Where each stage the failure tests raise at is read from.
_MODULE = {"narration_outcome": fold_module, "NeedsView": fold_module}


def _patch(monkeypatch, where: str, raising) -> None:
    monkeypatch.setattr(_MODULE.get(where, block_module), where, raising)


@pytest.mark.parametrize("where", ["_fresh", "CaseIdentity", "render_fix_verification"])
async def test_a_failure_omits_only_the_block(monkeypatch, failures, where):
    from tests.unit.core.investigation.prompts.test_fix_verification_1906 import (
        _block,
        _prompt,
    )

    case = await build("R:other_cause")
    whole = _prompt(case)
    raising = SimpleNamespace(of=_raise) if where == "CaseIdentity" else _raise
    _patch(monkeypatch, where, raising)
    assert build_fix_verification_block(case) == _OMITTED
    assert failures == [WritePoint.NARRATION]
    prompt = _prompt(case)
    assert _block(prompt) == _OMITTED
    assert _rest(prompt, _block(prompt)) == _rest(whole, _block(whole))


async def test_a_fold_failure_also_omits_the_checklist(monkeypatch, failures):
    """The fold is shared with ``<evidence_needs>`` (S2b-1b-ii) and the
    prompt-state lines (S2b-1c-i): its failure omits this block, that block's
    checklist, the graph's notes (shown while cause work is live, #3711), the
    milestone status and the focus emphasis, each its declared line, and the exclusion rule's action half; the rest of the prompt is
    unchanged, and it is counted once."""
    from faultmaven.core.investigation.narration.prompt_state import (
        MILESTONES_OMITTED,
        PROGRESS_OMITTED,
    )
    from tests.unit.core.investigation.prompts.prompt_state_cases_2811 import render
    from tests.unit.core.investigation.prompts.test_fix_verification_1906 import (
        _block,
        _prompt,
    )
    from tests.unit.core.investigation.prompts.test_prompt_state_record_2811 import (
        _ACTION_HALF,
    )

    case = await build("R:other_cause")
    whole, needs = _prompt(case), _build_evidence_needs_block(case)
    places = render(case)
    assert places["focus"] == "" and _ACTION_HALF in places["exclusions"], "premise"
    _patch(monkeypatch, "narration_outcome", _raise)
    omitted = _build_evidence_needs_block(case)
    assert CHECKLIST_OMITTED in omitted and "Re-verification" not in omitted
    failures.clear()
    prompt = _prompt(case)
    assert _block(prompt) == _OMITTED
    assert failures == [WritePoint.NARRATION]
    graph, graph_omitted = (
        re.search(r"\n<causal_graph>\n.*?</causal_graph>", text, re.S)[0]
        for text in (whole, prompt)
    )
    assert "could not be read this turn" in graph_omitted
    want = (
        whole.replace(needs, omitted)
        .replace(graph, graph_omitted)
        .replace(places["milestones"], MILESTONES_OMITTED)
        .replace(_ACTION_HALF, "")
        .replace(
            "===\n\n<case_identity>",
            f"===\n\n{PROGRESS_OMITTED}\n\n<case_identity>",
        )
    )
    assert _rest(prompt, _block(prompt)) == _rest(want, _block(whole))


async def test_a_needs_view_failure_fails_the_prompt(monkeypatch, failures):
    """The needs pool is shared too: its failure omits this block in its own
    build, and propagates out of the prompt build through
    ``<evidence_needs>``, which read the pool unguarded on ``main``."""
    from tests.unit.core.investigation.prompts.test_fix_verification_1906 import (
        _prompt,
    )

    case = await build("R:other_cause")
    _patch(monkeypatch, "NeedsView", SimpleNamespace(of=_raise))
    assert build_fix_verification_block(case) == _OMITTED
    assert failures == [WritePoint.NARRATION]
    with pytest.raises(RuntimeError, match="probe"):
        _prompt(case)


_STAGES = ["narration_outcome", "_fresh", "render_fix_verification"]


@pytest.mark.parametrize("where", _STAGES)
async def test_a_failed_counter_still_omits_the_block(monkeypatch, where):
    """A metrics error is swallowed where the counter is the only guard (the
    fresh read and the render) as on the fold's path; the build never
    raises."""
    _patch(monkeypatch, where, _raise)
    monkeypatch.setattr(
        fold_module,
        "case_outcome_write_failures_total",
        SimpleNamespace(labels=lambda at: SimpleNamespace(inc=_raise)),
    )
    assert build_fix_verification_block(await build("R:other_cause")) == _OMITTED


@pytest.mark.parametrize("where", _STAGES)
async def test_one_fold_serves_and_counts_once_per_assembly(
    monkeypatch, failures, where
):
    """Three builds of one assembly: the record is folded once, and a
    failure at any stage is counted once."""
    case = await build("R:other_cause")
    calls: list = []
    real = fold_module.narration_outcome

    def fold(c):
        calls.append(c)
        return _raise() if where == "narration_outcome" else real(c)

    monkeypatch.setattr(fold_module, "narration_outcome", fold)
    if where != "narration_outcome":
        _patch(monkeypatch, where, _raise)
    assembly = NarrationFold(case)
    for _ in range(3):
        assert build_fix_verification_block(case, assembly) == _OMITTED
    assert (len(calls), failures) == (1, [WritePoint.NARRATION])


def _value_error(*_args, **_kwargs):
    raise ValueError("probe")


async def test_each_distinct_failure_is_logged_once(monkeypatch, failures, caplog):
    """A ``NeedsView`` that raises on each of an assembly's three builds is
    logged once; a second failure of another class and line is logged too;
    the count is one."""
    monkeypatch.setattr(fold_module, "NeedsView", SimpleNamespace(of=_raise))
    case = await build("N:held_pending")
    assembly = NarrationFold(case)
    with caplog.at_level("ERROR", logger=fold_module.__name__):
        for _ in range(3):
            assert build_fix_verification_block(case, assembly) == _OMITTED
        logged = [r for r in caplog.records if "was not rendered" in r.getMessage()]
        assert len(logged) == 1
        monkeypatch.setattr(block_module, "_fresh", _value_error)
        assert build_fix_verification_block(case, assembly) == _OMITTED
    logged = [r for r in caplog.records if "was not rendered" in r.getMessage()]
    assert [r.exc_info[0] for r in logged] == [RuntimeError, ValueError]
    assert failures == [WritePoint.NARRATION]


@pytest.mark.parametrize(
    "name",
    sorted(n for n in ORACLE if n.startswith("M:") and "needs:" not in ORACLE[n]),
)
async def test_a_block_without_need_lines_never_reads_the_needs(
    monkeypatch, failures, name
):
    """MITIGATION with only the mitigation dated prints no need line, so a
    ``NeedsView`` that would raise leaves the block as ``main`` shows it."""
    monkeypatch.setattr(fold_module, "NeedsView", SimpleNamespace(of=_raise))
    block = build_fix_verification_block(await build(name))
    assert block == ORACLE[name] != ""
    assert failures == []


async def test_a_need_without_text_omits_the_block(monkeypatch, failures):
    """A need whose text does not read raises into the guard: the declared
    line, never an empty need line."""
    real = block_module.content_by_id
    monkeypatch.setattr(
        block_module,
        "content_by_id",
        lambda case, item_id: (
            None if item_id.startswith("eneed_") else real(case, item_id)
        ),
    )
    assert build_fix_verification_block(await build("N:held_pending")) == _OMITTED
    assert failures == [WritePoint.NARRATION]


@pytest.mark.parametrize("name", ["gate_one", "terminal_qa", "M:refused"])
async def test_no_fold_where_main_shows_no_block(monkeypatch, failures, name):
    case = await build(name)
    if name == "M:refused":
        # MITIGATION with neither a SOLUTION nor the mitigation dated.
        case.proposed_actions = []
    monkeypatch.setattr(fold_module, "narration_outcome", _raise)
    assert build_fix_verification_block(case) == ""
    assert failures == []


async def test_an_assembly_that_rebuilds_the_context_folds_once():
    """Under a target the first cut overshoots, ``get_prompt_for_case``
    builds the context again; the block's record is folded once."""
    case = await build("R:other_cause")
    for i in range(60):
        bound_row(
            case,
            EvidenceCategory.CAUSAL_EVIDENCE,
            turn=2,
            summary=f"pool log line {i}",
            extract="connection refused by pgbouncer " * 60,
        )
    real_fold = outcome_module.compute_case_outcome
    real_ctx = templates.build_investigation_context
    rebuilt = False
    for target in range(20000, 40001, 500):
        counts = {"fold": 0, "ctx": 0}

        def fold(*args, **kwargs):
            counts["fold"] += 1
            return real_fold(*args, **kwargs)

        def ctx(*args, **kwargs):
            counts["ctx"] += 1
            return real_ctx(*args, **kwargs)

        with (
            patch.object(outcome_module, "compute_case_outcome", fold),
            patch.object(templates, "build_investigation_context", ctx),
        ):
            prompt = templates.get_prompt_for_case(
                case, "status", given_tools=DEFAULT_GIVEN, target_tokens=target
            )
        if counts["ctx"] > 1 and OPEN_TAG in prompt:
            rebuilt = True
            assert counts["fold"] == 1, counts
    assert rebuilt, "premise: some target rebuilds the context"


# ---------------------------------------------------------------------------
# The shape
# ---------------------------------------------------------------------------


#: Each shape from 3, by the (section, field) pairs it added; a section of
#: None is the record's own field.
_ADDED_BY_SHAPE = {
    3: (("resolution", "off_cause_turn"), ("resolution", "unrechecked_row_ids")),
    4: (("resolution", "pending_check_reason"),),
    5: (("cause", "contested_root_ids"),),
    # #3140 S4b-1: no field; a declined close's confirmed_row_ids (_shape_6).
    6: (),
    # #3140 S4c-2a.
    7: ((None, "reported_change_turns"),),
    # #3299.
    8: tuple(
        ("problem", f"last_observed_{f}")
        for f in ("turn", "gone_row_id", "present_row_id")
    ),
    # #3039 R2: on every attempt.
    9: (("attempts", "reported_in_turn"),),
    # #3382.
    10: (("problem", "gone_run_turns"),),
    # #3216 S6a.
    11: (
        ("cause", "grade"),
        ("cause", "overclaims"),
        (None, "accepted_mitigation_ids"),
    ),
}


def _stored(case, shape: int) -> CaseOutcome:
    """The case's record as a shape-``shape`` writer stored it: without any
    field a later shape added."""
    raw = compute_case_outcome(None, case, at=WritePoint.CYCLE).model_dump(mode="json")
    raw["shape"] = shape
    for later, fields in _ADDED_BY_SHAPE.items():
        for section, field in fields if later > shape else ():
            held = raw if section is None else raw[section]
            for entry in held if isinstance(held, list) else [held]:
                entry.pop(field)
    return CaseOutcome.model_validate(raw)


def test_the_dropped_fields_are_every_field_a_shape_added():
    """A shape the table does not name would build a record no writer
    stored."""
    assert set(_ADDED_BY_SHAPE) == set(range(3, CURRENT_OUTCOME_SHAPE + 1))


async def test_a_shape_2_record_upgrades_through_the_identity_steps(monkeypatch):
    case = await build("R:other_cause")
    old = _stored(case, 2)
    assert old.resolution.unrechecked_row_ids == [], "premise: loads with defaults"
    folded = compute_case_outcome(old, case, at=WritePoint.COMMIT)
    assert folded.shape == CURRENT_OUTCOME_SHAPE
    assert folded.resolution.unrechecked_row_ids == [VERIFYING_ID]

    monkeypatch.delitem(SHAPE_STEPS, 3)
    with pytest.raises(KeyError):
        compute_case_outcome(old, case, at=WritePoint.COMMIT)


async def test_a_shape_3_record_upgrades_to_4(monkeypatch):
    """Shape 4 adds ``pending_check_reason``: a shape-3 record loads with its
    default and folds to the current shape with the reason; without
    ``_shape_4`` the upgrade raises. (Shape 5's step: #2811 S2b-2a,
    ``test_contest_record_2811``.)"""
    case = await build("N:held_fulfilled")
    old = _stored(case, 3)
    assert old.resolution.pending_check_reason is None, "premise: the default"
    folded = compute_case_outcome(old, case, at=WritePoint.COMMIT)
    assert folded.shape == CURRENT_OUTCOME_SHAPE
    assert (
        folded.resolution.pending_check_reason
        == PendingCheckReason.FULFILLED_BEFORE_ASK
    )

    monkeypatch.delitem(SHAPE_STEPS, 4)
    with pytest.raises(KeyError):
        compute_case_outcome(old, case, at=WritePoint.COMMIT)
