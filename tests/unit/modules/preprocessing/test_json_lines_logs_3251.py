"""A JSON-lines log is typed a log, uploaded or pasted, whatever its extension
and wherever its first error is (#3251).

Audit and access logs carry their time under keys of their own naming
(Kubernetes ``stageTimestamp``, Envoy ``start_time``) and are mostly
successes, so the classifier's error-word and fixed-key patterns missed them
and a file upload read as metrics at 0.50 and was put to the user. A strict
reading now checks values, not only key names: a time, beside a log level, an
audit record's marks, an HTTP verb and status, or a Docker, journald or CLEF
line's. The classifier asks it of uploaded files, and a paste takes it beside
the #2361 reading, which stays as it was.
"""

from __future__ import annotations

import json

import pytest

from faultmaven.models.api import DataType, SourceMetadata
from faultmaven.modules.preprocessing.classifier import DataClassifier

FILE = SourceMetadata(source_type="file_upload")
PASTE = SourceMetadata(source_type="text_paste")
MINTED = "pasted-content-20261203T081500.txt"


def _iso(i: int) -> str:
    return f"2026-08-02T{(i // 60) % 24:02d}:{i % 60:02d}:20.758613Z"


def _vault(i: int, error: bool) -> str:
    record = {
        "time": _iso(i),
        "type": "response",
        "auth": {"display_name": "approle", "policies": ["ci-deploy"]},
        "request": {"operation": "update", "path": "auth/approle/login"},
        "response": {"auth": {"client_token": "hmac-sha256:ab"}},
    }
    if error:
        record["error"] = "invalid role or secret ID"
    return json.dumps(record)


def _k8s(i: int) -> str:
    return json.dumps(
        {
            "kind": "Event",
            "apiVersion": "audit.k8s.io/v1",
            "level": "Metadata",
            "auditID": f"5b2f{i:04d}-aa",
            "stage": "ResponseComplete",
            "verb": "list",
            "requestURI": "/api/v1/namespaces/default/pods",
            "responseStatus": {"code": 200},
            "requestReceivedTimestamp": _iso(i),
            "stageTimestamp": _iso(i),
        }
    )


def _envoy(i: int) -> str:
    return json.dumps(
        {
            "start_time": _iso(i),
            "method": "GET",
            "path": f"/api/v{i % 3}",
            "response_code": 200,
            "bytes_sent": 512,
            "duration": 12,
            "user_agent": "curl/8.4",
            "upstream_host": "10.1.1.1:8080",
        }
    )


def _lines(make, n: int = 150) -> str:
    return "\n".join(make(i) for i in range(n))


def _typed_a_log(result) -> bool:
    """A log by a reading, not the default a failed classification falls to."""
    return (
        result.data_type == DataType.LOGS_AND_ERRORS
        and not result.classification_failed
    )


def _records(make, n: int = 60) -> str:
    return "\n".join(json.dumps(make(i)) for i in range(n))


