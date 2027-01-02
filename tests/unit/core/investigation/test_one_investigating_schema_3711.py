"""#3711: every investigating stage sends one reply schema, applied by one set of
rules, and one predicate says when the prompt carries the cause rules with the graph.

MITIGATION's schema lacked the cause fields and TREATMENT's lacked three more, so what
the model sent in them was dropped. Each reply here is a dict read by the schema the
engine asks with, as a model's reply is. No live LLM.
"""

import itertools

import pytest

from faultmaven.core.investigation.cause_assurance import (
    carried_fix_windows,
    cause_work_live,
)
from faultmaven.core.investigation.problem_status import pending_revision
from faultmaven.core.investigation.prompts.context_builder import narration_fold
from faultmaven.core.investigation.prompts.templates.assembly import (
    get_prompt_for_case,
)
from faultmaven.core.investigation.prompts.templates.diagnosis import (
    _CHAIN_EMISSION_BLOCK,
    _HYPOTHESIS_EVIDENCE_ORDERING_BLOCK,
)
from faultmaven.core.investigation.schemas import InvestigationResponse
from faultmaven.modules.case.contracts import (
    Case,
    CauseState,
    EvidenceCategory,
    HypothesisState,
    InvestigationActionType,
    InvestigationStage,
    MitigationRecord,
    NodeState,
    ProblemStatus,
    ProposedAction,
    ValidationMethod,
)
from tests.unit.core.investigation.bound_rows import (
    BOUND_ROOT_ID,
    bound_row,
    bound_to_add,
    ensure_subjects,
    mitigated,
)
from tests.unit.core.investigation.test_correction_during_mitigation_3734 import (
    _in_mitigation,
    _in_treatment,
    _notices,
    _relief,
    _reply,
    _revision,
    _sent,
    _turn,
)
from tests.unit.core.investigation.test_problem_statement_revision_and_false_alarm import (
    CAUSE,
    _apply,
    _case,
    _engine,
    _revision_turn_with_cause_work,
    _row,
)

pytestmark = pytest.mark.unit

_WHY = EvidenceCategory.CAUSAL_EVIDENCE
_CAUSE_GONE = EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE
_SHOWN = EvidenceCategory.SYMPTOM_EVIDENCE
_GONE = EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE
_FIX = {
    "solution_type": "config_change",
    "description": "raise the orders pool to 50 connections",
    "estimated_impact": "requests stop waiting",
    "risks": "more database connections",
}
_LATER = (InvestigationStage.MITIGATION, InvestigationStage.TREATMENT)
_BUILD = {
    InvestigationStage.DIAGNOSIS: lambda: _case(ProblemStatus.VERIFIED),
    InvestigationStage.MITIGATION: _in_mitigation,
    InvestigationStage.TREATMENT: _in_treatment,
}


def _cause_work() -> dict:
    """A symptom row, two causal rows, and the hypothesis whose root both show."""
    sent = _revision_turn_with_cause_work().model_dump(mode="json", exclude_unset=True)
    del sent["verification_updates"]
    sent["hypothesis_evidence_links"] = [
        {
            "hypothesis_id_ref": "new_index_0",
            "evidence_id_ref": "new_index_1",
            "stance": "supports",
            "reasoning": "the pool saturates when requests time out",
        }
    ]
    return sent


def _flat(text: str) -> str:
    return " ".join(text.split())


def _fix(case: Case, turn: int) -> None:
    """A permanent fix carried out at ``turn``."""
    case.proposed_actions.append(
        ProposedAction(
            case_id=case.case_id,
            action_type=InvestigationActionType.SOLUTION,
            description=f"the fix of turn {turn}",
            proposed_in_turn=turn,
            state="accepted",
            accepted_in_turn=turn,
        )
    )
    case.progress.solution_accepted = True


