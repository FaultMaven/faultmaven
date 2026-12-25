"""#3179: a config's fallbacks and small-file passthrough store its secrets redacted.

The config extractor's secret redaction is always-on, but every route that
stored the upload in place of its extract skipped it: the unparsed route, the
timeout, busy and error fallbacks, and the small-file passthrough. Each now
stores the upload through ``kept_upload`` when the extractor declares
``REDACTS_SECRETS``: every span the shared grammar finds in the text kept is
``[REDACTED]``, the rest as uploaded. A non-declaring extractor's routes are
byte-identical to ``main`` at ``068799b8a``: the oracle digests below were
captured by running these drivers there.
"""

from __future__ import annotations

import hashlib
import json
import random
import string
import threading

import pytest

from faultmaven.container.providers.infrastructure import create_extractors
from faultmaven.infrastructure import worker_process
from faultmaven.infrastructure.security.secrets import reading
from faultmaven.infrastructure.security.secrets.engine import Reading, Span
from faultmaven.infrastructure.security.secrets.reading import WINDOW_CHARS
from faultmaven.models.api import ClassificationResult, DataType
from faultmaven.modules.preprocessing import preprocessing_service as ps
from faultmaven.modules.preprocessing.classifier import DataClassifier
from faultmaven.modules.preprocessing.extractors import (
    CommandOutputExtractor,
    StructuredConfigExtractor,
    utils,
)
from faultmaven.modules.preprocessing.extractors.utils import (
    MAX_STORED_EXTRACT_CHARS,
    WITHHELD,
    cut_to_budget,
    kept_upload,
    unparsed_preview,
)

pytestmark = pytest.mark.unit

TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
VALUE_A = "hunter2xyz"


def _table(rows: int) -> str:
    lines = [
        "NAME                    TYPE           CLUSTER-IP     EXTERNAL-IP   PORT(S)"
    ]
    lines += [
        f"svc-{i:04d}-backend        ClusterIP      10.96.0.{i % 250:<3}    <none>"
        f"        {8000 + i}/TCP"
        for i in range(rows)
    ]
    return "\n".join(lines) + "\n"


#: Past the stored bound and its margins, a secret at each end.
BIG = f"api_token: {TOKEN}\n" + _table(1600) + f"password: {VALUE_A}\n"
SMALL = f"2026-11-08T10:00:00Z auth ok token={TOKEN}\npassword: {VALUE_A}\n"
FAILURE = f"bad line: password: {VALUE_A} near api_token={TOKEN}"


def _service(classifier=None) -> ps.PreprocessingService:
    return ps.PreprocessingService(
        classifier=classifier or DataClassifier(), **create_extractors()
    )


async def _route(route: str, extractor, content: str, monkeypatch):
    """The extraction ``route`` gives ``content``: ``unparsed`` through the
    real worker, the others with the worker's end stubbed or the slots held."""
    if route == "busy":
        monkeypatch.setattr(ps, "TIER1_SLOTS", 1)
        monkeypatch.setattr(ps, "_tier1_slots_state", None)
        monkeypatch.setattr(ps, "TIER1_SLOT_WAIT_SECONDS", 0)
        await ps._tier1_slots().acquire("someone-else")
    elif route != "unparsed":
        end = {
            "timeout": worker_process.WorkerEnd(
                timed_out=True, phase="work", bound="work"
            ),
            "error": worker_process.WorkerEnd(failure=FAILURE),
        }[route]

        async def run(*args, **kwargs):
            return end

        monkeypatch.setattr(worker_process, "run", run)
    try:
        return await _service()._extract_with_timeout(
            extractor, content, "upload.txt", principal="u1"
        )
    finally:
        if route == "busy":
            ps._tier1_slots().release("someone-else")


def _stored(extraction) -> tuple[str, dict]:
    """The text the store keeps, and the extraction's metadata."""
    capped = ps._cap_stored_extract(extraction)
    payload = capped.metadata.get("extract_result_json")
    text = json.loads(payload)["file_extract"] if payload else capped.content
    return text, capped.metadata


