"""Outcome telemetry for lifecycle invariants.

Counters defined here measure **outcomes** — what the system actually
achieved — not just rule fires. The distinction matters because the
class of regression these metrics catch is *dynamic drift*: behaviors
that look locally correct (rule fires logged, code paths exercised)
but where the system as a whole has silently stopped achieving its
design goal.

See ``docs/architecture/investigation-engine/investigation-lifecycle-
logic.md`` §1.3.1 "Dynamic drift" for the framework. See
``docs/operations/lifecycle-metrics.md`` for query and alerting
guidance.

Adding a metric here:

- Pair every "rule-fire" counter with a "rule-outcome" counter. The
  ratio is the load-bearing signal; a single counter is a leading
  indicator at best.
- Document the metric inline so future maintainers know what it
  proves and what shape of regression it surfaces.
- Counters are no-ops unless ``ENABLE_METRICS=true`` and
  ``prometheus_client`` is installed — see ``shims/metrics.py`` for
  the graceful-degradation policy.
- A labelled collector declares each label's closed set
  (``label_values``), and a value outside it fails the test that passes
  it (#2745). A counter's children exist from import, at 0, so
  ``increase()`` sees the first event (#1787).
"""

from typing import get_args

from faultmaven.config.settings import LLMProvider
from faultmaven.core.investigation.llm_error_handler import (
    RECOVERY_REASON_INPUT_OVERFLOW,
    RECOVERY_REASON_OUTPUT_TRUNCATION,
    RECOVERY_REASON_UNCLASSIFIED,
)
from faultmaven.core.investigation.narration.codes import DECIDED_FROM
from faultmaven.core.investigation.prompts.context_builder.allocation import (
    CAUSES,
    FALLBACK_REASONS,
    SECTIONS,
    TURN_BANDS,
)
from faultmaven.infrastructure.shims.metrics import Counter, Histogram
from faultmaven.modules.case.contracts import (
    CaseState,
    EvidenceStance,
    NeedPurpose,
    NeedState,
    TerminalConfirmedVia,
)

# The CHAT provider label: an ``LLMProvider`` value (the configured provider,
# or a raw provider's ``LABEL``), or "unknown" when neither resolves
# (``cause_state._resolve_chat_provider_name``,
# ``terminal_transitions._resolve_resolution_provider``).
_PROVIDERS = (*(p.value for p in LLMProvider), "unknown")


def provider_label(name: str) -> str:
    """*name* when it is an ``LLMProvider`` value, else ``unknown``."""
    return name if name in _PROVIDERS else "unknown"


# INV-01 outcome telemetry. The ratio
# ``gate1_statement_composed_total / engine_owned_affordance_served_total
# {gate="gate1"}`` measures whether a Gate-1 turn that served its
# confirm/refine pair also put the statement those buttons refer to in front
# of the user. Below 1.0 means it did not — the defect observed on
# case_79b48eb30787 and on a dropdown turn with no stated problem.
#
# The numerator is checked against the RETURNED reply, not incremented where
# the composition happens: counting at the composition site would make the
# ratio 1.0 by construction and blind to everything downstream of it.
gate1_statement_composed_total = Counter(
    "faultmaven_gate1_statement_composed_total",
    "INV-01: Gate-1 turns whose RETURNED reply contains the standing problem "
    "statement. Presentation is engine-owned — the affordance asks the user to "
    "confirm a statement, so the statement must be on screen on the same turn, "
    "and the prompt cannot be relied on to put it there (#1607). Incremented "
    "at the return boundary after verifying the text survived into the reply, "
    "so it is an outcome and not a second count of the same rule fire. Expect "
    "it to track faultmaven_engine_owned_affordance_served_total"
    '{gate="gate1"} one for one; a sustained gap means a Gate-1 turn shipped '
    "its buttons without their statement. A single miss also logs "
    "gate1_statement_missing_from_reply at ERROR.",
)

inquiry_classified_without_statement_total = Counter(
    "faultmaven_inquiry_classified_without_statement_total",
    "INQUIRY turns that classified the problem (problem_confirmation set) "
    "without proposing a problem statement. Gate 1 is a pure function of "
    "``proposed_problem_statement``, so on these turns the gate cannot open "
    "and a user confirmation commits nothing. A promotion from "
    "``preliminary_guidance`` used to hide this state by minting a statement "
    "from a guidance string (#1606); the state is now visible instead. "
    "Sustained non-zero means the model is classifying without proposing and "
    "the INQUIRY prompt's step 4 needs attention.",
)

inquiry_handshake_deferred_total = Counter(
    "faultmaven_inquiry_handshake_deferred_total",
    "INV-01: the Gate-1 consent guard refused a typed confirmation, by "
    "reason. same_turn: the statement had not stood, unchanged, since the "
    "turn began — the LLM either wrote it and confirmed it in one shot, or "
    "REVISED it and confirmed the revision the user has not seen (#1607 "
    "widened the guard to the second shape). not_bare: the LLM's "
    "user_confirmed_investigation, or a resolver-minted confirmation, arrived "
    "on a turn whose typed text is not one bare consent token, so it commits "
    "nothing (#1794). Either way Gate 1 simply stays pending and the engine "
    "composes the statement into the next turn, so there is no separate "
    "recovery path and no recovery counter to divide by.",
    ["reason"],
    label_values={"reason": ("same_turn", "not_bare")},
)


# Stale-click telemetry (#1812, ruling (a)). A confirmation card names the
# offer it presents (``proposal_id``), and a click executes only when it names
# the offer standing when it arrives. Every other click executes nothing,
# withdraws nothing and records nothing; the reply says the button was for an
# earlier offer and re-shows the standing one. ``gate`` is what was standing:
# ``terminal`` (a pending RESOLVED/CLOSED), ``gate1`` (the problem-statement
# confirmation), ``revision`` (a pending statement revision) or ``none``
# (nothing a click can answer). ``reason`` is
# ``stale`` (the click named another offer) or ``untargeted`` (it named none:
# a card rendered before the keys shipped, or a client that hand-builds the
# intent). A sustained ``untargeted`` rate means a client is not forwarding a
# suggestion's intent verbatim.
#: ``transition_turns._refuse_offer_click``'s ``standing``, or ``none``.
_CLICK_REFUSAL_GATES = ("terminal", "gate1", "revision", "none")

confirmation_click_refused_total = Counter(
    "faultmaven_confirmation_click_refused_total",
    "Confirmation clicks refused because they did not name the offer standing "
    "when they arrived, by gate (terminal|gate1|revision|none) and reason "
    "(stale|untargeted). Nothing executed, was withdrawn or was recorded.",
    ["gate", "reason"],
    label_values={"gate": _CLICK_REFUSAL_GATES, "reason": ("stale", "untargeted")},
)


# Engine-owned-affordance telemetry. Fires every turn where the response
# builder substituted the canonical gate-affordance pair for the LLM's own
# suggestions. The label identifies which gate; collectively the counter
# answers "are engine-owned affordances actually firing across the gate
# vocabulary?" — the observability companion to the architectural
# commitment made in the engine_owned_affordances consolidation (step 2 of
# the intent-on-suggestions redesign).
#
# Healthy-system expectations (rough, subject to scenario mix):
#   gate1 — fires on the first INQUIRY turn after a problem statement is
#           proposed, repeats until Gate 1 closes
#   disposition — fires whenever a resolve or close offer is open at compose
#
# Failure-mode signal: a sustained zero rate on `gate1` while INQUIRY turn
# volume is non-zero indicates the consolidator or the Gate 1 predicate has
# regressed silently. Pair this with the existing recovery-ratio query for
# a complete INV-01 picture.
#: Every gate name ``affordances.engine_owned_affordances`` returns.
_ENGINE_OWNED_GATES = (
    "disposition",
    "gate1",
    "statement_revision",
    "insufficient_evidence",
    "insufficient_evidence_restatement_held",
    "restatement_held",
    "not_yet_productive",
    "treatment_blocked",
)

