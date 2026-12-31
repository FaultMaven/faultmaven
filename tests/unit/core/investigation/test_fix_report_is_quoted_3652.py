"""#3652: a fix is dated to the user's previous message only when the model
quotes that message reporting it.

``accepted_fix_reported_in: previous_message`` (#2427) was applied on the
model's word. Of nine stored fixes dated back by it, six went to a message
that refused the fix, put it off or did not mention it, so the case record
stated it carried out in a turn the user had said it was not, and that turn's
rows were read as post-fix. The declaration now needs
``accepted_fix_report_quote``, words the engine finds in that message.
"""

import pytest

from faultmaven.core.investigation.milestone_engine.stage_gates import (
    _previous_message_reports,
)
from faultmaven.core.investigation.quoted_words import holds_quote
from faultmaven.core.investigation.schemas import MilestoneUpdates
from faultmaven.infrastructure.security.redaction import DataSanitizer
from tests.case_builders import user_said
from tests.unit.core.investigation.fix_turns_2039 import _GONE, _ev, _turn
from tests.unit.core.investigation.narrated import narrated
from tests.unit.core.investigation.test_fix_registration_lag_2427 import (
    _IGNORED,
    _PREVIOUS,
    _accepted,
    _fix,
    _identified,
    _stamps,
)
from tests.unit.core.investigation.test_m5_recovery_1679 import _downgraded_case
from tests.unit.core.investigation.test_user_reported_changes_3039 import (
    _apply,
    _diagnostic,
)
from tests.wallclock import assert_linear_growth

pytestmark = pytest.mark.unit

#: A redaction placeholder, as ``redaction.py`` writes one.
_IP = "<IP_ADDRESS_e4a22a061478cb8a>"
_NOT_DONE = (
    'I haven\'t done "raise max_connections to 100". The change log is attached.'
)
_DONE = 'Done: "raise max_connections to 100, then restart the service".'


async def _pair(before: str, now: str, quote):
    """``before`` at turn 10, ``now`` at 11, whose response accepts the fix
    and declares it reported in the previous message, quoting ``quote``."""
    eng, case, _hyp = _identified()
    user_said(case, 10, before)
    user_said(case, 11, now)
    milestones = _accepted(_PREVIOUS).model_copy(
        update={"accepted_fix_report_quote": quote}
    )
    metadata = await _turn(
        eng,
        case,
        11,
        _ev(_GONE, "checkout returns 200"),
        solutions_to_add=[_fix()],
        milestones=milestones,
    )
    return case, "\n".join(metadata.get("system_notices") or [])


@pytest.mark.parametrize("quote", [None, "", _DONE, "Done"])
async def test_not_done_then_done_is_dated_to_the_second(quote):
    """The reported pair: the words that report the fix are this message's."""
    case, notices = await _pair(_NOT_DONE, _DONE, quote)
    assert _stamps(case) == [(11, None)]
    assert f"{_IGNORED}: accepted_fix_report_quote does not give words" in notices
    assert "the fix is dated to turn 11" in notices


@pytest.mark.parametrize(
    "before",
    [
        "I'll hold off on that until the change window opens.",
        "What shows it's fixed? I can't agree it's resolved yet.",
        "I've pasted some text (classified as logs_and_errors).",
    ],
)
async def test_a_message_that_reports_nothing_dates_nothing(before):
    case, notices = await _pair(before, _DONE, "Done: raise max_connections")
    assert _stamps(case) == [(11, None)]
    assert _IGNORED in notices


async def test_a_report_quoted_from_the_previous_message_dates_there():
    """#2427's case: reported at 10, registered at 11."""
    case, notices = await _pair(_DONE, "Here is the check you asked for.", "Done:")
    assert _stamps(case) == [(10, 11)]
    assert _IGNORED not in notices


def test_with_no_previous_message_on_record_nothing_is_dated_back():
    _eng, case, _hyp = _identified()
    case.current_turn = 11
    assert not _previous_message_reports(case, "Done")
    # An older message is not the previous one.
    user_said(case, 9, _DONE)
    assert not _previous_message_reports(case, "Done")


