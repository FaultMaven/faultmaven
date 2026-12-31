"""Every read of a case's message rows, of a turn record's summaries, or of a
server note, is accounted for (#1660, #1666, #1665).

#1451's rule — no row the server wrote is rendered to a model as something a
party SAID — lives at each place that puts those rows in front of a model. PR
#1658 enforced it on the five surfaces the ruling named. Two more had no check
(the out-of-band triage prompt and the runbook-extraction prompt, since removed
with the knowledge-suggestion subsystem, #1897), and they were found by
reading, not by anything that would have failed. This is the scan that found
them, shipped so another cannot arrive silently.

The unit is a READ SITE: a function that takes rows out of a case
(``case.messages``, ``get_messages``) or a summary or the server note out of a
turn record (``user_message_summary``, ``agent_response_summary``,
``server_note``) — by name, or by DUMPING
the whole record: ``model_dump``/``model_dump_json``/``dict``/``json`` on a
case or a turn record whose include set, or implicit full dump, carries those
fields, and ``dict(...)``, ``vars(...)``, ``.__dict__`` and ``json.dumps(...)``
over one. Each site is declared below, with a count, as either

* a PROMPT reader, naming the function that guards it and what that guard must
  do — call an ``is_server_written_*`` predicate on the row it iterates, as a
  condition; test ``agent_response_synthesized`` on the same record whose reply
  summary or server note it reads; or test ``is_skipped`` on the same record
  whose summaries it reads, since both of a backfilled placeholder's summaries
  are server text (#1666). A summary guard is withheld when the function also reads one
  of its fields in a shape no record can be tied to — a subscript, ``getattr``
  or ``.get`` by key, or a whole-record dump; or
* another reader, with the reason it puts nothing in front of a model.

A new read site, a moved one or a changed count fails until it is declared.
Appends and ``len()`` are writes and counts, not reads of what was said, and
are not collected.

A ROW's server note (#1665) is read only through ``server_note_of``, the one
reader of its key, and every call of it sits in the true branch of the
caller's ``is_server_written_assistant_row`` test on the same row.

What this does NOT see, stated so nobody mistakes it for more:

* a dump whose receiver it cannot type. It knows a case by its name (``case``,
  ``*_case``, ``case_updated``) and a turn record by its name (``turn``,
  ``*_turn``, ``*record``), by indexing ``turn_history``, or by being the loop
  variable over ``turn_history``. ``c.model_dump()`` is invisible; an
  ``include`` that names a field is caught whatever the receiver;
* a renderer handed a list by a declared reader (each surface's behavioural
  tests cover the existing ones), and a declared non-prompt reader whose RESULT
  a caller later hands to a model;
* raw SQL against ``case_messages`` outside the repositories, and a field
  reached through a variable (``getattr(case, name)``);
* whether a guard's branch actually skips or marks the row. The guard check
  proves the predicate is applied, as a condition, to the row being iterated;
  what the branch then does is what each surface's behavioural tests prove;
* a guard receiver is matched by spelling, not by binding: a name tested and
  then rebound (reassigned, or shadowed by a comprehension or nested function)
  counts as the same record (#1767);
* serializers it does not recognise: ``to_json_compatible``,
  ``str()``/``repr()``/f-string of a whole record, ``json.dumps`` over the turn
  list (#1767).
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path

import pytest

from tests.source_tree import parse_file

pytestmark = [pytest.mark.unit, pytest.mark.architecture]

_ROOT = Path(__file__).resolve().parents[3]
_PACKAGE = _ROOT / "faultmaven"

#: What a read site reads.
_FIELDS = frozenset(
    {
        "messages",
        "get_messages",
        "user_message_summary",
        "agent_response_summary",
        "server_note",
    }
)

#: What a whole-record dump carries: a case's rows, and its turn records (whose
#: summaries are what was said); a turn record's summaries and server note.
_CASE_CARRIES = frozenset({"messages", "turn_history"})
_TURN_CARRIES = frozenset(
    {"user_message_summary", "agent_response_summary", "server_note"}
)
_DUMP_METHODS = frozenset({"model_dump", "model_dump_json", "dict", "json"})
_CASE_NAME = re.compile(r"^(?:.*_)?case(?:_updated|_obj|_copy)?$")
_TURN_NAME = re.compile(r"^(?:.*_)?(?:turn|record)$")
_TURN_LISTS = frozenset({"turn_history", "turn_records"})

_USER = "is_server_written_user_row"
_ASSISTANT = "is_server_written_assistant_row"
_BOTH = frozenset({_USER, _ASSISTANT})
_FLAG = frozenset({"agent_response_synthesized"})
#: A turn record ``Case.reconcile_turn_sequence`` backfilled: BOTH summaries
#: are server text, so a reader of either must screen it (#1666).
_SKIP = frozenset({"is_skipped"})

#: The fields each summary guard screens. Named, not borrowed from
#: ``_TURN_CARRIES``: what a dump carries and what a guard covers are two
#: questions, and a widened dump set must not silently widen a guard.
_FLAG_READS = frozenset({"agent_response_summary", "server_note"})
_SKIP_READS = frozenset({"user_message_summary", "agent_response_summary"})

_CTX = "faultmaven/core/investigation/prompts/context_builder/history.py"
_CASE_SERVICE = "faultmaven/modules/case/domain/services/case_service.py"
_INVESTIGATION_RECLASSIFICATION = (
    "faultmaven/modules/agent/domain/services/investigation_service/reclassification.py"
)

#: (file, function) -> (read count, {guarding function: names it must use}).
PROMPT_READERS: dict[tuple[str, str], tuple[int, dict[str, frozenset[str]]]] = {
    # The investigation prompt's RECENT window, the verbatim history it falls
    # back to, and the EARLIER TURNS preview it takes from a user row.
    (_CTX, "_build_graduated_history"): (
        1,
        {
            "_build_graduated_history": _BOTH,
            "_build_verbatim_history": _BOTH,
            "_preview_turn_from_messages": frozenset({_USER}),
        },
    ),
    # Each also reads the record's ``server_note`` inside its flag branch
    # (#1665): 3 -> 4 and 2 -> 3 when the census began counting that field.
    (_CTX, "_build_turn_summary"): (4, {"_build_turn_summary": _FLAG | _SKIP}),
    (_CTX, "_build_compact_history"): (
        3,
        {"_build_compact_history": _FLAG | _SKIP},
    ),
    # The auto-titler's context.
    (_CASE_SERVICE, "CaseService.get_case_conversation_context"): (
        1,
        {"CaseService.get_case_conversation_context": _BOTH},
    ),
    # The out-of-band triage prompt, the greeting's "Where we left off" and
    # the triage's server note, through one helper (#1665 moved the read here
    # from ``last_investigation_message``). It reads assistant rows only — it
    # filters on role first — and skips a server-written one when asked; the
    # note reader takes it only through ``server_note_of`` (below).
    (
        "faultmaven/modules/agent/domain/services/orientation.py",
        "newest_investigation_reply",
    ): (
        1,
        {"newest_investigation_reply": frozenset({_ASSISTANT})},
    ),
}

_PERSISTENCE = "persistence: stores or loads the rows, renders nothing"
_DELETION_RECORDS = "faultmaven/infrastructure/deletion_records/"
_DELETION_RECORD = "dumps the record of a delete, ids and numbers, not a turn record"
_WIRE = "the LLM request payload's own `messages`, not a case's rows"

#: (file, function) -> (read count, why it puts nothing in front of a model).
OTHER_READERS: dict[tuple[str, str], tuple[int, str]] = {
    (_DELETION_RECORDS + "database.py", "DatabaseDeletionRecords._insert"): (
        2,
        _DELETION_RECORD,
    ),
    (_DELETION_RECORDS + "object_store.py", "ObjectStoreDeletionRecords._write"): (
        1,
        _DELETION_RECORD,
    ),
    (_INVESTIGATION_RECLASSIFICATION, "_handle_file_reclassification"): (
        1,
        "copies the list onto a shallow case copy",
    ),
    (_CASE_SERVICE, "CaseService.get_case_messages_enhanced"): (
        1,
        "the transcript API: a page of rows for a client to render",
    ),
    ("faultmaven/modules/case/domain/models/archiving.py", "archive_notice"): (
        1,
        "the times of the user's rows (#3576); reads no message text",
    ),
    (
        "faultmaven/modules/case/api/routes/conversation.py",
        "_gate_page_sources",
    ): (
        1,
        "gates each row's stored runbook sources for the viewer (#1919); "
        "reads no message text",
    ),
    (
        "faultmaven/modules/case/infrastructure/case_repository.py",
        "InMemoryCaseRepository.get_messages",
    ): (1, _PERSISTENCE),
    (
        "faultmaven/modules/case/infrastructure/case_repository.py",
        "InMemoryCaseRepository.save",
    ): (1, _PERSISTENCE),
    # The rows it writes, and the whole-case re-validation before the write
    # (#1795), as the SQLite save below.
    (
        "faultmaven/modules/case/infrastructure/postgresql_hybrid_case_repository/repository.py",
        "PostgreSQLHybridCaseRepository.save",
    ): (2, _PERSISTENCE),
    (
        "faultmaven/modules/case/infrastructure/sessionless_case_repository.py",
        "SessionlessCaseRepository.get_messages",
    ): (1, _PERSISTENCE),
    # The rows it writes, and the whole-case re-validation before the write.
    (
        "faultmaven/modules/case/infrastructure/sqlite_case_repository/repository.py",
        "SQLiteCaseRepository.save",
    ): (2, _PERSISTENCE),
    # Whole-record dumps into storage: the turn records a case row carries,
    # and the offer record (#2379), which holds no message row or summary
    # (read as a case dump because its receiver is ``case.offer_record``).
    # ``_case_record_params`` reads no instance state, so the #1707 SQLite
    # split moved it to a module function in ``rows.py``.
    (
        "faultmaven/modules/case/infrastructure/sqlite_case_repository/rows.py",
        "_case_record_params",
    ): (2, _PERSISTENCE),
    (
        "faultmaven/modules/case/infrastructure/postgresql_hybrid_case_repository/rows.py",
        "_case_record_params",
    ): (2, _PERSISTENCE),
    # The call's ``messages`` keyword, (#1800) the converted request messages
    # scanned for echoed thinking blocks before a thinking-off control, and
    # (#3253) the same messages, whose echoed thinking blocks bound to another
    # system or tool list are removed, and again, all of them, when the API
    # refuses one the digest kept (#3253 net).
    (
        "faultmaven/infrastructure/llm/providers/anthropic.py",
        "AnthropicProvider._generate",
    ): (4, _WIRE),
    # #2016: the raw llama.cpp fallback refuses a call that carries a
    # conversation (it takes one prompt) rather than send an empty one.
    (
        "faultmaven/infrastructure/llm/providers/local_provider.py",
        "LocalProvider._generate",
    ): (1, _WIRE),
    # The model dispatch (#1998): checks the call's messages against the
    # model-content grammar, then unwraps them for the adapter.
    ("faultmaven/infrastructure/llm/dispatch.py", "send_to_model"): (2, _WIRE),
    # The routed seam (#1998 P2) reads a call's ``messages`` keyword to check it.
    ("faultmaven/infrastructure/llm/dispatch.py", "route_model_call"): (1, _WIRE),
    # #2799: which tool results a tool-loop request carries, so a kb_qa
    # citation is confirmed only for a call still in front of the reply.
    (
        "faultmaven/core/investigation/milestone_engine/generation.py",
        "StructuredOutputGenerator._tool_augmented_generate._tool_loop_call",
    ): (1, _WIRE),
    # #1748: the terminal follow-up counter compares a turn's text with the
    # confirming turn's own message, to keep a resubmission out of a metric.
    (
        "faultmaven/modules/agent/domain/services/investigation_service/turn_messages.py",
        "_count_terminal_confirmation",
    ): (
        1,
        "a metric screen: equality with the confirming turn's own message "
        "marks a resubmission, which is not counted; nothing reaches a model",
    ),
    # #3652: a fix is dated to the previous message only when it holds the
    # words the model quotes as reporting it.
    (
        "faultmaven/core/investigation/milestone_engine/stage_gates.py",
        "_turn_saying",
    ): (
        1,
        "looks for the model's own quote in this turn's user message and the "
        "previous one, skipping rows the server wrote; nothing reaches a model",
    ),
    # Contract 11.2.0: which KB excerpts are new this turn is decided against
    # the previous assistant row's stored sources.
    (
        "faultmaven/modules/agent/domain/services/investigation_service/turn_bookkeeping.py",
        "_record_turn_kb_sources",
    ): (
        1,
        "reads only an earlier assistant row's stored KB sources (metadata), "
        "never its content, to mark which excerpts are new; nothing reaches a model",
    ),
}


def _is_write_or_count(node: ast.Attribute, parents: dict) -> bool:
    """``x.messages.append(...)`` / ``.extend`` / ``.insert``, or ``len(x.messages)``."""
    parent = parents.get(node)
    if (
        isinstance(parent, ast.Attribute)
        and parent.attr in {"append", "extend", "insert"}
        and isinstance(parents.get(parent), ast.Call)
    ):
        return True
    return (
        isinstance(parent, ast.Call)
        and isinstance(parent.func, ast.Name)
        and parent.func.id == "len"
    )


def _ident(expr: ast.AST) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return None


def _turn_loop_names(tree: ast.AST) -> set[str]:
    """Names bound by ``for t in <x>.turn_history`` — loops and comprehensions."""
    return {
        node.target.id
        for node in ast.walk(tree)
        if isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension))
        and isinstance(node.target, ast.Name)
        and _ident(node.iter) in _TURN_LISTS
    }


def _kind_of(expr: ast.AST, turn_names: set[str]) -> str | None:
    """``"case"``, ``"turn"`` or ``None`` for what a dump is taken of."""
    if isinstance(expr, ast.Subscript):
        return "turn" if _ident(expr.value) in _TURN_LISTS else None
    name = _ident(expr)
    if name is None:
        return None
    if isinstance(expr, ast.Name) and name in turn_names:
        return "turn"
    if _CASE_NAME.match(name):
        return "case"
    if _TURN_NAME.match(name):
        return "turn"
    return None


def _literal_keys(node: ast.AST | None) -> set | None:
    """The string keys of a literal ``include``/``exclude``; None if not literal."""
    if isinstance(node, (ast.Set, ast.List, ast.Tuple)):
        return {e.value for e in node.elts if isinstance(e, ast.Constant)}
    if isinstance(node, ast.Dict):
        return {k.value for k in node.keys if isinstance(k, ast.Constant)}
    return None


def _dump_carries(node: ast.Call, turn_names: set[str]) -> bool:
    """A dump of a case or a turn record that carries rows or summaries."""
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in _DUMP_METHODS:
        kind = _kind_of(func.value, turn_names)
        keywords = {k.arg: k.value for k in node.keywords if k.arg}
        if "include" in keywords:
            named = _literal_keys(keywords["include"])
            if named is None:  # an include it cannot read: trust the receiver
                return kind is not None
            return bool(named & (_CASE_CARRIES | _TURN_CARRIES))
        if kind is None:
            return False
        carried = _CASE_CARRIES if kind == "case" else _TURN_CARRIES
        return bool(carried - (_literal_keys(keywords.get("exclude")) or set()))
    if isinstance(func, ast.Name) and func.id in {"dict", "vars"} and node.args:
        return _kind_of(node.args[0], turn_names) is not None
    if (
        isinstance(func, ast.Attribute)
        and func.attr == "dumps"
        and _ident(func.value) == "json"
        and node.args
    ):
        return _kind_of(node.args[0], turn_names) is not None
    return False


def read_sites(source: str) -> Counter:
    """``{function qualname: reads}`` for one module's source."""
    return read_sites_in_tree(ast.parse(source))


