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
from unittest.mock import patch

import pytest

from faultmaven.core.investigation import outcome as outcome_module
from faultmaven.core.investigation.narration.prompt_state import (
    PROGRESS_OMITTED,
    FocusZone,
)
from faultmaven.core.investigation.prompts.context_builder.narration_fold import (
    NarrationFold,
)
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
    _EVIDENCE_NEEDS_LIFECYCLE_TREATMENT,
    _EVIDENCE_REQUEST_FORMAT_BLOCK,
    _URGENCY_RECOGNITION_BLOCK,
    rca_diagnosis_block,
)
from faultmaven.core.investigation.prompts.templates.fallback import (
    fallback_relief_line,
    get_fallback_prompt_for_case,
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
from faultmaven.modules.case.contracts import (
    InvestigationActionType,
    JournalEntry,
    MitigationRecord,
    ProblemStatus,
    ProposedAction,
)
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


def _rule(given) -> str:
    """The relief rule as it renders in the DIAGNOSIS instructions."""
    text = _diagnosis(given)
    start = text.index("**URGENCY RECOGNITION")
    return text[start : text.index("**EVIDENCE REQUESTS:**", start)]


@GIVEN
def test_the_relief_rule_states_its_trigger(given):
    rule = _rule(given)
    assert "the problem is verified (symptom_verified)" in rule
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
def test_current_impact_is_read_from_the_record_and_the_users_reports(given):
    """SEVERITY and TEMPORAL_STATE are written once, at the confirmation
    (``transitions.py``), so the rule reads them with what the user has
    reported since, and neither decides alone."""
    rule = _rule(given)
    assert (
        "<problem_context> records SEVERITY and TEMPORAL_STATE once, when the "
        "problem was confirmed" in rule
    )
    assert (
        "what the user has reported since shows whether it still holds, or has "
        "begun. Neither decides alone" in rule
    )
    pointer = _flat(_RELIEF_FOCUS)
    assert (
        "(recorded when it was confirmed) and from what the user has reported since"
        in pointer
    )


@GIVEN
def test_the_rule_and_pointer_spell_the_values_as_they_render(given):
    prompt = get_prompt_for_case(_case(), "what now?", given_tools=given)
    # The values as <problem_context> renders them.
    assert "SEVERITY: HIGH" in prompt and "TEMPORAL_STATE: ongoing" in prompt
    spelled = "SEVERITY CRITICAL or HIGH with TEMPORAL_STATE ongoing"
    assert spelled in _rule(given)
    assert spelled in _flat(_RELIEF_FOCUS)
    assert "critical or high" not in _rule(given) + _flat(_RELIEF_FOCUS)


@GIVEN
def test_the_relief_offer_is_tracked_and_says_what_it_is(given):
    rule = _rule(given)
    assert "its limits and risks, and that root-cause work continues" in rule
    assert "solution_type: workaround" in rule
    # Acceptance is unchanged.
    assert "set `mitigation_accepted=True`" in rule


@GIVEN
def test_the_relief_rule_states_its_exceptions_and_once(given):
    rule = _rule(given)
    assert "Do not offer it while the symptom is unverified" in rule
    assert "a revised problem statement awaits confirmation" in rule
    assert "the problem stands as a false alarm" in rule
    # A declined offer no longer awaits an answer, so it does not block the
    # rule; one awaiting an answer, accepted or in place does.
    assert (
        "a mitigation awaits the user's answer (proposed, and neither accepted "
        "nor recorded declined or unavailable), is accepted or is in place, or while "
        "a decline "
        "stands (below; the RELIEF DECLINED line beside <pending_action> shows "
        "it)" in rule
    )
    # The decline is the case's record (#3332), never a journal entry.
    assert (
        "When the user declines relief, offered or not, set `relief` to "
        "`declined`: the engine records it, and RELIEF DECLINED shows it on every "
        "later turn. A declined offer no longer awaits an answer" in rule
    )
    assert "user_context" not in rule
    # <pending_action> carries one action, so it is not the only witness of an
    # offer awaiting an answer.
    assert (
        "<pending_action> shows one pending action only, so for an offer "
        "awaiting an answer read the conversation" in rule
    )
    assert "holds no MITIGATION" not in _flat(_RELIEF_FOCUS)
    assert "or a decline that still stands" in _flat(_RELIEF_FOCUS)


@GIVEN
def test_a_decline_stands_until_something_changes_after_it(given):
    """A declined offer is re-offered once per change after the decline, never
    on a stall or impact that already stood when the user declined."""
    rule = _rule(given)
    assert (
        "the decline stands until something changes after it: root-cause work "
        "stalls (the ROOT-CAUSE TEST's data gap, or WHEN DIAGNOSIS STALLS "
        "applies) or the user reports the impact has worsened" in rule
    )
    assert "Each such change allows one re-offer that names what changed" in rule
    assert (
        "a stall or impact that already stood when the user declined is not a "
        "change" in rule
    )
    assert "A declined re-offer is recorded and stands the same way" in rule
    assert "unless root-cause work stalls" not in rule


@GIVEN
def test_the_worked_example_offers_relief_before_the_why_is_answered(given):
    text = _diagnosis(given)
    example = _section(text, "Example (TLS handshake failures)", "Build backward")
    offer = example.index(
        "offer renewing it by hand as the mitigation in the same turn"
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
    assert (
        "once URGENCY RECOGNITION's conditions hold (the problem verified and "
        "still hurting users now, no fix in hand that closes the gap this "
        "session, none of its exceptions)" in head
    )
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
        "URGENCY RECOGNITION's relief rule, its exceptions included",
        "a mitigation awaiting the user's answer, accepted or in place",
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


def test_the_gap_clause_carries_the_relief_rules_conditions():
    """The ROOT-CAUSE TEST renders in every stage, so its gap clause states
    the relief rule's conditions itself, naming no block only DIAGNOSIS
    carries."""
    text = _flat(_ROOT_CAUSE_TEST_BLOCK)
    gap = _section(
        text,
        "When the data to go further cannot be obtained",
        "When nothing on the user's side",
    )
    assert "say what is missing" in gap
    assert "stop and say what is missing" not in gap
    assert (
        "If the problem is verified, no revised statement awaits confirmation, it "
        "does not stand as a false alarm, it is still hurting users now, no fix "
        "or mitigation is pending, accepted or in place, and no RELIEF DECLINED "
        "line shows a decline of relief since this gap arose, propose relief that "
        "intercepts the deepest state the user can act on" in gap
    )
    # The clause states its own conditions: it renders in stages that carry
    # no URGENCY RECOGNITION block.
    assert "URGENCY RECOGNITION" not in gap


_GAP_DECLINE = (
    "and no RELIEF DECLINED line shows a decline of relief since this gap arose"
)


@GIVEN
@pytest.mark.parametrize("stage", ["diagnosis", "mitigation", "treatment"])
def test_every_investigating_stage_carries_the_gap_relief(stage, given):
    prompt = _flat(get_prompt_for_case(_case(stage), "what now?", given_tools=given))
    assert prompt.count("propose relief that intercepts the deepest state") == 1
    assert prompt.count(_GAP_DECLINE) == 1
    gap = _section(
        prompt,
        "When the data to go further cannot be obtained",
        "When nothing on the user's side",
    )
    assert _GAP_DECLINE in gap
    assert "URGENCY RECOGNITION" not in gap


def _offered(case, state: str = "pending", kind=InvestigationActionType.MITIGATION):
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=kind,
            description="route traffic to the standby",
            proposed_in_turn=3,
            state=state,
        )
    )
    return case


