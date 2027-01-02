"""#3726: a model that is shown the reply schema in ``response_format`` is not sent
it again as text, and the answer after a gathering step, which can open no file,
gives the room to the case's files. Every other receiver, and every other step,
is sent what it was before.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import random
import re
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from freezegun import freeze_time

from faultmaven.core.investigation.kb_prompt import PromptSection
from faultmaven.core.investigation.milestone_engine import turn_generation
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.prompts import fence
from faultmaven.core.investigation.prompts.context_builder import assembly, evidence
from faultmaven.core.investigation.prompts.templates import assembly as templates
from faultmaven.core.investigation.prompts.templates.assembly import PromptReport
from faultmaven.infrastructure.llm.providers.azure_provider import AzureProvider
from faultmaven.infrastructure.llm.providers.base import ProviderConfig
from faultmaven.infrastructure.llm.providers.registry import (
    ProviderRegistry,
    ProviderState,
)
from faultmaven.infrastructure.llm.router import LLMRouter
from faultmaven.models.interfaces import ToolResult
from faultmaven.modules.agent.tools.base import KbCitations
from faultmaven.modules.case.contracts import (
    CaseState,
    MessageRowKind,
    append_message_row,
)
from faultmaven.modules.case.domain.models.documentation import JournalEntry
from faultmaven.utils import model_context
from faultmaven.utils.token_estimation import estimate_tokens
from tests.eval.prompt_composition import replay, scores
from tests.model_content import disabled_redaction
from tests.unit.core.investigation.prompts.evidence_fill_cases_3683 import (
    NOW,
    case,
    file,
    row,
)
from tests.unit.core.investigation.prompts.test_prompt_composition_set_3647 import (
    _files,
    _output,
)
from tests.unit.core.investigation.test_answer_after_gathering_3625 import (
    _SEARCH_TOOL,
    FINISH,
    SEARCH,
    _answer,
    _response,
)
from tests.utils import sanitize_pii_pinned

pytestmark = pytest.mark.unit

#: How the reply schema's text starts.
SCHEMA_TEXT = "You MUST respond with valid JSON matching this exact schema:"
#: The tokens of a diagnosis reply's schema.
ROOM = 16_544
RANK = (scores.ABSENT, scores.GROUPED, scores.NAMED, scores.CUT, scores.WHOLE)
#: One that holds a file longer than the item cap, and some shown by name only.
TURN = 20


class KeepsText(AzureProvider):
    """A receiver not known to show its model a strict format's schema."""

    def shows_strict_schema(self, model=None):
        return False


SCENARIOS = ("gathers", "no tools", "terminal")


def _count(text: str) -> int:
    return estimate_tokens(text, provider=replay.PROVIDER, model=replay.MODEL)


async def _sent(scenario: str, receiver: type) -> list[dict]:
    """A recorded turn through the real engine, router, registry and dispatch: what
    the adapter received, request by request."""
    provider = receiver(
        ProviderConfig(
            name="azure",
            api_key="test-key-not-real",
            base_url="https://example.services.ai.azure.com/openai/v1",
            models=[replay.MODEL],
            default_model=replay.MODEL,
        )
    )
    script = [_response(SEARCH), _response(FINISH)] if scenario == "gathers" else []
    provider._generate = AsyncMock(side_effect=[*script, _answer()])
    llm = ProviderRegistry(settings=None)
    llm._providers, llm._fallback_chain = {"azure": provider}, ["azure"]
    llm._provider_states = {"azure": ProviderState(name="azure")}
    llm._initialized = True
    tools = MagicMock()
    tools.get_all_tools.return_value = []
    tools.execute_tool = AsyncMock(
        return_value=ToolResult(success=True, data="labels: app=frontend")
    )
    moment = replay.case_at(TURN)
    if scenario == "terminal":
        ended = {"state": CaseState.RESOLVED, "resolved_at": datetime.now(timezone.utc)}
        moment = moment._replace(case=moment.case.model_copy(update=ended))
    with (
        patch("faultmaven.infrastructure.llm.router.get_registry", return_value=llm),
        patch(
            "faultmaven.config.role_routing.resolve_role",
            lambda *a, **k: SimpleNamespace(
                provider="azure", model=replay.MODEL, pinned=False, own_model=False
            ),
        ),
        patch.object(fence, "mint_token", lambda: replay.FENCE),
        patch.object(
            turn_generation,
            "_route_toolless_turn_single_shot",
            lambda *a, **k: scenario != "gathers",
        ),
        patch.object(turn_generation, "_should_force_tools", lambda *a, **k: False),
        freeze_time(moment.now, real_asyncio=True),
        # The files are compared as sent, not as placeholders (the cloud job's).
        sanitize_pii_pinned(False),
    ):
        router = LLMRouter()
        engine = MilestoneEngine(
            llm_provider=router, repository=MagicMock(), investigation_tools=tools
        )
        generator = engine.generator
        generator.build_da_tool_schemas = lambda allowed: [_SEARCH_TOOL]
        generator.given_tools = lambda allowed: frozenset({"search_file"})
        generator.build_tool_context = AsyncMock(
            return_value=SimpleNamespace(kb_citations=KbCitations())
        )
        await turn_generation._generate_turn_response(
            tools,
            router,
            MagicMock(),
            generator,
            case=moment.case,
            redaction_ctx=disabled_redaction(),
            intent_data={"query_mode": "directed_analysis"},
            user_id="user_1",
            user_message=moment.message,
            bare_resolve_decline=False,
        )
    return [call.kwargs for call in provider._generate.await_args_list]


