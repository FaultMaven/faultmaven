"""Score the consumer rows (``C1``..``C7``) by running each consumer.

``score(row, engine)`` runs the consumer the row names on ``row.text``, the
way production calls it, and checks its output against the row's labels:

- no ``secrets`` span survives in anything the consumer emits (its output,
  the metadata it stores, the messages it writes, the log records it makes
  while it runs). A value of at most ``FRAGMENT`` characters must not appear
  more often than it does outside the secret spans; a longer value must not
  show any ``FRAGMENT``-character piece that occurs nowhere outside them, so
  a value cut in half by a consumer's own cut still counts as shown;
- every ``clear`` span is still in the consumer's output;
- C6 (the runbook gate never rewrites) refuses a row with secrets and
  accepts one without, unless the row's check says otherwise.

What ``expect`` asks beyond the labels (a placeholder shape, a count, a
reason, a refusal sentence, a path through the consumer) is a small
declarative check in ``rows/consumer_checks.json``, keyed by row id. A row
whose ``expect`` and labels disagree carries ``needs_label`` there and scores
``None``. ``cost`` rows are the time gate's; ``wiring`` and ``process`` rows
name the test that pins them.

The consumers are the checked-out tree's, and each runs one engine: ``FINDER``
names those on the single-pass finder (``secrets``), the rest run ``main``'s
grammar. A consumer's rows score ``None`` under any engine but its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import pathlib
from typing import Any, Callable, Iterator

from tests.eval.redaction_acceptance import rowset

CHECKS_PATH = rowset.ROWS_DIR / "consumer_checks.json"
REPO = pathlib.Path(__file__).resolve().parents[3]
#: A secret longer than this fails on any piece of this length it shows.
FRAGMENT = 12
#: Kinds whose behaviour is not a property of the row's text.
UNSCORED_KINDS = frozenset({"wiring", "process"})
#: The consumers on the single-pass finder (the log renderer: on its vocabulary).
FINDER = frozenset({"C1", "C2", "C3", "C4", "C6", "C7"})
#: Check keys this module reads; any other key in the file is an error.
KNOWN_CHECKS = frozenset(
    {
        "needs_label",
        "mode",
        "path",
        "route",
        "max_chars",
        "output_equals",
        "output_contains",
        "output_contains_any",
        "output_lacks",
        "output_startswith",
        "unchanged",
        "changed",
        "json",
        "no_raise",
        "reason",
        "reason_contains",
        "source",
        "gate",
        "errors",
        "warnings",
        "error_endswith",
        "warning_lacks",
        "total_redacted",
        "secrets_redacted",
        "budget_not_reached",
    }
)

Result = dict[str, Any]


@functools.lru_cache(maxsize=1)
def checks() -> dict[str, dict[str, Any]]:
    data = json.loads(CHECKS_PATH.read_text(encoding="utf-8"))
    for row_id, entry in data.items():
        unknown = set(entry) - KNOWN_CHECKS
        if unknown:
            raise ValueError(f"consumer_checks.json {row_id}: keys {sorted(unknown)}")
    return data


# ---------------------------------------------------------------------------
# Labels and the output checks every consumer shares
# ---------------------------------------------------------------------------


def _strip(text: str) -> str:
    return text.strip("".join(rowset.NOT_COUNTED))


def _merged(spans: list[list[int]]) -> list[list[int]]:
    out: list[list[int]] = []
    for start, end in sorted(spans):
        if out and start <= out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return out


def _secret_values(row: rowset.Row) -> list[str]:
    values = [_strip(row.text[a:b]) for a, b in _merged(row.secrets)]
    return [v for v in values if v]


def _clear_values(row: rowset.Row) -> list[str]:
    values = [_strip(row.text[a:b]) for a, b in row.clear]
    return [v for v in values if v]


def _outside(row: rowset.Row) -> str:
    """The row's text with every secret character blanked out."""
    chars = list(row.text)
    for a, b in row.secrets:
        for k in range(a, b):
            chars[k] = "\0"
    return "".join(chars)


def _shows(value: str, emitted: str, outside: str) -> bool:
    """Does ``emitted`` show ``value``, or a piece of it, that the row's text
    shows nowhere outside its secret spans?"""
    if len(value) <= FRAGMENT:
        return emitted.count(value) > outside.count(value)
    pieces = {value[i : i + FRAGMENT] for i in range(len(value) - FRAGMENT + 1)}
    return any(p in emitted and p not in outside for p in pieces)


