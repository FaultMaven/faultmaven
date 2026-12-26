"""A worker's answer is read under its slot and dropped with it (#3128).

``container_memory`` multiplies each answer's hold by its pool's slots, which
is a bound only while no code holds a whole answer past the release. The Tier 1
results, their stored extracts and their yield are ``main``'s at ``225a01b49``,
captured by running the drivers here on its code
(``tier1_results_oracle_225a01b49.json``), never typed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import tracemalloc
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from faultmaven.api.dependencies import container_memory_status
from faultmaven.config.settings import get_settings
from faultmaven.container.providers.infrastructure import create_extractors
from faultmaven.infrastructure import worker_process
from faultmaven.models.api import DataType
from faultmaven.modules.agent.tools import search_file_worker
from faultmaven.modules.agent.tools.search_file_tool import SearchFileTool
from faultmaven.modules.knowledge.domain.services import runbook_gate
from faultmaven.modules.preprocessing import preprocessing_service as ps
from faultmaven.modules.preprocessing.classifier import DataClassifier
from faultmaven.modules.preprocessing.extractors.protocol import ExtractResult
from tests.unit.modules.preprocessing import extraction_stubs as stubs

pytestmark = pytest.mark.unit

MIB = 1024 * 1024
_ORACLE = Path(__file__).parent / "tier1_results_oracle_225a01b49.json"


def _service(**overrides) -> ps.PreprocessingService:
    return ps.PreprocessingService(
        classifier=DataClassifier(), **{**create_extractors(), **overrides}
    )


def _relaxed(monkeypatch, retry: bool = True) -> None:
    """Every Tier 1 wait past any load's, and the sanity retry as given."""
    for bound in ("START", "TRANSFER_BASE", "TIMEOUT", "SLOT_WAIT"):
        monkeypatch.setattr(ps, f"TIER1_{bound}_SECONDS", 60)
    monkeypatch.setattr(ps, "_tier1_slots_state", None)
    monkeypatch.setattr(
        get_settings().preprocessing, "extractor_retry_enabled", retry, raising=True
    )


# -- the results are main's ---------------------------------------------------

_LOG = "".join(
    f"2026-11-08T10:{n // 60:02d}:{n % 60:02d}Z "
    f"{'ERROR' if n % 9 == 0 else 'INFO'} payment svc-{n % 5} upstream 10.0.0.{n % 7}\n"
    for n in range(400)
)
_CONFIG = "".join(f"svc{n}:\n  port: {8000 + n}\n" for n in range(150))
_SECRET = "password: hunter22xyz\n"


def _spans(count: int) -> str:
    spans = [
        {
            "traceID": "a1b2c3d4",
            "spanID": f"{n:016x}",
            "operationName": f"op{n % 3}",
            "duration": 1000 * (n + 1),
            "startTime": 1762600000000000 + n,
            "process": {"serviceName": "svc"},
        }
        for n in range(count)
    ]
    return json.dumps({"data": [{"traceID": "a1b2c3d4", "spans": spans}]}, indent=1)


def _table(head: str, row: str, count: int) -> str:
    return head + "\n" + "".join(row.format(n=n) + "\n" for n in range(1, count))


def _row(data_type: str, content: str, retry: bool = True, **stubbed):
    """An upload of ``data_type``, with stubs in place of extractors, the
    sanity retry on or off."""
    return DataType(data_type), content, stubbed, retry


