"""The ``/ui`` resolution models' published texts say what they hold (#3186,
folded into #3140 S4c-4).

``_transform_resolved`` serves RESOLVED and CLOSED cases alike, sets
``applied_by`` to the case's effective driver (ADR-020 D6) and ``applied_at``
to the case's terminal time, ``resolved_at`` else ``closed_at`` (#3208):
nothing records who ran a fix or when. A CLOSED case may carry an
investigation. Each literal a text quotes is what the adapter returns.
"""

import pytest
from fastapi import FastAPI

from faultmaven.modules.case.api.routes.router import router as case_router
from faultmaven.modules.case.domain.services.case_ui_adapter import (
    transform_case_for_ui,
)
from tests.unit.modules.case.domain.services.test_case_ui_adapter import (
    _make_closed_case,
    _make_resolved_case,
    _recorded,
)

pytestmark = pytest.mark.unit

#: The models ``_transform_resolved`` builds.
_TERMINAL_MODELS = [
    "RootCauseSummary",
    "SolutionSummary",
    "SolutionVerificationData",
    "ResolutionSummary",
    "ReportAvailability",
    "CaseUIResponse_Resolved",
]


@pytest.fixture(scope="module")
def schemas() -> dict:
    app = FastAPI()
    app.include_router(case_router, prefix="/api/v1")
    return app.openapi()["components"]["schemas"]


@pytest.mark.parametrize("model", _TERMINAL_MODELS)
def test_each_terminal_model_says_it_serves_resolved_and_closed(schemas, model):
    description = schemas[model]["description"]
    assert "for a RESOLVED or CLOSED case" in description
    assert "RESOLVED phase" not in description


def test_applied_by_names_the_effective_driver(schemas):
    text = schemas["SolutionSummary"]["properties"]["applied_by"]["description"]
    assert "effective driver" in text
    assert "agent" not in text


def test_applied_at_names_the_terminal_time_not_a_fix_time(schemas):
    text = schemas["SolutionSummary"]["properties"]["applied_at"]["description"]
    assert "`resolved_at`" in text
    assert "`closed_at`" in text
    assert "with or without a recorded fix" in text
    assert text != "When solution was applied"


def test_the_terminal_state_does_not_say_a_closed_case_was_not_investigated(
    schemas,
):
    state = schemas["CaseUIResponse_Resolved"]["properties"]["state"]
    assert "without investigation" not in state["description"]
    assert "A closed case may carry an investigation" in state["description"]


#: (component, field): the words each corrected text states, as the adapter
#: (``_transform_resolved`` and its helpers) and the case-ui route fill it.
_CORRECTED = {
    ("CaseUIResponse_Resolved", "resolved_at"): [
        "a RESOLVED case's `resolved_at`",
        "a CLOSED case's `closed_at`",
    ],
    ("CaseUIResponse_Resolved", "problem_statement"): ["`case.description`"],
    ("CaseUIResponse_Resolved", "root_cause"): ["concluded, if any"],
    ("CaseUIResponse_Resolved", "solution_applied"): ["`SolutionSummary.description`"],
    ("CaseUIResponse_Resolved", "verification_status"): ["`SolutionVerificationData`"],
    ("CaseUIResponse_Resolved", "reports_available"): [
        "drafted or published",
        "conversion service",
    ],
    ("RootCauseSummary", "description"): ["No root cause was recorded."],
    ("RootCauseSummary", "root_cause_id"): [
        "first VALIDATED hypothesis",
        "standing hypothesis the conclusion named",
        "'unknown'",
    ],
    ("RootCauseSummary", "category"): ["database", "security", "'other'"],
    ("SolutionSummary", "description"): [
        "No fix was recorded as executed.",
        "folded under the case's current state",
    ],
    ("SolutionSummary", "applied_at"): ["a CLOSED case's `closed_at`"],
    ("SolutionVerificationData", "verified"): [
        "`resolution_declined`",
        "folded under the case's current state",
    ],
    ("SolutionVerificationData", "verification_method"): [
        "'Evidence recorded in the case'",
        "'Not verified'",
        "'Not recorded'",
    ],
    ("SolutionVerificationData", "details"): ["closure's statement"],
    ("ResolutionSummary", "total_duration_minutes"): [
        "a RESOLVED case's `resolved_at`",
        "a CLOSED case's `closed_at`",
    ],
    ("ResolutionSummary", "hypotheses_tested"): ["RETIRED with no evidence"],
    ("ResolutionSummary", "key_insights"): ["contributing factors"],
    ("ReportAvailability", "status"): [
        "auto_generated | skipped",
        "available (published) | draft",
    ],
    ("ReportAvailability", "reason"): ["skipped", "its title"],
}


@pytest.mark.parametrize("component, field", sorted(_CORRECTED))
def test_each_corrected_text_states_what_the_adapter_fills(schemas, component, field):
    text = schemas[component]["properties"][field]["description"]
    for words in _CORRECTED[(component, field)]:
        assert words in text, (component, field, words)


def _quotes(text: str, literal) -> bool:
    return f"'{literal}'" in text or f'"{literal}"' in text


def _no_record_cases():
    """A RESOLVED and a CLOSED case with no conclusion, hypothesis, fix or
    outcome record."""
    return _make_resolved_case(hypotheses={}), _make_closed_case(hypotheses={})


#: (component, field, the view's attribute path): each quoted literal a text
#: states for a case with nothing on record.
_NOTHING_ON_RECORD = [
    ("RootCauseSummary", "description", "root_cause.description"),
    ("RootCauseSummary", "root_cause_id", "root_cause.root_cause_id"),
    ("RootCauseSummary", "category", "root_cause.category"),
    ("SolutionSummary", "description", "solution_applied.description"),
    (
        "SolutionVerificationData",
        "verification_method",
        "verification_status.verification_method",
    ),
    ("SolutionVerificationData", "details", "verification_status.details"),
]


def _at(view, path: str):
    for name in path.split("."):
        view = getattr(view, name)
    return view


@pytest.mark.parametrize("component, field, path", _NOTHING_ON_RECORD)
def test_each_quoted_literal_is_what_the_adapter_returns(
    schemas, component, field, path
):
    text = schemas[component]["properties"][field]["description"]
    for case in _no_record_cases():
        got = _at(transform_case_for_ui(case), path)
        assert _quotes(text, got), (case.state, path, got)


def test_each_terminal_time_is_the_one_the_texts_name(schemas):
    resolved, closed = _no_record_cases()
    view = transform_case_for_ui(closed)
    assert closed.resolved_at is None
    assert view.resolved_at == view.solution_applied.applied_at == closed.closed_at
    assert transform_case_for_ui(resolved).resolved_at == resolved.resolved_at


def test_the_verification_methods_are_the_texts_literals(schemas):
    text = schemas["SolutionVerificationData"]["properties"]["verification_method"][
        "description"
    ]
    resolved, closed = _no_record_cases()
    confirmed = _recorded(_make_resolved_case(hypotheses={}), rows=["ev_x"])
    unverified = _recorded(_make_closed_case(hypotheses={}))
    methods = {
        transform_case_for_ui(case).verification_status.verification_method
        for case in (resolved, closed, confirmed, unverified)
    }
    assert methods == {"Not recorded", "Evidence recorded in the case", "Not verified"}
    assert all(_quotes(text, method) for method in methods)


def test_the_summary_report_statuses_are_the_texts_values(schemas):
    text = schemas["ReportAvailability"]["properties"]["status"]["description"]
    for case in _no_record_cases():
        (report,) = transform_case_for_ui(case).reports_available
        assert report.status in ("auto_generated", "skipped")
        assert report.status in text
