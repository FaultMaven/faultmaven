"""The single pass (plan 7 §2.2): each span decided once, the text read once.

    find_secrets(text) -> [Span(start, end, type)]

1. marks: every written mark is an atom (``marks``). No reader reads one,
   and no trigger inside one opens a window.
2. records: the text's physical lines.
3. readers, record by record, in text order: the token shapes (``shapes``)
   and the network identifiers (``network``). Each shape's trigger is
   searched for once over the atom-free text; a record holding a shape's
   trigger is that shape's window (with the next record for a shape that may
   cross one line break), and the shape's expression is applied over the
   window's atom-free runs only, so no token span holds an atom. A key
   block's expression reads on from its trigger's record over the raw text,
   and its span is cut around any atom it encloses.
4. cap: one step counter for the call. A step is one character in a window
   given to an expression: each trigger search charges every atom-free
   character once, and each window its atom-free characters (a key block,
   the characters it read). Atoms are searched by the trigger scans but
   charged nothing: the one deliberate under-charge, so a second pass is
   charged no more than the first (§2.3 rule 5). The mark scan and the
   record split are uncharged single linear passes. The record at which the
   charge would pass the cap is withheld with every record after it: each
   becomes one ``WITHHELD`` span (D19), and no reader reads it.
5. union: leftmost first, the longer first at one start, the earlier shape
   first at one span; a span overlapping the one before it extends it.

Idempotent by construction: a second pass sees each span as an atom, reads
the same runs between them, opens no window inside one, and is charged no
more than the first pass, so it stops no earlier.

The step counter is exact only while each expression is linear in its
window; ``tests/eval/redaction_acceptance/bounds.py`` checks that by time.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass

from faultmaven.infrastructure.security.secrets import marks
from faultmaven.infrastructure.security.secrets.network import NETWORK
from faultmaven.infrastructure.security.secrets.shapes import SHAPES, Shape

#: Every reader, in priority order.
READERS: tuple[Shape, ...] = SHAPES + NETWORK
#: Where a key block can start, in its trigger's record (lower case).
_BLOCK_START = "-----begin"
#: Steps an atom-free character costs the trigger searches.
TRIGGER_STEPS = len(READERS)
#: The whole-call cap, in steps: four times the steps of the largest
#: realistic text in the acceptance set (``large.py``, 1 MB), re-derived at
#: each build stage as readers are added and fixed at B5 (plan 7 §3 BD).
#: ``test_secrets_single_pass_b1.py`` recomputes it.
CAP = 130_023_672


@dataclass(frozen=True, slots=True)
class Span:
    start: int
    end: int
    type: str


def _records(text: str) -> list[tuple[int, int]]:
    """Each line as ``(start, end)``, its line break included."""
    out, start = [], 0
    while True:
        newline = text.find("\n", start)
        if newline == -1:
            if start < len(text) or not out:
                out.append((start, len(text)))
            return out
        out.append((start, newline + 1))
        start = newline + 1


def _runs(
    text: str, atoms: list[tuple[int, int]], start: int, end: int
) -> list[tuple[int, int]]:
    """The atom-free runs of ``text[start:end]``, in order."""
    out, at = [], start
    i = bisect.bisect_right(atoms, (start, len(text) + 1)) - 1
    i = max(i, 0)
    while i < len(atoms) and atoms[i][0] < end:
        a, b = atoms[i]
        if b > at:
            if a > at:
                out.append((at, a))
            at = max(at, b)
        i += 1
    if at < end:
        out.append((at, end))
    return out


#: The non-ASCII letters `re.IGNORECASE` folds onto an ASCII one that
#: `str.lower()` does not: dotless i and long s, which it leaves alone, and
#: dotted capital I, the one character it lengthens. Mapped so a trigger is
#: found wherever its case-blind shape can match, at the text's offsets.
_IGNORECASE_ASCII_FOLDS = {0x131: "i", 0x17F: "s"}


def _lower(text: str) -> str:
    """``text`` lower-cased for the trigger searches, offset for offset."""
    view = text.replace("\u0130", "i").lower()
    if "\u0131" in view or "\u017f" in view:
        view = view.translate(_IGNORECASE_ASCII_FOLDS)
    return view


def _end_of(found: list[tuple[int, int, int, str]]) -> int:
    """Where the last of ``found`` ends (0 for none)."""
    return -found[-1][1] if found else 0


def _free(runs: list[tuple[int, int]]) -> int:
    return sum(b - a for a, b in runs)


class _Pass:
    """One call: the text read once, records in order, under the cap."""

    def __init__(self, text: str, cap: int) -> None:
        self.text = text
        self.atoms = marks.atoms(text)
        self.records = _records(text)
        self.used = 0
        self.found: list[tuple[int, int, int, str]] = []
        self.stopped = len(self.records)
        self._read(cap)

    def _read(self, cap: int) -> None:
        text, records, atoms = self.text, self.records, self.atoms
        if atoms:
            free = [_free(_runs(text, atoms, a, b)) for a, b in records]
        else:
            free = [b - a for a, b in records]
        # The trigger searches read only as far as their own charge allows.
        searched, total = len(text), 0
        for r, n in enumerate(free):
            total += n * TRIGGER_STEPS
            if total > cap:
                searched = records[r][0]
                break
        triggered = self._triggered(searched)
        block_end: dict[int, int] = {}
        for r, (start, end) in enumerate(records):
            charge = free[r] * TRIGGER_STEPS
            spans = []
            for priority in triggered.get(r, ()):
                reader = READERS[priority]
                if reader.window == "block":
                    if start < block_end.get(priority, 0):
                        continue  # inside a block this reader already read
                    read_to, got = self._block(reader, priority, start, end)
                    charge += read_to - start
                    block_end[priority] = read_to
                else:
                    stop = end
                    if reader.window == "two" and r + 1 < len(records):
                        stop = records[r + 1][1]
                    runs = _runs(text, atoms, start, stop) if atoms else [(start, stop)]
                    charge += _free(runs)
                    got = self._token(reader, priority, runs)
                spans.extend(got)
            if self.used + charge > cap:
                self.stopped = r
                return
            self.used += charge
            self.found.extend(spans)

    def _triggered(self, searched: int) -> dict[int, list[int]]:
        """Each record holding a reader's trigger outside an atom, with those
        readers in priority order. One hit per record is enough, so each
        search goes on from the end of the record it hit."""
        text, records, atoms = self.text, self.records, self.atoms
        low = self.low = _lower(text[:searched])
        starts = [a for a, _ in records]
        atom_starts = [a for a, _ in atoms]

        def atom_end(at: int) -> int:
            """The end of the atom holding ``at``, or -1."""
            i = bisect.bisect_right(atom_starts, at) - 1
            return atoms[i][1] if i >= 0 and at < atoms[i][1] else -1

        triggered: dict[int, list[int]] = {}
        for priority, reader in enumerate(READERS):
            hit: set[int] = set()
            if isinstance(reader.trigger, tuple):
                for literal in reader.trigger:
                    at = low.find(literal)
                    while at != -1:
                        skip = atom_end(at) if atoms else -1
                        if skip != -1:
                            at = low.find(literal, skip)
                            continue
                        r = bisect.bisect_right(starts, at) - 1
                        hit.add(r)
                        at = low.find(literal, records[r][1])
            else:
                m = reader.trigger.search(low)
                while m is not None:
                    skip = atom_end(m.start()) if atoms else -1
                    if skip != -1:
                        m = reader.trigger.search(low, skip)
                        continue
                    r = bisect.bisect_right(starts, m.start()) - 1
                    hit.add(r)
                    m = reader.trigger.search(low, records[r][1])
            for r in hit:
                triggered.setdefault(r, []).append(priority)
        return triggered

    def _token(self, reader: Shape, priority: int, runs) -> list:
        group = "secret" if reader.span == "secret" else 0
        out = []
        for a, b in runs:
            for m in reader.regex.finditer(self.text, a, b):
                start, end = m.span(group)
                if start < end:
                    out.append((start, -end, priority, reader.type))
        return out

    def _block(self, reader: Shape, priority: int, start: int, end: int):
        """Key blocks starting in the record ``[start, end)``, each read on
        from its `-----BEGIN`: how far they read, and their spans, each cut
        around the atoms it encloses."""
        read_to, out = end, []
        begin = self.low.find(_BLOCK_START, start, end)
        while begin != -1:
            at, begin = begin, self.low.find(_BLOCK_START, begin + 1, end)
            if at < _end_of(out):
                continue
            m = reader.regex.match(self.text, at)
            if m is None:
                continue
            read_to = max(read_to, m.end())
            out.extend(
                (a, -b, priority, reader.type)
                for a, b in _runs(self.text, self.atoms, m.start(), m.end())
                if self.text[a:b].strip()
            )
        return read_to, out

    def withheld(self) -> list[Span]:
        """One span per withheld record holding anything but blanks and
        atoms: from its first to its last such character."""
        out = []
        for start, end in self.records[self.stopped :]:
            runs = [
                (a, b)
                for a, b in _runs(self.text, self.atoms, start, end)
                if self.text[a:b].strip()
            ]
            if runs:
                a, b = runs[0][0], runs[-1][1]
                a += len(self.text[a:b]) - len(self.text[a:b].lstrip())
                b -= len(self.text[a:b]) - len(self.text[a:b].rstrip())
                out.append(Span(a, b, "WITHHELD"))
        return out


def _union(found: list[tuple[int, int, int, str]]) -> list[Span]:
    found.sort()
    spans: list[Span] = []
    for start, negative_end, _priority, kind in found:
        end = -negative_end
        if spans and start < spans[-1].end:
            if end > spans[-1].end:
                spans[-1] = Span(spans[-1].start, end, spans[-1].type)
            continue
        spans.append(Span(start, end, kind))
    return spans


def find_secrets(text: str, cap: int = CAP) -> list[Span]:
    """Every credential and network-identifier span in ``text``, in order."""
    one = _Pass(text, cap)
    withheld = [(s.start, -s.end, len(READERS), s.type) for s in one.withheld()]
    return _union(one.found + withheld)


def steps(text: str) -> int:
    """The steps the whole call costs with no cap."""
    return _Pass(text, 1 << 62).used


def reached_cap(text: str) -> bool:
    """Whether the call at ``CAP`` withholds any record of ``text``."""
    one = _Pass(text, CAP)
    return one.stopped < len(one.records)
