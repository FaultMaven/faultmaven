"""#3651: on the turn the user's own message sets an open offer aside, the
model is told so.

An open resolve or close offer is accepted by its button or by a reply that is
the acceptance alone (#1783). A longer message, a question or an upload sets
the offer aside and goes to the model (#656, #2222), which was told nothing:
under "I can't get that: … Go ahead." it answered that the "Go ahead" accepted
the offer, while the case stayed open and nothing was pending.

Every prompt an open case can be sent now carries the line above the message,
on that turn alone. Real ``process_turn`` turns with a stubbed generator: no
live LLM.
"""

import pytest

from faultmaven.core.investigation.offers import (
    answer_offer,
    offer_set_aside_by_message,
)
from faultmaven.core.investigation.prompts.templates.assembly import (
    get_prompt_for_case,
)
from faultmaven.core.investigation.prompts.templates.blocks import offer_set_aside_line
from faultmaven.core.investigation.prompts.templates.fallback import (
    get_fallback_prompt_for_case,
)
from faultmaven.modules.case.contracts import AnswerKind, AnswerVia
from tests.case_builders import inquiry_case, with_declined_offer, with_open_offer
from tests.unit.core.investigation.test_declined_resolution_binds_the_model_1895 import (
    _engine,
    _turn,
)
from tests.unit.core.investigation.test_resolution_backstop_turn import (
    _confirmed_case,
)

pytestmark = pytest.mark.unit

_HEAD = "**THE USER'S MESSAGE BELOW DID NOT ACCEPT THE OFFER TO "
_CLOSE = _HEAD + "CLOSE THIS CASE.**"
_RESOLVE = _HEAD + "MARK THIS CASE RESOLVED.**"
#: The reported message's shape: an answer to something else, then a consent
#: phrase.
_MIXED = 'I can\'t get that: "ask the owner which route they recommend". Go ahead.'


def _offered(kind="close"):
    case = _confirmed_case()
    with_open_offer(case, kind=kind)
    return _engine(), case


def _prompt(engine) -> str:
    return engine.generator.generate_structured_output.call_args.args[0]


@pytest.mark.parametrize("kind, line", [("close", _CLOSE), ("resolve", _RESOLVE)])
@pytest.mark.parametrize(
    "message", [_MIXED, "How do we know it's fixed?"], ids=["mixed", "question"]
)
async def test_the_model_is_told_the_message_did_not_accept(kind, line, message):
    engine, case = _offered(kind)
    await _turn(engine, case, message)

    prompt = _prompt(engine)
    assert prompt.count(line) == 1 and prompt.count(_HEAD) == 1
    # Beside the message it speaks of, above it.
    assert prompt.index(line) < prompt.rindex("CURRENT USER MESSAGE:")
    assert case.offer_record.open is None
    assert not case.state.is_terminal


def _set_aside(case, kind="close", basis="model"):
    offer = with_open_offer(case, kind=kind, basis=basis)
    case.offer_record = answer_offer(
        case,
        proposal_id=offer.proposal_id,
        answer=AnswerKind.WITHDRAWN,
        via=AnswerVia.TYPED,
    )
    return case


@pytest.mark.parametrize(
    "kind, action",
    [("close", "close this case"), ("resolve", "mark this case resolved")],
)
def test_the_line_says_what_a_reply_must_and_must_not_say(kind, action):
    line = offer_set_aside_line(_set_aside(_confirmed_case(), kind))
    assert "The case is still open" in line
    assert "do not say that the user accepted or confirmed the offer" in line
    # The one way that works, for the action that was offered.
    assert f"if they want to {action} they can ask for that" in line


@pytest.mark.parametrize("kind", ["close", "resolve"])
def test_the_line_names_no_way_to_accept_an_offer_that_is_not_open(kind):
    """#3669: told how a later offer is accepted, the model told the user to
    press the button or send the phrase, with nothing open under the reply."""
    line = offer_set_aside_line(_set_aside(_confirmed_case(), kind))
    assert "that offer no longer waits for an answer" in line
    for word in ("button", "phrase", "acceptance alone", "shown again"):
        assert word not in line


@pytest.mark.parametrize(
    "declined, set_aside",
    [
        # The reopen chip opens a resolve whatever was declined.
        (("resolve", "backstop"), ("resolve", "reopen")),
        # A close may be asked as the resolve the user declined (INV-37).
        (("resolve", "backstop"), ("close", "menu")),
        (("close", "deferred"), ("close", "menu")),
    ],
)
def test_asking_again_is_not_named_while_a_decline_would_refuse_it(declined, set_aside):
    """The model's proposal is refused under a standing decline, so a user
    told to ask again would ask and get nothing (#3669's fault again)."""
    case = _confirmed_case()
    with_declined_offer(case, kind=declined[0], basis=declined[1])
    kind, basis = set_aside
    line = offer_set_aside_line(_set_aside(case, kind, basis))
    assert line.startswith(_HEAD) and "tell them the case is still open." in line
    assert "ask for that" not in line and "no other way" not in line


def test_no_offer_set_aside_no_line():
    assert offer_set_aside_line(_confirmed_case()) == ""


async def test_an_upload_with_a_consent_shaped_caption_carries_it():
    engine, case = _offered()
    upload = case.uploaded_files[0]
    await _turn(
        engine,
        case,
        "ok here are the logs",
        attachments=[{"file_id": upload.file_id, "filename": upload.filename}],
    )
    assert _CLOSE in _prompt(engine)


@pytest.mark.parametrize("mode", ["knowledge_query", "agent_meta"])
async def test_every_processing_mode_carries_it(mode):
    engine, case = _offered()
    await _turn(
        engine,
        case,
        "Can you explain what a readiness probe is? Go ahead.",
        intent_type="conversation",
        intent_data={"query_mode": mode},
    )
    assert _CLOSE in _prompt(engine)


async def test_the_next_turn_does_not_carry_it():
    engine, case = _offered()
    await _turn(engine, case, _MIXED)
    await _turn(engine, case, "What else is in that log file from this morning?")
    assert _HEAD not in _prompt(engine)


async def test_a_decline_carries_its_own_line_not_this_one():
    engine, case = _offered("resolve")
    await _turn(engine, case, "no")
    assert case.offer_record.answers[-1].answer == AnswerKind.DECLINED
    assert _HEAD not in _prompt(engine)


async def test_a_menu_pick_of_another_state_does_not_carry_it():
    """A menu pick names what it wants; nothing was read from a message."""
    engine, case = _offered("resolve")
    offer = case.offer_record.open
    case.offer_record = answer_offer(
        case,
        proposal_id=offer.proposal_id,
        answer=AnswerKind.WITHDRAWN,
        via=AnswerVia.MENU,
    )
    assert offer_set_aside_by_message(case) is None


@pytest.mark.parametrize("build", [inquiry_case, _confirmed_case])
@pytest.mark.parametrize("render", [get_prompt_for_case, get_fallback_prompt_for_case])
def test_every_open_state_and_the_reduced_prompt_carry_it(build, render):
    case = build()
    prompt = render(_set_aside(case), _MIXED)
    assert prompt.count(_CLOSE) == 1
    assert prompt.index(_CLOSE) < prompt.rindex("Go ahead.")
