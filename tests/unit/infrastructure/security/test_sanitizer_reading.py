"""``DataSanitizer`` over the single-pass finder: what a long tool result
keeps, whose time a reading spends, and what is left alone."""

from __future__ import annotations

import asyncio
import base64
import json
import random
import threading
import time
from functools import partial
from pathlib import Path

import pytest

from faultmaven.core.investigation.milestone_engine.generation import (
    StructuredOutputGenerator,
)
from faultmaven.infrastructure.security import redaction
from faultmaven.infrastructure.security.case_redaction import CaseRedactionContext
from faultmaven.infrastructure.security.secrets import reading
from faultmaven.modules.knowledge.domain.services.conversion_service.prompts import (
    ANALYSIS_SYSTEM_PROMPT,
    CONVERSION_SYSTEM_PROMPT,
)
from tests.unit.architecture import test_model_refusal_propagates_1998 as turns
from tests.unit.core.investigation.prompts import (
    test_prompt_tools_are_given_tools_1934 as prompt_matrix,
)
from tests.utils import regex_only_sanitizer

pytestmark = [pytest.mark.unit, pytest.mark.security]

SANITIZER = regex_only_sanitizer()
CUT = StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS
ORACLES = Path(prompt_matrix.__file__).parent.glob("*_oracle_2811.json")


def _context() -> CaseRedactionContext:
    return CaseRedactionContext(case_id="case_c1", sanitizer=SANITIZER, enabled=True)


# --- A tool result longer than what is kept of it ---------------------------


def _b64(seed: int, n: int) -> str:
    return base64.b64encode(random.Random(seed).randbytes(n)).decode()


def _k8s(data: dict) -> dict:
    """Its ``kind`` after its ``data``, as ``kubectl -o json`` writes one."""
    return {"apiVersion": "v1", "data": data, "kind": "Secret"}


_KEYSTORE = {"keystore.jks": _b64(1, 770_000)}
_MANY = {f"k{i}": _b64(10 + i, 1500) for i in range(130)}


def _shown(kept: str, values) -> list[str]:
    """Pieces of ``values`` still in ``kept``."""
    return [
        value[i : i + 40]
        for value in values
        for i in range(0, len(value) - 40, 40)
        if value[i : i + 40] in kept
    ]


