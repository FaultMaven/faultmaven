"""Reclassify Evidence Tool — Phase 1.5

Gives the agent a way to correct the classifier's data-type decision on
an existing evidence row without the user leaving the conversation.
Triggered by corrective-intent phrases ("that's actually a log file",
"treat server.log as config") — see the prompt rule in
``core/investigation/prompts/templates/blocks.py``.

The tool delegates to ``EvidenceReclassifier.reclassify_in_turn``, which
handles auth, storage fetch, preprocessing re-run, and the write. This tool
just validates inputs and passes them through. It holds the reclassifier,
not the investigation service: the service is built after the milestone
engine, which is built from this tool's registry, so a tool holding the
service could only ever be constructed with ``None`` (#1941).

Design Reference:
    docs/working/WIP-data-processing-improvement-plan.md Phase 1.5
"""

import logging
from typing import Any, Dict

from faultmaven.config.settings import get_settings
from faultmaven.exceptions import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ServiceException,
    ValidationException,
)
from faultmaven.models.api import DataType
from faultmaven.models.interfaces import ToolResult
from faultmaven.modules.agent.tools.base import AgentTool, ToolContext, tool_failure
from faultmaven.modules.agent.tools.search_file_tool import (
    IdOutcome,
    resolve_case_id,
    upload_without_its_row,
)
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.loggable_key import loggable_ref

logger = logging.getLogger(__name__)


