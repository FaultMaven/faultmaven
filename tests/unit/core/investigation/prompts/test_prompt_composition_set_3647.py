"""#3647: the proof set of ``tests/eval/prompt_composition/`` measures what its
README says, and refuses what it cannot measure.

The scores are pinned on small built cases, whose state is exact: a sound input,
and one damaged in one respect only. The recorded case is pinned against what
its own turns recorded. But for two needs the prompt lists while open, no test
here pins what today's prompt scores on it: that is what later stages change.
"""

from __future__ import annotations

import copy
import re
from datetime import datetime, timedelta, timezone

import pytest

from faultmaven.core.investigation.kb_push import prompt_kb_entries
from faultmaven.modules.case.contracts import (
    CaseState,
    Evidence,
    EvidenceSourceType,
    UploadedFile,
)
from faultmaven.modules.case.domain.models.evidence_needs import EvidenceNeed
from tests.case_builders import investigating_case
from tests.eval.prompt_composition import compare, replay, scores
from tests.eval.prompt_composition.replay import NO_TOOLS, TURNS, WITH_TOOLS, Moment

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
ALL_TURNS = pytest.mark.parametrize("turn", TURNS)


# --- Small built cases -------------------------------------------------------


def _file(turn: int, text: str) -> UploadedFile:
    return UploadedFile(
        file_id=f"file_{turn:012x}",
        filename=f"output-{turn}.txt",
        size_bytes=len(text),
        uploaded_at_turn=turn,
        uploaded_at=NOW,
        storage_ref=f"files/output-{turn}.txt",
        structural_index=text,
        data_type="logs",
    )


