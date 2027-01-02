"""#3709: a prompt does not tell the model to fill a field that its reply schema lacks.

Only ``prompt_variants.prompts()`` is read: the prompts of a case that holds nothing, by
stage, mode and tool set, with the fallback and the ended case. A field is a name of two
words or more, such as ``evidence_to_add``, that is a property of another reply schema.

Nothing else is read. Not read, for example: what only some cases bring into a prompt
(the focus texts of ``FocusZone`` other than ``VERIFY`` and ``CAUSE``, the problem holds,
the declined resolution, a pending action, and the state summary, which starts past
``STATE_SUMMARY_TURN_THRESHOLD``); what only some calls carry
(``SCHEMA_INSTRUCTIONS``, ``SAVE_BEFORE_ANSWERING``, ``DEGRADED_NO_TOOLS_NOTICE``); the
tool messages and definitions; and the schemas' own descriptions.
"""

from __future__ import annotations

import functools
import re

import pytest

from tests.unit.core.investigation.prompts import prompt_variants as variants

pytestmark = pytest.mark.unit

#: Passages that name a field their schema lacks, by the stage of the schema. Each is let
#: through once in a prompt, by these words. INQUIRY's are right to name it: a ban, a
#: condition, or the argument of a tool.
LISTED = {
    "inquiry": [
        "(no ``hypotheses_to_add`` / ``evidence_to_add`` / ``solutions_to_add`` fields",
        "Never record evidence_to_add from the message text",
        "nothing to evidence_trail (where your output has one)",
        "search_file's `evidence_id` parameter",
    ],
    # Left to #3711, which empties these two.
    "mitigation": [
        "add it (hypotheses_to_add); link the evidence row",
        "stance REFUTES (hypothesis_evidence_links, new_index_N",
        "with a refutation_reason (hypotheses_to_update)",
        "form the hypothesis it supports (hypotheses_to_add)",
        "a hypothesis (`hypothesis_evidence_links`) OR to a causal node"
        " (`node_evidence_links`)",
        "cite it in `verification_updates.invalidation_evidence_ids`",
        "set `verification_updates.rca_infeasible` true with an"
        " `rca_infeasible_rationale`",
        "Record the verdict as root_is_terminal on",
        "rows in terminal_basis_evidence_ids",
        "do not form hypotheses (hypotheses_to_add)",
        "(neither `hypothesis_evidence_links` nor `node_evidence_links`)",
        "placeholders against `hypotheses_to_add`",
        "(same pattern as `hypothesis_evidence_links`)",
    ],
    "treatment": [
        "state_updates: missing_critical_data: blocker_type:",
        'what_was_expected: "Complete error logs with timestamps"',
        'what_was_found: "Logs missing timestamps and stack traces"',
        'suggested_alternatives: ["Request logs from different source"',
    ],
}


def _flat(text: str) -> str:
    return " ".join(text.split())


def _properties(node) -> set[str]:
    if isinstance(node, list):
        return set().union(*map(_properties, node))
    if not isinstance(node, dict):
        return set()
    return set(node.get("properties", ())).union(*map(_properties, node.values()))


FIELDS = {
    stage: _properties(model.model_json_schema())
    for stage, model in variants.SCHEMAS.items()
}


@functools.cache
def prompts() -> list[tuple[str, str, str]]:
    """Each prompt read, as its row, the stage of its schema, and its words."""
    found = []
    for row, columns in variants.prompts().items():
        template, _, state = row.partition("/")
        if state in ("resolved", "closed"):
            stages = ["terminal"]
        elif state == "investigating":
            stages = ["symptom", "mitigation", "treatment"]
        else:
            stages = [state if template == "fallback" else template]
        for text in columns.values():
            found += [(row, stage, _flat(text)) for stage in stages]
    return found


def lacking(stage: str, words: str) -> set[str]:
    """The fields *words* name that the schema of *stage* lacks and another has."""
    named = set(re.findall(r"(?<![\w<])[a-z]+(?:_[a-z]+)+(?!\w|>)", words))
    return named & set().union(*FIELDS.values()) - FIELDS[stage]


def unlisted(stage: str, words: str) -> set[str]:
    for passage in LISTED.get(stage, ()):
        words = words.replace(passage, "", 1)
    return lacking(stage, words)


def test_a_prompt_names_no_field_that_its_schema_lacks():
    new = {
        f"{row}: `{field}` is not in the {stage} reply schema"
        for row, stage, words in prompts()
        for field in unlisted(stage, words)
    }
    spent = [
        f"{stage}: {passage!r}"
        for stage, passages in LISTED.items()
        for passage in passages
        if not lacking(stage, passage)
        or not any(passage in words for _, of, words in prompts() if of == stage)
    ]
    problems = []
    if new:
        problems += [*sorted(new), "Take the name out of these prompts."]
    if spent:
        problems += [
            *spent,
            "No prompt of the stage holds these entries of LISTED, or the schema has the"
            " field now. If you edited the words, update the entry: its fields above are"
            " then no fault of yours. If the fault is gone, remove the entry.",
        ]
    assert not problems, "\n".join(["", *problems])


@pytest.mark.parametrize(
    "stage, words, field",
    [
        ("inquiry", "create evidence records via evidence_to_add", "evidence_to_add"),
        (
            "treatment",
            "(user_confirmed_investigation or proposed_transition)",
            "user_confirmed_investigation",
        ),
        # Listed for TREATMENT, in other words.
        (
            "treatment",
            "For data never sent: use missing_critical_data",
            "missing_critical_data",
        ),
    ],
)
def test_a_fault_put_back_is_found(stage, words, field):
    """Each was in the prompts of its stage before #3709."""
    for _, of, prompt in prompts():
        if of == stage:
            assert field in unlisted(stage, f"{prompt} {words}")