def _unverified(case):
    case.progress.problem_status = ProblemStatus.UNVERIFIED
    return case


def _held_for_revision(case):
    case.progress.problem_status = ProblemStatus.REVISION_PENDING
    return case


def _fix_pending(case):
    _offered(case, kind=InvestigationActionType.SOLUTION)
    case.progress.solution_proposed = True
    return case


_HELD_BY_OFFER = "do not offer relief again on this reduced turn"
_HELD = "RELIEF: none is offered on this reduced turn"
_OPEN = "RELIEF: no mitigation or fix is in hand."


@pytest.mark.parametrize(
    "build, expected",
    [
        (lambda: _case(), _OPEN),
        (lambda: _offered(_case()), _HELD_BY_OFFER),
        # A declined offer is held as offered, its decline on the record too.
        (lambda: _offered(_case(), "rejected"), _HELD_BY_OFFER),
        (lambda: _offered(_case(), "superseded"), _HELD_BY_OFFER),
        (lambda: _case("mitigation"), _HELD_BY_OFFER),
        (lambda: _case("treatment"), _HELD),
        (lambda: _fix_pending(_case()), _HELD),
        (lambda: _unverified(_case()), _HELD),
        (lambda: _held_for_revision(_case()), _HELD),
    ],
    ids=[
        "nothing_offered",
        "offer_pending",
        "offer_rejected",
        "offer_superseded",
        "mitigation_accepted",
        "fix_accepted",
        "fix_proposed",
        "unverified",
        "revision_pending",
    ],
)
def test_the_fallback_relief_line_reads_only_the_cases_state(build, expected):
    """The fallback renders no <pending_action> and no conversation, so its
    relief line is computed from the record and the case's offers: once any
    mitigation was offered it never invites a second."""
    case = build()
    line = fallback_relief_line(case, NarrationFold(case))
    assert expected in line
    prompt = get_fallback_prompt_for_case(case, "what now?")
    assert [ln for ln in prompt.splitlines() if ln.startswith("RELIEF:")] == [line]
    if expected != _OPEN:
        assert "propose relief" not in line


