"""#3595: raw text over the per-item cap shows its start and its end.

The prompt kept the first 4,000 characters of a paste. In command output the
last lines carry the outcome, so the model was not shown the answer the user
had pasted and said there was none. The cap stays (#2401). Raw text now gives
its last third to the end, both cut at line ends; an extractor's index and a
page capture, whose start holds what matters most, render as before.

A cut can hide what marks a secret as one, and the prompt is redacted only once
it is assembled. So the end is shown only when the secret finder reads the
whole text and finds no credential in it. That reading is too slow for the event
loop: ``prepare_paste_ends`` does it before the turn's prompts are built, and
assembly only looks the answer up. Any other text, and one with no answer yet,
renders as before, byte for byte: ``_MAIN`` holds what the code before the
change rendered.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import random
import re
import string
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.prompts.context_builder import evidence as module
from faultmaven.core.investigation.prompts.context_builder.budget import (
    EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM as CAP,
)
from faultmaven.core.investigation.prompts.fence import PromptFence
from faultmaven.core.investigation.prompts.templates.assembly import (
    get_prompt_for_case,
)
from faultmaven.core.investigation.prompts.templates.tool_text import NO_TOOLS
from faultmaven.core.investigation.schemas import InvestigationResponse_Diagnosis
from faultmaven.infrastructure.security import redaction
from faultmaven.infrastructure.security.redaction import DataSanitizer
from faultmaven.infrastructure.security.secrets.engine import Reading
from faultmaven.infrastructure.security.secrets.structure import YAML_LINE
from faultmaven.modules.case.contracts import (
    CaseState,
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
    UploadedFile,
)
from faultmaven.modules.preprocessing.extractors.utils import (
    MAX_STORED_EXTRACT_CHARS,
    cut_to_budget,
)
from faultmaven.modules.preprocessing.preprocessing_service import PreprocessingService
from tests.case_builders import investigating_case
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN

pytestmark = pytest.mark.unit

_FILE_ID = "file_3595aaaaaaaa"
_ROOM = CAP // 3
_FOLLOWS = "The last part of the extract follows."
_STOPS = "The last line of the item is above.\n[END OF EXTRACT: this item stops here.]"
#: A cut item that shows its end: its start, the marker's count, its end.
_CUT = re.compile(
    r"\[Source: [^\n]*\]\n(?P<start>.*)\[TRUNCATED: (?P<hidden>[\d,]+) more "
    r"characters not shown\.[^\]]* " + re.escape(_FOLLOWS) + r"\]\n(?P<end>.*)"
    r"" + re.escape(_STOPS),
    re.DOTALL,
)


@pytest.fixture(autouse=True)
def _no_cut_is_remembered():
    module._CUTS.clear()
    yield
    module._CUTS.clear()


def _lines(n: int, word: str = "probe") -> str:
    return "".join(f"{word} {i:04d}: connection refused, retry\n" for i in range(n))


def _token(n: int, seed: int = 3595) -> str:
    return "".join(
        random.Random(seed).choices(string.ascii_letters + string.digits, k=n)
    )


#: A probe repeated past the cap, then the request that worked and its answer.
#: The address in it is no credential: the prompt's redaction replaces it.
_ANSWER = '{"status":"recovered","checks":{"database":"ok","queue":"ok"}}'
_PASTE = _lines(130) + "$ curl -s http://10.20.30.40:9999/ready\n" + _ANSWER


def _file(text: str, n: int = 0, *, source="text_paste", stored=True) -> UploadedFile:
    """The *n*-th file of turn 10."""
    file_id = f"file_3595aaaaaaa{'abcdef'[n]}"
    return UploadedFile(
        file_id=file_id,
        filename="pasted_text_10.txt",
        size_bytes=len(text),
        content_type="text/plain",
        uploaded_at=datetime(2026, 3, 15, tzinfo=UTC) + timedelta(seconds=n),
        uploaded_at_turn=10,
        upload_source=source,
        storage_ref=f"evidence/case_3595/{file_id}.txt" if stored else None,
        data_type="command_output",
        summary="command output",
        structural_index=text,
    )


def _case(text: str, *more: str, turn: int = 10, cited: bool = False, **file):
    """The files arrived on turn 10: this turn's uploads then, and on a later
    turn a recorded evidence's file (*cited*, the first) or earlier uploads."""
    row = Evidence(
        evidence_id="ev_3595aaaaaaaa",
        source_file_id=_FILE_ID if cited else None,
        summary="the probe's output",
        extract=None,
        category=EvidenceCategory.SYMPTOM_EVIDENCE,
        source_type=(
            EvidenceSourceType.CONFIGURATION
            if cited
            else EvidenceSourceType.ENGINE_INFERENCE
        ),
        primary_purpose="Test",
        collected_by="user_3595",
        collected_at_turn=9,
    )
    return investigating_case(
        case_id="case_3595aaaaaaaa",
        title="Service not ready",
        description="the readiness probe fails",
        user_id="user_3595",
        enterprise_id="org_3595",
        statement="the readiness probe fails",
        uploaded_files=[_file(t, n, **file) for n, t in enumerate((text, *more))],
        evidence=[row],
        current_turn=turn,
    )


