"""The row of an archived case, emptied as a later stage of #3576 will: the
answer of ``GET /cases/{case_id}`` stays, and no text of the case does.

The real route, ``CaseService`` and repositories, on SQLite and on PostgreSQL
(CI's postgres job) in the migrated world of ``test_deletion_mark_triggers``.
Nothing marks or empties a case yet, so a test does.
"""

import itertools
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, select, update

from faultmaven.api.exception_handlers import get_exception_handlers
from faultmaven.api.v1.auth_dependencies import require_authentication
from faultmaven.cli.backfill_case_outcome import backfill_case_outcome
from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.config.tenant_context import set_current_enterprise_id
from faultmaven.core.investigation import lifecycle_metrics
from faultmaven.infrastructure.observability.funnel_metrics import (
    FunnelMetricsCollector,
)
from faultmaven.models.api_models import CaseListFilter
from faultmaven.modules.case.api.routes.dependencies import (
    _di_get_case_service_dependency,
)
from faultmaven.modules.case.api.routes.router import router as case_router
from faultmaven.modules.case.contracts import (
    CaseOutcome,
    CaseState,
    CauseState,
    ClosureReason,
    EscalationState,
    EscalationType,
    InvestigationProgress,
    ProblemStatus,
    TurnOutcome,
    TurnProgress,
)
from faultmaven.modules.case.domain.models.case import ARCHIVED_DESCRIPTION
from faultmaven.modules.case.infrastructure.archiving.content_list import CASE_CONTENT
from faultmaven.modules.case.infrastructure.archiving.emptied_row import (
    CASE_ROW,
    emptied_case_row,
)
from faultmaven.modules.case.infrastructure.case_metadata_reader import (
    SessionlessCaseMetadataReader,
)
from tests.integration.modules.case.case_roundtrip_guard import roundtrip_fixtures
from tests.integration.test_archived_case_3576 import _in_sql
from tests.integration.test_deletion_mark_triggers import (  # noqa: F401
    _TABLES,
    world,
)
from tests.unit.modules.case.infrastructure.test_emptied_row import (
    CODES,
    string_fields,
)
from tests.unit.modules.report import report_outcome_cases_3140 as corpus

pytestmark = [pytest.mark.integration]

_CASES = _TABLES["cases"]
_MARKER = "Zanzibar"
_R = ClosureReason
_T0 = datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc)

# ------------------------------------------------------------ the finished cases

#: A record with every part, and nothing left out of any.
_WINDOW = {
    "fix_turn": 4,
    "end_turn": 6,
    "state": "failed",
    "observed": True,
    "failure_turn": 5,
    "cause_row_ids": ["ev_1"],
    "cited_basis": {"node_1": ["ev_1"]},
    "disconfirmation": {"cause_turn": 5, "problem_turn": 5, "cause_row_id": "ev_1"},
    "read_under": "words",
    "final_at": {"at": "cycle", "turn": 5},
}
_FIX = {
    "action_id": "act_1",
    "kind": "remediation",
    "accepted_in_turn": 4,
    "window": _WINDOW,
}
_FULL = {
    "shape": 11,
    "folded_under": "closed",
    "problem": {"status": "verified", "statement": "words"},
    "cause": {"confirmation_root_ids": ["node_1"], "identification_leg": "chain"},
    "attempts": [_FIX],
    "resolution": {
        "verdict": "needs_info",
        "reason": "fix_failed",
        "missing": ["words"],
        "statement": "words",
    },
    "bindable": {"cause_row_ids": ["ev_1"], "why": "words"},
    "mitigation": {"attempt_turn": 6, "relief_turn": 7},
    "milestones_shown": ["symptom_verified", "solution_accepted"],
    "closure": {
        "eligibility": "has_substance",
        "reason": "solution_deferred",
        "statement": "words",
    },
}


def _record(reason, *, leg="chain", window=None, kind="remediation", **parts):
    """``_FULL``, closed for ``reason``; ``window`` is the fix's verdict."""
    given = {"attempts": [], "mitigation": None} | parts
    if window:
        fix = _FIX | {"kind": kind, "window": _WINDOW | {"state": window}}
        given["attempts"] = [fix]
    closure = _FULL["closure"] | {"reason": reason}
    cause = _FULL["cause"] | {"identification_leg": leg}
    return _FULL | given | {"closure": closure, "cause": cause}


