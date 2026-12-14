"""The coverage scan reads a long line at its two ends only (#3116 B1).

``extract_time_range_ts`` runs inline in the API process over at most 110
lines (the upload's, and an evidence extract the model wrote), each of any
length: a single-line 10 MB upload cost seconds on the event loop. Principle 14
lets it stay there under a declared input limit. A line longer than
``COVERAGE_LINE_SCAN_MAX_CHARS`` plus a margin is read in two windows, its first
and its last ``COVERAGE_LINE_SCAN_MAX_CHARS`` characters, each pattern over both
before the next, so a match is whole and patterns keep their priority. Only the
scanned lines are split off the content. The forwarded path's read of every line
whole is bounded by a character cap instead (#3349).
"""

from __future__ import annotations

import random
from datetime import datetime, timezone

import pytest

from faultmaven.core.investigation.coverage_trust import is_inferred
from faultmaven.core.preprocessing.models import PreprocessingResult
from faultmaven.modules.preprocessing.extractors import utils
from faultmaven.modules.preprocessing.extractors.utils import (
    _COVERAGE_MATCH_MARGIN,
    _HEAD_SCAN_LINES,
    _TAIL_SCAN_LINES,
    COVERAGE_LINE_SCAN_MAX_CHARS,
    extract_time_range_ts,
)
from faultmaven.modules.preprocessing.preprocessing_service import (
    FORWARDED_READ_MAX_CHARS as CAP,
)
from faultmaven.modules.preprocessing.preprocessing_service import PreprocessingService
from tests.wallclock import assert_linear_growth

pytestmark = [pytest.mark.unit]

N = COVERAGE_LINE_SCAN_MAX_CHARS
#: The longest line read whole; past it, the two windows.
WHOLE = N + _COVERAGE_MATCH_MARGIN
START = "2024-01-15T10:30:00"
END = "2024-01-15T11:45:00"
#: Longer than both windows together.
LONG = 1_000_000


def _utc(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=timezone.utc)


def _main_time_range(content: str, allow_bare_epoch: bool = True):
    """``extract_time_range_ts`` as it stood on ``main``: every line split off
    the content, each read whole; since #3422 the displayed range joins no
    invented year to a stated one, searching first the head for a start of
    the end's year class, then the tail for an end of the start's."""

    def read(line):
        return utils._extract_timestamp_with_source(
            line, allow_bare_epoch=allow_bare_epoch
        )

    lines = content.split("\n")
    first = source = head_idx = None
    for i, line in enumerate(lines[:_HEAD_SCAN_LINES]):
        first, source = read(line)
        if first:
            head_idx = i
            break
    floor = head_idx + 1 if head_idx is not None else 0
    tail_from = max(floor, len(lines) - _TAIL_SCAN_LINES)
    last = None
    for end_idx in range(len(lines) - 1, tail_from - 1, -1):
        last, tail_source = read(lines[end_idx])
        if last:
            break
    if not last:
        return first, None, source
    if first and is_inferred(source) != is_inferred(tail_source):
        starts = [read(x) for x in lines[: min(_HEAD_SCAN_LINES, end_idx)]]
        ends = [read(x) for x in reversed(lines[tail_from:])]
        cls = is_inferred
        start = [(t, s) for t, s in starts if t and cls(s) == cls(tail_source)]
        end = [(t, s) for t, s in ends if t and cls(s) == cls(source)]
        if start:
            return start[0][0], last, start[0][1]
        if end:
            return first, end[0][0], source
        return None, last, tail_source
    return first, last, source or tail_source


class _Recording:
    """A pattern that records how many characters each read of it may cover."""

    def __init__(self, pattern, reads: list[int]):
        self._pattern, self._reads = pattern, reads

    def search(self, line, pos=0, endpos=None):
        end = len(line) if endpos is None else min(endpos, len(line))
        self._reads.append(end - pos)
        return self._pattern.search(line, pos, end)

    def finditer(self, line, pos=0):
        self._reads.append(len(line) - pos)
        return self._pattern.finditer(line, pos)

    def match(self, line, pos=0, endpos=None):
        end = len(line) if endpos is None else min(endpos, len(line))
        self._reads.append(end - pos)
        return self._pattern.match(line, pos, end)


