"""A date the content states is not the time it was observed (#3321).

``main`` read the first timestamp anywhere in a line as that line's time, so a
certificate's ``notAfter=`` became the time a check ran, and a case read STALE.
The two callers that read the coverage span as an observation time pass
``allow_stated_dates=False``: a timestamp directly after a recognised key not
in ``RECORD_TIME_KEYS``, or after a ``STATED_DATE_LEADS`` entry (#3326), gives
its line no time. Where text cannot tell a record time from a stated date, the
time is not read; the forms not recognised are residual rows (design spec §2.7).

``ORACLE`` is the shape table ruled on #3321 (R1): each row's reading under the
rule and why, its losses named as losses. It owns shapes: multi-line content,
both ends, the source. One real format per line is
``test_stated_date_oracle_3326.py``'s.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from faultmaven.core.investigation.cause_assurance import _relief_span
from faultmaven.core.investigation.milestone_engine.milestone_inference import (
    _evidence_coverage,
)
from faultmaven.core.investigation.symptom_currency import (
    SymptomCurrency,
    assess_symptom_currency,
)
from faultmaven.modules.case.contracts import (
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
)
from faultmaven.modules.preprocessing.extractors.logs_extractor import (
    LogsAndErrorsExtractor,
)
from faultmaven.modules.preprocessing.extractors.utils import (
    RECORD_TIME_KEYS,
    extract_time_range_ts,
)
from tests.case_builders import investigating_case
from tests.unit.core.investigation.test_coverage_end_recorded_3326 import _case

pytestmark = [pytest.mark.unit]

A, B = "2026-12-06 17:54:17", "2026-12-06 17:55:17"

# fmt: off
#: (shape, content, expected (start, end, source) under the rule, reason).
ORACLE = [
    ('glog/klog', 'I1206 17:54:17.123456       1 controller.go:123] syncing\nE1206 17:55:01.000001       1 reflector.go:138] failed', (A, '2026-12-06 17:55:01', 'klog_noyear'), 'klog header, year invented (#3422)'),
    ('klog w/ ISO in msg', 'I1206 17:54:17.123456 1 cert.go:1] cert notAfter 2027-03-01T00:00:00Z\nI1206 17:55:17.1 1 x.go:1] ok', (A, None, 'klog_noyear'), 'the klog header is the line time, not the stated notAfter (#3326); a header with one fractional digit is not klog (#3422)'),
    ('nginx access', '127.0.0.1 - - [06/Dec/2026:17:54:17 +0000] "GET / HTTP/1.1" 200 612\n10.0.0.2 - - [06/Dec/2026:17:55:17 +0000] "GET /a HTTP/1.1" 502 0', (A, B, 'clf_zoned'), 'record stamp (#3345)'),
    ('nginx error', '2026/12/06 17:54:17 [error] 31#31: *1 upstream timed out\n2026/12/06 17:55:17 [error] 31#31: *2 connect() failed', (A, B, 'yyyy_slash_mmdd'), 'record stamp (#3328)'),
    ('apache error', '[Sun Dec 06 17:54:17.123456 2026] [core:error] [pid 1] AH00124\n[Sun Dec 06 17:55:17.123456 2026] [core:error] [pid 1] AH00125', (A, B, 'syslog_bsd_noyear'), 'record stamp'),
    ('k8s events table', 'LAST SEEN   TYPE      REASON      OBJECT    MESSAGE\n3m12s       Warning   BackOff     pod/web   Back-off restarting failed container\n10s  Warning Unhealthy pod/web Readiness probe failed', (None, None, None), 'no timestamp'),
    ('k8s events yaml', '- lastTimestamp: "2026-12-06T17:54:17Z"\n  message: Back-off\n  eventTime: null\n  firstTimestamp: "2026-12-06T17:00:00Z"', (None, None, None), 'stated: lastTimestamp after a YAML `- `, firstTimestamp; neither is a record time key'),
    ('docker --timestamps', '2026-12-06T17:54:17.123456789Z starting\n2026-12-06T17:55:17.123456789Z listening', (A, B, 'iso8601_t_zoned'), 'record stamp'),
    ('docker compose prefix', 'web-1  | 2026-12-06 17:54:17,123 INFO started\nweb-1  | 2026-12-06 17:55:17,123 ERROR boom', (A, B, 'iso8601'), 'record stamp'),
    ('journalctl short-iso', '2026-12-06T17:54:17+0000 host sshd[1]: fail\n2026-12-06T17:55:17+0000 host sshd[1]: fail', (A, B, 'iso8601_t_zoned'), 'record stamp'),
    ('journalctl default', 'Dec 06 17:54:17 host sshd[1]: fail\nDec 06 17:55:17 host sshd[1]: fail', (A, B, 'syslog_bsd_noyear'), 'record stamp'),
    ('journalctl header', '-- Logs begin at Mon 2026-11-02 08:00:00 UTC, end at Sun 2026-12-06 17:55:17 UTC. --\nDec 06 17:54:17 host sshd[1]: fail\nDec 06 17:55:17 host sshd[1]: fail', (None, B, 'syslog_bsd_noyear'), "residual: the header's unkeyed dates read as on main; the end is year-less, so no start of another class pairs with it (#3341)"),
    ('python logging', '2026-12-06 17:54:17,123 - app - ERROR - boom\n2026-12-06 17:55:17,123 - app - ERROR - boom', (A, B, 'iso8601'), 'record stamp'),
    ('python LEVEL first', 'ERROR 2026-12-06 17:54:17,123 app boom\nINFO 2026-12-06 17:55:17,123 app ok', (A, B, 'iso8601'), 'record stamp'),
    ('LEVEL:/[LEVEL] first', '[ERROR] 2026-12-06 17:54:17 boom\n[INFO] 2026-12-06 17:55:17 ok', (A, B, 'iso8601'), 'record stamp'),
    ('level= first logfmt', 'level=error ts=2026-12-06T17:54:17Z msg=x\nlevel=info ts=2026-12-06T17:55:17Z msg=y', (A, B, 'iso8601_t_zoned'), 'record time key ts='),
    ('logfmt time=', 'level=error time="2026-12-06T17:54:17Z" msg=x\nlevel=info time="2026-12-06T17:55:17Z" msg=y', (A, B, 'iso8601_t_zoned'), 'record time key time='),
    ('logfmt t=', 'level=error t=2026-12-06T17:54:17Z msg=x\nlevel=info t=2026-12-06T17:55:17Z msg=y', (A, B, 'iso8601_t_zoned'), 'record time key t='),
    ('hostname prefix', 'web01 2026-12-06 17:54:17 ERROR boom\nweb01 2026-12-06 17:55:17 ERROR boom', (A, B, 'iso8601'), 'record stamp'),
    ('kubectl --prefix', '[pod/web-7d9f/app] 2026-12-06T17:54:17Z ERROR boom\n[pod/web-7d9f/app] 2026-12-06T17:55:17Z ERROR boom', (A, B, 'iso8601_t_zoned'), 'record stamp'),
    ('stern', 'web-7d9f app 2026-12-06T17:54:17Z ERROR boom\nweb-7d9f app 2026-12-06T17:55:17Z ERROR boom', (A, B, 'iso8601_t_zoned'), 'record stamp'),
    ('grep file prefix', 'app.log:2026-12-06 17:54:17 ERROR boom\napp.log:2026-12-06 17:55:17 ERROR boom', (A, B, 'iso8601'), 'a key with `.` is a file name, not a field'),
    ('grep -n prefix', '118:2026-12-06 17:54:17 ERROR boom\n245:2026-12-06 17:55:17 ERROR boom', (A, B, 'iso8601'), 'record stamp'),
    ('CSV time col 2', 'id,time,status\n1,2026-12-06 17:54:17,500\n2,2026-12-06 17:55:17,500', (A, B, 'iso8601'), 'record stamp'),
    ('CSV time col 1', 'time,status\n2026-12-06 17:54:17,500\n2026-12-06 17:55:17,500', (A, B, 'iso8601'), 'record stamp'),
    ('TSV col 2', 'id\ttime\n1\t2026-12-06T17:54:17Z\n2\t2026-12-06T17:55:17Z', (A, B, 'iso8601_t_zoned'), 'record stamp'),
    ('JSON @timestamp 2nd', '{"level":"error","@timestamp":"2026-12-06T17:54:17Z","msg":"x"}\n{"level":"info","@timestamp":"2026-12-06T17:55:17Z"}', (A, B, 'iso8601_t_zoned'), 'record time key @timestamp'),
    ('JSON timestamp', '{"level":"error","timestamp":"2026-12-06T17:54:17Z"}\n{"level":"info","timestamp":"2026-12-06T17:55:17Z"}', (A, B, 'iso8601_t_zoned'), 'record time key timestamp'),
    ('JSON ts epoch float', '{"level":"error","ts":1796579657.123,"msg":"x"}\n{"level":"info","ts":1796579717.5}', (A, B, 'epoch_s'), 'record time key ts'),
    ('JSON ts epoch int', '{"level":"error","ts":1796579657,"msg":"x"}\n{"level":"info","ts":1796579717}', (A, B, 'epoch_s'), 'record time key ts'),
    ('JSON datetime', '{"l":"e","datetime":"2026-12-06 17:54:17"}\n{"l":"e","datetime":"2026-12-06 17:55:17"}', (A, B, 'iso8601'), 'record time key datetime'),
    ('JSON eventTime/asctime', '{"l":"e","asctime":"2026-12-06 17:54:17"}\n{"l":"e","eventTime":"2026-12-06T17:55:17Z"}', (None, B, 'iso8601_t_zoned'), 'record time keys asctime, eventTime; a local start does not pair with a zoned end (#3341)'),
    ('JSON pretty', '{\n  "level": "error",\n  "time": "2026-12-06T17:54:17Z"\n}', (A, None, 'iso8601_t_zoned'), 'record time key time'),
    ('JSON start_time (stated)', '{"job":"x","start_time":"2026-12-01T00:00:00Z","expiry_time":"2027-01-01T00:00:00Z"}', (None, None, None), 'stated: start_time, expiry_time'),
    ('prompt then output', '$ kubectl logs web\n2026-12-06T17:54:17Z ERROR boom\n2026-12-06T17:55:17Z ERROR boom', (A, B, 'iso8601_t_zoned'), 'record stamp'),
    ('prompt w/ date', '[root@web01 ~]# date\nSun Dec  6 17:54:17 UTC 2026', (A, None, 'syslog_bsd_zoned'), 'residual: unkeyed `date` output reads as on main, its zone and year read (#3341)'),
    ('date -u ISO cmd', '$ date -u +%FT%TZ\n2026-12-06T17:54:17Z\n$ openssl x509 -noout -dates\nnotAfter=Dec  6 17:54:17 2026 GMT', (A, None, 'iso8601_t_zoned'), 'notAfter= is stated; the date output stays'),
    ('curl Date header', '< HTTP/1.1 502 Bad Gateway\n< Date: Sun, 06 Dec 2026 17:54:17 GMT\n< Server: nginx', (None, None, None), 'unread as on main'),
    ('HTTP Date header', 'HTTP/1.1 502 Bad Gateway\nDate: Sun, 06 Dec 2026 17:54:17 GMT\nExpires: Mon, 07 Dec 2026 17:54:17 GMT', (None, None, None), 'unread as on main'),
    ('java log4j', '2026-12-06 17:54:17.123 ERROR 1 --- [main] o.s.b.App : boom\n2026-12-06 17:55:17.123 ERROR 1 --- [main] o.s.b.App : boom', (A, B, 'iso8601'), 'record stamp'),
    ('log4j [thread] first', '[main] 2026-12-06 17:54:17,123 ERROR App - boom\n[main] 2026-12-06 17:55:17,123 ERROR App - boom', (A, B, 'iso8601'), 'record stamp'),
    ('postgres', '2026-12-06 17:54:17.123 UTC [77] LOG:  checkpoint\n2026-12-06 17:55:17.123 UTC [77] FATAL:  x', (A, B, 'iso8601_zoned'), 'record stamp'),
    ('spark', '26/12/06 17:54:17 INFO Executor: x\n26/12/06 17:55:17 INFO Executor: y', (A, B, 'yy_slash_mmdd'), 'record stamp'),
    ('dmesg -T', '[Sun Dec  6 17:54:17 2026] oom-kill\n[Sun Dec  6 17:55:17 2026] oom-kill', (A, B, 'syslog_bsd'), 'record stamp'),
    ('syslog pri', '<34>Dec  6 17:54:17 host su: fail\n<34>Dec  6 17:55:17 host su: fail', (A, B, 'syslog_bsd_noyear'), 'record stamp'),
    ('rfc5424', '<34>1 2026-12-06T17:54:17.003Z host su - ID47 - msg\n<34>1 2026-12-06T17:55:17.003Z host su - ID47 - msg', (A, B, 'iso8601_t_zoned'), 'record stamp'),
    ('markdown quote', '> 2026-12-06 17:54:17 ERROR boom\n> 2026-12-06 17:55:17 ERROR boom', (A, B, 'iso8601'), 'record stamp'),
    ('bullet', '- 2026-12-06 17:54:17 ERROR boom\n* 2026-12-06 17:55:17 ERROR boom', (A, B, 'iso8601'), 'record stamp'),
    ('line-numbered', '  12  2026-12-06 17:54:17 ERROR boom\n  13  2026-12-06 17:55:17 ERROR boom', (A, B, 'iso8601'), 'record stamp'),
    ('pipe table', '| 2026-12-06 17:54:17 | ERROR | boom |\n| 2026-12-06 17:55:17 | ERROR | boom |', (A, B, 'iso8601'), 'record stamp'),
    ('acme.sh', "[Sun Dec  6 17:54:17 UTC 2026] Renew: 'example.net'\n[Sun Dec  6 17:55:17 UTC 2026] Error add txt", (A, B, 'syslog_bsd_zoned'), 'record stamp, its zone and year read (#3341)'),
    ('certbot', '2026-12-06 17:54:17,123:DEBUG:certbot._internal.main:certbot version\n2026-12-06 17:55:17,123:ERROR:x', (A, B, 'iso8601'), 'record stamp'),
    ('ANSI colour', '\x1b[31m2026-12-06 17:54:17 ERROR boom\x1b[0m\n\x1b[31m2026-12-06 17:55:17 ERROR\x1b[0m', (A, B, 'iso8601'), 'record stamp'),
    ('BOM', '\ufeff2026-12-06 17:54:17 ERROR boom\n2026-12-06 17:55:17 ERROR boom', (A, B, 'iso8601'), 'record stamp'),
    ('cloudwatch', '1796579657000 2026-12-06T17:54:17.000Z ERROR x', (A, None, 'iso8601_t_zoned'), 'record stamp'),
    ('aws cli logs', '2026-12-06T17:54:17.000Z\tSTART RequestId: x\n2026-12-06T17:55:17.000Z\tEND', (A, B, 'iso8601_t_zoned'), 'record stamp'),
    ('loki/logcli', '2026-12-06T17:54:17Z {app="web"} level=error msg=x', (A, None, 'iso8601_t_zoned'), 'record stamp'),
    ('k8s CRI file', '2026-12-06T17:54:17.123456789Z stderr F boom', (A, None, 'iso8601_t_zoned'), 'record stamp'),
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
    ('timedatectl Local time', '               Local time: Sun 2026-12-06 17:54:17 UTC', (A, None, 'iso8601_zoned'), 'record time key Local time: a clock reading, indented and padded as timedatectl prints it'),
    ('timedatectl Universal time', 'Universal time: Sun 2026-12-06 17:54:17 UTC', (A, None, 'iso8601_zoned'), 'record time key Universal time'),
    ('elapsed time key', 'Start time: 2026-12-01 00:00:00\nEnd time: 2026-12-01 00:05:00', (None, None, None), 'stated: Start time, End time'),
    ('prom text', 'process_start_time_seconds 1796579657\ncert_expiry_timestamp 1899999999', (A, '2030-03-17 17:46:39', 'epoch_s'), 'residual: unkeyed metric values read as on main'),
    ('INFO: <ts>', 'INFO: 2026-12-06 17:54:17 started', (None, None, None), 'loss (tie-break): a line-start label cannot be told from a field'),
    ('ERROR: <ts>', 'ERROR: 2026-12-06 17:54:17,123 app failed', (None, None, None), 'loss (tie-break): a line-start label cannot be told from a field'),
    ('web01 app: <ts>', 'web01 app: 2026-12-06 17:54:17 ERROR boom', (None, None, None), 'loss (tie-break): a line-start label cannot be told from a field'),
    ('stdout: <ts>', 'stdout: 2026-12-06T17:54:17Z boom', (None, None, None), 'loss (tie-break): a line-start label cannot be told from a field'),
    ('app | INFO: <ts>', 'app | INFO: 2026-12-06 17:54:17 x', (None, None, None), 'loss (tie-break): a line-start label cannot be told from a field'),
    ('JSON eventTime', '{"eventTime":"2026-12-06T17:54:17Z","msg":"x"}', (A, None, 'iso8601_t_zoned'), 'record time key eventTime'),
    ('JSON event_time', '{"event_time":"2026-12-06T17:54:17Z","msg":"x"}', (A, None, 'iso8601_t_zoned'), 'record time key event_time'),
    ('JSON @t', '{"@t":"2026-12-06T17:54:17Z","@m":"x"}', (A, None, 'iso8601_t_zoned'), 'record time key @t'),
    ('JSON time_local', '{"time_local":"2026-12-06T17:54:17Z","status":502}', (A, None, 'iso8601_t_zoned'), 'record time key time_local'),
    ('JSON date', '{"date":"2026-12-06T17:54:17Z","level":"error"}', (None, None, None), 'loss: date is not a record time key'),
    ('eventtime=<epoch>', 'eventtime=1794390967 logid=1', ('2026-11-11 09:56:07', None, 'epoch_s'), 'record time key eventtime'),
    ('Local time: weekday ISO', 'Local time: Sun 2026-12-06 17:54:17 UTC', (A, None, 'iso8601_zoned'), 'record time key Local time, after its weekday'),
    ('Local time: syslog form', 'Local time: Tue Dec 01 07:48:55 2026', ('2026-12-01 07:48:55', None, 'syslog_bsd'), 'record time key Local time'),
    ('record stamp, then notAfter=', '2026-12-06 17:54:17 INFO cert notAfter=2027-03-06T00:00:00Z', (A, None, 'iso8601'), 'the record stamp, never the stated 2027'),
    ('record stamp, then expires:', '2026-12-06 17:54:17 INFO renewed; expires: 2027-03-06T00:00:00Z', (A, None, 'iso8601'), 'the record stamp, never the stated 2027'),
    ('record stamp, then Not After:', '2026-12-06 17:54:17,123:ERROR:certbot: Not After: 2027-03-06 17:54:17', (A, None, 'iso8601'), 'the record stamp'),
    ('syslog line, then Not After :', 'Dec  6 17:54:17 host certbot: Not After : 2027-03-06 17:54:17', (A, None, 'syslog_bsd_noyear'), 'stated: Not After after a program prefix; the syslog stamp'),
    ('notAfter= on the last line', '2026-12-06 17:54:17 INFO x\n2026-12-06 17:55:17 INFO cert notAfter=2027-03-06T00:00:00Z', (A, B, 'iso8601'), 'the end is the last record stamp'),
    # The review of #3324.
    ('YAML list lastTransitionTime', 'status:\n  conditions:\n  - lastTransitionTime: "2026-10-01T00:00:00Z"\n    lastUpdateTime: "2026-10-02T00:00:00Z"\n    message: ok', (None, None, None), 'stated: a key after a YAML `- ` is a field'),
    ('YAML list notAfter', '- notAfter: "2027-03-06T00:00:00Z"\n  name: web', (None, None, None), 'stated: a key after a YAML `- ` is a field'),
    ('logfmt dotted key=', 'level=info msg=renewed cert.not_after=2027-03-06T00:00:00Z', (None, None, None), 'stated: a key= is a field, dotted or not'),
    ('ECS JSON dotted quoted key', '{"message":"handshake","tls.server.not_after":"2027-03-06T00:00:00Z"}', (None, None, None), 'stated: a quoted key is a field, dotted or not'),
    ('JSON dotted quoted key, spaced', '{"x509.not_after": "2027-03-06T00:00:00Z", "x509.subject": "CN=a"}', (None, None, None), 'stated: a quoted key is a field, dotted or not'),
    ('tab, then key:', 'web01\tNot After: 2027-03-06T00:00:00Z', (None, None, None), 'stated: a tab is a field boundary'),
    ('single-quoted key', "{'notAfter': '2027-03-06T00:00:00Z'}", (None, None, None), 'stated'),
    ('key = with spaces', 'notAfter = 2027-03-06T00:00:00Z', (None, None, None), 'stated'),
    ('line-start key, 70 spaces of padding', 'notAfter:                                                                      2027-03-06T00:00:00Z', (None, None, None), 'stated: a line-start key however far its value is padded'),
    ('line-start key, 60 spaces of indent', '                                                            notAfter: "2027-03-06T00:00:00Z"', (None, None, None), 'stated: a line-start key however deep its indent'),
    ('line-start key longer than the margin', '{"certificate_expiration_timestamp_for_primary_frontend_listener_ab": "2027-03-06T00:00:00Z"}', (None, None, None), 'stated: a line-start key however long'),
    ('Kubernetes audit', '{"kind":"Event","level":"Metadata","verb":"get","requestReceivedTimestamp":"2026-12-06T17:54:17.123456Z","stageTimestamp":"2026-12-06T17:54:17.130000Z"}\n{"kind":"Event","level":"Metadata","verb":"get","requestReceivedTimestamp":"2026-12-06T17:55:17.123456Z","stageTimestamp":"2026-12-06T17:55:17.130000Z"}', (A, B, 'iso8601_t_zoned'), 'record time keys requestReceivedTimestamp, stageTimestamp'),
    ('GKE JSON, receiveTimestamp first', '{"insertId":"x","jsonPayload":{"msg":"x"},"receiveTimestamp":"2026-12-06T17:54:17Z","timestamp":"2026-12-06T17:54:16Z"}', (A, None, 'iso8601_t_zoned'), 'record time key receiveTimestamp, as on main'),
    ('GCP receiveTimestamp only', '{"insertId":"a","receiveTimestamp":"2026-12-06T17:54:17Z","severity":"ERROR"}', (A, None, 'iso8601_t_zoned'), 'record time key receiveTimestamp'),
    ('log4j2 JsonLayout timeMillis', '{"timeMillis":1796579657123,"thread":"main","level":"ERROR","message":"boom"}\n{"timeMillis":1796579717123,"thread":"main","level":"ERROR","message":"boom"}', (A, B, 'epoch_ms'), 'record time key timeMillis'),
    ('log4j2 instant.epochSecond', '{"instant":{"epochSecond":1796579657,"nanoOfSecond":0},"level":"ERROR"}\n{"instant":{"epochSecond":1796579717,"nanoOfSecond":0},"level":"ERROR"}', (A, B, 'epoch_s'), 'record time key epochSecond'),
    ('Envoy access log start_time', '{"start_time":"2026-12-06T17:54:17.123Z","method":"GET","response_code":503}\n{"start_time":"2026-12-06T17:55:17.123Z","method":"GET","response_code":503}', (None, None, None), "loss: start_time is Envoy's record stamp, and a job's stated start; text cannot tell them"),
    ('vault table, stated last line', 'creation_time         2026-11-17T11:37:47.603115Z\nexpiration_time       2027-02-15T11:37:47.603115Z\nsecret_id_ttl 2160h\nfirst failure:              2026-11-01T13:16:42Z   400', (None, None, None), "stated: creation_time and expiration_time followed by blanks (#3326); the end stops on the last line, all stated: no end, never the 2027 above it"),
    ('vault table, future expiry', 'creation_time         2026-12-06T11:37:47Z\nexpiration_time       2027-02-15T11:37:47Z\nlast error:  2026-12-06T12:00:00Z', (None, None, None), "stated: creation_time and expiration_time followed by blanks (#3326); the end stops on the last line, all stated: no end, never the 2027 above it"),
    ('systemd since, then lastScrape=', 'Active: active (running) since Sun 2026-11-15 13:04:13 UTC; 27s ago\nhttp://metrics-01:9188/metrics health=up lastScrape=2026-11-15T13:04:30.204Z lastError=', (None, None, None), 'stated: the date after since (#3326); the end stops on the lastScrape= line, stated'),
    ('systemd since, journal, then lastScrape=', "Active: active (running) since Tue 2026-11-24 02:39:59 UTC; 1min 21s ago\nNov 24 02:25:48 metrics-01 systemd[1]: app.service: Failed with result 'exit-code'.\nNov 24 02:39:59 metrics-01 systemd[1]: Started app.service.\nhttp://metrics-01:9188/metrics health=up lastScrape=2026-11-24T02:41:00.204Z lastError=", (None, None, None), 'decided (#3326): each end stops on a line of stated dates, so the journal stamps between them are not read'),
    # Ruling R4 on #3324.
    ('timedatectl block', '               Local time: Sun 2026-12-06 17:54:17 UTC\n           Universal time: Sun 2026-12-06 17:54:17 UTC\n                 RTC time: Sun 2026-12-06 17:54:17\n                Time zone: Etc/UTC (UTC, +0000)', (None, A, 'iso8601'), 'record time keys Local time and RTC time: the RTC end is local, so the zoned start does not pair with it, and a zoned line above never outranks a zone-less end (#3341)'),
    ('prefixed Universal time', 'app-02 Universal time: Sun 2026-12-06 17:54:17 UTC', (None, None, None), 'stated: a clock label is matched as the whole label'),
    ('nginx JSON time_iso8601', '{"time_iso8601":"2026-12-06T17:54:17+00:00","status":502}', (A, None, 'iso8601_t_zoned'), 'record time key time_iso8601'),
    ('Azure TimeGenerated', '{"TimeGenerated":"2026-12-06T17:54:17Z","Level":"Error"}', (A, None, 'iso8601_t_zoned'), 'record time key TimeGenerated'),
    ('Validity: a - b', 'Validity: 2026-12-06T17:54:17Z - 2026-12-06T17:55:17Z', (B, None, 'iso8601_t_zoned'), 'residual: only the value after the key is stated; b reads as on a line with no stated date'),
    ('dates: [a, b]', 'dates: [2026-12-06T17:54:17Z, 2026-12-06T17:55:17Z]', (B, None, 'iso8601_t_zoned'), 'residual: only the value after the key is stated; b reads as on a line with no stated date'),
    ('window: a b', 'window: 2026-12-06T17:54:17Z 2026-12-06T17:55:17Z', (B, None, 'iso8601_t_zoned'), 'residual: only the value after the key is stated; b reads as on a line with no stated date'),
    ('path-like key, dotted', 'cert.not_after: 2027-03-06T00:00:00Z', ('2027-03-06 00:00:00', None, 'iso8601_t_zoned'), 'residual: an unquoted line-start key: holding . or / is not recognised'),
    ('path-like key, annotation', '    cert-manager.io/not-after: 2027-03-06T00:00:00Z', ('2027-03-06 00:00:00', None, 'iso8601_t_zoned'), 'residual: an unquoted line-start key: holding . or / is not recognised'),
    ('key led by _', '{"_expires":"2027-03-06T00:00:00Z"}', ('2027-03-06 00:00:00', None, 'iso8601_t_zoned'), 'residual: a key starting with _ is not recognised'),
    ('key led by a digit', '2fa_expiry: 2027-03-06T00:00:00Z', ('2027-03-06 00:00:00', None, 'iso8601_t_zoned'), 'residual: a key starting with a digit is not recognised'),
    ('five-word label', 'Next scheduled certificate renewal time: 2027-03-06T00:00:00Z', ('2027-03-06 00:00:00', None, 'iso8601_t_zoned'), 'residual: a label of five or more words is not recognised'),
    ('Not After (UTC):', 'Not After (UTC): 2027-03-06T00:00:00Z', ('2027-03-06 00:00:00', None, 'iso8601_t_zoned'), 'residual: a label holding ( is not recognised'),
    ('XML element', '<notAfter>2027-03-06T00:00:00Z</notAfter>', ('2027-03-06 00:00:00', None, 'iso8601_t_zoned'), 'residual: an XML element is not recognised'),
    ('JSON array element', '{"notAfter":["x","2027-03-06T00:00:00Z"]}', ('2027-03-06 00:00:00', None, 'iso8601_t_zoned'), "residual: a JSON array's elements are not recognised"),
    ('curl -v expire date', '*  expire date: Mar  6 00:00:00 2027 GMT', ('2027-03-06 00:00:00', None, 'syslog_bsd_zoned'), 'residual (#3326): a key after a line-start * is not recognised'),
    ('mid-line key after a space', '2026-12-06 17:54:17 INFO cert expires: 2027-03-06T00:00:00Z', ('2027-03-06 00:00:00', None, 'iso8601_t_zoned'), 'residual (#3326): a key: after a space mid-line is not recognised; iso8601_t outranks the record stamp, as on main'),
]
# fmt: on


def _read(ts: datetime | None, source: str | None) -> str | None:
    """``ts`` as the table writes it; a yearless stamp's year is the clock's,
    so it is left out."""
    if ts is None:
        return None
    return f"{ts:%m-%d %H:%M:%S}" if "_noyear" in (source or "") else f"{ts:%F %T}"


@pytest.mark.parametrize(
    "content, expected", [row[1:3] for row in ORACLE], ids=[row[0] for row in ORACLE]
)
def test_the_coverage_reading_of_each_shape(content, expected):
    start, end, source = extract_time_range_ts(content, allow_stated_dates=False)

    noyear = "_noyear" in (expected[2] or "")
    want = tuple(t[5:] if noyear and t else t for t in expected[:2])
    assert (_read(start, source), _read(end, source), source) == (*want, expected[2])


@pytest.mark.parametrize("key", sorted(RECORD_TIME_KEYS))
@pytest.mark.parametrize("shape", ['{{"{}":"{}Z"}}', "{}={}Z", "{}: {}Z"])
def test_a_record_time_key_is_read_in_any_case(key, shape):
    for spelled in (key, key.upper()):
        line = shape.format(spelled, "2026-12-06T17:54:17")
        assert extract_time_range_ts(line, allow_stated_dates=False)[0] is not None


def test_only_the_coverage_callers_pass_over_stated_dates():
    """The logs extractor's displayed range keeps ``main``'s reading: its
    duration is built from a ``notAfter=`` end the coverage scan does not read."""
    lines = [
        f"2026-12-06 17:{m:02d}:00 ERROR connect error from 10.0.0.{m}"
        for m in range(12)
    ]
    content = "\n".join(lines + ["notAfter=Dec  6 19:30:00 2026 GMT"])

    summary = LogsAndErrorsExtractor().extract(content).file_extract
    assert "to 2026-12-06 19:30:00 (2h 30m duration)" in summary
    assert extract_time_range_ts(content, allow_stated_dates=False)[1] is None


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

    assert _relief_span(row, case) == timedelta(minutes=30)


def test_a_symptom_row_of_a_since_line_alone_is_undated():
    """The base read the instant the unit entered its state as when the symptom
    was last seen, so the row read STALE (#3326)."""
    recorded = datetime(2026, 12, 1, 4, 13, 50, tzinfo=timezone.utc)
    extract = (
        "Active: failed (Result: exit-code) since Tue 2026-12-01 03:08:50 UTC;"
        " 1h 5min ago"
    )
    case = investigating_case(case_id="case_000000003326")
    coverage = _evidence_coverage(case, None, extract)
    row = _row(EvidenceCategory.SYMPTOM_EVIDENCE, coverage, collected_at=recorded)

    assert assess_symptom_currency(_case(row), now=recorded) is SymptomCurrency.UNDATED
