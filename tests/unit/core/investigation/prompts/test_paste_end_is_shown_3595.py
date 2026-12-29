"""#3595: raw text over the per-item cap shows its start and its end.

The prompt kept the first 4,000 characters of a paste. In command output the
last lines carry the outcome, so the model was not shown the answer the user
had pasted and said there was none. The cap stays (#2401). Raw text now gives
its last third to the end, from a line start; an extractor's index and a page
capture, whose start holds what matters most, render as before.

The end can open inside a secret, or below the heading that names one, where
the redaction of the assembled prompt cannot know it. So the whole text is read
for secrets before the cut. Each one in the end is masked; in the start, each
one the prompt's redaction would miss there. The others keep the placeholder
that redaction gives. A reading that fails or stops early leaves the start-only
cut.
"""

from __future__ import annotations

import base64
import hashlib
import json
import random
import re
import string
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from faultmaven.core.investigation.prompts.context_builder import evidence as module
from faultmaven.core.investigation.prompts.context_builder.budget import (
    EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM as CAP,
)
from faultmaven.core.investigation.prompts.fence import PromptFence
from faultmaven.core.investigation.prompts.templates.assembly import (
    get_prompt_for_case,
)
from faultmaven.infrastructure.security.redaction import DataSanitizer
from faultmaven.infrastructure.security.secrets.engine import Reading
from faultmaven.modules.case.contracts import (
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
    UploadedFile,
)
from tests.case_builders import investigating_case
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN

pytestmark = pytest.mark.unit

_FILE_ID = "file_3595aaaaaaaa"
_END = CAP // 3
_START = CAP - _END
_FOLLOWS = "The last part of the extract follows."
#: A cut item: its start, the marker's count, and its end when it shows one.
_CUT = re.compile(
    r"\[Source: [^\n]*\]\n(?P<start>.*)\n\[TRUNCATED: (?P<hidden>[\d,]+) more "
    r"characters not shown\.[^\]]*\](?:\n(?P<end>.*?))?\s*</file_extract",
    re.DOTALL,
)


def _lines(n: int, word: str = "probe") -> str:
    return "".join(f"{word} {i:04d}: connection refused, retry\n" for i in range(n))


#: A probe repeated past the cap, then the request that worked and its answer.
_ANSWER = '{"status":"recovered","checks":{"database":"ok","queue":"ok"}}'
_PASTE = _lines(130) + "$ curl -s http://localhost:9999/ready\n" + _ANSWER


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


def _prompt(text: str, place: str) -> str:
    return get_prompt_for_case(
        _case(text, **_PLACES[place]), "is it back?", given_tools=DEFAULT_GIVEN
    )


def _shown(text: str, place: str = "arrival") -> tuple[str, int, str | None]:
    cut = _CUT.search(_block(text, place))
    assert cut, "the item was not cut"
    return cut["start"], int(cut["hidden"].replace(",", "")), cut["end"]


@_places
def test_the_answer_at_the_end_of_a_paste_is_in_the_prompt(place):
    prompt = _prompt(_PASTE, place)

    assert _ANSWER in prompt
    assert prompt.index("probe 0000") < prompt.index(_FOLLOWS) < prompt.index(_ANSWER)


