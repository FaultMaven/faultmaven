"""The decision log's codes (#2636, #2615 stage R).

A decider records what it decided as a code with its params
(``stage_gates.record_decision``), never as text. The narration step renders
the codes after the decision cycle's record is written
(``milestone_engine/turn_narration.py``). Params carry identities, the model's
own emission, what the engine did this turn, and the facts a renderer falls
back on when no record can be read. B1b's codes read the verdicts their texts
state from the record at render time; B1c's carry them as their decider read
them (decide-time facts, A4), so each text is the one the decider composed,
but ``PENDING_CHECK``'s, which states the record (#2811 S2b-2c). B1d's
``OfferCode`` names an offer (or a request) a decider opened, its params the
facts it was decided on, as the decider read them (A4); the narration takes
the facts its prose states from the record (``narration.offers.RECORD_PROSE``,
#3053 S3d-3), per decision, but in the four ruled cases
(``narration.offers.RULED_CASES``). #3468's two refusals read the problem's
status from the record, their decide-time facts their fallback; the held
hypothesis action, under a revision, also whether the open revision holds the
finding (``restores_to``, added by the narration).

The log is turn-local metadata and never stored (a turn record holds rendered
text), so member order has no runtime meaning. ``NoticeCode`` is APPEND-ONLY
from here, and ``OfferCode`` too, each pinned member for member by
``tests/unit/core/investigation/test_turn_reorder_2636.py``.
"""

import hashlib
import json
from enum import StrEnum
from typing import Optional

#: Set by the test suite (``tests/conftest.py``): a decision token left
#: unrendered at the turn record raises there instead of being logged and
#: stripped (``turn_application.record_turn``), as does an engine offer that
#: closed after a drop other than by lapsing (``turn_narration``).
TOKENS_FAIL = False

#: Where a turn's decisions accumulate, beside ``system_notices``.
DECISIONS_KEY = "outcome_decisions"


class NoticeCode(StrEnum):
    """A notice for the model's next turn."""

    # Rendered from the record.
    SOLUTION_OFFER_WITHDRAWN = "solution_offer_withdrawn"
    MITIGATION_VERIFY_PROCEEDED = "mitigation_verify_proceeded"
    MITIGATION_VERIFY_REFUSED = "mitigation_verify_refused"
    MITIGATION_DISPOSITION_REFUSED = "mitigation_disposition_refused"
    # A decision on this response's emission.
    REFUTATION_REFUSED = "refutation_refused"
    # Context only: read by other renderers, never rendered itself.
    # A hypothesis the cycle ends with no longer open (retired, refuted or
    # validated) after a refusal of its refutation.
    HYPOTHESIS_RETIRED = "hypothesis_retired"
    MITIGATION_DISPOSED = "mitigation_disposed"
    # B1c: each rendered from its params alone, the facts its decider read
    # (decide-time, A4), but PENDING_CHECK, rendered from the record, per
    # decision (#2811 S2b-2c, #3053 S3d-3), from its params when the record
    # holds no check. The window deciders read the record's carried verdicts
    # (#3046 S3a-2); the in-cycle deciders are the record's declared sources
    # (#3053 S3d-3).
    ABSENCE_IN_FAILED_WINDOW = "absence_in_failed_window"
    UNBOUND_RECHECKS = "unbound_rechecks"
    FAILED_FIX_NOT_REREGISTERED = "failed_fix_not_reregistered"
    PENDING_CHECK = "pending_check"
    DECLINED_RESOLUTION_REASK = "declined_resolution_reask"
    FIX_UNTARGETED = "fix_untargeted"
    SIGNALS_ON_INVALIDATED_PROBLEM = "signals_on_invalidated_problem"
    DECLINED_CLOSE_REASK = "declined_close_reask"
    ROOT_TERMINAL_NOT_QUALIFYING = "root_terminal_not_qualifying"
    ROOT_TERMINAL_REFUSED = "root_terminal_refused"
    FALSE_ALARM_REFUSED = "false_alarm_refused"
    REVISION_REFUSED = "revision_refused"
    FIX_LICENCE_REFUSED = "fix_licence_refused"
    FIX_REPORT_IGNORED = "fix_report_ignored"
    # B1d: the model's proposal dropped for the engine's offer (params); B3:
    # its lapsed variant when that offer lapsed later in the cycle.
    ENGINE_OFFER_STANDS = "engine_offer_stands"
    # B1e: the cycle lapsed the open offer (at step 3b or after the final
    # recompute, ``turn_application._lapse_and_record``), its ``proposal_id``.
    # Context only, written for the decision log: no renderer reads it yet
    # (B3's reads the offer record).
    OFFER_LAPSED = "offer_lapsed"
    # #3039, #3300: a deferred claim refused over an applied (accepted or
    # reported) fix the record shows worked; a reported fix's last sentence
    # reads the record's identified cause.
    DEFERRAL_REFUSED = "deferral_refused"
    # #3468: two refusals the same response's step 2c can overtake, each
    # rendered from the record: a false-alarm withdrawal refused, whether a
    # finding stood when it was read; and the user's hypothesis action held
    # under a false alarm standing when the turn began, and under a revision
    # whether that revision holds the finding (its prior status).
    WITHDRAWAL_REFUSED = "withdrawal_refused"
    HYPOTHESIS_ACTION_HELD = "hypothesis_action_held"