def read_sites_in_tree(tree: ast.AST) -> Counter:
    parents = {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }
    found: Counter = Counter()

    def scope_of(node: ast.AST) -> str:
        names = []
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.append(node.name)
        return ".".join(reversed(names)) or "<module>"

    turn_names = _turn_loop_names(tree)
    for node in ast.walk(tree):
        hit = False
        if isinstance(node, ast.Attribute):
            if node.attr in _FIELDS:
                hit = not _is_write_or_count(node, parents)
            elif node.attr == "__dict__":
                hit = _kind_of(node.value, turn_names) is not None
        elif isinstance(node, ast.Call):
            func = node.func
            key = None
            if (
                isinstance(func, ast.Name)
                and func.id == "getattr"
                and len(node.args) >= 2
            ):
                key = node.args[1]
            elif isinstance(func, ast.Attribute) and func.attr == "get" and node.args:
                key = node.args[0]
            hit = (isinstance(key, ast.Constant) and key.value in _FIELDS) or (
                _dump_carries(node, turn_names)
            )
        elif isinstance(node, ast.Subscript):
            # A subscript ASSIGNED to (``call_kwargs["messages"] = ...``) or
            # deleted builds a payload; it reads nothing. The attribute arm
            # already excludes writes, and #1667's tool loop tripped this one.
            key = node.slice
            hit = (
                isinstance(key, ast.Constant)
                and key.value in _FIELDS
                and not isinstance(node.ctx, (ast.Store, ast.Del))
            )
        if hit:
            found[scope_of(node)] += 1
    return found


