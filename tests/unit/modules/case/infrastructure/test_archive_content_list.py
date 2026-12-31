"""Every table that names a case, every column of one, and every field of its
JSON is classified as content of an archive or left out of it (#3576).

A failure here asks one question of what was added: is it part of the case, or
does it say who owns, drives or can read it, or is it the software's own? Answer
it in ``content_list.py``. For a new JSON key also: can it hold an account id, a
name or an address? If so its path is left out. Then add the key to
``archived_json_fields.txt``, or the column to ``_NO_FIXED_KEYS``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import get_args

from pydantic import BaseModel
from sqlalchemy.dialects import postgresql

from faultmaven.core.investigation.cause_assurance import ENGINE_EVIDENCE_AUTHOR
from faultmaven.core.preprocessing.evidence_metadata import EvidenceMetadata
from faultmaven.infrastructure.persistence.models import Base
from faultmaven.modules.case.contracts import Case
from faultmaven.modules.case.domain.owned_models.report import RunbookMetadata
from faultmaven.modules.case.infrastructure.archiving.content_list import CASE_CONTENT
from faultmaven.modules.case.infrastructure.postgresql_hybrid_case_repository import (
    rows as postgresql_rows,
)
from faultmaven.modules.case.infrastructure.sqlite_case_repository import (
    rows as sqlite_rows,
)
from tests.integration.modules.case.case_roundtrip_guard import roundtrip_fixtures

_MODELS = Base.metadata.tables
_CONTENT = CASE_CONTENT["tables"]

#: JSON columns with no fixed keys: lists of the case's own ids, turns and
#: texts, and objects that are always empty or that no one model describes.
_NO_FIXED_KEYS = {
    "case_actions.metadata",
    "case_messages.metadata",
    "causal_nodes.metadata",
    "evidence_needs.motivating_hypothesis_ids",
    "evidence_needs.surfaced_turns",
    "hypotheses.metadata",
    "hypotheses.path",
    "solutions.commands",
    "solutions.implementation_steps",
    "solutions.metadata",
    "solutions.risks",
    "uploaded_files.metadata",
}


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


def _fields(annotation) -> Iterator[str]:
    """``Model: its fields``, for each model in ``annotation`` and below it."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield f"{annotation.__name__}: {' '.join(sorted(annotation.model_fields))}"
        for field in annotation.model_fields.values():
            yield from _fields(field.annotation)
    for argument in get_args(annotation):
        yield from _fields(argument)


def test_every_key_of_the_json_columns_is_classified():
    """The keys of ``cases.metadata`` as both repositories write them, and the
    fields of every model in it and in the other JSON columns."""
    case, *_ = roundtrip_fixtures("ent", "org", "creator", "driver")
    written = [
        set(json.loads(rows._case_record_params(case, case.created_at)["metadata"]))
        for rows in (postgresql_rows, sqlite_rows)
    ]
    assert written[0] == written[1]

    columns = {
        f"{name}.{column}": Case.model_fields[column].annotation
        for name, entry in _CONTENT.items()
        for column, kind in entry["columns"].items()
        if kind == "json" and name == "cases" and column != "metadata"
    }
    columns["cases.metadata"] = tuple[
        *(Case.model_fields[key].annotation for key in sorted(written[0]))
    ]
    columns["evidence.metadata"] = EvidenceMetadata
    columns["reports.metadata"] = RunbookMetadata
    assert _NO_FIXED_KEYS.isdisjoint(columns)
    assert _NO_FIXED_KEYS | set(columns) == {
        f"{name}.{column}"
        for name, entry in _CONTENT.items()
        for column, kind in entry["columns"].items()
        if kind == "json"
    }

    found = {f"cases.metadata: {' '.join(sorted(written[0]))}"}
    for annotation in columns.values():
        found |= set(_fields(annotation))
    pinned = Path(__file__).with_name("archived_json_fields.txt")
    assert found ^ set(pinned.read_text().splitlines()) == set()