LOGS = {
    "vault-error-first.log": ("vault-audit.log", _lines(lambda i: _vault(i, True))),
    "vault-error-first.jsonl": (
        "vault-audit.jsonl",
        _lines(lambda i: _vault(i, True)),
    ),
    "vault-errors-after-60-ok.log": (
        "vault-audit.log",
        _lines(lambda i: _vault(i, i >= 60)),
    ),
    "k8s-audit.log": ("audit.log", _lines(_k8s)),
    "envoy-access.log": ("access.log", _lines(_envoy)),
    "envoy-access.ndjson": ("access.ndjson", _lines(_envoy)),
    "envoy-access-with-a-trace-id.jsonl": (
        "access.jsonl",
        _records(lambda i: {**json.loads(_envoy(i)), "traceId": "ab" * 16}),
    ),
    "app-log-carrying-a-trace-id.log": (
        "app.log",
        _records(
            lambda i: {
                "ts": 1754092800.5 + i,
                "level": "info",
                "msg": "request served",
                "traceId": "ab" * 16,
            }
        ),
    ),
    "bunyan.log": (
        "app.log",
        _records(
            lambda i: {"v": 0, "level": 30, "msg": "ok", "time": _iso(i), "pid": 7}
        ),
    ),
    "gcp-container-default.jsonl": (
        "gcp.jsonl",
        _records(
            lambda i: {
                "severity": "DEFAULT",
                "textPayload": "listening",
                "timestamp": _iso(i),
                "logName": "projects/p/logs/stdout",
            }
        ),
    ),
    "serilog-clef.jsonl": (
        "app.clef",
        _records(lambda i: {"@t": _iso(i), "@mt": "Served {Path}", "Path": "/"}),
    ),
    "docker-json-file.log": (
        "container-json.log",
        _records(
            lambda i: {
                "log": "listening on :8080\n",
                "stream": "stdout",
                "time": _iso(i),
            }
        ),
    ),
    "journald.json": (
        "journal.json",
        _records(
            lambda i: {
                "__REALTIME_TIMESTAMP": str(1754092800000000 + i),
                "PRIORITY": "6",
                "MESSAGE": "Started unit",
                "_SYSTEMD_UNIT": "kubelet.service",
            }
        ),
    ),
    "cloudtrail.jsonl": (
        "cloudtrail.jsonl",
        _records(
            lambda i: {
                "eventVersion": "1.08",
                "eventTime": _iso(i),
                "eventSource": "s3.amazonaws.com",
                "eventName": "GetObject",
                "awsRegion": "us-east-1",
                "eventID": f"e{i}",
            }
        ),
    ),
    "envoy-access-mostly-reset.log": (
        "access.log",
        _records(
            lambda i: {
                "start_time": _iso(i),
                "method": "GET",
                "path": "/",
                "response_code": 0 if i % 4 else 503,
                "response_flags": "UC",
            }
        ),
    ),
    "python-json-logger.json": (
        "app.json",
        _records(
            lambda i: {
                "asctime": f"2026-08-02 00:00:{i % 60:02d},123",
                "levelname": "INFO",
                "name": "app",
                "message": "ok",
            }
        ),
    ),
    "log4j2-json-layout.json": (
        "app.json",
        _records(
            lambda i: {
                "timeMillis": 1754092800000 + i,
                "level": "INFO",
                "loggerName": "app",
                "message": "ok",
            }
        ),
    ),
    "a-second-level-key.jsonl": (
        "app.jsonl",
        _records(
            lambda i: {
                "time": _iso(i),
                "level": "Metadata",
                "severity": "INFO",
                "message": "ok",
            }
        ),
    ),
    "gcp-cloud-audit.json": (
        "audit.json",
        _records(
            lambda i: {
                "protoPayload": {"methodName": "SetIamPolicy"},
                "insertId": f"a{i}",
                "timestamp": _iso(i),
                "severity": "NOTICE",
                "logName": "projects/p/logs/cloudaudit.googleapis.com%2Factivity",
            }
        ),
    ),
    "gcp-load-balancer.json": (
        "lb.json",
        _records(
            lambda i: {
                "httpRequest": {"requestMethod": "GET", "status": 200},
                "severity": "INFO",
                "logName": "projects/p/logs/requests",
                "insertId": f"b{i}",
                "timestamp": _iso(i),
            }
        ),
    ),
    "azure-resource.json": (
        "azure.json",
        _records(
            lambda i: {
                "time": _iso(i),
                "resourceId": "/S/X",
                "category": "AuditEvent",
                "operationName": "VaultGet",
                "level": "Informational",
                "properties": {},
            }
        ),
    ),
    "serilog-json-formatter.json": (
        "app.json",
        _records(
            lambda i: {
                "Timestamp": _iso(i),
                "Level": "Information",
                "MessageTemplate": "Served {Path}",
                "RenderedMessage": "Served /",
            }
        ),
    ),
    "structlog.json": (
        "app.json",
        _records(lambda i: {"timestamp": _iso(i), "level": "info", "event": "served"}),
    ),
    "nginx-json-access.log": (
        "access.log",
        _records(
            lambda i: {
                "time_local": f"02/Aug/2026:00:{i % 60:02d}:01 +0000",
                "remote_addr": "10.0.0.1",
                "request": "GET /healthz HTTP/1.1",
                "status": "200",
            }
        ),
    ),
}


