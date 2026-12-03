"""A JSON-lines log is typed a log, uploaded or pasted, whatever its extension
and wherever its first error is (#3251).

Audit and access logs carry their time under keys of their own naming
(Kubernetes ``stageTimestamp``, Envoy ``start_time``) and are mostly
successes, so the classifier's error-word and fixed-key patterns missed them
and a file upload read as metrics at 0.50 and was put to the user. The paste
rule's JSON-lines test now reads a time from any key whose name says time and
holds an ISO-8601 date and time; it takes a record with no event key when it
is not a measurement sample; and the classifier asks it of uploaded files too.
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


# Records that share the logs' nouns (a time key, a timestamp, string fields)
# and are not events.
NOT_LOGS = {
    "labelled-metric-samples": (
        "m.jsonl",
        _lines(
            lambda i: json.dumps(
                {
                    "timestamp": _iso(i),
                    "metric": "cpu_usage",
                    "host": "web-1",
                    "value": i / 100,
                }
            )
        ),
    ),
    "wide-metric-samples": (
        "m.jsonl",
        _lines(lambda i: json.dumps({"ts": _iso(i), "cpu": 0.4, "mem": 0.7})),
    ),
    "record-dump-with-created-at": (
        "users.jsonl",
        _lines(lambda i: json.dumps({"id": i, "name": f"u{i}", "created_at": _iso(i)})),
    ),
    "spans-with-epoch-times": (
        "spans.jsonl",
        _lines(
            lambda i: json.dumps(
                {
                    "traceId": "ab",
                    "spanId": str(i),
                    "name": "GET",
                    "startTimeUnixNano": 1700000000000000000 + i,
                }
            ),
            50,
        ),
    ),
}


@pytest.mark.unit
@pytest.mark.parametrize("source", [FILE, PASTE], ids=["upload", "paste"])
@pytest.mark.parametrize("filename,content", NOT_LOGS.values(), ids=list(NOT_LOGS))
def test_json_lines_that_are_not_events_are_not_logs(source, filename, content):
    name = filename if source is FILE else MINTED

    result = DataClassifier().classify(name, content, source_metadata=source)

    assert result.data_type != DataType.LOGS_AND_ERRORS