def _states(text: str) -> dict:
    return scores.files_shown(text, replay.case_at(TURN))


@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_only_a_receiver_shown_the_schema_is_spared_its_text(scenario):
    shown = await _sent(scenario, AzureProvider)
    kept = await _sent(scenario, KeepsText)

    before, found, text = kept[-1]["prompt"].partition(SCHEMA_TEXT)
    assert found and "agent_response" in text
    answer = shown[-1]
    assert SCHEMA_TEXT not in answer["prompt"]
    shape = answer["response_format"]["json_schema"]
    assert shape["strict"] is True and "agent_response" in json.dumps(shape["schema"])
    # Nothing else differs, but for the answer after a gathering step.
    assert shown[:-1] == kept[:-1]
    assert (answer["prompt"] == before) is (scenario != "gathers")


async def test_the_room_goes_to_the_files_of_the_answer_after_gathering():
    answer = (await _sent("gathers", AzureProvider))[-1]["prompt"]
    kept = (await _sent("gathers", KeepsText))[-1]["prompt"]

    assert _count(answer) <= _count(kept), "never a larger request"
    before, after = _states(kept.partition(SCHEMA_TEXT)[0]), _states(answer)
    assert scores.NAMED in before.values()
    assert set(after.values()) == {scores.WHOLE}
    files = {f.file_id: f for f in replay.case_at(TURN).case.uploaded_files}
    short = [files[i].structural_index for i, s in before.items() if s != scores.WHOLE]
    assert max(map(len, short)) > evidence.EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM


def unused_room_off():
    """Builds leave the room that nothing uses empty (#3737), as on a step that can
    search a file. ``create``: a build from before that change does not ask."""
    searches = lambda *_: ["search_file"]
    return patch.object(templates, "present", searches, create=True)


def _grown(moment, room=ROOM):
    """The prompt's growth in tokens, and each file's state, from the build without
    any room to the one with it."""
    build = lambda **kw: replay.prompt_for(
        moment, processing_mode="directed_analysis", **kw
    )
    with unused_room_off():
        plain = build()
    roomy = build(files_room=room)
    states = [list(scores.files_shown(p, moment).values()) for p in (plain, roomy)]
    return _count(roomy) - _count(plain), *states


def _sizes(*groups):
    """Each of ``groups``: a turn, how many files it sent, their characters."""
    return [(turn, chars) for turn, n, chars in groups for _ in range(n)]


def _drawn(seed: int) -> tuple[list, int]:
    """Files of mixed sizes, many on the previous turn or on this one, which is
    the eighth, and a room."""
    draw = random.Random(seed)
    small, large = draw.choice([200, 500, 900]), draw.choice([3_900, 9_000, 15_000])
    groups = [(turn, draw.randint(0, 4), small) for turn in range(1, 6)]
    groups += [(6, draw.randint(0, 12), draw.choice([small, large]))]
    groups += [(7, draw.randint(0, 25), draw.choice([small, large]))]
    groups += [(8, draw.choice([0, 1, 6, 30]), size) for size in (small, large)]
    return _sizes(*groups), draw.choice([400, 2_983, 11_248, ROOM])


def _quote(n: int, times: int) -> str:
    """As the prompt shows it, which strips it."""
    return " ".join([f"worker-{n} refused {n * 7_919} calls"] * times)


def _told(a_case, seed: int) -> list[PromptSection]:
    """Gives the case a conversation and a journal; returns runbook sections."""
    draw = random.Random(seed)
    words = lambda most: " ".join(f"word{draw.randint(0, 999)}" for _ in range(most))
    for turn in range(1, a_case.current_turn):
        for kind in (MessageRowKind.USER_TURN, MessageRowKind.AGENT_ANSWER):
            text = words(draw.choice([10, 150, 900]))
            append_message_row(a_case, kind, text, turn_number=turn)
    a_case.investigation_journal = [
        JournalEntry(turn=1, entry_type="finding", content=words(20))
        for _ in range(draw.choice([5, 60]))
    ]
    return [
        PromptSection(
            f"kb{n}", f"[kb{n}] Runbook {n} (global)\n{words(size)}", {"n": n}
        )
        for n, size in enumerate(draw.choices([100, 600, 1_500], k=2), start=1)
    ]