@pytest.mark.unit
@pytest.mark.parametrize("filename,content", LOGS.values(), ids=list(LOGS))
def test_a_json_lines_log_upload_is_a_log(filename, content):
    result = DataClassifier().classify(filename, content, source_metadata=FILE)

    assert result.data_type == DataType.LOGS_AND_ERRORS
    assert result.classification_failed is False


@pytest.mark.unit
@pytest.mark.parametrize("filename,content", LOGS.values(), ids=list(LOGS))
def test_a_json_lines_log_paste_is_a_log(filename, content):
    result = DataClassifier().classify(MINTED, content, source_metadata=PASTE)

    assert result.data_type == DataType.LOGS_AND_ERRORS
    assert result.classification_failed is False


@pytest.mark.unit
def test_a_log_the_patterns_already_typed_keeps_its_confidence():
    """The new test runs after the classifier's own log patterns, so a file
    they type as a log is typed exactly as before."""
    filename, content = LOGS["vault-error-first.log"]

    result = DataClassifier().classify(filename, content, source_metadata=FILE)

    assert result.confidence == pytest.approx(0.94)


# Pastes the #2361 reading types a log by its nouns stay logs: a paste takes
# the strict reading BESIDE it, never in its place.
PASTE_LOGS_KEPT = {
    "docker-events": _records(
        lambda i: {
            "status": "start",
            "id": "c0ffee",
            "Type": "container",
            "Action": "start",
            "time": 1754092800 + i,
        }
    ),
    "cloudevents": _records(
        lambda i: {
            "specversion": "1.0",
            "type": "com.github.pull_request.opened",
            "source": "/repos/x",
            "id": str(i),
            "time": _iso(i),
        }
    ),
    "level-and-message-under-data": _records(
        lambda i: {"ts": 1754092800 + i, "data": {"lvl": "info", "msg": "served"}}
    ),
}


@pytest.mark.unit
@pytest.mark.parametrize("content", PASTE_LOGS_KEPT.values(), ids=list(PASTE_LOGS_KEPT))
def test_a_paste_the_first_reading_typed_a_log_stays_one(content):
    result = DataClassifier().classify(MINTED, content, source_metadata=PASTE)

    assert result.data_type == DataType.LOGS_AND_ERRORS


