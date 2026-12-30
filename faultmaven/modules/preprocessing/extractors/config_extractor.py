"""
STRUCTURED_CONFIG Extractor

Parses configuration files (YAML, JSON, TOML, INI, .env) and extracts
key settings while redacting secrets. No LLM calls required.

The secrets are found in the file as written, by the finder every other
consumer reads with, and each is replaced by a stand-in word before any parser
sees the file. So what is parsed, counted and printed holds none, whatever a
parser makes of it (aliases, merges, nested strings).
"""

import json
import re
from typing import Any, ClassVar

import tomli
import yaml

from faultmaven.infrastructure.security.secrets import reading
from faultmaven.modules.preprocessing.extractors.protocol import ExtractResult
from faultmaven.modules.preprocessing.extractors.utils import (
    EMPTY_CONTENT_RESPONSE,
    UNPARSED_KIND_META_KEY,
    UNPARSED_META_KEY,
    UnparsedKind,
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


# The deepest nesting a parse may hold, counted through mappings, lists,
# ``!!omap``/``!!pairs`` pairs and ``!!set``s. The walkers below (``_count_keys``,
# ``_printed``, ``_format_config``, and ``_text`` over a key) recurse once or twice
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


class _StandIns:
    """``content`` with a stand-in of its own in each secret's place, no two
    alike: keys masked alike are not one key repeated. It is a number where the
    secret reads as a bare value (JSON and TOML take no bare word), in a string
    or out of one, and else a word. ``shown`` puts ``[REDACTED]`` where one
    stands."""

    _BARE = re.compile(r"[-+]?[0-9][\w.+:\-]*|true|false|null|[-+]?(?:inf|nan)")
    _LINE = re.compile(r"[^\n]+")

    def __init__(self, content: str, spans: list) -> None:
        name, digits = "REDACTED", "7310"
        while name in content:
            name += "X"
        while digits in content:
            digits += "5"
        self._stand_in = re.compile(rf"{name}_[0-9]+_|{digits}[0-9]{{7}}9")
        merged: list[list[int]] = []
        for span in spans:  # in order; two that touch are one value's
            if merged and span.start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], span.end)
            else:
                merged.append([span.start, span.end])
        self.count = len(merged)
        parsed, lines, at = [], [], 0
        for n, (start, end) in enumerate(merged):
            word, value = f"{name}_{n}_", content[start:end]
            bare = self._BARE.fullmatch(value) is not None
            parsed += [content[at:start], f"{digits}{n:07d}9" if bare else word]
            lines += [content[at:start], self._LINE.sub(word, value)]
            at = end
        #: For a parser, and for the key=value reading, which counts lines: a
        #: secret of several lines is a word on each.
        self.parsed = "".join(parsed) + content[at:]
        self.lines = "".join(lines) + content[at:]

    def shown(self, text: str) -> str:
        return self._stand_in.sub("[REDACTED]", text)


