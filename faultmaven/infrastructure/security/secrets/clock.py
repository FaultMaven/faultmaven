"""The time limit of one call (``engine.find_secrets``' ``deadline``).

The cap bounds a call by what its text is charged, which a hostile text can
make some thirty times dearer than an ordinary one. A caller that must answer
in time gives a deadline too. A Python thread cannot be stopped from outside,
so the readers ask here, once a record and once in each step of a loop one
record can keep busy: a value of a list, a word of a command, a parse event.
Past it the call reads no more and withholds the whole text. The steps that
look at the whole text once (its marks, its triggers, the withholding itself)
do not ask: a call returns late by some 0.3 s for each MB.

The time is the calling thread's own on a processor, not the wall's. Threads
share one interpreter lock, so eight calls side by side each take eight times
as long by the wall, and a wall clock would withhold texts that a quiet moment
reads whole.

The limit is the call's own context's, so no reader hands it on, and calls on
other threads do not see it.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterable, Iterator, Optional, TypeVar

T = TypeVar("T")
_DUE: ContextVar[Optional[float]] = ContextVar("secrets_deadline", default=None)


class Expired(Exception):
    """The call's deadline has passed."""


@contextmanager
def until(deadline: Optional[float]) -> Iterator[None]:
    """Hold the reads inside to ``deadline`` (``time.thread_time``'s; None:
    no limit)."""
    token = _DUE.set(deadline)
    try:
        yield
    finally:
        _DUE.reset(token)


def check() -> None:
    """Raise ``Expired`` past the deadline."""
    due = _DUE.get()
    if due is not None and time.thread_time() > due:
        raise Expired


def each(items: Iterable[T]) -> Iterable[T]:
    """``items``, asking at each one when the call has a deadline."""
    return items if _DUE.get() is None else _asked(items)


def _asked(items: Iterable[T]) -> Iterator[T]:
    for item in items:
        check()
        yield item