@pytest.mark.parametrize(
    "message, quote, held",
    [
        ("Done: it is  back\nup.", "done: it is back up", True),
        ("I’ve applied it", "I've APPLIED it", True),
        ("I ran it.", '"I ran it..."', True),
        ("I abandoned it", "done", False),
        # A quote cannot leave out what its sentence opens with.
        ("I haven't done it", "done it", False),
        ("Not yet. I will have done it by noon", "done it", False),
        ("Not yet, done it tomorrow", "done it tomorrow", False),
        ("I have not, as of now, restarted it", "restarted it", False),
        ("I haven't done these yet:\n- raise it\n", "raise it", False),
        ("I haven't updated the unit, then reload systemd", "reload systemd", False),
        ("I haven't done these:\n- raise it\n- restart it", "restart it", False),
        ("I haven't done these:\n\n- raise it", "raise it", False),
        ("Not done yet\n- restart it", "restart it", False),
        ("I haven't yet\nrestarted it", "restarted it", False),
        ("I haven't done 1) restart it", "restart it", False),
        ("Hi team\n\nI ran it", "I ran it", True),
        ("Yes, I ran it", "Yes, I ran it", True),
        ("Checked. I ran it", "I ran it", True),
        # The words were said: what they mean is the model's to read.
        ("I haven't done it", "I haven't done it", True),
        ("Thanks!\n- **Done**: restarted", "Done", True),
        ("Done.", "I have done it", False),
        # The model reads the message redacted and quotes it so.
        ("Changed it on 10.0.4.7 today", f"changed it on {_IP} today", True),
        ("Changed it on 10.0.4.7 today", f"restarted {_IP}", False),
        ("Changed it on 10.0.4.7 today", _IP, False),
        ("10.0.4.7 is patched", f"{_IP} is patched", True),
        ("Set key to a\nb\nc. Restarted", f"set key to {_IP}. Restarted", True),
        ("Not done on 10.0.4.7 yet", f"done on {_IP} yet", False),
        # What a user typed in angle brackets is a word like any other.
        ("Patched <HOST>", "patched <HOST>", True),
        # The marks a quote drops or a message adds.
        ("Done: updated `ExecStart` and reloaded", "Done: updated ExecStart", True),
        ("**Done:** restarted", "Done: restarted", True),
        ("1) Applied the fix", "1) Applied the fix", True),
        ("\u2705 Done: restarted", "Done: restarted", True),
        ("Done.", None, False),
        ("Done.", " ... ", False),
        ("", "Done", False),
        ("Ran it.\n(b) [c] + d*", "(b) [c] + d*", True),
    ],
)
def test_a_quote_is_found_as_a_person_would_find_it(message, quote, held):
    assert holds_quote(message, quote) is held


def test_a_quote_of_the_redacted_message_is_found_in_the_stored_one():
    """The placeholder the redactor writes, not one made up here."""
    placeholder = DataSanitizer()._hashed_placeholder("IP_ADDRESS", "10.0.4.7")
    assert holds_quote("Changed it on 10.0.4.7", f"Changed it on {placeholder}")


@pytest.mark.performance
@pytest.mark.parametrize(
    "opening, unit, quote",
    [
        ("x ", "ab ", f"x {_IP} {_IP} b {_IP} c {_IP} zz"),
        ("", "ab, cd. ", f"{_IP} ab {_IP} ab {_IP} zz"),
        ("", "ab. ", "ab ab ab ab zz"),
        # One gap between two words: a run of marks, and of broken lines.
        ("ab", "?!", "zz"),
        ("ab", "\n ,", "zz"),
    ],
    ids=["one-start", "leading-placeholder", "every-word-a-start", "marks", "lines"],
)
def test_the_search_is_linear_in_the_message(opening, unit, quote):
    """No match, so the whole message is read. Several placeholders in one
    quote took a backtracking pattern seconds on a 900-character message."""
    assert not holds_quote(opening + unit * 100, quote)
    assert_linear_growth(
        lambda message: holds_quote(message, quote),
        lambda n: opening + unit * n,
        small=1_000,
        label="holds_quote over a message that never matches",
    )


@pytest.mark.parametrize("quote, at, told", [(None, 6, True), (_DONE, 5, False)])
async def test_a_refused_fixs_report_is_recorded_where_it_was_made(quote, at, told):
    """A downgraded fix is not registered; its report goes on record once, so
    the model is told when its declaration did not date it."""
    case = _downgraded_case()
    action = _diagnostic(case)
    case.current_turn = 6
    user_said(case, 5, _DONE)

    metadata = await _apply(
        case,
        milestones=MilestoneUpdates(
            solution_accepted=True,
            accepted_action_ref=action.action_id,
            accepted_fix_reported_in=_PREVIOUS,
            accepted_fix_report_quote=quote,
        ),
    )

    assert action.reported_done_in_turn == at
    notices = "\n".join(narrated(case, metadata))
    assert (f"{_IGNORED}: accepted_fix_report_quote" in notices) is told
    assert ("the report is recorded at turn 6." in notices) is told


async def test_an_unknown_ref_beside_another_report_says_nothing_of_it():
    """The line speaks of the report this acceptance put on record."""
    case = _downgraded_case()
    case.current_turn = 6
    _diagnostic(case).reported_done_in_turn = 6
    user_said(case, 5, _DONE)

    metadata = await _apply(
        case,
        milestones=MilestoneUpdates(
            solution_accepted=True,
            accepted_action_ref="act_000000000000",
            accepted_fix_reported_in=_PREVIOUS,
        ),
    )

    assert "the report is recorded" not in "\n".join(narrated(case, metadata))
