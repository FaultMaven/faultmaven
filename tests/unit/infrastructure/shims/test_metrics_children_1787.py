"""#1787: a labelled counter declares its children, and the bounded ones exist at 0.

``prometheus_client`` creates a labelled child on its first ``.labels()``, so a
series first appears already at 1 and ``increase()``/``rate()`` never see its
first event. The shim therefore refuses a labelled collector that declares
neither ``label_values`` (a counter's combinations created at 0, unless
``sparse``) nor ``lazy_labels`` (why a label is open-ended), with metrics on or
off. What a declared set then admits: ``test_metric_vocabularies_2749.py``.

The refusals need no ``prometheus_client``. The tests that need a real counter
skip without it; CI's cloud slice runs them.
"""

import itertools
import json
import subprocess
import sys
from pathlib import Path

import pytest

import faultmaven
from faultmaven.infrastructure.shims.metrics import (
    DECLARED_CHILDREN,
    MAX_DECLARED_CHILDREN,
    Counter,
    Gauge,
    Histogram,
    Info,
    Summary,
    is_real,
)
from tests.unit.infrastructure.shims.collector_modules import COLLECTOR_MODULES

pytestmark = pytest.mark.unit

_BAD_DECLARATIONS = {
    "neither": {},
    "both": {"label_values": {"a": ("x",)}, "lazy_labels": "open"},
    "a key that is not a label": {"label_values": {"b": ("x",)}},
    "an empty value set": {"label_values": {"a": ()}},
    "a bare string as a value set": {"label_values": {"a": "xy"}},
    "an empty lazy reason": {"lazy_labels": "  "},
}
# ``other`` is one of the children, so MAX declared values are one too many.
_TOO_MANY = {"a": [str(i) for i in range(MAX_DECLARED_CHILDREN)]}
_BAD_COUNTER_DECLARATIONS = {
    "too many children": {"label_values": _TOO_MANY},
    "an empty sparse reason": {"label_values": _TOO_MANY, "sparse": " "},
    "sparse where every child fits": {"label_values": {"a": ("x",)}, "sparse": "y"},
    "sparse without a set": {"lazy_labels": "open", "sparse": "why"},
}


@pytest.mark.parametrize("enabled", ["false", "true"])
@pytest.mark.parametrize("factory", [Counter, Histogram, Gauge, Summary, Info])
@pytest.mark.parametrize("shape", sorted(_BAD_DECLARATIONS))
def test_an_undeclared_labelled_collector_is_refused(
    monkeypatch, enabled, factory, shape
):
    monkeypatch.setenv("ENABLE_METRICS", enabled)
    with pytest.raises(ValueError, match="'fm1787_refused'"):
        factory("fm1787_refused", "d", labelnames=["a"], **_BAD_DECLARATIONS[shape])


@pytest.mark.parametrize("enabled", ["false", "true"])
@pytest.mark.parametrize("shape", sorted(_BAD_COUNTER_DECLARATIONS))
def test_a_counter_past_the_cap_says_it_is_sparse(monkeypatch, enabled, shape):
    monkeypatch.setenv("ENABLE_METRICS", enabled)
    with pytest.raises(ValueError, match="'fm1787_refused_total'"):
        Counter(
            "fm1787_refused_total",
            "d",
            labelnames=["a"],
            **_BAD_COUNTER_DECLARATIONS[shape],
        )


@pytest.mark.parametrize("enabled", ["false", "true"])
def test_an_unlabelled_counter_takes_neither(monkeypatch, enabled):
    monkeypatch.setenv("ENABLE_METRICS", enabled)
    with pytest.raises(ValueError, match="'fm1787_plain_total'"):
        Counter("fm1787_plain_total", "d", lazy_labels="no labels to be open")
    with pytest.raises(ValueError, match="'fm1787_plain_total'"):
        Counter("fm1787_plain_total", "d", label_values={})


