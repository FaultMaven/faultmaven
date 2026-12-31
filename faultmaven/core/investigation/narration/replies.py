"""The resolve confirmation's facts and the closed reply's status line,
rendered from the record (#2811 S2b-2b).

Whether a cause is identified, the resolution's record lines and the
closure's reason and mitigation line are the record's
(``cause.identification_leg``, ``resolution.statement``, ``closure``,
``mitigation``), and so
are the attempts the closed reply and the confirming solution name
(``attempts``, #2811 S2c-1). The texts the confirmation names besides are the
case's own content, read through one typed accessor, ``ResolutionContent``
(rulings of 2026-11-20 and 2026-11-21): the conclusion's root-cause text, the
most recent solution's text and whether the case holds evidence or commands.
Pin 2 exempts it permanently, with its field set asserted; it holds no
outcome fact and is not a census row. The confirming attempt's description is
read by its id (``content_by_id``). The case-level adapters stay in
``milestone_engine.terminal_replies``.
"""

from dataclasses import dataclass
from typing import Callable, Mapping, Optional, Sequence

from faultmaven.core.investigation.cause_identification import (
    CauseClaim,
    cause_claim,
    qualified_cause,
)
from faultmaven.modules.case.contracts import (
    AttemptOutcome,
    CaseOutcome,
    CaseState,
    ClosureReason,
    FixWindowState,
    ProblemOutcome,
    ProblemStatus,
    closure_reason_table,
)

from .fix_verification import Content
from .offers import mitigation_line, mitigation_sentence

#: The root line of a confirmation with no cause-identification leg (#1906
#: D5.1): no conclusion is named as the root cause.
NO_ROOT_ON_RECORD = "no root cause on record"


@dataclass(frozen=True)
class ResolutionContent:
    """The case content the resolve confirmation names, never an outcome fact
    (ruling of 2026-11-21, S2b-2b (a)): the root-cause text
    (``_get_root_cause_summary``), the most recent solution's text
    (``_get_solution_summary``, ``solutions[-1]``; the confirmation names
    the confirming attempt instead when the record holds one), and whether
    the case holds evidence, and commands or implementation steps on a
    solution; and the root-cause conclusion's own text, unclipped, which the
    model's closure proposal names (``offers.record_params``, #3053 S3d-3);
    and the likely cause's text, held only while the case's own leg is a
    likelihood (``likely_cause_text``, #3668).
    """

    root_cause: str
    solution: str
    has_evidence: bool
    has_commands: bool
    conclusion: Optional[str] = None
    likely: Optional[str] = None


def confirmation_params(
    outcome: CaseOutcome,
    content: ResolutionContent,
    text: Callable[[str], Optional[Content]],
) -> dict:
    """The facts the resolve confirmation states (``offers.
    confirmation_message``), from the record: whether a cause is identified
    (``cause.identification_leg``), the record lines
    (``resolution.statement``) and, when the record holds a confirming
    attempt, that attempt as the solution (``confirming_solution``)."""
    params = confirmation_params_of(
        outcome.cause.identification_leg, outcome.resolution.statement, content
    )
    solution = confirming_solution(outcome.attempts, text)
    if solution is not None:
        params["solution"] = solution
    return params


def confirming_attempt(
    attempts: Sequence[AttemptOutcome],
) -> Optional[AttemptOutcome]:
    """The attempt whose window confirms: the observed window with the
    greatest ``fix_turn``, SUCCEEDED, and the one attempt at that turn. None
    with no dated observed window (window 0 has no attempt to name), when
    that window is not SUCCEEDED, or when several attempts share it."""
    dated = [
        a
        for a in attempts
        if a.window is not None and a.window.observed and a.window.fix_turn is not None
    ]
    if not dated:
        return None
    latest = max(a.window.fix_turn for a in dated)
    at = [a for a in dated if a.window.fix_turn == latest]
    if len(at) != 1 or at[0].window.state != FixWindowState.SUCCEEDED:
        return None
    return at[0]


def confirming_solution(
    attempts: Sequence[AttemptOutcome], text: Callable[[str], Optional[Content]]
) -> Optional[str]:
    """The confirming attempt (``confirming_attempt``) as the confirmation
    names it: its description, read by its id and clipped at 200 characters,
    and the turn it was carried out when the record holds it (the user's
    earlier report, else its acceptance, #3039 R2). None with no confirming
    attempt or no description."""
    attempt = confirming_attempt(attempts)
    content = text(attempt.action_id) if attempt is not None else None
    if content is None or not content.text:
        return None
    description = content.text
    if len(description) > 200:
        description = description[:200] + "..."
    if attempt.accepted_in_turn is None:
        return description
    return f"{description} (carried out turn {carried_out_turn(attempt)})"