class ReclassifyEvidenceTool(AgentTool):
    """Reclassify an evidence row under a user-specified data type.

    Use this when the user corrects the classifier (e.g. "that's a log,
    not metrics"). Re-runs preprocessing on the stored raw file, updates
    the evidence's structural_index, and records the change in
    ``metadata.extractor.attempts``.

    Behaviour in the agent prompt is to CALL this tool first when such a
    correction is detected, then respond to the substance of the user's
    actual question using the re-extracted structural index (which
    becomes available in the agent's context on the next turn).

    The change is applied to the case the TURN is holding rather than
    persisted on its own (#1465) — see ``execute_with_context``.
    """

    def __init__(self, reclassifier: Any):
        # ``EvidenceReclassifier`` (agent domain). Typed ``Any`` because the
        # tools layer sits below the domain layer (import-linter contract 7).
        self.reclassifier = reclassifier

    @property
    def name(self) -> str:
        return "reclassify_evidence"

    @property
    def description(self) -> str:
        return (
            "Reclassify a previously uploaded evidence file under a "
            "different data type. Use this when the user corrects the "
            "classifier — e.g. 'that's actually a log file', 'treat "
            "server.log as config'. The evidence is re-extracted with "
            "the chosen data type; the new structural index is available "
            "in context on the next turn. Returns the updated "
            "classification so the agent can confirm the change. The "
            "evidence_id is in the <evidence id=...> tag in your context."
        )

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "evidence_id": {
                    "type": "string",
                    "description": (
                        "The evidence_id to reclassify, from the "
                        "<evidence id=...> tag in your context."
                    ),
                },
                "data_type": {
                    "type": "string",
                    "enum": [t.value for t in DataType],
                    "description": (
                        "The correct data type for this evidence. Must "
                        "be one of the DataType enum values."
                    ),
                },
            },
            "required": ["evidence_id", "data_type"],
        }

    async def execute_with_context(
        self,
        params: Dict[str, Any],
        context: ToolContext,
    ) -> ToolResult:
        """Execute reclassification through the evidence reclassifier."""
        if not get_settings().preprocessing.reclassify_enabled:
            return ToolResult(
                success=False,
                data=None,
                error=(
                    "Reclassification is not enabled on this deployment. "
                    "Inform the user and do not retry."
                ),
            )

        evidence_id = params.get("evidence_id")
        data_type_raw = params.get("data_type")
        if not evidence_id or not isinstance(evidence_id, str):
            return ToolResult(
                success=False,
                data=None,
                error="evidence_id is required (string)",
            )
        if not data_type_raw or not isinstance(data_type_raw, str):
            return ToolResult(
                success=False,
                data=None,
                error="data_type is required (string)",
            )
        try:
            data_type = DataType(data_type_raw)
        except ValueError:
            valid = ", ".join(t.value for t in DataType)
            return ToolResult(
                success=False,
                data=None,
                error=f"Unknown data_type '{data_type_raw}'. Valid: {valid}",
            )

        # The case the turn is holding (#1465). This tool runs INSIDE the
        # engine's tool loop, and a turn ends by saving that one object — so a
        # reclassification written to a freshly loaded copy is overwritten
        # seconds later and the model is told it succeeded. Handing the
        # in-flight aggregate to the reclassifier puts the change on the object the
        # turn will actually save.
        #
        # Refused rather than degraded when it is missing. Without it this
        # call is a silent no-op that REPORTS success, and a tool result the
        # model cannot trust is worse than one that says it is unavailable —
        # the model can tell the user, where a lost write it believes in gets
        # asserted back to them. ``_build_tool_context`` always sets it, so
        # this is a guard against a future context built without one, not a
        # path that runs today.
        in_flight_case = context.in_memory_case
        if in_flight_case is None:
            return ToolResult(
                success=False,
                data=None,
                error=(
                    "Reclassification is unavailable on this turn (the "
                    "in-flight case is not attached to the tool context). "
                    "Inform the user and do not retry."
                ),
            )

        try:
            updated = await self.reclassifier.reclassify_in_turn(
                case_id=context.case_id,
                case=in_flight_case,
                evidence_id=evidence_id,
                user_id=context.user_id,
                data_type=data_type,
            )
        except NotFoundError as e:
            # Not ``str(e)``: the storage read raises ``NotFoundError("File",
            # <storage key>)``, an internal key (#2332). Named by the tool's
            # own argument instead; the log names its class (#2889).
            logger.warning(
                "reclassify_evidence: not found for %s: %s",
                loggable_ref(evidence_id),
                exception_log_name(e),
            )
            if e.resource_type != "Evidence":
                error = f"Evidence {evidence_id} has no stored file to re-extract."
            elif resolve_case_id(in_flight_case, evidence_id).outcome is (
                IdOutcome.FOUND
            ):
                # No row has the id, yet the case holds it: an upload's file_id
                # (#2375), answered as the other file tools answer it. The
                # upload itself is not refused: the user's own
                # file_reclassification can reclassify it.
                error = upload_without_its_row(
                    in_flight_case,
                    evidence_id,
                    "reclassify",
                    ": reclassify_evidence reclassifies by evidence row.",
                )
            else:
                error = f"Evidence {evidence_id} was not found in this case."
            return ToolResult(success=False, data=None, error=error)
        # The arms below pass ``str(e)``: every raiser on this path writes its
        # message for the caller (``investigation_service/reclassification.py``),
        # and a storage or driver failure arrives as ``ServiceError``, which
        # none of them catches.
        except AuthorizationError as e:
            return ToolResult(success=False, data=None, error=str(e))
        except ConflictError as e:
            # No backing file — nothing to re-extract.
            return ToolResult(success=False, data=None, error=str(e))
        except ValidationException as e:
            # A REFUSAL the model must not retry — today, a closed case (the
            # reclassifier refuses terminal mutation the way the clarification
            # handler always has) or an in-flight case that is not this one.
            # Without this arm it fell through the catch-all below, which
            # logs a stack trace for a correctly-refused call and hands the
            # model "Reclassification failed: ...", a phrasing it reads as
            # transient and retries.
            return ToolResult(
                success=False,
                data=None,
                error=f"{e}. Inform the user and do not retry.",
            )
        except ServiceException as e:
            return ToolResult(success=False, data=None, error=str(e))
        except Exception as e:
            logger.exception(
                "reclassify_evidence tool failed: %s", exception_log_name(e)
            )
            return tool_failure("Reclassification failed", e)

        return ToolResult(
            success=True,
            data={
                "evidence_id": updated.evidence_id,
                # What the caller ASKED for, under the key whose value domain
                # it belongs to. ``data_type`` is the tool's own parameter and
                # its schema enum is ``DataType``; reporting
                # ``source_type.value`` there answered a 12-value question
                # with a 6-value projection — ask for ``command_output`` and
                # be told ``logs``, which reads as the tool having ignored the
                # request. The projection is still reported, under its own
                # name, because it is what the agent's context will show.
                "data_type": data_type.value,
                "source_type": updated.source_type.value,
                # The row's OWN claim summary, named as such. It is
                # LLM-authored and reclassification deliberately does not
                # touch it; reporting it under a bare ``summary`` beside a
                # note about the re-extracted summary invited the model to
                # read stale claim text as the fresh file summary — the same
                # wrong-domain answer the ``data_type``/``source_type`` split
                # fixes one field over. The file's new summary is not returned
                # here at all; it arrives in context with the file.
                "evidence_summary": updated.summary,
                "note": (
                    "Reclassification complete. The re-extracted structural "
                    "index and summary belong to the FILE behind this "
                    "evidence and arrive in your context on the next turn — "
                    "they are not in this result. ``evidence_summary`` above "
                    "is this row's own unchanged claim. Every evidence row "
                    "backed by that file now reports the new source type."
                ),
            },
        )