def _output(turn: int, chars: int) -> str:
    """Command output whose lines are all different, about ``chars`` long."""
    line = "10:00:{0:02d} worker-{1} handled request {0:05d} in 12 ms"
    return "\n".join(line.format(n, turn) for n in range(chars // 45))


def _moment(turn: int, **fields) -> Moment:
    case = investigating_case(symptom="Checkout is down", current_turn=turn, **fields)
    return Moment(case, "What next?", NOW)


def _files(*texts: str) -> Moment:
    """One file on each of the first turns, and none on this one. The engine's
    row makes the prompt fit earlier files as it does past a case's first row."""
    row = Evidence(
        category="symptom_evidence",
        primary_purpose="Shows the symptom",
        summary="Checkout is down.",
        source_type="engine_inference",
        collected_by="engine",
        collected_at_turn=1,
    )
    files = [_file(turn, text) for turn, text in enumerate(texts, start=1)]
    return _moment(len(texts) + 1, uploaded_files=files, evidence=[row])


def _shown(moment: Moment, tools=NO_TOOLS) -> list[str]:
    prompt = replay.prompt_for(moment, tools, processing_mode="directed_analysis")
    return list(scores.files_shown(prompt, moment).values())


def test_a_file_scores_worse_for_each_way_the_prompt_loses_it():
    small, long = _output(1, 400), _output(1, 9_000)
    assert _shown(_files(small)) == [scores.WHOLE]
    assert _shown(_files(long)) == [scores.CUT]
    assert _shown(_files(small), WITH_TOOLS) == [scores.NAMED]

    crowded = _shown(_files(*[_output(turn, 3_000) for turn in range(12)]))
    assert set(crowded) == {scores.WHOLE, scores.NAMED}


def test_a_file_is_grouped_only_by_a_line_that_says_which_turns():
    moment = _files(*["$ " + "kubectl get pods " * 9] * 120)
    prompt = replay.prompt_for(moment)
    shown = list(scores.files_shown(prompt, moment).values())
    assert set(shown) == {scores.GROUPED, scores.NAMED, scores.WHOLE}
    left = f'<earlier_files count="{shown.count(scores.GROUPED)}" first_turn="'
    assert left in prompt
    wrong = prompt.replace(left, left.replace('="', '="9', 1))
    states = scores.files_shown(wrong, moment).values()
    assert set(states) == {scores.ABSENT, scores.NAMED, scores.WHOLE}


def test_a_quoted_line_is_not_a_files_own_text():
    """The instructions name ``<evidence>`` bare, so only the section is read."""
    moment = _files(_output(1, 9_000))
    file = moment.case.uploaded_files[0]
    quote = file.structural_index.splitlines()[3]
    row = moment.case.evidence[0].model_copy(
        update={
            "evidence_id": "ev_0123456789ab",
            "source_file_id": file.file_id,
            "source_type": EvidenceSourceType.LOGS,
            "extract": quote,
        }
    )
    moment.case.evidence = [row]
    prompt = replay.prompt_for(moment, WITH_TOOLS, processing_mode="directed_analysis")
    assert f">{quote}</verbatim_quote" in prompt
    assert scores.files_shown(prompt, moment) == {file.file_id: scores.NAMED}


def test_a_fact_in_the_part_cut_from_a_file_is_not_held():
    fact = {"fact": "the port", "sent_on_turn": 1, "texts": ["port:  8085"]}
    lines = _output(1, 9_000).splitlines()
    lines.insert(len(lines) // 2, "port: 8085")

    def held(moment: Moment, turn: int) -> dict:
        prompt = replay.prompt_for(moment)
        return scores.facts_held(prompt, [fact], turn)

    assert held(_files("port:\n  8085"), 2) == {"the port": True}
    assert held(_files("\n".join(lines)), 2) == {"the port": False}
    assert held(_files("port: 8085"), 1) == {}, "not sent yet"


def _conversation() -> Moment:
    """Seven turns of talk; one check asked for on turn 5, answered on turn 6."""
    talk = {5: ("Hm.", "Please run the pool check."), 6: ("The pool is full.", "Ok.")}
    messages = [
        {"turn_number": turn, "role": role, "content": text}
        for turn in range(1, 8)
        for role, text in zip(("user", "assistant"), talk.get(turn, ("Yes.", "Noted.")))
    ]
    moment = _moment(8, messages=messages)
    moment.case.evidence_needs.append(
        EvidenceNeed(
            case_id=moment.case.case_id,
            purpose="causal_verification",
            request_text="Please run the pool check.",
            rationale="The pool may be full.",
            state="superseded",
            superseded_reason="answered",
            surfaced_turns=[5],
            created_at_turn=5,
        )
    )
    return moment


def test_a_request_and_its_answer_are_lost_when_the_conversation_is_cut():
    moment = _conversation()
    full = replay.prompt_for(moment, use_state_summary=False)
    cut = replay.prompt_for(moment, use_state_summary=True)
    need = moment.case.evidence_needs[0].need_id
    assert scores.asks_held(full, moment) == [(need, 5, True, True)]
    assert scores.asks_held(cut, moment) == [(need, 5, False, False)]
    # The same words under another turn's heading are another message.
    moved = full.replace("TURN 6:", "TURN 7:")
    assert scores.asks_held(moved, moment) == [(need, 5, True, False)]


def test_a_request_the_list_of_needs_shortens_is_still_shown():
    needs = [
        _conversation()
        .case.evidence_needs[0]
        .model_copy(
            update={
                "need_id": f"eneed_{n:012x}",
                "request_text": f"{n} " + "waiting client, " * 20,
                "purpose": "symptom_verification",
                "state": "pending",
                "superseded_reason": None,
                # Half are asks the engine has stopped putting: another list.
                "surfaced_turns": [1, 2, 3] if n % 2 else [7],
            }
        )
        for n in range(30)
    ]
    talk = [{"turn_number": n, "role": "user", "content": "Ok."} for n in range(1, 9)]

    def built(pool: list, message: str = "What next?") -> tuple[str, list[str]]:
        """The prompt, and the needs whose request it is found to hold."""
        moment = _moment(20, evidence_needs=pool, messages=talk)
        moment = moment._replace(message=message)
        prompt = replay.prompt_for(moment)
        assert not any(need.request_text in prompt for need in pool)
        asks = scores.asks_held(prompt, moment)
        return prompt, sorted({ask.need_id for ask in asks if ask.request_held})

    one, held = built(needs[:1])
    assert held == [needs[0].need_id]

    # Too many to list: the last are named only, by an id and no text.
    many, held = built(needs)
    unlisted = re.findall(r"eneed_\w+", " ".join(re.findall("ids not shown:.*", many)))
    assert unlisted and held
    assert held == sorted({need.need_id for need in needs} - set(unlisted))

    # The user quotes the list, and the need is closed.
    quote = re.search(r"^<evidence_needs>$.*?^</evidence_needs>$", one, re.S | re.M)
    closed = needs[0].model_copy(
        update={"state": "superseded", "superseded_reason": "answered"}
    )
    quoted, held = built([closed], quote.group())
    assert quote.group() in quoted and held == []


def test_an_answer_without_reasoning_is_told_from_one_with():
    for effort, tokens in (("medium", 412), ("none", 0), ("medium", 0)):
        call = {"reasoning_effort": effort, "reasoning_tokens": tokens}
        assert scores.answered_without_reasoning(call) is (tokens == 0)
    with pytest.raises(ValueError, match="not recorded"):
        scores.answered_without_reasoning({"reasoning_effort": "medium"})


def test_a_repeated_ask_stored_as_a_new_need_is_counted():
    first, second = (
        _conversation().case.evidence_needs[0].model_copy(update={"created_at_turn": n})
        for n in (5, 7)
    )
    needs, pool, disk = [second, first], ["pool check"], ["disk check"]

    def repeats(second_asks: list[str]) -> list[str]:
        key = {first.need_id: pool, second.need_id: second_asks}
        return scores.repeats_stored_as_new(needs, key)

    assert repeats(disk) == []
    assert repeats(pool + disk) == [], "it asks for something new as well"
    assert repeats(pool) == [second.need_id]
    with pytest.raises(ValueError, match="not in the key"):
        scores.repeats_stored_as_new(needs, {first.need_id: pool})


# --- The recorded case -------------------------------------------------------


@pytest.fixture(scope="module")
def record() -> dict:
    return replay.load_json("recorded_case.json")


def _mismatches(moment: Moment, record: dict) -> list[str]:
    """Where the case differs from what the turns up to this one recorded."""
    case, turn = moment.case, moment.case.current_turn
    history = {t["turn_number"]: t for t in record["turn_history"]}
    reply = replay.message_row(record, turn, "assistant")["metadata"]
    sent = [replay.files_sent(record, n) for n in range(1, turn + 1)]

    def added(field: str) -> set[str]:
        return {i for n in range(1, turn) for i in history[n][field]}

    held = {
        "files": {f.file_id for f in case.uploaded_files},
        "sent now": {f.file_id for f in case.uploaded_files if f.arrived_on(turn)},
        "evidence": {e.evidence_id for e in case.evidence},
        "hypotheses": set(case.hypotheses),
        "solutions": {s.solution_id for s in case.solutions},
        "journal": len(case.investigation_journal),
        "runbooks": [
            (e["parent_document_id"], e["summary"], e["score"])
            for e in prompt_kb_entries(case)
        ],
    }
    recorded = {
        "files": set().union(*sent),
        "sent now": sent[-1],
        "evidence": added("evidence_added"),
        "hypotheses": added("hypotheses_generated"),
        "solutions": added("solutions_proposed"),
        "journal": history[turn]["prompt_allocation"]["journal_entries"],
        "runbooks": [
            (s["metadata"]["document_id"], s["content"], s["confidence"])
            for s in reply["kb_sources"]
            if s["metadata"]["trigger"] == "symptom"
        ],
    }
    return [name for name in held if held[name] != recorded[name]]


@ALL_TURNS
def test_a_replayed_turn_holds_what_the_turns_recorded(turn, record):
    moment = replay.case_at(turn, record)
    assert _mismatches(moment, record) == []

    files = moment.case.uploaded_files
    files.remove(min(files, key=lambda f: f.size_bytes))
    assert "files" in _mismatches(moment, record), "the smallest file is missed"


def _dates(value) -> list[datetime]:
    """Every value of a dumped case that is a date, free text aside."""
    if isinstance(value, dict):
        return [d for item in value.values() for d in _dates(item)]
    if isinstance(value, list):
        return [d for item in value for d in _dates(item)]
    if not isinstance(value, str):
        return []
    try:
        date = datetime.fromisoformat(value)
    except ValueError:
        return []
    return [date if date.tzinfo else date.replace(tzinfo=timezone.utc)]


def _plant_later(record: dict, turn: int, now: datetime) -> dict:
    """The record with one more of each kind of row, written just after the
    turn's message. A file on this turn is legitimate, so it comes a turn on."""
    record = copy.deepcopy(record)
    late = (now + timedelta(seconds=1)).isoformat()

    for field, id_key, turn_key, time_key in (
        ("evidence", "evidence_id", "collected_at_turn", "collected_at"),
        ("evidence_needs", "need_id", "created_at_turn", "created_at"),
        ("solutions", "solution_id", None, "proposed_at"),
        ("proposed_actions", "action_id", "proposed_in_turn", "proposed_at"),
        ("action_attempts", "attempt_id", None, "submitted_at"),
        ("causal_edges", "edge_id", "created_at_turn", "created_at"),
        ("causal_nodes", "node_id", "generated_at_turn", "proposed_at"),
        ("hypotheses", "hypothesis_id", "generated_at_turn", None),
        ("investigation_journal", None, "turn", None),
        ("messages", "message_id", "turn_number", "created_at"),
        ("uploaded_files", "file_id", "uploaded_at_turn", "uploaded_at"),
    ):
        rows = record[field]
        row = copy.deepcopy(
            next(iter(rows.values() if isinstance(rows, dict) else rows))
        )
        for key, value in ((turn_key, turn), (time_key, late)):
            if key:
                assert key in row
                row[key] = value
        if id_key:
            row[id_key] = row[id_key].split("_")[0] + "_00000000aaaa"
        if field == "uploaded_files":
            row[turn_key] = turn + 1
        if isinstance(rows, dict):
            rows[row[id_key]] = row
        else:
            rows.append(row)

    for field in ("hypotheses", "causal_nodes"):
        for holder in record[field].values():
            for link in holder["evidence_links"][:1]:
                holder["evidence_links"].append({**link, "analyzed_at": late})
    return record


@ALL_TURNS
def test_a_replayed_turn_holds_nothing_from_after_its_message(turn, record):
    moment = replay.case_at(turn, record)
    dump = moment.case.model_dump(mode="json")
    dates = _dates(dump)
    assert len(dates) > 100
    assert max(dates) <= moment.now
    assert max(t for n in dump["evidence_needs"] for t in n["surfaced_turns"]) < turn

    planted = _plant_later(record, turn, moment.now)
    assert replay.case_at(turn, planted).case.model_dump(mode="json") == dump


@ALL_TURNS
def test_a_recorded_turn_builds_both_steps_on_its_own_clock(turn, record):
    moment = replay.case_at(turn, record)
    earlier = [f for f in moment.case.uploaded_files if f.uploaded_at_turn < turn]
    for tools in (NO_TOOLS, WITH_TOOLS):
        prompt = replay.prompt_for(moment, tools)
        assert f"CURRENT_TIME: {moment.now.isoformat()}\n" in prompt
        assert f"CASE_ID: {moment.case.case_id}" in prompt
        assert len(scores.files_shown(prompt, moment)) == len(earlier)


def test_a_recorded_turn_is_built_in_the_mode_the_service_gave_it(record):
    moments = {turn: replay.case_at(turn, record) for turn in TURNS}
    modes = {turn: replay.mode_of(moment) for turn, moment in moments.items()}
    assert modes == {**dict.fromkeys(TURNS, "directed_analysis"), 27: "triage"}

    own, same, triage = (
        replay.prompt_for(moments[18], WITH_TOOLS, **options)
        for options in (
            {},
            {"processing_mode": modes[18]},
            {"processing_mode": "triage"},
        )
    )
    assert own == same != triage


@pytest.mark.parametrize(
    "text, state, mode",
    [
        (_output(8, 400), "investigating", "directed_analysis"),
        ("ok", "investigating", "triage"),
        (_output(8, 400), "inquiry", "triage"),
    ],
)
def test_only_a_file_with_something_to_read_changes_the_mode(text, state, mode):
    moment = _moment(8, uploaded_files=[_file(8, text)])
    moment.case.state = CaseState(state)
    assert replay.mode_of(moment._replace(message="Here is the output.")) == mode


def test_a_need_is_open_until_the_last_turn_the_record_shows_it_open(record):
    final = {n["need_id"]: n["state"] for n in record["evidence_needs"]}
    open_on = {need_id: [] for need_id in final}
    for turn in TURNS:
        for need in replay.case_at(turn, record).case.evidence_needs:
            assert need.is_outstanding == (need.superseded_reason is None)
            if need.is_outstanding:
                open_on[need.need_id].append(turn)
            else:
                assert need.state.value == final[need.need_id]
    assert {need_id: turns for need_id, turns in open_on.items() if turns} == {
        "eneed_327b579cddce": [16, 17],  # asked for on turns 12 and 16
        "eneed_cf6ecfaea979": [16, 17, 18, 19],  # on 13 and 15; closed on 19
        "eneed_518475bee9da": [18, 19],  # on 17 and 18
        "eneed_942743702d35": [20, 21, 22],  # on 19 and 21
        "eneed_b33a26277efd": [21, 22, 23],  # on 20 and 22
        "eneed_326ea777c0ec": [25, 26, 27],  # on 24 and 25; never closed
        "eneed_333d42004fb1": [27],  # on 26 and 27; never closed
    }


@pytest.mark.parametrize(
    "turn, entry, still_open",
    [
        (17, "- [eneed_cf6ecfaea979] This read-only check can show whether", True),
        (19, "- [eneed_cf6ecfaea979] This read-only check can show whether", True),
        (20, "- [eneed_cf6ecfaea979]", False),
        (20, "- [eneed_942743702d35] This output will show whether", True),
    ],
)
def test_the_prompt_lists_a_need_that_was_still_open(turn, entry, still_open, record):
    prompt = replay.prompt_for(replay.case_at(turn, record))
    listed = re.search(r"^<evidence_needs>$.*?^</evidence_needs>$", prompt, re.S | re.M)
    assert (entry in listed.group()) is still_open


def test_two_builds_of_a_step_are_the_same_bytes(record):
    first, second = (replay.prompt_for(replay.case_at(16, record)) for _ in "ab")
    assert first == second


def test_a_turn_that_cannot_be_rolled_back_to_is_refused(record):
    with pytest.raises(ValueError, match="cannot be rolled back"):
        replay.case_at(15, record)


def test_each_listed_fact_was_sent_on_its_turn(record):
    for fact in replay.load_json("facts.json"):
        sent = replay.files_sent(record, fact["sent_on_turn"])
        text = "\n".join(
            f["structural_index"]
            for f in record["uploaded_files"]
            if f["file_id"] in sent
        )
        turn = fact["sent_on_turn"] + 1
        assert scores.facts_held(text, [fact], turn) == {fact["fact"]: True}


def test_the_recorded_needs_repeat_asks_the_product_took_for_new(record):
    needs = replay.case_at(27, record).case.evidence_needs
    key = replay.load_json("need_objects.json")
    repeats = set(scores.repeats_stored_as_new(needs, key))
    turns = [n.created_at_turn for n in needs if n.need_id in repeats]
    assert turns == [10, 13, 17, 19, 20, 26]


def test_the_recorded_case_holds_no_id_but_the_placeholders():
    """A Kubernetes object's or a registration's own id is part of the output."""
    text = (replay.HERE / "recorded_case.json").read_text(encoding="utf-8")
    uuid = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    of_objects = set(re.findall(rf"\b(?:uid|id): ({uuid})", text))
    assert set(re.findall(uuid, text)) - of_objects == {
        "11111111-1111-4111-8111-111111111111",
        "22222222-2222-4222-8222-222222222222",
    }


# --- The comparison ----------------------------------------------------------


def _reply(version: str, turn: int, label: str, **fields) -> dict:
    return {
        "label_set": "one",
        "version": version,
        "turn": turn,
        "repeat": 0,
        "label": label,
        "says_missing": False,
        "search_results": "shared",
        **fields,
    }


def _replies(new: str, turns: int = 6) -> list[dict]:
    return [
        _reply(version, turn, label)
        for turn in range(turns)
        for version, label in (("base", "R"), ("new", new))
    ]


GATE = {"target": "repeats", "margin": 0.1}


def test_the_readme_defines_every_label_the_comparison_accepts():
    readme = (replay.HERE / "README.md").read_text(encoding="utf-8")
    defined = re.findall(r"^\| `([A-Z])` \| \S", readme, re.MULTILINE)
    assert len(defined) == len(set(defined))
    assert set(defined) == compare.LABELS


def test_no_label_leaves_the_result_unseen():
    counted = [outcome.labels for outcome in compare.OUTCOMES.values()]
    assert frozenset().union(*counted) == compare.LABELS


def test_a_version_with_fewer_repeats_scores_better_by_turn_and_by_reply():
    sound = compare.compare(_replies("C"), **GATE)
    repeats = sound.versions["new"]["repeats"]
    assert repeats == (0, 6, 6, 6, 6, 0, 0.03125)
    assert sound.worse == {"new": []}
    assert sound.versions["new"]["asked for the output that holds the cause"] is None

    same = compare.compare(_replies("P"), **GATE).versions["new"]["repeats"]
    assert (same.count, same.turns_lower, same.sign_p) == (6, 0, 1.0)


@pytest.mark.parametrize(
    "bad, outcome",
    [
        ({"label": "L"}, "moved to logs"),
        ({"label": "N"}, "asks for nothing"),
        ({"says_missing": True}, "says a sent file is missing"),
    ],
)
def test_repeats_that_became_something_worse_are_reported(bad, outcome):
    rows = _replies("C")
    for row in rows:
        if row["version"] == "new":
            row.update(bad)
    result = compare.compare(rows, **GATE)
    assert result.versions["new"]["repeats"].count == 0
    assert result.worse == {"new": [outcome]}


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"search_results": "own"}, "same search results"),
        ({"label_set": "two"}, "one shuffled set"),
        ({"label": "Z"}, "not in the rules"),
        ({"turn": 99}, "lack a version"),
        *(({field: None}, "states properly") for field in compare.FIELDS),
        *(({field: 1.0}, "states properly") for field in compare.FIELDS),
        ({"turn": True}, "states properly"),
        ({"says_missing": 0}, "states properly"),
        ({"asked_for_cause": True}, "states properly"),
    ],
)
def test_one_reply_that_is_not_like_for_like_stops_the_comparison(change, reason):
    rows = _replies("C")
    rows[0].update(change)
    with pytest.raises(compare.NotLikeForLike, match=reason):
        compare.compare(rows, **GATE)