@pytest.mark.parametrize("stated", [True, False])
def test_no_pattern_reads_past_a_window(monkeypatch, stated):
    """However long the lines, each read covers at most one window."""
    reads: list[int] = []
    monkeypatch.setattr(
        utils,
        "_TS_PATTERNS",
        [(name, _Recording(p, reads)) for name, p in utils._TS_PATTERNS],
    )
    content = "\n".join(["x" * LONG] * 3 + ["y" * 10_000] * 200)

    assert extract_time_range_ts(content, allow_stated_dates=stated) == (None,) * 3
    assert reads and max(reads) == WHOLE


@pytest.mark.parametrize("stated", [True, False])
@pytest.mark.parametrize("unit", ["a", "1", "Abc ", "12 "])
def test_the_scan_is_linear_in_line_length_up_to_the_whole_line_read(unit, stated):
    small = WHOLE // 64
    assert_linear_growth(
        lambda content: extract_time_range_ts(content, allow_stated_dates=stated),
        lambda n: "\n".join([(unit * n)[:n]] * (_HEAD_SCAN_LINES + _TAIL_SCAN_LINES)),
        small=small,
        max_escalations=0,
        undecided_repeats=2,
        label=f"extract_time_range_ts over 110 lines of {unit!r} * n",
    )


def test_a_timestamp_at_each_end_of_a_long_line_is_found():
    content = f"{START} ERROR {'x' * LONG}\nmiddle\n{'y' * LONG} {END} INFO"

    assert extract_time_range_ts(content) == (
        _utc(2024, 1, 15, 10, 30),
        _utc(2024, 1, 15, 11, 45),
        "iso8601_t",
    )


@pytest.mark.parametrize(
    "at, found",
    [
        (N - 1, True),  # starts in the head window
        (N, False),
        (10 * N - N - len(START), False),  # ends at the tail window's edge
        (10 * N - N - len(START) + 1, True),  # ends inside it
    ],
)
def test_the_windows_edges(at, found):
    line = "x" * at + START
    line += "x" * (10 * N - len(line))

    start, _, _ = extract_time_range_ts(line)

    assert (start is not None) is found


def test_a_timestamp_only_mid_line_on_a_line_past_both_windows_is_not_found():
    line = "q " * 1500 + START + " " + "r " * 1500
    assert len(line) > 2 * WHOLE

    assert extract_time_range_ts(line) == (None, None, None)
    assert _main_time_range(line)[0] == _utc(2024, 1, 15, 10, 30)


#: Lines ``main`` read right that a plain cut at the window read wrong.
AS_ON_MAIN = {
    # The cut leaves 10 of the id's digits, read as a 2009 epoch end.
    "an id across the cut": (
        f"{START} INFO start\nx\n{END} INFO end\n"
        + "y" * (N - 11)
        + " 12345678901234567890 tail",
        (_utc(2024, 1, 15, 10, 30), _utc(2024, 1, 15, 11, 45), "iso8601_t"),
    ),
    # The cut drops the year.
    "a syslog year across the cut": (
        "a\n" + "z" * (N - 19) + " Jan 15 10:30:00 2019 msg",
        (_utc(2019, 1, 15, 10, 30), None, "syslog_bsd"),
    ),
    # A JSON log writes its time after the message: an id's epoch must not win.
    "a JSON time after an epoch-shaped id": (
        "\n".join(
            '{"msg": "'
            + "a " * 600
            + "request 1712345678 handled "
            + "b " * 600
            + f'", "ts": "{ts}Z"}}'
            for ts in (START, END)
        ),
        (_utc(2024, 1, 15, 10, 30), _utc(2024, 1, 15, 11, 45), "iso8601_t"),
    ),
    "a JSON time after a long message": (
        "\n".join(
            '{"msg": "' + "a " * 1400 + f'", "ts": "{ts}Z"}}' for ts in (START, END)
        ),
        (_utc(2024, 1, 15, 10, 30), _utc(2024, 1, 15, 11, 45), "iso8601_t"),
    ),
}


