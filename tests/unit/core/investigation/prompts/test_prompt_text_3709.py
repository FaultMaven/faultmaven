"""#3709: what the prompts name exists, retired wordings stay out, and the size
of the fixed text is on record. The texts: ``prompt_variants``.

The check has two parts. *Fields*: a name of two words or more from any stage's reply
schema, in a call whose own schema lacks it. *Sections*: a heading of some call, named
in a call that lacks it. It leaves out tags, one-word fields and the engine's notes.
"""

from __future__ import annotations

import functools
import json
import re

import pytest

from tests.unit.core.investigation.prompts import prompt_variants as variants
from tests.unit.core.investigation.prompts.evidence_fill_cases_3683 import MODES

pytestmark = pytest.mark.unit

#: Words that name what the call lacks, and are right to: with the reason.
EXCUSED = {
    "(no ``hypotheses_to_add`` / ``evidence_to_add`` / ``solutions_to_add`` fields on"
    " this turn's response shape)": "says that the schema lacks them",
    "Never record evidence_to_add from the message text": "a ban",
    "nothing to evidence_trail (where your output has one)": "says when it applies",
    "search_file's `evidence_id` parameter": "an argument of a tool",
    "It needs an evidence_id or a file_id": "an argument of a tool",
    "the ROOT-CAUSE TEST, its alias": "an example of words not to use",
    "DIAGNOSTIC REASONING REQUIREMENTS and EVIDENCE GROUNDING rules do not": "a waiver",
    "DIAGNOSTIC REASONING REQUIREMENTS or EVIDENCE GROUNDING rules apply": "a waiver",
    "While the symptom is unverified, VERIFYING THE SYMPTOM": "says when it applies",
    "TYPE D — ABOUT FAULTMAVEN": "a heading of the tool message",
    "Resolution legs (RESOLVED needs both)": "the rule's words, not its place",
}

#: Faults left to #3711, which must empty this list. A name the call no longer lacks,
#: or no longer uses, fails the check until its entry here is gone.
KNOWN_FAULTS_3711 = {
    "mitigation": {
        "hypotheses_to_add",
        "hypotheses_to_update",
        "hypothesis_evidence_links",
        "invalidation_evidence_ids",
        "node_evidence_links",
        "rca_infeasible",
        "rca_infeasible_rationale",
        "refutation_reason",
        "root_is_terminal",
        "terminal_basis_evidence_ids",
        "verification_updates",
    },
    # The PROACTIVE BLOCKER block.
    "treatment": {
        "blocker_type",
        "missing_critical_data",
        "suggested_alternatives",
        "what_was_expected",
        "what_was_found",
    },
}

_FIELD = re.compile(r"(?<![\w<])[a-z]+(?:_[a-z]+)+(?!\w|>)")
_CAPITALS = re.compile(
    r"^[ \-*=#\d.]*(?:CRITICAL: )?([A-Z][A-Z']+(?:[-, ]+[A-Z][A-Z']*)+)"
    r"(?=\*{0,2}(?::| \(| —| ===|$))",
    re.M,
)
_BOLD = re.compile(r"^[ \-=#\d.]*\*\*([A-Z][\w'-]+(?: [\w'-]+)+)", re.M)


def _flat(text: str) -> str:
    return " ".join(text.split())


def _properties(node) -> set[str]:
    if isinstance(node, list):
        return set().union(*map(_properties, node))
    if not isinstance(node, dict):
        return set()
    return set(node.get("properties", ())).union(*map(_properties, node.values()))


@functools.cache
def texts() -> dict[str, dict[str, str]]:
    return variants.texts()


@functools.cache
def fields() -> dict[str, set[str]]:
    return {
        stage: _properties(json.loads(text))
        for stage, text in texts()["schema"].items()
    }


@functools.cache
def calls() -> dict[tuple[str, str], list[tuple[str, str]]]:
    """What is sent together, by stage and mode: each with the stage of its schema."""
    found = {}
    for row, columns in texts().items():
        stage, _, mode = row.partition("/")
        if not mode:
            continue
        ended = stage == "terminal" or mode in ("resolved", "closed")
        schemas = {
            "inquiry": ("inquiry",),
            "investigating": ("symptom", "mitigation", "treatment"),
        }.get(mode, ("terminal" if ended else stage,))
        found[stage, mode] = [
            (
                schema,
                text
                + (
                    ""
                    if tools in ("none", "carried")
                    else "\n" + texts()["tool message"][schema]
                ),
            )
            for tools, text in columns.items()
            for schema in schemas
        ]
    found["added", "answer and schema"] = [
        (stage, text)
        for stage in ("symptom", "mitigation", "treatment")
        for text in texts()["added to a prompt"].values()
    ]
    return found


def _headings(text: str) -> set[str]:
    return {h.strip() for h in _CAPITALS.findall(text) + _BOLD.findall(text)}


@functools.cache
def headings() -> set[str]:
    return {h for sent in calls().values() for _, text in sent for h in _headings(text)}


def lacking(schema: str, text: str, excused=tuple(EXCUSED)) -> set[str]:
    """The fields and the sections *text* names that its call does not hold."""
    flat = _flat(text)
    for words in excused:
        flat = flat.replace(words, "")
    named = {f for f in _FIELD.findall(flat) if f in set().union(*fields().values())}
    own = _headings(text)
    return (named - fields()[schema]) | {
        heading
        for heading in headings() - own
        if heading in flat and not any(mine.startswith(heading) for mine in own)
    }


