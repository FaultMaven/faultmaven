"""#3709: what the prompts name exists, retired wordings stay out, and the size of
the fixed text is on record. The texts: ``prompt_variants``.

*Fields*: a name of two words or more from any stage's reply schema, in a call whose own
schema lacks it. *Sections*: a heading of some call, named in a call that lacks it. Both
read the prompts of a case that holds nothing, with the tool messages, and each focus
text: the DIAGNOSIS zones, the problem holds and the declined resolution.
*Retired wordings*: in the strings of the code the prompts are made from, rendered or
not, and in the tool definitions.

Outside the first two: tags, one-word fields, and the text that only what a case holds
brings in (the engine's notes and feedback, the notes beside the causal graph, the
evidence, the needs and the fix's checks, the runbook blocks). Outside the third: text
written in other modules, such as the notes of ``milestone_engine/``, and the reply
schemas' descriptions, where ``solution_verified`` and ``INV-`` ids still stand (#3711).
"""

from __future__ import annotations

import ast
import functools
import json
import pathlib
import re

import pytest

from faultmaven.core import investigation
from faultmaven.core.investigation.milestone_engine.tool_messages import (
    FINISH_GATHERING_TOOL,
)
from faultmaven.core.investigation.narration.prompt_state import (
    FocusZone,
    HoldKind,
    focus_selection,
)
from tests.unit.core.investigation.prompt_state_reads import selections
from tests.unit.core.investigation.prompts import prompt_variants as variants
from tests.unit.core.investigation.prompts.prompt_state_cases_2811 import frozen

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