def _failed(case: Case, turn: int) -> None:
    """A fix at ``turn``: then the cause seen gone, and the problem still there."""
    _fix(case, turn)
    bound_row(case, _CAUSE_GONE, turn=turn + 1)
    bound_row(case, _SHOWN, turn=turn + 2)


# --- one schema -------------------------------------------------------------------


@pytest.mark.parametrize("stage", [None, *_BUILD], ids=str)
async def test_every_stage_asks_with_the_one_schema(stage, monkeypatch):
    case = _BUILD[stage or InvestigationStage.DIAGNOSIS]()
    if stage is None:
        monkeypatch.setattr(Case, "current_stage", None)
    assert case.current_stage == stage, "premise"
    schema, _ = await _turn(_engine(), case, "what now?")
    assert schema is InvestigationResponse


# --- what MITIGATION applies ------------------------------------------------------


async def test_a_cause_shown_during_mitigation_is_identified():
    case = _in_mitigation()
    await _reply(_engine(), case, _cause_work())

    (hyp,) = case.hypotheses.values()
    assert case.causal_nodes[hyp.root_node_id].node_state == NodeState.VALIDATED
    assert [link.stance.value for link in hyp.evidence_links] == ["supports"]
    assert case.progress.cause_state == CauseState.IDENTIFIED
    assert case.current_stage == InvestigationStage.MITIGATION


async def test_a_conclusion_stated_during_mitigation_is_kept():
    case = _in_mitigation()
    conclusion = {
        "root_cause": "the orders pool is capped at 5",
        "mechanism": "requests wait for a connection",
        "likelihood": 0.9,
    }
    await _reply(_engine(), case, {"root_cause_conclusion": conclusion})
    assert case.root_cause_conclusion.mechanism == conclusion["mechanism"]


async def test_a_refutation_during_mitigation_applies():
    engine, case = _engine(), _in_mitigation()
    ensure_subjects(case)
    (hyp,) = case.hypotheses.values()
    await _reply(
        engine,
        case,
        {
            "evidence_to_add": [_sent(_row(_WHY, "free"))],
            "hypothesis_evidence_links": [
                {
                    "hypothesis_id_ref": hyp.hypothesis_id,
                    "evidence_id_ref": "new_index_0",
                    "stance": "refutes",
                    "reasoning": "12 of 20 slots are free while requests fail",
                }
            ],
            "hypotheses_to_update": [
                {
                    "hypothesis_id": hyp.hypothesis_id,
                    "state": "refuted",
                    "refutation_reason": "slots are free while requests fail",
                }
            ],
        },
    )
    assert hyp.state == HypothesisState.REFUTED


async def _fix_accepted_during_mitigation(engine, case: Case) -> None:
    """The fix is proposed at turn 5 with the cause it is for, and accepted at 6."""
    await _reply(engine, case, {**_cause_work(), "solutions_to_add": [_FIX]})
    fix = case.proposed_actions[-1]
    assert fix.action_type == InvestigationActionType.SOLUTION
    assert fix.downgrade_reason is None
    case.current_turn = 6
    accepted = {"solution_accepted": True, "accepted_action_ref": fix.action_id}
    await _reply(engine, case, {"milestones": accepted})


async def test_a_permanent_fix_found_during_mitigation_waits_for_it_to_settle():
    """The fix is proposed on the cause identified then, and accepted; the case
    stays in MITIGATION until the re-check, then goes to TREATMENT."""
    engine, case = _engine(), _in_mitigation()
    await _fix_accepted_during_mitigation(engine, case)
    assert case.progress.solution_accepted
    assert case.current_stage == InvestigationStage.MITIGATION

    case.current_turn = 7
    await _reply(engine, case, _relief(case))
    assert case.current_stage == InvestigationStage.TREATMENT