@pytest.mark.parametrize(
    "text, values",
    [
        pytest.param(
            json.dumps({"items": [_k8s(_MANY), _k8s(_KEYSTORE)], "kind": "List"}),
            [*_MANY.values(), *_KEYSTORE.values()],
            id="a secret hidden to a few characters, and one whose kind is past the window",
        ),
        pytest.param(
            json.dumps({"password": _b64(2, 195_000), "items": [_k8s(_KEYSTORE)]}),
            [_b64(2, 195_000), *_KEYSTORE.values()],
            id="a long password, and a secret whose kind is past the window",
        ),
        *(
            pytest.param(
                json.dumps(_k8s({"blob": _b64(3, n * 3 // 4)})),
                [_b64(3, n * 3 // 4)],
                id=f"kind after {n} characters",
            )
            # The last is what base64 makes of 1 MiB, the most a Secret holds.
            for n in (50_000, 500_000, 1_000_000, 1_398_104)
        ),
    ],
)
async def test_what_a_long_tool_result_keeps_shows_no_secret(text, values):
    assert _shown(text[:CUT], values), "control: the cut alone shows it"
    kept, left_out = await StructuredOutputGenerator._redact_tool_result(
        text, _context()
    )
    assert not _shown(kept[:CUT], values)
    assert left_out == (0 if len(text) <= reading.WINDOW_CHARS else len(text) - 143_232)


async def test_a_long_plain_result_keeps_its_start():
    text = "disk full on node a\n" * 100_000
    kept, left_out = await StructuredOutputGenerator._redact_tool_result(
        text, _context()
    )
    assert kept == text[: len(kept)] and len(kept) + left_out == len(text)
    assert len(kept) > CUT


# --- Whose time a reading spends --------------------------------------------


async def test_a_redaction_thread_s_reading_is_charged_to_its_turn():
    text = "2026-01-01 INFO db: password=hunter2x9 host=10.0.0.5\n" * 400
    with reading.turn_allowance(5.0):
        allowance = reading._ALLOWANCE.get()
        await SANITIZER.asanitize(text)
        spent = 5.0 - allowance.left
        await asyncio.gather(*(_context().asanitize(text) for _ in range(3)))
    assert spent > 0 and 5.0 - allowance.left > spent


async def test_a_turn_s_readings_have_one_allowance(monkeypatch):
    allowances = []
    real = reading.read

    def read(text, **kwargs):
        allowances.append(reading._ALLOWANCE.get())
        return real(text, **kwargs)

    monkeypatch.setattr(redaction.reading, "read", read)
    monkeypatch.setattr(turns, "disabled_redaction", lambda case_id: _context())
    await turns._turn(False, material=True, tool=turns._EVIDENCE_TOOL)
    assert len(allowances) > 3 and allowances[0] is not None
    assert len({id(a) for a in allowances}) == 1


async def test_the_event_loop_goes_on_beside_a_long_reading():
    line = "2026-01-01 INFO db pool: password=hunter2x9 took 12ms host=10.0.0.5\n"
    reading_done = asyncio.ensure_future(SANITIZER.asanitize(line * 6000))
    steps = 0
    while not reading_done.done():
        await asyncio.sleep(0.005)
        steps += 1
    assert "hunter2x9" not in reading_done.result()
    # Held for the whole reading, the loop would have taken one step.
    assert steps > 1


async def test_two_long_texts_are_read_at_once_and_one_of_them_very_long(monkeypatch):
    lock, now, most = threading.Lock(), {"long": 0, "huge": 0}, {"long": 0, "huge": 0}

    def read(text, **kwargs):
        size = "huge" if len(text) > redaction._HUGE_CHARS else "long"
        with lock:
            now[size] += 1
            most[size] = max(most[size], now[size])
        time.sleep(0.05)
        with lock:
            now[size] -= 1
        return reading.Reading([], None)

    monkeypatch.setattr(reading.engine, "read", read)
    texts = ["x " * 20_000, "x " * 110_000] * 3
    await asyncio.gather(*map(SANITIZER.asanitize, texts))
    assert most == {"long": 1, "huge": 1}


@pytest.mark.parametrize("name", ["_READING", "_READING_HUGE"])
async def test_a_text_waits_for_none_longer(monkeypatch, name):
    """Texts that wait for a slot hold every thread they have, those whose
    caller does not say what they read among them."""
    slot = reading.Slot()
    monkeypatch.setattr(redaction, name, slot)
    long = "x " * (20_000 if name == "_READING" else 110_000)
    assert slot.acquire(1, 0)
    unsaid = partial(SANITIZER.sanitize, long)
    waiting = [
        asyncio.ensure_future(call)
        for _ in range(8)
        for call in (
            redaction.in_redaction_pool(unsaid),
            SANITIZER.asanitize({"messages": [long]}),
        )
    ]
    await asyncio.sleep(0.05)
    got = await asyncio.wait_for(SANITIZER.asanitize("password=hunter2x9"), 10)
    assert "hunter2x9" not in got
    if name == "_READING_HUGE":  # nor does an ordinary long one
        await asyncio.to_thread(SANITIZER.sanitize, "x " * 20_000)
    assert not any(task.done() for task in waiting)
    slot.release()
    await asyncio.gather(*waiting)


def test_a_text_that_waited_too_long_is_withheld_and_can_be_sent_again(monkeypatch):
    slot = reading.Slot()
    monkeypatch.setattr(redaction, "_READING", slot)
    assert slot.acquire(1, 0)
    with reading.turn_allowance(0.01):
        with pytest.raises(redaction.RedactionUnavailableError) as raised:
            SANITIZER.sanitize("password=hunter2x9 " * 2_000)
    assert not isinstance(raised.value, redaction.RedactionLimitReached)
    assert "hunter2" not in str(raised.value)


def test_what_is_past_the_cap_is_withheld_and_enters_no_registry(monkeypatch):
    real = reading.engine.read
    monkeypatch.setattr(
        reading.engine, "read", lambda text, **kwargs: real(text, 2_000, **kwargs)
    )
    registry: dict = {}
    text = "password=hunter2x9\n" + "token: q1w2e3r4t5 plain words\n" * 300
    got = SANITIZER.redact_secrets(text, registry)
    assert "<WITHHELD_" in got and "q1w2e3r4t5" not in got
    assert registry and "WITHHELD" not in registry


def test_a_client_glued_to_two_addresses_needs_a_second_reading():
    """A named limit: each is found once the one before it is. A turn's text is
    read once; a title until nothing changes."""
    once = SANITIZER.sanitize("00:1A:2B:3C:4D:5510.0.0.5mysql -phunter2")
    assert once.endswith("mysql -phunter2")
    assert "hunter2" not in SANITIZER.sanitize(once)


# --- What is left alone -----------------------------------------------------


@pytest.mark.parametrize("row", sorted(prompt_matrix.ROWS))
def test_the_prompts_a_turn_sends_hold_nothing_to_redact(row):
    """A turn's prompt is redacted whole: a rule that read one of our own
    sentences as a secret would hide it from the model on every turn."""
    # The cases render one example address, which is hidden as any other.
    texts = {
        name: text.replace("10.61.3.99", "ADDRESS")
        for name, text in prompt_matrix.renders(prompt_matrix.ROWS[row]).items()
    }
    assert {n: SANITIZER.sanitize(t) for n, t in texts.items()} == texts


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def test_recorded_prompt_sections_hold_nothing_to_redact():
    texts = [
        text for path in ORACLES for text in _strings(json.loads(path.read_text()))
    ] + [ANALYSIS_SYSTEM_PROMPT, CONVERSION_SYSTEM_PROMPT]
    assert len(texts) > 400
    assert [t for t in texts if SANITIZER.sanitize(t) != t] == []


@pytest.mark.parametrize(
    "data",
    [
        "login fails with password=hunter2x9 on the replica at 10.0.0.5",
        'export TOKEN="q1w2e3r4t5"; curl -u admin:s3cr3tpw https://x.example/',
        "postgresql://app:Winter2024!x@db.internal:5432/x and Authorization: Bearer "
        + "a1b2c3d4e5" * 4,
        json.dumps(_k8s({"password": "aHVudGVyMng5"})),
        {"password": "hunter2x9", "note": "token=q1w2e3r4t5", "ports": [1, 2]},
        {"passwords": ["hunter2x9", 90210773], "pass": 12, "env": {"API_KEY": "k9x8"}},
    ],
)
def test_redacting_again_changes_nothing(data):
    once = SANITIZER.sanitize(data)
    assert once != data
    assert SANITIZER.sanitize(once) == once
