"""
Shared utilities for Tier 1 extractors.

Provides:
- Token budget constants
- Input validation (empty/whitespace guard)
- Output truncation (keep beginning + end, truncate middle)
- Coverage metadata formatting and timestamp extraction
- The two halves of the mention unit: what a line is
  (``split_log_lines``) and what counts as one mention on it
  (``distinct_values`` / ``distinct_on_line``)
- The entity value limits (``is_port``, ``is_pid``, ``PID_MAX``) and the
  pattern precondition (``check_entity_pattern``)
- The port keyword pattern the entity profile reads in logs evidence
  (``PORT_KEYWORD_RE``; its host-and-port partner, ``HOST_PORT_RE``, is in
  ``faultmaven/utils/host_port.py``)
"""

import logging
import re
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Optional

from faultmaven.core.investigation.coverage_trust import (
    LOCAL_CLOCK_MAX_EAST,
    RECORDED_CLOCK_ALLOWANCE,
    is_inferred,
    is_local,
)
from faultmaven.infrastructure.security.secret_patterns import (
    _PEM_BEGIN,
    SECRET_PATTERNS,
    find_redaction_spans,
)
from faultmaven.utils.exception_name import exception_log_name

if TYPE_CHECKING:
    pass

# Token budget: approximate maximum output size for any extractor.
# Individual extractors may set lower budgets but should never exceed this.
MAX_STRUCTURAL_INDEX_TOKENS = 2500
MAX_STRUCTURAL_INDEX_CHARS = (
    MAX_STRUCTURAL_INDEX_TOKENS * 4
)  # ~10000 chars at 4 chars/token

# The hard bound on each part stored as an upload's extract, ``file_extract``
# and ``search_map`` alike (so a stored index is at most about twice this, plus
# its ``file_meta``), whichever path made it (#2789). The budget above is
# each extractor's own target, and not every extractor holds to it; this
# bound is enforced once, where every result is assembled
# (``PreprocessingService._build_result``), and it is the small-file
# passthrough's size rule. Sized to hold the largest extracts the design
# vectorizes (data-preprocessing-design-specification.md §5.6) whole, while a
# multi-MB upload is no longer copied onto its row and read back each turn.
MAX_STORED_EXTRACT_CHARS = 64 * 1024

# Standardized response for empty/degenerate input
EMPTY_CONTENT_RESPONSE = "[No content to analyze]"

# Minimum content length to attempt extraction
_MIN_CONTENT_LENGTH = 10

# Head/tail scan windows for ``extract_time_range_ts``. The tail window is
# walked backwards line-by-line until a parseable timestamp is found, so a
# wider window only matters when a file has many trailing blank lines —
# ISS-036 widened it from 10 to 100 so trailing whitespace cannot mask the
# end-of-range value while keeping the scan cost bounded.
_HEAD_SCAN_LINES = 10
_TAIL_SCAN_LINES = 100
#: A scanned line longer than this plus ``_COVERAGE_MATCH_MARGIN`` is read in
#: two windows, its first and its last this many characters (Principle 14,
#: #3116 B1), so the patterns' cost is flat past it however long a line is. A
#: timestamp only in the middle of a longer line is not found. Over 2,388
#: sim-rendered uploads every match ended within 202 characters.
COVERAGE_LINE_SCAN_MAX_CHARS = 2048
#: Read past each window so a match crossing its edge is whole and no ``\b``
#: matches at the cut: longer than any ``_TS_PATTERNS`` match with single
#: spaces (37 characters, a ``clf`` stamp with a nine-digit fraction, ``+hh:mm``).
_COVERAGE_MATCH_MARGIN = 64


# The three line endings a log file actually carries. ``str.split("\n")``
# treats a bare ``\r`` file as ONE line, which made every per-line count on
# such a file report 1 (fm#1574 review). ``str.splitlines()`` is the obvious
# alternative and is wrong twice over, measured rather than assumed:
#
#   * it also breaks on ``\x0b \x0c \x1c \x1d \x1e \x85 \u2028 \u2029``,
#     none of which ends a line in any log format — a form feed inside a
#     Windows CBS line would be reported as two lines the file does not have;
#   * it drops the trailing empty element, so ``len()`` of the result falls by
#     one on every file ending in a newline, and that number is rendered as
#     "N severity-flagged lines out of M total".
#
# This pattern is element-for-element identical to ``split("\n")`` on any
# content without a bare ``\r`` — same count, so line indices computed either
# way still agree — and differs only by stripping the ``\r`` of a ``\r\n``
# pair off the end of each line, which no caller wants kept.
_LINE_ENDING_RE = re.compile(r"\r\n|\r|\n")


def split_log_lines(content: str) -> list[str]:
    """Split raw log content into physical lines on CRLF, CR or LF."""
    return _LINE_ENDING_RE.split(content)


PID_MAX = 4_194_304
"""Linux's default ``pid_max`` ceiling on 64-bit."""


def is_port(value: str) -> bool:
    """True when ``value`` is a legal TCP/UDP port number in ASCII digits.

    The logs extractor's PID patterns use ``\\d``, which takes any Unicode
    digit (``٥٤٣٢``); this test and ``is_pid`` refuse them (fm#2677).
    """
    return value.isascii() and value.isdigit() and 0 < int(value) <= 65535


def is_pid(value: str) -> bool:
    """True when ``value`` is inside the kernel's pid range, in ASCII digits."""
    return value.isascii() and value.isdigit() and 0 < int(value) <= PID_MAX


PORT_KEYWORD_RE = re.compile(r"\bport[= :]+([0-9]{1,5})\b", re.IGNORECASE)
"""A port after the word ``port``, as in ``port 22`` or ``port=8080``.

Read in logs evidence by the logs extractor's entity profile. The port is
ASCII digits (``port ٣٣`` is not one), as in ``HOST_PORT_RE``
(``faultmaven/utils/host_port.py``, fm#2677).
"""


def check_entity_pattern(pattern: "re.Pattern[str]") -> None:
    """Raise unless ``pattern`` can yield entity values.

    ``findall`` returns tuples past one capture group, and a tuple is not an
    entity value. ``distinct_on_line`` checks each pattern it is given.
    """
    if pattern.groups > 1:
        raise ValueError(
            "an entity pattern needs 0 or 1 capture groups, "
            f"{pattern.groups} given: {pattern.pattern!r}"
        )


