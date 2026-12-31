"""Whether words the model quotes from a user message are in that message.

A leaf: the engine never reads what a user's words mean, but it can check that
the words the model rests a declaration on were said, and in the message it
names (#3652).
"""

import re

from faultmaven.infrastructure.security.case_redaction import REDACTION_PLACEHOLDER_RE

_STRAIGHT = str.maketrans({"\u2018": "'", "\u2019": "'"})
#: The longest quote read.
_QUOTE_MAX = 500
_WORD_RE = re.compile(r"\w+(?:'\w+)*")
_STOP_RE = re.compile(r"[.!?\u3002\uff01\uff1f]")
_SPACE_RE = re.compile(r"\s")
_BLANK_LINE_RE = re.compile(r"\n[ \t\r]*\n")


def _ends_sentence(gap: str) -> bool:
    """Whether ``gap``, the text between two words, ends a sentence: its
    punctuation, or a blank line, with no colon before it. A plain line break
    does not: the items under "I haven't done these yet:" are that sentence's.
    Each search reads the gap once, however long a run of marks it is."""
    head = gap.partition(":")[0]
    stop = _STOP_RE.search(head)
    if stop and (stop.group() not in ".!?" or _SPACE_RE.search(gap, stop.end())):
        return True
    return _BLANK_LINE_RE.search(head) is not None


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(text.translate(_STRAIGHT).lower())


def _indexed(message: str) -> tuple[str, set[int]]:
    """The message's words, each between single spaces, and the offsets in
    that text where a sentence starts."""
    text = message.translate(_STRAIGHT).lower()
    parts, starts, offset, end = [" "], set(), 0, None
    for word in _WORD_RE.finditer(text):
        if end is None or _ends_sentence(text[end : word.start()]):
            starts.add(offset)
        parts.append(f"{word.group()} ")
        offset += len(parts[-1])
        end = word.end()
    return "".join(parts), starts


def holds_quote(message: str, quote: str | None) -> bool:
    """Whether ``quote`` is in ``message``, whole words in order from the start
    of a sentence, whatever the case, the spacing or the marks between them.

    The model reads the message redacted and quotes it so: a redaction
    placeholder stands for whatever the stored message holds there. False for
    a quote with no word of its own (blank, or placeholders alone).

    It says the words were said, not that they report anything: "I haven't
    done it" is in a message that holds it. Starting at a sentence keeps a
    quote from leaving out the "I haven't" before "done it"."""
    pieces = REDACTION_PLACEHOLDER_RE.split((quote or "")[:_QUOTE_MAX])
    segments = [f" {' '.join(words)} " for p in pieces if (words := _words(p))]
    if not segments:
        return False
    text, starts = _indexed(message or "")
    at = text.find(segments[0])
    # A quote that opens with a placeholder has no first word to place.
    while at >= 0 and _words(pieces[0]) and at not in starts:
        at = text.find(segments[0], at + 1)
    # The first place each later segment fits leaves the most room for the
    # rest, so one pass over the message decides.
    for previous, segment in zip(segments, segments[1:]):
        if at < 0:
            return False
        at = text.find(segment, at + len(previous) - 1)
    return at >= 0
