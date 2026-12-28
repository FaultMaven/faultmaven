"""A closed collector never exposes a value outside its declared sets (#2749).

Under tests such a value raises and fails the test that passed it, even where
the producer swallows the raise; in production it is recorded as ``other`` and
logged once. Each set declared away from its producer is tied to it below.
"""

import importlib
import inspect
import logging
import os
import pkgutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from redis import exceptions as redis_exceptions
from sqlalchemy import exc as sa_exc

from faultmaven.core.investigation import confidence_repair, schemas
from faultmaven.core.investigation import reliability_metrics as reliability
from faultmaven.core.investigation.milestone_engine.cause_state import (
    _resolve_chat_provider_name,
)
from faultmaven.infrastructure.llm import dispatch, usage_ledger
from faultmaven.infrastructure.llm.providers.registry import PROVIDER_SCHEMA
from faultmaven.infrastructure.observability import evidence_metrics, tracing
from faultmaven.infrastructure.security.model_content import (
    BAD_ID,
    BAD_ROLE,
    BAD_SHAPE,
    FORGED,
    NOT_MODEL_OUTPUT,
    NOT_TEXT,
    RAW,
    UNKNOWN_KEY,
    UNKNOWN_KWARG,
    ContentViolation,
)
from faultmaven.infrastructure.shims import metrics
from faultmaven.modules.agent import tools
from faultmaven.modules.agent.tools.base import AgentTool
from faultmaven.modules.auth.domain.services import auth_service
from faultmaven.modules.auth.infrastructure.metrics import revocation_metrics
from faultmaven.modules.knowledge.domain.services import document_preprocessor
from faultmaven.modules.knowledge.domain.services.knowledge_service import (
    KnowledgeService,
)
from faultmaven.modules.preprocessing import extractors
from tests import undeclared_label_values

pytest_plugins = ["pytester"]

pytestmark = pytest.mark.unit

REPO_ROOT = str(Path(undeclared_label_values.__file__).resolve().parents[1])


class _Collector:
    """The collector inside the wrapper: keeps what ``labels`` was given."""

    def __init__(self):
        self.children = []

    def labels(self, *args, **kwargs):
        self.children.append(args or kwargs)
        return MagicMock()


@pytest.fixture
def seen(monkeypatch):
    """Replace a closed collector's inner one, and return what reaches it."""

    def swap(closed):
        inner = _Collector()
        monkeypatch.setattr(closed, "_closed_metric", inner)
        return inner.children

    return swap


def _closed(inner=None):
    sets = {"a": frozenset({"x", "other"}), "b": frozenset({"1", "other"})}
    return metrics.ClosedMetric(inner or _Collector(), "fm2749_total", sets)


# --- production ---------------------------------------------------------------


def test_production_records_other_and_logs_once(metrics_in_production_mode, caplog):
    closed = _closed()
    with caplog.at_level(logging.WARNING, metrics.logger.name):
        closed.labels("y", 1)
        closed.labels(a="y", b=1)
        closed.labels(a="x", b="a value, with spaces")
    assert closed._closed_metric.children == [
        ("other", "1"),
        {"a": "other", "b": "1"},
        {"a": "x", "b": "other"},
    ]
    assert [r.getMessage() for r in caplog.records] == [
        "metric_label_undeclared: fm2749_total got a of 1 characters, "
        "recorded as other",
        "metric_label_undeclared: fm2749_total got b of 20 characters, "
        "recorded as other",
    ]


@pytest.mark.parametrize(
    "value",
    [
        # Joined here, so no scanner reads a key in this file.
        "sk" + "-" + "Zq7" * 12,
        "eyJ" + "Zq7" * 6 + "." + "Zq7" * 6 + "." + "Zq7" * 6,
        "hunter2 with spaces",
        "Zq7" * 400,
        "Zq7\nZq7\x00",
        ["Zq7"],
    ],
    ids=["key", "token", "spaces", "long", "control", "not-a-string"],
)
def test_a_logged_line_never_holds_the_value(metrics_in_production_mode, caplog, value):
    with caplog.at_level(logging.DEBUG):
        _closed().labels(value, "1")
        _closed().labels(a=value, b="1")
    (record,) = caplog.records
    assert record.args == ("fm2749_total", "a", len(str(value)), "other")
    line = record.getMessage()
    assert f"{len(str(value))} characters" in line
    for part in ("Zq7", "hunter2", "spaces", str(value)):
        assert part not in line


def test_two_long_values_are_two_lines(metrics_in_production_mode, caplog):
    with caplog.at_level(logging.WARNING, metrics.logger.name):
        for value in ("z" * 400 + "1", "z" * 400 + "2"):
            _closed().labels(value, "1")
    assert len(caplog.records) == 2


