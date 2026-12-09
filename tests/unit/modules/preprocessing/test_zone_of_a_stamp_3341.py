"""A stamp's stated zone is applied, and a zone-less one is a local time (#3341).

The scan read no zone at all: a stated offset was dropped and an absent one
replaced by UTC, and either way the result was vouched as an exact instant. On
the observation path (``allow_stated_dates=False``) a stamp that states ``Z``, a
valid numeric offset, ``UTC`` or ``GMT`` now reads at its UTC instant under a
``_zoned`` name; any other stamp keeps its wall clock under its plain name,
which ``coverage_trust`` reads as local. The source names the end, and a start
of another zone or year class is not paired with it. The default path shows
every stamp as written.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from faultmaven.modules.preprocessing.extractors.utils import (
    _extract_timestamp_with_source,
    extract_time_range,
    extract_time_range_ts,
)

pytestmark = [pytest.mark.unit]


def _observed(line: str):
    return _extract_timestamp_with_source(line, allow_stated_dates=False)


# fmt: off
#: (line, the UTC instant it names, the source).
ZONED = [
    ("2026-12-06T17:54:17+02:00 x", datetime(2026, 12, 6, 15, 54, 17), "iso8601_t_zoned"),
    ("2026-12-06T17:54:17.123-0800 x", datetime(2026, 12, 7, 1, 54, 17), "iso8601_t_zoned"),
    ("<34>1 2026-12-06T17:54:17.5+05:30 host app - - x", datetime(2026, 12, 6, 12, 24, 17), "iso8601_t_zoned"),
    ("2026-12-06 17:54:17 +0200 x", datetime(2026, 12, 6, 15, 54, 17), "iso8601_zoned"),
    ("Sat Dec  5 19:35:23 UTC 2026", datetime(2026, 12, 5, 19, 35, 23), "syslog_bsd_zoned"),
    ("2026-12-06 17:54:17.123456+00 [12] LOG: x", datetime(2026, 12, 6, 17, 54, 17), "iso8601_zoned"),
    ("2026-12-06 17:54:17 +0000 UTC", datetime(2026, 12, 6, 17, 54, 17), "iso8601_zoned"),
    ("Jan 15 05:26:19 2027 GMT", datetime(2027, 1, 15, 5, 26, 19), "syslog_bsd_zoned"),
    # The offset range's two ends, -12:00 and +14:00 (the fix ruling on #3347).
    ("2026-12-06T17:54:17+14:00 x", datetime(2026, 12, 6, 3, 54, 17), "iso8601_t_zoned"),
    ("2026-12-06T17:54:17-12:00 x", datetime(2026, 12, 7, 5, 54, 17), "iso8601_t_zoned"),
]

#: The design critique's misread table, and the forms that already held: each
#: reads as local, with the stamp's own wall clock, under the plain name.
LOCAL = [
    ("2026-12-06 09:00:00-10:00:00 maintenance window", datetime(2026, 12, 6, 9), "iso8601"),
    ("2026-12-06 09:00:00-2026-12-06 10:00:00 w", datetime(2026, 12, 6, 9), "iso8601"),
    ("2026-12-06 17:54:17 +99:99 x", datetime(2026, 12, 6, 17, 54, 17), "iso8601"),
    ("2026-12-06 17:54:17 +15:00 x", datetime(2026, 12, 6, 17, 54, 17), "iso8601"),
    ("2026-12-06 17:54:17 +05:07 x", datetime(2026, 12, 6, 17, 54, 17), "iso8601"),
    ("2026-12-06T17:54:17+14:30 x", datetime(2026, 12, 6, 17, 54, 17), "iso8601_t"),
    ("2026-12-06T17:54:17-12:30 x", datetime(2026, 12, 6, 17, 54, 17), "iso8601_t"),
    ("2026-12-06T17:54:17-13:00 x", datetime(2026, 12, 6, 17, 54, 17), "iso8601_t"),
    ("2026-12-06 17:54:17 -10 C outside", datetime(2026, 12, 6, 17, 54, 17), "iso8601"),
    ("2026-11-13T22:00:00 -12 3.4", datetime(2026, 11, 13, 22), "iso8601_t"),
    ("2026-12-06 17:54:17 +10.2.3.4 connected", datetime(2026, 12, 6, 17, 54, 17), "iso8601"),
    ("2026-12-06 17:54:17 UTC+8 started", datetime(2026, 12, 6, 17, 54, 17), "iso8601"),
    ("2026-12-06 17:54:17 Zookeeper started", datetime(2026, 12, 6, 17, 54, 17), "iso8601"),
    ("2026-12-06T17:54:17Zone transfer", datetime(2026, 12, 6, 17, 54, 17), "iso8601_t"),
    ("2026-12-06 17:54:17.123 PST [12] LOG: x", datetime(2026, 12, 6, 17, 54, 17), "iso8601"),
    ("2026-12-06T17:54:17/PT1H", datetime(2026, 12, 6, 17, 54, 17), "iso8601_t"),
    ("2026-12-06 17:54:17-1.2.3", datetime(2026, 12, 6, 17, 54, 17), "iso8601"),
    ("2026-12-06 17:54:17,123 - app - x", datetime(2026, 12, 6, 17, 54, 17), "iso8601"),
    ("2026-12-06T17:54:17z x", datetime(2026, 12, 6, 17, 54, 17), "iso8601_t"),
]
# fmt: on


@pytest.mark.parametrize("line, instant, source", ZONED, ids=[r[0] for r in ZONED])
def test_a_stated_zone_reads_at_its_instant(line, instant, source):
    assert _observed(line) == (instant.replace(tzinfo=UTC), source)


@pytest.mark.parametrize("line, wall, source", LOCAL, ids=[r[0] for r in LOCAL])
def test_a_line_that_states_no_valid_zone_reads_local(line, wall, source):
    """A zone candidate that fails leaves the same stamp read as local; it is
    never handed to the next pattern."""
    assert _observed(line) == (wall.replace(tzinfo=UTC), source)


# -- the scan ---------------------------------------------------------------------
_ASCTIME = "\n".join(
    f"2026-12-06 17:{m:02d}:00,123 - app - INFO x" for m in range(30, 40)
)


def test_a_zoned_head_is_not_paired_with_a_local_end():
    """A ``Z`` head line, then Python ``asctime`` lines: the source names the
    end, and no span joins the two classes."""
    content = "2026-12-06T15:00:00Z collector start\n" + _ASCTIME
    start, end, source = extract_time_range_ts(content, allow_stated_dates=False)
    assert (start, end, source) == (
        None,
        datetime(2026, 12, 6, 17, 39, tzinfo=UTC),
        "iso8601",
    )


def test_a_year_less_end_is_named_as_such():
    content = "2026-12-06 15:00:00 start\n" + "\n".join(
        f"Dec  6 17:{m:02d}:00 host app: x" for m in range(30, 40)
    )
    start, end, source = extract_time_range_ts(content, allow_stated_dates=False)
    assert (start, source) == (None, "syslog_bsd_noyear")
    assert end is not None and end.tzinfo is not None


def test_one_class_keeps_its_span():
    """Two local patterns, one class: the span stands, named by the end."""
    content = "2026-12-06 15:00:00 start\n2026-12-06T17:39:00 done"
    assert extract_time_range_ts(content, allow_stated_dates=False) == (
        datetime(2026, 12, 6, 15, tzinfo=UTC),
        datetime(2026, 12, 6, 17, 39, tzinfo=UTC),
        "iso8601_t",
    )


_OFFSET_LOG = "\n".join(f"2026-12-06T17:{m:02d}:17+02:00 x" for m in range(10, 40))


def test_the_observation_path_applies_the_offset():
    start, end, source = extract_time_range_ts(_OFFSET_LOG, allow_stated_dates=False)
    assert (start, end, source) == (
        datetime(2026, 12, 6, 15, 10, 17, tzinfo=UTC),
        datetime(2026, 12, 6, 15, 39, 17, tzinfo=UTC),
        "iso8601_t_zoned",
    )


def test_a_zoned_name_always_carries_the_instant():
    """The default path applies no offset, so it names the stamp plainly."""
    line = "2026-12-06T17:54:17+02:00 x"
    assert _extract_timestamp_with_source(line) == (
        datetime(2026, 12, 6, 17, 54, 17, tzinfo=UTC),
        "iso8601_t",
    )
    assert _observed(line) == (
        datetime(2026, 12, 6, 15, 54, 17, tzinfo=UTC),
        "iso8601_t_zoned",
    )


def test_the_default_path_prints_the_range_as_written():
    """The displayed range is what the model searches the file with."""
    assert extract_time_range(_OFFSET_LOG) == {
        "Time range": "2026-12-06 17:10:17 to 2026-12-06 17:39:17"
    }
    assert extract_time_range(
        "Sat Dec  5 19:35:23 UTC 2026\nSat Dec  5 19:36:23 UTC 2026"
    ) == {"Time range": "2026-12-05 19:35:23 to 2026-12-05 19:36:23"}
