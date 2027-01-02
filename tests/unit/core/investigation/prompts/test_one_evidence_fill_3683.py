"""#3683: one fill for the evidence section, and one sentence on what it lists.

On a step that reads files here, each earlier file has one place: its text in its
own block, or a line that names it, or a count in the grouped line (or, where that
does not fit, in the omission marker). Evidence rows
are summaries beside them. A directed-analysis step that can search keeps its own
render, and gains the grouped line. The instructions ask the user for data only as
LISTED FILES says. Cases and ``main``'s output: ``evidence_fill_cases_3683``.
"""

from __future__ import annotations

import json
import re

import pytest

from faultmaven.config.settings import get_settings
from faultmaven.core.investigation.prompts.context_builder import evidence
from faultmaven.core.investigation.prompts.context_builder.history import (
    _build_state_summary,
)
from faultmaven.infrastructure.security.secrets import engine
from faultmaven.modules.case.contracts import EvidenceSourceType
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN
from tests.unit.core.investigation.prompts import evidence_fill_cases_3683 as cases
from tests.unit.core.investigation.prompts.evidence_fill_cases_3683 import (
    NO_TOOLS,
    case,
    file,
    grouped,
    measure,
    output,
    row,
    section,
    unnamed,
)

pytestmark = pytest.mark.unit

ORACLE = json.loads((cases.HERE / "evidence_fill_oracle_3683.json").read_text())
ROOMY = 50_000
ROWS = pytest.mark.parametrize("rows", [True, False], ids=["rows", "no rows"])
GIVEN = pytest.mark.parametrize(
    "given", [NO_TOOLS, DEFAULT_GIVEN], ids=["reads", "searches"]
)
NOT_SHOWN = 'text="received, not shown"'


def _tags(text: str, uf, element: str = "uploaded_file") -> list[str]:
    """The opening tags of *element* that carry *uf*'s id."""
    return re.findall(rf'<{element} [^>]*file_id="{uf.file_id}"[^>]*>', text)


def _in_text(text: str, files: list) -> list[int]:
    """The turns of *files* whose own text the section shows."""
    return [
        uf.uploaded_at_turn
        for uf in files
        if re.search(
            rf'<uploaded_file file_id="{uf.file_id}"[^>]*[^/]>\n    <file_extract', text
        )
    ]


# --- One place for each file -------------------------------------------------


def test_a_cited_files_text_is_in_its_own_block_beside_its_row():
    files = [file(1, 1, output(1)), file(2, 2, output(2))]
    finding = row(1, files[0], extract="worker-1 handled request 00001")
    text = section(case(4, files, [finding]), ROOMY)

    (tag,) = _tags(text, files[0], "evidence")
    assert 'turn="1"' in tag and "text=" not in tag
    assert "<summary" in text and "<verbatim_quote" in text
    for uf in files:
        assert text.count(uf.structural_index) == 1
        assert len(_tags(text, uf)) == 1
    assert text.index(tag) < text.index(files[0].structural_index)
    assert text.index(files[0].file_id) < text.index(files[1].file_id)
    assert "<earlier_files" not in text


def test_a_row_says_when_its_files_text_is_not_shown():
    files = [file(1, 1, output(1, 3900)), file(2, 2, output(2, 300))]
    a_case = case(4, files, [row(1, files[0]), row(2, files[1])])
    text = section(a_case, 700)

    assert _in_text(text, files) == [2]
    (cut,) = _tags(text, files[0], "evidence")
    (whole,) = _tags(text, files[1], "evidence")
    assert 'turn="1" text="not shown"' in cut
    assert 'turn="2"' in whole and "text=" not in whole
    assert not _tags(text, files[0]), "its row names it"


@pytest.mark.parametrize("low", [4, 5], ids=["first row", "second row"])
def test_one_low_confidence_row_is_enough_for_the_advisory(monkeypatch, low):
    log = file(1, 1, output(1))
    rows = [row(4, log, turn=4), row(5, log, turn=5)]
    marker = (' confidence="low"', "[Low confidence.]")
    monkeypatch.setattr(
        evidence,
        "_confidence_marker",
        lambda ev: marker if ev.evidence_id == rows[low - 4].evidence_id else ("", ""),
    )
    text = section(case(6, [log], rows), ROOMY)
    assert text.count("[Low confidence.]\n") == 1


