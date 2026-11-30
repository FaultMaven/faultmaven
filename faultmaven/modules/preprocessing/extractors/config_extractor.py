"""
STRUCTURED_CONFIG Extractor

Parses configuration files (YAML, JSON, TOML, INI, .env) and extracts
key settings while redacting secrets. No LLM calls required.

Every leaf is read by the shared secret grammar (``SECRET_PATTERNS``) and by
two config-only rules, its key and its opaque shape (#3174).
"""

import bisect
import json
import re
from itertools import accumulate
from typing import Any, ClassVar

import tomli
import yaml

from faultmaven.infrastructure.security.secret_patterns import (
    SECRET_PATTERNS,
    find_redaction_spans,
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


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``json.loads``' ``object_pairs_hook``: the object, or ``_RepeatedKey``."""
    mapping: dict[str, Any] = {}
    for key, value in pairs:
        if key in mapping:
            raise _RepeatedKey(key)
        mapping[key] = value
    return mapping


# The deepest nesting a parse may hold. The walkers below (``_count_keys``,
# ``_redact_secrets_counted``, ``_format_config``) recurse once or twice per
# level, so a parse deeper than this reads as unparsed by that format instead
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
        elif isinstance(node, list):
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


def _dropped_block(content: str, dropped: list[tuple[int, str]]) -> tuple[str, int]:
    """The block that opens the extract with the lines the key=value reading
    dropped, and how many secrets it masked. A dropped line's text reads
    ``[REDACTED]`` wherever a span the shared secret grammar
    (``SECRET_PATTERNS``) finds over the whole content covers it, so a block or
    next-line rule anchored on a line read as a pair still holds; the rest of
    the line is kept, and each span touching a dropped line counts once."""
    if not dropped:
        return "", 0
    spans = find_redaction_spans(content, SECRET_PATTERNS)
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
    return "\n".join(lines) + "\n\n", len(touched)


def _masked(text: str, spans: list[tuple[int, int]]) -> str:
    """``text`` with each ``(start, end)`` span, in order, read ``[REDACTED]``."""
    pieces, position = [], 0
    for start, end in spans:
        pieces += [text[position:start], "[REDACTED]"]
        position = end
    return "".join(pieces) + text[position:]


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

    # Key-name patterns that indicate the VALUE is a secret.
    # Matched against the TERMINAL segment (last component after '.') of the
    # dotted key path. Each pattern uses anchoring so that the secret indicator
    # must appear as the ENTIRE key or as a SUFFIX preceded by _ or -.
    #
    # Examples:  password ✓  db_password ✓  AUTH_TYPE ✗  token_type ✗
    SECRET_KEY_PATTERNS = [
        r"(?:^|[_-])password$",
        r"(?:^|[_-])passwd$",
        r"(?:^|[_-])secret$",
        r"(?:^|[_-])token$",  # auth_token YES, token_type NO
        r"(?:^|[_-])credentials?$",
        r"^api[_-]?key$",
        r"^access[_-]?key$",
        r"^secret[_-]?key$",
        r"^private[_-]?key$",
        r"(?:^|[_-])signing[_-]?key$",
        r"(?:^|[_-])encryption[_-]?key$",
    ]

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

    # Values that should be redacted regardless of key name.
    SECRET_VALUE_PATTERNS = [
        r"^[a-zA-Z0-9]{20,}$",  # Long alphanumeric strings (likely tokens)
        r"^sk-[a-zA-Z0-9]+$",  # OpenAI-style keys
        r"^[A-Z0-9]{32,}$",  # All-caps hex strings
    ]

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
                file_extract=f"[Repeated key {repeated.key!r}: not parsed]",
                file_meta={
                    UNPARSED_META_KEY: (
                        f"the key {repeated.key!r} repeats within one mapping, "
                        f"and a parser keeps only its last value"
                    ),
                    "size_bytes": len(content.encode("utf-8", errors="replace")),
                },
            )

        unparsed = None
        dropped: list[tuple[int, str]] = []
        if parsed is not None:
            config_data, format_detected = parsed
        else:
            # Couldn't parse - treat as key=value pairs
            config_data, read, total, repeated, skipped = self._parse_key_value_pairs(
                content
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
                    f"the {repeated} repeats, and a key=value reading keeps "
                    f"only one value per key"
                )
            else:
                # Read: the lines it dropped open the extract, ahead of the
                # prompt's head cut (#3031); unparsed content is kept whole.
                dropped = skipped
        dropped_block, dropped_redacted = _dropped_block(content, dropped)

        total_keys = self._count_keys(config_data)
        sanitized, (redaction_count, whole, leaves) = self._redact_secrets_counted(
            config_data
        )
        # The keys as they print: a secret the grammar finds in a key is masked
        top_keys = list(sanitized.keys()) if isinstance(sanitized, dict) else []

        # Fully redacted only when every leaf, and nothing else, is [REDACTED]
        fully_redacted = total_keys > 0 and whole == leaves == total_keys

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
                "secrets_redacted": redaction_count + dropped_redacted,
                "size_bytes": len(content.encode("utf-8", errors="replace")),
                **({"dropped_lines": _line_ranges(dropped)} if dropped else {}),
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
    ) -> tuple[dict[str, Any], int, int, str | None, list[tuple[int, str]]]:
        """
        Parse as simple key=value pairs (.env, .ini style)

        Handles:
        - KEY=value
        - KEY="value"
        - [section] headers
        - # comments

        Returns the pairs, how many lines it read (pairs and headers), how
        many lines are neither blank nor comments, and the first key or
        section that repeats (``None`` when none does): this reading keeps one
        value per key, so a repeat (a systemd unit's several ``Environment=``,
        an ``.env`` that sets a name twice, a section opened twice) loses the
        others (#2791). Last, each other non-blank, non-comment line, which it
        drops, with its 1-based line number (#3031).
        """
        result = {}
        current_section = None
        read = total = 0
        repeated: str | None = None
        dropped: list[tuple[int, str]] = []

        for number, raw in enumerate(content.split("\n"), 1):
            line = raw.strip()

            # Skip empty lines and comments
            if not line or line.startswith("#") or line.startswith(";"):
                continue
            total += 1

            # Section header [section]
            if line.startswith("[") and line.endswith("]"):
                read += 1
                current_section = line[1:-1]
                if current_section in result:
                    repeated = repeated or f"section [{current_section}]"
                result.setdefault(current_section, {})
                continue

            # Key=value pair
            if "=" in line:
                read += 1
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip().strip('"').strip("'")

                target = result[current_section] if current_section else result
                if key in target:
                    repeated = repeated or f"key {key!r}"
                target[key] = value
            else:
                dropped.append((number, raw.rstrip()))

        return result, read, total, repeated, dropped

    def _redact_secrets_counted(
        self, data: Any, key: str = ""
    ) -> tuple[Any, list[int]]:
        """Redact every leaf, read under ``key``, the nearest mapping key.

        Returns the sanitized data and three counts of leaves: those with
        anything redacted (the value, part of it, or the key; each leaf
        counts once, and this is ``secrets_redacted``), those whose value
        reads wholly ``[REDACTED]``, and all of them.
        """
        counts = [0, 0, 0]
        if isinstance(data, dict):
            result: Any = {}
            for name, value in data.items():
                if isinstance(value, (dict, list)):
                    shown, (value, got) = name, self._redact_secrets_counted(
                        value, str(name)
                    )
                else:
                    shown, value, got = self._redact_leaf(name, value)
                result[shown] = value
                counts = [a + b for a, b in zip(counts, got)]
        elif isinstance(data, list):
            result = []
            for item in data:
                if isinstance(item, (dict, list)):
                    item, got = self._redact_secrets_counted(item, key)
                else:
                    _, item, got = self._redact_leaf(key, item)
                result.append(item)
                counts = [a + b for a, b in zip(counts, got)]
        else:
            _, result, counts = self._redact_leaf(key, data)
        return result, counts

    def _redact_leaf(self, name: Any, value: Any) -> tuple[Any, Any, list[int]]:
        """One leaf as it prints, its key and its value, and its counts (see
        ``_redact_secrets_counted``).

        A string, int or float (as ``str``) is read three ways: the key rule
        and the opaque-value rule read the original value and redact it
        whole; the shared grammar reads the pair ``key=value``, and each span
        it finds reads ``[REDACTED]`` in the value or in the key, the rest
        kept. Booleans and None are never secret.
        """
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            return name, value, [0, 0, 1]
        key, text = str(name), str(value)
        pair, at = f"{key}={text}", len(key) + 1
        spans = find_redaction_spans(pair, SECRET_PATTERNS)
        in_key = [(s.start, min(s.end, len(key))) for s in spans if s.start < len(key)]
        shown = _masked(key, in_key) if in_key else name
        if self._is_secret_key(key, value=text) or self._is_secret_value(text):
            return shown, "[REDACTED]", [1, 1, 1]
        in_value = [(max(s.start, at) - at, s.end - at) for s in spans if s.end > at]
        if in_value:
            masked = _masked(text, in_value)
            return shown, masked, [1, int(masked.strip() == "[REDACTED]"), 1]
        return shown, value, [int(bool(in_key)), 0, 1]

    def _is_secret_key(self, key: str, value: str = "") -> bool:
        """Check if key name suggests it holds a secret value.

        Matches against the terminal segment of the key (the last component
        after '.', then its last whitespace-separated word, so ``export
        TOKEN`` reads as ``TOKEN``) to avoid false positives from parent key
        names like 'auth' in 'auth.method'.

        Also skips redaction when the value is an obvious non-secret
        (boolean, enum, small integer).
        """
        words = key.rsplit(".", 1)[-1].split()
        terminal_key = words[-1].lower() if words else ""

        is_match = any(
            re.search(pattern, terminal_key) for pattern in self.SECRET_KEY_PATTERNS
        )

        if not is_match:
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
        return any(re.match(pattern, value) for pattern in self.SECRET_VALUE_PATTERNS)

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
