"""A case's two runbook switches, and what its investigation then searches.

The bar: with runbooks off, no turn offers the model a runbook search, searches
for it, or shows it a section or a pointer; with the built-in ones off, the
search leaves them out; and when what to leave out is not known, nothing is
searched. The user's own question about the knowledge base is not the
investigation, and is answered in every mode. The turns run the real engine and
the real ``kb_qa`` adapter; only the store and the model call are doubles.
"""

from __future__ import annotations

import functools
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from faultmaven.config.settings import KnowledgeSettings
from faultmaven.core.investigation.kb_tool_citations import settle_reply_sources
from faultmaven.core.investigation.milestone_engine import retrieval_scope
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.milestone_engine.response_synthesis import (
    is_agent_response_synthesized,
)
from faultmaven.core.investigation.milestone_engine.structured_output import (
    _synthesize_agent_response,
)
from faultmaven.core.investigation.prompts.templates import blocks, diagnosis
from faultmaven.core.investigation.prompts.templates.assembly import (
    get_prompt_for_case,
)
from faultmaven.core.investigation.schemas import InvestigationResponse_Diagnosis
from faultmaven.infrastructure.llm.providers import StopReason
from faultmaven.modules.agent.tools.base import KbCitations
from faultmaven.modules.case.contracts import CaseState, TurnRunbooks
from faultmaven.modules.case.domain.services.case_service import CaseService
from tests.case_builders import inquiry_case, make_case
from tests.model_content import disabled_redaction
from tests.unit.core.investigation.prompts import (
    evidence_fill_cases_3683 as prompt_cases,
)
from tests.unit.core.investigation.test_kb_pointers import (
    CAN_SEARCH,
    FIX,
    _case,
    _registry,
    _source,
)
from tests.unit.core.investigation.test_kb_turn_search import (
    BLOCK,
    STATEMENT,
    _chunk,
    _investigating,
    _turn,
)
from tests.unit.core.investigation.test_terminal_qa_tools_1964 import (
    DEFAULT_SIX,
    FakeRegistry,
    ScriptedProvider,
    answer,
    run_terminal_qa,
    terminal_case,
    terminal_engine,
)

pytestmark = pytest.mark.unit

NONE = {"use_runbooks": False}
OWN = {"use_builtin_runbooks": False}
BUILTIN = ["kb_0123456789ab", "kb_ba9876543210"]


def _switched(case, **switches):
    for name, value in switches.items():
        setattr(case, name, value)
    return case


#: What may still name runbooks when the case has none to search: FaultMaven's
#: description of itself, the fence rule's examples of quoted text, and the
#: runbook a resolved case can be made into. None is an instruction to use one.
STANDING = set(
    "\n".join(
        (
            blocks._ADVISOR_ROLE_CONSTRAINT,
            blocks._SELF_REFERENCE_RULE,
            blocks.AGENT_META_INSTRUCTIONS,
            blocks._PROMPT_FENCE_RULE,
            diagnosis._CHAIN_EMISSION_BLOCK,
        )
    ).splitlines()
)
STANDING |= {line.removeprefix("- ") for line in STANDING}


def _runbook_lines(prompt) -> list[str]:
    """The prompt's lines that name runbooks or the knowledge base, but ``STANDING``."""
    named = re.compile(r"runbook|knowledge.?base|knowledge_context|kb_qa|\bKB\b", re.I)
    lines = (x.removeprefix("- ") for x in prompt.splitlines())
    return [x for x in lines if named.search(x) and x not in STANDING]


def _record(result):
    return result["case_updated"].turn_history[-1].runbooks


@pytest.mark.parametrize(
    ("use_runbooks", "use_builtin_runbooks", "expected"),
    [
        (True, True, "all"),
        (True, False, "own"),
        (False, True, "none"),
        (False, False, "none"),
    ],
)
def test_the_two_switches_read_as_one_of_three(
    use_runbooks, use_builtin_runbooks, expected
):
    case = make_case(
        use_runbooks=use_runbooks, use_builtin_runbooks=use_builtin_runbooks
    )
    assert case.runbook_use == expected


