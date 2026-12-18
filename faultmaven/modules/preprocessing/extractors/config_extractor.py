"""
STRUCTURED_CONFIG Extractor

Parses configuration files (YAML, JSON, TOML, INI, .env) and extracts
key settings while redacting secrets. No LLM calls required.

Every key and scalar is read by the shared secret grammar (``SECRET_PATTERNS``)
and by two config-only rules, its key and its opaque shape (#3174).
"""

import bisect
import json
import re
from itertools import accumulate
from typing import Any, ClassVar

import tomli
import yaml

from faultmaven.infrastructure.security.secret_patterns import (
    ANY,
    ARGUMENT_LIST_PATTERNS,
    NOT_A_PATH,
    SECRET_PATTERNS,
    RedactionSpan,
    find_redaction_spans,
    is_path,
    key_rule,
    key_words,
    may_match,
    prepare,
    read_units,
)
from faultmaven.modules.preprocessing.extractors.protocol import ExtractResult
from faultmaven.modules.preprocessing.extractors.utils import (
    EMPTY_CONTENT_RESPONSE,
    UNPARSED_META_KEY,
    has_content,
    truncate_output,
)


class _RepeatedKey(ValueError):
    """A key repeats within one mapping. JSON and YAML parsers keep only its
    last value, so the parse would drop the others without a word (#2791).
    TOML parsers refuse a repeated key themselves."""

    def __init__(self, key: object) -> None:
        super().__init__(key)
        self.key = key


#: Where ``_is_secret_key`` cuts a key path: a '.' not before a digit.
_KEY_PATH_DOT = re.compile(r"\.(?![0-9])")


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``json.loads``' ``object_pairs_hook``: the object, or ``_RepeatedKey``."""
    mapping: dict[str, Any] = {}
    for key, value in pairs:
        if key in mapping:
            raise _RepeatedKey(key)
        mapping[key] = value
    return mapping


# The deepest nesting a parse may hold, counted through mappings, lists,
# ``!!omap``/``!!pairs`` pairs and ``!!set``s. The walkers below (``_count_keys``,
# ``_entry``, ``_format_config``, and ``_text`` over a key) recurse once or twice
# per level, so a parse deeper than this reads as unparsed by that format instead
# of exhausting the stack; no parser's own limit is relied on (tomli refuses
# depth only from 2.5, json and SafeLoader near the interpreter's limit).
_MAX_NESTING = 100


def _too_big_to_walk(data: Any, source_chars: int) -> bool:
    """True when ``data`` nests past ``_MAX_NESTING``, or holds more nodes than
    its source has characters.

    Without YAML aliases every node the walkers visit is at least one
    character of the source, so only an alias makes a walk outgrow its text:
    a list of aliases to a list of aliases (``a1: [*a0, *a0, ...]``) multiplies
    at each level, and six levels of ten from 393 bytes are 10^7 nodes. A
    self-referencing structure (``&a [*a]``) is the endless case of the same.
    Iterative, and stops at the first node past either bound."""
    stack = [(data, 1)]
    nodes = 0
    while stack:
        node, depth = stack.pop()
        nodes += 1
        if nodes > source_chars:
            return True
        if isinstance(node, dict):
            children: Any = node.values()
        elif isinstance(node, (list, tuple, set, frozenset)):  # pairs, sets too
            children = node
        else:
            continue
        if depth > _MAX_NESTING:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False


_YAML_MERGE_TAG = "tag:yaml.org,2002:merge"


class _UniqueKeyLoader(yaml.SafeLoader):
    """``yaml.SafeLoader`` that raises ``_RepeatedKey`` instead of keeping a
    repeated key's last value.

    The check walks the composed node tree before anything is constructed:
    constructing a mapping that merges another (``<<``) flattens the merged
    node in place, after which a key it inherits sits beside the key that
    overrides it, which YAML allows. Only a mapping's own explicit keys are
    compared, by their constructed value (so ``yes`` and ``true`` collide, as
    they do in the result). A non-scalar key is left to SafeLoader, which
    refuses it.
    """

    def construct_document(self, node):
        self._refuse_repeated_keys(node)
        return super().construct_document(node)

    def _refuse_repeated_keys(self, root) -> None:
        visited: set[int] = set()
        stack = [root]
        while stack:
            node = stack.pop()
            if id(node) in visited:
                continue
            visited.add(id(node))
            if isinstance(node, yaml.SequenceNode):
                stack.extend(node.value)
            elif isinstance(node, yaml.MappingNode):
                seen: set = set()
                for key_node, value_node in node.value:
                    stack.append(value_node)
                    if key_node.tag == _YAML_MERGE_TAG or not isinstance(
                        key_node, yaml.ScalarNode
                    ):
                        continue
                    key = self.construct_object(key_node)
                    if key in seen:
                        raise _RepeatedKey(key)
                    seen.add(key)