async def test_a_fixs_result_sent_while_the_mitigation_is_open_is_kept():
    """The cause seen gone counts at once, so once the problem is re-checked too
    the case is ready to resolve and the cause is not asked for again."""
    engine, case = _engine(), _in_mitigation()
    await _fix_accepted_during_mitigation(engine, case)
    case.current_turn = 7
    row = bound_to_add(case, _CAUSE_GONE, turn=7)
    await _reply(engine, case, {"evidence_to_add": [_sent(row)]})
    kept = case.evidence[-1]
    assert kept.category == _CAUSE_GONE
    assert case.current_stage == InvestigationStage.MITIGATION
    prompt = get_prompt_for_case(case, "what now?")
    assert f"  - cause: {kept.evidence_id}\n  - problem: missing" in prompt

    case.current_turn = 8
    await _reply(engine, case, _relief(case))
    assert case.current_stage == InvestigationStage.TREATMENT
    prompt = get_prompt_for_case(case, "what now?")
    assert f"  - cause: {kept.evidence_id}\n  - problem: ev_" in prompt
    assert "Resolution readiness (the engine's): ready" in prompt


async def test_cause_work_sent_while_a_revision_waits_is_replayed_on_the_yes():
    engine, case = _engine(), _in_mitigation()
    await _turn(engine, case, "the gateway log", _revision())
    case.current_turn = 6
    await _turn(engine, case, "the pool metrics", _cause_work())
    assert case.hypotheses == {}
    assert pending_revision(case).staged

    case.current_turn = 7
    _, result = await _turn(engine, case, "yes")
    case = result["case_updated"]
    assert [h.statement for h in case.hypotheses.values()] == [CAUSE]
    assert case.progress.cause_state == CauseState.IDENTIFIED
    assert case.current_stage == InvestigationStage.MITIGATION


async def test_a_hypothesis_sent_without_a_root_stands_unrooted():
    """It is kept and shown, identifies nothing, and its row stays linked."""
    case = _in_mitigation()
    sent = {k: v for k, v in _cause_work().items() if "node" not in k}
    for field in ("root_node_ref", "root_is_terminal", "terminal_basis_evidence_ids"):
        del sent["hypotheses_to_add"][0][field]
    await _reply(_engine(), case, sent)

    (hyp,) = case.hypotheses.values()
    assert hyp.root_node_id is None
    assert len(hyp.evidence_links) == 1
    assert case.progress.cause_state != CauseState.IDENTIFIED
    assert f"[{hyp.hypothesis_id}] {CAUSE}" in get_prompt_for_case(case, "what now?")


# --- what TREATMENT applies -------------------------------------------------------


async def test_missing_critical_data_reaches_the_next_turn_from_treatment():
    _, result = await _turn(
        _engine(),
        _in_treatment(),
        "here is the log",
        {
            "missing_critical_data": {
                "blocker_type": "data_corrupted",
                "description": "the gateway log stops before the fix",
                "what_was_expected": "lines after the fix",
                "what_was_found": "lines before it",
                "impact": "the fix cannot be judged",
            }
        },
    )
    assert "the gateway log stops before the fix" in _notices(result["case_updated"])


async def test_a_cause_is_validated_by_exclusion_in_treatment():
    """Its one rival was shown absent, and no row can show the cause itself."""
    case = _in_treatment()
    ensure_subjects(case)
    absent = bound_row(case, _CAUSE_GONE, turn=3)
    case.causal_nodes[BOUND_ROOT_ID].evidence_links[:] = [
        case.causal_nodes[BOUND_ROOT_ID]
        .evidence_links[0]
        .model_copy(update={"evidence_id": absent.evidence_id, "stance": "refutes"})
    ]
    await _apply(
        _engine(),
        case,
        InvestigationResponse.InvestigationStateUpdate.model_validate(
            {
                "causal_nodes_to_add": [
                    {"statement": CAUSE, "node_type": "root", "produces": "D"}
                ],
                "deductive_validations": [
                    {
                        "survivor_node_ref": "new_index_0",
                        "exhaustive_rationale": "only the two pools can do this",
                    }
                ],
            }
        ),
    )
    (survivor,) = [n for n in case.causal_nodes.values() if n.statement == CAUSE]
    assert survivor.validation_method == ValidationMethod.DEDUCTIVE