class TestRunbooksOff:
    @pytest.mark.parametrize(
        "kwargs", [{}, CAN_SEARCH], ids=["cannot search", "can search"]
    )
    @pytest.mark.parametrize(
        "build",
        [lambda: _case([_source("rb_a")]), lambda: inquiry_case(statement=STATEMENT)],
        ids=["investigating", "inquiry"],
    )
    async def test_a_turn_has_no_runbook_in_it(self, build, kwargs):
        """The same turn with the switch on does, so the switch decides it."""
        on = _registry(_chunk("rb_a", text=FIX))
        _, prompt = await _turn(build(), on, **kwargs)
        assert "kb_qa" in prompt or BLOCK in prompt, "premise"
        assert len(_runbook_lines(prompt)) > 5, "premise"

        off = _registry(_chunk("rb_a", text=FIX))
        result, prompt = await _turn(_switched(build(), **NONE), off, **kwargs)
        assert _runbook_lines(prompt) == [] and BLOCK not in prompt
        assert off.executed == []
        off.store.hybrid_search.assert_not_awaited()
        off.store.read_documents.assert_not_awaited()
        record = _record(result)
        assert (record.use, record.withheld) == ("none", "off")
        assert (record.offered, record.searches) == (False, 0)

    async def test_an_engine_with_no_tools_has_none_to_search_either(self):
        """Whatever the switch says: the engine's own search needs the tools too."""
        _, prompt = await _turn(_investigating(), None)
        assert _runbook_lines(prompt) == []

    @pytest.mark.parametrize("tools", ["no knowledge base", "none", "carried"])
    @pytest.mark.parametrize("mode", prompt_cases.MODES)
    @pytest.mark.parametrize("stage", prompt_cases.STAGES)
    def test_no_stage_or_mode_mentions_them(self, stage, mode, tools):
        """The results a failed tool call left are introduced by a line that says what
        a knowledge-base or web result is; it instructs nothing about runbooks."""
        build = functools.partial(get_prompt_for_case, runbooks=False)
        with patch.object(prompt_cases, "get_prompt_for_case", build):
            prompt = prompt_cases.fixed_prompt(stage, mode, tools)
        lines = [x for x in _runbook_lines(prompt) if "TOOL RESULTS FROM" not in x]
        assert lines == []
        if stage == "inquiry":
            task = prompt.split("YOUR TASK (when")[1].split("ON SUBSEQUENT TURNS")[0]
            assert re.findall(r"^(\d)\. ", task, re.M) == ["1", "2", "3", "4"]
            assert "beside step 2's relief sentence" in prompt
            assert prompt.count("tep 4's question") == 2

    async def test_the_model_is_sent_every_tool_but_the_search(self):
        engine = MilestoneEngine(
            MagicMock(), MagicMock(), investigation_tools=FakeRegistry(*DEFAULT_SIX)
        )
        allowed = engine.generator.allowed_tools(
            await engine.generator.why_no_runbook_search(
                _switched(_investigating(), **NONE)
            )
        )
        sent = engine.generator.build_da_tool_schemas(allowed=allowed)
        assert {t["function"]["name"] for t in sent} == set(DEFAULT_SIX) - {"kb_qa"}

    @pytest.mark.parametrize("state", [CaseState.CLOSED, CaseState.RESOLVED])
    async def test_nor_is_a_question_on_a_finished_case(self, state):
        offered = {}
        for name, switches in (("on", {}), ("off", NONE)):
            provider = ScriptedProvider(answer())
            engine, _ = terminal_engine(provider, FakeRegistry(*DEFAULT_SIX))
            await run_terminal_qa(engine, _switched(terminal_case(state), **switches))
            offered[name] = provider.offered()
        assert offered["on"] - offered["off"] == {"kb_qa"}

    async def test_a_reader_that_forgets_the_switch_is_refused(self):
        """The tool context has no scope, so the search itself refuses."""
        registry = _registry(_chunk("rb_a", text=FIX))
        engine = MilestoneEngine(MagicMock(), MagicMock(), investigation_tools=registry)
        context = await engine.generator.build_tool_context(
            _switched(_investigating(), **NONE),
            user_id="u",
            redaction_ctx=disabled_redaction(),
            given_tools=frozenset({"kb_qa"}),
        )
        result = await registry.execute_tool("kb_qa", {"question": "lag"}, context)
        assert not result.success
        assert await registry._kb_qa.find_used([("rb_a", FIX)], context) == []
        registry.store.hybrid_search.assert_not_awaited()
        registry.store.read_documents.assert_not_awaited()