def _built(a_case, **options) -> SimpleNamespace:
    """The answer's prompt, what is in it beside the evidence section, the runbook
    sections it says it shows, and its report."""
    runbooks, report = [], PromptReport()
    prompt = replay.prompt_for(
        replay.Moment(a_case, "What next?", NOW),
        processing_mode="directed_analysis",
        kb_rendered=runbooks,
        prompt_report=report,
        **options,
    )
    before, rest = prompt.split(f'<evidence_collected fence="{replay.FENCE}">')
    _, after = rest.split(f'</evidence_collected fence="{replay.FENCE}">')
    return SimpleNamespace(
        prompt=prompt, others=(before, after), runbooks=runbooks, report=report
    )


def _shown(prompt: str, a_case) -> dict:
    """How fully the prompt shows each file, this turn's too, and each row: with
    its quote, without, or not at all."""
    sent = [
        f for f in a_case.uploaded_files if f.uploaded_at_turn == a_case.current_turn
    ]
    later = {"current_turn": a_case.current_turn + 1, "uploaded_files": sent}
    found = {}
    for part in (a_case, a_case.model_copy(update=later)):
        states = scores.files_shown(prompt, replay.Moment(part, "", NOW))
        found |= {key: RANK.index(state) for key, state in states.items()}
    for ev in a_case.evidence:
        found[ev.evidence_id] = (ev.evidence_id in prompt) + (ev.extract in prompt)
    return found


@pytest.mark.parametrize(
    "turn,sizes,room",
    [
        pytest.param(3, _sizes((1, 12, 500), (2, 25, 3_600)), 11_248, id="previous"),
        pytest.param(3, _sizes((1, 12, 500), (3, 30, 3_900)), ROOM, id="this turn"),
        pytest.param(3, _sizes((1, 12, 500), (3, 30, 3_900)), 2_983, id="less room"),
        pytest.param(95, [(n, 15_000 if n < 4 else 700) for n in range(1, 94)], ROOM),
        *[pytest.param(8, *_drawn(seed), id=f"drawn {seed}") for seed in range(40)],
    ],
)
@pytest.mark.parametrize("target", [None, 28_000], ids=["default", "smaller"])
def test_the_room_changes_the_evidence_section_alone_and_nothing_there_is_lost(
    monkeypatch, target, turn, sizes, room
):
    """Rows cite every third earlier file, but for the three built cases, where
    the room once let large files take the place of small ones."""
    resolve = model_context.resolve_model_budget
    if target:
        smaller = lambda *a: dataclasses.replace(resolve(*a), prompt_target=target)
        monkeypatch.setattr(model_context, "resolve_model_budget", smaller)
    files = [file(n, sent, _output(n, size)) for n, (sent, size) in enumerate(sizes, 1)]
    quotes = [_quote(n, 9) for n in range(len(files))]
    rows = [
        row(n + 1, source, extract=quotes[n])
        for n, source in enumerate(files)
        if turn > 3 and n % 3 == 0 and source.uploaded_at_turn < turn
    ]
    a_case = case(turn, files, [*rows, row(999, None, extract="The pool is full.")])
    sections = _told(a_case, seed=room + len(sizes))
    options = dict(kb_results=sections, gathered_results=("ok",))
    with unused_room_off():
        plain = _built(a_case, **options)
    roomy = _built(a_case, files_room=room, **options)

    assert roomy.others == plain.others and roomy.runbooks == plain.runbooks
    plain, roomy = plain.prompt, roomy.prompt
    before, after = _shown(plain, a_case), _shown(roomy, a_case)
    assert {key: after[key] for key in before if after[key] < before[key]} == {}
    unused = max(0, (target or 32_000) - 256 - _count(plain))
    assert _count(roomy) - _count(plain) <= room + unused


def test_the_quotes_still_missing_are_bought_last_and_the_report_counts_the_rest():
    files = [file(n, 3, _output(n, 400)) for n in range(1, 16)]
    files += [file(n, 9, _output(n, 9_000)) for n in range(16, 20)]
    rows = [row(n, files[n % 15], extract=_quote(n, 24)) for n in range(1, 46)]
    a_case = case(10, files, rows)
    missing, cut = [], []
    for room in (0, 22_000, 28_000):
        built = _built(a_case, files_room=room)
        missing.append([ev.extract for ev in rows if ev.extract not in built.prompt])
        cut.append(built.report.allocation.sections.get("evidence"))

        states = scores.files_shown(built.prompt, replay.Moment(a_case, "", NOW))
        assert (set(states.values()) == {scores.WHOLE}) is (room > 0)

    assert len(missing[0]) > len(missing[1]) > len(missing[2]) == 0
    assert cut[2] is None
    assert cut[1].natural - cut[1].allotted >= sum(map(_count, missing[1]))


