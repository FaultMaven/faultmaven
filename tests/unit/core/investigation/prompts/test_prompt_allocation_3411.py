"""What a prompt build cut, and why a turn fell back, are recorded (#3411).

A section is squeezed when its allotment is more than 8 tokens under its
natural size; the cause is ``cap`` when its own cap cut it and ``budget`` when
the target did. Each fallback path writes exactly one reason. No live LLM.
"""

from __future__ import annotations

import collections
import dataclasses
from types import SimpleNamespace

import pytest

from faultmaven.config.settings import get_settings
from faultmaven.core.investigation.prompts.context_builder import evidence
from faultmaven.core.investigation.prompts.context_builder.allocation import (
    CAUSES,
    SECTIONS,
    SQUEEZE_THRESHOLD_TOKENS,
    TURN_BANDS,
    SectionAllocation,
    turn_band,
)
from faultmaven.core.investigation.prompts.context_builder.assembly import (
    _allocate_sections,
    _journal_cap,
    _render_journal,
    build_investigation_context,
    narrative_journal,
)
from faultmaven.core.investigation.prompts.context_builder.budget import TokenBudget
from faultmaven.core.investigation.prompts.fence import render_fenced
from faultmaven.core.investigation.prompts.templates import assembly as templates
from faultmaven.core.investigation.prompts.templates.assembly import (
    PromptReport,
    get_prompt_for_case,
)
from faultmaven.core.investigation.prompts.templates.tool_text import NO_TOOLS
from faultmaven.modules.case.contracts import (
    ProblemStatus,
    PromptAllocation,
    PromptSectionCut,
    TurnOutcome,
    TurnProgress,
)
from faultmaven.modules.case.domain.models.documentation import JournalEntry
from faultmaven.utils import model_context
from tests.case_builders import investigating_case
from tests.unit.core.investigation.test_evidence_fit_sweep_3252 import (
    HEADS,
    HISTORIES,
)
from tests.unit.core.investigation.test_evidence_fit_sweep_3252 import (
    _case as _evidence_case,
)

pytestmark = pytest.mark.unit

COUNT = TokenBudget(10**6).count


def _case(findings: int = 0, *, turn: int = 20, with_blocker: bool = False):
    case = investigating_case(
        statement="checkout 500s",
        problem_status=ProblemStatus.VERIFIED,
        current_turn=turn,
    )
    journal = case.investigation_journal
    for t in range(findings):
        kind = ("finding", "decision", "milestone", "ruled_out")[t % 4]
        journal.append(
            JournalEntry(
                turn=1 + t % turn,
                entry_type=kind,
                content=f"{kind} {t}: pool saturation on host-{t}, retries "
                "climbing steadily across the window at the gateway tier",
            )
        )
    if with_blocker:
        journal.append(
            JournalEntry(turn=2, entry_type="blocker", content="no shell on prod")
        )
    return case


def _allocate(case, limit: int, **texts) -> tuple[dict, SectionAllocation]:
    """The allocator alone, with nothing reserved: ``limit`` is all the
    section budget there is."""
    sink = SectionAllocation()
    args = dict.fromkeys(
        (
            "identity",
            "core_context",
            "milestones_str",
            "inquiry_state_str",
            "pending_action_str",
            "user_message_block",
            "feedback_str",
            "exclusions_str",
            "hypothesis_str",
            "evidence_needs_str",
            "conclusion_str",
            "standing_str",
            "evidence_str",
            "graduated_history",
            "compact_history",
            "kb_str",
            "entity_highlights_str",
        ),
        "",
    )
    args["journal_str"] = _render_journal(narrative_journal(case.investigation_journal))
    args.update(texts)
    ctx = _allocate_sections(
        budget=TokenBudget(limit), case=case, allocation=sink, **args
    )
    return ctx, sink


# --- the one definition -------------------------------------------------