# Records that share the logs' nouns and are not events; neither reading
# takes them.
NOT_LOGS = {
    "labelled-metric-samples": (
        "m.jsonl",
        _records(
            lambda i: {
                "timestamp": _iso(i),
                "metric": "cpu_usage",
                "host": "web-1",
                "value": i / 100,
            }
        ),
    ),
    "labelled-samples-with-string-tags": (
        "m.jsonl",
        _records(lambda i: {"ts": _iso(i), "host": "web-1", "cpu": 0.4, "mem": 0.7}),
    ),
    "cloudwatch-datapoints": (
        "cw.json",
        _records(lambda i: {"Timestamp": _iso(i), "Average": 42.1, "Unit": "Percent"}),
    ),
    "record-dump-with-created-at": (
        "users.jsonl",
        _records(lambda i: {"id": i, "name": f"u{i}", "created_at": _iso(i)}),
    ),
    "dataset-with-a-time-named-column": (
        "taxi.jsonl",
        _records(
            lambda i: {
                "vendor_id": 2,
                "pickup_datetime": f"2026-08-02 00:{i % 60:02d}:20",
                "passenger_count": 1,
                "store_and_fwd_flag": "N",
            }
        ),
    ),
    "kafka-consumer-dump": (
        "topic.jsonl",
        _records(
            lambda i: {
                "topic": "orders",
                "offset": i,
                "tstype": "create",
                "ts": 1700000000000 + i,
                "key": f"k{i}",
                "payload": "{}",
            }
        ),
    ),
    "zipkin-spans": (
        "zipkin.jsonl",
        _records(
            lambda i: {
                "traceId": "abababababababab",
                "id": f"{i:016x}",
                "name": "get",
                "timestamp": 1700000000000000 + i,
                "duration": 12,
            }
        ),
    ),
    "job-definitions-with-a-schedule-time": (
        "jobs.json",
        _records(lambda i: {"name": f"job{i}", "schedule_time": _iso(i), "on": True}),
    ),
    "jobs-with-a-status-message": (
        "jobs.json",
        _records(
            lambda i: {
                "name": f"job{i}",
                "schedule_time": _iso(i),
                "status": "ok",
                "message": "last run fine",
            }
        ),
    ),
    "orders-with-a-payment-method": (
        "orders.jsonl",
        _records(
            lambda i: {
                "order_id": i,
                "method": "card",
                "status": "shipped",
                "created_time": _iso(i),
            }
        ),
    ),
    "http-server-spans": (
        "spans.jsonl",
        _records(
            lambda i: {
                "timestamp": _iso(i),
                "method": "GET",
                "status_code": 200,
                "span_id": f"s{i}",
                "parent_id": "p",
                "duration_ms": 3,
            }
        ),
    ),
}


@pytest.mark.unit
@pytest.mark.parametrize("source", [FILE, PASTE], ids=["upload", "paste"])
@pytest.mark.parametrize("filename,content", NOT_LOGS.values(), ids=list(NOT_LOGS))
def test_json_lines_that_are_not_events_are_not_logs(source, filename, content):
    name = filename if source is FILE else MINTED

    result = DataClassifier().classify(name, content, source_metadata=source)

    assert not _typed_a_log(result)


# Records the #2361 paste reading takes by a generic noun (``message``,
# ``event``, ``severity``, any ``type``, a key under ``data``). An upload is
# read strictly, so it is not typed a log without being asked (#3251).
NOT_LOG_UPLOADS = {
    "gauge-samples-with-a-type": (
        "g.jsonl",
        _records(lambda i: {"timestamp": _iso(i), "type": "gauge", "value": i}),
    ),
    "samples-whose-type-is-under-data": (
        "g.jsonl",
        _records(lambda i: {"timestamp": _iso(i), "data": {"type": "gauge"}}),
    ),
    "security-findings": (
        "vulns.jsonl",
        _records(
            lambda i: {"id": f"CVE-{i}", "severity": "HIGH", "timestamp": _iso(i)}
        ),
    ),
    "chat-dataset": (
        "chat.json",
        _records(
            lambda i: {"id": i, "timestamp": _iso(i), "message": "hi", "label": "x"}
        ),
    ),
    "commit-list": (
        "commits.json",
        _records(
            lambda i: {
                "sha": f"{i:040x}",
                "author": "dev",
                "message": "fix: retry",
                "timestamp": _iso(i),
            }
        ),
    ),
    "critical-security-findings": (
        "vulns.jsonl",
        _records(
            lambda i: {"id": f"CVE-{i}", "severity": "CRITICAL", "timestamp": _iso(i)}
        ),
    ),
    "lint-results": (
        "lint.jsonl",
        _records(
            lambda i: {"time": _iso(i), "level": "error", "ruleId": "x", "file": "a"}
        ),
    ),
    "audits-table-export": (
        "audits.jsonl",
        _records(lambda i: {"auditID": f"a{i}", "time": _iso(i), "name": "n"}),
    ),
    "outbox-pending-deliveries": (
        "deliveries.jsonl",
        _records(
            lambda i: {
                "created_time": _iso(i),
                "method": "POST",
                "url": "https://x",
                "status": 0,
            }
        ),
    ),
    "analytics-events": (
        "events.jsonl",
        _records(
            lambda i: {"event": "Signed Up", "userId": str(i), "timestamp": _iso(i)}
        ),
    ),
    "service-desk-requests": (
        "tickets.jsonl",
        _records(
            lambda i: {"type": "Request", "created_time": _iso(i), "title": "VPN"}
        ),
    ),
    "event-sourcing-store": (
        "events.jsonl",
        _records(
            lambda i: {
                "eventName": "OrderPlaced",
                "eventSource": "orders",
                "eventTime": _iso(i),
            }
        ),
    ),
}


