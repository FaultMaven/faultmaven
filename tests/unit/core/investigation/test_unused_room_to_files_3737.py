"""#3737: on a step that is given no tool to search a file, the prompt room that no
section uses goes to the case's files. Every other section, every step with such a
tool, and the answer that has the reply schema's room (#3726) are what they were
before; no prompt passes its target or the model's window.
"""

from __future__ import annotations

import random
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from freezegun import freeze_time

from faultmaven.config.settings import get_settings
from faultmaven.core.investigation.prompts import fence
from faultmaven.core.investigation.prompts.context_builder import entity_highlights
from faultmaven.core.investigation.prompts.templates import assembly as templates
from faultmaven.modules.case.contracts import CaseState, MitigationRecord
from tests.case_builders import inquiry_case
from tests.eval.prompt_composition import replay, scores
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN
from tests.unit.core.investigation.prompts.evidence_fill_cases_3683 import (
    case,
    file,
    output,
    row,
)
from tests.unit.core.investigation.test_schema_once_3726 import (
    NOW,
    RANK,
    _built,
    _count,
    _quote,
    _shown,
    _told,
    unused_room_off,
)

pytestmark = pytest.mark.unit

TARGET, MARGIN = 32_000, 256
#: Fence values of the same length that cost 9 and 14 tokens a tag.
CHEAP, DEAR = "593ad699", "3b9f0c7e"


def _case(stage: str, count: int, chars: int = 3_900, rows: bool = False):
    """A case whose files were sent on earlier turns, one a turn."""
    files = [file(n, n, output(n, chars)) for n in range(1, count + 1)]
    turn = count + 2
    if stage == "inquiry":
        return inquiry_case(
            case_id="case_3737aaaaaaaa", current_turn=turn, uploaded_files=files
        )
    cited = [row(n, uf, extract=_quote(n, 9)) for n, uf in enumerate(files[::3], 1)]
    a_case = case(turn, files, cited if rows else ())
    if stage == "mitigation":
        record = MitigationRecord(proposed_at_turn=1, accepted=True)
        a_case.progress.mitigation = record
    a_case.progress.solution_accepted = stage == "treatment"
    return a_case


def _before(a_case, **options) -> SimpleNamespace:
    """The prompt with the unused room left empty."""
    with unused_room_off():
        return _built(a_case, **options)


def _whole(prompt: str, a_case) -> int:
    states = scores.files_shown(prompt, replay.Moment(a_case, "", NOW))
    return list(states.values()).count(scores.WHOLE)


def _highlights():
    found = entity_highlights.EntityHighlightRow
    rows = tuple(found(f"10.0.0.{n}", n, 1) for n in range(1, 6))
    return [entity_highlights.EntityHighlightGroup("ip", rows)]


def _prompt(a_case, **options) -> str:
    """As the product builds it, its fence value minted."""
    with freeze_time(NOW):
        return templates.get_prompt_for_case(
            a_case,
            "What next?",
            provider_name=replay.PROVIDER,
            model_name=replay.MODEL,
            processing_mode="directed_analysis",
            **options,
        )


def _tokens(text: str) -> set[str]:
    return set(re.findall(r'fence="(\w+)"', text))


@pytest.fixture
def sections(monkeypatch) -> list[dict]:
    """The sections of each build of the prompt."""
    found, real = [], templates.build_investigation_context

    def spy(*args, **kwargs):
        found.append(dict(real(*args, **kwargs)))
        return dict(found[-1])

    monkeypatch.setattr(templates, "build_investigation_context", spy)
    return found


def test_the_larger_build_keeps_the_fence_value_of_the_one_it_grows(sections):
    a_case = _case("mitigation", 15, rows=True)
    prompts = []
    for _ in range(2):
        sections.clear()
        prompts.append(
            _prompt(a_case, kb_results=_told(a_case, 3), gathered_results=("ok",))
        )
        first, before, after = sections
        resized = _tokens("".join(before.values()))
        assert _tokens("".join(first.values())) != resized, "the others mint their own"
        assert before.pop("evidence") != after.pop("evidence")
        assert before == after
        assert len(_tokens("".join([*before.values(), *after.values()]))) == 1
    one, other = map(_tokens, prompts)
    assert len(one) == len(other) == 1 and one != other, "never shared by two prompts"


def test_a_file_that_holds_the_first_builds_fence_value_gets_another(
    monkeypatch, sections
):
    values = iter([CHEAP, CHEAP, DEAR])
    monkeypatch.setattr(fence, "mint_token", lambda: next(values))
    prompt = _prompt(_holding(CHEAP, files=1))

    assert _tokens("".join(sections[0].values())) == {CHEAP}
    assert "request id" not in sections[0]["evidence"]
    assert f"request id {CHEAP} done" in prompt, "the larger build shows the line"
    assert prompt.count(CHEAP) == 1 and _tokens(prompt) == {DEAR}
    assert fence.absorbed_delimiters(prompt, DEAR) == []


