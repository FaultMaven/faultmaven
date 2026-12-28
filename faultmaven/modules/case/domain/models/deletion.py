"""A case's hard delete (#1016): what it cleared, as its audit row records it.

``DELETE /cases/{id}`` clears every store that holds the case's data before
the row, and fails rather than deleting the row when one cannot be cleared.
These are the values that travel from the service to the repository's one
transaction: the row, its share rows and the ``case_deleted`` audit row.
"""

import json
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Literal, Tuple

#: Content-bearing stores the delete does NOT clear, each a bounded cache that
#: cannot be looked up by case (ruled 2026-10-19; ``cached_content_tokens`` on
#: #2624). Named in every audit row so the record says what the delete did not
#: reach.
NOT_CLEARED: Dict[str, str] = {
    "llm_response_cache": (
        "in-process LLM response cache (infrastructure/llm/cache.py), per "
        "process; armed only by the structured-output provider override"
    ),
    "cached_content_tokens": (
        "in-process memo of evidence text to its tokens "
        "(core/investigation/cause_assurance.py, @lru_cache(maxsize=4096)), "
        "per process; evicted least recently used"
    ),
}

#: A step of ``ICaseRepository.delete``, given its transaction's session.
BeforeCommit = Callable[[Any], Awaitable[None]]

#: How a user's delete ended. ``will_finish``: the case is marked as being
#: deleted, and this delete could not confirm that it ended: the case is gone
#: already, or the finisher deletes it. ``not_creator``: refused, nothing done.
CaseDeleteOutcome = Literal["deleted", "will_finish", "not_creator"]

#: The ids of what a case's delete clears outside the case, by a short name, for
#: its deletion record.
CaseRecordIds = Callable[[str], Awaitable[Dict[str, List[str]]]]


@dataclass(frozen=True)
class CaseDeletion:
    """One hard delete of a case, as its ``case_deleted`` audit row records it.

    ``cleared`` maps each store the delete cleared to the number of items it
    removed (0 when there was nothing to remove), the runs before and after the
    mark together; a trace its backend had not finished deleting counts in both.
    A delete that resumes at the mark counts its own run only.
    ``not_configured`` names a
    store this deployment does not write to now. It can still hold what an
    earlier configuration recorded, which the delete did not reach (#2581).

    The audit row's ``not_cleared`` list holds content-bearing stores only.
    Left out on purpose: TTL claims and locks that carry no content
    (``turn-inflight:…`` claims, ``turn_idempotency.py``; the case's
    ``case-inflight:…`` lease and the delete's own ``case-deleting:…``
    tombstone, ``infrastructure/concurrency/inflight.py``, #2096;
    ``lock:report_generation:case:…``, ``report_lock_manager.py``) and audit
    trails that must outlive the case (``operator_access_audit``,
    ``operator_access_grants.target_case_id``).
    """

    case_id: str
    enterprise_id: str
    actor_user_id: str | None
    cleared: Dict[str, int] = field(default_factory=dict)
    not_configured: Tuple[str, ...] = ()

    def audit_details(self, shares_removed: int) -> str:
        """The audit row's ``details`` JSON. ``shares_removed`` is the number
        of ``resource_shares`` rows the delete's own transaction removed."""
        return json.dumps(
            {
                "cleared": {**self.cleared, "resource_shares": shares_removed},
                "not_configured": list(self.not_configured),
                "not_cleared": NOT_CLEARED,
            }
        )