def _fold_failed(*args, **kwargs):
    raise RuntimeError("fold failed")


def _relief_lines(case) -> list[str]:
    prompt = get_fallback_prompt_for_case(case, "what now?")
    return [ln for ln in prompt.splitlines() if ln.startswith("RELIEF:")]


def _stage_and_relief(case) -> tuple[str, str]:
    prompt = get_fallback_prompt_for_case(case, "what now?")
    lines = prompt.splitlines()
    stage = next(ln for ln in lines if ln.startswith("STAGE:"))
    relief = next(ln for ln in lines if ln.startswith("RELIEF:"))
    return stage, relief


def _settled_mitigation():
    case = _case()
    case.progress.mitigation = MitigationRecord(
        proposed_at_turn=2, accepted=True, verified=True
    )
    return case


@pytest.mark.parametrize(
    "build, stage",
    [
        (lambda: _case("mitigation"), "STAGE: MITIGATION"),
        (_settled_mitigation, "STAGE: DIAGNOSIS"),
    ],
    ids=["accepted", "settled"],
)
def test_the_held_by_offer_line_holds_for_an_accepted_mitigation(build, stage):
    """The held-by-offer branch also reads an accepted mitigation on the
    record, so its line states every state that reaches it and claims none
    the case contradicts."""
    rendered_stage, line = _stage_and_relief(build())
    assert rendered_stage == stage
    assert _HELD_BY_OFFER in line
    assert (
        "it may await the user's answer, have been declined or reported "
        "unavailable, or be accepted or in place" in line
    )
    assert "may await the user's answer or have been declined, so" not in line


def _declined_up_front():
    case = _case()
    case.investigation_journal.append(
        JournalEntry(
            turn=3,
            entry_type="user_context",
            content=(
                "User declined any workaround or failover; wants only the "
                "root-cause fix"
            ),
        )
    )
    return case


def test_a_decline_on_the_record_holds_relief_and_the_open_line_reads_no_journal():
    """A decline can stand with no MITIGATION action (refused up front, or an
    offer made in prose). On the record (#3332) it holds relief by its own
    line; the open line, reached with none on the record, names no journal."""
    case = _declined_up_front()
    assert not case.proposed_actions
    line = fallback_relief_line(case, NarrationFold(case))
    assert line.startswith(_OPEN)
    head, _, exception = line.partition(", unless ")
    assert "propose relief" in head
    assert "journal" not in line
    assert exception == (
        "the user has declined relief and that decline still stands: no stall "
        "in root-cause work and no worsening the user reported has come since."
    )
    case.progress.relief_declined_in_turn = 3
    held = fallback_relief_line(case, NarrationFold(case))
    assert held == (
        "RELIEF: the user declined relief at turn 3; do not offer it again on "
        "this reduced turn."
    )
    assert _relief_lines(case) == [held]


def test_an_unreadable_record_holds_relief():
    with patch.object(outcome_module, "compute_case_outcome", _fold_failed):
        case = _case()
        line = fallback_relief_line(case, NarrationFold(case))
        rendered = _relief_lines(case)
    assert line == (
        f"RELIEF: {PROGRESS_OMITTED} Do not offer relief on this reduced turn."
    )
    assert rendered == [line]


def _fallback_relief_lines() -> list[str]:
    """Every relief line the fallback renders, whole, read from the rendered
    prompt of a case built for each branch."""
    lines = []
    declined = _case()
    declined.progress.relief_declined_in_turn = 3
    for case in (_case(), _offered(_case()), _unverified(_case()), declined):
        lines += _relief_lines(case)
    with patch.object(outcome_module, "compute_case_outcome", _fold_failed):
        lines += _relief_lines(_case())
    assert len(set(lines)) == 5
    return lines


