"""The metrics shim: Prometheus collectors that do nothing until enabled.

Environment Variables:
    ENABLE_METRICS: Set to 'true' to enable Prometheus metrics collection

Usage:
    from faultmaven.infrastructure.shims import Counter, Histogram, Gauge

    # Metrics (no-op if Prometheus not installed or disabled)
    my_counter = Counter('my_metric', 'My metric description')
    my_counter.inc()

Import cost:
    These names are resolved lazily (PEP 562), so importing this package does
    not import ``prometheus_client``. The case persistence layer reaches
    ``shims.metrics`` through ``lifecycle_metrics`` (#849).
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # static analysis only — never executed at runtime
    from .metrics import (
        PROMETHEUS_AVAILABLE,
        Counter,
        Gauge,
        Histogram,
        Info,
        Summary,
        active_sessions,
        case_operations,
        component_health_status,
        knowledge_queries,
        llm_call_tokens,
        llm_cost_usd,
        llm_investigation_call_tokens,
        llm_latency,
        llm_provider_calls,
        llm_requests,
        llm_stop_reasons,
        llm_tokens,
        llm_unpriced_calls,
        request_counter,
        request_duration,
        sla_active_breaches,
        sla_availability_ratio,
        sla_error_rate_ratio,
        sla_response_time_p95_seconds,
        sla_status,
    )

# Which submodule owns each re-exported name. Kept exhaustive against
# ``__all__`` by tests/unit/test_import_isolation.py, which fails if a name is
# added to one and not the other.
_EXPORTS_BY_SUBMODULE = {
    "metrics": (
        "PROMETHEUS_AVAILABLE",
        "Counter",
        "Gauge",
        "Histogram",
        "Info",
        "Summary",
        "active_sessions",
        "case_operations",
        "component_health_status",
        "knowledge_queries",
        "llm_call_tokens",
        "llm_cost_usd",
        "llm_investigation_call_tokens",
        "llm_latency",
        "llm_provider_calls",
        "llm_requests",
        "llm_stop_reasons",
        "llm_tokens",
        "llm_unpriced_calls",
        "request_counter",
        "request_duration",
        "sla_active_breaches",
        "sla_availability_ratio",
        "sla_error_rate_ratio",
        "sla_response_time_p95_seconds",
        "sla_status",
    ),
}

_SUBMODULE_BY_EXPORT = {
    name: submodule
    for submodule, names in _EXPORTS_BY_SUBMODULE.items()
    for name in names
}


def __getattr__(name: str):
    """Resolve a re-exported shim name, or a submodule, on first access."""
    from importlib import import_module

    submodule = _SUBMODULE_BY_EXPORT.get(name)
    if submodule is not None:
        value = getattr(import_module(f".{submodule}", __name__), name)
        # Cache on the package so repeat access skips this path entirely.
        globals()[name] = value
        return value

    # A submodule, reached as an attribute of the package.
    try:
        module = import_module(f".{name}", __name__)
    except ModuleNotFoundError as exc:
        # Only translate "this package has no such submodule". An import error
        # raised from *inside* a real submodule must propagate, not be reported
        # as a missing attribute.
        if exc.name == f"{__name__}.{name}":
            raise AttributeError(
                f"module {__name__!r} has no attribute {name!r}"
            ) from None
        raise
    globals()[name] = module
    return module


def __dir__() -> list:
    from pkgutil import iter_modules

    return sorted(set(__all__) | {m.name for m in iter_modules(__path__)})


__all__ = [
    # Metrics exports
    "Counter",
    "Histogram",
    "Gauge",
    "Summary",
    "Info",
    "PROMETHEUS_AVAILABLE",
    # Pre-defined metrics
    "request_counter",
    "request_duration",
    "active_sessions",
    "case_operations",
    "knowledge_queries",
    "llm_requests",
    "llm_stop_reasons",
    "llm_latency",
    "llm_tokens",
    "llm_call_tokens",
    "llm_cost_usd",
    "llm_investigation_call_tokens",
    "llm_provider_calls",
    "llm_unpriced_calls",
    "sla_status",
    "sla_availability_ratio",
    "sla_response_time_p95_seconds",
    "sla_error_rate_ratio",
    "sla_active_breaches",
    "component_health_status",
]
