"""#3726: a model that is shown the reply schema in ``response_format`` is not sent
it again as text, and the answer after a gathering step, which can open no file,
gives the room to the case's files. Every other receiver's requests, and every
other step's, are ``main``'s.
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from faultmaven.core.investigation.prompts.context_builder import evidence
from faultmaven.utils import model_context
from tests.eval.prompt_composition import replay, scores
from tests.unit.core.investigation import schema_once_cases_3726 as cases
from tests.unit.core.investigation.prompts.test_prompt_composition_set_3647 import (
    _files,
    _output,
)

pytestmark = pytest.mark.unit

MAIN = json.loads(cases.ORACLE.read_text(encoding="utf-8"))
#: The tokens of a diagnosis reply's schema.
ROOM = 16_545
RANK = (scores.ABSENT, scores.GROUPED, scores.NAMED, scores.CUT, scores.WHOLE)


@pytest.mark.parametrize("scenario", cases.SCENARIOS)
def test_a_receiver_that_keeps_the_text_is_sent_what_main_sent(scenario):
    sent = [cases.described(r) for r in cases.sent(scenario, "keeps")]
    assert sent == MAIN[scenario]


@pytest.mark.parametrize("scenario", cases.SCENARIOS)
def test_a_receiver_shown_the_schema_is_not_sent_it_as_text(scenario):
    requests = cases.sent(scenario, "shown")
    sent = [cases.described(r) for r in requests]

    assert [r["schema"] for r in sent] == [None] * len(sent)
    shape = requests[-1]["response_format"]["json_schema"]
    assert shape["strict"] is True and "agent_response" in json.dumps(shape["schema"])
    # Only the answer after a gathering step is built differently.
    same = sent[:-1] if scenario == "gathers" else sent
    assert [r["text"] for r in same] == [r["text"] for r in MAIN[scenario]][: len(same)]


def test_the_room_goes_to_the_files_of_the_answer_after_gathering():
    answer = cases.described(cases.sent("gathers", "shown")[-1])
    before = MAIN["gathers"][-1]

    assert answer["tokens"] <= before["tokens"], "never a larger request"
    assert set(before["files"].values()) == {scores.WHOLE, scores.CUT, scores.NAMED}
    assert set(answer["files"].values()) == {scores.WHOLE}
    sizes = {
        f.file_id: len(f.structural_index)
        for f in replay.case_at(cases.TURN).case.uploaded_files
    }
    (cut,) = (i for i, state in before["files"].items() if state == scores.CUT)
    assert sizes[cut] == 5_285


def _grown(moment, room=ROOM):
    """The prompt's growth in tokens, and each file's state without and with it."""
    build = lambda **kw: replay.prompt_for(
        moment, processing_mode="directed_analysis", **kw
    )
    plain, roomy = build(), build(files_room=room)
    states = [list(scores.files_shown(p, moment).values()) for p in (plain, roomy)]
    return cases.count(roomy) - cases.count(plain), *states


@pytest.mark.parametrize("room", [300, 2_983, ROOM])
@pytest.mark.parametrize(
    "sizes",
    [[30_000, 5_000, 900], [1_500] * 60, [9_000] * 12, [15_000] * 3 + [700] * 90],
    ids=["one over the limit", "many small", "many cut", "mixed"],
)
def test_no_file_is_shown_worse_and_the_room_is_not_exceeded(sizes, room):
    moment = _files(*[_output(turn, n) for turn, n in enumerate(sizes, start=1)])
    growth, before, after = _grown(moment, room)
    assert all(RANK.index(b) <= RANK.index(a) for b, a in zip(before, after))
    assert growth <= room
    assert room < ROOM or after != before


def test_a_cut_file_is_shown_whole_up_to_four_item_caps(monkeypatch):
    moment = _files(_output(1, 14_000), _output(2, 17_500))
    assert _grown(moment)[1:] == ([scores.CUT] * 2, [scores.WHOLE, scores.CUT])
    monkeypatch.setattr(evidence, "EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM", 5_000)
    assert _grown(moment)[2] == [scores.WHOLE] * 2


def test_the_previous_turns_cut_file_is_first_then_the_smallest():
    moment = _files(_output(1, 9_000), _output(2, 6_000), _output(3, 14_000))
    shown = [_grown(moment, room)[2] for room in range(1_000, 12_000, 500)]
    order = [scores.WHOLE in s and s.index(scores.WHOLE) for s in shown]
    assert next(i for i in order if i is not False) in (1, 2)
    full = [tuple(s) for s in shown if s[2] == scores.WHOLE]
    assert full[0] == (scores.CUT, scores.CUT, scores.WHOLE)
    assert (scores.CUT, scores.WHOLE, scores.WHOLE) in full


def test_a_small_window_clamps_the_room(monkeypatch):
    moment = _files(*[_output(turn, 9_000) for turn in range(1, 13)])
    plain = cases.count(replay.prompt_for(moment, processing_mode="directed_analysis"))
    resolve = model_context.resolve_model_budget
    for left in (0, 4_000):
        monkeypatch.setattr(
            model_context,
            "resolve_model_budget",
            lambda *a, **kw: dataclasses.replace(
                resolve(*a, **kw), prompt_budget=plain + left
            ),
        )
        growth, *_ = _grown(moment)
        assert growth <= left
        assert (growth > 2_000) is (left > 0)