async def test_a_hypothesis_formed_after_a_failed_fix_is_on_the_next_prompt():
    engine, case = _engine(), _in_treatment()
    ensure_subjects(case)
    bound_row(case, _CAUSE_GONE, turn=5)
    bound_row(case, _SHOWN, turn=6)
    case.current_turn = 7
    case.progress.cause_state = CauseState.IDENTIFIED
    assert cause_work_live(case), "premise: the fix failed"
    _, result = await _turn(engine, case, "still failing", _cause_work())
    case = result["case_updated"]
    (new,) = [h for h in case.hypotheses.values() if h.statement == CAUSE]

    case.current_turn = 8
    prompt = get_prompt_for_case(case, "what now?")
    graph = prompt.split("\n<causal_graph>\n")[1].split("</causal_graph>")[0]
    assert new.hypothesis_id in graph and new.root_node_id in graph


# --- the predicate ----------------------------------------------------------------


def _then_unobserved(case):
    _failed(case, 5)
    _fix(case, 8)


def _then_held(case):
    _then_unobserved(case)
    bound_row(case, _CAUSE_GONE, turn=9)
    bound_row(case, _GONE, turn=10)


def _still_failing(case):
    """The fix was run and the problem is still there: no verdict without a
    re-check of the cause."""
    _fix(case, 5)
    bound_row(case, _SHOWN, turn=6)


def _second_still_failing(case):
    _then_unobserved(case)
    bound_row(case, _SHOWN, turn=9)


def _shown_and_gone_in_one_turn(case):
    _still_failing(case)
    bound_row(case, _GONE, turn=6)


def _then_relieved_by_a_mitigation(case):
    _still_failing(case)
    mitigated(case, attempt=7)
    bound_row(case, _GONE, turn=8)


def _then_confirmed(case):
    _still_failing(case)
    bound_row(case, _CAUSE_GONE, turn=7)
    bound_row(case, _GONE, turn=8)


def _confirmed_off_cause(case):
    """The same, for a fix run against a root that is not the cause now: its
    window can never succeed."""
    _then_confirmed(case)
    fix = case.proposed_actions[-1]
    fix.fix_kind, fix.target_ids = "remediation", ["cn_0000000000ff"]
    assert carried_fix_windows(case)[-1].off_cause


def _only_the_cause_looked_at(case):
    _fix(case, 5)
    bound_row(case, _CAUSE_GONE, turn=6)


def _relapse_with_no_dated_fix(case):
    """FAILED, though no fix has a turn the problem could be seen after."""
    bound_row(case, _CAUSE_GONE, turn=5)
    bound_row(case, _GONE, turn=6)
    bound_row(case, _SHOWN, turn=7)


def _under_a_mitigation(case):
    _failed(case, 5)
    mitigated(case, attempt=8)
    assert case.current_stage == InvestigationStage.MITIGATION


