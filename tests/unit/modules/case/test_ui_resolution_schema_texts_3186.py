"""The ``/ui`` resolution models' published texts say what they hold (#3186,
folded into #3140 S4c-4).

``_transform_resolved`` serves RESOLVED and CLOSED cases alike, sets
``applied_by`` to the case's effective driver (ADR-020 D6) and ``applied_at``
to ``resolved_at``, else the case's last update: nothing records who ran a fix
or when. A CLOSED case may carry an investigation.
"""

import pytest
from fastapi import FastAPI

from faultmaven.modules.case.api.routes.router import router as case_router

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


def test_applied_at_names_resolved_at_not_a_fix_time(schemas):
    text = schemas["SolutionSummary"]["properties"]["applied_at"]["description"]
    assert "`resolved_at`" in text
    assert "last update" in text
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
    ("CaseUIResponse_Resolved", "resolved_at"): ["`resolved_at`", "last update"],
    ("CaseUIResponse_Resolved", "problem_statement"): ["`case.description`"],
    ("CaseUIResponse_Resolved", "root_cause"): ["concluded, if any"],
    ("CaseUIResponse_Resolved", "solution_applied"): ["holds as executed"],
    ("CaseUIResponse_Resolved", "verification_status"): ["confirms the fix"],
    ("CaseUIResponse_Resolved", "reports_available"): ["summary report", "runbook"],
    ("RootCauseSummary", "description"): ["No root cause was recorded."],
    ("RootCauseSummary", "root_cause_id"): ["hypothesis", "'unknown'"],
    ("RootCauseSummary", "category"): ["database", "security", "'other'"],
    ("SolutionSummary", "description"): ["No fix was recorded as executed."],
    ("SolutionVerificationData", "verified"): ["`resolution_declined`"],
    ("SolutionVerificationData", "verification_method"): [
        "'Evidence recorded in the case'",
        "'Not verified'",
        "'Not recorded'",
    ],
    ("SolutionVerificationData", "details"): ["closure's statement"],
    ("ResolutionSummary", "total_duration_minutes"): ["`resolved_at`", "0 when"],
    ("ResolutionSummary", "key_insights"): ["contributing factors"],
    ("ReportAvailability", "status"): ["auto_generated | skipped", "available | draft"],
    ("ReportAvailability", "reason"): ["skipped", "the draft's title"],
}


@pytest.mark.parametrize("component, field", sorted(_CORRECTED))
def test_each_corrected_text_states_what_the_adapter_fills(schemas, component, field):
    text = schemas[component]["properties"][field]["description"]
    for words in _CORRECTED[(component, field)]:
        assert words in text, (component, field, words)