def _inquiry_hint() -> str:
    text = _flat(get_prompt_for_case(inquiry_case(), "hi", given_tools=DEFAULT_GIVEN))
    return _section(
        text, "3. URGENCY CLASSIFICATION", "4. PROPOSE THE PROBLEM STATEMENT"
    )


def test_inquiry_promises_what_diagnosis_delivers():
    step = _inquiry_hint()
    # Keyed on the two fields the investigation reads as SEVERITY and
    # TEMPORAL_STATE (``transitions.py``), and promising DIAGNOSIS's trigger.
    assert (
        'When you set severity_guess "critical" or "high" with is_ongoing true '
        "(the investigation reads them as SEVERITY and TEMPORAL_STATE)" in step
    )
    assert "will be offered once the problem is verified in the investigation" in step
    assert "Do not name or propose the relief yet" in step
    prompt = _flat(
        get_prompt_for_case(
            inquiry_case(statement="checkout fails"), "hi", given_tools=DEFAULT_GIVEN
        )
    )
    assert "will be offered once the problem is verified in the investigation" in prompt


def test_inquiry_does_not_forbid_the_sentence_it_asks_for():
    """TWO-STEP CONFIRMATION's first-proposal turn is the turn the relief
    sentence is written on."""
    text = _flat(INQUIRY_TEMPLATE)
    assert "That is all you do. The ENGINE" not in text
    assert (
        "That is all you do with the statement (the relief sentence of URGENCY "
        "CLASSIFICATION, when it applies, still goes in your reply)" in text
    )


# ---------------------------------------------------------------------------
# Reach (#3320 a)
# ---------------------------------------------------------------------------


def test_the_reach_rule_sits_with_the_refusal_rules():
    block = _flat(_EVIDENCE_NEEDS_LIFECYCLE_BLOCK)
    assert "**Whose data it is.**" in block
    assert block.index("**Whose data it is.**") < block.index(
        "**A refused ask is a wall"
    )
    assert "Whose data it is" not in _EVIDENCE_REQUEST_FORMAT_BLOCK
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


@GIVEN
@pytest.mark.parametrize("stage", ["diagnosis", "mitigation", "treatment"])
def test_every_stage_that_asks_for_evidence_carries_the_reach_rule(stage, given):
    prompt = _flat(get_prompt_for_case(_case(stage), "what now?", given_tools=given))
    assert prompt.count("**Whose data it is.**") == 1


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
        "Evidence already on record limits both: an item of the refused kind "
        "already in the case shows that kind is in reach" in text
    )
    assert "Asking again for something the user has already declined" in text
    assert "third time" not in text


def test_every_refusal_is_recorded_where_the_engine_keeps_it():
    """The engine applies ``obtainability`` to causal_verification needs only
    (``evidence_need_updates.py``), so any other refusal is a journal
    blocker that quotes the item and what the refusal covers."""
    text = _flat(_EVIDENCE_NEEDS_LIFECYCLE_BLOCK)
    assert (
        "on the `causal_verification` need it answers, set "
        "`obtainability=unobtainable`; a refusal no such need carries (data that "
        "would verify the symptom, or an ask with no need) is a journal blocker" in text
    )
    assert (
        "for a refusal no `causal_verification` need carries: quote the item "
        "refused and what the refusal covers (the item, or the boundary it "
        "states)" in text
    )
    assert "A refusal in words is not a blocker" not in text
    base = _flat(INVESTIGATION_BASE)
    assert (
        "- blocker: A check the case's evidence shows cannot run here, quoting "
        "the item and the reason (it reopens only on evidence recorded after "
        "it); or a refusal no causal_verification need carries, quoting the "
        "item refused and what the refusal covers (the item, or the boundary it "
        "states; evidence on record at any time limits it)" in base
    )
    assert "Something blocking progress" not in base


def test_each_blocker_kind_reopens_by_its_own_rule():
    """A blocker for a check that cannot run reopens only on later evidence;
    a blocker for a refusal is bounded like the refusal, by evidence on record
    at any time. No instruction states one rule for both."""
    text = _flat(_EVIDENCE_NEEDS_LIFECYCLE_BLOCK)
    assert (
        "Never request a check a journal blocker names, nor offer it as a "
        "fallback, except as its kind allows: a blocker for a check that cannot "
        "run reopens only when evidence recorded after it shows that its limit "
        "no longer holds; a blocker for a refusal covers what the refusal "
        "covers, limited (as above) by evidence on record at any time, earlier "
        "included." in text
    )
    assert "unless evidence recorded after the blocker" not in text
    assert "earlier or later" not in text
    assert (
        '`journal_entries` with `entry_type: "blocker"`: - when output the user '
        "shared shows a check cannot run" in text
    )
    assert "quoting the item and the reason" in text