@pytest.mark.parametrize("field", compare.FIELDS)
def test_a_field_misspelt_in_every_reply_stops_the_comparison(field):
    rows = _replies("C")
    for row in rows:
        row[f"{field}s"] = row.pop(field)
    with pytest.raises(compare.NotLikeForLike, match=field):
        compare.compare(rows, **GATE)


def test_whether_the_cause_was_asked_for_is_labelled_for_all_replies_or_none():
    name = "asked for the output that holds the cause"
    rows = [{**r, "asked_for_cause": r["version"] == "new"} for r in _replies("C")]
    assert compare.compare(rows, **GATE).versions["new"][name].turns_higher == 6
    rows[0]["asked_for_cause"] = None
    with pytest.raises(compare.NotLikeForLike, match="asked_for_cause"):
        compare.compare(rows, **GATE)


def test_replies_that_are_uneven_or_counted_twice_stop_the_comparison():
    # Requests for logs rise on both turns, and fall from 3 of 5 to 2 of 5.
    rows = [
        _reply(version, turn, label, repeat=n)
        for version, turn, labels in (
            ("base", 1, "LLLR"),
            ("base", 2, "R"),
            ("new", 1, "L"),
            ("new", 2, "LRRR"),
        )
        for n, label in enumerate(labels)
    ]
    logs = compare.tally(rows).versions["new"]["moved to logs"]
    assert logs[:6] == (2, 5, 3, 5, 0, 2)
    with pytest.raises(compare.NotLikeForLike, match=r"every turn: \['base', 'new'\]"):
        compare.compare(rows, **GATE)

    with pytest.raises(compare.NotLikeForLike, match="twice"):
        compare.compare(_replies("C") * 2, **GATE)