def _dropped_block(
    content: str, dropped: list[tuple[int, str]], spans: list[RedactionSpan]
) -> tuple[str, set[int]]:
    """The block that opens the extract with the lines the key=value reading
    dropped, and the indices of the ``spans`` it masked. A dropped line's text
    reads ``[REDACTED]`` wherever a span the shared secret grammar
    (``SECRET_PATTERNS``) finds over the whole content covers it, so a block or
    next-line rule anchored on a line read as a pair still holds; the rest of
    the line is kept."""
    if not dropped:
        return "", set()
    ends = [span.end for span in spans]
    starts = list(accumulate((len(raw) + 1 for raw in content.split("\n")), initial=0))
    touched: set[int] = set()
    lines = [f"Lines not read as key=value pairs ({len(dropped)}):"]
    for number, line in dropped:  # ``line`` is content[begin:end], rstripped
        begin = position = starts[number - 1]
        end, pieces = begin + len(line), []
        i = bisect.bisect_right(ends, begin)
        while i < len(spans) and spans[i].start < end:
            pieces += [content[position : max(spans[i].start, begin)], "[REDACTED]"]
            position = min(spans[i].end, end)
            touched.add(i)
            i += 1
        lines.append(f"line {number}: {''.join(pieces)}{content[position:end]}")
    return "\n".join(lines) + "\n\n", touched


def _within(spans: list, ends: list[int], begin: int, length: int) -> list[tuple]:
    """Each span overlapping ``begin`` + ``length``: index, part from begin."""
    i, end, hits = bisect.bisect_right(ends, begin), begin + length, []
    while i < len(spans) and spans[i].start < end:
        a, b = spans[i].start, spans[i].end
        hits.append((i, max(a, begin) - begin, min(b, end) - begin))
        i += 1
    return hits


def _masked(text: str, spans: list[tuple[int, int]]) -> str:
    """``text`` with each span read ``[REDACTED]``, overlapping spans once."""
    pieces, position = [], 0
    for start, end in sorted(spans):
        if start >= position:
            pieces += [text[position:start], "[REDACTED]"]
        position = max(position, end)
    return "".join(pieces) + text[position:]


#: What the grammar may read in one extract, keys and values together, in
#: cost units: each call is charged what it reads (``read_units``: its text's
#: length, more for each JSON-escaped level, #3212) plus ``_CALL_UNITS``, its
#: overhead (#3174).
READ_BUDGET_UNITS = 262_144
_CALL_UNITS = 64

_LIST = object()  # marks a list read's cache key
_CONTAINERS = frozenset((dict, list, tuple, set, frozenset))  # as parsers build them
_NO_SPANS: dict = {}  # a list with no client; never written to
_NUMBERS = (int, float)  # by ``type``: a bool is no number here
#: Every character ``_text`` prints for an int or a float (``-0x1f``, ``1e+22``,
#: ``nan``, ``-inf``).
_NUMBER_TEXT = frozenset("0123456789abcdefinx+-.")
#: A number under a key the grammar cannot read is read by no pattern either:
#: every pattern needs a trigger, and none fits in a number or spans the ``=``
#: (no hint, no pattern scanned whatever the text). Computed, so a grammar
#: change that breaks it turns the shortcut off (#3174).
_NUMBERS_UNREAD = all(
    p.triggers and p.hint is None for p in SECRET_PATTERNS
) and not any(
    "=" in t or set(t) <= _NUMBER_TEXT for p in SECRET_PATTERNS for t in p.triggers
)


