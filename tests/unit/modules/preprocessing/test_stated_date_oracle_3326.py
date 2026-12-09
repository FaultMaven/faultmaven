"""One real format per line: is its stamp read as an observation time (#3326)?

The coverage scan's observation path (``allow_stated_dates=False``) passes over
a stamp directly after a recognised key that is not a record time key (#3321),
or after a ``STATED_DATE_LEADS`` entry (#3326). Each row is one line of a real
tool's output: ``R`` a record stamp, ``D`` a date the line states. ``reads`` is
whether the observation path reads a time from it, ``date`` the calendar date
the default path reads (month and day where the pattern that reads it takes no
year); where the observation path reads, it reads the same date, and the year is
dropped from a yeared ``date`` only on an ``OBS_YEARLESS`` row. ``note`` says
why for a row that is not an ``R`` that reads or a ``D`` refused: a tie-break, the
residual (with an ``R`` row whose text before the stamp has the same shape,
where the table holds one), the #3339 class.

A residual row is a decided reading, not a proof that the row cannot be told
apart from a record: the change that decides otherwise moves it.
``test_stated_dates_3321.py``'s ``ORACLE`` owns shapes (multi-line content, both
ends, the source); no line is stated in both files.
"""

from __future__ import annotations

import pytest

from faultmaven.modules.preprocessing.extractors.utils import extract_time_range_ts

pytestmark = [pytest.mark.unit]

T, S, E = "2026-12-06T17:54:17.123Z", "2026-12-06 17:54:17", "1796579657"
Z = "2026-12-06T17:54:17Z"