@pytest.mark.parametrize(
    "margin", [-0.1, 1, 1.5, False, "0.1", float("nan"), float("inf")]
)
def test_a_margin_that_is_not_a_share_is_refused(margin):
    with pytest.raises(compare.NotLikeForLike, match="margin is not a share"):
        compare.compare(_replies("C"), target="repeats", margin=margin)


@pytest.mark.parametrize(
    "margin, worse", [(0.099, ["moved to logs"]), (0.1, []), (0.101, [])]
)
def test_only_a_loss_of_more_than_the_margin_is_worse(margin, worse):
    rows = [
        _reply(version, 1, label, repeat=n)
        for version, labels in (("base", "LLL" + "R" * 7), ("new", "LLLL" + "R" * 6))
        for n, label in enumerate(labels)
    ]
    result = compare.compare(rows, target="repeats", margin=margin)
    assert result.worse == {"new": worse}


@pytest.mark.parametrize("bad", [None, 3, ["R", "P"], {}, float("nan")], ids=repr)
def test_whatever_it_is_given_the_comparison_only_refuses(bad):
    sound = {"rows": _replies("C"), "baseline": "base", **GATE}
    given = [{**sound, name: bad} for name in sound]
    given.append({**sound, "rows": [bad, *_replies("C")]})
    for field in (*compare.FIELDS, "asked_for_cause"):
        if (field, bad) not in (("turn", 3), ("repeat", 3)):
            changed = {**_replies("C")[0], field: bad}
            given.append({**sound, "rows": [changed, *_replies("C")[1:]]})
    for arguments in given:
        with pytest.raises(compare.NotLikeForLike):
            compare.compare(arguments.pop("rows"), **arguments)