engine_owned_affordance_served_total = Counter(
    "faultmaven_engine_owned_affordance_served_total",
    "Engine-owned gate affordances served. Labels: gate "
    "(disposition | gate1 | insufficient_evidence | restatement_held | "
    "not_yet_productive | treatment_blocked). "
    "Counts turns where the engine "
    "substituted the canonical clickable affordance pair for a pending "
    "state-machine gate or mid-investigation reading, regardless of LLM "
    "compliance with the prompt's suggestion-emission directives.",
    ["gate"],
    label_values={"gate": _ENGINE_OWNED_GATES},
)


# Evidence-needs lifecycle telemetry (Phase 3 of the evidence-needs
# rollout). The pool model surfaces three things worth observing:
#   1. Need creation by purpose — sanity check that symptom and causal
#      needs are both being emitted in expected proportions
#   2. Status transitions — measure how often needs reach FULFILLED vs
#      SUPERSEDED vs stay PENDING; high SUPERSEDED rates may flag a
#      prompt drift or anchoring problem
#   3. Path-conditional rejection — counts causal-purpose updates the
#      engine had to reject because the LLM tried to emit them in a
#      restricted state. Healthy systems should trend toward zero as
#      prompt updates improve compliance; a sustained nonzero signal
#      means prompt-side guidance is weakening.
evidence_need_created_total = Counter(
    "faultmaven_evidence_need_created_total",
    "EvidenceNeed rows created by purpose. Labels: purpose "
    "(symptom_verification | causal_verification). Pairs with "
    "``evidence_need_status_changed_total`` to track full lifecycle.",
    ["purpose"],
    label_values={"purpose": [p.value for p in NeedPurpose]},
)

_NEED_STATES = [s.value for s in NeedState]

evidence_need_status_changed_total = Counter(
    "faultmaven_evidence_need_status_changed_total",
    "EvidenceNeed status transitions. Labels: from_state, to_state. "
    "Healthy patterns: PENDING→FULFILLED, PENDING→PARTIALLY_MET→FULFILLED, "
    "PENDING→SUPERSEDED. Sustained PENDING (no transitions to FULFILLED) "
    "suggests the LLM is emitting needs but not matching uploads against "
    "them at file-processing time.",
    ["from_state", "to_state"],
    label_values={"from_state": _NEED_STATES, "to_state": _NEED_STATES},
)

# NOTE: the former ``evidence_need_rejected_total`` counter was removed with
# the path-conditional emission backstop (unified opportunistic flow): the
# apply-layer no longer rejects EvidenceNeedUpdate emissions by investigation
# state, so there is nothing to count.


# Phase 6 response-flattening seam. Counts ``SuggestedFollowUp.evidence_need_id``
# values that ``_flatten_follow_ups`` drops because the ``new_index_N``
# placeholder didn't resolve against this turn's
# ``metadata["evidence_needs_updated"]`` list. Observable as a ratio so drops
# along the evidence-needs suggestion seam surface without log greps.
#
# Healthy-system expectation: near zero. A sustained nonzero rate signals
# the LLM is emitting stale or mis-indexed ``new_index_N`` references on
# the suggestion side — a Phase 5 prompt-quality concern (the same-turn
# ID rule in ``_EVIDENCE_NEEDS_LIFECYCLE_BLOCK`` may need sharpening, or
# the LLM is referencing needs created in earlier turns by index).
# Labels:
#   - ``out_of_range`` — N exceeded the length of
#     ``evidence_needs_updated`` (most likely shape)
#   - ``missing_metadata`` — the key was absent entirely (defensive
#     default fired; should be near-zero in production paths)
evidence_need_id_dropped_total = Counter(
    "faultmaven_evidence_need_id_dropped_total",
    "SuggestedFollowUp.evidence_need_id values dropped at the response-"
    "flattening seam because the new_index_N placeholder didn't resolve. "
    "A sustained nonzero rate means the LLM is emitting stale same-turn ID "
    "references on the suggestion side.",
    ["reason"],
    label_values={"reason": ("out_of_range", "missing_metadata")},
)


# The card rule at the same flattening seam (#1839, ruling (a)). An LLM-written
# DECIDE card whose payload the gate reads as a BARE reply (``Proceed``,
# ``Yes``, ``Not yet``: ``is_bare_gate_reply``) would, clicked later, arrive as
# that text alone and answer whatever offer stands then. "Bare" is read as
# written and as a client sends it (``card_reads_as_bare_reply``). So the card
# sends its label instead, or is dropped when its label is bare too, or when the
# label would not pass the payload's safety nets (a command, a false results
# handoff). Engine-authored cards carry an intent naming their offer and never
# pass through here.
#
# Healthy-system expectation: near zero, and mostly ``label``. Not an error
# counter: the rule is working when it fires. A sustained rate says the LLM
# keeps writing payloads that are bare gate replies, which is a prompt-quality
# question this counter exists to answer before any prompt changes.
# Labels:
#   - ``label`` — the payload was bare, and the card now sends its label.
#   - ``dropped`` — the label was bare too, or would not stay a DECIDE payload,
#     so the card was not shipped.
llm_decide_card_bare_payload_total = Counter(
    "faultmaven_llm_decide_card_bare_payload_total",
    "LLM-written DECIDE cards whose payload is a bare gate reply, by action "
    "(label|dropped): the card sends its label instead, or is dropped when the "
    "label is bare too or would not stay a DECIDE payload, so no card a client "
    "renders sends a text the consent gate reads as a bare reply.",
    ["action"],
    label_values={"action": ("label", "dropped")},
)


# #1079: EVIDENCE suggestions that arrived with NO ``evidence_need_id`` and had
# to be attached to a need by ``evidence_need_linking``. This is the counter the
# defect went unseen for want of: ``evidence_need_id_dropped_total`` only fires
# on an unresolvable ``new_index_N``, so an ask that simply never declared a
# need incremented nothing, and 138 consecutive unlinked asks across 19 runs
# were indistinguishable from a healthy system.
#
# Healthy-system expectation: falling toward zero as the model adopts the
# prompt's linking rule. It is NOT an error counter — the linking floor is
# working when this fires — but a sustained high rate means the pool is being
# authored by the engine's inference rather than the model's reasoning, and the
# needs carry no rationale or motivating hypothesis as a result.
# Labels:
#   - ``created`` — no outstanding need matched the ask; a new one was recorded.
#     Sustained: the model raises asks it never declares.
#   - ``matched`` — the ask matched an outstanding need. Sustained: the model is
#     RE-asking for something already in the pool without linking to it, which
#     is the fm#1079 loop shape specifically.
#   - ``error`` — linking raised and the turn continued without it. ANY sustained
#     rate here means the fix is silently off: the engine falls back to shipping
#     unlinked asks, which is indistinguishable from a healthy system on the
#     other two labels (a model that started declaring its needs also drives
#     them to zero). Logs cannot carry this signal — they roll out of
#     ``kubectl logs`` long before anyone asks the question.
evidence_suggestion_unlinked_total = Counter(
    "faultmaven_evidence_suggestion_unlinked_total",
    "EVIDENCE-type suggestions emitted without an evidence_need_id, by how the "
    "engine attached them to a need (created a new one, or matched an "
    "outstanding one).",
    ["resolution"],
    label_values={"resolution": ("created", "matched", "error")},
)


# Mention decay, enforced (fm#1079). Counts asks the engine WITHHELD because the
# need behind them was already ask-exhausted — the model emitted the third-plus
# repeat of a request the prompt's decay rule says to stop making, and the
# suggestion was dropped instead of shipped.
#
# Reads as a measure of the MODEL, not of the engine: every increment is a
# repeat the model chose to emit after seeing both the rule and the rendered ask
# count. A sustained rate means the loop is still being generated and only the
# suppression is holding it back (the prose channel is untouched, so the user
# may still be reading the nag); a rate that falls while cases still close means
# the model is disposing of stalled asks itself, which is the intended end
# state. Zero on a deployment that HAS repeat asks would mean the enforcement is
# not firing — the fm#1081 failure mode, where correct machinery sat inert.
evidence_ask_suppressed_total = Counter(
    "faultmaven_evidence_ask_suppressed_total",
    "Repeat EVIDENCE asks withheld from the user because the need behind them "
    "was already ask-exhausted (asked twice or more, first ask at least two "
    "turns old).",
)


