"""``search_file``'s regex search, a phased job of ``worker_process`` run as
``python -m`` by ``SearchFileTool`` (Principle 14, #2686), and its keyword
search, which the tool runs in the API process by the same window rule.

The model writes the pattern, so it never runs in the API process: each search
runs here, under a CPU-time deadline (``ITIMER_PROF``, whose ``SIGPROF`` ends
the process, inside C code too). The request names the pattern, the format,
the context lines and the result cap (at least 1); the file is its one raw
part. The search reads the file a line at a time and keeps only the windows it
returns, so its memory is the file's text and those windows. The answer is a
JSON head (the total, and each result with its text field ``None``) and each
result's text raw, so the output is bounded by the file's text and its
line-number prefixes. It imports ``io``, ``json``, ``re``, ``signal`` and
``worker_process`` only.
"""

import io
import json
import re
import signal
import sys
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from faultmaven.infrastructure import worker_process

#: A result's text field, sent raw: an excerpt, or a matched line.
_TEXT_FIELDS = ("excerpt", "content")

#: What ``re.compile`` raises for a pattern it cannot build: the model's own
#: pattern at fault, answered as invalid (a group nested past the parser's
#: recursion, a repeat count past its range).
PATTERN_ERRORS = (re.error, OverflowError, RecursionError)


def _lines(content: str) -> Iterator[str]:
    """``content.split("\\n")``, one line at a time."""
    start = 0
    while (end := content.find("\n", start)) >= 0:
        yield content[start:end]
        start = end + 1
    yield content[start:]


def _compile(pattern: str) -> "re.Pattern[str] | str":
    try:
        return re.compile(pattern, re.IGNORECASE | re.MULTILINE)
    except PATTERN_ERRORS as e:
        # The text describes the model's own pattern, not our system.
        return str(e)


def _merged_windows(
    content: str,
    found: Callable[[str], Any],
    context_lines: int,
    cap: int,
    fields: Callable[[int, Any], Dict[str, Any]],
    joined: Callable[[Dict[str, Any], int, int, Any], None],
) -> Tuple[List[Dict[str, Any]], int]:
    """One pass over the lines: each line ``found`` answers for (``None`` is a
    miss) has a window of ``context_lines`` either side, clamped to the file.
    A window that starts within the last one joins it (``joined``), else it
    opens the next, with its ``fields``. The first ``cap`` merged windows are
    kept, and their excerpts filled; all are counted."""
    count = content.count("\n") + 1
    kept: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    total = 0
    for i, line in enumerate(_lines(content)):
        answer = found(line)
        if answer is None:
            continue
        start, end = max(0, i - context_lines), min(count, i + context_lines + 1)
        if current is not None and start + 1 <= current["line_end"]:
            joined(current, start, end, answer)
            continue
        total += 1
        current = {"excerpt": None, "line_start": start + 1, "line_end": end}
        current.update(fields(i, answer))
        if len(kept) < cap:
            kept.append(current)
    _fill_excerpts(content, kept)
    return kept, total


def _matched_lines(
    content: str, found: Callable[[str], Any], cap: int
) -> Tuple[List[Dict[str, Any]], int]:
    """The first ``cap`` lines ``found`` answers for, as
    ``{"line": N, "content": "N: ..."}``, numbered here so the API process
    copies no line, and how many there are."""
    kept: List[Dict[str, Any]] = []
    total = 0
    for i, line in enumerate(_lines(content)):
        if found(line) is not None:
            total += 1
            if len(kept) < cap:
                kept.append({"line": i + 1, "content": f"{i + 1}: {line}"})
    return kept, total


def regex_excerpts(
    content: str, pattern: str, context_lines: int, cap: int
) -> Tuple[List[Dict[str, Any]], int]:
    """The first ``cap`` merged windows around the lines the pattern matches,
    with context, and how many there are."""
    regex = _compile(pattern)
    if isinstance(regex, str):
        return [{"error": f"Invalid regex pattern: {regex}"}], 1

    def joined(window: Dict[str, Any], _start: int, end: int, _: Any) -> None:
        if end > window["line_end"]:
            window["line_end"] = end
            window["relevance"] = 0  # as the dict merge marks an extension

    # Smaller context for regex
    return _merged_windows(
        content,
        regex.search,
        min(context_lines, 10),
        cap,
        lambda i, _: {"match_line": i + 1},
        joined,
    )


def _keywords(query: str) -> Tuple[List[str], List[str]]:
    """The query's words of more than two characters, lowered, duplicates kept;
    and each once, in query order: the terms a line is tested against."""
    keywords = [kw.lower() for kw in query.split() if len(kw) > 2]
    return keywords, list(dict.fromkeys(keywords))


def _has_all(terms: List[str]) -> Callable[[str], Optional[int]]:
    def found(line: str) -> Optional[int]:
        low = line.lower()
        return 0 if all(t in low for t in terms) else None

    return found


