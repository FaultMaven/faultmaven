"""System output typed into a chat message is offered back for the user to declare (#1930).

What the user writes in a chat message is a claim; only submitted data is
evidence. The model names each block of system output in the message by its
first and last line; the engine finds those lines in the user's OWN message and
records one offer holding the blocks as the user wrote them. These pin:

- the locator: whole-line matching, the message's own text and whitespace, no
  overlap, and an anchor that finds nothing dropping its block (the safe way);
- the offer: one per message, never on a closed case or an empty message,
  placeholders reversed, a block never offered twice;
- the state request: a reported state with no data is asked for, and a request
  for another output too, within a bound, until data arrives (#3697);
- the engine: a live turn mints it and names it in its result; the
  statement-revision replay cannot, because the blocks never enter the staged
  state.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from faultmaven.core.investigation.chat_data import (
    TURN_METADATA_CHAT_DATA_OFFER,
    locate_blocks,
    mint_chat_data_offer,
)
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.core.investigation.milestone_engine.response_application import (
    _STAGED_FIELDS,
)
from faultmaven.core.investigation.schemas import (
    ChatDataBlock,
    InvestigationResponse_Diagnosis,
    OpenCaseResponse,
    StateReport,
)
from faultmaven.modules.case.contracts import (
    MAX_CHAT_DATA_BLOCKS,
    Case,
    CaseState,
    ChatDataOffer,
    ChatDataOfferState,
    UploadedFile,
    block_key,
)
from tests.case_builders import investigating_case
from tests.unit.core.investigation.prompts import prompt_variants

pytestmark = pytest.mark.unit

_MESSAGE = """Before I restart anything, here is the cert on the node:

$ ssh node-worker-3 'sudo openssl x509 -in /var/lib/certs/api.crt -noout -dates'
notBefore=May  6 00:00:00 2025 GMT
notAfter=May  6 13:59:59 2026 GMT

Same serial as what NGINX serves. And the pods:

NAME          READY   STATUS
api-0         0/1     CrashLoopBackOff
"""

_CERT = """$ ssh node-worker-3 'sudo openssl x509 -in /var/lib/certs/api.crt -noout -dates'
notBefore=May  6 00:00:00 2025 GMT
notAfter=May  6 13:59:59 2026 GMT"""

_PODS = """NAME          READY   STATUS
api-0         0/1     CrashLoopBackOff"""


def _block(first: str, last: str) -> ChatDataBlock:
    return ChatDataBlock(first_line=first, last_line=last)


def _case(**overrides) -> Case:
    case = investigating_case(
        case_id="case_000000001930",
        enterprise_id="e",
        current_turn=4,
        confirm_after_build=True,
        statement="api pods crash",
    )
    case.inquiry.problem_statement_confirmed_at = None
    for key, value in overrides.items():
        setattr(case, key, value)
    return case


class TestTheLocator:
    def test_it_takes_every_line_between_the_anchors_as_the_message_has_them(self):
        blocks, unmatched = locate_blocks(
            _MESSAGE,
            [
                (_CERT.splitlines()[0], "notAfter=May  6 13:59:59 2026 GMT"),
                (
                    "NAME          READY   STATUS",
                    "api-0         0/1     CrashLoopBackOff",
                ),
            ],
        )
        assert blocks == [_CERT, _PODS]
        assert unmatched == 0

    def test_surrounding_whitespace_on_an_anchor_does_not_matter(self):
        """A model copying a line drops indentation and trailing spaces; the
        block keeps the message's own."""
        message = "look:\n    key: value\n    other: thing  \nthanks"
        blocks, _ = locate_blocks(message, [("key: value", " other: thing")])
        assert blocks == ["    key: value\n    other: thing  "]

    def test_a_one_line_block(self):
        blocks, _ = locate_blocks(
            "got this: \nHTTP/1.1 503 Service Unavailable\nany idea?",
            [("HTTP/1.1 503 Service Unavailable",) * 2],
        )
        assert blocks == ["HTTP/1.1 503 Service Unavailable"]

    @pytest.mark.parametrize(
        "anchor",
        [
            ("notAfter=May 6 13:59:59 2026 GMT", "notAfter=May 6 13:59:59 2026 GMT"),
            ("a line the user never wrote", "a line the user never wrote"),
            ("", ""),
            # A first line that only appears AFTER its last line.
            ("api-0         0/1     CrashLoopBackOff", "NAME          READY   STATUS"),
            # Part of a line is not a line.
            ("notAfter=May", "notAfter=May"),
        ],
    )
    def test_an_anchor_that_finds_nothing_drops_its_block(self, anchor):
        blocks, unmatched = locate_blocks(_MESSAGE, [anchor])
        assert blocks == []
        assert unmatched == 1

    def test_blocks_never_overlap(self):
        """The second anchor is searched after the first block's end, so the
        same output named twice is offered once."""
        anchor = (
            "NAME          READY   STATUS",
            "api-0         0/1     CrashLoopBackOff",
        )
        blocks, unmatched = locate_blocks(_MESSAGE, [anchor, anchor])
        assert blocks == [_PODS]
        assert unmatched == 1

    def test_a_first_line_that_also_occurs_as_prose_does_not_pull_it_in(self):
        """The shortest block the anchors name: "error" said as prose before
        the output that starts with "error" stays out of it."""
        message = "error\nhere is the output:\nerror\ncode 500\nthanks"
        blocks, _ = locate_blocks(message, [("error", "code 500")])
        assert blocks == ["error\ncode 500"]

    def test_crlf_messages_match(self):
        blocks, _ = locate_blocks("a\r\nERROR x\r\nb", [("ERROR x", "ERROR x")])
        assert blocks == ["ERROR x"]