class _Grammar:
    """The shared grammar's spans, each distinct text read once, while the
    charges fit ``READ_BUDGET_UNITS``. A text ``may_match`` clears is not
    read; one it keeps past the budget is ``None``, and sets ``reached``."""

    def __init__(self) -> None:
        self.spent, self.reached = 0, False
        self.cache: dict[str, tuple | None] = {}  # tuples: no GC tracking

    def charge(self, units: int) -> bool:
        fits = self.spent + units <= READ_BUDGET_UNITS
        self.spent += units if fits else 0
        return fits

    def spans(self, text: str) -> tuple | None:
        if text not in self.cache:
            if not may_match(text, SECRET_PATTERNS):
                return ()  # cleared again where it recurs: cheaper than kept
            found = self.read(text, SECRET_PATTERNS)
            if found is not None:
                self.cache[text] = tuple((span.start, span.end) for span in found)
            else:
                self.cache[text], self.reached = None, True
        return self.cache[text]

    def read(self, text: str, patterns: Any) -> list | None:
        """``find_redaction_spans`` within the budget: ``text`` is charged
        before it is read, and again before a second reading (#3355); None
        where a charge does not fit, and ``reached`` is set where the second
        does not: the text is unread."""
        units = read_units(text) + _CALL_UNITS
        if not self.charge(units):
            return None

        def twice() -> bool:
            fits = self.charge(units)
            self.reached = self.reached or not fits
            return fits

        return find_redaction_spans(text, patterns, twice)


def _text(value: Any) -> str:
    """A parsed key or scalar as it prints (#3185): an int past CPython's
    digit limit in hex, a container's items each as their text (a set's
    sorted), anything else as ``str`` (``True``, ``None``, a date)."""
    if type(value) is str:
        return value
    if type(value) in _NUMBERS:
        try:
            return str(value)
        except ValueError:  # only an int past the limit refuses to print
            return hex(value)
    if isinstance(value, (set, frozenset)):
        return "{" + ", ".join(sorted(_text(item) for item in value)) + "}"
    if isinstance(value, (tuple, list)):
        items = ", ".join(_text(item) for item in value)
        return f"({items})" if isinstance(value, tuple) else f"[{items}]"
    if isinstance(value, dict):
        return (
            "{" + ", ".join(f"{_text(k)}: {_text(v)}" for k, v in value.items()) + "}"
        )
    return str(value)


def _shown(key: Any) -> str:
    """A key quoted as ``repr`` quotes it, an int past the limit as its text."""
    return repr(key) if isinstance(key, str) else _text(key)


def _line_ranges(dropped: list[tuple[int, str]], most: int = 10) -> str:
    """The dropped lines' numbers as ranges (``249-263``), the first ``most``
    of them named, as ``top_level_keys`` names 10 keys at most."""
    spans: list[list[int]] = []
    for number, _ in dropped:
        if spans and spans[-1][1] == number - 1:
            spans[-1][1] = number
        else:
            spans.append([number, number])
    named = [f"{a}-{b}" if a != b else f"{a}" for a, b in spans[:most]]
    more = f", and {len(spans) - most} more" if len(spans) > most else ""
    return ", ".join(named) + more


