"""Rebuild a recorded turn's prompt offline (README.md).

``case_at(turn)`` rolls the recorded case back to the moment the turn's message
arrived; ``prompt_for`` builds the prompt the product would build from it, with
the clock and the fence value fixed, so two builds are the same bytes. Neither
calls a model.
"""

from __future__ import annotations

import asyncio
import copy
import json
import pathlib
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, NamedTuple, Optional
from unittest.mock import patch

from freezegun import freeze_time

from faultmaven.core.investigation.prompts import fence
from faultmaven.core.investigation.prompts.context_builder.evidence import (
    prepare_paste_ends,
)
from faultmaven.core.investigation.prompts.templates.assembly import (
    get_prompt_for_case,
)
from faultmaven.core.investigation.prompts.templates.tool_text import (
    NO_TOOLS,
    GivenTools,
)
from faultmaven.modules.agent.domain.services.investigation_service.attachments import (
    _delivers_evidence,
)
from faultmaven.modules.agent.domain.services.query_classifier import (
    attachment_reroute,
    classify_query,
)
from faultmaven.modules.case.domain.models.case import Case
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN

HERE = pathlib.Path(__file__).resolve().parent
#: The turns that can be rolled back to: after 15, no evidence row, hypothesis,
#: solution or action was added, and no milestone was completed.
TURNS = range(16, 28)
#: The last turn whose message found a need open, where the record shows it was
#: later than the turn after the need's last ask. This one was not closed on turn
#: 17, whose update to it was dropped (its id was miscopied as
#: ``eneed_cf6fc6faea979``). Its closing reason is to ask for "a specific
#: EndpointSlice query" instead, and turn 19's reply is the first since to do so.
LISTED_ON_TURN = {"eneed_cf6ecfaea979": 19}
#: What the case was recorded on. Token counts depend on it.
PROVIDER, MODEL = "azure", "gpt-6-luna-1"
FENCE = "5ca1ab1e"
#: An ordinary tool step's tools.
WITH_TOOLS: GivenTools = DEFAULT_GIVEN


class Moment(NamedTuple):
    """A case as one turn's message found it."""

    case: Case
    message: str
    now: datetime


def load_json(name: str) -> Any:
    """One of this directory's data files."""
    return json.loads((HERE / name).read_text(encoding="utf-8"))