class TestTheOffer:
    def test_one_offer_holds_the_blocks_found(self):
        case = _case()
        offer = mint_chat_data_offer(
            case,
            user_message=_MESSAGE,
            named_blocks=[
                _block(_CERT.splitlines()[0], _CERT.splitlines()[-1]),
                _block("not in the message", "not in the message"),
                _block(_PODS.splitlines()[0], _PODS.splitlines()[-1]),
            ],
        )
        assert offer is not None
        assert case.chat_data_offers == [offer]
        assert offer.blocks == [_CERT, _PODS]
        assert offer.turn == 4
        assert offer.state == ChatDataOfferState.OFFERED

    @pytest.mark.parametrize(
        ("named", "message", "state"),
        [
            (None, _MESSAGE, CaseState.INVESTIGATING),
            ([], _MESSAGE, CaseState.INVESTIGATING),
            ([_block("x", "x")], "   ", CaseState.INVESTIGATING),
            ([_block("nowhere", "nowhere")], _MESSAGE, CaseState.INVESTIGATING),
            (
                [_block(_PODS.splitlines()[0], _PODS.splitlines()[-1])],
                _MESSAGE,
                CaseState.RESOLVED,
            ),
            (
                [_block(_PODS.splitlines()[0], _PODS.splitlines()[-1])],
                _MESSAGE,
                CaseState.CLOSED,
            ),
        ],
    )
    def test_nothing_is_offered(self, named, message, state):
        case = _case()
        stamp = {
            CaseState.RESOLVED: {"resolved_at": case.created_at},
            CaseState.CLOSED: {"closed_at": case.created_at},
        }.get(state, {})
        case = case.model_copy(update={"state": state, **stamp})
        assert (
            mint_chat_data_offer(case, user_message=message, named_blocks=named) is None
        )
        assert case.chat_data_offers == []

    def test_works_in_inquiry(self):
        """The first message, before any investigation, is where output is
        pasted most."""
        case = _case(state=CaseState.INQUIRY)
        offer = mint_chat_data_offer(
            case,
            user_message=_MESSAGE,
            named_blocks=[_block(_PODS.splitlines()[0], _PODS.splitlines()[-1])],
        )
        assert offer is not None and offer.blocks == [_PODS]

    def test_redaction_placeholders_are_reversed_before_matching(self):
        """The model saw a redacted message; the stored one is raw."""
        message = (
            "pinged it:\nPING 10.4.2.17 (10.4.2.17): 56 data bytes\nRequest timeout"
        )
        reverse_map = {"<IP_ADDRESS_1>": "10.4.2.17"}

        def reverse(text: str) -> str:
            for placeholder, original in reverse_map.items():
                text = text.replace(placeholder, original)
            return text

        case = _case()
        offer = mint_chat_data_offer(
            case,
            user_message=message,
            named_blocks=[
                _block(
                    "PING <IP_ADDRESS_1> (<IP_ADDRESS_1>): 56 data bytes",
                    "Request timeout",
                )
            ],
            reverse=reverse,
        )
        assert offer is not None
        assert offer.blocks == [
            "PING 10.4.2.17 (10.4.2.17): 56 data bytes\nRequest timeout"
        ]

    @pytest.mark.parametrize("state", list(ChatDataOfferState))
    def test_a_block_already_offered_is_not_offered_again(self, state):
        """Saved or ignored, the user has seen it once; offering it again would
        be nagging. Trailing whitespace does not make it new."""
        case = _case()
        case.chat_data_offers = [
            ChatDataOffer(turn=2, blocks=[_PODS + "   "], state=state)
        ]
        offer = mint_chat_data_offer(
            case,
            user_message=_MESSAGE,
            named_blocks=[
                _block(_CERT.splitlines()[0], _CERT.splitlines()[-1]),
                _block(_PODS.splitlines()[0], _PODS.splitlines()[-1]),
            ],
        )
        assert offer is not None and offer.blocks == [_CERT]

    def test_at_most_the_cap_is_considered(self):
        lines = [f"ERROR {i}" for i in range(MAX_CHAT_DATA_BLOCKS + 2)]
        case = _case()
        offer = mint_chat_data_offer(
            case,
            user_message="\n".join(lines),
            named_blocks=[_block(line, line) for line in lines],
        )
        assert offer is not None and len(offer.blocks) == MAX_CHAT_DATA_BLOCKS

    def test_the_block_key_ignores_trailing_whitespace_only(self):
        assert block_key("a  \nb") == block_key("a\nb\n")
        assert block_key("a\nb") != block_key("a\n b")


