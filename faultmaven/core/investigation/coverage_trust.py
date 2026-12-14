"""How much a coverage span's provenance is worth.

``coverage_start_ts`` / ``coverage_end_ts`` are consumed as fact in several
places. ``coverage_source`` says which pattern produced them (or
``caller_declared`` when a forwarding client supplied the instant). This module
is the single place that decides what each provenance licenses, so the prompt
and the symptom-currency machinery cannot drift into disagreeing about the same
row — the failure mode that motivated recording provenance at all.

Two axes, each name classified on both (#3341):

zone   **zoned**: the stamp states ``Z``, a numeric offset, ``UTC`` or ``GMT``
       (the pattern name plus ``_zoned``), or it is an epoch, or
       ``caller_declared``: an instant. **local**: anything else, a plain
       pattern name: the host's wall clock in a zone nothing on the row states.
year   **stated**, or **inferred**: the parser supplied it (classic BSD syslog).

``VOUCHED`` (zoned, year stated) is the only instant that may be stated or
classified on as one. A name on neither axis (a row predating the column, a
pattern nobody has classified) is not trusted at all.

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
    "LOCAL_CLOCK_MAX_EAST",
    "RECORDED_CLOCK_ALLOWANCE",
    "VOUCHED_COVERAGE_SOURCES",
    "INFERRED_COVERAGE_SOURCES",
    "LOCAL_COVERAGE_SOURCES",
    "ZONED_COVERAGE_SOURCES",
    "is_vouched",
    "is_inferred",
    "is_local",
    "year_stated",
    "may_be_stated",
    "dated_by_its_coverage",
    "instant_bounds",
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

ZONED_COVERAGE_SOURCES = frozenset(
    {CALLER_DECLARED_COVERAGE_SOURCE, "epoch_s", "epoch_ms"}
    | {"iso8601_t_zoned", "iso8601_zoned", "syslog_bsd_zoned"}
    | {"syslog_bsd_noyear_zoned", "clf_zoned"}
)
LOCAL_COVERAGE_SOURCES = frozenset(
    {"iso8601_t", "iso8601", "healthapp", "syslog_bsd", "syslog_bsd_noyear"}
    | {"yymmdd", "yy_slash_mmdd", "yyyy_slash_mmdd", "clf", "klog_noyear"}
)
INFERRED_COVERAGE_SOURCES = frozenset(
    {"syslog_bsd_noyear", "syslog_bsd_noyear_zoned", "klog_noyear"}
)
VOUCHED_COVERAGE_SOURCES = ZONED_COVERAGE_SOURCES - INFERRED_COVERAGE_SOURCES


def is_vouched(source: Optional[str]) -> bool:
    """The instant may be stated plainly: zoned, its year stated."""
    return source in VOUCHED_COVERAGE_SOURCES


def is_inferred(source: Optional[str]) -> bool:
    """The year was invented by the parser."""
    return source in INFERRED_COVERAGE_SOURCES


def is_local(source: Optional[str]) -> bool:
    """A wall-clock time in a zone the stamp does not state."""
    return source in LOCAL_COVERAGE_SOURCES


def year_stated(source: Optional[str]) -> bool:
    """Classified on the zone axis, its year read from the stamp."""
    return may_be_stated(source) and not is_inferred(source)


def may_be_stated(source: Optional[str]) -> bool:
    """The stamp may reach the model at all, plainly or with a marker."""
    return source in ZONED_COVERAGE_SOURCES | LOCAL_COVERAGE_SOURCES


#: How far a coverage end may run past the instant its data was recorded and
#: still read as itself: a host clock running fast (247 s seen on zoned and UTC
#: stamps). One bound for every class: a local end from a host east of UTC reads
#: as no time (#3341). Intake's ``observed_at`` allows it too.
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


#: How far a local stamp's wall clock can sit from its instant: UTC-12 to UTC+14.
#: The east bound also caps the year a year-less stamp is given (#3422).
_WEST, LOCAL_CLOCK_MAX_EAST = timedelta(hours=12), timedelta(hours=14)


def instant_bounds(item, case=None) -> tuple[datetime, datetime]:
    """The earliest and latest instant ``item``'s coverage end can name: the
    end itself when zoned; for a local end, ``end - 14 h`` to ``end + 12 h``,
    and never past the instant its data was recorded, by the allowance (#3341)."""
    end = _as_utc(item.coverage_end_ts)
    if not is_local(getattr(item, "coverage_source", None)):
        return end, end
    latest = end + _WEST
    recorded = _recorded_instant(item, case)
    if recorded is not None:
        latest = min(latest, _as_utc(recorded) + RECORDED_CLOCK_ALLOWANCE)
    return end - LOCAL_CLOCK_MAX_EAST, latest


def _recorded_instant(item, case) -> Optional[datetime]:
    """A file's own ``uploaded_at``; for a row, its source file's when that
    resolves on ``case``, else its own ``collected_at``."""
    recorded = getattr(item, "uploaded_at", None)
    if recorded is None and case is not None:
        source = case.find_uploaded_file(getattr(item, "source_file_id", None))
        recorded = getattr(source, "uploaded_at", None)
    return recorded or getattr(item, "collected_at", None)


def _as_utc(ts: datetime) -> datetime:
    """A naive value tagged UTC, as the scan writes every stamp (a local one's
    wall clock included)."""
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)