def distinct_values(values: "Iterable[str]") -> list[str]:
    """The mention unit, in one function: **one line = one mention**.

    De-duplicates the values found on a single physical line, preserving
    first-seen order (fm#1587). A value named twice on the same line — an IP
    that is both source and destination, a port given as ``port 8080`` and
    again as ``backend:8080`` — is one mention, so an entity count means
    "how many lines did this appear on".

    The logs extractor's regex entity counts go through it, by way of
    :func:`distinct_on_line`. Usernames do not: ``log_usernames``
    de-duplicates them itself, on a case-folded key, so a normalisation
    added here does not reach them. That kind of asymmetry is fm#1587:
    fm#1574 moved the username rule per line and left IP, PORT, PID and
    HTTP_PATH counting matches.

    It lives next to :func:`split_log_lines` because a per-line count is
    only as right as what the callers agree a line *is*.
    """
    seen: dict[str, None] = {}
    for value in values:
        seen.setdefault(value, None)
    return list(seen)


def distinct_on_line(line: str, *patterns: "re.Pattern[str]") -> list[str]:
    """:func:`distinct_values` over what ``patterns`` match on one line.

    Several patterns are accepted because one entity type is often written
    two ways on the same line; de-duplication runs across the whole set,
    not per pattern. Order is first-seen, so callers that render "the first
    N" keep the order the file gave them.
    """

    def _matched() -> "Iterator[str]":
        for pattern in patterns:
            check_entity_pattern(pattern)
            yield from pattern.findall(line)

    return distinct_values(_matched())


def has_content(content: str) -> bool:
    """Check if content is non-empty and worth analyzing.

    Returns False for empty strings, whitespace-only strings,
    and strings shorter than 10 characters after stripping.
    """
    if not content:
        return False
    stripped = content.strip()
    return len(stripped) >= _MIN_CONTENT_LENGTH


def truncate_output(text: str, max_chars: int = MAX_STRUCTURAL_INDEX_CHARS) -> str:
    """Truncate text to fit within a character budget.

    Strategy: keep the first 40% and last 40% of the budget,
    insert a marker in the middle showing how much was removed.
    This preserves context from both the beginning (headers, first
    findings) and end (summaries, final results) of extractor output.

    Args:
        text: The output text to truncate.
        max_chars: Maximum character budget (default: MAX_STRUCTURAL_INDEX_CHARS).

    Returns:
        The text unchanged if within budget, or truncated with a marker.
    """
    if len(text) <= max_chars:
        return text

    keep_start = int(max_chars * 0.4)
    keep_end = int(max_chars * 0.4)
    removed = len(text) - keep_start - keep_end

    marker = f"\n\n... [Truncated {removed} characters for context budget] ...\n\n"

    return text[:keep_start] + marker + text[-keep_end:]


#: The ``file_meta`` key an extractor sets, to a short reason, when it cannot
#: parse the shape it was given (#2791). The dispatch then keeps the content
#: (``unparsed_preview``) in place of whatever fragment the extractor made.
UNPARSED_META_KEY = "unparsed"


def unparsed_preview(content: str, reason: str, *, redacted: bool = False) -> str:
    """The upload as uploaded, under a marker naming what was not parsed, and,
    when ``redacted`` (#3179), that secrets read ``[REDACTED]``.

    No part of the content is replaced by a summary of it. Past
    ``MAX_STORED_EXTRACT_CHARS`` the store cuts it, head and tail, like any
    extract (``cut_to_budget``, #2789).
    """
    shown = "; values read as secrets show as [REDACTED]" if redacted else ""
    return (
        f"[Not parsed: {reason}. The content follows as uploaded{shown}.]\n\n{content}"
    )


def _cut_marker(omitted: int) -> str:
    return f"\n\n... [{omitted} characters of the upload cut here] ...\n\n"


