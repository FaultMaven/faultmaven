"""The chunks a synthesised answer drew on, as the synthesiser declares them.

A similarity score says a chunk is near the question, not that the answer used
it, so sources listed by score named runbooks on other subjects (#3650). The
synthesiser knows, and says so on the first line of its reply. The first and
not the last: an answer cut at its token budget loses its end, and the line
would go with it.
"""

import re
from typing import Optional

#: The line's label.
USED_CHUNKS_LABEL = "CHUNKS USED:"

#: What asks for the line, appended to the synthesis prompt's instructions.
USED_CHUNKS_INSTRUCTION = (
    f"\n- Make the first line of your reply `{USED_CHUNKS_LABEL}` and the "
    "numbers of the chunks your answer draws on, for example "
    f"`{USED_CHUNKS_LABEL} 1, 3`, and nothing else on that line. Leave out "
    "every chunk about another problem or system than the question's, however "
    f"similar its wording. If no chunk answers the question, write "
    f"`{USED_CHUNKS_LABEL} none`. That line is removed before the answer is "
    "read; start the answer on the next line, and name no document in it but "
    "those of the chunks you listed"
)

#: How many lines down, blank ones apart, the declaration is looked for: a model may put a
#: sentence of its own before it.
_LINES_READ = 3
_LINE_RE = re.compile(
    r"[\s*_`#>-]*chunks[ \t]+used[ \t*_`]*:[ \t*_`]*(?P<value>.*)\Z", re.IGNORECASE
)
_NUMBER = r"\[?(?:chunks?[ \t]*)?#?(\d{1,4})\]?"
_ITEM_RE = re.compile(
    rf"[ \t]*(?:(?:,|;|&|and\b)[ \t]*)*{_NUMBER}"
    rf"(?:[ \t]*(?:-|\u2013|to\b)[ \t]*{_NUMBER})?(?!\w)",
    re.IGNORECASE,
)
#: Nothing used. Read before any number: "none (chunks 1-3 are about
#: Kubernetes)" names what was not used.
_NONE_RE = re.compile(
    r"(?:none|no(?=[ \t]+chunk)|nothing|n/?a|0)(?!\w)[.*_`]*|\Z", re.IGNORECASE
)


def _numbers(value: str, chunk_count: int) -> tuple[Optional[frozenset[int]], str]:
    """The chunk numbers the line's value opens with, and what follows them.
    Only the opening list is read: "1, 3 (2 is about another system)" is 1
    and 3."""
    none = _NONE_RE.match(value)
    if none:
        rest = value[none.end() :].lstrip()
        # A remark on what was left out is no answer.
        return frozenset(), "" if rest.startswith("(") else rest
    named: set[int] = set()
    at = 0
    while item := _ITEM_RE.match(value, at):
        first, last = int(item[1]), int(item[2] or item[1])
        named.update(range(max(first, 1), min(last, chunk_count) + 1))
        at = item.end()
    return frozenset(named) or None, value[at:]


def split_used_chunks(
    reply: str, chunk_count: int
) -> tuple[str, Optional[frozenset[int]]]:
    """The answer without its declaration line, and the 1-based chunk numbers
    declared: empty when it declares none, ``None`` when it declares nothing
    readable (no line, or no number of a chunk it was given)."""
    lines = reply.split("\n")
    for i in [n for n, line in enumerate(lines) if line.strip()][:_LINES_READ]:
        match = _LINE_RE.match(lines[i])
        if match is None:
            continue
        value, below = match["value"].strip(), lines[i + 1 :]
        # The list may stand alone on the line under the label.
        if not value and below:
            used, rest = _numbers(below[0].strip(), chunk_count)
            if below[0].strip() and used is not None and not rest.strip(" .*_`"):
                value, below = below[0].strip(), below[1:]
        used, rest = _numbers(value, chunk_count)
        answer = "\n".join(lines[:i] + below).strip()
        # An answer written on the line itself is kept; a remark beside a
        # declaration that has its answer below is not part of it.
        return answer or rest.lstrip(" \t*_`.:;,-").rstrip(), used
    return reply, None