@lru_cache(maxsize=1)
def _scan() -> tuple[Counter, int]:
    sites: Counter = Counter()
    files = 0
    for path in sorted(_PACKAGE.rglob("*.py")):
        files += 1
        rel = path.relative_to(_ROOT).as_posix()
        for scope, count in read_sites_in_tree(parse_file(path)).items():
            sites[(rel, scope)] = count
    return sites, files


def _function(path: str, qualname: str) -> ast.AST:
    node: ast.AST = parse_file(_ROOT / path)
    for part in qualname.split("."):
        node = next(
            child
            for child in ast.iter_child_nodes(node)
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and child.name == part
        )
    return node


def _in_condition(node: ast.AST, parents: dict) -> bool:
    """Whether *node* is (part of) an ``if``/``while``/ternary test or a
    comprehension filter — through ``not``, ``and``/``or`` and comparisons."""
    child, parent = node, parents.get(node)
    while parent is not None:
        if isinstance(parent, (ast.If, ast.IfExp, ast.While)) and child is parent.test:
            return True
        if isinstance(parent, ast.comprehension) and child in parent.ifs:
            return True
        if not isinstance(parent, (ast.BoolOp, ast.UnaryOp, ast.Compare)):
            return False
        child, parent = parent, parents.get(parent)
    return False