def _gone(first, last, shape=11):
    """The problem last seen gone after the change reported at turn 5."""
    problem = _FULL["problem"] | {
        "last_observed_turn": last,
        "last_observed_gone_row_id": "ev_2",
        "gone_run_turns": [first, last],
    }
    reason = _R.CLOSED_INSUFFICIENT_EVIDENCE
    turns = {"reported_change_turns": [5], "shape": shape}
    return _record(reason, leg=None, problem=problem, **turns)


_MITIGATIONS = [
    {"attempt_turn": 6, "disposition": "declared_stable", "disposition_turn": 7},
    {"attempt_turn": 6, "disposition": "proceed_unmitigated", "disposition_turn": 8},
    {"attempt_turn": 6, "relief_turn": 7},
    {"attempt_turn": 6, "relief_turn": 7, "fix_before_relief": True},
    {"attempt_turn": 6, "relief_turn": 7, "span_seconds": 7170.0},
    {"attempt_turn": 6, "present_turn": 8},
    {"attempt_turn": 6, "relief_turn": 7, "present_turn": 9, "holding": False},
    {"attempt_turn": 6, "relief_turn": 9, "present_turn": 7},
    {"attempt_turn": 6},
    {},
]
#: Each way the closing line is composed (``narration.replies.closed_line``,
#: ``changed_then_gone_text`` and ``narration.offers.mitigation_line``).
_RECORDS = {
    **{f"{r.value}": _record(r, leg=None) for r in _R},
    **{
        f"{r.value}+mitigation": _record(r, mitigation=_MITIGATIONS[2])
        for r in _R
        if r is not _R.INQUIRY_ONLY
    },
    **{
        f"mitigation {n}": _record(_R.MITIGATION_SUFFICIENT, mitigation=m)
        for n, m in enumerate(_MITIGATIONS)
    },
    **{
        f"{r.value}, {name}": _record(r, **parts)
        for r in (_R.SOLUTION_DEFERRED, _R.CLOSED_INSUFFICIENT_EVIDENCE)
        for name, parts in {
            "nothing done": {},
            "reported": {"reported_change_turns": [3, 5]},
            "a workaround": {"window": "unknown", "kind": "interception"},
            "a fix": {"window": "unknown"},
            "a failed fix": {"window": "failed"},
            "a good fix": {"window": "succeeded"},
        }.items()
    },
    "gone after": _gone(6, 6),
    "gone since": _gone(6, 8),
    "gone in its turn": _gone(5, 5),
    "gone before": _gone(4, 6),
    "gone, shape 9": _gone(6, 8, shape=9),
    "shape 6": _record(_R.SOLUTION_DEFERRED, shape=6),
    "every part": _FULL,
}

_IDENTIFIED = {
    "problem_status": ProblemStatus.VERIFIED,
    "cause_state": CauseState.IDENTIFIED,
    "root_cause_likelihood": 0.9,
    "root_cause_method": "direct_analysis",
    "solution_proposed": True,
}
_PROGRESS = [
    _IDENTIFIED,
    {"problem_status": ProblemStatus.VERIFIED},
    {"problem_status": ProblemStatus.INVALIDATED},
    {},
]


def _turns(*numbers, asides=()):
    return [
        TurnProgress(
            turn_number=n,
            timestamp=_T0 + timedelta(minutes=i),
            progress_made=False,
            outcome=(
                TurnOutcome.OUT_OF_BAND if n in asides else TurnOutcome.CONVERSATION
            ),
            user_message_summary="words",
        )
        for i, n in enumerate(numbers)
    ]


#: No aside; two; three in a history that a load repairs: a turn twice, one absent.
_HISTORIES = [
    _turns(1, 2, 3, 4),
    _turns(1, 2, 3, 4, 5, asides=(2, 5)),
    _turns(1, 2, 2, 5, 6, asides=(2, 6)),
]


