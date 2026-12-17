"""The environment variables building the settings can write.

``ensure_preset_applied`` writes the chosen preset's defaults into
``os.environ`` (``CONFIG_PRESET``, ``CHAT_PROVIDER=local``, ``CHAT_MODEL=llama2``,
``LOCAL_LLM_URL``, ...), and a role's ``<ROLE>_PROVIDER`` / ``<ROLE>_MODEL`` pair
is read from there. A test that builds the settings leaves them for the next
one unless someone puts them back: ``tests/conftest.py`` per test and per
module, ``tests/integration/_app_rebuild.py`` per rebuild.
"""


def names():
    """Every preset default, ``CONFIG_PRESET`` and every role's pair."""
    from faultmaven.config.presets import PRESETS
    from faultmaven.config.settings import LLM_ROLES

    roles = {
        f"{role}_{half}".upper() for role in LLM_ROLES for half in ("provider", "model")
    }
    return roles | {"CONFIG_PRESET"}.union(*(p.defaults for p in PRESETS.values()))