class TestTheStateRequest:
    """A message that REPORTS the state of the user's system ("it's stable",
    "it's working now") with no data showing it: FaultMaven asks for the output
    that would, for verification and for the record."""

    _REQUEST = "the output of kubectl get pods -n payments"

    def _report(self):
        return SimpleNamespace(request=self._REQUEST)

    def test_a_reported_state_with_no_data_is_asked_for(self):
        case = _case()
        offer = mint_chat_data_offer(
            case,
            user_message="it's stable now",
            named_blocks=None,
            state_report=self._report(),
        )
        assert offer is not None
        assert offer.blocks == [] and offer.request == self._REQUEST

    def test_output_and_a_reported_state_share_one_offer(self):
        case = _case()
        offer = mint_chat_data_offer(
            case,
            user_message=_MESSAGE,
            named_blocks=[_block(_PODS.splitlines()[0], _PODS.splitlines()[-1])],
            state_report=self._report(),
        )
        assert offer.blocks == [_PODS] and offer.request == self._REQUEST

    def test_asked_when_the_turns_data_does_not_show_it(self):
        """#1938: "Restarted it, it's running now" with the unit file the user
        was asked for. The model sets the request only when it judged this
        turn's data does not show the reported state, and the engine cannot
        tell which upload shows what, so the request stands."""
        case = _case()
        offer = mint_chat_data_offer(
            case,
            user_message="restarted it, it's running now; the unit file is attached",
            named_blocks=None,
            state_report=self._report(),
            submitted_data=True,
        )
        assert offer is not None
        assert offer.blocks == [] and offer.request == self._REQUEST

    def test_a_data_turn_answers_the_waiting_request_and_asks_its_own(self):
        """The data closes the request that was waiting; the state the user
        reports in the same turn, which that data does not show, is asked
        for."""
        case = _case()
        first = mint_chat_data_offer(
            case, user_message="stable", named_blocks=None, state_report=self._report()
        )
        case.current_turn += 1
        second = mint_chat_data_offer(
            case,
            user_message="here is the config; it's working now too",
            named_blocks=None,
            state_report=SimpleNamespace(request="the output of systemctl status api"),
            submitted_data=True,
        )
        assert first.decided_at_turn == case.current_turn
        assert second is not None
        assert second.request == "the output of systemctl status api"
        assert second.decided_at_turn is None

    @staticmethod
    def _ask(case, request, **kwargs):
        """The next turn's message reports a state, and the model names
        ``request``: the offer made, and the events counted."""
        case.current_turn += 1
        with patch(
            "faultmaven.core.investigation.chat_data.CHAT_DATA_OFFER_EVENTS_TOTAL"
        ) as counter:
            offer = mint_chat_data_offer(
                case,
                user_message=kwargs.pop("user_message", "it printed the same"),
                named_blocks=kwargs.pop("named_blocks", None),
                state_report=SimpleNamespace(request=request),
                **kwargs,
            )
        return offer, [c.kwargs["event"] for c in counter.labels.call_args_list]

    def test_another_output_is_asked_for_while_a_request_waits(self):
        """#3697: an unrelated request is open; the user applies a fix and the
        failing check still fails. Its output is asked for."""
        case = _case()
        first, _ = self._ask(case, self._REQUEST)
        second, events = self._ask(case, "the output of curl -v https://pay/health")
        assert second is not None, "the request for another output was dropped"
        assert second.request == "the output of curl -v https://pay/health"
        assert events == ["state_requested"]
        assert first.decided_at_turn is None, "the first still waits"

    def test_the_same_words_wait_once(self):
        case = _case()
        self._ask(case, "ping 10.4.2.17 from the node")
        again, events = self._ask(
            case,
            " Ping  <IP_ADDRESS_1> from\nthe node",
            reverse=lambda text: text.replace("<IP_ADDRESS_1>", "10.4.2.17"),
        )
        assert again is None and events == ["state_request_dropped"]

    def test_at_most_three_wait_until_data_answers_them(self):
        case = _case()
        for n in range(3):
            assert self._ask(case, f"the output of check {n}")[0] is not None
        fourth, events = self._ask(case, "the output of check 3")
        assert fourth is None and events == ["state_request_dropped"]

        asked, _ = self._ask(case, "the output of check 3", submitted_data=True)
        assert asked is not None and asked.decided_at_turn is None
        *answered, last = case.chat_data_offers
        assert last is asked and len(answered) == 3
        assert {offer.decided_at_turn for offer in answered} == {case.current_turn}

    def test_output_in_the_message_is_offered_when_the_request_is_dropped(self):
        case = _case()
        self._ask(case, self._REQUEST)
        offer, events = self._ask(
            case,
            self._REQUEST,
            user_message=_MESSAGE,
            named_blocks=[_block(_PODS.splitlines()[0], _PODS.splitlines()[-1])],
        )
        assert offer.blocks == [_PODS] and offer.request is None
        assert events == ["state_request_dropped", "offered"]

    def test_the_prompt_and_the_field_state_one_condition(self):
        """The engine compares words only, so the model is told when to name no
        output: in every prompt that carries the block, and by the field itself,
        which the fallback prompt has alone. Only what came after the last change
        counts, or a request ignored before a fix would silence the one after."""
        carry = {
            f"{row}/{tools}": " ".join(text.split())
            for row, columns in prompt_variants.prompts().items()
            for tools, text in columns.items()
            if "DATA IN THE USER'S MESSAGE" in text
        }
        stages = {row.partition("/")[0] for row in carry}
        assert stages >= {"inquiry", "symptom", "cause", "mitigation", "treatment"}
        for row, text in carry.items():
            assert (
                "- Wherever these instructions say to name an output in"
                " `system_state_report`, leave the field empty if, since the last"
                " change to the system (an applied fix is one; there may be none),"
                " the user submitted output that shows the state they now report,"
                " or was asked to submit that output and has not. Output from"
                " before a change does not show its result, even when the user says"
                " a new run printed the same: that is their account, and the output"
                " to name is one taken after the change. -"
            ) in text, row
        assert OpenCaseResponse.model_fields["system_state_report"].description == (
            "Set only when the CURRENT message reports the system's state (it works,"
            " it fails) and, since the last fix or other change, if any, the user"
            " neither submitted a file showing that state nor was asked for one not"
            " yet sent."
        )

    def test_not_asked_again_while_the_same_request_waits(self):
        """The user who keeps saying "still stable" is not asked every turn;
        a later turn that submits data answers the request."""
        case = _case()
        mint_chat_data_offer(
            case, user_message="stable", named_blocks=None, state_report=self._report()
        )
        case.current_turn += 1
        assert (
            mint_chat_data_offer(
                case,
                user_message="still stable",
                named_blocks=None,
                state_report=self._report(),
            )
            is None
        )

        # A turn that submits data answers the request — even a re-submission
        # that matches an earlier file by content and adds no UploadedFile row.
        case.current_turn += 1
        mint_chat_data_offer(
            case,
            user_message="here is the pod list",
            named_blocks=None,
            submitted_data=True,
        )
        case.current_turn += 1
        assert (
            mint_chat_data_offer(
                case,
                user_message="it broke and is stable again",
                named_blocks=None,
                state_report=self._report(),
            )
            is not None
        )

    def test_output_pasted_twice_in_one_message_is_offered_once(self):
        case = _case()
        anchor = _block(_PODS.splitlines()[0], _PODS.splitlines()[-1])
        offer = mint_chat_data_offer(
            case,
            user_message=f"{_PODS}\nand again:\n{_PODS}",
            named_blocks=[anchor, anchor],
        )
        assert offer.blocks == [_PODS]

    def test_placeholders_in_the_request_are_reversed(self):
        case = _case()
        offer = mint_chat_data_offer(
            case,
            user_message="it's reachable again",
            named_blocks=None,
            state_report=SimpleNamespace(request="ping <IP_ADDRESS_1>"),
            reverse=lambda text: text.replace("<IP_ADDRESS_1>", "10.4.2.17"),
        )
        assert offer.request == "ping 10.4.2.17"

    def test_an_overlong_request_is_cut_not_refused(self):
        from faultmaven.core.investigation.schemas import StateReport

        report = StateReport(request="x" * 400)
        assert len(report.request) == 300