#: Every place an extract is cut: this turn's upload, an earlier one, and the
#: file of a recorded evidence.
_PLACES = {
    "arrival": {"turn": 10},
    "earlier_upload": {"turn": 11},
    "recorded_evidence": {"turn": 11, "cited": True},
}
_places = pytest.mark.parametrize("place", sorted(_PLACES))


_QUERY = "is the queue healthy again?"


def _render(case, query: str = _QUERY) -> str:
    """The evidence block of a prompt whose turn prepared nothing."""
    return module._build_evidence_context(
        case,
        user_query=query,
        given_tools=DEFAULT_GIVEN,
        fence=PromptFence("0123456789abcdef"),
    )


def _prepare(case):
    asyncio.run(module.prepare_paste_ends(case))
    return case


def _block(text: str, place: str, **kwargs) -> str:
    return _render(_prepare(_case(text, **_PLACES[place], **kwargs)))


def _shown(text: str, place: str = "arrival") -> tuple[str, int, str]:
    cut = _CUT.search(_block(text, place))
    assert cut, "the end is not shown"
    return cut["start"], int(cut["hidden"].replace(",", "")), cut["end"]


@_places
def test_the_answer_at_the_end_of_a_paste_is_in_the_prompt(place):
    prompt = get_prompt_for_case(
        _prepare(_case(_PASTE, **_PLACES[place])),
        "is it back?",
        given_tools=DEFAULT_GIVEN,
    )
    order = [prompt.index(s) for s in ("probe 0000", _FOLLOWS, _ANSWER, _STOPS)]
    assert order == sorted(order)


@pytest.mark.parametrize(
    ("stored", "given"),
    [(True, DEFAULT_GIVEN), (True, NO_TOOLS), (False, DEFAULT_GIVEN)],
    ids=["search_file", "no_tools", "not_stored"],
)
def test_the_marker_keeps_what_it_says_and_adds_where_the_end_is(stored, given):
    """The marker of the same cut without its end, and one sentence more."""

    def marker(case) -> str:
        prompt = get_prompt_for_case(case, "why?", given_tools=given)
        return re.search(r"\[TRUNCATED: [\d,]+( more [^\]]*)\]", prompt)[1]

    case = _case(_PASTE, stored=stored)
    before = marker(case)
    assert marker(_prepare(case)) == f"{before} {_FOLLOWS}"


