"""A standing journal fact is cut by no other section (#3413).

A ``blocker`` (a check that cannot run here, a refusal) and a ``user_context``
entry (what the user said of their constraints, holds and answers) are the
only record of what they state. They render as ``<standing_facts>``, a
reserved section bounded by the journal cap alone; the narrative journal has
what they leave of it. No gate holds or drops one: a standing entry naming a
hypothesis is written live while cause work is staged, and stands without the
reference when the hypothesis does not. The fallback digest keeps them first.
No live LLM.
"""

from __future__ import annotations

import re

import pytest

from faultmaven.core.investigation.milestone_engine.statement_revision import (
    confirm_revision,
)
from faultmaven.core.investigation.problem_status import decline_revision
from faultmaven.core.investigation.prompts.context_builder import assembly
from faultmaven.core.investigation.prompts.context_builder.assembly import (
    _JOURNAL_DROPPED,
    _journal_cap,
    build_investigation_context,
    standing_facts_block,
)
from faultmaven.core.investigation.prompts.context_builder.budget import TokenBudget
from faultmaven.core.investigation.prompts.templates.assembly import (
    get_prompt_for_case,
)
from faultmaven.core.investigation.prompts.templates.fallback import (
    _fallback_journal_digest,
)
from faultmaven.core.investigation.prompts.templates.tool_text import NO_TOOLS
from faultmaven.core.investigation.schemas import JournalEntryOutput
from faultmaven.modules.case.contracts import (
    AnswerVia,
    CaseState,
    Hypothesis,
    HypothesisCategory,
    HypothesisGenerationMode,
    ProblemStatus,
)
from faultmaven.modules.case.domain.models.documentation import JournalEntry
from tests.case_builders import investigating_case
from tests.unit.core.investigation import (
    test_problem_statement_revision_and_false_alarm as revision,
)

pytestmark = pytest.mark.unit

#: #3332's shape, measured on a stored case: written at turn 28, cut at 30.
REFUSAL = (
    "User cannot obtain acme-dns service/application logs or its Dec 5-6 "
    "deployment/configuration history; do not repeat those requests."
)
CHANGE_ANSWER = "Asked what changed since it last worked: nothing; last good 09:00."
HOLD = "User is holding off on changing chronyd enablement until persistence is set."
BLOCKER = "jcmd is not installed on the app hosts; heap dumps cannot be taken there."


def _long_case(current_turn: int = 30):
    """A journal past the cap: four standing entries among 60 findings."""
    case = investigating_case(
        statement="checkout 500s",
        problem_status=ProblemStatus.VERIFIED,
        current_turn=current_turn,
    )
    j = case.investigation_journal
    j.append(JournalEntry(turn=1, entry_type="user_context", content=CHANGE_ANSWER))
    j.append(
        JournalEntry(
            turn=5, entry_type="blocker", content=BLOCKER, hypothesis_id="hyp_x"
        )
    )
    j.append(JournalEntry(turn=9, entry_type="user_context", content=HOLD))
    for t in range(2, 62):
        j.append(
            JournalEntry(
                turn=min(t, current_turn),
                entry_type="finding",
                content=f"finding {t}: pool saturation on host-{t} at the gateway "
                "tier, retries climbing steadily across the window",
            )
        )
    j.append(JournalEntry(turn=28, entry_type="user_context", content=REFUSAL))
    return case


STANDING = (CHANGE_ANSWER, BLOCKER, HOLD, REFUSAL)


def _ctx(case, max_tokens=None):
    return build_investigation_context(
        case, "status", max_tokens=max_tokens, given_tools=NO_TOOLS
    )


def _facts_rendered(ctx) -> set[str]:
    shown = ctx["standing_facts"] + ctx["investigation_journal"]
    return {fact for fact in STANDING if fact in shown}