class TestTheReplayCannotMint:
    def test_the_blocks_are_not_staged_cause_work(self):
        """A statement-revision replay re-applies STAGED state updates. The
        blocks ride the response, not ``state_updates``, so nothing a replay
        carries can mint an offer."""
        assert "chat_data_blocks" not in _STAGED_FIELDS
        assert (
            "chat_data_blocks"
            not in InvestigationResponse_Diagnosis.DiagnosisStateUpdate.model_fields
        )


def _investigating_case() -> Case:
    return investigating_case(
        case_id="case_5db5417fe930",
        title="API down",
        user_id="user_test",
        enterprise_id="org_test",
        description="api pods crash",
        symptom="api pods crash",
        temporal_state="ongoing",
        urgency="high",
        confirm_after_build=True,
        statement="api pods crash",
        current_turn=7,
    )


def _engine(blocks) -> MilestoneEngine:
    repo = MagicMock()
    repo.save = AsyncMock(side_effect=lambda c, **_: c)
    repo.get = AsyncMock(side_effect=lambda cid: None)
    engine = MilestoneEngine(MagicMock(), repo, investigation_tools=MagicMock())
    engine.generator.generate_structured_output = AsyncMock(
        return_value=InvestigationResponse_Diagnosis(
            agent_response="The pod is crash-looping.",
            state_updates={},
            chat_data_blocks=blocks,
        )
    )
    return engine