def _time(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def message_row(record: dict, turn: int, role: str) -> dict:
    return next(
        m for m in record["messages"] if (m["turn_number"], m["role"]) == (turn, role)
    )


def files_sent(record: dict, turn: int) -> set[str]:
    """The ids of the files the turn carried, new or sent again."""
    metadata = message_row(record, turn, "assistant")["metadata"]
    return set(metadata.get("files_uploaded", []))


def case_at(turn: int, record: Optional[dict] = None) -> Moment:
    """The recorded case as ``turn``'s message found it."""
    if turn not in TURNS:
        raise ValueError(f"turn {turn} cannot be rolled back to; see README.md")
    record = load_json("recorded_case.json") if record is None else record
    message = message_row(record, turn, "user")
    now = _time(message["created_at"])
    raw = copy.deepcopy(record)

    def keep(items: Any, turn_key: Optional[str], time_key: Optional[str]) -> Any:
        """The items numbered before this turn and dated before its message."""

        def before(item: dict) -> bool:
            return (turn_key is None or item[turn_key] < turn) and (
                time_key is None or _time(item[time_key]) < now
            )

        if isinstance(items, dict):
            return {key: item for key, item in items.items() if before(item)}
        return [item for item in items if before(item)]

    for field, turn_key, time_key in (
        ("messages", "turn_number", "created_at"),
        ("turn_history", "turn_number", "timestamp"),
        ("investigation_journal", "turn", None),
        ("evidence", "collected_at_turn", "collected_at"),
        ("evidence_needs", "created_at_turn", "created_at"),
        ("hypotheses", "generated_at_turn", None),
        ("causal_nodes", "generated_at_turn", "proposed_at"),
        ("causal_edges", "created_at_turn", "created_at"),
        ("solutions", None, "proposed_at"),
        ("proposed_actions", "proposed_in_turn", "proposed_at"),
        ("action_attempts", None, "submitted_at"),
        ("action_history", None, "triggered_at"),
    ):
        raw[field] = keep(raw[field], turn_key, time_key)
    # This turn's own files are stored just before its message.
    raw["uploaded_files"] = [
        f for f in raw["uploaded_files"] if f["uploaded_at_turn"] <= turn
    ]
    for holder in (*raw["hypotheses"].values(), *raw["causal_nodes"].values()):
        holder["evidence_links"] = keep(holder["evidence_links"], None, "analyzed_at")
    for need in raw["evidence_needs"]:
        # An ask is recorded after the turn's closings, and only on an open need,
        # so the next turn still finds the need open. The turn it was closed on is
        # not recorded; ``LISTED_ON_TURN`` holds what else the record shows.
        asked = max(need["surfaced_turns"], default=-1)
        if turn <= max(asked + 1, LISTED_ON_TURN.get(need["need_id"], 0)):
            if need["state"] in ("fulfilled", "superseded"):
                need.update(state="pending", superseded_reason=None)
        need["surfaced_turns"] = [t for t in need["surfaced_turns"] if t < turn]

    # When a row was last touched says nothing about what changed in it, so a
    # later stamp becomes this turn's.
    for holder in (
        raw,
        raw["working_conclusion"],
        *raw["evidence_needs"],
        *raw["causal_nodes"].values(),
    ):
        for key in ("updated_at", "last_activity_at"):
            if key in holder and _time(holder[key]) > now:
                holder[key] = now.isoformat()

    # The case was closed after its last turn. The record keeps a closure, which
    # the product works out afresh while the case is open.
    raw.update(state="investigating", closure_reason=None, closed_at=None)
    raw["progress"]["outcome"]["folded_under"] = "investigating"
    raw.update(current_turn=turn, message_count=len(raw["messages"]))
    progress = [t["progress_made"] for t in raw["turn_history"]]
    raw["turns_without_progress"] = (progress[::-1] + [True]).index(True)

    case = Case.model_validate(raw)
    sent = files_sent(record, turn)
    for file in case.uploaded_files:
        if file.file_id in sent:
            file.mark_resubmitted(turn)  # does nothing for a file new this turn
    return Moment(case, message["content"], now)


def mode_of(moment: Moment) -> str:
    """The processing mode the service gives the turn: the message's own, unless
    a file the turn carried is evidence to read."""
    case = moment.case
    arrived = [f for f in case.uploaded_files if f.arrived_on(case.current_turn)]
    mode = classify_query(moment.message, has_attachments=bool(arrived)).mode
    # A file whose type could not be decided holds a placeholder in place of its
    # text. The recorded case has none.
    if any(
        _delivers_evidence(
            SimpleNamespace(uploaded_file=f, classification_failed=False)
        )
        for f in arrived
    ):
        mode = attachment_reroute(case.state, mode) or mode
    return mode.value


def prompt_for(moment: Moment, tools: GivenTools = NO_TOOLS, **options: Any) -> str:
    """The prompt for one step of the turn: with ``tools``, or without any.

    ``options`` go to ``get_prompt_for_case`` as given; without a
    ``processing_mode`` among them, the turn's own is used."""
    case = moment.case
    options.setdefault("processing_mode", mode_of(moment))

    async def read_pastes() -> None:
        # The product reads each long paste once, before the first prompt that
        # shows it, within a limit per turn. Here every one is read by now.
        for file in case.uploaded_files:
            await prepare_paste_ends(
                SimpleNamespace(uploaded_files=[file], current_turn=case.current_turn)
            )

    asyncio.run(read_pastes())
    with freeze_time(moment.now), patch.object(fence, "mint_token", lambda: FENCE):
        return get_prompt_for_case(
            case,
            moment.message,
            provider_name=PROVIDER,
            model_name=MODEL,
            given_tools=tools,
            **options,
        )