def _digest(*parts) -> str:
    blob = json.dumps(parts, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()


class _Uncertain:
    """A classifier whose verdict is uncertain: a config guess by default."""

    def __init__(self, guess=DataType.STRUCTURED_CONFIG, suggested=None):
        self.guess, self.suggested = guess, suggested

    def classify(self, filename, content, **kwargs):
        return ClassificationResult(
            data_type=self.guess,
            confidence=0.3,
            source="rule_based",
            classification_failed=True,
            suggested_types=self.suggested,
        )


async def _passthrough(content: str, classifier=None, override=None):
    result = await _service(classifier).classify_and_extract(
        content=content, filename="unit.txt", principal="u1", user_override=override
    )
    meta = {k: v for k, v in result.extraction_metadata.items()}
    meta.pop("evidence_metadata")
    return result.structural_index, result.extraction_method, meta


#: Captured on ``main`` at ``068799b8a`` by running ``_oracle_digests``.
ORACLE = {
    "unparsed": "73059f68ae2991bc618955bf3cb3e34bb8f1576931cee1c7b096815829f924bc",
    "timeout": "24a0c39e5fe11f636267d4490d68765a243e80047babfd5aa2afaaf952f70c45",
    "busy": "4031b923abed0ccece08d3b2a3673bfec49470cc68a5f8443b3c00e030367121",
    "error": "1e225828bff4a0bc4f8639a621d63e948c8ea70a2ebf4fbe7fe561701f389886",
    "passthrough": "cf9b2c773410eebd4ae0fb9caeb29f23e1ff502627a332427fdb731bbf7b75bc",
    "uncertain-non-config": (
        "cf9b2c773410eebd4ae0fb9caeb29f23e1ff502627a332427fdb731bbf7b75bc"
    ),
}


async def _oracle_digests(monkeypatch) -> dict[str, str]:
    digests = {}
    for route in ("unparsed", "timeout", "busy", "error"):
        with monkeypatch.context() as patched:
            stored = _stored(
                await _route(route, CommandOutputExtractor(), BIG, patched)
            )
        digests[route] = _digest(*stored)
    digests["passthrough"] = _digest(
        *await _passthrough(SMALL, override=DataType.LOGS_AND_ERRORS)
    )
    # Uncertain, with no config among its guess and suggestions (#3251).
    digests["uncertain-non-config"] = _digest(
        *await _passthrough(
            SMALL,
            _Uncertain(
                DataType.LOGS_AND_ERRORS,
                [DataType.LOGS_AND_ERRORS, DataType.METRICS_AND_PERFORMANCE],
            ),
        )
    )
    return digests


class TestANonDeclaringExtractorIsUnchanged:
    async def test_every_route_matches_main(self, monkeypatch):
        assert await _oracle_digests(monkeypatch) == ORACLE


REPEATED_KEY_YAML = (
    "".join(f"key{i}: v{i}\n" for i in range(250))
    + f"key1: again\ngithub_token: {TOKEN}\npassword: {VALUE_A}\n"
)
PROSE_THEN_PAIRS = (
    "".join(f"this is prose line number {i} of the file\n" for i in range(250))
    + f"TOKEN={TOKEN}\nPASSWORD={VALUE_A}\n"
)
UNIT = f"[Service]\nEnvironment=API_TOKEN={TOKEN}\nEnvironment=DB_PASSWORD={VALUE_A}\n"


def _redacted(text: str) -> str:
    return text.replace(TOKEN, "[REDACTED]").replace(VALUE_A, "[REDACTED]")


def test_the_config_extractor_declares_its_redaction():
    assert StructuredConfigExtractor.REDACTS_SECRETS is True
    assert ps._redacts(StructuredConfigExtractor())


class TestEveryConfigRouteRedacts:
    @pytest.mark.parametrize(
        "content", [REPEATED_KEY_YAML, PROSE_THEN_PAIRS], ids=["repeated-key", "kv"]
    )
    async def test_the_unparsed_route_keeps_the_rest_as_uploaded(
        self, content, monkeypatch
    ):
        extraction = await _route(
            "unparsed", StructuredConfigExtractor(), content, monkeypatch
        )

        text, metadata = _stored(extraction)
        assert not [k for k in metadata if k.endswith("_fallback")]  # #3475
        reason = metadata["unparsed"]
        assert text == unparsed_preview(_redacted(content), reason, redacted=True)
        assert text.startswith(
            f"[Not parsed: {reason}. The content follows as uploaded; values read"
            " as secrets show as [REDACTED].]"
        )
        assert metadata["secrets_redacted"] == 2

    @pytest.mark.parametrize(
        ("route", "flag"),
        [
            ("timeout", "timeout_fallback"),
            ("busy", "busy_fallback"),
            ("error", "error_fallback"),
        ],
    )
    async def test_each_fallback_keeps_the_rest_as_uploaded(
        self, route, flag, monkeypatch
    ):
        extraction = await _route(
            route, StructuredConfigExtractor(), REPEATED_KEY_YAML, monkeypatch
        )

        text, metadata = _stored(extraction)
        assert text == _redacted(REPEATED_KEY_YAML)
        assert metadata[flag] is True
        assert metadata["secrets_redacted"] == 2
        if route == "error":  # the worker's failure text is redacted too
            assert TOKEN not in metadata["error"]
            assert VALUE_A not in metadata["error"]
            assert "[REDACTED]" in metadata["error"]

    async def test_a_small_config_passthrough_is_redacted(self):
        index, method, metadata = await _passthrough(
            UNIT, override=DataType.STRUCTURED_CONFIG
        )

        assert method == "raw_passthrough"
        assert index == _redacted(UNIT)
        assert metadata["secrets_redacted"] == 2

    @pytest.mark.parametrize(
        "classifier",
        [
            _Uncertain(),
            _Uncertain(
                DataType.LOGS_AND_ERRORS,
                [DataType.LOGS_AND_ERRORS, DataType.STRUCTURED_CONFIG],
            ),
        ],
        ids=["config-guess", "config-suggested"],
    )
    async def test_an_uncertain_upload_that_may_be_a_config_is_redacted(
        self, classifier
    ):
        """It keeps a config's redaction until the user says otherwise
        (#3251), though its passthrough is typed unstructured text."""
        index, method, metadata = await _passthrough(UNIT, classifier)

        assert method == "raw_passthrough"
        assert index == _redacted(UNIT)
        assert metadata["secrets_redacted"] == 2

    async def test_a_maybe_config_preview_is_redacted_before_its_line_cut(self):
        """The clarification preview cuts each line; a token the cut would
        leave too short for the grammar is redacted first (#3251)."""
        content = (
            "y" * (ps._PREVIEW_MAX_LINE_CHARS - 10)
            + f" {TOKEN}\n"
            + "".join(f"key{i}: v{i}\n" for i in range(250))
        )
        result = await _service(_Uncertain()).classify_and_extract(
            content=content, filename="unit.cfg", principal="u1"
        )

        assert result.extraction_method == "classification_failed"
        assert "Preview:" in result.structural_index
        assert "ghp_" not in result.structural_index
        assert "[REDACTE" in result.structural_index

    async def test_a_withheld_preview_is_not_counted_as_the_uploads_lines(
        self, monkeypatch
    ):
        """A failed redaction withholds the preview; the notice is not
        headed as the first of the upload's lines (#3422)."""
        monkeypatch.setattr(utils.engine, "read", None)  # not callable
        content = "".join(f"key{i}: v{i}\n" for i in range(250))

        result = await _service(_Uncertain()).classify_and_extract(
            content=content, filename="unit.cfg", principal="u1"
        )

        assert result.extraction_method == "classification_failed"
        assert WITHHELD in result.structural_index
        assert "Preview:" not in result.structural_index
        assert "key0" not in result.structural_index

    @pytest.mark.parametrize("route", ["unparsed", "timeout", "busy", "error"])
    async def test_a_failed_redaction_withholds_the_content(self, route, monkeypatch):
        def broken(text, **kwargs):
            raise RuntimeError(text)

        monkeypatch.setattr(utils.engine, "read", broken)
        extraction = await _route(
            route, StructuredConfigExtractor(), REPEATED_KEY_YAML, monkeypatch
        )

        text, metadata = _stored(extraction)
        assert text == WITHHELD
        assert "secrets_redacted" not in metadata
        assert TOKEN not in json.dumps(metadata)

    async def test_a_failed_redaction_withholds_a_small_config(self, monkeypatch):
        monkeypatch.setattr(utils.engine, "read", None)  # not callable

        index, _, metadata = await _passthrough(
            UNIT, override=DataType.STRUCTURED_CONFIG
        )

        assert index == WITHHELD
        assert "secrets_redacted" not in metadata


_RANDOM = random.Random(3179)


def _blob(size: int, alphabet: str = string.ascii_letters + string.digits) -> str:
    return "".join(_RANDOM.choice(alphabet) for _ in range(size))


def _lines(size: int) -> str:
    """``size`` characters of config lines the grammar reads nothing in."""
    lines = (f"setting_{i}: value_{i * 7919 % 100000}\n" for i in range(size // 16 + 1))
    return "".join(lines)[:size]


def _pem(size: int, prefix: str = "", suffix: str = "") -> tuple[str, str]:
    body = _blob(size, string.ascii_letters + string.digits + "+/")
    rows = "\n".join(prefix + body[i : i + 64] + suffix for i in range(0, size, 64))
    return (
        f"-----BEGIN RSA PRIVATE KEY-----\n{rows}\n-----END RSA PRIVATE KEY-----\n",
        body,
    )


def _secrets(size: int) -> tuple[list[dict], list[str]]:
    """Kubernetes Secrets of some ``size`` characters as YAML, each with a value
    under a name that says nothing, and those values."""
    items, values = [], []
    for i in range(size // 410):
        value = _blob(240)
        values.append(value)
        meta = {"name": f"s{i}", "namespace": "shop"}
        data = {"ca.bundle": value}
        items.append(
            {"apiVersion": "v1", "data": data, "kind": "Secret", "metadata": meta}
            | {"type": "Opaque", "immutable": False, "note": "x" * 40}
        )
    return items, values


def _yaml(item: dict, indent: str = "") -> str:
    lines = []
    for key, value in item.items():
        if isinstance(value, dict):
            lines += [f"{key}:", *(f"  {k}: {v}" for k, v in value.items())]
        else:
            lines.append(f"{key}: {json.dumps(value)}")
    return "".join(f"{indent}{line}\n" for line in lines)


def _yaml_list(items: list[dict]) -> str:
    listed = "".join("- " + _yaml(item, "  ")[2:] for item in items)
    return f"apiVersion: v1\nitems:\n{listed}kind: List\n"


def _relabel(pem: tuple[str, str], begin: str, end: str) -> tuple[str, str]:
    """``pem`` with its armour lines written ``-----<begin>-----`` and ``-----<end>-----``."""
    text = (
        pem[0]
        .replace("BEGIN RSA PRIVATE KEY", begin)
        .replace("END RSA PRIVATE KEY", end)
    )
    return text, pem[1]


def _shown(stored: str, secret: str) -> bool:
    """Whether any 8 characters of ``secret`` survive in ``stored``."""
    grams = {stored[i : i + 8] for i in range(len(stored) - 7)}
    return any(secret[i : i + 8] in grams for i in range(len(secret) - 7))


SIZE = 400_000
HEAD, TAIL = utils._kept_ranges(SIZE, MAX_STORED_EXTRACT_CHARS)


def _across(block: str, edge: str, size: int = SIZE) -> str:
    """``size`` characters of config with ``block``'s middle on the cut."""
    head, tail = utils._kept_ranges(size, MAX_STORED_EXTRACT_CHARS)
    at = head if edge == "head" else size - tail
    before = _lines(at - len(block) // 2)[:-1] + "\n"
    return before + block + _lines(size - len(before) - len(block))


def _edge_cases():
    token = _blob(30_000)
    pem, key = _pem(40_000)
    body = _blob(60 * 500)
    block = "password: |\n" + "".join(
        f"  {body[i : i + 60]}\n" for i in range(0, len(body), 60)
    )
    url = _blob(20_000)
    commented, quoted, folded = (
        _pem(40_000, "# "),
        _pem(40_000, '"', '"'),
        _pem(40_000, "> "),
    )
    return {
        "token": (f"api_token: {token}\n", token),
        "pem": (pem, key),
        "pem-commented": commented,
        "pem-quoted": quoted,
        "pem-folded": folded,
        "pem-mixed-case": _relabel(
            _pem(40_000), "BEGIN Rsa Private Key", "END Rsa Private Key"
        ),
        "pem-encrypted": _relabel(
            _pem(40_000), "BEGIN ENCRYPTED private key", "END ENCRYPTED private key"
        ),
        "pem-commented-lowercase": _relabel(
            _pem(40_000, "# "), "begin openssh private key", "end openssh private key"
        ),
        "pem-lowercase": _relabel(
            _pem(40_000), "begin openssh private key", "end openssh private key"
        ),
        "block-scalar": (block, body),
        "block-scalar-blank-line": (block.replace(": |\n", ": |\n\n", 1), body),
        "url": (f"url: postgres://admin:{url}@db.internal/app\n", url),
        "short-token": (f"github_token: {TOKEN}\n", TOKEN),
    }


class TestTheCut:
    @pytest.mark.parametrize("size", [SIZE, 5_000_000])
    @pytest.mark.parametrize("edge", ["head", "tail"])
    @pytest.mark.parametrize("case", list(_edge_cases()))
    def test_a_secret_across_a_cut_is_redacted_on_the_kept_side(self, case, edge, size):
        block, secret = _edge_cases()[case]

        stored, redacted = kept_upload(
            _across(block, edge, size), MAX_STORED_EXTRACT_CHARS, redact=True
        )

        assert redacted >= 1
        assert not _shown(stored, secret)
        assert len(stored) <= MAX_STORED_EXTRACT_CHARS
        first, last = stored.split("\n\n... [")[0], stored.split("] ...\n\n")[-1]
        if edge == "head":  # the kept side of the crossing secret is redacted
            assert first.endswith("[REDACTED]")
        else:
            assert last.startswith("[REDACTED]")

    def test_a_value_longer_than_the_tail_window_is_redacted(self):
        """Its key is not read: nothing but the value is, from the window on."""
        value = _blob(WINDOW_CHARS + 100_000)
        text = _lines(2 * WINDOW_CHARS) + "api_token: " + value + "\nlast: line\n"

        stored, _ = kept_upload(text, MAX_STORED_EXTRACT_CHARS, redact=True)

        assert not _shown(stored, value)
        assert stored.endswith("[REDACTED]\nlast: line\n")

    @pytest.mark.parametrize("size", [400_000, 2_600_000, 9_000_000])
    @pytest.mark.parametrize(
        "layout", ["json", "json-cut", "json-line", "yaml", "documents"]
    )
    def test_a_long_list_of_secrets_is_redacted_at_both_ends(self, layout, size):
        """A value a Secret's `kind` alone makes one, however far the list's
        start is from the kept tail."""
        items, values = _secrets(size)
        listed = {"apiVersion": "v1", "items": items, "kind": "List"}
        text = {
            "json": lambda: json.dumps(listed, indent=4),
            "json-cut": lambda: json.dumps(listed, indent=4)[:-1_000],
            "json-line": lambda: json.dumps(listed),
            "yaml": lambda: _yaml_list(items),
            "documents": lambda: "---\n".join(map(_yaml, items)),
        }[layout]()
        assert len(text) > size

        stored, _ = kept_upload(text, MAX_STORED_EXTRACT_CHARS, redact=True)

        assert stored.count("[REDACTED]") > 40
        shown = [value for value in values if value[:8] in stored]
        # A list cut short loses its last item's `kind`: nothing says it is one.
        assert shown == [] or layout == "json-cut" and shown == [values[-2]]

    @pytest.mark.parametrize("layout", ["json", "yaml", "documents"])
    @pytest.mark.parametrize("end", ["first", "last"])
    @pytest.mark.parametrize("parts", [1, 3])
    def test_the_largest_secret_is_redacted_at_either_end(self, layout, end, parts):
        """1 MiB of `data` is 1.4 million characters of base64, and its `kind`
        comes after it (stage D review, F3)."""

        def secret(name: str, sizes: list[int]) -> dict:
            data = {f"f{i}.jks": _blob(n) for i, n in enumerate(sizes)}
            return {
                "apiVersion": "v1",
                "data": data,
                "kind": "Secret",
                "metadata": {"name": name},
            }

        big = secret("big", [1_398_104 // parts // 4 * 4] * parts)
        items = [secret(f"s{i}", [300_000]) for i in range(5)]
        items = [big, *items] if end == "first" else [*items, big]
        text = {
            "json": lambda: json.dumps({"items": items, "kind": "List"}, indent=4),
            "yaml": lambda: _yaml_list(items),
            "documents": lambda: "---\n".join(map(_yaml, items)),
        }[layout]()

        stored, _ = kept_upload(text, MAX_STORED_EXTRACT_CHARS, redact=True)

        assert max(map(len, stored.split())) < 200, "no run of base64 is left"
        assert "[REDACTED]" in stored

    def test_the_finder_reads_a_bounded_part_of_a_large_upload(self, monkeypatch):
        read: list[int] = []
        real = utils.engine.read

        def spy(text, *args, **kwargs):
            read.append(len(text))
            return real(text, *args, **kwargs)

        monkeypatch.setattr(utils.engine, "read", spy)
        text = f"password: {VALUE_A}\n" + _lines(9_000_000) + f"token: {TOKEN}\n"

        stored, redacted = kept_upload(text, MAX_STORED_EXTRACT_CHARS, redact=True)

        assert read, "the finder read the upload"
        assert sum(read) <= 3 * WINDOW_CHARS + 20
        assert VALUE_A not in stored and TOKEN not in stored
        assert redacted == 2

    @pytest.mark.parametrize("limit", ["deadline", "cap"])
    def test_a_limit_is_counted_and_only_a_time_limit_withholds_it_all(
        self, limit, monkeypatch
    ):
        def read(text, *args, **kwargs):
            end = Span(len(text) - 100, len(text), "WITHHELD")
            return Reading([end], limit)

        counted = []
        monkeypatch.setattr(utils.engine, "read", read)
        monkeypatch.setattr(utils, "count_limit", lambda *met: counted.append(met))

        stored, redacted = kept_upload(
            _lines(1_000), MAX_STORED_EXTRACT_CHARS, redact=True
        )

        assert counted == [("upload", limit)]
        if limit == "cap":
            assert (stored, redacted) == (_lines(1_000)[:900] + "[REDACTED]", 1)
        else:
            assert (stored, redacted) == (WITHHELD, None)

    @pytest.mark.parametrize("unit", ["pwd=a\n", "secret=x ", "password=a1\n"])
    @pytest.mark.parametrize("size", [65_000, 400_000])
    def test_redactions_longer_than_their_values_keep_the_budget_and_marker(
        self, unit, size
    ):
        """Redaction more than doubles the text: the most upload whose
        redaction fits is kept, with a marker counting what is omitted."""
        text = unit * (size // len(unit) + 1)
        value = unit.split("=")[1].strip()

        stored, redacted = kept_upload(text, MAX_STORED_EXTRACT_CHARS, redact=True)

        assert MAX_STORED_EXTRACT_CHARS - 64 <= len(stored) <= MAX_STORED_EXTRACT_CHARS
        assert redacted > 1_000
        first, rest = stored.split("\n\n... [")
        count, last = rest.split(" characters of the upload cut here] ...\n\n")
        kept = first + last
        assert f"={value}" not in kept
        assert kept.count("[REDACT") == kept.count("[REDACTED]")
        upload = len(kept) - (10 - len(value)) * kept.count("[REDACTED]")
        assert int(count) == len(text) - upload

    def test_an_inflated_unparsed_preview_keeps_its_marker(self):
        preview = unparsed_preview("pwd=a\n" * 70_000, "why", redacted=True)

        stored, _ = kept_upload(preview, MAX_STORED_EXTRACT_CHARS, redact=True)

        assert stored.startswith("[Not parsed: why. The content follows as uploaded;")
        assert "characters of the upload cut here" in stored

    def test_a_certificate_mention_redacts_neither_cut(self):
        """Only a private key's BEGIN opens what the cut rules redact."""
        mention = (
            "# tls_cert: paste the PEM, it starts with -----BEGIN CERTIFICATE-----\n"
        )
        text = mention + _lines(SIZE // 2) + mention
        text += _lines(SIZE - len(text))

        stored, redacted = kept_upload(text, MAX_STORED_EXTRACT_CHARS, redact=True)

        assert (stored, redacted) == (cut_to_budget(text, MAX_STORED_EXTRACT_CHARS), 0)

    def test_the_error_text_is_redacted_then_cut(self):
        error = "x " * 95 + f"token={TOKEN} " + "y" * 100_000
        extraction = ps.ExtractionResult(
            method="structure_extraction", content="c", metadata={"error": error}
        )

        stored = ps._redacted_passthrough(extraction).metadata["error"]

        assert stored == ("x " * 95 + "token=[REDACTED]")[:200]


async def test_no_unparsed_reason_quotes_a_secret(monkeypatch):
    """A repeated key is quoted in the reason; a token used as a key is a key of
    its own each time, so the reason names the other one."""
    content = f"{TOKEN}: 1\nother: 2\n{TOKEN}: 3\nother: 4\n"

    extraction = await _route(
        "unparsed", StructuredConfigExtractor(), content, monkeypatch
    )

    assert "'other' repeats" in extraction.metadata["unparsed"]
    assert TOKEN[:8] not in json.dumps(extraction.metadata) + extraction.content


@pytest.mark.parametrize("route", ["unparsed", "timeout", "busy", "error"])
async def test_the_redaction_runs_off_the_event_loop(route, monkeypatch):
    threads, real = [], utils.engine.read

    def spy(text, *args, **kwargs):
        threads.append(threading.get_ident())
        return real(text, *args, **kwargs)

    monkeypatch.setattr(utils.engine, "read", spy)
    await _route(route, StructuredConfigExtractor(), REPEATED_KEY_YAML, monkeypatch)
    await _passthrough(UNIT, override=DataType.STRUCTURED_CONFIG)

    assert threads and threading.get_ident() not in threads


async def test_a_cut_fallback_measures_the_upload_it_stands_for(monkeypatch):
    """The yield and compression read the upload, not its stored cut."""

    async def run(*args, **kwargs):
        return worker_process.WorkerEnd(timed_out=True, phase="work", bound="work")

    monkeypatch.setattr(worker_process, "run", run)
    content = _lines(1_000_000)

    result = await _service().classify_and_extract(
        content=content,
        filename="big.yaml",
        principal="u1",
        user_override=DataType.STRUCTURED_CONFIG,
    )

    assert result.extraction_metadata["timeout_fallback"] is True
    assert len(result.structural_index) <= MAX_STORED_EXTRACT_CHARS
    assert result.compression_ratio == 1.0


async def test_a_long_upload_is_redacted_on_threads_of_its_own(monkeypatch):
    """Nor is it charged to the turn it came in: the turn's readings have all
    of their time after it."""
    names, real = [], utils.engine.read

    def spy(text, *args, **kwargs):
        names.append(threading.current_thread().name)
        return real(text, *args, **kwargs)

    monkeypatch.setattr(utils.engine, "read", spy)
    content = REPEATED_KEY_YAML + _lines(250_000)
    with reading.turn_allowance(0.0):
        extraction = await _route(
            "error", StructuredConfigExtractor(), content, monkeypatch
        )

    assert extraction.content != WITHHELD
    assert names and names[0].startswith("upload-redaction")