def test_production_never_fails_its_caller(metrics_in_production_mode):
    class Unprintable:
        def __str__(self):
            raise RuntimeError("no")

    class Unhashable(str):
        __hash__ = None

        def __str__(self):
            return self

    closed = _closed()
    closed.labels(a=Unprintable(), b=None)
    closed.labels(a=Unhashable("y"), b=Unhashable("1"))
    assert closed._closed_metric.children == [
        {"a": "other", "b": "other"},
        {"a": "other", "b": "1"},
    ]


def test_the_lines_kept_are_bounded(metrics_in_production_mode, monkeypatch, caplog):
    monkeypatch.setattr(metrics, "_MAX_LOGGED", 2)
    with caplog.at_level(logging.WARNING, metrics.logger.name):
        for value in ("p", "q", "r"):
            _closed().labels(value, "1")
    assert len(caplog.records) == 2


# --- tests --------------------------------------------------------------------


@pytest.mark.parametrize("args, kwargs", [(("y", "1"), {}), ((), {"a": "y", "b": "1"})])
def test_a_test_is_refused_the_value(request, args, kwargs):
    with pytest.raises(metrics.UndeclaredLabelValue, match="a='y'"):
        _closed().labels(*args, **kwargs)
    assert undeclared_label_values.take(request.node.nodeid) == [
        "fm2749_total: a='y' is not a declared value"
    ]


def test_a_value_is_the_test_that_recorded_it(request, monkeypatch):
    monkeypatch.setattr(undeclared_label_values, "current_test", "an earlier test")
    with pytest.raises(metrics.UndeclaredLabelValue):
        _closed().labels("y", "1")
    assert undeclared_label_values.take(request.node.nodeid) == []
    assert len(undeclared_label_values.take("an earlier test")) == 1


_CHILD_TESTS = """
from types import SimpleNamespace as NS

from faultmaven.infrastructure.observability.evidence_metrics import (
    record_triage_escalation_if_same_turn,
)


def _record(tool):
    return record_triage_escalation_if_same_turn(
        NS(collected_at_turn=1, source_type="logs"),
        NS(progress=NS(current_turn=1)),
        tool,
    )


def test_an_undeclared_value_its_producer_swallows():
    assert _record("no_such_tool") is False


def test_a_declared_value():
    assert _record("search_file") is True


def test_production_mode(metrics_in_production_mode):
    assert _record("no_such_tool") is True
"""


@pytest.mark.parametrize("enabled", ["false", "true"])
def test_a_swallowed_value_still_fails_its_test(pytester, monkeypatch, enabled):
    monkeypatch.setenv("PYTHONPATH", REPO_ROOT)
    monkeypatch.setenv("ENABLE_METRICS", enabled)
    pytester.makepyfile(_CHILD_TESTS)
    result = pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", "-p", "tests.conftest", timeout=600
    )
    # The value is refused in the call; the autouse check fails the teardown.
    result.assert_outcomes(passed=3, errors=1)
    result.stdout.fnmatch_lines(
        ["*ERROR at teardown of test_an_undeclared_value_its_producer_swallows*"]
    )
    result.stdout.fnmatch_lines(["*tool='no_such_tool' is not a declared value*"])


def test_a_process_without_conftest_is_in_production_mode():
    script = (
        "from faultmaven.infrastructure.shims import metrics\n"
        "assert metrics.undeclared_value_recorder is None\n"
        "c = metrics.Counter('fm2749_total', 'd', ['a'], label_values={'a': ['x']})\n"
        "c.labels(a='y').inc()\n"
        "print('counted')\n"
    )
    env = {**os.environ, "PYTHONPATH": REPO_ROOT, "FAULTMAVEN_SKIP_DOTENV": "1"}
    done = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.stdout.strip().endswith("counted"), done.stderr[-2000:]
    assert (
        "fm2749_total got a of 1 characters, recorded as other"
        in done.stdout + done.stderr
    )


# --- the wrapper --------------------------------------------------------------


def test_wrong_label_names_answer_as_in_the_client_library(monkeypatch):
    prometheus_client = pytest.importorskip("prometheus_client")
    monkeypatch.setenv("ENABLE_METRICS", "true")
    closed = metrics.Counter(
        "fm2749_names_total",
        "d",
        ["a", "b"],
        label_values={"a": ["x"], "b": ["1"]},
        registry=prometheus_client.CollectorRegistry(),
    )
    for args, kwargs in ((("x",), {}), ((), {"a": "x"}), (("x",), {"b": "1"})):
        with pytest.raises(ValueError) as wrapped:
            closed.labels(*args, **kwargs)
        with pytest.raises(ValueError) as plain:
            closed._closed_metric.labels(*args, **kwargs)
        assert str(wrapped.value) == str(plain.value)
    assert type(wrapped.value) is ValueError