def _reads_untied(fn: ast.AST, fields: frozenset[str]) -> bool:
    """Whether *fn* reads one of *fields* in a shape no record can be tied to.

    A subscript (Load) or ``.get`` by a constant key, ``getattr`` by a constant
    name, or a whole-record dump ``_dump_carries`` counts. A summary guard
    matches a screen to a read by receiver; none of these has one, so any of
    them in the function withholds the guard rather than passing a read the
    screen never covered.
    """
    turn_names = _turn_loop_names(fn)
    for n in ast.walk(fn):
        if isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Load):
            if isinstance(n.slice, ast.Constant) and n.slice.value in fields:
                return True
        elif isinstance(n, ast.Call):
            func = n.func
            key = None
            if isinstance(func, ast.Name) and func.id == "getattr" and len(n.args) >= 2:
                key = n.args[1]
            elif isinstance(func, ast.Attribute) and func.attr == "get" and n.args:
                key = n.args[0]
            if isinstance(key, ast.Constant) and key.value in fields:
                return True
            if _dump_carries(n, turn_names):
                return True
    return False


def _applied_guards(fn: ast.AST) -> set[str]:
    """What *fn* actually applies, not merely mentions.

    * a predicate counts when it is CALLED on a variable the function iterates
      (a ``for``/comprehension target) and the call is a condition;
    * the flag counts when every ``X.agent_response_summary`` it reads has
      ``X.agent_response_synthesized`` tested as a condition on the same ``X``;
    * the skip screen counts when every ``X.user_message_summary`` and
      ``X.agent_response_summary`` it reads has ``X.is_skipped`` tested as a
      condition on the same ``X``;
    * neither summary guard counts when the function also reads one of its
      fields untied to a receiver (``_reads_untied``).
    """
    parents = {c: n for n in ast.walk(fn) for c in ast.iter_child_nodes(n)}
    rows = {
        t.id
        for n in ast.walk(fn)
        if isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension))
        for t in ast.walk(n.target)
        if isinstance(t, ast.Name)
    }
    applied = {
        n.func.id
        for n in ast.walk(fn)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id in _BOTH
        and n.args
        and isinstance(n.args[0], ast.Name)
        and n.args[0].id in rows
        and _in_condition(n, parents)
    }

    def receivers(attrs: frozenset[str], *, tested: bool = False) -> set[str]:
        return {
            ast.dump(n.value)
            for n in ast.walk(fn)
            if isinstance(n, ast.Attribute)
            and n.attr in attrs
            and (not tested or _in_condition(n, parents))
        }

    for guard, read in ((_FLAG, _FLAG_READS), (_SKIP, _SKIP_READS)):
        summaries = receivers(read)
        if (
            summaries
            and summaries <= receivers(guard, tested=True)
            and not _reads_untied(fn, read)
        ):
            applied |= guard
    return applied