@_places
@pytest.mark.parametrize("length", [CAP + 1, CAP + 40, CAP * 2, 50_000])
@pytest.mark.parametrize("last", [".", "\n"], ids=["open", "closed"])
def test_what_is_shown_is_whole_lines_within_the_cap(length, last, place):
    text = _lines(length // 30)[: length - 1] + last

    start, hidden, end = _shown(text, place)

    assert text.startswith(start) and start.endswith("\n")
    shown_end = end if last == "\n" else end[:-1]
    assert text.endswith(shown_end) and text[-len(shown_end) - 1] == "\n"
    assert len(start) <= CAP - _ROOM and len(shown_end) <= _ROOM
    assert len(start) + hidden + len(shown_end) == len(text)


@_places
def test_an_item_at_the_cap_is_whole(place):
    text = _lines(200)[: CAP - 1] + "."
    block = _block(text, place)
    assert text in block and "[TRUNCATED" not in block


def test_a_line_that_the_window_opens_inside_is_left_out():
    """`healthy`, cut from `unhealthy`, would say the opposite."""
    _, _, end = _shown(_lines(200) + "queue unhealthy\n" + "k" * (_ROOM - 9) + "\n")
    assert end == "k" * (_ROOM - 9) + "\n"


# --- What renders as before -------------------------------------------------

_INDEX = json.dumps(
    {
        "v": 1,
        "file_extract": _PASTE,
        "search_map": "probe: 130 lines",
        "file_meta": {"lines": 132},
    }
)
_CAPTURE = "[captured_at: 2026-03-15T19:50:00Z]\n# Overview\n" + "".join(
    f"\n## Row {i}\n\n{'queue' if i == 7 else 'panel'} {_lines(18, 'value')}"
    for i in range(9)
)


def _key() -> str:
    """Shaped as a private key; made here, and no key of anything's."""
    body = base64.b64encode(random.Random(3595).randbytes(2_300)).decode()
    rows = "".join(f"{body[i:i + 64]}\n" for i in range(0, len(body), 64))
    return "-----{} PRIVATE KEY-----\n{}-----{} PRIVATE KEY-----\n".format(
        "BEGIN", rows, "END"
    )


#: Only `kind: Secret`, at the end, says that these values are secrets.
_ENTRIES = {
    f"item{i:03d}": base64.b64encode(f"words {i} {_token(9, i)}".encode()).decode()
    for i in range(150)
}
_MANIFEST = {"apiVersion": "v1", "data": _ENTRIES, "kind": "Secret"}
_MANIFEST_YAML = (
    "apiVersion: v1\ndata:\n"
    + "".join(f"  {k}: {v}\n" for k, v in _ENTRIES.items())
    + "kind: Secret\n"
)
_PASSWORD = f"DB_PASSWORD={_token(16)}\n"
#: Raw text the finder finds something in, wherever it stands.
_WITH_A_SECRET = {
    "at_the_start": _PASSWORD + _PASTE,
    "in_the_middle": _lines(100) + _PASSWORD + _lines(100),
    "at_the_end": _PASTE + "\n" + _PASSWORD,
    "key_over_both_cuts": _lines(60) + _key() + _lines(20),
    "key_over_the_end": _lines(130) + _key() + "$ echo done\ndone\n",
    "manifest_json": json.dumps(_MANIFEST, indent=1),
    "manifest_yaml": _MANIFEST_YAML,
    "manifest_among_lines": _lines(20) + "---\n" + _MANIFEST_YAML + "---\n",
}
#: Text the store cut: the end of what is left may be a middle, and what named
#: its secrets may be gone.
_LONG = _lines(2_000)
_CUT_BY_THE_STORE = {
    "store_kept_both_ends": cut_to_budget(_LONG, MAX_STORED_EXTRACT_CHARS),
    "store_kept_the_start": PreprocessingService._fallback_direct_extraction(
        None, _LONG
    ),
}
#: Text with no line end where a cut could fall, or a blank start.
_NO_EDGE = {
    "one_line": "word " * 2_000,
    "no_line_end_at_the_start": "word " * 700 + "\n" + _lines(100),
    "a_line_end_only_at_the_top": _lines(1) + "word " * 700 + "\n" + _lines(100),
    "no_line_end_at_the_end": _lines(100) + "word " * 700 + "\n\n",
    "blank_start": "\n" * (CAP - _ROOM) + _lines(100),
}
#: More to read than the bound allows, and nothing in it.
_COSTLY = "step: one, two: three\n" * 4_000
_RAW = {
    "paste": _PASTE,
    "costly": _COSTLY,
    **_WITH_A_SECRET,
    **_CUT_BY_THE_STORE,
    **_NO_EDGE,
}
#: The first 48 bits of the sha256 of ``_block`` for an arrival and an earlier
#: upload, as d8ad5f0da rendered it when run on this file's inputs. A recorded
#: evidence's file is an earlier upload's block beside its row (#3683).
_MAIN = {
    "index": (0x3D7DC4779E4B, 0x5F81285B93FD),
    "capture": (0x28C4F86C46D3, 0x280A87F4050E),
    "paste": (0xFF6C14D98BF4, 0x165C2FAD5840),
    "costly": (0xECA711B7C6D2, 0x3B40961A04A3),
    "at_the_start": (0x30420F60B9DF, 0x8CEEDB90F361),
    "in_the_middle": (0x3113381456CD, 0x598F0EDB47EF),
    "at_the_end": (0x102E3FB97C69, 0x1B7D66DDDBF9),
    "key_over_both_cuts": (0xCD83B1A34716, 0xB9A49A429DDB),
    "key_over_the_end": (0x3340C26D144D, 0xEAEF62B876AD),
    "manifest_json": (0x753D5C308CDF, 0xB458AAEF77FD),
    "manifest_yaml": (0xBAED95F5EC9A, 0xFB9DAD45855D),
    "manifest_among_lines": (0xC52077B0B8B9, 0xF0C4EC79C0E2),
    "store_kept_both_ends": (0x2A09CE77B872, 0x50BE4C1EC881),
    "store_kept_the_start": (0x2FB898F31438, 0x840CB722AF9C),
    "one_line": (0xAD86F85A9CC5, 0x97A010B88811),
    "no_line_end_at_the_start": (0x30A2FE7A24A5, 0xC33135811358),
    "a_line_end_only_at_the_top": (0x58074459B65F, 0x981A6C71EEAE),
    "no_line_end_at_the_end": (0xA03C4A09180B, 0x231F6F6C9B92),
    "blank_start": (0x0E9E2450C08E, 0x4E54EF2F0A1E),
}


#: The row's opening tag when it names the file, and when it does not.
_CITED_ROW = re.compile(
    r'<evidence id="ev_3595aaaaaaaa" label="[^"]+" '
    r'file_id="file_3595aaaaaaaa" turn="10"(?: file_backed="true")? '
)
_UNCITED_ROW = '<evidence id="ev_3595aaaaaaaa" label="engine inference" '


def _is_mains(name: str, place: str, text: str, **kwargs) -> bool:
    return _is_mains_block(name, place, _block(text, place, **kwargs))


def _is_mains_block(name: str, place: str, block: str) -> bool:
    if place == "recorded_evidence":
        block, rows = _CITED_ROW.subn(_UNCITED_ROW, block)
        assert rows == 1
    digest = hashlib.sha256(block.encode()).digest()
    mains = _MAIN[name][place != "arrival"]
    return int.from_bytes(digest[:6], "big") == mains


def _finds_nothing(*args, **kwargs):
    return Reading([], None)


@_places
def test_an_extractors_index_renders_as_before(place):
    assert _is_mains("index", place, _INDEX)
    # And beside a paste of the same text, which shows its end.
    _prepare(_case(_PASTE))
    assert _is_mains("index", place, _INDEX)


@_places
def test_a_page_capture_renders_as_before(place):
    """A row's file with the question left out: it orders a cited page."""
    case = _prepare(_case(_CAPTURE, **_PLACES[place], source="page_capture"))
    block = _render(case, "" if place == "recorded_evidence" else _QUERY)
    assert _is_mains_block("capture", place, block)


@_places
@pytest.mark.parametrize("name", sorted(_WITH_A_SECRET))
def test_a_paste_with_a_secret_renders_as_before(name, place, monkeypatch):
    text = _RAW[name]
    assert _is_mains(name, place, text)
    # The finder alone decides it.
    module._CUTS.clear()
    monkeypatch.setattr(module.engine, "read", _finds_nothing)
    assert _FOLLOWS in _block(text, place)


@pytest.mark.parametrize("name", ["manifest_json", "manifest_yaml"])
def test_the_cuts_would_fall_inside_the_manifest(name, monkeypatch):
    monkeypatch.setattr(module.engine, "read", _finds_nothing)
    start, _, end = _shown(_RAW[name])
    assert "item000" in start and "Secret" not in start
    assert "item149" in end and "Secret" in end


@_places
@pytest.mark.parametrize("name", sorted(_CUT_BY_THE_STORE))
def test_a_paste_the_store_cut_renders_as_before(name, place, monkeypatch):
    text = _RAW[name]
    assert _is_mains(name, place, text)
    module._CUTS.clear()
    monkeypatch.setattr(module, "_STORE_CUT", re.compile("(?!)"))
    assert _FOLLOWS in _block(text, place)


@_places
@pytest.mark.parametrize("name", sorted(_NO_EDGE))
def test_a_paste_with_no_line_end_to_cut_at_renders_as_before(name, place):
    assert _is_mains(name, place, _RAW[name])


def _raises(*args, **kwargs):
    raise ValueError("a reader's own fault")


@_places
@pytest.mark.parametrize(
    "read",
    [_raises, lambda *a, **k: Reading([], "cap")],
    ids=["raises", "limit"],
)
def test_a_paste_that_was_not_read_whole_renders_as_before(read, place, monkeypatch):
    monkeypatch.setattr(module.engine, "read", read)
    assert _is_mains("paste", place, _PASTE)


@_places
def test_a_paste_over_the_step_bound_renders_as_before(place, monkeypatch):
    assert module.engine.steps(_COSTLY) > module._CUT_READ_STEPS
    assert _is_mains("costly", place, _COSTLY)
    module._CUTS.clear()
    monkeypatch.setattr(module, "_CUT_READ_STEPS", module.engine.CAP)
    assert _FOLLOWS in _block(_COSTLY, place)


# --- The reading, before assembly -------------------------------------------


def _reading_is_refused(monkeypatch):
    for name in ("read", "steps"):
        monkeypatch.setattr(module.engine, name, _raises)


@_places
@pytest.mark.parametrize("prepared", [True, False])
def test_assembly_never_reads_for_secrets(prepared, place, monkeypatch, caplog):
    case = _case(_PASTE, **_PLACES[place])
    if prepared:
        _prepare(case)
    monkeypatch.setattr(module, "in_redaction_pool", _raises)
    _reading_is_refused(monkeypatch)

    block = _render(case)

    assert (_FOLLOWS in block) is prepared
    if not prepared:
        assert _is_mains_block("paste", place, block)
    assert "for secrets" not in caplog.text


def _recorded(monkeypatch, name: str) -> list:
    """Each call's text and thread."""
    calls, real = [], getattr(module.engine, name)

    def recorded(text, **kwargs):
        calls.append((text, threading.current_thread()))
        return real(text, **kwargs)

    monkeypatch.setattr(module.engine, name, recorded)
    return calls


async def test_the_reading_is_done_on_a_long_text_thread(monkeypatch):
    """A paste is short enough for the others, and a short text's redaction
    would wait there for the slot behind it."""
    assert len(_PASTE) < redaction._SHORT_CHARS
    steps, reads = _recorded(monkeypatch, "steps"), _recorded(monkeypatch, "read")

    await module.prepare_paste_ends(_case(_PASTE))

    calls = steps + reads
    assert steps and reads
    assert all(thread.name.startswith("redaction-long") for _, thread in calls)


async def test_two_turns_never_read_at_once(monkeypatch):
    """The first reads until the second has asked for the slot, and then fails:
    the slot is free for the second all the same."""
    inside, seen, asked = [], [], threading.Semaphore(0)
    slot, find = module._CUT_READ_SLOT, module._find_cuts
    acquire = slot.acquire

    def asks(size, timeout):
        asked.release()
        return acquire(size, timeout)

    def finds(texts, cap):
        inside.append(texts)
        first = not seen
        free = acquire(1, 0)
        seen.append((len(inside), free))
        if free:
            slot.release()
        try:
            if first:
                # Its own request, and the second's.
                assert asked.acquire(timeout=30) and asked.acquire(timeout=30)
                _raises()
            return find(texts, cap)
        finally:
            inside.remove(texts)

    monkeypatch.setattr(slot, "acquire", asks)
    monkeypatch.setattr(module, "_find_cuts", finds)
    monkeypatch.setattr(module, "_CUT_READ_WAIT", 30)
    cases = [_case(text) for text in _pastes(2)]

    await asyncio.gather(*map(module.prepare_paste_ends, cases))

    assert seen == [(1, False), (1, False)]
    assert sum(_FOLLOWS in _render(case) for case in cases) == 1


def test_a_turn_that_does_not_get_the_slot_leaves_its_pastes_unread(monkeypatch):
    monkeypatch.setattr(module, "_CUT_READ_WAIT", 0)
    case = _case(_PASTE)
    assert module._CUT_READ_SLOT.acquire(1, 0)
    try:
        assert _is_mains_block("paste", "arrival", _render(_prepare(case)))
        assert module._CUTS == {}
    finally:
        module._CUT_READ_SLOT.release()
    assert _FOLLOWS in _render(_prepare(case))


@pytest.mark.parametrize(
    ("text", "source"),
    [(_INDEX, "text_paste"), (_CAPTURE, "page_capture")],
    ids=["index", "capture"],
)
def test_text_that_is_not_raw_is_not_read(text, source, monkeypatch):
    asked = _recorded(monkeypatch, "steps")
    _prepare(_case(text, source=source))
    assert len(text) > CAP and asked == [] and module._CUTS == {}


def test_a_text_over_its_own_limit_is_remembered(monkeypatch):
    asked = _recorded(monkeypatch, "steps")
    for _ in range(2):
        _prepare(_case(_COSTLY))
    assert [text for text, _ in asked] == [_COSTLY]
    assert module._CUTS == {module._digest(_COSTLY): None}


def test_a_text_is_read_once_over_turns_and_places(monkeypatch):
    asked = _recorded(monkeypatch, "steps")
    secret = _RAW["at_the_start"]
    for text in (_PASTE, secret):
        for place in _PLACES:
            _block(text, place)
    _prepare(_case(_PASTE, secret, _PASTE))
    assert [text for text, _ in asked] == [_PASTE, secret]


def _pastes(n: int) -> list[str]:
    return [_lines(140, f"host{i}") for i in range(n)]


def test_what_the_turns_steps_do_not_cover_is_read_on_the_next_turn(monkeypatch):
    """The newest first, whatever order the case holds the files in."""
    texts = _pastes(3)
    case = _case(*texts, turn=11)
    case.uploaded_files.reverse()
    steps = max(map(module.engine.steps, texts))
    monkeypatch.setattr(module, "_TURN_READ_STEPS", 2 * steps)
    reads = _recorded(monkeypatch, "read")

    def read_and_shown():
        reads.clear()
        _prepare(case)
        read = [i for i, t in enumerate(texts) if t in [text for text, _ in reads]]
        return read, [t.splitlines()[-1] in _render(case) for t in texts]

    assert read_and_shown() == ([1, 2], [False, True, True])
    assert read_and_shown() == ([0], [True, True, True])


def test_a_file_sent_again_this_turn_is_read_first(monkeypatch):
    texts = _pastes(3)
    case = _case(*texts, turn=11)
    case.uploaded_files[0].mark_resubmitted(11)
    asked = _recorded(monkeypatch, "steps")
    _prepare(case)
    assert [texts.index(text) for text, _ in asked] == [0, 2, 1]


def test_the_oldest_answers_are_dropped_past_the_bound(monkeypatch):
    monkeypatch.setattr(module, "_CUTS_KEPT", 2)
    texts = _pastes(3)
    for text in texts:
        _prepare(_case(text))
    assert list(module._CUTS) == [module._digest(text) for text in texts[1:]]


def test_a_text_that_is_not_valid_unicode_is_cut_like_any_other():
    assert _FOLLOWS in _block("\ud800" + _PASTE, "arrival")


@pytest.mark.parametrize("fails", ["_find_cuts", "in_redaction_pool"])
def test_a_failed_job_leaves_the_start_alone(fails, monkeypatch, caplog):
    monkeypatch.setattr(module, fails, _raises)
    assert _is_mains("paste", "arrival", _PASTE)
    assert "ValueError" in caplog.text and "a reader's own fault" not in caplog.text


def test_a_text_the_finder_fails_on_costs_no_other_its_end(monkeypatch):
    bad, good = _pastes(2)
    read = module.engine.read

    def fails_on_one(text, **kwargs):
        return _raises() if text == bad else read(text, **kwargs)

    monkeypatch.setattr(module.engine, "read", fails_on_one)
    for texts in ((bad, good), (good, bad)):
        module._CUTS.clear()
        block = _render(_prepare(_case(*texts)))
        assert good.splitlines()[-1] in block and bad.splitlines()[-1] not in block


# --- What the finder is asked -----------------------------------------------


def _addressed(line: str) -> str:
    return _lines(140) + line + _lines(140)


def _found(text: str, network: bool) -> list[str]:
    return sorted(s.type for s in module.engine.read(text, network=network).spans)


@pytest.mark.parametrize(
    ("line", "without", "with_them", "shown"),
    [
        ("host 10.1.2.3 up\n", [], ["IP_ADDRESS"], True),
        ("link 02:42:ac:11:00:02 up\n", [], ["MAC_ADDRESS"], True),
        # An address that is a password reads as a mere address beside others.
        ("password=10.1.2.3\n", ["PASSWORD"], ["IP_ADDRESS"], False),
        # Glued to the command's name, the address hides it until it is found.
        (
            f"192.168.1.10mysql -u root \\\n  -p{_token(10)} app\n",
            [],
            ["IP_ADDRESS", "PASSWORD"],
            False,
        ),
    ],
    ids=["address", "mac", "address_as_password", "glued_address"],
)
def test_a_credential_either_reading_finds_keeps_the_end_out(
    line, without, with_them, shown
):
    text = _addressed(line)
    assert _found(text, False) == without and _found(text, True) == with_them
    assert (_FOLLOWS in _block(text, "arrival")) is shown


# --- What stands after a cut paste ------------------------------------------


def test_the_line_after_the_end_is_no_yaml():
    assert not YAML_LINE.match(_STOPS)


@pytest.mark.parametrize(
    "line",
    [
        "probe {:03d}: connection refused, retry\n",
        "host{}: up\n",
        "Error: dial tcp: lookup db {}: no such host\n",
    ],
    ids=["probe", "yaml", "error"],
)
def test_the_next_item_is_redacted_as_after_the_start_alone(line):
    """The finder takes neighbouring lines that look like YAML as one document,
    and misses a secret in one that does not parse."""
    text = "".join(line.format(i) for i in range(400))[:7_000]
    secret = _token(12)
    sanitize = DataSanitizer().sanitize
    hidden = 0
    for offset in range(40):
        case = _case(text[offset:], f"password:\n  {secret}\n")
        before, after = _render(case), _render(_prepare(case))
        assert _FOLLOWS in after and secret in before and secret in after
        if secret not in sanitize(before):
            hidden += 1
            assert secret not in sanitize(after), offset
    assert hidden


# --- Through the engine -----------------------------------------------------


def _engine() -> MilestoneEngine:
    repo = MagicMock()
    repo.save = AsyncMock(side_effect=lambda case, **_: case)
    repo.get = AsyncMock(return_value=None)
    provider = MagicMock()
    provider.supports_tool_calling = lambda model: True
    tool = MagicMock()
    tool.name = "search_file"
    tool.get_schema.return_value = {"name": "search_file", "parameters": {}}
    registry = MagicMock()
    registry.get_all_tools.return_value = [tool]
    engine = MilestoneEngine(provider, repo, investigation_tools=registry)
    engine.generator.generate_structured_output = AsyncMock(
        return_value=InvestigationResponse_Diagnosis(
            agent_response="ok", state_updates={}
        )
    )
    return engine


async def _sent(case):
    """The call that carries the prompt of a turn on *case*."""
    engine = _engine()
    await engine.process_turn(case=case, user_message="is it back?", redaction_ctx=None)
    return engine.generator.generate_structured_output.call_args


async def test_every_prompt_of_a_turn_shows_the_end():
    call = await _sent(_case(_PASTE))
    resized = call.kwargs["base_prompt_builder"](
        target_tokens=10**6, provider_name=None, model_name=None
    )
    toolless = call.kwargs["fallback_prompt_builder"](())
    for prompt in (call.args[0], resized, toolless):
        assert _FOLLOWS in prompt and _ANSWER in prompt


async def test_a_turn_goes_on_when_the_reading_fails(monkeypatch):
    monkeypatch.setattr(module, "_find_cuts", _raises)
    prompt = (await _sent(_case(_PASTE))).args[0]
    assert "probe 0000" in prompt and _ANSWER not in prompt


@pytest.mark.parametrize("state", [CaseState.RESOLVED, CaseState.CLOSED])
def test_a_terminal_prompt_renders_no_evidence(state):
    """Why a terminal turn prepares nothing."""
    case = _prepare(_case(_PASTE)).model_copy(update={"state": state})
    prompt = get_prompt_for_case(case, "is it back?", given_tools=DEFAULT_GIVEN)
    assert "probe 0" not in prompt and _ANSWER not in prompt
