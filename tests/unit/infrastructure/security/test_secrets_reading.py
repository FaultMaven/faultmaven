"""How a consumer reads for secrets (``secrets.reading``): the limits, what a
document leaves as text, and the splice."""

import contextvars
import threading
import time

import pytest

from faultmaven.infrastructure.security.secrets import engine, reading
from faultmaven.modules.knowledge.domain.services.preparation import (
    redact_sensitive_content,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]

LOG = "2026-01-01 INFO db: password=hunter2x9 user=bob host=10.0.0.5\n" * 40


def _found(text: str, network: bool = False) -> list[str]:
    return [text[s.start : s.end] for s in reading.read(text, network=network).spans]


@pytest.mark.parametrize(
    "text, secret",
    [
        ("password: 10.20.30.40", "10.20.30.40"),
        ("token: aa:bb:cc:dd:ee:ff", "aa:bb:cc:dd:ee:ff"),
        ("mysql -u root -p10.0.0.5secret", "10.0.0.5secret"),
        ("sshpass -p 10.0.0.5 ssh web01", "10.0.0.5"),
        ("AUTH 10.0.0.7", "10.0.0.7"),
        (
            "encryption_key: 3f:9a:1c:07:be:42:d1:88:5e:a0:13:77:c4:9b:20:6d",
            "3f:9a:1c:07:be:42:d1:88:5e:a0:13:77:c4:9b:20:6d",
        ),
        ('{"env": "{\\"password\\": \\"a10.0.0.5b\\"}"}', "a10.0.0.5b"),
    ],
)
def test_without_network_an_address_in_a_secret_is_the_secret_s(text, secret):
    assert _found(text) == [secret]


def test_without_network_a_bare_address_is_text():
    text = "host 10.0.0.5 mac aa:bb:cc:dd:ee:ff"
    assert _found(text) == []
    assert _found(text, network=True) == ["10.0.0.5", "aa:bb:cc:dd:ee:ff"]


def test_a_text_past_its_deadline_is_withheld_whole(monkeypatch):
    monkeypatch.setattr(reading, "DEADLINE_SECONDS", 0.0)
    found = reading.read(LOG)
    assert found.limit == "deadline" and found.limit in reading.WHOLE
    assert reading.splice(LOG, found.spans, lambda *_: "").strip() == ""


def test_a_turn_s_readings_share_its_allowance_across_threads():
    limits = []
    with reading.turn_allowance(0.0):
        limits.append(reading.read(LOG).limit)
    assert limits == ["turn"]
    assert reading.read(LOG).limit is None  # and it ends with the turn


def test_an_allowance_is_spent_by_each_reading():
    with reading.turn_allowance(5.0):
        allowance = reading._ALLOWANCE.get()
        reading.read(LOG)
        assert allowance.left < 5.0


def test_time_a_thread_only_waits_is_not_its_call_s(monkeypatch):
    """A wall clock withheld every text when several were read at once."""
    real = engine.read

    def late(text, **kwargs):
        time.sleep(0.5)
        return real(text, **kwargs)

    monkeypatch.setattr(reading.engine, "read", late)
    monkeypatch.setattr(reading, "DEADLINE_SECONDS", 0.25)
    assert reading.read(LOG).limit is None


def test_a_wait_for_a_slot_is_the_turn_s_time_and_no_fault_of_the_text():
    slot = reading.Slot()
    assert slot.acquire(1, 0)
    with reading.turn_allowance(0.05):
        found = reading.read(LOG, slot=slot)
        assert reading._ALLOWANCE.get().left == 0
    assert found == reading.Reading([], "busy")
    slot.release()
    assert reading.read(LOG, slot=slot).limit is None
    assert slot.acquire(1, 0)  # given back


def test_the_shortest_text_that_waits_is_read_next():
    slot, order = reading.Slot(), []

    def wait(size):
        assert slot.acquire(size, 30)
        order.append(size)
        slot.release()

    assert slot.acquire(1, 0)
    waiting = [threading.Thread(target=wait, args=(n,)) for n in (90, 30, 60, 10)]
    for thread in waiting:
        thread.start()
    while len(slot._waiting) < 4:
        time.sleep(0.001)
    assert not slot.acquire(5, 0)  # one that gives up leaves the others theirs
    slot.release()
    for thread in waiting:
        thread.join(30)
    assert order == [10, 30, 60, 90]


def test_outside_a_turn_a_wait_has_the_call_s_limit(monkeypatch):
    monkeypatch.setattr(reading, "DEADLINE_SECONDS", 0.05)
    slot = reading.Slot()
    assert slot.acquire(1, 0)
    assert reading.read(LOG, slot=slot).limit == "busy"


@pytest.mark.parametrize(
    "waited, limit", [(1.2, "turn"), (29.0, "turn"), (30.0, "busy")]
)
def test_a_turn_that_mostly_waited_does_not_blame_its_text(waited, limit):
    with reading.turn_allowance(0.001):
        reading._ALLOWANCE.get().waited = waited
        assert reading.read(LOG).limit == limit


def test_a_task_outlives_its_turn_and_the_turn_s_limit():
    with reading.turn_allowance(0.001):
        task = contextvars.copy_context()
        assert task.run(reading.read, LOG).limit == "turn"
    assert task.run(reading.read, LOG).limit is None


def test_splice_writes_a_mark_for_each_span():
    text = "a password=x9y8z7 b token=q1w2e3 c"
    got = reading.splice(
        text, reading.read(text).spans, lambda s, v: f"<{s.type}:{len(v)}>"
    )
    assert got.startswith("a password=<PASSWORD:") and "token=<TOKEN:" in got


def test_the_report_counts_by_type_and_says_where_the_first_was_found():
    text = (
        "Setup:\n```\nexport DB_PASSWORD=hunter2\npassword=hunter3\n```\n"
        "Once the service has restarted cleanly after all of that, connect with "
        "token=abc123def."
    )
    document, report = redact_sensitive_content(text)
    assert [(e["type"], e["count"], e["context"]) for e in report["redactions"]] == [
        ("password", 2, "Found in code blocks"),
        ("token", 1, "Found in text content"),
    ]
    assert report["total_redacted"] == 3
    assert "hunter2" not in document and "hunter3" not in document
    assert "abc123def" not in document
