"""Built cases for the evidence fill (#3683), and what ``main`` gave for them.

``evidence_fill_oracle_3683.json`` holds ``captured()`` as ``main`` gave it at
aec0780af: run there, with this file copied into a ``git archive`` extract of
that commit, by ``python -m
tests.unit.core.investigation.prompts.evidence_fill_cases_3683 OUT.json``.
Nothing in it is typed by hand.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Optional
from unittest.mock import patch

from freezegun import freeze_time

from faultmaven.core.investigation.prompts import fence
from faultmaven.core.investigation.prompts.context_builder import evidence
from faultmaven.core.investigation.prompts.templates.assembly import (
    get_prompt_for_case,
)
from faultmaven.core.investigation.prompts.templates.tool_text import (
    NO_TOOLS,
    GivenTools,
)
from faultmaven.modules.case.contracts import (
    Evidence,
    MitigationRecord,
    ProblemStatus,
    UploadedFile,
)
from faultmaven.utils.token_estimation import estimate_tokens
from tests.case_builders import inquiry_case, investigating_case
from tests.eval.prompt_composition import replay
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN

HERE = pathlib.Path(__file__).resolve().parent
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
TOKEN = replay.FENCE
#: From one item up, past the size at which every file fits.
ALLOTMENTS = range(1000, 9000, 250)


def count(text: str) -> int:
    return estimate_tokens(text, provider="openai", model="gpt-4")


def measure(text: str) -> int:
    """As the prompt's assembly measures a piece."""
    return count(text) + 1


def file(n: int, turn: int, text: str, *, stored: bool = True, **fields):
    """The ``n``-th file, a paste unless ``fields`` say otherwise."""
    fields.setdefault("filename", f"pasted-content-20261130T{n:06d}Z.txt")
    fields.setdefault("upload_source", "text_paste")
    return UploadedFile(
        file_id=f"file_{n:012x}",
        size_bytes=len(text),
        uploaded_at_turn=turn,
        uploaded_at=NOW - timedelta(days=1) + timedelta(minutes=n),
        storage_ref=f"files/{n}" if stored else None,
        structural_index=text,
        data_type="logs",
        **fields,
    )