_METRICS = "metrics_and_performance"
_ROWS = {
    "logs": _row("logs_and_errors", _LOG),
    "config": _row("structured_config", _CONFIG + _SECRET),
    "metrics": _row(
        _METRICS,
        _table("timestamp,cpu,mem", "2026-11-08T10:00:00Z,{n}.5,{n}", 300),
    ),
    "text": _row("unstructured_text", "Error: connection refused to db:5432\n" * 300),
    "source": _row(
        "source_code", _table("import os", "def f{n}(a):\n    return a\n", 90)
    ),
    "visual": _row("visual_evidence", "grafana panel 支付\n" * 6_000),
    "trace": _row("trace_data", _spans(40)),
    "profile": _row(
        "profiling_data",
        _table(
            "   ncalls  tottime  percall  cumtime  percall filename:lineno(function)",
            "     {n}    0.{n:03d}    0.001    1.{n:03d}    0.002 app.py:{n}(f{n})",
            250,
        ),
    ),
    "error-report": _row(
        "error_report",
        _table(
            "Traceback (most recent call last):",
            '  File "/app/c.py", line {n}, in call\n    go()',
            120,
        )
        + "TimeoutError: upstream timed out\n",
    ),
    "documentation": _row(
        "documentation", _table("# Runbook", "## Step {n}\n\nRun `kubectl p{n}`.\n", 70)
    ),
    "command": _row(
        "command_output",
        _table(
            "Filesystem     1K-blocks     Used Available Use% Mounted on",
            "/dev/sda{n}  51474912 48967424   2507488  96% /m{n}",
            220,
        ),
    ),
    "unparsed": _row(
        "command_output",
        _table(
            "NAME          TYPE        PORT(S)",
            "svc-{n:04d}      ClusterIP   {n}/TCP",
            400,
        ),
    ),
    "unparsed-config": _row("structured_config", _CONFIG + "a: 1\na: 2\n" + _SECRET),
    "unparsed-map-cut": _row(
        "structured_config", _SECRET + _LOG, config_extractor=stubs.Unparsed()
    ),
    "past-the-bound": _row(
        "logs_and_errors", _LOG, logs_extractor=stubs.PastTheBound()
    ),
    "past-the-bound-no-retry": _row(
        "logs_and_errors", _LOG, retry=False, logs_extractor=stubs.PastTheBound()
    ),
    "retry-wins": _row(
        _METRICS,
        _LOG,
        metrics_extractor=stubs.DegenerateWithASurrogate(),
        text_extractor=stubs.PastTheBound(),
    ),
    "retry-wins-unparsed": _row(
        _METRICS,
        _SECRET + _LOG,
        metrics_extractor=stubs.DegenerateMetrics(),
        text_extractor=stubs.Unparsed(),
    ),
    "retry-exhausted": _row(
        _METRICS,
        _LOG,
        metrics_extractor=stubs.DegenerateMetrics(),
        text_extractor=stubs.Empty(),
        documentation_extractor=stubs.Empty(),
    ),
    "failed-sanity-no-retry": _row(
        _METRICS, _LOG, retry=False, metrics_extractor=stubs.DegenerateMetrics()
    ),
}


