"""Metrics shim for Prometheus metrics collection.

Provides graceful degradation for Prometheus metrics:
- If prometheus_client installed + ENABLE_METRICS=true: Use Prometheus
- Otherwise: No-op metrics (do nothing)

Usage:
    from faultmaven.infrastructure.shims.metrics import request_counter, request_duration

    # Counter usage
    request_counter.inc()
    request_counter.labels(method="GET", endpoint="/api/cases").inc()

    # Histogram usage
    request_duration.observe(0.5)
    request_duration.labels(method="POST", endpoint="/api/cases").observe(1.2)

    # Gauge usage
    active_connections.set(42)
    active_connections.inc()
    active_connections.dec()
"""

import itertools
import logging
import math
import os
import re
from typing import (
    Any,
    Callable,
    Container,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Set,
    Tuple,
)

logger = logging.getLogger(__name__)

# Feature detection
try:
    from prometheus_client import Counter as PrometheusCounter
    from prometheus_client import Gauge as PrometheusGauge
    from prometheus_client import Histogram as PrometheusHistogram
    from prometheus_client import Info as PrometheusInfo
    from prometheus_client import Summary as PrometheusSummary

    PROMETHEUS_AVAILABLE = True
    logger.info("Prometheus metrics library available")
except ImportError:
    PROMETHEUS_AVAILABLE = False
    PrometheusCounter = None  # type: ignore
    PrometheusHistogram = None  # type: ignore
    PrometheusGauge = None  # type: ignore
    PrometheusInfo = None  # type: ignore
    PrometheusSummary = None  # type: ignore
    logger.debug("Prometheus not installed - metrics disabled")


def _is_metrics_enabled() -> bool:
    """Check if metrics collection is enabled via environment variable."""
    return os.getenv("ENABLE_METRICS", "false").lower() == "true"


class NoOpMetric:
    """
    No-op metric that does nothing.

    Used when Prometheus is unavailable or disabled.
    Provides the same interface as Prometheus metrics but with no-op implementations.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize no-op metric (does nothing)."""
        pass

    def inc(self, amount: float = 1, *args: Any, **kwargs: Any) -> None:
        """No-op increment."""
        pass

    def dec(self, amount: float = 1, *args: Any, **kwargs: Any) -> None:
        """No-op decrement."""
        pass

    def set(self, value: float, *args: Any, **kwargs: Any) -> None:
        """No-op set."""
        pass

    def observe(self, amount: float, *args: Any, **kwargs: Any) -> None:
        """No-op observe."""
        pass

    def info(self, value: Dict[str, str], *args: Any, **kwargs: Any) -> None:
        """No-op info."""
        pass

    def labels(self, *args: Any, **kwargs: Any) -> "NoOpMetric":
        """No-op labels (returns self for chaining)."""
        return self

    def time(self) -> "NoOpContextManager":
        """No-op timer context manager."""
        return NoOpContextManager()


class NoOpContextManager:
    """No-op context manager for timing metrics."""

    def __enter__(self) -> "NoOpContextManager":
        """Enter context (does nothing)."""
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Exit context (does nothing)."""
        pass


# Every labelled collector declares what its labels may hold (#2745):
# ``label_values`` (each label's closed set, checked on every ``.labels()``) or
# ``lazy_labels`` (why no set can be declared yet; #2749 removes it). A labelled
# counter creates a series on its first ``.labels()`` call, so a series born by
# an increment is born AT 1 and ``increase()``/``rate()`` never see that first
# event (#1787): a closed counter's combinations are therefore created at 0. One
# with more than ``MAX_DECLARED_CHILDREN`` is declared ``sparse``, with its
# reason, and creates a child on first use. Histograms and gauges always do: a
# histogram child is many series, and 0 is a real gauge value.

#: Most children one ``label_values`` declaration may create at 0.
MAX_DECLARED_CHILDREN = 100

#: What a closed collector records for a value outside its label's set. In every
#: set without being declared.
OTHER = "other"

#: Each closed declaration made on a real collector: (exposed metric name, label
#: names, combinations created at 0; none for a sparse counter, a histogram or a
#: gauge). Read by the exposition test.
DECLARED_CHILDREN: List[Tuple[str, Tuple[str, ...], Tuple[Tuple[str, ...], ...]]] = []

#: Each lazy declaration made on a real collector: (exposed metric name, reason).
#: Read by the exposition test.
LAZY_DECLARED: List[Tuple[str, str]] = []

#: Under tests, called with the message of each value outside its set, which is
#: then raised. Set by ``tests/conftest.py`` alone, never from the environment.
undeclared_value_recorder: Optional[Callable[[str], None]] = None

#: (collector, label, hash of the value) already logged, and the most kept:
#: past it, a new value is recorded as ``other`` with no line.
_LOGGED: Set[Tuple[str, str, int]] = set()
_MAX_LOGGED = 1000


class UndeclaredLabelValue(ValueError):
    """Under tests, a ``.labels()`` value outside its label's declared set."""


