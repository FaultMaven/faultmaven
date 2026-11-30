"""#3031: the key=value fallback keeps the lines it does not read as pairs.

Content most of which is ``Key=value`` (``systemctl show``) is read by the
config extractor's fallback, which kept only lines holding an ``=``: a paste
ending in ``ls`` / ``dpkg`` output lost that output without a word. Each such
line now opens the extract, ahead of the prompt's 4,000-character head cut,
at its upload line number (a secret value redacted), and ``file_meta`` names
the ranges. Content with no dropped line is unchanged: the oracle is ``main``
at 8f4976019 run on the same inputs.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from faultmaven.core.investigation.prompts.templates.assembly import (
    get_prompt_for_case,
)
from faultmaven.modules.case.contracts import (
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
    UploadedFile,
)
from faultmaven.modules.preprocessing.extractors.config_extractor import (
    StructuredConfigExtractor,
)
from faultmaven.modules.preprocessing.extractors.utils import (
    MAX_STRUCTURAL_INDEX_CHARS,
    UNPARSED_META_KEY,
)
from tests.case_builders import investigating_case

pytestmark = pytest.mark.unit

ORACLE = Path(__file__).parent / "fixtures" / "kv_unchanged_oracle_3031.json"
HEADING = "Lines not read as key=value pairs"

PAIRS = [f"Setting{i:03d}=inactive-{i:03d}-xxxxxxxx" for i in range(248)]
TAIL = [
    "$ ls -l /usr/local/bin/billing-exporter",
    "ls: cannot access '/usr/local/bin/billing-exporter': No such file or directory",
    "$ ls -l /etc/systemd/system/billing-exporter.service",
    "-rw-r--r-- 1 root root 412 Nov 28 09:14 /etc/systemd/system/billing-exporter.service",
    "$ dpkg -L billing-exporter",
    "/.",
    "/opt",
    "/opt/billing-exporter",
    "/opt/billing-exporter/bin",
    "/opt/billing-exporter/bin/billing-exporter",
    "/lib/systemd/system/billing-exporter.service",
    "/usr/share/doc/billing-exporter",
    "/usr/share/doc/billing-exporter/changelog.gz",
    "$ dpkg -s billing-exporter | head -2",
    "Package: billing-exporter",
]
ISSUE_SHAPE = "\n".join(PAIRS + TAIL) + "\n"


def _extract(content: str):
    return StructuredConfigExtractor().extract(content)


def test_the_issue_shape_keeps_every_dropped_line_at_its_line_number():
    result = _extract(ISSUE_SHAPE)

    expected = [f"{HEADING} (15):"] + [
        f"line {n}: {line}" for n, line in enumerate(TAIL, 249)
    ]
    assert result.file_extract.startswith("\n".join(expected) + "\n\nSetting000: ")
    assert result.file_meta["dropped_lines"] == "249-263"
    assert UNPARSED_META_KEY not in result.file_meta
    assert result.file_meta["total_keys"] == 248


@pytest.mark.parametrize("as_evidence", [False, True], ids=["upload", "evidence"])
def test_the_model_prompt_carries_the_dropped_lines(as_evidence):
    upload = UploadedFile(
        file_id="file_3031aaaaaaaa",
        filename="paste.txt",
        size_bytes=len(ISSUE_SHAPE),
        content_type="text/plain",
        uploaded_at_turn=8,
        upload_source="paste",
        data_type="structured_config",
        summary="systemctl show output",
        structural_index=_extract(ISSUE_SHAPE).to_json(),
    )
    row = Evidence(
        evidence_id="ev_3031aaaaaaaa",
        source_file_id=upload.file_id,
        summary="systemctl show output",
        category=EvidenceCategory.SYMPTOM_EVIDENCE,
        source_type=EvidenceSourceType.CONFIGURATION,
        primary_purpose="Test",
        collected_by="user_3031",
        collected_at_turn=8,
    )
    case = investigating_case(
        case_id="case_3031aaaaaaaa",
        user_id="user_3031",
        enterprise_id="org_3031",
        statement="billing exporter is not running",
        uploaded_files=[upload],
        evidence=[row] if as_evidence else [],
        current_turn=9,
    )

    prompt = get_prompt_for_case(case, "what does the paste show?")

    for n, line in enumerate(TAIL, 249):
        assert f"line {n}: {line}" in prompt
    assert "dropped_lines=249-263" in prompt


def test_the_fully_redacted_extract_opens_with_the_block():
    result = _extract("DB_PASSWORD=hunter2hunter2\nAPI_KEY=abcdefabcdef12\nls -l /etc")

    assert result.file_extract == (
        f"{HEADING} (1):\nline 3: ls -l /etc\n\n"
        "[WARNING: Fully Redacted Config - No structural metadata available]\n\n"
    )
    assert result.file_meta["fully_redacted"] is True
    assert result.file_meta["dropped_lines"] == "3"


def test_a_dropped_secret_is_redacted_by_the_extractor_detectors():
    token = "8f3k2j4h5g6f7d8s9a0q1w2e3r4t5y6u"
    result = _extract(
        "HOST=db\nDB_PASSWORD=s3cr3t-value\nPORT=5432\nMODE=prod\n"
        f"password: hunter2\nAuthorization: Bearer {token}\nUser-Agent: curl/8.4\n"
    )

    assert result.file_extract.startswith(
        f"{HEADING} (3):\nline 5: password: [REDACTED]\n"
        "line 6: Authorization: [REDACTED]\nline 7: User-Agent: curl/8.4\n\n"
    )
    assert "hunter2" not in result.file_extract
    assert token not in result.file_extract
    assert result.file_meta["secrets_redacted"] == 3  # the pair and two lines


@pytest.mark.parametrize(
    ("content", "block", "ranges"),
    [
        ("A=1\nstray one\nB=2\n", "line 2: stray one", "2"),
        ("[svc]\nA=1\n  indented stray\nB=2\n", "line 3:   indented stray", "3"),
        (
            "A=1\nB=2\nC=3\nD=4\nE=5\nF=6\n" + "".join(f"s{i}\n" for i in range(5)),
            "\n".join(f"line {7 + i}: s{i}" for i in range(5)),
            "7-11",
        ),
    ],
    ids=["between_pairs", "in_a_section", "just_under_half"],
)
def test_dropped_lines_where_they_fall(content, block, ranges):
    result = _extract(content)

    assert f"):\n{block}\n\n" in result.file_extract
    assert result.file_extract.startswith(HEADING)
    assert result.file_meta["dropped_lines"] == ranges
    assert UNPARSED_META_KEY not in result.file_meta


def test_the_block_sits_inside_the_extract_budget():
    pairs = [f"KEY_{i:04d}=/var/lib/exporter/state/{i:04d}/value" for i in range(600)]
    result = _extract("$ systemctl show exporter\n" + "\n".join(pairs) + "\n")

    assert result.file_extract.startswith(
        f"{HEADING} (1):\nline 1: $ systemctl show exporter\n\nKEY_0000: "
    )
    assert len(result.file_extract) <= MAX_STRUCTURAL_INDEX_CHARS
    assert "[Truncated " in result.file_extract


def test_more_than_ten_ranges_are_named_ten_and_counted():
    content = "".join(f"K{i}=v\nstray {i}\n" for i in range(12))

    ranges = _extract(content).file_meta["dropped_lines"]

    assert ranges == ", ".join(str(n) for n in range(2, 21, 2)) + ", and 2 more"


@pytest.mark.parametrize("name", sorted(json.loads(ORACLE.read_text())["cases"]))
def test_content_with_no_dropped_line_or_kept_whole_is_unchanged(name):
    case = json.loads(ORACLE.read_text())["cases"][name]

    assert _extract(case["content"]).to_json() == case["result"]
