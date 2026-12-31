"""The readable text of an archive, made from the bytes of its content alone.

It is for a person who reads it years from now. Only the archive's own headings
and labels start a line. Everything else, whoever wrote it, is indented by four
spaces, so no text of the case can pass for a heading or a speaker.
"""

from typing import Any

from faultmaven.modules.case.infrastructure.archiving.content import _parse

#: The manifest names it. A stored text is never made again, so a new layout is
#: only for new archives.
TEXT_LAYOUT = 1

_SPEAKERS = {"user": "User", "assistant": "Assistant"}

#: Heading, table, the time its rows are in order of, and a column per label.
_SECTIONS = (
    ("File", "uploaded_files", "uploaded_at", {"Name": "filename"}),
    (
        "Evidence",
        "evidence",
        "created_at",
        {"Summary": "summary", "From the file": "filename"},
    ),
    (
        "Hypothesis",
        "hypotheses",
        "proposed_at",
        {"Statement": "statement", "State": "state"},
    ),
    # No state: nothing sets what it is made from, so it always says "proposed".
    (
        "Proposed solution",
        "solutions",
        "proposed_at",
        {"Title": "title", "Description": "description"},
    ),
    (
        "Report",
        "reports",
        "generated_at",
        {"Version": "edition", "Title": "title", "Content": "content"},
    ),
)


def readable_text(data: bytes) -> str:
    """The text of the content ``data``. The same bytes give the same text."""
    tables = _parse(data)["tables"]
    (case,) = tables["cases"]
    lines = ["# Case", ""]
    for label in ("Title", "Description", "State"):
        lines += _labelled(label, case[label.lower()])

    lines += ["# Conversation", ""]
    for message in sorted(tables["case_messages"], key=_spoken):
        speaker = _SPEAKERS.get(message["role"], "System")
        lines += [f"## {speaker}, turn {message['turn_number']}", ""]
        lines += _indented(message["content"])

    names = {row["file_id"]: row["filename"] for row in tables["uploaded_files"]}
    for row in tables["evidence"]:
        row["filename"] = names.get(row["source_file_id"])
    for row in tables["reports"]:
        standing = "current" if row["is_current"] else "replaced"
        row["edition"] = f"{row['version']}, {standing}"
    for heading, table, time, labels in _SECTIONS:
        for number, row in enumerate(sorted(tables[table], key=_by(time)), start=1):
            lines += [f"# {heading} {number}", ""]
            for label, column in labels.items():
                lines += _labelled(label, row[column])
    return "\n".join(lines)


def _spoken(message: dict) -> tuple:
    """As the case is loaded, with the question before its answer on a tie."""
    answer = message["role"] != "user"
    return message["created_at"], message["turn_number"], answer, message["message_id"]


def _by(time: str) -> Any:
    """In order of ``time``; the rows come sorted by key, which decides a tie."""
    return lambda row: row[time] or ""


def _labelled(label: str, value: str | None) -> list[str]:
    return [f"{label}:", "", *_indented(value)] if value else []


def _indented(value: str) -> list[str]:
    """Each line of ``value``, by every line break that ``splitlines`` knows."""
    return [*(f"    {line}" for line in value.splitlines()), ""]
