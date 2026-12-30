"""How a log line names a request's path (#3621).

A path is what the client sent. Only two things in it are ours: the text of our
route table, and an id we minted. :func:`loggable_path` keeps those and says the
length of the rest. It matches the path itself, because the first request line,
the body limit and the middlewares' refusals are written before routing.
"""

import re
from typing import Any, Mapping, NamedTuple, Optional, Union

from starlette.requests import HTTPConnection
from starlette.routing import compile_path

from faultmaven.api.route_enumeration import (
    iter_served_endpoints,
    iter_unresolved_routes,
    route_entries,
)
from faultmaven.utils.loggable_key import is_minted_id

UNMATCHED = "unmatched"
_SCOPE_KEY = "faultmaven.loggable_path"
_STATE_KEY = "loggable_path_table"
_PARAMETER = re.compile(r"{(\w+)}")


class _Route(NamedTuple):
    pattern: re.Pattern
    template: str
    methods: Optional[frozenset]  # None: a plain route, taken for any method


class _Table(NamedTuple):
    source: list  # the app's route entries as read, to see a router added later
    compiled: list[_Route]
    literals: set[tuple[str, ...]]  # the leading literal segments of each template


class _Answer(NamedTuple):
    template: str
    text: str


def _table(app: Any) -> _Table:
    """The routes ``app`` serves now, compiled once and kept on ``app.state``."""
    source = route_entries(app)
    table = getattr(app.state, _STATE_KEY, None)
    if isinstance(table, _Table) and table.source == source:
        return table
    paths = [(served.path, served.methods) for served in iter_served_endpoints(app)]
    paths += [(plain.path, None) for plain in iter_unresolved_routes(app) if plain.path]
    compiled, literals = [], set()
    for path, methods in paths:
        pattern, template, _ = compile_path(path)
        compiled.append(_Route(pattern, template, methods))
        segments = template.split("/")
        for end, segment in enumerate(segments, start=1):
            if "{" in segment:
                break
            literals.add(tuple(segments[:end]))
    table = _Table(source, compiled, literals)
    setattr(app.state, _STATE_KEY, table)
    return table


def _describe(table: Optional[_Table], method: str, path: str) -> _Answer:
    found = None
    for route in table.compiled if table else ():
        if match := route.pattern.match(path):
            if route.methods is None or method in route.methods:
                found = (route, match)
                break
            found = found or (route, match)
    if found:
        template, values = found[0].template, found[1].groupdict()

        def shown(parameter: re.Match) -> str:
            name = parameter[1]
            value = values[name]
            if name.endswith("_id") and is_minted_id(value):
                return value
            return f"{{{name}, {len(value)} characters}}"

        return _Answer(template, _PARAMETER.sub(shown, template))

    segments = path.split("/")
    known = int(path.startswith("/"))
    while table and known and tuple(segments[: known + 1]) in table.literals:
        known += 1
        if known == len(segments):
            return _Answer(UNMATCHED, path)
    rest = segments[known:]
    summary = f"<{UNMATCHED}, {len(rest)} segments, {len('/'.join(rest))} characters>"
    return _Answer(UNMATCHED, "/".join([*segments[:known], summary]))


def _answer(request: Union[HTTPConnection, Mapping[str, Any]]) -> _Answer:
    scope: Any = getattr(request, "scope", request)
    method, path = scope.get("method", ""), scope["path"]
    # A mount moves ``root_path`` in the shared scope and keeps the app's own here.
    root = scope.get("app_root_path", scope.get("root_path", ""))
    if root and (path == root or path.startswith(f"{root}/")):
        path = path[len(root) :]
    # As ``TrailingSlashMiddleware`` does before the router sees it.
    path = path.rstrip("/") or "/"
    cached = scope.get(_SCOPE_KEY)
    if cached and cached[0] == (method, path):
        return cached[1]
    app = scope.get("app")
    answer = _describe(_table(app) if app is not None else None, method, path)
    scope[_SCOPE_KEY] = ((method, path), answer)
    return answer


def loggable_path(request: Union[HTTPConnection, Mapping[str, Any]]) -> str:
    """The path of ``request`` (or of an ASGI scope) as a log line may hold it.

    The template of the route it matches, with a parameter's value where the
    parameter is an id and the value has the shape of one we mint, else the
    parameter's name and the value's length. A path no route matches keeps its
    leading segments that are our routes' own text.
    """
    return _answer(request).text


def route_template(request: Union[HTTPConnection, Mapping[str, Any]]) -> str:
    """The template of the route ``request`` matches, else ``unmatched``: a
    bounded name for a metric or an operation."""
    return _answer(request).template
