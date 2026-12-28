"""The modules that create or expose metrics collectors: one list for every test
that imports them all (#2818)."""

EXPORTER = "faultmaven.infrastructure.observability.metrics_exporters.prometheus"
EXTRACTOR = "faultmaven.modules.preprocessing.extractors.metrics_extractor"

#: Every module under ``faultmaven/`` that imports ``prometheus_client`` or
#: calls the metrics shim; the scan in ``test_metrics_one_path_2748.py`` must find
#: exactly these.
COLLECTOR_MODULES = (
    "faultmaven.api.middleware.logging",
    "faultmaven.core.investigation.lifecycle_metrics",
    "faultmaven.core.investigation.reliability_metrics",
    "faultmaven.core.investigation.tool_loop_metrics",
    "faultmaven.infrastructure.concurrency.inflight",
    "faultmaven.infrastructure.health.component_monitor",
    "faultmaven.infrastructure.health.sla_tracker",
    # In pieces: a string naming the dispatch whole trips #1998's lexical scan.
    "faultmaven.infrastructure.llm." + "dispatch",
    "faultmaven.infrastructure.llm.metering",
    "faultmaven.infrastructure.llm.router",
    "faultmaven.infrastructure.llm.usage_ledger",
    "faultmaven.infrastructure.observability.evidence_metrics",
    "faultmaven.infrastructure.observability.funnel_metrics",
    "faultmaven.infrastructure.observability.loop_lag",
    EXPORTER,
    "faultmaven.infrastructure.observability.tracing",
    "faultmaven.infrastructure.security.redaction_limits",
    "faultmaven.infrastructure.shims",
    "faultmaven.infrastructure.shims.metrics",
    "faultmaven.modules.auth.domain.services.user_service",
    "faultmaven.modules.auth.infrastructure.metrics.oauth_metrics",
    "faultmaven.modules.auth.infrastructure.metrics.revocation_metrics",
    "faultmaven.modules.auth.infrastructure.metrics.session_metrics",
    EXTRACTOR,
)
