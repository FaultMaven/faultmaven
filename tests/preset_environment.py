"""What building the settings writes to ``os.environ``, and undoing it.

Building the settings applies a preset (``ensure_preset_applied``), which writes
each of its defaults that is unset into ``os.environ``: ``CONFIG_PRESET``,
``CHAT_PROVIDER=local``, ``CHAT_MODEL=llama2``, ``LOCAL_LLM_URL``, ... A model
belongs to a role, not to a provider (#3436), so one left behind is sent to a
later test's provider: a later ``CHAT_PROVIDER=openai`` sent ``llama2``.

``journal`` wraps the two functions that write, so each write is recorded, and
``undo`` removes each one whose value is still the one the preset wrote. The
root conftest calls ``undo`` after every test. Only the preset's own writes are
undone: a value a test or fixture set, at any scope, is left alone, except one
set to the very value the preset had written there. So is a value the
environment held when the journal began, though a test that hid it let the
preset write it again: collection's own settings build leaves the ``local``
preset's ``CONFIG_PRESET`` and others, and CI sets ``PROTECTION_ENABLED=false``,
the preset's own value. Removing those would make a later test depend on which
files its worker ran first.

What this does not do, because no test needs it and values carry no identity
to tell a set from a restore:

* A value set on purpose, in the same test, to the very value a preset wrote
  there is removed with the write, whether set before it (then hidden, and
  put back) or after. A wider fixture that saved a preset's write made earlier
  in the same test, and puts it back at its own teardown, leaves it set.
* A wider fixture's build lasts until the end of the test in which the write
  happened, not until the fixture's teardown. Under ``local`` the values
  written are what ``os.environ``'s direct readers (``main.py``,
  ``job_runners.py``, ``composition.py``) assume when unset; a wider fixture
  that builds under another preset sets those itself.
* A write equal to the value the session began with stays, even inside a
  scope whose fixture removed that variable.
"""

import os

_writes = []
_baseline = None


def names():
    """Every preset default, ``CONFIG_PRESET`` and every role's pair."""
    from faultmaven.config.presets import PRESETS
    from faultmaven.config.settings import LLM_ROLES

    roles = {
        f"{role}_{half}".upper() for role in LLM_ROLES for half in ("provider", "model")
    }
    return roles | {"CONFIG_PRESET"}.union(*(p.defaults for p in PRESETS.values()))


def journal():
    """Record every variable the preset functions add to ``os.environ``. The
    settings build imports ``ensure_preset_applied`` at call time, and it calls
    ``apply_preset_defaults`` through the module, so both see the wrappers."""
    global _baseline
    from faultmaven.config import presets

    if _baseline is None:  # a session run in-process inside a test keeps the outer one
        _baseline = dict(os.environ)
    for attribute in ("ensure_preset_applied", "apply_preset_defaults"):
        original = getattr(presets, attribute)
        if getattr(original, "journaled", False):
            continue

        def journaled(*args, _original=original, **kwargs):
            before = set(os.environ)
            try:
                return _original(*args, **kwargs)
            finally:
                _writes.extend((n, os.environ[n]) for n in set(os.environ) - before)

        journaled.journaled = True
        setattr(presets, attribute, journaled)


def undo():
    """Remove each recorded write whose value is still the one written, unless
    the environment held that value when the journal began."""
    while _writes:
        name, value = _writes.pop()
        if os.environ.get(name) == value != _baseline.get(name):
            del os.environ[name]
