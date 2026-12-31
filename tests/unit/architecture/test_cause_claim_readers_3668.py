"""#3668: only a declared gate tests the bare identification leg.

``cause_identification_leg`` opens the engine's gates on a likelihood alone.
What may be SAID of the cause on a leg is ``cause_claim``'s to decide. Every
reader that stated a cause used to ask ``leg is not None`` instead, and told
the user or the model that a cause was identified on a 0.6 likelihood.

This scan finds every test of the bare leg (a comparison, a truth test, a
``bool()``) and every use of a predicate that is one, per function. Each is
declared in ``GATES`` with what it gates. A new one fails here: a reader that
states a cause calls ``cause_claim``; one that gates the engine is declared.

A leg is: a load of ``.identification_leg``, a read of the key
``"identification_leg"``, a call of ``cause_identification_leg`` or
``solution_licence_leg``, a parameter named ``leg`` or
``identification_leg``, and a local bound to one of these. Not seen: a leg
renamed through a call's argument, or tested by a computed name.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest

from tests.source_tree import parse_file

pytestmark = [pytest.mark.unit, pytest.mark.architecture]

_ROOT = Path(__file__).resolve().parents[3]
_INV = "faultmaven/core/investigation/"
_ME = _INV + "milestone_engine/"
_TT = _INV + "terminal_transitions.py"
_SG = _ME + "stage_gates.py"
_RA = _ME + "response_application.py"
_TP = _ME + "terminal_proposals.py"
_NAR = _INV + "narration/"
_ASM = _INV + "prompts/context_builder/assembly.py"

_FIELD = "identification_leg"
_LEG_CALLS = {"cause_identification_leg", "solution_licence_leg"}
_PARAMS = {"leg", _FIELD}
#: Predicates that answer "does any leg hold", a likelihood's included.
_PREDICATES = {
    "_cause_identified",
    "_solution_cause_validated",
    "_record_registers_a_fix",
}

#: (path, function) -> (tests of the bare leg, what they gate).
GATES: dict[tuple[str, str], tuple[int, str]] = {
    # The three predicates, and what reads them.
    (_TT, "_cause_identified"): (1, "the predicate itself"),
    (_SG, "_solution_cause_validated"): (1, "the predicate itself: M5's licence"),
    (_ASM, "_record_registers_a_fix"): (1, "the predicate itself, on the record"),
    (_TT, "assess_resolution_readiness"): (
        1,
        "whether the documentation ask still needs a root cause",
    ),
    (_TT, "finalize_resolution_truth_surface"): (
        1,
        "INV-41's metric label: the leg, or 'none'",
    ),
    (_SG, "_license_holds"): (1, "M5, on the settled working conclusion"),
    (_SG, "_withdraw_unlicensed_solution_offers"): (1, "M5, withdrawing an offer"),
    (_SG, "decide_deferred_fix_acceptance"): (1, "M5, registering a fix"),
    (_SG, "licence_subject"): (3, "what M5 licensed the fix on, by leg"),
    (_SG, "licence_leg_ids"): (3, "the roots that subject names, by leg"),
    (_RA, "_apply_investigation_updates"): (1, "M5, typing a proposed fix"),
    (_RA, "_rejudge_m5_types"): (1, "M5, typing it again on the turn's end"),
    (_TP, "_maybe_propose_deferred_close"): (
        1,
        "M5, before either deferred offer; the close then asks the claim",
    ),
    (_ASM, "_if_carried_out"): (1, "whether a report registers the fix"),
    (_ASM, "withdrawn_fixes_block"): (1, "whether a report registers the fix"),
    (_ASM, "user_changes_block"): (1, "whether the route to register it shows"),
    # Silent on any leg: the text says no cause is on record.
    (_NAR + "notices.py", "empty_pool_text"): (1, "whether to say none is on record"),
    # A backstop leg coming or going with a hold, and one fallen since a leg
    # held; every sentence that an identified cause stands asks the claim.
    (_NAR + "statement.py", "_cause"): (7, "which change to consider"),
}


def _is_leg(node: ast.AST, bound: set[str]) -> bool:
    if isinstance(node, ast.Attribute):
        return node.attr == _FIELD
    if isinstance(node, ast.Name):
        return node.id in bound
    if isinstance(node, ast.Subscript):
        return isinstance(node.slice, ast.Constant) and node.slice.value == _FIELD
    if isinstance(node, ast.Call):
        name = _name(node.func)
        if name in _LEG_CALLS:
            return True
        # ``params.get("identification_leg")``, ``getattr(cause, "identification_leg")``
        return name in {"get", "getattr"} and any(
            isinstance(a, ast.Constant) and a.value == _FIELD for a in node.args
        )
    if isinstance(node, ast.IfExp):
        return _is_leg(node.body, bound) or _is_leg(node.orelse, bound)
    return False


def _name(func: ast.AST) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else None


def _bindings(function: ast.AST) -> set[str]:
    """The function's names that hold a leg: its parameters by name, and each
    local assigned one, element by element for a tuple."""
    args = function.args
    bound = {
        a.arg
        for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)
        if a.arg in _PARAMS
    }
    for _ in range(2):  # a second pass sees a local bound to a later-found one
        for node in ast.walk(function):
            if isinstance(node, ast.NamedExpr):
                pairs = [(node.target, node.value)]
            elif isinstance(node, ast.Assign):
                pairs = [(t, node.value) for t in node.targets]
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                pairs = [(node.target, node.value)]
            else:
                continue
            for target, value in pairs:
                if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple):
                    each = list(zip(target.elts, value.elts))
                else:
                    each = [(target, value)]
                bound |= {
                    t.id
                    for t, v in each
                    if isinstance(t, ast.Name) and _is_leg(v, bound)
                }
    return bound


def _tested(node: ast.AST) -> list[ast.AST]:
    """The expressions ``node`` tests."""
    if isinstance(node, ast.Compare):
        return [node.left, *node.comparators]
    if isinstance(node, ast.BoolOp):
        return node.values
    if isinstance(node, (ast.If, ast.IfExp, ast.While, ast.Assert)):
        return [node.test]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return [node.operand]
    if isinstance(node, ast.comprehension):
        return node.ifs
    if isinstance(node, ast.Call) and _name(node.func) == "bool":
        return node.args
    return []


def collect(tree: ast.AST, path: str) -> dict[tuple[str, str], int]:
    """Each function's tests of the bare leg, nested ones under their own
    name."""
    found: Counter = Counter()

    def visit(node: ast.AST, scope: str, bound: set[str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = node.name
            bound = bound | _bindings(node)
        found[(path, scope)] += sum(_is_leg(e, bound) for e in _tested(node))
        if (
            isinstance(node, (ast.Name, ast.Attribute))
            and isinstance(node.ctx, ast.Load)
            and _name(node) in _PREDICATES
        ):
            found[(path, scope)] += 1
        for child in ast.iter_child_nodes(node):
            visit(child, scope, bound)

    visit(tree, "<module>", set())
    return {key: n for key, n in found.items() if n}


def _package() -> dict[tuple[str, str], int]:
    found: dict[tuple[str, str], int] = {}
    for file in sorted((_ROOT / "faultmaven").rglob("*.py")):
        path = file.relative_to(_ROOT).as_posix()
        text = file.read_text(encoding="utf-8")
        if _FIELD in text or any(p in text for p in _PREDICATES | _LEG_CALLS):
            found.update(collect(parse_file(file), path))
    return found


def test_only_a_declared_gate_tests_the_bare_leg():
    found = _package()
    declared = {key: n for key, (n, _why) in GATES.items()}
    assert found == declared, (
        "a likelihood opens the engine's gates and identifies no cause: a "
        "reader that states a cause calls ``cause_claim``; a gate is declared "
        "in GATES"
    )


@pytest.mark.parametrize(
    "body",
    [
        "return 'identified' if record.cause.identification_leg is not None else ''",
        "if params['identification_leg']:\n        return 'identified'",
        "if params.get('identification_leg'):\n        return 'identified'",
        "known = cause_identification_leg(case)\n    return 'x' if known else ''",
        "was, now = a.identification_leg, 1\n    return not was",
        "return [x for x in y if record.cause.identification_leg]",
        "return bool(cause_identification_leg(case))",
        "return _cause_identified(case)",
        "return x and terminal_transitions._cause_identified(case)",
        "return leg == 'chain'",
    ],
)
def test_a_new_reader_of_the_bare_leg_is_seen(body):
    source = f"def says(case, record, params, leg, a, x, y):\n    {body}\n"
    assert collect(ast.parse(source), "new.py").get(("new.py", "says")) == 1


@pytest.mark.parametrize(
    "body",
    [
        "return cause_claim(record.cause.identification_leg) is CauseClaim.LIKELY",
        "claim = cause_claim(cause_identification_leg(case))\n    return claim is X",
        "return {'identification_leg': cause_identification_leg(case)}",
        "return says_more(leg=record.cause.identification_leg)",
    ],
)
def test_a_reader_that_asks_the_claim_or_carries_the_leg_is_not(body):
    source = f"def says(case, record, params, leg):\n    {body}\n"
    assert collect(ast.parse(source), "new.py") == {}