def _missing_screens(fn: ast.AST, declared: frozenset[str]) -> set[str]:
    """The summary screens *fn*'s reads require that *declared* omits.

    Derived, not declared: a reader of either of a turn record's summaries
    needs ``_SKIP``, and a reader of the reply summary needs ``_FLAG``. The
    guard check only verifies what ``PROMPT_READERS`` declares, so a
    declaration that left a screen out was a requirement nothing enforced.

    A read counts in any shape the census collects — by attribute, or untied
    (``_reads_untied``). An untied read still requires the screen, and
    ``_applied_guards`` then withholds it, so the reader fails until it reads
    by attribute on a screened record.
    """

    def reads(fields: frozenset[str]) -> bool:
        return any(
            isinstance(n, ast.Attribute) and n.attr in fields for n in ast.walk(fn)
        ) or _reads_untied(fn, fields)

    required: set[str] = set()
    if reads(_SKIP_READS):
        required |= _SKIP
    if reads(_FLAG_READS):
        required |= _FLAG
    return required - declared


_NOTE_ACCESSOR = "server_note_of"
_NOTE_KEY = "MESSAGE_METADATA_SERVER_NOTE"
_MESSAGE_ROW = "faultmaven/modules/case/domain/owned_models/message_row.py"

#: Every caller of ``server_note_of``: (file, function) -> calls.
NOTE_READERS: dict[tuple[str, str], int] = {
    (_CTX, "_build_graduated_history"): 1,
    (_CTX, "_build_verbatim_history"): 1,
    ("faultmaven/modules/agent/domain/services/out_of_band.py", "_last_server_note"): 1,
}


def _scope(node: ast.AST, parents: dict) -> str:
    names = []
    while node in parents:
        node = parents[node]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
    return ".".join(reversed(names)) or "<module>"


def _asserts_server_written(test: ast.AST, row: str, parents: dict) -> bool:
    """Whether *test* being true implies ``is_server_written_assistant_row(row)``:
    the call, alone or as one operand of an ``and`` chain."""
    for n in ast.walk(test):
        if not (
            isinstance(n, ast.Call)
            and _ident(n.func) == _ASSISTANT
            and n.args
            and isinstance(n.args[0], ast.Name)
            and n.args[0].id == row
        ):
            continue
        up = n
        while up is not test:
            up = parents[up]
            if not (isinstance(up, ast.BoolOp) and isinstance(up.op, ast.And)):
                break
        else:
            return True
    return False


def _in_server_written_branch(call: ast.Call, parents: dict) -> bool:
    """Whether *call* sits in the true branch of an ``if``/ternary that
    asserts ``is_server_written_assistant_row`` of the row it is given."""
    if not (call.args and isinstance(call.args[0], ast.Name)):
        return False
    child, node = call, parents.get(call)
    while node is not None:
        in_body = (
            child in node.body
            if isinstance(node, ast.If)
            else isinstance(node, ast.IfExp) and child is node.body
        )
        if in_body and _asserts_server_written(node.test, call.args[0].id, parents):
            return True
        child, node = node, parents.get(node)
    return False


def note_reads(tree: ast.AST) -> tuple[Counter, Counter, list[int]]:
    """``server_note_of`` calls and reads of the row key, by function, and the
    lines of the calls outside their server-written branch."""
    parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
    calls: Counter = Counter()
    keys: Counter = Counter()
    unguarded: list[int] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and _ident(n.func) == _NOTE_ACCESSOR:
            calls[_scope(n, parents)] += 1
            if not _in_server_written_branch(n, parents):
                unguarded.append(n.lineno)
        elif isinstance(n, ast.Name) and n.id == _NOTE_KEY:
            parent = parents.get(n)
            written = (
                isinstance(parent, ast.Subscript)
                and parent.slice is n
                and isinstance(parent.ctx, (ast.Store, ast.Del))
            )
            if isinstance(n.ctx, ast.Load) and not written:
                keys[_scope(n, parents)] += 1
    return calls, keys, unguarded