class StructuredConfigExtractor:
    """Parse and sanitize configuration files (0 LLM calls)"""

    #: Secret redaction is this extractor's contract, so its upload is stored
    #: redacted on every route that skips it (``Extractor``, #3179).
    REDACTS_SECRETS: ClassVar[bool] = True

    # Key-name patterns that indicate the VALUE is a secret, each with the
    # descriptive suffixes that keep it clear. Matched against the TERMINAL
    # segment (last component after a '.' not before a digit) of the dotted
    # key path, as written: the word wherever it starts, as the grammar reads
    # a bare or compound key, then a suffix as the grammar reads one
    # (``key_rule``, #3201), so `password_old` and `clientSecret` are read
    # and `token_type` is not. The words and their lists are the grammar's
    # table (``SECRET_KEY_WORDS``, #3276).
    #
    # Examples:  password ✓  db_password2 ✓  secretId ✓  AUTH_TYPE ✗  token_type ✗
    SECRET_KEY_PATTERNS = key_words(ANY)

    # Values that are obviously NOT secrets even if the key matches.
    # Booleans, auth-mode enums, algorithm names, small integers.
    _NON_SECRET_VALUE_RE = re.compile(
        r"^("
        r"true|false|yes|no|on|off|none|null|"
        r"bearer|basic|digest|oauth2?|oidc|saml|ldap|local|hmac|"
        r"hs256|hs384|hs512|rs256|rs384|rs512|es256|es384|es512|"
        r"required|optional|enabled|disabled|"
        r"\d{1,5}"
        r")$",
        re.IGNORECASE,
    )

    _SECRET_KEY_RE = key_rule(SECRET_KEY_PATTERNS)
    # `pwd` is also the working directory: a path under it is not a secret,
    # as the grammar's path guard reads it (`OLDPWD=/home/app`).
    _PATH_GUARDED_KEY_RE = key_rule(key_words(NOT_A_PATH))

    # Values that should be redacted regardless of key name.
    SECRET_VALUE_PATTERNS = [
        r"^[a-zA-Z0-9]{20,}$",  # Long alphanumeric strings (likely tokens)
        r"^sk-[a-zA-Z0-9]+$",  # OpenAI-style keys
        r"^[A-Z0-9]{32,}$",  # All-caps hex strings
    ]

    _SECRET_VALUE_RE = re.compile("|".join(SECRET_VALUE_PATTERNS))

    def prepare(self) -> None:
        """Compile what ``extract`` would compile at its first read: the Tier 1
        worker calls it before its work (#3475). Never from ``__init__``: the
        API builds every extractor at startup."""
        prepare(SECRET_PATTERNS, ARGUMENT_LIST_PATTERNS)

    @property
    def strategy_name(self) -> str:
        return "direct"

    @property
    def llm_calls_used(self) -> int:
        return 0

    def extract(self, content: str) -> ExtractResult:
        """
        Extract and sanitize configuration

        Steps:
        1. Detect format (YAML, JSON, TOML, INI, .env)
        2. Parse content
        3. Redact secrets
        4. Format output
        """
        content = content.lstrip("\ufeff")
        if not has_content(content):
            return ExtractResult(file_extract=EMPTY_CONTENT_RESPONSE)

        try:
            parsed = self._parse_config(content)
        except _RepeatedKey as repeated:
            return ExtractResult(
                file_extract=f"[Repeated key {_shown(repeated.key)}: not parsed]",
                file_meta={
                    UNPARSED_META_KEY: (
                        f"the key {_shown(repeated.key)} repeats within one mapping, "
                        f"and a parser keeps only its last value"
                    ),
                    "size_bytes": len(content.encode("utf-8", errors="replace")),
                },
            )

        unparsed = None
        dropped: list[tuple[int, str]] = []
        located, spans, grammar = None, [], _Grammar()
        if parsed is not None:
            config_data, format_detected = parsed
        else:
            # Couldn't parse - treat as key=value pairs
            config_data, read, total, repeated, skipped, located = (
                self._parse_key_value_pairs(content)
            )
            format_detected = "key-value"
            # The fallback is a reading of the content only where most of it
            # is key=value pairs; elsewhere (``kubectl describe``) it keeps
            # the few lines that hold an ``=`` and drops the rest (#2791).
            if read * 2 < total:
                unparsed = (
                    f"only {read} of {total} lines are key=value pairs "
                    f"or [section] headers"
                )
            elif repeated:
                unparsed = (
                    f"the {repeated}, and a key=value reading keeps "
                    f"only one value per key"
                )
            else:
                # Read: the lines it dropped open the extract, ahead of the
                # prompt's head cut (#3031); unparsed content is kept whole.
                dropped = skipped
            # The grammar over the whole content masks pairs and dropped lines
            # where main reads it (dropped lines) or within the budget;
            # otherwise each pair is read on its own, within the budget. Where
            # a second reading does not fit, the content is unread: redacted
            # whole, as a value past the budget is.
            if dropped:
                spans = find_redaction_spans(content, SECRET_PATTERNS)
            elif (found := grammar.read(content, SECRET_PATTERNS)) is not None:
                spans = found
            elif grammar.reached:
                spans = [RedactionSpan(0, len(content), "SECRET")]
            else:
                located = None
        dropped_block, dropped_touched = _dropped_block(content, dropped, spans)

        total_keys = self._count_keys(config_data)
        sanitized, tally = self._redact_secrets_counted(
            config_data, located, spans, grammar
        )
        redaction_count = tally["redacted"] + len(dropped_touched - tally["touched"])
        # The keys as they print: a secret the grammar finds in a key is masked
        top_keys = list(sanitized.keys()) if isinstance(sanitized, dict) else []

        # As main counted, or when all that prints is wholly redacted values
        fully_redacted = total_keys > 0 and (
            tally["main"] == total_keys or not tally["kept"]
        )

        # Format output
        if fully_redacted:
            result = "[WARNING: Fully Redacted Config - No structural metadata available]\n\n"
        else:
            result = self._format_config(sanitized, cut=not dropped_block)
        if dropped_block:  # one cut, over the block and the config together
            result = truncate_output(dropped_block + result)

        return ExtractResult(
            file_extract=result,
            file_meta={
                "format": format_detected,
                "fully_redacted": fully_redacted if fully_redacted else None,
                "top_level_keys": (
                    ", ".join(top_keys[:10]) if not fully_redacted else None
                ),
                "total_keys": total_keys,
                "secrets_redacted": redaction_count,
                "size_bytes": len(content.encode("utf-8", errors="replace")),
                **({"dropped_lines": _line_ranges(dropped)} if dropped else {}),
                **({"read_budget_reached": True} if grammar.reached else {}),
                **({UNPARSED_META_KEY: unparsed} if unparsed else {}),
            },
        )

    def _count_keys(self, data: Any) -> int:
        """Count total keys recursively."""
        if isinstance(data, dict):
            return len(data) + sum(self._count_keys(v) for v in data.values())
        if isinstance(data, list):
            return sum(self._count_keys(item) for item in data)
        return 0

    def _parse_config(self, content: str) -> tuple[Any, str] | None:
        """
        Try to parse as structured config

        Returns the parsed data and its format, or None if no parser reads
        the content within ``_too_big_to_walk``'s bounds. Raises ``_RepeatedKey`` when JSON
        or YAML that would parse repeats a key in one mapping.
        """
        # Try JSON first
        try:
            result = json.loads(content, object_pairs_hook=_unique_pairs)
            if not _too_big_to_walk(result, len(content)):
                return result, "json"
        except _RepeatedKey:
            raise
        except (ValueError, RecursionError):  # JSONDecodeError subclasses it
            pass

        try:
            result = yaml.load(content, Loader=_UniqueKeyLoader)
            # YAML might parse plain text as a string - we need a dict
            if isinstance(result, dict) and not _too_big_to_walk(result, len(content)):
                return result, "yaml"
        except _RepeatedKey:
            raise
        except (yaml.YAMLError, AttributeError, ValueError, RecursionError):
            # ValueError: a scalar its constructor refuses (``2026-13-45`` as a
            # date); RecursionError: nesting past the interpreter's limit.
            # Either way YAML does not read it, so the parsers below try.
            pass

        # Try TOML: tomli, not the stdlib tomllib, which reads only TOML 1.0 on 3.11
        try:
            result = tomli.loads(content)
            if not _too_big_to_walk(result, len(content)):
                return result, "toml"
        except (ValueError, RecursionError):
            # TOMLDecodeError subclasses ValueError, as does an integer past
            # CPython's digit limit; RecursionError is tomli's nesting limit.
            pass

        return None

    def _parse_key_value_pairs(
        self, content: str
    ) -> tuple[dict[str, Any], int, int, str | None, list[tuple[int, str]], dict]:
        """
        Parse as simple key=value pairs (.env, .ini style)

        Handles:
        - KEY=value
        - KEY="value"
        - [section] headers
        - # comments

        Returns the pairs, how many lines it read (pairs and headers), how
        many lines are neither blank nor comments, and what the first repeat
        is (``None`` when none is): this reading keeps one value per key, so
        a repeat (a systemd unit's several ``Environment=``, an ``.env`` that
        sets a name twice, a section opened twice) loses the others (#2791).
        A section named as a top-level key is one too, its pairs kept under
        the next free ``name#2``, ``name#3``..., as is one named as such a
        renamed section (#3193). Last, each other non-blank, non-comment line,
        which it drops, with its 1-based line number (#3031). And, by path,
        where each section name, key and value it keeps starts and the key
        ends.
        """
        result = {}
        current_section = None
        read = total = 0
        repeated: str | None = None
        dropped: list[tuple[int, str]] = []
        located: dict[tuple, tuple[int, int, int]] = {}
        renamed: dict[str, str] = {}  # a section named as a key: its name kept
        begin = 0

        for number, raw in enumerate(content.split("\n"), 1):
            line, at = raw.strip(), begin + len(raw) - len(raw.lstrip())
            begin += len(raw) + 1

            # Skip empty lines and comments
            if not line or line.startswith("#") or line.startswith(";"):
                continue
            total += 1

            # Section header [section]
            if line.startswith("[") and line.endswith("]"):
                read += 1
                name = line[1:-1]
                current_section = renamed.get(name, name)
                if (name not in renamed and name in renamed.values()) or (
                    name and not isinstance(result.get(current_section, {}), dict)
                ):
                    # Its section is a key's, or its name a renamed section's:
                    # kept as keys that print alike are (#3193)
                    repeated = (
                        repeated or f"section [{name}] is named as the key {name!r}"
                    )
                    n = 2
                    while f"{name}#{n}" in result:
                        n += 1
                    current_section = renamed[name] = f"{name}#{n}"
                elif current_section in result:
                    repeated = repeated or f"section [{name}] repeats"
                located[(current_section,)] = (at + 1, at + len(line) - 1, -1)
                result.setdefault(current_section, {})
                continue

            # Key=value pair
            if "=" in line:
                read += 1
                key, _, rest = line.partition("=")
                value = rest.strip()
                start = at + len(key) + 1 + len(rest) - len(rest.lstrip())
                start += len(value) - len(value.lstrip('"').lstrip("'"))
                key, value = key.strip(), value.strip('"').strip("'")
                path = (current_section, key) if current_section else (key,)
                located[path] = (at, at + len(key), start)

                target = result[current_section] if current_section else result
                if key in target:
                    repeated = repeated or f"key {key!r} repeats"
                target[key] = value
            else:
                dropped.append((number, raw.rstrip()))

        return result, read, total, repeated, dropped, located

    def _redact_secrets_counted(
        self, data: Any, located: Any, spans: list, grammar: _Grammar
    ) -> tuple:
        """Redact every mapping key and scalar of ``data``. Returns it and a
        tally: ``redacted``, the entries (a key and value, or a list item)
        with anything redacted, each once; ``main``, the values main's rules
        redacted; ``kept``, the printed nodes that are not a wholly redacted
        value; ``touched``, the content ``spans`` that masked something."""
        tally = {"redacted": 0, "main": 0, "touched": set()}
        tally["kept"] = -isinstance(data, (dict, list))  # the root prints no line
        context = (located, spans, [span.end for span in spans], tally, {}, grammar)
        return self._entry("", data, False, (), context)[1], tally

    def _entry(
        self,
        name: Any,
        value: Any,
        in_list: bool,
        path: tuple,
        context: tuple,
        extra: tuple = (),
        borrowed: bool = False,
    ) -> tuple[Any, Any]:
        """One mapping entry or list item as it prints, its key and value.
        In the key=value reading the content's spans are the grammar's;
        ``extra`` are the spans its list's reading found in it. An
        ``!!omap``/``!!pairs`` pair is walked as a mapping entry and a
        ``!!set``'s items as a list's, which main never read or counted. A
        ``borrowed`` key (a ``value``'s sibling ``name``) is read, never
        printed: its own spans are not redacted or counted here."""
        located, spans, ends, tally, cache, grammar = context
        inner = type(value) in (tuple, set, frozenset)
        if inner:
            counted = tally["main"]
            pair = type(value) is tuple and len(value) == 2
            value = {_text(value[0]): value[1]} if pair else sorted(value, key=_text)
        nested, key = isinstance(value, (dict, list)), _text(name)
        scalar = not nested and value is not None and not isinstance(value, bool)
        text = _text(value) if scalar else None
        read = (key, text, in_list, isinstance(value, str), located is None)
        value = text if scalar else value  # the dump prints the text (#3185)
        if len(key) + len(text or "") > 64:  # an aliased long text is read once
            found = cache.get(read) or cache.setdefault(
                read, self._read(*read, grammar)
            )
        else:  # a short one is cheaper to read again than to keep
            found = self._read(*read, grammar)
        whole, key_spans, value_spans, main = found
        value_spans += extra
        if located is not None and path in located and not in_list:
            at, end, value_at = located[path]
            hits = _within(spans, ends, at, end - at)
            value_hits = _within(spans, ends, value_at, len(text)) if text else []
            tally["touched"].update(i for i, _, _ in hits + value_hits)
            key_spans = key_spans + tuple(hit[1:] for hit in hits)
            value_spans = value_spans + tuple(hit[1:] for hit in value_hits)
        key_spans = () if borrowed else key_spans
        if isinstance(value, list):
            found_in = self._list_spans(value, grammar, cache) if len(value) > 1 else {}
            fast = None  # decided at the first number
            value = [
                (
                    self._number(item, tally)
                    if type(item) in _NUMBERS
                    and i not in found_in
                    and (
                        fast
                        if fast is not None
                        else (fast := self._numbers_clear(key, True, cache))
                    )
                    else self._entry(
                        key, item, True, path, context, found_in.get(i, ())
                    )[1]
                )
                for i, item in enumerate(value)
            ]
        elif nested:
            value, mapping, suffix = {}, value, None
            named = mapping.get("name") if "value" in mapping else None
            for child, item in mapping.items():
                shown = child if type(child) is str else _text(child)
                # a ``value`` beside a string ``name`` is read under it (#3274)
                under = named if child == "value" and type(named) is str else None
                if type(item) in _NUMBERS and (
                    cache.get(under or shown)
                    or self._numbers_clear(under or shown, False, cache)
                ):
                    item = self._number(item, tally)
                else:
                    sub = path + (child,) if located is not None else path
                    printed, item = self._entry(
                        under or child, item, False, sub, context, (), bool(under)
                    )
                    shown = shown if under else printed
                unique = shown
                if unique in value:  # two keys masked alike both print
                    suffix = {} if suffix is None else suffix
                    n = suffix.get(shown, 2)
                    while unique in value:
                        unique, n = f"{shown}#{n}", n + 1
                        suffix[shown] = n  # every suffix below n is taken
                value[unique] = item
        elif text is not None and (whole or value_spans):
            masked = "[REDACTED]" if whole else _masked(text, value_spans)
            whole = not masked.replace("[REDACTED]", "").strip()
            value = "[REDACTED]" if whole else masked
        tally["kept"] += not whole
        if main or key_spans or value_spans or whole:
            tally["main"] += main
            tally["redacted"] += bool(key_spans or value_spans or whole)
        if inner:
            tally["main"] = counted
        return (_masked(key, key_spans) if key_spans else key), value

    def _list_spans(self, items: list, grammar: _Grammar, cache: dict) -> dict:
        """By item index, the spans the argument-list rule (#3180) finds with
        ``items``' strings written as one JSON list (a number holds neither a
        client nor a password), built once its charge fits the budget; an
        item written escaped is covered whole, and so is each item a span
        overlaps that does not start in one item's text and end by its
        closing quote. Only a list of scalars holding a string is read so.
        A list whose strings hold the rule's trigger word anywhere
        (``["mysql.internal", "localhost", "appuser"]`` too) is written; past
        the budget, each of its strings is redacted whole. A repeated string
        is written, and charged, at every position (its encoding is reused);
        a list read before is not read again."""
        kinds = set(map(type, items))  # one pass over the list
        if str not in kinds or not _CONTAINERS.isdisjoint(kinds):
            return _NO_SPANS  # no string, or a container: read item by item
        at = [i for i, item in enumerate(items) if type(item) is str]
        strings = [items[i] for i in at]
        # By content, never by id: a set's list is freed after its walk
        slot = (_LIST, *at, *strings)
        if slot in cache:
            return cache[slot]
        probe = dict.fromkeys(strings)  # an aliased string once
        if not may_match("\n".join(probe), ARGUMENT_LIST_PATTERNS):
            return _NO_SPANS  # no client: cheaper to probe again than to keep
        least = sum(map(len, strings)) + 4 * len(strings) + _CALL_UNITS
        if least > READ_BUDGET_UNITS - grammar.spent:  # refused before writing
            grammar.reached = True
            cache[slot] = {i: ((0, len(items[i])),) for i in at}
            return cache[slot]
        written = {text: json.dumps(text, ensure_ascii=False) for text in probe}
        pieces = [written[text] for text in strings]
        starts = list(accumulate((len(w) + 2 for w in pieces), initial=2))
        line = "[" + ", ".join(pieces) + "]"
        spans = grammar.read(line, ARGUMENT_LIST_PATTERNS)
        if spans is None:
            grammar.reached = True
            cache[slot] = {i: ((0, len(items[i])),) for i in at}
            return cache[slot]
        found = {}
        for span in spans:
            n = bisect.bisect_right(starts, span.start) - 1
            # element n's closing quote; a start before element 0's is in none
            closing = starts[n] + len(pieces[n]) - 2 if n >= 0 else -1
            if span.start <= closing and span.end <= closing + 1:
                # in element n's content, up to its closing quote: its offsets
                text = items[at[n]]
                start, end = span.start - starts[n], span.end - starts[n]
                if pieces[n][1:-1] != text:  # escaped: offsets do not map
                    start, end = 0, len(text)
                hits = [(n, (start, min(end, len(text))))]
            else:  # whole, each element whose piece (quotes too) it overlaps:
                # piece m is [starts[m] - 1, starts[m + 1] - 3), so the bracket
                # or a ", " alone overlaps none (#3466)
                first = bisect.bisect_right(starts, span.start + 3) - 1
                last = bisect.bisect_right(starts, span.end)
                hits = [(m, (0, len(items[at[m]]))) for m in range(first, last)]
            for m, pair in hits:
                found[at[m]] = found.get(at[m], ()) + (pair,)
        cache[slot] = found
        return found

    def _numbers_clear(self, key: str, in_list: bool, cache: dict) -> bool:
        """Whether a number under ``key`` skips ``_read``: neither the key rule
        nor the grammar can read the key, so only the opaque-value rule can
        read the number (``_NUMBERS_UNREAD``). Decided once per key, cached
        by the key (a list's in a tuple)."""
        slot = (key,) if in_list else key
        clear = cache.get(slot)
        if clear is None:
            read = key[-32:] if in_list else key
            clear = cache[slot] = _NUMBERS_UNREAD and not (
                self._is_secret_key(key) or may_match(read + "=", SECRET_PATTERNS)
            )
        return clear

    def _number(self, value: Any, tally: dict) -> str:
        """A number under a clear key as it prints, as ``_entry`` would."""
        text = _text(value)
        if len(text) >= 16 and self._is_secret_value(text):
            tally["redacted"] += 1
            return "[REDACTED]"
        tally["kept"] += 1
        return text

    def _read(
        self, key: str, text: Any, in_list: bool, is_str: bool, scan: bool, grammar
    ) -> tuple[bool, tuple, tuple, bool]:
        """Whether the key or opaque-value rule redacts ``text`` whole, the
        grammar's spans in ``key=text`` (or the key alone; a list item's key,
        printed nowhere, cut to 32), and whether main's rules redacted it.
        The key=value reading does not ``scan`` where its content's spans do.
        Past the read budget, the value is redacted whole, and the key too
        where the grammar may match it: a keyed match spans both."""
        by_key = text is not None and self._is_secret_key(key, value=text)
        by_value = text is not None and self._is_secret_value(text)
        # main read the whole last segment, a list item's under its index
        by_main_key = by_key and not in_list
        by_main_key = by_main_key and self._is_secret_key(key, text, word=False)
        whole, main = by_key or by_value, is_str and (by_value or by_main_key)
        read = key[-32:] if in_list else key
        pair = read if whole or text is None else f"{read}={text}"
        found = grammar.spans(pair) if scan else ()
        if found == ():
            return whole, (), (), main
        if found is None:
            whole = whole or text is not None
            masked = pair == read or may_match(read, SECRET_PATTERNS)
            found = ((0, len(read)),) if masked else ()
        at = len(read) + 1
        key_spans = tuple((a, min(b, len(read))) for a, b in found if a < len(read))
        value_spans = tuple((max(a, at) - at, b - at) for a, b in found if b > at)
        return whole, () if in_list else key_spans, value_spans, main

    def _is_secret_key(self, key: str, value: str = "", word: bool = True) -> bool:
        """Check if key name suggests it holds a secret value.

        Matches against the terminal segment of the key (the last component
        after a '.' not before a digit, as the grammar reads ``password.2``
        whole, then its last whitespace-separated word, so ``export TOKEN``
        reads as ``TOKEN``; main read the whole segment, ``word=False``) to
        avoid false positives from parent key names like 'auth' in
        'auth.method'. Read as written: a suffix's camel step is
        case-sensitive (``secretId``, #3201).

        Also skips redaction when the value is an obvious non-secret
        (boolean, enum, small integer).
        """
        terminal_key = _KEY_PATH_DOT.split(key)[-1]
        if word:
            terminal_key = (terminal_key.split() or [""])[-1]

        if not self._SECRET_KEY_RE.search(terminal_key) and not (
            self._PATH_GUARDED_KEY_RE.search(terminal_key)
            and not is_path(value.strip())
        ):
            return False

        # Even if key matches, skip redaction for obviously non-secret values
        if value and self._NON_SECRET_VALUE_RE.match(value.strip()):
            return False

        return True

    def _is_secret_value(self, value: str) -> bool:
        """Check if value has an opaque token's shape, whatever its key."""
        # Don't redact short values
        if len(value) < 16:
            return False
        return self._SECRET_VALUE_RE.match(value) is not None

    def _format_config(self, data: Any, indent: int = 0, cut: bool = True) -> str:
        """
        Format config data as readable text

        Args:
            data: Sanitized config data
            indent: Current indentation level
            cut: Hold the output to ``truncate_output``'s budget

        Returns:
            Formatted string
        """
        lines = []
        prefix = "  " * indent

        if isinstance(data, dict):
            for key, value in data.items():
                if isinstance(value, (dict, list)):
                    lines.append(f"{prefix}{key}:")
                    lines.append(self._format_config(value, indent + 1, cut))
                else:
                    lines.append(f"{prefix}{key}: {value}")
        elif isinstance(data, list):
            for i, item in enumerate(data):
                if isinstance(item, (dict, list)):
                    lines.append(f"{prefix}[{i}]:")
                    lines.append(self._format_config(item, indent + 1, cut))
                else:
                    lines.append(f"{prefix}- {item}")
        else:
            return f"{prefix}{data}"

        output = "\n".join(lines)

        return truncate_output(output) if cut else output