# §7.1 restatement guard (#656 turn-6 class): counts BLOCK EVENTS — the state
# transition where a ROOT that would otherwise have validated (supported,
# net-positive, AND-gate satisfied) is held at INCONCLUSIVE because its
# statement restates the problem anchor. One increment per event, never per
# fixpoint pass or per re-derive of an already-held node, and an AND-gate
# block is never misattributed here. Healthy systems sit near zero; a
# sustained rate means the model keeps emitting NEW symptom-as-cause roots
# (an elicitation problem, not a truth one — the guard is holding). NOTE the
# check is lexical: a near-zero counter does not prove the #656 class closed
# (synonym paraphrases score 0) — the layered defenses are tracked on #656.
root_validation_blocked_restatement_total = Counter(
    "faultmaven_root_validation_blocked_restatement_total",
    "A ROOT that would otherwise have validated was held at INCONCLUSIVE "
    "because its statement restates the problem anchor (no explanatory "
    "depth) — one increment per block event.",
)

# INV-29 (#573) calibration lever, LABELED BY BLOCK REASON so the metric
# measures the same populations the interventions act on (an unlabeled mix of
# count-blocked / mirror-collapsed / hedged-only slices reads as one number
# with three different recovery actions). Healthy shape: transient blips that
# clear as the reason-specific recovery arrives — a second independent
# observation for count/mirror_collapse, a CONFIDENT link for hedged_only. A
# sustained rate on cases that never validate means the bar is too high for
# real traffic — judge against grounded-resolution outcomes, not this counter
# alone.
root_validation_blocked_support_count_total = Counter(
    "faultmaven_root_validation_blocked_support_count_total",
    "A ROOT with real causal-category support that cleared the generic "
    "validation bar was held at INCONCLUSIVE by the independent-support "
    "bar — one increment per block event, labeled by reason: 'count' "
    "(fewer qualifying supports than the bar), 'mirror_collapse' (enough "
    "rows but mutual restatements), 'hedged_only' (causal links exist but "
    "all below the stance_confidence bar).",
    labelnames=["reason"],
    label_values={"reason": ("count", "mirror_collapse", "hedged_only")},
)

hypothesis_likelihood_capped_no_evidence_total = Counter(
    "faultmaven_hypothesis_likelihood_capped_no_evidence_total",
    "An LLM likelihood update on a hypothesis with NO supporting evidence "
    "links was capped at NEW_HYPOTHESIS_MAX_PRIOR — belief above the prior "
    "cap requires linked case evidence (#573 B1).",
)

# M2 trust boundary (#987), category-gated. The invariant is a property of the
# EVIDENCE ROW, not of the link target: a causal_absence row is a STAND-ALONE
# audit record (prompt contract: "do NOT link"), so NO LLM-emitted stance on one
# is accepted on EITHER belief axis. Counterfactual links on absence rows are
# engine-minted only (the resolution confirm-stamp's SUPPORTS, M6's REFUTES).
#
# This counts a PROMPT-ADHERENCE violation, not a truth problem — the engine
# refuses the link either way. It is metered (and logged) rather than dropped
# silently precisely because the refusal masks the emission: without this
# counter, a model that routinely mis-links absence rows looks identical to one
# that follows the contract. A sustained rate on either axis means the stage
# instructions are not landing and the prompt needs work.
#
# Labels: ``axis`` — ``node`` (chain-emission ``node_evidence_links``) or
# ``hypothesis`` (flat ``hypothesis_evidence_links``); ``stance`` — the stance
# the model asserted. The refutes/node combination is the #987 incident shape: a
# SUCCESS-confirmation row REFUTES-linked to the very cause it confirms, which
# the engine previously read as a failed-fix counterfactual disconfirmation and
# used to refute the true root at belief 0.
#: The stance as ``cause_assurance.absence_row_link_refused`` labels it.
_REFUSED_STANCES = (*(s.value for s in EvidenceStance), "unset")

absence_row_link_refused_total = Counter(
    "faultmaven_absence_row_link_refused_total",
    "An LLM-emitted evidence link on a causal_absence row was refused at "
    "apply time — absence rows are stand-alone audit records and carry no "
    "model-authored stance on either belief axis (#987). One increment per "
    "refused link.",
    ["axis", "stance"],
    label_values={"axis": ("node", "hypothesis"), "stance": _REFUSED_STANCES},
)

hypothesis_support_mirrored_to_root_total = Counter(
    "faultmaven_hypothesis_support_mirrored_to_root_total",
    "A hypothesis's flat causal_evidence SUPPORTS link was mirrored onto its "
    "chain ROOT node's evidence links at chain-emission ingest (#695 B1) — the "
    "flat hypothesis_evidence and causal_node_evidence axes are otherwise "
    "disjoint, so grounding recorded only on the hypothesis left its root node "
    "uncertifiable. One increment per mirrored link; the link is a CANDIDATE "
    "only (derive_node_states still applies the independence/restatement/"
    "AND-gate filters).",
)

# §7.1.2 MECE arbitration (#656). One increment per transition INTO the
# contest — the recompute where >=2 simultaneously-validated DISTINCT
# standing roots (duplicates and same-live-causal-line roots collapsed; a
# counterfactually confirmed root settles the contest) first stand
# unarbitrated. While the contest stands, cause identification is held at
# CANDIDATES and the engine conclusion mirror is withheld. Edge-triggered on
# the persisted progress flag, never per turn while the contest stands.
# Healthy systems sit near zero; a sustained rate means the model keeps
# validating competing exclusive causes without discriminating between them
# (an elicitation/search problem — the hold is doing its job; the context
# builder renders the discrimination ask on the contested roots).
cause_identification_held_mece_total = Counter(
    "faultmaven_cause_identification_held_mece_total",
    "Cause identification became MECE-contested — >=2 simultaneously-"
    "validated DISTINCT chain roots with no discriminating evidence "
    "(§7.1.2), holding identification at CANDIDATES; one increment per "
    "transition into the contest.",
)

# M6 precondition discipline (#987). M6 is a DESTRUCTIVE transition: it refutes
# the standing cause, drives its root's belief to 0, and retracts the
# conclusion. It may therefore only fire on ESTABLISHED preconditions — a
# recorded fix application AND an observed persistence of the problem — never on
# an inferred one. This counts the refusals, labeled by which precondition was
# missing, so the gate's own liveness is observable:
#
# - ``no_fix_applied``   — nothing was ever tried: no accepted SOLUTION
#   ProposedAction on the case.
# - ``undatable_acceptance`` — a SOLUTION WAS accepted but carries no
#   ``accepted_in_turn``, so "after the fix" cannot be dated. Only reachable on
#   acceptances stamped before that field existed, so this is a TRANSITION
#   series that drains as in-flight cases close — and while it is nonzero it
#   marks a real, bounded suppression of legitimate failed-fix demotions. Kept
#   separate from ``no_fix_applied`` precisely so that window is visible rather
#   than hidden inside the benign baseline.
# The remaining labels read the latest fix window's outcome
# (``cause_assurance.carried_fix_windows``, #1927), the one answer the readiness gate
# shares:
#
# - ``no_cause_removal`` — the fix ran but no causal_absence row after it
#   observes the cause removed: "I ran it, still failing" with no cause
#   re-check may be an implementation error, which disconfirms nothing.
# - ``no_persistence``   — the cause was observed removed after the fix, but no
#   symptom_evidence bearing on the problem is ordered after that observation
#   (it predates the cause row, sits in the fix's own execution turn — where a
#   pasted journal still carries the pre-fix failures — or is about something
#   else).
# - ``relapse``          — the window FAILED as a relapse: the problem observed
#   gone after the fix, then observed again, with no disconfirmation (the cause
#   observed removed, then the problem present, nothing gone in between). The
#   problem went with the cause, so nothing disproves it (#2039). Window 0
#   counts (an out-of-band fix that relapsed, #2501), except on a case with an
#   undatable acceptance, which keeps ``undatable_acceptance``; as for a dated
#   window, the latest decided window's label, even while a newer fix is
#   unobserved.
# - ``no_own_cause_removal`` — the window FAILED with neither a relief nor a
#   disconfirmation: the problem was seen again after a re-check of another
#   root, before the fix's own cause was seen removed (#2586). It disproves
#   nothing about the cause the fix addressed.
# - ``pair_row_left`` — the window FAILED with no relief, and the record's
#   pair was read through a cause row no longer the window's (a re-root):
#   it disproves nothing about the cause now identified (#2586).
# - ``interception``     — every fix run was an interception: none opens a
#   fix window, so nothing disconfirms the cause (#2036 D2.3).
# - ``resolution_confirmed`` — the window SUCCEEDED: the cause observed removed
#   and the problem observed gone, with no persistence before the relief. This
#   is the #987 incident shape, and a nonzero rate here means something
#   upstream is still routing a successful fix into the failed-fix path.
#
# A sustained ``no_cause_removal`` or ``no_persistence`` rate means the model
# refutes causes without recording the failed outcome the prompt's FAILURE
# PATH mandates. A nonzero
# ``resolution_confirmed`` rate is a defect signal, not an elicitation one.
# ``undatable_acceptance`` should trend to zero; if it does not, acceptances are
# being written somewhere that does not stamp the execution turn.
#: Every reason ``disconfirmation._fix_failure_refusal`` returns.
_M6_REFUSAL_REASONS = (
    "no_fix_applied",
    "undatable_acceptance",
    "no_cause_removal",
    "no_persistence",
    "relapse",
    "no_own_cause_removal",
    "pair_row_left",
    "interception",
    "resolution_confirmed",
)