def test_what_a_call_names_it_holds():
    """A new name here: cut it from the calls that lack it, or add the words that
    name it to EXCUSED with the reason."""
    found = {
        key: set().union(*(lacking(schema, text) for schema, text in sent))
        for key, sent in calls().items()
    }
    known = {
        (stage, mode): names
        for stage, names in KNOWN_FAULTS_3711.items()
        for mode in MODES
    }
    assert {key: names for key, names in found.items() if names} == known


@pytest.mark.parametrize("words", EXCUSED)
def test_each_excuse_is_needed(words):
    rest = tuple(other for other in EXCUSED if other != words)
    assert any(
        lacking(schema, text, rest) - lacking(schema, text)
        for sent in calls().values()
        for schema, text in sent
        if words in _flat(text)
    )


@pytest.mark.parametrize(
    "stage, mode, words, name",
    [
        (
            "inquiry",
            "triage",
            "create evidence records via evidence_to_add with appropriate category",
            "evidence_to_add",
        ),
        (
            "inquiry",
            "triage",
            "Only user-submitted data goes in evidence_to_add.",
            "evidence_to_add",
        ),
        (
            "inquiry",
            "triage",
            "see the DIAGNOSIS template's USING RUNBOOKS section",
            "USING RUNBOOKS",
        ),
        (
            "treatment",
            "triage",
            "(user_confirmed_investigation or proposed_transition)",
            "user_confirmed_investigation",
        ),
        (
            "treatment",
            "triage",
            "- See HYPOTHESIS-EVIDENCE ORDERING — hypothesis must",
            "HYPOTHESIS-EVIDENCE ORDERING",
        ),
        *[
            (
                stage,
                mode,
                "hold per the COMPLIANCE DETECTION rule",
                "COMPLIANCE DETECTION",
            )
            for stage, mode in (
                ("mitigation", "triage"),
                ("treatment", "directed_analysis"),
                ("symptom", "knowledge_query"),
                ("cause", "agent_meta"),
            )
        ],
    ],
)
def test_a_fault_put_back_is_found(stage, mode, words, name):
    for schema, text in calls()[stage, mode]:
        assert name not in lacking(schema, text)
        assert name in lacking(schema, f"{text}\n{words}")


#: Faults the check cannot find, and the rows they must stay out of.
RETIRED = {
    "waiting 3 turns": "",
    "file-selection rule": "",
    "solution_verified": "",
    "INV-": "",
    "outcome: REQUIRED": "",
    "{{": "treatment/",
    "For data never sent: use missing_critical_data": "treatment/",
    "also when you raise `missing_critical_data`": "treatment/",
}


@pytest.mark.parametrize("wording, rows", RETIRED.items(), ids=list(RETIRED))
def test_a_retired_wording_stays_out(wording, rows):
    """The schemas are left out: #3711 corrects their descriptions."""
    assert [
        (row, column)
        for row, columns in texts().items()
        for column, text in columns.items()
        if row.startswith(rows) and row != "schema" and wording in _flat(text)
    ] == []


def test_an_open_or_ended_case_states_its_state_once():
    for row, columns in texts().items():
        if row.startswith(("symptom", "cause", "mitigation", "treatment", "terminal")):
            for text in columns.values():
                assert len(re.findall(r"^STATE: ", text, re.M)) == 1, row


def test_diagnosis_keeps_what_the_other_stages_lack():
    """Cut in the variants that carried the fault, and nowhere else."""
    diagnosis = _flat(texts()["symptom/triage"]["default"])
    assert "hold per the COMPLIANCE DETECTION rule; but a substantive" in diagnosis
    assert "For data never sent: use missing_critical_data to report" in diagnosis
    assert "also when you raise `missing_critical_data`" in diagnosis
    assert "Hypothesis must precede causal_evidence" in _flat(
        texts()["treatment/triage"]["default"]
    )
    messages = texts()["tool message"]
    for words in ("never evidence, and an evidence row", "NEVER recorded as evidence."):
        assert words in messages["inquiry"] and words in messages["symptom"]
    assert "Only user-submitted data goes in evidence_to_add." in messages["symptom"]
    assert "Do NOT create evidence_to_add entries from kb_qa" in messages["symptom"]


# --- The size ledger ---------------------------------------------------------

HOW_TO_UPDATE = (
    "The fixed text a model call carries changed size. If that is intended, write the"
    " new counts (python -m tests.unit.core.investigation.prompts.prompt_variants"
    " --ledger) and say in the PR why each number moved."
)


def _ledger() -> dict:
    return json.loads(variants.LEDGER.read_text())


def _total(tokens: dict) -> int:
    """Each text counts, also in a merged row: two that part are no growth."""
    return sum(
        count * len(rows.split(", ")) * len(columns.split(", "))
        for rows, counts in tokens.items()
        for columns, count in counts.items()
    )


def test_the_ledger_holds_the_size_of_every_fixed_text():
    """Equal, not at most: a cut is recorded too, so it cannot be spent unseen."""
    assert variants.counts() == _ledger()["tokens"], HOW_TO_UPDATE


def test_the_text_has_not_grown_five_percent_since_it_was_read_in_full():
    ledger = _ledger()
    read = ledger["last full read"]["total"]
    total = _total(ledger["tokens"])
    assert total <= 1.05 * read, (
        f"The fixed text is {total} tokens, over 1.05 times the {read} of the last full"
        " read. Shorten it, or read every variant in full (prompt-token-budget-"
        "allocation.md §2.1) and record the read: its commit and the total, under"
        ' "last full read" in prompt_ledger.json.'
    )


def test_equal_rows_are_one_entry():
    assert variants.merged({"a": 1, "b": 2, "c": 1}) == {"a, c": 1, "b": 2}