def test_every_standing_fact_renders_when_the_journal_is_cut():
    """The property: the journal is past its cap and cut, and every standing
    fact still renders, from its own section, within the one cap."""
    ctx = _ctx(_long_case())

    assert re.search(
        r"\[\.\.\. \d+ entries omitted \.\.\.\]", ctx["investigation_journal"]
    ), "premise: the narrative journal is cut"
    assert all(fact in ctx["standing_facts"] for fact in STANDING)
    assert not any(fact in ctx["investigation_journal"] for fact in STANDING)
    count = TokenBudget(10**6).count
    assert (
        count(ctx["standing_facts"]) + count(ctx["investigation_journal"])
        <= _journal_cap()
    )


def test_positive_control_without_the_partition_a_fact_is_cut(monkeypatch):
    """Remove the typed home and the same journal loses a standing fact: the
    property above is not vacuous."""
    monkeypatch.setattr(assembly, "STANDING_JOURNAL_TYPES", frozenset())

    ctx = _ctx(_long_case())

    assert ctx["standing_facts"] == ""
    assert _facts_rendered(ctx) != set(STANDING)
    assert REFUSAL not in ctx["investigation_journal"]


@pytest.mark.parametrize("max_tokens", [1000, 4000, 32000])
def test_no_budget_cuts_a_standing_fact(max_tokens):
    """The section is reserved: whatever the budget leaves the journal, the
    standing facts render whole."""
    ctx = _ctx(_long_case(), max_tokens=max_tokens)

    assert all(fact in ctx["standing_facts"] for fact in STANDING)


def test_the_smallest_budget_cuts_the_narrative_journal_alone():
    """Premise for the parametrized test: at its smallest budget the
    allocator does cut the variable journal, so reserving is what kept the
    standing facts."""
    ctx = _ctx(_long_case(), max_tokens=1000)
    whole = _ctx(_long_case())

    assert len(ctx["investigation_journal"]) < len(whole["investigation_journal"])
    assert ctx["standing_facts"] == whole["standing_facts"]


def test_standing_facts_past_the_cap_keep_the_newest_whole():
    """Bounded by the cap alone: past it, whole entries, newest first, under
    the journal's omission marker; the narrative journal has what is left of
    the same cap."""
    case = investigating_case(problem_status=ProblemStatus.VERIFIED, current_turn=90)
    for t in range(1, 81):
        case.investigation_journal.append(
            JournalEntry(
                turn=t,
                entry_type="blocker",
                content=f"User cannot obtain the audit trail for change CHG-{t:04d} "
                "on the billing hosts; do not ask for it again.",
            )
        )
    case.investigation_journal.append(
        JournalEntry(turn=85, entry_type="finding", content="pool capped at 5")
    )

    ctx = _ctx(case)
    standing = ctx["standing_facts"]
    count = TokenBudget(10**6).count

    assert count(standing) <= _journal_cap()
    assert re.match(
        r"<standing_facts>\n\[\.\.\. \d+ entries omitted \.\.\.\]", standing
    )
    assert "CHG-0080" in standing and "CHG-0001" not in standing
    # The narrative journal has what is left, inside its element: a fragment
    # under its opening tag, or the drop marker (charged to the margin).
    journal = ctx["investigation_journal"]
    assert journal.startswith("<investigation_journal>\n")
    assert journal == _JOURNAL_DROPPED or (
        count(standing) + count(journal) <= _journal_cap()
    )


def test_standing_facts_none_of_which_fits_render_the_marker():
    """A cut section never reads as an absent one: the change question's rule
    treats an absent <standing_facts> as grounds to ask."""
    journal = [JournalEntry(turn=1, entry_type="blocker", content="x " * 99)]

    rendered = standing_facts_block(journal, 5, TokenBudget(10**6))

    assert rendered == (
        "<standing_facts>\n[... 1 entries omitted ...]\n</standing_facts>"
    )


def test_a_case_outside_investigating_reserves_no_standing_facts():
    """Only the investigating template renders the section, so no other state
    spends the reserve on it."""
    case = _long_case()
    object.__setattr__(case, "state", CaseState.CLOSED)

    assert _ctx(case)["standing_facts"] == ""


