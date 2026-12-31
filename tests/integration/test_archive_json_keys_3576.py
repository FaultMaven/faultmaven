"""The keys inside the JSON of an archived case are classified (#3576).

``archived_json_keys.txt`` pins them: the fields of each model stored there, and
for a dict with no model the keys its writers put in it, taken from rows that
those writers wrote here. A key written only on a path not run here is not seen.
A failure asks one question of an added key: can it hold an account id, a name or
an address? If it can, leave its path out in ``content_list.py``. Then add the key
to the file, or take a removed one out.

``_FREE`` holds the dicts whose keys no code of ours fixes. In them, and in
every text, an account id is found only if the case knows it, and a name or an
address is not found at all.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from datetime import datetime
from enum import Enum
from itertools import product
from pathlib import Path
from types import NoneType, SimpleNamespace, UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from typing_extensions import get_type_hints, is_typeddict

from faultmaven.container.providers.infrastructure import create_extractors
from faultmaven.core.investigation.causal_graph.pruning import attach_root
from faultmaven.core.investigation.kb_push import TURN_METADATA_KB_PROMPTED
from faultmaven.core.investigation.kb_question import KB_ENTRY_ALSO_PUSHED
from faultmaven.core.investigation.milestone_engine.cause_state import (
    _investigation_confirmation_suggestions,
)
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.milestone_engine.kb_prefetch import KbPrefetcher
from faultmaven.core.investigation.milestone_engine.stage_gates import (
    declined_close_card,
)
from faultmaven.core.investigation.offer_projection import project_offers
from faultmaven.core.investigation.problem_status import hold_premature_absence
from faultmaven.core.investigation.schemas import (
    Attachment,
    InvestigationResponse_Diagnosis,
    TurnPayload,
)
from faultmaven.infrastructure.persistence.models import Base
from faultmaven.models.api import DataType
from faultmaven.models.api_models import IntentType, QueryIntent
from faultmaven.modules.agent.domain.services.investigation_service.clarification import (
    _stored_suggestions,
)
from faultmaven.modules.agent.domain.services.investigation_service.reclassification import (
    EvidenceReclassifier,
)
from faultmaven.modules.agent.domain.services.investigation_service.service import (
    InvestigationService,
)
from faultmaven.modules.agent.domain.services.investigation_service.turn_messages import (
    _append_turn_messages,
)
from faultmaven.modules.case.contracts import (
    Case,
    CaseAction,
    CausalNode,
    Evidence,
    EvidenceNeed,
    Hypothesis,
    NodeType,
    Solution,
    UploadedFile,
)
from faultmaven.modules.case.domain.owned_models.report import RunbookMetadata
from faultmaven.modules.case.infrastructure.archiving.content_list import CASE_CONTENT
from faultmaven.modules.case.infrastructure.postgresql_hybrid_case_repository.rows import (
    _case_record_params,
)
from faultmaven.modules.case.infrastructure.sqlite_case_repository.repository import (
    SQLiteCaseRepository,
)
from faultmaven.modules.preprocessing.classifier import DataClassifier
from faultmaven.modules.preprocessing.preprocessing_service import PreprocessingService
from tests.case_builders import inquiry_case, investigating_case, with_open_offer
from tests.integration.modules.case.case_roundtrip_guard import roundtrip_fixtures
from tests.unit.core.investigation.golden_cases_2636 import _confirmed_case, _declined
from tests.unit.modules.agent.test_clarification_note_turn_record_1660 import (
    _failed_classification,
)

pytestmark = [pytest.mark.integration]

#: Each dict inside a model whose keys our code does not fix: what they are, and
#: whose text the values hold.
_FREE = {
    "CaseOutcome.disagreements": "a verdict and its entry; no text, a turn",
    "CauseOutcome.cited_basis": "the case's node ids; no text, its row ids",
    "CauseOutcome.recheck": "the case's row ids; no text, the engine's codes",
    "FixWindowRecord.cited_basis": "the case's node ids; no text, its row ids",
    "PromptAllocation.journal_omitted": "kinds of journal entry; no text, counts",
    "PromptAllocation.sections": "names of prompt sections; no text, counts",
    "RunbookMetadata.case_context": "nothing writes it; it would be the user's text",
    "StagedCauseWork.updates": "a part of the model's answer; the model's text",
}

#: What a JSON column is a dump of: the field of its table's model with the
#: column's name, or else one of these.
_ROWS = {
    "case_actions": CaseAction,
    "cases": Case,
    "causal_nodes": CausalNode,
    "evidence": Evidence,
    "evidence_needs": EvidenceNeed,
    "hypotheses": Hypothesis,
    "solutions": Solution,
    "uploaded_files": UploadedFile,
}
_DUMPS = {
    "case_messages.metadata.intent_metadata": QueryIntent,
    "reports.metadata": RunbookMetadata,
}

#: The types that hold no key, and those whose arguments are looked into.
_SCALARS = (str, int, float, datetime, NoneType, Enum)
_CONTAINERS = (Union, UnionType, list, tuple, set, frozenset)


class _Keys:
    """The keys found: ``by_place``, a type's name or a path in a column; and
    ``free``, each place with a dict whose keys nothing enforces. A TypedDict is
    one: its keys are recorded by its name, and as written."""

    def __init__(self) -> None:
        self.by_place: dict[str, set[str]] = {}
        self.free: set[str] = set()

    def of_model(self, annotation: Any, place: str) -> None:
        """The fields of each model in ``annotation`` and below it."""
        origin, inner = get_origin(annotation), get_args(annotation)
        name = getattr(annotation, "__name__", "")
        fields: dict[str, Any] = {}
        if annotation is Any or dict in (annotation, origin):
            self.free.add(place)
        elif is_typeddict(annotation):
            self.free.add(place)
            fields = get_type_hints(annotation)
            self.by_place[name] = {*fields}
        elif isinstance(annotation, type) and issubclass(annotation, BaseModel):
            assert annotation.model_config.get("extra") != "allow", annotation
            fields = {k: f.annotation for k, f in annotation.model_fields.items()}
            self.by_place[name] = {*fields, *annotation.model_computed_fields}
        elif origin in (Annotated, Literal):
            inner = inner[:1] if origin is Annotated else ()
        elif origin not in _CONTAINERS and annotation is not ...:
            known = isinstance(annotation, type) and issubclass(annotation, _SCALARS)
            assert known, f"{place}: this test does not know {annotation}"
        for field, its_type in fields.items():
            self.of_model(its_type, f"{name}.{field}")
        for argument in inner:
            self.of_model(argument, place)

    def not_walked(self) -> set[str]:
        """The free places of which no row's keys were read."""
        return {p for p in self.free if not {p, f"{p}[]"} & self.by_place.keys()}

    def of_value(self, value: Any, place: str) -> None:
        """The keys of ``value``, as its model has them or, in a dict without
        one, as they were written."""
        table, _, field = place.replace("cases.metadata.", "cases.").partition(".")
        fields = _ROWS[table].model_fields if table in _ROWS else {}
        if place in _DUMPS or field in fields:
            self.of_model(_DUMPS.get(place) or fields[field].annotation, place)
            if place not in self.free:
                return
        if isinstance(value, list):
            for item in value:
                self.of_value(item, f"{place}[]")
        elif isinstance(value, dict):
            self.by_place.setdefault(place, set()).update(value)
            for key, item in value.items():
                self.of_value(item, f"{place}.{key}")


