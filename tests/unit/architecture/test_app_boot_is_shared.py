"""Every `with TestClient(...)` in the suite is accounted for: the boot budget (fm#1569).

``faultmaven.main.app`` is a module-level singleton whose lifespan composes the
DI container, runs migrations and bootstraps the KB pack. Opening a
``with TestClient(app)`` runs that lifespan, and the suite used to run it once
per *test* rather than once per distinct configuration.

**The census that produced the number, kept runnable.** The issue counted
``grep -rn "with TestClient(" tests/`` and read the total as the population of
payers. It is not: most of those sites drive a scratch ``FastAPI()`` or
``Starlette()`` built in the test itself, whose lifespan is empty and costs
microseconds. So this guard pins **two** numbers — the whole population of
``with TestClient(`` sites, and the subset that boots the real application —
and it fails on a new site of either kind, because the two are told apart by a
resolver that can be fooled and a silent reclassification is exactly the
regression worth catching.

**What a new site has to do.** Add a line to ``EXPECTED`` naming the enclosing
function and its class:

``"real"``
    The census reads the site as entering ``faultmaven.main.app``: the
    ``TestClient`` argument is a name the module binds to the real app. Only
    legitimate where the LIFESPAN is the subject — a boot under a patched
    environment, or one asserted to refuse — or in a control of the runtime
    guard. Anything that merely needs *a* started application takes the
    ``booted_app_client`` fixture instead, which boots once per module.
``"scratch"``
    The census reads the site as driving an application the test built
    itself. Free; listed so that a later edit pointing it at the real app is
    visible here.

**What the numbers count.** ``"real"`` and ``"scratch"`` are this census's
reading of a site's text, and ``EXPECTED_REAL_APP_SITES`` counts the functions
read ``"real"``, the runtime guard's controls included. Neither counts the
lifespans a run pays: a guard control read ``"real"`` may be refused before its
lifespan starts, one function may hold two sites, and a site the census reads
``"scratch"`` may enter the real app (the misreads below).

**This census is the budget, not the safety check.** A test that boots the
real app inside a module that also uses ``booted_app_client`` must take the
``unshared_app_boot`` fixture, which stands the shared boot down for the
duration. Two lifespans live on one app object otherwise: the second
re-composes ``app.state`` onto its own event loop, and its shutdown stops the
app's protection middleware the first client is still serving through. That is
enforced at runtime, by object identity, in ``tests/conftest.py`` (fm#1628). The
wrapped ``TestClient.__enter__`` and ``__exit__`` resolve the client's application to
``faultmaven.main.app`` itself, through any middleware wrapped around it,
whatever name, alias or entry form reached it. They refuse an entry from a
fixture scoped wider than one test, an undeclared entry in a borrowing module,
and any entry while another lifespan on the app is live, the shared boot's
included; and a test that leaves a lifespan it opened still live fails at its
own teardown. The rule used to be checked here, by the resolver below, and it
is not any more.

The budget still tells real from scratch that way, by matching the argument's
TEXT against the module's aliases for the app, and text is not scope. Its known
misreads are listed rather than fixed: a rebinding (``real = app``) and the real
app wrapped in middleware read ``"scratch"``, and a local ``app = FastAPI()`` in
a file that imports the real ``app`` reads ``"real"``. Each costs a mis-counted
budget line, never an overlap. ``tests/unit/test_app_boot_runtime_guard.py``
holds one of each, listed as the census reads them.
"""

from __future__ import annotations

import ast
import functools
import pathlib
import warnings

import pytest

from tests.conftest import APP_BOOT_GUIDANCE

pytestmark = [pytest.mark.unit, pytest.mark.architecture]

TESTS_ROOT = pathlib.Path(__file__).resolve().parents[2]

#: The exact census command the issue used, kept here so the number below and
#: the number a reader can reproduce from a shell are the same measurement.
CENSUS_COMMAND = 'grep -rn "with TestClient(" tests/ --include=*.py'

#: Sites that command finds, including the one inside a string literal.
#: It was **56** before fm#1569 (25 of them entering the real app's lifespan,
#: in six files, for 29 lifespans per run once the helpers called more than
#: once are counted). The grep missed one more context entered as
#: ``client_cm = TestClient(...)`` then ``with client_cm``; that one is now
#: written as ``with TestClient(...)``, so the grep counts it. fm#1647 added two
#: (one real, one in a child-process string literal), both boot-refusal tests.
#: fm#1628 added thirteen, the controls of the runtime guard in
#: ``tests/conftest.py``: twelve in code and one in a child-process string
#: literal.
#: #1812 added one scratch site (the turns route mounted for its K13).
#: The Starlette 1.9 upgrade added one scratch site (the trailing-slash middleware).
#: #2622 added one scratch site (the conversion route under the global 500).
#: #1789 added one in a child-process string literal (the padded-URL boot).
#: #1806 added one in a child-process string literal (the refused-JWT-secret boot).
#: #2921 added two real sites (the boot under each cgroup state, and under a
#: check that raises).
#: #2905 added one real site (the boot under the default preload).
EXPECTED_TOTAL_SITES = 63

