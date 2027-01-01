"""The one list of what a case's content is, and of what an archive leaves out.

:data:`CASE_CONTENT` is plain data: an archive's manifest holds it, and the
content is built again later from the manifest's copy, not from this module. A
test fails until every table that names a case, and every column, is in it.

An entry of ``tables`` has ``reached_by``, the column that holds the case's id
or, with ``parent``, the key of one of the case's rows in that table; ``sort``,
its primary key; ``columns``, each with the kind it is read as; and what is left
out, each with a key of ``reasons``: the other columns, and paths inside JSON
columns. In a path ``.`` joins object keys, and ``[]`` after a key means every
element of the array under it.

What is left out as ``account``, and the columns a table names in ``accounts``,
hold account ids: the check that none is left inside the content reads them from
here. ``not_accounts`` is what they hold when no account acted.
"""

from typing import Any

#: The reason that marks a column or a path as holding an account id.
ACCOUNT = "account"

_REASONS = {
    "tenancy": "whose data it is and who pays; the manifest names the enterprise",
    ACCOUNT: "an account id: who owns, drives or did something",
    "mark": "where the case is in archiving or deletion",
    "setting": "what the investigation may use; it stays on the case's row",
    "bookkeeping": "written by the software for itself, not part of the case",
}

_METADATA_PATHS = {
    # No longer written; a case not saved since still holds it.
    "kb_context_origin.driver_id": ACCOUNT,
    "offer_record.answers[].answered_by": ACCOUNT,
}


def _table(
    sort: str,
    *,
    reached_by: str = "case_id",
    more: dict[str, Any] | None = None,
    **groups: str,
) -> dict[str, Any]:
    """An entry of ``tables``: its columns by kind, those left out by reason."""
    groups["tenancy"] = "enterprise_id organization_id"
    by_column = {c: group for group, names in groups.items() for c in names.split()}
    return {
        "reached_by": reached_by,
        "sort": sort.split(),
        "columns": {c: g for c, g in by_column.items() if g not in _REASONS},
        "left_out": {c: g for c, g in by_column.items() if g in _REASONS},
        **(more or {}),
    }


