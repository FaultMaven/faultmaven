"""The logs extractor reads a klog log (#3422).

Kubernetes components and controller-runtime operators log in klog's format:
``E1213 16:15:03.568834       1 controller.go:167] "msg" key="value"``. The
level is the line's first letter, the stamp ``MMDD hh:mm:ss.uuuuuu`` has no
year and no zone, and ``file:line]`` is the source location that logged it.
The extractor read none of that: every line was its own template, the time
range came from whatever ISO stamp the content held, a level letter was not a
severity, and ``controller.go:167`` counted as a host and port.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from faultmaven.core.investigation.coverage_trust import (
    is_inferred,
    is_local,
    is_vouched,
)
from faultmaven.modules.preprocessing.extractors import utils
from faultmaven.modules.preprocessing.extractors.logs_extractor import (
    LogsAndErrorsExtractor,
    _normalize_template,
)
from faultmaven.modules.preprocessing.extractors.utils import (
    _extract_timestamp_with_source,
    _invent_year,
    extract_time_range,
    extract_time_range_ts,
    has_yearless_timestamps,
)

pytestmark = [pytest.mark.unit]

PAD = "       1"


def _klog(level: str, stamp: str, msg: str, where: str = "controller.go:167") -> str:
    return f"{level}{stamp}{PAD} {where}] {msg}"


ERR = _klog(
    "E",
    "1213 16:15:03.568834",
    '"re-queuing item due to error processing" err="Failed to initialize Vault'
    ' client: error logging in to vault-0.vault:8200"',
)


def _invented(month: int, day: int, hh: int, mm: int, ss: int) -> datetime:
    """The year the parser invents: this year, or the last when the wall clock
    would be ahead of every zone's (UTC+14) by more than five minutes."""
    ceiling = datetime.now(tz=UTC) + timedelta(hours=14, minutes=5)
    dt = datetime(ceiling.year, month, day, hh, mm, ss, tzinfo=UTC)
    return dt.replace(year=ceiling.year - 1) if dt > ceiling else dt


# --- the stamp ---------------------------------------------------------------


def test_a_klog_header_reads_as_a_time_with_an_invented_year():
    assert _extract_timestamp_with_source(ERR) == (
        _invented(12, 13, 16, 15, 3),
        "klog_noyear",
    )


def test_a_stamp_in_the_message_is_not_the_lines_time():
    line = _klog("I", "1213 16:15:03.568834", 'cert notAfter="2026-12-14T02:05:49Z"')

    assert _extract_timestamp_with_source(line)[1] == "klog_noyear"


def test_behind_kubectl_timestamps_the_prefix_states_the_time():
    line = "2026-12-14T04:10:03.581251Z " + ERR

    assert _extract_timestamp_with_source(line)[1] == "iso8601_t"


@pytest.mark.parametrize(
    "line",
    [
        "E1213 16:15:03.568834       1 re-queuing item",  # no file:line]
        _klog("E", "1313 16:15:03.568834", "msg"),  # month 13
        _klog("E", "1232 16:15:03.568834", "msg"),  # day 32
        _klog("E", "1213 25:15:03.568834", "msg"),  # hour 25
        _klog("X", "1213 16:15:03.568834", "msg"),  # not a level letter
        "  " + ERR,  # not at the line's start
    ],
)
def test_a_near_klog_line_is_not_read_as_one(line):
    assert _extract_timestamp_with_source(line)[1] != "klog_noyear"


def test_klog_noyear_is_a_local_time_with_an_invented_year():
    assert is_inferred("klog_noyear") and is_local("klog_noyear")
    assert not is_vouched("klog_noyear")


# --- the time range ----------------------------------------------------------

KLOG = "\n".join(
    [
        ERR,
        _klog("I", "1213 18:00:00.000001", '"Syncing item" key="production/web"'),
        _klog("E", "1214 04:10:03.581251", '"re-queuing item" err="denied"'),
    ]
)


def test_a_klog_range_is_rendered_without_a_year():
    assert extract_time_range(KLOG) == {
        "Time range": "Dec 13 16:15:03 to Dec 14 04:10:03"
    }
    assert has_yearless_timestamps(KLOG) == (True, "E1213 16:15:03.568834")


@pytest.mark.parametrize(
    "tail",
    [
        _klog("E", "1214 04:10:03.581251", "msg"),
        "Dec 14 04:10:03 host app[1]: msg",
    ],
)
def test_no_span_joins_a_stated_year_to_an_invented_one(tail):
    # A `kubectl describe` head (an ISO creation stamp), then a log whose
    # stamps carry no year: a span between them would measure the guess.
    content = "Creation Timestamp:  2026-02-04T00:52:56Z\n" + tail

    first, last, source = extract_time_range_ts(content)

    assert first is None
    assert last == _invented(12, 14, 4, 10, 3)
    assert is_inferred(source)
    assert extract_time_range(content) == {
        "Time range": "until Dec 14 04:10:03 (start unknown)"
    }


