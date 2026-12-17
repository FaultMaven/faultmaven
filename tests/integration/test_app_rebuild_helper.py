"""``rebuild_app`` must hand back a new app without publishing it (fm#990).

The OAuth modules in this package rebuild ``faultmaven.main`` to get an app built
while ``OAUTH_ENABLED`` is set. Doing that used to leave the rebuilt module
published, and because pytest imports every test module during collection, every
module collected afterwards silently received that app instead of the one the
earlier modules were holding — two applications in one process, differing in
their middleware stack.

The regression is invisible from the outside: both objects serve requests. So it
is asserted here on the two pieces of process-wide state a rebuild touches, and
on the rebuild actually having happened — a helper that quietly returned the
existing app would satisfy the restore assertions while doing nothing.
"""

import os
import pathlib
import sys

import pytest

from tests.integration._app_rebuild import rebuild_app

pytest_plugins = ["pytester"]

pytestmark = [pytest.mark.integration]

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_rebuild_returns_a_new_app_without_publishing_it():
    # Establish the baseline rather than assume one. ``rebuild_app`` restores
    # "nothing was published" faithfully when that is what it found, so a test
    # that read ``sys.modules`` directly would raise ``KeyError`` in any run
    # where the OAuth modules were collected before this file.
    import faultmaven.main  # noqa: F401

    published_module = sys.modules["faultmaven.main"]
    published_app = published_module.app

    rebuilt = rebuild_app()

    # It really rebuilt: otherwise the restore assertions below are vacuous.
    assert rebuilt is not published_app

    # ``sys.modules`` — what ``from faultmaven.main import app`` resolves through.
    assert sys.modules["faultmaven.main"] is published_module
    assert sys.modules["faultmaven.main"].app is published_app

    # The parent package attribute — what ``faultmaven.main.app`` resolves
    # through. Importing an already-published module does not re-bind this, so
    # restoring only ``sys.modules`` would leave the two spellings disagreeing.
    import faultmaven

    assert faultmaven.main is published_module
    assert faultmaven.main.app is published_app


def test_rebuild_under_an_environment_builds_with_it_and_puts_it_back(monkeypatch):
    """The OAuth modules set ``OAUTH_ENABLED`` at import and never put it back,
    so every test collected with them ran with it (#2291). ``rebuild_app_under``
    builds with the environment it is given, on settings read from it, and
    leaves the process's own environment and settings after."""
    from faultmaven.config.settings import get_settings, reset_settings
    from tests.integration import _app_rebuild

    monkeypatch.delenv("OAUTH_ENABLED", raising=False)
    reset_settings()
    assert get_settings().auth.oauth_enabled is False  # cached, without it
    seen = {}

    def build():
        seen["environment"] = os.environ.get("OAUTH_ENABLED")
        seen["settings"] = get_settings().auth.oauth_enabled
        return "the app"

    monkeypatch.setattr(_app_rebuild, "rebuild_app", build)

    assert _app_rebuild.rebuild_app_under({"OAUTH_ENABLED": "true"}) == "the app"
    assert seen == {"environment": "true", "settings": True}
    assert "OAUTH_ENABLED" not in os.environ
    assert get_settings().auth.oauth_enabled is False


def test_a_rebuild_leaves_the_presets_variables_as_it_found_them(monkeypatch):
    """Building the app applies a preset, which writes its defaults into
    ``os.environ``: with no provider configured, ``CHAT_PROVIDER=local`` and
    ``CHAT_MODEL=llama2``. A rebuild left them for every later test on its
    worker, and a later ``CHAT_PROVIDER=openai`` test resolved ``llama2``. The
    rebuild now puts them back."""
    from tests import preset_environment
    from tests.integration._app_rebuild import rebuild_app_under

    for name in ("CHAT_PROVIDER", "CHAT_MODEL"):
        monkeypatch.setenv(name, "")  # recorded, so the delete is undone
        monkeypatch.delenv(name)
    names = preset_environment.names()
    before = {name: os.environ.get(name) for name in names}

    rebuild_app_under({"SKIP_SERVICE_CHECKS": "true", "CONFIG_PRESET": "local"})

    assert {name: os.environ.get(name) for name in names} == before


_SNAPSHOT = """
NAMES = ("CHAT_PROVIDER", "CHAT_MODEL", "LOCAL_LLM_URL", "DEPLOYMENT_MODE", "SANITIZE_PII")
BEFORE = {}
"""

_FIRST = """
import os

import snapshot


def test_records_the_environment():
    snapshot.BEFORE.update({name: os.environ.get(name) for name in snapshot.NAMES})
    assert snapshot.BEFORE["CHAT_MODEL"] is None  # so a leftover would show
    assert snapshot.BEFORE["SANITIZE_PII"] == "false"  # the child's baseline
"""

_BUILD = """
import os

from faultmaven.config.settings import get_settings, reset_settings


def build_under_the_local_preset():
    # Set on purpose, so left in place: the names checked are what it writes.
    os.environ["CONFIG_PRESET"] = "local"
    reset_settings()
    get_settings()
    reset_settings()
    assert os.environ["CHAT_MODEL"] == "llama2"  # the preset wrote it
"""

_MODULE_BUILD = """
import pytest

from build import build_under_the_local_preset


@pytest.fixture(scope="module", autouse=True)
def settings_built_once():
    build_under_the_local_preset()


def test_runs_after_a_module_scoped_build():
    pass
"""

_BUILD_THEN_MONKEYPATCH = """
import os

import snapshot
from build import build_under_the_local_preset


# In a class, so that only the per-test restore runs between its two tests.
class TestOneAfterTheOther:
    def test_sets_a_written_variable_after_the_build(self, monkeypatch):
        build_under_the_local_preset()
        monkeypatch.setenv("CHAT_MODEL", "chosen-by-the-test")

    def test_the_next_test_finds_none_of_it(self):
        assert {name: os.environ.get(name) for name in snapshot.NAMES} == snapshot.BEFORE
"""