class LiveValues(set):
    """A label's set that grows as the code producing its values is imported
    (the traced names). Read by reference, so it may start empty, and its
    collector creates no child up front: a counter declares it ``sparse``."""


class ClosedMetric:
    """A collector whose ``labels`` admits only the declared values.

    Outside its set, a value raises under tests; in production it is recorded
    as ``other`` and logged once, by its length and never its text (it may be a
    credential), so telemetry never fails its caller. Values are compared as
    the client library exposes them, by ``str()``. Wrong label names reach the
    collector unchanged, so it answers as it always does. Everything else is
    the collector's own.
    """

    def __init__(self, metric: Any, name: str, sets: Mapping[str, Container[str]]):
        self._closed_metric = metric
        self._closed_name = name
        self._closed_sets = sets

    def __getattr__(self, attribute: str) -> Any:
        return getattr(self.__dict__["_closed_metric"], attribute)

    def labels(self, *args: Any, **kwargs: Any) -> Any:
        """The child for these label values, positional or by name."""
        sets = self._closed_sets
        if args and not kwargs and len(args) == len(sets):
            args = tuple(self._admit(label, v) for label, v in zip(sets, args))
        elif kwargs and not args and kwargs.keys() == sets.keys():
            kwargs = {label: self._admit(label, v) for label, v in kwargs.items()}
        return self._closed_metric.labels(*args, **kwargs)

    def _admit(self, label: str, value: Any) -> str:
        try:
            # An exact ``str``: a subclass can make hashing raise.
            text = str.__str__(str(value))
        except Exception:
            text = f"<{type(value).__name__}>"
        if text == OTHER or text in self._closed_sets[label]:
            return text
        if undeclared_value_recorder is not None:
            message = f"{self._closed_name}: {label}={text!r} is not a declared value"
            undeclared_value_recorder(message)
            raise UndeclaredLabelValue(message)
        key = (self._closed_name, label, hash(text))
        if key not in _LOGGED and len(_LOGGED) < _MAX_LOGGED:
            _LOGGED.add(key)
            logger.warning(
                "metric_label_undeclared: %s got %s of %d characters, "
                "recorded as %s",
                self._closed_name,
                label,
                len(text),
                OTHER,
            )
        return OTHER


#: What a declaration comes to: the closed sets in label order (``None`` when
#: lazy or unlabelled), and the children to create at 0.
_Declaration = Tuple[Optional[Dict[str, Container[str]]], Tuple[Tuple[str, ...], ...]]


def _declaration(
    kind: str,
    name: str,
    labelnames: Optional[List[str]],
    label_values: Optional[Mapping[str, Iterable[str]]],
    lazy_labels: Optional[str],
    sparse: Optional[str] = None,
) -> _Declaration:
    """Check a collector's declaration, whether metrics are on or off;
    ValueError naming *name* when it is missing, contradictory or empty."""

    def refuse(why: str) -> ValueError:
        return ValueError(f"{kind} {name!r}: {why} (#1787, #2745)")

    if not labelnames:
        if (label_values, lazy_labels, sparse) != (None, None, None):
            raise refuse("it has no labels, so it declares nothing about them")
        return None, ()
    if (label_values is None) == (lazy_labels is None):
        raise refuse(
            "it is labelled, so it declares exactly one of label_values (each "
            "label's closed set) or lazy_labels (why a label has none)"
        )
    if any(r is not None and not r.strip() for r in (lazy_labels, sparse)):
        raise refuse("its reason is empty")
    if label_values is None:
        if sparse is not None:
            raise refuse("sparse goes with label_values")
        return None, ()

    if set(label_values) != set(labelnames):
        raise refuse(
            f"label_values keys {sorted(label_values)} are not its labelnames "
            f"{sorted(labelnames)}"
        )
    sets: Dict[str, Container[str]] = {}
    product: List[Tuple[str, ...]] = []
    for label in labelnames:
        raw = label_values[label]
        if isinstance(raw, LiveValues):
            sets[label] = raw
            continue
        # Read once, so a generator works.
        values = () if isinstance(raw, str) else tuple(str(v) for v in raw)
        if not values:
            raise refuse(
                f"label_values[{label!r}] is empty or a bare string, not a set "
                "of values"
            )
        product.append(tuple(dict.fromkeys((*values, OTHER))))
        sets[label] = frozenset(product[-1])
    if kind != "Counter":
        return sets, ()
    size = math.prod(len(values) for values in product)
    fits = len(product) == len(labelnames) and size <= MAX_DECLARED_CHILDREN
    if fits and sparse is not None:
        raise refuse(f"its {size} combinations are created at 0, not sparse")
    if not fits and sparse is None:
        raise refuse(
            f"more than {MAX_DECLARED_CHILDREN} combinations: declare sparse, with "
            "why a series born at 1 is acceptable"
        )
    return sets, tuple(itertools.product(*product)) if fits else ()