@_places
@pytest.mark.parametrize("length", [CAP + 1, CAP + 40, CAP * 2, 50_000])
def test_what_is_shown_and_the_count_make_the_whole(length, place):
    text = _lines(length // 30)[: length - 1] + "."

    start, hidden, end = _shown(text, place)

    assert start == text[:_START]
    assert end and text.endswith(end) and len(end) <= _END
    assert len(start) + hidden + len(end) == len(text)


@_places
def test_an_item_at_the_cap_is_whole(place):
    text = _lines(200)[: CAP - 1] + "."
    block = _block(text, place)
    assert text in block and "[TRUNCATED" not in block


def _with_tail(tail: str) -> str:
    return _lines(200) + tail


@pytest.mark.parametrize(
    "text, end",
    [
        # The window opens inside `unhealthy`: its line is left out.
        (
            _with_tail("queue unhealthy\n" + "k" * (_END - 9) + "\n"),
            "k" * (_END - 9),
        ),
        # It opens at a line start: the whole window.
        (_with_tail("\n" + "m" * _END), "m" * _END),
        # No line starts in it: from the first word, a final newline or not.
        (_with_tail("z" * 900 + " " + "word " * 250 + "end"), None),
        (_with_tail("z" * 900 + " " + "word " * 250 + "end\n\n"), None),
        # Nor a word: the window itself.
        ("q" * 9_000, "q" * _END),
    ],
    ids=["mid_line", "line_start", "words", "words_then_blank", "one_word"],
)
def test_where_the_end_begins(text, end):
    _, hidden, shown = _shown(text)
    if end is None:
        end = ("word " * 250 + "end").strip()
    assert shown == end
    # What the count leaves out, the block's own last blanks aside.
    assert hidden == len(text.rstrip()) - _START - len(end)


# --- An extractor's index, a page capture, and an unread paste --------------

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
#: The first 48 bits of the sha256 of ``_block`` as d8ad5f0da rendered it, run on
#: this file's inputs.
_MAIN = {
    "index": {
        "arrival": 0x2975A35C83E5,
        "earlier_upload": 0x9CDC193446AF,
        "recorded_evidence": 0x88C638CCAF62,
    },
    "capture": {
        "arrival": 0x28C4F86C46D3,
        "earlier_upload": 0x280A87F4050E,
        "recorded_evidence": 0x8260CA608AFF,
    },
    "paste": {
        "arrival": 0x89750E182242,
        "earlier_upload": 0x800A65ED5965,
        "recorded_evidence": 0x9BA5A727FFEA,
    },
}


def _is_mains(name: str, place: str, block: str) -> bool:
    digest = hashlib.sha256(block.encode()).digest()
    return int.from_bytes(digest[:6], "big") == _MAIN[name][place]


@_places
def test_an_extractors_index_renders_as_before(place):
    assert _is_mains("index", place, _block(_INDEX, place))


@_places
def test_a_page_capture_renders_as_before(place):
    block = _block(_CAPTURE, place, source="page_capture")
    assert _is_mains("capture", place, block)


def _raises(*args, **kwargs):
    raise ValueError("a reader's own fault")


@_places
@pytest.mark.parametrize(
    "read",
    [
        _raises,
        lambda *a, **k: Reading([], "deadline"),
        lambda *a, **k: Reading([], "cap"),
    ],
    ids=["raises", "deadline", "cap"],
)
def test_a_paste_that_was_not_read_whole_renders_as_before(read, place, monkeypatch):
    monkeypatch.setattr(module.engine, "read", read)
    assert _is_mains("paste", place, _block(_PASTE, place))


def test_the_real_deadline_leaves_the_start_only_cut(monkeypatch):
    monkeypatch.setattr(module, "_CUT_READ_SECONDS", -1.0)
    assert _is_mains("paste", "arrival", _block(_PASTE, "arrival"))


@_places
def test_an_items_whole_text_is_read_once(place, monkeypatch):
    texts = []
    read = module.engine.read

    def counted(text, **kwargs):
        texts.append(text)
        return read(text, **kwargs)

    monkeypatch.setattr(module.engine, "read", counted)
    text = "DB_PASSWORD=" + _token(16) + "\n" + _PASTE
    _block(text, place)
    # The second reading is of the start as shown, for the password in it.
    assert len(texts) == 2 and texts.count(text) == 1


def test_a_second_reading_that_stops_leaves_the_start_only_cut(monkeypatch):
    text = "DB_PASSWORD=" + _token(16) + "\n" + _PASTE
    read = module.engine.read
    monkeypatch.setattr(module.engine, "read", _raises)
    before = _block(text, "arrival")
    monkeypatch.setattr(
        module.engine,
        "read",
        lambda t, **k: read(t, **k) if t == text else Reading([], "deadline"),
    )
    assert _block(text, "arrival") == before


# --- Secrets, through the redaction of the assembled prompt -----------------


def _token(n: int, seed: int = 3595) -> str:
    return "".join(
        random.Random(seed).choices(string.ascii_letters + string.digits, k=n)
    )


def _private_key() -> tuple[str, list[str]]:
    """A key whose start is hidden and whose last lines are in the end."""
    pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=4096)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )
    return _lines(100) + pem + "$ echo done\ndone", pem.splitlines()[1:-1]


