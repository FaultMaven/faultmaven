"""What changed since it last worked is asked once, a change is judged by its
mechanism, and a present reading that shows the failure is filed (#3322, and
#3321's persisting-state half).

The prompt asked "what changed?" only when an upload search came back empty,
and pinned every Zone 2 request, change searches included, to the symptom's
window. A latent cause sits before that window: at the last known good, or at
a periodic process's last success. Nor did any text say what a present reading
that shows the failure is.

These are render tests for both a turn given the default tools and a tool-less
one, plus one engine test through the real apply path: a vouched present
reading moves the symptom's currency, and nothing else does.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest

from faultmaven.config.settings import get_settings
from faultmaven.core.investigation.coverage_trust import is_vouched
from faultmaven.core.investigation.narration.prompt_state import (
    FocusZone,
    focus_zone,
)
from faultmaven.core.investigation.prompts.context_builder.budget import (
    _SECTION_DROPPED_MARKER,
)
from faultmaven.core.investigation.prompts.context_builder.evidence import (
    _symptom_currency_note,
)
from faultmaven.core.investigation.prompts.context_builder.history import (
    _build_compact_history,
    _build_graduated_history,
)
from faultmaven.core.investigation.prompts.context_builder.text_shaping import (
    _TRUNCATION_MARKER,
)
from faultmaven.core.investigation.prompts.fence import PromptFence
from faultmaven.core.investigation.prompts.templates.assembly import (
    _get_diagnosis_focus_emphasis,
    get_prompt_for_case,
)
from faultmaven.core.investigation.prompts.templates.diagnosis import (
    _LOOK_BACK,
    rca_diagnosis_block,
)
from faultmaven.core.investigation.prompts.templates.fallback import (
    FALLBACK_CHANGE_QUESTION,
    get_fallback_prompt_for_case,
)
from faultmaven.core.investigation.prompts.templates.inquiry import INQUIRY_TEMPLATE
from faultmaven.core.investigation.prompts.templates.investigation import (
    INVESTIGATION_BASE,
)
from faultmaven.core.investigation.prompts.templates.tool_text import NO_TOOLS
from faultmaven.core.investigation.schemas import EvidenceToAdd
from faultmaven.core.investigation.symptom_currency import (
    SymptomCurrency,
    assess_symptom_currency,
)
from faultmaven.modules.case.contracts import (
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
    JournalEntry,
    ProblemStatus,
)
from tests.case_builders import inquiry_case, investigating_case
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN
from tests.unit.core.investigation.prompt_state_reads import selections
from tests.unit.core.investigation.prompts.test_prompt_tools_are_given_tools_1934 import (
    ROWS,
    renders,
)
from tests.unit.core.investigation.test_cause_work_requires_verified_problem import (
    _DSU,
    _FILE_ID,
    _apply,
    _engine,
)
from tests.unit.core.investigation.test_cause_work_requires_verified_problem import (
    _case as _verified_case,
)

pytestmark = pytest.mark.unit

GIVEN = pytest.mark.parametrize(
    "given", [DEFAULT_GIVEN, NO_TOOLS], ids=["tools", "toolless"]
)

#: The owner's five kinds of periodic process, whole and unranked (ruling Q2).
_PERIODIC = "(renewals, scheduled jobs, backups, cache or TTL expiry, rotations)"


def _flat(text: str) -> str:
    return " ".join(text.split())


def _section(text: str, start: str, end: str) -> str:
    head = text.index(start)
    return text[head : text.index(end, head)]


def _diagnosis(given) -> str:
    return _flat(rca_diagnosis_block(given))


def _zone_1_question(given) -> str:
    return _section(
        _diagnosis(given),
        "**What changed since it last worked — once per case.**",
        "Do not form hypotheses",
    )


# ---------------------------------------------------------------------------
# INQUIRY: asked once, on the turn the statement is first proposed
# ---------------------------------------------------------------------------


def _inquiry_step() -> str:
    return _section(_flat(INQUIRY_TEMPLATE), "5. ASK WHAT CHANGED.", "ON SUBSEQUENT")


def test_inquiry_asks_on_the_first_propose_turn_only():
    step = _inquiry_step()
    assert (
        "what changed in the affected service and the systems it depends on "
        "since it last worked, and when did it last work?" in step
    )
    assert (
        "On the turn you first set proposed_problem_statement (<inquiry_state> "
        "shows no statement), and on no later INQUIRY turn, ask once" in step
    )
    # Not a data request, and never in place of the relief sentence.
    assert "not a request for diagnostic data" in step
    assert "beside step 3's relief sentence, never in place of it" in step


def test_the_first_propose_turn_is_the_one_without_inquiry_state():
    """The step keys on the one INQUIRY turn the prompt can tell from state:
    ``<inquiry_state>`` renders only once a statement stands."""
    first = get_prompt_for_case(
        inquiry_case(), "checkout fails", given_tools=DEFAULT_GIVEN
    )
    later = get_prompt_for_case(
        inquiry_case(statement="checkout fails"), "hi", given_tools=DEFAULT_GIVEN
    )
    assert "PROPOSED_PROBLEM_STATEMENT:" not in first
    assert "PROPOSED_PROBLEM_STATEMENT:" in later
    for prompt in (first, later):
        assert "5. ASK WHAT CHANGED." in _flat(prompt)


def test_an_inquiry_answer_is_a_lead_and_never_asked_again():
    text = _flat(INQUIRY_TEMPLATE)
    pending = _section(
        text, "TURNS WHERE STATEMENT IS PROPOSED BUT NOT YET CONFIRMED", "The user may"
    )
    assert (
        "An answer to step 5's question is neither a refinement nor a "
        "confirmation: it is a lead for the investigation. Do not comment on "
        "what caused the problem, do not put it into the statement, and do not "
        "ask it again." in pending
    )
    first = _section(
        text,
        "TURN WHERE YOU FIRST PROPOSE THE PROBLEM STATEMENT",
        "TURNS WHERE STATEMENT",
    )
    assert "Step 5's question goes in your reply too." in first


def test_inquiry_asks_the_question_in_one_place():
    """No other INQUIRY text puts the question: step 5 is its one statement."""
    text = _flat(INQUIRY_TEMPLATE)
    assert text.count("since it last worked") == 1
    assert "since it last worked" in _inquiry_step()


# ---------------------------------------------------------------------------
# DIAGNOSIS: recorded, asked at most once, and never on a cut journal
# ---------------------------------------------------------------------------


@GIVEN
def test_diagnosis_records_the_answer_and_asks_at_most_once(given):
    rule = _zone_1_question(given)
    assert (
        "While <investigation_journal> is absent or whole and holds no entry about "
        "this question, record the user's answer from the conversation as a "
        "user_context journal entry, or, if the question was put and not answered, "
        "record that." in rule
    )
    # The ask: all three conditions, the journal's record among them.
    assert (
        "only when all three hold: the journal is absent or whole; it holds no "
        "entry about the question, neither an ask nor an answer; and the "
        "conversation is whole and shows the question never put. On that turn add "
        "a user_context entry that you asked." in rule
    )
    assert (
        'An answer in the user\'s message, "nothing" and "I don\'t know" included, '
        "is a user_context entry." in rule
    )
    assert "it is never repeated" in rule


@GIVEN
def test_the_answer_is_a_lead_not_evidence_and_not_the_primary_ask(given):
    rule = _zone_1_question(given)
    assert (
        "not a data request: it never displaces this turn's data request or a "
        "relief offer" in rule
    )
    assert (
        "The answer directs the look-back; it is never evidence for or against a "
        'hypothesis, and "I don\'t know" closes only this question.' in rule
    )
    primary = _section(_flat(INVESTIGATION_BASE), "ONE PRIMARY ASK", "GRACEFUL PIVOT")
    assert (
        "The question what changed since it last worked, where it is put, is not a "
        "data request: it never displaces the turn's data request or a relief "
        "offer." in primary
    )


#: The one sentence about the question a render outside the asking stages may
#: carry (ONE PRIMARY ASK): it grants nothing.
_NOT_A_DATA_REQUEST = (
    "The question what changed since it last worked, where it is put, is not a "
    "data request: it never displaces the turn's data request or a relief offer."
)


@pytest.mark.parametrize("row", sorted(ROWS))
def test_only_diagnosis_permits_the_ask(row):
    """Review point 3: ONE PRIMARY ASK renders in every investigating stage and
    grants nothing; the once-per-case rule renders in DIAGNOSIS only. Outside
    the asking renders, every sentence naming "what changed since/in" is the
    one that grants nothing, and no sentence asks with the words "what
    changed" ("Asking once what changed ..." included). A permission worded
    without "what changed" is not caught."""
    texts = renders(ROWS[row])
    for column, text in texts.items():
        flat = _flat(text)
        has_rule = "once per case.** While <investigation_journal>" in flat
        assert has_rule is (column in _CARRIERS), column
        if column in ("mitigation", "treatment"):
            assert _NOT_A_DATA_REQUEST in flat, "premise"
        if column in _CARRIERS or column in ("inquiry", "fallback_inquiry"):
            continue  # the renders that put the question
        naming = [
            s
            for s in re.split(r"(?<=[.!?])\s+", flat)
            if re.search(r"what changed (?:since|in) ", s, re.I)
        ]
        assert all(s == _NOT_A_DATA_REQUEST for s in naming), (column, naming)
        assert not re.search(
            r"\bask(?:s|ed|ing)?\b\W+(?:\w+\W+){0,6}?what changed", flat, re.I
        ), column


def _journal(prompt: str) -> str:
    """The rendered journal element (the prompt's own text names the tag too,
    so this keys on the element's first line)."""
    m = re.search(
        r"<investigation_journal>\n(.*?)</investigation_journal>", prompt, re.S
    )
    assert m, "premise: the journal renders"
    return m.group(1)


def _long_case():
    case = investigating_case(
        statement="checkout 500s",
        problem_status=ProblemStatus.VERIFIED,
        current_turn=70,
    )
    case.investigation_journal.append(
        JournalEntry(
            turn=1,
            entry_type="user_context",
            content="Asked what changed since it last worked: nothing the user "
            "knows of; last worked 09:00 UTC.",
        )
    )
    for t in range(2, 62):
        case.investigation_journal.append(
            JournalEntry(
                turn=t,
                entry_type="finding",
                content=f"finding {t}: pool saturation on host-{t} at the gateway "
                "tier, retries climbing steadily across the window",
            )
        )
    return case


@GIVEN
def test_a_journal_past_its_cap_is_never_grounds_to_ask(given):
    """Ruling change 3: the answer is the first entry a cut drops (lowest keep
    rank, oldest), so a journal past its cap renders without it. The rule
    names the very marker that journal shows, and the dropped section's."""
    prompt = get_prompt_for_case(_long_case(), "status", given_tools=given)
    journal = _journal(prompt)
    omitted = re.match(r"\[\.\.\. (\d+) entries omitted \.\.\.\]\n", journal)
    assert omitted, "premise: the journal renders cut"
    assert "Asked what changed" not in journal, "premise: the answer was cut"
    rule = _section(
        _flat(prompt),
        "**What changed since it last worked — once per case.**",
        "Do not form hypotheses",
    )
    marker = omitted.group(0).strip().replace(omitted.group(1), "N")
    assert (
        f"A journal showing `{marker}`, a truncation marker or "
        f"`{_SECTION_DROPPED_MARKER}`, or a conversation showing" in rule
    )
    assert (
        "may have lost the record: it is never grounds to ask, or to record the "
        "question or its answer again." in rule
    )


def _condensed_case():
    """The INQUIRY ask sits in the middle of a long reply four turns back: the
    renderer keeps that reply's first and last paragraphs only."""
    case = investigating_case(
        statement="checkout 500s",
        problem_status=ProblemStatus.VERIFIED,
        current_turn=6,
    )
    ask = (
        "What changed in the checkout service or the systems it depends on since "
        "it last worked, and when did it last work?"
    )
    reply = "\n\n".join(
        ["I see checkout returning 500s.", "detail " * 120, ask, "detail " * 120, "Ok."]
    )
    for turn in range(1, 6):
        case.messages.append({"turn_number": turn, "role": "user", "content": "hi"})
        case.messages.append(
            {
                "turn_number": turn,
                "role": "assistant",
                "content": reply if turn == 3 else "noted",
            }
        )
    return case, ask


@GIVEN
def test_a_condensed_conversation_is_never_grounds_to_ask(given):
    """Review point 2: an ask inside a condensed reply is not in the rendered
    conversation, and the rule names the marker that reply shows, and the
    renderer's other shortening markers, by their rendered text."""
    case, ask = _condensed_case()
    prompt = get_prompt_for_case(case, "status", given_tools=given)
    assert _TRUNCATION_MARKER in prompt, "premise: the reply renders condensed"
    assert ask not in prompt, "premise: the ask was condensed away"
    rule = _section(
        _flat(prompt),
        "**What changed since it last worked — once per case.**",
        "Do not form hypotheses",
    )
    assert (
        f"or a conversation showing `EARLIER TURNS:`, `{_TRUNCATION_MARKER}`, "
        f"`{_CONTEXT_LIMIT_MARKER}` or `<state_summary>`, may have lost the record"
        in rule
    )


#: ``_truncate_to``'s marker for a cut of 30 tokens or more, without its
#: leading newline: a compact history cut from the head shows it first.
_CONTEXT_LIMIT_MARKER = "[... Content truncated due to context limit ...]"


def _conversation(prompt: str) -> str:
    m = re.search(
        r"<conversation_history[^>]*>\n(.*?)</conversation_history", prompt, re.S
    )
    assert m, "premise: the conversation renders"
    return m.group(1)


def test_a_tail_cut_conversation_is_never_grounds_to_ask(monkeypatch):
    """Delta review F3: at compact fidelity a long user message pushes the
    history past its allotment and the allocator keeps its tail, so the
    conversation shows the context-limit marker and none of the other three.
    The rule in the same prompt names that marker.

    The cut needs a target a little above the template (about 1.8K to 4.8K
    over it measured), so the target is set from the template's own size
    rather than the default, which moves with every template cut (#3405)."""
    case = investigating_case(
        statement="checkout 500s",
        problem_status=ProblemStatus.VERIFIED,
        current_turn=20,
    )
    message = " ".join(
        f"line {i}: upstream connect error reset before headers pod checkout-{i % 7}"
        for i in range(500)
    )
    model_context = get_settings().model_context
    monkeypatch.setattr(model_context, "prompt_target_tokens", 10**6)
    template = len(get_prompt_for_case(case, "hi", given_tools=DEFAULT_GIVEN)) // 4
    monkeypatch.setattr(model_context, "prompt_target_tokens", template + 3_300)
    prompt = get_prompt_for_case(case, message, given_tools=DEFAULT_GIVEN)
    body = _conversation(prompt)
    assert body.lstrip().startswith(_CONTEXT_LIMIT_MARKER), "premise: it is cut"
    for other in ("EARLIER TURNS:", _TRUNCATION_MARKER, "<state_summary>"):
        assert other not in body, ("premise", other)
    rule = _section(
        _flat(prompt),
        "**What changed since it last worked — once per case.**",
        "Do not form hypotheses",
    )
    assert f"`{_CONTEXT_LIMIT_MARKER}`" in rule


def test_the_named_conversation_markers_are_what_the_renderer_writes():
    """The names the rule quotes are the renderer's own text."""
    case, _ = _condensed_case()
    fence = PromptFence("deadbeef")
    graduated = _build_graduated_history(case, fence)
    assert "EARLIER TURNS:\n" in graduated
    assert "<state_summary>\n" in _build_compact_history(case, "status", fence)


def test_a_dropped_journal_keeps_its_element():
    """Review point 9: a journal cut to nothing renders the drop marker inside
    its element, so it cannot read as an absent journal."""
    from tests.unit.core.investigation.test_prompt_budget_allocator import (
        MODEL,
        PROVIDER,
        TokenBudget,
        _allocate,
    )

    probe = TokenBudget(10**9, provider_name=PROVIDER, model_name=MODEL)
    _allocate(probe)
    budget = TokenBudget(probe.used_tokens, provider_name=PROVIDER, model_name=MODEL)
    ctx, _ = _allocate(budget, journal_str="JOURNAL " * 50, kb_str="KB " * 50)
    assert ctx["kb_results"] == _SECTION_DROPPED_MARKER, "premise: sections dropped"
    assert ctx["investigation_journal"] == (
        f"<investigation_journal>\n{_SECTION_DROPPED_MARKER}\n</investigation_journal>"
    )
    assert f"`{_SECTION_DROPPED_MARKER}`" in _zone_1_question(DEFAULT_GIVEN)


def test_the_over_budget_inquiry_fallback_asks_while_no_statement_stands():
    """Review point 7: the fallback asks on the turn that sets the statement,
    and not once one is proposed."""
    first = get_fallback_prompt_for_case(inquiry_case(), "checkout fails")
    later = get_fallback_prompt_for_case(inquiry_case(statement="checkout fails"), "hi")
    for prompt in (first, later):
        assert "STATE: INQUIRY" in prompt, "premise"
    assert first.endswith(FALLBACK_CHANGE_QUESTION)
    assert (
        "what changed in the affected service and the systems it depends on since "
        "it last worked, and when it last worked" in FALLBACK_CHANGE_QUESTION
    )
    assert "since it last worked" not in later


# ---------------------------------------------------------------------------
# Zone 2: judged by mechanism; the look-back runs to the last known good
# ---------------------------------------------------------------------------


@GIVEN
def test_a_change_is_judged_by_mechanism_and_looked_for_to_the_last_known_good(
    given,
):
    text = _diagnosis(given)
    look_back = _flat(_LOOK_BACK)
    assert look_back in text
    assert (
        "A change matters when it touches something on the failing path, however "
        "long before the first occurrence; nearness in time is a hint, never a "
        "filter." in look_back
    )
    assert (
        "Look back from the first occurrence to the last known good. When the "
        f"failing step runs on a schedule or on expiry {_PERIODIC}, look back to "
        "that process's last success." in look_back
    )
    assert (
        "Name every bound as an absolute time; when the last known good is "
        "unknown, bound the look-back by what is on the failing path, never by "
        "the symptom window." in look_back
    )


@GIVEN
def test_the_three_instants_are_named_apart(given):
    timeline = _section(_diagnosis(given), "**Timeline**", "These are extracted facts")
    assert (
        "three instants, kept apart, each an absolute time: symptom requests "
        "cover the first occurrence through the last observed; the last known "
        "good (when it last worked) bounds the change look-back" in timeline
    )


@GIVEN
def test_an_empty_change_look_does_not_re_ask_the_standing_question(given):
    text = _diagnosis(given)
    assert (
        "**When no change on the failing path turns up — ask specifically:** not "
        "what changed since it last worked again, but for the record of what "
        "changed in the component on the failing path, back to the last known "
        "good." in text
    )


# ---------------------------------------------------------------------------
# The present reading (#3321, R2) and the window scope, in the focus texts
# ---------------------------------------------------------------------------


def test_cause_stale_files_a_submitted_present_reading_and_gates_nothing():
    text = _flat(_get_diagnosis_focus_emphasis(FocusZone.CAUSE_STALE))
    assert (
        "That period, not the present, is where symptom evidence is sought; "
        "changes are looked for further back, to the last known good." in text
    )
    assert "1. Scope every symptom request to the symptom's window" in text
    assert "2. A clean present reading is still not counter-evidence." in text
    assert (
        "3. A present reading that shows the same failure, in data the user "
        "submitted, is a new symptom observation: file it as symptom_evidence, "
        "quoting in its extract the lines that carry their own timestamps (with "
        "none, file it all the same and say it is undated). The earlier span and "
        "the look-back for changes stand." in text
    )
    assert "A present reading is never a precondition for cause work." in text


def test_verify_scopes_only_symptom_requests_to_the_window():
    text = _flat(_get_diagnosis_focus_emphasis(FocusZone.VERIFY))
    assert (
        "the first occurrence through the last observed is the window later "
        "symptom requests target" in text
    )
    assert "Changes are looked for further back, to the last known good." in text


def _stale_case():
    case = investigating_case(
        statement="checkout 500s",
        problem_status=ProblemStatus.VERIFIED,
        current_turn=5,
    )
    case.evidence.append(_symptom_row(datetime.now(UTC) - timedelta(hours=2)))
    return case


def _symptom_row(observed: datetime) -> Evidence:
    return Evidence(
        summary="checkout 500s",
        category=EvidenceCategory.SYMPTOM_EVIDENCE,
        source_type=EvidenceSourceType.LOGS,
        source_file_id=_FILE_ID,
        primary_purpose="p",
        collected_by="u",
        collected_at_turn=1,
        coverage_start_ts=observed,
        coverage_end_ts=observed,
        coverage_source="iso8601_zoned",
    )


def test_the_stale_note_scopes_symptoms_and_files_the_present_reading():
    case = _stale_case()
    assert assess_symptom_currency(case) == SymptomCurrency.STALE, "premise"
    note = _symptom_currency_note(case, "symptom_verified")
    assert (
        "Symptom requests cover the first occurrence through that instant, the "
        "investigation window for symptoms" in note
    )
    assert "changes are looked for back to the last known good" in note
    assert (
        "A present reading that shows the same failure, in submitted data, is a "
        "new symptom observation." in note
    )
    assert "A present reading is never a precondition for cause work" in note


# ---------------------------------------------------------------------------
# Absent from every render (ruling change 10), each with its premise
# ---------------------------------------------------------------------------

#: Each old statement, the carrier it lived in, and the new text that carrier
#: renders in its place: the premise that the render is one that held it.
_REPLACED = (
    ("before the first symptom timestamp", "search_file", "Cover the look-back that"),
    (
        "change events just before the timeline window",
        None,
        "Judge a change by its mechanism",
    ),
    ("the anchor for all Zone 2 searches", None, "three instants, kept apart"),
    (
        "Were there any deployments, config changes",
        None,
        "When no change on the failing path",
    ),
    (
        "starting exactly at the deployment window",
        None,
        "Timing alone does not make it the cause",
    ),
    (
        "This strongly suggests the v2.1.3 deploy",
        None,
        "Timing alone does not make it the cause",
    ),
    (
        "what configuration changed before [timestamp]",
        "case_evidence_search",
        "since [last known good]",
    ),
    (
        "correlates with the failure window",
        None,
        "Test whether the config change touches the failing path.",
    ),
)
#: The columns whose render carries each statement: the DIAGNOSIS prompt.
_CARRIERS = ("diagnosis", "diagnosis_directed")


@pytest.mark.parametrize("row", sorted(ROWS))
def test_no_render_bounds_a_change_by_the_symptom_window(row):
    texts = renders(ROWS[row])
    for old, needs, new in _REPLACED:
        carried = needs is None or needs in ROWS[row]
        for column, text in texts.items():
            flat = _flat(text)
            assert old not in flat, (column, old)
            if column in _CARRIERS and carried:
                assert new in flat, (column, new, "premise")
    for column in _CARRIERS:
        assert "Judge a change by its mechanism" in _flat(texts[column]), "premise"


@pytest.mark.parametrize(
    "zone, old, new",
    [
        (
            FocusZone.VERIFY,
            "the window every later evidence request",
            "later symptom requests target",
        ),
        (
            FocusZone.CAUSE_STALE,
            "Scope every request to",
            "Scope every symptom request to",
        ),
        (
            FocusZone.CAUSE_STALE,
            "is where this investigation looks",
            "is where symptom evidence is sought",
        ),
    ],
)
def test_no_focus_text_bounds_a_change_by_the_symptom_window(zone, old, new):
    text = _flat(_get_diagnosis_focus_emphasis(zone))
    assert new in text, "premise"
    assert old not in text


def test_no_text_promises_the_reading_moves_the_window():
    """Ruling change 9: the reading is filed; no text says the window moves."""
    texts = [
        _flat(_get_diagnosis_focus_emphasis(FocusZone.CAUSE_STALE)),
        _symptom_currency_note(_stale_case(), "symptom_verified"),
    ]
    for text in texts:
        assert "new symptom observation" in text, "premise"
        assert "moves the window" not in text
        assert "window to now" not in text


# ---------------------------------------------------------------------------
# R2 through the real apply path
# ---------------------------------------------------------------------------


def _ranged_case():
    """A verified case whose symptom was last observed two hours ago, with a
    RANGED upload: its span is never inherited by a row cut from it."""
    case = _verified_case(ProblemStatus.VERIFIED)
    upload = case.find_uploaded_file(_FILE_ID)
    upload.coverage_start_ts = datetime.now(UTC) - timedelta(hours=6)
    upload.coverage_end_ts = datetime.now(UTC)
    upload.coverage_source = "iso8601_zoned"
    case.evidence.append(_symptom_row(datetime.now(UTC) - timedelta(hours=2)))
    return case


def _present_row(extract: str) -> EvidenceToAdd:
    return EvidenceToAdd(
        summary="checkout 500s still failing in the present reading",
        extract=extract,
        category=EvidenceCategory.SYMPTOM_EVIDENCE,
        source_type=EvidenceSourceType.LOGS,
        source_file_id=_FILE_ID,
    )


def _zone(case) -> FocusZone:
    return focus_zone(*selections(case))


async def test_a_vouched_present_reading_moves_currency_to_current():
    eng, case = _engine(), _ranged_case()
    assert assess_symptom_currency(case) == SymptomCurrency.STALE, "premise"
    assert _zone(case) == FocusZone.CAUSE_STALE, "premise"
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    await _apply(
        eng, case, _DSU(evidence_to_add=[_present_row(f"{stamp} ERROR checkout 500")])
    )

    row = case.evidence[-1]
    assert row.extract.startswith(stamp)
    assert is_vouched(row.coverage_source), row.coverage_source
    assert assess_symptom_currency(case) == SymptomCurrency.CURRENT
    assert _zone(case) == FocusZone.CAUSE


@pytest.mark.parametrize(
    "extract",
    [
        "ERROR checkout 500: upstream connect refused",
        datetime.now(UTC).strftime("%b %e %H:%M:%S")
        + " web01 app[12]: ERROR checkout 500",
    ],
    ids=["no-stamp", "unvouched-stamp"],
)
async def test_an_undated_or_unvouched_reading_leaves_it_stale(extract):
    eng, case = _engine(), _ranged_case()
    assert assess_symptom_currency(case) == SymptomCurrency.STALE, "premise"

    await _apply(eng, case, _DSU(evidence_to_add=[_present_row(extract)]))

    row = case.evidence[-1]
    assert row.extract == extract, "premise: the row was filed"
    assert not is_vouched(row.coverage_source)
    assert assess_symptom_currency(case) == SymptomCurrency.STALE
    assert _zone(case) == FocusZone.CAUSE_STALE


# ---------------------------------------------------------------------------
# The added text states the principle, not a scenario
# ---------------------------------------------------------------------------

#: The 3319 scenario words, and the names of services and tools (ruling Q2).
_SCENARIO_WORDS = re.compile(
    r"\b(?:cert|certificates?|dns|acme|letsencrypt|certbot|cron|logrotate|"
    r"kubernetes|k8s|systemd)\b",
    re.I,
)


@pytest.mark.parametrize(
    "text",
    [
        lambda: _LOOK_BACK,
        _inquiry_step,
        lambda: _zone_1_question(DEFAULT_GIVEN),
        lambda: _get_diagnosis_focus_emphasis(FocusZone.CAUSE_STALE),
        lambda: _get_diagnosis_focus_emphasis(FocusZone.VERIFY),
        lambda: _symptom_currency_note(_stale_case(), "symptom_verified"),
        lambda: _section(
            _flat(INVESTIGATION_BASE), "ONE PRIMARY ASK", "GRACEFUL PIVOT"
        ),
        lambda: FALLBACK_CHANGE_QUESTION,
    ],
    ids=[
        "look_back",
        "inquiry_step",
        "zone_1",
        "cause_stale",
        "verify",
        "stale_note",
        "primary_ask",
        "fallback_inquiry",
    ],
)
def test_the_added_text_states_the_principle_not_a_scenario(text):
    assert text().strip(), "premise"
    assert not _SCENARIO_WORDS.findall(text())