def test_no_prompt_of_many_small_files_passes_the_target():
    """Where the larger build always had a new fence value, which can cost more on
    every tag, about one in seven of these did."""
    draw = random.Random(33)
    sizes = [150] * 40 + [draw.randint(5_000, 15_000) for _ in range(10)]
    a_case = case(
        8, [file(n, n % 6 + 1, output(n, size)) for n, size in enumerate(sizes, 1)]
    )
    record = MitigationRecord(proposed_at_turn=1, accepted=True)
    a_case.progress.mitigation = record
    assert max(_count(_prompt(a_case)) for _ in range(40)) <= TARGET


@pytest.fixture
def builds(monkeypatch) -> list:
    """The files' room of each build of the prompt's sections."""
    rooms, real = [], templates.build_investigation_context

    def spy(*args, **kwargs):
        rooms.append(kwargs.get("files_room", 0))
        return real(*args, **kwargs)

    monkeypatch.setattr(templates, "build_investigation_context", spy)
    return rooms


@pytest.mark.parametrize(
    "stage,count,options",
    [
        ("diagnosis", 8, {}),
        ("mitigation", 20, {}),
        ("treatment", 12, {}),
        ("inquiry", 30, {}),
        pytest.param(
            "diagnosis", 8, {"gathered_results": ("3 lines found",)}, id="tools failed"
        ),
        pytest.param(
            "diagnosis", 8, {"tools": frozenset({"kb_qa"})}, id="runbook search alone"
        ),
    ],
)
def test_room_that_nothing_uses_shows_more_files(stage, count, options):
    a_case = _case(stage, count)
    before, after = _before(a_case, **options), _built(a_case, **options)

    assert _count(before.prompt) < TARGET - MARGIN - 1_000, "room was left"
    assert _whole(before.prompt, a_case) < _whole(after.prompt, a_case)
    record = after.report.allocation
    assert _count(after.prompt) == record.used_tokens <= TARGET == record.target_tokens


def test_a_single_file_that_the_item_cap_cut_is_shown_whole():
    a_case = _case("diagnosis", 1, 14_000)
    assert _whole(_before(a_case).prompt, a_case) == 0
    after = _built(a_case)
    assert _whole(after.prompt, a_case) == 1 and _count(after.prompt) <= TARGET


@pytest.mark.parametrize("stage", ["diagnosis", "mitigation", "treatment", "inquiry"])
@pytest.mark.parametrize("seed", range(6))
def test_no_other_section_changes_and_no_file_or_row_is_shown_less(stage, seed):
    """With a conversation, a journal, runbook sections and entity highlights."""
    a_case = _case(stage, 6 + 3 * seed, [3_900, 900, 9_000][seed % 3], rows=True)
    options = dict(
        kb_results=_told(a_case, seed), entity_highlight_groups=_highlights()
    )
    before, after = _before(a_case, **options), _built(a_case, **options)

    assert after.others == before.others and after.runbooks == before.runbooks
    shown, now = _shown(before.prompt, a_case), _shown(after.prompt, a_case)
    assert {key: now[key] for key in shown if now[key] < shown[key]} == {}
    assert _count(after.prompt) <= max(TARGET, _count(before.prompt))


@pytest.mark.parametrize(
    "tools",
    [
        DEFAULT_GIVEN,
        frozenset({"search_file"}),
        frozenset({"case_evidence_search"}),
    ],
    ids=["default", "search_file", "case_evidence_search"],
)
def test_a_step_that_can_search_a_file_is_unchanged(builds, tools):
    a_case = _case("diagnosis", 8)
    after = _built(a_case, tools=tools)
    assert not any(builds)
    assert after.prompt == _before(a_case, tools=tools).prompt


@pytest.mark.parametrize("ended", [False, True], ids=["no file", "terminal"])
def test_a_case_with_nothing_to_show_is_built_once(builds, ended):
    a_case = _case("diagnosis", 8 if ended else 0)
    if ended:
        ended_as = {
            "state": CaseState.RESOLVED,
            "resolved_at": datetime.now(timezone.utc),
        }
        a_case = a_case.model_copy(update=ended_as)
    replay.prompt_for(replay.Moment(a_case, "What next?", NOW))
    assert builds == [0]