def _declared(
    metric: Any, name: str, declaration: _Declaration, lazy_labels: Optional[str]
) -> Any:
    """*metric* as its factory returns it: checked when its sets are closed,
    with a real collector's children created and its declaration recorded."""
    sets, children = declaration
    if is_real(metric):
        if sets is not None:
            for child in children:
                metric.labels(*child)
            DECLARED_CHILDREN.append((metric._name, tuple(sets), children))
        elif lazy_labels is not None:
            LAZY_DECLARED.append((metric._name, lazy_labels))
    return metric if sets is None else ClosedMetric(metric, name, sets)


def Counter(
    name: str,
    documentation: str,
    labelnames: Optional[List[str]] = None,
    namespace: str = "",
    subsystem: str = "",
    unit: str = "",
    registry: Any = None,
    *,
    label_values: Optional[Mapping[str, Iterable[str]]] = None,
    lazy_labels: Optional[str] = None,
    sparse: Optional[str] = None,
) -> Any:
    """
    Create a Counter metric with graceful degradation.

    If Prometheus is available and ENABLE_METRICS=true, creates a real Counter.
    Otherwise, returns a no-op metric that does nothing.

    A labelled counter declares exactly one of ``label_values`` or
    ``lazy_labels``, or this raises ValueError whether metrics are on or off
    (#1787).

    Args:
        name: Metric name
        documentation: Metric description
        labelnames: Optional list of label names
        namespace: Optional metric namespace
        subsystem: Optional metric subsystem
        unit: Optional metric unit
        registry: Optional Prometheus registry
        label_values: Each label name's closed set of values, read once;
            every combination is created at 0, with ``other`` in each set
        lazy_labels: Which label is open-ended and how its series is read
        sparse: With ``label_values``, why no combination is created at 0:
            there are more than ``MAX_DECLARED_CHILDREN``

    Returns:
        Prometheus Counter or NoOpMetric

    Example:
        request_counter = Counter(
            'http_requests_total',
            'Total HTTP requests',
            labelnames=['method', 'endpoint'],
            lazy_labels='endpoint is the request path',
        )
        request_counter.labels(method='GET', endpoint='/api/cases').inc()
    """
    declaration = _declaration(
        "Counter", name, labelnames, label_values, lazy_labels, sparse
    )
    metrics_enabled = _is_metrics_enabled()

    if PROMETHEUS_AVAILABLE and metrics_enabled:
        logger.debug(f"Creating Prometheus Counter: {name}")
        counter = PrometheusCounter(
            name=name,
            documentation=documentation,
            labelnames=labelnames or [],
            namespace=namespace,
            subsystem=subsystem,
            unit=unit,
            # registry=None must fall through to prometheus_client's default
            # REGISTRY — passing None explicitly leaves the metric unregistered
            # and therefore invisible to /metrics.
            **({"registry": registry} if registry is not None else {}),
        )
        return _declared(counter, name, declaration, lazy_labels)
    else:
        logger.debug(
            f"Creating NoOp Counter: {name} "
            f"(PROMETHEUS_AVAILABLE={PROMETHEUS_AVAILABLE}, ENABLE_METRICS={metrics_enabled})"
        )
        return _declared(NoOpMetric(), name, declaration, lazy_labels)