# ---------------------------------------------------------------------------
# What must not move
# ---------------------------------------------------------------------------

#: sha256 of each stage's instructions with the shared evidence-needs block
#: masked, as rendered on main at 512537e1e: the stage-specific MITIGATION and
#: TREATMENT text this change leaves byte for byte as it was. #3683 recaptured
#: both TREATMENT texts and the tool-less MITIGATION one: each asks for data as
#: LISTED FILES says. The two with-tools rows were recaptured when the runbook
#: search became the model's choice, and both TREATMENT rows for #3709, which cut
#: what that stage's schema or prompt lacks. #3734 recaptured both MITIGATION rows:
#: one item says when to correct the problem statement.
_STAGE_DIGESTS_ON_MAIN = {
    ("mitigation", "tools"): (
        "274acf15d47dc340a0eb5aa7e285181ff202075a700d4e684be37fd067a5b013"  # pragma: allowlist secret
    ),
    ("mitigation", "toolless"): (
        "6b43e5fcff26af4743fe2e39b535df722cec37d81790d185530077c72e73e475"  # pragma: allowlist secret
    ),
    ("treatment", "tools"): (
        "45b57d0407799e1619f41f70fbf32b89293561e9deddb97a1a96e1af3f8393c9"  # pragma: allowlist secret
    ),
    ("treatment", "toolless"): (
        "a1ac7a0b0fca4a967df8e561e48a7a4b8834fecfc59c1e5d2186db77abdaa5e4"  # pragma: allowlist secret
    ),
}


@pytest.mark.parametrize(
    "stage, render, shared",
    [
        ("mitigation", mitigation_instructions, _EVIDENCE_NEEDS_LIFECYCLE_BLOCK),
        ("treatment", treatment_instructions, _EVIDENCE_NEEDS_LIFECYCLE_TREATMENT),
    ],
)
@pytest.mark.parametrize(
    "given, label", [(DEFAULT_GIVEN, "tools"), (NO_TOOLS, "toolless")]
)
def test_mitigation_and_treatment_text_is_unchanged(
    stage, render, shared, given, label
):
    text = render(given)
    assert text.count(shared) == 1
    masked = text.replace(shared, "<<SHARED>>")
    digest = hashlib.sha256(masked.encode()).hexdigest()
    assert digest == _STAGE_DIGESTS_ON_MAIN[(stage, label)]


_SCENARIO_WORDS = re.compile(r"\b(?:cert|certificates?|dns|acme)\b", re.I)


def _added_example_sentence() -> str:
    text = _diagnosis(DEFAULT_GIVEN)
    return _section(
        text,
        "ask what renews it before proposing the remediation.",
        "The turn the renewal config shows",
    )


def _step_four_lead() -> str:
    text = _diagnosis(DEFAULT_GIVEN)
    return _section(
        text, "4. **Propose Solution**", "When you've identified the root cause"
    )


@pytest.mark.parametrize(
    "rule",
    [
        lambda: _URGENCY_RECOGNITION_BLOCK,
        lambda: _EVIDENCE_REQUEST_FORMAT_BLOCK,
        lambda: _EVIDENCE_NEEDS_LIFECYCLE_BLOCK,
        lambda: _RELIEF_FOCUS,
        lambda: _ROOT_CAUSE_TEST_BLOCK,
        _added_example_sentence,
        _inquiry_hint,
        _step_four_lead,
        lambda: "\n".join(_fallback_relief_lines()),
    ],
    ids=[
        "urgency",
        "requests",
        "evidence_needs",
        "focus",
        "root_cause_test",
        "example_relief_sentence",
        "inquiry_hint",
        "step_four_lead",
        "fallback",
    ],
)
def test_the_added_text_states_the_principle_not_a_scenario(rule):
    assert not _SCENARIO_WORDS.findall(rule())


def test_the_diagnosis_selector_still_carries_the_example():
    """A control: the worked example the relief order is pinned on renders
    on a diagnosing turn."""
    text = _flat(_select_diagnosis_block(_case(), DEFAULT_GIVEN))
    assert "Example (TLS handshake failures)" in text