@pytest.mark.parametrize("name", AS_ON_MAIN)
def test_a_long_line_reads_as_on_main(name):
    content, expected = AS_ON_MAIN[name]

    assert extract_time_range_ts(content) == expected == _main_time_range(content)


#: Line shapes for the split pin: timestamps of several patterns, a bare
#: integer, blank lines and text.
_LINES = [
    "",
    "   ",
    "plain text",
    f"{START} a",
    f"{END} b",
    "Jan 15 10:30:00 host x",
    "17/06/09 20:10:40 INFO y",
    "maxBytes: 2147483647",
    "1712345678901 tick",
]


@pytest.mark.parametrize("seed", range(40))
@pytest.mark.parametrize("allow_bare_epoch", [True, False])
def test_splitting_only_the_scanned_lines_reads_as_on_main(seed, allow_bare_epoch):
    rng = random.Random(seed)
    count = rng.choice([0, 1, 2, 9, 10, 11, 100, 109, 110, 111, rng.randint(0, 300)])
    content = "\n".join(rng.choice(_LINES) for _ in range(count))
    content += rng.choice(["", "\n", "\n\n\n"])

    assert extract_time_range_ts(
        content, allow_bare_epoch=allow_bare_epoch
    ) == _main_time_range(content, allow_bare_epoch)


