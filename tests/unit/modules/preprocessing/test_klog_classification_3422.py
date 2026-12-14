"""#3422: a klog log is typed as logs, whether pasted or uploaded.

Kubernetes components and controller-runtime operators write
``E1213 16:15:03.568834       1 controller.go:167] "msg" key="value"``: a
level letter, a year-less stamp, a thread id and a source location. No shape
rule or upload pattern read that header, and the paste rule judged its
two-thirds share on the paste's first ``SAMPLE_CHARS``. The reported paste was
a ``kubectl describe`` of 58 short lines above 144 long klog lines: 46% log
lines in its head, 71% in the whole, so it went uncertain and was put to the
user.
"""

from __future__ import annotations

import pytest

from faultmaven.models.api import DataType, SourceMetadata
from faultmaven.modules.preprocessing.classifier import DataClassifier
from faultmaven.modules.preprocessing.paste_shapes import (
    LOG_LINES_CHARS,
    SAMPLE_CHARS,
    klog_log,
    paste_shape,
)
from tests.wallclock import assert_linear_growth

pytestmark = pytest.mark.unit

MINTED = "pasted-content-20261214T041202.txt"
PASTE = SourceMetadata(source_type="text_paste")
UPLOAD = SourceMetadata(source_type="file_upload")

PAD = 'error="failed to sign certificate: Vault response 403 permission denied" ' * 4


def _klog(i: int, level: str = "E", tail: str = PAD) -> str:
    return (
        f"{level}1213 {16 + i // 3600 % 8:02d}:{i // 60 % 60:02d}:{i % 60:02d}.568834"
        f'       1 controller.go:167] "re-queuing item due to error" {tail}\n'
    )


DESCRIBE = "".join(
    f"  Field{i}:   value {i}\n" if i % 2 else f"Section{i}:\n" for i in range(58)
)
#: The reported paste's shape: a short describe above long klog lines.
REPORTED = DESCRIBE + "".join(_klog(i) for i in range(144))


def test_the_reported_shape_is_typed_by_the_whole_paste():
    head = REPORTED[:SAMPLE_CHARS]
    head_logs = sum(1 for line in head.splitlines() if line.startswith("E1213"))

    # Positive control: the head alone is mixed, as reported (under 2/3).
    assert head_logs / len([x for x in head.splitlines() if x.strip()]) < 2 / 3
    assert paste_shape(head) is None
    assert paste_shape(REPORTED) == (DataType.LOGS_AND_ERRORS, "log_lines")

    result = DataClassifier().classify(MINTED, REPORTED, source_metadata=PASTE)
    assert result.classification_failed is False
    assert result.data_type == DataType.LOGS_AND_ERRORS


def test_a_klog_paste_with_no_error_word_is_logs():
    content = "".join(
        _klog(i, "I", 'msg="reconciled" kind="Certificate"') for i in range(5)
    )

    assert paste_shape(content) == (DataType.LOGS_AND_ERRORS, "log_lines")


def test_a_kubectl_timestamps_prefix_is_still_a_klog_line():
    content = "".join(
        f"2026-12-13T16:15:{i:02d}.568834Z {_klog(i, 'I', 'msg=ok')}" for i in range(3)
    )

    assert paste_shape(content) == (DataType.LOGS_AND_ERRORS, "log_lines")


@pytest.mark.parametrize(
    "line",
    [
        "E1213 16:15:03 1 controller.go:167] no microseconds",
        "E1213 16:15:03.568834 1 controller.go] no line number",
        "E1213 16:15:03.568834 controller.go:167] no thread",
        "X1213 16:15:03.568834 1 controller.go:167] not a level",
        "E1313 16:15:03.568834 1 controller.go:167] month 13",
        "E1232 16:15:03.568834 1 controller.go:167] day 32",
        "E1213 25:15:03.568834 1 controller.go:167] hour 25",
        "  E1213 16:15:03.568834 1 controller.go:167] indented",
        "see E1213 16:15:03.568834 1 controller.go:167] in prose",
    ],
)
def test_a_near_klog_line_is_not_a_log_line(line):
    content = f"{line}\n" * 4

    assert paste_shape(content) is None
    assert klog_log(content) is False


def test_a_klog_upload_is_logs_without_an_error_word():
    content = "".join(
        _klog(i, "I", 'msg="reconciled" kind="Certificate"') for i in range(30)
    )

    result = DataClassifier().classify(
        "controller.txt", content, source_metadata=UPLOAD
    )

    assert klog_log(content) is True
    assert result.classification_failed is False
    assert result.data_type == DataType.LOGS_AND_ERRORS


def test_an_upload_mostly_not_klog_is_not_typed_by_klog():
    content = _klog(0, "I", "msg=ok") + "The controller restarted.\n" * 3

    assert klog_log(content) is False


def test_a_paste_whose_head_is_logs_but_whole_is_not_is_uncertain():
    """The trade the whole-paste window makes: a paste is typed by what most
    of it is, so a log head above a longer prose tail no longer reads as
    logs (#3422)."""
    logs = "".join(_klog(i, "I", "msg=ok") for i in range(400))
    prose = "The rollout paused while the team checked the issuer.\n" * 2 * 400
    content = logs + prose

    assert paste_shape(content[:SAMPLE_CHARS]) is not None  # control
    assert paste_shape(content) is None


def test_the_log_line_rule_reads_no_further_than_its_window():
    logs = "".join(_klog(i) for i in range(LOG_LINES_CHARS // len(_klog(0)) + 1))
    content = logs[:LOG_LINES_CHARS] + "The rollout paused.\n" * 500_000

    assert len(content) > 2 * LOG_LINES_CHARS
    assert paste_shape(content) == (DataType.LOGS_AND_ERRORS, "log_lines")


@pytest.mark.performance
def test_the_log_line_rule_is_linear_up_to_its_window():
    def payload(n: int) -> str:
        """``n`` characters of a describe above klog lines, two thirds klog."""
        body = (DESCRIBE + "".join(_klog(i) for i in range(n // 200 + 1)))[:n]
        return body[: body.rfind("\n") + 1]

    assert_linear_growth(
        paste_shape,
        payload,
        small=LOG_LINES_CHARS // 64,
        step=8,
        max_escalations=0,
        undecided_repeats=2,
        label="paste_shape over a describe above klog lines",
    )