#: The functions the resolver reads as entering the real application's
#: lifespan: the EXPECTED entries marked ``"real"``, not the ``with`` statements
#: and not the lifespans paid. Was 25. fm#1628's controls added nine. Four pay
#: a lifespan, one of them also holding a nested second site that is refused;
#: four are refused before theirs starts; and one is the scratch app the
#: resolver misreads as real, the known residual. #2921 added two. #2905 added
#: one.
EXPECTED_REAL_APP_SITES = 21

#: Sites that call ``TestClient.__enter__`` by hand rather than through a
#: ``with``, which a scan for ``with`` statements cannot see, so
#: ``test_only_the_shared_broker_enters_a_lifespan_by_hand`` watches that
#: spelling — otherwise the whole census could be sidestepped by writing
#: ``TestClient(app).__enter__()``.
MANUAL_LIFESPAN_ENTRY = {
    # The single sanctioned shared boot: ``_RealAppBoot.client`` starts a client
    # that outlives the function that started it.
    "tests/conftest.py": 1,
    # The runtime guard's controls (fm#1628): one for this very spelling, which
    # the guard refuses before the lifespan starts, and one that leaves a
    # lifespan open on purpose, so that the next shared boot meets it. Each
    # exits what it entered.
    "tests/unit/test_app_boot_runtime_guard.py": 2,
}