def carried_out_turn(attempt: AttemptOutcome) -> Optional[int]:
    """When the attempt's fix was carried out: the user's earlier report of it
    (``reported_in_turn``), else its acceptance (#3039 R2)."""
    return attempt.reported_in_turn or attempt.accepted_in_turn


def confirmation_params_of(
    leg: Optional[str], record_lines: str, content: ResolutionContent
) -> dict:
    """``confirmation_params`` from the two facts themselves: with no
    cause-identification leg, no conclusion is named as the root cause, and a
    likely one is named as not established (``cause_claim``, #3668). It
    never asks how the fix was verified (#2428)."""
    claim = cause_claim(leg)
    if claim is CauseClaim.IDENTIFIED:
        root = content.root_cause
    elif claim is CauseClaim.LIKELY and content.likely:
        root = qualified_cause(claim, content.likely)
    else:
        root = NO_ROOT_ON_RECORD
    return {
        "root": root,
        "solution": content.solution,
        "record_lines": record_lines,
        # Enrichment that improves the docs but does not block resolution.
        "no_evidence": not content.has_evidence,
        "no_commands": not content.has_commands,
        # The identification decided on, for the narration's conflict count.
        "identification_leg": leg,
    }


#: The status line a confirmed close opens its reply with, one per reason, so
#: a reader can tell at a glance what was recorded. Each speaks to no
#: particular reader: the published closure statement is the same text
#: (#3140 S4c-2a, ruled copy C1 and C3).
_CLOSED_REPLIES: Mapping[ClosureReason, str] = closure_reason_table(
    {
        ClosureReason.INQUIRY_ONLY: "Case closed without investigation.",
        ClosureReason.CLOSED_FALSE_ALARM: (
            "Case closed as a false alarm — the reported problem was not "
            "present. The evidence is recorded in the case."
        ),
        ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE: (
            "Case closed — insufficient evidence to ground a cause. "
            "Residual candidates and the missing data are recorded in the "
            "case."
        ),
        ClosureReason.CLOSED_RESTATEMENT_HELD: (
            "Case closed — a cause was supported by the evidence but never "
            "stated distinctly from the problem. The candidates and what the "
            "cause still needs are recorded in the case."
        ),
        ClosureReason.RESOLUTION_DECLINED: (
            "Case closed — the fix was confirmed to work; the case was not "
            "marked resolved."
        ),
        # The record-free fallback, and the line when a fix carried out was
        # seen failing: else the record says whether the fix was carried out
        # (``closed_line``).
        ClosureReason.SOLUTION_DEFERRED: (
            "Case closed — cause identified and a fix is on record."
        ),
        ClosureReason.CLOSED_RCA_INFEASIBLE: (
            "Case closed — the root cause is not reachable for this problem."
        ),
        # The record-free fallback: a mitigation_sufficient case states its
        # record instead (``terminal_status_line``).
        ClosureReason.MITIGATION_SUFFICIENT: (
            "Case closed — a mitigation was applied; root-cause analysis was "
            "deferred."
        ),
    }
)

#: ``solution_deferred``'s line on a record whose cause is a likelihood.
_DEFERRED_ON_LIKELY = (
    "Case closed — a likely cause, not established, and a fix for it are on record."
)

#: The reasons whose reply is followed by the mitigation's record when the
#: case has one (#2100, C5). ``mitigation_sufficient`` states it in place of
#: its own line; the others omit it: no record can exist before the
#: investigation, a false alarm's problem was not present, and a declined
#: resolution's fix was confirmed.
_MITIGATION_LINE_FOLLOWS = frozenset(
    {
        ClosureReason.CLOSED_RCA_INFEASIBLE,
        ClosureReason.SOLUTION_DEFERRED,
        ClosureReason.CLOSED_RESTATEMENT_HELD,
        ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE,
    }
)


def _turn_clause(attempts: Sequence[AttemptOutcome]) -> str:
    """ " (turn {t})" for the greatest turn the attempts were carried out in
    (``carried_out_turn``), or nothing when the record holds none."""
    turns = [carried_out_turn(a) for a in attempts if a.accepted_in_turn is not None]
    return f" (turn {max(turns)})" if turns else ""


def _reported_or(
    reported: Sequence[int], otherwise: str, cause: str = "the identified cause"
) -> str:
    """What the user reported carrying out that registered as no fix of
    ``cause`` (INV-49), else ``otherwise``."""
    if not reported:
        return otherwise
    return (
        f"The user reported carrying out a proposed action (turn "
        f"{max(reported)}); it was not registered as a fix of {cause}."
    )


