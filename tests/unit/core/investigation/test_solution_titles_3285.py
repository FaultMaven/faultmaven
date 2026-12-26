"""A solution's title is its type's label and the start of its text (#3285).

``SolutionType`` is a ``str`` enum, and an f-string of a member gives its
name. Rows titled that way are stored, so every reader shows them through
``solution_display_title``.
"""

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.core.investigation import terminal_transitions as tt
from faultmaven.core.investigation.milestone_engine.cause_state import (
    _get_solution_summary,
)
from faultmaven.core.investigation.schemas import InvestigationResponse_Diagnosis
from faultmaven.modules.case.contracts import (
    Solution,
    SolutionType,
    solution_display_titles,
    solution_title,
)
from faultmaven.modules.case.domain.models import solution as solution_module
from faultmaven.modules.knowledge.domain.models.conversion import CaseConversionRequest
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.case_builders import investigating_case
from tests.unit.core.investigation import (
    test_declined_resolution_binds_the_model_1895 as t1895,
)

pytestmark = pytest.mark.unit

_CONFIG, _WORKAROUND = SolutionType.CONFIG_CHANGE, SolutionType.WORKAROUND
_POOL = "Raise max_connections to 100"
_URL = "https://example.com/"
_ROLLOUT = "kubectl rollout restart deploy/api"


def _stored(text, kind=_CONFIG, title=None, **fields):
    """A row titled as older cases store it, unless ``title`` is given."""
    return Solution(
        solution_type=kind,
        title=title or f"Solution: SolutionType.{kind.name}",
        immediate_action=text,
        **{"commands": ["true"], **fields},
    )


def _case_with(*solutions):
    case = investigating_case(current_turn=3)
    case.solutions = list(solutions)
    return case


async def test_the_solutions_step_mints_titles_a_reader_can_tell_apart():
    engine, case = t1895._engine(), investigating_case(current_turn=3)
    texts = ("Restart **pgbouncer**, then retry", "Route reads to the replica")
    response = InvestigationResponse_Diagnosis.model_validate(
        {
            "agent_response": "Two ways to relieve it.",
            "state_updates": {
                "solutions_to_add": [
                    {
                        "description": text,
                        "solution_type": "workaround",
                        "estimated_impact": "relief",
                        "risks": "low",
                    }
                    for text in texts
                ]
            },
        }
    )
    engine.generator.generate_structured_output = AsyncMock(return_value=response)
    await engine.process_turn(case=case, user_message="now what?", redaction_ctx=None)
    assert [s.title for s in case.solutions] == [
        "Workaround: Restart pgbouncer, then retry",
        "Workaround: Route reads to the replica",
    ]
    assert (
        "- **Solutions on record**: Workaround: Restart pgbouncer, then retry; "
        "Workaround: Route reads to the replica\n"
    ) in tt.assess_close_summary(case).message


@pytest.mark.parametrize(
    "text, excerpt",
    [
        (f"\n  {_POOL}   now \nthen restart", f"{_POOL} now"),
        (f"```bash\n{_ROLLOUT}\n```", _ROLLOUT),
        ("## Raise the limit\n1. edit it", "Raise the limit"),
        ("- **Raise** the *pool* limit", "Raise the *pool* limit"),
        ("1. > **Set `max_connections`:** 100", "Set max_connections: 100"),
        ("---\nDelete *.log and *.tmp files", "Delete *.log and *.tmp files"),
        ("Delete `*.log*` under __init__.py", "Delete *.log* under __init__.py"),
        ("Set max_connections and pool_size", "Set max_connections and pool_size"),
        ("word " * 40, "word " * 15 + "word…"),
        ("x" * 80, "x" * 80),
        ("x" * 300, "x" * 80 + "…"),
        ("x" * 79 + ", then y", "x" * 79 + "…"),
        (f"Run {_URL}{'a' * 200}", f"Run {_URL}{'a' * 56}…"),
        ("将 " + "重启连接池" * 30, "将 " + "重启连接池" * 15 + "重启连…"),
        ("**Run `systemctl restart x`** now", "Run systemctl restart x now"),
    ],
)
def test_the_excerpt_is_the_first_line_that_says_something(text, excerpt):
    assert solution_title(_CONFIG, text) == f"Config change: {excerpt}"


@pytest.mark.parametrize(
    "text, stated",
    [
        *(
            (text, text)
            for text in (
                "Delete /var/log/*old* files",
                "rm -rf /tmp/*cache* now",
                "Remove cache/*tmp and logs/*",
                "Set _id and _rev_ fields",
                "Copy **/*.py and **/*.js to src/**",
                "Delete **old**.log and **tmp/** first",
                "* * * * * /opt/backup.sh",
                "* 5 * * MON /opt/backup.sh",
                "* 5 * * *",
                "> /var/log/app.log",
                "Exclude **/node_modules** from the sync",
                "Exclude src/**test** from the sync",
                "Include ** except build** in the sync",
                "Exclude **.log and cache** from the sync",
                "Pass **retry_opts so the delay is 2 ** attempt",
                "Bind to fe80::",
            )
        ),
        ("Use `**kwargs**` here", "Use **kwargs** here"),
        ("Pass `a** b` to **it**", "Pass a** b to it"),
        ("Pass **opts to `cp src** dst`", "Pass **opts to cp src** dst"),
        ("Run `rm -rf **build** dist`", "Run rm -rf **build** dist"),
        ("Use ``x **kwargs** y``", "Use x **kwargs** y"),
        ("Use ``a` **b** c`` now", "Use a **b** c now"),
        ("```sh\nkill `pidof x` **y**\n```", "kill `pidof x` **y**"),
        ("```\n> app.log\n```", "> app.log"),
        ("- ```yaml\n  - name: x\n  ```", "- name: x"),
        (f"> ```bash\n> {_ROLLOUT}\n> ```", _ROLLOUT),
        (f"> ~~~bash\n> {_ROLLOUT}\n> ~~~", _ROLLOUT),
        (f"- > ```bash\n  > {_ROLLOUT}\n  > ```", _ROLLOUT),
    ],
)
def test_the_excerpt_keeps_every_name_path_glob_and_command(text, stated):
    assert solution_title(_CONFIG, text) == f"Config change: {stated}"