def test_there_is_no_second_build_without_room(builds):
    a_case = _case("inquiry", 2)
    used = _count(_before(a_case).prompt)
    for spare, rooms, fallback in (
        (0, [0], "none"),
        (100, [0, 100], "none"),
        (-3_000, [0], "starvation"),
    ):
        builds.clear()
        report = templates.PromptReport()
        replay.prompt_for(
            replay.Moment(a_case, "What next?", NOW),
            processing_mode="directed_analysis",
            target_tokens=used + MARGIN + spare,
            prompt_report=report,
        )
        assert (builds, report.fallback_reason) == (rooms, fallback)


def _after_gathering():
    """Many small earlier files, then large ones from the previous turn, which come
    first in the order: with both rooms at once they took the place of small ones."""
    files = [file(n, n % 6 + 1, output(n, 700)) for n in range(1, 25)]
    files += [file(n, 7, output(n, 3_900)) for n in range(25, 37)]
    rows = [row(n, uf, extract=_quote(n, 9)) for n, uf in enumerate(files[::3], 1)]
    return case(8, files, rows)


@pytest.mark.parametrize("room", [3_000, 6_000, 16_562])
@pytest.mark.parametrize(
    "build",
    [
        _after_gathering,
        lambda: _case("diagnosis", 20),
        lambda: _case("mitigation", 30, rows=True),
        lambda: _case("treatment", 3, 14_000),
    ],
    ids=["small then large", "diagnosis", "mitigation", "cut files"],
)
def test_a_prompt_with_the_callers_room_takes_no_more(build, room):
    a_case = build()
    options = dict(
        files_room=room, kb_results=_told(a_case, 1), gathered_results=("3 lines",)
    )
    before, after = _before(a_case, **options), _built(a_case, **options)
    assert after == before
    assert after.report.allocation.target_tokens == TARGET + room


def test_the_target_or_a_small_window_bounds_both_rooms_with_the_margin_free():
    """Small files, which fill the room to within a file's size."""
    a_case, window = _case("diagnosis", 90, 300), {"target_tokens": 30_000}
    for options, most in (
        ({}, TARGET),
        (window, 30_000),
        ({"files_room": 6_000, **window}, 30_000),
    ):
        built = _built(a_case, **options)
        assert built.report.allocation.target_tokens == most
        assert most - 2 * MARGIN < _count(built.prompt) <= most - MARGIN


def _holding(token: str, files: int, chars: int = 400):
    """A case of ``files`` files and one that the item cap cuts, whose text holds
    ``token`` where only the larger build reads it."""
    a_case = _case("inquiry", files, chars)
    lines = output(99, 14_000).splitlines()
    lines.insert(len(lines) // 2, f"request id {token} done")
    last = file(99, a_case.current_turn - 1, "\n".join(lines))
    a_case.uploaded_files = [*a_case.uploaded_files, last]
    return a_case


@pytest.mark.parametrize("taken", [True, False], ids=["same value", "another"])
@pytest.mark.parametrize(
    "size,options,most",
    [
        ((60, 400, 3), {}, TARGET),
        ((90, 150, 1), {"files_room": 500, "target_tokens": 30_000}, 30_000),
    ],
    ids=["past the target", "past the window"],
)
def test_a_larger_prompt_that_does_not_fit_is_not_sent(
    monkeypatch, builds, size, options, most, taken
):
    """A fence value of its own can cost more on every tag. Then the prompt built
    before it is sent, and everything recorded describes that one. No margin, which is
    a valid setting, so that the value alone decides."""
    monkeypatch.setattr(get_settings().prompt_budget, "overhead_margin_tokens", 0)
    monkeypatch.setattr(fence, "mint_token", lambda: DEAR if any(builds) else CHEAP)
    files, chars, seed = size
    a_case = _holding("0" * 8 if taken else CHEAP, files, chars)
    sections = _told(a_case, seed)
    real = templates.build_investigation_context

    def build(*args, **kwargs):
        ctx = real(*args, **kwargs)
        if kwargs.get("files_room"):
            kwargs["kb_rendered"].append({"n": "only the larger build"})
        return ctx

    def sent(**more):
        runbooks, report = [], templates.PromptReport()
        prompt = _prompt(
            a_case,
            kb_results=sections,
            kb_rendered=runbooks,
            prompt_report=report,
            **more,
        )
        return prompt, runbooks, report.allocation

    monkeypatch.setattr(templates, "build_investigation_context", build)
    with unused_room_off():
        before = sent(**{**options, "files_room": 0})
    assert not any(builds)
    after = sent(**options)
    assert any(builds)
    prompt, _, record = after
    assert _count(prompt) == record.used_tokens <= most
    assert (after == before) is not taken
