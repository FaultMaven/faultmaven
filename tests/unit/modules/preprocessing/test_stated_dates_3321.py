"""A date the content states is not the time it was observed (#3321).

``main`` read the first timestamp anywhere in a line as that line's time, so a
certificate's ``notAfter=`` became the time a check ran, and a case read STALE.
The two callers that read the coverage span as an observation time pass
``allow_stated_dates=False``: a timestamp that is a named field's value whose
key is not in ``RECORD_TIME_KEYS`` gives its line no time. Where text cannot
tell a record time from a stated date, the time is not read (design spec
§2.7).

``ORACLE`` is the shape table ruled on #3321 (R1): each row's reading under the
rule and why, its losses named as losses.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from faultmaven.core.investigation.cause_assurance import _relief_span
from faultmaven.core.investigation.milestone_engine.milestone_inference import (
    _evidence_coverage,
)
from faultmaven.modules.case.contracts import (
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
)
from faultmaven.modules.preprocessing.extractors.utils import (
    RECORD_TIME_KEYS,
    extract_time_range_ts,
)
from tests.case_builders import investigating_case

pytestmark = [pytest.mark.unit]

A, B = "2026-12-06 17:54:17", "2026-12-06 17:55:17"
#: The issue's run-4 symptom extract: ``openssl x509 -noout -dates``.
VALIDITY = "notBefore=Sep  7 11:54:18 2026 GMT\nnotAfter=Dec  6 17:54:17 2026 GMT"

# fmt: off
#: (shape, content, expected (start, end, source) under the rule, reason).
ORACLE = [
    ('glog/klog', 'I1206 17:54:17.123456       1 controller.go:123] syncing\nE1206 17:55:01.000001       1 reflector.go:138] failed', (None, None, None), 'unread as on main: no pattern takes a klog stamp'),
    ('klog w/ ISO in msg', 'I1206 17:54:17.123456 1 cert.go:1] cert notAfter 2027-03-01T00:00:00Z\nI1206 17:55:17.1 1 x.go:1] ok', ('2027-03-01 00:00:00', None, 'iso8601_t'), 'residual: an unkeyed date in a message reads as on main'),
    ('nginx access', '127.0.0.1 - - [06/Dec/2026:17:54:17 +0000] "GET / HTTP/1.1" 200 612\n10.0.0.2 - - [06/Dec/2026:17:55:17 +0000] "GET /a HTTP/1.1" 502 0', (None, None, None), 'unread as on main: no pattern takes the access-log stamp'),
    ('nginx error', '2026/12/06 17:54:17 [error] 31#31: *1 upstream timed out\n2026/12/06 17:55:17 [error] 31#31: *2 connect() failed', (None, None, None), 'unread as on main: no pattern takes the Go yyyy/mm/dd stamp'),
    ('apache error', '[Sun Dec 06 17:54:17.123456 2026] [core:error] [pid 1] AH00124\n[Sun Dec 06 17:55:17.123456 2026] [core:error] [pid 1] AH00125', (A, B, 'syslog_bsd_noyear'), 'record stamp'),
    ('k8s events table', 'LAST SEEN   TYPE      REASON      OBJECT    MESSAGE\n3m12s       Warning   BackOff     pod/web   Back-off restarting failed container\n10s  Warning Unhealthy pod/web Readiness probe failed', (None, None, None), 'no timestamp'),
    ('k8s events yaml', '- lastTimestamp: "2026-12-06T17:54:17Z"\n  message: Back-off\n  eventTime: null\n  firstTimestamp: "2026-12-06T17:00:00Z"', (A, None, 'iso8601_t'), 'lastTimestamp after a YAML `- ` has no field boundary and reads as on main; firstTimestamp is a field, not a record time key: stated'),
    ('docker --timestamps', '2026-12-06T17:54:17.123456789Z starting\n2026-12-06T17:55:17.123456789Z listening', (A, B, 'iso8601_t'), 'record stamp'),
    ('docker compose prefix', 'web-1  | 2026-12-06 17:54:17,123 INFO started\nweb-1  | 2026-12-06 17:55:17,123 ERROR boom', (A, B, 'iso8601'), 'record stamp'),
    ('journalctl short-iso', '2026-12-06T17:54:17+0000 host sshd[1]: fail\n2026-12-06T17:55:17+0000 host sshd[1]: fail', (A, B, 'iso8601_t'), 'record stamp'),
    ('journalctl default', 'Dec 06 17:54:17 host sshd[1]: fail\nDec 06 17:55:17 host sshd[1]: fail', (A, B, 'syslog_bsd_noyear'), 'record stamp'),
    ('journalctl header', '-- Logs begin at Mon 2026-11-02 08:00:00 UTC, end at Sun 2026-12-06 17:55:17 UTC. --\nDec 06 17:54:17 host sshd[1]: fail\nDec 06 17:55:17 host sshd[1]: fail', ('2026-11-02 08:00:00', B, 'iso8601'), "residual: the header's unkeyed dates read as on main"),
    ('python logging', '2026-12-06 17:54:17,123 - app - ERROR - boom\n2026-12-06 17:55:17,123 - app - ERROR - boom', (A, B, 'iso8601'), 'record stamp'),
    ('python LEVEL first', 'ERROR 2026-12-06 17:54:17,123 app boom\nINFO 2026-12-06 17:55:17,123 app ok', (A, B, 'iso8601'), 'record stamp'),
    ('LEVEL:/[LEVEL] first', '[ERROR] 2026-12-06 17:54:17 boom\n[INFO] 2026-12-06 17:55:17 ok', (A, B, 'iso8601'), 'record stamp'),
    ('level= first logfmt', 'level=error ts=2026-12-06T17:54:17Z msg=x\nlevel=info ts=2026-12-06T17:55:17Z msg=y', (A, B, 'iso8601_t'), 'record time key ts='),
    ('logfmt time=', 'level=error time="2026-12-06T17:54:17Z" msg=x\nlevel=info time="2026-12-06T17:55:17Z" msg=y', (A, B, 'iso8601_t'), 'record time key time='),
    ('logfmt t=', 'level=error t=2026-12-06T17:54:17Z msg=x\nlevel=info t=2026-12-06T17:55:17Z msg=y', (A, B, 'iso8601_t'), 'record time key t='),
    ('hostname prefix', 'web01 2026-12-06 17:54:17 ERROR boom\nweb01 2026-12-06 17:55:17 ERROR boom', (A, B, 'iso8601'), 'record stamp'),
    ('kubectl --prefix', '[pod/web-7d9f/app] 2026-12-06T17:54:17Z ERROR boom\n[pod/web-7d9f/app] 2026-12-06T17:55:17Z ERROR boom', (A, B, 'iso8601_t'), 'record stamp'),
    ('stern', 'web-7d9f app 2026-12-06T17:54:17Z ERROR boom\nweb-7d9f app 2026-12-06T17:55:17Z ERROR boom', (A, B, 'iso8601_t'), 'record stamp'),
    ('grep file prefix', 'app.log:2026-12-06 17:54:17 ERROR boom\napp.log:2026-12-06 17:55:17 ERROR boom', (A, B, 'iso8601'), 'a key with `.` is a file name, not a field'),
    ('grep -n prefix', '118:2026-12-06 17:54:17 ERROR boom\n245:2026-12-06 17:55:17 ERROR boom', (A, B, 'iso8601'), 'record stamp'),
    ('CSV time col 2', 'id,time,status\n1,2026-12-06 17:54:17,500\n2,2026-12-06 17:55:17,500', (A, B, 'iso8601'), 'record stamp'),
    ('CSV time col 1', 'time,status\n2026-12-06 17:54:17,500\n2026-12-06 17:55:17,500', (A, B, 'iso8601'), 'record stamp'),
    ('TSV col 2', 'id\ttime\n1\t2026-12-06T17:54:17Z\n2\t2026-12-06T17:55:17Z', (A, B, 'iso8601_t'), 'record stamp'),
    ('JSON @timestamp 2nd', '{"level":"error","@timestamp":"2026-12-06T17:54:17Z","msg":"x"}\n{"level":"info","@timestamp":"2026-12-06T17:55:17Z"}', (A, B, 'iso8601_t'), 'record time key @timestamp'),
    ('JSON timestamp', '{"level":"error","timestamp":"2026-12-06T17:54:17Z"}\n{"level":"info","timestamp":"2026-12-06T17:55:17Z"}', (A, B, 'iso8601_t'), 'record time key timestamp'),
    ('JSON ts epoch float', '{"level":"error","ts":1796579657.123,"msg":"x"}\n{"level":"info","ts":1796579717.5}', (A, B, 'epoch_s'), 'record time key ts'),
    ('JSON ts epoch int', '{"level":"error","ts":1796579657,"msg":"x"}\n{"level":"info","ts":1796579717}', (A, B, 'epoch_s'), 'record time key ts'),
    ('JSON datetime', '{"l":"e","datetime":"2026-12-06 17:54:17"}\n{"l":"e","datetime":"2026-12-06 17:55:17"}', (A, B, 'iso8601'), 'record time key datetime'),
    ('JSON eventTime/asctime', '{"l":"e","asctime":"2026-12-06 17:54:17"}\n{"l":"e","eventTime":"2026-12-06T17:55:17Z"}', (A, B, 'iso8601'), 'record time keys asctime, eventTime'),
    ('JSON pretty', '{\n  "level": "error",\n  "time": "2026-12-06T17:54:17Z"\n}', (A, None, 'iso8601_t'), 'record time key time'),
    ('JSON start_time (stated)', '{"job":"x","start_time":"2026-12-01T00:00:00Z","expiry_time":"2027-01-01T00:00:00Z"}', (None, None, None), 'stated: start_time, expiry_time'),
    ('prompt then output', '$ kubectl logs web\n2026-12-06T17:54:17Z ERROR boom\n2026-12-06T17:55:17Z ERROR boom', (A, B, 'iso8601_t'), 'record stamp'),
    ('prompt w/ date', '[root@web01 ~]# date\nSun Dec  6 17:54:17 UTC 2026', (A, None, 'syslog_bsd_noyear'), 'residual: unkeyed `date` output reads as on main'),
    ('date -u ISO cmd', '$ date -u +%FT%TZ\n2026-12-06T17:54:17Z\n$ openssl x509 -noout -dates\nnotAfter=Dec  6 17:54:17 2026 GMT', (A, None, 'iso8601_t'), 'notAfter= is stated; the date output stays'),
    ('curl Date header', '< HTTP/1.1 502 Bad Gateway\n< Date: Sun, 06 Dec 2026 17:54:17 GMT\n< Server: nginx', (None, None, None), 'unread as on main'),
    ('HTTP Date header', 'HTTP/1.1 502 Bad Gateway\nDate: Sun, 06 Dec 2026 17:54:17 GMT\nExpires: Mon, 07 Dec 2026 17:54:17 GMT', (None, None, None), 'unread as on main'),
    ('java log4j', '2026-12-06 17:54:17.123 ERROR 1 --- [main] o.s.b.App : boom\n2026-12-06 17:55:17.123 ERROR 1 --- [main] o.s.b.App : boom', (A, B, 'iso8601'), 'record stamp'),
    ('log4j [thread] first', '[main] 2026-12-06 17:54:17,123 ERROR App - boom\n[main] 2026-12-06 17:55:17,123 ERROR App - boom', (A, B, 'iso8601'), 'record stamp'),
    ('postgres', '2026-12-06 17:54:17.123 UTC [77] LOG:  checkpoint\n2026-12-06 17:55:17.123 UTC [77] FATAL:  x', (A, B, 'iso8601'), 'record stamp'),
    ('spark', '26/12/06 17:54:17 INFO Executor: x\n26/12/06 17:55:17 INFO Executor: y', (A, B, 'yy_slash_mmdd'), 'record stamp'),
    ('dmesg -T', '[Sun Dec  6 17:54:17 2026] oom-kill\n[Sun Dec  6 17:55:17 2026] oom-kill', (A, B, 'syslog_bsd'), 'record stamp'),
    ('syslog pri', '<34>Dec  6 17:54:17 host su: fail\n<34>Dec  6 17:55:17 host su: fail', (A, B, 'syslog_bsd_noyear'), 'record stamp'),
    ('rfc5424', '<34>1 2026-12-06T17:54:17.003Z host su - ID47 - msg\n<34>1 2026-12-06T17:55:17.003Z host su - ID47 - msg', (A, B, 'iso8601_t'), 'record stamp'),
    ('markdown quote', '> 2026-12-06 17:54:17 ERROR boom\n> 2026-12-06 17:55:17 ERROR boom', (A, B, 'iso8601'), 'record stamp'),
    ('bullet', '- 2026-12-06 17:54:17 ERROR boom\n* 2026-12-06 17:55:17 ERROR boom', (A, B, 'iso8601'), 'record stamp'),
    ('line-numbered', '  12  2026-12-06 17:54:17 ERROR boom\n  13  2026-12-06 17:55:17 ERROR boom', (A, B, 'iso8601'), 'record stamp'),
    ('pipe table', '| 2026-12-06 17:54:17 | ERROR | boom |\n| 2026-12-06 17:55:17 | ERROR | boom |', (A, B, 'iso8601'), 'record stamp'),
    ('acme.sh', "[Sun Dec  6 17:54:17 UTC 2026] Renew: 'example.net'\n[Sun Dec  6 17:55:17 UTC 2026] Error add txt", (A, B, 'syslog_bsd_noyear'), 'record stamp'),
    ('certbot', '2026-12-06 17:54:17,123:DEBUG:certbot._internal.main:certbot version\n2026-12-06 17:55:17,123:ERROR:x', (A, B, 'iso8601'), 'record stamp'),
    ('ANSI colour', '\x1b[31m2026-12-06 17:54:17 ERROR boom\x1b[0m\n\x1b[31m2026-12-06 17:55:17 ERROR\x1b[0m', (A, B, 'iso8601'), 'record stamp'),
    ('BOM', '\ufeff2026-12-06 17:54:17 ERROR boom\n2026-12-06 17:55:17 ERROR boom', (A, B, 'iso8601'), 'record stamp'),
    ('cloudwatch', '1796579657000 2026-12-06T17:54:17.000Z ERROR x', (A, None, 'iso8601_t'), 'record stamp'),
    ('aws cli logs', '2026-12-06T17:54:17.000Z\tSTART RequestId: x\n2026-12-06T17:55:17.000Z\tEND', (A, B, 'iso8601_t'), 'record stamp'),
    ('loki/logcli', '2026-12-06T17:54:17Z {app="web"} level=error msg=x', (A, None, 'iso8601_t'), 'record stamp'),
    ('k8s CRI file', '2026-12-06T17:54:17.123456789Z stderr F boom', (A, None, 'iso8601_t'), 'record stamp'),
    ('prose leading (stated)', '2026-12-06 17:54:17 is when the certificate expires.', (A, None, 'iso8601'), 'residual: an unkeyed leading date reads as on main'),
    ('date: stated key', 'expiry date: 2027-01-01T00:00:00Z', (None, None, None), 'stated: expiry date'),
    ('Date: git log', 'commit abc\nAuthor: x\nDate:   Sun Dec 6 17:54:17 2026 +0000', (None, None, None), 'stated: date is not a record time key'),
    ('cert Validity leading', 'Validity\n    Not Before: Sep  7 11:54:18 2026 GMT\n    Not After : Dec  6 17:54:17 2026 GMT', (None, None, None), "stated: Not Before, Not After (#3321's own shape)"),
    ('ls -l', '-rw-r--r-- 1 root root 12 Dec  6 17:54:17 2026 cert.pem', (A, None, 'syslog_bsd'), 'residual: an unkeyed column reads as on main'),
    ('kubectl get -o yaml creationTimestamp', 'metadata:\n  creationTimestamp: "2026-10-01T00:00:00Z"\n  name: web', (None, None, None), 'stated: creationTimestamp'),
    ('user said', 'The site went down at 2026-12-06 17:54:17 and is still down.', (A, None, 'iso8601'), 'residual: prose reads as on main'),
    ('last login', 'Last login: Sun Dec  6 17:54:17 2026 from 10.0.0.1\n$ systemctl status nginx', (None, None, None), 'stated: Last login'),
    ('journal ts= in msg', 'level=info msg="cert renew" next_ts=2027-01-01T00:00:00Z', (None, None, None), 'stated: next_ts'),
    ('update-time key suffix', 'last-update-time: 2026-12-01T00:00:00Z', (None, None, None), 'stated: last-update-time'),
    ('time: stated (systemd Local time)', '               Local time: Sun 2026-12-06 17:54:17 UTC', (A, None, 'iso8601'), 'the weekday stands between key and stamp: read as on main (a clock reading)'),
    ('timedatectl', 'Universal time: Sun 2026-12-06 17:54:17 UTC', (A, None, 'iso8601'), 'the weekday stands between key and stamp: read as on main (a clock reading)'),
    ('elapsed time key', 'Start time: 2026-12-01 00:00:00\nEnd time: 2026-12-01 00:05:00', (None, None, None), 'stated: Start time, End time'),
    ('prom text', 'process_start_time_seconds 1796579657\ncert_expiry_timestamp 1899999999', (A, '2030-03-17 17:46:39', 'epoch_s'), 'residual: unkeyed metric values read as on main'),
    ('INFO: <ts>', 'INFO: 2026-12-06 17:54:17 started', (None, None, None), 'loss (tie-break): a line-start label cannot be told from a field'),
    ('ERROR: <ts>', 'ERROR: 2026-12-06 17:54:17,123 app failed', (None, None, None), 'loss (tie-break): a line-start label cannot be told from a field'),
    ('web01 app: <ts>', 'web01 app: 2026-12-06 17:54:17 ERROR boom', (None, None, None), 'loss (tie-break): a line-start label cannot be told from a field'),
    ('stdout: <ts>', 'stdout: 2026-12-06T17:54:17Z boom', (None, None, None), 'loss (tie-break): a line-start label cannot be told from a field'),
    ('app | INFO: <ts>', 'app | INFO: 2026-12-06 17:54:17 x', (None, None, None), 'loss (tie-break): a line-start label cannot be told from a field'),
    ('JSON eventTime', '{"eventTime":"2026-12-06T17:54:17Z","msg":"x"}', (A, None, 'iso8601_t'), 'record time key eventTime'),
    ('JSON event_time', '{"event_time":"2026-12-06T17:54:17Z","msg":"x"}', (A, None, 'iso8601_t'), 'record time key event_time'),
    ('JSON @t', '{"@t":"2026-12-06T17:54:17Z","@m":"x"}', (A, None, 'iso8601_t'), 'record time key @t'),
    ('JSON time_local', '{"time_local":"2026-12-06T17:54:17Z","status":502}', (A, None, 'iso8601_t'), 'record time key time_local'),
    ('JSON date', '{"date":"2026-12-06T17:54:17Z","level":"error"}', (None, None, None), 'loss: date is not a record time key'),
    ('eventtime=<epoch>', 'eventtime=1794390967 logid=1', ('2026-11-11 09:56:07', None, 'epoch_s'), 'record time key eventtime'),
    ('Local time: weekday ISO', 'Local time: Sun 2026-12-06 17:54:17 UTC', (A, None, 'iso8601'), 'decided: the weekday stands between key and stamp, read as on main (a clock reading)'),
    ('Local time: syslog form', 'Local time: Tue Dec 01 07:48:55 2026', (None, None, None), "decided: the stamp is the key's value, not read (a clock reading lost under the tie-break)"),
    ('record stamp, then notAfter=', '2026-12-06 17:54:17 INFO cert notAfter=2027-03-06T00:00:00Z', (A, None, 'iso8601'), 'the record stamp, never the stated 2027'),
    ('record stamp, then expires:', '2026-12-06 17:54:17 INFO renewed; expires: 2027-03-06T00:00:00Z', (A, None, 'iso8601'), 'the record stamp, never the stated 2027'),
    ('record stamp, then Not After:', '2026-12-06 17:54:17,123:ERROR:certbot: Not After: 2027-03-06 17:54:17', (A, None, 'iso8601'), 'the record stamp'),
    ('syslog line, then Not After :', 'Dec  6 17:54:17 host certbot: Not After : 2027-03-06 17:54:17', ('2027-03-06 17:54:17', None, 'iso8601'), 'residual: `prog: ` is no field boundary, so the label run is no key; reads as on main'),
    ('notAfter= on the last line', '2026-12-06 17:54:17 INFO x\n2026-12-06 17:55:17 INFO cert notAfter=2027-03-06T00:00:00Z', (A, B, 'iso8601'), 'the end is the last record stamp'),
]
# fmt: on


def _read(ts: datetime | None, source: str | None) -> str | None:
    """``ts`` as the table writes it; a yearless stamp's year is the clock's,
    so it is left out."""
    if ts is None:
        return None
    return f"{ts:%m-%d %H:%M:%S}" if source == "syslog_bsd_noyear" else f"{ts:%F %T}"


@pytest.mark.parametrize(
    "content, expected", [row[1:3] for row in ORACLE], ids=[row[0] for row in ORACLE]
)
def test_the_coverage_reading_of_each_shape(content, expected):
    start, end, source = extract_time_range_ts(content, allow_stated_dates=False)

    noyear = expected[2] == "syslog_bsd_noyear"
    want = tuple(t[5:] if noyear and t else t for t in expected[:2])
    assert (_read(start, source), _read(end, source), source) == (*want, expected[2])


@pytest.mark.parametrize("key", sorted(RECORD_TIME_KEYS))
@pytest.mark.parametrize("shape", ['{{"{}":"{}Z"}}', "{}={}Z", "{}: {}Z"])
def test_a_record_time_key_is_read_in_any_case(key, shape):
    for spelled in (key, key.upper()):
        line = shape.format(spelled, "2026-12-06T17:54:17")
        assert extract_time_range_ts(line, allow_stated_dates=False)[0] is not None


def test_only_the_coverage_callers_pass_over_stated_dates():
    """The logs extractor's display range keeps ``main``'s reading."""
    assert extract_time_range_ts(VALIDITY)[1] == datetime(
        2026, 12, 6, 17, 54, 17, tzinfo=timezone.utc
    )
    assert extract_time_range_ts(VALIDITY, allow_stated_dates=False) == (None,) * 3


def _row(category, coverage, collected_at=None) -> Evidence:
    start, end, source = coverage
    return Evidence(
        summary="s",
        category=category,
        source_type=EvidenceSourceType.LOGS,
        source_file_id="file_0123456789ab",
        primary_purpose="p",
        collected_by="u",
        collected_at_turn=1,
        collected_at=collected_at,
        coverage_start_ts=start,
        coverage_end_ts=end,
        coverage_source=source,
    )


def test_a_relief_row_with_a_leading_stamped_extract_keeps_its_span():
    extract = (
        "2026-12-06 17:00:00 INFO healthy; cert notAfter=2027-03-06T00:00:00Z\n"
        "2026-12-06 17:30:00 INFO healthy; expires: 2027-03-06T00:00:00Z"
    )
    case = investigating_case(case_id="case_000000003321")
    coverage = _evidence_coverage(case, None, extract)
    row = _row(
        EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE,
        coverage,
        collected_at=datetime(2026, 12, 6, 18, 0, tzinfo=timezone.utc),
    )

    assert _relief_span(row) == timedelta(minutes=30)