#: Every site, keyed by file and by the function (or method) that holds it.
#: The value is ``(kind, count)``.
EXPECTED: dict[str, dict[str, tuple[str, int]]] = {
    # -- boots the real app; the lifespan is the subject ---------------------
    "tests/infrastructure/test_pseudonym_key.py": {
        # The boot must REFUSE: a patched resolver raises, and the assertion is
        # that the failure reaches the caller rather than being logged.
        "TestTheStartupGate.test_an_unresolvable_key_stops_the_boot": ("real", 1),
    },
    "tests/integration/test_boot_refuses_nonpersistent_database.py": {
        # The boot must REFUSE (fm#1647): an empty or in-memory DATABASE_URL,
        # under the test-environment predicate, is asserted to stop the
        # lifespan before it writes anything. Takes ``unshared_app_boot``.
        "test_gate_is_not_behind_the_test_environment_skip": ("real", 1),
    },
    "tests/integration/api/test_rate_limit_wire_refusal.py": {
        # Each case needs its own source address (a ``TestClient`` constructor
        # argument) and a FakeRedis bound to that client's own event loop, which
        # is what the helper's docstring is about. A shared boot has one of
        # each, so the three cases cannot be served from it.
        "_serving_with_global_limit": ("real", 1),
    },
    "tests/integration/test_query_worker_preload_2905.py": {
        # Boots under the default preload (#2905), which every other boot opts
        # out of: startup waits for the query worker, and shutdown reaps it.
        # Takes ``unshared_app_boot``.
        "test_the_default_preload_starts_the_query_worker_and_shutdown_reaps_it": (
            "real",
            1,
        ),
    },
    "tests/integration/test_main_app.py": {
        # Boot under an environment of their own (`_settings_under`), so the
        # lifespan they run is not the shared one; the invalid-configuration
        # boot must REFUSE.
        "test_application_uses_configuration_defaults": ("real", 1),
        "test_application_startup_with_invalid_configuration": ("real", 1),
        "TestPhase3MainApplicationValidation.test_feature_flags_integration_clean": (
            "real",
            1,
        ),
        # Named in fm#1569 as startup-subject tests: what they assert is that a
        # FRESH startup carries no migration machinery, which a borrowed boot
        # would no longer be evidence of.
        "TestPhase3MainApplicationValidation.test_application_startup_without_migration_overhead": (
            "real",
            1,
        ),
        "TestPhase3MainApplicationValidation.test_no_migration_configuration_references": (
            "real",
            1,
        ),
        # A scratch probe app built to carry one route.
        "test_multipart_form_field_limit_matches_max_upload_size": ("scratch", 1),
    },
    "tests/integration/api/test_container_memory_status_2921.py": {
        # The boot must SERVE under each cgroup state and when the check
        # raises (#2921, ruling (c)): the jobs' caps over the limit are warned
        # once, never refused. Five boots.
        "test_the_app_starts_serves_and_reports_under_every_cgroup_state": (
            "real",
            1,
        ),
        "test_the_app_starts_and_serves_when_the_check_raises": ("real", 1),
    },
    "tests/integration/test_readiness_and_redis.py": {
        # The only booting site in its module, so module-scoped sharing would
        # save nothing here — and converting it would move the boot relative to
        # the eight un-booted ``TestClient(app)`` calls around it.
        "test_health_reports_no_component_figure_it_did_not_measure": ("real", 1),
    },
    # -- the runtime guard's controls (fm#1628) -------------------------------
    # Each drives the ``TestClient`` guard in tests/conftest.py through the
    # real shared boot. The module borrows it, so every entry of
    # faultmaven.main.app here falls under the declaration rule.
    "tests/unit/test_app_boot_runtime_guard.py": {
        # Known residual: ``real = app`` is the real app, which the guard
        # catches by identity, but this census resolves names by text and reads
        # it as "scratch". Refused before the lifespan starts.
        "test_a_rebinding_is_caught": ("scratch", 1),
        # Entered through ``ExitStack.enter_context``; refused before the
        # lifespan starts, so no boot is paid.
        "test_an_exit_stack_entry_is_caught": ("real", 1),
        # Known residual: the real app inside middleware, which the guard
        # resolves through ``.app``, but this census reads the argument, a
        # call, as "scratch". Refused before the lifespan starts.
        "test_the_real_app_inside_middleware_is_caught": ("scratch", 1),
        # Known residual: a local ``app = FastAPI()`` is a scratch app, which
        # the guard lets through, but the module imports the real ``app``
        # elsewhere, so this census reads it as "real".
        "test_a_local_app_named_like_the_real_one_is_not_caught": ("real", 1),
        # A scratch app whose ``.app`` raises: the guard's resolver treats the
        # hop as no route to the real app, and lets it through.
        "test_a_scratch_app_whose_app_attribute_raises_is_not_caught": (
            "scratch",
            1,
        ),
        # Undeclared, with the shared boot stood down: the declaration rule
        # refuses it before the lifespan starts, so no boot is paid.
        "test_an_undeclared_boot_is_caught_while_no_shared_boot_is_live": (
            "real",
            1,
        ),
        # A fixture entering beside the live shared boot, before
        # ``unshared_app_boot`` stands it down: the live count refuses it
        # before the lifespan starts.
        "entered_before_the_stand_down": ("real", 1),
        # A real boot declared with ``unshared_app_boot``: allowed, and paid.
        "test_a_declared_unshared_boot_is_allowed": ("real", 1),
        # Two: the outer is a declared boot, allowed and paid; the nested
        # second is refused by the live count before its lifespan starts.
        "test_a_second_lifespan_inside_a_declared_one_is_caught": ("real", 2),
    },
    "tests/unit/test_app_boot_runtime_guard_no_borrower.py": {
        # A real boot in a module that names no borrow: it needs no
        # declaration, so the guard lets it through, and it is paid.
        "test_a_module_that_never_borrows_may_boot_the_real_app": ("real", 1),
        # The same from a function-scoped fixture, which is set up inside the
        # test's scope: let through, and paid.
        "function_scoped_real_boot": ("real", 1),
        # Beside a shared boot borrowed by ``getfixturevalue``: the live count
        # refuses it before the lifespan starts.
        "test_a_borrow_by_getfixturevalue_is_guarded_by_the_live_count": (
            "real",
            1,
        ),
    },
    # -- drives an app the test built itself --------------------------------
    "tests/integration/api/test_turns_route_carries_the_offer_key_1812.py": {
        # #1812's K13: the case router mounted on a FastAPI() built in the
        # fixture, with the real investigation service behind it.
        "mounted": ("scratch", 1),
    },
    "tests/integration/api/test_no_unauthenticated_operations.py": {
        "test_a_gate_declared_after_a_service_parameter_is_not_a_gate": ("scratch", 1),
        # NOT faultmaven.main.app: a fresh application rebuilt by
        # ``_served_under`` under a pinned environment, which is the subject of
        # the test. It pays a full lifespan on its own app object, which the
        # app-object guard does not see. Its composition and the shared boot's
        # still share the process-global container, engine, usage ledger and
        # APM export; an overlap is safe because each lifespan holds the
        # container, and only the last release closes or stops them (#1843). It
        # was written as ``client_cm = TestClient(...)`` then ``with
        # client_cm``, which the grep census could not see; it now reads
        # ``with TestClient(...)``.
        "test_the_debug_routes_refuse_anonymous_and_non_operator_callers": (
            "scratch",
            1,
        ),
    },
    "tests/unit/api/middleware/test_composed_route_policy.py": {
        "test_an_undeclared_composed_mint_is_collapsed_to_a_409": ("scratch", 1),
        "test_a_declared_credential_mint_is_never_collapsed": ("scratch", 1),
        "test_the_exemption_does_not_widen_to_other_routes": ("scratch", 1),
        "test_the_exemption_holds_when_the_request_carries_a_trailing_slash": (
            "scratch",
            1,
        ),
        "test_declaring_a_post_route_does_not_exempt_other_methods_on_that_path": (
            "scratch",
            1,
        ),
        "test_the_legacy_idempotency_attribute_still_yields_both": ("scratch", 1),
        "test_the_cores_own_exemptions_are_unchanged": ("scratch", 1),
    },
    "tests/unit/api/middleware/test_deduplication_duplicate_response.py": {
        "harness": ("scratch", 1),
    },
    "tests/unit/api/middleware/test_logging_middleware_metrics.py": {
        "_logged_context": ("scratch", 1),
    },
    "tests/unit/api/middleware/test_rate_limit_cors_visibility.py": {
        "test_a_429_carries_the_cors_header": ("scratch", 1),
        "test_a_429_exposes_the_headers_it_sets": ("scratch", 1),
        "test_a_tripped_limit_does_not_refuse_the_preflight": ("scratch", 1),
        "test_the_fail_closed_503_carries_the_cors_header": ("scratch", 1),
        "test_the_outermost_position_is_read_the_way_starlette_stacks": ("scratch", 1),
    },
    "tests/unit/api/middleware/test_trailing_slash.py": {
        # A scratch app carrying two routes behind the middleware under test.
        "client": ("scratch", 1),
    },
    "tests/unit/api/test_case_auto_titling.py": {
        "TestTurnEndpointNamesTheCase.client": ("scratch", 1),
    },
    "tests/unit/api/test_protection_bypass_is_unreachable.py": {
        "_serving": ("scratch", 1),
    },
    "tests/unit/api/test_protection_environment_routing.py": {
        "test_protection_enabled_is_not_reported_until_the_installs_land": (
            "scratch",
            1,
        ),
        "test_a_deployed_box_refuses_a_setup_failure_rather_than_serving_unprotected": (
            "scratch",
            1,
        ),
        "test_a_development_checkout_still_boots_unprotected_on_a_setup_failure": (
            "scratch",
            1,
        ),
    },
    "tests/unit/architecture/test_cors_security.py": {
        "_protection_refuses_a_setup_failure": ("scratch", 1),
    },
    "tests/unit/modules/knowledge/test_document_extraction_off_the_loop_2153.py": {
        # The conversion route over the real service, with the global 500
        # handler added, so a dead preparation worker's answer is the one a
        # deployment serves (#2622).
        "test_a_worker_failure_not_the_documents_answers_the_global_500": (
            "scratch",
            1,
        ),
    },
    "tests/unit/modules/auth/test_oauth_rate_limit_signalling.py": {
        "TestThroughTheFullMiddlewareStack.test_the_oauth_refusal_survives_the_middleware_on_the_way_out": (
            "scratch",
            1,
        ),
        "TestThroughTheFullMiddlewareStack.test_a_tighter_general_limit_still_wins": (
            "scratch",
            1,
        ),
        "TestThroughTheFullMiddlewareStack.test_an_unlimited_route_is_unaffected": (
            "scratch",
            1,
        ),
        "TestThroughTheFullMiddlewareStack.test_an_inner_writers_headers_on_a_200_are_left_alone": (
            "scratch",
            1,
        ),
        "TestThroughTheFullMiddlewareStack.test_a_refusal_carrying_no_limit_headers_is_still_left_alone": (
            "scratch",
            1,
        ),
        "TestThroughTheFullMiddlewareStack.test_the_served_response_advertises_the_oauth_limit_when_it_is_tightest": (
            "scratch",
            1,
        ),
        "TestTheOAuthLimiterNamesItsOwnBucket.test_a_refusal_names_the_endpoint_not_just_oauth": (
            "scratch",
            1,
        ),
        "TestTheOAuthLimiterNamesItsOwnBucket.test_an_allowed_request_publishes_the_same_token": (
            "scratch",
            1,
        ),
    },
}