def _kept_ranges(length: int, max_chars: int) -> tuple[int, int] | None:
    """The head and tail lengths ``cut_to_budget`` keeps; None when it all fits.
    The marker is sized for the longest count first: the real one is no longer;
    a budget too small for it keeps the head alone (tail 0)."""
    if length <= max_chars:
        return None
    room = max_chars - len(_cut_marker(length))
    return (room // 2, room - room // 2) if room > 0 else (max_chars, 0)


def cut_to_budget(text: str, max_chars: int) -> str:
    """Text of at most ``max_chars``: unchanged when it fits, otherwise its
    head and tail, filling the budget, around a marker counting what is cut.

    The marker names no tool: stored text reaches prompts whatever tools a
    turn is given, and the prompt says itself where a raw file can be read.
    """
    kept = _kept_ranges(len(text), max_chars)
    if kept is None:
        return text
    head, tail = kept
    if not tail:
        return text[:head]
    return text[:head] + _cut_marker(len(text) - head - tail) + text[len(text) - tail :]


#: How far past each cut ``kept_upload`` lets the secret grammar read (#3179).
REDACTION_MARGIN = 8 * 1024
#: Stored in place of an upload whose secret redaction failed (#3179).
WITHHELD = (
    "[Content withheld: secret redaction failed on this upload, "
    "so none of it is shown here.]"
)
_SPACE, _INDENT = re.compile(r"\s"), re.compile(r"[ \t]*")
_PRIVATE_KEY = re.compile(_PEM_BEGIN, re.IGNORECASE)

logger = logging.getLogger(__name__)


def kept_upload(
    content: str, max_chars: int, *, redact: bool
) -> tuple[str, int | None]:
    """``content`` as stored in place of an extract, cut as ``cut_to_budget``
    cuts, and how many spans it redacted. Under ``redact`` (#3179) every span
    the shared secret grammar finds reads ``[REDACTED]`` on the side of a cut
    it is kept, the rest as uploaded, within ``max_chars``; the grammar reads
    the whole text only when it fits ``max_chars + 2 * REDACTION_MARGIN``
    (``_edge_spans``). A failed redaction stores ``WITHHELD``, counting None."""
    if not redact:
        return cut_to_budget(content, max_chars), 0
    try:
        return _redacted_cut(content, max_chars)
    except Exception as exc:
        logger.warning("Secret redaction failed: %s", exception_log_name(exc))
        return WITHHELD, None


def _redacted_cut(text: str, max_chars: int) -> tuple[str, int]:
    n = len(text)
    head, tail = _kept_ranges(n, max_chars) or (n - n // 2, n // 2)
    if n <= max_chars + 2 * REDACTION_MARGIN:
        spans = [(s.start, s.end) for s in find_redaction_spans(text, SECRET_PATTERNS)]
    else:
        spans = _edge_spans(text, head, n - tail)
    merged: list[list[int]] = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        elif start < end:
            merged.append([start, end])

    def masked(begin: int, end: int, touched: set[int]) -> str:
        pieces, position = [], begin
        for i, (start, stop) in enumerate(merged):
            if start < end and stop > begin:
                pieces += [text[position : max(start, begin)], "[REDACTED]"]
                position = min(stop, end)
                touched.add(i)
        return "".join(pieces) + text[position:end]

    def shown(keep: int) -> tuple[str, int]:  # ``keep`` upload chars, head and tail
        first, start, touched = keep // 2, n - (keep - keep // 2), set()
        if start <= first:
            return masked(0, n, touched), len(touched)
        cut = masked(0, first, touched) + _cut_marker(start - first)
        return cut + masked(start, n, touched), len(touched)

    low, high = 0, head + tail
    best = shown(high)
    if len(best[0]) > max_chars:  # redaction inflated it: the most upload that fits
        best, high = shown(0), high - 1
        while low < high:
            middle = (low + high + 1) // 2
            if len((tried := shown(middle))[0]) <= max_chars:
                low, best = middle, tried
            else:
                high = middle - 1
    return best[0][:max_chars], best[1]


def _edge_spans(text: str, head: int, start: int) -> list[tuple[int, int]]:
    """The grammar's spans over ``text[:head]`` and ``text[start:]``, each
    read with ``REDACTION_MARGIN`` past its cut, and, failing closed, what the
    margin hides from it (#3179): the run of non-space across a cut whose far
    end (head) lies past the margin, or (tail) whose line or the line before
    starts before it; a private key's BEGIN open across a cut, from it to the
    head cut or from the tail cut through its END line; and an indented block
    across the tail cut whose opener reads as a secret (``_block_end``)."""
    margin, n = REDACTION_MARGIN, len(text)
    window = start - margin
    spans = [
        (s.start, s.end)
        for s in find_redaction_spans(text[: head + margin], SECRET_PATTERNS)
    ]
    spans += [
        (s.start + window, s.end + window)
        for s in find_redaction_spans(text[window:], SECRET_PATTERNS)
    ]
    if not _SPACE.search(text, head - 1, head + margin):
        spans.append((max(text.rfind(c, 0, head) for c in " \t\n\r\f\v") + 1, head))
    if text.count("\n", window, start) < 2 and not _SPACE.search(
        text, start - 1, start + 1
    ):
        spans.append(
            (start, match.start() if (match := _SPACE.search(text, start)) else n)
        )
    begins, ends = re.compile("-{5}BEGIN", re.I), re.compile("-{5}END", re.I)
    begin = max((m.start() for m in begins.finditer(text, 0, head)), default=-1)
    if _PRIVATE_KEY.match(text, begin) and not ends.search(text, begin, head + margin):
        spans.append((begin, head))
    begin = max((m.start() for m in begins.finditer(text, 0, start)), default=-1)
    last_end = max((m.start() for m in ends.finditer(text, 0, start)), default=-1)
    if begin > last_end and _PRIVATE_KEY.match(text, begin):
        found = ends.search(text, begin)
        end = text.find("\n", found.start() if found else n)
        spans.append((start, end % (n + 1)))
    return spans + [(start, _block_end(text, start))]


def _block_end(text: str, start: int) -> int:
    """Where the indented block across ``start`` ends when an opener above it,
    with the first line below it neither blank nor a comment, reads as a
    secret, or when no opener lies within 16 margins; else ``start``. Each
    less-indented line up is asked."""
    line = position = text.rfind("\n", 0, start) + 1
    below, indent = _content_line(text, line)
    depth, limit = indent - below, max(0, line - 16 * REDACTION_MARGIN)
    while below >= 0 and depth and position:
        above = text.rfind("\n", limit, position - 1) + 1
        if not above and limit:
            return _body_end(text, start, 0)
        indent = _INDENT.match(text, above).end()
        if _is_content(text, indent) and indent - above < depth:
            depth, opened = indent - above, text.find("\n", above)
            body = _content_line(text, opened + 1)[0]
            question = text[above : min(opened, above + REDACTION_MARGIN)] + "\n"
            question += text[body : text.find("\n", body) % (len(text) + 1)][
                :REDACTION_MARGIN
            ]
            if body >= 0 and find_redaction_spans(question, SECRET_PATTERNS):
                return _body_end(text, start, depth)
        position = above
    return start


def _is_content(text: str, indent_end: int) -> bool:
    return text[indent_end : indent_end + 1] not in ("", "\n", "\r", "#")


def _content_line(text: str, position: int) -> tuple[int, int]:
    """The first line from ``position`` neither blank nor a comment: its
    start and its indent's end, or -1s at the end of the text."""
    while not _is_content(text, indent := _INDENT.match(text, position).end()):
        if not (position := text.find("\n", indent) + 1):
            return -1, -1
    return position, indent


def _body_end(text: str, start: int, depth: int) -> int:
    """The end of the lines from ``start`` blank, comments or past ``depth``."""
    newline = text.find("\n", start)
    while newline >= 0:
        indent = _INDENT.match(text, newline + 1).end()
        if _is_content(text, indent) and indent - newline - 1 <= depth:
            return newline
        newline = text.find("\n", newline + 1)
    return len(text)


# ---------------------------------------------------------------------------
# Timestamp extraction (for coverage time-range detection)
# ---------------------------------------------------------------------------

# Compiled once at import time — order matters (most specific first; ``clf``'s
# exception: design spec §2.7).
#
# The BSD-syslog family covers a spectrum of formats that share the same
# "Mon DD HH:MM:SS" core but differ in whether a day-of-week prefix and/or
# a 4-digit year are present. Rather than enumerate each variant as a
# separate pattern (which silently discards information), one pattern
# captures the optional prefix and suffix as named groups and the parser
# uses whichever parts were present.
#
# A zone the stamp states (#3341): an offset ``±hh:mm`` or ``±hhmm`` joined or
# after one space, from -12:00 to +14:00 with mm 00, 15, 30 or 45, not followed
# by a digit, ``:`` or ``.``; ``±hh`` alone and ``Z`` joined only; ``UTC`` or
# ``GMT`` as a whole word. A candidate that fails leaves the stamp read as local.
_ZONE_WORD = r"(?:UTC|GMT)(?![\w+-])"
_MM = r":?(?:00|15|30|45)"
_OFFSET = rf"(?:\+(?:(?:0\d|1[0-3]){_MM}|14:?00)|-(?:(?:0\d|1[01]){_MM}|12:?00))"
_ISO_ZONE = (
    rf"(?:[.,]\d{{1,9}})?(?P<zone> ?{_OFFSET}(?![\d:.])"
    rf"|(?:\+(?:0\d|1[0-4])|-(?:0\d|1[0-2]))(?![\d:.])|Z(?!\w)| ?{_ZONE_WORD})?"
)
_ISO = r"(?P<core>\d{4}-\d{2}-\d{2}%s\d{2}:\d{2}:\d{2})" + _ISO_ZONE
# A klog line header (Kubernetes components, controller-runtime operators,
# #3422): the severity letter, ``MMDD hh:mm:ss.uuuuuu``, the thread id and the
# ``file:line]`` that logged it. klog writes no year and no zone.
_KLOG = (
    r"(?P<stamp>(?P<level>[IWEF])(?P<month>0[1-9]|1[0-2])(?P<day>0[1-9]|[12]\d|3[01]) "
    r"(?P<time>(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d)\.\d{6})\s+(?P<thread>\d+) "
    r"[^\s:\]]+:\d+\]"
)
#: A klog header at a line's start, or after the RFC 3339 stamp
#: ``kubectl logs --timestamps`` puts before it. The coverage pattern
#: ``klog_noyear`` reads only the bare header: behind that prefix, the prefix's ISO stamp,
#: which states a year and a zone, is the line's time.
KLOG_HEADER = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}) )?" + _KLOG
)
_TS_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # First: it matches only a klog header at the line's start, so it never
    # reads a line another pattern owns, and a stamp in the message after it
    # (``notAfter="2026-…"``) is not the line's time.
    ("klog_noyear", re.compile("^" + _KLOG)),
    ("iso8601_t", re.compile(_ISO % "T")),
    ("iso8601", re.compile(_ISO % " ")),
    # Android HealthApp / similar mobile-app logs (ISS-017):
    #   YYYYMMDD-HH:MM:SS:mmm  e.g. "20171223-22:15:29:606" or
    #   "20171224-1:2:35:789" (non-zero-padded hour after midnight).
    # Listed before yymmdd/epoch_s so it captures the full timestamp
    # rather than letting a unix-epoch substring in the message body win.
    # Strict line-anchored format — must be at start of line followed by
    # a pipe ``|`` field separator, which is the HealthApp delimiter.
    (
        "healthapp",
        re.compile(
            r"^(\d{4})(\d{2})(\d{2})-"  # YYYYMMDD-
            r"(\d{1,2}):(\d{1,2}):(\d{1,2}):(\d{1,3})"  # H:M:S:ms (1-2 digits each)
            r"\|"  # pipe field separator
        ),
    ),
    (
        "syslog_bsd",
        re.compile(
            r"(?:[A-Z][a-z]{2}\s+)?"  # optional day-of-week prefix
            r"(?P<month>[A-Z][a-z]{2})\s+"  # month abbreviation
            r"(?P<day>\d{1,2})\s+"  # day-of-month
            r"(?P<time>\d{2}:\d{2}:\d{2})"  # HH:MM:SS
            rf"(?:\s+(?P<zone>{_ZONE_WORD}))?"  # ``date``: the zone before the year
            rf"(?:\s+(?P<year>\d{{4}})(?:\s+(?P<zy>{_ZONE_WORD}))?)?"  # openssl: after
        ),
    ),
    # Common Log Format, ``dd/Mon/yyyy:hh:mm:ss`` (Apache, nginx; HAProxy's has no
    # zone, #3345): before the patterns a byte count matches; its exception: §2.7.
    (
        "clf",
        re.compile(
            r"(?<![\w/])(\d{2})/"
            r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)/(\d{4})"
            r":(\d{2}):(\d{2}):(\d{2})(?:[.,]\d{1,9})?"
            rf"(?:(?P<zone> {_OFFSET})(?![\d:.]))?"
        ),
    ),
    # Compact numeric timestamp used by HDFS and some Hadoop ecosystem logs:
    # YYMMDD HHMMSS — e.g. "081109 203615" = 2008-11-09 20:36:15.
    # Pattern must be strict enough to avoid matching random 6-digit pairs;
    # the parsed values are range-validated in the handler.
    (
        "yymmdd",
        re.compile(r"\b(\d{2})(\d{2})(\d{2}) (\d{2})(\d{2})(\d{2})\b"),
    ),
    # Spark / log4j compact form: YY/MM/DD HH:MM:SS
    #   e.g. "17/06/09 20:10:40 INFO executor.Executor: ..."
    # ISS-027: previously fell through to epoch_s and similar fallback
    # patterns, which never matched the 8-digit numeric prefix, leaving
    # Spark logs with time_range="unknown" and the agent inferring the
    # span from later embedded HH:MM:SS fragments — clipping by ~5s on
    # both ends.
    (
        "yy_slash_mmdd",
        re.compile(
            r"\b(\d{2})/(\d{2})/(\d{2}) (\d{2}):(\d{2}):(\d{2})\b",
        ),
    ),
    ("epoch_ms", re.compile(r"\b([12]\d{12})\b")),
    ("epoch_s", re.compile(r"\b([12]\d{9})\b")),
    # Go ``log`` and nginx's error log: YYYY/MM/DD HH:MM:SS (#3328). Last, so it
    # reads only a line no other pattern reads; never inside a path or a word.
    (
        "yyyy_slash_mmdd",
        re.compile(r"(?<![\w/.\\-])(\d{4})/(\d{2})/(\d{2}) (\d{2}):(\d{2}):(\d{2})\b"),
    ),
]