_BUILD_AFTER_UNDO = """
import os

import snapshot
from build import build_under_the_local_preset


class TestOneAfterTheOther:
    def test_builds_after_undoing_its_monkeypatch(self, monkeypatch):
        monkeypatch.setenv("FM_TEST_PROBE", "set")
        monkeypatch.undo()
        build_under_the_local_preset()

    def test_the_next_test_finds_none_of_it(self):
        assert {name: os.environ.get(name) for name in snapshot.NAMES} == snapshot.BEFORE
"""

_CLASS_BUILD = """
import os

import pytest

import snapshot
from build import build_under_the_local_preset


class TestBuildsOnce:
    @pytest.fixture(scope="class", autouse=True)
    def settings_built_once(self):
        build_under_the_local_preset()

    def test_runs_after_a_class_scoped_build(self):
        pass


def test_the_next_test_in_its_module_finds_none_of_it():
    assert {name: os.environ.get(name) for name in snapshot.NAMES} == snapshot.BEFORE
"""

_SET_ON_PURPOSE_PARTWAY = """
import os

import pytest

from build import build_under_the_local_preset


@pytest.fixture(scope="module")
def cloud_mode():
    os.environ["DEPLOYMENT_MODE"] = "cloud"
    yield
    del os.environ["DEPLOYMENT_MODE"]


class TestFirstAsksPartway:
    def test_builds_without_it(self):
        build_under_the_local_preset()

    def test_sets_it_up(self, cloud_mode):
        assert os.environ["DEPLOYMENT_MODE"] == "cloud"


def test_after_the_class_still_has_it(cloud_mode):
    assert os.environ["DEPLOYMENT_MODE"] == "cloud"
"""

_HIDES_A_BASELINE_VALUE = """
import os
from unittest.mock import patch

from build import build_under_the_local_preset


def test_builds_with_the_environment_hidden():
    # The preset writes SANITIZE_PII=false, the value the session began with.
    with patch.dict(os.environ, clear=True):
        build_under_the_local_preset()
        assert os.environ["SANITIZE_PII"] == "false"
"""

_LAST = """
import os

import snapshot


def test_finds_the_environment_it_started_with():
    assert {name: os.environ.get(name) for name in snapshot.NAMES} == snapshot.BEFORE
"""


@pytest.mark.parametrize(
    ("writer", "passed"),
    [
        (_MODULE_BUILD, 3),
        (_CLASS_BUILD, 4),
        (_BUILD_THEN_MONKEYPATCH, 4),
        (_BUILD_AFTER_UNDO, 4),
        (_SET_ON_PURPOSE_PARTWAY, 5),
        (_HIDES_A_BASELINE_VALUE, 3),
    ],
    ids=[
        "a module-scoped build",
        "a class-scoped build",
        "a build, then monkeypatch",
        "a build after monkeypatch.undo()",
        "a module fixture set up partway through a class",
        "a preset value the session began with, hidden and written again",
    ],
)
def test_no_preset_write_outlives_its_scope(pytester, monkeypatch, writer, passed):
    """What a preset writes is undone after the test that made the build,
    whichever way it was made: in a module- or class-scoped fixture, which
    runs before any per-test snapshot; before a ``monkeypatch.setenv`` of a
    written name, whose undo puts the preset's value back; or after the test's
    own ``monkeypatch.undo()``. A value a module fixture sets on purpose, first
    set up partway through a class, stays for the module, and so does one the
    session began with that equals the preset's (``SANITIZE_PII=false``, as CI
    sets it), though a test hid it and the preset wrote it again. Run in a child
    process with the root conftest loaded, since a test cannot watch its own
    teardown."""
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(filter(None, [str(REPO_ROOT), os.environ.get("PYTHONPATH")])),
    )
    monkeypatch.setenv("SANITIZE_PII", "false")  # the child's baseline
    pytester.makepyfile(
        snapshot=_SNAPSHOT,
        build=_BUILD,
        test_a_first=_FIRST,
        test_b_writer=writer,
        test_c_last=_LAST,
    )

    result = pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", "-p", "tests.conftest", timeout=600
    )

    result.assert_outcomes(passed=passed)


_OPTED_IN = """
import os

import pytest

OAUTH_ENVIRONMENT = {"FM_TEST_OAUTH_PROBE": "set"}
pytestmark = pytest.mark.usefixtures("oauth_environment")


def test_runs_under_its_environment():
    assert os.environ["FM_TEST_OAUTH_PROBE"] == "set"
"""

_AFTER = """
import os


def test_a_later_module_does_not_see_it():
    assert "FM_TEST_OAUTH_PROBE" not in os.environ
"""


def test_the_oauth_environment_is_the_modules_alone(pytester, monkeypatch):
    """``oauth_environment`` sets a module's ``OAUTH_ENVIRONMENT`` for that
    module's tests and puts it back after them (#2291): a module collected and
    run after it sees none of it. Run in a child process with the fixture's
    conftest loaded, the way ``test_a_warning_fails_the_run.py`` runs suites."""
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(filter(None, [str(REPO_ROOT), os.environ.get("PYTHONPATH")])),
    )
    monkeypatch.delenv("FM_TEST_OAUTH_PROBE", raising=False)
    pytester.makepyfile(test_a_opted_in=_OPTED_IN, test_b_after=_AFTER)

    result = pytester.runpytest_subprocess(
        "-p",
        "no:cacheprovider",
        "-p",
        "tests.conftest",
        "-p",
        "tests.integration.modules.auth.conftest",
        timeout=600,
    )

    result.assert_outcomes(passed=2)