#: #3321's rule tries each match in the windows: lines of stated dates only.
STATED = {
    "one-line JSON of stated dates": lambda n: "{"
    + ", ".join(f'"expiry_{i}": "{START}Z"' for i in range(n // 32))
    + "}",
    "a long line of key: labels": lambda n: f"Renewal Time: {START}; " * (n // 36),
}


@pytest.mark.parametrize("shape", STATED)
@pytest.mark.parametrize("size", [180_000, 1_800_000])
def test_stated_dates_are_read_within_the_windows(monkeypatch, shape, size):
    """Each pattern read stays within a window, the line's leading key is
    read once within the head window, and each other key read within the
    margin before its match: two a match, at most as many matches as the two
    windows hold. The cost is flat in the line's length."""
    reads: list[int] = []
    keys: list[int] = []
    lead: list[int] = []
    monkeypatch.setattr(
        utils,
        "_TS_PATTERNS",
        [(name, _Recording(p, reads)) for name, p in utils._TS_PATTERNS],
    )
    for name in ("_EQ_KEY", "_COLON_KEY"):
        monkeypatch.setattr(utils, name, _Recording(getattr(utils, name), keys))
    monkeypatch.setattr(utils, "_LINE_KEY", _Recording(utils._LINE_KEY, lead))

    line = STATED[shape](size)

    assert extract_time_range_ts(line, allow_stated_dates=False) == (None,) * 3
    assert max(reads) <= WHOLE and 0 < max(keys) <= _COVERAGE_MATCH_MARGIN
    assert len(lead) == 1 and lead[0] <= WHOLE
    assert len(keys) <= 2 * (2 * WHOLE // len(START))


def test_a_timestamp_with_no_key_before_it_costs_no_key_read(monkeypatch):
    """Only a match with ``=`` or ``:``, or only blanks, in the 64 characters
    before it, once blanks and a value lead (an opener or a weekday) are
    stripped from their end, leads to a key regex (#3321)."""
    keys: list[int] = []
    for name in ("_EQ_KEY", "_COLON_KEY", "_LINE_KEY"):
        monkeypatch.setattr(utils, name, _Recording(getattr(utils, name), keys))
    line = f"{START} ERROR boom " + f"retry at {START} " * 50_000

    assert extract_time_range_ts(line, allow_stated_dates=False)[0] is not None
    assert keys == []


#: #3326's leads, each tested on the characters the key test already holds:
#: the stamp inside the head window after ``since `` repeats, and at the end.
LEADS = {
    "stamp in the head window": lambda n: "since " * 300
    + f"{START} "
    + "since " * (n // 6),
    "stamp at the line's end": lambda n: "since " * (n // 6) + START,
}


@pytest.mark.parametrize("shape", LEADS)
def test_a_stated_date_lead_reads_at_most_the_margin(monkeypatch, shape):
    """No pattern read past a window and no key read; the lead test runs, on
    at most the margin's characters."""
    reads: list[int] = []
    keys: list[int] = []
    leads: list[int] = []
    monkeypatch.setattr(
        utils,
        "_TS_PATTERNS",
        [(name, _Recording(p, reads)) for name, p in utils._TS_PATTERNS],
    )
    for name in ("_EQ_KEY", "_COLON_KEY", "_LINE_KEY"):
        monkeypatch.setattr(utils, name, _Recording(getattr(utils, name), keys))
    lead_test = utils._ends_in_stated_lead
    monkeypatch.setattr(
        utils,
        "_ends_in_stated_lead",
        lambda before, at: leads.append(len(before)) or lead_test(before, at),
    )

    line = LEADS[shape](180_000)

    assert extract_time_range_ts(line, allow_stated_dates=False) == (None,) * 3
    assert 0 < max(reads) <= WHOLE and keys == []
    assert leads and max(leads) <= _COVERAGE_MATCH_MARGIN


@pytest.mark.parametrize("unit", ["", "x", "1", "a: 1"])
def test_the_forwarded_read_grows_with_the_line_count(monkeypatch, unit):
    """#3349: every line is read, so the cap bounds the count. At N/4, N/2 and
    N characters the pattern reads are a fixed number a line, none past its
    line, and none on a line with no digit."""
    reads: list[int] = []
    monkeypatch.setattr(
        utils,
        "_TS_PATTERNS",
        [(name, _Recording(p, reads)) for name, p in utils._TS_PATTERNS],
    )
    lines = [size // (len(unit) + 1) for size in (CAP // 4, CAP // 2, CAP)]
    counts = []
    for n in lines:
        reads.clear()
        assert not utils.a_line_dates_the_content("\n".join([unit] * n))
        counts.append(len(reads))
        assert max(reads, default=0) <= len(unit)
    assert [c * lines[0] for c in counts] == [counts[0] * n for n in lines]
    assert (counts[0] > 0) is any(c.isdigit() for c in unit)


def test_a_line_past_the_cap_is_not_read(monkeypatch):
    reads: list[int] = []
    monkeypatch.setattr(
        utils,
        "_TS_PATTERNS",
        [(name, _Recording(p, reads)) for name, p in utils._TS_PATTERNS],
    )
    service = PreprocessingService(classifier=None, logs_extractor=None)
    line = STATED["a long line of key: labels"](180_000)

    assert not service.takes_a_caller_instant(
        line, PreprocessingResult.model_construct()
    )
    assert reads == []


@pytest.mark.parametrize("at", [0, 9, 10, 150, 199, 299])
def test_the_forwarded_read_reads_every_line_whole(at):
    """Head lines 0-9 and the last 100 of 300 are the scan's; any line, and a
    stamp past both windows of a line, dates the content (#3349)."""
    lines = ["notAfter=Dec  6 17:54:17 2026 GMT"] * 300
    lines[at] = f"{START} ERROR boom"
    assert utils.a_line_dates_the_content("\n".join(lines))
    lines[at] = f"{'x' * 3000} {START} ERROR {'y' * 3000}"
    assert utils.a_line_dates_the_content("\n".join(lines))
