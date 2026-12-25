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
   lend the line reader). It takes the words of a command, an argv list or
   a redis session from ``commands`` in step with its own pairs, so that
   each byte is one reader's.
4. settle: each atom-free gap of a record that a span bounds (a span that
   begins or ends in the record, whichever record's reader found it) is read
   again, sliced out, by the readers triggered on the run holding it, until
   a round finds nothing. A slice's edge is what a mark's edge is to every
   shape (no boundary class holds `[`, `]`, `<` or `>`), so the first pass
   reads a shape at a span's edge as the second pass will. This binds the
   shapes only: R13 (text glued after a mark stays as the first pass left
   it) is about a keyed value's extent.
5. cap: a call is charged for its text, not for what a reader makes of it:
   each record costs what its characters, and the signs, words and trigger
   words among them, are weighed at outside every atom (``_weigh``), known
   before any reader runs. Writing a mark over a span can only lower each
   count, so a second pass is charged no more than the first, whatever either
   parses (§2.3 rule 5). The record at which the charge would pass the cap, and every
   record after it, is withheld: one ``WITHHELD`` span each (D19), an atom
   to every reader of this pass as it is to the next one's. The weights are
   fitted to the readers' measured time, and ``bounds.py --per-step`` holds
   every hostile shape's time per unit charged to a ceiling. A caller may
   also set a ``deadline`` (``read``, ``clock``): past it, every record is
   withheld in the same way.
6. union: leftmost first, the longer first at one start, the earlier shape
   first at one span; a span overlapping the one before it extends it.

A second pass sees each span as an atom, reads the same runs between them (the
gaps step 4 already read) and opens no window inside one, so it changes
nothing. For the shapes that holds by construction; the line and the command
reader keep it by reading a value of theirs as the mark it will be, which
``properties.py`` and ``command_texts.py`` test. A few texts in 100,000 of the
random ones, none like a real paste, still read differently.
"""

from __future__ import annotations

import bisect
import heapq
import re
from dataclasses import dataclass
from itertools import accumulate
from typing import Collection, Iterable, Optional

from faultmaven.infrastructure.security.secrets import (
    clock,
    commands,
    keys,
    lines,
    marks,
    structure,
    values,
)
from faultmaven.infrastructure.security.secrets.network import NETWORK
from faultmaven.infrastructure.security.secrets.shapes import SHAPES, Shape

#: The line reader (``lines``), as a reader of the record walk: triggered by
#: the key rule's words and its own, it reads a record's lines itself.
LINE = Shape(
    "LINE",
    re.compile("(?!)"),
    keys.TRIGGER_WORDS + lines.EXTRA_TRIGGERS + commands.TRIGGERS,
    window="line",
)
#: Every shape reader, in priority order; a pass reads a record with these,
#: then the line reader.
READERS: tuple[Shape, ...] = SHAPES + NETWORK
#: The places in it of those a caller may leave out (``read``'s ``network``).
_NETWORK = range(len(SHAPES), len(READERS))
#: Each literal trigger, and which readers it is one of; those read by an
#: expression are asked every time.
_WANTS: dict[str, list[int]] = {}
_ASKED: list[int] = []
for _i, _r in enumerate(READERS + (LINE,)):
    if isinstance(_r.trigger, tuple):
        for _w in _r.trigger:
            _WANTS.setdefault(_w, []).append(_i)
    else:
        _ASKED.append(_i)


#: Every trigger, under a stretch of it that is looked for first: another
#: trigger, or what several begin with, which rules them all out at once.
_STEMS: dict[str, tuple[str, ...]] = {}
for _w in sorted(_WANTS, key=lambda w: (len(w), w)):
    _s = next((s for s in ("gh", "k_live_", "k_test_", "sq") if s in _w), "")
    _s = _s or next((s for s in _STEMS if s in _w), _w)
    _STEMS[_s] = _STEMS.get(_s, ()) + (_w,)
#: The stems by the rarest character each holds, which a search finds sooner
#: than a word: with none in a text, none of its stems is there.
_COMMON = "etaoinsrlhdcum-pg_yf.bv:w0/(k12=x3j456789q\"' ><*\\z"


def _by_rarest(words: Iterable[str]) -> list[tuple[str, tuple[str, ...]]]:
    out: dict[str, tuple[str, ...]] = {}
    for w in words:
        c = max(w, key=_COMMON.index)
        out[c] = out.get(c, ()) + (w,)
    return list(out.items())


_STEMS_BY = _by_rarest(_STEMS)


def _standing(low: str, among: Collection[str]) -> set[str]:
    """Those of the triggers ``among`` that stand in ``low``."""
    if len(among) < len(_STEMS):
        return {w for w in among if w in low}
    found = {
        w
        for c, stems in _STEMS_BY
        if c in low
        for s in stems
        if s in low
        for w in _STEMS[s]
        if w in low
    }
    return found if among is _WANTS else found.intersection(among)


def _any_shape(line: str, low: str, here: set[str]) -> bool:
    """Whether a shape or a network identifier may stand in ``line``, a text
    of one line holding no mark (``low``: lower-cased, ``here``: the literal
    triggers in it)."""
    asked = {i for w in here for i in _WANTS[w]}
    asked.update(i for i in _ASKED if READERS[i].trigger.search(low))
    asked.discard(len(READERS))  # the line reader
    return any(READERS[i].regex.search(line) for i in asked)


#: Where a key block can start, in its trigger's record (lower case).
_BLOCK_START = "-----begin"
#: The settle rounds a record may take (main's ``_MAX_MASKED_ROUNDS``): a
#: record whose last round still finds a span is withheld whole (its spans
#: kept), so a chain of shapes each read only once its neighbour is written
#: costs linear work. The last round must find nothing, so a record settles
#: in at most seven productive rounds.
SETTLE_ROUNDS = 8
#: What a text's atom-free characters are charged, by what stands in it. Each
#: count is of places a literal (or a word) starts, so writing a mark over any
#: stretch only lowers it. The weights are the cover, fitted over ``bounds.py``'s
#: shapes and ``large.py``'s texts, that keeps both sides closest: a hostile
#: shape's time per unit charged to the realistic texts', and each realistic
#: class's to their median (``bounds.py --per-step`` holds both).
CHAR_WEIGHT = 2
LINE_WEIGHT = 2  # a line break: a run of them is a record each
COMMA_WEIGHT = 20
QUOTE_WEIGHT = 8  # a `"`
APOSTROPHE_WEIGHT = 40
WORD_WEIGHT = 8  # a blank, then a word
ANGLE_WEIGHT = 30  # a `<`: a tag may open an element
PARTING_WEIGHT = 55  # what parts a shell's words: `>`, `|`, `;`, `&`
EQUALS_WEIGHT = 20  # a pair may stand at one
COLON_WEIGHT = 100
DASH_WEIGHT = 150  # one that opens a word: a flag, a list's item
BRACKET_WEIGHT = 32  # one that opens
PAREN_WEIGHT = 30  # a `(`: a call, or a parenthesis of an expression
CLOSER_WEIGHT = 14
CLIENT_WEIGHT = 160  # a word that names a client; its words are charged too
JOIN_WEIGHT = 250  # a `\` that joins two records: neither is read by its text
DOLLAR_WEIGHT = 250
TRIGGER_WEIGHT = 506
TOKEN_WEIGHT = 68  # what a shape is found by: `whsec_`, `://`
#: The whole-call cap: three times the charge of the largest realistic text in
#: the acceptance set (``large.py``, 1 MB), re-derived at each build stage as
#: readers are added and fixed at B5 (plan 7 §3 BD, amended:
#: four times left a hostile text over ``AT_LIMIT``).
#: ``test_secrets_single_pass_b1.py`` recomputes it. It bounds a call's time at
#: about three times the slowest realistic megabyte's for such text; a hostile
#: text's is up to the ``--per-step`` ceiling times that, tens of seconds, and
#: only a ``deadline`` bounds it closer (``bounds.py`` ``AT_LIMIT``). Marks are
#: charged nothing: text that is all marks is bounded by the caller's size limit.
CAP = 66_575_652


@dataclass(frozen=True, slots=True)
class Span:
    start: int
    end: int
    type: str


def _records(text: str) -> list[tuple[int, int]]:
    """Each line as ``(start, end)``, its line break included."""
    ends = list(accumulate([len(line) + 1 for line in text.split("\n")]))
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


#: The literal triggers a shape is looked for by.
_SHAPE_WORDS = frozenset(
    w for r in READERS if isinstance(r.trigger, tuple) for w in r.trigger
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


def _count(low: str, by: list[tuple[str, tuple[str, ...]]]) -> int:
    """How often the words ``by`` their rarest character stand in ``low``. A
    text that is cheap to read holds few characters' kinds, and is as cheap to
    weigh: weighing it must not cost more than reading it."""
    return sum([low.count(w) for c, words in by if c in low for w in words])


#: What each sign is charged (a `-` that opens a word and a `\\` that joins two
#: records are pairs: ``_DASHES``, ``_JOINS``).
_SIGNS = {
    "\n": LINE_WEIGHT,
    ",": COMMA_WEIGHT,
    '"': QUOTE_WEIGHT,
    "'": APOSTROPHE_WEIGHT,
    "<": ANGLE_WEIGHT,
    **dict.fromkeys(">|;&", PARTING_WEIGHT),
    "=": EQUALS_WEIGHT,
    ":": COLON_WEIGHT,
    **dict.fromkeys("[{", BRACKET_WEIGHT),
    "(": PAREN_WEIGHT,
    **dict.fromkeys("]}", CLOSER_WEIGHT),
    "$": DOLLAR_WEIGHT,
}


def _weigh(text: str, most: bool = False) -> int:
    """The charge of ``text``, a stretch no atom meets; ``most``: no less than
    it, every blank counted as one a word follows, for a fraction of the time."""
    low = keys.lower(text)
    if most:
        words = text.count(" ") + text.count("\t")
    else:
        words = len(_WORD_START.findall(text))
    charge = CHAR_WEIGHT * len(text) + WORD_WEIGHT * words
    for sign, weight in _SIGNS.items():
        if sign in text:
            charge += weight * text.count(sign)
    if "-" in text:
        charge += DASH_WEIGHT * sum(map(text.count, _DASHES))
    if "\\" in text:
        charge += JOIN_WEIGHT * sum(map(text.count, _JOINS))
    return (
        charge
        + CLIENT_WEIGHT * _count(low, _CLIENTS_BY)
        + TRIGGER_WEIGHT * _count(low, _WEIGHED_BY)
        + TOKEN_WEIGHT * _count(low, _TOKENS_BY)
    )


def _least(words: Iterable[str]) -> tuple[str, ...]:
    """Those of ``words`` a charge counts: the ones no other one is in."""
    given = sorted(set(words))
    return tuple(w for w in given if not any(o != w and o in w for o in given))


_COUNTED = _least(LINE.trigger)
_TOKEN_WORDS = _least(set(_WANTS).difference(LINE.trigger))
_CLIENT_WORDS = tuple(w for w in _COUNTED if w in commands.TRIGGERS)
_WEIGHED_WORDS = tuple(w for w in _COUNTED if w not in commands.TRIGGERS)
_CLIENTS_BY, _WEIGHED_BY = _by_rarest(_CLIENT_WORDS), _by_rarest(_WEIGHED_WORDS)
_TOKENS_BY = _by_rarest(_TOKEN_WORDS)
#: The most the character one starts at can be charged: it is one sign (a blank
#: or a quote may open a dash's), and one word of each list at most starts there
#: (none holds another: ``_least``). A text shorter than the cap over it is
#: under the cap unweighed.
_MOST = (
    CHAR_WEIGHT
    + max(
        JOIN_WEIGHT,
        DASH_WEIGHT + max(WORD_WEIGHT, QUOTE_WEIGHT, APOSTROPHE_WEIGHT),
        *_SIGNS.values(),
    )
    + max(CLIENT_WEIGHT, TRIGGER_WEIGHT)
    + TOKEN_WEIGHT
)
#: Where a word starts after a blank; an atom (shown as NULs) is none.
_WORD_START = re.compile(r"[ \t](?=[^\s\0])")
_DASHES = (" -", '"-', "'-")
_JOINS = ("\\\n", "\\ \n", "\\\r\n")


def _nulless(text: str) -> str:
    """``text``, its own NULs shown as another control character: a NUL shows
    an atom's character (``_withheld_from``)."""
    return text.replace("\0", "\1")


def steps(text: str) -> int:
    """What a call on ``text`` is charged."""
    found, text = marks.atoms(text), _nulless(text)
    return sum(_weigh(text[a:b]) for a, b in marks.runs(found, 0, len(text)))


def _withheld_from(text: str, atoms: list[tuple[int, int]], cap: int) -> int:
    """The offset of the first record withheld at ``cap`` (the text's end:
    none): the record the charge of the text before its end first passes the
    cap in. The charge only grows from record to record and no trigger word
    crosses a line break, so the record is found by halves split at a line
    break, each half weighed once: about twice the text, however many records
    it has."""
    if len(text) * _MOST <= cap:
        return len(text)
    text = _nulless(text)
    if _weigh(text, most=True) <= cap or _weigh(text) <= cap:
        return len(text)  # the atoms charged too: at most this
    if not atoms:
        stood, weigh = text, _weigh
    else:
        # An atom is charged nothing: each of its characters is shown as a
        # NUL, whose weight is taken off again.
        parts, at = [], 0
        for a, b in atoms:
            parts += [text[at:a], "\0" * (b - a)]
            at = b
        stood = "".join(parts) + text[at:]

        def weigh(part: str) -> int:
            return _weigh(part) - CHAR_WEIGHT * part.count("\0")

    if weigh(stood) <= cap:
        return len(text)
    lo, hi, left = 0, len(text), cap
    while True:
        # The charge of ``[lo, hi)`` passes what is ``left`` of the cap.
        middle = (lo + hi) // 2
        cut = stood.find("\n", middle, hi - 1) + 1
        if not cut:
            cut = stood.rfind("\n", lo, middle) + 1
        if not cut:
            return lo  # one record
        charge = weigh(stood[lo:cut])
        if charge > left:
            hi = cut
        else:
            lo, left = cut, left - charge


class _Pass:
    """One text read once: ``found`` holds its spans as ``(start, -end,
    priority, type)``. ``atoms`` are its written marks, and the records the
    cap withholds, which start at ``upto``."""

    def __init__(
        self,
        text: str,
        atoms: list[tuple[int, int]],
        depth: int = 0,
        shapes: bool = True,
        regions: bool = True,
        memo: Optional[dict] = None,
        upto: Optional[int] = None,
        among: Collection[str] = _WANTS,
        network: bool = True,
    ) -> None:
        self.text = text
        self.network = network
        self.low = keys.lower(text)
        #: The literal triggers in it, of those that may be (``among``: a part
        #: of a text holds no other than the text).
        self.here = _standing(self.low, among)
        #: What the structure and line readers read: a CRLF line end shown as
        #: a blank and a line break, offset for offset, so one grammar reads
        #: both line ends.
        self.view = text.replace("\r\n", " \n") if "\r" in text else text
        self.depth = depth
        # The line reader's memo (``lines.Lines.line``), one per call: a line
        # rule 3a's flat read read is not read again by the pass.
        self.memo: dict = {} if memo is None else memo
        # A string's content read again (``structure``) skips the shapes and
        # network identifiers when it is the raw text they already read.
        self.readers = READERS + (LINE,) if shapes else (LINE,)
        self.atoms = atoms
        self.index = marks.AtomIndex(atoms)
        self.records = _records(text)
        clock.check()
        self.starts = [a for a, _ in self.records]
        self.upto = len(text) if upto is None else upto
        self.found: list[tuple[int, int, int, str]] = []
        #: The spans of the shapes among ``found``.
        self.shapes: list[tuple[int, int, int, str]] = []
        #: Where the secret parts of shapes that are a mask or a reference start.
        self.cleared: set[int] = set()
        self.unsettled: list[int] = []  # records withheld for not settling
        self._matched: Optional[list[int]] = None  # ``_asked``'s, once
        self._shapes_by: Optional[tuple[str, ...]] = None  # ``_shaped``'s
        self.regional: list[tuple[int, int, int, str]] = []  # region spans
        # Rule 3a's reading of the lines a parse failed on is flat: the
        # shapes and the line reader, no structure reader (``_flat``).
        self.blocked = atoms
        # A region yields a span only by a word the line reader reads, or an
        # escape that may decode into one; with neither, which bytes regions
        # own does not matter: no line is read.
        if regions and ("\\" in text or not self.here.isdisjoint(LINE.trigger)):
            self._structure()
        self.lines = lines.Lines(self.view, self.blocked, atoms, self.memo, self.here)
        if self.view is text:
            self.lines._lowered = self.low
        self.lines.before = self.found
        self.lines.shapes = self.shapes
        self.lines.cleared = self.cleared
        self.lines.upto = self.upto
        self._read()

    def _read(self) -> None:
        text, records = self.text, self.records
        block_end: dict[int, int] = {}
        carry: list[tuple[int, int, int, str]] = []  # spans reaching on
        later: list[tuple[int, int, int, str]] = []  # a heap: those past here
        regional, k, active = self.regional, 0, []
        line_only = len(self.readers) - 1  # the line reader's priority
        n_regional, found = len(regional), self.found
        triggered = self._triggered(0, self.upto)
        if commands.JOIN.search(self.view) is not None:
            self._joined(triggered)
        for r in clock.each(sorted(triggered)):
            hits = triggered[r]
            start, end = records[r]
            if carry:
                carry = [c for c in carry if -c[1] > start]
            while later and later[0][0] < end:
                c = heapq.heappop(later)
                if -c[1] > start:
                    carry.append(c)
            if (
                not carry
                and not active
                and len(hits) == 1
                and hits[0][0] == line_only
                and (k >= n_regional or regional[k][0] >= end)
            ):
                # Only the line reader hit, and no span bounds a gap here:
                # nothing to settle (the settle reads token windows only).
                got = self._line(r)
                if got:
                    found.extend(got)
                    for c in got:
                        if -c[1] > end:
                            heapq.heappush(later, c)
                continue
            spans: list[tuple[int, int, int, str]] = []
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
                    block_end[priority], got = self._block(reader, priority, since, end)
                elif reader.window == "line":
                    self.lines.edges = sorted(
                        e
                        for e in {-c[1] for c in carry + spans}
                        if start < e < end and (text[e].isalnum() or text[e] in "_=:")
                    )
                    self.lines.beside = spans
                    got = self._line(r)
                    self.lines.edges, self.lines.beside = [], []
                else:
                    if reader.window == "two":
                        windows = [(a, self._two(r, a, b)) for a, b in windows]
                    got = self._token(reader, priority, windows)
                spans.extend(got)
            settled = True
            if spans or carry or active:
                settled = self._settle(start, end, hits, carry + active, spans)
            # An unsettled record keeps every span it found (one may reach on
            # into later records) and is withheld whole as well.
            if spans:
                found.extend(spans)
                self.shapes.extend(c for c in spans if c[2] < line_only)
                for c in spans:
                    if -c[1] > end:
                        heapq.heappush(later, c)
            if not settled:
                self.unsettled.append(r)

    def _joined(self, triggered: dict[int, list]) -> None:
        """The line reader reads every record of a command line continued
        over records when it reads one: its words go on from one to the next."""
        line, view = len(self.readers) - 1, self.view
        on = commands.continues
        for r in sorted(r for r, hits in triggered.items() if hits[-1][0] == line):
            for step in (-1, 1):
                k = r
                while on(view, self.records[k][0] if step < 0 else self.records[k][1]):
                    k += step
                    if k >= len(self.records) or self.records[k][0] >= self.upto:
                        break
                    hits = triggered.setdefault(k, [])
                    if hits and hits[-1][0] == line:
                        break  # read, and those past it by its own turn
                    hits.append((line, []))

    def _structure(self) -> None:
        """Find and read the regions (``structure``): their spans, and the
        bytes they own, which the line reader does not read."""
        regions = structure.Regions(
            self.view,
            marks.stand_in(self.view, self.atoms),
            self.index,
            self.depth,
            self._descend,
            self._flat,
            self._shaped,
            self.here,
        )
        clock.check()
        regions.read(self.upto)
        last = len(self.readers)
        self.regional = sorted((a, -b, last, kind) for a, b, kind in regions.found)
        self.blocked = _merged(self.atoms + regions.owned)

    def spans(self) -> list[tuple[int, int, str]]:
        """Every span this pass found, as ``(start, end, type)``, the
        records it withheld for not settling included."""
        out = [(a, -nb, kind) for a, nb, _p, kind in self.found + self.regional]
        for r in self.unsettled:
            out.extend(_withheld(self.text, self.atoms, *self.records[r]))
        return out

    def _shaped(self, content: str) -> bool:
        """Whether a shape's trigger stands in ``content``, a part of the text:
        one of those that stand in it."""
        if self._shapes_by is None:
            self._shapes_by = tuple(self.here & _SHAPE_WORDS)
        if not self._shapes_by and not self._asked():
            return False
        low = keys.lower(content)
        return any([w in low for w in self._shapes_by]) or any(
            READERS[i].trigger.search(low) for i in self._asked()
        )

    def _asked(self) -> list[int]:
        """The readers triggered by an expression that matches in the text."""
        if self._matched is None:
            self._matched = [i for i in _ASKED if READERS[i].trigger.search(self.low)]
        return self._matched

    def _descend(self, content: str, shapes: bool) -> list[tuple[int, int, str]]:
        """The whole pass over a string's content, one level deeper, when the
        content can yield a span (``_may_yield``); ``shapes``: it was decoded,
        and the raw text's shape readers did not read it."""
        atoms = marks.atoms(content)
        if not _may_yield(marks.stand_in(content, atoms), shapes):
            return []
        # The shapes are read again where one may stand, though the raw text's
        # reader found them: where a span ends, a key may start.
        among = _WANTS if shapes else self.here  # decoded: any
        shapes = shapes or self._shaped(content)
        return _Pass(
            content, atoms, self.depth + 1, shapes, among=among, network=self.network
        ).spans()

    def _flat(self, content: str) -> list[tuple[int, int, str]]:
        """The shapes and the line reader over ``content``, a text of its
        own, with no structure reader: rule 3a's culprit read."""
        atoms = marks.atoms(content)
        if not _may_yield(marks.stand_in(content, atoms), True):
            return []
        low = keys.lower(content)
        here = _standing(low, self.here)
        if not atoms and "\n" not in content and not _any_shape(content, low, here):
            # One line with no shape in it: the line reader's alone.
            if here.isdisjoint(LINE.trigger):
                return []
            alone = lines.Lines(content, [], [], self.memo, here)
            alone.read(0, len(content))
            return alone.spans
        return _Pass(
            content,
            atoms,
            self.depth + 1,
            regions=False,
            memo=self.memo,
            among=here,
            network=self.network,
        ).spans()

    def _line(self, r: int) -> list[tuple[int, int, int, str]]:
        """The line reader over record ``r`` (its look-ahead may read the
        records after it): its spans."""
        start, end = self.records[r]
        if end > start and self.text[end - 1] == "\n":
            end -= 1
        ln = self.lines
        n = len(ln.spans)
        ln.line(start, end, len(self.text))
        last = len(self.readers) - 1
        return [(a, -b, last, kind) for a, b, kind in ln.spans[n:]]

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

    def _settle(self, start: int, end: int, hits, carry, spans) -> bool:
        """Read again each atom-free gap of the record that a span bounds (a
        span that begins or ends in the record, whichever record's reader
        found it), as if every span were already an atom, until a round
        finds nothing: the second pass then reads exactly these gaps and
        finds nothing new. A gap is read by the readers triggered on the run
        holding it, which are all a second pass could give it. Returns
        whether a round found nothing within ``SETTLE_ROUNDS``."""
        text = self.text
        by_run: dict[tuple[int, int], list[int]] = {}
        for priority, windows in hits:
            if self.readers[priority].window not in ("block", "line"):
                for window in windows:
                    by_run.setdefault(window, []).append(priority)
        if not by_run:
            return True
        runs = marks.runs(self.atoms, start, end) if self.atoms else [(start, end)]
        run_starts = [a for a, _ in runs]
        seen = set(runs)
        for _round in range(SETTLE_ROUNDS):
            cover = _merged(
                (a, -nb) for a, nb, _p, _t in carry + spans if a < end and -nb > start
            )
            gaps = _minus(runs, cover)
            new = []
            for a, b in clock.each(gaps):
                if (a, b) in seen:
                    continue
                seen.add((a, b))
                run = runs[bisect.bisect_right(run_starts, a) - 1]
                piece = None
                for priority in sorted(by_run.get(run, ())):
                    reader = self.readers[priority]
                    piece = text[a:b] if piece is None else piece
                    if reader.holds and reader.holds not in piece:
                        continue
                    for m in clock.each(reader.regex.finditer(piece)):
                        s, e = reader.extent(m)
                        if reader.span != "match" and values.exempt_in_url(piece[s:e]):
                            continue
                        if s < e:
                            new.append((a + s, -(a + e), priority, reader.type))
            if not new:
                return True
            spans.extend(new)
        return False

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
        here = self.here
        if len(self.readers) == 1:
            asked = [0]
        else:
            asked = sorted({i for w in here for i in _WANTS[w]}.union(self._asked()))
            if not self.network:
                asked = [i for i in asked if i not in _NETWORK]
        for priority in asked:
            reader = self.readers[priority]
            if reader.window == "line" and not atoms:
                # It reads whole records: which ones hold a word is all it asks.
                held = set()
                for literal in here.intersection(reader.trigger):
                    at = low.find(literal, lo, hi)
                    while at != -1:
                        r = bisect.bisect_right(starts, at) - 1
                        held.add(r)
                        at = low.find(literal, records[r][1], hi)
                for r in held:
                    triggered.setdefault(r, []).append((priority, []))
                continue
            hit: dict[int, set[tuple[int, int]]] = {}
            if isinstance(reader.trigger, tuple):
                for literal in here.intersection(reader.trigger):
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
        out = []
        for a, b in runs:
            if reader.holds and self.text.find(reader.holds, a, b) < 0:
                continue
            for m in reader.regex.finditer(self.text, a, b):
                start, end = reader.extent(m)
                if reader.span != "match" and values.exempt_in_url(
                    self.text[start:end]
                ):
                    self.cleared.add(start)
                elif start < end:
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


def _withheld(
    text: str, atoms: list[tuple[int, int]], start: int, end: int
) -> list[tuple[int, int, str]]:
    """The withheld record ``[start, end)``: one span from its first to its
    last character that is neither blank nor an atom's, if any."""
    runs = [(a, b) for a, b in marks.runs(atoms, start, end) if text[a:b].strip()]
    if not runs:
        return []
    a, b = runs[0][0], runs[-1][1]
    a += len(text[a:b]) - len(text[a:b].lstrip())
    b -= len(text[a:b]) - len(text[a:b].rstrip())
    return [(a, b, "WITHHELD")]


#: A line's content from its first to its last non-blank character (what
#: ``str.strip`` keeps): one match per line holding any.
_CONTENT = re.compile(r"^[^\S\n]*(\S(?:[^\n]*\S)?)[^\S\n]*$", re.MULTILINE)


def _tail(
    text: str, atoms: list[tuple[int, int]], since: int
) -> list[tuple[int, int, str]]:
    """Every record from ``since`` on, withheld."""
    if since >= len(text):
        return []
    if not (atoms and atoms[-1][1] > since):
        lines = clock.each(_CONTENT.finditer(text, since))
        return [(*m.span(1), "WITHHELD") for m in lines]
    out = []
    for a, b in clock.each(_records(text[since:])):
        out.extend(_withheld(text, atoms, since + a, since + b))
    return out


def _split(
    text: str, found: list[tuple[int, int, int, str]]
) -> list[tuple[int, int, int, str]]:
    """``found`` with each keyed or command value cut around the shapes in
    it, so equal secrets are marked alike wherever they stand: every piece
    left is a span of its own, less the blanks and the brackets facing a
    shape, unless nothing else is in it. A withheld record is never cut."""
    shapes = _merged((a, -nb) for a, nb, p, _ in found if p < len(READERS))
    if not shapes:
        return found
    starts = [a for a, _ in shapes]
    values = [f for f in found if f[2] >= len(READERS) and f[3] != "WITHHELD"]
    out = [f for f in found if f[2] < len(READERS) or f[3] == "WITHHELD"]
    for span in _union(values):
        i = max(bisect.bisect_right(starts, span.start) - 1, 0)
        j = bisect.bisect_left(starts, span.end)
        for a, b in _minus([(span.start, span.end)], shapes[i:j]):
            if a > span.start:
                a += len(m.group()) if (m := _AFTER_SHAPE.match(text, a, b)) else 0
            if b < span.end:
                while b > a and text[b - 1] in _BEFORE_SHAPE:
                    b -= 1
            whole = (a, b) == (span.start, span.end)
            if a < b and (whole or _EMPTY_PIECE.fullmatch(text, a, b) is None):
                out.append((a, -b, len(READERS), span.type))
    return out


_AFTER_SHAPE = re.compile(r"[\s)\]}>]++")
_BEFORE_SHAPE = frozenset(" \t\r\n([{<")
#: What stands between two shapes and hides nothing (``values.after_mark``).
_EMPTY_PIECE = re.compile(r"[\s()\[\]{}<>,;]*+")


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


def find_secrets(
    text: str, cap: int = CAP, deadline: Optional[float] = None
) -> list[Span]:
    """Every credential and network-identifier span in ``text``, in order."""
    return read(text, cap, deadline).spans


@dataclass(frozen=True)
class Reading:
    """What a call found, and the limit (``"cap"`` or ``"deadline"``) that
    made it withhold text it did not read, else None."""

    spans: list[Span]
    limit: Optional[str]


def read(
    text: str,
    cap: int = CAP,
    deadline: Optional[float] = None,
    network: bool = True,
) -> Reading:
    """``find_secrets``, and whether it read the whole text. Past ``deadline``
    (``time.thread_time``'s) every record is withheld, around the marks in it,
    rather than an error raised that a caller could drop; the same text may
    be read in time on another call. Without ``network``, no network identifier
    is looked for: an address is text, and a value holding one is one span."""
    try:
        with clock.until(deadline):
            return _read(text, cap, network)
    except clock.Expired:
        tail = _tail(text, marks.atoms(text), 0)
        return Reading([Span(*w) for w in tail], "deadline")


def _read(text: str, cap: int, network: bool) -> Reading:
    atoms = marks.atoms(text)
    upto = _withheld_from(text, atoms, cap)
    tail = _tail(text, atoms, upto)
    clock.check()
    if tail:
        atoms = _merged(atoms + [(a, b) for a, b, _ in tail])
    one = _Pass(text, atoms, upto=upto, network=network)
    last = len(READERS) + 1
    found = one.found + one.regional
    found += [(a, -b, last, kind) for a, b, kind in tail]
    for r in one.unsettled:
        found += [
            (a, -b, last, kind)
            for a, b, kind in _withheld(text, atoms, *one.records[r])
        ]
    return Reading(_union(_split(text, found)), "cap" if tail else None)


def reached_cap(text: str) -> bool:
    """Whether the call at ``CAP`` withholds any record of ``text``."""
    return _withheld_from(text, marks.atoms(text), CAP) < len(text)