# The two epoch patterns above match a bare integer and nothing else — no date
# punctuation, no field separator, no anchor. In a log line that is almost
# always a timestamp; in a config it is almost always a size, an id, a port
# range or a counter. ``maxBytes: 2147483647`` parses as 2038-01-19, and
# ``serverId: 1234567890`` as 2009-02-13, so a two-line YAML file reports a
# 29-year coverage span.
#
# Callers that know the content is not a timestamped stream pass
# ``allow_bare_epoch=False``. That is the fix at the layer where the mistake is
# made: the alternative — distrusting every epoch-dated span downstream —
# would also discard the real timestamps in epoch-formatted logs, which are
# common and correct.
_BARE_INTEGER_PATTERNS = frozenset({"epoch_ms", "epoch_s"})

#: The patterns ranked above ``clf`` that it yields to only when their stamp
#: starts before it on the line (design spec §2.7, #3345). ``healthapp`` is
#: listed for completeness: it matches only at column 0, so it always starts first.
_CLF_YIELDS_TO = frozenset({"iso8601_t", "iso8601", "healthapp", "syslog_bsd"})
_CLF = dict(_TS_PATTERNS)["clf"]

_SYSLOG_MONTHS = {
    "Jan": 1,
    "Feb": 2,
    "Mar": 3,
    "Apr": 4,
    "May": 5,
    "Jun": 6,
    "Jul": 7,
    "Aug": 8,
    "Sep": 9,
    "Oct": 10,
    "Nov": 11,
    "Dec": 12,
}


