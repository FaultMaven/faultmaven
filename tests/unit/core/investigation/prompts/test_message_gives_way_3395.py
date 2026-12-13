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

import logging

import pytest

from tests.unit.core.investigation.prompts.test_evidence_needs_reserved_3395 import (
    _pressed,
    _Prompts,
)

_GAVE_WAY = "prompt_message_gave_way"
_PASTE = "".join(f"line {i:04d}: worker 7 retry budget exhausted\n" for i in range(240))


def test_a_long_message_is_cut_in_place_before_the_case_falls_back(monkeypatch, caplog):
    base = _pressed()
    make = lambda: base.model_copy(deep=True)  # noqa: E731
    prompts = _Prompts(monkeypatch)
    boundary = prompts.boundary(make)
    assert len(_PASTE) > 10_000, "premise: a pasted log"

    # At the boundary itself the message would keep less than the fallback's
    # share: the fallback is the better use of the room there.
    assert prompts.at(make, boundary, _PASTE) is None
    caplog.set_level(logging.WARNING)
    caplog.clear()
    # Near the boundary: test_a_cut_message_keeps_at_least_the_fallbacks_share.
    for target in range(boundary + 400, boundary + 2_700, 100):
        prompt = prompts.at(make, target, _PASTE)
        assert prompt is not None, f"the turn fell back at target={target}"
        assert prompts.seen["ctx"]["evidence"], "the case's evidence is kept"
        assert _PASTE[:500] in prompt, "the message keeps the fallback's share"
    gave_way = [r for r in caplog.records if r.getMessage() == _GAVE_WAY]
    assert gave_way, "positive control: the band is where the message is cut"


def test_a_target_the_template_cannot_fit_still_falls_back(monkeypatch):
    base = _pressed()
    prompts = _Prompts(monkeypatch)

    assert prompts.at(lambda: base.model_copy(deep=True), 8_000, _PASTE) is None


_SPARSE = ("=" * 79 + "\n") * 130
_CJK = "".join(chr(0x4E00 + (i * 7919) % 20_000) for i in range(3_000))


@pytest.mark.parametrize("paste", [_PASTE, _SPARSE, _CJK], ids=["log", "rules", "cjk"])
def test_a_cut_message_keeps_at_least_the_fallbacks_share_at_every_target(
    monkeypatch, caplog, paste
):
    """A turn either falls back or quotes at least the 500 characters the
    fallback would have, whatever the text's characters per token."""
    base = _pressed()
    make = lambda: base.model_copy(deep=True)  # noqa: E731
    prompts = _Prompts(monkeypatch)
    boundary = prompts.boundary(make)

    caplog.set_level(logging.WARNING)
    caplog.clear()
    for target in range(boundary, boundary + 3_000, 25):
        prompt = prompts.at(make, target, paste)
        if prompt is not None:
            assert paste[:500] in prompt, f"target={target}"
    gave_way = [r for r in caplog.records if r.getMessage() == _GAVE_WAY]
    assert gave_way, "positive control: the band reaches the cut"


def test_the_needs_block_gives_way_with_the_message_not_instead_of_it(
    monkeypatch,
):
    """A deficit neither alone can close: the needs block goes to its marker
    and the message covers the rest. The needs block never moves the
    boundary, a long message included."""
    with_needs = _pressed(outstanding=10, stopped=4)
    bare = with_needs.model_copy(deep=True)
    bare.evidence_needs = []
    prompts = _Prompts(monkeypatch)

    with_block = prompts.boundary(lambda: with_needs.model_copy(deep=True), _PASTE)
    without = prompts.boundary(lambda: bare.model_copy(deep=True), _PASTE)

    assert with_block <= without + 10