#: Sites the text census finds that no AST walk can classify, because they are
#: inside a string literal rather than in the module's own code. Listed with
#: what they are, so the two counts reconcile without a fudge factor.
EXPECTED_SITES_IN_STRING_LITERALS = {
    # The child-process boot probe: a full lifespan in a subprocess with a clean
    # environment, which is the whole subject of that test and is unreachable
    # from any in-process fixture.
    "tests/integration/test_fresh_install_boots.py": 1,
    # fm#1647's child-process probe, same shape: a deployment-like boot (the
    # test-environment predicate false) asserted to REFUSE an empty or
    # in-memory DATABASE_URL before anything is written, plus its positive
    # control on a file URL.
    "tests/integration/test_boot_refuses_nonpersistent_database.py": 1,
    # #1789's child-process probe: a boot asserted to refuse a DATABASE_URL with
    # surrounding whitespace at ``from faultmaven.main import app``, before the
    # lifespan starts and before anything is written.
    "tests/integration/test_database_url_whitespace_refused_1789.py": 1,
    # #1806's child-process probe: a boot asserted to refuse a local
    # JWT_SECRET_KEY that PyJWT will not sign with, at
    # ``from faultmaven.main import app``, before the lifespan starts.
    "tests/integration/test_local_jwt_secret_refused_1806.py": 1,
    # fm#1628's child-suite source for the runtime guard's controls: a
    # module-scoped fixture entering the real app, run under pytester in a
    # child session. Requested by a test, it is refused before the lifespan
    # starts; pulled in by ``getfixturevalue``, it boots and fails its test at
    # teardown. Shared by four controls, so it is written once.
    "tests/unit/test_app_boot_runtime_guard_setup_errors.py": 1,
}

#: The mirror image: sites the AST walk classifies that the text census cannot
#: see, because the context is entered by ``enter_context(TestClient(...))``
#: rather than by a ``with`` statement. Everywhere else the rule is "write it as
#: ``with TestClient(...)``". The one exception is the runtime guard's control
#: for exactly this spelling (fm#1628): the spelling is the SUBJECT of that
#: test, which checks that the guard catches an entry the grep census cannot
#: see. ``test_only_the_declared_sites_are_invisible_to_the_grep`` fails if the
#: live sites of this shape stop matching this set, so the exception cannot
#: outlive its site.
EXPECTED_SITES_THE_GREP_CANNOT_SEE = {
    "tests/unit/test_app_boot_runtime_guard.py": 1,
}