@pytest.mark.parametrize(
    "state, seen, live",
    [
        (CauseState.UNKNOWN, None, True),
        (CauseState.CANDIDATES, None, True),
        (CauseState.IDENTIFIED, None, False),
        (CauseState.IDENTIFIED, lambda case: _fix(case, 5), False),
        (CauseState.IDENTIFIED, _only_the_cause_looked_at, False),
        (CauseState.IDENTIFIED, lambda case: _failed(case, 5), True),
        (CauseState.IDENTIFIED, _relapse_with_no_dated_fix, True),
        (CauseState.IDENTIFIED, _still_failing, True),
        (CauseState.IDENTIFIED, _second_still_failing, True),
        (CauseState.IDENTIFIED, _shown_and_gone_in_one_turn, True),
        (CauseState.IDENTIFIED, _then_relieved_by_a_mitigation, True),
        (CauseState.IDENTIFIED, _then_confirmed, False),
        (CauseState.IDENTIFIED, _confirmed_off_cause, True),
        (CauseState.IDENTIFIED, _then_unobserved, True),
        (CauseState.IDENTIFIED, _then_held, False),
        (CauseState.IDENTIFIED, _under_a_mitigation, True),
    ],
    ids=[
        "unknown",
        "candidates",
        "identified",
        "fix not observed",
        "cause gone, problem not looked at",
        "fix failed",
        "relapse with no dated fix",
        "problem still there, cause not re-checked",
        "failed, then problem still there after a second",
        "problem there and gone in one turn",
        "problem there, then relieved by a mitigation",
        "problem there, then fix confirmed",
        "problem there, then confirmed for a root not the cause now",
        "failed, then one not observed",
        "failed, then one that held",
        "failed, under a mitigation",
    ],
)
def test_when_cause_work_is_live(state, seen, live):
    case = _case(ProblemStatus.VERIFIED)
    ensure_subjects(case)
    if seen:
        seen(case)
    case.progress.cause_state = state
    assert cause_work_live(case) is live


# --- what the prompt shows --------------------------------------------------------


def test_the_failure_path_has_the_cause_rules_when_a_second_fix_does_not_work():
    """The second window has no verdict: the cause was not re-checked in it."""
    case = _case(ProblemStatus.VERIFIED)
    ensure_subjects(case)
    _second_still_failing(case)
    case.current_turn = 10
    case.progress.cause_state = CauseState.IDENTIFIED
    assert case.current_stage == InvestigationStage.TREATMENT, "premise"
    prompt = get_prompt_for_case(case, "still failing")
    for part in ("FAILURE PATH", "**CAUSAL CHAINS (", "\n<causal_graph>\n"):
        assert part in prompt, part


def _shown(stage, live: bool) -> Case:
    """A case at ``stage`` with a cause on its graph, identified unless ``live``."""
    case = _BUILD[stage]()
    ensure_subjects(case)
    if not live:
        case.progress.cause_state = CauseState.IDENTIFIED
        hyp = next(iter(case.hypotheses.values()))
        hyp.state = HypothesisState.VALIDATED
    assert cause_work_live(case) is live and case.current_stage == stage, "premise"
    return case


@pytest.mark.parametrize("stage", _LATER)
@pytest.mark.parametrize("mode", ["triage", "knowledge_query", "agent_meta"])
def test_the_cause_rules_close_the_stage_text_while_cause_work_is_live(stage, mode):
    """Last in the cached prefix, so the text before them is the same in both
    states. A knowledge or meta turn has its own text and neither rule."""
    (live, tail), (settled, other) = (
        get_prompt_for_case(
            _shown(stage, state), "what now?", processing_mode=mode
        ).split("=== CURRENT CASE")
        for state in (True, False)
    )
    rules = f"\n\n{_HYPOTHESIS_EVIDENCE_ORDERING_BLOCK}{_CHAIN_EMISSION_BLOCK}"
    added = rules if mode == "triage" else ""
    assert live.rstrip() == settled.rstrip() + added.rstrip()
    assert f"\n    {BOUND_ROOT_ID} [root/" in tail.split("\n<causal_graph>\n")[1]
    assert "\n<causal_graph>\n" not in other