class TestBuiltInsOff:
    @staticmethod
    async def _scope(case, knowledge_service):
        return await retrieval_scope.investigation_scope(
            case,
            team_service=None,
            share_repository=None,
            knowledge_service=knowledge_service,
        )

    async def test_the_whole_scope_leaves_them_out(self):
        knowledge = SimpleNamespace(
            builtin_document_ids=AsyncMock(return_value=BUILTIN)
        )
        everything = await self._scope(_investigating(), knowledge)
        knowledge.builtin_document_ids.assert_not_awaited()
        own = await self._scope(_switched(_investigating(), **OWN), knowledge)
        assert own == {"$and": [everything, {"parent_document_id": {"$nin": BUILTIN}}]}

    async def test_the_turns_search_gets_that_scope(self):
        """Unwired, ``own`` would search nothing on every turn, in silence."""
        registry = _registry(_chunk("rb_a", text=FIX))
        knowledge = MagicMock()
        knowledge.builtin_document_ids = AsyncMock(return_value=BUILTIN)
        engine = MilestoneEngine(
            MagicMock(),
            MagicMock(),
            investigation_tools=registry,
            knowledge_service=knowledge,
        )
        context = await engine.generator.build_tool_context(
            _switched(_investigating(), **OWN),
            user_id="u",
            redaction_ctx=disabled_redaction(),
            given_tools=frozenset({"kb_qa"}),
        )
        await registry.execute_tool("kb_qa", {"question": "lag"}, context)
        searched = registry.store.hybrid_search.await_args.kwargs["where"]
        assert {"parent_document_id": {"$nin": BUILTIN}} in searched["$and"]

    async def test_with_none_loaded_there_is_nothing_to_leave_out(self):
        """ChromaDB refuses an empty list."""
        knowledge = SimpleNamespace(builtin_document_ids=AsyncMock(return_value=[]))
        everything = await self._scope(_investigating(), knowledge)
        assert (
            await self._scope(_switched(_investigating(), **OWN), knowledge)
            == everything
        )

    @pytest.mark.parametrize(
        "knowledge",
        [
            None,
            SimpleNamespace(
                builtin_document_ids=AsyncMock(side_effect=RuntimeError("db down"))
            ),
        ],
        ids=["no knowledge service", "read failed"],
    )
    async def test_when_they_cannot_be_listed_nothing_is_searched(self, knowledge):
        """Never the whole scope: that would search what the case leaves out."""
        case = _switched(_investigating(), **OWN)
        assert await self._scope(case, knowledge) is None


def _knowledge(**answers):
    answers = {"builtin_document_ids": BUILTIN, "holds_any": True, **answers}
    return SimpleNamespace(
        **{
            name: (
                AsyncMock(side_effect=a)
                if isinstance(a, Exception)
                else AsyncMock(return_value=a)
            )
            for name, a in answers.items()
        }
    )


DOMAINS = "knowledge base holds is troubleshooting runbooks for"


class TestNothingElseToSearch:
    """``own`` on an account with no runbook of its own, the first state of every
    new user: a search could find nothing, so nobody is asked to make one."""

    @pytest.mark.parametrize(
        ("knowledge", "why"),
        [
            (_knowledge(holds_any=False), "empty"),
            (_knowledge(holds_any=RuntimeError("store down")), "unread"),
            (_knowledge(builtin_document_ids=RuntimeError("db down")), "unread"),
        ],
        ids=["none", "store unread", "built-in ids unread"],
    )
    @pytest.mark.parametrize(
        "kwargs", [{}, CAN_SEARCH], ids=["cannot search", "can search"]
    )
    async def test_the_turn_goes_as_with_runbooks_off(self, knowledge, why, kwargs):
        registry = _registry(_chunk("rb_a", text=FIX))
        case = _switched(_case([_source("rb_a")]), **OWN)
        result, prompt = await _turn(case, registry, knowledge=knowledge, **kwargs)
        assert _runbook_lines(prompt) == [] and BLOCK not in prompt
        assert registry.executed == []
        registry.store.read_documents.assert_not_awaited()
        record = _record(result)
        assert (record.use, record.withheld, record.offered) == ("own", why, False)

    async def test_one_runbook_of_their_own_brings_the_search_back(self):
        registry = _registry(_chunk("rb_a", text=FIX))
        knowledge = _knowledge()
        case = _switched(_case([_source("rb_a")]), **OWN)
        result, prompt = await _turn(case, registry, knowledge=knowledge, **CAN_SEARCH)
        assert "kb_qa" in prompt and BLOCK in prompt
        assert (_record(result).withheld, _record(result).offered) == ("", True)
        asked = knowledge.holds_any.await_args.args[0]
        assert {"parent_document_id": {"$nin": BUILTIN}} in asked["$and"]

    async def test_a_question_on_a_finished_case(self):
        provider = ScriptedProvider(answer())
        engine, _ = terminal_engine(provider, FakeRegistry(*DEFAULT_SIX))
        engine.deps.knowledge_service = _knowledge(holds_any=False)
        case = _switched(terminal_case(CaseState.RESOLVED), **OWN)
        await run_terminal_qa(engine, case)
        assert provider.offered() and "kb_qa" not in provider.offered()

    @pytest.mark.parametrize(("switches", "told"), [({}, True), (OWN, False)])
    async def test_the_prompt_lists_the_built_in_domains_only_when_searched(
        self, switches, told
    ):
        case = _switched(inquiry_case(statement=STATEMENT), **switches)
        _, prompt = await _turn(case, _registry(), knowledge=_knowledge(), **CAN_SEARCH)
        assert "kb_qa" in prompt, "premise"
        assert (DOMAINS in " ".join(prompt.split())) is told