#: This file is exempt from the TEXT census and from it alone. It discusses the
#: statement in prose and holds synthetic sources containing it, so counting its
#: occurrences would make the guard's own documentation move the number it
#: guards. It stays in the AST census, and that is what closes the hole: a real
#: ``with TestClient(...)`` written here would raise the AST count while leaving
#: the text count unchanged, which fails ``test_the_two_censuses_agree_on_the_total``.
_TEXT_CENSUS_EXEMPT = pathlib.Path(__file__).resolve()


# ---------------------------------------------------------------------------
# The scan
# ---------------------------------------------------------------------------


def _parse(source: str) -> ast.Module:
    """``ast.parse`` with the target file's own warnings kept out of this run.

    Several test modules carry invalid escape sequences in docstrings. Compiling
    them here would attribute a ``DeprecationWarning`` to this guard on every
    run, which is noise that belongs to the file being read.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(source)


def _dotted(node: ast.AST) -> str | None:
    """``a.b.c`` for a Name/Attribute chain, else None."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def real_app_aliases(tree: ast.Module) -> set[str]:
    """Every expression in this module that denotes ``faultmaven.main.app``.

    Covers the four shapes the suite actually writes, plus fixture injection:

    * ``from faultmaven.main import app`` (and ``as`` something)
    * ``from faultmaven import main`` → ``main.app``
    * ``import faultmaven.main`` (and ``as`` something) → ``<alias>.app``
    * a function whose body returns one of the above — its NAME is then an alias
      too, because pytest injects it by name (``real_app`` is the live case).
    """
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module == "faultmaven.main":
                for a in node.names:
                    if a.name == "app":
                        aliases.add(a.asname or a.name)
            elif node.module == "faultmaven":
                for a in node.names:
                    if a.name == "main":
                        aliases.add(f"{a.asname or a.name}.app")
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "faultmaven.main":
                    aliases.add((a.asname or "faultmaven.main") + ".app")

    # Fixture injection: iterate to a fixed point so a fixture returning another
    # fixture's value is followed too.
    for _ in range(4):
        grown = False
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.name in aliases:
                continue
            for inner in ast.walk(node):
                returned = None
                if isinstance(inner, ast.Return) and inner.value is not None:
                    returned = _dotted(inner.value)
                elif isinstance(inner, ast.Expr) and isinstance(inner.value, ast.Yield):
                    if inner.value.value is not None:
                        returned = _dotted(inner.value.value)
                if returned is not None and returned in aliases:
                    aliases.add(node.name)
                    grown = True
                    break
        if not grown:
            break
    return aliases


def client_class_aliases(tree: ast.Module) -> set[str]:
    """Every local name bound to ``TestClient``.

    The suite imports it plainly 64 times and aliases it nowhere, so this is a
    shape nobody writes today — but the callee check below is a name comparison,
    and one ``as`` would have made every site in that file invisible.
    """
    aliases = {"TestClient"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith(
            "testclient"
        ):
            for a in node.names:
                if a.name == "TestClient":
                    aliases.add(a.asname or a.name)
    return aliases


def _qualname_map(tree: ast.Module) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents


def _app_argument(call: ast.Call) -> ast.AST | None:
    """The application a ``TestClient(...)`` call was given.

    Positional or ``app=`` — both reach the same parameter, and reading only
    the first slot would classify ``TestClient(app=app)`` as a scratch app.
    """
    if call.args:
        return call.args[0]
    for keyword in call.keywords:
        if keyword.arg == "app":
            return keyword.value
    return None


#: The ways a ``TestClient`` gets its lifespan entered, as a scan sees them.
#: ``with`` is the form the text census counts; the other two run the same
#: lifespan without the literal ``with TestClient(`` anywhere on the line.
FORM_WITH = "with"
FORM_ENTER_CONTEXT = "enter_context"
FORM_BOUND_THEN_WITH = "bound-then-with"


def boot_sites(tree: ast.Module) -> list[tuple[str, str, int, str]]:
    """Every place a ``TestClient`` context is entered in this module.

    ``(qualname, "real"|"scratch", lineno, form)``. This is
    the ONE resolver the census and the real-app count both read, so neither
    can recognise a shape the other misses. It resolves names by text, so it
    budgets boots and does not decide whether one is safe: that is checked by
    identity at runtime (``tests/conftest.py``, fm#1628).
    """
    aliases = real_app_aliases(tree)
    clients = client_class_aliases(tree)
    parents = _qualname_map(tree)

    def enclosing(node: ast.AST):
        cur = parents.get(node)
        while cur is not None:
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return cur
            cur = parents.get(cur)
        return None

    def qualname(node: ast.AST) -> str:
        parts: list[str] = []
        cur = parents.get(node)
        while cur is not None:
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                parts.append(cur.name)
            cur = parents.get(cur)
        return ".".join(reversed(parts)) or "<module>"

    def is_client_call(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Call)
            and (_dotted(node.func) or "").split(".")[-1] in clients
        )

    def kind_of(call: ast.Call) -> str:
        arg = _app_argument(call)
        target = _dotted(arg) if arg is not None else None
        return "real" if target in aliases else "scratch"

    # Names bound to a TestClient(...) call, per enclosing function, so that
    # ``client = TestClient(app)`` followed by ``with client:`` is seen.
    bound: dict[tuple[int, str], ast.Call] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and is_client_call(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bound[(id(enclosing(node)), target.id)] = node.value

    sites = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                expr = item.context_expr
                if is_client_call(expr):
                    sites.append(
                        (
                            qualname(node),
                            kind_of(expr),
                            node.lineno,
                            FORM_WITH,
                        )
                    )
                elif isinstance(expr, ast.Name):
                    call = bound.get((id(enclosing(node)), expr.id))
                    if call is not None:
                        sites.append(
                            (
                                qualname(node),
                                kind_of(call),
                                node.lineno,
                                FORM_BOUND_THEN_WITH,
                            )
                        )
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "enter_context"
            and node.args
            and is_client_call(node.args[0])
        ):
            sites.append(
                (
                    qualname(node),
                    kind_of(node.args[0]),
                    node.lineno,
                    FORM_ENTER_CONTEXT,
                )
            )
    return sites


