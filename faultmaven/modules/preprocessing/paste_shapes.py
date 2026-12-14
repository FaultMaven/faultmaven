"""Content-shape rules for pasted evidence (#2361).

A paste's filename is minted by the client, so the classifier types it by
content alone. These rules recognise the shapes engineers paste most —
tool reports and tables, config documents, timestamped log lines, diffs —
and name each with the one detailed type the #2361 taxonomy assigns it
(2026-11-13):

- ``STRUCTURED_CONFIG`` only for a document a config parser reads (JSON, a
  YAML mapping, a ``KEY=value`` block) and whose meaning is configuration:
  JSON that is a log event, a metrics result or a trace is not;
- ``COMMAND_OUTPUT`` for a report or table a tool prints for people
  (``systemctl status``, ``kubectl get``, ``curl -v``);
- ``LOGS_AND_ERRORS`` for timestamped event lines (text, logfmt, klog, JSON
  lines);
- ``SOURCE_CODE`` for a diff.

Every rule here passed #2361's gate 4: switching it on made no paste wrong
and confident on either half of the frozen evaluation set. A ``vault read``
``Key  Value`` table and a Prometheus exposition each failed it, so they
have no rule and stay uncertain. The JSON-lines rule's strict reading (#3251)
postdates the gate and only adds to the rule; it changed the verdict of none
of the 1,548 stored evidence files, read as pastes or as uploads.

Precision comes first: for a short paste a confident wrong type is worse than
an uncertain one, which passes to the model as unstructured text (#2355). So
a rule speaks only when its shape accounts for at least two thirds of the
paste's non-empty lines (the same bar the evaluation labels use), and a
paste no rule claims is left to the classifier's other checks. A shape whose
extractor cannot read it has no rule. A whitespace metrics table was one until
the metrics extractor learned to read it (#2791); a rule for it waits on
pastes from new scenarios, since the frozen set's held-out half has been read.

Each rule reads its own bounded window of the paste. Most read
``SAMPLE_CHARS``, the YAML loader included. The JSON rule reads up to
``JSON_PARSE_CHARS``, since the C JSON parser is cheap. The log-line rule
reads the first sample, and failing that up to ``LOG_LINES_CHARS``, the
paste's own lines: judged on the first sample alone, a short report above long
log lines read as mixed (#3422), and judged on the whole alone, log lines
above a longer stack trace did. A rule reads at most its window's first
``MAX_LINES`` lines. The classifier runs on the event loop, so no rule may
cost more than that. A JSON document larger than its limit
does not parse and is left uncertain; a YAML document is judged on its first
sample.
"""

from __future__ import annotations

import json
import re
from itertools import islice
from typing import Any, Callable, List, Optional, Tuple

from faultmaven.models.api import DataType
from faultmaven.modules.preprocessing.extractors.utils import KLOG_HEADER
from faultmaven.utils.yaml_scan import SAFE_LOADER, refuse_unbounded_yaml

#: The share of a paste's non-empty lines a shape must account for.
SHAPE_SHARE = 2 / 3

#: Confidence of a shape verdict: above the clarification threshold (0.50),
#: below auto-accept (0.85) — a shape match, not a signature.
SHAPE_CONFIDENCE = 0.80

#: The most of a paste the rules and the YAML loader read; JSON: ``JSON_PARSE_CHARS``.
SAMPLE_CHARS = 20_000

#: The deepest a sample the YAML rule loads may nest (a top-level mapping is
#: 1); the deepest #2361's shape corpus reaches is 6 (measured 2026-11-29).
#: Deep flow nesting is quadratic in libyaml's parse and load alike (#3116).
YAML_MAX_DEPTH = 32

#: The most of a paste the JSON rule parses. The C JSON parser is cheap
#: (about 10 ms per MB), unlike the YAML loader, so a JSON document
#: (``kubectl get -o json``) is read whole up to this size.
JSON_PARSE_CHARS = 2_000_000

#: The most of a paste the log-line rule reads when its first sample is not
#: logs: the share of log lines is then the paste's own (#3422).
LOG_LINES_CHARS = 2_000_000

#: The most lines of its window a rule reads: bounds a large window's cost on
#: the event loop and its memory (#3422).
MAX_LINES = 20_000

