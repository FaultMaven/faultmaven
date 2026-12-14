"""
Crime Scene Extraction for LOGS_AND_ERRORS data type

Implements severity-based error detection with adaptive context extraction.
No LLM calls required - pure keyword-based extraction.
"""

import json
import re
from collections import Counter

from faultmaven.core.investigation.coverage_trust import is_inferred
from faultmaven.modules.preprocessing.extractors.protocol import ExtractResult
from faultmaven.modules.preprocessing.extractors.sshd_auth import read_sshd_auth_line
from faultmaven.modules.preprocessing.extractors.utils import (
    EMPTY_CONTENT_RESPONSE,
    KLOG_HEADER,
    PID_MAX,
    PORT_KEYWORD_RE,
    distinct_on_line,
    extract_time_range,
    extract_time_range_ts,
    extract_timestamp,
    has_content,
    has_yearless_timestamps,
    is_pid,
    is_port,
    split_log_lines,
)
from faultmaven.modules.preprocessing.log_usernames import (
    extract_usernames,
    is_plain_username,
)
from faultmaven.utils.host_port import HOST_PORT_RE

# ---------------------------------------------------------------------------
# Log-template normalisation — strips per-line variable parts so that
# "mod_jk child workerEnv in error state 6 1" and
# "mod_jk child workerEnv in error state 6 2" collapse to a single template.
#
# Patterns applied in order, then trailing whitespace stripped:
#   1. Apache CLF timestamp  [Mon Jan  2 15:04:05 2006]
#   2. ISO-8601 / RFC-3339   2006-01-02T15:04:05Z or 2006-01-02 15:04:05
#   3. Syslog preamble       Jan  2 15:04:05 hostname
#   4. Hex literals          0xDEADBEEF → <addr>
#   5. Pure-digit brackets   [1234] (PID) — letters preserved ([error] safe)
#   6. Trailing numeric run  " 42" " 1 2" at end-of-line (process ordinals)
# ---------------------------------------------------------------------------
_TPL_TS_APACHE = re.compile(r"\[\w{3} +\w{3} +\d{1,2} +\d{2}:\d{2}:\d{2} +\d{4}\]\s*")
_TPL_TS_ISO = re.compile(
    # Handles both dot-separated (ISO-8601) and comma-separated (Java/log4j)
    # milliseconds: e.g. "2015-07-29 19:34:09,295" uses comma while
    # "2024-01-02T15:04:05.123Z" uses dot. The [.,] handles both.
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:\d{2})?\s*"
)
_TPL_TS_SYSLOG = re.compile(r"^\w{3} +\d{1,2} +\d{2}:\d{2}:\d{2} +\S+ +")
_TPL_HEX = re.compile(r"\b0x[0-9a-fA-F]+\b")
_TPL_PID_BRACKET = re.compile(r"\[\d+\]")
# Normalizes ALL standalone numbers (including trailing) — used only for
# non-error prominence detection where process IDs and slot numbers should
# collapse to the same template.
_TPL_ANY_NUMBER = re.compile(r"\b\d+\b")

#: The keyword a klog header's severity letter stands for (#3422).
_KLOG_LEVELS = {"I": "INFO", "W": "WARN", "E": "ERROR", "F": "FATAL"}


def _klog_template(line: str) -> str:
    """A klog line without its stamp and thread id: its severity letter, then
    the ``file:line]`` that logged it and the message. The line unchanged when
    it carries no klog header."""
    k = KLOG_HEADER.match(line)
    if k is None:
        return line
    return f"{k.group('level')} {line[k.end('thread') :].lstrip()}"


def _normalize_template(line: str) -> str:
    """Return the message-template of a log line with variable parts removed.

    Strips timestamps (a klog header's stamp and thread id included), hex
    literals, and pure-digit brackets (PIDs), then trims whitespace. Trailing numeric tokens are intentionally left intact:
    they are often semantic (e.g. "error state 6" vs "error state 7") rather
    than variable process ordinals, so collapsing them would merge distinct
    templates.
    """
    s = _klog_template(line.strip())
    s = _TPL_TS_APACHE.sub("", s)
    s = _TPL_TS_ISO.sub("", s)
    s = _TPL_TS_SYSLOG.sub("", s)
    s = _TPL_HEX.sub("<addr>", s)
    s = _TPL_PID_BRACKET.sub("", s)
    return s.strip()