def output(n: int, chars: int = 400, command: str = "") -> str:
    """Command output whose lines are all different, about ``chars`` long."""
    lines = [f"Here is output {n}:"] + ([f"$ {command}"] if command else [])
    lines += [
        f"10:00:{i:02d} worker-{n} handled request {i:05d} in {i % 9} ms"
        for i in range(max(1, chars // 50))
    ]
    return "\n".join(lines)


def row(n: int, source: Optional[UploadedFile], turn: int = 1, **fields) -> Evidence:
    """An evidence row citing ``source``; the engine's own inference without."""
    return Evidence(
        evidence_id=f"ev_{n:012x}",
        source_file_id=source.file_id if source else None,
        source_type="logs" if source else "engine_inference",
        category="symptom_evidence",
        primary_purpose="Shows the symptom",
        summary=fields.pop("summary", f"Finding {n}: requests fail on worker-{n}."),
        collected_by="engine",
        collected_at=NOW - timedelta(hours=1),
        collected_at_turn=turn,
        **fields,
    )


def case(turn: int, files: list, rows: list = ()):
    return investigating_case(
        case_id="case_3683aaaaaaaa",
        symptom="Checkout is down",
        current_turn=turn,
        uploaded_files=list(files),
        evidence=list(rows),
    )


def section(
    a_case,
    allotment: int,
    given: GivenTools = NO_TOOLS,
    *,
    mode: str = "directed_analysis",
    head_limit: Optional[int] = None,
    **options,
) -> str:
    """The evidence section, as the prompt's assembly has it rendered."""
    with freeze_time(NOW):
        return evidence._render_evidence_block(
            a_case,
            fence.PromptFence(TOKEN),
            processing_mode=mode,
            token_budget=allotment,
            head_limit=head_limit or allotment,
            measure=measure,
            given_tools=given,
            **options,
        )


def crowded(rows: bool):
    """Files of every kind a step can show, on a turn that carries two and
    sends an earlier one again; with the rows that cite them, or before the
    first row."""
    capture = "# Status\n" + "\n".join(
        f"\n## Panel {i}\nvalue {i}: {'pool full' if i == 9 else 'ok'}\n" + "x " * 200
        for i in range(12)
    )
    files = [
        file(1, 1, output(1, 900, "kubectl get pods")),
        file(2, 2, output(2, 9000)),
        file(3, 2, output(3, 6000), stored=False),
        file(4, 3, capture, stored=False, filename="page-capture-20261130T000004Z.txt"),
        file(5, 4, output(5), filename="nginx.log", upload_source="file_upload"),
        file(6, 5, output(6, 1500), stored=False),
        file(7, 6, output(7, 700)),
        file(8, 9, output(8, 1200)),
        file(9, 9, output(9, 9000)),
    ]
    files[3].upload_source = "page_capture"
    files[6].mark_resubmitted(9)
    cited = [
        row(1, files[0], extract="10:00:01 worker-1 handled request 00001 in 1 ms"),
        row(2, files[1], turn=2, extract="10:00:02 worker-2 handled request 00002"),
        row(3, files[2], turn=3),
        row(4, files[3], turn=4),
        row(5, files[0], turn=5),
        row(7, files[6], turn=7),
    ] + [row(20 + i, None, turn=i) for i in range(1, 8)]
    return case(9, files, cited if rows else [])


def grouped(text: str) -> Optional[tuple[int, int, int]]:
    """The grouped line's count, first and last turn."""
    found = re.findall(
        r'<earlier_files count="(\d+)" first_turn="(\d+)" last_turn="(\d+)"', text
    )
    assert len(found) <= 1
    return tuple(map(int, found[0])) if found else None


def unnamed(text: str, a_case) -> list[UploadedFile]:
    """The case's files whose id is nowhere in the section."""
    return [uf for uf in a_case.uploaded_files if uf.file_id not in text]


def _digest(text: str) -> int:
    """A number, because the secret scan flags quoted hashes."""
    return int(hashlib.sha256(text.encode()).hexdigest()[:12], 16)


def recorded_sections() -> dict[str, int]:
    """The evidence section of each recorded directed-analysis step that can
    search."""
    record = replay.load_json("recorded_case.json")
    found = {}
    for turn in replay.TURNS:
        moment = replay.case_at(turn, record)
        if replay.mode_of(moment) == "directed_analysis":
            prompt = replay.prompt_for(moment, replay.WITH_TOOLS)
            body = re.search(
                rf'<evidence_collected fence="{TOKEN}">.*</evidence_collected fence="{TOKEN}">',
                prompt,
                re.S,
            )
            found[str(turn)] = _digest(body.group())
    return found


def built_sections() -> dict[str, dict[str, int]]:
    """The same step's section on the built cases, at each allotment that leaves
    no file out."""
    found: dict[str, dict[str, int]] = {"with rows": {}, "before the first row": {}}
    for name, sections in found.items():
        a_case = crowded(rows=name == "with rows")
        for allotment in ALLOTMENTS:
            text = section(
                a_case, allotment, DEFAULT_GIVEN, user_query="is the pool full?"
            )
            if not unnamed(text, a_case):
                sections[str(allotment)] = _digest(text)
    return found


def empty_head_sections() -> dict[str, dict[str, int]]:
    """The same step's section on two cases with no file sent this turn, where it
    leaves no file out: each size at which it changes, with what it then is."""
    files = [file(1, 1, output(1)), file(2, 2, output(2))]
    inferences = [row(n, None, turn=n) for n in range(1, 7)]
    cited = [row(n, files[n % 2], turn=n) for n in range(1, 7)]
    found: dict[str, dict[str, int]] = {"no file": {}, "two files": {}}
    for name, a_case in zip(found, (case(9, [], inferences), case(9, files, cited))):
        last = None
        for allotment in range(100, 1100):
            text = section(a_case, allotment, DEFAULT_GIVEN)
            digest = None if unnamed(text, a_case) else _digest(text)
            if digest and digest != last:
                found[name][str(allotment)] = digest
            last = digest
    return found


#: The tool sets a turn can be given, and the answer that carries the results of
#: tools that ran before it.
TOOL_SETS = {
    "default": DEFAULT_GIVEN,
    "no knowledge base": DEFAULT_GIVEN - {"kb_qa"},
    "no deep analysis": DEFAULT_GIVEN - {"deep_analysis"},
    "search_file alone": frozenset({"search_file"}),
    "reclassify": DEFAULT_GIVEN | {"reclassify_evidence"},
    "none": NO_TOOLS,
    "carried": NO_TOOLS,
}
MODES = ("triage", "directed_analysis", "knowledge_query", "agent_meta")
STAGES = ("inquiry", "symptom", "cause", "mitigation", "treatment")


def fixed_prompt(stage: str, mode: str, tools: str) -> str:
    """A prompt on a case that holds nothing: what it says is fixed text."""
    if stage == "inquiry":
        a_case = inquiry_case(case_id="case_3683aaaaaaaa", current_turn=3)
    else:
        status = None if stage == "symptom" else ProblemStatus.VERIFIED
        a_case = investigating_case(
            case_id="case_3683aaaaaaaa", current_turn=3, problem_status=status
        )
    if stage == "mitigation":
        a_case.progress.mitigation = MitigationRecord(proposed_at_turn=2, accepted=True)
    if stage == "treatment":
        a_case.progress.solution_accepted = True
    with freeze_time(NOW), patch.object(fence, "mint_token", lambda: TOKEN):
        return get_prompt_for_case(
            a_case,
            "What next?",
            processing_mode=mode,
            given_tools=TOOL_SETS[tools],
            gathered_results=("one line",) if tools == "carried" else (),
        )


def fixed_tokens() -> dict[str, dict[str, int]]:
    return {
        f"{stage}/{mode}": {
            tools: count(fixed_prompt(stage, mode, tools)) for tools in TOOL_SETS
        }
        for stage in STAGES
        for mode in MODES
    }


def captured() -> dict:
    return {
        "recorded": recorded_sections(),
        "built": built_sections(),
        "empty head": empty_head_sections(),
        "fixed_tokens": fixed_tokens(),
    }


if __name__ == "__main__":
    from tests import offline_tiktoken

    offline_tiktoken.install()
    pathlib.Path(sys.argv[1]).write_text(json.dumps(captured(), indent=1) + "\n")