def scan_source(source: str) -> list[tuple[str, str, int]]:
    """``(qualname, "real"|"scratch", lineno)`` for every entered ``TestClient``."""
    return [
        (qualname, kind, lineno)
        for qualname, kind, lineno, _form in boot_sites(_parse(source))
    ]


@functools.lru_cache(maxsize=1)
def _test_files() -> tuple[pathlib.Path, ...]:
    """Cached: four tests below walk the same tree, and it is ~1300 files."""
    return tuple(sorted(TESTS_ROOT.rglob("*.py")))


@functools.lru_cache(maxsize=1)
def census() -> dict[str, dict[str, tuple[str, int]]]:
    """The live census, in the shape of ``EXPECTED``."""
    result: dict[str, dict[str, tuple[str, int]]] = {}
    for path in _test_files():
        source = path.read_text(encoding="utf-8")
        # Deliberately NOT ``"with TestClient(" in source``: the callee may be a
        # local alias, and keying the filter on the literal would skip the file
        # before the resolver ever saw it.
        if "TestClient" not in source:
            continue
        rel = path.relative_to(TESTS_ROOT.parent).as_posix()
        per_file: dict[str, tuple[str, int]] = {}
        for qualname, kind, _lineno in scan_source(source):
            previous = per_file.get(qualname)
            if previous is None:
                per_file[qualname] = (kind, 1)
            else:
                assert previous[0] == kind, (rel, qualname)
                per_file[qualname] = (kind, previous[1] + 1)
        if per_file:
            result[rel] = per_file
    return result


@functools.lru_cache(maxsize=1)
def text_census() -> dict[str, int]:
    """What ``CENSUS_COMMAND`` counts, per file."""
    counts: dict[str, int] = {}
    for path in _test_files():
        if path.resolve() == _TEXT_CENSUS_EXEMPT:
            continue
        source = path.read_text(encoding="utf-8")
        n = source.count("with TestClient(")
        if n:
            counts[path.relative_to(TESTS_ROOT.parent).as_posix()] = n
    return counts


# ---------------------------------------------------------------------------
# The guard
# ---------------------------------------------------------------------------

# Every count-bearing message below carries ``APP_BOOT_GUIDANCE``, because a
# message that only says "the number moved" invites bumping the number without
# asking whether the new boot should have been a borrow. It is the text the
# runtime guard in ``tests/conftest.py`` fails with, defined there once, so the
# two cannot drift apart.


def test_every_test_client_context_is_accounted_for():
    """A new ``with TestClient(...)`` anywhere in ``tests/`` fails here."""
    live = census()

    unlisted = []
    for path, entries in sorted(live.items()):
        for qualname, (kind, count) in sorted(entries.items()):
            expected = EXPECTED.get(path, {}).get(qualname)
            if expected != (kind, count):
                unlisted.append(
                    f"  {path}::{qualname} -> {(kind, count)} (listed: {expected!r})"
                )

    gone = []
    for path, entries in sorted(EXPECTED.items()):
        for qualname, value in sorted(entries.items()):
            if live.get(path, {}).get(qualname) != value:
                gone.append(f"  {path}::{qualname} listed as {value!r}, not found")

    assert not unlisted and not gone, (
        "The TestClient census moved.\n"
        + APP_BOOT_GUIDANCE
        + "\nAppeared or changed:\n"
        + ("\n".join(unlisted) or "  (none)")
        + "\n\nListed but not found (rename or removal — update EXPECTED):\n"
        + ("\n".join(gone) or "  (none)")
    )