class LogsAndErrorsExtractor:
    """Crime Scene Extraction for logs and error reports (0 LLM calls)"""

    # Severity weights for error prioritization.
    # INFO/DEBUG/TRACE/VERBOSE carry weight=0: they act as "level anchors" —
    # when one appears leftmost in a line (i.e., it IS the log level field),
    # it prevents higher-severity keywords in the message body from
    # misclassifying the line. Lines resolving to weight=0 are excluded from
    # the error list. This fixes e.g. ZooKeeper INFO lines whose message body
    # contains "Error Path:" or "Error:KeeperErrorCode".
    SEVERITY_WEIGHTS = {
        "FATAL": 100,
        "CRITICAL": 90,
        "panic": 90,  # Go panic
        "ERROR": 50,
        "WARN": 10,
        "WARNING": 10,
        "INFO": 0,
        "DEBUG": 0,
        "TRACE": 0,
        "VERBOSE": 0,
    }

    # Configuration constants
    MAX_SNIPPET_LINES = 500  # Safety limit
    SINGLE_ERROR_CONTEXT_LINES = 200  # ±200 lines around single error
    MULTIPLE_CRIMES_CONTEXT_LINES = 100  # ±100 lines around first + last
    TAIL_EXTRACTION_LINES = 500  # Last 500 lines if no errors
    ERROR_BURST_WINDOW = 50  # Lines to check for clustering
    ERROR_BURST_THRESHOLD = 10  # Min errors to trigger burst mode

    @property
    def strategy_name(self) -> str:
        return "crime_scene"

    @property
    def llm_calls_used(self) -> int:
        return 0

    def extract(self, content: str) -> ExtractResult:
        """
        Crime Scene Extraction algorithm:
        1. Find all errors with severity tracking
        2. Prioritize highest-severity error
        3. Detect multiple crime scenes or error bursts
        4. Extract context with adaptive sizing
        5. Return structured ExtractResult with three distinct parts
        """
        content = content.lstrip("\ufeff")
        if not has_content(content):
            return ExtractResult(file_extract=EMPTY_CONTENT_RESPONSE)

        lines = split_log_lines(content)
        total_lines = len(lines)

        # 1. Find all errors with severity
        errors = self._find_all_errors_with_severity(lines)

        if not errors:
            crime_scene = self._extract_tail(lines)
        else:
            primary_error = max(errors, key=lambda e: e["severity"])
            high_severity = [
                e for e in errors if e["severity"] >= self.SEVERITY_WEIGHTS["ERROR"]
            ]

            if len(high_severity) > 1:
                crime_scene = self._extract_multiple_crime_scenes(
                    lines, high_severity[0], high_severity[-1]
                )
            else:
                burst_window = self._detect_error_burst(
                    lines, primary_error["line_idx"]
                )
                if burst_window:
                    crime_scene = self._extract_burst_context(
                        lines, burst_window, primary_error
                    )
                else:
                    crime_scene = self._extract_single_error_context(
                        lines, primary_error
                    )

        # Entity profiling \u2014 returns (summary, profile_body) separately
        error_lines = {e["line_idx"] for e in errors}
        # True when the error set contains only WARN/WARNING lines (no ERROR/FATAL/CRITICAL)
        high_severity_weight = max(
            (self.SEVERITY_WEIGHTS.get(e["keyword"], 0) for e in errors),
            default=0,
        )
        warn_only = (
            len(errors) > 0 and high_severity_weight <= self.SEVERITY_WEIGHTS["WARN"]
        )
        file_summary, profile_body = self._build_entity_profile(
            content, error_lines, warn_only=warn_only
        )

        # Template counts \u2192 search map
        # Pass all lines so the function can fall back to counting every line
        # when error-keyword coverage is too sparse (< MIN_TEMPLATE_COVERAGE_FRACTION).
        template_block = self._build_template_counts(errors, total_lines, lines) or ""

        # --- Assemble file_extract (default question answer) ---
        severity_counts = Counter(e["keyword"] for e in errors)
        time_range = extract_time_range(content)
        file_extract_parts = [p for p in [file_summary, crime_scene] if p]
        file_extract = "\n\n".join(file_extract_parts)

        # --- Assemble search_map (navigation for search_file) ---
        search_map_parts = [p for p in [profile_body, template_block] if p]
        search_map = "\n\n".join(search_map_parts) or None

        # --- Assemble file_meta (facts about the raw file) ---
        truncated = total_lines > self.MAX_SNIPPET_LINES
        # (time_range already computed above before file_extract assembly)
        file_meta: dict = {
            "lines": total_lines,
            "lines_extracted": min(total_lines, self.MAX_SNIPPET_LINES),
            "size_bytes": len(content.encode("utf-8", errors="replace")),
            "truncated": truncated,
            "errors": len(errors),
        }
        if severity_counts:
            file_meta["severity"] = dict(severity_counts)
        if time_range.get("Time range"):
            file_meta["time_range"] = time_range["Time range"]

        return ExtractResult(
            file_extract=file_extract,
            search_map=search_map,
            file_meta=file_meta,
        )

    def _find_all_errors_with_severity(self, lines: list[str]) -> list[dict]:
        """
        Scan all lines for error keywords and track severity.

        Single-pass leftmost-wins: the LEFTMOST severity keyword in each line
        determines its classification. The level field in syslog/log4j formats
        is positioned early in the line by convention, so leftmost-position
        captures the application's authoritative severity choice. Body
        occurrences of severity words (e.g. trailing "error =" field labels,
        prose like "to fix this error...") are ignored because they are
        almost always field labels or prose — not severity assertions.

        A klog header states the line's level in its first letter (I, W, E,
        F for INFO, WARN, ERROR, FATAL), and that letter decides, whatever
        words the message holds (#3422).

        Weight-0 keywords (INFO/DEBUG/TRACE/VERBOSE) act as level anchors:
        when one is leftmost, the line is excluded from the error list
        regardless of any higher-severity keyword in the body. This prevents
        e.g. an "INFO ... Error:KeeperErrorCode" line from being counted as
        ERROR.

        ISS-012 history note: a previous version added a second pass that
        picked the highest-severity keyword anywhere in a weight>0 line
        (intent: classify "WARNING: CRITICAL failure" as CRITICAL). That
        pass over-escalated WARN-level lines whose body contained "error ="
        as a field label — 291 of 1318 true WARN lines in the ZooKeeper
        fixture got reported as ERROR. Real log data does not survive the
        body-escalation rule; level fields are authoritative.

        Returns:
            List of dicts with {line_idx, line_text, severity, keyword}
        """
        errors = []

        for idx, line in enumerate(lines):
            if klog := KLOG_HEADER.match(line):
                # A klog line states its severity in its first letter, and
                # that letter, not a word in the message, is its level (#3422).
                keyword = _KLOG_LEVELS[klog.group("level")]
                if self.SEVERITY_WEIGHTS[keyword] > 0:
                    errors.append(
                        {
                            "line_idx": idx,
                            "line_text": line,
                            "severity": self.SEVERITY_WEIGHTS[keyword],
                            "keyword": keyword,
                        }
                    )
                continue
            best_keyword: str | None = None
            best_pos = len(line) + 1
            best_severity = 0

            for keyword, severity in self.SEVERITY_WEIGHTS.items():
                pattern = rf"\b{re.escape(keyword)}\b"
                m = re.search(pattern, line, re.IGNORECASE)
                if m and m.start() < best_pos:
                    best_keyword = keyword
                    best_pos = m.start()
                    best_severity = severity

            # Weight-0 anchor (INFO/DEBUG/TRACE/VERBOSE) at leftmost position
            # means the line is informational; skip regardless of body content.
            if best_keyword and best_severity > 0:
                errors.append(
                    {
                        "line_idx": idx,
                        "line_text": line,
                        "severity": best_severity,
                        "keyword": best_keyword,
                    }
                )

        return errors

    def _detect_error_burst(
        self, lines: list[str], error_idx: int, window: int | None = None
    ) -> tuple[int, int] | None:
        """
        Detect error burst (multiple errors clustered together)

        Args:
            lines: All log lines
            error_idx: Index of primary error
            window: Window size (default: ERROR_BURST_WINDOW)

        Returns:
            (burst_start, burst_end) if burst detected, else None
        """
        if window is None:
            window = self.ERROR_BURST_WINDOW

        # Check ±window lines for error density
        start = max(0, error_idx - window)
        end = min(len(lines), error_idx + window)

        burst_errors = []
        for idx in range(start, end):
            line = lines[idx]
            if klog := KLOG_HEADER.match(line):
                # A klog line's level is its first letter (#3422).
                if self.SEVERITY_WEIGHTS[_KLOG_LEVELS[klog.group("level")]]:
                    burst_errors.append(idx)
                continue
            # Check for any error keyword (skip weight-0 level anchors like INFO/DEBUG)
            for keyword, weight in self.SEVERITY_WEIGHTS.items():
                if weight == 0:
                    continue
                pattern = rf"\b{re.escape(keyword)}\b"
                if re.search(pattern, line, re.IGNORECASE):
                    burst_errors.append(idx)
                    break

        # If >threshold errors in window, it's a burst
        if len(burst_errors) >= self.ERROR_BURST_THRESHOLD:
            return (min(burst_errors), max(burst_errors))

        return None

    def _extract_single_error_context(self, lines: list[str], error: dict) -> str:
        """
        Extract ±200 lines around a single error

        Args:
            lines: All log lines
            error: Error dict with line_idx

        Returns:
            Formatted snippet with context
        """
        error_idx = error["line_idx"]
        context = self.SINGLE_ERROR_CONTEXT_LINES

        start = max(0, error_idx - context)
        end = min(len(lines), error_idx + context + 1)

        snippet = lines[start:end]

        # Safety check
        snippet = self._truncate_if_needed(snippet, error_idx - start)

        return self._format_snippet(
            snippet, f"Single {error['keyword']} at line {error_idx + 1}"
        )

    def _extract_multiple_crime_scenes(
        self, lines: list[str], first_error: dict, last_error: dict
    ) -> str:
        """
        Extract first + last crime scenes
        Captures error onset + current state

        Args:
            lines: All log lines
            first_error: First high-severity error
            last_error: Last high-severity error

        Returns:
            Combined snippet with both scenes
        """
        context = self.MULTIPLE_CRIMES_CONTEXT_LINES

        # Extract around first error (onset)
        first_start = max(0, first_error["line_idx"] - context)
        first_end = min(len(lines), first_error["line_idx"] + context + 1)
        first_snippet = lines[first_start:first_end]

        # Extract around last error (current state)
        last_start = max(0, last_error["line_idx"] - context)
        last_end = min(len(lines), last_error["line_idx"] + context + 1)
        last_snippet = lines[last_start:last_end]

        # Combine snippets with separator
        combined = (
            first_snippet
            + ["\n... [Multiple errors occurred between crime scenes] ...\n"]
            + last_snippet
        )

        # Safety check
        combined = self._truncate_if_needed(combined, len(first_snippet))

        error_count = last_error["line_idx"] - first_error["line_idx"]
        return self._format_snippet(
            combined,
            f"Multiple crime scenes: First {first_error['keyword']} at line {first_error['line_idx'] + 1}, "
            f"Last {last_error['keyword']} at line {last_error['line_idx'] + 1} ({error_count} lines apart)",
        )

    def _extract_burst_context(
        self, lines: list[str], burst_window: tuple[int, int], primary_error: dict
    ) -> str:
        """
        Extract error burst with expanded window

        Args:
            lines: All log lines
            burst_window: (start_idx, end_idx) of burst
            primary_error: Primary error dict

        Returns:
            Formatted snippet covering full burst
        """
        burst_start, burst_end = burst_window

        # Add padding around burst
        padding = 50
        start = max(0, burst_start - padding)
        end = min(len(lines), burst_end + padding + 1)

        snippet = lines[start:end]

        # Safety check
        snippet = self._truncate_if_needed(snippet, primary_error["line_idx"] - start)

        # burst_size is the LINE SPAN between the first and last burst-keyword
        # match (inclusive), not the count of burst events themselves and not
        # the total file-wide count of the keyword. Phrase the header so the
        # agent doesn't conflate window width with event count — the
        # authoritative count is in the entity profile / file_meta.severity.
        burst_size = burst_end - burst_start + 1
        return self._format_snippet(
            snippet,
            f"{primary_error['keyword']} burst — context window of "
            f"{burst_size} surrounding lines "
            f"(see entity profile for total {primary_error['keyword']} count "
            f"across the full file)",
        )

    def _extract_tail(self, lines: list[str]) -> str:
        """
        Fallback: Extract last N lines if no errors found

        Args:
            lines: All log lines

        Returns:
            Formatted tail snippet
        """
        tail_lines = self.TAIL_EXTRACTION_LINES
        start = max(0, len(lines) - tail_lines)
        snippet = lines[start:]

        return self._format_snippet(
            snippet, f"No errors detected - showing last {len(snippet)} lines"
        )

    def _truncate_if_needed(self, snippet: list[str], error_offset: int) -> list[str]:
        """
        Safety check: Truncate snippet if exceeds MAX_SNIPPET_LINES

        Strategy: Keep lines around error, truncate from middle

        Args:
            snippet: Lines to check
            error_offset: Offset of error within snippet

        Returns:
            Potentially truncated snippet
        """
        if len(snippet) <= self.MAX_SNIPPET_LINES:
            return snippet

        # Truncate from middle, keeping start and end around error
        keep_before = 200
        keep_after = 200

        return (
            snippet[:keep_before]
            + [
                f"\n... [Truncated {len(snippet) - keep_before - keep_after} lines for size] ...\n"
            ]
            + snippet[-keep_after:]
        )

    def _format_snippet(self, lines: list[str], header: str) -> str:
        """
        Format extracted lines with header

        Args:
            lines: Lines to format
            header: Description header

        Returns:
            Formatted string ready for LLM
        """
        formatted = [
            "=" * 60,
            f"CRIME SCENE EXTRACTION: {header}",
            "=" * 60,
            "",
            *lines,
            "",
            "=" * 60,
        ]

        return "\n".join(formatted)

    def _build_template_counts(
        self,
        errors: list[dict],
        total_lines: int = 0,
        all_lines: list[str] | None = None,
    ) -> str:
        """Normalise log lines to message templates and count occurrences.

        Primary mode: count only severity-keyword-matched lines (the `errors`
        list). When those lines represent fewer than MIN_TEMPLATE_COVERAGE_FRACTION
        of the file (e.g. SSH auth logs where attack lines carry no ERROR keyword),
        fall back to counting ALL lines so that notice/info-level events are not
        invisible.

        Pass total_lines=0 to skip the coverage gate (e.g. in unit tests).
        """
        if not errors and not all_lines:
            return ""

        use_all_lines = False
        if total_lines > 0 and errors:
            coverage = len(errors) / total_lines
            if coverage < self.MIN_TEMPLATE_COVERAGE_FRACTION:
                use_all_lines = True
        elif not errors:
            use_all_lines = True

        if use_all_lines:
            if not all_lines:
                return ""
            non_blank = [ln for ln in all_lines if ln.strip()]
            template_counts: Counter[str] = Counter(
                _normalize_template(ln) for ln in non_blank
            )
            if not template_counts:
                return ""
            total = len(non_blank)
            distinct = len(template_counts)
            scope = f"all lines: {total} of {total_lines or total}"
        else:
            template_counts = Counter(
                _normalize_template(e["line_text"]) for e in errors
            )
            if not template_counts:
                return ""
            total = len(errors)
            distinct = len(template_counts)
            if total_lines > 0:
                scope = (
                    f"error-keyword lines: {total} of {total_lines},"
                    f" {total / total_lines:.0%} coverage"
                )
            else:
                scope = f"{total} lines matched severity keywords"

            # Augment with prominent non-error templates so that high-frequency
            # info/notice events (e.g. Apache mod_jk init messages) are visible
            # even when error-keyword lines dominate by keyword count.
            # Uses aggressive number normalization so that lines differing only
            # in variable process IDs or slot numbers collapse to one template.
            if all_lines and total_lines > 0:
                error_line_set = {e["line_text"] for e in errors}
                non_error_non_blank = [
                    ln for ln in all_lines if ln.strip() and ln not in error_line_set
                ]
                if non_error_non_blank:
                    non_error_counts: Counter[str] = Counter(
                        _TPL_ANY_NUMBER.sub("N", _normalize_template(ln))
                        for ln in non_error_non_blank
                    )
                    prominent = [
                        (tpl, cnt)
                        for tpl, cnt in non_error_counts.most_common(10)
                        if cnt >= self.MIN_PROMINENT_NON_ERROR_COUNT
                    ]
                    if prominent:
                        for tpl, cnt in prominent:
                            template_counts[tpl] += cnt
                        scope += f" + {len(prominent)} prominent non-error"

            distinct = len(template_counts)

        header = (
            f"EVENT TEMPLATE COUNTS"
            f" ({scope},"
            f" {distinct} distinct template{'s' if distinct != 1 else ''}):"
            f" [Note: these are message-template variants, not distinct event"
            f" categories — count reflects parameter variation (IDs, state numbers);"
            f" semantic event types are in the ENTITY PROFILE above]"
        )
        output_lines = [header]
        for template, count in template_counts.most_common():
            truncated = template[:120] + "..." if len(template) > 120 else template
            output_lines.append(f"  [{count:>4}x] {truncated}")
        return "\n".join(output_lines)

    # Regex patterns for entity profiling (compiled once)
    _IPV4_RE = re.compile(
        r"\b(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\b"
    )
    # IPv6 including compressed forms (::1, fe80::1, 2001:db8::ff00:42:8329).
    # Negative look-around rejects runs of hex-and-colons that are really
    # timestamps or MAC addresses. An 8-group full form is the widest match;
    # each of the following branches covers a different `::` position.
    _IPV6_RE = re.compile(
        r"(?<![0-9A-Fa-f:.])"
        r"(?:"
        r"(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}"
        r"|(?:[0-9A-Fa-f]{1,4}:){1,7}:"
        r"|(?:[0-9A-Fa-f]{1,4}:){1,6}:[0-9A-Fa-f]{1,4}"
        r"|(?:[0-9A-Fa-f]{1,4}:){1,5}(?::[0-9A-Fa-f]{1,4}){1,2}"
        r"|(?:[0-9A-Fa-f]{1,4}:){1,4}(?::[0-9A-Fa-f]{1,4}){1,3}"
        r"|(?:[0-9A-Fa-f]{1,4}:){1,3}(?::[0-9A-Fa-f]{1,4}){1,4}"
        r"|(?:[0-9A-Fa-f]{1,4}:){1,2}(?::[0-9A-Fa-f]{1,4}){1,5}"
        r"|[0-9A-Fa-f]{1,4}:(?::[0-9A-Fa-f]{1,4}){1,6}"
        r"|::(?:[0-9A-Fa-f]{1,4}:){0,6}[0-9A-Fa-f]{1,4}"
        r")"
        r"(?![0-9A-Fa-f:.])"
    )
    # Username extraction lives in ``preprocessing/log_usernames.py``, the
    # one copy of the rule (fm#522). Only the rendering below is this
    # class's business.
    #
    # The MULTIPLICITY is decided there too, not here: ``extract_usernames``
    # returns each account at most once per line, so the counter below counts
    # LINES (fm#1574). Do not re-derive that here — a local re-implementation
    # is what #522 cost, and the rendering states the unit so the two cannot
    # drift apart silently.
    #
    # A name read from sshd's user slot is the client's, verbatim (fm#1668),
    # so it can hold anything — ``x for root``, or ``root: 500 lines``, which
    # rendered bare would read as a count. A name outside the alphabet the
    # searched branches capture (``log_usernames.is_plain_username``) is
    # rendered JSON-quoted, so its extent is unambiguous; every other name
    # renders exactly as before.

    # Port matchers: `PORT_KEYWORD_RE` in `extractors.utils` and `HOST_PORT_RE`
    # in `utils.host_port`, whose docstrings state the rule and which paths
    # share it. The principle: a port needs *structural* context on the left,
    # because a bare `:\d+` would match every `MM:SS` fragment in a timestamp.
    #
    # PID matchers. Same principle: a PID needs structural context.
    # `[\d+]` alone (with a closing bracket) is the classic syslog form;
    # `pid=N` is the explicit keyword form. We do NOT accept `[\d+` without
    # the closing bracket, which would otherwise match `[19:02:15]` and
    # capture `19` as a PID.
    #
    # Digit width: Linux ``kernel.pid_max`` defaults to 32768 on desktops
    # but is routinely raised to 4_194_304 (7 digits) on servers, and
    # containerised workloads can cycle through them quickly. Capping at
    # 5 digits silently dropped any PID >= 100_000 — including every PID
    # on tuned hosts. Allow up to 7 digits; the numeric range check below
    # filters out impossibly large matches.
    _PID_KEYWORD_RE = re.compile(r"\bpid[= ]+(\d{1,7})\b", re.IGNORECASE)
    _PID_BRACKET_RE = re.compile(r"\[(\d{1,7})\]")
    # Absolute ceiling matching the current kernel maximum. Anything above
    # this is almost certainly not a PID (timestamp ns, request byte count,
    # etc.) and is filtered at count time (``extractors.utils.PID_MAX``,
    # via ``is_pid``).
    _PID_MAX = PID_MAX
    _HTTP_PATH_RE = re.compile(r"\b(?:GET|POST|PUT|DELETE|PATCH)\s+(/[^\s\?]*)\b")

    # Semantic event types. Two readings of the sshd ones (failed_password,
    # accepted_login, invalid_user, break_in_attempt, pam_auth_failure,
    # ssh_session_opened, and the attempt-outcome test), chosen per line
    # (fm#1657):
    #   * ``sshd_auth.read_sshd_auth_line`` — the words sshd OPENED its message
    #     with, credited to the address in sshd's own slot — for a line whose
    #     header it positively reads. A search anywhere also matched inside the
    #     client's login name: ``Invalid user Failed password for x from
    #     7.7.7.7`` counted a password failure against 7.7.7.7.
    #   * the patterns below, searched anywhere and credited to every IPv4 on
    #     the line — the reading from before fm#1657, unchanged — for every
    #     other line, so a header format it does not read never counts less
    #     than it did (``_searched_sshd_events``).
    # SSH event type patterns for semantic counting
    _FAILED_PASSWORD_RE = re.compile(r"Failed password", re.IGNORECASE)
    _ACCEPTED_PASSWORD_RE = re.compile(
        r"Accepted (?:password|publickey)", re.IGNORECASE
    )
    _INVALID_USER_RE = re.compile(r"invalid user", re.IGNORECASE)
    _CONNECTION_CLOSED_RE = re.compile(
        r"Connection closed|Connection reset", re.IGNORECASE
    )
    _BREAK_IN_ATTEMPT_RE = re.compile(r"POSSIBLE BREAK-IN ATTEMPT", re.IGNORECASE)
    # PAM authentication failure lines accompany sshd "Failed password" events —
    # they are separate log lines for the same auth event (two lines per failure).
    # Counting them separately gives a more complete per-IP auth failure tally.
    #
    # Two syslog PAM formats exist in the wild:
    #   A. modern Linux-PAM:  "pam_unix(sshd:auth): authentication failure"
    #   B. older Red Hat:     "sshd(pam_unix)[19939]: authentication failure"
    # Both must match — the loghub Linux fixture is format B; OpenSSH and most
    # post-2010 distros are format A.
    #
    # Format A's attempt starts only at the line's start or after a ``)``, and
    # its lookahead admits only a segment holding ``pam_unix(``, so each
    # ``)``-delimited segment is crossed a bounded number of times. Unanchored,
    # it restarted at every ``pam_unix(`` and ran to the end of a line with no
    # ``)``: quadratic in its length (#1700). The anchor and the lookahead bound
    # the cost, not the possessive (``*`` measures the same); a lazy
    # ``(?:^|\))[^)]*?pam_unix\(`` form is quadratic again. Same lines match.
    _PAM_AUTH_FAILURE_RE = re.compile(
        r"(?:(?:^|\))(?=[^)]*pam_unix\()[^)]*+\)|\(pam_unix\)\[\d+\]):\s*authentication failure",
        re.IGNORECASE,
    )
    # ``connection_closed`` is searched on every line, under both readings:
    # sshd writes the phrase mid-message (``fatal: Write failed: Connection
    # reset by peer``) and so does every other network daemon, so it has no
    # fixed position to anchor to. It is not an auth category and feeds no
    # auth total.
    # The order events are counted in on one line, which is the insertion
    # order ``event_counts.most_common()`` breaks ties by.
    _LINE_EVENT_ORDER: tuple = (
        "failed_password",
        "accepted_login",
        "invalid_user",
        "connection_closed",
        "break_in_attempt",
        "pam_auth_failure",
        "ssh_session_opened",
    )
    # Numeric state codes (e.g. "error state 6") are internal to the log source;
    # the log itself does not document their meanings. Detection triggers a note
    # in FILE SUMMARY to prevent the agent from asserting meanings from training data.
    _STATE_CODE_RE = re.compile(r"\berror state \d+\b", re.IGNORECASE)
    # Successful SSH session opens — PAM-style syslog logs a "session opened
    # for user <name>" line from sshd instead of "Accepted password". Counted
    # separately so the breakdown table distinguishes SSH successes from
    # local su/kerberos sessions (which also emit "session opened" but from
    # a different service process).
    #
    # An attempt starts only at the line's start or after a ``:``, and its
    # lookahead admits only a segment holding ``sshd``, so each colon-delimited
    # segment is crossed a bounded number of times. Unanchored, ``sshd[^:]*:``
    # restarted at every ``sshd`` and ran to the end of a line with no colon:
    # quadratic in its length (#1700). The anchor and the lookahead bound the
    # cost, not the possessive (``*`` measures the same); a lazy
    # ``(?:^|:)[^:]*?sshd`` form is quadratic again. Same lines match.
    _SSH_SESSION_RE = re.compile(
        r"(?:^|:)(?=[^:]*sshd)[^:]*+:\s*session opened for user", re.IGNORECASE
    )
    # Auth-relevant event types included in the per-IP breakdown table, in
    # the order the table renders them.
    # ssh_session_opened is intentionally excluded: "session opened" lines
    # carry no rhost IP, so they never appear in ip_event_counts.
    # ``_AUTH_EVENTS`` is the membership test and ``_AUTH_EVENT_ORDER`` the
    # display order, and they are the same names because since fm#1596 the
    # table's ROW SET is decided by the first (an IP with an auth LINE) and
    # its CONTENTS by the second. A name in one and not the other would give
    # a row whose listed categories do not account for why it is there.
    # (The ``auth total`` is a different tally since fm#1627 — attempts, by
    # outcome line — so a listed category need not feed it.)
    _AUTH_EVENT_ORDER: tuple = (
        "failed_password",
        "pam_auth_failure",
        "invalid_user",
        "accepted_login",
    )
    _AUTH_EVENTS: frozenset = frozenset(_AUTH_EVENT_ORDER)
    # The auth events that END an attempt (fm#1627). sshd writes exactly one
    # outcome line per authentication try, however many other lines the try
    # produced, so the breakdown's ``auth total`` counts lines carrying one.
    # ``invalid_user`` and ``pam_auth_failure`` accompany an attempt rather
    # than conclude it — except in logs with no outcome line at all (loghub
    # Linux, Format B), where the PAM failure line IS the attempt;
    # ``_auth_attempt_count`` applies that fallback per IP.
    _AUTH_OUTCOME_EVENTS: frozenset = frozenset({"failed_password", "accepted_login"})
    # The two categories above name only the password (and, for Accepted,
    # publickey) methods, but sshd writes the same outcome line for every
    # method: ``<Failed|Accepted> <method> for [invalid user ]<user> from
    # <ip> port <n> ssh2`` (OpenSSH auth.c ``auth_log``). A keyboard-
    # interactive brute force is ``Failed keyboard-interactive/pam for ...``
    # lines, and without these every such attempt read as zero (fm#1627
    # review). This pattern is an OUTCOME test only — it adds no event
    # category — and a line it shares with ``failed_password`` is still one
    # outcome line, because the tally is per line. (``sshd_auth.AUTH_OUTCOME_RE``
    # is the same test anchored to the message start.)
    # Deliberately NOT outcomes:
    #   ``Failed none`` — the client's initial ``none`` method request, sent
    #     to learn which methods the server allows. It carries no credential
    #     (loghub OpenSSH_2k has four, all ``for invalid user``).
    #   ``Partial``/``Postponed`` — one step of a multi-step login, whose
    #     own ``Accepted``/``Failed`` line follows; counting them would count
    #     one attempt twice.
    _SSHD_AUTH_OUTCOME_RE = re.compile(
        r"\b(?:Failed|Accepted)\s+"
        r"(?:password|publickey|hostbased|keyboard-interactive(?:/\w+)?"
        r"|gssapi(?:-[\w-]+)?)\s+for\s",
        re.IGNORECASE,
    )
    # Event types that mark a source IP as an "attacker" for the purpose of
    # disambiguating Accepted password lines (ISS-026). An IP that ONLY
    # appears in accepted_login (and never in any of these) is treated as a
    # legitimate session — typically an admin login on the same host whose
    # IP happens to share the file with brute-force traffic. Crucially,
    # accepted_login is NOT in this set, so a clean admin login does not
    # mark its own IP as an attacker.
    _ATTACK_EVENTS: frozenset = frozenset(
        {"failed_password", "pam_auth_failure", "invalid_user", "break_in_attempt"}
    )
    # Syslog service name extractor — captures the base program name from
    # "service[PID]:" and "service(module)[PID]:" prefixes. Matches only
    # when the token is preceded by whitespace (avoids false matches inside
    # message bodies) and followed by an optional paren group and a PID bracket.
    # Examples: " sshd(pam_unix)[19939]" → "sshd"; " ftpd[29504]" → "ftpd".
    #
    # Each ``)``-delimited segment is read a bounded number of times (#1700).
    # The searched form, ``\s([\w.-]+)(?:\([^)]*\))?\[\d+\]``, ran ``[^)]*``
    # from every ``name(`` to the end of a line with no ``)``: quadratic. Every
    # ``name(`` in a segment closes at the same ``)``, so the lookahead at the
    # segment's start decides once whether that ``)`` is followed by ``[PID]``;
    # the segment then gives its first ``name(`` or ``name[PID]`` if it is,
    # otherwise its first ``name[PID]``. Group 1 is the service the searched
    # form read.
    _SYSLOG_SERVICE_RE = re.compile(
        r"(?:^|\))"
        r"(?:(?=[^)]*+\)\[\d+\])[^)]*?(?=\s[\w.-]+(?:\(|\[\d+\]))"
        r"|[^)]*?(?=\s[\w.-]+\[\d+\]))"
        r"\s([\w.-]+)"
    )

    # Syslog hostname extractor — captures the host token in the BSD-syslog
    # 3rd-field position: "Mon DD HH:MM:SS HOSTNAME service[pid]: msg".
    # Anchored on the start-of-line BSD timestamp + a service[pid] suffix to
    # avoid false matches on non-syslog content. Surfacing the host(s) in the
    # entity profile lets the agent identify the source machine without
    # having to spot it in raw lines (logs-linux-01 q1, ISS-008).
    _SYSLOG_HOST_RE = re.compile(
        r"^[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}\s+"
        r"(\S+)\s+[\w.-]+(?:\([^)]*\))?\[\d+\]"
    )

    # Windows Update KB package extractor (ISS-020). CBS logs reference
    # packages as ``Package_for_KB<NUMBER>~...``. Each line carries one
    # ``Package_for_KB<NUMBER>`` per install/uninstall/check event, so the
    # number of substring occurrences vastly overstates the number of
    # distinct KB packages. Surface the *distinct* set explicitly so the
    # agent can answer "how many KB packages are referenced" accurately
    # without conflating substring count with distinct count.
    _KB_PACKAGE_RE = re.compile(r"\bPackage_for_KB(\d+)\b")

    # Windows CBS HRESULT extractor (ISS-037). CBS lines carry
    # ``[HRESULT = 0x<hex> - SYMBOL]`` codes where the same code/symbol
    # pair appears across multiple distinct message templates ("Expecting
    # attribute name", "Failed to get next element", etc.). The template
    # counts block reports per-template occurrences, so a code that occurs
    # 448 times split across two templates renders as ``[224x]`` in two
    # places — and the agent reports the per-template number as the
    # per-HRESULT total. Aggregating by HRESULT/symbol gives the agent a
    # single authoritative count per code, independent of message-template
    # variation. The hex literal is uppercase-folded so ``0x800F080D`` and
    # ``0x800f080d`` aggregate to the same key.
    _HRESULT_RE = re.compile(
        r"\bHRESULT\s*=\s*"
        r"(0x[0-9a-fA-F]+)"  # hex code
        r"(?:\s*-\s*([A-Z][A-Z0-9_]{2,}))?"  # optional symbolic name
    )

    # Go panic goroutine block markers (ISS-052). A Go runtime panic dump
    # carries one or more ``goroutine N [state]:`` headers, followed by an
    # indented stack trace, optionally terminated by a ``created by ...``
    # provenance line that names the spawn site. The relational structure
    # (which frames belong to which goroutine, which spawn site produced
    # which goroutine) carries the operationally relevant signal — "the
    # racing goroutines all came from scheduler.Worker.Start" is the
    # answer to "where does the race come from?". Without a structural
    # pass, the extractor keeps the leaf panic-site frames and the
    # ``created by`` lines as free-floating fragments, and the agent has
    # to reconstruct the relationship from the body. Mirrors ISS-015 (BGL
    # alert flags) and ISS-038 (BGL FATAL by alert flag) — surface the
    # relational summary as structured counts.
    _GOROUTINE_HEADER_RE = re.compile(r"^goroutine (\d+) \[([^\]]+)\]:")
    _GOROUTINE_CREATED_BY_RE = re.compile(r"^created by (\S+)")

    # Apache mod_jk worker-state code extractor (ISS-045). Apache error_log
    # lines like ``mod_jk child workerEnv in error state 6`` carry a numeric
    # state code at the end. State distribution (per-state line counts) is the
    # operational signal an oncall reads — different states correspond to
    # different upstream Tomcat connection failure modes — but the raw text
    # is repetitive, so an extractor that surfaces only crime-scene snippets
    # leaves the agent estimating per-state counts from samples and
    # mis-attributing aggregates. Mirrors ISS-015 (BGL alert flags) and
    # ISS-020 (Windows KB packages).
    _MOD_JK_STATE_RE = re.compile(r"workerEnv in error state (\d+)\b")

    # BGL (BlueGene/L) RAS log alert flag column extractor (ISS-015).
    # BGL lines have a structured first column carrying the alert-flag
    # category (``-`` for no class, or ``KERNDTLB``/``APPSEV``/etc.).
    # Detection requires both a flag-shaped first token AND a 10-digit
    # unix-epoch second token to avoid false matches on plain text. The
    # epoch must fall in a sane range (year 2000 onwards) to discriminate
    # from random 10-digit numbers.
    _BGL_LINE_RE = re.compile(
        r"^(?P<flag>-|[A-Z][A-Z0-9]{2,11})\s+"  # flag: dash or 3-12 char ALL-CAPS token
        r"(?P<epoch>1[0-9]{9}|2[0-9]{9})\s+"  # 10-digit unix epoch in 2001-2065 range
        r"\d{4}\.\d{2}\.\d{2}\s+"  # YYYY.MM.DD date
        r"(?P<node>\S+)"  # node identifier, e.g. R02-M1-N0-C:J12-U11
    )
    # BGL FATAL severity matcher (ISS-038). Anchored on the canonical
    # ``RAS <COMPONENT> FATAL`` token sequence that appears in the BGL
    # message header — narrower than a bare ``\bFATAL\b`` so message-body
    # text mentioning the word "fatal" cannot trigger a false FATAL count.
    _BGL_FATAL_RE = re.compile(r"\bRAS\s+\S+\s+FATAL\b")

    # Minimum fraction of total lines that must match severity keywords for
    # the template counts block to be shown. Below this threshold the block
    # is suppressed — it covers too small a portion of the file to be
    # representative (e.g. SSH brute-force logs where attack lines contain
    # no ERROR/WARN/FATAL keywords).
    MIN_TEMPLATE_COVERAGE_FRACTION = 0.15
    # Minimum event count (severity-flagged lines or per-event-type) before a
    # rate annotation (events/hour) is emitted (ISS-016). Below this the rate
    # is statistically meaningless and the count itself is more informative.
    MIN_RATE_EVENT_COUNT = 50
    # Minimum BGL-format lines before the distinct-node count is surfaced in
    # FILE SUMMARY. Below this the host count is noise (single-line BGL
    # matches inside other content). Mirrors the host-count threshold used
    # for syslog 3rd-field hosts.
    MIN_BGL_NODE_SURFACE_LINES = 5
    # Minimum distinct ``Package_for_KB<N>`` packages before the CBS-format
    # note is added to FILE SUMMARY (ISS-028). 5 is well above the
    # incidental-mention floor (a misclassified pasted line containing
    # 'Package_for_KB' would appear once or twice) but well below the
    # ~271 distinct KBs in the Windows fixture, so any genuine CBS log
    # trips it.
    MIN_KB_PACKAGES_FOR_CBS_NOTE = 5
    # Minimum occurrences for a non-error-keyword line template to be considered
    # "prominent" and included alongside error-only template counts.
    # Set to 20 so that INFO activity like FastLeaderElection (37 lines in a 2k
    # ZooKeeper log) is visible alongside WARN-dominated template counts. This
    # threshold exposes moderate-frequency healthy-signal entries that would
    # otherwise be invisible when 50 was the bar.
    MIN_PROMINENT_NON_ERROR_COUNT = 20

    # Exact search strings for each semantic event type — surfaced in the
    # entity profile so the agent knows what to pass to search_file.
    _EVENT_SEARCH_STRINGS: dict = {
        "failed_password": "Failed password",
        "pam_auth_failure": "authentication failure; logname=",
        "accepted_login": "Accepted password",
        # Must include 'sshd' so keyword-mode AND-matching excludes
        # su(pam_unix) / cron(pam_unix) session-open events. Without it the
        # agent's search_file run pulls in unrelated PAM sessions and
        # double-counts them as logins (logs-linux-01 q6, ISS-007).
        "ssh_session_opened": "sshd session opened for user",
        "invalid_user": "Invalid user",
        "connection_closed": "Connection closed",
        "break_in_attempt": "POSSIBLE BREAK-IN ATTEMPT",
    }

    def _searched_sshd_events(self, line: str) -> tuple[list[str], bool]:
        """The sshd events of a line ``sshd_auth`` does not positively read.

        The per-line reading from before fm#1657, moved here unchanged: every
        pattern searched anywhere in the line, the outcome by category or by
        ``_SSHD_AUTH_OUTCOME_RE``. ``connection_closed`` is the caller's.
        """
        matched_events = []
        if self._FAILED_PASSWORD_RE.search(line):
            matched_events.append("failed_password")
        if self._ACCEPTED_PASSWORD_RE.search(line):
            matched_events.append("accepted_login")
        if self._INVALID_USER_RE.search(line):
            matched_events.append("invalid_user")
        if self._BREAK_IN_ATTEMPT_RE.search(line):
            matched_events.append("break_in_attempt")
        if self._PAM_AUTH_FAILURE_RE.search(line):
            matched_events.append("pam_auth_failure")
        if self._SSH_SESSION_RE.search(line):
            matched_events.append("ssh_session_opened")
        line_is_category_outcome = not self._AUTH_OUTCOME_EVENTS.isdisjoint(
            matched_events
        )
        line_is_outcome = line_is_category_outcome or bool(
            self._SSHD_AUTH_OUTCOME_RE.search(line)
        )
        return matched_events, line_is_outcome

    @staticmethod
    def _pam_counts_as_attempts(outcome_lines: int) -> bool:
        """Whether an IP's PAM failures are its attempts: it has no outcome line.

        The breakdown's rule only. It asks how many ATTEMPTS an IP made, and a
        PAM line is one only where no outcome line — ``Failed``/``Accepted``
        for any method — was written for it. FILE SUMMARY asks something else
        (``_build_summary``): whether a PAM line is already SHOWN there, as a
        ``failed_password`` line, so a keyboard-interactive brute force, whose
        outcomes are in no category the summary lists, keeps its PAM figure.
        """
        return outcome_lines == 0

    @classmethod
    def _auth_attempt_count(cls, outcome_lines: int, ip_events: Counter) -> int:
        """One IP's ``auth total``: attempts, by outcome line (fm#1627).

        ``outcome_lines`` is the number of that IP's sshd outcome lines —
        ``Failed``/``Accepted`` for any method but ``none``. When it is zero the
        ``pam_auth_failure`` count is the attempt count instead — Format B
        logs (``sshd(pam_unix)[PID]: authentication failure; ... rhost=IP``)
        have no outcome line, and without the fallback every IP in them
        would read 0. Both counts are weighted: a ``message repeated N times``
        line is N of them (fm#1669).
        """
        if not cls._pam_counts_as_attempts(outcome_lines):
            return outcome_lines
        return ip_events.get("pam_auth_failure", 0)

    @staticmethod
    def _render_username(user: str) -> str:
        # ``ensure_ascii=False``: a non-ASCII name renders as itself, so the
        # model can pass it to ``search_file``; ``\uXXXX`` matches nothing.
        if is_plain_username(user):
            return user
        return json.dumps(user, ensure_ascii=False)

    def _build_entity_profile(
        self,
        content: str,
        error_lines: set[int] | None = None,
        top_n: int = 20,
        warn_only: bool = False,
    ) -> tuple[str, str]:
        """Scan the full file for key entities and produce a frequency summary.

        Returns ``(file_summary, profile_body)`` — the one-line summary that
        heads ``file_extract`` and the body that goes into ``search_map``.

        All IP and username counts reflect the complete file — not just
        severity-keyword lines. Entities are ranked by total mentions so the
        most active actor always appears first regardless of which log level
        its lines carry.

        An optional annotation "(N on error lines)" is added when an entity
        appears on severity-keyword lines, but this does NOT affect ordering.
        """
        error_lines = error_lines or set()
        ip_all_counts: Counter = Counter()
        ip_error_counts: Counter = Counter()
        user_all_counts: Counter = Counter()
        user_error_counts: Counter = Counter()
        event_counts: Counter = Counter()
        port_counts: Counter = Counter()
        pid_counts: Counter = Counter()
        path_counts: Counter = Counter()
        # Running min/max timestamps per event type for temporal span display
        event_first_ts: dict = {}
        event_last_ts: dict = {}
        # Per-IP burst spans on attack-event lines only (not all lines)
        ip_attack_first_ts: dict = {}
        ip_attack_last_ts: dict = {}
        # Per-IP per-event-type counts for the auth breakdown table
        ip_event_counts: dict[str, Counter] = {}
        # Per-IP count of the LINES carrying at least one auth event. Decides
        # which IPs get a row in the breakdown table (fm#1596), and nothing
        # else: since fm#1627 the ``auth total`` is an attempt count, and a
        # pre-auth probe (``Invalid user X`` then a disconnect) has auth
        # lines and zero attempts — its row must still render.
        ip_auth_line_counts: Counter = Counter()
        # Per-IP count of the LINES carrying an attempt OUTCOME
        # (``_AUTH_OUTCOME_EVENTS``) — the ``auth total`` when non-zero
        # (fm#1627). Kept as its own tally rather than summing the two
        # categories, for the same reason as the line tally above: the
        # per-category counts cannot say whether both fired on one line.
        ip_auth_outcome_counts: Counter = Counter()
        # Per-IP count of outcome lines that match NO auth category —
        # ``Failed publickey``, ``Failed keyboard-interactive/pam`` and the
        # like. Rendered in the breakdown row as ``other_outcome`` so the
        # total always has something beside it that accounts for it.
        ip_other_outcome_counts: Counter = Counter()
        # rsyslog's ``message repeated N times: [ … ]`` is N occurrences of
        # the line inside it (fm#1669). On a line ``sshd_auth`` reads, the
        # three per-IP tallies above that feed the breakdown's numbers —
        # ``ip_event_counts``, ``ip_auth_outcome_counts`` and
        # ``ip_other_outcome_counts`` — count it N times; every LINE count
        # (``event_counts``, ``ip_auth_line_counts``, the entity counts)
        # counts it once, because ``search_file`` finds one line. The IPs
        # that got a weighted count, so the breakdown can say so.
        ip_weighted: set[str] = set()
        # FILE SUMMARY's PAM figure (fm#1654): PAM failure LINES, keyed by
        # the IPs each one was credited to, so the summary can count a line
        # once and apply main's rule per IP — a PAM line is dropped where its
        # IP's ``Failed password`` lines already show it — instead of
        # dropping every PAM line when any line anywhere is one.
        pam_lines_by_ips: Counter = Counter()
        # Per-IP ``accepted_login`` LINES, unweighted: the attacker/legitimate
        # split under "Event types" divides that block's line count, so it
        # counts lines too (fm#1669), not the weighted ``ip_event_counts``.
        ip_accepted_lines: Counter = Counter()
        # Tracks whether the log contains "error state N" lines (mod_jk / similar)
        has_numeric_state_codes = False
        # Syslog service name counts for multi-service logs
        service_counts: Counter = Counter()
        # Syslog hostname counts (BSD-syslog 3rd-field position). Surfaced in
        # entity profile so the agent can identify the source host without
        # parsing raw lines (ISS-008).
        host_counts: Counter = Counter()
        # Windows Update KB package counts (ISS-020). Distinct-value
        # counting prevents the agent from reporting substring occurrences
        # as distinct package count.
        kb_package_counts: Counter = Counter()
        # Windows CBS HRESULT counts (ISS-037). Aggregates by HRESULT hex
        # code so the agent sees a single file-wide total per error code,
        # not per-template halves it has to add together. Symbol mapping
        # is captured separately so the per-HRESULT line can render the
        # canonical symbolic name alongside the code.
        hresult_counts: Counter = Counter()
        hresult_symbols: dict[str, str] = {}
        # Apache mod_jk worker-state counts (ISS-045). Per-state line counts
        # for ``workerEnv in error state N`` lines.
        mod_jk_state_counts: Counter = Counter()
        # BGL alert flag column counts (ISS-015). The BGL RAS log first
        # column classifies fault types; the agent must read the actual
        # column values rather than fabricating flag names from message
        # bodies.
        bgl_flag_counts: Counter = Counter()
        # BGL FATAL-only counts per alert flag (ISS-038). The dominant
        # single FATAL bucket in the BGL 2k fixture is the ``-`` (no
        # alert class) flag carrying APP FATAL ciod control-stream
        # messages — invisible when alert flags are ranked by total
        # line count because the same flag also carries thousands of
        # non-FATAL entries. Splitting FATAL out into its own per-flag
        # breakdown surfaces ciod APP FATAL alongside KERN-prefixed
        # buckets without losing the existing total-line ranking.
        bgl_fatal_flag_counts: Counter = Counter()
        # BGL distinct node identifiers (ISS-016). Surfaces the per-host
        # denominator so the agent can normalize event counts against the
        # number of distinct nodes — a 1778-node BGL cluster generating 347
        # FATAL events is per-node background, not "systemic".
        bgl_nodes: set[str] = set()
        bgl_line_count = 0

        lines = split_log_lines(content)
        for i, line in enumerate(lines):
            is_error = i in error_lines
            # One line = one mention, for every entity type in this
            # profile (fm#1587). ``line_ips`` stays IPv4-only because the
            # auth breakdown below has always correlated IPv4 addresses;
            # widening it to IPv6 is a different change.
            line_ips = distinct_on_line(line, self._IPV4_RE)
            for ip in line_ips + distinct_on_line(line, self._IPV6_RE):
                ip_all_counts[ip] += 1
                if is_error:
                    ip_error_counts[ip] += 1
            if not has_numeric_state_codes and self._STATE_CODE_RE.search(line):
                has_numeric_state_codes = True
            # Read once, here, for the usernames and the events below: a line
            # ``sshd_auth`` reads takes its login name from sshd's user slot
            # (fm#1668), never from a search the client's text can steer.
            sshd = read_sshd_auth_line(line)
            for user in extract_usernames(line, sshd):
                user_all_counts[user] += 1
                if is_error:
                    user_error_counts[user] += 1
            # A klog header ends in the ``file:line]`` that logged the line,
            # a source location, not a host and port (#3422).
            klog = KLOG_HEADER.match(line)
            port_text = line[klog.end() :] if klog else line
            for port_str in distinct_on_line(port_text, PORT_KEYWORD_RE, HOST_PORT_RE):
                if is_port(port_str):
                    port_counts[port_str] += 1
            for pid_str in distinct_on_line(
                line, self._PID_KEYWORD_RE, self._PID_BRACKET_RE
            ):
                if is_pid(pid_str):
                    pid_counts[pid_str] += 1
            for path in distinct_on_line(line, self._HTTP_PATH_RE):
                path_counts[path] += 1
            # Syslog service breakdown — extract base service name from
            # "service[PID]:" and "service(module)[PID]:" patterns.
            svc_m = self._SYSLOG_SERVICE_RE.search(line)
            if svc_m:
                service_counts[svc_m.group(1)] += 1
            # Syslog hostname — only matches BSD-format lines with a
            # service[pid] suffix, so non-syslog content is naturally skipped.
            host_m = self._SYSLOG_HOST_RE.match(line)
            if host_m:
                host_counts[host_m.group(1)] += 1
            # Windows Update KB packages (ISS-020). A line may carry multiple
            # KB references; count each. Counter aggregation makes the
            # final ``len(kb_package_counts)`` the *distinct* count and
            # ``sum(kb_package_counts.values())`` the total occurrences.
            for kb_num in self._KB_PACKAGE_RE.findall(line):
                kb_package_counts[f"KB{kb_num}"] += 1
            # Apache mod_jk worker-state codes (ISS-045). Per-state counts.
            for state_num in self._MOD_JK_STATE_RE.findall(line):
                mod_jk_state_counts[state_num] += 1
            # Windows CBS HRESULTs (ISS-037). Aggregate by hex code so the
            # per-HRESULT total survives message-template fragmentation.
            # Hex is normalised to lowercase so ``0x800F080D`` and
            # ``0x800f080d`` collapse to one key; the symbolic name (if
            # present) is recorded for display alongside the count.
            for hresult_hex, hresult_sym in self._HRESULT_RE.findall(line):
                key = hresult_hex.lower()
                hresult_counts[key] += 1
                if hresult_sym and key not in hresult_symbols:
                    hresult_symbols[key] = hresult_sym
            # BGL RAS alert flag column (ISS-015). Detection is anchored on
            # the full prefix (flag + 10-digit epoch + YYYY.MM.DD) so it
            # only matches genuine BGL-format lines.
            bgl_m = self._BGL_LINE_RE.match(line)
            if bgl_m:
                flag_value = bgl_m.group("flag")
                bgl_flag_counts[flag_value] += 1
                bgl_line_count += 1
                # Distinct node identifiers (ISS-016) — surface the per-host
                # denominator for severity-scale calibration.
                bgl_nodes.add(bgl_m.group("node"))
                # FATAL-by-flag breakdown (ISS-038). The BGL severity
                # column sits at the 9th whitespace-separated token in
                # the canonical format ("FLAG EPOCH DATE NODE TS NODE
                # RAS COMPONENT SEVERITY ..."). Match ``\bFATAL\b`` in
                # the structured prefix only — sufficient to discriminate
                # FATAL lines without a full token-position parser, and
                # robust to the dash-flag variant where the leading ``-``
                # consumes the flag column but the rest of the structure
                # is preserved.
                if self._BGL_FATAL_RE.search(line):
                    bgl_fatal_flag_counts[flag_value] += 1

            # Semantic event classification — also track first/last timestamp
            # per event type so the entity profile can report temporal span.
            # A line ``sshd_auth`` positively reads takes its reading: the
            # words sshd opened its message with, credited to the address in
            # sshd's own slot and to nothing else — a login name, key id or
            # disconnect reason can spell any address. No slot, or an
            # ambiguous one, credits no IP; the event still counts. Every
            # other line is read as before fm#1657: searched, and credited to
            # every IPv4 on it. (``sshd`` was read above, before the usernames.)
            if sshd.read:
                line_events = set(sshd.events)
                line_is_outcome = sshd.outcome
            else:
                searched, line_is_outcome = self._searched_sshd_events(line)
                line_events = set(searched)
            if self._CONNECTION_CLOSED_RE.search(line):
                line_events.add("connection_closed")
            matched_events = [ev for ev in self._LINE_EVENT_ORDER if ev in line_events]
            for ev in matched_events:
                event_counts[ev] += 1
            if sshd.read and (sshd.events or sshd.outcome):
                event_ips = [ip for ip in line_ips if ip == sshd.address]
            else:
                event_ips = line_ips
            # An attempt OUTCOME, for the breakdown's ``auth total``
            # (fm#1627). Decided per line, so a ``Failed password`` line that
            # both the category and the method pattern match is one outcome.
            # ``line_is_other_outcome`` is an outcome neither outcome category
            # names (``Failed publickey``, ``Failed keyboard-interactive/pam``):
            # without its own count in the row, the total would include
            # attempts nothing beside it accounts for.
            line_is_category_outcome = not self._AUTH_OUTCOME_EVENTS.isdisjoint(
                matched_events
            )
            line_is_other_outcome = line_is_outcome and not line_is_category_outcome
            # N on a read ``message repeated N times`` line (fm#1669), else 1.
            weight = sshd.weight if sshd.read else 1
            for ip in event_ips if line_is_outcome else ():
                ip_auth_outcome_counts[ip] += weight
                if line_is_other_outcome:
                    ip_other_outcome_counts[ip] += weight
                if weight > 1:
                    ip_weighted.add(ip)
            if "pam_auth_failure" in matched_events:
                pam_lines_by_ips[tuple(event_ips)] += 1
            if matched_events:
                ts = extract_timestamp(line)
                if ts:
                    for ev in matched_events:
                        if ev not in event_first_ts or ts < event_first_ts[ev]:
                            event_first_ts[ev] = ts
                        if ev not in event_last_ts or ts > event_last_ts[ev]:
                            event_last_ts[ev] = ts
                    # Track per-IP burst spans on attack-event lines — enables
                    # describing per-IP bursty behavior in the entity profile.
                    for ip in event_ips:
                        if ip not in ip_attack_first_ts or ts < ip_attack_first_ts[ip]:
                            ip_attack_first_ts[ip] = ts
                        if ip not in ip_attack_last_ts or ts > ip_attack_last_ts[ip]:
                            ip_attack_last_ts[ip] = ts
                # Per-IP per-event-type counts — correlate IPs with events on the
                # same line so the agent can answer "how many auth attempts did X make"
                # directly from the extract rather than chaining search_file calls.
                # ``event_ips`` is per-line distinct (fm#1587), so an IP written
                # twice on one line no longer counts its event twice.
                # ``ip_auth_line_counts`` applies the same rule one level up,
                # to the EVENT (fm#1596): a line matching two auth categories
                # — "Failed password for invalid user X from IP" matches both
                # failed_password and invalid_user — is one auth
                # LINE, so it increments that tally once while still
                # incrementing each category it matched. The tally decides
                # which IPs get a breakdown row; the ``auth total`` is the
                # outcome tally above (fm#1627).
                line_is_auth = not self._AUTH_EVENTS.isdisjoint(matched_events)
                for ip in event_ips:
                    if ip not in ip_event_counts:
                        ip_event_counts[ip] = Counter()
                    for ev in matched_events:
                        ip_event_counts[ip][ev] += weight
                    if "accepted_login" in matched_events:
                        ip_accepted_lines[ip] += 1
                    if line_is_auth:
                        ip_auth_line_counts[ip] += 1
                        if weight > 1:
                            ip_weighted.add(ip)

        # BGL block is only meaningful when at least one non-dash flag is
        # present (a file with only dash-flag lines is not informative;
        # surfacing it would be noise).
        bgl_has_signal = any(flag != "-" for flag in bgl_flag_counts)

        if not (
            ip_all_counts
            or user_all_counts
            or event_counts
            or port_counts
            or pid_counts
            or path_counts
            or kb_package_counts
            or bgl_has_signal
            or hresult_counts
            or mod_jk_state_counts
        ):
            return "", "ENTITY PROFILE: No entities found"

        # FILE SUMMARY's PAM figure (fm#1654): main's rule, applied per IP. A
        # PAM line counts unless its IP has ``failed_password`` lines, which
        # already show that attempt; a line credited to no IP counts unless
        # the file has a ``failed_password`` line. A line credited to several
        # IPs is one line, shown if any of them lets it through.
        pam_summary_lines = sum(
            n
            for ips, n in pam_lines_by_ips.items()
            if (
                any(not ip_event_counts[ip].get("failed_password") for ip in ips)
                if ips
                else not event_counts.get("failed_password")
            )
        )

        # FILE SUMMARY — returned separately so extract() can place it in file_extract
        first_ts, last_ts, source = extract_time_range_ts(content)
        tr = extract_time_range(content)
        # Whether the range read carries an invented year, as the range is
        # rendered; the sample comes from the content's first lines.
        yearless_ts = is_inferred(source)
        sample_raw_ts = has_yearless_timestamps(content)[1] if yearless_ts else None
        summary = self._build_summary(
            event_counts,
            ip_all_counts,
            user_all_counts,
            path_counts,
            len(lines),
            len(error_lines),
            time_range=tr.get("Time range", ""),
            first_ts=first_ts,
            last_ts=last_ts,
            ip_attack_first_ts=ip_attack_first_ts,
            ip_attack_last_ts=ip_attack_last_ts,
            has_numeric_state_codes=has_numeric_state_codes,
            warn_only=warn_only,
            yearless_timestamps=yearless_ts,
            sample_raw_ts=sample_raw_ts,
            bgl_node_count=len(bgl_nodes),
            bgl_line_count=bgl_line_count,
            kb_package_count=len(kb_package_counts),
            pam_summary_lines=pam_summary_lines,
        )

        # ENTITY PROFILE body — the search map
        parts: list[str] = ["ENTITY PROFILE (full file scan):"]

        # Source host(s) — BSD-syslog 3rd-field hostnames. Surfaced so the
        # agent can identify the source machine without having to parse raw
        # lines. Only shown when ≥5 lines have a recognizable host (avoids
        # noisy single-line matches from non-syslog content).
        sig_hosts = [(h, n) for h, n in host_counts.most_common(8) if n >= 5]
        if sig_hosts:
            parts.append("  Source host(s) (syslog 3rd-field, line counts):")
            for host, n in sig_hosts:
                parts.append(f"    {host}: {n} lines")

        # Top services — only shown for multi-service syslog logs (2+ services
        # each with ≥5 lines). A single dominant service adds no value here.
        sig_services = [(s, n) for s, n in service_counts.most_common(8) if n >= 5]
        if len(sig_services) >= 2:
            parts.append("  Top services (syslog process names, line counts):")
            for svc, n in sig_services:
                parts.append(f"    {svc}: {n} lines")

        # Attacker IP set (ISS-026): any IP that appears in at least one
        # failed_password / invalid_user / break_in_attempt / pam_auth_failure
        # event. Used to split accepted_login lines into attacker-sourced
        # (suspicious) and non-attacker-sourced (likely legitimate)
        # categories — the OpenSSH 2k fixture contains exactly one
        # Accepted password line from an IP that NEVER appears in attack
        # events; without the split the agent describes it as
        # "one successful login among the attempts" and trips the
        # forbidden_claim "claims the attacks succeeded".
        attacker_ips: set[str] = {
            ip
            for ip, counts in ip_event_counts.items()
            if any(counts.get(ev, 0) > 0 for ev in self._ATTACK_EVENTS)
        }

        if event_counts:
            parts.append(
                "  Event types"
                "  [search: use the exact string shown with search_file]:"
            )
            for event, count in event_counts.most_common():
                search_str = self._EVENT_SEARCH_STRINGS.get(event, event)
                # Temporal span: full first→last range for this event type.
                # search_file returns only 20 results — a sample; use this span.
                span_note = ""
                rate_note = ""
                ft = event_first_ts.get(event)
                lt = event_last_ts.get(event)
                if ft and lt and ft != lt:
                    delta_secs = (lt - ft).total_seconds()
                    if delta_secs >= 3600:
                        span_str = f"~{delta_secs / 3600:.1f}h"
                    elif delta_secs >= 60:
                        span_str = f"~{int(delta_secs / 60)}min"
                    else:
                        span_str = f"~{int(delta_secs)}s"
                    span_note = (
                        f"  span:{ft.strftime('%H:%M:%S')}→{lt.strftime('%H:%M:%S')}"
                        f" ({span_str})"
                    )
                    # Rate annotation (ISS-016): events/hour normalized over
                    # the per-event-type temporal span. Only emit for
                    # high-count events where the rate is statistically
                    # meaningful — below MIN_RATE_EVENT_COUNT a per-hour
                    # extrapolation would be misleading.
                    if count >= self.MIN_RATE_EVENT_COUNT and delta_secs > 0:
                        rate_per_hour = count / (delta_secs / 3600)
                        if rate_per_hour >= 1:
                            rate_str = f"~{rate_per_hour:.1f}/h"
                        else:
                            # Sub-1/hour rate: show /day for readability
                            rate_per_day = rate_per_hour * 24
                            rate_str = f"~{rate_per_day:.1f}/day"
                        rate_note = f"  rate:{rate_str}"
                rdns_note = (
                    "  [reverse-DNS mismatch trigger]"
                    if event == "break_in_attempt"
                    else ""
                )
                parts.append(
                    f'    {event}: {count}  ["{search_str}"]{span_note}{rate_note}{rdns_note}'
                )
                # ISS-026: per-IP attacker-vs-legitimate breakdown for
                # accepted_login lines. Surfaces directly under the headline
                # event count so the LLM reads the disambiguation as part
                # of the same fact, not as a separate signal it might miss.
                # Skipped when there are no accepted_login events or when
                # no accepted IPs are recorded (e.g. PAM-style "session
                # opened" logs where rhost is on a different line).
                if event == "accepted_login":
                    attacker_accepted = 0
                    legitimate_accepted = 0
                    for ip, n in ip_accepted_lines.items():
                        if ip in attacker_ips:
                            attacker_accepted += n
                        else:
                            legitimate_accepted += n
                    if attacker_accepted or legitimate_accepted:
                        parts.append(
                            f"      {attacker_accepted} from attacker IPs"
                            " (IPs that also have failed/invalid/break-in events)"
                        )
                        parts.append(
                            f"      {legitimate_accepted} from non-attacker IPs"
                            " (likely legitimate sessions)"
                        )

        if ip_all_counts:
            parts.append(
                "  Distinct IPs"
                "  [search: pass the IP string to search_file;"
                " mention count = all line occurrences across all event types,"
                " not auth-specific — see IP auth breakdown below for event-specific counts]:"
            )
            for ip, total in ip_all_counts.most_common(top_n):
                error_n = ip_error_counts.get(ip, 0)
                annotation = f"  ({error_n} on error lines)" if error_n else ""
                parts.append(
                    f"    {ip}: {total} line occurrences (all event types){annotation}"
                )

        # Auth breakdown table: per-IP counts for each auth event type, beside
        # the number of auth ATTEMPTS from that IP. Use this to answer "how
        # many auth attempts did X make" directly — do not use the total
        # line-occurrence count above for that.
        # ``auth total`` counts attempts by their OUTCOME line (fm#1627):
        # sshd writes one password try against an invalid user as three
        # lines carrying the IP (Invalid user, pam_unix authentication
        # failure, Failed password), and exactly one of them — the
        # ``Failed password`` / ``Accepted`` line — is written once per try.
        # Counting auth LINES (fm#1596) rendered three attempts as 9, and
        # summing the categories before that as 12. Where an IP has no
        # outcome line at all the PAM failure count stands in — Format B
        # logs (loghub Linux) write nothing else per attempt.
        # Row MEMBERSHIP stays on any auth line, not on the total: an IP
        # with only ``Invalid user`` lines logged no outcome, so its total is
        # 0, but the row still shows what it did. An outcome line no
        # category names (``Failed publickey``) also earns a row.
        auth_ips = [
            ip
            for ip, _ in ip_all_counts.most_common(top_n)
            if ip_auth_line_counts.get(ip, 0) or ip_other_outcome_counts.get(ip, 0)
        ]
        if auth_ips:
            # Said only where it applies, so a file with no weighted row
            # renders exactly as it did before fm#1669.
            repeat_note = (
                ' A "message repeated N times" line counts N times in these'
                ' per-IP numbers; "Event types" and FILE SUMMARY count it once,'
                " as one line."
                if ip_weighted.intersection(auth_ips[:5])
                else ""
            )
            parts.append(
                "  IP auth breakdown"
                " [use these event-specific counts for auth questions,"
                " not the line-occurrence counts above."
                " auth total = auth ATTEMPTS from that IP, counted by sshd"
                ' outcome line ("Failed <method> for" / "Accepted <method> for",'
                " any method but none), one per attempt;"
                " where the IP has none, its PAM authentication-failure lines."
                " Invalid user and PAM lines accompany an attempt and are not"
                " added to it. auth total=0 means no authentication outcome"
                " and no PAM failure was logged for that IP."
                " other_outcome = outcome lines for a method the"
                " categories do not name (e.g. publickey failures,"
                " keyboard-interactive)."
                f"{repeat_note}"
                " Do not add the per-event numbers — sshd logs one attempt on"
                " several lines, and one line can match several events"
                ' (e.g. "Failed password for invalid user")]:'
            )
            for ip in auth_ips[:5]:
                ev_parts = [
                    f"{ev}={ip_event_counts[ip][ev]}"
                    for ev in self._AUTH_EVENT_ORDER
                    if ip_event_counts.get(ip, {}).get(ev, 0)
                ]
                if ip_other_outcome_counts.get(ip, 0):
                    ev_parts.append(f"other_outcome={ip_other_outcome_counts[ip]}")
                attempts = self._auth_attempt_count(
                    ip_auth_outcome_counts.get(ip, 0),
                    ip_event_counts.get(ip, Counter()),
                )
                parts.append(f"    {ip}: {', '.join(ev_parts)} → auth total={attempts}")

        if user_all_counts:
            total_distinct = len(user_all_counts)
            parts.append(
                f"  Distinct usernames ({total_distinct} total)"
                "  [search: pass the username to search_file;"
                " count = LINES the account appears on, not text occurrences —"
                " a line naming it twice (e.g. 'for invalid user X') counts"
                " once, so search_file may return more hits than the count]:"
            )
            for user, total in user_all_counts.most_common():
                error_n = user_error_counts.get(user, 0)
                annotation = f"  ({error_n} on error lines)" if error_n else ""
                parts.append(
                    f"    {self._render_username(user)}: {total} lines{annotation}"
                )

        # "lines", not "mentions"/"requests": every ENTITY count in this
        # profile is the number of LINES the value appears on (fm#1587), the
        # same unit the username block above states in full. The three
        # non-entity tallies below (KB packages, HRESULTs, mod_jk states) are
        # per match by design and say "occurrences".
        if port_counts:
            parts.append(f"  Distinct Ports: {len(port_counts)}")
            for port, count in port_counts.most_common(top_n):
                parts.append(f"    {port}: {count} lines")

        if pid_counts:
            parts.append(f"  Distinct PIDs: {len(pid_counts)}")
            for pid, count in pid_counts.most_common(top_n):
                parts.append(f"    {pid}: {count} lines")

        if path_counts:
            parts.append(f"  HTTP Paths: {len(path_counts)}")
            for path, count in path_counts.most_common(top_n):
                parts.append(f"    {path}: {count} lines")

        # BGL RAS alert flag column (ISS-015). Surface distinct flag values
        # with line counts so the agent reads the structured first column
        # rather than fabricating flag names from message bodies. Only
        # surfaced when at least one non-dash flag is present.
        if bgl_has_signal:
            distinct_flags = len(bgl_flag_counts)
            parts.append(
                f"  BGL alert flags (RAS first column, {distinct_flags} distinct):"
            )
            for flag, count in bgl_flag_counts.most_common():
                if flag == "-":
                    parts.append(f"    - (no alert class): {count}")
                else:
                    parts.append(f"    {flag}: {count}")
            # FATAL-by-flag breakdown (ISS-038). The total-line ranking
            # above hides the dominant single FATAL bucket whenever the
            # heaviest flag also carries lots of non-FATAL traffic — in
            # the BGL 2k fixture, ``-`` (no alert class) tops the total
            # ranking with 1857 lines but its 204 FATAL entries (all APP
            # FATAL ciod control-stream messages) are the largest single
            # FATAL bucket in the file. Splitting FATAL out here keeps
            # the existing ranking intact while making the FATAL
            # distribution directly readable.
            if bgl_fatal_flag_counts:
                total_fatal = sum(bgl_fatal_flag_counts.values())
                parts.append(
                    f"  BGL FATAL by alert flag ({total_fatal} FATAL lines"
                    f" total, ranked by FATAL count — independent of the"
                    f" total-line ranking above):"
                )
                for flag, count in bgl_fatal_flag_counts.most_common():
                    if flag == "-":
                        parts.append(
                            f"    - (no alert class — typically APP FATAL"
                            f" ciod control-stream messages): {count}"
                        )
                    else:
                        parts.append(f"    {flag}: {count}")

        # Apache mod_jk worker-state codes (ISS-045). The Apache 2k fixture
        # carries 539 ``workerEnv in error state N`` lines split across 5
        # states (state 6 dominant at 369, then 7/8/9/10). Without an
        # extractor block, the agent estimates per-state counts from sample
        # snippets and mis-attributes the aggregate. Surface the full
        # per-state breakdown plus the total so summary turns can quote
        # exact magnitudes.
        if mod_jk_state_counts:
            distinct_states = len(mod_jk_state_counts)
            # Occurrences, not lines: ``mod_jk_state_counts`` is one of the
            # three deliberately per-match tallies (fm#1587), so a line
            # carrying two state codes contributed two.
            total_state_matches = sum(mod_jk_state_counts.values())
            parts.append(
                f"  mod_jk worker error states ({distinct_states} distinct,"
                f" {total_state_matches} occurrences total — Apache → Tomcat connector"
                f" failure modes; specific state-code meanings are not"
                f" documented in the log itself):"
            )
            # Sort numerically (state 6, 7, 8, 9, 10) rather than by count
            # so the listing reflects state-code ordering.
            for state in sorted(mod_jk_state_counts, key=lambda s: int(s)):
                count = mod_jk_state_counts[state]
                parts.append(f"    state {state}: {count}")

        # Windows Update KB packages (ISS-020). Surface DISTINCT count
        # explicitly so the agent does not conflate substring occurrences
        # (one per install/uninstall/check event) with distinct package
        # count. Sample names listed for orientation; full list is
        # available via search_file with the "Package_for_KB" prefix.
        if kb_package_counts:
            distinct_kb = len(kb_package_counts)
            total_occurrences = sum(kb_package_counts.values())
            parts.append(
                f"  Distinct KB packages: {distinct_kb}"
                f"  ({total_occurrences} total Package_for_KB substring occurrences"
                f" — multiple events per package; use the distinct count for"
                f' "how many packages")'
            )
            sample = ", ".join(kb for kb, _ in kb_package_counts.most_common(8))
            parts.append(f"    sample: {sample}")

        # Windows CBS HRESULTs (ISS-037). The template-counts block reports
        # per-template halves of any HRESULT that appears across multiple
        # message templates (e.g. ``Expecting attribute name`` AND ``Failed
        # to get next element`` both carry ``CBS_E_MANIFEST_INVALID_ITEM``).
        # Surface the per-HRESULT aggregate here so the agent has a single
        # authoritative file-wide total for each code, not two halves it
        # has to recognise as the same error.
        if hresult_counts:
            distinct_codes = len(hresult_counts)
            total_hresult_occurrences = sum(hresult_counts.values())
            parts.append(
                f"  HRESULT codes (file-wide totals across all message"
                f" templates, {distinct_codes} distinct,"
                f" {total_hresult_occurrences} occurrences): [use these"
                f" totals — the per-template counts in the search map split"
                f" the same code across multiple templates]"
            )
            for code, count in hresult_counts.most_common(top_n):
                symbol = hresult_symbols.get(code)
                if symbol:
                    parts.append(f"    {code} ({symbol}): {count}")
                else:
                    parts.append(f"    {code}: {count}")

        # Go panic goroutine block summary (ISS-052). Detect ``goroutine N
        # [state]:`` headers + their trailing ``created by`` provenance.
        # Surface state distribution (which scheduler/state mix is panicking)
        # and spawn-source distribution (where the racing goroutines come
        # from). The leaf panic frames are already in the crime-scene
        # snippets; this block is about the relational structure.
        goroutine_block = self._summarize_goroutine_blocks(content)
        if goroutine_block:
            parts.append(goroutine_block)

        return summary, "\n".join(parts)

    def _summarize_goroutine_blocks(self, content: str) -> str:
        """Parse Go runtime panic goroutine blocks. Return a structured
        summary block, or ``""`` when no goroutine headers are present.

        A goroutine block starts at a ``goroutine N [state]:`` line and runs
        until the next blank line OR the next goroutine header. The trailing
        ``created by <FUNC>`` line, if present, names the spawn site for that
        goroutine — preserved as a tagged field so the agent can answer
        "where do the racing goroutines come from?" without re-parsing the
        body. ISS-052 (Go panic structural pass).
        """
        state_counts: Counter[str] = Counter()
        spawn_counts: Counter[str] = Counter()
        goroutine_count = 0
        in_block = False

        for line in content.split("\n"):
            header = self._GOROUTINE_HEADER_RE.match(line)
            if header:
                state_counts[header.group(2)] += 1
                goroutine_count += 1
                in_block = True
                continue
            if in_block:
                if not line.strip():
                    in_block = False
                    continue
                spawn = self._GOROUTINE_CREATED_BY_RE.match(line)
                if spawn:
                    spawn_counts[spawn.group(1)] += 1

        if goroutine_count == 0:
            return ""

        lines = [
            f"  Go goroutine blocks ({goroutine_count} total"
            f" — runtime panic dump structure):",
            "    states:",
        ]
        for state, count in state_counts.most_common():
            lines.append(f"      {state}: {count}")
        # Annotate the spawn-coverage gap. ``goroutine 1`` (the entry-point
        # main goroutine) and any goroutine present in the dump but lacking
        # a ``created by`` line have no spawn provenance — call this out so
        # the agent does not assume the listed spawners account for every
        # goroutine.
        spawned_total = sum(spawn_counts.values())
        unknown_spawn = goroutine_count - spawned_total
        if spawn_counts:
            header = "    spawned by (created-by provenance"
            if unknown_spawn > 0:
                header += (
                    f"; {unknown_spawn} of {goroutine_count} goroutines"
                    f" have no created-by line — typically goroutine 1 / main"
                )
            header += "):"
            lines.append(header)
            for func, count in spawn_counts.most_common():
                lines.append(f"      {func}: {count}")
        elif unknown_spawn > 0:
            lines.append(
                f"    spawned by: unknown for all {goroutine_count} goroutines"
                f" (no created-by lines present — typically a single-goroutine"
                f" panic)"
            )
        return "\n".join(lines)

    @staticmethod
    def _detect_log_pattern(
        event_counts: "Counter[str]",
        path_counts: "Counter[str]",
        error_count: int,
        total_lines: int,
    ) -> str:
        """Return a one-phrase pattern interpretation for the FILE SUMMARY, or ''."""
        failed = event_counts.get("failed_password", 0)
        accepted = event_counts.get("accepted_login", 0)
        invalid = event_counts.get("invalid_user", 0)

        # SSH brute-force: failures dominate with few or no successes
        if failed > 0 and (accepted == 0 or failed >= 3 * accepted):
            return "SSH credential-stuffing/brute-force pattern"

        # General SSH authentication activity
        if failed > 0 or invalid > 0 or accepted > 0:
            return "SSH authentication activity"

        # HTTP: paths detected
        if path_counts:
            if error_count > 0 and error_count / max(total_lines, 1) > 0.05:
                return "HTTP error pattern"
            return "HTTP access log"

        return ""

    # PAM is special in FILE SUMMARY's dominant-activity picker: in Format A
    # logs (OpenSSH "pam_unix(sshd:auth):") a PAM line accompanies a
    # ``Failed password`` line and duplicates it, but in Format B logs (loghub
    # Linux "sshd(pam_unix)[PID]:") there is no such line and pam_auth_failure
    # IS the auth signal. Which it is, is decided per IP (fm#1654):
    # ``_build_entity_profile`` passes the result in as ``pam_summary_lines``.

    def _build_summary(
        self,
        event_counts: "Counter[str]",
        ip_counts: "Counter[str]",
        user_counts: "Counter[str]",
        path_counts: "Counter[str]",
        total_lines: int,
        error_count: int,
        time_range: str = "",
        first_ts=None,
        last_ts=None,
        ip_attack_first_ts: dict = None,
        ip_attack_last_ts: dict = None,
        has_numeric_state_codes: bool = False,
        warn_only: bool = False,
        yearless_timestamps: bool = False,
        sample_raw_ts: str | None = None,
        bgl_node_count: int = 0,
        bgl_line_count: int = 0,
        kb_package_count: int = 0,
        *,
        pam_summary_lines: int,
    ) -> str:
        """Return a compact FILE SUMMARY (2–4 sentences) describing dominant
        activity, top source, and key absences.

        ``pam_summary_lines`` is the ``pam_auth_failure`` figure the summary
        shows, and it has no default, so no caller can erase it by omission:
        the PAM failure lines not already shown as a ``failed_password`` line
        of the same IP (``_build_entity_profile``). That is main's rule, per
        IP. It differs from the breakdown's ``_pam_counts_as_attempts`` on
        purpose: the breakdown counts ATTEMPTS, and any outcome line is one;
        the summary lists event CATEGORIES, and a PAM line only duplicates a
        category it shows — ``Failed keyboard-interactive/pam`` is in none, so
        its PAM lines are the summary's only auth signal.

        Prepended to the entity profile so it survives context truncation and
        gives the agent an immediate orientation without requiring it to parse
        the full entity table.
        """
        sentences = []

        # Interpretation-first: name the pattern before listing counts
        pattern = self._detect_log_pattern(
            event_counts, path_counts, error_count, total_lines
        )
        if pattern:
            n_distinct_ips = len(ip_counts)
            if "brute-force" in pattern and n_distinct_ips > 1:
                pattern = f"{pattern} ({n_distinct_ips} distinct source IPs)"
            sentences.append(f"{pattern}.")

        # Windows CBS format note (ISS-028). When the file references
        # ≥MIN_KB_PACKAGES_FOR_CBS_NOTE distinct ``Package_for_KB<N>``
        # packages it is a Component-Based Servicing log — HRESULT
        # entries here are servicing results logged at Info severity,
        # not application crashes or network/firewall events. Without
        # this note the agent describes 0x800f080d / 0x80004005 lines
        # as "application-level failures" or "network connectivity
        # events" (logs-windows-01 q5), tripping the forbidden_claims
        # "claims application crashes appear" and "fabricates network
        # or firewall events".
        if kb_package_count >= self.MIN_KB_PACKAGES_FOR_CBS_NOTE:
            sentences.append(
                "Format: Windows CBS (Component-Based Servicing) log."
                " HRESULT entries are Info-severity Windows Update servicing"
                " results, not application crashes or network events."
            )

        # Break-in attempt trigger IMMEDIATELY after the pattern — POSSIBLE BREAK-IN
        # ATTEMPT is a specific OpenSSH warning; placing it early ensures agents see
        # what triggers it even when answering a focused count question.
        if event_counts.get("break_in_attempt", 0) > 0:
            ba_count = event_counts["break_in_attempt"]
            sentences.append(
                f"{ba_count} POSSIBLE BREAK-IN ATTEMPT warnings"
                f" (OpenSSH trigger: each fired because the connecting IP's PTR"
                f" record did not match the IP address — reverse-DNS mismatch)."
            )

        # Dominant activity counts. pam_auth_failure shows only the PAM lines
        # no failed_password line of the same IP already shows (fm#1654) —
        # per IP, not dropped file-wide whenever any line is a
        # failed_password: a Format B host sharing a file with an OpenSSH one
        # keeps its failures here as its breakdown row does. The key keeps its
        # place, so ties break as before.
        summary_events = Counter(
            {
                k: (pam_summary_lines if k == "pam_auth_failure" else v)
                for k, v in event_counts.items()
            }
        )
        summary_events = Counter({k: v for k, v in summary_events.items() if v > 0})
        top_events = summary_events.most_common(3)
        if top_events:
            ev_summary = ", ".join(
                f"{name.replace('_', ' ')} ({count})" for name, count in top_events
            )
            sentences.append(f"Dominant activity: {ev_summary}.")
        elif error_count > 0:
            non_flagged = total_lines - error_count
            sentences.append(
                f"{error_count} severity-flagged lines out of {total_lines} total."
            )
            # Surface non-flagged line count and its operational implication.
            # When ≥25% of lines are INFO/DEBUG-level, the service was still
            # partially operational alongside the severity-flagged events —
            # agents must not treat severity counts alone as evidence of
            # complete failure.
            if non_flagged >= max(10, int(total_lines * 0.1)):
                non_flagged_pct = non_flagged / total_lines
                if non_flagged_pct >= 0.25:
                    sentences.append(
                        f"{non_flagged} lines ({non_flagged_pct:.0%}) carry no"
                        " severity flag (INFO/DEBUG-level entries) — service"
                        " activity continued throughout the log period"
                        " alongside the WARN/ERROR events."
                    )
                else:
                    sentences.append(
                        f"{non_flagged} lines carry no severity flag"
                        " (INFO/DEBUG-level normal-operation entries)."
                    )

        # Root targeting — explicitly call out root password guessing when present
        root_count = user_counts.get("root", 0)
        if root_count > 0 and pattern and "brute-force" in pattern:
            sentences.append(f"Includes {root_count} root login attempts.")

        # Successful SSH sessions — noted immediately after attack context so the
        # agent includes them in summaries rather than focusing only on failures.
        ssh_success = event_counts.get("ssh_session_opened", 0)
        if ssh_success > 0:
            if pattern and "brute-force" in pattern:
                prefix = "Despite attack traffic, "
            else:
                prefix = ""
            ssh_search = self._EVENT_SEARCH_STRINGS["ssh_session_opened"]
            sentences.append(
                f"{prefix}{ssh_success} successful SSH session(s) opened"
                f" (search: '{ssh_search}')."
            )

        # Per-IP burst pattern for brute-force attacks — each source IP attacks in
        # a concentrated burst at different times; combined activity spans the full
        # log period. This directly answers temporal distribution questions.
        if (
            pattern
            and "brute-force" in pattern
            and ip_attack_first_ts
            and ip_attack_last_ts
        ):
            top_ips = [
                ip for ip, _ in ip_counts.most_common(3) if ip in ip_attack_first_ts
            ]
            if len(top_ips) >= 2:
                has_bursts = any(
                    ip_attack_first_ts.get(ip)
                    and ip_attack_last_ts.get(ip)
                    and ip_attack_first_ts[ip] != ip_attack_last_ts[ip]
                    for ip in top_ips[:3]
                )
                if has_bursts:
                    sentences.append(
                        "Per-IP burst pattern: attacks NOT evenly distributed —"
                        " each source concentrates attempts in a short burst"
                        " at different times, with combined activity spanning"
                        " the full log period."
                    )

        # Top source IP
        if ip_counts:
            top_ip, top_count = ip_counts.most_common(1)[0]
            # "lines", like every other entity count (fm#1587). This one
            # sits in FILE SUMMARY, which survives context truncation when
            # the ENTITY PROFILE does not, so a stale unit here is the most
            # expensive one to leave.
            sentences.append(f"Top source: {top_ip} ({top_count} lines).")

        # Key absences the agent can confidently answer without searching
        absent = []
        if warn_only:
            # Severity-flagged lines are WARN/WARNING only — explicitly note
            # the absence of higher-severity entries so the agent can answer
            # "were there any errors/failures?" questions correctly without
            # hedging that WARNs "could lead to" errors.
            absent.append("no ERROR or FATAL entries (highest severity is WARN)")
        if not path_counts:
            absent.append("no HTTP traffic")
        if absent:
            sentences.append(f"Absent: {', '.join(absent)}.")

        # Numeric state codes: log sources like mod_jk use internal state numbers
        # not documented in the log itself. Embed the note here so the agent reads
        # it before asserting meanings from training data.
        if has_numeric_state_codes:
            sentences.append(
                '[Note: numeric state codes (e.g. "error state 6") are internal'
                " values — their specific meanings are not documented in this log.]"
            )

        # Time range with computed duration — surfaces full log span so agent
        # cross-references correctly and can answer duration questions directly.
        # ISS-049 (HIGH operator-misdirection): the underlying boundary-scan
        # already returns the correct end_ts when a session crosses midnight,
        # but the agent ignored the implicit date-change in the formatted
        # range string. Surface (a) duration in ``Xh Ym`` form (concrete) and
        # (b) an explicit "spans N calendar dates" tag when start.date !=
        # end.date so the LLM cannot collapse the duration to the same-day
        # arithmetic.
        log_span_secs = 0.0
        if time_range and time_range != "unknown":
            duration_note = ""
            cross_date_note = ""
            if first_ts and last_ts and last_ts > first_ts:
                log_span_secs = (last_ts - first_ts).total_seconds()
                if log_span_secs >= 3600:
                    hours = int(log_span_secs // 3600)
                    minutes = int((log_span_secs % 3600) // 60)
                    duration_note = f" ({hours}h {minutes}m duration)"
                elif log_span_secs >= 60:
                    # Match the ``Xh Ym`` format above — both branches use
                    # exact integer division, so neither needs a ``~`` prefix.
                    duration_note = f" ({int(log_span_secs / 60)}m duration)"
                if first_ts.date() != last_ts.date():
                    days_spanned = (last_ts.date() - first_ts.date()).days + 1
                    midnight_clause = (
                        " — session crosses midnight" if days_spanned == 2 else ""
                    )
                    cross_date_note = (
                        f" [spans {days_spanned} calendar dates{midnight_clause}]"
                    )
            sentences.append(
                f"Log time range: {time_range}{duration_note}{cross_date_note}."
            )
            if yearless_timestamps:
                # Syslog BSD timestamps omit the year. The time_range is
                # rendered without a year (see extract_time_range). Add an
                # explicit note so the agent does not fabricate one.
                example_clause = f" (e.g., '{sample_raw_ts}')" if sample_raw_ts else ""
                sentences.append(
                    f"[Note: timestamps in this log have no year{example_clause}."
                    f" Do not assert a specific calendar year in any answer.]"
                )

        # Severity-scale calibration (ISS-016): when a clear time span is known
        # and the file has ≥MIN_RATE_EVENT_COUNT severity-flagged events, surface
        # an effective per-hour rate. Without this, raw counts read as alarming
        # ("347 FATAL events!") even when the rate is well within fault-tolerant
        # background levels (~7/h over 46h on a 1778-node cluster). Fact-based,
        # not interpretive: the rate is reported, the agent decides what it means.
        if error_count >= self.MIN_RATE_EVENT_COUNT and log_span_secs > 0:
            span_hours = log_span_secs / 3600
            rate_per_hour = error_count / max(span_hours, 1e-9)
            if rate_per_hour >= 1:
                rate_phrase = f"~{rate_per_hour:.1f} events/hour"
            else:
                rate_per_day = rate_per_hour * 24
                rate_phrase = f"~{rate_per_day:.1f} events/day"
            if span_hours >= 1:
                span_phrase = f"~{span_hours:.1f}h"
            else:
                span_phrase = f"~{int(log_span_secs / 60)}min"
            sentences.append(
                f"Effective rate: {rate_phrase} of severity-flagged activity"
                f" over a {span_phrase} span — normalize against this when"
                f" characterizing severity (use rate, not absolute count)."
            )

        # Distinct BGL node count (ISS-016): for BlueGene/L RAS logs, the
        # per-node denominator is essential context — a 1778-node cluster
        # producing 347 FATAL events is per-node background, not "systemic".
        # Surface only when the BGL line detector fires on enough lines to
        # avoid noise from incidental matches in non-BGL content.
        if bgl_node_count > 0 and bgl_line_count >= self.MIN_BGL_NODE_SURFACE_LINES:
            sentences.append(
                f"Distinct BGL nodes: {bgl_node_count}"
                f" (across {bgl_line_count} BGL-format lines)"
                f" — events spread across this many hosts; normalize per-node"
                f" before calling activity 'systemic' or 'widespread'."
            )

        if not sentences:
            return ""
        return "FILE SUMMARY: " + " ".join(sentences)