class TestTheTurnsRecord:
    async def test_a_turn_the_engine_searched_for(self):
        result, _ = await _turn(
            _investigating(), _registry(_chunk("rb_best")), used=["kb1", "kb9"]
        )
        assert _record(result).model_dump() == {
            "use": "all",
            "withheld": "",
            "offered": False,
            "engine_searched": True,
            "searches": 1,
            "shown": 1,
            "declared": 2,
            "refused": 1,
            "pointers_listed": 0,
            "pointers_read": 0,
        }

    async def test_a_turn_that_can_search(self):
        registry = _registry(_chunk("rb_a", text=FIX))
        result, _ = await _turn(_case([_source("rb_a")]), registry, **CAN_SEARCH)
        record = _record(result)
        assert record.offered and not record.engine_searched
        assert (record.pointers_listed, record.pointers_read) == (1, 0)

    async def test_a_reply_the_engine_wrote_declares_nothing(self):
        """What was in front of the model still counts."""
        reply = InvestigationResponse_Diagnosis(
            agent_response="", state_updates={}, kb_sections_used=["kb1"]
        )
        reply = _synthesize_agent_response(reply, StopReason.STOP)
        assert is_agent_response_synthesized(reply), "premise"
        record = TurnRunbooks()
        citations = KbCitations(in_reply=frozenset({"kb1", "kb2"}))
        settle_reply_sources(reply, [], citations, record)
        assert (record.shown, record.declared, record.refused) == (2, 0, 0)

    async def test_it_survives_the_stored_form(self):
        result, _ = await _turn(_investigating(), _registry(_chunk("rb_best")))
        turn = result["case_updated"].turn_history[-1]
        again = type(turn)(**turn.model_dump(mode="json"))
        assert again.runbooks == turn.runbooks
        before = {**turn.model_dump(mode="json")}
        del before["runbooks"]
        assert type(turn)(**before).runbooks is None


def test_the_shipped_default_searches_only_the_users_own(monkeypatch):
    """The built-in runbooks are an optional extra (owner, 2027-01-02)."""
    for name in ("RUNBOOKS", "BUILTIN_RUNBOOKS"):
        monkeypatch.delenv(f"INVESTIGATION_{name}_DEFAULT", raising=False)
    shipped = KnowledgeSettings(_env_file=None)
    service = CaseService(MagicMock(), settings=SimpleNamespace(knowledge=shipped))
    bare = CaseService(MagicMock())
    expected = {"use_runbooks": True, "use_builtin_runbooks": False}
    assert service.runbook_defaults == bare.runbook_defaults == expected


@pytest.mark.parametrize("use", [True, False])
@pytest.mark.parametrize("builtin", [True, False])
async def test_a_new_case_starts_from_the_deployments_default(use, builtin):
    repository = MagicMock()
    repository.save = AsyncMock(side_effect=lambda case: case)
    repository.list = AsyncMock(return_value=([], 0))
    settings = SimpleNamespace(
        case=SimpleNamespace(max_per_user=100),
        knowledge=SimpleNamespace(
            investigation_runbooks_default=use,
            investigation_builtin_runbooks_default=builtin,
        ),
    )
    service = CaseService(repository, settings=settings)
    case = await service.create_case(title="Lag", owner_id="u1")
    assert (case.use_runbooks, case.use_builtin_runbooks) == (use, builtin)