def _short(value):
    """``value`` with each long string as its length and digest."""
    if isinstance(value, dict):
        return {k: _short(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_short(v) for v in value]
    if isinstance(value, str) and len(value) > 100:
        return [len(value), hashlib.sha256(value.encode()).hexdigest()[:16]]
    return value


async def _observed(name: str, monkeypatch) -> dict:
    """What ``main`` is compared on: the whole result, times and its random id
    aside, and what the yield metric observed."""
    data_type, content, overrides, retry = _ROWS[name]
    _relaxed(monkeypatch, retry)
    seen: list = []
    metric = SimpleNamespace(
        labels=lambda data_type: SimpleNamespace(
            observe=lambda ratio: seen.append([data_type, ratio])
        )
    )
    monkeypatch.setattr(ps, "PREPROCESSING_EXTRACTION_YIELD_RATIO", metric)
    result = await _service(**overrides).classify_and_extract(
        content, "upload.txt", user_override=data_type, principal="u1"
    )
    dumped = result.model_dump(mode="json")
    del dumped["temp_id"], dumped["processing_time_ms"]
    attempts = dumped["extraction_metadata"]["evidence_metadata"]["extractor"]
    for attempt in attempts["attempts"]:
        del attempt["duration_ms"]
    return {"result": _short(dumped), "yield": seen}


@pytest.mark.parametrize("name", _ROWS)
async def test_a_tier1_result_is_mains(name, monkeypatch):
    oracle = json.loads(_ORACLE.read_text())
    assert oracle["captured_at"].startswith("225a01b49")

    assert await _observed(name, monkeypatch) == oracle["rows"][name]


# -- eight answers over two slots ----------------------------------------------


def _answer(output: int, file_extract: str, **meta) -> list[bytes]:
    """A worker's two parts, at most ``output`` bytes, the first holding one
    astral character, so this process holds it at 4 bytes a character."""
    room = output - 2 * len(file_extract) - 200
    result = ExtractResult(file_extract, "\U0001f600" + "x" * room, meta)
    parts = [result.to_json().encode(), file_extract.encode()]
    assert output - 200 < sum(map(len, parts)) <= output
    return parts


def _traced() -> int:
    return tracemalloc.get_traced_memory()[0]


@pytest.fixture
def tracing():
    tracemalloc.start()
    yield
    tracemalloc.stop()


async def test_eight_uploads_over_two_slots_hold_what_two_slots_do(
    monkeypatch, tracing
):
    """Each upload's first extractor fails its sanity check, so each waits for
    a second slot, and no alternative runs until all eight have answered. The
    answers' traced peak is within the term the status counts for two slots,
    and what is left of the eight while they wait is under one answer."""
    output = 2 * MIB
    _relaxed(monkeypatch)
    monkeypatch.setattr(ps, "TIER1_SLOTS", 2)
    phases, memory, _ = ps.tier1_limits(10)
    monkeypatch.setattr(ps, "tier1_limits", lambda mb: (phases, memory, output))
    degenerate = _answer(output, stubs.DegenerateMetrics.FILE_EXTRACT)
    text = stubs.TextFindings.FILE_EXTRACT
    all_answered, answered, waiting = asyncio.Event(), [], []

    async def run(_module, request, **_):
        if request["extractor"].endswith("MetricsAndPerformanceExtractor"):
            await asyncio.sleep(0)
            answered.append(request)
            if len(answered) == 8:
                all_answered.set()
            return worker_process.WorkerEnd(result=[p.decode() for p in degenerate])
        await all_answered.wait()
        waiting.append(_traced() - base)
        return worker_process.WorkerEnd(result=[ExtractResult(text).to_json(), text])

    monkeypatch.setattr(worker_process, "run", run)
    service = _service()
    base = _traced()
    tracemalloc.reset_peak()

    results = await asyncio.gather(
        *(
            service.classify_and_extract(
                _LOG,
                f"{n}.csv",
                user_override=DataType.METRICS_AND_PERFORMANCE,
                principal=f"user-{n}",
            )
            for n in range(8)
        )
    )

    peak = tracemalloc.get_traced_memory()[1] - base
    for result in results:
        meta = result.extraction_metadata
        attempts = meta["evidence_metadata"]["extractor"]["attempts"]
        assert [a["sanity_passed"] for a in attempts] == [False, True]
        assert "busy_fallback" not in meta
    assert len(answered) == len(waiting) == 8
    assert peak <= 2 * ps.TIER1_ANSWER_HOLD * output
    assert max(waiting) < output


async def test_an_unparsed_answer_is_dropped_before_its_uploads_redaction(
    monkeypatch, tracing
):
    """The redaction of the upload kept in the extract's place can take
    seconds: it runs with the slot free and nothing of the answer but its cut
    ``search_map`` and its ``file_meta`` held."""
    output = 2 * MIB
    _relaxed(monkeypatch)
    parts = _answer(output, "fragment", unparsed="no reader")

    async def run(*_, **__):
        return worker_process.WorkerEnd(result=[p.decode() for p in parts])

    monkeypatch.setattr(worker_process, "run", run)
    redacting, release, kept_upload = (
        threading.Event(),
        threading.Event(),
        ps.kept_upload,
    )

    def blocked(*args, **kwargs):
        redacting.set()
        assert release.wait(60)
        return kept_upload(*args, **kwargs)

    monkeypatch.setattr(ps, "kept_upload", blocked)
    service = _service(config_extractor=stubs.Unparsed())
    base = _traced()
    upload = asyncio.create_task(
        service.classify_and_extract(
            _LOG, "a.yaml", user_override=DataType.STRUCTURED_CONFIG, principal="u1"
        )
    )
    try:
        assert await asyncio.to_thread(redacting.wait, 60)
        held, locked = _traced() - base, ps._tier1_slots()._held["u1"]
    finally:
        release.set()
    result = await upload

    assert result.extraction_metadata["unparsed"] == "no reader"
    assert locked == 0
    assert held < output


# -- the gate's and a search's answers -----------------------------------------


class _RecordingSlots:
    """One slot, whose release is recorded beside the reads."""

    def __init__(self, order: list) -> None:
        self._order = order

    async def acquire(self, *_key) -> None: ...

    def release(self, *_key) -> None:
        self._order.append("release")


def _answers_with(monkeypatch, parts: list[str]) -> None:
    async def run(*_, **__):
        return worker_process.WorkerEnd(result=parts)

    monkeypatch.setattr(worker_process, "run", run)


@pytest.mark.parametrize(
    "call, checks",
    [
        (runbook_gate.avalidate_and_score, 1),
        (runbook_gate.aenforce_runbook_quality, 2),
    ],
    ids=["score", "enforce"],
)
async def test_the_gate_builds_its_results_before_the_release(
    call, checks, monkeypatch
):
    order: list[str] = []
    monkeypatch.setattr(runbook_gate, "_gate_slots", lambda: _RecordingSlots(order))
    built = SimpleNamespace(model_validate=lambda value: order.append("read"))
    monkeypatch.setattr(runbook_gate, "ValidationResult", built)
    monkeypatch.setattr(runbook_gate, "QualityScore", built)
    answer = {"validation": {}, "quality": {}, "refused": None}
    _answers_with(monkeypatch, [json.dumps([answer] * checks)])

    await call("body", principal="u1")

    assert order[-1] == "release" and "read" in order


async def test_a_count_lists_the_workers_lines_uncopied(monkeypatch):
    """``matched_lines`` holds the answer's own strings, read before the
    release: nothing copies them after it."""
    order: list[str] = []
    monkeypatch.setattr(
        worker_process, "loop_slots", lambda *_: (None, _RecordingSlots(order))
    )
    content = "INFO a\nERROR b\nERROR c"
    parts = search_file_worker.answer_parts(
        search_file_worker.regex_lines(content, "ERROR", 200)
    )
    _answers_with(monkeypatch, parts)
    read_answer = search_file_worker.read_answer
    monkeypatch.setattr(
        search_file_worker,
        "read_answer",
        lambda got: (order.append("read"), read_answer(got))[1],
    )
    tool = SearchFileTool()
    resolved = (content, "a.log", "a.log", MagicMock())

    async def resolve(*_):
        return resolved

    monkeypatch.setattr(tool, "_resolve_evidence_content", resolve)
    result = await tool.execute_with_context(
        {
            "evidence_id": "ev",
            "query": "ERROR",
            "search_type": "regex",
            "output_format": "count",
        },
        SimpleNamespace(user_id="u1", in_memory_case=None),
    )

    lines = result.data["matched_lines"]
    assert lines == ["2: ERROR b", "3: ERROR c"]
    assert all(line is part for line, part in zip(lines, parts[1:]))
    assert order == ["read", "release"]


# -- what outlives a slot is named ----------------------------------------------


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("reload", [False, True])
def test_the_status_names_the_held_answers_always(workers, reload):
    status = container_memory_status(
        SimpleNamespace(
            server=SimpleNamespace(workers=workers, reload=reload),
            upload=SimpleNamespace(max_upload_size_mb=10),
        )
    )
    assert "held_answers" in status.unbounded_terms
