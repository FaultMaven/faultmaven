"""Turn-record bookkeeping for routes the milestone engine never sees.

Owns the backstop that gives a SERVICE-dispatched turn (greeting,
file-reclassification, out-of-band) the same ``TurnProgress`` accounting the
engine's own Step 6 would have written, the knowledge-base citation rendering,
and the ``UploadedFile.data_type`` <-> ``EvidenceSourceType`` fold shared by
the published attachment result and the reclassification metric's label.
"""

from datetime import datetime
from typing import Any, Optional

from faultmaven.core.investigation.kb_prompt import TURN_METADATA_KB_PROMPTED
from faultmaven.core.investigation.milestone_engine.progress import (
    record_promptless_turn,
    score_progress,
)
from faultmaven.core.preprocessing.models import unified_data_type_of
from faultmaven.infrastructure.observability.evidence_metrics import (
    EVIDENCE_MARK_LINKED_FAILURES_TOTAL,
)
from faultmaven.models.api import DataType, Source, SourceType
from faultmaven.modules.case.contracts import (
    MESSAGE_METADATA_AGENT_SYNTHESIZED,
    MESSAGE_METADATA_KB_SOURCES,
    Case,
    TurnOutcome,
)
from faultmaven.modules.case.domain.models.evidence import (
    EvidenceSourceType,
    UploadedFile,
)
from faultmaven.modules.knowledge.taxonomy import status_of

# Cross-module imports via contracts (Principle 2: Vertical Modules with Contracts)


def _record_mark_linked_failure(outcome: str) -> None:
    """Count a sidecar mark_linked failure without ever failing the upload.

    The metric is an observability side-channel on an already-persisted upload;
    a broken/absent Prometheus registry must not turn a successful turn into a
    500. Same swallow-everything posture the sweep's counters use.
    """
    try:
        EVIDENCE_MARK_LINKED_FAILURES_TOTAL.labels(outcome=outcome).inc()
    except Exception:  # pragma: no cover - metrics must never break a turn
        pass