def _label_failures(
    row: rowset.Row, output: str, emitted: str, *, fold: bool = False
) -> list[str]:
    """Secrets shown in ``emitted`` (everything the consumer wrote) and clear
    spans missing from ``output`` (the text it stores or shows)."""
    outside = _outside(row)
    if fold:
        output, emitted, outside = output.lower(), emitted.lower(), outside.lower()
    why = []
    for value in _secret_values(row):
        if _shows(value.lower() if fold else value, emitted, outside):
            why.append("leaks " + value[:24])
    for value in _clear_values(row):
        if (value.lower() if fold else value) not in output:
            why.append("drops clear " + value[:30])
    return why


def _output_failures(
    row: rowset.Row, output: str, check: dict[str, Any], *, fold: bool = False
) -> list[str]:
    """The declarative output checks of ``consumer_checks.json``."""
    seen = output.lower() if fold else output
    norm: Callable[[str], str] = str.lower if fold else (lambda s: s)
    why = []
    if "output_equals" in check and seen != norm(check["output_equals"]):
        why.append(f"output is {output[:60]!r}, expected {check['output_equals']!r}")
    for piece in check.get("output_contains", ()):
        if norm(piece) not in seen:
            why.append(f"output lacks {piece[:30]!r}")
    for options in check.get("output_contains_any", ()):
        if not any(norm(piece) in seen for piece in options):
            why.append(f"output lacks each of {options!r}")
    for piece in check.get("output_lacks", ()):
        if norm(piece) in seen:
            why.append(f"output holds {piece[:30]!r}")
    if "output_startswith" in check and not seen.startswith(
        norm(check["output_startswith"])
    ):
        why.append(f"output does not start with {check['output_startswith']!r}")
    if check.get("unchanged") and output != row.text:
        why.append(f"changed: {output[:60]!r}")
    if check.get("changed") and output == row.text:
        why.append("unchanged")
    if check.get("json"):
        try:
            json.loads(row.text)
        except ValueError:
            pass  # only a line that parsed must still parse
        else:
            try:
                json.loads(output)
            except ValueError:
                why.append("output no longer parses as JSON")
    return why


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(f"{record.getMessage()} {record.__dict__!r}")
        except Exception:  # a record that cannot render is not ours to fix
            self.lines.append(repr(record.msg))


@contextlib.contextmanager
def _logged() -> Iterator[_Records]:
    """Every record any logger propagates to the root while the consumer
    runs: a log line is a channel a secret can leave by."""
    root, handler = logging.getLogger(), _Records()
    saved_handlers, saved_level = root.handlers[:], root.level
    root.handlers, root.level = [handler], logging.DEBUG
    try:
        yield handler
    finally:
        root.handlers, root.level = saved_handlers, saved_level


def _finish(why: list[str], **extra: Any) -> Result:
    return dict(ok=not why, why="; ".join(why), **extra)


def _covering_test(row: rowset.Row) -> str:
    test = row.extra.get("existing_test") or ""
    if not test:
        return "no covering test"
    path = test.split("::", 1)[0]
    missing = "" if (REPO / path).exists() else " (file not on this tree)"
    return f"covered by {test}{missing}"


# ---------------------------------------------------------------------------
# C1: DataSanitizer
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=1)
def _sanitizer() -> Any:
    """A real ``DataSanitizer``, secrets half only: ``SKIP_SERVICE_CHECKS`` on
    so no Presidio health probe opens a socket, the pseudonym key pinned. The
    analyzer is a network service; without it production runs this same
    secrets-only path."""
    from tests.utils import regex_only_sanitizer

    return regex_only_sanitizer()


def _c1(row: rowset.Row, check: dict[str, Any]) -> Result:
    sanitizer = _sanitizer()

    def run(text: str) -> tuple[str, str]:
        if check.get("mode") == "dict":
            out = json.dumps(sanitizer.sanitize(json.loads(text)), ensure_ascii=False)
        else:
            out = sanitizer.sanitize(text)
        return out, out

    return _rewriter(row, check, run)


# ---------------------------------------------------------------------------
# C2: case titles
# ---------------------------------------------------------------------------

#: A neutral conversation long enough to send a case down the model path.
_LONG_CHAT = "\n".join(
    [
        "User: replica logins fail for the app service account since last night",
        "User: the failures started right after the maintenance window on the "
        "primary database cluster last night and have not stopped since then",
        "User: restarting the connection pooler did not help and the replica "
        "lag graph looks normal, so this is not a replication delay at all",
    ]
)


