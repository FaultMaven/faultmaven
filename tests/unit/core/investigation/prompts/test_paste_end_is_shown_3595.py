"""#3595: raw text over the per-item cap shows its start and its end.

The prompt kept the first 4,000 characters of a paste. In command output the
last lines carry the outcome, so the model was not shown the answer the user
had pasted and said there was none. The cap stays (#2401). Raw text now gives
its last third to the end, both cut at line ends; an extractor's index and a
page capture, whose start holds what matters most, render as before.

A cut can hide what marks a secret as one, and the prompt is redacted only once
it is assembled. So the end is shown only when the secret finder reads the
whole text and finds nothing in it. Any other text renders as before, byte for
byte: ``_MAIN`` holds what the code before the change rendered.
"""

from __future__ import annotations

import base64
import hashlib
import json
import random
import re
import string

import pytest

from faultmaven.core.investigation.prompts.context_builder import evidence as module
from faultmaven.core.investigation.prompts.context_builder.budget import (
    EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM as CAP,
)
from faultmaven.core.investigation.prompts.fence import PromptFence
from faultmaven.core.investigation.prompts.templates.assembly import (
    get_prompt_for_case,
)
from faultmaven.infrastructure.security.secrets.engine import Reading
from faultmaven.modules.case.contracts import (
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
_STOPS = "[END OF EXTRACT: this item stops here.]"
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
#: The address in it is not a secret: the prompt's redaction replaces it.
_ANSWER = '{"status":"recovered","checks":{"database":"ok","queue":"ok"}}'
_PASTE = _lines(130) + "$ curl -s http://10.20.30.40:9999/ready\n" + _ANSWER


def _case(text: str, *, turn: int = 10, cited: bool = False, source="text_paste"):
    """The file arrived on turn 10: this turn's upload then, and on a later
    turn a recorded evidence's file (*cited*) or an earlier upload."""
    file = UploadedFile(
        file_id=_FILE_ID,
        filename="pasted_text_10.txt",
        size_bytes=len(text),
        content_type="text/plain",
        uploaded_at_turn=10,
        upload_source=source,
        storage_ref=f"evidence/case_3595/{_FILE_ID}.txt",
        data_type="command_output",
        summary="command output",
        structural_index=text,
    )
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
        uploaded_files=[file],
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


def _block(text: str, place: str, **kwargs) -> str:
    return module._build_evidence_context(
        _case(text, **_PLACES[place], **kwargs),
        user_query="is the queue healthy again?",
        given_tools=DEFAULT_GIVEN,
        fence=PromptFence("0123456789abcdef"),
    )


def _shown(text: str, place: str = "arrival") -> tuple[str, int, str]:
    cut = _CUT.search(_block(text, place))
    assert cut, "the end is not shown"
    return cut["start"], int(cut["hidden"].replace(",", "")), cut["end"]


@_places
def test_the_answer_at_the_end_of_a_paste_is_in_the_prompt(place):
    prompt = get_prompt_for_case(
        _case(_PASTE, **_PLACES[place]), "is it back?", given_tools=DEFAULT_GIVEN
    )
    order = [prompt.index(s) for s in ("probe 0000", _FOLLOWS, _ANSWER, _STOPS)]
    assert order == sorted(order)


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
#: The first 48 bits of the sha256 of ``_block``, in ``sorted(_PLACES)`` order,
#: as d8ad5f0da rendered it when run on this file's inputs.
_MAIN = {
    "index": (0x3D7DC4779E4B, 0x5F81285B93FD, 0xB5070C697E36),
    "capture": (0x28C4F86C46D3, 0x280A87F4050E, 0x8260CA608AFF),
    "paste": (0xFF6C14D98BF4, 0x165C2FAD5840, 0x36B8FACA7D18),
    "costly": (0xECA711B7C6D2, 0x3B40961A04A3, 0xFB57DCDD1B53),
    "at_the_start": (0x30420F60B9DF, 0x8CEEDB90F361, 0xFA23843FCCD2),
    "in_the_middle": (0x3113381456CD, 0x598F0EDB47EF, 0xD01C364E0187),
    "at_the_end": (0x102E3FB97C69, 0x1B7D66DDDBF9, 0x65DD62CEA6D9),
    "key_over_both_cuts": (0xCD83B1A34716, 0xB9A49A429DDB, 0x13CFB08FAE44),
    "key_over_the_end": (0x3340C26D144D, 0xEAEF62B876AD, 0x968005EDC721),
    "manifest_json": (0x753D5C308CDF, 0xB458AAEF77FD, 0x10A4B3B65E66),
    "manifest_yaml": (0xBAED95F5EC9A, 0xFB9DAD45855D, 0x1B6512583FDE),
    "manifest_among_lines": (0xC52077B0B8B9, 0xF0C4EC79C0E2, 0x0FF381D91CC7),
    "store_kept_both_ends": (0x2A09CE77B872, 0x50BE4C1EC881, 0xDC51D23F78CD),
    "store_kept_the_start": (0x2FB898F31438, 0x840CB722AF9C, 0x142263AA6448),
    "one_line": (0xAD86F85A9CC5, 0x97A010B88811, 0x08BEC33CAEE4),
    "no_line_end_at_the_start": (0x30A2FE7A24A5, 0xC33135811358, 0xC22EDA74F613),
    "no_line_end_at_the_end": (0xA03C4A09180B, 0x231F6F6C9B92, 0x3DD7FB2F1D26),
    "blank_start": (0x0E9E2450C08E, 0x4E54EF2F0A1E, 0x12D72429DEC9),
}


def _is_mains(name: str, place: str, text: str, **kwargs) -> bool:
    digest = hashlib.sha256(_block(text, place, **kwargs).encode()).digest()
    mains = _MAIN[name][sorted(_PLACES).index(place)]
    return int.from_bytes(digest[:6], "big") == mains


def _finds_nothing(*args, **kwargs):
    return Reading([], None)


@_places
def test_an_extractors_index_renders_as_before(place):
    assert _is_mains("index", place, _INDEX)


@_places
def test_a_page_capture_renders_as_before(place):
    assert _is_mains("capture", place, _CAPTURE, source="page_capture")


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


def test_a_paste_is_read_once_over_its_renders(monkeypatch):
    texts, read = [], module.engine.read

    def counted(text, **kwargs):
        texts.append(text)
        return read(text, **kwargs)

    monkeypatch.setattr(module.engine, "read", counted)
    for text in (_PASTE, _RAW["at_the_start"]):
        for place in _PLACES:
            _block(text, place)
    assert texts == [_PASTE, _RAW["at_the_start"]]
