"""How a consumer reads a text for secrets: ``engine.read`` within a time
limit, and the marks written over what it found.

    found = read(text)
    if found.limit in WHOLE: …          # nothing of the text was read
    text = splice(text, found.spans, mark)

The cap alone lets a hostile text take tens of seconds, so every call has a
limit of ``DEADLINE_SECONDS`` of its thread's own time (``clock``): three times
what the slowest realistic class takes at the cap (8.7 s). A turn redacts many
texts, so inside ``turn_allowance`` its calls share ``TURN_SECONDS`` by the
wall as well, whichever thread each runs on.

Imports no settings and no metrics: the document preparation worker reads
through here too. A caller counts the limit it met (``redaction_limits``).
"""

from __future__ import annotations

import heapq
import itertools
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Iterator, Optional

from faultmaven.infrastructure.security.secrets import engine
from faultmaven.infrastructure.security.secrets.engine import Reading, Span

DEADLINE_SECONDS = 30.0
TURN_SECONDS = 60.0
#: A caller that keeps only the start of a text reads this much of it, and
#: keeps nothing nearer the window's end than the margin: a structure the end
#: cuts names its secrets late (`kind: Secret` after its `data`: at most 1 MiB,
#: which is 1.4 million characters of base64, and 256 KiB of annotations).
WINDOW_CHARS = 1_900_000
MARGIN_CHARS = 1_756_768
#: The limits that withhold a text whole; past the ``"cap"``, only the records
#: after it are.
#: ``"busy"`` says nothing of the text: the wait for a slot took the time.
WHOLE = frozenset({"deadline", "turn", "busy"})
#: Every limit a reading can meet.
LIMITS = ("cap", "deadline", "turn", "busy")
#: A turn that waited this long for slots ran out of time for the waiting, and
#: not for what its texts cost.
_WAITED_SECONDS = TURN_SECONDS / 2


class _Allowance:
    """What is left of a turn's time, shared by its calls."""

    def __init__(self, seconds: float) -> None:
        self.left = seconds
        self.waited = 0.0
        #: A task started in the turn holds this still when the turn is over,
        #: and is held to nothing then.
        self.over = False
        self._lock = threading.Lock()

    def spend(self, seconds: float, waited: float) -> None:
        with self._lock:
            self.left = max(0.0, self.left - seconds)
            self.waited += waited


class Slot:
    """One reading at a time, and next the shortest text that waits: a text can
    cost a hundred times what another of ordinary size does, so whoever sends
    slow ones over and over holds up each ordinary one by a single reading."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._taken = False
        self._waiting: list[tuple[int, int]] = []
        self._order = itertools.count()

    def acquire(self, size: int, timeout: float) -> bool:
        """Take it for a text of ``size`` characters, within ``timeout``."""
        with self._changed:
            own = (size, next(self._order))
            heapq.heappush(self._waiting, own)
            got = self._changed.wait_for(
                lambda: not self._taken and self._waiting[0] == own, timeout
            )
            self._waiting.remove(own)
            heapq.heapify(self._waiting)
            self._taken = self._taken or got
            self._changed.notify_all()
            return got

    def release(self) -> None:
        with self._changed:
            self._taken = False
            self._changed.notify_all()


_ALLOWANCE: ContextVar[Optional[_Allowance]] = ContextVar(
    "redaction_allowance", default=None
)
_LONGEST_WAIT: ContextVar[float] = ContextVar(
    "redaction_longest_wait", default=float("inf")
)


@contextmanager
def longest_wait(seconds: float) -> Iterator[None]:
    """Let a reading inside wait for its slot no longer than ``seconds``: for a
    text its caller can go on without."""
    token = _LONGEST_WAIT.set(seconds)
    try:
        yield
    finally:
        _LONGEST_WAIT.reset(token)


@contextmanager
def turn_allowance(seconds: float = TURN_SECONDS) -> Iterator[None]:
    """Hold the readings inside to ``seconds`` in all."""
    allowance = _Allowance(seconds)
    token = _ALLOWANCE.set(allowance)
    try:
        yield
    finally:
        allowance.over = True
        _ALLOWANCE.reset(token)


def read(text: str, *, network: bool = True, slot: Optional[Slot] = None) -> Reading:
    """``engine.read`` within the call's limit and the turn's. ``slot``: read
    only while holding it. The wait for it is the turn's time too, and no
    longer than what the turn has left (outside a turn, than a call's limit) or
    than ``longest_wait``; past that nothing is read, and the limit is ``"busy"``."""
    allowance = _ALLOWANCE.get()
    if allowance is not None and allowance.over:
        allowance = None
    left = DEADLINE_SECONDS if allowance is None else allowance.left
    started, waited = time.monotonic(), 0.0
    try:
        if slot is not None:
            got = slot.acquire(len(text), min(left, _LONGEST_WAIT.get()))
            waited = time.monotonic() - started
            if not got:
                return Reading([], "busy")
            left = max(0.0, left - waited)
        try:
            due = time.thread_time() + min(DEADLINE_SECONDS, left)
            found = engine.read(text, deadline=due, network=network)
        finally:
            if slot is not None:
                slot.release()
    finally:
        if allowance is not None:
            allowance.spend(time.monotonic() - started, waited)
    if found.limit == "deadline" and allowance and left < DEADLINE_SECONDS:
        late = allowance.waited >= _WAITED_SECONDS
        return Reading(found.spans, "busy" if late else "turn")
    return found


def head(text: str) -> int:
    """How much of ``text``, from its start, a reading of its first
    ``WINDOW_CHARS`` answers for: all of it, or, past that, what lies
    ``MARGIN_CHARS`` before the window's end."""
    return len(text) if len(text) <= WINDOW_CHARS else WINDOW_CHARS - MARGIN_CHARS


def splice(
    text: str,
    spans: list[Span],
    mark: Callable[[Span, str], str],
    upto: Optional[int] = None,
) -> str:
    """``text`` with ``mark(span, value)`` in each span's place; the spans are
    in order and disjoint, as a reading gives them. ``upto``: only its first so
    many characters, a span that crosses that point marked whole."""
    upto = len(text) if upto is None else upto
    out, at = [], 0
    for span in spans:
        if span.start >= upto:
            break
        out += (text[at : span.start], mark(span, text[span.start : span.end]))
        at = span.end
    out.append(text[at:upto])
    return "".join(out)