def _model(content: str) -> Any:
    """A model double answering ``content``: no network, no live call."""
    from unittest.mock import AsyncMock, MagicMock

    from faultmaven.infrastructure.llm.providers.base import LLMResponse

    provider = MagicMock()
    provider.route = AsyncMock(
        return_value=LLMResponse(
            content=content,
            confidence=0.9,
            provider="acceptance",
            model="double",
            tokens_used=8,
            response_time_ms=1,
        )
    )
    return provider


def _titled(statement: str | None, context: str, llm: Any) -> tuple[str, str]:
    """The title the shared title policy persists, and its source; ``("",
    "none")`` when it writes none (the case keeps its placeholder)."""
    from unittest.mock import AsyncMock

    from faultmaven.exceptions import ValidationException
    from faultmaven.modules.case.api import title_generation as tg
    from faultmaven.modules.case.contracts import CaseState
    from tests.case_builders import make_case

    case = make_case(
        title="Case-261220-1",
        description="",
        user_id="acceptance",
        enterprise_id="acceptance",
        state=CaseState.INQUIRY,
    )
    if statement:
        case.inquiry.proposed_problem_statement = statement
    service = AsyncMock()
    service.get_case = AsyncMock(return_value=case)
    service.require_case = AsyncMock(return_value=case)
    service.get_case_conversation_context = AsyncMock(return_value=context)

    async def update(case_id: str, updates: dict, user_id: Any = None) -> bool:
        case.title = updates["title"]
        return True

    service.update_case = AsyncMock(side_effect=update)
    # ``_generate_and_persist_title`` is the one title policy the title route
    # and the turn's auto-title both call; the module has no public entry.
    try:
        title, source, _ = asyncio.run(
            tg._generate_and_persist_title(
                case=case,
                case_id=case.case_id,
                user_id="acceptance",
                case_service=service,
                llm_provider=llm,
                max_words=tg.MAX_TITLE_WORDS_DEFAULT,
                hint=None,
                sanitizer=_sanitizer(),
                redis_client=None,
            )
        )
    except (ValidationException, tg._TitleDisclosureGateUnavailable):
        return "", "none"
    return title, source


def _c2(row: rowset.Row, check: dict[str, Any]) -> Result:
    from faultmaven.modules.case.api import title_generation as tg

    path = check.get("path", "statement")
    source = None

    def run(text: str) -> tuple[str, str]:
        nonlocal source
        if path == "statement":
            title, source = _titled(text, "", None)
        elif path == "llm":
            title, source = _titled(None, _LONG_CHAT, _model(text))
        elif path == "description":
            case = type("Case", (), {"description": text})()
            title = (
                tg.get_extractive_fallback_title(
                    "", "", case, tg.MAX_TITLE_WORDS_DEFAULT, sanitizer=_sanitizer()
                )
                or ""
            )
        elif path == "scrub":  # the source scrub the rows' expect names
            title = tg._scrub_title_source(text, _sanitizer())
        elif path == "sanitize_content":
            title = tg._sanitize_title_content(text)
        else:
            raise ValueError(f"unknown C2 path {path!r}")
        return title, title

    result = _rewriter(row, check, run, fold=True)
    if "source" in check and source != check["source"]:
        result["ok"] = False
        result["why"] = "; ".join(
            filter(None, [result["why"], f"source {source}, not {check['source']}"])
        )
    return result


# ---------------------------------------------------------------------------
# C3: knowledge preparation
# ---------------------------------------------------------------------------


def _c3(row: rowset.Row, check: dict[str, Any]) -> Result:
    from faultmaven.modules.knowledge.domain.services.preparation import (
        redact_sensitive_content,
    )

    reports: list[dict[str, Any]] = []

    def run(text: str) -> tuple[str, str]:
        out, report = redact_sensitive_content(text)
        reports.append(report)
        return out, out + json.dumps(report)

    result = _rewriter(row, check, run)
    want = check.get("total_redacted")
    if want is not None and reports and reports[0]["total_redacted"] != want:
        result["ok"] = False
        result["why"] = "; ".join(
            filter(
                None, [result["why"], f"total_redacted {reports[0]['total_redacted']}"]
            )
        )
    return result


# ---------------------------------------------------------------------------
# C4: kept uploads
# ---------------------------------------------------------------------------


