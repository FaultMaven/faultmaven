"""Stage B2's acceptance gate (plan 7 §7): the key rule and the value rule
judged on unit rows, apart from any reader.

- ``rows/units.jsonl``: (key, value, verdict) cut from the committed
  non-blind text rows (``units.py``); the file must equal the cut, so a
  relabelled row moves its unit;
- ``rows/rules.jsonl``: key and value rows labelled by truth (the 106 keys
  main's procedures disagree on, the parity keys, a leak row beside each
  exemption); a key's label is a blind labeller's unless a ruling's reason
  overrides it (``units.py``). A row the rules get wrong is tagged with its
  named limit or cost.

Every untagged row passes; every tagged row still fails (else its tag is
stale) and names why. Every entry of every closed list and every exemption
form is load-bearing: removing it fails a row. A pass here discharges no
text row: the readers that call these rules (B3-B5) are gated on the text
rows.
"""

from __future__ import annotations

import functools
import re

import pytest

from faultmaven.infrastructure.security.secrets import keys, values
from tests.eval.redaction_acceptance import rowset, units

pytestmark = pytest.mark.unit


@functools.cache
def _units() -> tuple[dict, ...]:
    return tuple(units.read())


@functools.cache
def _rules() -> tuple[dict, ...]:
    return tuple(units.read(units.RULES))


def _failing() -> list[str]:
    return units.failures(_units(), _rules())


def test_the_unit_file_is_the_cut_of_the_rows():
    assert list(_units()) == units.cut()


def test_no_unit_comes_from_the_blind_tier():
    blind = {r.id for r in rowset.load() if r.tier == "blind"}
    assert blind and not {u["row"] for u in _units()} & blind


def test_the_exposed_blind_rows_are_blind_rows():
    path = rowset.ROWS_DIR / "blind_exposed.txt"
    ids = [x for x in path.read_text().split("\n") if x and not x.startswith("#")]
    blind = {r.id for r in rowset.load() if r.tier == "blind"}
    assert ids and set(ids) <= blind


def test_every_untagged_row_passes():
    assert len(_units()) == 321 and len(_rules()) == 791
    assert _failing() == []


def test_every_tagged_rule_row_still_fails_and_names_why():
    # A unit inherits its text row's tag, which may name a reader's limit
    # (B1's F7: a title mark inside a key); a rule row's tag is the rules'.
    for row in _rules():
        if row["tag"]:
            assert units.wrong(row) and row["why"], row


def test_every_rule_row_is_well_formed():
    seen = set()
    for r in _rules():
        assert r["kind"] in ("key", "value") and r["why"], r
        if r["kind"] == "key":
            assert r["type"] is None or r["type"] in keys_types(), r
            k = (r["key"], r["query"])
        else:
            assert isinstance(r["secret"], bool), r
            k = (r["key"], r["value"], r["sql"])
        assert k not in seen, r
        seen.add(k)


def keys_types() -> set[str]:
    from faultmaven.infrastructure.security.secrets import marks

    return set(marks.TYPES)


# ------------------------------------------------------------------ knock-outs
_SETS = (
    "WORDS",
    "WEAK",
    "PAIRS",
    "GLUED_PAIRS",
    "DESCRIPTORS",
    "PASSWORD_DESCRIPTORS",
    "NOT_BEFORE",
    "NGINX_UPSTREAMS",
    "VARIABLES",
    "QUERY",
    "PATH_GUARDED",
    "COUNTED",
    "QUALIFIERS",
)


def _entries():
    for name in _SETS:
        for entry in sorted(getattr(keys, name), key=repr):
            yield name, entry


@pytest.mark.parametrize("name,entry", list(_entries()), ids=repr)
def test_every_key_list_entry_is_load_bearing(name, entry, monkeypatch):
    whole = getattr(keys, name)
    if isinstance(whole, dict):
        less = {k: v for k, v in whole.items() if k != entry}
    else:
        less = frozenset(x for x in whole if x != entry)
    monkeypatch.setattr(keys, name, less)
    keys.rebuild()
    assert _failing(), f"{name} {entry!r} decides no row"


def test_the_vault_secret_id_is_load_bearing(monkeypatch):
    monkeypatch.setattr(keys, "SECRET_ID", ("no", "such"))
    keys.rebuild()
    assert _failing()


@pytest.fixture(autouse=True)
def _lookups_follow_the_lists():
    """A knock-out changes a list: the derived lookups and the verdict cache
    are rebuilt after every test, once the list is restored."""
    yield
    keys.rebuild()


_FORMS = (
    ("MARK_LIKE_FORMS", "MARK_LIKE"),
    ("REFERENCE_FORMS", "REFERENCE"),
    ("SQL_BIND_FORMS", "SQL_BIND"),
)


@pytest.mark.parametrize(
    "forms,compiled,form",
    [(f, c, k) for f, c in _FORMS for k in getattr(values, f)],
)
def test_every_value_form_is_load_bearing(forms, compiled, form, monkeypatch):
    rest = (v for k, v in getattr(values, forms).items() if k != form)
    monkeypatch.setattr(values, compiled, values._one(rest))
    assert _failing(), f"{forms} {form!r} decides no row"


@pytest.mark.parametrize("literal", values.LITERALS)
def test_every_literal_is_load_bearing(literal, monkeypatch):
    rest = "|".join(re.escape(x) for x in values.LITERALS if x != literal)
    monkeypatch.setattr(values, "LITERAL", re.compile(rest, re.IGNORECASE))
    assert _failing()


@pytest.mark.parametrize("name", ["EMPTY", "PATH_START"])
def test_the_empty_and_path_rules_are_load_bearing(name, monkeypatch):
    monkeypatch.setattr(values, name, re.compile(r"(?!)"))
    assert _failing()


def test_whole_value_quotes_are_load_bearing(monkeypatch):
    monkeypatch.setattr(values, "QUOTES", ())
    assert _failing()


@pytest.mark.parametrize("quote", values.QUOTES)
def test_each_quote_is_load_bearing(quote, monkeypatch):
    monkeypatch.setattr(values, "QUOTES", tuple(q for q in values.QUOTES if q != quote))
    assert _failing()