CASE_CONTENT: dict[str, Any] = {
    "reasons": _REASONS,
    "not_accounts": ["agent", "engine", "system"],
    "tables": {
        "case_actions": _table(
            "transition_id",
            integer="transition_id",
            text="case_id from_state to_state reason",
            json="metadata",
            time="transitioned_at",
            account="triggered_by",
        ),
        "case_entities": _table(
            "case_id entity_type entity_value evidence_id",
            text="case_id entity_type entity_value evidence_id",
            integer="mention_count",
            boolean="in_error_context",
            time="first_seen_ts",
        ),
        "case_messages": _table(
            "message_id",
            text="message_id case_id role content author_id",
            integer="turn_number token_count",
            json="metadata",
            time="created_at",
            more={"accounts": ["author_id"]},  # it stays: it says who spoke
        ),
        "case_tags": _table(
            "tag_id", integer="tag_id", text="case_id tag", time="created_at"
        ),
        "cases": _table(
            "case_id",
            text="case_id title description state source closure_reason "
            "investigation_strategy",
            integer="current_turn turns_without_progress",
            json="inquiry problem_verification working_conclusion "
            "root_cause_conclusion escalation_state documentation progress metadata "
            "disposition_eligibility",
            time="resolved_at closed_at created_at",
            account="user_id driver_id",
            mark="deleting_since archived_at archive_undone_at",
            bookkeeping="version last_activity_at updated_at",
            setting="use_runbooks use_builtin_runbooks",
            more={"left_out_paths": {"metadata": _METADATA_PATHS}},
        ),
        "causal_edges": _table(
            "edge_id",
            text="edge_id case_id cause_node_id effect_node_id and_group reasoning",
            integer="created_at_turn",
            time="created_at",
        ),
        "causal_node_evidence": _table(
            "node_id evidence_id",
            reached_by="node_id",
            text="node_id evidence_id stance reasoning",
            decimal="stance_confidence",
            integer="linked_at_turn",
            time="created_at",
            more={"parent": "causal_nodes"},
        ),
        "causal_nodes": _table(
            "node_id",
            text="node_id case_id statement node_type node_state validation_method "
            "category refutation_reason rationale",
            decimal="belief",
            boolean="signature_consistent actionable",
            integer="state_epoch generated_at_turn last_updated_turn "
            "last_progress_at_turn iterations_without_progress",
            json="metadata",
            time="proposed_at",
            bookkeeping="updated_at",
        ),
        "evidence": _table(
            "evidence_id",
            text="evidence_id case_id source_file_id category source_type "
            "primary_purpose analysis processing_mode summary extract coverage_source",
            tags="advances_milestones tags",
            boolean="is_primary",
            float="reliability_score",
            integer="collected_at_turn",
            json="metadata",
            time="coverage_start_ts coverage_end_ts created_at",
            account="collected_by",
            bookkeeping="vectorized updated_at",
        ),
        "evidence_need_fulfillment": _table(
            "need_id evidence_id",
            reached_by="need_id",
            text="need_id evidence_id",
            integer="linked_at_turn",
            time="created_at",
            more={"parent": "evidence_needs"},
        ),
        "evidence_needs": _table(
            "need_id",
            text="need_id case_id purpose request_text rationale priority state "
            "obtainability superseded_reason",
            json="motivating_hypothesis_ids surfaced_turns",
            boolean="engine_inferred",
            integer="created_at_turn",
            time="created_at",
            bookkeeping="updated_at",
        ),
        "hypotheses": _table(
            "hypothesis_id",
            text="hypothesis_id case_id root_node_id statement state category "
            "generation_mode rationale retirement_reason refutation_reason",
            decimal="likelihood initial_likelihood",
            integer="generated_at_turn last_updated_turn last_progress_at_turn "
            "iterations_without_progress",
            json="path metadata",
            time="tested_at concluded_at proposed_at",
            account="created_by updated_by",
            bookkeeping="updated_at",
        ),
        "hypothesis_evidence": _table(
            "hypothesis_id evidence_id",
            reached_by="hypothesis_id",
            text="hypothesis_id evidence_id relationship_type",
            decimal="confidence",
            integer="linked_at_turn",
            time="created_at",
            account="linked_by",
            more={"parent": "hypotheses"},
        ),
        "reports": _table(
            "report_id",
            text="report_id case_id report_type title content format "
            "generation_status",
            integer="version generation_time_ms",
            boolean="is_current linked_to_closure",
            json="metadata",
            time="generated_at",
            account="generated_by",
            bookkeeping="updated_at",
        ),
        "solutions": _table(
            "solution_id",
            text="solution_id case_id hypothesis_id node_id quadrant title "
            "description solution_type state risk_level estimated_effort "
            "immediate_action longterm_fix verification_method "
            "verification_evidence_id verification_result",
            json="implementation_steps commands risks metadata",
            float="effectiveness",
            time="verified_at proposed_at applied_at",
            account="proposed_by applied_by",
            bookkeeping="updated_at",
        ),
        "uploaded_files": _table(
            "file_id",
            text="file_id case_id filename content_type content_hash storage_ref "
            "upload_source summary structural_index data_type coverage_source",
            integer="size_bytes uploaded_at_turn",
            json="metadata",
            time="coverage_start_ts coverage_end_ts uploaded_at",
            account="uploaded_by",
        ),
    },
    # Tables that name a case and are left out whole.
    "left_out_tables": {
        "case_archives": {"reason": "the index of the archives themselves"},
        "conversion_drafts": {"reason": "a runbook draft, which outlives the case"},
        "conversion_jobs": {"reason": "runbook work, which outlives the case"},
        "kb_request_receipts": {"reason": "replays of runbook requests"},
        "llm_turn_spend": {
            "reason": "the usage ledger; the daily totals keep the spend",
            "reached_by": "case_id",
            "accounts": ["actor_user_id"],
        },
        "operator_access_audit": {"reason": "the operators' audit"},
        "operator_access_grants": {"reason": "the operators' audit"},
        "resource_shares": {
            "reason": "who can read the case",
            "reached_by": "resource_id",
            "accounts": ["created_by"],
        },
        "turn_receipts": {
            "reason": "replays of turn requests; the messages hold the turns",
            "reached_by": "case_id",
            "accounts": ["author_id"],
        },
    },
}