def Histogram(
    name: str,
    documentation: str,
    labelnames: Optional[List[str]] = None,
    buckets: Optional[List[float]] = None,
    namespace: str = "",
    subsystem: str = "",
    unit: str = "",
    registry: Any = None,
    *,
    label_values: Optional[Mapping[str, Iterable[str]]] = None,
    lazy_labels: Optional[str] = None,
) -> Any:
    """
    Create a Histogram metric with graceful degradation.

    If Prometheus is available and ENABLE_METRICS=true, creates a real Histogram.
    Otherwise, returns a no-op metric that does nothing.

    Args:
        name: Metric name
        documentation: Metric description
        labelnames: Optional list of label names
        buckets: Optional histogram buckets
        namespace: Optional metric namespace
        subsystem: Optional metric subsystem
        unit: Optional metric unit
        registry: Optional Prometheus registry
        label_values, lazy_labels: As ``Counter``'s; no child is created at 0

    Returns:
        Prometheus Histogram or NoOpMetric

    Example:
        request_duration = Histogram(
            'http_request_duration_seconds',
            'HTTP request duration',
            labelnames=['method', 'endpoint'],
            lazy_labels='endpoint is the request path',
        )
        request_duration.labels(method='POST', endpoint='/api/cases').observe(1.5)
    """
    declaration = _declaration("Histogram", name, labelnames, label_values, lazy_labels)
    metrics_enabled = _is_metrics_enabled()

    if PROMETHEUS_AVAILABLE and metrics_enabled:
        logger.debug(f"Creating Prometheus Histogram: {name}")
        kwargs = {
            "name": name,
            "documentation": documentation,
            "labelnames": labelnames or [],
            "namespace": namespace,
            "subsystem": subsystem,
            "unit": unit,
        }
        # registry=None must fall through to prometheus_client's default
        # REGISTRY — an explicit None leaves the metric unregistered.
        if registry is not None:
            kwargs["registry"] = registry
        if buckets is not None:
            kwargs["buckets"] = buckets
        return _declared(PrometheusHistogram(**kwargs), name, declaration, lazy_labels)
    else:
        logger.debug(
            f"Creating NoOp Histogram: {name} "
            f"(PROMETHEUS_AVAILABLE={PROMETHEUS_AVAILABLE}, ENABLE_METRICS={metrics_enabled})"
        )
        return _declared(NoOpMetric(), name, declaration, lazy_labels)


def Gauge(
    name: str,
    documentation: str,
    labelnames: Optional[List[str]] = None,
    namespace: str = "",
    subsystem: str = "",
    unit: str = "",
    registry: Any = None,
    *,
    label_values: Optional[Mapping[str, Iterable[str]]] = None,
    lazy_labels: Optional[str] = None,
) -> Any:
    """
    Create a Gauge metric with graceful degradation.

    If Prometheus is available and ENABLE_METRICS=true, creates a real Gauge.
    Otherwise, returns a no-op metric that does nothing.

    Args:
        name: Metric name
        documentation: Metric description
        labelnames: Optional list of label names
        namespace: Optional metric namespace
        subsystem: Optional metric subsystem
        unit: Optional metric unit
        registry: Optional Prometheus registry
        label_values, lazy_labels: As ``Counter``'s; no child is created at 0

    Returns:
        Prometheus Gauge or NoOpMetric

    Example:
        queue_depth = Gauge(
            'queue_depth',
            'Number of queued jobs',
            labelnames=['state'],
            label_values={'state': ('ready', 'delayed')},
        )
        queue_depth.labels(state='ready').set(42)
    """
    declaration = _declaration("Gauge", name, labelnames, label_values, lazy_labels)
    metrics_enabled = _is_metrics_enabled()

    if PROMETHEUS_AVAILABLE and metrics_enabled:
        logger.debug(f"Creating Prometheus Gauge: {name}")
        metric = PrometheusGauge(
            name=name,
            documentation=documentation,
            labelnames=labelnames or [],
            namespace=namespace,
            subsystem=subsystem,
            unit=unit,
            # registry=None must fall through to prometheus_client's default
            # REGISTRY — passing None explicitly leaves the metric unregistered
            # and therefore invisible to /metrics.
            **({"registry": registry} if registry is not None else {}),
        )
        return _declared(metric, name, declaration, lazy_labels)
    else:
        logger.debug(
            f"Creating NoOp Gauge: {name} "
            f"(PROMETHEUS_AVAILABLE={PROMETHEUS_AVAILABLE}, ENABLE_METRICS={metrics_enabled})"
        )
        return _declared(NoOpMetric(), name, declaration, lazy_labels)