def _is_json(text: str | None) -> bool:
    try:
        return isinstance(json.loads(text or "0"), (dict, list))
    except ValueError:
        return False


def _log_file(name: str) -> Attachment:
    return Attachment(
        content=b"\n".join(
            b"2026-01-02T03:04:%02dZ ERROR pool exhausted" % n for n in range(30)
        ),
        filename=name,
        content_type="text/plain",
        source_metadata={"source_type": "file_upload"},
    )


async def _written(session: AsyncSession) -> None:
    """Three cases, saved with what the writers of a dict without a model put in
    one. Only the LLM, the knowledge search and the blob store are doubles.

    Not driven, as they write no other key: an aside, a save of output typed in
    chat, and a report or runbook asked for on a closed case."""
    repository = SQLiteCaseRepository(session)
    llm = MagicMock()
    llm.route = AsyncMock(return_value=None)
    engine = MilestoneEngine(llm, repository, investigation_tools=MagicMock())
    engine.generator.generate_structured_output = AsyncMock(
        return_value=InvestigationResponse_Diagnosis(
            agent_response="", state_updates={}
        )
    )
    hit = SimpleNamespace(
        title="Pool", snippet="# Fix\nraise it", score=0.9, parent_document_id="kb_1"
    )
    knowledge = SimpleNamespace(search_knowledge=AsyncMock(return_value=[hit]))
    prefetcher = KbPrefetcher(
        deps=SimpleNamespace(
            knowledge_service=knowledge, team_service=None, share_repository=None
        )
    )

    # What the engine writes on a case outside a turn's own rows.
    case, *_ = roundtrip_fixtures("ent", "org", "creator", "driver")
    await prefetcher.prefetch_kb_context(case, "pool", "symptom")
    problem, root = case.causal_nodes.values()
    above = CausalNode(statement="a leak", node_type=NodeType.ROOT, generated_at_turn=3)
    case.causal_nodes[above.node_id] = above
    (hypothesis,) = case.hypotheses.values()
    attach_root(case, hypothesis, root.node_id, [root.node_id, problem.node_id], 2)
    path = [above.node_id, root.node_id, problem.node_id]
    attach_root(case, hypothesis, above.node_id, path, 3)
    root.record_validated_as_rung(True)
    offered, declined = _confirmed_case(), _declined(_confirmed_case())
    with_open_offer(offered)
    case.last_suggestions = _stored_suggestions(
        case=case,
        clarification=[],
        carried=[],
        follow_ups=[
            *_investigation_confirmation_suggestions(inquiry_case(statement="slow")),
            *project_offers(offered).pair,
            project_offers(declined).reopen_chip,
            project_offers(declined).close_chip,
            declined_close_card("deferred"),
        ],
        offered_turn=3,
        as_of_turn=4,
    )
    (row,) = case.evidence
    row.record_rechecks("ev_1", "the log")
    hold_premature_absence(row)
    case.uploaded_files[0].storage_ref = "blob"
    entry = {**case.kb_context[0], KB_ENTRY_ALSO_PUSHED: True}
    _append_turn_messages(
        agent_response_text="answer",
        turn_meta={TURN_METADATA_KB_PROMPTED: [entry]},
        updated_case=case,
    )
    await repository.save(case)

    preprocessing = PreprocessingService(
        classifier=DataClassifier(), **create_extractors()
    )
    storage = SimpleNamespace(
        store_file=AsyncMock(return_value={"storage_key": "blob"}),
        mark_linked=AsyncMock(return_value=True),
        retrieve_file=AsyncMock(return_value=_log_file("a").content),
    )
    await EvidenceReclassifier(
        repository, storage, preprocessing
    ).reclassify_out_of_band(
        case.case_id,
        row.evidence_id,
        "driver",
        DataType.LOGS_AND_ERRORS,
        caller_reads_case=True,
    )
    committed = asyncio.get_running_loop().create_future()
    committed.set_result(None)
    await engine.runbooks._run_runbook_conversion(
        SimpleNamespace(convert_from_case=AsyncMock(side_effect=RuntimeError)),
        SimpleNamespace(case_id=case.case_id, title="t"),
        "driver",
        "ent",
        committed=committed,
    )

    # One case: a greeting; two files it cannot classify, under no answer; one
    # choice. Another: a close, asked for and confirmed, and a question after it.
    unclear = [_failed_classification(1), _failed_classification(2)]
    for result in unclear:
        result.coverage_source = None
    preprocessing.classify_and_extract = AsyncMock(side_effect=[*unclear, unclear[0]])
    service = InvestigationService(
        milestone_engine=engine,
        case_repository=repository,
        preprocessing_service=preprocessing,
        file_storage_service=storage,
    )

    async def turn(case: Case, query: str, **payload: Any) -> Case:
        await service.process_turn(
            case_id=case.case_id,
            user_id="creator",
            payload=TurnPayload(query=query, **payload),
        )
        return await repository.get(case.case_id)

    open_case, closed = [
        investigating_case(user_id="creator", enterprise_id="ent", symptom="slow")
        for _ in range(2)
    ]
    await repository.save(open_case)
    await repository.save(closed)
    await turn(open_case, "hello")
    files = [_log_file("one.txt"), _log_file("two.txt")]
    after = await turn(open_case, "here they are", attachments=files)
    chosen = after.last_suggestions[0]
    await turn(open_case, chosen["payload"], intent=QueryIntent(**chosen["intent"]))

    ask = QueryIntent(**declined_close_card("deferred")["intent"])
    confirm, _ = project_offers(await turn(closed, "close it", intent=ask)).pair
    confirmed = QueryIntent(**confirm["intent"])
    assert (await turn(closed, confirm["payload"], intent=confirmed)).is_terminal
    await turn(closed, "what was it?")