def test_metrics_off_creates_nothing(monkeypatch):
    monkeypatch.setenv("ENABLE_METRICS", "false")
    before = list(DECLARED_CHILDREN)
    counter = Counter(
        "fm1787_off_total", "d", labelnames=["a"], label_values={"a": ("x", "y")}
    )
    assert not is_real(counter)
    assert DECLARED_CHILDREN == before


def _samples(registry, family_name):
    return {
        tuple(sorted(s.labels.items())): s.value
        for family in registry.collect()
        if family.name == family_name
        for s in family.samples
        if s.name.endswith("_total")
    }


def test_every_declared_child_is_exposed_at_zero_before_any_event(monkeypatch):
    prometheus_client = pytest.importorskip("prometheus_client")
    monkeypatch.setenv("ENABLE_METRICS", "true")
    registry = prometheus_client.CollectorRegistry()
    counter = Counter(
        "fm1787_on_total",
        "d",
        labelnames=["gate", "reason"],
        registry=registry,
        label_values={"gate": ("g1", "g2"), "reason": ("stale", "untargeted")},
    )
    zero = {
        (("gate", g), ("reason", r)): 0.0
        for g in ("g1", "g2", "other")
        for r in ("stale", "untargeted", "other")
    }
    assert _samples(registry, "fm1787_on") == zero
    assert DECLARED_CHILDREN[-1] == (
        "fm1787_on",
        ("gate", "reason"),
        tuple(
            itertools.product(("g1", "g2", "other"), ("stale", "untargeted", "other"))
        ),
    )

    counter.labels(gate="g2", reason="stale").inc()
    assert _samples(registry, "fm1787_on") == {
        **zero,
        (("gate", "g2"), ("reason", "stale")): 1.0,
    }


@pytest.mark.parametrize("enabled", ["false", "true"])
def test_a_generator_value_set_is_read_once(monkeypatch, enabled):
    monkeypatch.setenv("ENABLE_METRICS", enabled)
    if enabled == "false":
        counter = Counter(
            "fm1787_gen_off_total",
            "d",
            labelnames=["a"],
            label_values={"a": (v for v in ("x", "y"))},
        )
        assert not is_real(counter)
        return
    prometheus_client = pytest.importorskip("prometheus_client")
    registry = prometheus_client.CollectorRegistry()
    Counter(
        "fm1787_gen_total",
        "d",
        labelnames=["a"],
        registry=registry,
        label_values={"a": (v for v in ("x", "y"))},
    )
    assert _samples(registry, "fm1787_gen") == {
        (("a", value),): 0.0 for value in ("x", "y", "other")
    }


#: The families #2749 removed: nothing wrote them.
_WRITERLESS = {
    "case_operations",
    "knowledge_queries",
    "active_sessions_total",
    "faultmaven_active_sessions",
    "faultmaven_evidence_turn_async_retry_enqueued",
    "faultmaven_evidence_turn_async_retry_outcome",
    "faultmaven_evidence_turn_async_retry_latency_seconds",
    "faultmaven_llm_requests",
    "faultmaven_llm_request_duration_seconds",
}

_MARKER = "@@RESULT@@"