m6_demotion_refused_total = Counter(
    "faultmaven_m6_demotion_refused_total",
    "An M6 counterfactual demotion was refused because its preconditions "
    "(recorded fix application + observed problem persistence) could not be "
    "established from the case record (#987). One increment per refusal.",
    ["reason"],
    label_values={"reason": _M6_REFUSAL_REASONS},
)

# M6 demoted the identified cause because the latest fix window FAILED
# (``cause_assurance.carried_fix_windows``: an executed SOLUTION, the cause observed
# removed after it, then the problem observed persisting with no relief in
# between), for a fix of that cause, while the model had not refuted the cause
# itself (#1927). The prompt's FAILURE PATH tells the
# model to refute a cause its fix disproved, so a sustained rate is an
# elicitation signal: the engine is doing the model's refutation for it.
m6_record_disconfirmation_total = Counter(
    "faultmaven_m6_record_disconfirmation_total",
    "M6 demoted the identified cause because the case record established a "
    "failed fix (cause observed removed, problem observed present after it) "
    "that the model had not refuted (#1927). One increment per demotion.",
)

# A refutation was refused because nothing on record backs it (#1911): no
# evidence row linked REFUTES (unhedged) to the hypothesis or its chain, and no
# failed fix of it. ``source`` is ``model`` (an emitted state=REFUTED) or
# ``user`` (a hypothesis_action refute). A sustained ``model`` rate means the
# model is ruling causes out by argument instead of by data.
hypothesis_refutation_refused_total = Counter(
    "faultmaven_hypothesis_refutation_refused_total",
    "A hypothesis refutation was refused because no evidence on record refutes "
    "it and no failed fix of it is recorded (#1911). One increment per refusal.",
    ["source"],
    label_values={"source": ("model", "user")},
)

# #656 bearing check at the resolution confirm-stamp. One increment per
# candidate row refused because its content bears on a DIFFERENT chain than
# the root being confirmed (frame-shared tokens below the bar, elsewhere-shared
# at/above it). Rate is bounded by refused-rows-per-stamp × stamp evaluations
# (a retried RESOLVED execution re-evaluates and re-counts — refusal leaves no
# marker on the case); any sustained rate means confirmations are being
# recorded against the wrong candidate cause — inspect before trusting
# CONFIRMED-grade harvests from affected deployments.
absence_confirmation_bearing_rejected_total = Counter(
    "faultmaven_absence_confirmation_bearing_rejected_total",
    "A qualifying causal_absence row was refused as the resolution "
    "confirmation because its content bears on a different chain than the "
    "root being confirmed — one increment per refused row.",
)

# INV-32 (#656 DF-3) offer-liveness discipline. ``solution_proposed`` is derived
# from live SOLUTION offers each recompute, so an offer leaving liveness is the
# event that can move the prompt frame back out of "awaiting execution".
# Labeled by supersession reason so the two populations stay separately
# actionable: 'reproposal' (a newer SOLUTION offer replaced a standing pending
# one — routine; a sustained high rate means the model churns fixes without
# the user executing any) and 'license_lost' (the established-cause license
# that admitted the offer fell — M6 failed-fix demotion, conclusion
# retraction, a MECE hold, or the working-conclusion proxy dropping below
# its bar — and the engine withdrew the now-unlicensed offer rather than
# keep presenting it as awaiting execution). A sustained 'license_lost' rate
# means established causes keep falling after fixes are on the table — a
# validation-bar admission problem (INV-27/INV-29/INV-31 telemetry) or
# working-conclusion decay under stagnation; interpretation and PromQL:
# docs/operations/monitoring/lifecycle-metrics.md § INV-32.
solution_offer_superseded_total = Counter(
    "faultmaven_solution_offer_superseded_total",
    "A pending SOLUTION ProposedAction was superseded — one increment per "
    "offer, labeled by reason: 'reproposal' (replaced by a newer SOLUTION "
    "offer) or 'license_lost' (the established-cause license that admitted "
    "it fell; the engine withdrew the offer).",
    labelnames=["reason"],
    label_values={"reason": ("reproposal", "license_lost")},
)


# INV-33 (#656): a shadowed DIAGNOSTIC pending ask was retired when the SOLUTION
# it predated left pending state — WITHDRAWN on license loss or ACCEPTED into
# TREATMENT — so it cannot resurface as the <pending_action> the LLM reads for
# compliance. One increment per retired action. A sustained rate means
# investigations keep proposing fixes with stale diagnostic asks still open
# underneath. MITIGATION is cause-independent (INV-32) and never retired this way.
# Interpretation: docs/operations/monitoring/lifecycle-metrics.md § INV-33.
pending_action_superseded_stale_total = Counter(
    "faultmaven_pending_action_superseded_stale_total",
    "A DIAGNOSTIC pending ProposedAction shadowed by a SOLUTION offer was "
    "retired ('stale_pending') when that offer left pending state (withdrawn or "
    "accepted) so it cannot resurface in <pending_action>. One per retired action.",
)


# INV-34 (#656): an LLM-authored RootCauseConclusion's named cause was
# conservatively linked (validated_hypothesis_id) to a standing hypothesis at
# the per-turn recompute — the link that lets the link-based retraction
# lifecycle (retract_disconfirmed_rcc, the M6 demotion) reach an LLM conclusion
# whose cause is later disconfirmed. Only a SINGLE unambiguous STRONG lexical
# match links (the orphan-chain T1 discipline); a sustained near-zero rate is
# expected once a case's cause is named. One increment per link written.
llm_rcc_cause_linked_total = Counter(
    "faultmaven_llm_rcc_cause_linked_total",
    "An LLM-authored RootCauseConclusion was linked to a standing hypothesis "
    "(validated_hypothesis_id) by conservative lexical match at recompute, so "
    "its disconfirmation retraction lifecycle can reach it (§7.6 / INV-34). "
    "One increment per link written.",
)


# INV-35 (#656): an LLM-authored RootCauseConclusion was linked to its cause
# AUTHORITATIVELY — the LLM named the cause's cn_ root node (names_root_node_id)
# and the engine matched it to the hypothesis whose root_node_id equals it, with
# no lexical guess. This is the primary link; llm_rcc_cause_linked_total is the
# lexical fallback for id-less conclusions. A healthy ratio (named >> linked)
# means models are naming their cause node as instructed. One increment per link.
llm_rcc_cause_named_total = Counter(
    "faultmaven_llm_rcc_cause_named_total",
    "An LLM-authored RootCauseConclusion was linked to its cause authoritatively "
    "via names_root_node_id → root_node_id match at recompute (§7.7 / INV-35). "
    "One increment per link written.",
)