def test_no_number_without_a_labelled_target_and_a_margin():
    unlabelled = {"target": "asked for the output that holds the cause", "margin": 0}
    for gate in ({}, {"target": "repeats"}, {"margin": 0.1}, unlabelled):
        with pytest.raises(compare.NotLikeForLike, match="target"):
            compare.compare(_replies("C"), **gate)


def test_the_recorded_labels_give_the_published_figures_but_no_result():
    rows = replay.load_json("reply_labels.json")
    # The published figures' baseline is the first set's, without the replies
    # that had searched for themselves.
    base = ("set1", "base", "shared")
    pooled = [
        r
        for r in rows
        if r["version"] in ("read", "summ")
        or (r["label_set"], r["version"], r["search_results"]) == base
    ]
    counted = compare.tally(pooled)
    assert counted.versions["read"]["repeats"] == (6, 36, 14, 27, 5, 0, 0.0625)
    assert counted.versions["summ"]["repeats"] == (7, 36, 14, 27, 5, 0, 0.0625)
    assert "one shuffled set" in "".join(counted.not_like_for_like)
    for refused in (pooled, [r for r in rows if r["label_set"] == "set1"]):
        with pytest.raises(compare.NotLikeForLike):
            compare.compare(refused, **GATE)

    third = compare.compare([r for r in rows if r["label_set"] == "set3"], **GATE)
    assert third.versions["read"]["repeats"] == (6, 36, 10, 18, 5, 0, 0.0625)
    assert "moved to logs" in third.worse["read"]
