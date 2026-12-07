"""Relief does not wait for the cause; a request asks for what is in reach; a
refusal covers what it names (#3319, #3320, #3321's refusal half).

An ongoing, user-facing outage had its immediate cause found in the first
replies, yet no relief was ever proposed: the only mitigation recipe sat under
"When you've identified the root cause", the worked example asked the why
before proposing a fix, and the urgency block named no record-based trigger.
The same runs re-asked an outside operator's internals in new words, and read
one bare refusal as a whole kind of data unavailable.

These are render tests: they pin what the prompt states, for both a turn given
the default tools and a tool-less one.
"""

from __future__ import annotations

import hashlib
import re

import pytest

from faultmaven.core.investigation.narration.prompt_state import FocusZone
from faultmaven.core.investigation.prompts.templates import diagnosis
from faultmaven.core.investigation.prompts.templates.assembly import (
    _RELIEF_FOCUS,
    _get_diagnosis_focus_emphasis,
    _select_diagnosis_block,
    get_prompt_for_case,
)
from faultmaven.core.investigation.prompts.templates.blocks import (
    _ROOT_CAUSE_TEST_BLOCK,
)
from faultmaven.core.investigation.prompts.templates.diagnosis import (
    _EVIDENCE_NEEDS_LIFECYCLE_BLOCK,
    _EVIDENCE_REQUEST_FORMAT_BLOCK,
    _URGENCY_RECOGNITION_BLOCK,
    rca_diagnosis_block,
)
from faultmaven.core.investigation.prompts.templates.inquiry import INQUIRY_TEMPLATE
from faultmaven.core.investigation.prompts.templates.investigation import (
    INVESTIGATION_BASE,
)
from faultmaven.core.investigation.prompts.templates.tool_text import NO_TOOLS
from faultmaven.core.investigation.prompts.templates.treatment import (
    mitigation_instructions,
    treatment_instructions,
)
from faultmaven.modules.case.contracts import MitigationRecord, ProblemStatus
from tests.case_builders import inquiry_case, investigating_case
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN

pytestmark = pytest.mark.unit

GIVEN = pytest.mark.parametrize(
    "given", [DEFAULT_GIVEN, NO_TOOLS], ids=["tools", "toolless"]
)


def _flat(text: str) -> str:
    return " ".join(text.split())


def _diagnosis(given) -> str:
    return _flat(rca_diagnosis_block(given) + diagnosis._CHAIN_EMISSION_BLOCK)


def _section(text: str, start: str, end: str) -> str:
    return text[text.index(start) : text.index(end, text.index(start))]


def _case(stage: str = "diagnosis"):
    case = investigating_case(
        statement="Checkout requests fail for every customer",
        symptom="checkout returns 502 for every request",
        current_turn=4,
        problem_status=ProblemStatus.VERIFIED,
        temporal_state="ongoing",
    )
    if stage == "mitigation":
        case.progress.mitigation = MitigationRecord(proposed_at_turn=2, accepted=True)
    elif stage == "treatment":
        case.progress.solution_accepted = True
    return case


# ---------------------------------------------------------------------------
# Relief (#3319)
# ---------------------------------------------------------------------------


@GIVEN
def test_the_relief_rule_states_its_trigger(given):
    rule = _section(
        _diagnosis(given), "**URGENCY RECOGNITION", "**EVIDENCE REQUESTS:**"
    )
    assert "the problem is verified (symptom_verified)" in rule
    assert (
        "ongoing and hurting users or production now, as SEVERITY (critical or "
        "high) and TEMPORAL_STATE (ongoing) in <problem_context> show" in rule
    )
    assert "the gap cannot be closed this session by a fix already in hand" in rule
    assert (
        "Propose it whatever the root-cause progress, before the why is answered"
        in rule
    )
    # Relief by a route that does not lean on the broken restorer.
    assert (
        "When the mechanism that normally restores the failed state is what "
        "broke, the relief takes a route that does not depend on that mechanism" in rule
    )
    # Nothing in the rule gates the offer on identifying the cause.
    assert "identified" not in rule


@GIVEN
def test_the_relief_offer_is_tracked_and_says_what_it_is(given):
    rule = _section(
        _diagnosis(given), "**URGENCY RECOGNITION", "**EVIDENCE REQUESTS:**"
    )
    assert "its limits and risks, and that root-cause work continues" in rule
    assert "solution_type: workaround" in rule
    # Acceptance is unchanged.
    assert "set `mitigation_accepted=True`" in rule


@GIVEN
def test_the_relief_rule_states_its_exceptions_and_once(given):
    rule = _section(
        _diagnosis(given), "**URGENCY RECOGNITION", "**EVIDENCE REQUESTS:**"
    )
    assert "Do not offer it while the symptom is unverified" in rule
    assert "a revised problem statement awaits confirmation" in rule
    assert "the problem stands as a false alarm" in rule
    assert (
        "a mitigation is pending (ACTION_TYPE: MITIGATION in <pending_action>) or "
        "already in place" in rule
    )
    assert (
        "When the user declines, record it as a `user_context` journal entry, and "
        "do not offer relief again unless root-cause work stalls or the impact "
        "worsens" in rule
    )