def _text(value: Any) -> str:
    """A parsed key or scalar as it prints (#3185): an int past CPython's
    digit limit in hex, a container's items each as their text (a set's
    sorted), anything else as ``str`` (``True``, ``None``, a date)."""
    if type(value) is str:
        return value
    if type(value) in (int, float):  # a bool is no number here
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

        size_bytes = len(content.encode("utf-8", errors="replace"))
        found = reading.read(content, network=False)
        if found.limit is not None:
            return ExtractResult(
                file_extract="[Too costly to read for secrets: not parsed]",
                file_meta={
                    UNPARSED_META_KEY: "it is too costly to read for secrets",
                    UNPARSED_KIND_META_KEY: UnparsedKind.TOO_COSTLY,
                    "size_bytes": size_bytes,
                },
            )
        masked = _StandIns(content, found.spans)

        try:
            parsed = self._parse_config(masked.parsed)
        except _RepeatedKey as repeated:
            key = masked.shown(_shown(repeated.key))
            return ExtractResult(
                file_extract=f"[Repeated key {key}: not parsed]",
                file_meta={
                    UNPARSED_META_KEY: (
                        f"the key {key} repeats within one mapping, "
                        f"and a parser keeps only its last value"
                    ),
                    UNPARSED_KIND_META_KEY: UnparsedKind.MAPPING_KEY_REPEATS,
                    "size_bytes": size_bytes,
                },
            )

        unparsed = kind = None
        dropped: list[tuple[int, str]] = []
        if parsed is not None:
            config_data, format_detected = parsed
        else:
            # Couldn't parse - treat as key=value pairs
            config_data, read, total, repeated, skipped = self._parse_key_value_pairs(
                masked.lines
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
                kind = UnparsedKind.FEW_KEY_VALUE_LINES
            elif repeated:
                unparsed = (
                    f"the {masked.shown(repeated)}, and a key=value reading keeps "
                    f"only one value per key"
                )
                kind = UnparsedKind.KEY_VALUE_REPEATS
            else:
                # Read: the lines it dropped open the extract, ahead of the
                # prompt's head cut (#3031); unparsed content is kept whole.
                dropped = skipped

        total_keys = self._count_keys(config_data)
        printed = self._printed(config_data, masked)
        # The keys as they print
        top_keys = list(printed) if isinstance(printed, dict) else []
        result = self._format_config(printed, cut=not dropped)
        if dropped:  # one cut, over the block and the config together
            block = [f"Lines not read as key=value pairs ({len(dropped)}):"]
            block += [f"line {n}: {masked.shown(line)}" for n, line in dropped]
            result = truncate_output("\n".join(block) + "\n\n" + result)

        return ExtractResult(
            file_extract=result,
            file_meta={
                "format": format_detected,
                "top_level_keys": ", ".join(top_keys[:10]),
                "total_keys": total_keys,
                "secrets_redacted": masked.count,
                "size_bytes": size_bytes,
                **({"dropped_lines": _line_ranges(dropped)} if dropped else {}),
                **({UNPARSED_META_KEY: unparsed} if unparsed else {}),
                **({UNPARSED_KIND_META_KEY: kind} if kind else {}),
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
        except (
            yaml.YAMLError,
            AttributeError,
            LookupError,
            ValueError,
            RecursionError,
        ):
            # ValueError: a scalar its constructor refuses (``2026-13-45`` as a
            # date); LookupError: a ``!!bool`` that is no boolean word, an empty ``!!int``; RecursionError: nesting past the interpreter's limit.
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
        many lines are neither blank nor comments, and what the first repeat
        is (``None`` when none is): this reading keeps one value per key, so
        a repeat (a systemd unit's several ``Environment=``, an ``.env`` that
        sets a name twice, a section opened twice) loses the others (#2791).
        A section named as a top-level key is one too, its pairs kept under
        the next free ``name#2``, ``name#3``..., as is one named as such a
        renamed section (#3193). Last, each other non-blank, non-comment line,
        which it drops, with its 1-based line number (#3031).
        """
        result = {}
        current_section = None
        read = total = 0
        repeated: str | None = None
        dropped: list[tuple[int, str]] = []
        renamed: dict[str, str] = {}  # a section named as a key: its name kept

        for number, raw in enumerate(content.split("\n"), 1):
            line = raw.strip()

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
                result.setdefault(current_section, {})
                continue

            # Key=value pair
            if "=" in line:
                read += 1
                key, _, value = line.partition("=")
                key, value = key.strip(), value.strip().strip('"').strip("'")

                target = result[current_section] if current_section else result
                if key in target:
                    repeated = repeated or f"key {key!r} repeats"
                target[key] = value
            else:
                dropped.append((number, raw.rstrip()))

        return result, read, total, repeated, dropped

    def _printed(self, data: Any, masked: _StandIns) -> Any:
        """``data`` as mappings, lists and text, a stand-in read ``[REDACTED]``;
        an ``!!omap``/``!!pairs`` pair as a mapping, a ``!!set`` as a list. Keys
        that print alike are ``name``, ``name#2``, …"""
        if type(data) is tuple and len(data) == 2:
            data = {data[0]: data[1]}
        elif isinstance(data, (set, frozenset)):
            data = sorted(data, key=_text)
        if isinstance(data, dict):
            printed: dict[str, Any] = {}
            taken: dict[str, int] = {}
            for key, value in data.items():
                name = shown = masked.shown(_text(key))
                while name in printed:
                    taken[shown] = taken.get(shown, 1) + 1
                    name = f"{shown}#{taken[shown]}"
                printed[name] = self._printed(value, masked)
            return printed
        if isinstance(data, (list, tuple)):
            return [self._printed(item, masked) for item in data]
        return masked.shown(_text(data))

    def _format_config(self, data: Any, indent: int = 0, cut: bool = True) -> str:
        """
        Format config data as readable text

        Args:
            data: The config as ``_printed`` gives it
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
