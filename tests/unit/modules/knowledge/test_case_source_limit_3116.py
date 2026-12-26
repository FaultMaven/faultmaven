"""The case-to-runbook source, under ``CASE_SOURCE_MAX_CHARS`` (#3116 B5b).

A resolved case's material had no bound (no per-case turn cap, one block per
solution) and went to ``model_boundary_redacted`` whole. Now it is measured
before redaction and cut by whole parts, in the ruled order, to 100,000
characters, plus the marker line; a case whose uncut parts alone pass that is
refused. ``from_case`` classifies each solution against its own actions only.

Within the limit the source is ``main``'s, byte for byte: the cases in
``case_source_oracle_78b0e8669.json`` were run through ``main``'s
``from_case`` and ``_convert_from_case_impl`` at ``78b0e8669`` and the text it
handed ``_prepare_conversion`` captured.
"""

from __future__ import annotations

import json
import logging
import random
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from faultmaven.modules.knowledge.domain.models.conversion import (
    CaseConversionRequest,
)
from faultmaven.modules.knowledge.domain.services.conversion_service import (
    case_source,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.case_source import (  # noqa: E501
    CASE_SOURCE_CUT_LINE,
    CASE_SOURCE_MAX_CHARS,
    case_source_text,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.errors import (
    ConversionRejectedError,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.service import (
    ConversionService,
)
from faultmaven.utils.exception_name import exception_log_name
from tests.utils import regex_only_sanitizer
from tests.wallclock import assert_linear_growth

pytestmark = pytest.mark.unit

_ORACLE = json.loads(
    (Path(__file__).parent / "case_source_oracle_78b0e8669.json").read_text(
        encoding="utf-8"
    )
)


def _case(fields: dict) -> SimpleNamespace:
    """A case from its oracle entry, as ``from_case`` reads one."""

    def ns(value):
        if isinstance(value, dict):
            return SimpleNamespace(**{k: ns(v) for k, v in value.items()})
        if isinstance(value, list):
            return [ns(v) for v in value]
        return value

    case = ns({k: v for k, v in fields.items() if k != "hypotheses"})
    case.hypotheses = {k: ns(v) for k, v in fields["hypotheses"].items()}
    # The record the fold writes: an attempt per accepted SOLUTION, and none
    # for another type (``outcome._attempts``; #3140 S4c-2b), and the accepted
    # MITIGATIONs' ids (#3216).
    accepted = [a for a in case.proposed_actions if a.state == "accepted"]
    ran = [a for a in accepted if a.action_type == "solution"]
    mitigations = [a for a in accepted if a.action_type == "mitigation"]
    for prefix, kind in (("act", ran), ("mit", mitigations)):
        for i, action in enumerate(kind):
            action.action_id = f"{prefix}_{i}"
    attempts = [SimpleNamespace(action_id=a.action_id) for a in ran]
    case.progress = SimpleNamespace(
        outcome=SimpleNamespace(
            attempts=attempts,
            accepted_mitigation_ids=[a.action_id for a in mitigations],
        )
    )
    return case


class _Sent(Exception):
    pass


async def _source_sent(request: CaseConversionRequest) -> str:
    """The text ``_convert_from_case_impl`` hands to redaction."""
    settings = MagicMock()
    settings.llm = SimpleNamespace(provider="openai", openai_model="test-model")
    service = ConversionService(
        sanitizer=regex_only_sanitizer(),
        llm_router=MagicMock(),
        db_session_factory=None,
        knowledge_service=None,
    )
    sent = {}

    async def prepare(**kwargs):
        sent["text"] = kwargs["text"]
        raise _Sent

    with patch.object(service, "_prepare_conversion", prepare):
        with pytest.raises(_Sent):
            await service._convert_from_case_impl(
                request, user_id="u1", enterprise_id=None
            )
    return sent["text"]


@pytest.mark.parametrize(
    "row", _ORACLE["cases"], ids=[r["case"]["case_id"] for r in _ORACLE["cases"]]
)
async def test_a_case_within_the_limit_is_mains_byte_for_byte(row):
    request = CaseConversionRequest.from_case(_case(row["case"]))
    assert await _source_sent(request) == row["source"]


# --- Over the limit -------------------------------------------------------------


def _block(tag: str, size: int) -> str:
    return f"Outcome: {tag}\n" + "x" * (size - len(tag) - 10)


def _request(**fields) -> CaseConversionRequest:
    base = dict(
        case_id="case-big",
        title="Checkout 503s",
        description="Users see 503s",
        root_cause="pool exhausted",
        root_cause_mechanism="workers wait on the pool",
        root_cause_conditions=["traffic doubled"],
        applied_solutions=[_block("applied", 3_000)],
        working_conclusion="pool exhaustion",
        working_conclusion_reasoning="r" * 500,
        hypotheses_summary="h" * 500,
        evidence_briefs=[f"brief {i} " + "b" * 2_000 for i in range(10)],
    )
    return CaseConversionRequest(**{**base, **fields})


def _without_marker(text: str) -> str:
    assert text.endswith(f"\n\n{CASE_SOURCE_CUT_LINE}")
    return text[: -len(CASE_SOURCE_CUT_LINE) - 2]


def test_the_marker_line_is_the_ruled_one():
    assert CASE_SOURCE_CUT_LINE == "[case material cut at the 100,000-character limit]"


def _cut_order(request: CaseConversionRequest):
    """The ruled cut order, one whole part a step."""
    for i in reversed(range(len(request.proposed_solutions))):
        yield "proposed_solutions", i
    for i in reversed(range(len(request.evidence_briefs))):
        yield "evidence_briefs", i
    yield "hypotheses_summary", None
    yield "working_conclusion_reasoning", None


def _joined(request: CaseConversionRequest) -> str:
    """Every part of ``request`` joined, uncut."""
    return case_source._text(
        request,
        case_source._head(request),
        request.proposed_solutions,
        request.evidence_briefs,
        request.hypotheses_summary,
        request.working_conclusion_reasoning,
    )


def _naive_source(request: CaseConversionRequest) -> str | None:
    """The ruled cut, re-joining the text after each part dropped (quadratic);
    ``None`` for a refusal."""
    state = request
    for field, index in _cut_order(request):
        if len(_joined(state)) <= CASE_SOURCE_MAX_CHARS:
            break
        value = getattr(state, field)
        state = state.model_copy(
            update={field: value[:index] if index is not None else ""}
        )
    if len(_joined(state)) > CASE_SOURCE_MAX_CHARS:
        return None
    if state is request:
        return _joined(request)
    return f"{_joined(state)}\n\n{CASE_SOURCE_CUT_LINE}"


def _random_request(rng: random.Random) -> CaseConversionRequest:
    def text(most: int) -> str:
        return rng.choice("abc\n ") * rng.randint(0, most)

    return _request(
        description=text(30_000),
        applied_solutions=[text(30_000) for _ in range(rng.randint(0, 4))],
        proposed_solutions=[text(30_000) for _ in range(rng.randint(0, 8))],
        hypotheses_summary=text(40_000),
        working_conclusion=text(5_000),
        working_conclusion_reasoning=text(40_000),
        evidence_briefs=[text(8_000) for _ in range(rng.randint(0, 10))],
    )


def test_the_cut_is_the_ruled_one_on_random_cases():
    """The fewest whole parts, in the ruled order, against a naive cut."""
    rng = random.Random(3116)
    seen = {"whole": 0, "cut": 0, "refused": 0}
    for _ in range(300):
        request = _random_request(rng)
        expected = _naive_source(request)
        if expected is None:
            seen["refused"] += 1
            with pytest.raises(ConversionRejectedError):
                case_source_text(request)
            continue
        seen["cut" if CASE_SOURCE_CUT_LINE in expected else "whole"] += 1
        assert case_source_text(request) == expected
    assert min(seen.values()) > 10, seen


def test_a_cut_source_keeps_its_uncut_parts_whole_and_says_so(caplog):
    request = _request(proposed_solutions=[_block("proposed", 10_000)] * 10)
    full = len(_joined(request))

    with caplog.at_level(logging.WARNING):
        text = case_source_text(request)

    kept = _without_marker(text)
    assert len(kept) <= CASE_SOURCE_MAX_CHARS < full
    assert kept.startswith(case_source._head(request))
    assert f"SOLUTIONS:\n{request.applied_solutions[0]}\n\n" in kept
    assert "KEY EVIDENCE:\npool exhaustion" in kept
    (record,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert record.getMessage() == (
        f"Case case-big's runbook source cut from {full} to {len(kept)} "
        f"characters, the limit {CASE_SOURCE_MAX_CHARS}"
    )


def test_hypotheses_go_before_the_reasoning_and_after_every_brief():
    request = _request(
        hypotheses_summary="h" * 60_000, working_conclusion_reasoning="r" * 45_000
    )
    kept = _without_marker(case_source_text(request))
    assert "VALIDATED HYPOTHESES" not in kept and "Key evidence:" not in kept
    assert "\nReasoning: " + "r" * 45_000 in kept


def test_a_case_at_the_limit_is_not_cut():
    request = _request()
    size = len(case_source_text(request))
    request = _request(description="d" * (CASE_SOURCE_MAX_CHARS - size + 14))
    text = case_source_text(request)
    assert len(text) == CASE_SOURCE_MAX_CHARS and CASE_SOURCE_CUT_LINE not in text


async def test_a_case_whose_uncut_parts_pass_the_limit_is_refused_before_redaction():
    request = _request(
        applied_solutions=[_block("applied", 60_000)] * 2, proposed_solutions=["p"]
    )
    sanitize = MagicMock()

    with (
        patch(
            "faultmaven.modules.knowledge.domain.services.conversion_service.service"
            ".model_boundary_redacted",
            sanitize,
        ),
        pytest.raises(ConversionRejectedError) as refused,
    ):
        settings = MagicMock()
        settings.llm = SimpleNamespace(provider="openai", openai_model="test-model")
        await ConversionService(
            sanitizer=regex_only_sanitizer(),
            llm_router=MagicMock(),
            db_session_factory=None,
            knowledge_service=None,
        )._convert_from_case_impl(request, user_id="u1", enterprise_id=None)

    assert str(refused.value) == (
        "Not converted: this case's problem, cause and applied fixes are "
        f"{_uncut_size(request):,} characters, over the 100,000-character limit "
        "for a runbook source."
    )
    sanitize.assert_not_called()
    # The auto-conversion's log line names the reason (runbook_creation.py).
    assert exception_log_name(refused.value) == (
        "ConversionRejectedError[CASE_SOURCE_TOO_LONG]"
    )


def _uncut_size(request: CaseConversionRequest) -> int:
    """The length of the parts never cut, joined as the source joins them."""
    return len(case_source._text(request, case_source._head(request), [], [], "", ""))


# --- Growth ---------------------------------------------------------------------


@pytest.mark.performance
def test_the_cut_is_linear_in_the_proposed_blocks():
    """From just over the limit to about 9x it, every call cuts: a cut that
    re-joined the text per block dropped would be quadratic in the blocks."""
    assert_linear_growth(
        case_source_text,
        lambda n: _request(
            proposed_solutions=[_block("proposed", 100)]
            * ((CASE_SOURCE_MAX_CHARS + n) // 100)
        ),
        small=CASE_SOURCE_MAX_CHARS // 8,
        step=8,
        max_escalations=0,
        undecided_repeats=2,
        label="case_source_text",
    )


def _case_of_fixes(n: int) -> SimpleNamespace:
    """A case with ``n`` solutions, each with an accepted action of its own:
    ``main`` scanned every action for each solution."""
    return _case(
        {
            "case_id": "case-fixes",
            "title": "Checkout 503s",
            "problem_verification": None,
            "root_cause_conclusion": {
                "root_cause": "pool exhausted",
                "mechanism": None,
                "contributing_factors": [],
            },
            "solutions": [
                {
                    "title": None,
                    "immediate_action": f"fix {i}",
                    "commands": [f"run {i}"],
                }
                for i in range(n)
            ],
            "proposed_actions": [
                {
                    "description": f"fix {i}",
                    "commands": [f"run {i}"],
                    "state": "accepted",
                    "action_type": "solution",
                }
                for i in range(n)
            ],
            "hypotheses": {},
            "working_conclusion": None,
            "evidence": [],
        }
    )


def test_each_solution_is_classified_against_its_own_actions():
    request = CaseConversionRequest.from_case(_case_of_fixes(3))
    assert [b.splitlines()[0] for b in request.applied_solutions] == [
        "Outcome: applied — the user executed this fix"
    ] * 3
    assert request.proposed_solutions == []


@pytest.mark.performance
def test_from_case_is_linear_in_solutions_and_actions_together():
    assert_linear_growth(
        CaseConversionRequest.from_case,
        _case_of_fixes,
        small=64,
        step=8,
        max_escalations=0,
        undecided_repeats=2,
        label="from_case",
    )