def test_a_file_with_no_index_is_listed_by_its_row_alone():
    empty = file(1, 1, "")
    text = section(case(3, [empty], [row(1, empty)]), ROOMY)
    (tag,) = _tags(text, empty, "evidence")
    assert 'text="not shown"' in tag and not _tags(text, empty)


@pytest.mark.parametrize("sent_again", [False, True], ids=["earlier", "sent again"])
def test_a_cited_page_keeps_its_order_and_its_advisory(monkeypatch, sent_again):
    """The sections the question names survive the item cap, and the row's
    low-confidence advisory stands above the text, in whichever place the text
    is. A step that searches adds neither to a file of this turn."""
    page = cases.crowded(True).uploaded_files[3]
    if sent_again:
        page.mark_resubmitted(5)
    finding = row(4, page, turn=4)
    marker = (' confidence="low"', "[Low confidence.]")
    monkeypatch.setattr(evidence, "_confidence_marker", lambda ev: marker)
    a_case, question = case(5, [page], [finding]), "is the pool full?"
    text = section(a_case, ROOMY, user_query=question)
    block = text[text.index(_tags(text, page)[0]) :]
    assert block.index("value 9: pool full") < block.index("value 0: ok")
    assert block.count("[Low confidence.]\n") == 1
    if sent_again:
        searched = section(a_case, ROOMY, DEFAULT_GIVEN, user_query=question)
        (tag,) = _tags(searched, page)
        block = searched[searched.index(tag) :].split("</uploaded_file")[0]
        assert "value 0: ok" in block and "[Low confidence.]" not in block


@GIVEN
@ROWS
def test_a_chosen_file_is_listed_by_its_name(rows, given):
    named = file(1, 1, output(1), filename="nginx.log", upload_source="file_upload")
    a_case = case(3, [named], [row(1, named)] if rows else [])
    text = section(a_case, ROOMY, given)
    assert unnamed(text, a_case) == []
    tags = _tags(text, named, "evidence") + _tags(text, named)
    assert tags and all('label="nginx.log"' in tag for tag in tags)


@pytest.mark.parametrize("allotment", [ROOMY, 1100], ids=["in full", "as a stub"])
def test_a_file_sent_again_this_turn_is_one_block_its_row_agrees_with(allotment):
    again = file(1, 1, output(1, 3900))
    again.mark_resubmitted(5)
    text = section(case(5, [again], [row(1, again)]), allotment)
    if allotment != ROOMY:
        other = file(2, 5, output(2, 3900))
        text = section(case(5, [other, again], [row(1, again)]), allotment)
    (block,) = _tags(text, again)
    assert 'identical_to_prior_upload_at_turn="1"' in block
    (tag,) = _tags(text, again, "evidence")
    shown = again.structural_index in text
    assert shown is (allotment == ROOMY)
    assert ('text="not shown"' in tag) is not shown


# --- The order the room is given in ------------------------------------------


def test_the_previous_turns_file_comes_before_smaller_older_ones():
    older = [file(n, n, output(n, 1000)) for n in range(1, 7)]
    last = file(7, 7, output(7, 2500))
    a_case = case(8, older + [last], [row(n, uf) for n, uf in enumerate(older, 1)])
    shown = _in_text(section(a_case, 2200), a_case.uploaded_files)
    assert 7 in shown and 1 < len(shown) < 7


def test_the_smallest_of_the_other_files_come_first():
    files = [file(n, 1, output(n, 3900 if n < 4 else 500)) for n in range(1, 9)]
    a_case = case(5, files)
    text = section(a_case, 2600)
    shown = [uf for uf in files if uf.structural_index in text]
    assert shown[-5:] == files[3:] and len(shown) < 8