def _backfill_consumed_turn(
    case: "Case",
    *,
    user_message: str,
    agent_response: str,
    metadata: dict[str, Any],
) -> None:
    """Record a ``TurnProgress`` for a consumed turn that recorded none (#1264).

    A no-op whenever the turn already has an entry, which is every route that
    reaches the milestone engine's turn bookkeeping. It fires for the three that
    do not: ``GREETING`` and ``FILE_RECLASSIFICATION`` (answered in this service,
    never calling the engine) and the engine's terminal short-circuit, which
    returns before Step 6.

    Keyed on the LAST entry's number rather than on membership, because
    ``turn_history`` is maintained strictly consecutive by
    ``Case.reconcile_turn_sequence`` — so "the tail is not this turn" is exactly
    "this turn was not recorded", and the check stays O(1) on a list that grows
    with the case.

    **The record is a real one, not a placeholder.** ``turn_history`` is not
    only a counter: ``prompts/context_builder`` renders it as the prompt's
    EARLIER TURNS block and reads ``[-1].system_notices``, and
    ``working_conclusion_generator`` / ``progress_monitor`` window it for
    momentum and loop detection. A minimal entry is therefore not "honest but
    small" — it actively destroys what those readers need:

    * ``progress_made`` comes from :func:`score_progress` — the same predicate
      the engine's own deterministic branches use, applied with the same
      monotone write, NOT a hardcoded ``False``. The turns route accepts an
      intent alongside files, so a clarification click can carry a genuinely
      novel upload — and ``_finish_deterministic_turn`` is explicit that such an
      upload counts. Hardcoding False would report an inert turn on one where
      the user supplied new data, and leave the stall counter climbing through
      it.

      The score is written BACK onto *metadata* (#1270), not merely consumed
      here. All three backstopped routes hand over a dict carrying a hardcoded
      ``progress_made: False`` beside the turn's upload keys, and that same dict
      is what the #1142 telemetry row, ``TurnResponse.progress_made`` and the
      persisted assistant ``case_messages`` row all read. Scoring without
      writing back left them reporting ``progress_made: false`` beside
      ``arms.novel_files_uploaded: 1`` and ``turns_without_progress: 0`` — one
      turn, one decision, three surfaces disagreeing. (The GREETING handler's
      "the flag says False and the counter is unchanged, which agree" was true
      when written; #1264 made this function touch the counter and left the flag
      behind.) The early return above is what keeps the write off every route
      that reached the engine's Step 6, where ``progress_made`` is already
      authoritative.
    * the summaries carry the real text. ``_build_graduated_history`` renders
      from the record when one exists and falls back to the message text only
      when it is MISSING, so an empty record does not leave the text alone — it
      REPLACES it with "User message → conversation".
    * ``system_notices`` are FORWARDED from the previous turn. They are read off
      ``turn_history[-1]`` and is meant for the next prompt; these routes build
      no prompt, so they have not consumed it. Dropping it would silently
      swallow a reasoning-validation error whenever a greeting landed between
      two engine turns. The rule lives in :func:`record_promptless_turn`, the
      builder this shares with the engine's deterministic branches, so it
      cannot hold in one copy and not the other (#1688).
    """
    if case.turn_history and case.turn_history[-1].turn_number == case.current_turn:
        return

    record_promptless_turn(
        case,
        user_message=user_message,
        agent_response=agent_response,
        progress_made=score_progress(metadata),
        milestones_completed=metadata.get("milestones_completed"),
        outcome=metadata.get("outcome") or TurnOutcome.CONVERSATION,
        # #1451: the engine's terminal short-circuit reports a placeholder it
        # synthesized on the metadata; a blank answer is about to be replaced
        # by this service's own backstop marker. Either way the summary is not
        # something the agent said.
        agent_response_synthesized=(
            bool(metadata.get(MESSAGE_METADATA_AGENT_SYNTHESIZED))
            or not (agent_response or "").strip()
        ),
    )


_DATA_TYPE_TO_SOURCE_TYPE: dict[DataType, EvidenceSourceType] = {
    DataType.LOGS_AND_ERRORS: EvidenceSourceType.LOGS,
    DataType.ERROR_REPORT: EvidenceSourceType.LOGS,
    DataType.COMMAND_OUTPUT: EvidenceSourceType.LOGS,
    DataType.TRACE_DATA: EvidenceSourceType.LOGS,
    DataType.METRICS_AND_PERFORMANCE: EvidenceSourceType.METRICS,
    DataType.PROFILING_DATA: EvidenceSourceType.METRICS,
    DataType.STRUCTURED_CONFIG: EvidenceSourceType.CONFIGURATION,
    DataType.SOURCE_CODE: EvidenceSourceType.CODE,
    DataType.DOCUMENTATION: EvidenceSourceType.TEXT,
    DataType.UNSTRUCTURED_TEXT: EvidenceSourceType.TEXT,
    DataType.VISUAL_EVIDENCE: EvidenceSourceType.IMAGE,
    DataType.UNANALYZABLE: EvidenceSourceType.TEXT,
}


def _date_in(raw: Any) -> Optional[str]:
    """The date ``raw`` gives, as YYYY-MM-DD, or ``None``. It is what an author
    typed in a runbook's frontmatter, so anything else stays out of the row."""
    try:
        return datetime.fromisoformat(str(raw).strip()).date().isoformat()
    except ValueError:
        return None