def _unconfirmed_claim(
    reason: Optional[ClosureReason],
    leg: Optional[str],
    attempts: Sequence[AttemptOutcome],
) -> CauseClaim:
    """What a ``closed_insufficient_evidence`` close with no SUCCEEDED fix
    window may say of its cause; NONE for every other close."""
    if reason != ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE or any(
        a.window is not None and a.window.state == FixWindowState.SUCCEEDED
        for a in attempts
    ):
        return CauseClaim.NONE
    return cause_claim(leg)


def identified_unconfirmed(
    reason: Optional[ClosureReason],
    leg: Optional[str],
    attempts: Sequence[AttemptOutcome],
) -> bool:
    """#2419's shape: a ``closed_insufficient_evidence`` close whose record
    identifies a cause (``cause_claim``: never on a likelihood, #3668) and
    holds no SUCCEEDED fix window. The closed reply and the closure summary
    say the cause was identified."""
    return _unconfirmed_claim(reason, leg, attempts) is CauseClaim.IDENTIFIED


#: The record shape from which a record holds ``ProblemOutcome.gone_run_turns``
#: (#3382): fixed, so a later shape raise keeps the dating.
_GONE_RUN_SHAPE = 10


@dataclass(frozen=True)
class ChangedThenGone:
    """``changed_then_gone``'s turns: the change reported, the first check of
    the trailing gone run, and the last check, when a later check found the
    problem gone too (else None)."""

    reported: int
    gone: int
    through: Optional[int] = None


def changed_then_gone(
    reason: Optional[ClosureReason], record: CaseOutcome
) -> Optional[ChangedThenGone]:
    """#3382's shape: a ``closed_insufficient_evidence`` close with no cause
    identified (a likely one is not, #3668), after a change the user reported
    carrying out, whose problem's last observation since shows it gone and
    nothing at that turn shows it present. The gone check is the first of the trailing run of
    gone observations (``gone_run_turns``), which any symptom reading ends;
    the shape does not hold when that run is empty. The report is the latest
    at or before that check, else the latest at or before the last
    observation, which the sentence then states as after the check. A
    record older than that field dates the check by the last observation.
    None when the shape does not hold. The closed reply and the closure
    summary state these facts and that no root cause was established, in
    place of the reason's generic line."""
    problem: Optional[ProblemOutcome] = record.problem
    reported = record.reported_change_turns
    if (
        reason != ClosureReason.CLOSED_INSUFFICIENT_EVIDENCE
        or cause_claim(record.cause.identification_leg) is CauseClaim.IDENTIFIED
        or not reported
        or problem is None
        # "Checked gone" presumes a problem the record established.
        or problem.status != ProblemStatus.VERIFIED
    ):
        return None
    turn = problem.last_observed_turn
    if (
        turn is None
        or not problem.last_observed_gone_row_id
        or problem.last_observed_present_row_id
    ):
        return None
    before = [t for t in reported if t <= turn]
    if not before:
        return None
    if record.shape < _GONE_RUN_SHAPE:
        return ChangedThenGone(max(before), turn)
    if not problem.gone_run_turns:
        return None
    gone = problem.gone_run_turns[0]
    report = max((t for t in before if t <= gone), default=max(before))
    return ChangedThenGone(report, gone, turn if turn > gone else None)


def changed_then_gone_text(turns: ChangedThenGone) -> str:
    """The shape's one sentence (``changed_then_gone``): the closing line's
    and the closure summary's. It states the recorded facts and claims no
    causation: the record knows an action was reported carried out, not
    that it was a fix or that it made the problem go. Where the check falls
    against the report is stated when it is not after it: before it, or in
    its turn, whose order the record does not hold."""
    if turns.gone < turns.reported:
        where = ", before that report,"
    elif turns.gone == turns.reported:
        where = ", the turn of that report" + ("," if turns.through else "")
    else:
        where = ""
    since = (
        ""
        if turns.through is None
        else f" and at every check since, through turn {turns.through}"
    )
    return (
        f"The user reported carrying out an action at turn {turns.reported}, "
        f"and the problem was checked gone at turn {turns.gone}{where}{since}; "
        "no root cause was established."
    )