def test_the_two_censuses_agree_on_the_total():
    """The AST scan and the grep the issue ran must reconcile exactly, per file.

    Without this, a site the resolver silently fails to parse — a new file
    shape, a walrus, a factory call — would be invisible to the guard above
    while still being there. It is checked file by file rather than as a sum,
    so a miss in one file cannot be cancelled by a declared exception or a
    surplus in another.
    """
    from_text = text_census()
    from_ast = {
        path: sum(count for _kind, count in entries.values())
        for path, entries in census().items()
    }
    assert sum(from_text.values()) == EXPECTED_TOTAL_SITES, (
        f"{CENSUS_COMMAND} now finds {sum(from_text.values())} sites, not "
        f"{EXPECTED_TOTAL_SITES}.\n" + APP_BOOT_GUIDANCE
    )

    unreconciled = []
    for path in sorted(
        set(from_text)
        | set(from_ast)
        | set(EXPECTED_SITES_IN_STRING_LITERALS)
        | set(EXPECTED_SITES_THE_GREP_CANNOT_SEE)
    ):
        grep_f = from_text.get(path, 0)
        ast_f = from_ast.get(path, 0)
        in_strings_f = EXPECTED_SITES_IN_STRING_LITERALS.get(path, 0)
        unseen_f = EXPECTED_SITES_THE_GREP_CANNOT_SEE.get(path, 0)
        if grep_f - ast_f != in_strings_f - unseen_f:
            unreconciled.append(
                f"  {path}: grep {grep_f}, AST {ast_f}, declared in string "
                f"literals {in_strings_f}, declared invisible to the grep {unseen_f}"
            )

    assert not unreconciled, (
        "the AST scan and the text census do not reconcile in these files "
        "(grep - AST must equal in-strings - invisible-to-grep):\n"
        + "\n".join(unreconciled)
        + "\nEither a site is being parsed as something else, or a TestClient "
        "context is entered in a form the grep cannot see (an aliased class, "
        "`with client:` after `client = TestClient(...)`, "
        "`enter_context(TestClient(...))`). Write it as `with TestClient(...)`.\n"
        + APP_BOOT_GUIDANCE
    )


def test_only_the_declared_sites_are_invisible_to_the_grep():
    """``EXPECTED_SITES_THE_GREP_CANNOT_SEE`` is exactly the live sites of its shape.

    The reconciliation above balances counts per file, so within one file an
    exception declared for this shape could otherwise absorb a different
    mismatch, and it would not say which spelling it was declared for.
    """
    live: dict[str, int] = {}
    for path in _test_files():
        source = path.read_text(encoding="utf-8")
        if "TestClient" not in source or "enter_context" not in source:
            continue
        n = sum(
            1
            for *_site, form in boot_sites(_parse(source))
            if form == FORM_ENTER_CONTEXT
        )
        if n:
            live[path.relative_to(TESTS_ROOT.parent).as_posix()] = n

    assert live == EXPECTED_SITES_THE_GREP_CANNOT_SEE, (
        "the TestClient contexts entered through `enter_context(TestClient(...))` "
        "no longer match the declared exception. Write a new one as "
        "`with TestClient(...)`; the only declared site is the runtime guard's "
        f"control for that spelling.\n  live: {live}\n"
        f"  declared: {EXPECTED_SITES_THE_GREP_CANNOT_SEE}"
    )


def test_the_real_app_is_booted_by_only_a_handful_of_sites():
    """The number fm#1569 is about, pinned.

    It was 25 in-process sites (of 56 total) before the shared fixture landed.
    It counts the functions the resolver reads as ``"real"``, the runtime
    guard's controls included, not the lifespans a run pays.
    """
    real = [
        f"{path}::{qualname}"
        for path, entries in census().items()
        for qualname, (kind, _n) in entries.items()
        if kind == "real"
    ]
    assert len(real) == EXPECTED_REAL_APP_SITES, (
        "the number of sites entering faultmaven.main.app's lifespan changed:\n  "
        + "\n  ".join(sorted(real))
        + "\n"
        + APP_BOOT_GUIDANCE
    )


# ---------------------------------------------------------------------------
# The resolver's own blind spots, measured rather than assumed
# ---------------------------------------------------------------------------