def test_the_wrapper_passes_the_collector_through(monkeypatch):
    prometheus_client = pytest.importorskip("prometheus_client")
    monkeypatch.setenv("ENABLE_METRICS", "true")
    registry = prometheus_client.CollectorRegistry()
    closed = metrics.Gauge(
        "fm2749_passed", "d", ["a"], label_values={"a": ["x"]}, registry=registry
    )
    assert metrics.is_real(closed) and closed._name == "fm2749_passed"
    closed.labels(a="x").set(3)
    assert registry.get_sample_value("fm2749_passed", {"a": "x"}) == 3
    closed.remove("x")
    assert registry.get_sample_value("fm2749_passed", {"a": "x"}) is None
    monkeypatch.setenv("ENABLE_METRICS", "false")
    off = metrics.Gauge("fm2749_off", "d", ["a"], label_values={"a": ["x"]})
    assert isinstance(off, metrics.ClosedMetric) and not metrics.is_real(off)


def test_a_live_set_admits_what_was_added_after_the_declaration(request):
    names = metrics.LiveValues()
    closed = metrics.Counter(
        "fm2749_live_total", "d", ["a"], label_values={"a": names}, sparse="open"
    )
    with pytest.raises(metrics.UndeclaredLabelValue):
        closed.labels(a="late")
    undeclared_label_values.take(request.node.nodeid)
    names.add("late")
    closed.labels(a="late").inc()


# --- each set against its producer --------------------------------------------


def _modules(package):
    for info in pkgutil.iter_modules(package.__path__, f"{package.__name__}."):
        yield importlib.import_module(info.name)


def test_the_tool_names_are_the_tools():
    names = {
        cls.name.fget(MagicMock(spec=cls))
        for module in _modules(tools)
        for cls in vars(module).values()
        if inspect.isclass(cls)
        and issubclass(cls, AgentTool)
        and not inspect.isabstract(cls)
    }
    assert names | {"unknown"} == set(reliability.TOOL_NAMES)


def _models():
    return [
        c
        for c in vars(schemas).values()
        if inspect.isclass(c)
        and issubclass(c, schemas.BaseModel)
        and c.__module__ == schemas.__name__
    ]


def test_the_response_schemas_are_the_engines():
    abstract = {schemas.BaseInteractionResponse, schemas.OpenCaseResponse}
    responses = {
        c.__name__
        for c in _models()
        if issubclass(c, schemas.BaseInteractionResponse) and c not in abstract
    }
    assert responses == set(reliability.RESPONSE_SCHEMAS)


def test_the_repaired_fields_are_those_the_validators_report(monkeypatch):
    reported = set()
    for cls in _models():
        sink = []
        context = {confidence_repair.CONFIDENCE_REPAIRS_CONTEXT_KEY: sink}
        for name, decorator in cls.__pydantic_decorators__.field_validators.items():
            for field in decorator.info.fields:
                info = SimpleNamespace(context=context, field_name=field)
                # 90 is rescaled on an ADD-shaped field, "?" dropped elsewhere.
                for value in (90, "?"):
                    try:
                        getattr(cls, name)(value, info)
                    except (TypeError, ValueError):
                        pass
        # A link sets its confidence aside in a model validator.
        if "stance_confidence" in cls.model_fields:
            required = {
                name: "x" for name, f in cls.model_fields.items() if f.is_required()
            }
            required |= {"stance": "supports", "stance_confidence": 90}
            cls.model_validate(required, context=context)
        reported |= {(r.schema, r.field) for r in sink}
    counted = []
    monkeypatch.setattr(
        document_preprocessor, "count_confidence_repair", counted.append
    )
    document_preprocessor._triage_confidence(90)
    reported |= {(r.schema, r.field) for r in counted}

    assert {schema for schema, _ in reported} == set(reliability.REPAIRED_SCHEMAS)
    assert {field for _, field in reported} == set(reliability.REPAIRED_FIELDS)
    assert set(reliability.SCHEMA_FIELD_REPAIR_ACTIONS) == {
        a.value for a in confidence_repair.ConfidenceAction
    } - {confidence_repair.ConfidenceAction.SET_ASIDE.value}


def test_the_violation_sets_are_the_boundarys():
    kinds = {
        BAD_ID, BAD_ROLE, BAD_SHAPE, FORGED, NOT_MODEL_OUTPUT, NOT_TEXT, RAW,
        UNKNOWN_KEY, UNKNOWN_KWARG,
    }  # fmt: skip
    assert kinds == set(metrics.CONTENT_VIOLATION_KINDS)
    labels = {schema["provider_class"].LABEL for schema in PROVIDER_SCHEMA.values()}
    assert labels | {"router"} == set(metrics.CONTENT_VIOLATION_TARGETS)