@pytest.mark.unit
@pytest.mark.parametrize(
    "filename,content", NOT_LOG_UPLOADS.values(), ids=list(NOT_LOG_UPLOADS)
)
def test_an_upload_is_not_a_log_by_a_generic_noun(filename, content):
    result = DataClassifier().classify(filename, content, source_metadata=FILE)

    assert not _typed_a_log(result)


# Values a log key may hold in any JSON: a nested object or a list.
NESTED_VALUES = {
    "level-object": lambda i: {
        "player": i,
        "level": {"id": 3},
        "finished_time": _iso(i),
    },
    "method-object": lambda i: {
        "time": _iso(i),
        "method": {"name": "GET"},
        "status": 200,
    },
    "status-list": lambda i: {"time": _iso(i), "method": "GET", "status": [200]},
    "status-superscript": lambda i: {"time": _iso(i), "method": "GET", "status": "²"},
    "status-5000-digits": lambda i: {
        "time": _iso(i),
        "method": "GET",
        "status": "1" * 5000,
    },
    "status-code-superscript": lambda i: {
        "time": _iso(i),
        "method": "GET",
        "status": {"code": "³"},
    },
}


@pytest.mark.unit
@pytest.mark.parametrize("source", [FILE, PASTE], ids=["upload", "paste"])
@pytest.mark.parametrize("make", NESTED_VALUES.values(), ids=list(NESTED_VALUES))
def test_a_nested_value_under_a_log_key_is_read_not_raised(source, make):
    result = DataClassifier().classify(
        "x.jsonl", _records(make), source_metadata=source
    )

    assert result.data_type is not None


@pytest.mark.unit
def test_json_lines_no_reading_types_are_asked_not_typed_config():
    """A ``.json`` upload of time-stamped JSON lines the strict reading does
    not take is put to the user, logs first, rather than typed config without
    asking (#3251)."""
    _, content = NOT_LOG_UPLOADS["analytics-events"]

    result = DataClassifier().classify("events.json", content, source_metadata=FILE)

    assert result.classification_failed is True
    assert result.suggested_types[0] == DataType.LOGS_AND_ERRORS


@pytest.mark.unit
@pytest.mark.parametrize(
    "filename,source",
    [("notes.md", FILE), ("notes.rst", FILE), ("notes.txt", FILE), (MINTED, PASTE)],
    ids=["md", "rst", "txt", "paste"],
)
def test_a_documentation_extension_or_paste_is_not_asked_as_a_near_miss(
    filename, source
):
    """The near-miss bypasses only the config rules, which never type a
    documentation extension or a paste, so these are not asked logs first."""
    content = "Status: open\nOwner: sre\n" + _records(
        lambda i: {"ts": _iso(i), "user": "u", "amount": i}, 6
    )

    result = DataClassifier().classify(filename, content, source_metadata=source)

    asked_logs_first = result.classification_failed and (
        result.data_type == DataType.LOGS_AND_ERRORS
    )
    assert not asked_logs_first