# INV-34 (#656): an LLM-authored RootCauseConclusion was RETRACTED at
# source because its named cause was disconfirmed (counterfactual refute /
# net-refutation) — the engine never re-authors the conclusion, it only clears a
# proven-wrong one so no consumer (terminal gate, report, UI, KB harvest)
# asserts a disproven cause. Distinct from the MECE-contest READ-suppression
# (reversible, no mutation, counted by cause_identification_held_mece_total). A
# sustained rate means models keep concluding causes that fixes then disconfirm.
llm_rcc_retracted_disconfirmed_total = Counter(
    "faultmaven_llm_rcc_retracted_disconfirmed_total",
    "An LLM-authored RootCauseConclusion was retracted at source because its "
    "named cause was disconfirmed (§7.6 / INV-34). One increment per retraction.",
)


# INV-36 (#656): an LLM-emitted hypotheses_to_add item was NOT minted
# because its statement duplicates a standing (non-terminal) or same-batch
# hypothesis (hypothesis_statements_duplicate — a fail-open 0.8 mutual mirror
# with a negation-polarity guard, stricter than the §7.1.2 fold).
# This protects the ≥2-active work gate — the axis that separates
# INSUFFICIENT_EVIDENCE from NOT_YET_PRODUCTIVE — from duplicate inflation
# (observed live: an identical DNS hypothesis minted twice, turns 10/11).
# Near-zero is the healthy state; a sustained-nonzero rate means the model is
# re-emitting causes it already posited (prompt drift, or it is not being shown
# the standing hypotheses) — a signal to strengthen the standing-hypothesis
# context rather than a soundness alarm (the dedup already held the gate).
hypothesis_dedup_skipped_total = Counter(
    "faultmaven_hypothesis_dedup_skipped_total",
    "An LLM-emitted hypotheses_to_add item was skipped as a duplicate of an "
    "existing or same-batch hypothesis (§7.8 / INV-36), protecting the work "
    "gate from duplicate inflation. One increment per skipped item.",
)

# Cause work arrived before the problem was verified and was refused
# (``problem_status.cause_work_accepted``). ``kind`` is ``hypothesis`` (one per
# refused hypotheses_to_add item), ``chain`` (one per turn whose causal chain
# emission was refused) or ``conclusion`` (one per refused root-cause
# conclusion or likelihood/method claim). A sustained rate on one provider
# means the model hypothesizes before verifying the symptom.
cause_work_refused_unverified_total = Counter(
    "faultmaven_cause_work_refused_unverified_total",
    "Cause work (hypotheses, causal chains, root-cause conclusions) refused "
    "because the problem was not yet verified on the turn it arrived.",
    ["kind"],
    label_values={"kind": ("hypothesis", "chain", "conclusion")},
)

# fm#1091 soundness telemetry. An LLM ``root_node_ref`` named a chain root that
# ANOTHER hypothesis already owns, so the attach was refused (one cause = one
# chain, M3/§7.8). Adopting a foreign chain re-labels the adopting hypothesis's
# cause with the owner's statement, and every derivation off that root —
# support mirroring, node-state validation, the VALIDATED projection, the
# report's causal map — then speaks about a cause the hypothesis never claimed.
# Zero is the healthy state. A sustained-nonzero rate means the model keeps
# reaching for an existing root rather than emitting its own (the mandate to
# anchor EVERY hypothesis pushing it toward the nearest available root) — a
# prompt-calibration signal, not a soundness alarm: the refusal already held
# the line, at the cost of a turn's anchoring.
hypothesis_root_adoption_refused_total = Counter(
    "faultmaven_hypothesis_root_adoption_refused_total",
    "A hypothesis's emitted root_node_ref was refused because the named chain "
    "root already belongs to a different hypothesis (fm#1091). One increment "
    "per refused attach; the hypothesis keeps its prior anchoring and the LLM "
    "is told to emit its own root.",
)

# fm#1091 backstop telemetry, the report-side twin of the counter above. The
# resolution summary's causal map was withheld because a node it would have
# drawn ✓ validated is the chain root of a REFUTED hypothesis — the two axes
# disagree about the cause, so the map is not drawn. Zero is the healthy state
# now that the attach-time guard holds the 1:1 chain↔hypothesis relation; a
# nonzero value means a contradiction reached a terminal report by some OTHER
# route and is worth tracing, not that the report was wrong (the valve is what
# kept it right).
causal_map_suppressed_contradiction_total = Counter(
    "faultmaven_causal_map_suppressed_contradiction_total",
    "A terminal report's causal map was suppressed because a node it would "
    "render as validated is rooted by a REFUTED hypothesis (fm#1091). One "
    "increment per suppressed render.",
)

# INV-37 outcome telemetry (closed-gate resolve-preservation). A pending
# CLOSE was about to terminally commit, but the case had become resolvable
# (assess_closure_readiness → SUGGEST_RESOLVE) since the close was proposed;
# the confirm-time guard pivoted it to a RESOLVED proposal instead of
# recording a resolvable case as closed-unresolved. One increment per
# confirm-time pivot. A non-zero value proves the proposal-time SUGGEST_RESOLVE
# pivot has a late-arriving gap that the terminal-boundary guard is catching;
# a rising trend means resolvable cases are routinely reaching the close
# handshake (worth investigating the proposal-time path), not that the guard
# is unsound.
close_pivoted_to_resolve_total = Counter(
    "faultmaven_close_pivoted_to_resolve_total",
    "A pending CLOSE was pivoted to a RESOLVED proposal at confirm time "
    "because the case qualified for resolution (§ closed-gate resolve-"
    "preservation / INV-37). One increment per confirm-time pivot.",
)

# Terminal-confirmation telemetry (#1748, the observable behind #723). A
# rule-fire and outcome pair, both counted by the investigation service after
# the turn's ONE commit (``turn_messages._emit_committed_turn``, #1882) from the
# committed turn records, so a turn that fails at that commit and is retried
# counts once.
# ``faultmaven_terminal_confirmation_total`` counts terminal transitions a
# user's confirmation executed at the engine's pending-transition gate,
# labelled by ``via`` and ``to_state`` (``resolved`` | ``closed``). ``via`` is
# how the user confirmed:
#   ``intent``            a click;
#   ``explicit_token``    typed text that is a BARE explicit token ("yes!");
#   ``weak_token``        a typed BARE weak token ("ok", "ok 👍", "ok :+1:") —
#                         #723's term.
# BARE means the whole reply is one consent token, with only trailing
# punctuation and positive emoji, Slack shortcodes (":+1:") or emoticons
# (":)") around it (``transition_consent.confirmation_token_class``). Nothing
# else executes a terminal transition (#1783, ruling (a)): a typed reply that
# says more is re-asked, so the former ``explicit_prefixed``, ``weak_prefixed``
# and ``typed_other`` channels no longer exist.
# ``faultmaven_terminal_followup_total`` counts the turn IMMEDIATELY after the
# confirming turn, by the same ``via`` and the case's state, when the user
# typed it: non-blank text, no effective intent, not one of the ack turn's own
# cards, and not a resubmission of the confirming message. The load-bearing
# signal is #723's comparison, bare against bare:
# the ``weak_token`` follow-up rate against the ``explicit_token`` one. A
# follow-up alone is not proof of a spurious close ("thanks" is one). Not
# counted: a confirmation whose turn fails or is cancelled anywhere between the
# engine's save that commits the transition and the service's final save, and
# the follow-up of a confirmation whose next turn was a click. Labels are
# bounded enums (``TerminalConfirmedVia``, ``CaseState``), never user text. The
# INV-37 pivot executes nothing and counts nothing.
_TERMINAL_CHANNELS = {
    "via": get_args(TerminalConfirmedVia),
    "to_state": (CaseState.RESOLVED.value, CaseState.CLOSED.value),
}

terminal_confirmation_total = Counter(
    "faultmaven_terminal_confirmation_total",
    "Terminal transitions executed on a user confirmation, by how the user "
    "confirmed (intent|explicit_token|weak_token) and the state reached "
    "(resolved|closed). *_token is a typed reply that is, as a whole, one "
    "consent token, with only trailing punctuation and positive emoji, Slack "
    ":shortcode: emoji or emoticons around it.",
    ["via", "to_state"],
    label_values=_TERMINAL_CHANNELS,
)