def test_a_long_case_with_many_quoted_rows_still_shows_file_text():
    """Only the first rows' quotes claim ahead of the files' text: given to every
    row, they took the room of all of it."""
    files = [file(n, n, output(n, 900)) for n in range(1, 41)]
    quoted = [
        row(n, uf, turn=n, extract=uf.structural_index[:300])
        for n, uf in enumerate(files, 1)
    ]
    a_case = case(42, files, quoted)
    text = section(a_case, 7000)
    assert text.count("<summary") == 40
    assert len(_in_text(text, files)) >= 3
    kept = get_settings().investigation_context.recent_count
    assert kept <= text.count("<verbatim_quote") < 40


def test_names_stop_at_a_fifth_of_the_room_and_the_rest_are_grouped():
    command = "kubectl get pods " * 9
    files = [file(n, n, output(n, 3900, command)) for n in range(1, 101)]
    a_case = case(102, files)
    text = section(a_case, 4000)
    names = re.findall(rf"  <uploaded_file [^>]*{NOT_SHOWN}[^>]*>\n.*?\n  </", text)
    assert 0 < sum(measure(name) for name in names) <= 4000 // 5
    left = [uf.uploaded_at_turn for uf in unnamed(text, a_case)]
    assert grouped(text) == (len(left), min(left), max(left))
    assert f'turn="{max(left) + 1}"' in names[0], "the newest are named"


def _ids(text: str) -> set[str]:
    return set(re.findall(r'<evidence id="([^"]+)"', text))


def test_the_turn_attributes_cost_no_row_and_no_inference(monkeypatch):
    files = [file(n, n, output(n, 3900)) for n in range(1, 9)]
    rows = [row(n, uf, turn=n) for n, uf in enumerate(files, 1)]
    a_case = case(10, files, rows + [row(20 + n, None, turn=n) for n in range(1, 8)])
    sizes = range(300, 1500, 20)
    shown = {size: section(a_case, size) for size in sizes}
    render = evidence._render_row
    monkeypatch.setattr(
        evidence,
        "_render_row",
        lambda ev, a_case, fence, sent="", **more: render(ev, a_case, fence, **more),
    )
    for size in sizes:
        assert _ids(section(a_case, size)) <= _ids(shown[size]), size
    assert any('text="not shown"' in text for text in shown.values())
    assert any(len(_ids(text)) == 13 for text in shown.values())


# --- Every file is named or counted ------------------------------------------