def Summary(
    name: str,
    documentation: str,
    labelnames: Optional[List[str]] = None,
    namespace: str = "",
    subsystem: str = "",
    unit: str = "",
    registry: Any = None,
    *,
    label_values: Optional[Mapping[str, Iterable[str]]] = None,
    lazy_labels: Optional[str] = None,
) -> Any:
    """
    Create a Summary metric with graceful degradation.

    If Prometheus is available and ENABLE_METRICS=true, creates a real Summary.
    Otherwise, returns a no-op metric that does nothing.

    Args:
        name: Metric name
        documentation: Metric description
        labelnames: Optional list of label names
        namespace: Optional metric namespace
        subsystem: Optional metric subsystem
        unit: Optional metric unit
        registry: Optional Prometheus registry
        label_values, lazy_labels: As ``Counter``'s; no child is created at 0

    Returns:
        Prometheus Summary or NoOpMetric

    Example:
        request_latency = Summary(
            'request_latency_seconds',
            'Request latency',
            labelnames=['endpoint'],
            lazy_labels='endpoint is the request path',
        )
        request_latency.labels(endpoint='/api/cases').observe(0.5)
    """
    declaration = _declaration("Summary", name, labelnames, label_values, lazy_labels)
    metrics_enabled = _is_metrics_enabled()

    if PROMETHEUS_AVAILABLE and metrics_enabled:
        logger.debug(f"Creating Prometheus Summary: {name}")
        metric = PrometheusSummary(
            name=name,
            documentation=documentation,
            labelnames=labelnames or [],
            namespace=namespace,
            subsystem=subsystem,
            unit=unit,
            # registry=None must fall through to prometheus_client's default
            # REGISTRY — passing None explicitly leaves the metric unregistered
            # and therefore invisible to /metrics.
            **({"registry": registry} if registry is not None else {}),
        )
        return _declared(metric, name, declaration, lazy_labels)
    else:
        logger.debug(
            f"Creating NoOp Summary: {name} "
            f"(PROMETHEUS_AVAILABLE={PROMETHEUS_AVAILABLE}, ENABLE_METRICS={metrics_enabled})"
        )
        return _declared(NoOpMetric(), name, declaration, lazy_labels)


def Info(
    name: str,
    documentation: str,
    labelnames: Optional[List[str]] = None,
    namespace: str = "",
    subsystem: str = "",
    registry: Any = None,
    *,
    label_values: Optional[Mapping[str, Iterable[str]]] = None,
    lazy_labels: Optional[str] = None,
) -> Any:
    """
    Create an Info metric with graceful degradation.

    If Prometheus is available and ENABLE_METRICS=true, creates a real Info.
    Otherwise, returns a no-op metric that does nothing.

    Args:
        name: Metric name
        documentation: Metric description
        labelnames: Optional list of label names
        namespace: Optional metric namespace
        subsystem: Optional metric subsystem
        registry: Optional Prometheus registry
        label_values, lazy_labels: As ``Counter``'s; no child is created at 0

    Returns:
        Prometheus Info or NoOpMetric

    Example:
        app_info = Info('app', 'Application information')
        app_info.info({'version': '1.0.0', 'environment': 'production'})
    """
    declaration = _declaration("Info", name, labelnames, label_values, lazy_labels)
    metrics_enabled = _is_metrics_enabled()

    if PROMETHEUS_AVAILABLE and metrics_enabled:
        logger.debug(f"Creating Prometheus Info: {name}")
        metric = PrometheusInfo(
            name=name,
            documentation=documentation,
            labelnames=labelnames or [],
            namespace=namespace,
            subsystem=subsystem,
            # registry=None must fall through to prometheus_client's default
            # REGISTRY — passing None explicitly leaves the metric unregistered
            # and therefore invisible to /metrics.
            **({"registry": registry} if registry is not None else {}),
        )
        return _declared(metric, name, declaration, lazy_labels)
    else:
        logger.debug(
            f"Creating NoOp Info: {name} "
            f"(PROMETHEUS_AVAILABLE={PROMETHEUS_AVAILABLE}, ENABLE_METRICS={metrics_enabled})"
        )
        return _declared(NoOpMetric(), name, declaration, lazy_labels)


def is_real(collector: Any) -> bool:
    """Whether *collector* records: the shim made it a real collector when it
    was created, not a ``NoOpMetric`` (#2748)."""
    if isinstance(collector, ClosedMetric):
        collector = collector._closed_metric
    return not isinstance(collector, NoOpMetric)


# Pre-defined common metrics (follow evolution strategy example from lines 898-913)
request_counter = Counter(
    "http_requests_total",
    "Total HTTP requests",
    labelnames=["method", "endpoint", "status_code"],
    lazy_labels="endpoint is the request path, an open set; the series is "
    "per-request traffic, frequent enough that the first event is noise",
)