@GIVEN
def test_the_worked_example_offers_relief_before_the_why_is_answered(given):
    text = _diagnosis(given)
    example = _section(text, "Example (TLS handshake failures)", "Build backward")
    offer = example.index(
        "offer renewing the cert by hand as the mitigation in the same turn"
    )
    assert offer < example.index("The turn the renewal config shows")
    assert "ask what renews it before proposing the remediation" in example
    assert "Renewing the cert by hand stays the mitigation" in example
    assert "is now the mitigation" not in example


@GIVEN
def test_step_four_proposes_relief_outside_the_identification_condition(given):
    text = _diagnosis(given)
    step = _section(text, "4. **Propose Solution**", "**COMPLIANCE DETECTION")
    relief = step.index("propose a mitigation (`solution_type: workaround`")
    assert relief < step.index("When you've identified the root cause")
    head = step[:relief]
    assert "Relief does not wait for this step" in head
    assert "once the problem is verified and still hurting users now" in head
    assert "no fix in hand that closes the gap this session" in head
    # The remediation stays gated on the ROOT-CAUSE TEST.
    gated = step[step.index("When you've identified the root cause") :]
    assert gated.index("Apply the ROOT-CAUSE TEST first") < gated.index(
        "propose the remediation once the cause passes both clauses"
    )


@pytest.mark.parametrize("zone", [FocusZone.CAUSE, FocusZone.CAUSE_STALE])
def test_both_cause_zones_point_at_the_relief_rule(zone):
    focus = _get_diagnosis_focus_emphasis(zone)
    assert focus.endswith(_RELIEF_FOCUS)
    line = _flat(_RELIEF_FOCUS)
    for anchor in (
        "<problem_context>",
        "SEVERITY",
        "TEMPORAL_STATE",
        "<pending_action> holds no MITIGATION",
        "URGENCY RECOGNITION's relief rule, its exceptions included",
    ):
        assert anchor in line


@pytest.mark.parametrize(
    "zone", [FocusZone.VERIFY, FocusZone.SOLUTION, FocusZone.PENDING]
)
def test_the_other_zones_do_not(zone):
    assert _flat(_RELIEF_FOCUS) not in _flat(_get_diagnosis_focus_emphasis(zone))


@GIVEN
def test_a_diagnosing_turn_renders_the_pointer_and_the_rule_it_names(given):
    prompt = _flat(get_prompt_for_case(_case(), "what now?", given_tools=given))
    assert prompt.count(_flat(_RELIEF_FOCUS)) == 1
    assert prompt.count("URGENCY RECOGNITION (relief does not wait for the cause)") == 1


def test_the_gap_clause_proposes_relief_on_its_own_terms():
    """The ROOT-CAUSE TEST renders in every stage, so its gap clause states
    the relief condition itself, naming no block only DIAGNOSIS carries."""
    text = _flat(_ROOT_CAUSE_TEST_BLOCK)
    gap = _section(
        text,
        "When the data to go further cannot be obtained",
        "When nothing on the user's side",
    )
    assert "say what is missing" in gap
    assert "stop and say what is missing" not in gap
    assert (
        "While the problem is still hurting users and nothing has been proposed "
        "to relieve it, propose relief that intercepts the deepest state the user "
        "can act on" in gap
    )
    assert "URGENCY RECOGNITION" not in gap


@pytest.mark.parametrize("stage", ["diagnosis", "mitigation", "treatment"])
def test_every_investigating_stage_carries_the_gap_relief(stage):
    prompt = _flat(get_prompt_for_case(_case(stage), "what now?"))
    assert prompt.count("propose relief that intercepts the deepest state") == 1


def test_inquiry_promises_relief_for_an_active_incident():
    text = _flat(INQUIRY_TEMPLATE)
    step = _section(
        text, "3. URGENCY CLASSIFICATION", "4. PROPOSE THE PROBLEM STATEMENT"
    )
    assert (
        "For CRITICAL or HIGH urgency that is ongoing, say in your reply that "
        "relief" in step
    )
    assert "will be offered as soon as the problem is confirmed" in step
    assert "Do not name or propose the relief yet" in step
    prompt = _flat(
        get_prompt_for_case(
            inquiry_case(statement="checkout fails"), "hi", given_tools=DEFAULT_GIVEN
        )
    )
    assert "will be offered as soon as the problem is confirmed" in prompt


# ---------------------------------------------------------------------------
# Reach (#3320 a)
# ---------------------------------------------------------------------------