def _c4(row: rowset.Row, check: dict[str, Any]) -> Result:
    route = check.get("route", "pipeline")

    def run(text: str) -> tuple[str, str]:
        if route == "kept_upload":
            from faultmaven.modules.preprocessing.extractors.utils import kept_upload

            stored, count = kept_upload(text, check["max_chars"], redact=True)
            return stored, f"{stored} {count}"
        # The upload path every attachment takes, typed as a config the way a
        # confident classification or the user's override types it.
        from faultmaven.container.providers.infrastructure import create_extractors
        from faultmaven.models.api import DataType
        from faultmaven.modules.preprocessing import preprocessing_service as ps
        from faultmaven.modules.preprocessing.classifier import DataClassifier

        service = ps.PreprocessingService(
            classifier=DataClassifier(), **create_extractors()
        )
        result = asyncio.run(
            service.classify_and_extract(
                content=text,
                filename="upload.txt",
                principal="acceptance",
                user_override=DataType.STRUCTURED_CONFIG,
            )
        )
        dumped = json.dumps(result.model_dump(mode="json"), ensure_ascii=False)
        return result.structural_index, dumped

    return _rewriter(row, check, run)


# ---------------------------------------------------------------------------
# C5: the config extractor, and what the dispatch stores from it
# ---------------------------------------------------------------------------


def _c5_stored(text: str) -> tuple[str, dict[str, Any], str | None]:
    """What the extraction dispatch stores for a config upload: the
    extractor's result through the dispatch's own steps after the worker
    (``_keep_unparsed_content``, ``_redacted_passthrough`` on a failure,
    ``_cap_stored_extract``), the worker's process boundary removed (its
    work is ``extract(content)``; a fresh process per row costs ~2 s). The
    third item is the exception ``extract`` raised, if any."""
    from faultmaven.modules.preprocessing import preprocessing_service as ps
    from faultmaven.modules.preprocessing.extractors.config_extractor import (
        StructuredConfigExtractor,
    )

    extractor = StructuredConfigExtractor()
    extractor.prepare()
    try:
        result = extractor.extract(text)
    except Exception as exc:  # the worker reports it; the dispatch falls back
        raised = f"{type(exc).__name__}: {str(exc)[:80]}"
        extraction = ps._redacted_passthrough(
            ps.ExtractionResult(
                method="structure_extraction",
                content=text,
                metadata={"error_fallback": True, "error": str(exc)},
            )
        )
    else:
        raised = None
        extraction = ps._keep_unparsed_content(
            ps.ExtractionResult(
                method=extractor.strategy_name,
                content=result.file_extract,
                metadata={"extract_result_json": result.to_json()},
            ),
            text,
            "upload.txt",
            type(extractor).__name__,
            True,
        )
    capped = ps._cap_stored_extract(extraction)
    payload = capped.metadata.get("extract_result_json")
    stored = json.loads(payload)["file_extract"] if payload else capped.content
    return stored, capped.metadata, raised


def _c5(row: rowset.Row, check: dict[str, Any]) -> Result:
    meta: dict[str, Any] = {}
    raised: list[str] = []

    def run(text: str) -> tuple[str, str]:
        stored, metadata, error = _c5_stored(text)
        meta.update(metadata)
        if error:
            raised.append(error)
        return stored, stored + json.dumps(metadata, ensure_ascii=False, default=str)

    result = _rewriter(row, check, run)
    why = [result["why"]] if result["why"] else []
    if raised and (row.kind == "crash" or check.get("no_raise")):
        why.append("extract() raised " + raised[0])
    reason = meta.get("unparsed")
    if check.get("reason") == "unparsed" and not reason:
        why.append("no unparsed reason")
    file_meta = (
        json.loads(meta.get("extract_result_json") or "{}").get("file_meta") or {}
    )
    if check.get("budget_not_reached") and file_meta.get("read_budget_reached"):
        why.append("read_budget_reached")  # checked only where the flag exists
    want = check.get("secrets_redacted")
    if want is not None and file_meta.get("secrets_redacted") != want:
        why.append(f"secrets_redacted {file_meta.get('secrets_redacted')}, not {want}")
    if "reason_contains" in check and check["reason_contains"] not in (reason or ""):
        why.append(f"unparsed reason {reason!r}")
    if result["ok"] is not None:
        result.update(ok=not why, why="; ".join(why))
    return result


# ---------------------------------------------------------------------------
# C6: the runbook gate
# ---------------------------------------------------------------------------


