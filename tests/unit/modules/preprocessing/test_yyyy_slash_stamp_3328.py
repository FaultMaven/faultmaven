"""The ``yyyy/mm/dd hh:mm:ss`` line stamp is a coverage time (#3328).

Go's ``log`` and nginx's error log stamp each line ``2026/12/06 17:54:17``. No
``_TS_PATTERNS`` entry read it, so such an upload read UNDATED. The new
``yyyy_slash_mmdd`` pattern is ranked last: it reads a line no other pattern
reads, and never a stamp inside a path or a word.
"""

from __future__ import annotations

import pytest

from faultmaven.core.investigation.coverage_trust import is_local, is_vouched
from faultmaven.modules.preprocessing.extractors.logs_extractor import (
    LogsAndErrorsExtractor,
)
from faultmaven.modules.preprocessing.extractors.metrics_extractor import (
    MetricsAndPerformanceExtractor,
)
from faultmaven.modules.preprocessing.extractors.utils import extract_time_range_ts

pytestmark = [pytest.mark.unit]

A, B = "2026-12-06 17:54:17", "2026-12-06 17:55:17"
NONE = (None, None, None)
NGINX_ERROR = (
    "2026/12/06 17:54:17 [error] 31#31: *1 upstream timed out\n"
    "2026/12/06 17:55:17 [error] 31#31: *2 connect() failed"
)

# fmt: off
#: (shape, content, the default reading, the observation-time reading).
ROWS = [
    ('nginx error', NGINX_ERROR, (A, B, 'yyyy_slash_mmdd'), (A, B, 'yyyy_slash_mmdd')),
    ('Go log', '2026/12/06 17:54:17 listening on :8080\n2026/12/06 17:55:17 http: TLS handshake error', (A, B, 'yyyy_slash_mmdd'), (A, B, 'yyyy_slash_mmdd')),
    ('mid-line ISO stamp', '2026/12/06 17:54:17 [error] 31#31: *1 at 2026-12-06T17:55:17Z', (B, None, 'iso8601_t_zoned'), (B, None, 'iso8601_t_zoned')),
    # A line-start `label: <stamp>` has unknown coverage on the observation path
    # (§2.7's tie-break), as for every other pattern: Go's log prefix included.
    ('Go log with a prefix', 'app: 2026/12/06 17:54:17 listening\napp: 2026/12/06 17:55:17 http: TLS handshake error', (A, B, 'yyyy_slash_mmdd'), NONE),
    ('Go zero time', '0001/01/01 00:00:00 boot', NONE, NONE),
    ('a path', '/archive/2026/12/06 17:54:17', NONE, NONE),
    ('a Windows path', 'C:\\x\\2026/12/06 17:54:17', NONE, NONE),
    ('stated expires=', 'expires=2027/03/06 00:00:00', ('2027-03-06 00:00:00', None, 'yyyy_slash_mmdd'), NONE),
]
# fmt: on


def _read(reading) -> tuple:
    start, end, source = reading
    return tuple(f"{t:%F %T}" if t else None for t in (start, end)) + (source,)


@pytest.mark.parametrize(
    "content, default, observed", [row[1:] for row in ROWS], ids=[r[0] for r in ROWS]
)
def test_each_shape_reads_on_both_paths(content, default, observed):
    assert _read(extract_time_range_ts(content)) == default
    assert _read(extract_time_range_ts(content, allow_stated_dates=False)) == observed


def test_the_stamp_is_a_local_time():
    """It states no zone: a wall clock, never vouched as an instant (#3341)."""
    source = extract_time_range_ts(NGINX_ERROR)[2]
    assert is_local(source) and not is_vouched(source)


def test_the_logs_extractor_displays_the_range():
    result = LogsAndErrorsExtractor().extract(NGINX_ERROR)
    assert result.file_meta["time_range"] == f"{A} to {B}"


def test_a_split_column_metrics_table_parses_its_points():
    """The date and the time are split by a space; joined, they read as one
    timestamp, so the row is a point and not an unnamed index column."""
    content = "time  rps  errors\n" + "".join(
        f"2026/11/13 22:{i:02d}:00  {900 - i}  {i % 3}\n" for i in range(10)
    )
    meta = MetricsAndPerformanceExtractor().extract(content).file_meta
    assert meta["format"] == "whitespace table"
    assert meta["total_data_points"] == 2 * 10
    assert meta["time_span"] == "2026/11/13 22:00:00 to 2026/11/13 22:09:00"