class OfferCode(StrEnum):
    """An offer's prose, or a request's: its ``summary`` and the metadata key
    the reply composer reads (``PROSE_KEYS``)."""

    RCA_INFEASIBLE_CLOSE = "rca_infeasible_close"
    DEFERRED_RESOLVE = "deferred_resolve"
    DEFERRED_CLOSE = "deferred_close"
    BACKSTOP_RESOLVE = "backstop_resolve"
    FALSE_ALARM_CLOSE = "false_alarm_close"
    NEEDS_INFO_UNMET_CLOSE = "needs_info_unmet_close"
    RESOLUTION_NEEDS_INFO = "resolution_needs_info"
    # No key here: the step-0 request turned READY, and the model's proposal
    # (``turn_narration.MODEL_OFFER_KEY``).
    REQUEST_READY = "request_ready"
    MODEL_PROPOSAL = "model_proposal"


#: The metadata key each offer code's prose is published under.
PROSE_KEYS = {
    OfferCode.RCA_INFEASIBLE_CLOSE: "rca_infeasible_closure_message",
    OfferCode.DEFERRED_RESOLVE: "deferred_solution_gate_message",
    OfferCode.DEFERRED_CLOSE: "deferred_solution_gate_message",
    OfferCode.BACKSTOP_RESOLVE: "resolution_ready_gate_message",
    OfferCode.FALSE_ALARM_CLOSE: "false_alarm_closure_message",
    OfferCode.NEEDS_INFO_UNMET_CLOSE: "resolution_readiness_message",
    OfferCode.RESOLUTION_NEEDS_INFO: "resolution_needs_info_message",
}


#: The record fields a decision was decided from, by ``(code, composer)``
#: (``composer``: the model proposal's, else None), each carried in the
#: decision's params under ``DECIDED_PARAMS[field]``. After a stored record,
#: ``turn_narration`` counts each field the record does not state as decided.
DECIDED_FROM: dict[tuple[str, Optional[str]], tuple[str, ...]] = {
    (NoticeCode.PENDING_CHECK, None): (
        "resolution.reason",
        "resolution.pending_check_reason",
    ),
    (OfferCode.RCA_INFEASIBLE_CLOSE, None): ("closure.eligibility",),
    (OfferCode.DEFERRED_RESOLVE, None): (
        "closure.eligibility",
        "cause.identification_leg",
    ),
    (OfferCode.DEFERRED_CLOSE, None): ("closure.eligibility",),
    (OfferCode.BACKSTOP_RESOLVE, None): (
        "resolution.reason",
        "cause.identification_leg",
    ),
    (OfferCode.FALSE_ALARM_CLOSE, None): ("problem.status",),
    (OfferCode.NEEDS_INFO_UNMET_CLOSE, None): ("resolution.reason",),
    (OfferCode.RESOLUTION_NEEDS_INFO, None): ("resolution.reason",),
    (OfferCode.REQUEST_READY, None): (
        "resolution.reason",
        "cause.identification_leg",
    ),
    (OfferCode.MODEL_PROPOSAL, "readiness"): ("resolution.reason",),
    (OfferCode.MODEL_PROPOSAL, "confirmation"): (
        "resolution.reason",
        "cause.identification_leg",
    ),
    (OfferCode.MODEL_PROPOSAL, "closure"): (
        "closure.eligibility",
        "cause.identification_leg",
    ),
}

#: The param each compared record field is decided in.
DECIDED_PARAMS = {
    "resolution.reason": "reason",
    "closure.eligibility": "verdict",
    "cause.identification_leg": "identification_leg",
    "problem.status": "problem_status",
    "resolution.pending_check_reason": "pending_check_reason",
}

#: A field that refines another: meaningful only while its parent is as
#: decided, so compared only when the decision's parent agrees with the
#: record. One disagreement then counts once per decision (#2811).
REFINES = {"resolution.pending_check_reason": "resolution.reason"}

#: Codes that write no notice: other renderers read them.
CONTEXT_ONLY = frozenset(
    {
        NoticeCode.HYPOTHESIS_RETIRED,
        NoticeCode.MITIGATION_DISPOSED,
        NoticeCode.OFFER_LAPSED,
    }
)

#: Deduplicated by code alone (A9): two withdrawals in one turn render one
#: notice, the later decision's params replacing the earlier's.
AGGREGATED = frozenset({NoticeCode.SOLUTION_OFFER_WITHDRAWN})

#: Deduplicated by code and one param (#3120): a fix decided twice in one turn
#: (a replayed bundle's and the live one) renders one notice, the later
#: decision's params replacing the earlier's.
KEYED_BY = {NoticeCode.FAILED_FIX_NOT_REREGISTERED: "action_id"}


def decision_key(code: str, params: dict) -> str:
    """What a decision is deduplicated by: its code, and its params unless the
    code is deduplicated by code alone or by one param."""
    if code in AGGREGATED:
        return str(code)
    if code in KEYED_BY:
        return f"{code}:{params[KEYED_BY[code]]}"
    return f"{code}:{json.dumps(params, sort_keys=True, default=str)}"


def decision_token(key: str) -> str:
    """The placeholder a notice decision holds its place with in
    ``system_notices`` until the narration step replaces it (A10). The same
    decision always yields the same token, so a merge deduplicates it."""
    digest = hashlib.sha1(key.encode(), usedforsecurity=False).hexdigest()[:16]
    return f"\u2063notice:{digest}\u2063"


def is_token(notice: str) -> bool:
    return notice.startswith("\u2063notice:")
