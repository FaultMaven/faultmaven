"""Resolution summary assurance qualifier (#572 / #656).

The Root Cause section labels a conclusion the engine grades below CONFIRMED
(the M2 top grade), so the report never presents an unconfirmed cause at full
certainty. A counterfactually confirmed cause renders clean — no note.

The note reads the grade off the terminal outcome record (``cause.grade``,
#3216 S6b), not the persisted progress field, so the grade tests build the
graph shape for each grade and fold the record over it (``_folded``), as the
RESOLVED write does.
"""

from datetime import UTC, datetime

import pytest

from faultmaven.core.investigation.outcome import record_case_outcome
from faultmaven.modules.case.contracts import WritePoint
from faultmaven.modules.case.domain.models.case import Case
from faultmaven.modules.case.domain.models.causal import (
    CausalNode,
    NodeEvidenceLink,
    NodeState,
    NodeType,
    ValidationMethod,
)
from faultmaven.modules.case.domain.models.conclusion import (
    CONFIRMED_ESTABLISHED_BY,
    ConfidenceLevel,
    RootCauseConclusion,
)
from faultmaven.modules.case.domain.models.evidence import (
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
    EvidenceStance,
)
from faultmaven.modules.case.domain.models.lifecycle import CaseState
from faultmaven.modules.case.domain.models.problem import InquiryData
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)

_FILE_ID = "file_0123456789ab"

pytestmark = pytest.mark.unit


def _evidence(evidence_id: str, category: EvidenceCategory) -> Evidence:
    return Evidence(
        evidence_id=evidence_id,
        summary="an observed fact",
        primary_purpose="diagnosis",
        category=category,
        source_type=EvidenceSourceType.LOGS,
        source_file_id=_FILE_ID,
        collected_by="u",
        collected_at_turn=1,
        collected_at=datetime(2026, 7, 4, 11, 0, 0, tzinfo=UTC),
    )


def _resolved_case(*, with_root: bool, confirmed: bool) -> Case:
    # Built in INVESTIGATING, then promoted via object.__setattr__ to bypass
    # the cross-field terminal validators (the established fixture pattern).
    case = Case(
        case_id="case_aa0000000001",
        user_id="user_x",
        enterprise_id="org_x",
        title="Checkout timeouts",
        description="p99 spikes on checkout.",
        state=CaseState.INVESTIGATING,
        created_at=datetime(2026, 7, 4, 10, 0, 0, tzinfo=UTC),
        inquiry=InquiryData(
            proposed_problem_statement="p99 spikes on checkout",
            problem_statement_confirmed=True,
        ),
    )
    case.root_cause_conclusion = RootCauseConclusion(
        root_cause="Connection pool exhausted",
        mechanism="pool saturation queues requests past the timeout",
        confidence_level=ConfidenceLevel.CONFIDENT,
        likelihood=0.8,
    )
    if with_root:
        case.evidence = [_evidence("ev_aaaaaaaaaaaa", EvidenceCategory.CAUSAL_EVIDENCE)]
        links = [
            NodeEvidenceLink(
                evidence_id="ev_aaaaaaaaaaaa",
                stance=EvidenceStance.SUPPORTS,
                reasoning="pool metrics",
                linked_at_turn=1,
            )
        ]
        if confirmed:
            case.evidence.append(
                _evidence("ev_bbbbbbbbbbbb", EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE)
            )
            links.append(
                NodeEvidenceLink(
                    evidence_id="ev_bbbbbbbbbbbb",
                    stance=EvidenceStance.SUPPORTS,
                    reasoning="removing the cause removed the problem",
                    linked_at_turn=2,
                )
            )
        case.causal_nodes = {
            "cn_aaaaaaaaaaaa": CausalNode(
                node_id="cn_aaaaaaaaaaaa",
                statement="connection pool exhausted",
                node_type=NodeType.ROOT,
                node_state=NodeState.VALIDATED,
                validation_method=ValidationMethod.EMPIRICAL,
                actionable=True,
                belief=0.8,
                generated_at_turn=1,
                evidence_links=links,
            )
        }
    terminal_at = datetime(2026, 7, 4, 12, 0, 0, tzinfo=UTC)
    object.__setattr__(case, "state", CaseState.RESOLVED)
    object.__setattr__(case, "resolved_at", terminal_at)
    object.__setattr__(case, "closed_at", terminal_at)
    object.__setattr__(case, "closure_reason", "closed_insufficient_evidence")
    return case