@pytest.mark.parametrize("text", ["x" + "`" * 1000, "**a " * 1000, "1. " * 1000])
def test_no_pattern_reads_a_long_line_whole(text, monkeypatch):
    """A pattern's cost is bounded by what it is given, whatever the text."""
    read = []

    def _recorded(pattern):
        def _call(name):
            def _run(*args):
                read.append(len(args[-1]))
                return getattr(pattern, name)(*args)

            return _run

        return SimpleNamespace(sub=_call("sub"), fullmatch=_call("fullmatch"))

    for name, value in list(vars(solution_module).items()):
        if isinstance(value, re.Pattern):
            monkeypatch.setattr(solution_module, name, _recorded(value))
    solution_title(_CONFIG, text)
    assert read and max(read) <= 400


_STUCK = "Restart the orders service pods that are stuck in the namespace "


@pytest.mark.parametrize(
    "texts, excerpts",
    [
        (
            [f"Run {_URL}{x * 200}" for x in "ab"],
            [f"Run {_URL}{x * 56}…" for x in "ab"],
        ),
        (
            [f"{_STUCK}{x}-production-us-east-1" for x in ("payments", "checkout")],
            [f"{_STUCK}{x}-product…" for x in ("payments", "checkout")],
        ),
    ],
    ids=["urls", "namespaces"],
)
def test_texts_that_differ_within_the_excerpt_read_differently(texts, excerpts):
    titles = "; ".join(f"Config change: {e}" for e in excerpts)
    message = tt.assess_close_summary(_case_with(*map(_stored, texts))).message
    assert f"- **Solutions on record**: {titles}\n" in message


@pytest.mark.parametrize("text", [None, "", " \n ", "```\n```"])
def test_with_no_text_the_title_is_the_label(text):
    assert solution_title(_CONFIG, text) == "Config change"


def test_the_longest_title_fits_the_column():
    title = solution_title(SolutionType.INFRASTRUCTURE, "y" * 2000)
    assert _stored("y" * 2000, title=title).title == title


def test_the_list_names_one_fix_once_and_numbers_what_repeats():
    long = "Raise the pool limit " * 6
    titles = solution_display_titles(
        [
            _stored(_POOL),
            _stored(_POOL, title=f"Config change: {_POOL}"),
            _stored(None, _WORKAROUND),
            _stored(None, _WORKAROUND),
            _stored(long + "on db-1"),
            _stored(long + "on db-2"),
            _stored("a", title="Untitled solution"),
            _stored("b", title="Untitled solution"),
            _stored("c", title="Fail over to the standby"),
        ]
    )
    cut = "Raise the pool limit " * 3 + "Raise the pool li…"
    assert titles == [
        f"Config change: {_POOL}",
        "Workaround 1",
        "Workaround 2",
        f"Config change 1: {cut}",
        f"Config change 2: {cut}",
        "Untitled solution 1",
        "Untitled solution 2",
        "Fail over to the standby",
    ]


def test_a_hand_written_title_stands():
    case = _case_with(_stored(_POOL, title="Fail over to the standby"))
    assert _get_solution_summary(case) == "Fail over to the standby"
    block = ReportGenerationService._format_solution_block(
        MagicMock(), case.solutions[0], 1
    )
    assert block[0] == "**1. Fail over to the standby**\n"


async def test_no_reader_of_a_stored_row_names_the_enum_member():
    case = _case_with(_stored(_POOL))
    title = f"Config change: {_POOL}"
    assert f"- **Solutions on record**: {title}\n" in (
        tt.assess_close_summary(case).message + "\n"
    )
    # Its own text first, uncut by the title; the label only with no text.
    assert _get_solution_summary(case) == _POOL
    assert _get_solution_summary(_case_with(_stored(None))) == "Config change"
    # The heading is the label: the text is printed right below it.
    block = ReportGenerationService._format_solution_block(
        MagicMock(), case.solutions[0], 1
    )
    assert block == ["**1. Config change**\n", f"{_POOL}\n"]
    (source,) = CaseConversionRequest.from_case(case).proposed_solutions
    assert f"Solution: {title}" in source.splitlines()
    kb = MagicMock(search_by_text=AsyncMock(return_value=[]))
    await tt._find_similar_runbooks_for_case(case, kb, {"scope": "global"})
    assert kb.search_by_text.await_args.kwargs["query_text"].endswith(f" | {title}")
