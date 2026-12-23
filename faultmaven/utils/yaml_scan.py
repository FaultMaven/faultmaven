"""Refuse YAML whose load could cost far more than its text, from its parse
events, before any value is built (#2674, #3116).

``yaml.parse`` builds no values, so the scan is linear in the text. An alias
names a shared value that a merge key copies once per alias, so a few hundred
characters of nested ``<<: [*a, *a, ...]`` cost exponential time to load; deep
flow nesting is quadratic in libyaml's parse and load alike.
"""

from typing import Any, Iterator

import yaml

#: libyaml's safe loader where the C extension is built; the pure one only
#: where it is absent.
SAFE_LOADER: Any = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


class UnboundedYaml(yaml.YAMLError):
    """YAML refused from its parse events before any value is built."""


class YamlAliasFound(UnboundedYaml):
    """An anchor or alias, at ``problem_mark`` (its event's start), as a
    parse error is marked."""

    def __init__(self, mark: Any = None) -> None:
        super().__init__("an anchor or alias")
        self.problem_mark = mark


class YamlTooDeep(UnboundedYaml):
    """Nesting past the caller's depth bound."""


def guarded_events(text: str, max_depth: int) -> Iterator[yaml.Event]:
    """``text``'s parse events, each yielded once it passes the guard: raise
    at the first anchor, alias or level past ``max_depth`` (a top-level
    mapping is 1); a parse error raises as ``yaml.parse`` raises it."""
    depth = 0
    loader = SAFE_LOADER(text)  # ``yaml.parse``'s loop, one generator less
    try:
        while loader.check_event():
            event = loader.get_event()
            if isinstance(event, yaml.NodeEvent):
                if event.anchor or isinstance(event, yaml.AliasEvent):
                    raise YamlAliasFound(event.start_mark)
                if isinstance(event, yaml.CollectionStartEvent):
                    depth += 1
                    if depth > max_depth:
                        raise YamlTooDeep
            elif isinstance(event, yaml.CollectionEndEvent):
                depth -= 1
            yield event
    finally:
        loader.dispose()


def refuse_unbounded_yaml(text: str, max_depth: int) -> None:
    """Raise at the first anchor, alias or level past ``max_depth`` (a
    top-level mapping is 1) among ``text``'s parse events; a parse error
    raises as ``yaml.parse`` raises it."""
    for _ in guarded_events(text, max_depth):
        pass