def _folded(case: Case) -> Case:
    """``case`` with its terminal record, folded as the RESOLVED write does."""
    assert record_case_outcome(case, at=WritePoint.RESOLVED), "the terminal fold"
    return case


@pytest.mark.asyncio
async def test_mechanistic_conclusion_carries_assurance_note():
    service = ReportGenerationService()
    summary = await service._generate_resolution_summary(
        _folded(_resolved_case(with_root=True, confirmed=False)), {"duration": "2h"}
    )
    assert "## Root Cause" in summary
    assert "not counterfactually confirmed" in summary


@pytest.mark.asyncio
async def test_no_root_conclusion_carries_stated_by_assistant_note():
    service = ReportGenerationService()
    summary = await service._generate_resolution_summary(
        _folded(_resolved_case(with_root=False, confirmed=False)), {"duration": "2h"}
    )
    assert "not\nvalidated" in summary or "not validated" in summary


@pytest.mark.asyncio
async def test_confirmed_conclusion_renders_without_note():
    service = ReportGenerationService()
    summary = await service._generate_resolution_summary(
        _folded(_resolved_case(with_root=True, confirmed=True)), {"duration": "2h"}
    )
    assert "## Root Cause" in summary
    assert "Assurance:" not in summary


@pytest.mark.asyncio
async def test_engine_disconfirmation_row_not_cited_as_confirming_evidence():
    """INV-30: an engine-authored absence row is an M6 failed-fix
    DISCONFIRMATION — the opposite polarity; the Confirming Evidence fallback
    (no ``evidence_basis`` on the conclusion) must not render it."""
    case = _resolved_case(with_root=True, confirmed=False)
    case.evidence.append(
        Evidence(
            evidence_id="ev_cccccccccccc",
            summary="Counterfactual disconfirmation (M6): fix failed",
            primary_purpose="failed-treatment disconfirmation",
            category=EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE,
            source_type=EvidenceSourceType.ENGINE_INFERENCE,
            collected_by="engine",
            collected_at_turn=3,
            collected_at=datetime(2026, 7, 4, 11, 30, 0, tzinfo=UTC),
        )
    )
    service = ReportGenerationService()
    summary = await service._generate_resolution_summary(case, {"duration": "2h"})
    assert "Counterfactual disconfirmation" not in summary
    assert "## Confirming Evidence" in summary  # the causal row still cites


@pytest.mark.asyncio
async def test_cited_branch_filtered_empty_falls_back_to_category_scan():
    """Reviewed: an LLM-authored ``evidence_basis`` can cite ONLY disqualified
    absence rows (e.g. the engine's M6 disconfirmation). The polarity filter
    then empties the cited list, and the section must FALL BACK to the tagged
    causal rows rather than silently vanish from the report."""
    case = _resolved_case(with_root=True, confirmed=False)
    engine_row = Evidence(
        evidence_id="ev_dddddddddddd",
        summary="Counterfactual disconfirmation (M6): fix failed",
        primary_purpose="failed-treatment disconfirmation",
        category=EvidenceCategory.CAUSAL_ABSENCE_EVIDENCE,
        source_type=EvidenceSourceType.ENGINE_INFERENCE,
        collected_by="engine",
        collected_at_turn=3,
        collected_at=datetime(2026, 7, 4, 11, 30, 0, tzinfo=UTC),
    )
    case.evidence.append(engine_row)
    # object.__setattr__ — the terminal fixture bypasses cross-field
    # validators (the established pattern in _resolved_case).
    object.__setattr__(
        case,
        "root_cause_conclusion",
        RootCauseConclusion(
            root_cause="Connection pool exhausted",
            mechanism="pool saturation queues requests past the timeout",
            confidence_level=ConfidenceLevel.CONFIDENT,
            likelihood=0.8,
            evidence_basis=["ev_dddddddddddd"],  # cites ONLY the disqualified row
        ),
    )
    service = ReportGenerationService()
    summary = await service._generate_resolution_summary(case, {"duration": "2h"})
    assert "Counterfactual disconfirmation" not in summary
    assert "## Confirming Evidence" in summary  # fallback rendered causal rows