def test_the_extractors_are_those_that_report_an_unparsed_shape():
    reporting = {
        name
        for module in _modules(extractors)
        if hasattr(module, "UNPARSED_META_KEY")
        for name, cls in vars(module).items()
        if inspect.isclass(cls)
        and cls.__module__ == module.__name__
        and name.endswith("Extractor")
    }
    assert reporting == set(evidence_metrics.UNPARSED_SHAPE_EXTRACTORS)


def test_the_unpersisted_reasons_are_the_ledgers():
    reasons = {v for n, v in vars(usage_ledger).items() if n.startswith("REASON_")}
    assert reasons == set(metrics._UNPERSISTED_REASONS)


_CORRUPT = auth_service.CorruptRevocationEntry


@pytest.mark.parametrize(
    "exc, family",
    [
        (OSError("d"), "OSError"),
        (ConnectionError("s"), "OSError"),
        (TimeoutError("t"), "TimeoutError"),
        (type("DriverTimeout", (TimeoutError,), {})("t"), "TimeoutError"),
        (sa_exc.SQLAlchemyError("s"), "SQLAlchemyError"),
        (sa_exc.TimeoutError("p"), "SQLAlchemyError"),
        (redis_exceptions.RedisError("r"), "RedisError"),
        (redis_exceptions.BusyLoadingError("l"), "RedisError"),
        (_CORRUPT("c", field="f"), "CorruptRevocationEntry"),
        (type("OtherEntry", (_CORRUPT,), {})("c", field="f"), "CorruptRevocationEntry"),
    ],
)
def test_a_store_failure_counts_under_its_most_specific_family(exc, family):
    assert auth_service._failure_family(exc) == family


def test_the_revocation_families_are_the_ones_caught():
    caught = {c.__name__ for c in auth_service.STORE_READ_FAILURES}
    assert caught == set(revocation_metrics.REVOCATION_FAILURE_FAMILIES)


# --- the producers' folds -----------------------------------------------------


def test_a_label_read_from_a_callers_object_is_folded(seen):
    assert _resolve_chat_provider_name(SimpleNamespace(provider_name="duck")) == (
        "unknown"
    )
    assert _resolve_chat_provider_name(SimpleNamespace(provider_name="local")) == (
        "local"
    )
    assert evidence_metrics.source_type_label("a_retired_type") == "unknown"
    assert evidence_metrics.source_type_label("logs") == "logs"
    assert reliability.response_schema_label("SomeModel") == "other"
    assert reliability.response_schema_label("InquiryResponse") == "InquiryResponse"
    assert evidence_metrics.extractor_label("LogsExtractor") == "other"
    assert evidence_metrics.extractor_label("TraceDataExtractor") == (
        "TraceDataExtractor"
    )

    children = seen(metrics.llm_model_content_violations)
    violation = ContentViolation("prompt", RAW, "prompt")
    for target in ("openai", "Duck"):
        with pytest.raises(dispatch.RawModelContentRefused, match=f"^{target}: "):
            dispatch.refuse(target, [violation])
    assert [child["target"] for child in children] == ["openai", "other"]


async def test_the_traced_names_keep_their_series(seen):
    children = seen(tracing.GENERIC_FUNCTION_DURATION)
    tracer = tracing.OpikTracer()
    service = KnowledgeService(
        sanitizer=SimpleNamespace(asanitize=AsyncMock(side_effect=lambda q: q)),
        tracer=tracer,
        vector_store=SimpleNamespace(hybrid_search=AsyncMock(return_value=[])),
        db_session_factory=MagicMock(side_effect=RuntimeError("no database")),
    )
    await service.search_knowledge("a query")
    with pytest.raises(ValueError):
        await service.delete_document("")
    with pytest.raises(RuntimeError):
        await service.get_document_statistics()
    assert [child["function_name"] for child in children] == [
        "knowledge_vector_search",
        "knowledge_service_search",
        "knowledge_service_delete_document",
        "knowledge_service_get_statistics",
    ]

    children.clear()
    with tracer.trace("a_service.built_at_run_time"):
        pass
    assert children == [{"function_name": "other", "status": "success"}]


@pytest.mark.parametrize("name", ["api_fm2749_route", "fm2749_function"])
def test_a_decorated_name_is_declared_and_counted(seen, name):
    durations = seen(tracing.GENERIC_FUNCTION_DURATION)
    requests = seen(tracing.REQUEST_COUNTER)

    @tracing.trace(name)
    def work():
        return 1

    assert work() == 1
    counted = {
        "api_fm2749_route": requests
        == [{"endpoint": "fm2749_route", "method": "POST", "status": "success"}],
        "fm2749_function": durations
        == [{"function_name": "fm2749_function", "status": "success"}],
    }
    assert counted[name]