def test_a_container_that_the_test_does_not_know_is_an_error():
    for unknown in (Mapping[str, str], list[Mapping[str, str]], list):
        with pytest.raises(AssertionError, match="^cases.x: this test does not know"):
            _Keys().of_model(unknown, "cases.x")


async def test_the_keys_in_the_json_of_a_case_are_classified(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cases.db'}")
    keys, json_columns, json_texts = _Keys(), set(), set()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await _written(session)
        async with engine.connect() as conn:
            for name, entry in CASE_CONTENT["tables"].items():
                rows = await conn.exec_driver_sql(f"SELECT * FROM {name}")  # noqa: S608
                for row, (column, kind) in product(
                    rows.mappings().all(), entry["columns"].items()
                ):
                    if kind == "json":
                        value = json.loads(row[column] or "null")
                        if value is not None:
                            json_columns.add(f"{name}.{column}")
                            keys.of_value(value, f"{name}.{column}")
                    elif kind == "text" and _is_json(row[column]):
                        json_texts.add(f"{name}.{column}")
    finally:
        await engine.dispose()

    # A report is not saved with its case, and nothing fills its metadata.
    json_columns.add("reports.metadata")
    keys.of_value({}, "reports.metadata")
    assert json_columns == {
        f"{name}.{column}"
        for name, entry in CASE_CONTENT["tables"].items()
        for column, kind in entry["columns"].items()
        if kind == "json"
    }
    # Text that our writer fills with JSON is listed as json. This one stays
    # text: it can hold the raw upload.
    assert json_texts <= {"uploaded_files.structural_index"}

    # The other repository writes the same keys, by a list of its own.
    case, *_ = roundtrip_fixtures("ent", "org", "creator", "driver")
    on_postgresql = _case_record_params(case, case.created_at)["metadata"]
    assert json.loads(on_postgresql).keys() == keys.by_place["cases.metadata"]

    assert keys.not_walked() == _FREE.keys()
    found = {
        f"{place}: {' '.join(sorted(names))}".strip()
        for place, names in keys.by_place.items()
    }
    pinned = Path(__file__).with_name("archived_json_keys.txt")
    assert found ^ set(pinned.read_text().splitlines()) == set()