# fmt: off
#: (label, kind, line, reads, date, note)
ROWS = [
    ('k8s CRI log file', 'R', f"{T} stdout F connection refused", True, '2026-12-06', ''),
    ('kubectl logs --prefix', 'R', f"[pod/web-7d9/app] {T} connection refused", True, '2026-12-06', ''),
    ('stern default', 'R', f"web-7d9f app {T} connection refused", True, '2026-12-06', ''),
    ('stern with + marker', 'R', f"+ web-7d9f › app {T} x", True, '2026-12-06', ''),
    ('kubetail [pod] ', 'R', f"[web-7d9f] {T} connection refused", True, '2026-12-06', ''),
    ('kubectl events custom-columns ts first', 'R', f"{T}   Warning   BackOff   pod/web-7d9f", True, '2026-12-06', ''),
    ('kubectl get events -o wide w/ lastTimestamp col2', 'R', f"default   {T}   Warning   BackOff   pod/web", True, '2026-12-06', ''),
    ('compose v2', 'R', f"web-1  | {S} ERROR x", True, '2026-12-06', ''),
    ('compose ANSI colored prefix', 'R', f"\x1b[36mweb-1  |\x1b[0m {S} ERROR x", True, '2026-12-06', ''),
    ('docker swarm service logs', 'R', f"web.1.k3j2h4@node-1    | {S} ERROR x", True, '2026-12-06', ''),
    ('pm2', 'R', f"0|api  | {T}: listening", True, '2026-12-06', ''),
    ('gh run view --log (job TAB step TAB ts)', 'R', f"build\tRun tests\t{T} FAILED tests/test_x.py", True, '2026-12-06', ''),
    ('GitHub Actions raw log', 'R', f"{T} ##[error]Process completed with exit code 1.", True, '2026-12-06', ''),
    ('Jenkins timestamper', 'R', f"[{T}] + make test", True, '2026-12-06', ''),
    ('GitLab CI timestamps', 'R', f"{T} 00O+ $ make test", True, '2026-12-06', ''),
    ('AWS ALB access log', 'R', f"https {T} app/my-lb/50dc6c495c0c9188 10.0.0.1:2817 10.0.0.2:80 0.000 0.001 0.000 502 502 34 366", True, '2026-12-06', ''),
    ('AWS classic ELB', 'R', f"{T} my-elb 10.0.0.1:2817 10.0.0.2:80 0.00 0.00 0.00 504 0", True, '2026-12-06', ''),
    ('AWS VPC flow log', 'R', f"2 123456789012 eni-0a1b2c3d 10.0.0.1 10.0.0.2 443 49152 6 10 840 {E} 1796579717 REJECT OK", True, '2026-12-06', ''),
    ('awslogs get (group stream ts)', 'R', f"/aws/lambda/checkout 2026/12/06/[$LATEST]abcdef {T} Task timed out", True, '2026-12-06', ''),
    ('aws logs tail', 'R', f"2026-12-06T17:54:17.123000+00:00 2026/12/06/[$LATEST]abc Task timed out", True, '2026-12-06', ''),
    ('Lambda line', 'R', f"{T}\tabc-123\tERROR\tTask timed out", True, '2026-12-06', ''),
    ('CloudWatch console CSV export', 'R', f"1796579657123,\"ERROR Task timed out\"", True, '2026-12-06', ''),
    ('Splunk CSV export (_raw,_time)', 'R', f"\"connection refused upstream\",\"2026-12-06T17:54:17.000+0000\",web01", True, '2026-12-06', ''),
    ('Datadog CSV export (Date first)', 'R', f"\"{T}\",\"web01\",\"checkout\",\"connection refused\"", True, '2026-12-06', ''),
    ('CSV host,ts,msg', 'R', f"web01,{S},ERROR,connection refused", True, '2026-12-06', ''),
    ('TSV host ts msg', 'R', f"web01\t{S}\tERROR\tconnection refused", True, '2026-12-06', ''),
    ('Azure App Service', 'R', f"2026-12-06T17:54:17  PID[1234] Error connection refused", True, '2026-12-06', ''),
    ('IIS W3C', 'R', f"{S} 10.0.0.1 GET /api 500 0 0 123", True, '2026-12-06', ''),
    ('Windows CBS', 'R', f"{S}, Error                 CBS    Failed", True, '2026-12-06', ''),
    ('PostgreSQL', 'R', f"{S}.123 UTC [1234] FATAL:  too many connections", True, '2026-12-06', ''),
    ('PostgreSQL csvlog', 'R', f"{S}.123 UTC,\"app\",\"db\",1234,\"10.0.0.1:5\",x,1,\"SELECT\"", True, '2026-12-06', ''),
    ('MySQL error log', 'R', f"2026-12-06T17:54:17.123456Z 0 [ERROR] [MY-010] InnoDB: x", True, '2026-12-06', ''),
    ('MySQL slow log # Time:', 'R', f"# Time: 2026-12-06T17:54:17.123456Z", True, '2026-12-06', ''),
    ('MySQL slow log SET timestamp', 'R', f"SET timestamp={E};", True, '2026-12-06', ''),
    ('MongoDB 4.4+ structured', 'R', '{"t":{"$date":"2026-12-06T17:54:17.123+00:00"},"s":"E","c":"NETWORK","msg":"x"}', True, '2026-12-06', ''),
    ('SQL Server errorlog', 'R', f"{S}.12 spid51      Error: 18456, Severity: 14", True, '2026-12-06', ''),
    ('Oracle alert (xml-less)', 'R', f"2026-12-06T17:54:17.123456+00:00", True, '2026-12-06', ''),
    ('Cassandra', 'R', f"ERROR [ReadStage-2] {S},123 StorageProxy.java:1 - x", True, '2026-12-06', ''),
    ('Cassandra thread w/ colon', 'R', f"WARN  [CompactionExecutor:12] {S},123 x", True, '2026-12-06', ''),
    ('Elasticsearch', 'R', f"[2026-12-06T17:54:17,123][ERROR][o.e.n.Node] x", True, '2026-12-06', ''),
    ('Kafka', 'R', f"[{S},123] ERROR x (kafka.server)", True, '2026-12-06', ''),
    ('log4j default', 'R', f"{S},123 ERROR [main] c.x.Y - x", True, '2026-12-06', ''),
    ('logback thread first w/ blank', 'R', f"[http-nio-8080 exec-1] {S} ERROR x", True, '2026-12-06', ''),
    ('logback thread first', 'R', f"[http-nio-8080-exec-1] {S} ERROR x", True, '2026-12-06', ''),
    ('JVM unified GC', 'R', f"[2026-12-06T17:54:17.123+0000][info][gc] GC(1) Pause", True, '2026-12-06', ''),
    ('.NET console w/ ts', 'R', f"{T} fail: Microsoft.AspNetCore[13] x", True, '2026-12-06', ''),
    ('.NET level-first lowercase', 'R', f"fail: {T} Microsoft.AspNetCore[13] x", False, '2026-12-06', 'tie-break: a line-start label: cannot be told from a field'),
    ('Serilog', 'R', f"{S}.123 +00:00 [ERR] x", True, '2026-12-06', ''),
    ('NLog pipe', 'R', f"{S}.1234|ERROR|App|x", True, '2026-12-06', ''),
    ('Django verbose (level first)', 'R', f"ERROR {S},123 views 1 2 x", True, '2026-12-06', ''),
    ('level lowercase first', 'R', f"error {S} x", True, '2026-12-06', ''),
    ("level 'Error' capitalised first", 'R', f"Error {S} x", True, '2026-12-06', ''),
    ("level 'WARNING:' colon", 'R', f"WARNING: {S} x", False, '2026-12-06', 'tie-break: a line-start label: cannot be told from a field'),
    ('level bracketed w/ pad', 'R', f"[ERROR] {S} x", True, '2026-12-06', ''),
    ('level bracketed inner pad', 'R', f"[INFO ] {S} x", True, '2026-12-06', ''),
    ('fluent-bit bracket yyyy/mm/dd', 'R', f"[2026/12/06 17:54:17] [error] [output:es] x", True, '2026-12-06', ''),
    ('gunicorn', 'R', f"[{S} +0000] [1234] [ERROR] x", True, '2026-12-06', ''),
    ('celery', 'R', f"[{S},123: ERROR/MainProcess] x", True, '2026-12-06', ''),
    ('Ruby Logger default (Rails)', 'R', f"E, [2026-12-06T17:54:17.123456 #1234] ERROR -- : x", True, '2026-12-06', ''),
    ('sidekiq', 'R', f"{T} pid=1234 tid=abc ERROR: x", True, '2026-12-06', ''),
    ('envoy access', 'R', f"[{T}] \"GET / HTTP/1.1\" 503 UF 0 91", True, '2026-12-06', ''),
    ('envoy app', 'R', f"[{S}.123][1][error][upstream] x", True, '2026-12-06', ''),
    ('traefik logfmt', 'R', f"time=\"{T}\" level=error msg=\"x\"", True, '2026-12-06', ''),
    ('squid', 'R', f"{E}.123    123 10.0.0.1 TCP_MISS/503 0 GET http://x", True, '2026-12-06', ''),
    ('apache error', 'R', f"[Sun Dec 06 17:54:17.123456 2026] [core:error] [pid 1] x", True, '12-06', ''),
    ('haproxy via syslog', 'R', f"Dec  6 17:54:17 lb1 haproxy[123]: 10.0.0.1:1 [06/Dec/2026:17:54:17.123] fe be/s 0/0/0/0/0 503", True, '12-06', ''),
    ('nginx error', 'R', f"2026/12/06 17:54:17 [error] 123#0: *1 connect() failed", True, '2026-12-06', ''),
    ('Go log', 'R', f"2026/12/06 17:54:17 http: TLS handshake error", True, '2026-12-06', ''),
    ('Go log w/ prefix', 'R', f"myapp: 2026/12/06 17:54:17 server.go:12: x", False, '2026-12-06', 'tie-break: a line-start label: cannot be told from a field'),
    ('Go log Lmsgprefix-less [app] prefix', 'R', f"[app] 2026/12/06 17:54:17 x", True, '2026-12-06', ''),
    ('host-prefixed', 'R', f"web01 {S} ERROR x", True, '2026-12-06', ''),
    ('auditd', 'R', f"type=SYSCALL msg=audit({E}.123:456): arch=c000003e syscall=2 success=no", True, '2026-12-06', ''),
    ('nagios', 'R', f"[{E}] SERVICE ALERT: web01;HTTP;CRITICAL", True, '2026-12-06', ''),
    ('dmesg -T', 'R', f"[Sun Dec  6 17:54:17 2026] Out of memory: Killed process 1", True, '2026-12-06', ''),
    ('journalctl short-iso', 'R', f"2026-12-06T17:54:17+0000 web01 app[1]: x", True, '2026-12-06', ''),
    ('rsyslog host first (fwd template)', 'R', f"web01.example.com {T} app[1]: x", True, '2026-12-06', ''),
    ('RFC5424 w/ PRI', 'R', f"<165>1 {T} web01 app 1 ID47 - x", True, '2026-12-06', ''),
    ('logcli', 'R', f"{T} {{app=\"x\"}} connection refused", True, '2026-12-06', ''),
    ('loki labels first', 'R', f"{{app=\"x\",pod=\"web\"}} {T} connection refused", True, '2026-12-06', ''),
    ('zap console', 'R', f"{T}\tERROR\tserver/x.go:1\tx", True, '2026-12-06', ''),
    ('terraform/vault', 'R', f"{T} [ERROR] core: x", True, '2026-12-06', ''),
    ('OpenStack loghub (file prefix)', 'R', f"nova-api.log.1.2017-05-16_13:53:08 2017-05-16 00:00:00.008 25746 INFO nova x", True, '2017-05-16', ''),
    ('HPC loghub', 'R', f"134681 node-246 unix.hw state_change.unavailable 1077804742 1 Component State Change", True, '2004-02-26', ''),
    ('BGL loghub', 'R', f"- 1117838570 2005.06.03 R02-M1-N0-C:J12-U11 2005-06-03-15.42.50.675872 R02 RAS KERNEL INFO x", True, '2005-06-03', ''),
    ('grep -H', 'R', f"app.log:{S} ERROR x", True, '2026-12-06', ''),
    ('grep -Hn', 'R', f"app.log:12:{S} ERROR x", True, '2026-12-06', ''),
    ('grep -rn abs path', 'R', f"/var/log/app/app.log:12:{S} ERROR x", True, '2026-12-06', ''),
    ('grep -n', 'R', f"12:{S} ERROR x", True, '2026-12-06', ''),
    ('grep -A context', 'R', f"app.log-{S} ERROR x", True, '2026-12-06', ''),
    ('Windows path prefix', 'R', f"C:\\logs\\app.log:{S} ERROR x", True, '2026-12-06', ''),
    ('md bullet', 'R', f"- {S} ERROR x", True, '2026-12-06', ''),
    ('md ordered list', 'R', f"1. {S} ERROR x", True, '2026-12-06', ''),
    ('md inline code', 'R', f"`{S} ERROR x`", True, '2026-12-06', ''),
    ('md bold', 'R', f"**{S}** ERROR x", True, '2026-12-06', ''),
    ('md table log', 'R', f"| {S} | ERROR | x |", True, '2026-12-06', ''),
    ('md table log col2', 'R', f"| web01 | {S} | ERROR | x |", True, '2026-12-06', ''),
    ('quoted paste', 'R', f"> {S} ERROR x", True, '2026-12-06', ''),
    ('nl -ba / cat -n', 'R', f"    12\t{S} ERROR x", True, '2026-12-06', ''),
    ('vim/less line no pad', 'R', f"  12 {S} ERROR x", True, '2026-12-06', ''),
    ("email-ish 'log:' intro", 'R', f"Here is the log: {S} ERROR x", False, '2026-12-06', 'tie-break: a line-start label: cannot be told from a field'),
    ('timestamp in parens', 'R', f"({S}) ERROR x", True, '2026-12-06', ''),
    ('angle-bracket ts', 'R', f"<{S}> ERROR x", True, '2026-12-06', ''),
    ('tail -f via ssh host: prefix', 'R', f"web01: {S} ERROR x", False, '2026-12-06', 'tie-break: a line-start label: cannot be told from a field'),
    ("ansible ad-hoc 'host | CHANGED'", 'R', f"web01 | {S} ERROR x", True, '2026-12-06', ''),
    ('pdsh/dsh host:', 'R', f"web01: Dec  6 17:54:17 web01 app[1]: x", False, '12-06', 'tie-break: a line-start label: cannot be told from a field'),
    ("multitail/k9s 'pod:container'", 'R', f"web-7d9f:app {S} ERROR x", True, '2026-12-06', ''),
    ('kubectl logs -f with ts & level key', 'R', f"ts={T} level=error msg=x", True, '2026-12-06', ''),
    ('json date key', 'R', f'{{"level":"error","time":"{T}","msg":"x"}}', True, '2026-12-06', ''),
    ('json msg first', 'R', f'{{"msg":"x","level":"error","ts":{E}.123}}', True, '2026-12-06', ''),
    ('Heroku router', 'R', f"2026-12-06T17:54:17.123456+00:00 heroku[router]: at=error code=H12", True, '2026-12-06', ''),
    ('syslog w/ facility.sev', 'R', f"local0.err {S} web01 app: x", True, '2026-12-06', ''),
    ("Cisco '*' or seq", 'R', f"000123: *Dec  6 17:54:17.123 UTC: %LINK-3-UPDOWN: x", True, '12-06', ''),
    ('Cisco syslog seq', 'R', f"123: Dec  6 17:54:17.123 UTC: %LINK-3-UPDOWN: x", True, '12-06', ''),
    ('Thread-dump header', 'R', f"{S}\nFull thread dump OpenJDK", True, '2026-12-06', ''),
    ('bullet expiry', 'D', "- 2027-03-06T17:54:17Z (certificate expiry)", True, '2027-03-06', "residual: same shape as R 'BGL loghub'"),
    ('pipe table date first', 'D', "| 2027-03-06 17:54:17 | web-tls | Ready |", True, '2027-03-06', "residual: same shape as R 'md table log'"),
    ('level then expiry', 'D', "WARN 2027-03-06T17:54:17Z cert expiry approaching", True, '2027-03-06', "residual: same shape as R 'kubectl get events -o wide w/ lastTimestamp col2'"),
    ('numeric id table row', 'D', "42   2027-03-06 17:54:17   web-tls   True", True, '2027-03-06', 'residual: no R row of its shape'),
    ('kubectl get cert table row idx', 'D', "1  2027-03-06T17:54:17Z  web-tls", True, '2027-03-06', 'residual: no R row of its shape'),
    ('crontab-ish / schedule table', 'D', "3\t2027-01-01 00:00:00\tnext rotation", True, '2027-01-01', 'residual: no R row of its shape'),
    ('name | table', 'D', "web-tls | 2027-03-06 17:54:17 | Ready", True, '2027-03-06', "residual: same shape as R 'compose v2'"),
    ('psql table row', 'D', " 42 | 2027-03-06 17:54:17 | web-tls", True, '2027-03-06', 'residual: no R row of its shape'),
    ('psql table row name first', 'D', " web-tls | 2027-03-06 17:54:17 | t", True, '2027-03-06', 'residual: no R row of its shape'),
    ('mysql table row', 'D', "| 42 | 2027-03-06 17:54:17 | web-tls |", True, '2027-03-06', 'residual: no R row of its shape'),
    ('[notAfter] ts', 'D', "[notAfter] 2027-03-06T17:54:17Z", True, '2027-03-06', "residual: same shape as R 'kubectl logs --prefix'"),
    ('quoted first', 'D', "\"2027-03-06T17:54:17Z\"", True, '2027-03-06', "residual: same shape as R 'Datadog CSV export (Date first)'"),
    ('yaml list of dates', 'D', "  - 2027-03-06T17:54:17Z", True, '2027-03-06', 'residual: no R row of its shape'),
    ('table name first', 'D', "web-tls   True    web-tls   2027-03-06T17:54:17Z", True, '2027-03-06', "residual: same shape as R 'gh run view --log (job TAB step TAB ts)'"),
    ('csv id first (created_at col)', 'D', "42,2025-01-01 00:00:00,alice,active", True, '2025-01-01', 'residual: no R row of its shape'),
    ('csv id first tab', 'D', "42\t2025-01-01 00:00:00\talice", True, '2025-01-01', 'residual: no R row of its shape'),
    ('redis-cli numbered reply', 'D', "1) \"2027-03-06 17:54:17\"", True, '2027-03-06', 'residual: no R row of its shape'),
    ('git log --date=iso oneline', 'D', "2025-01-01 00:00:00 +0000 a1b2c3d Fix x", True, '2025-01-01', "residual: same shape as R 'k8s CRI log file'"),
    ('docker ps created col', 'D', "a1b2c3d4e5f6   nginx   2025-01-01 00:00:00 +0000 UTC   Up 3 weeks", True, '2025-01-01', "residual: same shape as R 'stern default'"),
    ('helm list', 'D', "web  default  3  2025-01-01 00:00:00.123 +0000 UTC  deployed", True, '2025-01-01', 'residual: no R row of its shape'),
    ('numeric then epoch (du/df-ish id col)', 'D', f"17 {E} 2048 /dev/sda1", True, '2026-12-06', 'residual: no R row of its shape'),
    ('retention bullet', 'D', "* 2025-06-01T00:00:00Z backup taken", True, '2025-06-01', 'residual: no R row of its shape'),
    ('journalctl -o short-full', 'R', f"Sun {S} UTC web01 app[1]: connection refused", True, '2026-12-06', ''),
    ('journalctl -o short-iso-precise w/ host', 'R', f"2026-12-06T17:54:17.123456+0000 web01 app[1]: x", True, '2026-12-06', ''),
    ('json array log', 'R', f'["{Z}", "ERROR", "x"]', True, '2026-12-06', ''),
    ('kubectl get events -o custom ts col3', 'R', f"default  web-7d9f  {Z}  BackOff", True, '2026-12-06', ''),
    ('pipe table col3', 'D', "| web-tls | True | 2027-03-06 17:54:17 |", True, '2027-03-06', 'residual: no R row of its shape'),
    ('psql col3', 'D', " web-tls | t | 2027-03-06 17:54:17+00", True, '2027-03-06', 'residual: no R row of its shape'),
    ('psql id|expires', 'D', "  42 | 2027-03-06 17:54:17+00 | web-tls", True, '2027-03-06', 'residual: no R row of its shape'),
    ('ps -eo pid,lstart', 'D', " 1234 Sun Nov  1 09:00:00 2026 /usr/bin/app", True, '2026-11-01', "residual: same shape as R 'nl -ba / cat -n'"),
    ('git log %ci', 'D', "2025-01-01 00:00:00 +0000 a1b2c3d Fix", True, '2025-01-01', "residual: same shape as R 'k8s CRI log file'"),
    ('systemctl list-timers NEXT', 'D', f"Tue 2026-12-08 17:24:38 UTC 5h left Tue 2026-12-07 11:24:38 UTC 51min ago x.timer x.service", True, '2026-12-08', "residual: same shape as R 'kubectl get events -o wide w/ lastTimestamp col2'"),
    ('kubectl get cert -o custom, ts first', 'D', "2027-03-06T17:54:17Z   web-tls   True", True, '2027-03-06', "residual: same shape as R 'k8s CRI log file'"),
    ('numbered cert rows', 'D', "1  2027-03-06T17:54:17Z  web-tls\n2  2027-04-01T00:00:00Z  api-tls", True, '2027-03-06', 'residual: no R row of its shape'),
    ('mysql -t row', 'D', "|  42 | web-tls | 2027-03-06 17:54:17 |", True, '2027-03-06', 'residual: no R row of its shape'),
    ('INFO banner expiry', 'D', "INFO  [main] 2027-03-06 17:54:17 is the licence expiry", True, '2027-03-06', "residual: same shape as R 'Cassandra'"),
    ('bracket key', 'D', "[expires] 2027-03-06 17:54:17", True, '2027-03-06', "residual: same shape as R 'kubectl logs --prefix'"),
    ('5 numeric cols then epoch (vmstat -t / sar)', 'D', "0 0 0 1796579657 12", True, '2026-12-06', 'residual: no R row of its shape'),
    ("prom 'value ts' sample", 'D', "http_requests_total{code=\"200\"} 1027 1796579657000", True, '2026-12-06', 'residual: no R row of its shape'),
    ('redis TIME', 'D', "1) \"1796579657\"", True, '2026-12-06', 'residual: no R row of its shape'),
    ('crontab next', 'D', "- 2027-01-01 00:00:00 rotate certs", True, '2027-01-01', "residual: same shape as R 'BGL loghub'"),
    ('year 0001 slash', 'D', "0001/01/01 00:00:00 zero time", False, None, ''),
    ('slash date in prose (default path)', 'D', "renewal due 2027/03/06 17:54:17 per policy", True, '2027-03-06', "residual: same shape as R 'stern default'"),
    ('version/path a/2026/12/06 17:54:17', 'D', "s3://bkt/logs/2026/12/06 17:54:17 uploaded", False, None, ''),
    ('windows path', 'D', "C:\\x\\2026/12/06 17:54:17", False, None, ''),
    ('ratio 1/2026/12/06?', 'D', "1/2026/12/06 17:54:17", False, None, ''),
    ('go log microseconds', 'R', "2026/12/06 17:54:17.123456 main.go:12: x", True, '2026-12-06', ''),
    ('nginx error w/ later iso', 'R', "2026/12/06 17:54:17 [error] 1#0: upstream sent 2026-12-06T17:54:10Z", True, '2026-12-06', ''),
    ('yyyy/mm/dd with T? (none)', 'R', "2026/12/06T17:54:17 x", False, None, 'no pattern takes it'),
    ('dd/mm/yyyy slash (not matched)', 'R', "06/12/2026 17:54:17 x", False, None, 'no pattern takes it'),
    ('go log invalid month', 'R', "2026/13/45 17:54:17 x", False, None, 'no pattern takes it'),
    # The ruled vocabulary (#3326 R1.2): stated dates now refused.
    ('systemctl status Active: failed since', 'D', "     Active: failed (Result: exit-code) since Tue 2026-12-01 03:08:50 UTC; 12min ago", False, '2026-12-01', ''),
    ('kubectl describe certificate, scheduled at', 'D', "    Message:               Renewing certificate as renewal was scheduled at 2026-10-06 07:13:05 +0000 UTC", False, '2026-10-06', ''),
    ('scheduled, blanks, at', 'D', f"renewal was scheduled \t  at {S}", False, '2026-12-06', ''),
    ('client cert serial, notAfter', 'D', "06:04:21  client certificate api-gateway presents: serial 3F9A21C4..., notAfter 2027-01-15T06:04:20Z", False, '2027-01-15', ''),
    ('vault expiration_time', 'D', "expiration_time      2027-01-15T06:03:27.603115Z", False, '2027-01-15', ''),
    ('vault creation_time', 'D', "creation_time        2026-10-17T06:03:27.603115Z", False, '2026-10-17', ''),
    ('vault last_updated_time', 'D', "last_updated_time    2026-10-17T06:03:27.603115Z", False, '2026-10-17', ''),
    ('SINCE, tab', 'D', f"SINCE\t{S}", False, '2026-12-06', ''),
    ('since, weekday and comma', 'D', f"since Tue, {S}", False, '2026-12-06', ''),
    ('since, quoted', 'D', f'since "{S}"', False, '2026-12-06', ''),
    ('since at line start', 'D', f"since {S}", False, '2026-12-06', ''),
    # Words that are also a record's own field: their stamps read.
    ('kubectl events REASON Scheduled', 'R', f"Normal    Scheduled   {Z}   Successfully assigned default/web-7d9 to node-1", True, '2026-12-06', ''),
    ('kubectl events REASON Created', 'R', f"Normal    Created     {Z}   Created container app", True, '2026-12-06', ''),
    ('kubectl events REASON BackOff', 'R', f"Warning   BackOff     {Z}   Back-off restarting failed container app", True, '2026-12-06', ''),
    ('TSV audit row, expired', 'R', f"42\texpired\t{S}\tsession-9", True, '2026-12-06', ''),
    ('job table, scheduled', 'R', f"job-17   scheduled   {S}   queue=default", True, '2026-12-06', ''),
    ('record line, since after its stamp', 'R', f"{S} INFO billing-exporter up since boot", True, '2026-12-06', ''),
    ('record line, creation_time after its stamp', 'R', f"{Z} INFO token creation_time 2026-10-17T06:03:27Z", True, '2026-12-06', ''),
    # Outside the vocabulary or its boundary (#3326 R1.2, R1.4): read.
    ('--since flag', 'D', f"journalctl -u app --since '{S}'", True, '2026-12-06', 'residual: a - joins the entry to the word before it'),
    ('--until flag', 'D', f"journalctl -u app --until '{S}'", True, '2026-12-06', 'residual: until is not in the vocabulary'),
    ('up_since', 'D', f"up_since {S}", True, '2026-12-06', 'residual: a _ joins the entry to the word before it'),
    ('since and a comma', 'D', f"since, {S}", True, '2026-12-06', 'residual: a , stands between the entry and the stamp'),
    ('sincerely', 'D', f"sincerely {S}", True, '2026-12-06', 'residual: not an entry'),
    ('long-since', 'D', f"long-since {S}", True, '2026-12-06', 'residual: a - joins the entry to the word before it'),
    ('x.notAfter', 'D', f"x.notAfter {Z}", True, '2026-12-06', 'residual: a . joins the entry to the word before it'),
    ('scheduled for', 'D', f"renewal scheduled for {Z}", True, '2026-12-06', 'residual: scheduled alone is not in the vocabulary'),
    ('since past the margin', 'D', "since" + " " * 70 + S, True, '2026-12-06', 'residual: the entry is not among the 64 characters before the stamp'),
    ('since at the margin edge', 'D', "x" + "since" + " " * 59 + S, True, '2026-12-06', 'residual: the entry starts at the edge of the 64 characters, with more line before it'),
    # Decided (#3326, PR #3348 review F2): the line's own record stamp, same instant.
    ('systemctl status and journal on one line', 'R', "Active: active (running) since Mon 2026-11-30 12:54:58 UTC; Nov 30 12:54:58 metrics-01 systemd[1]: Started app.service.", True, '2026-11-30', 'the journal stamp after a refused since'),
    # The #3339 review's class: a line-start record stamp that loses to a later number.
    ('yyyy/mm/dd, then a byte count', 'R', "2026/12/06 17:54:17 processed 1500000000 bytes", True, '2017-07-14', 'pattern priority: epoch_s outranks yyyy_slash_mmdd (#3339)'),
    ('yyyy/mm/dd, then an id', 'R', "2026/12/06 17:54:17 GET /api?id=1733500000 502", True, '2024-12-06', 'pattern priority: epoch_s outranks yyyy_slash_mmdd (#3339)'),
    ('yyyy/mm/dd, then yymmdd digits', 'R', "2026/12/06 17:54:17 job 081109 203615 failed", True, '2008-11-09', 'pattern priority: yymmdd outranks yyyy_slash_mmdd (#3339)'),
]
# fmt: on

