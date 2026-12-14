"""Every ``_add_system_feedback`` call and every recorded decision (#2636,
#2615 stage R).

A decider records an outcome-bearing notice as a code
(``stage_gates.record_decision``); the narration step renders it after the
cycle's record (``milestone_engine/turn_narration.py``). The rest stay text,
declared here with the reason (#2636: "The rest (ordering errors, schema
repairs) stay as text, declared in a census"). Most report an ordering or
schema error in the response; the problem-status sites stay text because they
run after step 2c, the response's last write to ``problem.status`` (whose one
writer is ``problem_status.py``), so the status they state is the one the turn
ends with. Two outcome-bearing sites are still text: the false-alarm
withdrawal's refusal, which states or presumes the problem's status; and the
hypothesis-action refusal under a false alarm, which runs before the model
call. Both convert in a later B1 sub-stage. B1d converted the engine's offer
standing (``ENGINE_OFFER_STANDS``) and every offer's prose: the six writers and
the step-0 and model offers' summaries record an ``OfferCode``.

A new call, a moved one or a changed count fails until it is declared here,
and a converted function (one listed in ``DECISIONS`` and not in ``TEXT``)
that calls ``_add_system_feedback`` fails. A ``record_decision`` call's code
is its second positional argument or its ``code`` keyword; a call that hides
it (``*args``, or the code inside ``**kwargs``) fails. Sites are keyed by
``(module, qualname)``.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest

from tests.source_tree import parse_file

pytestmark = [pytest.mark.unit, pytest.mark.architecture]

_ROOT = Path(__file__).resolve().parents[3]
_ME = "faultmaven/core/investigation/milestone_engine/"
_SG = _ME + "stage_gates.py"
_RA = _ME + "response_application.py"
_HU = _ME + "hypothesis_updates.py"
_CE = _ME + "chain_emission.py"
_TR = _ME + "transitions.py"
_TP = _ME + "terminal_proposals.py"
_TA = _ME + "turn_application.py"

_ORDER = "an ordering or schema error in the response"
_STATUS = (
    "a problem-status site: it runs after step 2c, the response's last write to "
    "problem.status, so the status it states is the one the turn ends with"
)
_EMISSION = "a refusal of this response's emission that states no outcome"

#: (module, qualname) -> (calls, reason): the notices that stay text.
TEXT: dict[tuple[str, str], tuple[int, str]] = {
    (_ME + "cause_work.py", "report_refused_cause_work"): (1, _STATUS),
    (_CE, "_apply_chain_emission"): (1, "one cause = one chain: " + _ORDER),
    (_CE, "_nudge_ambiguous_orphan_chains"): (1, _ORDER),
    (_CE, "_report_unanchored_roots"): (
        1,
        "a root_node_ref not attached, or a root verdict dropped, including one "
        "the orphan pass gave no root (#3029): " + _ORDER,
    ),
    (_ME + "engine.py", "MilestoneEngine._process_turn_impl"): (
        3,
        "the user's decline of a revision (step 0b') and its withdrawal by the "
        "menu close (#3343): each reports the user's own answer, which no later "
        "step of the turn reverses; and the user's "
        "hypothesis action refused under a false alarm, outcome-bearing (it runs "
        "before the model call, so this response can withdraw the false-alarm "
        "finding in step 2c or propose a revision): converts in a later B1 "
        "sub-stage",
    ),
    (_ME + "cause_state.py", "_recompute_assessment_state"): (
        1,
        "a deductive_validations survivor a chain was deepened past (#2060): "
        + _EMISSION,
    ),
    (_HU, "_apply_hypothesis_action_intent"): (3, _EMISSION),
    (_HU, "_apply_hypothesis_updates"): (1, _EMISSION),
    (_HU, "_apply_deferred_likelihood_updates"): (1, "a likelihood cap: " + _ORDER),
    (_HU, "_apply_hypothesis_evidence_links"): (1, "a link to a terminal hypothesis"),
    (_RA, "_reclassify_premature_causal_absence"): (1, _STATUS),
    (_RA, "_settle_fix_attempts"): (1, "a node_ref naming no node: " + _ORDER),
    (_RA, "ResponseApplier.process_response_structured"): (
        4,
        "three ignored declarations (" + _ORDER + "), and the state_updates the "
        "parse lost (#2811): a schema repair, which #2636 keeps as text",
    ),
    (_RA, "ResponseApplier._apply_verification_updates"): (
        2,
        "a false-alarm withdrawal refused, outcome-bearing (it states or presumes "
        "the problem's status, which this response can change in step 2c): "
        "converts in a later B1 sub-stage; and a revision beside a false alarm "
        "(" + _ORDER + ")",
    ),
    (_RA, "ResponseApplier._apply_investigation_updates"): (
        6,
        "a data blocker, a duplicate hypothesis and the cause work held for a "
        "revision; and three problem-status refusals, each " + _STATUS,
    ),
    (_SG, "record_decision"): (1, "the token a notice code holds its place with"),
    (_SG, "add_evidence_validation_feedback"): (1, "the reasoning-first strip"),
    (_SG, "_refuse_fix_ref"): (1, "an accepted_action_ref naming no fix: " + _ORDER),
    (_SG, "_note_unnamed_acceptance"): (1, _EMISSION),
    (_SG, "_resolve_fix_identity"): (
        2,
        "a fix held for a revision, and no SOLUTION pending: " + _EMISSION,
    ),
    (_SG, "_carry_fix"): (1, "a fix acceptance held for a revision"),
    (_SG, "decide_fix_acceptance"): (1, "a ref without solution_accepted: " + _ORDER),
    (_SG, "_record_relief_answer"): (
        1,
        "a relief answer refused: a decline beside a mitigation_accepted that "
        "registers in the same response ("
        + _ORDER
        + "), or on an accepted mitigation record, as INV-24's refusal below ("
        + _EMISSION
        + ", #3332); an unavailable answer (#3425) beside the same response's "
        "acceptance of an offer that awaited an answer, or with no relief "
        "offer awaiting one",
    ),
    (_SG, "discards_mitigation"): (
        1,
        "a held mitigation answer, or a held relief unavailable (#3425), "
        "discarded after a WORKAROUND the revision's end or its replay "
        "discarded (#3336): " + _EMISSION,
    ),
    (_SG, "_apply_stage_gate_signals"): (
        3,
        "mitigation_accepted refused because the mitigation record already "
        "holds its acceptance (INV-24) or no MITIGATION proposal is pending ("
        + _EMISSION
        + "), and mitigation_verified before mitigation_accepted ("
        + _ORDER
        + ")",
    ),
    (_TR, "TransitionManager._apply_model_proposal"): (
        4,
        "a revision pending, an invalid edge, a non-disposition and the turn "
        "quiet (TRANSITION_QUIET_FEEDBACK): " + _EMISSION,
    ),
    (_TA, "_apply_turn_response"): (
        2,
        "the restatement stall, and the progress monitor's injection (its "
        "FIX_FAILURE_CYCLE branch names only the stage, A14)",
    ),
    (_ME + "turn_records.py", "_perform_hypothesis_housekeeping"): (
        1,
        "anti-anchoring: its retirements are HYPOTHESIS_RETIRED codes",
    ),
}

#: (module, qualname) -> {code: references}.
DECISIONS: dict[tuple[str, str], dict[str, int]] = {
    (_SG, "_withdraw_unlicensed_solution_offers"): {
        "NoticeCode.SOLUTION_OFFER_WITHDRAWN": 1
    },
    (_SG, "_flag_absence_inside_a_failed_fix_window"): {
        "NoticeCode.ABSENCE_IN_FAILED_WINDOW": 1
    },
    (_SG, "_flag_unbound_post_fix_rows"): {"NoticeCode.UNBOUND_RECHECKS": 1},
    (_SG, "_note_failed_fix"): {"NoticeCode.FAILED_FIX_NOT_REREGISTERED": 1},
    (_SG, "_refuse_withdrawn"): {"NoticeCode.FIX_LICENCE_REFUSED": 1},
    (_SG, "_bearer_registers"): {"NoticeCode.FIX_LICENCE_REFUSED": 1},
    (_SG, "_register_carried_fix"): {"NoticeCode.FIX_LICENCE_REFUSED": 1},
    (_SG, "_ignore_fix_report"): {"NoticeCode.FIX_REPORT_IGNORED": 1},
    (_SG, "_apply_stage_gate_signals"): {
        "NoticeCode.MITIGATION_VERIFY_PROCEEDED": 1,
        "NoticeCode.MITIGATION_VERIFY_REFUSED": 1,
    },
    (_SG, "_register_disposition"): {
        "NoticeCode.MITIGATION_DISPOSITION_REFUSED": 1,
        "NoticeCode.MITIGATION_DISPOSED": 1,
    },
    (_SG, "refuse_on_invalidated"): {"NoticeCode.SIGNALS_ON_INVALIDATED_PROBLEM": 1},
    (_CE, "_record_verdict_on_root"): {
        "NoticeCode.ROOT_TERMINAL_NOT_QUALIFYING": 1,
        "NoticeCode.ROOT_TERMINAL_REFUSED": 1,
    },
    (_HU, "_apply_pending_refutations"): {"NoticeCode.REFUTATION_REFUSED": 1},
    (_RA, "_kind_accepted_fixes"): {"NoticeCode.FIX_UNTARGETED": 1},
    (_RA, "ResponseApplier._apply_verification_updates"): {
        "NoticeCode.FALSE_ALARM_REFUSED": 1,
        "NoticeCode.REVISION_REFUSED": 1,
    },
    (_TP, "_maybe_propose_confirmed_resolution"): {
        "NoticeCode.PENDING_CHECK": 1,
        "OfferCode.BACKSTOP_RESOLVE": 1,
    },
    (_TR, "_refuse_declined_reask"): {"NoticeCode.DECLINED_CLOSE_REASK": 1},
    (_TR, "TransitionManager._recheck_resolve_request"): {
        "NoticeCode.DECLINED_RESOLUTION_REASK": 1,
        "OfferCode.REQUEST_READY": 1,
        "OfferCode.NEEDS_INFO_UNMET_CLOSE": 1,
    },
    (_TR, "TransitionManager._apply_model_proposal"): {
        "NoticeCode.ENGINE_OFFER_STANDS": 1,
        "NoticeCode.PENDING_CHECK": 1,
        "NoticeCode.DECLINED_RESOLUTION_REASK": 1,
        "OfferCode.RESOLUTION_NEEDS_INFO": 1,
        "OfferCode.MODEL_PROPOSAL": 1,
    },
    # B1d: each offer's prose, as an ``OfferCode`` (the deferred proposer's
    # two branches are two literal calls, so the census reads each code).
    (_SG, "_apply_stage_gate_side_effects"): {"OfferCode.RCA_INFEASIBLE_CLOSE": 1},
    (_TP, "_maybe_propose_deferred_close"): {
        "OfferCode.DEFERRED_RESOLVE": 1,
        "OfferCode.DEFERRED_CLOSE": 1,
    },
    (_TP, "_maybe_propose_false_alarm_close"): {"OfferCode.FALSE_ALARM_CLOSE": 1},
    (_TA, "_record_hypotheses_closed_later"): {"NoticeCode.HYPOTHESIS_RETIRED": 1},
    # B1e: the cycle's lapse of the open offer (step 3b, the final recompute).
    (_TA, "_lapse_and_record"): {"NoticeCode.OFFER_LAPSED": 1},
    # #3039: a deferred claim refused over a verified reported fix.
    (_TP, "_refuse_deferral_over_applied_fix"): {"NoticeCode.DEFERRAL_REFUSED": 1},
}

#: The functions whose every notice became a code: none may call
#: ``_add_system_feedback`` again.
CONVERTED = frozenset(DECISIONS) - frozenset(TEXT)


def _qualified_calls(path: Path, name: str):
    """``(qualname, call)`` for each call of ``name`` (a name or an attribute)."""
    out = []

    def walk(node, stack):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                walk(child, stack + [child.name])
                continue
            if isinstance(child, ast.Call):
                func = child.func
                called = getattr(func, "id", None) or getattr(func, "attr", None)
                if called == name:
                    out.append((".".join(stack) or "<module>", child))
            walk(child, stack)

    walk(parse_file(path), [])
    return out


def _scan(name: str):
    for path in sorted((_ROOT / "faultmaven").rglob("*.py")):
        rel = path.relative_to(_ROOT).as_posix()
        for qualname, call in _qualified_calls(path, name):
            yield rel, qualname, call


def test_every_text_notice_is_declared_with_its_reason():
    found = Counter((rel, qual) for rel, qual, _ in _scan("_add_system_feedback"))
    declared = {site: calls for site, (calls, _reason) in TEXT.items()}
    assert dict(found) == declared, (
        "An _add_system_feedback call was added, moved or removed. An "
        "outcome-bearing notice is a code (record_decision), rendered after "
        "the record; declare a text site in TEXT with its reason."
    )
    assert all(reason for _calls, reason in TEXT.values())


def _code_of(call: ast.Call) -> str:
    """The code a ``record_decision`` call records: its second positional
    argument or its ``code`` keyword. A call that hides it (``*args``, or the
    code inside ``**kwargs``) fails the census."""
    assert not any(
        isinstance(arg, ast.Starred) for arg in call.args
    ), f"*args hides the code: {ast.unparse(call)}"
    if len(call.args) >= 2:
        return ast.unparse(call.args[1])
    named = [kw.value for kw in call.keywords if kw.arg == "code"]
    assert named, f"no code named: {ast.unparse(call)}"
    return ast.unparse(named[0])


def test_every_decision_is_declared():
    found: dict[tuple[str, str], Counter] = {}
    for rel, qual, call in _scan("record_decision"):
        found.setdefault((rel, qual), Counter())[_code_of(call)] += 1
    assert found == {site: Counter(codes) for site, codes in DECISIONS.items()}


@pytest.mark.parametrize(
    ("source", "code"),
    [
        ("record_decision(m, NoticeCode.X, a=1)", "NoticeCode.X"),
        ("record_decision(m, code=NoticeCode.X, **params)", "NoticeCode.X"),
        ("record_decision(*args)", None),
        ("record_decision(m, **params)", None),
    ],
)
def test_the_census_reads_the_code_however_it_is_passed(source, code):
    call = ast.parse(source).body[0].value
    if code is None:
        with pytest.raises(AssertionError):
            _code_of(call)
    else:
        assert _code_of(call) == code


def test_a_converted_function_writes_no_text():
    calling = {(rel, qual) for rel, qual, _ in _scan("_add_system_feedback")}
    assert not (CONVERTED & calling)


def test_the_census_names_every_notice_code():
    """Each code a site records exists, and every notice and offer code is
    recorded somewhere."""
    from faultmaven.core.investigation.narration.codes import NoticeCode, OfferCode

    named = {code for codes in DECISIONS.values() for code in codes}
    assert named == {
        f"{type(m).__name__}.{m.name}" for m in set(NoticeCode) | set(OfferCode)
    }
