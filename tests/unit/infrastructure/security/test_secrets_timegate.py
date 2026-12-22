"""The time gate's reading: which 1 MB classes its control is judged on."""

import pathlib

import pytest

from tests.eval.redaction_acceptance import floors, large, timegate

pytestmark = pytest.mark.unit

_SLOW = floors.TIME_ONE_MB_SECONDS + 1


def _judge(seconds: dict[str, float], classes=None) -> dict:
    big = [{"id": f"L-{c}", "class": c, "kb": 1024, "s": s} for c, s in seconds.items()]
    return timegate._judged("e", [0.1], [("a", 1.0)], big, [], classes)


def test_the_classes_are_read_from_the_file_s_own_list():
    source = pathlib.Path(large.__file__).read_text()
    assert timegate.classes_in(source) == set(large.GENERATORS)
    with pytest.raises(ValueError):
        timegate.classes_in("OTHER = {'a': 1}")


def test_the_control_is_not_judged_on_a_class_added_after_it():
    seconds = {"old": 0.5, "new": _SLOW}
    assert _judge(seconds, frozenset(("old",)))["pass"]["one_mb"]
    # The box's speed still shows in a class it was judged on.
    assert not _judge({"old": _SLOW}, frozenset(("old",)))["pass"]["one_mb"]


def test_the_engine_is_judged_on_every_class():
    assert not _judge({"old": 0.5, "new": _SLOW})["pass"]["one_mb"]