@pytest.mark.parametrize(
    "under", [SQUEEZE_THRESHOLD_TOKENS, SQUEEZE_THRESHOLD_TOKENS + 1]
)
def test_squeezed_is_more_than_eight_tokens_under(under):
    sink = SectionAllocation()
    sink.offer("kb_results", natural=500, allotted=500 - under, rendered=500 - under)
    assert ("kb_results" in sink.cuts) is (under == 9)


@pytest.mark.parametrize(
    "allotted, cause",
    [(400, "cap"), (392, "cap"), (391, "budget"), (100, "budget")],
)
def test_a_cut_is_the_caps_until_the_budget_withholds_more_than_eight(allotted, cause):
    """Natural 1,000 against an own cap of 400: an allotment within 8 of the
    cap is the cap's cut; below that the budget withheld part of what the cap
    allowed."""
    sink = SectionAllocation()
    sink.offer(
        "investigation_journal",
        natural=1000,
        allotted=allotted,
        rendered=allotted,
        own_cap=400,
    )
    assert sink.cuts["investigation_journal"].cause == cause


def test_a_cap_cut_adds_nothing_to_the_uncut_estimate():
    sink = SectionAllocation()
    sink.offer(
        "investigation_journal",
        natural=3000,
        allotted=1500,
        rendered=1490,
        own_cap=1500,
    )
    sink.offer("kb_results", natural=900, allotted=300, rendered=290)
    sink.offer(
        "conversation_history", natural=9000, allotted=2000, rendered=1900, own_cap=8000
    )
    # KB: all of it; the conversation: up to its own cap, not past it.
    assert sink.budget_shortfall() == (900 - 290) + (8000 - 1900)


@pytest.mark.parametrize(
    "turn, band",
    [
        (1, "1-3"),
        (3, "1-3"),
        (4, "4-6"),
        (9, "7-9"),
        (10, "10-14"),
        (14, "10-14"),
        (15, "15+"),
    ],
)
def test_turn_band_edges(turn, band):
    assert turn_band(turn) == band


def test_the_label_sets_are_closed():
    assert {turn_band(t) for t in range(0, 200)} == set(TURN_BANDS)
    assert set(CAUSES) == {"cap", "budget"}
    # Every section any build can record: the allocator's variable sections,
    # the backstop's give-way blocks and the standing facts.
    assert set(SECTIONS) == {
        "evidence",
        "conversation_history",
        "investigation_journal",
        "standing_facts",
        "kb_results",
        "tool_results",
        "entity_highlights",
        "working_conclusion",
        "evidence_needs",
        "user_message",
    }


# --- the allocator ------------------------------------------------------


def test_a_journal_over_its_cap_with_budget_to_spare_is_the_caps_cut():
    case = _case(findings=80)
    journal = _render_journal(narrative_journal(case.investigation_journal))
    assert COUNT(journal) > _journal_cap(), "premise: past the cap"

    _, sink = _allocate(case, 100_000)

    cut = sink.cuts["investigation_journal"]
    assert cut.cause == "cap"
    assert cut.natural == COUNT(journal), "natural is the uncut render"
    assert cut.allotted == _journal_cap()