def _k(h: int, m: int, sec: int, day: str = "1213") -> str:
    return _klog("I", f"{day} {h:02d}:{m:02d}:{sec:02d}.000000", f'"msg" n={sec}')


def _clf(m: int) -> str:
    return f'10.0.0.1 - - [13/Dec/2026:18:{m:02d}:00 +0000] "GET / HTTP/1.1" 200 12'


_FIELDS = [f"Field{i}: v" for i in range(10)]
_KLOG_1214 = [_k(4, 9, i, "1214") for i in range(10)]
INGRESS = "\n".join([_k(16, 0, i) for i in range(12)] + [_clf(m) for m in range(1, 30)])
SYSLOG_TO_EXPIRY = [
    "Dec 14 01:00:00 host app[1]: tick",
    "Dec 14 02:00:00 host app[1]: cert notBefore=2026-01-01T00:00:00Z",
    "Dec 14 03:00:00 host app[1]: tick",
    "notAfter=Mar  6 00:00:00 2027 GMT",
]

#: Content whose first and last times differ in year class displays its end
#: only: nothing is searched for another pairing (#3422). Each shape is one a
#: search paired wrongly or one where it found the span; both are given up.
MISMATCHED = {
    "describe, two ISO stamps, above klog": (
        "\n".join(
            ["Name: x", "Creation Timestamp:  2026-02-04T00:52:56Z", *_FIELDS]
            + ["  Last Transition Time:  2026-12-13T10:00:00Z", *_KLOG_1214]
        ),
        "until Dec 14 04:09:09 (start unknown)",
    ),
    "describe, one ISO stamp, above klog": (
        "\n".join(["Name: x", "Creation Timestamp:  2026-02-04T00:52:56Z", *_FIELDS])
        + "\n"
        + "\n".join(_KLOG_1214),
        "until Dec 14 04:09:09 (start unknown)",
    ),
    "short describe, klog inside the head": (
        "\n".join(["Name: x", "Creation Timestamp:  2026-02-04T00:52:56Z", "x: y"])
        + "\n"
        + "\n".join(_KLOG_1214),
        "until Dec 14 04:09:09 (start unknown)",
    ),
    "ingress: 12 klog startup lines, then access lines": (
        INGRESS,
        "until 2026-12-13 18:29:00 (start unknown)",
    ),
    "ingress: 1 klog startup line, then access lines": (
        "\n".join([_k(16, 0, 0)] + [_clf(m) for m in range(1, 30)]),
        "until 2026-12-13 18:29:00 (start unknown)",
    ),
    "year-less log, a date in a message, a stated expiry last": (
        "\n".join(SYSLOG_TO_EXPIRY),
        "until 2027-03-06 00:00:00 (start unknown)",
    ),
    "year-less log, a stated expiry last": (
        "\n".join(SYSLOG_TO_EXPIRY[:1] + SYSLOG_TO_EXPIRY[2:]),
        "until 2027-03-06 00:00:00 (start unknown)",
    ),
}


@pytest.mark.parametrize("content, shown", MISMATCHED.values(), ids=MISMATCHED.keys())
def test_mismatched_year_classes_display_the_end_alone(content, shown):
    first, last, source = extract_time_range_ts(content)
    _, end_source = _extract_timestamp_with_source(content.rsplit("\n", 1)[-1])

    assert extract_time_range(content) == {"Time range": shown}
    assert (first, source) == (None, end_source)
    assert last is not None


@pytest.mark.parametrize(
    "content, shown",
    [
        (
            "\n".join(_k(16, 0, i) for i in range(12)),
            "Dec 13 16:00:00 to Dec 13 16:00:11",
        ),
        (INGRESS + "\n" + _k(18, 30, 0), "Dec 13 16:00:00 to Dec 13 18:30:00"),
    ],
    ids=["klog only", "ingress ending on a klog line"],
)
def test_one_year_class_at_both_ends_spans(content, shown):
    assert extract_time_range(content) == {"Time range": shown}


def test_the_observation_path_keeps_3341s_rule():
    """Observation still drops a start of another class (#3341): a klog head
    above access lines persists the end alone."""
    first, last, source = extract_time_range_ts(INGRESS, allow_stated_dates=False)

    assert (first, last.minute, source) == (None, 29, "clf_zoned")


def test_a_lone_bound_is_displayed_as_a_bound():
    assert extract_time_range("2026-12-14T04:10:03Z start") == {
        "Time range": "from 2026-12-14 04:10:03 (end unknown)"
    }