_SYSTEMD_HEAD = re.compile(r"^[●×○*] \S+\.(service|socket|timer|mount|target) - ")
_SYSTEMD_FIELD = re.compile(
    r"^\s+(Loaded|Active|Docs|Main PID|Tasks|Memory|CPU|CGroup|Process|TriggeredBy):"
)
_TABLE_HEAD = re.compile(
    r"^[A-Z][A-Z0-9_()%./:-]*(?:\s{2,}[A-Z][A-Z0-9_()%./:-]*(?: [A-Z][A-Z0-9_()%./:-]*)?){2,}\s*$"
)
_COLUMNS = re.compile(r"^\S+(?:\s{2,}\S+(?: \S+)*){2,}\s*$")
_KEY_VALUE = re.compile(r"^[A-Za-z_][\w.-]*=\S")
_STATUS_KV = re.compile(r"^[A-Za-z_][\w.-]*=(True|False|Unknown)\s+\S")
# A timestamp, then a level word on the same line. The whitespace run is
# possessive so it cannot trade characters with ``.*`` (quadratic on long
# padded lines).
_LOG_LINE = re.compile(
    r"^(?:\[?\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}\S*\]?"
    r"|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})"
    r"\s++.*?\b(trace|debug|info|notice|warn|warning|error|err|fatal|critical|crit)\b",
    re.IGNORECASE,
)
_LOGFMT_TIME = {"time", "ts", "timestamp", "t"}
_LOGFMT_LEVEL = {"level", "lvl", "severity"}
_CURL_LINE = re.compile(r"^[*<>] |^[{}] \[\d+ bytes data\]")
# A diff line; `[+\- ]` covers the `--- ` and `+++ ` file headers too.
_DIFF_LINE = re.compile(r"^(?:diff --git |index [0-9a-f]+\.\.|@@ -\d|[+\- ])")
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", re.M)
_ALIGNED_FIELD = re.compile(r"^\s*[A-Z][\w ./()-]*:\s{2,}\S")
_YAML_LINE = re.compile(r"^\s*(?:- )?[\w.\-/\"']+:(?: \S.*)?$|^\s*- \S")
_TOP_KEY = re.compile(r"^([\w.\-/\"']+):")

# JSON whose keys mark it as something other than configuration (#2361).
_TIME_KEYS = {"time", "timestamp", "ts", "@timestamp", "eventtime", "datetime"}
_EVENT_KEYS = {"level", "severity", "lvl", "message", "msg", "log", "event"}
# A JSON-lines event: any ``type`` key counts (a Vault audit record's
# request / response among them).
_LINE_EVENT_KEYS = _EVENT_KEYS | {"type"}

# The strict reading of a JSON-lines event (#3251): the classifier asks it of
# an uploaded file, whose extension does not decide, and a paste takes it
# beside the reading above. A level, a verb, a status, an event source, a
# stream and a Vault ``type`` are checked by value, since a time key alone
# marks almost any record; the other signals are formats' own key names.
_STRICT_TIME_KEYS = _TIME_KEYS | {"@t", "__realtime_timestamp", "timemillis"}
_ISO_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_CLF_DATETIME = re.compile(r"^\d{2}/[A-Z][a-z]{2}/\d{4}:\d{2}:\d{2}")
_LEVEL_KEYS = {
    "level",
    "levelname",
    "severity",
    "lvl",
    "@l",
    "log.level",
    "severitytext",
}
# A level names a log line's severity only beside the line itself (its
# message, payload, rendered template or error): a finding or a lint result
# with no such key also carries one.
_BODY_KEYS = {
    "msg",
    "message",
    "@m",
    "log",
    "body",
    "event",
    "error",
    "fields",
    "textpayload",
    "jsonpayload",
    "protopayload",
    "httprequest",
    "renderedmessage",
    "messagetemplate",
    "operationname",
}
# A Cloud Logging entry's own keys: its level needs no body key beside them.
_LOG_ENTRY_KEYS = {"logname", "insertid"}
_LOG_LEVELS = {
    "trace",
    "debug",
    "verbose",
    "info",
    "information",
    "informational",
    "notice",
    "warn",
    "warning",
    "error",
    "err",
    "severe",
    "critical",
    "crit",
    "fatal",
    "panic",
    "alert",
    "emerg",
    "emergency",
}
_BUNYAN_LEVELS = {10, 20, 30, 40, 50, 60}
_HTTP_VERBS = {
    "GET",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "HEAD",
    "OPTIONS",
    "CONNECT",
    "TRACE",
}
_HTTP_METHOD_KEYS = {"method", "request_method", "http_method", "httpmethod"}
_HTTP_STATUS_KEYS = {"status", "status_code", "response_code", "response_status"}
_REQUEST_LINE = re.compile(r"^[A-Z]+ \S+ HTTP/")
# A span names its parent under ``parent_span_id``; no log line uses that key.
# A log line may carry a trace, span and parent id under other names (Sleuth's
# ``parentId``), an application's own ``parent_id`` (a comment's, a task's)
# and an operation name (Azure resource logs).
_SPAN_ONLY_KEYS = {"parent_span_id", "parentspanid"}
_PARENT_SPAN_KEYS = {"parent_id", "parentid", "parent_span_id", "parentspanid"}


