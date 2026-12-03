"""The grammar of a Claude model id, shared by the Anthropic adapter and the price table.

``claude-<family>-<major>[<sep><minor>][<date>]``: the minor is 1-2 digits
after ``-`` (Anthropic's spelling) or ``.`` (OpenRouter's), and the date is
8 digits after ``-`` or ``@`` (Vertex). So ``claude-opus-4-20250514`` is
(opus, 4, None), ``claude-haiku-4-5-20251001`` is (haiku, 4, 5) and
``claude-opus-5.5`` is (opus, 5, 5).
"""

from __future__ import annotations

import re

_CLAUDE_MODEL_ID = re.compile(
    r"claude-(opus|sonnet|haiku|fable|mythos)-(\d+)(?:[-.](\d{1,2}))?(?:[-@]\d{8})?"
)


def parse_claude_model_id(model: str | None) -> tuple[str, int, int | None] | None:
    """(family, major, minor) of a whole Claude model id, or None.

    *minor* is None when the id names none (``claude-opus-4``). The whole id
    must match: a longer version (``claude-opus-5-6``) or a suffix
    (``:batch``) is not read as the version it starts with.
    """
    m = _CLAUDE_MODEL_ID.fullmatch((model or "").strip().lower())
    if m is None:
        return None
    minor = m.group(3)
    return m.group(1), int(m.group(2)), None if minor is None else int(minor)


# Through these versions thinking is opt-in, so omitting `thinking` turns it
# off (the model docs, not a measurement). From Opus 5, Sonnet 5 and Haiku 5.5
# on, and on every Fable and Mythos model, it is on by default (#3238).
_THINKING_OPT_IN_THROUGH = {
    "opus": (4, 8),
    "sonnet": (4, 6),
    "haiku": (4, 5),
}
# The Claude 3 grammar, ``claude-3[<sep><minor>]-<family>[-<date>|-latest]``,
# the minor after ``-`` or ``.`` as above (``claude-3.7-sonnet`` on
# OpenRouter). Thinking is opt-in on every one.
_CLAUDE_3_MODEL_ID = re.compile(
    r"claude-3(?:[-.]\d)?-(?:opus|sonnet|haiku)(?:-\d{8}|-latest)?"
)


def claude_thinking_is_opt_in(model: str | None) -> bool:
    """True when omitting ``thinking`` turns it off on *model*: a parsed id at
    or below its family's entry above, or a Claude 3 id. False for every other
    id, an unparseable one included, which may think by default."""
    if _CLAUDE_3_MODEL_ID.fullmatch((model or "").strip().lower()):
        return True
    parsed = parse_claude_model_id(model)
    if parsed is None:
        return False
    family, major, minor = parsed
    ceiling = _THINKING_OPT_IN_THROUGH.get(family)
    return ceiling is not None and (major, minor or 0) <= ceiling