def _large_files_this_turn():
    """Five large files sent this turn, and two from earlier ones sent again, each
    cited by a row."""
    again = [file(n, 1, _output(n, 3_600)) for n in (1, 2)]
    for uf in again:
        uf.mark_resubmitted(3)
    files = [*again, *[file(n, 3, _output(n, 3_600)) for n in range(3, 8)]]
    rows = [row(n, uf, extract=_quote(n, 3)) for n, uf in enumerate(again, 1)]
    return case(3, files, rows)


def test_the_room_shows_more_of_this_turns_files_in_full():
    a_case = _large_files_this_turn()
    plain, roomy = (_built(a_case, files_room=n).prompt for n in (0, ROOM))

    before, after = _shown(plain, a_case), _shown(roomy, a_case)
    whole = RANK.index(scores.WHOLE)
    files = [uf.file_id for uf in a_case.uploaded_files]
    assert 0 < [before[i] for i in files].count(whole) < len(files)
    assert [after[i] for i in files] == [whole] * len(files)
    assert all(after[key] >= before[key] for key in before)


def test_no_row_says_a_file_is_not_shown_when_the_room_shows_it():
    a_case = _large_files_this_turn()
    marked = []
    for room in (0, ROOM):
        prompt = _built(a_case, files_room=room).prompt
        rows = re.findall(r'<evidence [^>]*id="ev_[^>]*>', prompt)
        assert len(rows) == 2
        marked.append(['text="not shown"' in opening for opening in rows])
    assert marked == [[True, True], [False, False]]


def test_the_record_and_the_log_hold_the_target_with_the_room(caplog):
    logger = "faultmaven.core.investigation.prompts.templates.assembly"
    caplog.set_level(logging.DEBUG, logger=logger)
    a_case = _large_files_this_turn()
    targets = [
        _built(a_case, files_room=n).report.allocation.target_tokens for n in (0, ROOM)
    ]
    assert targets[1] - targets[0] == ROOM
    lines = [r for r in caplog.records if r.getMessage() == "prompt_budget_ok"]
    assert [line.prompt_target for line in lines] == targets


def test_the_sections_are_sized_on_the_head_without_the_room():
    sized, allocate = [], assembly._allocate_sections

    def spy(**kwargs):
        sized.append(kwargs["evidence_head_chars"])
        return allocate(**kwargs)

    with patch.object(assembly, "_allocate_sections", spy):
        _built(_large_files_this_turn(), files_room=ROOM)
    *_, plain, roomy = sized
    assert roomy == plain > 0


def test_a_cut_file_is_shown_whole_up_to_four_item_caps(monkeypatch):
    moment = _files(_output(1, 14_000), _output(2, 17_500))
    assert _grown(moment)[1:] == ([scores.CUT] * 2, [scores.WHOLE, scores.CUT])
    monkeypatch.setattr(evidence, "EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM", 5_000)
    assert _grown(moment)[2] == [scores.WHOLE] * 2


def test_the_previous_turns_cut_file_is_first_then_the_smallest():
    moment = _files(_output(1, 9_000), _output(2, 6_000), _output(3, 14_000))
    shown = [_grown(moment, room)[2] for room in range(1_000, 12_000, 500)]
    order = [scores.WHOLE in s and s.index(scores.WHOLE) for s in shown]
    assert next(i for i in order if i is not False) in (1, 2)
    full = [tuple(s) for s in shown if s[2] == scores.WHOLE]
    assert full[0] == (scores.CUT, scores.CUT, scores.WHOLE)
    assert (scores.CUT, scores.WHOLE, scores.WHOLE) in full


def test_a_small_window_clamps_the_room(monkeypatch):
    moment = _files(*[_output(turn, 9_000) for turn in range(1, 13)])
    with unused_room_off():
        plain = _count(replay.prompt_for(moment, processing_mode="directed_analysis"))
    resolve = model_context.resolve_model_budget
    for left in (0, 4_000):
        monkeypatch.setattr(
            model_context,
            "resolve_model_budget",
            lambda *a, **kw: dataclasses.replace(
                resolve(*a, **kw), prompt_budget=plain + left
            ),
        )
        growth, *_ = _grown(moment)
        assert growth <= left
        assert (growth > 2_000) is (left > 0)