# Buckets spanning what this API actually serves, which prometheus_client's
# defaults do not (#1346). Those stop at a highest finite bucket of 10.0s, and
# once a quantile lands in the overflow bucket `histogram_quantile` reports the
# largest FINITE bound rather than the observation — `promql/quantile.go`
# returns `buckets[len(buckets)-2].UpperBound` for the last bucket — so every
# such request is reported as exactly 10.0s however long it really took. On the
# product's main path the instrument was blind exactly where the question is.
# Measured end to end on gemini-3.7-flash
# against a real case: healthy investigation turns 5.9s, 9.7s, 10.3s, 15.0s
# (latency rises with accumulated context), a turn against a hung provider
# 68.7s, /health 27-34ms, /readiness 16-20ms. Two of the four healthy turns
# and the pathological one all landed in the same +Inf bucket, so a 10.3s
# healthy turn and a 68.7s hung one were the same observation to every
# percentile computed from this histogram — both reported as 10.0s, the
# largest finite bound. Including `faultmaven:slo_api_latency_p95:5m`, which
# `FaultMavenAPIHighLatency` alerts on.
#
# The first fourteen are prometheus_client's defaults unchanged, so every
# existing recording rule and dashboard keeps the resolution it had below 10s
# (probes and ordinary CRUD live there). The extension is additive:
#   15.0  - just above the slowest healthy turn measured (15.0s)
#   20.0, 30.0 - resolution over the early-regression range above healthy
#   60.0  - below the hung-provider turn (68.7s), so it is separated from a
#           slow-but-healthy one rather than sharing its bucket
#   120.0 - AGENT_REQUEST_TIMEOUT's default: past this a request has outlived
#           its own declared budget, which is a different fault from latency
#   300.0, 600.0 - up to MAX_AGENT_TIMEOUT_SECONDS, the product's maximum
#           agent timeout; a local-model call under
#           LLM_PROVIDER_TIMEOUT_OVERRIDES='{"local": 600}' lands here
# One ladder for both request histograms (#1529). A routed LLM attempt's
# ceiling is its provider's LLM_PROVIDER_TIMEOUT_OVERRIDES entry, else
# LLM_REQUEST_TIMEOUT, clamped to the turn's remainder (registry.route_request,
# #2983), and a call is the sum of its walk's attempts; the request's is
# AGENT_REQUEST_TIMEOUT (default 120, max 600). `llm_request_duration_seconds`
# records routed calls only (a dedicated DA_PROVIDER sends directly and is not
# in the series). On prometheus_client's defaults a slow-but-succeeding
# provider was invisible: every call above 10s was the same +Inf observation.
_REQUEST_DURATION_BUCKETS = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.075,
    0.1,
    0.25,
    0.5,
    0.75,
    1.0,
    2.5,
    5.0,
    7.5,
    10.0,
    15.0,
    20.0,
    30.0,
    60.0,
    120.0,
    300.0,
    600.0,
    float("inf"),
)

request_duration = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration in seconds",
    labelnames=["method", "endpoint"],
    buckets=_REQUEST_DURATION_BUCKETS,
    lazy_labels="endpoint is the route template; bounded by #2749.",
)

# The LLM counters below carry ``model``: the configured model id, an open set.
# They count every routed call, so a lost first event is noise against a rate
# read per provider and model (#1787).
_LAZY_MODEL = "model is the configured model id, an open set; per-call series"

llm_requests = Counter(
    "llm_requests_total",
    "Total LLM requests",
    labelnames=["provider", "model", "status"],
    lazy_labels=_LAZY_MODEL,
)

llm_latency = Histogram(
    "llm_request_duration_seconds",
    "LLM request duration in seconds",
    labelnames=["provider", "model"],
    buckets=_REQUEST_DURATION_BUCKETS,
    lazy_labels=_LAZY_MODEL,
)

llm_tokens = Counter(
    "llm_tokens_total",
    "Total LLM tokens consumed (provider-reported total per request)",
    labelnames=["provider", "model"],
    lazy_labels=_LAZY_MODEL,
)

# Why each response stopped, normalised (faultmaven...providers.StopReason).
#
# Labelled by reason rather than counting truncations alone so the UNKNOWN
# share stays legible: UNKNOWN means the provider told us nothing, not that the
# response completed, and a provider sitting at 100% UNKNOWN is a blind spot to
# fix rather than a clean bill of health. `max_tokens` is the alert-worthy one —
# every one of those is a response that was cut and may have been consumed as
# if it were whole (#1094).
llm_stop_reasons = Counter(
    "llm_stop_reasons_total",
    "LLM responses by normalised stop reason "
    "(stop|max_tokens|content_filter|tool_calls|unknown)",
    labelnames=["provider", "model", "stop_reason"],
    lazy_labels=_LAZY_MODEL,
)

# --- Fine-grained LLM spend metrics ---------------------------------------
# These are emitted at the registry chokepoint, once per REAL provider API call
# — including fallback / low-confidence attempts that the caller discards. That
# is deliberately a different basis from llm_tokens_total above (winner per
# route): sum(llm_call_tokens_total) >= llm_tokens_total whenever the fallback
# chain fans out, and the gap IS the fallback waste you want to see.
llm_call_tokens = Counter(
    "llm_call_tokens_total",
    "LLM tokens per provider API call, split by token type. Counts every "
    "billed call including discarded fallback attempts.",
    labelnames=[
        "provider",
        "model",
        "token_type",
    ],  # input|output|cache_read|cache_write
    lazy_labels=_LAZY_MODEL,
)