def test_the_refusal_survives_the_turn_it_was_cut_on():
    """#3332's shape on a refusal: the turn-28 entry, at turn 30, renders in
    the assembled prompt's standing facts."""
    prompt = get_prompt_for_case(_long_case(30), "status", given_tools=NO_TOOLS)

    m = re.search(r"<standing_facts>\n(.*?)</standing_facts>", prompt, re.S)
    assert m and REFUSAL in m.group(1)


def test_the_fallback_digest_keeps_standing_entries_first():
    """The fallback's 12 entries are taken in keep order: standing ones lead,
    however many newer findings there are."""
    digest = _fallback_journal_digest(_long_case(), entry_chars=200)

    assert all(fact in digest for fact in STANDING)
    assert len(digest.splitlines()) == 12


# ---------------------------------------------------------------------------
# The writer: no gate holds or drops a standing entry
# ---------------------------------------------------------------------------

STAGED_BLOCKER = "the user has no shell on the database host"
STAGED_FINDING = "the pool is capped at 5"


async def _staged():
    """A revision turn (4) whose blocker and finding both name a hypothesis on
    the case."""
    engine, case = revision._engine(), revision._case()
    standing = Hypothesis(
        statement="the pool is too small",
        category=HypothesisCategory.CONFIG,
        generated_at_turn=3,
        generation_mode=HypothesisGenerationMode.OPPORTUNISTIC,
        rationale="pool errors",
    )
    case.hypotheses[standing.hypothesis_id] = standing
    dsu = revision._revision_turn_with_cause_work()
    dsu.journal_entries = [
        JournalEntryOutput(
            entry_type="blocker",
            content=STAGED_BLOCKER,
            hypothesis_id=standing.hypothesis_id,
        ),
        JournalEntryOutput(
            entry_type="finding",
            content=STAGED_FINDING,
            hypothesis_id=standing.hypothesis_id,
        ),
    ]
    await revision._apply(engine, case, dsu)
    return engine, case, standing.hypothesis_id


def _journal(case):
    return [(e.content, e.turn) for e in case.investigation_journal]


async def test_a_standing_entry_naming_a_hypothesis_is_written_while_staged():
    _engine, case, hyp = await _staged()

    assert _journal(case) == [(STAGED_BLOCKER, 4)]
    assert case.investigation_journal[0].hypothesis_id == hyp


async def test_a_standing_entry_stands_on_a_declined_revision():
    """The refusal is the user's, not the cause work's: a decline of the
    revised statement drops the staged finding, never the blocker."""
    _engine, case, _hyp = await _staged()

    case.current_turn = 5
    decline_revision(case, via=AnswerVia.CLICK)

    assert _journal(case) == [(STAGED_BLOCKER, 4)]


async def test_a_confirmed_revision_does_not_write_a_standing_entry_twice():
    engine, case, _hyp = await _staged()

    case.current_turn = 5
    await confirm_revision(engine.responses, case, {}, via=AnswerVia.CLICK)

    assert _journal(case) == [(STAGED_BLOCKER, 4), (STAGED_FINDING, 4)]


@pytest.mark.parametrize("ref", ["hyp_0000000000", "new_index_0"])
async def test_a_standing_entry_naming_a_refused_hypothesis_stands_without_it(ref):
    """On an unverified problem the hypothesis is refused; the narrative entry
    naming it is dropped, the standing one is kept with no reference."""
    engine, case = revision._engine(), revision._case()
    await revision._apply(
        engine,
        case,
        revision._DSU(
            journal_entries=[
                JournalEntryOutput(
                    entry_type="user_context", content=HOLD, hypothesis_id=ref
                ),
                JournalEntryOutput(
                    entry_type="finding", content=STAGED_FINDING, hypothesis_id=ref
                ),
            ],
        ),
    )

    assert case.hypotheses == {}, "premise: no hypothesis stands"
    assert _journal(case) == [(HOLD, 4)]
    assert case.investigation_journal[0].hypothesis_id is None
