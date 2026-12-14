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
    MAX_LINES,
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


class _Counting:
    """A pattern that records each line it is asked to match."""

    def __init__(self, pattern, seen: list):
        self._pattern, self._seen = pattern, seen

    def match(self, line, *args):
        self._seen.append(line)
        return self._pattern.match(line, *args)


GO_PANIC = (
    "panic: runtime error: invalid memory address\n\ngoroutine 1 [running]:\n"
    + ("main.reconcile(0xc000123456)\n\t/src/controller/reconcile.go:167 +0x1d\n" * 200)
)
JAVA_TRACE = "java.lang.IllegalStateException: issuer not ready\n" + (
    "\tat io.cert.Issuer.sign(Issuer.java:88)\n" * 400
)


@pytest.mark.parametrize("tail", [GO_PANIC, JAVA_TRACE], ids=["go-panic", "java-trace"])
def test_log_lines_above_a_longer_stack_trace_stay_logs(tail):
    """A paste whose first sample is logs is typed as on main, whatever its
    whole holds: the whole is read only when the first sample is not logs."""
    content = "".join(_klog(i, "E", "msg=failed") for i in range(300)) + tail

    whole = [x for x in content.splitlines() if x.strip()]
    assert sum(x.startswith("E1213") for x in whole) / len(whole) < 2 / 3  # control
    assert paste_shape(content) == (DataType.LOGS_AND_ERRORS, "log_lines")


def test_a_paste_neither_logs_in_its_head_nor_in_its_whole_is_unclaimed():
    prose = "The rollout paused while the team checked the issuer.\n" * 400
    content = prose + "".join(_klog(i, "I", "msg=ok") for i in range(300))

    assert paste_shape(content) is None


def test_the_reported_shape_uploaded_as_a_file_is_logs():
    """``klog_log`` reads an upload as the paste rule does: its first sample,
    then its own lines."""
    result = DataClassifier().classify(
        "controller.txt", REPORTED, source_metadata=UPLOAD
    )

    assert klog_log(REPORTED[:SAMPLE_CHARS]) is False  # control: the head alone
    assert result.classification_failed is False
    assert result.data_type == DataType.LOGS_AND_ERRORS


def test_the_log_line_rule_reads_no_further_than_its_window():
    logs = "".join(_klog(i) for i in range(LOG_LINES_CHARS // len(_klog(0)) + 1))
    content = DESCRIBE + logs[: LOG_LINES_CHARS - len(DESCRIBE)]
    content += "The rollout paused.\n" * 500_000

    assert len(content) > 2 * LOG_LINES_CHARS
    assert paste_shape(content) == (DataType.LOGS_AND_ERRORS, "log_lines")


@pytest.mark.parametrize("end", ["\n", "\r", "\u2028", "\x0c"])
def test_a_rule_reads_at_most_max_lines_of_its_window(monkeypatch, end):
    """The cost bound on the event loop: however many short lines a 2 MB
    paste holds, ended by any line end ``splitlines`` breaks on, the log-line
    rule reads at most ``MAX_LINES`` of them past the first sample's."""
    from faultmaven.modules.preprocessing import paste_shapes

    calls = []
    real = paste_shapes._is_log_line

    def counting(line):
        calls.append(line)
        return real(line)

    monkeypatch.setattr(paste_shapes, "_is_log_line", counting)
    short = f"ab{end}" * 700_000

    assert paste_shape(short) is None
    # Two rules read the first sample's lines (as on main), one the window's.
    assert 0 < len(calls) <= MAX_LINES + 2 * (SAMPLE_CHARS // 3 + 1)

    # The upload path reads the same windows, so the same bound.
    klog = []
    monkeypatch.setattr(
        paste_shapes, "KLOG_HEADER", _Counting(paste_shapes.KLOG_HEADER, klog)
    )
    assert klog_log(short) is False
    assert 0 < len(klog) <= MAX_LINES + SAMPLE_CHARS // 3 + 1

    # The cap decides: logs on the first MAX_LINES lines, prose after them.
    lines = DESCRIBE + "".join(_klog(i, "I", "msg=ok") for i in range(MAX_LINES))
    assert paste_shape(lines + "The rollout paused.\n" * MAX_LINES) == (
        DataType.LOGS_AND_ERRORS,
        "log_lines",
    )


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
