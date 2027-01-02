"""#3737: on a step that is given no tool to search a file, the prompt room that no
section uses goes to the case's files. Every other section, and every step with such
a tool, is what it was before; no prompt passes its target or the model's window.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from faultmaven.config.settings import get_settings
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
    for spare, rooms in ((0, [0]), (100, [0, 100])):
        builds.clear()
        built = _built(a_case, target_tokens=used + MARGIN + spare)
        assert builds == rooms and built.report.allocation.fallback_reason == "none"


def test_the_callers_room_and_the_unused_room_add_up():
    a_case, room = _case("diagnosis", 20), 6_000
    before, after = (build(a_case, files_room=room) for build in (_before, _built))

    assert _whole(before.prompt, a_case) < _whole(after.prompt, a_case)
    for built in (before, after):
        record = built.report.allocation
        assert record.target_tokens == TARGET + room
        assert _count(built.prompt) == record.used_tokens <= TARGET + room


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


@pytest.mark.parametrize("fits", [True, False])
def test_a_grown_prompt_past_the_window_is_not_sent(monkeypatch, fits):
    """The grown build has a fence value of its own, which can cost more. Then the
    prompt built before it is sent, and everything recorded describes that one. No
    margin, which is a valid setting, so that the fence value alone decides."""
    monkeypatch.setattr(get_settings().prompt_budget, "overhead_margin_tokens", 0)
    a_case, window = _case("inquiry", 30), 30_000
    sections = _told(a_case, seed=3)
    options = dict(kb_results=sections, target_tokens=window)
    real, grown = templates.build_investigation_context, []

    def build(*args, **kwargs):
        more = kwargs.get("files_room", 0) > 0
        monkeypatch.setattr(replay, "FENCE", CHEAP if fits or not more else DEAR)
        ctx = real(*args, **kwargs)
        if more:
            grown.append(ctx)
            kwargs["kb_rendered"].append({"n": "only the grown build"})
        return ctx

    def sent(**more):
        runbooks, report = [], templates.PromptReport()
        prompt = replay.prompt_for(
            replay.Moment(a_case, "What next?", NOW),
            processing_mode="directed_analysis",
            kb_rendered=runbooks,
            prompt_report=report,
            **options,
            **more,
        )
        return prompt, runbooks, report.allocation

    monkeypatch.setattr(templates, "build_investigation_context", build)
    with unused_room_off():
        before = sent()
    assert not grown
    after = sent(files_room=500)
    assert len(grown) == 1
    prompt, _, record = after
    assert _count(prompt) == record.used_tokens <= window
    assert (after == before) is not fits
