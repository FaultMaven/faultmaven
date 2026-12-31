"""Every table that names a case, and every column of one, is classified as
content of an archive or left out of it (#3576). The keys inside its JSON:
``tests/integration/test_archive_json_keys_3576.py``.

A failure here asks one question of what was added: is it part of the case, or
does it say who owns, drives or can read it, or is it the software's own? Answer
it in ``content_list.py``.
"""

from __future__ import annotations

import json
import re

from sqlalchemy.dialects import postgresql

from faultmaven.core.investigation.cause_assurance import ENGINE_EVIDENCE_AUTHOR
from faultmaven.infrastructure.persistence.models import Base
from faultmaven.modules.case.infrastructure.archiving.content_list import CASE_CONTENT

_MODELS = Base.metadata.tables
_CONTENT = CASE_CONTENT["tables"]

#: Text columns that our one writer fills with JSON. The keys test fails on one
#: that is listed as text.
_JSON_AS_TEXT = {("cases", "disposition_eligibility")}


def _names_a_case() -> set[str]:
    """By a foreign key to ``cases`` or to a table that has one, by a column's
    name, and ``resource_shares``, which names a case in ``resource_id``."""
    found = {"cases", "resource_shares"}
    while True:
        more = {
            name
            for name, table in _MODELS.items()
            if any("case_id" in c.name for c in table.columns)
            or any(
                key.column.table.name in found and key.ondelete == "CASCADE"
                for key in table.foreign_keys
            )
        }
        if more <= found:
            return found
        found |= more


def test_every_table_that_names_a_case_is_classified():
    assert _names_a_case() == {*_CONTENT, *CASE_CONTENT["left_out_tables"]}


def test_every_column_of_a_content_table_is_classified():
    kinds = {
        "TEXT": "text",
        "VARCHAR": "text",
        "INTEGER": "integer",
        "BIGINT": "integer",
        "BOOLEAN": "boolean",
        "FLOAT": "float",
        "NUMERIC": "decimal",
        "TIMESTAMP": "time",
        "JSONB": "json",
        "JSON": "json",
    }
    for name, entry in _CONTENT.items():
        table, stored = _MODELS[name], {}
        for c in table.columns:
            spelled = c.type.compile(postgresql.dialect())
            kind = kinds[re.split(r"\W", spelled)[0]]
            kind = "json" if (name, c.name) in _JSON_AS_TEXT else kind
            stored[c.name] = "tags" if spelled.endswith("[]") else kind
        assert stored.keys() == entry["columns"].keys() | entry["left_out"].keys(), name
        assert entry["columns"].items() <= stored.items(), name
        assert entry["sort"] == [c.name for c in table.primary_key], name
        accounts = {
            c.name
            for c in table.columns
            if c.name.endswith("_by")
            or any(key.column.table.name == "users" for key in c.foreign_keys)
        }
        assert all(entry["left_out"].get(c) == "account" for c in accounts), name


def test_the_list_is_plain_data_whose_reasons_and_names_exist():
    assert json.loads(json.dumps(CASE_CONTENT)) == CASE_CONTENT
    for name, entry in _CONTENT.items():
        left_out = {**entry["left_out"]}
        for column, paths in entry.get("left_out_paths", {}).items():
            assert entry["columns"][column] == "json", name
            assert not any(path.endswith("[]") for path in paths), name
            left_out |= paths
        assert set(left_out.values()) <= set(CASE_CONTENT["reasons"]), name
    defaults = {
        _MODELS[name].c[column].server_default.arg
        for name, entry in _CONTENT.items()
        for column, reason in entry["left_out"].items()
        if reason == "account" and _MODELS[name].c[column].server_default is not None
    }
    assert {ENGINE_EVIDENCE_AUTHOR, *defaults} <= set(CASE_CONTENT["not_accounts"])