#: The passages that name a field their stage's schema lacks, left to #3711, which must
#: empty this list. Only these words are let through, once in a call: another use of the
#: same field fails, and so does an entry whose passage is gone or whose field has come.
KNOWN_FAULTS_3711 = {
    "mitigation": {
        # The evidence rules every investigating prompt opens with.
        "if it is not already a hypothesis, add it (hypotheses_to_add); link the"
        " evidence row that excludes it with stance REFUTES (hypothesis_evidence_links,"
        " new_index_N for a hypothesis added this turn); set state=REFUTED with a"
        " refutation_reason (hypotheses_to_update)": {
            "hypotheses_to_add",
            "hypothesis_evidence_links",
            "refutation_reason",
            "hypotheses_to_update",
        },
        "form the hypothesis it supports (hypotheses_to_add) in this response": {
            "hypotheses_to_add"
        },
        "do NOT link them to a hypothesis (`hypothesis_evidence_links`) OR to a causal"
        " node (`node_evidence_links`):": {
            "hypothesis_evidence_links",
            "node_evidence_links",
        },
        "cite it in `verification_updates.invalidation_evidence_ids`": {
            "verification_updates",
            "invalidation_evidence_ids",
        },
        "set `verification_updates.rca_infeasible` true with an"
        " `rca_infeasible_rationale` saying why": {
            "verification_updates",
            "rca_infeasible",
            "rca_infeasible_rationale",
        },
        "Record the verdict as root_is_terminal on the hypothesis rooted there, citing"
        " its causal_evidence rows in terminal_basis_evidence_ids:": {
            "root_is_terminal",
            "terminal_basis_evidence_ids",
        },
        # The stage's own instructions.
        "do not form hypotheses (hypotheses_to_add), classify causal_evidence": {
            "hypotheses_to_add"
        },
        "(neither `hypothesis_evidence_links` nor `node_evidence_links`)": {
            "hypothesis_evidence_links",
            "node_evidence_links",
        },
        "placeholders against `hypotheses_to_add` / `evidence_to_add` / the in-loop need"
        " list (same pattern as `hypothesis_evidence_links`)": {
            "hypotheses_to_add",
            "hypothesis_evidence_links",
        },
        # The problem holds.
        "if they correct the revision, send a better revised_problem_statement": {
            "revised_problem_statement"
        },
        "New evidence of a DIFFERENT problem: send it with revised_problem_statement": {
            "revised_problem_statement"
        },
        "set invalidation_withdrawn with withdrawal_basis": {
            "invalidation_withdrawn",
            "withdrawal_basis",
        },
    },
    "treatment": {
        # PROACTIVE BLOCKER DETECTION.
        "state_updates: missing_critical_data: blocker_type:": {
            "missing_critical_data",
            "blocker_type",
        },
        'what_was_expected: "Complete error logs with timestamps"': {
            "what_was_expected"
        },
        'what_was_found: "Logs missing timestamps and stack traces"': {
            "what_was_found"
        },
        'suggested_alternatives: ["Request logs from different source"': {
            "suggested_alternatives"
        },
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
def focus_texts() -> dict[tuple[str, str], str]:
    return variants.focus_texts()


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
    every = frozenset(texts()["tool definition"]) - {FINISH_GATHERING_TOOL}
    for stage in variants.cases.STAGES:
        prompt = variants.cases.fixed_prompt(stage, "triage", "default", every)
        message = variants.tool_message(stage, every)
        found[stage, "every tool"] = [(stage, f"{prompt}\n{message}")]
    for (stage, state), focus in focus_texts().items():
        beside = texts()[f"{stage}/triage"]["default"]
        found[stage, state] = [(stage, f"{beside}\n{focus}")]
    return found


def _headings(text: str) -> set[str]:
    return {h.strip() for h in _CAPITALS.findall(text) + _BOLD.findall(text)}


@functools.cache
def headings() -> set[str]:
    return {h for sent in calls().values() for _, text in sent for h in _headings(text)}


_HOLDS = [
    (HoldKind.REVISION, None),
    (HoldKind.FALSE_ALARM, None),
    (HoldKind.FALSE_ALARM, 6),
]


def named_fields(text: str) -> set[str]:
    return set(_FIELD.findall(text)) & set().union(*fields().values())


def lacking(schema: str, text: str, excused=tuple(EXCUSED)) -> set[str]:
    """The fields and the sections *text* names that its call does not hold."""
    flat = _flat(text)
    for words in excused:
        flat = flat.replace(words, "")
    for words in KNOWN_FAULTS_3711.get(schema, ()):
        flat = flat.replace(words, "", 1)
    own = _headings(text)
    return (named_fields(flat) - fields()[schema]) | {
        heading
        for heading in headings() - own
        if heading in flat and not any(mine.startswith(heading) for mine in own)
    }


def test_what_a_call_names_it_holds():
    found = {
        f"{stage}, {case}: "
        + (
            f"the field `{name}` is not in the {schema} reply schema"
            if name in named_fields(name)
            else f"this call has no section `{name}`"
        )
        for (stage, case), sent in calls().items()
        for schema, text in sent
        for name in lacking(schema, text)
    }
    assert not found, (
        "\n".join(sorted(found)) + "\nThe model cannot use what its call does not hold:"
        " cut the name from the calls that lack it. If the words are right to name it,"
        " add them to EXCUSED with the reason. KNOWN_FAULTS_3711 takes no new use."
    )


@pytest.mark.parametrize(
    "stage, passage",
    [(stage, words) for stage, known in KNOWN_FAULTS_3711.items() for words in known],
)
def test_each_known_fault_is_still_one(stage, passage):
    assert any(
        passage in _flat(text)
        for sent in calls().values()
        for schema, text in sent
        if schema == stage
    ), "No text of this stage holds the passage any more: remove its entry."
    lacks = named_fields(passage) - fields()[stage]
    assert lacks == KNOWN_FAULTS_3711[stage][passage], (
        "The reply schema of this stage does not lack just these fields any more:"
        " correct or remove the entry."
    )


def test_one_more_use_of_a_known_field_is_found():
    for stage, known in KNOWN_FAULTS_3711.items():
        for passage, names in known.items():
            for _, text in calls()[stage, "triage"]:
                assert lacking(stage, text) == set()
                for name in names:
                    assert lacking(stage, f"{text}\nAlso set {name}.") == {name}
                # The passage itself is let through once, not each time.
                more = lacking(stage, f"{text}\n{passage}\n{passage}")
                assert more >= names, passage


def test_every_focus_text_is_read():
    """A zone or a hold that is new, or that no case here selects, fails."""
    seen = set()
    for (stage, _), a_case in variants.focus_cases().items():
        zoned = stage == "cause"
        assert a_case.current_stage.value == ("diagnosis" if zoned else stage)
        with frozen():
            selected = focus_selection(
                *selections(a_case), a_case.current_turn, steered=True, zoned=zoned
            )
        declined = selected.resolve_declined
        seen |= {
            (stage, selected.zone),
            (stage, selected.hold and (selected.hold.kind, selected.hold.declined_at)),
            (stage, declined and tuple(declined)),
            (stage, "no row showed it" if selected.verifying_rows_missing else None),
            ("cause", "no hypothesis stands" if selected.hypothesis_cue else None),
        }
    assert {("cause", zone) for zone in FocusZone} <= seen
    for stage in ("cause", "mitigation", "treatment"):
        holds = {held[0] for where, held in seen if where == stage and held in _HOLDS}
        assert holds == set(HoldKind)
        assert {(stage, held) for held in _HOLDS} <= seen
        # Each as (actions, held, this turn).
        for declined in ((1, 0, 1), (1, 0, 0), (0, 0, 0), (1, 1, 1)):
            assert (stage, tuple(map(bool, declined))) in seen
        assert (stage, "no row showed it") in seen
    assert ("cause", "no hypothesis stands") in seen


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


#: Faults the check above cannot find, wrong wherever they stand.
RETIRED = (
    "waiting 3 turns",
    "file-selection rule",
    "solution_verified",
    "INV-",
    "outcome: REQUIRED",
)
#: Wrong in TREATMENT only.
RETIRED_IN_TREATMENT = (
    "{{",
    "For data never sent: use missing_critical_data",
    "also when you raise `missing_critical_data`",
)
_CODE = pathlib.Path(investigation.__file__).parent
SOURCES = [
    *sorted((_CODE / "prompts").rglob("*.py")),
    *sorted((_CODE / "narration").rglob("*.py")),
    _CODE / "milestone_engine" / "tool_messages.py",
    _CODE / "milestone_engine" / "text_budget.py",
]


def strings(source: str) -> list[str]:
    """Each string of *source*, parts that are joined as one and ``{}`` for what is
    filled in; without the docstrings and other strings that stand alone."""
    found = []

    def joined(node) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(map(joined, node.values))
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return joined(node.left) + joined(node.right)
        visit(node)
        return "{}"

    def visit(node) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Expr) and isinstance(child.value, ast.Constant):
                continue
            if isinstance(child, (ast.Constant, ast.JoinedStr, ast.BinOp)):
                found.append(_flat(joined(child)))
            else:
                visit(child)

    visit(ast.parse(source))
    return found


@functools.cache
def source_strings() -> list[tuple[str, str]]:
    return [(path.name, text) for path in SOURCES for text in strings(path.read_text())]


@pytest.mark.parametrize("wording", RETIRED)
def test_a_retired_wording_is_in_no_prompt_text(wording):
    """A string that is the wording alone is a key of the code, such as the gate's in
    ``prompt_state.GATES``, not an instruction."""
    rendered = [
        (f"{row}, {column}", _flat(text))
        for row, columns in texts().items()
        if row != "schema"
        for column, text in columns.items()
    ]
    assert [
        where
        for where, text in source_strings() + rendered
        if wording in text and text != wording
    ] == []


@pytest.mark.parametrize("wording", RETIRED_IN_TREATMENT)
def test_treatment_does_not_carry_what_was_cut_from_it(wording):
    assert [
        case
        for (stage, case), sent in calls().items()
        for _, text in sent
        if stage == "treatment" and wording in _flat(text)
    ] == []


def test_the_strings_of_a_source_are_read_whole_and_its_docstrings_left_out():
    source = '''
"""INV-1 in a module's docstring."""
NOTE = "instead of " + f"waiting {n}" + " turns" + tail("INV-2")
"""INV-3, about NOTE."""
def f(x):
    """INV-4."""
    return [f"see {x!r} INV-5"]
'''
    assert strings(source) == ["INV-2", "instead of waiting {} turns{}", "see {} INV-5"]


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


# --- The size of the text ----------------------------------------------------

HOW_TO_UPDATE = (
    "The fixed text a model call carries changed size. If that is intended, write the"
    " new counts (python -m tests.unit.core.investigation.prompts.prompt_variants"
    " --ledger) and say in the PR why each number moved."
)


def test_the_ledger_holds_the_size_of_every_fixed_text():
    """Equal, not at most: a cut is recorded too, so it cannot be spent unseen."""
    assert variants.counts() == json.loads(variants.LEDGER.read_text()), HOW_TO_UPDATE


def unread(sizes: dict, reads: dict) -> list[str]:
    """What must be read in full again: each request that has grown by more than 5%,
    and by more than 250 tokens, since its read."""
    found = [
        f"{name}: no such request, remove its read" for name in reads.keys() - sizes
    ]
    for name, forms in sizes.items():
        read = reads.get(name, {})
        for form, size in forms.items():
            was = read.get(form)
            if was is None:
                found.append(f"{name}, {form}: {size} tokens, and no read is recorded")
            elif size - was > max(0.05 * was, 250):
                found.append(
                    f"{name}, {form}: {size} tokens, and {was} when it was last read"
                    f" in full ({read['read at']})"
                )
    return found


def test_a_request_that_has_grown_is_read_again():
    found = unread(variants.requests(), json.loads(variants.READS.read_text()))
    assert not found, (
        "\n".join(found) + "\nShorten it, or read that request's text in full"
        " (prompt-token-budget-allocation.md §2.1) and record the read by hand in"
        " prompt_reads.json: the commit and the size."
    )


@pytest.mark.parametrize(
    "was, now, again",
    [
        (1000, 1250, False),
        (1000, 1251, True),
        (20000, 21000, False),
        (20000, 21001, True),
    ],
)
def test_growth_is_five_percent_and_250_tokens(was, now, again):
    reads = {"a": {"read at": "c0", "with tools": was}}
    assert bool(unread({"a": {"with tools": now}}, reads)) is again


def test_a_request_without_a_read_and_a_read_without_a_request_are_named():
    found = unread({"a": {"with tools": 9}}, {"b": {"read at": "c0", "with tools": 9}})
    assert found == [
        "b: no such request, remove its read",
        "a, with tools: 9 tokens, and no read is recorded",
    ]


def test_equal_rows_are_one_entry():
    assert variants.merged({"a": 1, "b": 2, "c": 1}) == {"a, c": 1, "b": 2}
