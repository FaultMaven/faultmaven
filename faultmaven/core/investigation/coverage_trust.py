"""How much a coverage span's provenance is worth.

``coverage_start_ts`` / ``coverage_end_ts`` are consumed as fact in several
places. ``coverage_source`` says which pattern produced them (or
``caller_declared`` when a forwarding client supplied the instant). This module
is the single place that decides what each provenance licenses, so the prompt
and the symptom-currency machinery cannot drift into disagreeing about the same
row — the failure mode that motivated recording provenance at all.

Three states, not two:

``VOUCHED``   the instant may be stated as an observation time.
``INFERRED``  the instant is real to the minute but its YEAR was supplied by
              the parser (classic BSD syslog carries no year). Usable, with the
              uncertainty made explicit.
``unknown``   provenance was never recorded (rows predating the column), or a
              pattern nobody has classified. Not trusted.

Note ``epoch_s`` / ``epoch_ms`` are VOUCHED. The false positives they used to
produce — ``maxBytes: 2147483647`` read as 2038-01-19 — are prevented at the
source now (``_NO_BARE_EPOCH_TYPES`` in ``preprocessing_service``): the
bare-integer patterns no longer run on configs, source, screenshots or docs.
Distrusting them here instead would discard the real timestamps in
epoch-formatted logs, which are common and correct.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

__all__ = [
    "CALLER_DECLARED_COVERAGE_SOURCE",
    "RECORDED_CLOCK_ALLOWANCE",
    "VOUCHED_COVERAGE_SOURCES",
    "INFERRED_COVERAGE_SOURCES",
    "is_vouched",
    "is_inferred",
    "may_be_stated",
    "dated_by_its_coverage",
]

#: The one provenance that is NOT extractor output.
#:
#: Every other value names a timestamp pattern read out of the content. This
#: one is the forwarding caller's own statement about when it saw the content,
#: seeded at intake from ``observed_at`` when the content carried no parseable
#: timestamps of its own. Named here, beside the trust decision it feeds,
#: because two places outside this module have to tell it apart from a parsed
#: source: intake WRITES it, and reclassification must not CLOBBER it — a
#: re-extraction under a different data type re-reads the content, which says
#: nothing about what the caller observed.
CALLER_DECLARED_COVERAGE_SOURCE = "caller_declared"

VOUCHED_COVERAGE_SOURCES = frozenset(
    {
        CALLER_DECLARED_COVERAGE_SOURCE,
        "iso8601",
        "iso8601_t",
        "healthapp",
        "syslog_bsd",
        "yymmdd",
        "yy_slash_mmdd",
        "epoch_s",
        "epoch_ms",
        "yyyy_slash_mmdd",
    }
)

INFERRED_COVERAGE_SOURCES = frozenset({"syslog_bsd_noyear"})


def is_vouched(source: Optional[str]) -> bool:
    """The instant may be stated plainly."""
    return source in VOUCHED_COVERAGE_SOURCES


def is_inferred(source: Optional[str]) -> bool:
    """The instant is usable but its year was invented by the parser."""
    return source in INFERRED_COVERAGE_SOURCES


def may_be_stated(source: Optional[str]) -> bool:
    """The instant may reach the model at all, plainly or with a marker."""
    return is_vouched(source) or is_inferred(source)


#: How far a coverage end may run past the instant its data was recorded and
#: still read as itself: a host clock running fast (247 s seen on zoned and UTC
#: stamps; zone-less local time is #3341). Intake's ``observed_at`` allows it too.
RECORDED_CLOCK_ALLOWANCE = timedelta(minutes=5)


def dated_by_its_coverage(item, case=None, *, trusted=is_vouched) -> bool:
    """Whether ``item``'s coverage end dates its data: set, ``trusted``, and at
    most ``RECORDED_CLOCK_ALLOWANCE`` past the instant its data was recorded
    (#3326). The one rule every reader of a coverage end applies."""
    end = getattr(item, "coverage_end_ts", None)
    if end is None or not trusted(getattr(item, "coverage_source", None)):
        return False
    recorded = _recorded_instant(item, case)
    return recorded is None or _as_utc(end) <= (
        _as_utc(recorded) + RECORDED_CLOCK_ALLOWANCE
    )


def _recorded_instant(item, case) -> Optional[datetime]:
    """A file's own ``uploaded_at``; for a row, its source file's when that
    resolves on ``case``, else its own ``collected_at``."""
    recorded = getattr(item, "uploaded_at", None)
    if recorded is None and case is not None:
        source = case.find_uploaded_file(getattr(item, "source_file_id", None))
        recorded = getattr(source, "uploaded_at", None)
    return recorded or getattr(item, "collected_at", None)


def _as_utc(ts: datetime) -> datetime:
    """A naive instant read as UTC, the clock the extractors write."""
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)
