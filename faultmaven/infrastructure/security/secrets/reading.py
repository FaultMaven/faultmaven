"""How a consumer reads a text for secrets: ``engine.read`` within a time
limit, and the marks written over what it found.

    found = read(text)
    if found.limit in WHOLE: …          # nothing of the text was read
    text = splice(text, found.spans, mark)

The cap alone lets a hostile text take tens of seconds, so every call has a
limit of ``DEADLINE_SECONDS`` of its thread's time (``clock``): three times what the slowest realistic class
takes at the cap (8.7 s). A turn redacts many texts, so inside
``turn_allowance`` its calls share ``TURN_SECONDS`` as well, whichever thread
each runs on.

Imports no settings and no metrics: the document preparation worker reads
through here too. A caller counts the limit it met (``redaction_limits``).
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Iterator, Optional

from faultmaven.infrastructure.security.secrets import engine
from faultmaven.infrastructure.security.secrets.engine import Reading, Span

DEADLINE_SECONDS = 30.0
TURN_SECONDS = 60.0
#: The limits that withhold a text whole; past the ``"cap"``, only the records
#: after it are.
WHOLE = frozenset({"deadline", "turn"})
#: Every limit a reading can meet.
LIMITS = ("cap", "deadline", "turn")


class _Allowance:
    """What is left of a turn's time, shared by its calls."""

    def __init__(self, seconds: float) -> None:
        self.left = seconds
        self._lock = threading.Lock()

    def spend(self, seconds: float) -> None:
        with self._lock:
            self.left = max(0.0, self.left - seconds)


_ALLOWANCE: ContextVar[Optional[_Allowance]] = ContextVar(
    "redaction_allowance", default=None
)


@contextmanager
def turn_allowance(seconds: float = TURN_SECONDS) -> Iterator[None]:
    """Hold the readings inside to ``seconds`` in all."""
    token = _ALLOWANCE.set(_Allowance(seconds))
    try:
        yield
    finally:
        _ALLOWANCE.reset(token)


def read(text: str, *, network: bool = True) -> Reading:
    """``engine.read`` within the call's limit and the turn's."""
    allowance = _ALLOWANCE.get()
    left = DEADLINE_SECONDS if allowance is None else allowance.left
    started = time.thread_time()
    found = engine.read(
        text, deadline=started + min(DEADLINE_SECONDS, left), network=network
    )
    if allowance is not None:
        allowance.spend(time.thread_time() - started)
        if found.limit == "deadline" and left < DEADLINE_SECONDS:
            return Reading(found.spans, "turn")
    return found


def splice(text: str, spans: list[Span], mark: Callable[[Span, str], str]) -> str:
    """``text`` with ``mark(span, value)`` in each span's place; the spans are
    in order and disjoint, as a reading gives them."""
    out, at = [], 0
    for span in spans:
        out += (text[at : span.start], mark(span, text[span.start : span.end]))
        at = span.end
    out.append(text[at:])
    return "".join(out)