terminal_followup_total = Counter(
    "faultmaven_terminal_followup_total",
    "Typed user message on the turn immediately after a confirmed terminal "
    "transition, by how that transition was confirmed (intent|explicit_token|"
    "weak_token) and the case's state (resolved|closed).",
    ["via", "to_state"],
    label_values=_TERMINAL_CHANNELS,
)

# INV-43 resolution-offer telemetry. The RESOLVED handshake had exactly three
# openers — the LLM's ``proposed_transition``, the user's own request, and the
# DEFERRED-feasibility proposer — so a case carrying a resolution
# confirmation (``assess_resolution_readiness`` = READY)
# could sit in INVESTIGATING indefinitely whenever the model recorded the
# confirmation and omitted the transition the prompt tells it to co-emit. The
# engine now opens the handshake itself; this counter is what makes that
# opening visible, the way ``gate1`` is visible on the affordance counter.
#
# Healthy-system expectation: a LOW but non-zero rate. Every increment is a
# turn where prompt compliance alone would have stranded a resolution-ready
# case, so a RISING trend is a model-compliance signal (the co-emit rule in
# COMPLETION weakening), not a fault in this proposer. A sustained ZERO
# alongside non-zero resolutions means the model is co-emitting as instructed —
# the backstop is idle, which is the intended steady state.
engine_proposed_resolution_total = Counter(
    "faultmaven_engine_proposed_resolution_total",
    "The engine opened the RESOLVED handshake on a resolution-READY case that "
    "no other opener had proposed (INV-43). One increment per proposal; the "
    "user still confirms, so this never counts a committed transition.",
)

# DF-6 provider-floor telemetry (§5.2, INV-39). ``work_gate_passed`` is the
# documented "observability primitive for the per-provider gate-crossing
# metric": whether a configured provider gets real diagnostic work across the
# §5.2 work gate (>=2 hypotheses across >=2 categories with >=2 evidence). Until
# now it had no metric surface — only the status join and one DEBUG log field —
# so a mis-provisioned model that never crosses (the #656 shape:
# gemini-3.1-flash-lite spun 13 turns without crossing) produced no fleet
# signal. This counter is that signal: once per case (latched on
# ``InvestigationProgress.work_gate_crossed``), labeled by the CHAT provider
# driving the investigation. Compare its rate against per-provider case volume —
# a provider with sustained cases but near-zero crossings is at or below the
# provider floor. It is a provider-HEALTH fact (a mis-provisioning signal,
# surfaced beside the boot-time tool-calling capability gate in
# ``config/investigation_capability.py``), NOT a per-case verdict: a single
# honest UNRESOLVED case that never crosses is normal.
work_gate_crossed_total = Counter(
    "faultmaven_work_gate_crossed_total",
    "A case crossed the §5.2 work gate (>=2 hypotheses across >=2 categories "
    "with >=2 evidence items) for the first time, labeled by the CHAT provider "
    "(``provider``) driving the investigation (DF-6 provider floor / INV-39). "
    "One increment per case — latched, so subsequent turns and a later drop "
    "below the gate never re-count. A provider with sustained case volume but "
    "near-zero crossings is mis-provisioned; this is a provider-health fact, "
    "not a per-case verdict. (Accepted rollout residual: the latch is "
    "migration-free, so a case that had already crossed before this shipped "
    "counts its crossing on the next turn it is touched — attributed to that "
    "turn's provider, not the original one. Bounded to one count per case and "
    "self-clearing; read the metric as a trend, not to the turn.)",
    ["provider"],
    label_values={"provider": _PROVIDERS},
)


# INV-40 narration-truth coherence (#668, §7.9). Fires when a turn's finalized
# ``agent_response`` contains a completion phrase (the existing narrow
# ``_completion_phrases`` scan, INV-15) while the engine's state contradicts it
# — the case is not terminal AND no terminal transition executed this turn — so
# the engine appended a corrective notice below the LLM's prose. Before INV-40
# this over-claim polarity had no metric surface: the boolean died in the
# ``transition_compliance`` log field (DF-6 lesson — the over-claim polarity must
# be watched). Labeled by the CHAT provider driving the investigation so the
# picture composes with the INV-39 provider floor: a false "case resolved"
# narration is exactly the kind of failure a mis-provisioned / weak model emits
# under long context (the #668 incident: claude-haiku-4-5, 3/3). Healthy systems
# sit near zero; a sustained rate on one provider means that model keeps
# narrating resolution the engine refused — an elicitation/model-capability
# signal (the guard is holding; the append fired every time), not a soundness
# alarm. It never blocks a turn or mutates state; interpret against per-provider
# case volume, never to the individual turn.
narration_overclaim_total = Counter(
    "faultmaven_narration_overclaim_total",
    "A turn's finalized agent_response asserted an unqualified disposition claim "
    "(completion phrase) the engine's non-terminal state contradicted, so the "
    "engine appended a corrective notice (§7.9 / INV-40). One increment per turn, "
    "labeled by the CHAT provider (``provider``) driving the investigation. The "
    "guard is append-only — a nonzero rate means the model over-claims, not that "
    "a wrong disposition reached a terminal surface.",
    ["provider"],
    label_values={"provider": _PROVIDERS},
)

# The prose half of the outcome rule (#2811 S2c-3b). Every investigating prompt
# asks the model to state the problem confirmed, a root cause identified or a
# fix or a mitigation that worked only through the structured fields, and the
# engine states the record under the reply. This counts, per ``set``, the
# INVESTIGATING model turns whose prompt carried the rule (not the minimal
# fallback) and whose own ``agent_response`` still states an outcome in prose
# (``response_synthesis.OUTCOME_PROSE_SETS``): once per matching set per turn,
# a synthesized placeholder never. It never changes a reply. The sets count
# conditionals and copied engine clauses, so it is an upper bound, read on
# demand: INV-40 does not widen to these sets (#2811, ruled 2026-11-28). Its
# denominator is ``investigating_model_turns_total{reason="none"}``.
_OUTCOME_PROSE_SET_LABELS = (
    "root_cause",
    "fix",
    "problem",
    "problem_confirmed",
    "mitigation",
)
narration_outcome_prose_total = Counter(
    "faultmaven_narration_outcome_prose_total",
    "An INVESTIGATING model turn's own agent_response stated an outcome in "
    "prose, by phrase ``set`` (root_cause, fix, problem, problem_confirmed, "
    "mitigation) and CHAT ``provider``: one increment per matching set per "
    "turn; fallback-prompt turns, synthesized placeholders and negated "
    "phrases are not counted. An upper bound (conditionals and copied engine "
    "clauses count). Count only: the reply is unchanged (#2811).",
    ["provider", "set"],
    label_values={"provider": _PROVIDERS, "set": _OUTCOME_PROSE_SET_LABELS},
)

# The per-turn volume the provider-labelled lifecycle rates divide by (#2811
# S2c-3b): one increment per INVESTIGATING model turn whose reply is the
# model's own (not a synthesized placeholder), by CHAT ``provider`` and by
# why the minimal fallback prompt replaced the investigating template, which
# carries the outcome rule (#3411): ``none`` (it did not: the full prompt),
# ``starvation`` (the case did not fit the target), ``overflow`` (it exceeded
# the model's hard ceiling) or ``context_length`` (the provider refused it as
# too long and the turn was retried).
investigating_model_turns_total = Counter(
    "faultmaven_investigating_model_turns_total",
    "INVESTIGATING model turns whose reply is the model's own, by CHAT "
    "``provider`` and fallback ``reason`` (none | starvation | overflow | "
    "context_length; none = the full prompt). The per-turn denominator of "
    "narration_outcome_prose_total (reason=none) and of the per-provider "
    "lifecycle rates (#2811, #3411).",
    ["provider", "reason"],
    label_values={"provider": _PROVIDERS, "reason": FALLBACK_REASONS},
)