def _environment_value() -> tuple[str, list[str]]:
    """One line: the end opens inside the value."""
    value = _token(_END + 600)
    return _lines(100) + "API_TOKEN=" + value, [value]


def _entry(i: int) -> str:
    return base64.b64encode(f"plain words {i} {_token(9, i)}".encode()).decode()


def _secret_heading_hidden() -> tuple[str, list[str]]:
    """Values only `kind: Secret` makes secret, and it is not shown."""
    values = [_entry(i) for i in range(60)]
    data = "".join(f"  item{i:02d}: {v}\n" for i, v in enumerate(values))
    head = "apiVersion: v1\nkind: Secret\nmetadata:\n  name: settings\ndata:\n"
    return _lines(100) + "---\n" + head + data, values


def _secret_heading_after_the_start() -> tuple[str, list[str]]:
    """The kind stands after its values, past the start the end leaves room
    for and within the 4,000 characters shown before."""
    values = [_entry(i) for i in range(5)]
    doc = {
        "apiVersion": "v1",
        "data": {f"item{i}": v for i, v in enumerate(values)},
        "metadata": {"annotations": {f"note{i:02d}": "words " * 8 for i in range(40)}},
        "kind": "Secret",
        "type": "Opaque",
        "more": ["words " * 8 for _ in range(40)],
    }
    text = json.dumps(doc, indent=1)
    assert _START < text.index('"kind"') < CAP
    return text, values


def _manifest_over_the_start() -> tuple[str, list[str]]:
    """The start alone is a manifest that names its values. In the prompt the
    item's first line and its marker break it, so they are masked."""
    values = [_entry(i) for i in range(110)]
    data = "".join(f"  item{i:03d}: {v}\n" for i, v in enumerate(values))
    return "apiVersion: v1\nkind: Secret\ndata:\n" + data, values


@_places
@pytest.mark.parametrize(
    "build",
    [
        _private_key,
        _environment_value,
        _secret_heading_hidden,
        _secret_heading_after_the_start,
        _manifest_over_the_start,
    ],
)
def test_no_part_of_a_secret_is_in_the_redacted_prompt(build, place):
    text, secrets = build()
    prompt = _prompt(text, place)
    assert _FOLLOWS in prompt

    redacted = DataSanitizer().sanitize(prompt)

    pieces = {s[i : i + 12] for s in secrets for i in range(len(s) - 11)}
    assert [p for p in pieces if p in redacted] == []
    assert "[REDACTED]" in redacted


@_places
def test_a_password_in_the_start_keeps_its_placeholder(place, monkeypatch):
    """Equal values read as equal and different ones as different, by the
    placeholders the start-only cut gives, and each can be restored."""
    same, other = _token(16, 1), _token(16, 2)
    text = (
        f"DB_PASSWORD={same}\nREPLICA_PASSWORD={same}\nOTHER_PASSWORD={other}\n"
        + _PASTE
    )

    def redacted() -> tuple[list[str], dict]:
        registry: dict = {}
        prompt = DataSanitizer().sanitize_text_with_registry(
            _prompt(text, place), registry
        )
        return re.findall(r"^\w+_PASSWORD=(.*)$", prompt, re.MULTILINE), registry

    shown, registry = redacted()
    # The prompt's own redaction reads on: only the cut's reading fails.
    monkeypatch.setattr(module, "engine", SimpleNamespace(read=_raises))
    before, _ = redacted()

    assert shown == before
    first, replica, different = shown
    assert first == replica != different
    assert registry["PASSWORD"] == {same: first, other: different}


def test_masks_do_not_take_an_item_past_the_cap():
    """A mask is longer than a short password: less text is shown instead."""
    text = "".join(f"password={_token(6, i)}\n" for i in range(900))

    start, hidden, end = _shown(text)

    assert "[REDACTED]" not in start and "[REDACTED]" in end
    assert CAP * 0.9 < len(start) + len(end) <= CAP
    kept = start.count("\n") + end.count("\n") + 1  # whole lines, 16 characters each
    assert abs(len(text) - kept * 16 - hidden) <= 32
