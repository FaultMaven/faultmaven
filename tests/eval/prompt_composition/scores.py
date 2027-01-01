"""The scores read without a model (README.md).

From a built prompt: what it still holds of the files, facts and conversation
that came before. From records: an answer written without reasoning, and a
repeated ask stored as a new need. Each is reported apart; they are never added.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, NamedTuple

from faultmaven.core.investigation.prompts.context_builder.text_shaping import (
    _parse_extract,
)
from faultmaven.modules.case.domain.models.evidence_needs import EvidenceNeed
from tests.eval.prompt_composition.replay import FENCE, Moment

WHOLE, CUT, NAMED = "whole", "cut", "named"
GROUPED, ABSENT = "grouped", "absent"
_TAG = re.compile(rf'<[^<>]* fence="{FENCE}"[^<>]*>')


def _flat(text: str) -> str:
    return " ".join(text.split())


def _bodies(prompt: str, name: str, attribute: str = "") -> str:
    """What is inside the prompt's own ``name`` elements (a pattern), tags
    included. A look-alike tag in quoted data has no fence value."""
    found = re.findall(
        rf'<({name})\b[^<>]*{attribute}[^<>]*fence="{FENCE}">(.*?)'
        rf'</\1 fence="{FENCE}">',
        prompt,
        re.DOTALL,
    )
    return "\n".join(body for _, body in found)


def _elements(prompt: str, name: str) -> str:
    """The text inside the prompt's own ``name`` elements, without their tags."""
    return _TAG.sub("\n", _bodies(prompt, name))


def _needs_listed(prompt: str) -> dict[str, str]:
    """The request text the prompt's own list of needs shows, by need id: whole,
    or its start. The list's tag has no fence value, so what the fenced elements
    quote is taken out first."""
    own = re.sub(
        rf'<(\w+)\b[^<>]*fence="{FENCE}">.*?</\1 fence="{FENCE}">',
        "",
        prompt,
        flags=re.DOTALL,
    )
    blocks = re.findall(
        r"^<evidence_needs>$(.*?)^</evidence_needs>$", own, re.DOTALL | re.MULTILINE
    )
    entry = r"^ *- \[(eneed_\w+)\] (.*?)…? \((?:SYMPTOM|CAUSAL), "
    return dict(re.findall(entry, "\n".join(blocks), re.DOTALL | re.MULTILINE))


def files_shown(prompt: str, moment: Moment) -> dict[str, str]:
    """How the evidence section shows each file sent before this turn: its own
    text ``whole`` or ``cut`` (at least one line of it; a quoted line is not its
    text), ``named`` (its id only), ``grouped`` or ``absent``. A file is grouped
    only when the line for the files with no id there gives exactly their number,
    first turn and last turn."""
    section = _bodies(prompt, "evidence_collected")
    earlier = [
        file
        for file in moment.case.uploaded_files
        if file.uploaded_at_turn < moment.case.current_turn
    ]
    turns = [f.uploaded_at_turn for f in earlier if f.file_id not in section]
    grouped = turns and (
        f'<earlier_files count="{len(turns)}" first_turn="{min(turns)}" '
        f'last_turn="{max(turns)}"' in section
    )
    shown = {}
    for file in earlier:
        text = _parse_extract(file.structural_index or "")[0].strip()
        holders = _bodies(section, r"\w+", re.escape(f'file_id="{file.file_id}"'))
        body = _elements(holders, "file_extract")
        lines = {line.strip() for line in body.splitlines()} - {""}
        if text and text in body:
            state = WHOLE
        elif any(line.strip() in lines for line in text.splitlines()):
            state = CUT
        elif file.file_id in section:
            state = NAMED
        else:
            state = GROUPED if grouped else ABSENT
        shown[file.file_id] = state
    return shown


def facts_held(prompt: str, facts: Iterable[Mapping], turn: int) -> dict[str, bool]:
    """Whether the prompt holds each fact the user had sent before ``turn``, in
    one of its listed texts (white space aside)."""
    flat = _flat(prompt)
    return {
        fact["fact"]: any(_flat(text) in flat for text in fact["texts"])
        for fact in facts
        if fact["sent_on_turn"] < turn
    }


class Ask(NamedTuple):
    """One earlier request, on one turn it was put to the user."""

    need_id: str
    turn: int
    request_held: bool
    answer_held: bool


def asks_held(prompt: str, moment: Moment) -> list[Ask]:
    """Whether the prompt still shows each earlier request, by its text or by an
    entry in the list of needs that may shorten it, and holds the whole of the
    message the user sent next. A message is looked for on its own turn: many
    say only "Here is the output."."""
    flat, listed = _flat(prompt), _needs_listed(prompt)

    def shown(need: EvidenceNeed) -> bool:
        request, start = _flat(need.request_text), _flat(listed.get(need.need_id, ""))
        return request in flat or bool(start and request.startswith(start))

    messages = {
        m["turn_number"]: m["content"]
        for m in moment.case.messages
        if m["role"] == "user"
    }
    history = _elements(prompt, "conversation_history")
    quoted = {
        int(turn): _flat(text)
        for turn, text in re.findall(
            r"^TURN (\d+):(.*?)(?=^TURN \d+:|\Z)", history, re.DOTALL | re.MULTILINE
        )
    }
    messages[moment.case.current_turn] = moment.message
    quoted[moment.case.current_turn] = _flat(_elements(prompt, "user_message"))
    return [
        Ask(
            need.need_id,
            turn,
            shown(need),
            _flat(messages[turn + 1]) in quoted.get(turn + 1, ""),
        )
        for need in moment.case.evidence_needs
        for turn in need.surfaced_turns
    ]


def answered_without_reasoning(call: Mapping[str, Any]) -> bool:
    """Whether a replayed answer call ran with reasoning off, or used none.

    ``call`` is the replay's record of it: ``reasoning_effort`` as sent and
    ``reasoning_tokens`` as the provider counted them. A record without both
    cannot be scored."""
    missing = [k for k in ("reasoning_effort", "reasoning_tokens") if k not in call]
    if missing or not isinstance(call["reasoning_tokens"], int):
        raise ValueError(f"the call's reasoning was not recorded: {missing or call}")
    return call["reasoning_effort"] == "none" or call["reasoning_tokens"] == 0


def repeats_stored_as_new(
    needs: Iterable[EvidenceNeed], objects: Mapping[str, list[str]]
) -> list[str]:
    """The needs that ask only for objects an earlier need had asked for.

    ``objects`` is the hand-written key from need to what it asks for
    (``need_objects.json``). The product's own matcher is not used: it is what
    fails."""
    asked: set[str] = set()
    repeats = []
    for need in sorted(needs, key=lambda n: (n.created_at_turn, n.created_at)):
        if not objects.get(need.need_id):
            raise ValueError(f"{need.need_id} is not in the key")
        wanted = set(objects[need.need_id])
        if wanted <= asked:
            repeats.append(need.need_id)
        asked |= wanted
    return repeats