@pytest.mark.parametrize("stage", _LATER)
def test_settled_every_standing_cause_is_listed_the_validated_first(stage):
    case = _shown(stage, live=False)
    (validated,) = case.hypotheses.values()
    active = validated.model_copy(
        update={"hypothesis_id": "hyp_0000000000aa", "state": HypothesisState.ACTIVE}
    )
    retired = validated.model_copy(
        update={"hypothesis_id": "hyp_0000000000bb", "state": HypothesisState.RETIRED}
    )
    case.hypotheses = {h.hypothesis_id: h for h in (retired, active, validated)}
    prompt = get_prompt_for_case(case, "what now?")
    block = prompt.split("\n<working_hypotheses>\n")[1].split("</working")[0]
    lines = [line for line in block.splitlines() if line.startswith("- [")]
    assert [line[3:19] for line in lines] == [
        validated.hypothesis_id,
        "hyp_0000000000aa",
    ]
    assert ["VALIDATED" in line for line in lines] == [True, False]
    assert all(line.endswith(f"chain: {BOUND_ROOT_ID}") for line in lines)


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("stage", _BUILD)
def test_the_graph_comes_with_its_rules_and_a_gap_can_be_flagged(stage, live):
    """On a turn that runs its stage's text. DIAGNOSIS always has both."""
    prompt = get_prompt_for_case(_shown(stage, live), "what now?")
    graph = "\n<causal_graph>\n" in prompt
    assert graph == ("**CAUSAL CHAINS (" in prompt)
    assert graph == (live or stage == InvestigationStage.DIAGNOSIS)
    assert "For data never sent: use missing_critical_data" in prompt
    assert "also when you raise `missing_critical_data`" in _flat(prompt)


@pytest.mark.parametrize("first", [True, False])
def test_one_build_reads_the_predicate_once(first, monkeypatch):
    """A second read could differ, and give the graph without its rules."""
    answers = itertools.chain([first], itertools.repeat(not first))
    monkeypatch.setattr(narration_fold, "cause_work_live", lambda _: next(answers))
    prompt = get_prompt_for_case(
        _shown(InvestigationStage.MITIGATION, live=True), "what now?"
    )
    assert ("\n<causal_graph>\n" in prompt) is first
    assert ("**CAUSAL CHAINS (" in prompt) is first


def test_mitigation_puts_its_own_work_and_re_check_first():
    """The order of asks stands beside a graph that says what a cause still needs."""
    case = _shown(InvestigationStage.MITIGATION, live=True)
    prompt = _flat(get_prompt_for_case(case, "what now?"))
    assert "needs a SECOND INDEPENDENT causal observation" in prompt, "premise"
    for rule in (
        "What the mitigation still needs comes before anything about the cause",
        "When data the user sent shows something about the cause, record it",
        "Ask for nothing about the cause until the mitigation has been carried out",
        "its re-check (a need, as RE-VERIFICATION says) comes before any ask about"
        " the cause, until it is recorded or no longer asked for",
        "the user cannot run it, or its ask has stopped (Mention decay)",
        "One ask about the cause may go with it as the turn's second request"
        " (ONE PRIMARY ASK), never in its place",
        "that is its ask: FaultMaven asks",
        "What a note in the case, or any other rule of this prompt, says to ask for"
        " or seek about a cause is asked for in this order too",
        "With clients failing now and no mitigation in place, offer renewing it",
        "When the user asks what else you need, list all of it",
    ):
        assert rule in prompt
    for ban in ("Do NOT pursue root cause", "NOT to find or fix", "can begin"):
        assert ban not in prompt


@pytest.mark.parametrize("stage", _LATER)
def test_the_stage_text_says_what_a_permanent_fix_changes(stage):
    """A fix can be accepted while the mitigation is open: its result is recorded
    then, and the case goes on to TREATMENT. Neither stage's prompt names a
    section that only DIAGNOSIS has."""
    prompt = _flat(get_prompt_for_case(_shown(stage, live=True), "what now?"))
    assert "URGENCY RECOGNITION" not in prompt
    if stage == InvestigationStage.MITIGATION:
        assert "recorded only for a PERMANENT fix that has eliminated the cause," in (
            prompt
        )
        assert "also when its result arrives while this stage is open" in prompt
        assert "or for TREATMENT when a permanent fix was accepted meanwhile" in prompt
        assert "returns to DIAGNOSIS" not in prompt
        assert "only in TREATMENT" not in prompt
