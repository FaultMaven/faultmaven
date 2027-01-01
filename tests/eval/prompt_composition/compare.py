"""Compare prompt versions by labelled replies: the gate (README.md).

``compare`` gives numbers only for replies that are fully labelled and like for
like, against a target and a margin written down first. ``tally`` counts other
rows too, and says what is not like for like about them.
"""

from __future__ import annotations

import math
from collections import Counter
from fractions import Fraction
from typing import Any, Iterable, Mapping, NamedTuple, Optional

#: The README's table defines each. No other label is accepted.
LABELS = frozenset("RPLXCON")


class Outcome(NamedTuple):
    """What is counted: some labels, or a yes/no field; and which way is better."""

    labels: frozenset
    field: Optional[str]
    better: int

    def hit(self, row: Mapping[str, Any]) -> Optional[bool]:
        """Whether a reply has it; ``None`` when that was not labelled."""
        return row.get(self.field) if self.field else row.get("label") in self.labels


#: Reported apart, never added.
OUTCOMES = {
    "plain repeats": Outcome(frozenset("R"), None, -1),
    "repeats": Outcome(frozenset("RP"), None, -1),
    "moved to logs": Outcome(frozenset("LX"), None, -1),
    "new kinds of check": Outcome(frozenset("CO"), None, +1),
    "asks for nothing": Outcome(frozenset("N"), None, -1),
    "says a sent file is missing": Outcome(frozenset(), "says_missing", -1),
    "asked for the output that holds the cause": Outcome(
        frozenset(), "asked_for_cause", +1
    ),
}


#: What every row states. ``asked_for_cause`` is stated by all rows or by none.
FIELDS = {
    "version": str,
    "turn": int,
    "repeat": int,
    "label": str,
    "label_set": str,
    "search_results": str,
    "says_missing": bool,
}


class Paired(NamedTuple):
    """One outcome of one version beside the baseline's: how many replies of
    how many, and on how many turns its share was lower or higher."""

    count: int
    replies: int
    base_count: int
    base_replies: int
    turns_lower: int
    turns_higher: int
    sign_p: float


class NotLikeForLike(ValueError):
    """The replies cannot be compared; the message says why."""


class Tally(NamedTuple):
    versions: dict[str, dict[str, Optional[Paired]]]
    not_like_for_like: list[str]


def sign_p(lower: int, higher: int) -> float:
    """The two-sided sign test's p; turns with equal shares do not count."""
    n = lower + higher
    tail = sum(math.comb(n, k) for k in range(min(lower, higher) + 1))
    return min(1.0, 2 * tail / 2**n)


def _unstated(rows: list[Mapping[str, Any]]) -> list[str]:
    """The fields that some row lacks, or states with a value of another type."""
    if not all(isinstance(row, Mapping) for row in rows):
        return list(FIELDS)
    fields = dict(FIELDS)
    if any("asked_for_cause" in row for row in rows):
        fields["asked_for_cause"] = bool
    # By exact type, because a bool is an int.
    return [k for k, t in fields.items() if any(type(r.get(k)) is not t for r in rows)]


def _objections(rows: list[Mapping[str, Any]], baseline: str) -> list[str]:
    """Why ``rows`` are not like for like; empty when they are."""
    unstated = _unstated(rows)
    if unstated:
        return [f"fields that not every reply states properly: {unstated}"]
    found = []
    unknown = {row["label"] for row in rows} - LABELS
    if unknown:
        found.append(f"labels that are not in the rules: {sorted(unknown)}")
    results = {row["search_results"] for row in rows}
    if results != {"shared"}:
        found.append(f"replies did not share the same search results: {results}")
    sets = {row["label_set"] for row in rows}
    if len(sets) != 1:
        found.append(f"not labelled in one shuffled set: {sorted(sets)}")
    versions = {row["version"] for row in rows}
    if type(baseline) is not str or baseline not in versions or len(versions) < 2:
        found.append(f"no version beside the baseline {baseline!r}: {versions}")
    seen = {(row["turn"], row["version"]) for row in rows}
    lacking = {(t, v) for t, _ in seen for v in versions} - seen
    if lacking:
        found.append(f"turns that lack a version: {sorted(lacking)}")
    if len({(r["version"], r["turn"], r["repeat"]) for r in rows}) != len(rows):
        found.append("a reply is there twice")
    # Else a version's share of all replies is not the mean of its turns'.
    counts = Counter((row["version"], row["turn"]) for row in rows)
    uneven = {v for v in versions if len({counts[v, t] for t, _ in seen}) != 1}
    if uneven:
        found.append(f"not as many replies on every turn: {sorted(uneven)}")
    return found