#: The keys whose value is the record's own time, compared case-insensitively.
#: A timestamp that is any other named field's value is a date the content
#: states (a certificate's ``notAfter=``, ``Expiry Date:``), not the time it
#: was observed, and the coverage scan does not read it (#3321). It names the
#: record stamps of nginx, Azure, Kubernetes audit, GCP and log4j2 JSON, and
#: timedatectl's clock readings, each matched as the whole label.
RECORD_TIME_KEYS = frozenset(
    {"time", "timestamp", "ts", "t", "@timestamp", "@t", "datetime", "asctime"}
    | {"eventtime", "event_time", "time_local", "time_iso8601", "timegenerated"}
    | {"requestreceivedtimestamp", "stagetimestamp", "receivetimestamp"}
    | {"timemillis", "epochsecond", "local time", "universal time", "rtc time"}
)
_KEY_WORD = r"@?[A-Za-z][\w@./-]*"
_LABEL = rf"{_KEY_WORD}(?: {{1,2}}{_KEY_WORD}){{0,3}}"
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
#: What may stand between a key's separator and its timestamp: padding, a
#: quote or bracket, and a weekday (``Local time: Sun 2026-…``).
_VALUE_LEAD = rf"""[ \t]*["'\[]?(?P<wd>(?:{"|".join(_WEEKDAYS)}),?[ \t]+)?"""
#: ``key=`` binds the single token before the ``=``.
_EQ_KEY = re.compile(
    rf"""(?:^|[\s{{,;(\[])["']?({_KEY_WORD})["']?[ \t]*={_VALUE_LEAD}$"""
)
#: ``key:`` binds the label run, up to four words, since the last field
#: boundary: one of ``{ , ; | tab " [ ( :``. A line-start key is
#: ``_LINE_KEY``'s.
_COLON_KEY = re.compile(
    rf"""[{{,;|\t"\[(:][ \t]*["']?({_LABEL})["']?[ \t]*:{_VALUE_LEAD}$"""
)
#: A line's leading key, after its indentation and a YAML ``- `` or a ``{``,
#: matched up to the value that follows it however far it is padded.
_LINE_KEY = re.compile(
    rf"""[ \t]*(?:-[ \t]+|\{{[ \t]*)?(["']?)({_LABEL})["']?[ \t]*([=:]){_VALUE_LEAD}"""
)
_VALUE_OPENERS = ('"', "'", "[")
#: The words and keys, compared case-insensitively, after which a timestamp with
#: no ``=`` or ``:`` between is a date the content states (#3326): systemd's
#: ``Active: … since``, cert-manager's ``scheduled at``, a certificate's
#: ``notAfter`` and Vault's columns. An entry joins with a real format's row in
#: ``test_stated_date_oracle_3326.py`` and a record row that still reads.
STATED_DATE_LEADS = ("since", "scheduled at", "notafter", "expiration_time")
STATED_DATE_LEADS += ("creation_time", "last_updated_time")


def _ends_in_stated_lead(before: str, at_line_start: bool) -> bool:
    """Whether ``before``, lowered, ends in a ``STATED_DATE_LEADS`` entry that
    starts at the line's start or after a character not a letter, a digit,
    ``_``, ``-`` or ``.``; a blank run inside the entry counts as one blank."""
    low = before.lower()
    for lead in STATED_DATE_LEADS:
        rest = low
        for i, word in enumerate(reversed(lead.split())):
            trimmed = rest.rstrip(" \t") if i else rest
            if (i and trimmed == rest) or not trimmed.endswith(word):
                break
            rest = trimmed[: -len(word)]
        else:
            joined = rest[-1:].isalnum() or rest[-1:] in ("_", "-", ".")
            if not joined and (rest or at_line_start):
                return True
    return False


def _stated_date_test(line: str, span: int) -> Callable[[int], bool]:
    """Whether the timestamp at a position of ``line`` is a stated date: it
    follows a recognised key that is not a record time key, or a
    ``STATED_DATE_LEADS`` entry. ``_COVERAGE_MATCH_MARGIN`` characters before
    the match are read, less blanks and a value lead (an opener, a weekday),
    which a key and an entry share. Only those that end in ``=`` or ``:`` or
    are empty cost a regex read: the line's leading key, once within ``span``,
    or a key in those characters. An unquoted line-start ``key:`` holding ``.``
    or ``/`` is a path."""
    lead: list[re.Match | None] = []

    def stated(start: int) -> bool:
        pos = max(0, start - _COVERAGE_MATCH_MARGIN)
        before = line[pos:start].rstrip(" \t")
        if before.rstrip(",").endswith(_WEEKDAYS):
            before = before.rstrip(",")[:-3]
        before = before[:-1] if before.endswith(_VALUE_OPENERS) else before
        before = before.rstrip(" \t")
        if not before.endswith(("=", ":")) and (before or not pos):
            return _ends_in_stated_lead(before, not pos)
        if not lead:
            lead.append(_LINE_KEY.match(line, 0, span))
        key_line = lead[0]
        if key_line and start in (key_line.end(), key_line.start("wd")):
            quote, key, sep = key_line.group(1, 2, 3)
            if sep == ":" and not quote and ("." in key or "/" in key):
                return False
            key = key.split()[-1] if sep == "=" else key
        elif not before:
            return False
        else:
            m = _EQ_KEY.search(line, pos, start) or _COLON_KEY.search(line, pos, start)
            if m is None:
                return False
            key = m.group(1)
        return key.lower() not in RECORD_TIME_KEYS

    return stated


def _window_search(
    pat: re.Pattern[str],
    line: str,
    window: int | None,
    stated: Callable[[int], bool] | None = None,
) -> re.Match | None:
    """``pat``'s first match starting in ``line``'s first ``window``
    characters, else its first ending in the last ``window``; each part is read
    with ``_COVERAGE_MATCH_MARGIN`` more. The whole line when that is no longer
    or ``window`` is ``None``. A match at a position ``stated`` takes is passed
    over to the next; a line with no match costs ``pat.search`` alone."""
    span = window + _COVERAGE_MATCH_MARGIN if window is not None else len(line)
    if len(line) <= span:
        m = pat.search(line)
        while m and stated and stated(m.start()):
            m = pat.search(line, m.end())
        return m
    m = pat.search(line, 0, span)
    while m and m.start() < window and stated and stated(m.start()):
        m = pat.search(line, m.end(), span)
    if m and m.start() < window:
        return m
    for m in pat.finditer(line, len(line) - span):
        if m.end() > len(line) - window and not (stated and stated(m.start())):
            return m
    return None