_CHILD = r"""
import importlib, json, sys
from prometheus_client import REGISTRY
from prometheus_client.metrics import MetricWrapperBase

modules = [importlib.import_module(name) for name in sys.argv[1:]]

# Three rare counters added after #1776 fixed the class once (#1787's examples).
named = {
    "driver_release": REGISTRY.get_sample_value(
        "faultmaven_case_driver_release_failed_total", {"hook": "deactivation"}
    ),
    "chat_data_saved": REGISTRY.get_sample_value(
        "faultmaven_chat_data_offer_events_total", {"event": "saved"}
    ),
    "unleased_no_store": REGISTRY.get_sample_value(
        "case_unleased_turns_total", {"reason": "no_store"}
    ),
    # The exchange's client mismatch (#2750).
    "client_mismatch": REGISTRY.get_sample_value(
        "oauth_token_exchange_errors_total",
        {"grant_type": "authorization_code", "error_code": "CLIENT_MISMATCH"},
    ),
    # The outcome-prose counter's ruled sets (#2811 S2c-3b).
    "outcome_prose": REGISTRY.get_sample_value(
        "faultmaven_narration_outcome_prose_total",
        {"provider": "unknown", "set": "problem_confirmed"},
    ),
    "model_turns": REGISTRY.get_sample_value(
        "faultmaven_investigating_model_turns_total",
        {"provider": "unknown", "reason": "context_length"},
    ),
}

from faultmaven.infrastructure.shims.metrics import (
    DECLARED_CHILDREN, LAZY_DECLARED, ClosedMetric
)

# Every labelled collector bound at module level in the metric modules is
# declared; a closed one is bound in its wrapper.
recorded = {name for name, _, _ in DECLARED_CHILDREN} | {n for n, _ in LAZY_DECLARED}
bound = [value for module in modules for value in vars(module).values()]
collectors = [
    v._closed_metric if isinstance(v, ClosedMetric) else v for v in bound
]
labelled = {
    c._name for c in collectors if isinstance(c, MetricWrapperBase) and c._labelnames
}
undeclared = sorted(labelled - recorded)

exposed = {}
for family in REGISTRY.collect():
    exposed[family.name] = len(family.samples)

missing, nonzero = [], []
for name, labelnames, combos in DECLARED_CHILDREN:
    for combo in combos:
        value = REGISTRY.get_sample_value(name + "_total", dict(zip(labelnames, combo)))
        if value is None:
            missing.append([name, list(combo)])
    for family in REGISTRY.collect():
        if family.name == name:
            nonzero += [
                [s.name, s.labels]
                for s in family.samples
                if s.name.endswith("_total") and s.value != 0
            ]
print("@@RESULT@@" + json.dumps({
    "file": importlib.import_module("faultmaven").__file__,
    "named": named,
    "declared": sorted(name for name, _, _ in DECLARED_CHILDREN),
    "labelled": sorted(labelled),
    "undeclared": undeclared,
    "exposed": exposed,
    "childless": sorted(name for name, _, combos in DECLARED_CHILDREN if not combos),
    "missing": missing,
    "nonzero": nonzero,
}))
"""


def test_every_bounded_series_is_exported_at_zero_from_import(tmp_path):
    pytest.importorskip("prometheus_client")
    repo_root = Path(faultmaven.__file__).resolve().parent.parent
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(repo_root),
        "ENABLE_METRICS": "true",
    }
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD, *COLLECTOR_MODULES],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    line = next(ln for ln in proc.stdout.splitlines() if ln.startswith(_MARKER))
    result = json.loads(line[len(_MARKER) :])
    assert result["file"].startswith(str(repo_root))
    assert result["named"] == {
        "driver_release": 0.0,
        "chat_data_saved": 0.0,
        "unleased_no_store": 0.0,
        "client_mismatch": 0.0,
        "outcome_prose": 0.0,
        "model_turns": 0.0,
    }
    assert len(result["declared"]) == len(set(result["declared"]))
    # Positive control: the walk sees a closed, a sparse and a lazy counter, a
    # histogram and a gauge.
    assert {
        "faultmaven_tool_call_attempts",
        "faultmaven_evidence_reclassification",
        "llm_requests",
        "faultmaven_tool_result_chars",
        "faultmaven_cases",
    } <= set(result["labelled"])
    assert result["undeclared"] == []
    assert result["missing"] == []
    assert result["nonzero"] == []
    # A sparse counter, a labelled histogram and a labelled gauge have no child
    # before their first use.
    assert {
        "llm_model_content_violations",
        "faultmaven_evidence_reclassification",
        "faultmaven_schema_field_repairs",
        "faultmaven_requests",
        "faultmaven_tool_result_chars",
        "faultmaven_cases",
    } <= set(result["childless"])
    assert {result["exposed"][name] for name in result["childless"]} == {0}
    # #2746 and the other series no code wrote.
    assert not _WRITERLESS & set(result["exposed"])