_HTTP_HEADER_KEY = re.compile(r"^(?:[A-Z][a-z0-9]*)(?:-[A-Z][A-Za-z0-9]*)+$|^X-")
_NOT_CONFIG_KEYS = {
    "resulttype",
    "resourcespans",
    "resourcemetrics",
    "spans",
    "traceid",
    "spanid",
}


def _lines(sample: str) -> List[str]:
    return [line for line in sample.splitlines() if line.strip()]


def _share(lines: List[str], matches: Callable[[str], Any]) -> float:
    return sum(1 for line in lines if matches(line)) / len(lines)


def _is_log_line(line: str) -> bool:
    # A klog header states a time and a level (its first letter, #3422).
    if _LOG_LINE.search(line) or KLOG_HEADER.match(line):
        return True
    # logfmt, keys in any order: the line starts with a ``key=value`` token,
    # and a time and a level key are among its first tokens.
    tokens = line.split(None, 5)[:5]
    if not tokens or "=" not in tokens[0]:
        return False
    keys = {tok.split("=", 1)[0].lower() for tok in tokens if "=" in tok}
    return bool(keys & _LOGFMT_TIME) and bool(keys & _LOGFMT_LEVEL)


def _parse_json(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _keys(doc: Any) -> set:
    """Lower-cased keys of a JSON object, or of an array's first object, and
    one level into ``data`` (a query API wraps its result there)."""
    if isinstance(doc, list) and doc and isinstance(doc[0], dict):
        doc = doc[0]
    if not isinstance(doc, dict):
        return set()
    keys = {str(k).lower() for k in doc}
    inner = doc.get("data")
    if isinstance(inner, dict):
        keys |= {str(k).lower() for k in inner}
    return keys


def _is_event(keys: set) -> bool:
    return bool(keys & _TIME_KEYS) and bool(keys & _EVENT_KEYS)


def _systemd_status(sample: str, lines: List[str]) -> bool:
    # One unit report: its header line, then indented fields and a journal
    # tail. The whole paste is the report.
    return bool(_SYSTEMD_HEAD.search(lines[0])) and any(
        _SYSTEMD_FIELD.search(line) for line in lines[1:6]
    )


def _diff_head(sample: str) -> bool:
    # `diff --git`, or a `--- <path>` line followed by a `+++ <path>` line.
    # Plain string tests: a diff's file header is not a frontmatter delimiter,
    # and that grammar's one definition is in faultmaven.utils.frontmatter.
    rows = sample.split("\n")
    for row, after in zip(rows, rows[1:] + [""]):
        if row.startswith("diff --git "):
            return True
        if (
            row.startswith("--- ")
            and row[4:5].strip()
            and after.startswith("+++ ")
            and after[4:5].strip()
        ):
            return True
    return False


def _diff(sample: str, lines: List[str]) -> bool:
    # A unified diff: file headers, a hunk, and mostly diff lines.
    return (
        _diff_head(sample)
        and bool(_HUNK.search(sample))
        and _share(lines, _DIFF_LINE.search) >= 0.5
    )


def _json_rule(sample: str, lines: List[str]) -> bool:
    return _json_document(sample)


def _json_document(text: str) -> bool:
    # A JSON document is config only when its meaning is configuration: a log
    # event (or an array of them), a metrics query result or a trace is left
    # to the log, metrics and trace checks. Read up to JSON_PARSE_CHARS.
    text = text.strip()
    if not text or text[0] not in "{[":
        return False
    doc = _parse_json(text)
    if not isinstance(doc, (dict, list)):
        return False
    keys = _keys(doc)
    return not _is_event(keys) and not keys & _NOT_CONFIG_KEYS


def _line_record(line: str) -> Optional[dict]:
    line = line.strip()
    if not line.startswith("{"):
        return None
    record = _parse_json(line)
    return record if isinstance(record, dict) else None


def _main_stamped(record: dict) -> bool:
    # A time and an event key: a metrics or record dump with a timestamp
    # (``{"timestamp", "metric", "value"}``) is not a log.
    keys = _keys(record)
    return bool(keys & _TIME_KEYS) and bool(keys & _LINE_EVENT_KEYS)


def _http_status(value: Any, no_response: bool = False) -> bool:
    """A 100-599 status, or 0 where the record says no response was sent
    (*no_response*: Envoy's ``response_flags``)."""
    if isinstance(value, dict):
        value = value.get("code")
    if isinstance(value, str) and value.isascii() and value.isdigit():
        value = int(value) if len(value) <= 3 else -1
    return type(value) is int and (100 <= value <= 599 or (no_response and value == 0))


def _timed(rec: dict) -> bool:
    """Whether a record's own (lower-cased) keys stamp it with a time."""
    return bool(rec.keys() & _STRICT_TIME_KEYS) or any(
        "time" in k
        and isinstance(v, str)
        and bool(_ISO_DATETIME.match(v) or _CLF_DATETIME.match(v))
        for k, v in rec.items()
    )


def _strict_event(record: dict) -> bool:
    """A record whose own keys stamp it with a time and whose values mark the
    event it records: a log level; an audit record (Vault, Kubernetes,
    CloudTrail); an HTTP request (verb and status); a Docker, journald or
    CLEF line (#3251)."""
    rec = {str(k).lower(): v for k, v in record.items()}
    keys = set(rec)
    if not _timed(rec) or keys & _SPAN_ONLY_KEYS:
        return False
    for level in (rec[k] for k in _LEVEL_KEYS if k in rec):
        if isinstance(level, str) and (
            (level.lower() in _LOG_LEVELS and keys & _BODY_KEYS)
            or (
                (level.lower() in _LOG_LEVELS or level == "DEFAULT")
                and keys & _LOG_ENTRY_KEYS
            )
        ):
            return True
        if type(level) is int and level in _BUNYAN_LEVELS and "msg" in keys:
            return True
    if keys & {"@mt", "@m"} or {"__realtime_timestamp", "message"} <= keys:
        return True
    if isinstance(rec.get("log"), str) and rec.get("stream") in ("stdout", "stderr"):
        return True
    if str(rec.get("type", "")).lower() in {"request", "response"} and keys & {
        "request",
        "auth",
    }:
        return True
    if "auditid" in keys and keys & {"stage", "requesturi"}:
        return True
    source = rec.get("eventsource")
    if "eventname" in keys and isinstance(source, str):
        if source.endswith(".amazonaws.com"):
            return True
    # Beside a top-level HTTP verb and status, a parent id reads as a flat
    # tracer record of the call, not its access line.
    if keys & _PARENT_SPAN_KEYS:
        return False
    request = rec.get("request")
    verb = any(
        isinstance(rec[k], str) and rec[k] in _HTTP_VERBS
        for k in _HTTP_METHOD_KEYS
        if k in rec
    ) or (isinstance(request, str) and bool(_REQUEST_LINE.match(request)))
    no_response = bool(keys & {"response_flags", "responseflags"})
    return verb and any(
        _http_status(rec[k], no_response)
        for k in _HTTP_STATUS_KEYS | {"responsestatus"}
        if k in rec
    )


def _strict_line(line: str) -> bool:
    record = _line_record(line)
    return record is not None and _strict_event(record)


def _paste_line(line: str) -> bool:
    record = _line_record(line)
    return record is not None and (_main_stamped(record) or _strict_event(record))


def _json_lines_log(sample: str, lines: List[str]) -> bool:
    # One JSON object per line, each stamped with a time and recording an
    # event: structured logs (audit logs, access logs, zap/logrus/bunyan JSON
    # output). A paste is read as before (#2361) or strictly; a paste the
    # first reading typed a log stays one (#3251).
    return len(lines) >= 2 and _share(lines, _paste_line) >= SHAPE_SHARE


def json_lines_log(content: str) -> bool:
    """Whether an uploaded file is a JSON-lines log, by the strict reading
    alone, of its first ``SAMPLE_CHARS``, whatever its extension (#3251). The
    paste reading's generic nouns (``message``, ``event``, any ``type``) also
    mark datasets and event streams, and an upload typed here is accepted
    without asking, so Docker events or CloudEvents pasted are logs and
    uploaded are left to the classifier's other checks."""
    sample = content[:SAMPLE_CHARS]
    lines = _lines(sample)
    return len(lines) >= 2 and _share(lines, _strict_line) >= SHAPE_SHARE


def json_lines_near_miss(content: str) -> bool:
    """Whether an upload the strict reading did not take is still JSON lines
    stamped with a time, the shape of a log in a format the reading does not
    know: the classifier asks rather than types it (#3251)."""
    sample = content[:SAMPLE_CHARS]
    lines = _lines(sample)

    def stamped(line: str) -> bool:
        record = _line_record(line)
        return record is not None and _timed(
            {str(k).lower(): v for k, v in record.items()}
        )

    return len(lines) >= 2 and _share(lines, stamped) >= SHAPE_SHARE


#: Every line end ``str.splitlines`` breaks on, so a cut by this count is a
#: cut by its lines: CR-only and form-feed text included.
_LINE_END = re.compile("\r\n|[\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")


def _first_lines(text: str) -> List[str]:
    """The non-empty lines among ``text``'s first ``MAX_LINES``."""
    end = count = 0
    for m in islice(_LINE_END.finditer(text), MAX_LINES):
        end, count = m.end(), count + 1
    return _lines(text if count < MAX_LINES else text[:end])


def klog_log(content: str) -> bool:
    """Whether an uploaded file is a klog log: klog headers on two thirds of
    the non-empty lines of its first ``SAMPLE_CHARS``, or of the log-line
    rule's window (#3422). Only the header, which no other format writes: the
    paste rule's ISO-and-level and logfmt readings are not asked of an
    upload, whose verdict is accepted without asking."""
    for window in (SAMPLE_CHARS, LOG_LINES_CHARS):
        lines = _first_lines(content[:window])
        if len(lines) >= 2 and _share(lines, KLOG_HEADER.match) >= SHAPE_SHARE:
            return True
    return False


def _log_lines(sample: str, lines: List[str]) -> bool:
    return len(lines) >= 2 and _share(lines, _is_log_line) >= SHAPE_SHARE


def _column_table(sample: str, lines: List[str]) -> bool:
    # ``kubectl get`` and other tools that print a header of capitalised
    # column names separated by two or more spaces, then rows as wide as that
    # header. A paste may hold several tables; each header opens its own.
    if not _TABLE_HEAD.search(lines[0]):
        return False
    width, in_table = 0, 0
    for line in lines:
        cells = len(re.split(r"\s{2,}", line.strip()))
        if _TABLE_HEAD.search(line):
            width = cells
            in_table += 1
        elif width and _COLUMNS.search(line) and cells == width:
            in_table += 1
    return len(lines) >= 2 and in_table / len(lines) >= SHAPE_SHARE


def _curl_verbose(sample: str, lines: List[str]) -> bool:
    # ``curl -v``: ``*`` connection notes, ``>`` request and ``<`` response
    # headers. A tool's trace for people, not timestamped events.
    return len(lines) >= 3 and _share(lines, _CURL_LINE.search) >= SHAPE_SHARE


def _key_value_block(sample: str, lines: List[str]) -> bool:
    # ``.env``, ``openssl x509 -noout -subject -dates``: ``KEY=value`` lines.
    # ``Approved=True <message>`` is a status message and logfmt is a log,
    # not a setting.
    if len(lines) < 2 or any(
        _STATUS_KV.search(line) or _is_log_line(line) for line in lines
    ):
        return False
    return _share(lines, _KEY_VALUE.search) >= SHAPE_SHARE


def _yaml_mapping(sample: str, lines: List[str]) -> bool:
    # A document a YAML parser reads as a mapping, written as one: keys with
    # a single space after the colon, nesting by indentation.
    # - Aligned ``Key:   value`` columns are a tool's report
    #   (``kubectl describe``), not YAML.
    # - A repeated top-level key is not a mapping the parser keeps whole: it
    #   silently drops all but the last (``error: …`` lines).
    # - A flat block of a few ``Name: value`` lines (an error summary) or of
    #   HTTP headers is a message, not a config document: flat config needs
    #   at least five keys, and not header-style ones.
    if len(lines) < 3 or any(_ALIGNED_FIELD.search(line) for line in lines):
        return False
    if _share(lines, _YAML_LINE.search) < SHAPE_SHARE:
        return False
    top = [m.group(1) for m in map(_TOP_KEY.match, lines) if m]
    if len(top) != len(set(top)):
        return False
    nested = any(line.startswith((" ", "\t", "- ")) for line in lines)
    headers = sum(1 for k in top if _HTTP_HEADER_KEY.match(k))
    if not nested and (len(top) < 5 or headers * 2 >= len(top)):
        return False
    # An anchor or alias, or nesting past ``YAML_MAX_DEPTH``, is refused from
    # the parse events before any value is built: merge-key aliases expand
    # exponentially on load (#3116). Such a sample is not claimed.
    try:
        import yaml

        refuse_unbounded_yaml(sample, YAML_MAX_DEPTH)
        doc = yaml.load(sample, Loader=SAFE_LOADER)  # noqa: S506 - a safe loader
    except Exception:
        return False
    return isinstance(doc, dict) and len(doc) >= 1


_Rule = Tuple[str, DataType, int, Callable[[str, List[str]], bool]]

#: Checked in order; the first rule that claims the paste names it. Each reads
#: the paste's first ``window`` characters and the non-empty lines among their
#: first ``MAX_LINES``. The log-line rule
#: reads the first sample as every rule does, then the paste's own lines, so a
#: paste whose first sample is logs is typed as before (#3422).
_RULES: List[_Rule] = [
    ("systemd_status", DataType.COMMAND_OUTPUT, SAMPLE_CHARS, _systemd_status),
    ("diff", DataType.SOURCE_CODE, SAMPLE_CHARS, _diff),
    ("json_document", DataType.STRUCTURED_CONFIG, JSON_PARSE_CHARS, _json_rule),
    ("json_lines_log", DataType.LOGS_AND_ERRORS, SAMPLE_CHARS, _json_lines_log),
    ("log_lines", DataType.LOGS_AND_ERRORS, SAMPLE_CHARS, _log_lines),
    ("log_lines", DataType.LOGS_AND_ERRORS, LOG_LINES_CHARS, _log_lines),
    ("column_table", DataType.COMMAND_OUTPUT, SAMPLE_CHARS, _column_table),
    ("curl_verbose", DataType.COMMAND_OUTPUT, SAMPLE_CHARS, _curl_verbose),
    ("key_value_block", DataType.STRUCTURED_CONFIG, SAMPLE_CHARS, _key_value_block),
    ("yaml_mapping", DataType.STRUCTURED_CONFIG, SAMPLE_CHARS, _yaml_mapping),
]


def paste_shape(content: str) -> Optional[Tuple[DataType, str]]:
    """The type and rule name of the shape that claims this paste, if any.
    Each rule reads its window of the paste (``_RULES``); a window with no
    non-empty line claims nothing."""
    windows: dict = {}
    for name, data_type, window, matches in _RULES:
        if window not in windows:
            sample = content[:window]
            windows[window] = (sample, _first_lines(sample))
        sample, lines = windows[window]
        if lines and matches(sample, lines):
            return data_type, name
    return None