class TestTheDetector:
    """Reach first: a scan that misses a shape the codebase writes reports a
    clean census over sites it never saw."""

    @pytest.mark.parametrize(
        "snippet",
        [
            "def f(case):\n    return [m for m in case.messages]",
            "def f(case):\n    return getattr(case, 'messages', None) or []",
            "async def f(repo):\n    return await repo.get_messages('c')",
            "def f(data):\n    return data['messages']",
            "def f(data):\n    return data.get('messages')",
            "def f(turn):\n    return turn.agent_response_summary",
            "def f(turn):\n    return turn.user_message_summary",
            "def f(turn):\n    return turn.server_note",
            "def f(meta):\n    return meta.get('server_note')",
            "def f(data):\n    return data['user_message_summary']",
            # Excluding the reply summary alone still dumps what the user said.
            "def f(turn):\n    return turn.model_dump("
            "exclude={'agent_response_summary'})",
            "def f(row):\n    return row.model_dump()['agent_response_summary']",
            "def f(case):\n    return list(case.messages)",
            # Whole-record dumps. The first two are the shapes review probed
            # into the aside and triage prompts; both passed the old scan.
            "def f(case):\n    return json.dumps(case.model_dump(include={'messages'}))",
            "def f(case):\n    return case.turn_history[-1].model_dump("
            "include={'turn_number', 'agent_response_summary'})",
            "def f(c):\n    return c.model_dump(include={'messages': True})",
            "def f(c):\n    return c.model_dump(include={'turn_history'})",
            "def f(case, keys):\n    return case.model_dump(include=keys)",
            "def f(case):\n    return case.model_dump()",
            "def f(updated_case):\n    return updated_case.model_dump_json()",
            "def f(case):\n    return case.model_dump(exclude={'messages'})",
            "def f(case):\n    return case.turn_history[-1].model_dump()",
            "def f(case):\n    return [t.model_dump() for t in case.turn_history]",
            "def f(case):\n    for t in case.turn_history:\n        yield t.dict()",
            "def f(last_turn):\n    return last_turn.model_dump(mode='json')",
            # The server note is server text too (#1665): a dump of it alone,
            # and one that leaves out only the two summaries, both carry it.
            "def f(turn):\n    return turn.model_dump(include={'server_note'})",
            "def f(turn):\n    return turn.model_dump("
            "exclude={'agent_response_summary', 'user_message_summary'})",
            "def f(case):\n    return dict(case)",
            "def f(turn):\n    return vars(turn)",
            "def f(case):\n    return case.__dict__",
            "def f(case):\n    return json.dumps(case, default=str)",
        ],
    )
    def test_every_read_shape_is_collected(self, snippet):
        assert sum(read_sites(snippet).values()) == 1, snippet

    @pytest.mark.parametrize(
        "snippet",
        [
            "def f(case, row):\n    case.messages.append(row)",
            "def f(case, rows):\n    case.messages.extend(rows)",
            "def f(case):\n    return len(case.messages)",
            "def f(case):\n    return case.message_count",
            # Building an LLM request payload assigns a "messages" KEY; it
            # reads no case row. #1667's tool loop tripped the census here.
            "def f(kwargs, msgs):\n    kwargs['messages'] = msgs",
            "def f(payload):\n    del payload['messages']",
        ],
    )
    def test_writes_and_counts_are_not_reads(self, snippet):
        assert not read_sites(snippet), snippet

    @pytest.mark.parametrize(
        "snippet",
        [
            "def f(case):\n    return case.model_dump(include={'title', 'state'})",
            "def f(case):\n    return case.model_dump(exclude={'messages', 'turn_history'})",
            "def f(case):\n    return case.inquiry.model_dump()",
            "def f(evidence):\n    return evidence.model_dump()",
            "def f(response):\n    return response.json()",
            "def f(payload):\n    return json.dumps(payload)",
        ],
    )
    def test_a_dump_that_carries_neither_field_is_not_a_read(self, snippet):
        assert not read_sites(snippet), snippet

    def test_a_read_is_attributed_to_its_enclosing_function(self):
        src = "class C:\n    def m(self, case):\n        return case.messages[0]"
        assert read_sites(src) == Counter({"C.m": 1})