class TestTheEngineMintsOnTheLiveTurn:
    async def test_a_turn_with_named_output_records_and_names_its_offer(self):
        case = _investigating_case()
        engine = _engine([_block(_PODS.splitlines()[0], _PODS.splitlines()[-1])])

        result = await engine.process_turn(
            case=case, user_message=_MESSAGE, redaction_ctx=None
        )

        (offer,) = case.chat_data_offers
        assert offer.blocks == [_PODS]
        assert result["metadata"][TURN_METADATA_CHAT_DATA_OFFER] == offer.offer_id
        # The turn's own work is not held back: the reply is the model's.
        assert "crash-looping" in result["agent_response"]

    async def test_a_reported_state_is_asked_for_on_the_live_turn(self):
        case = _investigating_case()
        engine = _engine(None)
        engine.generator.generate_structured_output.return_value.system_state_report = (
            StateReport(request="the output of kubectl get pods")
        )

        result = await engine.process_turn(
            case=case, user_message="it's stable now", redaction_ctx=None
        )

        (offer,) = case.chat_data_offers
        assert offer.request == "the output of kubectl get pods"
        assert result["metadata"][TURN_METADATA_CHAT_DATA_OFFER] == offer.offer_id

    async def test_a_reported_state_is_asked_for_beside_unrelated_data(self):
        """#1938, through the engine: the turn carries an attachment, and the
        model's request still becomes the offer."""
        case = _investigating_case()
        engine = _engine(None)
        engine.generator.generate_structured_output.return_value.system_state_report = (
            StateReport(request="the output of systemctl status api")
        )

        result = await engine.process_turn(
            case=case,
            user_message="restarted it, it's running now; here is the unit file",
            attachments=[
                {
                    "file_id": "file_aaaaaaaaaaaa",
                    "filename": "api.service",
                    "data_type": "config_files",
                    "size": 512,
                    "source_type": "file_upload",
                    "summary": "",
                    "storage_ref": "ref/api.service",
                    "is_novel": True,
                }
            ],
            redaction_ctx=None,
        )

        (offer,) = case.chat_data_offers
        assert offer.request == "the output of systemctl status api"
        assert result["metadata"][TURN_METADATA_CHAT_DATA_OFFER] == offer.offer_id

    async def test_a_turn_with_nothing_named_records_nothing(self):
        case = _investigating_case()
        result = await _engine(None).process_turn(
            case=case, user_message=_MESSAGE, redaction_ctx=None
        )
        assert case.chat_data_offers == []
        assert result["metadata"][TURN_METADATA_CHAT_DATA_OFFER] is None


def test_the_offer_round_trips_through_its_json_form():
    """Persisted inside ``cases.metadata`` (both repositories)."""
    offer = ChatDataOffer(turn=3, blocks=[_PODS], file_ids=["file_0123456789ab"])
    dumped = offer.model_dump(mode="json")
    assert ChatDataOffer.model_validate(dumped) == offer
    assert SimpleNamespace(**dumped).state == "offered"