@pytest.mark.unit
@pytest.mark.parametrize(
    "lines, method",
    [(60, "raw_passthrough"), (250, "classification_failed")],
    ids=["passthrough", "clarification-preview"],
)
async def test_a_near_miss_json_upload_keeps_a_configs_redaction(lines, method):
    """Main typed it config, so its secrets were redacted; asked, it keeps
    that redaction until the user answers (#3251). Its guess is a log, so
    only the types it is put to the user as name a config."""
    from faultmaven.container.providers.infrastructure import create_extractors
    from faultmaven.modules.preprocessing.preprocessing_service import (
        PreprocessingService,
    )

    token = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    content = "\n".join(
        json.dumps({"event": "Signed Up", "api_token": token, "timestamp": _iso(i)})
        for i in range(lines)
    )
    service = PreprocessingService(classifier=DataClassifier(), **create_extractors())

    result = await service.classify_and_extract(
        content=content, filename="events.json", principal="u1"
    )

    assert result.extraction_method == method
    assert token not in result.structural_index
    assert "[REDACTE" in result.structural_index  # a preview line is cut at 240


@pytest.mark.unit
@pytest.mark.parametrize("filename", ["app.jsonl", "app.json"])
@pytest.mark.parametrize(
    "record",
    [
        {"level": "info", "msg": "comment created", "comment_id": "c9"},
        {"levelname": "INFO", "message": "task done", "task_id": "t1"},
        # Sleuth / Brave tracing context, on every line of the log.
        {"level": "INFO", "message": "ok", "traceId": "5c1b", "spanId": "9a"},
    ],
    ids=["comment", "celery-task", "sleuth"],
)
def test_a_log_with_its_own_parent_id_is_a_log(record, filename):
    """A parent id on a log line (an application's own, or a tracer's beside
    its span id) does not make it a span; a parent span key does."""
    content = _records(lambda i: {"time": _iso(i), **record, "parent_id": "p1"})

    result = DataClassifier().classify(filename, content, source_metadata=FILE)

    assert _typed_a_log(result)


@pytest.mark.unit
async def test_a_page_capture_that_may_be_a_config_is_stored_redacted():
    """A shape-valid page capture takes its passthrough as a small upload
    does, and keeps a config's redaction while it may be one (#3251)."""
    from faultmaven.container.providers.infrastructure import create_extractors
    from faultmaven.modules.preprocessing.preprocessing_service import (
        PreprocessingService,
    )

    token = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    content = (
        "[captured_at: 2026-12-01T00:00:00Z]\n## Deploy notice\n"
        "Release v2.3.8 ships tonight.\nContact: ops@example.com\n"
        f"Owner: sre\nToken: {token}\n"
    )
    service = PreprocessingService(classifier=DataClassifier(), **create_extractors())

    result = await service.classify_and_extract(
        content=content,
        filename="capture.txt",
        source_metadata=SourceMetadata(source_type="page_capture"),
        principal="u1",
    )

    assert result.extraction_method == "page_capture_passthrough"
    assert token not in result.structural_index
    assert "[REDACTED]" in result.structural_index


@pytest.mark.unit
def test_a_span_with_a_level_is_not_a_log():
    """A span records its parent; a level beside it does not make it a log."""
    content = _records(
        lambda i: {
            "timestamp": _iso(i),
            "level": "info",
            "operationName": "GET /x",
            "spanId": f"s{i}",
            "parentSpanId": "p",
        }
    )

    result = DataClassifier().classify("spans.jsonl", content, source_metadata=FILE)

    assert not _typed_a_log(result)


@pytest.mark.unit
def test_an_envoy_reset_with_camel_case_flags_is_a_log():
    """No response is status 0 beside Envoy's flags, in either spelling."""
    content = _records(
        lambda i: {
            "start_time": _iso(i),
            "method": "GET",
            "path": "/x",
            "response_code": 0,
            "responseFlags": "UC",
        }
    )

    result = DataClassifier().classify("envoy.json", content, source_metadata=FILE)

    assert _typed_a_log(result)