class TestTheGuardCheck:
    """The check a prompt reader must pass is "applied", not "mentioned": the
    old form passed a function that named the predicate and ignored it."""

    @staticmethod
    def _applied(src: str) -> set[str]:
        return _applied_guards(ast.parse(src).body[0])

    @pytest.mark.parametrize(
        "src",
        [
            "def f(rows):\n    for m in rows:\n"
            "        if is_server_written_user_row(m):\n            continue",
            "def f(rows):\n    return [m for m in rows"
            " if not is_server_written_user_row(m)]",
            "def f(rows):\n    for i, m in enumerate(rows):\n"
            "        if x and is_server_written_user_row(m):\n            pass",
        ],
    )
    def test_a_predicate_applied_to_the_iterated_row_counts(self, src):
        assert self._applied(src) == {_USER}

    @pytest.mark.parametrize(
        "src",
        [
            # called, result discarded
            "def f(rows):\n    for m in rows:\n        is_server_written_user_row(m)",
            # a condition, but not on the row being iterated
            "def f(rows, meta):\n    for m in rows:\n"
            "        if is_server_written_user_row(meta):\n            continue",
            # only mentioned
            "def f(rows):\n    guard = is_server_written_user_row\n"
            "    return [m for m in rows]",
        ],
    )
    def test_a_predicate_merely_present_does_not(self, src):
        assert self._applied(src) == set()

    @pytest.mark.parametrize(
        "src",
        [
            "def f(turn):\n    if turn.is_skipped:\n        return ''\n"
            "    return turn.user_message_summary",
            "def f(turn):\n    if turn.is_skipped:\n        return ''\n"
            "    return turn.user_message_summary + turn.agent_response_summary",
        ],
    )
    def test_the_skip_screen_counts_when_it_gates_the_same_record(self, src):
        assert self._applied(src) == _SKIP

    @pytest.mark.parametrize(
        "src",
        [
            # tested on a different record than the one whose summary is read
            "def f(turn, other):\n    if other.is_skipped:\n        return ''\n"
            "    return turn.user_message_summary",
            # mentioned outside a condition
            "def f(t):\n    x = t.is_skipped\n    return t.user_message_summary",
            # screens the record whose reply it reads, not the one whose user
            # summary it reads
            "def f(turn, other):\n    if turn.is_skipped:\n        return ''\n"
            "    return other.user_message_summary + turn.agent_response_summary",
        ],
    )
    def test_the_skip_screen_does_not_when_it_gates_something_else(self, src):
        assert self._applied(src) == set()

    @pytest.mark.parametrize(
        "src",
        [
            "def f(turn, d):\n    if turn.is_skipped:\n        return ''\n"
            "    return d['user_message_summary'] + turn.agent_response_summary",
            "def f(turn):\n    if turn.is_skipped:\n        return ''\n"
            "    return getattr(turn, 'user_message_summary')"
            " + turn.agent_response_summary",
            "def f(turn):\n    if turn.is_skipped:\n        return ''\n"
            "    return str(turn.model_dump()) + turn.user_message_summary",
        ],
    )
    def test_an_untied_read_withholds_the_summary_guard(self, src):
        """A read no receiver can be named for sits beside a screened one."""
        assert self._applied(src) == set()

    @pytest.mark.parametrize(
        "src",
        [
            "def f(turn):\n    if turn.agent_response_synthesized:\n        return ''\n"
            "    return turn.agent_response_summary",
            "def f(turn):\n    if turn.agent_response_synthesized:\n"
            "        return turn.server_note\n    return ''",
        ],
    )
    def test_the_flag_counts_when_it_gates_the_same_record(self, src):
        assert self._applied(src) == _FLAG

    @pytest.mark.parametrize(
        "src",
        [
            "def f(turn, other):\n    if other.agent_response_synthesized:\n"
            "        return ''\n    return turn.agent_response_summary",
            "def f(turn):\n    seen = turn.agent_response_synthesized\n"
            "    return turn.agent_response_summary",
        ],
    )
    def test_the_flag_does_not_when_it_gates_something_else(self, src):
        assert self._applied(src) == set()


def test_the_scan_covers_the_package():
    """A positive control: a walk that stopped matching would report nothing
    to declare, which reads as a clean census."""
    sites, files = _scan()
    assert files > 400, f"scanned {files} files under {_PACKAGE}"
    assert set(PROMPT_READERS) <= set(sites), "a declared prompt reader was not found"


def test_every_read_site_is_declared():
    sites, _ = _scan()
    declared = {k: v[0] for k, v in {**PROMPT_READERS, **OTHER_READERS}.items()}

    undeclared = {k: n for k, n in sites.items() if k not in declared}
    stale = sorted(k for k in declared if k not in sites)
    recounted = {
        k: (declared[k], n)
        for k, n in sites.items()
        if k in declared and declared[k] != n
    }

    assert not undeclared, (
        "new reads of case message rows or a turn record's summaries or note "
        "(user_message_summary, agent_response_summary, server_note):\n  "
        + "\n  ".join(f"{f}::{s} ({n})" for (f, s), n in sorted(undeclared.items()))
        + "\nIf one puts text in front of a model, it must not quote text the "
        "server wrote as a party's words (#1434, #1451, #1666): for message rows "
        "apply is_server_written_user_row / is_server_written_assistant_row; for "
        "a reply summary or server_note test agent_response_synthesized; for "
        "either of a turn "
        "record's summaries test is_skipped. Then declare it in PROMPT_READERS; "
        "otherwise in OTHER_READERS, with why."
    )
    assert not stale, f"declared but no longer read (moved or renamed?): {stale}"
    assert not recounted, (
        "the number of reads changed (declared, found) — look at the new one "
        f"before updating the count: {recounted}"
    )


@pytest.mark.parametrize("site", sorted(PROMPT_READERS), ids=lambda s: s[1])
def test_every_prompt_reader_is_guarded(site):
    """Applied, not mentioned: see ``_applied_guards``. What the guarded branch
    then does with the row is not checked here — the behavioural tests of each
    surface are what pin that it skips or marks it."""
    path, _ = site
    _, guards = PROMPT_READERS[site]
    for qualname, required in guards.items():
        missing = required - _applied_guards(_function(path, qualname))
        assert not missing, f"{path}::{qualname} does not apply {sorted(missing)}"