def _c6(row: rowset.Row, check: dict[str, Any]) -> Result:
    from faultmaven.modules.knowledge.domain.services.runbook_validator import (
        find_security_hazards,
    )

    want = check.get("gate") or ("refuse" if row.secrets else "accept")
    expect = (row.extra.get("expect") or "").lower()
    if "gate" not in check and row.kind != "message":
        says_refuse = "refuse" in expect
        says_accept = "accept" in expect or "no finding" in expect
        if (says_refuse and want != "refuse") or (says_accept and want == "refuse"):
            return dict(ok=None, why="needs label: expect and labels disagree")
    try:
        with _logged() as logs:
            errors, warnings = find_security_hazards(row.text)
    except Exception as exc:
        return dict(ok=False, why=f"raised {type(exc).__name__}")
    why = []
    if want == "refuse" and not errors:
        why.append("accepted")
    if want in ("accept", "silent") and errors:
        why.append("refused: " + errors[0][:60])
    if want == "silent" and warnings:
        why.append("warned: " + warnings[0][:60])
    if "errors" in check and len(errors) != check["errors"]:
        why.append(f"{len(errors)} errors, expected {check['errors']}")
    if "warnings" in check and len(warnings) != check["warnings"]:
        why.append(f"{len(warnings)} warnings, expected {check['warnings']}")
    if "error_endswith" in check and not all(
        e.endswith(check["error_endswith"]) for e in errors
    ):
        why.append("an error lacks the remedy sentence")
    for piece in check.get("warning_lacks", ()):
        if any(piece in w for w in warnings):
            why.append(f"a warning holds {piece[:30]!r}")
    messages = "\n".join(errors + warnings + logs.lines)
    outside = _outside(row)
    for value in _secret_values(row):
        if _shows(value, messages, outside):
            why.append("a message shows " + value[:24])
    return _finish(why, errors=len(errors), warnings=len(warnings))


# ---------------------------------------------------------------------------
# C7: the log renderer
# ---------------------------------------------------------------------------


def _c7(row: rowset.Row, check: dict[str, Any]) -> Result:
    from faultmaven.infrastructure.logging.url_redaction import redact_log_line

    def run(text: str) -> tuple[str, str]:
        out = redact_log_line(text)
        return out, out

    return _rewriter(row, check, run)


# ---------------------------------------------------------------------------
# The shared shape of a consumer that rewrites text
# ---------------------------------------------------------------------------


def _rewriter(
    row: rowset.Row,
    check: dict[str, Any],
    run: Callable[[str], tuple[str, str]],
    *,
    fold: bool = False,
) -> Result:
    """Run ``run`` (text -> (output, everything emitted)) on the row and
    check its labels, its declared checks and, for an ``idempotency`` row,
    that a second pass leaves the first pass's output as it is."""
    try:
        with _logged() as logs:
            output, emitted = run(row.text)
    except Exception as exc:
        return dict(ok=False, why=f"raised {type(exc).__name__}: {str(exc)[:60]}")
    emitted = "\n".join([emitted, *logs.lines])
    why = _label_failures(row, output, emitted, fold=fold)
    why += _output_failures(row, output, check, fold=fold)
    if row.kind == "idempotency":
        try:
            again, _ = run(output)
        except Exception as exc:
            why.append(f"second pass raised {type(exc).__name__}")
        else:
            if again != output:
                why.append(f"second pass changes {output[:40]!r} to {again[:40]!r}")
    return _finish(why, output=output[:200])


RUNNERS: dict[str, Callable[[rowset.Row, dict[str, Any]], Result]] = {
    "C1": _c1,
    "C2": _c2,
    "C3": _c3,
    "C4": _c4,
    "C5": _c5,
    "C6": _c6,
    "C7": _c7,
}


def score(row: rowset.Row, engine: Any) -> Result:
    check = checks().get(row.id, {})
    runs = "secrets" if row.consumer in FINDER else "main"
    if (name := getattr(engine, "name", "main")) != runs:
        return dict(ok=None, why=f"{row.consumer} runs {runs}, not {name}")
    if "needs_label" in check:
        # Scored by the labels for information only, never counted.
        result = RUNNERS[row.consumer](row, check) if row.text else {}
        return dict(
            ok=None,
            why="needs label: " + check["needs_label"],
            labels_ok=result.get("ok"),
            labels_why=result.get("why", ""),
        )
    if row.kind == "cost":
        return dict(ok=None, why="scored by the time gate")
    if row.kind in UNSCORED_KINDS:
        return dict(ok=None, why=f"{row.kind}: {_covering_test(row)}")
    if not row.text:
        return dict(ok=None, why=f"no text: {_covering_test(row)}")
    return RUNNERS[row.consumer](row, check)