@GIVEN
def test_an_evidence_request_asks_for_what_is_in_reach(given):
    block = _section(_diagnosis(given), "**EVIDENCE REQUESTS:**", "**EVIDENCE NEEDS")
    assert "**Whose data it is.**" in block
    assert "their organisation and the teams they can ask" in block
    assert "the customer-facing surface of services they use" in block
    assert (
        "An outside operator's internals (the logs, records or consoles of a "
        "service the user consumes but does not run) are not in reach" in block
    )
    assert (
        "ask for them at most once in total per outside operator, after the "
        'user-side check on the same question, and as optional ("if they expose '
        'it")' in block
    )
    assert (
        "When it is unclear which side the user is on, ask once what access they "
        "have" in block
    )


# ---------------------------------------------------------------------------
# Refusal scope (#3320 b, #3321)
# ---------------------------------------------------------------------------


def test_a_refusal_covers_what_it_names():
    text = _flat(_EVIDENCE_NEEDS_LIFECYCLE_BLOCK)
    assert (
        'A bare refusal ("I can\'t get that") covers the item refused and its '
        "rewordings, for any window" in text
    )
    assert (
        'A refusal that states a boundary ("we can\'t see their side", "another '
        'team owns it") covers that boundary' in text
    )
    assert (
        "Evidence on record limits both: an item of the refused kind already in "
        "the case shows that kind is in reach" in text
    )
    assert "Asking again for something the user has already declined" in text
    assert "third time" not in text


def test_a_refusal_in_words_is_the_needs_wall_not_a_blocker():
    text = _flat(_EVIDENCE_NEEDS_LIFECYCLE_BLOCK)
    assert (
        "`obtainability=unobtainable` on that need (that field, not the journal, "
        "carries a refusal in words)" in text
    )
    assert (
        '`journal_entries` with `entry_type: "blocker"`, quoting the item and the '
        "reason" in text
    )
    assert "A refusal in words is not a blocker" in text
    assert (
        "unless evidence on record, earlier or later, shows that its limit does "
        "not hold" in text
    )
    # The journal's own entry list says the same.
    base = _flat(INVESTIGATION_BASE)
    assert (
        "- blocker: A check the case's evidence shows cannot run here, quoting "
        "the item and the reason (a refusal in words is the need's "
        "obtainability=unobtainable, not a blocker)" in base
    )
    assert "Something blocking progress" not in base


# ---------------------------------------------------------------------------
# What must not move
# ---------------------------------------------------------------------------

#: sha256 of each stage's instructions with the shared evidence-needs block
#: masked, as rendered on main at 512537e1e: the stage-specific MITIGATION and
#: TREATMENT text this change leaves byte for byte as it was.
_STAGE_DIGESTS_ON_MAIN = {
    ("mitigation", "tools"): (
        "68e75ad5750a6337be1835c18ffdbdb3306d486636a75c71ae70c54336bb6c97"
    ),
    ("mitigation", "toolless"): (
        "7ee98c9c8c7849d65fa99acc01439e6dd569ef649381622336768a68e2c45567"
    ),
    ("treatment", "tools"): (
        "75677c6de16d6a279e3caf3b49c99e9bd568aaa510476046049af2adfd075da1"
    ),
    ("treatment", "toolless"): (
        "088b04de19cb7be3ec02e0c698dc3ef2bef490989d851fcd68ed3a85f86dfca2"
    ),
}


@pytest.mark.parametrize(
    "stage, render",
    [("mitigation", mitigation_instructions), ("treatment", treatment_instructions)],
)
@pytest.mark.parametrize(
    "given, label", [(DEFAULT_GIVEN, "tools"), (NO_TOOLS, "toolless")]
)
def test_mitigation_and_treatment_text_is_unchanged(stage, render, given, label):
    text = render(given)
    assert text.count(_EVIDENCE_NEEDS_LIFECYCLE_BLOCK) == 1
    masked = text.replace(_EVIDENCE_NEEDS_LIFECYCLE_BLOCK, "<<SHARED>>")
    digest = hashlib.sha256(masked.encode()).hexdigest()
    assert digest == _STAGE_DIGESTS_ON_MAIN[(stage, label)]


_SCENARIO_WORDS = re.compile(r"\b(?:cert|certificates?|dns|acme)\b", re.I)


@pytest.mark.parametrize(
    "rule",
    [
        _URGENCY_RECOGNITION_BLOCK,
        _EVIDENCE_REQUEST_FORMAT_BLOCK,
        _EVIDENCE_NEEDS_LIFECYCLE_BLOCK,
        _RELIEF_FOCUS,
        _ROOT_CAUSE_TEST_BLOCK,
    ],
    ids=["urgency", "reach", "refusal", "focus", "root_cause_test"],
)
def test_the_rules_state_the_principle_not_a_scenario(rule):
    assert not _SCENARIO_WORDS.findall(rule)


def test_the_diagnosis_selector_still_carries_the_example():
    """A control: the worked example the relief order is pinned on renders
    on a diagnosing turn."""
    text = _flat(_select_diagnosis_block(_case(), DEFAULT_GIVEN))
    assert "Example (TLS handshake failures)" in text