def test_the_derived_requirement_catches_a_screen_left_out_of_a_declaration():
    """Positive control for the test below: the exact mis-declaration a
    defeat pass leaked at runtime — a reader of ``user_message_summary``
    declared as needing only the reply flag."""
    fn = ast.parse(
        "def f(turn):\n    if turn.agent_response_synthesized:\n        return ''\n"
        "    return turn.user_message_summary"
    ).body[0]
    assert _missing_screens(fn, _FLAG) == _SKIP


def test_an_untied_read_derives_its_screens_too():
    """Positive control: a reader that reaches a summary only through a dump
    and a subscript has no attribute read to derive a requirement from, so a
    declaration with no screens used to pass both checks while the
    placeholder text was quoted. The whole-record dump carries the reply
    summary as well, so it requires both screens."""
    fn = ast.parse(
        "def f(turn):\n    d = turn.model_dump()\n"
        "    return d['user_message_summary']"
    ).body[0]
    missing = _missing_screens(fn, frozenset())
    assert _SKIP <= missing
    assert missing == _SKIP | _FLAG


def test_an_untied_read_of_the_reply_requires_the_flag():
    """The ``_FLAG`` side: an untied read of the reply summary requires the
    reply flag as well as the skip screen that covers either summary."""
    fn = ast.parse("def f(d):\n    return d['agent_response_summary']").body[0]
    assert _missing_screens(fn, _SKIP) == _FLAG


@pytest.mark.parametrize("site", sorted(PROMPT_READERS), ids=lambda s: s[1])
def test_a_reader_of_turn_summaries_requires_their_screens(site):
    """What a guard function reads decides which screens it must declare:
    ``_SKIP`` for either summary, ``_FLAG`` for the reply."""
    path, _ = site
    _, guards = PROMPT_READERS[site]
    for qualname, required in guards.items():
        missing = _missing_screens(_function(path, qualname), required)
        assert not missing, (
            f"{path}::{qualname} reads a turn record's summaries but its "
            f"declaration omits {sorted(missing)}"
        )


def test_an_unguarded_read_of_the_records_note_requires_the_flag():
    """Positive control: the record's server note is server text, so a reader
    of it must test the flag on the same record, as a reply-summary reader
    must (#1665)."""
    fn = ast.parse("def f(turn):\n    return turn.server_note").body[0]
    assert _missing_screens(fn, frozenset()) == _FLAG
    assert _applied_guards(fn) == set()


class TestTheRowNoteRule:
    """The detector for ``server_note_of`` and the row key (#1665)."""

    @pytest.mark.parametrize(
        "src",
        [
            "def f(m):\n    if is_server_written_assistant_row(m):\n"
            "        return server_note_of(m)",
            "def f(m):\n    if m and is_server_written_assistant_row(m):\n"
            "        return server_note_of(m)",
            "def f(m):\n    return server_note_of(m) "
            "if is_server_written_assistant_row(m) else None",
        ],
    )
    def test_a_call_inside_its_branch_passes(self, src):
        assert note_reads(ast.parse(src))[2] == []

    @pytest.mark.parametrize(
        "src",
        [
            "def f(m):\n    return server_note_of(m)",
            "def f(m):\n    if not is_server_written_assistant_row(m):\n"
            "        return server_note_of(m)",
            "def f(m):\n    if is_server_written_assistant_row(m):\n"
            "        pass\n    else:\n        return server_note_of(m)",
            "def f(m, n):\n    if is_server_written_assistant_row(n):\n"
            "        return server_note_of(m)",
            "def f(m):\n    if x or is_server_written_assistant_row(m):\n"
            "        return server_note_of(m)",
        ],
    )
    def test_a_call_outside_its_branch_fails(self, src):
        assert len(note_reads(ast.parse(src))[2]) == 1

    def test_a_key_read_is_collected_and_a_key_write_is_not(self):
        src = (
            "def f(meta, note):\n    meta[MESSAGE_METADATA_SERVER_NOTE] = note\n"
            "    return meta.get(MESSAGE_METADATA_SERVER_NOTE)"
        )
        assert note_reads(ast.parse(src))[1] == Counter({"f": 1})


def test_a_rows_note_is_read_only_through_its_accessor_inside_its_branch():
    """``server_note_of`` is the one reader of the row key, and each caller
    reads it in the branch its own server-written test opens (#1665)."""
    calls: Counter = Counter()
    keys: Counter = Counter()
    unguarded: list[str] = []
    for path in sorted(_PACKAGE.rglob("*.py")):
        rel = path.relative_to(_ROOT).as_posix()
        found_calls, found_keys, lines = note_reads(parse_file(path))
        calls.update({(rel, f): n for f, n in found_calls.items()})
        keys.update({(rel, f): n for f, n in found_keys.items()})
        unguarded += [f"{rel}:{line}" for line in lines]

    assert calls == Counter(NOTE_READERS), "server_note_of callers changed"
    assert keys == Counter(
        {(_MESSAGE_ROW, _NOTE_ACCESSOR): 1}
    ), "the row's server note is read other than through server_note_of"
    assert not unguarded, (
        "server_note_of called outside an is_server_written_assistant_row "
        f"branch on the same row: {unguarded}"
    )