# The investigation engine's own calls, by where they sit in the turn (#613's
# follow-up). A tool-loop iteration re-sends the previous iteration's request
# and appends to it, so a provider prompt cache can serve it almost whole; the
# first call of the turn can be served at most its standing prefix. So the turn's
# uncached case shows up as path="tool_loop" position="first" input plus
# cache_write (Anthropic and OpenAI GPT-5.6+ write it for the next call; other
# providers report it as input), which a blended hit rate (rising with the iteration
# count) cannot show. Recorded
# where the engine receives each response from its provider: every response it
# received, including one it then re-issues (a cut body, a refusal, an
# unparseable single-shot reply), but never a response-cache hit, which bills
# nothing, and never a discarded fallback attempt (llm_call_tokens_total only).
llm_investigation_call_tokens = Counter(
    "llm_investigation_call_tokens_total",
    "Tokens of the responses the investigation engine received from its "
    "provider, by path (tool_loop|single_shot) and position (first = a turn's "
    "first tool-loop iteration, re-issues included, and every single-shot "
    "call; later = tool-loop iterations after the first), split by token type. "
    "Excludes response-cache hits and discarded fallback attempts.",
    labelnames=["provider", "model", "path", "position", "token_type"],
    lazy_labels=_LAZY_MODEL,
)

llm_cost_usd = Counter(
    "llm_cost_usd_total",
    "Estimated LLM spend in USD per provider API call (from the operator-"
    "maintained price table). Excludes unpriced models — see "
    "llm_unpriced_calls_total.",
    labelnames=["provider", "model"],
    lazy_labels=_LAZY_MODEL,
)

llm_provider_calls = Counter(
    "llm_provider_calls_total",
    "Provider API calls at the routing chokepoint, by disposition. "
    "outcome=kept: returned to caller; low_confidence: billed then discarded "
    "by the fallback chain (pure waste).",
    labelnames=["provider", "model", "outcome"],  # kept|low_confidence
    lazy_labels=_LAZY_MODEL,
)

llm_unpriced_calls = Counter(
    "llm_unpriced_calls_total",
    "Provider API calls whose (provider, model) had no price entry, so their "
    "spend is NOT included in llm_cost_usd_total. Non-zero => cost is under-"
    "reported; add the model to the price table or LLM_PRICING_OVERRIDES.",
    labelnames=["provider", "model"],
    lazy_labels="model is the configured model id, an open set; read as any "
    "non-zero sample, which a series born at 1 already shows",
)

# Model calls REFUSED at the model boundary (#1998): content the redaction
# module did not mint, or a keyword outside the closed set, once per distinct
# (argument, kind) per refusal. ``target`` is ``router`` (the seam and the
# router's entry) or the provider's LABEL (the dispatch). Nothing refused is
# sent; non-zero in production is a send site that does not mint what it sends.
#: ``router`` and each provider's ``LABEL`` (``PROVIDER_SCHEMA``'s keys).
#: ``dispatch.refuse`` folds a provider with no such label to ``other``.
CONTENT_VIOLATION_TARGETS = (
    "router", "anthropic", "azure", "cohere", "fireworks", "gemini", "groq",
    "huggingface", "local", "openai", "openrouter",
)  # fmt: skip
#: What ``security.model_content`` and ``dispatch`` name a violation by.
CONTENT_VIOLATION_ARGUMENTS = (
    "prompt", "system", "preamble", "schema_text", "stop_sequences", "kwargs",
    "messages",
    "messages.role", "messages.content", "messages.name",
    "messages.tool_call_id", "messages.provider_metadata", "messages.tool_calls",
    "messages.tool_calls.id", "messages.tool_calls.provider_metadata",
    "messages.tool_calls.function.name", "messages.tool_calls.function.arguments",
)  # fmt: skip
CONTENT_VIOLATION_KINDS = (
    "raw", "forged", "not_text", "bad_shape", "bad_id", "bad_role",
    "unknown_key", "not_model_output", "unknown_kwarg",
)  # fmt: skip

llm_model_content_violations = Counter(
    "llm_model_content_violations_total",
    "Model calls refused before any network I/O because their model-bound "
    "content was not minted by the redaction module, by target "
    "(router|<provider label>), argument (prompt|messages.content|...|kwargs) "
    "and kind (raw|forged|not_text|bad_shape|bad_id|bad_role|unknown_key|"
    "not_model_output|unknown_kwarg).",
    labelnames=["target", "argument", "kind"],
    label_values={
        "target": CONTENT_VIOLATION_TARGETS,
        "argument": CONTENT_VIOLATION_ARGUMENTS,
        "kind": CONTENT_VIOLATION_KINDS,
    },
    sparse="read as any non-zero sample (zero is healthy), which a series born "
    "at 1 already shows",
)