def _errors_at(minutes: range) -> list[str]:
    return [ERR.replace("1213 16:15:03", f"1214 03:{m:02d}:03") for m in minutes]


def test_a_lone_end_gives_the_summary_no_duration_and_no_rate():
    errors = _errors_at(range(60))  # at least MIN_RATE_EVENT_COUNT
    describe = ["Name: x", "Creation Timestamp:  2026-02-04T00:52:56Z", *_FIELDS]
    describe.append("  Last Transition Time:  2026-12-13T10:00:00Z")

    alone = LogsAndErrorsExtractor().extract("\n".join(errors)).file_extract
    mixed = LogsAndErrorsExtractor().extract("\n".join(describe + errors))

    # Positive control: the klog lines alone carry both.
    assert "duration" in alone and "events/" in alone
    assert mixed.file_meta["time_range"] == "until Dec 14 03:59:03 (start unknown)"
    assert "Log time range: until Dec 14 03:59:03 (start unknown)." in (
        mixed.file_extract
    )
    assert "duration" not in mixed.file_extract
    assert "events/" not in mixed.file_extract


# --- the invented year, on a fixed clock -------------------------------------


@pytest.fixture
def clock(monkeypatch):
    def at(*parts):
        fixed = datetime(*parts, tzinfo=UTC)

        class Fixed(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed

        monkeypatch.setattr(utils, "datetime", Fixed)

    return at


def test_a_host_east_of_utc_keeps_this_year(clock):
    clock(2026, 12, 14, 4, 0)  # 13:00 at UTC+9

    assert _invent_year(12, 14, 13, 0, 0).year == 2026
    assert _extract_timestamp_with_source(ERR.replace("1213 16:15", "1214 13:00"))[
        0
    ] == datetime(2026, 12, 14, 13, 0, 3, tzinfo=UTC)


def test_a_clock_minutes_fast_east_of_utc_keeps_this_year(clock):
    clock(2026, 12, 14, 4, 0)

    assert _invent_year(12, 14, 18, 4, 59).year == 2026  # +14 h, 4:59 fast


def test_a_stamp_ahead_of_every_zone_is_last_year(clock):
    clock(2026, 12, 14, 4, 0)

    assert _invent_year(12, 14, 18, 5, 1).year == 2025


def test_february_29_goes_to_the_latest_leap_year(clock):
    clock(2027, 3, 1, 0, 0)

    assert _invent_year(2, 29, 12, 0, 0) == datetime(2024, 2, 29, 12, tzinfo=UTC)
    with pytest.raises(ValueError):
        _invent_year(2, 30, 12, 0, 0)


def test_a_span_of_one_year_class_is_joined_as_before():
    content = "2026-02-04T00:52:56Z a\n2026-02-05T00:00:00Z b"

    first, last, source = extract_time_range_ts(content)

    assert (first.day, last.day, source) == (4, 5, "iso8601_t")


# --- the extractor -----------------------------------------------------------


def _errors(lines: list[str]) -> list[tuple[int, str]]:
    found = LogsAndErrorsExtractor()._find_all_errors_with_severity(lines)
    return [(e["line_idx"], e["keyword"]) for e in found]


def test_the_level_letter_is_the_lines_severity():
    lines = [
        _klog("I", "1213 16:00:00.000001", '"retrying" err="error logging in"'),
        _klog("E", "1213 16:00:01.000001", '"Failed to watch" reason="denied"'),
        _klog("W", "1213 16:00:02.000001", '"slow sync"'),
        _klog("F", "1213 16:00:03.000001", '"cannot start"'),
    ]

    assert _errors(lines) == [(1, "ERROR"), (2, "WARN"), (3, "FATAL")]


def test_lines_differing_only_in_stamp_and_thread_share_a_template():
    a = _klog("E", "1213 16:15:03.568834", '"re-queuing item"')
    b = 'E1214 04:10:03.581251   42 controller.go:167] "re-queuing item"'

    assert _normalize_template(a) == _normalize_template(b)
    assert _normalize_template(a) == 'E controller.go:167] "re-queuing item"'


def test_the_source_location_is_not_a_port():
    result = LogsAndErrorsExtractor().extract(KLOG)

    assert "8200: " in result.search_map
    assert "167: " not in result.search_map


def test_a_klog_log_is_one_template_with_its_range_and_severities():
    result = LogsAndErrorsExtractor().extract(KLOG)

    assert result.file_meta["severity"] == {"ERROR": 2}
    assert result.file_meta["time_range"] == "Dec 13 16:15:03 to Dec 14 04:10:03"
    assert "have no year" in result.file_extract