def _escalation(resolved_at):
    return EscalationState(
        escalation_type=EscalationType.NO_PROGRESS,
        reason="words",
        context_summary="words",
        escalated_at=_T0,
        resolved_at=resolved_at,
    )


_ESCALATIONS = [None, _escalation(None), _escalation(_T0 + timedelta(minutes=5))]
_CONTEXTS = list(itertools.product(_PROGRESS, _HISTORIES, _ESCALATIONS))


async def _finished_cases():
    """``(name, state, reason, progress, context)``: every record, with the
    contexts in turn, and one record with each context."""
    ended = []
    for name, build in corpus.ALL.items():
        case = await build()
        ended.append((name, case.state, case.closure_reason, case.progress))
    for name, record in _RECORDS.items():
        record = CaseOutcome.model_validate(record)
        progress = InvestigationProgress(outcome=record)
        ended.append((name, CaseState.CLOSED, record.closure.reason, progress))
    contexts = itertools.cycle(_CONTEXTS)
    grid = [(*case, next(contexts)) for case in ended]
    return grid + [(*ended[-1], context) for context in _CONTEXTS]


# ------------------------------------------------------------ the database


class _Row:
    """Cases with a row in every table, asked for as their creator."""

    def __init__(self, stored, world):  # noqa: F811
        self.stored, self.engine = stored, world.engine
        self.organization = world.other["organization_id"]
        app = FastAPI()
        for exc_type, handler in get_exception_handlers().items():
            app.add_exception_handler(exc_type, handler)
        app.include_router(case_router, prefix="/api/v1")
        user = SimpleNamespace(
            user_id=stored.creator, enterprise_id=stored.enterprise, roles=["member"]
        )
        app.dependency_overrides[_di_get_case_service_dependency] = (
            lambda: stored.service
        )
        app.dependency_overrides[require_authentication] = lambda: user
        self.app = app

    async def save(self, state, reason, progress, context):
        """A finished case whose every other field holds something."""
        indicators, history, escalation = context
        stored = self.stored
        case = roundtrip_fixtures(
            stored.enterprise, self.organization, stored.creator, stored.driver
        )[0]
        ended = case.created_at + timedelta(hours=1)
        progress = InvestigationProgress(outcome=progress.outcome, **indicators)
        update = {
            "state": state,
            "closure_reason": reason,
            "closed_at": ended,
            "resolved_at": ended if state == CaseState.RESOLVED else None,
            "progress": progress,
            "turn_history": history,
            "current_turn": history[-1].turn_number,
            "escalation_state": escalation,
        }
        case = await stored.repository.save(case.model_copy(update=update, deep=True))
        # Once more, as a turn's history that no save has repaired is stored.
        async with self.engine.begin() as conn:
            row = await self.read(conn, case.case_id)
            metadata = _parsed(row["metadata"])
            metadata["turn_history"] = [t.model_dump(mode="json") for t in history]
            await self.write(conn, case.case_id, metadata=self.json(metadata))
        return case

    def json(self, value):
        """As a column of this database takes it."""
        on_pg = self.engine.dialect.name == "postgresql"
        return value if on_pg else json.dumps(value)

    async def read(self, conn, case_id):
        found = await conn.execute(select(_CASES).where(_CASES.c.case_id == case_id))
        return dict(found.mappings().one())

    async def write(self, conn, case_id, **values):
        values = {"updated_at": _CASES.c.updated_at} | values
        await conn.execute(
            update(_CASES).where(_CASES.c.case_id == case_id).values(values)
        )

    async def empty(self, case_id):
        """As the trim will: the case's other rows go, and one UPDATE."""
        tables = CASE_CONTENT["tables"]
        async with self.engine.begin() as conn:
            row = await self.read(conn, case_id)
            # The links, then evidence before the files it names.
            for name in sorted(tables, key=lambda n: ("parent" not in tables[n], n)):
                entry, table = tables[name], _TABLES[name]
                if name == "cases":
                    continue
                key = table.c[entry["reached_by"]]
                mine = key == case_id
                if parent := entry.get("parent"):
                    parent = _TABLES[parent]
                    ids = select(parent.c[key.name]).where(parent.c.case_id == case_id)
                    mine = key.in_(ids)
                await conn.execute(delete(table).where(mine))
            values = emptied_case_row(row) | {"version": _CASES.c.version + 1}
            await conn.execute(
                update(_CASES).where(_CASES.c.case_id == case_id).values(values)
            )

    async def ask(self, case_id):
        transport = httpx.ASGITransport(app=self.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            answer = await c.get(f"/api/v1/cases/{case_id}")
        assert answer.status_code == 200, answer.text
        return answer.json()


def _parsed(value):
    return json.loads(value) if isinstance(value, str) else value


@pytest.fixture
async def rows(world, monkeypatch):  # noqa: F811
    stored = await _in_sql(world, monkeypatch)
    set_current_enterprise_id(stored.enterprise)
    yield _Row(stored, world)
    set_current_enterprise_id(STANDALONE_ENTERPRISE_ID)


@pytest.fixture
def unread(monkeypatch):
    """How many reads met no record, by the metric that counts them."""
    metric = MagicMock()
    monkeypatch.setattr(lifecycle_metrics, "case_outcome_write_failures_total", metric)
    return lambda: metric.labels.call_count


# ------------------------------------------------------------ the answer


async def test_the_answer_is_the_same_before_and_after(rows, unread, caplog):
    cases = await _finished_cases()
    set_current_enterprise_id(rows.stored.enterprise)
    seen, wrong = [], []
    for name, *case, context in cases:
        saved = await rows.save(*case, context)
        live = await rows.ask(saved.case_id)
        await rows.stored.mark(saved)
        before = await rows.ask(saved.case_id)
        await rows.empty(saved.case_id)
        caplog.clear()
        counted = unread()
        after = await rows.ask(saved.case_id)

        if after != before:
            changed = {k: (v, after[k]) for k, v in before.items() if after[k] != v}
            wrong.append((name, context, changed))
        assert before == live | {
            "archive": before["archive"],
            "description": ARCHIVED_DESCRIPTION,
            "current_turn": live["investigation_turn"],
            "escalated": False,
            "evidence_count": 0,
            "hypothesis_count": 0,
            "solution_count": 0,
        }
        assert live["archive"] is None and before["archive"] is not None
        # A case stored before the record existed reads as one, now as before.
        without = saved.progress.outcome is None
        warned = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert (len(warned), unread() - counted) == (without, without), name
        seen.append(live)

    assert wrong == []
    # What the grid holds: were it uniform, equal answers would show little.
    assert len(seen) == len(corpus.ALL) + len(_RECORDS) + len(_CONTEXTS)
    outcomes = [a["outcome"] for a in seen]
    closures = [o["closure"] for o in outcomes if o and o["closure"]]
    assert {c["reason"] for c in closures} == {r.value for r in _R}
    assert len({c["statement"] for c in closures}) >= 35
    assert None in outcomes and None in {c["statement"] for c in closures}
    assert {a["state"] for a in seen} == {"resolved", "closed"}
    assert {a["escalated"] for a in seen} == {True, False}
    asides = {a["current_turn"] - a["investigation_turn"] for a in seen}
    assert asides == {0, 2, 3}
    assert len({tuple(a["pending_milestones"]) for a in seen}) == 3


# ------------------------------------------------------------ what is left


def _filled(value, path, texts):
    """``value`` with the marker in each text of ``texts``, all of them there."""
    if isinstance(value, list):
        return [_filled(v, path, texts) for v in value]
    if not isinstance(value, dict):
        return value
    filled = {k: _filled(v, f"{path}.{k}", texts) for k, v in value.items()}
    for text in texts:
        parent, _, name = text.rpartition(".")
        if parent == path:
            filled[name] = [_MARKER] if isinstance(value[name], list) else _MARKER
    return filled


async def test_no_text_of_the_case_is_left_in_any_column(rows):
    texts = string_fields(CaseOutcome, "outcome") - CODES
    outcome = _filled(_FULL, "outcome", texts)
    assert json.dumps(outcome).count(_MARKER) == len(texts) > 5
    CaseOutcome.model_validate(outcome)
    saved = await rows.save(
        CaseState.CLOSED,
        _R.SOLUTION_DEFERRED,
        InvestigationProgress(outcome=CaseOutcome.model_validate(_FULL)),
        (_IDENTIFIED, _HISTORIES[1], _ESCALATIONS[1]),
    )
    await rows.stored.mark(saved)
    async with rows.engine.begin() as conn:
        row = await rows.read(conn, saved.case_id)
        turns = _parsed(row["metadata"])["turn_history"]
        turns = [t | {"user_message_summary": _MARKER} for t in turns]
        text = {name: rows.json({"a": _MARKER}) for name in CASE_ROW["null"]}
        for name in ("investigation_strategy", "disposition_eligibility"):
            text[name] = _MARKER
        text |= {name: rows.json({"a": _MARKER}) for name in CASE_ROW["{}"]}
        text |= {
            "description": _MARKER,
            "metadata": rows.json({"turn_history": turns, "a": _MARKER}),
            "progress": rows.json(
                _parsed(row["progress"]) | {"outcome": outcome, "a": _MARKER}
            ),
        }
        await rows.write(conn, saved.case_id, **text)
        row = await rows.read(conn, saved.case_id)
    held = {name for name, value in row.items() if _MARKER in str(value)}
    assert held == {*CASE_ROW["null"], *CASE_ROW["{}"], *CASE_ROW["set"]} - {
        "current_turn"
    }

    await rows.empty(saved.case_id)

    async with rows.engine.connect() as conn:
        left = await rows.read(conn, saved.case_id)
        nulls = [_CASES.c[name].is_(None) for name in CASE_ROW["null"]]
        query = select(*nulls).where(_CASES.c.case_id == saved.case_id)
        assert all((await conn.execute(query)).one()), "SQL NULL, not a JSON null"
    assert {name for name, value in left.items() if _MARKER in str(value)} == set()
    assert {name: left[name] for name in CASE_ROW["kept"]} == {
        name: row[name] for name in CASE_ROW["kept"]
    }
    assert left["version"] == row["version"] + 1
    assert [left[name] for name in CASE_ROW["{}"]] == [rows.json({})] * 3
    assert isinstance(left["progress"], type(row["progress"])), "not a JSON string"


async def test_the_other_readers_take_an_emptied_row(rows, unread, caplog, capsys):
    """The operator's lists, the usage gauges and the backfill."""
    record = InvestigationProgress(outcome=CaseOutcome.model_validate(_FULL))
    context = (_IDENTIFIED, _HISTORIES[1], _ESCALATIONS[1])
    ended = (CaseState.CLOSED, _R.SOLUTION_DEFERRED, record)
    case_id = (saved := await rows.save(*ended, context)).case_id
    await rows.stored.mark(saved)
    await rows.empty(case_id)
    caplog.clear()
    counted = unread()

    listed, _ = await rows.stored.service.list_all_cases(CaseListFilter(source="slack"))
    (shown,) = [c for c in listed if c.case_id == case_id]
    # Five messages, two of them asides: the list said 5.
    assert (shown.current_turn, shown.investigation_turn) == (3, 3)
    assert shown.description == ARCHIVED_DESCRIPTION
    if rows.engine.dialect.name == "postgresql":
        found, _ = await SessionlessCaseMetadataReader().list_case_metadata(
            state=None, source="slack", limit=1000, offset=0
        )
        (metadata,) = [c for c in found if c.case_id == case_id]
        assert (metadata.current_turn, metadata.investigation_turn) == (3, 3)
        assert metadata.stage is None
        assert metadata.closure_reason == _R.SOLUTION_DEFERRED
    await FunnelMetricsCollector().refresh(now=_T0 + timedelta(hours=2))

    repository = rows.stored.repository
    async with rows.engine.connect() as conn:
        before = await rows.read(conn, case_id)

    async def only_this():
        return [case_id]

    repository.list_all_case_ids = only_this
    code = await backfill_case_outcome(
        enterprise_id=None, dry_run=False, repository=repository
    )
    out = capsys.readouterr().out
    assert code == 0 and "Archived:     1 " in out, out
    async with rows.engine.connect() as conn:
        assert await rows.read(conn, case_id) == before

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert unread() == counted