def keyword_excerpts(
    content: str, query: str, context_lines: int, cap: int
) -> Tuple[List[Dict[str, Any]], int]:
    """The first ``cap`` merged windows around the lines holding every keyword
    of ``query``, and how many there are. When none does and it has two or
    more keywords, the windows around the lines holding any, a partial match,
    each marked with the first keyword in query order its first line holds (the
    window at line 1: any of lines 1 to ``context_lines + 1``).
    ``matched_keywords`` and ``relevance`` count duplicates, as the query does."""
    keywords, terms = _keywords(query)
    if not keywords:
        return [], 0

    def joined(window: Dict[str, Any], start: int, end: int, term: int) -> None:
        window["line_end"] = max(window["line_end"], end)
        if start == 0 and term < terms.index(window["matched_keywords"][0]):
            window["matched_keywords"] = [terms[term]]

    every = _merged_windows(
        content,
        _has_all(terms),
        context_lines,
        cap,
        lambda *_: {"matched_keywords": list(keywords), "relevance": 1.0},
        joined,
    )
    if every[1] or len(keywords) < 2:
        return every

    def first_term(line: str) -> Optional[int]:
        low = line.lower()
        return next((n for n, t in enumerate(terms) if t in low), None)

    return _merged_windows(
        content,
        first_term,
        context_lines,
        cap,
        lambda _, term: {
            "matched_keywords": [terms[term]],
            "relevance": 1 / len(keywords),
            "partial_match": True,
        },
        joined,
    )


def keyword_lines(
    content: str, query: str, cap: int
) -> Tuple[List[Dict[str, Any]], int]:
    """The first ``cap`` lines holding every keyword of ``query``, and how many
    there are."""
    keywords, terms = _keywords(query)
    return _matched_lines(content, _has_all(terms), cap) if keywords else ([], 0)


def _fill_excerpts(content: str, windows: List[Dict[str, Any]]) -> None:
    """Each window's excerpt, written in one more pass over the lines into a
    buffer that holds only its text, and read out of it once."""
    at, text = 0, io.StringIO()
    for i, line in enumerate(_lines(content), start=1):
        if at == len(windows):
            return
        if i > windows[at]["line_start"]:
            text.write("\n")
        if i >= windows[at]["line_start"]:
            text.write(f"{i}: {line}")
        if i == windows[at]["line_end"]:
            windows[at]["excerpt"] = text.getvalue()
            at, text = at + 1, io.StringIO()


def write_texts(
    content: str, results: List[Dict[str, Any]], names: Dict[str, str]
) -> None:
    """Make the ``results`` of a search over a marked copy of ``content`` (#3710)
    the file's: each text is written from ``content`` by its line numbers, and each
    marker, raw or as ``re`` escapes it in an error, is its placeholder again."""

    def named(text: str) -> str:
        for char, name in names.items():
            text = re.sub(rf"(?:{char}|\\U{ord(char):08x})+", name, text)
        return text

    windows = []
    for r in results:
        if "matched_keywords" in r:
            r["matched_keywords"] = [named(k) for k in r["matched_keywords"]]
        if at := r.get("line_start") or r.get("line"):
            windows.append({"line_start": at, "line_end": r.get("line_end", at)})
        else:  # the one result of an invalid pattern
            r.update({k: named(v) for k, v in r.items() if k != "line"})
    _fill_excerpts(content, windows)
    for r, window in zip(results, windows):
        r["content" if "line" in r else "excerpt"] = window["excerpt"]


def regex_lines(
    content: str, pattern: str, cap: int
) -> Tuple[List[Dict[str, Any]], int]:
    """The first ``cap`` matched lines, as ``_matched_lines`` gives them,
    and how many lines match."""
    regex = _compile(pattern)
    if isinstance(regex, str):
        return [{"line": 0, "content": f"0: Invalid regex: {regex}"}], 1
    return _matched_lines(content, regex.search, cap)


def answer_parts(answer: Tuple[List[Dict[str, Any]], int]) -> List[str]:
    """The capped results and the total, as the head and each text raw."""
    results, total = answer
    head, texts = [], []
    for result in results:
        result = dict(result)
        for field in _TEXT_FIELDS:
            if field in result:
                texts.append(result[field])
                result[field] = None
        head.append(result)
    return [json.dumps({"total": total, "results": head}), *texts]


def read_answer(parts: List[str]) -> Tuple[List[Dict[str, Any]], int]:
    """``answer_parts``' inverse, each text back in its field's place."""
    head = json.loads(parts[0])
    texts = iter(parts[1:])
    results = head["results"]
    for result in results:
        for field in _TEXT_FIELDS:
            if field in result:
                result[field] = next(texts)
    return results, head["total"]


def _search(request: Dict[str, Any], send) -> Callable[[], Any]:
    content: str = request["parts"][0]
    pattern, cap = request["pattern"], request["max_results"]

    def work() -> Tuple[List[Dict[str, Any]], int]:
        signal.setitimer(signal.ITIMER_PROF, request["work_cpu_seconds"])
        try:
            if request["format"] == "count":
                return regex_lines(content, pattern, cap)
            return regex_excerpts(content, pattern, request["context_lines"], cap)
        finally:
            signal.setitimer(signal.ITIMER_PROF, 0)

    return work


if __name__ == "__main__":
    sys.exit(worker_process.serve(_search, "regex search", result_parts=answer_parts))
