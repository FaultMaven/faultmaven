"""#3031: the key=value fallback keeps the lines it does not read as pairs.

Content most of which is ``Key=value`` (``systemctl show``) is read by the
config extractor's fallback, which kept only lines holding an ``=``: a paste
ending in ``ls`` / ``dpkg`` output lost that output without a word. Each such
line now opens the extract, ahead of the prompt's 4,000-character head cut,
at its upload line number (each secret masked), and
``file_meta`` names the ranges. Content with no dropped line is unchanged: the oracle is ``main``
at 8f4976019 run on the same inputs, less the fully-redacted warning and field
stage E of the redactor redesign dropped.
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
    UNPARSED_KIND_META_KEY,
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


def test_an_extract_of_secrets_only_opens_with_the_block():
    result = _extract("DB_PASSWORD=hunter2hunter2\nAPI_KEY=abcdefabcdef12\nls -l /etc")

    assert result.file_extract == (
        f"{HEADING} (1):\nline 3: ls -l /etc\n\n"
        "DB_PASSWORD: [REDACTED]\nAPI_KEY: [REDACTED]"
    )
    assert result.file_meta["dropped_lines"] == "3"


JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
    "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
)
PEM = [
    "-----BEGIN RSA PRIVATE KEY-----",
    "MIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo4lgOEePzNm0tRgeLezV6ffAt0gun",
    "VTLw7onLRnrq0/IzW7yWR7QkrmBL7jTKEn5u+qKhbwKfBstIs+bMY2Zkp18gnTxK",
    "-----END RSA PRIVATE KEY-----",
]
CONTAINER = "4f9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d3e2f1a0b9c8d7e6f5a4b3c2d1e0f9a"
KEPT = [
    f"Error: container {CONTAINER} exited",
    "Error: build failed at 9fceb02d0ae5" "98e95dc970b74767f19372d61af8",
]


@pytest.mark.parametrize(
    ("stray", "shown", "spans"),
    [
        (["sk-proj4f9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d3e2f1"], ["[REDACTED]"], 1),
        (PEM, ["[REDACTED]"] * 4, 1),
        ([f"Authorization: Bearer {JWT}"], ["Authorization: Bearer [REDACTED]"], 1),
        (
            ["conn: postgres://app:hunter2pass@db:5432/app"],
            ["conn: postgres://app:[REDACTED]@db:5432/app"],
            1,
        ),
        (
            ['"password": "hunter2"', "- password: hunter2"],
            ['"password": "[REDACTED]"', "- password: [REDACTED]"],
            2,
        ),
        (KEPT, KEPT, 0),
    ],
    ids=["sk_token", "pem_block", "bearer_jwt", "url_password", "password", "ids_kept"],
)
def test_dropped_lines_are_masked(stray, shown, spans):
    pairs = ["HOST=db", "DB_PASSWORD=s3cr3t-value"] + [f"K{i}=v" for i in range(4)]
    result = _extract("\n".join(pairs + stray) + "\n")

    lines = [f"line {n}: {line}" for n, line in enumerate(shown, 7)]
    assert result.file_extract.startswith(
        "\n".join([f"{HEADING} ({len(stray)}):", *lines]) + "\n\nHOST: db\n"
    )
    assert result.file_meta["secrets_redacted"] == 1 + spans  # the pair, the spans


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


@pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_a_secret_anchored_on_a_line_read_as_a_pair_is_masked(eol):
    # The secrets are found in the whole content: the PEM opens on a pair, and
    # the password's value sits on the line after its ``password=`` pair.
    pairs = [f"K{i}=v" for i in range(8)]
    pem = [f'PRIVATE_KEY="{PEM[0]}', *PEM[1:3], f'{PEM[3]}"']
    result = _extract(eol.join(pairs + pem + ["password=", "hunter2xyz"]) + eol)

    assert result.file_extract.startswith(
        f"{HEADING} (4):\nline 10: [REDACTED]\nline 11: [REDACTED]\n"
        'line 12: [REDACTED]"\nline 14: [REDACTED]\n\nK0: v\n'
    )
    assert result.file_meta["dropped_lines"] == "10-12, 14"
    # The key and the password: a secret in a pair and dropped lines is one
    assert result.file_meta["secrets_redacted"] == 2


def test_one_cut_over_the_block_and_the_config_counts_the_whole_cut():
    stray = [f"$ systemctl status exporter-{i:02d} --no-pager" for i in range(60)]
    pairs = [f"KEY_{i:04d}=/var/lib/exporter/state/{i:04d}/value" for i in range(600)]
    block = "\n".join(
        [f"{HEADING} (60):", *(f"line {n}: {s}" for n, s in enumerate(stray, 1))]
    )
    config = "\n".join(p.replace("=", ": ", 1) for p in pairs)
    assert len(block) > 2_000 and len(config) > MAX_STRUCTURAL_INDEX_CHARS

    extract = _extract("\n".join(stray + pairs) + "\n").file_extract

    whole = len(block) + 2 + len(config)
    assert extract.count("[Truncated ") == 1
    assert f"[Truncated {whole - 8_000} characters" in extract
    assert extract.startswith(block + "\n\nKEY_0000: ")
    assert len(extract) <= MAX_STRUCTURAL_INDEX_CHARS


def test_more_than_ten_ranges_are_named_ten_and_counted():
    content = "".join(f"K{i}=v\nstray {i}\n" for i in range(12))

    ranges = _extract(content).file_meta["dropped_lines"]

    assert ranges == ", ".join(str(n) for n in range(2, 21, 2)) + ", and 2 more"


@pytest.mark.parametrize("name", sorted(json.loads(ORACLE.read_text())["cases"]))
def test_content_with_no_dropped_line_or_kept_whole_is_unchanged(name):
    case = json.loads(ORACLE.read_text())["cases"][name]

    result = _extract(case["content"])
    # The kind is for the log line and is never stored (#3624).
    result.file_meta.pop(UNPARSED_KIND_META_KEY, None)
    assert result.to_json() == case["result"]