def _extract_timestamp_with_source(
    line: str,
    *,
    allow_bare_epoch: bool = True,
    window: int | None = None,
    allow_stated_dates: bool = True,
) -> tuple[datetime | None, str | None]:
    """Extract the first recognisable timestamp and its pattern name from *line*,
    in ``_TS_PATTERNS`` order but for ``clf``'s exception (design spec §2.7).

    Returns ``(dt, pattern_name)`` on success, ``(None, None)`` on no match.
    Pattern names match the keys in ``_TS_PATTERNS`` and the documented
    vocabulary of ``CoverageMetadata.source``.

    ``allow_bare_epoch=False`` skips the two patterns that match a bare integer
    (see ``_BARE_INTEGER_PATTERNS``). Callers that know the content is not a
    timestamped stream pass it so a config's ordinary numbers are not read as
    dates.

    ``window``: each pattern reads only ``line``'s two ends
    (:func:`_window_search`), in the same priority order. ``None`` reads it
    whole.

    ``allow_stated_dates=False``: each pattern takes its first match that is not a
    stated date (:func:`_stated_date_test`), parsed where it stands. It is the
    observation path, so a zone the stamp states is applied as well; elsewhere
    every stamp stays as written (#3341).
    """
    stated = None
    if not allow_stated_dates:
        span = len(line) if window is None else window + _COVERAGE_MATCH_MARGIN
        stated = _stated_date_test(line, span)
    for name, pat in _TS_PATTERNS:
        if not allow_bare_epoch and name in _BARE_INTEGER_PATTERNS:
            continue
        m = _window_search(pat, line, window, stated)
        if not m:
            continue
        # A ``clf`` match, 20 characters or more, cannot overlap ``m``: one that
        # starts first leaves ``m`` at column 20 or later.
        if name in _CLF_YIELDS_TO and m.start() >= 20:
            c = _window_search(_CLF, line, window, stated)
            first = c if c and c.start() < m.start() else None
            if first and _clf(first, not allow_stated_dates):
                # Past ``name``: a later stamp that starts first, else ``clf``, is read.
                continue
        try:
            if name in ("iso8601_t", "iso8601"):
                dt = datetime.fromisoformat(m.group("core"))
                return _zoned(dt, m.group("zone"), name, not allow_stated_dates)
            if name in ("healthapp", "yyyy_slash_mmdd"):
                # YYYYMMDD-H:M:S:ms (HealthApp) and YYYY/MM/DD HH:MM:SS. Every
                # group is range-validated (Go's zero time 0001/01/01 is not a
                # time); ms is dropped (datetime requires
                # microseconds, not milliseconds, and the precision is
                # not load-bearing for time-range computation).
                yyyy, mo, dd, hh, mi, ss = (int(x) for x in m.groups()[:6])
                if not (
                    1970 <= yyyy <= 2100
                    and 1 <= mo <= 12
                    and 1 <= dd <= 31
                    and 0 <= hh <= 23
                    and 0 <= mi <= 59
                    and 0 <= ss <= 59
                ):
                    continue
                return datetime(yyyy, mo, dd, hh, mi, ss, tzinfo=UTC), name
            if name == "syslog_bsd":
                # Single parser for the full BSD-syslog family. Use the
                # explicit year when the input provides one; invent one
                # (``_invent_year``) only when the year is genuinely absent
                # from the log line.
                month = _SYSLOG_MONTHS.get(m.group("month"), 1)
                day = int(m.group("day"))
                hh, mm, ss = (int(x) for x in m.group("time").split(":"))
                year_str = m.group("year")
                zone = m.group("zone") or m.group("zy")
                if year_str is not None:
                    dt = datetime(int(year_str), month, day, hh, mm, ss)
                    return _zoned(dt, zone, name, not allow_stated_dates)

                # No year in the line, so one is invented. Report that under a
                # DIFFERENT source name: the instant is a guess about which year
                # this "Mon DD HH:MM:SS" belongs to, and a consumer that states
                # it as an absolute observation time would be asserting the
                # guess. ``extract_time_range`` already refuses to print the
                # year for this reason; naming it here lets every other consumer
                # make the same distinction instead of re-deriving it.
                dt = _invent_year(month, day, hh, mm, ss)
                return _zoned(dt, zone, "syslog_bsd_noyear", not allow_stated_dates)
            if name == "klog_noyear":
                # No year in the header: invented as for ``syslog_bsd_noyear``,
                # which the pattern's name says. No zone either.
                hh, mm, ss = (int(x) for x in m.group("time").split(":"))
                month, day = int(m.group("month")), int(m.group("day"))
                return _invent_year(month, day, hh, mm, ss), name
            if name == "clf":
                if read := _clf(m, not allow_stated_dates):
                    return read
                continue
            if name == "yymmdd":
                yy, mo, dd, hh, mm, ss = (int(x) for x in m.groups())
                year = 2000 + yy
                if not (
                    1 <= mo <= 12
                    and 1 <= dd <= 31
                    and 0 <= hh <= 23
                    and 0 <= mm <= 59
                    and 0 <= ss <= 59
                ):
                    continue
                return datetime(year, mo, dd, hh, mm, ss, tzinfo=UTC), name
            if name == "yy_slash_mmdd":
                yy, mo, dd, hh, mm, ss = (int(x) for x in m.groups())
                # Two-digit year: 00-69 → 2000s, 70-99 → 1900s. Spark and
                # most modern log4j configs emit this format with current
                # decade values, so the cutoff lands well in the past.
                year = 2000 + yy if yy <= 69 else 1900 + yy
                if not (
                    1 <= mo <= 12
                    and 1 <= dd <= 31
                    and 0 <= hh <= 23
                    and 0 <= mm <= 59
                    and 0 <= ss <= 59
                ):
                    continue
                return datetime(year, mo, dd, hh, mm, ss, tzinfo=UTC), name
            if name in ("epoch_ms", "epoch_s"):
                val = int(m.group(1))
                secs = val / 1000 if name == "epoch_ms" else val
                dt = datetime.fromtimestamp(secs, tz=UTC)
                if 2000 <= dt.year <= 2100:
                    return dt, name
                continue
        except (ValueError, OSError, OverflowError):
            continue
    return None, None


def _invent_year(month: int, day: int, hh: int, mm: int, ss: int) -> datetime:
    """The latest wall clock at this month, day and clock that is not later
    than now's latest wall clock anywhere (UTC+14) plus
    ``RECORDED_CLOCK_ALLOWANCE``: the year a year-less stamp is given, before
    any zone it states applies. So a live log from a host east of UTC, or one
    whose clock runs minutes fast, is not put a year back; a stamp truly ahead
    meets the future bound of ``coverage_trust`` (#3341). February 29 goes to
    the latest leap year (#3422). A day no year has raises ``ValueError``."""
    ceiling = datetime.now(tz=UTC) + LOCAL_CLOCK_MAX_EAST + RECORDED_CLOCK_ALLOWANCE
    for year in range(ceiling.year, ceiling.year - 9, -1):
        try:
            dt = datetime(year, month, day, hh, mm, ss, tzinfo=UTC)
        except ValueError:
            continue
        if dt <= ceiling:
            return dt
    raise ValueError(f"no year has {month:02d}-{day:02d}")