def _long_case(rows: bool, *, every: int = 1):
    """200 files over 80 turns; with *every*, on each such turn only."""
    files = [
        file(n, 1 + every * (n * 80 // 200 // every), output(n, 150 + n * 37 % 3800))
        for n in range(200)
    ]
    cited = [
        row(n, files[n], turn=files[n].uploaded_at_turn, extract=f"worker-{n} handled")
        for n in range(0, 200, 3)
    ]
    return case(82, files, cited if rows else [])


@GIVEN
@ROWS
@pytest.mark.parametrize("every", [1, 2], ids=["each turn", "alternate turns"])
def test_every_file_is_named_or_grouped_at_every_size(rows, given, every):
    a_case = _long_case(rows, every=every)
    turns_of = {uf.file_id: uf.uploaded_at_turn for uf in a_case.uploaded_files}
    for allotment in (300, 420, 600, 1000, 1700, 3000, 6000, 12_000, 24_000, 60_000):
        text = section(a_case, allotment, given)
        assert measure(text) <= allotment
        left = [turns_of[uf.file_id] for uf in unnamed(text, a_case)]
        expected = (len(left), min(left), max(left)) if left else None
        assert grouped(text) == expected, allotment


def _first_fit(monkeypatch, *args, **options) -> str:
    """The section fitted without the grouped line's room: the second fit, with
    a line no section holds, is not taken."""
    with monkeypatch.context() as patched:
        patched.setattr(evidence, "_grouped_line", lambda *_: "line " * 4000)
        return section(*args, **options)


@GIVEN
@ROWS
@pytest.mark.parametrize("above", [0, 600], ids=["at the allotment", "above it"])
def test_the_grouped_line_takes_nothing_from_this_turns_files(
    monkeypatch, rows, given, above
):
    """Production's head limit is often above the allotment. Whatever it is, this
    turn's files are as they are without the line, and the line never takes the
    section further past the allotment than they do."""
    older = [file(n, n, output(n, 3000)) for n in range(1, 7)]
    now = [file(7, 8, output(7, 2400)), file(8, 8, output(8, 700))]
    cited = [row(n, uf) for n, uf in enumerate(older[:3], 1)]
    a_case = case(8, older + now, cited if rows else [])
    lines = 0
    for size in range(300, 2000, 20):
        limit, head, first_head = size + above, [], []
        text = section(a_case, size, given, head_limit=limit, current_turn_head=head)
        first = _first_fit(
            monkeypatch,
            *(a_case, size, given),
            head_limit=limit,
            current_turn_head=first_head,
        )
        assert text[: head[0]] == first[: first_head[0]], size
        assert measure(text) <= max(size, measure(first)), size
        left = [uf for uf in unnamed(text, a_case) if uf in older]
        if grouped(text):
            lines += 1
            assert grouped(text)[0] == len(left)
        elif left:
            counted = re.search(r'<evidence_omitted count="(\d+)"', text)
            gone = len(a_case.evidence) - len(_ids(text))
            assert int(counted[1]) == len(left) + gone, size
    assert lines


@pytest.mark.parametrize("this_turn", [1, 2])
def test_the_grouped_line_is_kept_where_the_marker_is_no_shorter(this_turn):
    """This turn's files are past the allotment, and within the head limit."""
    older = [file(n, n, output(n, 3000)) for n in range(1, 8 - this_turn)]
    now = [file(20 + n, 8, output(20 + n, 3000)) for n in range(this_turn)]
    text = section(case(8, older + now), 1000, head_limit=1900)
    assert measure(text) > 1000
    assert grouped(text) == (len(older), 1, len(older))


@pytest.mark.parametrize("long_first", [True, False])
def test_a_search_step_with_no_row_leaves_out_no_file_that_fits(long_first):
    """The names differ in length: the files shown are the longest run of the
    newest whose stubs fit beside the grouped line."""
    files = [
        file(
            n,
            n,
            output(n, 3000),
            filename=f"{'node-' * (20 if (n <= 12) is long_first else 0)}{n}.log",
            upload_source="file_upload",
        )
        for n in range(1, 25)
    ]
    a_case = case(26, files)
    fence = cases.fence.PromptFence(cases.TOKEN)
    stubs = [
        measure(
            evidence._render_orphan_file_block(
                uf, 26, summary_only=True, fence=fence, given=DEFAULT_GIVEN
            )
        )
        for uf in files
    ]
    around = (
        measure(evidence._open_evidence_collected(fence))
        + measure(fence.close("evidence_collected"))
        + measure(evidence._grouped_line(fence, [24] * 24))
    )
    partly = 0
    for size in range(400, 3000, 37):
        text = section(a_case, size, DEFAULT_GIVEN)
        named = [uf for uf in files if uf.file_id in text]
        left = len(files) - len(named)
        assert named == files[left:], size
        if left:
            partly += bool(named)
            assert around + sum(stubs[left:]) <= size
            assert around + sum(stubs[left - 1 :]) > size, "one more would fit"
    assert partly > 10


def test_a_search_step_with_no_row_names_the_newest_files():
    files = [file(n, n, output(n, 100 + n * 977 % 3000)) for n in range(1, 31)]
    a_case = case(32, files)
    seen = set()
    for size in range(300, 5400, 300):
        text = section(a_case, size, DEFAULT_GIVEN)
        named = [n for n, uf in enumerate(files, 1) if uf.file_id in text]
        assert named == list(range(31 - len(named), 31)), size
        places = [text.index(files[n - 1].file_id) for n in named]
        assert places == sorted(places), "in upload order"
        left = 30 - len(named)
        if named:
            assert grouped(text) == ((left, 1, left) if left else None), size
        seen.add(left)
    assert 0 in seen and len(seen) > 5


@GIVEN
@ROWS
def test_no_grouped_line_when_every_file_is_named(rows, given):
    a_case = cases.crowded(rows)
    text = section(a_case, ROOMY, given)
    assert unnamed(text, a_case) == [] and grouped(text) is None


@GIVEN
def test_a_section_too_small_for_the_line_counts_the_files_in_the_marker(given):
    files = [file(n, n, output(n)) for n in range(1, 6)]
    a_case = case(9, files, [row(1, None)])
    text = section(a_case, 90, given)
    assert measure(text) <= 90 and grouped(text) is None
    # A step that searches counts its inferences among the items.
    assert f'<evidence_omitted count="{6 if given else 5}"' in text


@GIVEN
@ROWS
def test_the_head_and_the_part_held_back_are_those_of_the_text(rows, given):
    """The allocator floors on the head and records the rest as cut: both are
    read from the render that is returned, the second when a file is grouped."""
    a_case = _long_case(rows)
    a_case.uploaded_files += [file(900 + n, 82, output(900 + n, 600)) for n in (1, 2)]
    head: list[int] = []
    withheld: list[int] = []
    text = section(a_case, 3000, given, current_turn_head=head, withheld=withheld)
    assert grouped(text)
    start = text[: head[0]]
    assert start.count("<uploaded_file ") == 2 and "worker-902" in start
    assert start.endswith("</uploaded_file" + start.rsplit("</uploaded_file", 1)[1])
    whole = section(a_case, 10**7, given)
    assert withheld == [measure(whole) - measure(text)]


# --- The command beside a name -----------------------------------------------


def _name_line(text: str) -> str:
    return evidence._name_line(
        file(1, 1, text), cases.fence.PromptFence(cases.TOKEN), NO_TOOLS
    )


@pytest.mark.parametrize(
    "text, shown",
    [
        ("$ kubectl get pods\nNAME", "$ kubectl get pods"),
        ("Here it is:\n$ kubectl get pods\nNAME", "$ kubectl get pods"),
        ("Here\nit is:\n$ kubectl get pods", None),
        ("NAME READY\nweb-1 1/1", None),
        ("$ kubectl get pods \\\n  -n shop", None),
        ("$ " + "a" * 158 + "\nNAME", "$ " + "a" * 158),
        ("$ " + "a" * 159 + "\nNAME", None),
    ],
    ids=["first", "second", "third", "none", "goes on", "at 160", "over 160"],
)
def test_a_name_line_shows_the_command_whole_or_not_at_all(text, shown):
    line = _name_line(text)
    assert NOT_SHOWN in line and 'turn="1"' in line
    if shown is None:
        assert line.rstrip().endswith("/>") and "$" not in line
    else:
        assert f">\n{shown}\n  </uploaded_file" in line


#: No credential: the finder is asked where it hides this word.
_WORD = "hunter2" * 2
_COMMANDS = (
    "mysql -u root -p{} -h db.internal",
    "curl -u admin:{} https://api.example.com/v1/x",
    'curl -H "Authorization: Bearer {}" https://api.example.com',
    "export DB_PASSWORD={}",
    "PGPASSWORD={} psql -h db -U app",
    "psql postgres://app:{}@db.internal:5432/app",
    "sshpass -p {} ssh ops@host uptime",
    "kubectl create secret generic x --from-literal=password={}",
    "docker login -u me -p {} registry.example.com",
    "echo password: {}",
    "echo 'password: {}",
    'mysql --password="{}',
    "helm upgrade app ./chart --set db.password={}",
    "x --password={} and more words",
)


def _hidden(text: str, command: str) -> set[int]:
    """The places in *command* the finder hides, in *text*."""
    start = text.index(command)
    return {
        at - start
        for span in engine.read(text).spans
        for at in range(max(span.start, start), min(span.end, start + len(command)))
    }


@pytest.mark.security
@pytest.mark.parametrize("template", _COMMANDS)
def test_a_name_line_hides_what_the_file_hides(template):
    command = "$ " + template.format(_WORD)
    paste = f"Output:\n{command}\nNAME READY\n"
    in_file = _hidden(paste, command)
    assert in_file, "the finder hides it in the file"
    beside = _name_line("$ kubectl get pods\n")
    assert in_file <= _hidden(beside + _name_line(paste) + beside, command)


# --- The step that searches --------------------------------------------------


@pytest.fixture
def main_note(monkeypatch):
    """``main``'s words in the omission marker: its note, and so the room it takes,
    is the one thing that changed on this step."""
    marker = evidence._omitted_marker

    def as_on_main(*args, **kwargs):
        return marker(*args, **kwargs).replace(
            "this turn: see LISTED FILES.", "this turn; use search_file to reach it."
        )

    monkeypatch.setattr(evidence, "_omitted_marker", as_on_main)


def test_where_no_file_is_left_out_the_search_step_is_as_it_was(main_note):
    assert cases.recorded_sections() == ORACLE["recorded"]
    assert cases.built_sections() == ORACLE["built"]


def test_a_step_with_no_new_file_has_the_room_it_had(main_note):
    assert cases.empty_head_sections() == ORACLE["empty head"]


# --- The instructions --------------------------------------------------------

#: Wording that asked for data, or called it missing, without the list of files:
#: each held on ``main`` in some render.
_BEFORE = (
    "never call the user's data missing, incomplete or truncated",
    "missing data is neither a revision nor a false alarm",
    "or ask the user for them",
    "ask the user for it, with the file, window and command",
    "name the exact file, window and command you need",
    "When no evidence is available or relevant",
    "If evidence is missing: Use missing_critical_data",
    "If you need data not available from any source",
    "corrupted, incomplete, missing critical fields",
    "Identify data the new hypothesis requires that the pool doesn't yet cover",
    "ask the user with specifics",
    "the DR YAML hasn't come through yet",
    "persist after the structural index is evicted",
    "which is how a file uploaded this turn appears",
    "Prior files remain in <evidence_collected>",
)
_PROMPTS = [(s, m) for s in cases.STAGES for m in cases.MODES]

#: Every clause of LISTED FILES: in each prompt, with search_file, and without it.
_LISTED_FILES = (
    "LISTED FILES: <evidence_collected> lists files the user sent, by label;",
    "some are only counted (<earlier_files>, <evidence_omitted>).",
    "Each was received, shown or not.",
    "Before asking for data, look for it in the listed files.",
    "Shown: use it.",
    "Not shown:",
    "If the user says a new run printed the same, work from the earlier file.",
    "You may ask for a new run:",
    "say why the state may have changed.",
    "Unsure which file the user means: ask.",
)
_LISTED_FILES_SEARCH = (
    "read it with search_file by its id;",
    "ask the user only for what the search cannot return.",
    "A counted file's id: call search_file with any unlisted id; it returns the files"
    " it can read.",
)
_LISTED_FILES_ASK = (
    "say you have that file (its label, its turn if shown)",
    "and ask for the lines or field you need;",
    "a counted file may be the one: say so.",
)


@pytest.mark.parametrize("tools", cases.TOOL_SETS)
@pytest.mark.parametrize("stage, mode", _PROMPTS)
def test_the_instructions_ask_for_data_as_the_list_says(stage, mode, tools):
    prompt = " ".join(cases.fixed_prompt(stage, mode, tools).split())
    assert [words for words in _BEFORE if words in prompt] == []
    # A ban on a result cannot be followed: the model is told where to look first,
    # and may ask.
    assert "never ask for the same output again" not in prompt
    searches = "search_file" in cases.TOOL_SETS[tools]
    assert [c for c in _LISTED_FILES if prompt.count(c) != 1] == []
    assert [c for c in _LISTED_FILES_SEARCH if (c in prompt) is not searches] == []
    assert [c for c in _LISTED_FILES_ASK if (c in prompt) is searches] == []
    # The results can hold it: the model asks only when they do not.
    look = "look in <tool_results>; if not there, "
    for then in ("say you have that file", "see LISTED FILES."):
        assert (look + then in prompt) is (tools == "carried")
    assert prompt.count("look in <tool_results>") == 2 * (tools == "carried")
    if stage != "inquiry":
        assert (
            "ask for it, as LISTED FILES says, unless they say it printed the same, or"
            " the message itself holds the output or reports the state. Do NOT"
            in prompt
        )
    # It speaks of a file the context names, not of one it only counts.
    unstored = "A file named without it has no stored raw file: answer from its"
    assert (unstored in prompt) is (stage == "inquiry" and searches)
    assert "Acknowledge the gap" not in prompt
    # After a failed fix with no output the reply asks for the re-check; when the
    # message reports the state without data, the request is left to the engine.
    recheck = re.search(r"Without that output the fix may [^.]*\.", prompt)
    revises = stage == "treatment" and mode in ("triage", "directed_analysis")
    assert bool(recheck) is revises
    if revises:
        assert "ask for the re-check instead." in recheck[0]
        assert "set `system_state_report.request` to the output that would" in prompt


@pytest.mark.parametrize("tools", cases.TOOL_SETS)
def test_an_already_sent_claim_is_still_checked_before_agreeing(tools):
    prompt = " ".join(cases.fixed_prompt("cause", "triage", tools).split())
    assert "look for it among the listed files and cite its label" in prompt
    assert "A file not shown or only counted may be it: do as LISTED FILES" in prompt
    assert "If none can be it, say what you have and ask for it" in prompt


@pytest.mark.parametrize("tools", cases.TOOL_SETS)
def test_a_step_that_cannot_search_counts_in_the_text_it_shows(tools):
    """The step that searches is told to search first (the tool message), and
    keeps ``main``'s line."""
    prompt = " ".join(cases.fixed_prompt("cause", "triage", tools).split())
    line = prompt.split('- Count / "how many X" → ')[1].split(" read FILE SUMMARY")[0]
    ask = "ask the user for the raw lines"
    assert line == {
        "none": f"if all its text is shown, count there; else {ask}; AND",
        "carried": "if all its text is shown, count there; else take them from"
        f" <tool_results> if they are there, else {ask}; AND",
    }.get(tools, "call `search_file` for the authoritative count AND")


@pytest.mark.parametrize("tools", cases.TOOL_SETS)
def test_the_id_line_does_not_say_only_marked_items_can_be_read(tools):
    """A counted file carries no mark, and search_file reads it by its id."""
    prompt = " ".join(cases.fixed_prompt("cause", "triage", tools).split())
    line = re.search(r"When calling [^,]*search_file[^,]*, (.*?) marked `", prompt)
    assert bool(line) is ("search_file" in cases.TOOL_SETS[tools])
    if line:
        assert line[1] == "pass the id of an item"


#: Tokens added to every prompt since ``main``'s output was taken, on purpose: #3697's
#: rule on when to name an output. MITIGATION's also hold #3734's item on correcting
#: the problem statement and #3711's rule on what comes first. The cases hold no cause,
#: so MITIGATION's and TREATMENT's own texts end with the cause rules too (#3711).
ADDED_SINCE = 115
ADDED_TO_MITIGATION = 356
CAUSE_RULES = 2_466


def test_the_fixed_text_is_no_longer_than_it_was():
    now = cases.fixed_tokens()
    with_cause_rules = {
        f"{stage}/{mode}"
        for stage in ("mitigation", "treatment")
        for mode in ("triage", "directed_analysis")
    }
    longer = {
        (name, tools): count - ORACLE["fixed_tokens"][name][tools]
        for name, row_ in now.items()
        for tools, count in row_.items()
        if count
        > ORACLE["fixed_tokens"][name][tools]
        + ADDED_SINCE
        + ADDED_TO_MITIGATION * name.startswith("mitigation/")
        + CAUSE_RULES * (name in with_cause_rules)
    }
    assert longer == {}


def test_the_digest_counts_files_and_findings_and_keeps_pasted_text():
    files = [file(1, 1, output(1)), file(2, 2, output(2))]
    pasted = row(1, files[0], summary="The pool is at 20 of 20.")
    pasted.source_type = EvidenceSourceType.TEXT
    summary = _build_state_summary(case(3, files, [pasted]))
    assert "Evidence: 2 files received, 1 findings recorded" in summary
    assert "[text] The pool is at 20 of 20." in summary
