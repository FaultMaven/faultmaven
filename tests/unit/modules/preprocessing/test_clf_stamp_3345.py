"""The Common Log Format stamp is a coverage time (#3345).

An Apache or nginx access log stamps each line ``[06/Dec/2026:17:54:17 +0000]``,
and HAProxy's raw output ``[06/Dec/2026:17:54:17.123]``. No ``_TS_PATTERNS``
entry read it, so such an upload read UNDATED. The ``clf`` pattern stands after
``syslog_bsd`` and before ``yymmdd``, so a byte count or a bare-integer URL
parameter on its line does not outrank it, and it yields to an ISO, ``healthapp``
or syslog stamp only when that stamp starts before it (design spec §2.7). Its
offset is applied on the observation path (``clf_zoned``); without one it is a
local time (``clf``).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from faultmaven.core.investigation.milestone_engine.milestone_inference import (
    _evidence_coverage,
)
from faultmaven.core.investigation.symptom_currency import (
    SymptomCurrency,
    assess_symptom_currency,
)
from faultmaven.modules.preprocessing.extractors.utils import extract_time_range_ts
from tests.case_builders import investigating_case
from tests.unit.core.investigation.test_coverage_end_recorded_3326 import _case, _row

pytestmark = [pytest.mark.unit]

A, B = "2026-12-06 17:54:17", "2026-12-06 17:55:17"
NONE = (None, None, None)
GET = '"GET / HTTP/1.1" 200 612'


def _access(stamp_a: str, stamp_b: str, tail: str = GET) -> str:
    return f"10.0.0.1 - - [{stamp_a}] {GET}\n10.0.0.2 - - [{stamp_b}] {tail}"


HAPROXY = "10.0.1.2:33317 [06/Dec/2026:{}.123] fe be/s1 0/0/0/1/1 200 512"
S3_OWNER = "79a59df900b949e55d96a1e698fbacedfd6e09d98eacf8f8d5218e7cd47ef2be"
S3 = f"{S3_OWNER} bucket1 [06/Dec/2026:{{}} +0000] 192.0.2.3 - 3E57 REST.GET.OBJECT -"
UTC = ("06/Dec/2026:17:54:17 +0000", "06/Dec/2026:17:55:17 +0000")
KUBECTL = (
    "[pod/web-7d9f/nginx] 2026-12-06T17:5{}:17.123456789Z 10.0.0.1 - - [06/Dec/2026:17:00:00 +0000] "
    + GET
)
LONG = (
    "a" * 2200 + "[06/Dec/2026:17:54:17 +0000]" + "b" * 2200 + " 2026-12-06T17:55:17Z"
)

# fmt: off
#: (label, content, observation reading, default reading).
ROWS = [
    # Read at the stated offset; as written on the default path.
    ('apache combined +0000', _access('06/Dec/2026:17:54:17 +0000', '06/Dec/2026:17:55:17 +0000', '"GET /a HTTP/1.1" 502 0 "-" "curl/8"'), (A, B, 'clf_zoned'), (A, B, 'clf')),
    ('nginx -0800', _access('06/Dec/2026:09:54:17 -0800', '06/Dec/2026:09:55:17 -0800'), (A, B, 'clf_zoned'), ('2026-12-06 09:54:17', '2026-12-06 09:55:17', 'clf')),
    ('+0530', _access('06/Dec/2026:23:24:17 +0530', '06/Dec/2026:23:25:17 +0530'), (A, B, 'clf_zoned'), ('2026-12-06 23:24:17', '2026-12-06 23:25:17', 'clf')),
    ('fraction before the offset', _access('06/Dec/2026:18:54:17.123 +0100', '06/Dec/2026:18:55:17,5 +0100'), (A, B, 'clf_zoned'), ('2026-12-06 18:54:17', '2026-12-06 18:55:17', 'clf')),
    ('S3 server access', S3.format('17:54:17') + '\n' + S3.format('17:55:17'), (A, B, 'clf_zoned'), (A, B, 'clf')),
    ('line-start bracket', f'[06/Dec/2026:17:54:17 +0000] {GET}\n[06/Dec/2026:17:55:17 +0000] {GET}', (A, B, 'clf_zoned'), (A, B, 'clf')),
    ('time_local=', 'time_local=[06/Dec/2026:17:54:17 +0000] status=502\ntime_local=[06/Dec/2026:17:55:17 +0000] status=502', (A, B, 'clf_zoned'), (A, B, 'clf')),
    # No zone the grammar takes: a local time on both paths.
    ('raw haproxy', HAPROXY.format('17:54:17') + '\n' + HAPROXY.format('17:55:17'), (A, B, 'clf'), (A, B, 'clf')),
    ('+2400', f'10.0.0.1 - - [06/Dec/2026:17:54:17 +2400] {GET}', (A, None, 'clf'), (A, None, 'clf')),
    ('joined +0000', f'10.0.0.1 - - [06/Dec/2026:17:54:17+0000] {GET}', (A, None, 'clf'), (A, None, 'clf')),
    ('two spaces before the offset', f'10.0.0.1 - - [06/Dec/2026:17:54:17  +0000] {GET}', (A, None, 'clf'), (A, None, 'clf')),
    # Position: a number later on the line does not outrank the stamp.
    ('a 1 GiB body', _access('06/Dec/2026:17:54:17 +0000', '06/Dec/2026:17:55:17 +0000', '"GET /big.iso HTTP/1.1" 200 1073741824'), (A, B, 'clf_zoned'), (A, B, 'clf')),
    ('a cache-buster', _access('06/Dec/2026:17:54:17 +0000', '06/Dec/2026:17:55:17 +0000', '"GET /a.js?_=1765040000123 HTTP/1.1" 200 9'), (A, B, 'clf_zoned'), (A, B, 'clf')),
    # A higher-ranked stamp after the access-log stamp is not read.
    ('ISO stamp in the request', _access(*UTC, '"GET /x?since=2026-12-01T00:00:00Z HTTP/1.1" 200 9'), (A, B, 'clf_zoned'), (A, B, 'clf')),
    ('ISO space stamp in the referrer', _access(*UTC, '"GET / HTTP/1.1" 200 9 "https://status.example/?at=2026-12-01 00:00:00" "curl/8"'), (A, B, 'clf_zoned'), (A, B, 'clf')),
    ('syslog-shaped stamp in the agent', _access(*UTC, '"GET / HTTP/1.1" 200 9 "-" "probe/1 Dec  1 00:00:00"'), (A, B, 'clf_zoned'), (A, B, 'clf')),
    # The limit: a prefix stamp that starts before the access-log stamp is read, as on main.
    ('kubectl logs --prefix --timestamps', KUBECTL.format(4) + '\n' + KUBECTL.format(5), (A, B, 'iso8601_t_zoned'), (A, B, 'iso8601_t')),
    ('RFC 5424', '<134>1 2026-12-06T17:54:17Z lb1 haproxy 123 - - 10.0.1.2:33317 [06/Dec/2026:17:00:00.655] fe be/s1 0/0/0/1/1 200 512', (A, None, 'iso8601_t_zoned'), (A, None, 'iso8601_t')),
    ('haproxy through syslog', 'Dec  6 17:54:17 lb1 haproxy[123]: ' + HAPROXY.format('17:54:17'), ('12-06 17:54:17', None, 'syslog_bsd_noyear'), ('12-06 17:54:17', None, 'syslog_bsd_noyear')),
    ('nginx through syslog', f'Dec  6 17:54:17 web1 nginx: 10.0.0.1 - - [06/Dec/2026:17:54:17 +0000] {GET}', ('12-06 17:54:17', None, 'syslog_bsd_noyear'), ('12-06 17:54:17', None, 'syslog_bsd_noyear')),
    # A passed-over pattern does not stop an earlier prefix.
    ('BSD syslog prefix, ISO stamp in the request', 'Dec  6 17:54:17 web1 nginx: 10.0.0.1 - - [06/Dec/2026:17:00:00 +0000] "GET /x?since=2026-12-01T00:00:00Z HTTP/1.1" 200 9', ('12-06 17:54:17', None, 'syslog_bsd_noyear'), ('12-06 17:54:17', None, 'syslog_bsd_noyear')),
    ('ISO space prefix, ISO T stamp in the request', '2026-12-06 17:54:17 web1 10.0.0.1 - - [06/Dec/2026:17:00:00 +0000] "GET /x?since=2026-12-01T00:00:00Z HTTP/1.1" 200 9', (A, None, 'iso8601'), (A, None, 'iso8601')),
    ('syslog stamp at column 21, ISO stamp in the request', '<13>host web1 logged Dec  6 17:54:17 [06/Dec/2026:17:00:00 +0000] "GET /x?s=2026-12-01T00:00:00Z HTTP/1.1" 200 9', ('12-06 17:54:17', None, 'syslog_bsd_noyear'), ('12-06 17:54:17', None, 'syslog_bsd_noyear')),
    # Not a stamp.
    ('inside a path', 'GET path/06/Dec/2026:17:54:17 x', NONE, NONE),
    ('day 32', '[32/Dec/2026:17:54:17 +0000]', NONE, NONE),
    ('month Foo', '[06/Foo/2026:17:54:17 +0000]', NONE, NONE),
    ('30 February', '[30/Feb/2026:17:54:17 +0000]', NONE, NONE),
    ('year 1969', '[06/Dec/1969:17:54:17 +0000]', NONE, NONE),
    ('one-digit day', '[6/Dec/2026:17:54:17 +0000]', NONE, NONE),
    ('day 32, then an ISO stamp', '[32/Dec/2026:17:54:17 +0000] job ran at 2026-12-06T17:55:17Z', (B, None, 'iso8601_t_zoned'), (B, None, 'iso8601_t')),
    ('in the unread middle of a long line', LONG, (B, None, 'iso8601_t_zoned'), (B, None, 'iso8601_t')),
    # A stated date: refused where the span is an observation time.
    ('JSON when', '{"when":"06/Dec/2026:17:54:17 +0000"}', NONE, (A, None, 'clf')),
    ('JSON when, then time', '{"when":"06/Dec/2026:17:54:17 +0000","time":"2026-12-06T17:55:17Z"}', (B, None, 'iso8601_t_zoned'), (A, None, 'clf')),
    # Classes across a file: the end is named; a start of another class is dropped.
    ('clf +0100 head, ISO Z tail', '[06/Dec/2026:18:54:17 +0100] GET /\n2026-12-06T17:55:17Z done', (A, B, 'iso8601_t_zoned'), ('2026-12-06 18:54:17', B, 'clf')),
    ('clf zoned head, raw haproxy tail', f'[06/Dec/2026:17:54:17 +0000] GET /\n{HAPROXY.format("17:55:17")}', (None, B, 'clf'), (A, B, 'clf')),
]
# fmt: on


def _read(reading) -> tuple:
    start, end, source = reading
    form = "%m-%d %T" if source == "syslog_bsd_noyear" else "%F %T"
    return tuple(f"{t:{form}}" if t else None for t in (start, end)) + (source,)


@pytest.mark.parametrize(
    "content, observed, default", [r[1:] for r in ROWS], ids=[r[0] for r in ROWS]
)
def test_each_line_reads_on_both_paths(content, observed, default):
    assert _read(extract_time_range_ts(content, allow_stated_dates=False)) == observed
    assert _read(extract_time_range_ts(content)) == default


@pytest.mark.parametrize(
    "wall, currency",
    [("09:50:00", SymptomCurrency.CURRENT), ("07:00:00", SymptomCurrency.STALE)],
)
def test_an_access_log_symptom_row_is_dated_by_its_instant(wall, currency):
    """At ``-0800`` the instant is eight hours after the wall clock: read as
    written, the ten-minute-old row would be STALE, and as local, UNDATED."""
    recorded = datetime(2026, 12, 6, 18, 0, tzinfo=timezone.utc)
    extract = f'10.0.0.1 - - [06/Dec/2026:{wall} -0800] "GET /checkout HTTP/1.1" 502 0'
    case = investigating_case(case_id="case_000000003345")
    _, end, source = _evidence_coverage(case, None, extract)
    assert (end - datetime.fromisoformat(f"2026-12-06T{wall}+00:00"), source) == (
        timedelta(hours=8),
        "clf_zoned",
    )
    row = _row(end, source=source, recorded=recorded)
    assert assess_symptom_currency(_case(row), now=recorded) is currency