def closed_line(
    reason: ClosureReason,
    leg: Optional[str],
    attempts: Sequence[AttemptOutcome],
    reported: Sequence[int] = (),
    gone: Optional[ChangedThenGone] = None,
) -> str:
    """The closure reason's line, composed from the record where the reason
    alone says more than it holds (#2419, #2421). An accepted attempt has an
    ``action_id``; a carried-out fix is one whose kind is not an
    interception (an unkinded attempt reads as a remediation). A
    ``closed_insufficient_evidence`` close with an identification leg and no
    SUCCEEDED window says the cause was identified, or on a likelihood that a
    likely one was not established (``cause_claim``, #3668), and what was
    carried out; ``solution_deferred`` says whether its fix was carried out,
    or only its first sentence when a carried-out fix's window FAILED: the
    record holds accepted attempts alone, so it cannot tell a failed fix from
    the deferred one. Every other shape is the reason's line (``_CLOSED_REPLIES``).

    ``reported``: the turns of changes the user reported carrying out that
    registered as no fix (``ProposedAction.reported_done_in_turn``, INV-49).
    Where the line would say nothing was carried out, it says that instead
    (#3039). With none, it says nothing was recorded carried out: the record
    holds only the reports a turn bound, so it states no absence (#3382).

    ``gone``: ``changed_then_gone``'s turns; with them the close states the
    change and the problem gone after it, and that the cause was not
    established (#3382)."""
    if gone is not None:
        return f"Case closed — not resolved. {changed_then_gone_text(gone)}"
    accepted = [a for a in attempts if a.action_id is not None]
    fixes = [a for a in accepted if a.kind != "interception"]
    likely = cause_claim(leg) is CauseClaim.LIKELY
    cause = "the likely cause" if likely else "the identified cause"
    if reason == ClosureReason.SOLUTION_DEFERRED:
        # Derived on an identified cause alone (#3668): a likely one is on a
        # record written before.
        line = _DEFERRED_ON_LIKELY if likely else _CLOSED_REPLIES[reason]
        if any(
            f.window is not None and f.window.state == FixWindowState.FAILED
            for f in fixes
        ):
            return line
        done = (
            f"It was carried out{_turn_clause(fixes)}."
            if fixes
            else _reported_or(
                reported, "It was not recorded as carried out in the case.", cause
            )
        )
        return f"{line} {done}"
    claim = _unconfirmed_claim(reason, leg, attempts)
    if claim is not CauseClaim.NONE:
        if not accepted:
            done = _reported_or(
                reported, "No fix was recorded as carried out in the case.", cause
            )
        elif not fixes:
            done = f"Only a workaround was carried out{_turn_clause(accepted)}."
        else:
            done = f"A fix was carried out{_turn_clause(fixes)}; it was not confirmed."
        found = (
            "a root cause was identified"
            if claim is CauseClaim.IDENTIFIED
            else "a likely cause is on record but was not established"
        )
        return f"Case closed — {found}; no fix of it was confirmed. {done}"
    return _CLOSED_REPLIES[reason]


def terminal_status_line(
    state: CaseState,
    reason: Optional[ClosureReason],
    line: Optional[str],
    *,
    leg: Optional[str],
    attempts: Sequence[AttemptOutcome],
    reported: Sequence[int] = (),
    gone: Optional[ChangedThenGone] = None,
) -> str:
    """The status line after a transition is confirmed: "Case resolved.", or
    the closure reason's line (``closed_line``, from the record's
    identification leg and attempts; a CLOSED case always carries a reason).
    What it says about a mitigation is the record's ``line``
    (``mitigation_line``, #2100): it replaces the ``mitigation_sufficient``
    line and follows the reasons in ``_MITIGATION_LINE_FOLLOWS``."""
    if state == CaseState.RESOLVED:
        return "Case resolved."
    if line is None or not (
        reason == ClosureReason.MITIGATION_SUFFICIENT
        or reason in _MITIGATION_LINE_FOLLOWS
    ):
        return closed_line(reason, leg, attempts, reported, gone)
    if reason == ClosureReason.MITIGATION_SUFFICIENT:
        return f"Case closed — {line}; root-cause analysis was deferred."
    return f"{closed_line(reason, leg, attempts, reported, gone)} {mitigation_sentence(line)}"


def closure_statement(record: CaseOutcome) -> Optional[str]:
    """A closed case's closing line, composed from its record alone (#3140
    S4c-2a): ``terminal_status_line`` over the closure's reason, the cause's
    identification leg, the attempts, ``reported_change_turns`` and the
    mitigation's line (``mitigation_line``). The chat's closing line and the
    API's ``outcome.closure.statement`` are this one text. None when the
    record holds no closure reason."""
    reason = record.closure.reason
    if reason is None:
        return None
    return terminal_status_line(
        CaseState.CLOSED,
        reason,
        mitigation_line(record.mitigation),
        leg=record.cause.identification_leg,
        attempts=record.attempts,
        reported=record.reported_change_turns,
        gone=changed_then_gone(reason, record),
    )
