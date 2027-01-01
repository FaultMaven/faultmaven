"""The prompt's contract for using a runbook in an investigation.

The model searches when a runbook could change its next step, as often as the
leading cause changes, and a runbook Cause that matches LEADS the investigation:
it becomes a hypothesis the case's own evidence has to validate, beside whatever
else would explain the symptom. It used to be told to search exactly once and to
take a matching Cause as the hypothesis, skipping its own.

These are string-presence assertions: they hold the load-bearing pieces in the
prompt, not that a model follows them (an eval concern).
"""

from __future__ import annotations

import re
from uuid import uuid4

import pytest

from faultmaven.core.investigation.milestone_engine.tool_messages import (
    _build_da_system_instruction,
)
from faultmaven.core.investigation.prompts.templates import inquiry
from faultmaven.core.investigation.prompts.templates.assembly import (
    _select_diagnosis_block,
)
from faultmaven.core.investigation.prompts.templates.diagnosis import (
    _CHAIN_EMISSION_BLOCK,
    rca_diagnosis_block,
)
from faultmaven.core.investigation.prompts.templates.treatment import (
    mitigation_instructions,
    treatment_instructions,
)
from faultmaven.modules.case.contracts import (
    Case,
    CaseSeverity,
    CaseState,
    InquiryData,
    InvestigationStage,
    ProblemVerification,
)
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN

NO_TOOLS: frozenset[str] = frozenset()


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def _one_match() -> str:
    """The outcome for exactly one matching Cause."""
    text = _flat(rca_diagnosis_block(DEFAULT_GIVEN))
    start = text.index("**Exactly one Cause matches:**")
    return text[start : text.index("**Two or more Causes plausibly match:**")]


@pytest.mark.unit
class TestAMatchLeads:
    def test_it_is_recorded_as_the_leading_hypothesis(self):
        text = _one_match()
        assert "LEADING hypothesis, not the answer" in text
        assert "`hypotheses_to_add`" in text
        assert "state=ACTIVE" in text

    def test_the_cases_evidence_validates_it_and_the_runbook_cannot(self):
        text = _one_match()
        assert "Link the case evidence that shows its Indicators (SUPPORTS)" in text
        assert "that can validate it, the runbook cannot" in text

    def test_the_reply_names_the_alternative_and_what_would_rule_it_out(self):
        text = _one_match()
        # That reply only: the block renders every turn the Cause leads.
        assert "In that reply, name what else would explain the symptom" in text
        assert "the finding that would rule this Cause out" in text
        assert "if case evidence points there too, add that hypothesis" in text

    def test_the_permanent_fix_has_the_one_bar_every_fix_has(self):
        """Not a bar of its own: a match has already linked its evidence, so
        "once evidence supports it" would let a resemblance through."""
        assert (
            "otherwise a `remediation` or `defensive_fix` when Propose Solution "
            "(step 4) allows it" in _one_match()
        )
        text = _flat(rca_diagnosis_block(DEFAULT_GIVEN))
        assert "4. **Propose Solution**" in text
        assert "The remediation waits for the cause." in text

    def test_the_progression_applies_to_a_leading_cause(self):
        """The testing and the fix rules live in the progression, so a header
        that keeps it for the other case tells the model to skip them."""
        for given in (DEFAULT_GIVEN, NO_TOOLS):
            text = _flat(rca_diagnosis_block(given))
            assert (
                "**YOUR PROGRESSION:** A leading Cause from USING RUNBOOKS above is "
                "one hypothesis here: test it (step 3) and propose its fix (step 4) "
                "like any other." in text
            )
            assert "discovery path" not in text

    def test_nothing_tells_the_model_to_stop_thinking_of_other_causes(self):
        for given in (DEFAULT_GIVEN, NO_TOOLS):
            text = _flat(rca_diagnosis_block(given))
            assert "Skip independent hypothesis" not in text
            assert "that Cause IS your hypothesis" not in text

    def test_the_other_two_outcomes_are_present(self):
        text = rca_diagnosis_block(DEFAULT_GIVEN)
        assert "Two or more Causes plausibly match" in text
        assert "disambiguating question" in text
        assert "No Cause's Indicators match" in text

    def test_no_knowledge_match_is_asked_for(self):
        # No schema carries knowledge_match since it was removed as never read
        # (#2800).
        text = rca_diagnosis_block(DEFAULT_GIVEN)
        assert "knowledge_match" not in text
        assert "match_likelihood" not in text


@pytest.mark.unit
class TestTheSearchIsTheModelsChoice:
    def test_diagnosis_asks_for_it_when_it_could_change_the_next_step(self):
        text = _flat(rca_diagnosis_block(DEFAULT_GIVEN))
        assert "when a runbook could change your next step" in text
        assert "again when the leading cause changes" in text
        assert "MUST search KB" not in text

    def test_diagnosis_bounds_it(self):
        text = _flat(rca_diagnosis_block(DEFAULT_GIVEN))
        assert "Do not repeat a search this turn already ran." in text
        assert "Do NOT call kb_qa in Zone 1" in text

    def test_the_search_strategy_leaves_the_when_to_that_section(self):
        text = _flat(rca_diagnosis_block(DEFAULT_GIVEN))
        assert "Call it when USING RUNBOOKS above says to" in text

    def test_the_tool_loop_says_the_same(self):
        text = _flat(_build_da_system_instruction(sorted(DEFAULT_GIVEN), "Schema"))
        assert "when a runbook could change your next step" in text
        assert "when evidence alone doesn't explain the issue" not in text

    def test_relief_and_a_failed_fix_ask_for_it_only_with_the_tool(self):
        assert "search `kb_qa`" in _flat(mitigation_instructions(DEFAULT_GIVEN))
        assert "search `kb_qa` again" in _flat(treatment_instructions(DEFAULT_GIVEN))
        assert "kb_qa" not in mitigation_instructions(NO_TOOLS)
        assert "kb_qa" not in treatment_instructions(NO_TOOLS)

    def test_every_template_that_names_the_section_uses_its_name(self):
        assert "**USING RUNBOOKS (Zone 2 only):**" in rca_diagnosis_block(DEFAULT_GIVEN)
        naming = [
            text
            for text in vars(inquiry).values()
            if isinstance(text, str) and "Cause-attribution behaviour" in text
        ]
        assert naming, "premise: INQUIRY's confirm turn points at the section"
        for text in naming:
            assert "USING RUNBOOKS section for Cause-attribution" in _flat(text)


def _diagnosis_case() -> Case:
    return Case(
        case_id=f"case_{uuid4().hex[:12]}",
        user_id="u",
        enterprise_id="o",
        title="t",
        description="d",
        state=CaseState.INVESTIGATING,
        current_stage=InvestigationStage.DIAGNOSIS,
        inquiry=InquiryData(
            proposed_problem_statement="X fails",
            problem_statement_confirmed=True,
        ),
        problem_verification=ProblemVerification(
            symptom_statement="X fails", severity=CaseSeverity.HIGH
        ),
        current_turn=1,
    )


@pytest.mark.unit
def test_every_diagnosing_turn_gets_the_same_directive():
    """One directive for every case: nothing writes seeded candidates, so it is
    never swapped out."""
    block = _select_diagnosis_block(_diagnosis_case(), DEFAULT_GIVEN)
    assert "LEADING hypothesis, not the answer" in block
    assert block == rca_diagnosis_block(DEFAULT_GIVEN) + _CHAIN_EMISSION_BLOCK
