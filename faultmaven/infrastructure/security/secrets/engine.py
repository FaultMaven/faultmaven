"""The single pass (plan 7 §2.2): each span decided once, the text read once.

    find_secrets(text) -> [Span(start, end, type)]

1. marks: every written mark is an atom (``marks``). No reader reads one,
   and no trigger inside one opens a window.
2. records: the text's physical lines.
3. readers, record by record, in text order: the token shapes (``shapes``)
   and the network identifiers (``network``). Each shape's trigger is
   searched for once over the atom-free text; each atom-free run holding a
   hit is that shape's window (on through blank records to the next record
   that is not blank, for a shape that may cross line breaks, never past an
   atom), so no token span holds an atom. A key block's expression reads on
   from each `-----BEGIN` in its trigger's record over the raw text, and its
   span is cut around any atom it encloses. Then the line reader
   (``lines``, ``LINE``), triggered by the key rule's words: it reads the
   record's every ``key<sep>value`` pair, and its SQL, XML and code forms,
   on the bytes no structure region owns (``structure``: regions are found
   and read before the record walk, and own their extent but what they
   lend the line reader).
4. settle: each atom-free gap of a record that a span bounds (a span that
   begins or ends in the record, whichever record's reader found it) is read
   again, sliced out, by the readers triggered on the run holding it, until
   a round finds nothing. A slice's edge is what a mark's edge is to every
   shape (no boundary class holds `[`, `]`, `<` or `>`), so the first pass
   reads a shape at a span's edge as the second pass will. This binds the
   shapes only: R13 (text glued after a mark stays as the first pass left
   it) is about a keyed value's extent.
5. cap: one step counter for the call. A step is one character in a window
   given to an expression: each trigger search charges every atom-free
   character once, each window and each settled gap its characters once per
   reader, a key block the atom-free characters it read, and each settle
   round its bookkeeping. Atoms are charged nothing (searched by the trigger
   scans, never read): the one deliberate under-charge, so a second pass is
   charged no more than the first (§2.3 rule 5). The mark scan and the
   record split are uncharged single linear passes. The record at which the
   charge would pass the cap is withheld with every record after it: each
   becomes one ``WITHHELD`` span (D19), and no reader reads it.
6. union: leftmost first, the longer first at one start, the earlier shape
   first at one span; a span overlapping the one before it extends it.

Idempotent by construction: a second pass sees each span as an atom, reads
the same runs between them (the gaps step 4 already read), opens no window
inside one, and is charged no more than the first pass, so it stops no
earlier.

The step counter is exact only while each expression is linear in its
window; ``tests/eval/redaction_acceptance/bounds.py`` checks that by time.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from itertools import accumulate
from typing import Optional

from faultmaven.infrastructure.security.secrets import keys, lines, marks, structure
from faultmaven.infrastructure.security.secrets.network import NETWORK
from faultmaven.infrastructure.security.secrets.shapes import SHAPES, Shape

#: The line reader (``lines``), as a reader of the record walk: triggered by
#: the key rule's words and its own, it reads a record's lines itself.
LINE = Shape(
    "LINE",
    re.compile("(?!)"),
    keys.TRIGGER_WORDS + lines.EXTRA_TRIGGERS,
    window="line",
)
#: Every shape reader, in priority order; a pass reads a record with these,
#: then the line reader.
READERS: tuple[Shape, ...] = SHAPES + NETWORK
#: Where a key block can start, in its trigger's record (lower case).
_BLOCK_START = "-----begin"
#: The settle rounds a record may take (main's ``_MAX_MASKED_ROUNDS``): a
#: record whose last round still finds a span is withheld whole (its spans
#: kept), so a chain of shapes each read only once its neighbour is written
#: costs linear work. The last round must find nothing, so a record settles
#: in at most seven productive rounds.
SETTLE_ROUNDS = 8
#: Steps a record a trigger hit opened a window in costs beyond its
#: characters, and steps each window, each settle round and each gap a
#: round reads cost beyond their characters: their fixed work, so the counter bounds time on short records too
#: (``bounds.py --per-step``).
RECORD_STEPS = 1024
ROUND_STEPS = 1024
GAP_STEPS = 128
WINDOW_STEPS = 128
#: Steps an atom-free character costs the region search (the line's YAML
#: test and the JSON start search), and the trigger searches beside it.
SCAN_STEPS = 2
#: The line reader's trigger is one search more.
TRIGGER_STEPS = len(READERS) + 1 + SCAN_STEPS
#: The whole-call cap, in steps: four times the steps of the largest
#: realistic text in the acceptance set (``large.py``, 1 MB), re-derived at
#: each build stage as readers are added and fixed at B5 (plan 7 §3 BD).
#: ``test_secrets_single_pass_b1.py`` recomputes it.
CAP = 1_380_465_600


@dataclass(frozen=True, slots=True)
class Span:
    start: int
    end: int
    type: str


def _records(text: str) -> list[tuple[int, int]]:
    """Each line as ``(start, end)``, its line break included."""
    ends = list(accumulate(len(line) + 1 for line in text.split("\n")))
    ends[-1] -= 1  # the last line has no line break
    if len(ends) > 1 and ends[-1] == ends[-2]:
        ends.pop()  # nor a line after a final line break
    return list(zip([0] + ends[:-1], ends))


def _may_yield(stood: str, shapes: bool) -> bool:
    """Whether a pass over a string's content (``stood``: its atoms shown as
    ``1``) can find a span. A region needs a bracket or a line that opens a
    key or a list item (``structure.may_hold_region``), and yields a span
    only under a key the key rule reads (a name/value pair's name and a
    Secret's `kind` included), which holds one of its words, or one an
    escape decodes into (a backslash). A shape needs one of its triggers. A
    content that can yield nothing is not read again."""
    low = keys.lower(stood)
    if lines.may_read(low):
        return True  # the line reader, and a region under a key it reads
    if structure.may_hold_region(stood) and "\\" in stood:
        return True
    return shapes and _ANY_TRIGGER.search(low) is not None


#: Every reader's trigger as one expression (each regex keeps its flags).
_ANY_TRIGGER = re.compile(
    "|".join(
        (
            "|".join(map(re.escape, r.trigger))
            if isinstance(r.trigger, tuple)
            else f"(?{'a' if r.trigger.flags & re.ASCII else ''}:{r.trigger.pattern})"
        )
        for r in READERS
    )
)


def _end_of(found: list[tuple[int, int, int, str]]) -> int:
    """Where the last of ``found`` ends (0 for none)."""
    return -found[-1][1] if found else 0


def _holds(view: str, trigger) -> bool:
    """Whether ``view`` (lower case) holds ``trigger``."""
    if isinstance(trigger, tuple):
        return any(literal in view for literal in trigger)
    return trigger.search(view) is not None


def _merged(spans) -> list[tuple[int, int]]:
    """``spans`` as sorted, disjoint ``(start, end)`` intervals."""
    out: list[tuple[int, int]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _minus(runs, cover) -> list[tuple[int, int]]:
    """The parts of ``runs`` that ``cover`` (sorted, disjoint) leaves."""
    out, i = [], 0
    for a, b in runs:
        while i < len(cover) and cover[i][1] <= a:
            i += 1
        j, at = i, a
        while j < len(cover) and cover[j][0] < b:
            if cover[j][0] > at:
                out.append((at, cover[j][0]))
            at = max(at, cover[j][1])
            j += 1
        if at < b:
            out.append((at, b))
    return out


def _free(runs: list[tuple[int, int]]) -> int:
    return sum(b - a for a, b in runs)


class _Pass:
    """One call: the text read once, records in order, under the cap."""

    def __init__(
        self,
        text: str,
        cap: int,
        depth: int = 0,
        shapes: bool = True,
        regions: bool = True,
        memo: Optional[dict] = None,
        atoms: Optional[list[tuple[int, int]]] = None,
    ) -> None:
        self.text = text
        self.depth = depth
        # The line reader's memo (``lines.Lines.line``), one per call: a line
        # rule 3a's flat read read is not read again by the pass.
        self.memo: dict = {} if memo is None else memo
        # Rule 3a's reading of the lines a parse failed on is flat: the
        # shapes and the line reader, no structure reader (``_flat``).
        self.with_regions = regions
        # A string's content read again (``structure``) skips the shapes and
        # network identifiers when it is the raw text they already read.
        self.readers = READERS + (LINE,) if shapes else (LINE,)
        self.atoms = marks.atoms(text) if atoms is None else atoms
        self.index = marks.AtomIndex(self.atoms)
        self.records = _records(text)
        self.starts = [a for a, _ in self.records]
        self.used = 0
        self.found: list[tuple[int, int, int, str]] = []
        self.stopped = len(self.records)
        self.unsettled: list[int] = []  # records withheld for not settling
        self.regional: list[tuple[int, int, int, str]] = []  # region spans
        self.region_records: list[int] = []  # the record each region starts in
        # Each parse attempt's record and how far it read (``_pull_back``).
        self.extents: list[tuple[int, int]] = []
        self._read(cap)
        self._pull_back()

    def _read(self, cap: int) -> None:
        text, records, atoms = self.text, self.records, self.atoms
        free = [self.index.free(a, b) for a, b in records]
        # What the trigger searches charge up to and including each record:
        # a record no trigger hit costs only that, so the walk visits only
        # the records a hit opened a window in.
        steps = TRIGGER_STEPS if len(self.readers) > 1 else 1 + SCAN_STEPS
        searches = list(accumulate(n * steps for n in free))
        searched = bisect.bisect_right(searches, cap)
        searches = self._structure(searches, searched, cap)
        searched = bisect.bisect_right(searches, cap)
        self.low = keys.lower(
            text[: records[searched][0] if searched < len(records) else len(text)]
        )
        block_end: dict[int, int] = {}
        carry: list[tuple[int, int, int, str]] = []  # spans reaching on
        extra, after = 0, 0  # the windows' and settles' charge; next record
        regional, k, active = self.regional, 0, []
        line_only = len(self.readers) - 1  # the line reader's priority
        n_regional, found = len(regional), self.found
        for r, hits in self._hit_records(searched):
            # The first record before ``r`` the trigger searches overrun.
            over = bisect.bisect_right(searches, cap - extra, after, r)
            if over < r:
                self._stop(over, searches, extra)
                return
            if r == len(records):
                break
            start, end = records[r]
            if (
                not carry
                and not active
                and len(hits) == 1
                and hits[0][0] == line_only
                and (k >= n_regional or regional[k][0] >= end)
            ):
                # Only the line reader hit, and no span bounds a gap here:
                # nothing to settle (the settle reads token windows only).
                got, cost = self._line(r)
                charge = RECORD_STEPS + cost
                if searches[r] + extra + charge > cap:
                    self._stop(r, searches, extra)
                    return
                extra += charge
                after = r + 1
                if got:
                    found.extend(got)
                    carry.extend(c for c in got if -c[1] > end)
                continue
            charge, spans = RECORD_STEPS, []
            here = searches[r] + extra
            # The region spans this record holds part of: they bound gaps the
            # settle reads, as any span does.
            while k < len(regional) and regional[k][0] < end:
                active.append(regional[k])
                k += 1
            if active:
                active = [c for c in active if -c[1] > start]
            for priority, windows in hits:
                reader = self.readers[priority]
                if reader.window == "block":
                    since = max(start, block_end.get(priority, 0))
                    if since >= end:
                        continue  # inside a block this reader already read
                    read_to, got = self._block(reader, priority, since, end)
                    charge += self._free_in(since, read_to)
                    block_end[priority] = read_to
                elif reader.window == "line":
                    got, cost = self._line(r)
                    charge += cost
                else:
                    if reader.window == "two":
                        windows = [(a, self._two(r, a, b)) for a, b in windows]
                    charge += _free(windows) + WINDOW_STEPS * len(windows)
                    got = self._token(reader, priority, windows)
                spans.extend(got)
                if here + charge > cap:
                    break
            if carry:
                carry = [c for c in carry if -c[1] > start]
            settled = True
            if (spans or carry or active) and here + charge <= cap:
                cost, settled = self._settle(
                    start, end, hits, carry + active, spans, cap - here - charge
                )
                charge += cost
            if here + charge > cap:
                self._stop(r, searches, extra)
                return
            extra += charge
            after = r + 1
            # An unsettled record keeps every span it found (one may reach on
            # into later records) and is withheld whole as well.
            if spans:
                self.found.extend(spans)
                carry.extend(c for c in spans if -c[1] > end)
            if not settled:
                self.unsettled.append(r)
        self.used = (searches[-1] if searches else 0) + extra

    def _stop(self, r: int, searches: list[int], extra: int) -> None:
        """Withhold record ``r`` and every record after it."""
        self.stopped = r
        self.used = (searches[r - 1] if r else 0) + extra

    def _pull_back(self) -> None:
        """Withhold from the record a parse attempt starts in when it read on
        into the withheld records: there a second pass reads atoms where
        this one read text, and would parse that attempt otherwise. Repeated
        until no attempt reads past the stop."""
        records = self.records
        while self.stopped < len(records):
            limit = records[self.stopped][0]
            back = min(
                (r for r, reach in self.extents if r < self.stopped and reach > limit),
                default=self.stopped,
            )
            if back == self.stopped:
                return
            self.stopped = back

    def _structure(self, searches: list[int], searched: int, cap: int) -> list[int]:
        """Find and read the regions (``structure``) in the records the
        trigger searches leave within the cap, each region's steps charged
        to the record it starts in; ``searches`` with those charges added.
        Where a region could not be afforded, that record passes the cap."""
        text, records, starts = self.text, self.records, self.starts
        # Every record the structure readers reach is classified.
        searches = [s + structure.LINE_STEPS * (i + 1) for i, s in enumerate(searches)]
        searched = bisect.bisect_right(searches, cap)
        if not records or not searched or not self.with_regions:
            self.blocked = self.atoms
            self.lines = lines.Lines(text, self.blocked, memo=self.memo)
            return searches

        def budget(pos: int) -> int:
            return cap - searches[bisect.bisect_right(starts, pos) - 1]

        regions = structure.Regions(
            text,
            marks.stand_in(text, self.atoms),
            self.index,
            self.depth,
            self._descend,
            self._flat,
            budget,
        )
        upto = records[searched][0] if searched < len(records) else len(text)
        regions.read(upto)
        charges = [0] * len(records)
        found = []
        for start, reach, spans, cost in regions.found:
            r = bisect.bisect_right(starts, start) - 1
            charges[r] += cost
            self.extents.append((r, reach))
            found.extend((a, -b, len(self.readers), kind, r) for a, b, kind in spans)
        if regions.spent:
            charges[bisect.bisect_right(starts, regions.spent_at) - 1] += cap + 1
        found.sort()
        self.blocked = _merged(self.atoms + regions.owned)
        self.lines = lines.Lines(text, self.blocked, self.atoms, self.memo)
        self.regional = [f[:4] for f in found]
        self.region_records = [f[4] for f in found]
        return [s + c for s, c in zip(searches, accumulate(charges))]

    def _descend(self, content: str, shapes: bool, budget: int):
        """The whole pass over a string's content, one level deeper, when the
        content can yield a span (``_may_yield``); the test is charged as the
        trigger searches are, the pass its fixed work and its own steps."""
        atoms = marks.atoms(content)
        stood = marks.stand_in(content, atoms)
        test = TRIGGER_STEPS * marks.AtomIndex(atoms).free(0, len(content))
        if not _may_yield(stood, shapes):
            return [], test
        fixed = test + structure.DESCENT_STEPS
        one = _Pass(
            content, max(budget - fixed, 0), self.depth + 1, shapes, atoms=atoms
        )
        spans = [(a, -nb, kind) for a, nb, _p, kind in one.found + one.regions()]
        spans += [(s.start, s.end, s.type) for s in one.withheld()]
        return spans, fixed + one.used

    def _flat(self, content: str, budget: int):
        """The shapes and the line reader over ``content``, a text of its
        own, with no structure reader: rule 3a's culprit read. Its spans
        (withheld runs among them) and steps: past ``budget`` when the read
        stopped at it, so the caller fails closed (a read cut short would
        charge a capped pass less than the read it skipped, rule 5)."""
        atoms = marks.atoms(content)
        test = TRIGGER_STEPS * marks.AtomIndex(atoms).free(0, len(content))
        if not _may_yield(marks.stand_in(content, atoms), True):
            return [], test  # as ``_descend``: a content that can yield nothing
        fixed = test + structure.DESCENT_STEPS  # a pass's fixed work
        one = _Pass(
            content,
            max(budget - fixed, 0),
            self.depth + 1,
            True,
            False,
            self.memo,
            atoms,
        )
        spans = [(a, -nb, kind) for a, nb, _p, kind in one.found]
        spans += [(s.start, s.end, s.type) for s in one.withheld()]
        stopped = one.stopped < len(one.records)
        return spans, (max(budget, 0) + 1 if stopped else fixed + one.used)

    def regions(self) -> list[tuple[int, int, int, str]]:
        """The region spans of the regions starting before the record the
        cap stopped at."""
        return [
            c for c, r in zip(self.regional, self.region_records) if r < self.stopped
        ]

    def _line(self, r: int) -> tuple[list, int]:
        """The line reader over record ``r`` (its look-ahead may read the
        next record): its spans and steps."""
        start, end = self.records[r]
        if end > start and self.text[end - 1] == "\n":
            end -= 1
        ln = self.lines
        n, before = len(ln.spans), ln.steps
        ln.line(start, end, len(self.text))
        last = len(self.readers) - 1
        got = [(a, -b, last, kind) for a, b, kind in ln.spans[n:]]
        return got, ln.steps - before

    def _free_in(self, start: int, end: int) -> int:
        """The atom-free characters of ``text[start:end]``."""
        return self.index.free(start, end)

    def _two(self, r: int, start: int, end: int) -> int:
        """Where a window that may cross line breaks ends: its run, every
        blank record after it and the next record that is not blank, never
        past an atom."""
        records, text = self.records, self.text
        if end == records[r][1]:
            for j in range(r + 1, len(records)):
                end = records[j][1]
                if text[records[j][0] : end].strip():
                    break
        i = bisect.bisect_right(self.index.starts, start)
        if i < len(self.atoms):
            end = min(end, self.atoms[i][0])
        return end

    def _settle(
        self, start: int, end: int, hits, carry, spans, budget: int
    ) -> tuple[int, bool]:
        """Read again each atom-free gap of the record that a span bounds (a
        span that begins or ends in the record, whichever record's reader
        found it), as if every span were already an atom, until a round
        finds nothing: the second pass then reads exactly these gaps and
        finds nothing new. A gap is read by the readers triggered on the run
        holding it, which are all a second pass could give it. Returns the
        steps it cost (it stops once they pass ``budget``) and whether a
        round found nothing within ``SETTLE_ROUNDS``."""
        text = self.text
        by_run: dict[tuple[int, int], list[int]] = {}
        for priority, windows in hits:
            if self.readers[priority].window not in ("block", "line"):
                for window in windows:
                    by_run.setdefault(window, []).append(priority)
        if not by_run:
            return 0, True
        runs = marks.runs(self.atoms, start, end) if self.atoms else [(start, end)]
        run_starts = [a for a, _ in runs]
        seen = set(runs)
        cost = 0
        for _round in range(SETTLE_ROUNDS):
            cover = _merged(
                (a, -nb) for a, nb, _p, _t in carry + spans if a < end and -nb > start
            )
            gaps = _minus(runs, cover)
            cost += ROUND_STEPS + len(runs) + len(cover)
            new = []
            for a, b in gaps:
                if (a, b) in seen:
                    continue
                seen.add((a, b))
                cost += GAP_STEPS
                run = runs[bisect.bisect_right(run_starts, a) - 1]
                piece = None
                for priority in sorted(by_run.get(run, ())):
                    reader = self.readers[priority]
                    piece = text[a:b] if piece is None else piece
                    cost += b - a
                    group = "secret" if reader.span == "secret" else 0
                    for m in reader.regex.finditer(piece):
                        s, e = m.span(group)
                        if s < e:
                            new.append((a + s, -(a + e), priority, reader.type))
                if cost > budget:
                    return cost, True
            if not new:
                return cost, True
            spans.extend(new)
        return cost, False

    def _hit_records(self, searched: int):
        """The records before ``searched`` a trigger hit, each with its hits
        (``_triggered``), in order, then ``(len(records), ())``. Searched a
        chunk at a time as the walk asks, so a walk the cap stops leaves the
        rest unsearched."""
        records = self.records
        r = 0
        while r < searched:
            # A chunk ends at a record boundary; no trigger holds a line
            # break, so none straddles one.
            upto = min(
                bisect.bisect_left(
                    records, (records[r][0] + _CHUNK, -1), r + 1, searched
                ),
                searched,
            )
            upto = max(upto, r + 1)
            triggered = self._triggered(records[r][0], records[upto - 1][1])
            for hit in sorted(triggered):
                yield hit, triggered[hit]
            r = upto
        yield len(records), ()

    def _triggered(self, lo: int, hi: int) -> dict[int, list]:
        """Each record of ``low[lo:hi]`` holding a reader's trigger outside an
        atom: the readers in priority order, each with the atom-free runs of
        the record that hold a hit (its windows). One hit per run is enough,
        so each search goes on from the end of the run it hit."""
        records, atoms, low = self.records, self.atoms, self.low
        starts = self.starts
        atom_starts = self.index.starts

        def run_at(at: int) -> tuple[int, int, int]:
            """The record and the atom-free run holding ``at``; ``(-1, end,
            0)`` when ``at`` is inside an atom ending at ``end``."""
            i = bisect.bisect_right(atom_starts, at)
            if i and at < atoms[i - 1][1]:
                return -1, atoms[i - 1][1], 0
            r = bisect.bisect_right(starts, at) - 1
            a, b = records[r]
            if i:
                a = max(a, atoms[i - 1][1])
            if i < len(atoms):
                b = min(b, atoms[i][0])
            return r, a, b

        triggered: dict[int, list] = {}
        for priority, reader in enumerate(self.readers):
            hit: dict[int, set[tuple[int, int]]] = {}
            if isinstance(reader.trigger, tuple):
                for literal in reader.trigger:
                    at = low.find(literal, lo, hi)
                    while at != -1:
                        r, a, b = run_at(at)
                        if r == -1:
                            at = low.find(literal, a, hi)
                            continue
                        hit.setdefault(r, set()).add((a, b))
                        at = low.find(literal, b, hi)
            else:
                m = reader.trigger.search(low, lo, hi)
                while m is not None:
                    r, a, b = run_at(m.start())
                    if r == -1:
                        m = reader.trigger.search(low, a, hi)
                        continue
                    hit.setdefault(r, set()).add((a, b))
                    m = reader.trigger.search(low, b, hi)
            for r, windows in hit.items():
                triggered.setdefault(r, []).append((priority, sorted(windows)))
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
                for a, b in marks.runs(self.atoms, m.start(), m.end())
                if self.text[a:b].strip()
            )
        return read_to, out

    def withheld(self) -> list[Span]:
        """One span per withheld record holding anything but blanks and
        atoms: from its first to its last such character."""
        out = []
        tail = self.records[self.stopped :]
        if tail and not (self.atoms and self.atoms[-1][1] > tail[0][0]):
            # No atom in the tail: each line's content, blanks trimmed.
            out = [
                Span(*m.span(1), "WITHHELD")
                for m in _CONTENT.finditer(self.text, tail[0][0])
            ]
            tail = []
        withheld = [self.records[r] for r in self.unsettled]
        for start, end in withheld + tail:
            runs = [
                (a, b)
                for a, b in marks.runs(self.atoms, start, end)
                if self.text[a:b].strip()
            ]
            if runs:
                a, b = runs[0][0], runs[-1][1]
                a += len(self.text[a:b]) - len(self.text[a:b].lstrip())
                b -= len(self.text[a:b]) - len(self.text[a:b].rstrip())
                out.append(Span(a, b, "WITHHELD"))
        return out


#: A line's content from its first to its last non-blank character (what
#: ``str.strip`` keeps): one match per line holding any.
_CONTENT = re.compile(r"^[^\S\n]*(\S(?:[^\n]*\S)?)[^\S\n]*$", re.MULTILINE)
#: Characters of text the trigger searches take at a time (``_hit_records``).
_CHUNK = 1 << 16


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
    withheld = [(s.start, -s.end, len(READERS) + 1, s.type) for s in one.withheld()]
    return _union(one.found + one.regions() + withheld)


def steps(text: str) -> int:
    """The steps the whole call costs with no cap."""
    return _Pass(text, 1 << 62).used


def reached_cap(text: str) -> bool:
    """Whether the call at ``CAP`` withholds any record of ``text``."""
    one = _Pass(text, CAP)
    return one.stopped < len(one.records)