def _clf(m: re.Match, applied: bool) -> tuple[datetime, str] | None:
    """A ``clf`` match's time and source name (``_zoned``), or ``None`` for a
    year outside 1970 to 2100 or a day or clock ``datetime`` refuses."""
    dd, mon, yyyy, hh, mi, ss = m.groups()[:6]
    try:
        dt = datetime(
            int(yyyy), _SYSLOG_MONTHS[mon], int(dd), int(hh), int(mi), int(ss)
        )
    except ValueError:
        return None
    if not 1970 <= dt.year <= 2100:
        return None
    return _zoned(dt, m.group("zone"), "clf", applied)


def _zoned(dt: datetime, zone: str | None, name: str, applied: bool):
    """``dt`` and its source name: when ``applied``, a stated zone (``zone``)
    converts it to UTC under the name plus ``_zoned``; otherwise the stamp's own
    wall clock, tagged UTC, under the plain name."""
    zone = (zone or "").strip()
    if not zone or not applied:
        return dt.replace(tzinfo=UTC), name
    if zone[0] in "+-":
        digits = zone[1:].replace(":", "")
        offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:] or 0))
        tz = timezone(-offset if zone[0] == "-" else offset)
        dt = dt.replace(tzinfo=tz).astimezone(UTC)
    return dt.replace(tzinfo=UTC), f"{name}_zoned"


def extract_timestamp(line: str) -> datetime | None:
    """Extract the first recognisable timestamp from *line*.

    Reads the patterns of design spec §2.7's vocabulary, in its priority order
    and with ``clf``'s exception stated there. Returns ``None`` when no
    pattern matches. Callers that also need the matched pattern name should
    call ``_extract_timestamp_with_source``.
    """
    dt, _ = _extract_timestamp_with_source(line)
    return dt


def has_yearless_timestamps(content: str) -> tuple[bool, str | None]:
    """Return (is_yearless, sample_raw_timestamp) when leading timestamps carry
    no year: a syslog BSD stamp without one, or a klog header (#3422).

    Checks only the first 20 lines for speed. Returns (False, None) when the
    first such stamp states a year, or none is found (the file may use a format
    that always includes a year, or no recognisable timestamps at all).
    """
    patterns = dict(_TS_PATTERNS)
    syslog_pat, klog_pat = patterns["syslog_bsd"], patterns["klog_noyear"]
    for line in content.split("\n")[:20]:
        if k := klog_pat.match(line):
            return True, k.group("stamp")
        m = syslog_pat.search(line)
        if m:
            is_yearless = m.group("year") is None
            return is_yearless, (m.group(0).strip() if is_yearless else None)
    return False, None


def extract_time_range_ts(
    content: str, *, allow_bare_epoch: bool = True, allow_stated_dates: bool = True
) -> tuple[Optional["datetime"], Optional["datetime"], Optional[str]]:
    """Return ``(start_ts, end_ts, source)`` from *content*.

    Scans the first ``_HEAD_SCAN_LINES`` lines and walks backwards through
    the trailing ``_TAIL_SCAN_LINES`` lines, a line longer than
    ``COVERAGE_LINE_SCAN_MAX_CHARS`` read at its two ends only, returning the
    first parseable timestamp from each end. Only those lines are split off
    the content. Walking backwards (rather than capping at the
    last 10 lines) means a small amount of trailing blank/whitespace
    content does not collapse the end-of-range value to ``None`` —
    real-world log files re-emitted by tooling routinely carry a few
    trailing newlines, and HealthApp ``YYYYMMDD-H:M:S:ms`` files in
    particular surface their last timestamp via FILE SUMMARY (ISS-036).
    Files shorter than the tail window are scanned end-to-start.

    Phase 3 — promoted from an internal helper so PreprocessingService
    can populate ``evidence.coverage_start_ts`` / ``coverage_end_ts``
    without having to re-parse the strings emitted by
    ``extract_time_range``.

    ``allow_bare_epoch=False`` suppresses the bare-integer patterns
    (``epoch_s`` / ``epoch_ms``) for content that is not a timestamped stream —
    a config's ``maxBytes: 2147483647`` is a size, not 2038-01-19. Defaults to
    True so log-shaped callers are unchanged.

    ``allow_stated_dates=False``, passed by the two callers that read the span
    as the time the content was observed (upload coverage and
    ``_evidence_coverage``), gives a line no time from a stated date: a
    timestamp directly after a recognised key not in ``RECORD_TIME_KEYS`` (a
    certificate's ``notAfter=``, ``Expiry Date:``; the forms in §2.7), or after
    a ``STATED_DATE_LEADS`` entry (``Active: … since <ts>``, #3326).
    Each end stops on the line it stops on otherwise; one whose timestamps are
    all stated dates gives that end no time. Where text cannot tell a record
    time from a stated date (a line-start ``INFO: <ts>``), the time is not read
    (design spec §2.7, #3321).

    ``source`` is the name of the ``_TS_PATTERNS`` entry read, in its order but
    for ``clf``'s exception (design spec §2.7) (one of ``iso8601_t``,
    ``iso8601``, ``healthapp``, ``syslog_bsd``, ``clf``, ``yymmdd``,
    ``yy_slash_mmdd``, ``epoch_ms``, ``epoch_s``, ``yyyy_slash_mmdd``, or
    ``syslog_bsd_noyear`` for a year the parser supplied, or ``klog_noyear``,
    which always supplies one), with ``_zoned`` when
    the observation path applies its stated zone, or ``None`` when none matched. It names the
    head's stamp, the tail's when the head has none. On the observation path it
    names the end's, the head's only when there is no end, and a start of
    another zone or year class (``coverage_trust``) is not returned (#3341);
    elsewhere a start and an end of different year classes are paired as the
    displayed range's rule says (design spec §2.7, #3422): a start of the
    end's class, else an end of the start's, else the end alone, named.
    See ``CoverageMetadata.source`` in ``core/preprocessing/evidence_metadata.py``.
    """

    def read(line: str) -> tuple[bool, datetime | None, str | None]:
        """Whether ``line`` holds a timestamp, which stops a walk there, and
        its time: on that line, past stated dates when they are not allowed, so
        a line of stated dates only stops the walk with no time (#3321)."""
        ts, src = _extract_timestamp_with_source(
            line, allow_bare_epoch=allow_bare_epoch, window=COVERAGE_LINE_SCAN_MAX_CHARS
        )
        if ts and not allow_stated_dates:
            ts, src = _extract_timestamp_with_source(
                line,
                allow_bare_epoch=allow_bare_epoch,
                window=COVERAGE_LINE_SCAN_MAX_CHARS,
                allow_stated_dates=False,
            )
            return True, ts, src
        return ts is not None, ts, src

    # Split off only the lines scanned, never the whole upload (#3116 B1).
    head = content.split("\n", _HEAD_SCAN_LINES)[:_HEAD_SCAN_LINES]

    first_ts: datetime | None = None
    source: str | None = None
    head_match_idx: int | None = None
    # Every timed head line, for a start of the end's class (below).
    head_times: list[tuple[int, datetime, str | None]] = []
    for i, line in enumerate(head):
        found, ts, src = read(line)
        if found and head_match_idx is None:
            first_ts = ts
            source = src
            head_match_idx = i
        if ts is not None:
            head_times.append((i, ts, src))

    # Walk backwards through the trailing window so trailing blank lines
    # do not mask the actual final timestamp. ISS-036: a fixed
    # ``lines[-10:]`` slice returned ``None`` whenever the last 10 lines
    # were non-timestamped, even when the real final line sat at index
    # ``[-11]``. The wider scan keeps short files (<10 lines) behaving
    # correctly too — the previous ``len(lines) > 10`` guard returned an
    # empty tail for any file under 10 lines and so left ``last_ts``
    # always ``None``.
    #
    # The tail scan stops one line past the head's matched index so that
    # a single-timestamped-line file does not double-count itself as both
    # start and end. The previous fixed-window implementation achieved
    # this implicitly via the disjoint head/tail slicing; with
    # walk-backward semantics we need an explicit floor.
    tail_floor = (head_match_idx + 1) if head_match_idx is not None else 0
    line_count = content.count("\n") + 1
    tail_count = line_count - max(tail_floor, line_count - _TAIL_SCAN_LINES)
    tail = content.rsplit("\n", _TAIL_SCAN_LINES)[-tail_count:] if tail_count else []
    last_ts: datetime | None = None
    tail_src: str | None = None
    end_idx = line_count  # the end's line, counted from the content's start
    for j, line in zip(range(line_count - 1, -1, -1), reversed(tail)):
        # Not ``extract_timestamp`` — the tail has to honour the same gating as
        # the head, or a config suppressed at one end still acquires a bound at
        # the other and reports a span built from one real parse and one
        # integer.
        found, last_ts, tail_src = read(line)
        end_idx = j
        if found:
            # If the head never matched, fall back to the tail's pattern
            # so a single-bounded file still gets a ``source`` value.
            if source is None:
                source = tail_src
            break
    if last_ts is not None and not allow_stated_dates:
        # The observation path names the end, and pairs it with no start of
        # another zone or year class: no span joins them (#3341).
        if _classes(source) != _classes(tail_src):
            first_ts = None
        source = tail_src
    elif (
        last_ts is not None
        and first_ts is not None
        and is_inferred(source) != is_inferred(tail_src)
    ):
        # Nor does the displayed range join a year the parser invented to one
        # the stamp states: its length would be the guess (#3422). The start
        # is the head's first time of the end's year class, on a line before
        # the end; failing that the end is the tail's last time of the head's;
        # failing that the end stands alone. A head that read no time searches
        # nothing (#3321).
        start = next(
            (
                (ts, src)
                for i, ts, src in head_times
                if i < end_idx and is_inferred(src) == is_inferred(tail_src)
            ),
            None,
        )
        end = next(
            (
                (ts, src)
                for ts, src in (read(line)[1:] for line in reversed(tail))
                if ts is not None and is_inferred(src) == is_inferred(source)
            ),
            None,
        )
        if start is not None:
            first_ts, source = start
        elif end is not None:
            last_ts = end[0]
        else:
            first_ts, source = None, tail_src

    return first_ts, last_ts, source