def _kb_sources(entries: list[dict]) -> list[Source]:
    """Render the turn's runbook entries as citable ``Source`` entries.

    ``entries`` is what the engine reported (``TURN_METADATA_KB_PROMPTED``):
    the sections the question lookup showed, and those the reply says it drew
    on (``kb_tool_citations.py``).

    ``Source`` was never constructed anywhere before fm#1361, which is why the
    Copilot's citation components were unreachable. Only ``knowledge_base`` is
    emitted here; the published enum admits five more values (see the 3.3.0
    entry in ``api/contract_version.py``).

    ``content`` carries the matched EXCERPT rather than the title: the client
    shows a content preview and reads the title from ``metadata``.
    ``confidence`` is the retrieval score, a cosine.

    Defensive about entry shape: a citation list must never be the thing that
    fails a turn that otherwise succeeded.
    """
    sources: list[Source] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        status = status_of(entry.get("status"))
        metadata = {
            "document_id": entry.get("parent_document_id"),
            "title": entry.get("title"),
            # Which search found it: "question", the lookup for a question the
            # user asked about the knowledge base (KB_QUESTION_TRIGGER); "kb_qa",
            # the model's own (KB_QA_TRIGGER); "symptom", the engine's for the
            # problem statement, on a turn whose model could not search
            # (KB_STATEMENT_TRIGGER). Rows stored before also hold "root_cause".
            "trigger": entry.get("trigger"),
            # The runbook's own, as they were on this turn. An upload can name
            # any text for either: only a known state and a date are kept.
            "status": status.value if status else None,
            "last_updated": _date_in(entry.get("last_updated")),
        }
        score = entry.get("score")
        sources.append(
            Source(
                type=SourceType.KNOWLEDGE_BASE,
                content=str(entry.get("summary") or entry.get("title") or ""),
                confidence=float(score) if isinstance(score, (int, float)) else None,
                metadata=metadata,
            )
        )
    return sources


def _record_turn_kb_sources(turn_meta: dict) -> None:
    """Build this turn's ``sources`` from what its reply cites, for the row.

    Takes the engine's raw report (``TURN_METADATA_KB_PROMPTED``) out of
    ``turn_meta`` and writes the published form under
    ``MESSAGE_METADATA_KB_SOURCES``, which the assistant row persists and the
    turn response reads. A turn that cites none records nothing. Every entry
    came from a search run for this turn, so each is ``new_this_turn``.
    """
    sources = _kb_sources(turn_meta.pop(TURN_METADATA_KB_PROMPTED, None) or [])
    if not sources:
        return
    for source in sources:
        source.new_this_turn = True
    turn_meta[MESSAGE_METADATA_KB_SOURCES] = [
        source.model_dump(mode="json") for source in sources
    ]


def cited_runbook_ids(turn_meta: dict) -> list[str]:
    """The runbooks this turn's ``sources`` name, each once, in their order."""
    ids = (
        (source.get("metadata") or {}).get("document_id")
        for source in turn_meta.get(MESSAGE_METADATA_KB_SOURCES) or []
    )
    return list(dict.fromkeys(str(i) for i in ids if i))


def _infer_source_type(data_type: DataType) -> EvidenceSourceType:
    return _DATA_TYPE_TO_SOURCE_TYPE.get(data_type, EvidenceSourceType.TEXT)


def _published_source_type(uploaded_file: "UploadedFile") -> str:
    """``AttachmentResult.source_type`` for *uploaded_file*: the 6-valued string.

    ``UploadedFile.data_type`` holds the fine-grained ``DataType`` on rows
    written since #583 and the 6-valued string on rows written before; the
    API field is documented as the 6-valued vocabulary, so it is folded here
    rather than changing the published contract. An unrecognised value is
    passed through rather than erased — it is what the row says.

    No coercion of a non-string: the field is ``Optional[str]``, its writers
    store ``DataType.value`` off a required field, and the repositories load a
    string column, so none reaches here in production. The only way one
    does is a test double whose preprocessing result lacks a real
    ``detailed_data_type`` — and failing ``AttachmentResult`` validation
    loudly is the right outcome for that, not a ``str()`` of a Mock.
    """
    stored = uploaded_file.data_type
    folded = unified_data_type_of(stored)
    return folded.value if folded else (stored or "")
