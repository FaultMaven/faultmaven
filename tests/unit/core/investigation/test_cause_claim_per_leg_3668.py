"""#3668: what each surface says of the cause, on each identification leg.

One hypothesis at a likelihood of 0.6 opens the engine's gates: a fix can be
offered and registered on it, and the case can be resolved on it. It does not
identify a cause, and a user used to be told that it did: "a root cause was
identified; no fix of it was confirmed" on a case whose reply said nothing was
established. Every text below asks ``cause_claim``; ``test_cause_claim_readers_3668``
holds a new one to it.
"""

import pytest

from faultmaven.core.investigation.cause_identification import (
    CauseClaim,
    cause_claim,
    cause_identification_leg,
    likely_cause_text,
    qualified_cause,
)
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    _solution_cause_validated,
)
from faultmaven.core.investigation.milestone_engine.terminal_replies import (
    resolution_content,
)
from faultmaven.core.investigation.narration.notices import (
    _licence_refused_line,
    registration_lead,
)
from faultmaven.core.investigation.narration.offers import closure_message
from faultmaven.core.investigation.narration.replies import (
    NO_ROOT_ON_RECORD,
    closed_line,
    confirmation_params_of,
    identified_unconfirmed,
)
from faultmaven.core.investigation.outcome import narration_outcome
from faultmaven.core.investigation.terminal_transitions import (
    assess_closure_readiness,
    derive_closure_reason,
    resolution_record_lines,
)
from faultmaven.modules.case.contracts import (
    ClosureReason,
    ProblemStatus,
    Solution,
    SolutionType,
)
from tests.case_builders import investigating_case
from tests.unit.core.investigation.reply_cases_2811 import _held, _rcc, _wc

pytestmark = pytest.mark.unit

_LIKELY = "the checkout pool is capped at 20 connections"
_ROOT = "max_connections is 20"
_IDENTIFYING = ("chain", "rcc")
_IE = ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE


def _on(leg):
    """An open case with a solution on record whose cause rests on ``leg``."""
    case = investigating_case()
    case.progress.problem_status = ProblemStatus.VERIFIED
    case.solutions = [
        Solution(
            solution_id="sol_00000000aaaa",
            solution_type=SolutionType.CONFIG_CHANGE,
            title="raise max_connections",
            longterm_fix="set max_connections to 100",
        )
    ]
    if leg == "rcc":
        _rcc(case)
    elif leg == "working_conclusion":
        _wc(case)
    assert cause_identification_leg(case) == leg
    return case


def test_a_likelihood_opens_the_gates_and_identifies_no_cause():
    assert {
        leg: cause_claim(leg) for leg in (None, "chain", "rcc", "working_conclusion")
    } == {
        None: CauseClaim.NONE,
        "chain": CauseClaim.IDENTIFIED,
        "rcc": CauseClaim.IDENTIFIED,
        "working_conclusion": CauseClaim.LIKELY,
    }
    case = _on("working_conclusion")
    assert _solution_cause_validated(case), "it still licenses a fix (M5)"
    assert likely_cause_text(case) == _LIKELY


@pytest.mark.parametrize("leg", [None, "rcc"])
def test_a_likely_cause_is_named_only_while_the_cause_is_a_likelihood(leg):
    case = _on(leg)
    if leg:
        _wc(case)
    assert likely_cause_text(case) is None


# --- the closing line ------------------------------------------------------


@pytest.mark.parametrize("leg", _IDENTIFYING)
def test_an_unconfirmed_close_says_an_identified_cause_was_identified(leg):
    assert closed_line(_IE, leg, ()) == (
        "Case closed — a root cause was identified; no fix of it was confirmed. "
        "No fix was recorded as carried out in the case."
    )
    assert identified_unconfirmed(_IE, leg, ())


