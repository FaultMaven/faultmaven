"""A long user message gives way before the case does (#3395 follow-up).

The reserve is never trimmed and holds the user's message up to its setting,
so a pasted message of several thousand characters used to tip a turn at the
shipped default onto the minimal fallback. The fallback drops the evidence,
the conversation and the KB, and then cuts that same message to 500
characters anyway. The starvation backstop now cuts the message in place
first, while it keeps at least what the fallback would give it, and falls
back only when that cannot close the deficit.
"""

from __future__ import annotations

from tests.unit.core.investigation.prompts.test_evidence_needs_reserved_3395 import (
    _pressed,
    _Prompts,
)

_PASTE = "".join(f"line {i:04d}: worker 7 retry budget exhausted\n" for i in range(240))


def test_a_long_message_is_cut_in_place_before_the_case_falls_back(monkeypatch):
    base = _pressed()
    make = lambda: base.model_copy(deep=True)  # noqa: E731
    prompts = _Prompts(monkeypatch)
    boundary = prompts.boundary(make)
    assert len(_PASTE) > 10_000, "premise: a pasted log"

    # At the boundary itself the message would keep less than the fallback's
    # share: the fallback is the better use of the room there.
    assert prompts.at(make, boundary, _PASTE) is None
    cut = 0
    for target in range(boundary + 200, boundary + 2_700, 100):
        prompt = prompts.at(make, target, _PASTE)
        assert prompt is not None, f"the turn fell back at target={target}"
        assert prompts.seen["ctx"]["evidence"], "the case's evidence is kept"
        assert _PASTE[:500] in prompt, "the message keeps the fallback's share"
        cut += _PASTE not in prompt
    assert cut > 0, "positive control: the band is where the message is cut"


def test_a_target_the_template_cannot_fit_still_falls_back(monkeypatch):
    base = _pressed()
    prompts = _Prompts(monkeypatch)

    assert prompts.at(lambda: base.model_copy(deep=True), 8_000, _PASTE) is None
