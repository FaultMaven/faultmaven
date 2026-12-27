"""Tests for scripts/check_env_example_sync.py.

The script enforces that .env.example documented defaults stay in sync with the
settings.py Field defaults AND each provider's model spec default_model.
These tests cover the parser, normalize(), the in-sync invariant on the real
files, and that drift / unknown vars are actually caught.
"""

import ast
import enum
import importlib.util
from pathlib import Path

import pytest
from pydantic_settings import BaseSettings

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "check_env_example_sync.py"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("check_env_example_sync", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_real_env_example_is_in_sync(mod, shipped_data_defaults):
    """The committed .env.example must match settings.py + the model spec (the CI guard).

    Against the SHIPPED defaults: the test session moves every ``./data`` one
    under its own data root (#1772).
    """
    errors, checked, reg_checked, _skipped = mod.run_checks()
    assert errors == [], errors
    assert checked > 0
    assert reg_checked > 0  # model spec leg actually ran


def test_normalize(mod):
    class Color(enum.Enum):
        RED = "red"

    assert mod.normalize(Color.RED) == "red"
    assert mod.normalize(True) == "true"
    assert mod.normalize(False) == "false"
    assert mod.normalize(8090) == "8090"


def test_parse_only_commented_lines_and_strips_inline(mod, tmp_path):
    p = tmp_path / ".env.example"
    p.write_text("# LOG_LEVEL=INFO   # inline note\nACTIVE_VAR=1\n# PORT=8090\n")
    parsed = {key: val for _ln, key, val in mod.parse_env_example(p)}
    # active (uncommented) lines are user overrides → not captured;
    # inline comment is stripped from the commented default.
    assert parsed == {"LOG_LEVEL": "INFO", "PORT": "8090"}


def test_detects_value_drift(mod, tmp_path):
    p = tmp_path / ".env.example"
    p.write_text("# LOG_LEVEL=DEBUG\n")  # settings default is INFO
    errors, *_ = mod.run_checks(p)
    assert any("LOG_LEVEL" in e for e in errors), errors


def test_flags_unknown_variable(mod, tmp_path):
    p = tmp_path / ".env.example"
    p.write_text("# NOT_A_REAL_SETTING=x\n")
    errors, *_ = mod.run_checks(p)
    assert any("NOT_A_REAL_SETTING" in e for e in errors), errors


def test_allowlisted_var_not_flagged(mod, tmp_path):
    p = tmp_path / ".env.example"
    p.write_text("# FM_IMAGE_TAG=latest\n")  # compose-only, allow-listed
    errors, *_ = mod.run_checks(p)
    assert not any("FM_IMAGE_TAG" in e for e in errors), errors


def test_the_chat_block_shows_every_spec_default(mod, tmp_path):
    """Every provider's spec default is shown, as the spec has it (#3435)."""
    from faultmaven.config.llm_model_spec import load_model_spec

    shown = [
        f"{name} {p.default_model}"
        for name, p in load_model_spec().providers.items()
        if p.default_model
    ]
    p = tmp_path / ".env.example"
    p.write_text(
        "# Unset = the chat provider's default model:\n#   " + ", ".join(shown) + "\n"
    )
    errors, _checked, defaults_shown, _ = mod.run_checks(p)
    assert errors == [] and defaults_shown == len(shown)

    drifted = [shown[0].rsplit(" ", 1)[0] + " some-older-model"] + shown[1:]
    p.write_text("#   " + ", ".join(drifted) + "\n")
    errors, *_ = mod.run_checks(p)
    assert [e for e in errors if "spec default" in e] == [
        f"the CHAT model block does not show {shown[0].split()[0]}'s spec default "
        f"{shown[0].split(' ', 1)[1]!r} as '{shown[0]}'"
    ]


def test_the_documents_name_only_settings(mod):
    """The committed documents pass, with the two excepted files still needing it."""
    errors, names_seen = mod.check_documents()
    assert errors == [], errors
    assert names_seen > 0


@pytest.mark.parametrize(
    "text",
    [
        "```bash\nLOG_LEVEL=INFO\nexport DEAD_SETTING=1\n```\n",
        "> ```env\n> DEAD_SETTING=1\n> ```\n",
        "```yaml\nenvironment:\n  DEAD_SETTING: 1\n```\n",
        "| Variable | Default |\n|---|---|\n| `LOG_LEVEL` | x |\n| `DEAD_SETTING` | 1 |\n",
    ],
    ids=["sample", "quoted-sample", "yaml", "table"],
)
def test_a_dead_setting_in_a_document_fails(mod, tmp_path, text):
    (tmp_path / "page.md").write_text(text)
    errors, _ = mod.check_documents(tmp_path, excepted=())
    assert len(errors) == 1 and "DEAD_SETTING is not a setting" in errors[0], errors


@pytest.mark.parametrize(
    "text",
    [
        "`DEAD_SETTING=1` in prose\n",
        "| Status | Meaning |\n|---|---|\n| `DEAD_SETTING` | x |\n",
        "| Setting | Why |\n|---|---|\n| `LOG_LEVEL` | not `DEAD_SETTING` |\n",
    ],
    ids=["prose", "other-table", "second-column"],
)
def test_other_text_is_not_checked(mod, tmp_path, text):
    (tmp_path / "page.md").write_text(text)
    assert mod.check_documents(tmp_path, excepted=())[0] == []


def test_an_exception_that_is_no_longer_needed_fails(mod, tmp_path):
    page = tmp_path / "page.md"
    page.write_text("```bash\nDEAD_SETTING=1\n```\n")
    assert mod.check_documents(tmp_path, excepted=("page.md",))[0] == []
    page.write_text("```bash\nLOG_LEVEL=INFO\n```\n")
    errors, _ = mod.check_documents(tmp_path, excepted=("page.md",))
    assert len(errors) == 1 and "EXCEPTED_DOCUMENTS" in errors[0], errors


def test_a_field_nothing_reads_fails(mod, monkeypatch, shipped_data_defaults):
    """Beside it, the committed fields pass, the role fields read by a built
    name (``classifier_model``) among them."""
    assert mod.unread_fields() == []

    class PlantedSettings(BaseSettings):
        planted_unread_knob: int = 1  # named nowhere else
        allowed_mime_types: list = []  # another class's own attribute
        request_timeout: int = 1  # read

    monkeypatch.setattr(
        mod.settings_module, "PlantedSettings", PlantedSettings, raising=False
    )
    assert mod.unread_fields() == [
        "PlantedSettings.planted_unread_knob",
        "PlantedSettings.allowed_mime_types",
    ]
    assert mod.main() == 1


def test_a_validator_does_not_read_its_field(mod):
    names: set = set()
    validator = ast.parse('@field_validator("knob")\ndef check(cls, v): ...')
    mod._collect_reads(validator, True, names, set())
    assert "knob" not in names


def test_main_fails_on_a_document_problem(mod, monkeypatch, shipped_data_defaults):
    monkeypatch.setattr(mod, "unread_fields", lambda: [])  # its own test above
    assert mod.main() == 0
    monkeypatch.setattr(mod, "check_documents", lambda: (["page.md:1: dead"], 1))
    assert mod.main() == 1