# How each turn's prompt fit its budget (#3411), on every turn whose prompt
# went through the allocator. ``squeezed`` is the turn's worst cut over its
# builds: ``budget`` (the target withheld part of a section, the one cause a
# larger target removes), ``cap`` (only a section's own cap cut it) or
# ``none``. ``context_builder/allocation.py`` holds the definition.
prompt_allocation_turns_total = Counter(
    "faultmaven_prompt_allocation_turns_total",
    "Turns whose prompt went through the allocator, by ``turn_band`` and "
    "``squeezed`` (none | cap | budget): the worst cut over the turn's "
    "builds (#3411).",
    ["turn_band", "squeezed"],
    label_values={"turn_band": TURN_BANDS, "squeezed": ("none", *CAUSES)},
)

prompt_section_squeezed_total = Counter(
    "faultmaven_prompt_section_squeezed_total",
    "Turns whose prompt squeezed ``section`` (allotted more than 8 tokens "
    "under its uncut size), by ``cause``: cap (its own cap) or budget (the "
    "target). Once per section per turn (#3411).",
    ["section", "cause"],
    label_values={"section": SECTIONS, "cause": CAUSES},
)

#: Around the default target (32,000) and the fallback cliff below it, then
#: the larger windows.
UNCUT_TOKEN_BUCKETS = [
    16_000, 20_000, 24_000, 26_000, 28_000, 29_000, 30_000, 31_000, 32_000,
    34_000, 36_000, 40_000, 48_000, 64_000, 128_000,
]  # fmt: skip

prompt_uncut_tokens = Histogram(
    "faultmaven_prompt_uncut_tokens",
    "A turn's prompt as assembled plus what the budget withheld from it, by "
    "``turn_band``: its size with no section cut for budget (#3411). Not a "
    "target that would admit it: evidence's bound is a share of the section "
    "budget.",
    labelnames=["turn_band"],
    buckets=UNCUT_TOKEN_BUCKETS,
    label_values={"turn_band": TURN_BANDS},
)


# INV-41 (#673 dual-authoring retirement gate, §7.7). #673 — retire the LLM
# free-text conclusion and derive it from the validated chain — is the design's
# recorded endpoint, GATED on "reliable chain-grounding". That gate was prose
# with no instrument. This metric makes it measurable: at each RESOLVED
# transition, which leg of ``_cause_identified`` licensed the resolution.
# Labels:
#   - ``chain`` — cause_state=IDENTIFIED (a validated chain root): healthy, NOT
#     backstop-reliant.
#   - ``rcc`` — the LLM free-text ``root_cause_conclusion`` backstop, with no
#     chain-validated root.
#   - ``working_conclusion`` — the engine working-conclusion proxy backstop.
#   - ``none`` — resolved with no identified cause (causal-absence alone).
# The **backstop-reliance rate** ``(rcc + working_conclusion) / all`` per
# provider is the #673 retirement gate: while it is materially non-zero at the
# INV-39 provider floor, retiring the free-text backstop would strand exactly
# those resolutions (a NO-COLLAPSE regression for the weakest supported
# provider). Fires ONCE per resolution (RESOLVED is terminal/one-way — no latch
# needed). Metric-only: it never changes engine behavior; it is the
# observability half of the #673 decision, as INV-39 is for the §5.2 floor.
# Read as a trend against per-provider resolution volume, never to the single
# case — one backstop-reliant resolution is normal; a SUSTAINED rate at the
# provider floor is the retirement blocker.
resolution_cause_leg_total = Counter(
    "faultmaven_resolution_cause_leg_total",
    "Which leg of cause-identification licensed a RESOLVED transition, labeled by "
    "CHAT ``provider`` and ``leg`` (chain | rcc | working_conclusion | none). The "
    "backstop-reliance rate (rcc+working_conclusion)/all per provider is the #673 "
    "dual-authoring retirement gate (INV-41); it must clear at the INV-39 provider "
    "floor before the free-text conclusion can be retired. One increment per "
    "resolution.",
    ["provider", "leg"],
    label_values={
        "provider": _PROVIDERS,
        # ``cause_identification_leg(case) or "none"``
        "leg": ("chain", "rcc", "working_conclusion", "none"),
    },
)


# Companion read to INV-41, on the supply side of the same question (§7.7). The
# conclusion the engine surfaces is the chain-derived mirror whenever a standing
# validated, uncontested root exists, so the per-turn recompute REPLACES an
# LLM-authored conclusion with it. This counts those replacements — and only
# those: a mirror refreshing another mirror, a first mint onto an absent
# conclusion, and a no-op turn all count nothing, so the number is exactly "how
# often did the chain take the conclusion over from the model's prose".
#
# Where resolution_cause_leg_total measures resolutions that had NOTHING but the
# free-text fallback, this measures investigations where the chain was strong
# enough to outrank it. High replacement rate + low backstop-reliance rate is the
# shape the free-text retirement is waiting for; a near-zero rate at sustained
# case volume means models are not grounding roots. Read as a trend against
# per-provider resolution volume, never to the single case. A flatline can also
# mean the precedence kill switch is off — check the flag before reading it as a
# grounding regression. Interpretation and PromQL:
# docs/operations/monitoring/lifecycle-metrics.md § INV-41.
rcc_precedence_inversion_total = Counter(
    "faultmaven_rcc_precedence_inversion_total",
    "The chain-derived conclusion mirror REPLACED an LLM-authored "
    "RootCauseConclusion because a standing validated, uncontested chain root "
    "outranks it (§7.7). One increment per replacement, labeled by the CHAT "
    "``provider``; mirror refreshes and first mints are not counted.",
    ["provider"],
    label_values={"provider": _PROVIDERS},
)


# A turn that hit a RECOVERABLE token failure and answered from the minimal
# fallback prompt instead of failing (#662, the NO-COLLAPSE guarantee). Labeled
# by ``reason`` (input_overflow | output_truncation | unclassified) because the
# recovery targets input overflow and serves truncation only incidentally — a
# rising truncation share is the signal to reach for the max_tokens escalation
# instead. One increment per degraded turn.
#
# Read as a RATE, never per case: an occasional degrade is the guarantee working.
# A sustained rate means turns are routinely too large for the window, which
# points at the prompt-sizing work (#610-#614), not at this recovery. Pairs with
# the ``prompt_context_error_recovered`` log line, which carries the case id.
_RECOVERY_REASONS = (
    RECOVERY_REASON_INPUT_OVERFLOW,
    RECOVERY_REASON_OUTPUT_TRUNCATION,
    RECOVERY_REASON_UNCLASSIFIED,
)

#: What the backstop did to a prompt short of the fallback (#3411): the
#: overflow arm re-assembled it within the hard ceiling (``trimmed``), or
#: the starvation arm cut the user's message in place (``message_gave_way``).
#: One increment per event; a turn can build its prompt more than once.
OVERFLOW_ACTIONS = ("trimmed", "message_gave_way")

prompt_overflow_actions_total = Counter(
    "faultmaven_prompt_overflow_actions_total",
    "Prompt builds the budget backstop changed short of the fallback, by "
    "``action``: trimmed (re-assembled within the model's hard ceiling) or "
    "message_gave_way (the user's message cut in place). Per event (#3411).",
    ["action"],
    label_values={"action": OVERFLOW_ACTIONS},
)

prompt_context_recovery_total = Counter(
    "faultmaven_prompt_context_recovery_total",
    "Turns that degraded to the minimal fallback prompt (tools dropped) after a "
    "recoverable context/token failure rather than failing the turn, labeled by "
    "``reason`` (input_overflow | output_truncation | unclassified).",
    ["reason"],
    label_values={"reason": _RECOVERY_REASONS},
)


# #2802: a tool-less INFERENCE call whose hidden reasoning took the whole output
# cap. ``reissued`` counts each re-issue without the intent; ``recovered`` the
# ones that answered; ``failed`` the ones that did not; ``unaffordable`` a
# starved call the turn budget could not re-issue. Read the starve rate as
# ``reissued + unaffordable`` against the single-shot turn rate.
INFERENCE_STARVED_OUTCOMES = ("reissued", "recovered", "failed", "unaffordable")