# The gap between llm_provider_calls_total and the calls the LLM usage ledger
# persisted (#640). The ledger's writes fail OPEN — a failed write never fails a
# call — so this counter is what keeps the gap observable instead of silent.
#: ``usage_ledger.REASON_*``, which imports this module.
_UNPERSISTED_REASONS = (
    "store_error",
    "no_tenant",
    "attribution_error",
    "no_loop",
    "not_composed",
)

llm_usage_unpersisted_calls = Counter(
    "llm_usage_unpersisted_calls_total",
    "Billed LLM calls the usage ledger did not persist, by reason. "
    "store_error: the write failed or was cancelled; no_tenant: no usable "
    "enterprise under multi-tenancy; attribution_error: capturing who pays "
    "raised; no_loop: metered with no running event loop; not_composed: no "
    "ledger installed (the composition root did not run).",
    labelnames=["reason"],
    label_values={"reason": _UNPERSISTED_REASONS},
)

# Turns and case title calls that ran with no per-case in-flight lease
# (#2096, #2580): a delete of their case cannot see them
# (``infrastructure/concurrency/inflight.py``).
case_unleased_turns = Counter(
    "case_unleased_turns_total",
    "Turns, case title calls and writes to a case's title, description or "
    "reports that ran without a per-case in-flight lease, "
    "so a case delete could not see them, by reason. no_store: no Redis "
    "client; store_error: the lease or tombstone command failed.",
    labelnames=["reason"],
    label_values={"reason": ("no_store", "store_error")},
)

# SLA gauges — exported from the SLA tracker at /metrics scrape time so the
# values behind /health/sla become alertable. Status mapping: 3=meeting,
# 2=at_risk, 1=breached, 0=unknown (alert on `sla_status < 3`).
_LAZY_COMPONENT = "component is a monitored component's name; bounded by #2749."

sla_status = Gauge(
    "sla_status",
    "SLA compliance status per component (3=meeting, 2=at_risk, 1=breached, 0=unknown)",
    labelnames=["component"],
    lazy_labels=_LAZY_COMPONENT,
)

sla_availability_ratio = Gauge(
    "sla_availability_ratio",
    "Observed availability per component over the SLA window (0-1)",
    labelnames=["component"],
    lazy_labels=_LAZY_COMPONENT,
)

sla_response_time_p95_seconds = Gauge(
    "sla_response_time_p95_seconds",
    "Observed p95 response time per component over the SLA window",
    labelnames=["component"],
    lazy_labels=_LAZY_COMPONENT,
)

sla_error_rate_ratio = Gauge(
    "sla_error_rate_ratio",
    "Observed error rate per component over the SLA window (0-1)",
    labelnames=["component"],
    lazy_labels=_LAZY_COMPONENT,
)

sla_active_breaches = Gauge(
    "sla_active_breaches",
    "Number of currently active SLA breaches per component",
    labelnames=["component"],
    lazy_labels=_LAZY_COMPONENT,
)

# Component health — the only export of what `/health` grades, and the reason
# it exists (#1547). `/health` answers 200 by design (it is the liveness
# surface; see the route's docstring), so all three Kubernetes probes ignore a
# dependency outage and nothing reaches a human. This gauge is what an alert
# rule reads instead.
#
# Both classification flags are LABELS so the alerting rule can select the set
# rather than name components by hand — the fatal set is data, and a rule that
# hardcodes `database` goes stale the moment the set changes:
#
#     component_health_status{fatal="true"} == 1
#         a component the process cannot usefully serve without is down
#     component_health_status{fatal="true", fails_per_replica="false"} == 1
#         ... and no Kubernetes probe can fix it by pulling a pod, because it
#         is down for every replica at once. This is the page-a-human set.
#
# Published from `ComponentHealthMonitor.get_overall_health_status`, in the
# same loop that grades the `/health` body, so the two cannot disagree.
# Emitted for HEALTHY components too: absent series and healthy series must
# not look alike, or "not scraped" reads as "fine".
component_health_status = Gauge(
    "component_health_status",
    "Component health as /health grades it "
    "(3=healthy, 2=degraded, 1=unhealthy, 0=unknown). `fatal` is whether the "
    "process can usefully serve without the component; `fails_per_replica` is "
    "whether it can fail for one pod while its siblings keep serving.",
    labelnames=["component", "fatal", "fails_per_replica"],
    lazy_labels=_LAZY_COMPONENT,
)
