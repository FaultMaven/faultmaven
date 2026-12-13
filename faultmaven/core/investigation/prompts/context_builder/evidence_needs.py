"""The ``<evidence_needs>`` block's call site (#2811 S2b-1b-ii).

The block is rendered by ``narration.evidence_needs``. Its need sections read
the prompt assembly's needs pool (``NarrationFold.needs``) and a need's text
(``content(id)``); a failure there propagates, as the block's did on ``main``.
Its re-verification checklist, asked only on an INVESTIGATING case in
MITIGATION or TREATMENT, reads the assembly's record, a row's text and
established turn (``content(id, row=True)``) and, where no row verified the
problem, every symptom row (``EvidenceNeedsFresh``, read here). If any of
that raises, or the record does not fold, the checklist is the one declared
line ``CHECKLIST_OMITTED``: this block logs it once, naming itself, and a
failure is counted once per assembly with the ``<fix_verification>`` block's
(``NarrationFold.fail``).

The block is reserved within ``EVIDENCE_NEEDS_MAX_TOKENS`` (#3395 rec 3): it
carries the ``eneed_``/``ev_`` ids the schema updates by id. Over the cap it is
re-rendered tighter, never cut: without the motivator lines, then with texts
cut to 60 characters, then with fewer entries per section, the rest counted
on the block's overflow lines with their ids listed.
"""

from typing import Callable, Optional

from faultmaven.core.investigation.narration.evidence_needs import (
    EvidenceNeedsFresh,
    recheck_checklist,
    render_evidence_needs,
)
from faultmaven.core.investigation.narration.fix_verification import (
    CaseIdentity,
    content_by_id,
)
from faultmaven.core.investigation.prompts.context_builder.budget import (
    _SECTION_DROPPED_MARKER,
)
from faultmaven.modules.case.contracts import (
    Case,
    CaseState,
    EvidenceCategory,
    InvestigationStage,
)

from .narration_fold import NarrationFold

_BLOCK = "<evidence_needs> re-verification checklist"

EVIDENCE_NEEDS_MAX_TOKENS = 800
#: The shapes tried in order until one fits: motivator lines, text width,
#: entries per section. The last is about 360 tokens at worst.
_RUNGS = (
    (True, 120, 15),
    (False, 120, 15),
    (False, 60, 15),
    (False, 60, 10),
    (False, 60, 6),
    (False, 60, 3),
    (False, 60, 1),
)


def _uncited_symptom_rows(case: Case) -> EvidenceNeedsFresh:
    """Every symptom_evidence row, stable by its established turn."""
    rows = sorted(
        (
            ev
            for ev in case.evidence
            if ev.category == EvidenceCategory.SYMPTOM_EVIDENCE
        ),
        key=lambda ev: ev.collected_at_turn,
    )
    return EvidenceNeedsFresh(tuple(ev.evidence_id for ev in rows))


def _build_evidence_needs_block(
    case: Case,
    fold: Optional[NarrationFold] = None,
    count: Callable[[str], int] = lambda text: len(text) // 4,
    cap: int = EVIDENCE_NEEDS_MAX_TOKENS,
) -> str:
    """The block within ``cap`` tokens, or ``""`` (``render_evidence_needs``);
    the bare dropped-section marker when no shape fits a cap the assembly
    lowered. ``fold`` is the prompt assembly's (a fresh one per build without
    it). The pool, the record and the fresh rows are read once; the rungs
    only format."""
    identity = CaseIdentity.of(case)
    fold = NarrationFold(case) if fold is None else fold
    need_text = lambda item_id: content_by_id(case, item_id)  # noqa: E731
    row_text = lambda item_id: content_by_id(case, item_id, row=True)  # noqa: E731
    checklist: Callable[[int, int], Optional[tuple[str, ...]]] = lambda *_: ()
    if identity.state == CaseState.INVESTIGATING and identity.current_stage in (
        InvestigationStage.MITIGATION,
        InvestigationStage.TREATMENT,
    ):
        try:
            outcome = fold.outcome(_BLOCK)
            checklist = lambda *_: None  # noqa: E731
            if outcome is not None:
                fresh = (
                    None
                    if outcome.problem.verifying_row_ids
                    else _uncited_symptom_rows(case)
                )
                # A lower rung reads a subset of the rows rung 0 read.
                recheck_checklist(outcome, row_text, fresh)
                checklist = lambda entries, width: recheck_checklist(  # noqa: E731
                    outcome, row_text, fresh, entries=entries, width=width
                )
        except Exception:  # noqa: BLE001 — only the checklist is lost (#2811)
            fold.fail(_BLOCK)
            checklist = lambda *_: None  # noqa: E731
    block = ""
    for motivators, width, entries in _RUNGS:
        block = render_evidence_needs(
            identity,
            need_text,
            fold.needs,
            checklist(entries, width),
            entries=entries,
            width=width,
            motivators=motivators,
        )
        if count(block) <= cap:
            return block
    return _SECTION_DROPPED_MARKER if block else ""