@pytest.mark.asyncio
async def test_note_reads_the_record_ignoring_stale_persisted_default():
    """A terminal case whose progress field holds its NO_ROOT default and whose
    record holds a confirmed root's grade renders clean: the note follows the
    record, not the stale field."""
    case = _folded(_resolved_case(with_root=True, confirmed=True))
    # Persisted field left at its default (NO_ROOT) — the pre-field blob shape.
    assert case.progress.cause_assurance.value == "no_root"
    service = ReportGenerationService()
    summary = await service._generate_resolution_summary(case, {"duration": "2h"})
    assert "Assurance:" not in summary


@pytest.mark.asyncio
async def test_established_by_provenance_is_rendered_under_root_cause():
    """#987: when the engine PROMOTED a cause from the user's confirmation plus
    a cited absence row rather than from chain validation alone, the report says
    so. The assurance note grades how strongly the cause is held; this says how
    it came to be held — and a provenance field nothing reads is not provenance.

    #1097 changed WHAT is rendered, not whether: this test used to assert the
    id-bearing audit line reached the summary, which is the leak the issue was
    filed on. The provenance is still rendered — restated in prose — and the
    ids now live only on the node link, where they are the point.
    """
    case = _resolved_case(with_root=True, confirmed=True)
    # object.__setattr__: the fixture stamps closure_reason on a RESOLVED case,
    # so any assignment that revalidates the Case would trip that unrelated
    # invariant. We are exercising the RENDERER, not Case validation.
    object.__setattr__(
        case,
        "root_cause_conclusion",
        case.root_cause_conclusion.model_copy(
            update={
                "established_by": (
                    "engine: user-confirmed resolution at turn 11 — "
                    "causal-absence ev_47b2f3337ffc bears on root "
                    "cn_aaaaaaaaaaaa (M2 gone⇒gone)"
                )
            }
        ),
    )
    service = ReportGenerationService()
    summary = await service._generate_resolution_summary(case, {"duration": "2h"})
    assert "Established by:" in summary
    assert CONFIRMED_ESTABLISHED_BY in summary
    # The audit notation must not reach the reader (#1097).
    assert "ev_47b2f3337ffc" not in summary
    assert "cn_aaaaaaaaaaaa" not in summary
    assert "gone⇒gone" not in summary


@pytest.mark.asyncio
async def test_no_provenance_line_when_none_recorded():
    """The line is absent — not empty — on a conclusion with no recorded
    provenance (an LLM-authored one: its provenance is the transcript)."""
    case = _resolved_case(with_root=True, confirmed=True)
    assert case.root_cause_conclusion.established_by is None
    service = ReportGenerationService()
    summary = await service._generate_resolution_summary(case, {"duration": "2h"})
    assert "Established by:" not in summary


@pytest.mark.asyncio
async def test_a_regenerated_report_keeps_the_stamped_confirmation_row():
    """#1906 review (R5): a case resolved on a row recorded before rows named
    what they re-check — here the confirm-stamp's own SUPPORTS-linked
    causal_absence row — still cites it when its report is regenerated: the
    RESOLVED record holds it confirmed (#3140 S4b-1)."""
    case = _resolved_case(with_root=True, confirmed=True)
    assert record_case_outcome(case, at=WritePoint.RESOLVED), "the terminal fold"
    summary = await ReportGenerationService()._generate_resolution_summary(
        case, {"duration": "2h"}
    )
    assert "**[causal absence evidence]** an observed fact" in summary