def _paired(rows: list, base: list, outcome: Outcome) -> Optional[Paired]:
    """``None`` when a reply was not labelled for the outcome."""
    if any(outcome.hit(row) is None for row in rows + base):
        return None
    turns = {row["turn"] for row in rows} & {row["turn"] for row in base}

    def share(replies: list, turn: int) -> float:
        hits = [outcome.hit(row) for row in replies if row["turn"] == turn]
        return sum(hits) / len(hits)

    lower = sum(share(rows, t) < share(base, t) for t in turns)
    higher = sum(share(rows, t) > share(base, t) for t in turns)
    count, base_count = (sum(map(outcome.hit, replies)) for replies in (rows, base))
    return Paired(
        count, len(rows), base_count, len(base), lower, higher, sign_p(lower, higher)
    )


def tally(rows: Iterable[Mapping[str, Any]], baseline: str = "base") -> Tally:
    """Count the replies as they are. Not a result: read what it objects to."""
    rows = list(rows)

    def of(version: str) -> list:
        return [row for row in rows if row["version"] == version]

    counted = {
        version: {
            name: _paired(of(version), of(baseline), outcome)
            for name, outcome in OUTCOMES.items()
        }
        for version in sorted({row["version"] for row in rows} - {baseline})
    }
    return Tally(counted, _objections(rows, baseline))


class Result(NamedTuple):
    """``worse`` lists, by version, the outcomes other than the target whose
    share of replies got worse by more than the margin."""

    target: str
    margin: float
    versions: dict[str, dict[str, Optional[Paired]]]
    worse: dict[str, list[str]]


def compare(
    rows: Iterable[Mapping[str, Any]],
    *,
    baseline: str = "base",
    target: Optional[str] = None,
    margin: Optional[float] = None,
) -> Result:
    """Every outcome of each version beside the baseline's, or
    ``NotLikeForLike``. ``target`` is the outcome the change is meant to
    improve; ``margin`` is the share of replies another may lose, from 0 to
    below 1."""
    rows = list(rows) if isinstance(rows, Iterable) else []
    objections = _objections(rows, baseline)
    if type(target) is not str or target not in OUTCOMES or margin is None:
        objections.append("no target and margin were written down first")
    elif not _unstated(rows) and any(OUTCOMES[target].hit(r) is None for r in rows):
        objections.append(f"the target was not labelled: {target}")
    # Not a number fails the range too.
    if margin is not None and (type(margin) not in (int, float) or not 0 <= margin < 1):
        objections.append(f"the margin is not a share from 0 to below 1: {margin}")
    if objections:
        raise NotLikeForLike("; ".join(objections))
    counted = tally(rows, baseline)

    def loss(name: str, p: Paired) -> float:
        # Exact until the end, so that a loss equal to the margin is not more.
        rise = Fraction(p.count, p.replies) - Fraction(p.base_count, p.base_replies)
        return float(-rise * OUTCOMES[name].better)

    worse = {
        version: [
            name
            for name, p in outcomes.items()
            if name != target and p is not None and loss(name, p) > margin
        ]
        for version, outcomes in counted.versions.items()
    }
    return Result(target, margin, counted.versions, worse)
