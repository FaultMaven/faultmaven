"""What one prompt build cut, and why (#3411).

A section is *squeezed* when its allotment is more than
``SQUEEZE_THRESHOLD_TOKENS`` under its natural size, the size it renders
uncut. The cause is ``cap`` when the section's own cap bound it with budget to
spare (the journal's ``PROMPT_JOURNAL_MAX_TOKENS``, the conversation's
``CONVERSATION_HISTORY_MAX_TOKENS``), and ``budget`` when the target did. Only
a budget cut argues for a larger target. Sizes are the ones the allocator and
the evidence renderer already hold: nothing is rendered to measure.
"""

from __future__ import annotations

import collections
import dataclasses
from typing import Dict, Iterable, Optional

#: The one definition of squeezed: more tokens than this under natural size.
SQUEEZE_THRESHOLD_TOKENS = 8

#: Every section a build can cut, the label set of the section metric.
SECTIONS = (
    "evidence",
    "conversation_history",
    "investigation_journal",
    "standing_facts",
    "kb_results",
    "tool_results",
    "entity_highlights",
    "working_conclusion",
    "evidence_needs",
    "user_message",
)
CAUSES = ("cap", "budget")
#: Why the minimal fallback prompt replaced the assembled one: ``none`` when
#: it did not.
FALLBACK_REASONS = ("none", "starvation", "overflow", "context_length")


@dataclasses.dataclass(frozen=True)
class SectionCut:
    natural: int
    allotted: int
    #: What the section rendered at (a conversation can render at a smaller
    #: fidelity than its allotment); the uncut estimate adds back from it.
    rendered: int
    cause: str
    #: The section's own cap, when it has one; ``None`` when only the budget
    #: bounds it.
    own_cap: Optional[int] = None


@dataclasses.dataclass
class SectionAllocation:
    """Filled by one build of the section ctx."""

    cuts: Dict[str, SectionCut] = dataclasses.field(default_factory=dict)
    journal_entries: int = 0
    journal_omitted: collections.Counter = dataclasses.field(
        default_factory=collections.Counter
    )

    def offer(
        self,
        section: str,
        *,
        natural: int,
        allotted: int,
        rendered: int,
        own_cap: Optional[int] = None,
    ) -> None:
        """Record ``section`` when it was squeezed."""
        if natural - allotted <= SQUEEZE_THRESHOLD_TOKENS:
            return
        short = _bound(natural, own_cap) - allotted
        cause = "budget" if short > SQUEEZE_THRESHOLD_TOKENS else "cap"
        self.cuts[section] = SectionCut(natural, allotted, rendered, cause, own_cap)

    def omit(self, entries: Iterable) -> None:
        """Journal entries the build left out, counted by ``entry_type``."""
        self.journal_omitted.update(e.entry_type for e in entries)

    def budget_shortfall(self) -> int:
        """Tokens the budget withheld: what each budget cut would render
        within its own cap, less what it rendered. A cap cut adds nothing, as
        no target removes it."""
        return sum(
            max(0, _bound(c.natural, c.own_cap) - c.rendered)
            for c in self.cuts.values()
            if c.cause == "budget"
        )


def _bound(natural: int, own_cap: Optional[int]) -> int:
    return natural if own_cap is None else min(natural, own_cap)


def turn_band(turn: int) -> str:
    """The turn-number band the per-turn metrics are labelled with."""
    if turn <= 3:
        return "1-3"
    if turn <= 6:
        return "4-6"
    if turn <= 9:
        return "7-9"
    if turn <= 14:
        return "10-14"
    return "15+"


TURN_BANDS = ("1-3", "4-6", "7-9", "10-14", "15+")