#: Rows the default path reads no time from either.
UNREAD_ON_BOTH = {
    "year 0001 slash",
    "version/path a/2026/12/06 17:54:17",
    "windows path",
    "ratio 1/2026/12/06?",
    "yyyy/mm/dd with T? (none)",
    "dd/mm/yyyy slash (not matched)",
    "go log invalid month",
}


def _date(reading) -> str | None:
    start, end, source = reading
    ts = start or end
    if ts is None:
        return None
    return f"{ts:%m-%d}" if "noyear" in source else f"{ts:%F}"


#: Rows whose observation stamp states no year where the default path's does.
OBS_YEARLESS = {"systemctl status and journal on one line"}


@pytest.mark.parametrize(
    "label, line, reads, date",
    [(r[0], *r[2:5]) for r in ROWS],
    ids=[r[0] for r in ROWS],
)
def test_the_observation_reading_of_each_line(label, line, reads, date):
    reading = extract_time_range_ts(line, allow_stated_dates=False)
    want = date[-5:] if label in OBS_YEARLESS else date
    assert _date(reading) == (want if reads else None)


@pytest.mark.parametrize(
    "label, line, date", [(r[0], r[2], r[4]) for r in ROWS], ids=[r[0] for r in ROWS]
)
def test_the_default_path_reading_of_each_line(label, line, date):
    """The displayed range reads every timestamp: the same date the observation
    path reads where it reads one, and the refused stamp's where it does not,
    except the ``UNREAD_ON_BOTH`` rows, which read none."""
    assert _date(extract_time_range_ts(line)) == date
    assert (date is None) is (label in UNREAD_ON_BOTH)


def test_every_obs_yearless_label_is_a_row_that_reads_a_yeared_date():
    rows = {r[0]: r for r in ROWS}
    for label in OBS_YEARLESS:
        assert label in rows and rows[label][3] and len(rows[label][4]) == 10, label


def test_every_row_but_a_plain_reading_says_why():
    for label, kind, _, reads, _, note in ROWS:
        assert note or reads is (kind == "R"), label