def test_an_unconfirmed_close_says_a_likely_cause_was_not_established():
    assert closed_line(_IE, "working_conclusion", ()) == (
        "Case closed — a likely cause is on record but was not established; no fix "
        "of it was confirmed. No fix was recorded as carried out in the case."
    )
    assert closed_line(_IE, "working_conclusion", (), reported=(6,)).endswith(
        "it was not registered as a fix of the likely cause."
    )
    # The report's Data Boundary and Recommendation read this.
    assert not identified_unconfirmed(_IE, "working_conclusion", ())


def test_an_unconfirmed_close_with_no_cause_names_none():
    line = closed_line(_IE, None, ())
    assert "root cause was identified" not in line and "likely" not in line


@pytest.mark.parametrize("leg", _IDENTIFYING)
def test_a_deferred_close_documents_an_identified_cause(leg):
    line = closed_line(ClosureReason.SOLUTION_DEFERRED, leg, ())
    assert "likely" not in line


def test_an_old_deferred_close_on_a_likelihood_says_so():
    """No close derives this now; records written before hold it."""
    assert closed_line(ClosureReason.SOLUTION_DEFERRED, "working_conclusion", ()) == (
        "Case closed — a likely cause, not established, and a fix for it are on "
        "record. It was not recorded as carried out in the case."
    )


@pytest.mark.parametrize(
    "leg, reason",
    [
        (None, _IE),
        ("rcc", ClosureReason.SOLUTION_DEFERRED),
        ("working_conclusion", _IE),
    ],
)
def test_a_close_is_deferred_only_on_an_identified_cause(leg, reason):
    """``solution_deferred`` says "cause identified"."""
    assert derive_closure_reason(_on(leg)) == reason


# --- the offers ------------------------------------------------------------


def test_the_close_summary_names_the_cause_by_what_is_known_of_it():
    texts = {
        leg: closure_message(assess_closure_readiness(_on(leg)).offer_params())
        for leg in (None, "rcc", "working_conclusion")
    }
    assert f"- **Root cause identified**: {_ROOT}" in texts["rcc"]
    assert f"- **Likely cause, not established**: {_LIKELY}" in (
        texts["working_conclusion"]
    )
    assert "Root cause identified" not in texts["working_conclusion"]
    assert "cause" not in texts[None].lower()


def test_the_resolve_confirmation_names_the_cause_by_what_is_known_of_it():
    def root(leg):
        case = _on(leg)
        return confirmation_params_of(leg, "", resolution_content(case))["root"]

    assert root(None) == NO_ROOT_ON_RECORD
    assert root("rcc") == _ROOT
    assert root("working_conclusion") == f"{_LIKELY} (likely, not established)"


def test_the_record_lines_name_the_cause_by_what_is_known_of_it():
    def cause_line(case):
        return next(
            line
            for line in resolution_record_lines(case).splitlines()
            if line.startswith("- **The cause**")
        )

    def bare():
        case = _held()
        case.root_cause_conclusion = case.working_conclusion = None
        return case

    likely = cause_line(_wc(bare()))
    assert "(likely, not established): " in likely
    assert "likely" not in cause_line(_rcc(bare()))


def test_no_cause_is_never_qualified():
    assert qualified_cause(CauseClaim.IDENTIFIED, "x") == "x"
    assert qualified_cause(CauseClaim.LIKELY, "x") == "x (likely, not established)"


# --- the model -------------------------------------------------------------


@pytest.mark.parametrize(
    "leg, lead",
    [
        ("rcc", "The root cause is established now"),
        (None, "A fix of its cause can be registered now"),
    ],
)
def test_the_model_is_told_what_lets_the_fix_register(leg, lead):
    outcome = narration_outcome(_on(leg))
    assert registration_lead(outcome) == lead


def test_the_model_keeps_its_route_on_a_likelihood_and_is_told_what_it_is():
    outcome = narration_outcome(_on("working_conclusion"))
    line = _licence_refused_line({"variant": "downgraded"}, "act_1", outcome)
    assert registration_lead(outcome) in line
    assert "solution_accepted" in line and "act_1" in line
    assert "likely" in line and "not yet validated" in line
    assert "is established now" not in line