def test_a_journal_under_its_cap_cut_by_the_budget_is_the_budgets():
    case = _case(findings=12)
    journal = _render_journal(narrative_journal(case.investigation_journal))
    assert COUNT(journal) < _journal_cap(), "premise: under the cap"

    _, sink = _allocate(case, COUNT(journal) // 2)

    assert sink.cuts["investigation_journal"].cause == "budget"


def test_the_omitted_entries_by_type_are_the_ones_the_cut_left_out():
    case = _case(findings=40)
    ctx, sink = _allocate(case, 700)

    narrative = narrative_journal(case.investigation_journal)
    left_out = collections.Counter(
        e.entry_type
        for e in narrative
        if f"[T{e.turn}] {e.entry_type.upper()}: {e.content}"
        not in ctx["investigation_journal"]
    )
    assert left_out, "premise: the journal is cut"
    assert sink.journal_omitted == left_out
    assert sink.journal_entries == len(narrative)


def test_standing_facts_cut_by_the_journal_cap_count_as_its_cut():
    case = _case(turn=30)
    for t in range(60):
        case.investigation_journal.append(
            JournalEntry(
                turn=1 + t % 29,
                entry_type="user_context",
                content=f"constraint {t}: the user cannot restart prod during "
                "business hours, and the change window opens on Sunday",
            )
        )
    sink = SectionAllocation()
    ctx = build_investigation_context(
        case, "status", given_tools=NO_TOOLS, allocation=sink
    )

    assert sink.cuts["standing_facts"].cause == "cap"
    assert sink.journal_omitted["user_context"] == sum(
        1 for e in case.investigation_journal if e.content not in ctx["standing_facts"]
    )


def test_an_over_budget_build_marks_exactly_the_sections_it_cut():
    case = _case(findings=30)
    kb = "<kb_results>\n" + "runbook line about the pool\n" * 400 + "</kb_results>"
    history = (
        "<conversation_history>\n" + "turn text\n" * 50 + "</conversation_history>"
    )
    texts = dict(kb_str=kb, graduated_history=history, compact_history=history)

    ctx, sink = _allocate(case, 600, **texts)
    natural = {
        "kb_results": COUNT(kb),
        "conversation_history": COUNT(history),
        "investigation_journal": COUNT(
            _render_journal(narrative_journal(case.investigation_journal))
        ),
    }
    cut = {
        key
        for key, size in natural.items()
        if size - COUNT(ctx[key]) > SQUEEZE_THRESHOLD_TOKENS
    }
    assert cut, "premise: the budget cut something"
    assert set(sink.cuts) == cut

    _, roomy = _allocate(case, 100_000, **texts)
    assert set(roomy.cuts) <= {"investigation_journal"}
    assert all(c.cause == "cap" for c in roomy.cuts.values())


def _history(line: str, n: int) -> str:
    return "<conversation_history>\n" + line * n + "</conversation_history>"


def test_a_conversation_whose_cap_admits_only_compact_is_the_caps_cut():
    """The conversation renders a fidelity, not a size: past its own cap the
    graduated transcript never renders, whatever the target, so the compact
    render a small target also gives is the cap's cut, not the budget's."""
    case = _case()
    grad = _history("graduated turn text line\n", 1800)
    comp = _history("compact\n", 700)
    assert COUNT(grad) > 8_000, "premise: past CONVERSATION_HISTORY_MAX_TOKENS"

    for limit in (7_000, 100_000):
        _, sink = _allocate(case, limit, graduated_history=grad, compact_history=comp)
        assert sink.cuts["conversation_history"].cause == "cap"
        assert sink.budget_shortfall() == 0


def test_a_conversation_dropped_to_compact_within_eight_of_its_size_is_cut():
    """An allotment just under the graduated size renders the compact one:
    a cut of most of the section, whatever the allotment says."""
    case = _case()
    grad = _history("graduated turn text line\n", 500)
    comp = _history("compact\n", 300)

    ctx, sink = _allocate(
        case, COUNT(grad) - 5, graduated_history=grad, compact_history=comp
    )

    assert ctx["conversation_history"] == comp
    cut = sink.cuts["conversation_history"]
    assert (cut.cause, cut.natural, cut.allotted) == (
        "budget",
        COUNT(grad),
        COUNT(comp),
    )
    assert sink.budget_shortfall() == COUNT(grad) - COUNT(comp)


# --- evidence: the renderer holds its natural size ---------------------


@pytest.mark.parametrize("provider", [None, "openai"])
def test_evidence_rendered_whole_is_not_cut(provider):
    """Measured with the build's own per-piece counter, files rendered in full
    withhold nothing: their natural size is the joined render, as the render's
    is."""
    case, _ = _evidence_case(HEADS["kv"], 20, HISTORIES["plain"], turns=2)
    sink = SectionAllocation()
    build_investigation_context(
        case,
        "why?",
        max_tokens=400_000,
        allocation=sink,
        provider_name=provider,
        model_name="gpt-4" if provider else None,
    )
    assert "evidence" not in sink.cuts


def test_evidence_the_renderer_left_out_for_budget_is_a_budget_cut():
    case, _ = _evidence_case(HEADS["prose"], 3, HISTORIES["plain"], turns=4, rows=6)

    tight = SectionAllocation()
    build_investigation_context(case, "why?", max_tokens=6_000, allocation=tight)
    roomy = SectionAllocation()
    build_investigation_context(case, "why?", max_tokens=200_000, allocation=roomy)

    assert "evidence" not in roomy.cuts
    cut = tight.cuts["evidence"]
    assert cut.cause == "budget"
    assert cut.natural > cut.allotted + SQUEEZE_THRESHOLD_TOKENS


def test_the_file_fit_withholds_the_files_in_full_less_its_render():
    case, _ = _evidence_case(HEADS["kv"], 4, HISTORIES["plain"], turns=2)
    files, turn = case.uploaded_files, case.current_turn
    seen = {}

    def fit(fence):
        full = COUNT(
            "".join(
                evidence._render_orphan_file_block(
                    uf, {}, turn, fence=fence, given=NO_TOOLS
                )
                for uf in files
            )
        )
        seen["full"] = full
        seen["fit"] = evidence._render_files_fitted(
            files, full // 3, None, {}, turn, fence, NO_TOOLS, COUNT,
            one_in_full=False,
        )  # fmt: skip
        return seen["fit"][0]

    render_fenced(fit)
    text, _, withheld = seen["fit"]
    assert withheld == seen["full"] - COUNT(text) > 0


# --- the backstop writes one reason per path ---------------------------


def _prompt(case=None, **kwargs) -> tuple[str, PromptReport]:
    report = PromptReport()
    prompt = get_prompt_for_case(
        case or _case(findings=6), "what now?", prompt_report=report, **kwargs
    )
    return prompt, report


def test_a_full_prompt_records_no_fallback_and_its_sizes():
    _, report = _prompt()
    record = report.turn_record()
    assert report.fallback_reason == "none"
    assert record.fallback_reason == "none"
    assert record.target_tokens == get_settings().model_context.prompt_target_tokens
    assert record.used_tokens <= record.uncut_tokens


def test_starvation_writes_starvation(monkeypatch):
    monkeypatch.setattr(get_settings().model_context, "prompt_target_tokens", 2_000)
    _, report = _prompt()
    assert report.fallback_reason == "starvation"
    assert report.turn_record().fallback_reason == "starvation"


def _with_ceiling(monkeypatch, ceiling: int) -> None:
    """A known window whose ceiling sits under the target, so the first cut
    passes the starvation check and the overflow arm judges it."""
    real = model_context.resolve_model_budget

    def resolved(provider, model=None):
        return dataclasses.replace(
            real(provider, model), prompt_budget=ceiling, window_known=True
        )

    monkeypatch.setattr(model_context, "resolve_model_budget", resolved)


def test_overflow_writes_overflow(monkeypatch):
    _with_ceiling(monkeypatch, 5_000)  # under the template: nothing fits
    _, report = _prompt()
    assert report.fallback_reason == "overflow"


def test_a_trim_counts_an_action_and_no_fallback(monkeypatch):
    actions = []
    monkeypatch.setattr(
        templates,
        "prompt_overflow_actions_total",
        SimpleNamespace(
            labels=lambda action: SimpleNamespace(inc=lambda: actions.append(action))
        ),
    )
    case = _case(findings=80)
    full, _ = _prompt(case)
    # Within reach of a re-assembly: more under would leave it less room
    # than min_viable, and it falls back instead.
    _with_ceiling(monkeypatch, COUNT(full) - 100)
    _, report = _prompt(case)
    assert report.fallback_reason == "none"
    assert actions == ["trimmed"]


def test_a_later_build_carries_the_reason_and_the_union_of_its_cuts():
    """The record is the last build's; the turn's squeeze is any build's."""
    report = PromptReport()
    case = _case(findings=80)
    get_prompt_for_case(case, "q", prompt_report=report)
    assert report.squeezed == {"investigation_journal": "cap"}
    get_prompt_for_case(case, "q", prompt_report=report, target_tokens=20_000)
    get_prompt_for_case(case, "q", prompt_report=report)
    assert report.fallback_reason == "none"
    assert report.squeezed["investigation_journal"] == "cap"
    assert report.turn_record().squeezed in ("cap", "budget")


# --- the record ---------------------------------------------------------


def test_the_record_survives_a_reload_and_never_reaches_a_prompt():
    _, report = _prompt(_case(findings=80))
    record = report.turn_record()
    assert record.sections["investigation_journal"] == PromptSectionCut(
        natural=record.sections["investigation_journal"].natural,
        allotted=_journal_cap(),
        cause="cap",
    )
    turn = TurnProgress(
        turn_number=20,
        progress_made=False,
        outcome=TurnOutcome.CONVERSATION,
        prompt_allocation=record,
    )
    # As both repositories save and load it.
    reloaded = TurnProgress(**turn.model_dump(mode="json"))
    assert reloaded.prompt_allocation == record

    case = _case(findings=80, turn=21)
    case.turn_history.append(reloaded)
    prompt, _ = _prompt(case)
    assert "uncut_tokens" not in prompt and "journal_omitted" not in prompt


def test_a_record_from_before_it_existed_loads():
    turn = TurnProgress(
        turn_number=3, progress_made=False, outcome=TurnOutcome.CONVERSATION
    )
    data = turn.model_dump(mode="json")
    del data["prompt_allocation"]
    assert TurnProgress(**data).prompt_allocation is None
    assert (
        PromptAllocation(target_tokens=1, used_tokens=1, uncut_tokens=1).squeezed
        == "none"
    )


# --- the engine: once per turn -----------------------------------------


@pytest.fixture
def observed(monkeypatch):
    """Every observation of the three per-turn allocation metrics."""
    seen = collections.defaultdict(list)

    def recorder(name):
        def labels(**kw):
            key = (name, tuple(sorted(kw.items())))
            return SimpleNamespace(
                inc=lambda: seen[name].append(key[1]),
                observe=lambda v: seen[name].append((key[1], v)),
            )

        return SimpleNamespace(labels=labels)

    for name in (
        "prompt_allocation_turns_total",
        "prompt_section_squeezed_total",
        "prompt_uncut_tokens",
    ):
        monkeypatch.setattr(templates, name, recorder(name))
    return seen


async def test_a_turn_is_counted_logged_and_recorded_once(observed, caplog):
    from tests.unit.core.investigation.test_outcome_prose_counter_2811_s2c3b import (
        _diagnosis,
        _engine,
    )

    case = _case(findings=80, turn=15)
    caplog.set_level("INFO", logger=templates.__name__)
    result = await _engine(_diagnosis("Checking the pool.")).process_turn(
        case=case, user_message="what now?", redaction_ctx=None
    )

    lines = [r for r in caplog.records if r.getMessage() == "prompt_allocation"]
    assert len(lines) == 1
    assert lines[0].sections["investigation_journal"]["cause"] == "cap"
    assert lines[0].turn == 15
    record = result["case_updated"].turn_history[-1].prompt_allocation
    assert record.squeezed == "cap"
    assert record.sections["investigation_journal"].cause == "cap"
    assert observed["prompt_allocation_turns_total"] == [
        (("squeezed", "cap"), ("turn_band", "15+"))
    ]
    assert observed["prompt_section_squeezed_total"] == [
        (("cause", "cap"), ("section", "investigation_journal"))
    ]
    ((labels, uncut),) = observed["prompt_uncut_tokens"]
    assert labels == (("turn_band", "15+"),) and uncut == record.uncut_tokens