def a_line_dates_the_content(content: str, *, allow_bare_epoch: bool = True) -> bool:
    """Whether a line of ``content`` with a digit, read whole, reads a time on
    the observation path or is a labelled stamp two words follow, a bracketed
    note directly after it aside: content whose scan read no time at either end
    may have dated itself (#3326, #3349). The caller bounds the length."""
    for line in content.split("\n"):
        if _DIGIT.search(line) and (
            _extract_timestamp_with_source(
                line, allow_bare_epoch=allow_bare_epoch, allow_stated_dates=False
            )[0]
            or _a_label_stamp_goes_on(line)
        ):
            return True
    return False


_DIGIT = re.compile(r"\d")
_BRACKETED = re.compile(r"\s*(?:\([^()\[\]]*\)|\[[^()\[\]]*\])?")


def _a_label_stamp_goes_on(line: str) -> bool:
    """A ``_LINE_KEY`` with ``:``, then the first ``_TS_PATTERNS`` match but a
    bare integer's where its value starts, then two words (two letters each),
    past a ``(…)`` or ``[…]`` note holding no bracket when one directly follows
    it: a log line goes on, a certificate field or a YAML time ends (#3349)."""
    key = _LINE_KEY.match(line)
    if not key or key.group(3) != ":":
        return False
    for name, pat in _TS_PATTERNS:
        stamp = name not in _BARE_INTEGER_PATTERNS and pat.match(line, key.end())
        if stamp:
            rest = line[_BRACKETED.match(line, stamp.end()).end() :].split()
            return sum(sum(map(str.isalpha, w)) > 1 for w in rest) > 1
    return False


def _classes(source: str | None) -> tuple[bool, bool]:
    """``source``'s zone and year class, as ``coverage_trust`` reads them."""
    return is_local(source), is_inferred(source)


def extract_time_range(content: str) -> dict[str, str]:
    """Return ``{"Time range": "<start> to <end>"}`` from content, a lone
    bound as ``from <start> (end unknown)`` or ``until <end> (start unknown)``,
    or ``unknown``.

    String-formatting helper used by extractors that embed the range in
    their coverage-metadata text block. Callers that need the
    ``datetime`` objects or the matched pattern name should call
    ``extract_time_range_ts`` directly.

    When the stamps read carry no year (a yearless syslog BSD stamp, e.g.
    ``"Jun 14 15:16:01"``, or a klog header) we omit the year from the
    output. The underlying ``datetime`` objects do carry a synthetic year
    (``_invent_year``), but emitting
    that year as an ISO date misleads downstream consumers — the LLM
    treats the formatted string as a known fact even when accompanied
    by a hedge. Better to render the format that the source actually
    has.
    """
    first_ts, last_ts, source = extract_time_range_ts(content)
    fmt = "%b %d %H:%M:%S" if is_inferred(source) else "%Y-%m-%d %H:%M:%S"

    if first_ts and last_ts:
        return {"Time range": f"{first_ts.strftime(fmt)} to {last_ts.strftime(fmt)}"}
    # A lone bound is said to be one: the range is not that instant (#3422).
    if first_ts:
        return {"Time range": f"from {first_ts.strftime(fmt)} (end unknown)"}
    if last_ts:
        return {"Time range": f"until {last_ts.strftime(fmt)} (start unknown)"}
    return {"Time range": "unknown"}