inference_starved_total = Counter(
    "faultmaven_inference_starved_total",
    "Tool-less INFERENCE calls whose reasoning took the whole output cap, by "
    "``outcome`` (reissued | recovered | failed | unaffordable).",
    ["outcome"],
    label_values={"outcome": INFERENCE_STARVED_OUTCOMES},
)


# #3625: whether the answer a gathering step hands over to was reasoned. The
# split exists to buy that reasoning, and a model can accept the setting and
# skip it, so it is counted per answer call: ``reasoned`` (the provider reported
# hidden-reasoning tokens), ``unreasoned`` (it reported zero), ``unreported``.
ANSWER_AFTER_GATHERING_OUTCOMES = ("reasoned", "unreasoned", "unreported")

answer_after_gathering_total = Counter(
    "faultmaven_answer_after_gathering_total",
    "Answer calls made after a tool-gathering step, by ``outcome`` "
    "(reasoned | unreasoned | unreported).",
    ["outcome"],
    label_values={"outcome": ANSWER_AFTER_GATHERING_OUTCOMES},
)


# #1096 trust-grant observability. Since a conjunction is no longer a MECE
# contest (§7.1.2), an ``and_group`` the model emits over two ALREADY-VALIDATED
# rivals dissolves an arbitration hold: identification is granted, the
# conjunction is published, and the resolution confirm-stamp unblocks. That is
# the intended mechanism — the model authors causal structure everywhere else,
# and demanding M7 proof before honoring the grouping would recreate the
# deadlock the fix removes — but a stuck contest is exactly the state a model
# has an incentive to escape, and the merge is MONOTONE, so there is no
# take-back and no later turn at which the grant is re-examined.
#
# This counts the suspicious SEQUENCE specifically: the grouping arrived AFTER
# both members were validated, rather than being emitted with the causes. A
# conjunction modeled up front (the shape the prompt asks for) never increments
# it. Non-zero is not proof of a hallucinated group — a genuine late
# recognition looks identical from here — it is the population to audit.
causal_and_set_late_grouping_total = Counter(
    "faultmaven_causal_and_set_late_grouping_total",
    "An ``and_group`` was added to an EXISTING edge and thereby joined two or "
    "more already-VALIDATED causes of one effect (#1096) — the sequence that "
    "can dissolve a standing MECE hold. One increment per completed AND-set.",
)

# The refusal twin of the above: a re-emission tried to move an edge to a
# DIFFERENT group or clear its group, and was dropped (the merge is monotone).
# The model then reasons over a graph shape it does not have, so the refusal
# must leave a witness even though it never reaches the transcript
# (``ingest_emitted_chain`` is pure and takes no metadata channel).
causal_and_group_regroup_refused_total = Counter(
    "faultmaven_causal_and_group_regroup_refused_total",
    "A re-emitted edge tried to change or clear a standing ``and_group`` and "
    "was refused (#1096; the grouping merge is monotone), labeled by "
    "``attempt`` (regroup | ungroup).",
    ["attempt"],
    label_values={"attempt": ("regroup", "ungroup")},
)

# Summary-generation reliability (#791). Every AUTOMATIC terminal-summary
# attempt (``TerminalTurnHandler.auto_generate_report``) increments exactly one
# ``outcome`` series. A failure writes no ``reports`` row, so this cannot be a
# projection of durable state; it is an event counter. ``generated`` = a report
# with content came back; ``empty`` = generation returned no report or empty
# content; ``failed`` = it raised; ``skipped`` = the CLOSED substance gate
# declined, counted whether or not a report service is configured. Not
# counted: a generation never attempted because no report service is
# configured, an unexpected case state, and regeneration or API-triggered
# summaries. Labels are bounded literals, never user text.
terminal_summary_total = Counter(
    "faultmaven_terminal_summary_total",
    "Automatic terminal-summary attempts by summary_type "
    "(resolution_summary|closure_summary) and outcome "
    "(generated|empty|failed|skipped).",
    ["summary_type", "outcome"],
    label_values={
        "summary_type": ("resolution_summary", "closure_summary"),
        "outcome": ("generated", "empty", "failed", "skipped"),
    },
)

# The case outcome record (#2615 stage S1). A verdict the rules call final is
# carried in ``progress.outcome`` and never re-derived; a fresh derivation that
# disagrees with it is a disagreement, counted here by the record's field once,
# when a saved record first carries it (#2689: after the save commits; the
# record keeps the turn it was first read), and the carried verdict stands.
# The window deciders read the carried verdicts (#3046 S3a-2), so an
# ``attempts.window`` disagreement is the fresh read the record overrides.
# The in-cycle deciders derive fresh by design, the record's declared sources
# (#3053 S3d-3), so a ``narration.<code>`` count is a decision the record
# disagrees with: in the four ruled cases it is expected, and outside them it
# is worth reading.
# ``attempts.window.disconfirmation`` is no disagreement: a FAILED window
# that took a later disconfirmation pair, once (#2728). Labelled by field
# only: never a case, user or tenant.
_OUTCOME_RECORD_FIELDS = (
    "attempts.window",
    "attempts.window.disconfirmation",
    "attempts.accepted_in_turn",
    "resolution.confirmed_row_ids",
    "closure",
    # The narration step (#2636): a decision whose resolution reason, closure
    # verdict, problem status or identified cause the stored record does not
    # state, counted after the turn commits, on each narration of it, by code
    # (``DECIDED_FROM``, ``turn_narration._conflicts``).
    *sorted({f"narration.{code}" for code, _composer in DECIDED_FROM}),
)

case_outcome_conflicts_total = Counter(
    "faultmaven_case_outcome_conflicts_total",
    "A carried final verdict in the case outcome record disagreed with a "
    "fresh derivation (#2615), or a FAILED window took a later "
    "disconfirmation pair, an addition (#2728), counted once when a saved "
    "record first carries it (#2689); or a decision narrated after the "
    "cycle's stored record disagreed with it (#2636), counted after the turn "
    "commits. Labelled by the record field "
    "(attempts.window|attempts.window.disconfirmation|"
    "attempts.accepted_in_turn|resolution.confirmed_row_ids|closure) or the "
    "narrated code (narration.<code>, each code a decision is compared to the "
    "record by).",
    labelnames=["field"],
    label_values={"field": _OUTCOME_RECORD_FIELDS},
)

# A write of the record that raised. No decider reads the record in this stage,
# so the write never fails the turn or the transition it rides on; the failure
# is logged with its traceback and counted here, by write point: the cycle,
# a replay, the two terminal transitions, and the saves that fold it (#2811:
# a turn's commit, the case service's write, the metadata write, creation).
# "narration" is no write: the <fix_verification> block, or the
# <evidence_needs> block's re-verification checklist, was omitted because the
# shared fold, a fresh read, the identity, a text read or a render raised,
# counted once per prompt assembly (#2811 S2b-1a, S2b-1b-ii); or a reply's
# fold raised, counted once per call (S2b-2b). "read" is no write either: a
# case read (the API's and the UI adapter's milestones) met a case with no
# record, counted once per read (#2615 S4a), or a report met no terminal one,
# or a declined close's record older than shape 6 (#3140 S4b-1).
case_outcome_write_failures_total = Counter(
    "faultmaven_case_outcome_write_failures_total",
    "A case outcome record write raised and was skipped (#2615), by write "
    "point (cycle|replay|pre_chain|resolved|closed|commit|write|metadata|"
    "create; pre_chain is an investigation apply's mint before its chain "
    "emission, #3046 S3a-2); or, "
    "as narration, the prompt's fix-verification block or its evidence-needs "
    "re-verification checklist was omitted because the shared fold, a fresh "
    "read, the identity, a text read or a render raised, counted once per "
    "prompt assembly, or a reply's record fold raised, counted once per call "
    "(#2811); or, as read, a case read met a case with no record, or a "
    "report no terminal record, counted once per read (#2615 S4a, #3140).",
    labelnames=["at"],
    label_values={
        "at": (
            "cycle",
            "replay",
            "pre_chain",
            "resolved",
            "closed",
            "commit",
            "write",
            "metadata",
            "create",
            "narration",
            "read",
        )
    },
)