_ALIAS_SHAPES = {
    "plain import": (
        "from faultmaven.main import app\n" "with TestClient(app) as c:\n" "    pass\n"
    ),
    "aliased import": (
        "from faultmaven.main import app as real\n"
        "with TestClient(real) as c:\n"
        "    pass\n"
    ),
    "module import": (
        "from faultmaven import main\n" "with TestClient(main.app) as c:\n" "    pass\n"
    ),
    "dotted import": (
        "import faultmaven.main\n"
        "with TestClient(faultmaven.main.app) as c:\n"
        "    pass\n"
    ),
    "dotted aliased": (
        "import faultmaven.main as fm\n" "with TestClient(fm.app) as c:\n" "    pass\n"
    ),
    "import inside the test": (
        "def test_x():\n"
        "    from faultmaven.main import app\n"
        "    with TestClient(app) as c:\n"
        "        pass\n"
    ),
    "returned by a fixture": (
        "from faultmaven.main import app\n"
        "@pytest.fixture\n"
        "def real_app():\n"
        "    return app\n"
        "def helper(real_app):\n"
        "    with TestClient(real_app) as c:\n"
        "        pass\n"
    ),
    "aliased TestClient import": (
        "from fastapi.testclient import TestClient as TC\n"
        "from faultmaven.main import app\n"
        "with TC(app) as c:\n"
        "    pass\n"
    ),
    "app passed by keyword": (
        "from faultmaven.main import app\n"
        "with TestClient(app=app) as c:\n"
        "    pass\n"
    ),
    "bound to a name, then entered": (
        "from faultmaven.main import app\n"
        "def test_x():\n"
        "    client = TestClient(app, raise_server_exceptions=False)\n"
        "    with client as c:\n"
        "        pass\n"
    ),
    "entered through an ExitStack": (
        "import contextlib\n"
        "from faultmaven.main import app\n"
        "def test_x():\n"
        "    with contextlib.ExitStack() as stack:\n"
        "        stack.enter_context(TestClient(app))\n"
    ),
    "yielded by a fixture": (
        "from faultmaven.main import app\n"
        "@pytest.fixture\n"
        "def real_app():\n"
        "    yield app\n"
        "def helper(real_app):\n"
        "    with TestClient(real_app) as c:\n"
        "        pass\n"
    ),
}


@pytest.mark.parametrize("shape", sorted(_ALIAS_SHAPES))
def test_the_resolver_recognises_every_alias_shape_in_the_tree(shape):
    """Re-introduce the payer in each spelling and check the scan still sees it.

    A resolver that only knows ``from faultmaven.main import app`` would report
    a clean census while four of these shapes booted the app unannounced.
    """
    found = scan_source(_ALIAS_SHAPES[shape])
    assert found, f"{shape}: no site found at all"
    assert all(kind == "real" for _q, kind, _l in found), f"{shape}: read as scratch"


def test_the_resolver_does_not_call_a_scratch_app_real():
    """The other direction: over-approximating would make the guard noise.

    A file that imports the real app for an unrelated assertion and ALSO drives
    a scratch app must not have the scratch site counted as a payer.
    """
    source = (
        "from fastapi import FastAPI\n"
        "from faultmaven.main import app\n"
        "def test_x():\n"
        "    assert app.title\n"
        "    probe = FastAPI()\n"
        "    with TestClient(probe) as c:\n"
        "        pass\n"
    )
    assert [kind for _q, kind, _l in scan_source(source)] == ["scratch"]


def test_only_the_shared_broker_enters_a_lifespan_by_hand():
    """The census watches ``with``; this watches the other way in.

    ``TestClient(app).__enter__()`` runs the same lifespan and no ``with``
    statement scan can see it, so every site that starts a client outside a
    ``with`` is named here. Exactly one boot is sanctioned: the module-scoped
    broker in ``tests/conftest.py``, whose whole point is that the started
    client outlives the call that started it. The other listed sites are the
    runtime guard's controls: the one for this spelling, which never gets as
    far as the lifespan, and the one that leaves a lifespan open on purpose.
    """
    found: dict[str, int] = {}
    for path in _test_files():
        source = path.read_text(encoding="utf-8")
        if "__enter__" not in source:
            continue
        rel = path.relative_to(TESTS_ROOT.parent).as_posix()
        for node in ast.walk(_parse(source)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "__enter__"
            ):
                found[rel] = found.get(rel, 0) + 1

    assert found == MANUAL_LIFESPAN_ENTRY, (
        "a test starts a TestClient outside a `with` statement, which runs the "
        "application lifespan where the census cannot see it. Take "
        "`booted_app_client` instead, or add the site to MANUAL_LIFESPAN_ENTRY "
        f"with its reason.\n  live: {found}\n  listed: {MANUAL_LIFESPAN_ENTRY}"
    )


#: Anything pytest will adopt as a rootdir, which is what cuts conftest lookup.
# Every file name pytest 9 reads its configuration from
# (``_pytest.config.findpaths.locate_config``).
_ROOTDIR_MARKERS = (
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
)


def test_no_directory_under_tests_carries_its_own_pytest_config():
    """One pytest configuration: the repository root's ``pytest.ini``.

    A directory under ``tests/`` holding its own ``pytest.ini`` (or any rootdir
    marker) becomes the rootdir whenever pytest is given a path inside it, and
    ``confcutdir`` follows: ``tests/conftest.py`` is then never loaded, so its
    hooks do not fire, its fixtures (the shared app boot among them) are absent,
    and the root's warning filters do not apply. ``tests/integration`` carried
    one, which ran a planted never-awaited coroutine green and forced its
    conftest to re-export the root's hooks and fixtures by hand.
    """
    nested = sorted(
        marker.relative_to(TESTS_ROOT.parent).as_posix()
        for name in _ROOTDIR_MARKERS
        for marker in TESTS_ROOT.rglob(name)
        if "__pycache__" not in marker.parts
    )
    assert not nested, (
        "pytest is configured once, in the repository root's pytest.ini; a "
        "nested config makes runs inside it skip tests/conftest.py: "
        + ", ".join(nested)
    )
