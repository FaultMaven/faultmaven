import os
import sys
from unittest.mock import Mock

# Every environment variable from .env that is cleared for tests. The provider
# variables must cover every provider in the registry (#2006):
# tests/unit/config/test_provider_tables_follow_registry.py pins it.
ENV_VARS_TO_CLEAR = [
    "ENVIRONMENT",
    "DEBUG",
    "HOST",
    "PORT",
    "WORKERS",
    "CHAT_PROVIDER",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_MODEL",
    "FIREWORKS_API_KEY",
    "FIREWORKS_MODEL",
    "COHERE_API_KEY",
    "COHERE_MODEL",
    "GEMINI_API_KEY",
    "GEMINI_MODEL",
    "GROQ_API_KEY",
    "GROQ_MODEL",
    "HUGGINGFACE_API_KEY",
    "HUGGINGFACE_MODEL",
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
    "OPENROUTER_API_KEY",
    "OPENROUTER_MODEL",
    "AZURE_API_KEY",
    "AZURE_API_BASE",
    "AZURE_MODEL",
    "LOCAL_LLM_URL",
    "LOCAL_LLM_MODEL",
    # The role pairs (#3436); the retired names above stay cleared, since a
    # developer's shell still setting one would refuse every settings build.
    "CHAT_MODEL",
    "CLASSIFIER_PROVIDER",
    "CLASSIFIER_MODEL",
    "SYNTHESIS_PROVIDER",
    "SYNTHESIS_MODEL",
    "KNOWLEDGE_PROVIDER",
    "KNOWLEDGE_MODEL",
    "DA_PROVIDER",
    "DA_MODEL",
    "STRUCTURED_OUTPUT_PROVIDER",
    "STRUCTURED_OUTPUT_MODEL",
    "MULTIMODAL_PROVIDER",
    "CODE_PROVIDER",
    "ENABLE_WEB_SEARCH",
    "VECTOR_STORAGE_TYPE",
    "MAX_UPLOAD_SIZE_MB",
    "CORS_ALLOW_CREDENTIALS",
    "CORS_ALLOW_ORIGINS",
    "STRICT_PROVIDER_MODE",
    "TENANT_PROVIDER",  # Add any other vars that affect test isolation
]

# CRITICAL: Aggressively clear LLM credentials from os.environ at the VERY START of collection.
# This prevents early-imported modules from capturing real credentials during Pytest collection.
# (The same list the session fixture clears: one list, pinned to the registry.)
for var in ENV_VARS_TO_CLEAR:
    os.environ.pop(var, None)

# CRITICAL: Prevent .env file loading in tests to avoid environment contamination
# This must happen before ANY other imports, as some modules load settings at import time.
# Pydantic BaseSettings uses dotenv.dotenv_values() internally (not load_dotenv),
# so we patch BOTH to fully prevent .env leakage into nested settings models.
try:
    import dotenv

    # Patch dotenv globally to be a no-op during tests
    dotenv.load_dotenv = Mock(return_value=None)
    dotenv.dotenv_values = Mock(return_value={})

    # Also patch DotEnvSettingsSource directly in case pydantic_settings was already imported
    try:
        import pydantic_settings.sources.providers.dotenv as pydantic_dotenv

        pydantic_dotenv.dotenv_values = dotenv.dotenv_values
        # To be absolutely sure, patch the method that reads the files
        pydantic_dotenv.DotEnvSettingsSource._read_env_files = lambda self: {}
    except (ImportError, AttributeError):
        pass
except ImportError:
    pass  # dotenv not installed, which is fine for tests

# A retired LLM variable still exported in a developer's shell would refuse
# every settings build (#3436): clear each, in any letter case.
from faultmaven.config.retired_llm_variables import (  # noqa: E402
    RETIRED_LLM_VARIABLES,
)

for var in [v for v in os.environ if v.upper() in RETIRED_LLM_VARIABLES]:
    os.environ.pop(var)


# A test process connects to nothing it did not start itself, and no test can
# lift that. Installed here, at conftest import and before any test module is
# collected, on the ``socket`` module itself: not a fixture, not a
# ``monkeypatch``, so no test's teardown or ``monkeypatch.undo()`` restores the
# original. ``install`` is idempotent. The refusal rule, and why a refused connect
# fails the test even when the code under test swallowed it, is in
# ``tests/network_guard.py``; ``pytest_runtest_makereport`` below reports it.
from tests import network_guard  # noqa: E402

network_guard.install()

# ``freeze_time`` reads every attribute of every loaded module. These two load
# theirs lazily, and the code some of them import calls the Hugging Face Hub
# (at most once a day per ``HF_HOME``, so a cold CI runner sees it and a used
# machine may not).
import freezegun  # noqa: E402

freezegun.configure(extend_ignore_list=["huggingface_hub", "transformers"])

# tiktoken downloads its encoding from Azure storage on a cold machine, which
# the guard refuses: serve it from the repository (``tests/offline_tiktoken.py``).
from tests import offline_tiktoken  # noqa: E402

offline_tiktoken.install()

# A metric label value outside its collector's declared set raises, and fails
# its test even where the producer swallows the raise
# (``_undeclared_label_values_fail`` below).
from tests import undeclared_label_values  # noqa: E402

undeclared_label_values.install()

# A log line that holds a value the test sent in fails that test
# (``tests/log_guard.py``, ``_logged_client_values_fail`` below).
from tests import log_guard  # noqa: E402

log_guard.install()

# ChromaDB clients a test opened, closed at its end (``tests/chroma_clients.py``),
# and what a preset wrote to ``os.environ``, undone after each test
# (``tests/preset_environment.py``).
from tests import chroma_clients, preset_environment  # noqa: E402

# ``--shard=K/N`` runs one slice of the selection (``tests/ci_shard.py``): CI
# splits Test Standalone and Test Cloud across jobs with it. Registered here,
# not with ``-p``, because the ``pytest`` console script does not put the
# repository on ``sys.path`` before it loads ``-p`` plugins; this conftest is
# imported with it there. Without ``--shard`` the plugin does nothing.
# ``tests/hang_report.py`` names a test still running at ``faulthandler_timeout``
# (pytest.ini) and its asyncio tasks' await chains, then dumps every thread (#3078).
pytest_plugins = ["tests.ci_shard", "tests.hang_report"]

# "No Redis" is an EMPTY ``REDIS_HOST``: the client factory then returns the
# in-process FakeRedis without a connection (``redis_client.py``), the zero-
# config preset reads it as unset, and a caller's value is left alone (Test
# Cloud's real-Redis step sets ``REDIS_HOST`` to its service container, which
# the guard allows; its suite step sets none). Set here, before any settings
# object is built.
os.environ.setdefault("REDIS_HOST", "")

# No test boot preloads BGE-M3: the preload starts the query worker, which no
# test spawns for real (``_no_real_model_worker``, #2905). Set here, before any
# settings object is built; a test that empties the environment sets it again.
os.environ["PRELOAD_MODELS"] = "[]"

# Presidio is a server no test owns. Under the Cloud profile
# (``SANITIZE_PII=true``) every ``DataSanitizer`` built with service checks on
# health-checks the analyzer and the anonymizer, and a full composition builds
# one. The shipped URLs name ``presidio-{analyzer,anonymizer}.faultmaven.local``,
# so the tests that compose with checks on looked those names up (#2232): where
# they do not resolve (CI) the attempt ended before any connect and the tests
# passed because DNS failed; where they resolve, the network guard refused the
# connect and the same tests failed. So both URLs name a loopback port this
# process binds and holds without listening: no other socket can take it, the
# kernel refuses every connect to it at once, and the guard admits the connect
# because this process bound the port. The health check then runs for real and
# reaches the answer it reaches on a deployment with no Presidio: unavailable,
# after its one retry. Replaced in every test process, whatever the environment
# held: a value the caller set names a server the guard would refuse, and one a
# parent test process set (the xdist controller, a pytest that runs a pytest)
# names a port only that process holds. The pid makes the second import of this
# file in a process (as ``tests.conftest``) keep the first one's port. With the
# guard off (``FM_TEST_ALLOW_LIVE_NETWORK``, as the guard read it at install)
# that reason does not hold, so the caller's URLs stand. A test that empties
# the environment would lose the variables; ``_default_to_the_test_presidio_port``
# below makes the port the fields' default as well.
#: Each Presidio URL's variable, and the ``ProtectionSettings`` field it sets.
PRESIDIO_URL_FIELDS = {
    "PRESIDIO_ANALYZER_URL": "presidio_analyzer_url",
    "PRESIDIO_ANONYMIZER_URL": "presidio_anonymizer_url",
}
_PRESIDIO_PID_ENV = "FAULTMAVEN_TEST_PRESIDIO_PID"

if network_guard.GUARD is not None and os.environ.get(_PRESIDIO_PID_ENV) != str(
    os.getpid()
):
    import atexit
    import socket

    _presidio = socket.socket()
    _presidio.bind(("127.0.0.1", 0))
    atexit.register(_presidio.close)
    for _name in PRESIDIO_URL_FIELDS:
        os.environ[_name] = f"http://127.0.0.1:{_presidio.getsockname()[1]}"
    os.environ[_PRESIDIO_PID_ENV] = str(os.getpid())


# One data root per test process (#1636, #1772). Every path whose shipped
# default sits under the cwd-relative ``./data`` -- the SQLite file, both
# ChromaDB trees, the evidence files, the redaction pseudonym key, the local
# JWT secret, the runbook tree -- is pointed under a temporary directory of
# this process's own, removed when it exits. Under ``-n`` each worker is its
# own process, so no two workers share a store; a serial run gets one root.
#
# Measured before this: ``./data/chroma-kb`` was one directory for every worker
# of every run in a checkout, and an HNSW segment in it reached 66-72 GB in
# minutes, filling ``/`` (#1772); one SQLite file for every worker made the
# bootstrap fail with ``FOREIGN KEY constraint failed`` on whichever lost
# (#1636).
#
# Set here, at conftest import, because that is before anything in the process
# can build the settings singleton, and the lifespan's ``alembic upgrade``
# subprocess (and any other child) inherits the variables from ``os.environ``.
# A variable the CALLER set (the ``-m postgres`` lane's DATABASE_URL) is the
# caller's choice and is left alone; one an ancestor test process set (the
# xdist controller, a pytest that runs a pytest) names that process's root and
# is replaced, which is why the root is recorded together with the pid that
# made it. Each spelling is judged, in any letter case as pydantic-settings
# binds them: one holding the ancestor's root is dropped wherever it sits, and
# the variable is set only when no spelling is left (#1835).
#
# The variables alone do not survive a test that empties or pins the
# environment (``patch.dict(os.environ, ..., clear=True)``, ``_served_under``,
# ``delenv("DATABASE_URL")`` + ``reset_settings()``): the next settings object
# falls back to the shipped default, i.e. the shared ``./data``. So
# ``_default_to_the_test_data_root`` below also makes each per-process path the
# DEFAULT of its settings field (and of the module attribute, for the one path
# that has no field). A test that exercises the shipped cwd-relative layout
# requests ``shipped_data_defaults``, which runs it in ``tmp_path``.
#
# The root is read back from the environment, not a module global, because this
# file is imported TWICE in a process (as ``conftest`` and as
# ``tests.conftest``, which some test modules import from), and the second
# import must reuse the first one's root.
TEST_DATA_ROOT_ENV = "FAULTMAVEN_TEST_DATA_ROOT"
_TEST_DATA_ROOT_PID_ENV = "FAULTMAVEN_TEST_DATA_ROOT_PID"


def data_paths_under(root: str) -> dict[str, str]:
    """Each ``./data`` path's per-process value, by the variable that sets it."""
    return {
        "DATABASE_URL": f"sqlite+aiosqlite:///{root}/faultmaven.db",
        "CHROMADB_KB_PERSIST_DIR": os.path.join(root, "chroma-kb"),
        "CHROMADB_EVIDENCE_PERSIST_DIR": os.path.join(root, "chroma-evidence"),
        "EVIDENCE_STORAGE_ROOT": os.path.join(root, "evidence"),
        "REDACTION_PSEUDONYM_KEY_PATH": os.path.join(root, ".redaction_pseudonym_key"),
        "JWT_SECRET_FILE": os.path.join(root, ".jwt_secret"),
    }


if os.environ.get(_TEST_DATA_ROOT_PID_ENV) != str(os.getpid()):
    import atexit
    import shutil
    import tempfile

    _inherited_root = os.environ.get(TEST_DATA_ROOT_ENV)
    _root = tempfile.mkdtemp(
        prefix=f"faultmaven-{os.environ.get('PYTEST_XDIST_WORKER') or 'main'}-"
    )
    # Loads no harness stand-in target (``torch``, ``ctypes``, …): measured, #1835.
    from faultmaven.config.settings import env_var_spellings, set_env_var

    atexit.register(shutil.rmtree, _root, ignore_errors=True)
    for _name, _value in data_paths_under(_root).items():
        for _key in env_var_spellings(os.environ, _name):
            if _inherited_root and (_inherited_root + os.sep) in os.environ[_key]:
                del os.environ[_key]
        if not env_var_spellings(os.environ, _name):
            set_env_var(os.environ, _name, _value)
    os.environ[TEST_DATA_ROOT_ENV] = _root
    os.environ[_TEST_DATA_ROOT_PID_ENV] = str(os.getpid())

import importlib.machinery
from pathlib import Path
from types import ModuleType, SimpleNamespace

# --------------------------------------------------------------------------- #
# Harness stand-ins (#942)
#
# The harness substitutes heavy third-party dependencies so the suite does not
# import ~690 MiB of torch (#868) or re-register TORCH_LIBRARY. Two rules keep a
# substitution from silently becoming the thing under test:
#
#   1. A stand-in must be indistinguishable from the real module to a NON-
#      IMPORTING availability probe. A hand-built module object has
#      ``__spec__ is None``, and ``importlib.util.find_spec(name)`` RAISES
#      ``ValueError`` for such a name rather than returning a spec. So
#      ``find_spec`` -- the correct way to ask "is this installed" without
#      paying the import -- answers differently under the harness than in
#      production, and a green suite is not evidence the probe works (#942).
#      ``_install_stand_in`` attaches a real ``ModuleSpec`` so it does not.
#
#   2. A stand-in may only stand in for something ABSENT or deliberately
#      excluded -- never for a first-party ``faultmaven.*`` module, which is the
#      thing under test. Shadowing one makes every test that appears to exercise
#      it exercise a ``Mock`` instead.
#
# ``HARNESS_STAND_INS`` records what was actually substituted;
# ``tests/unit/test_harness_stand_ins.py`` pins both rules against it.
# --------------------------------------------------------------------------- #

HARNESS_STAND_INS: dict[str, object] = {}


def _is_dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


def _no_dunder(name: str) -> None:
    """Refuse a dunder on a stand-in whose ``__getattr__`` answers everything.

    A dunder is a question ABOUT the module (``__file__``, ``__wrapped__``,
    ``__loader__``), not an attribute of the library it stands in for, and the
    stdlib reads those off every entry in ``sys.modules``. Answering
    ``__file__`` with a ``Mock`` breaks ``inspect.getmodule()`` -- and with it
    ``inspect.stack()`` -- for the whole process. Coverage calls
    ``inspect.stack()`` when an xdist worker starts it after this conftest has
    loaded, so every ``--cov`` xdist run INTERNALERRORed (#1636). Serial runs
    never saw it because coverage starts before the conftest loads.
    """
    if _is_dunder(name):
        raise AttributeError(name)


# A dunder no module defines. A stand-in that answers it answers every dunder.
_UNDEFINED_DUNDER_PROBE = "__faultmaven_harness_probe__"


def _install_stand_in(name: str, module):
    """Install ``module`` as the harness stand-in for ``name``.

    No-ops when ``name`` is already in ``sys.modules`` -- the real module, or an
    earlier stand-in, wins and nothing is recorded, so the registry names only
    what this harness actually substituted.

    Refuses a first-party ``faultmaven.*`` name outright. That is rule 2 above,
    enforced where the mistake is made rather than only in a test, because the
    failure mode is silent: the shadowed module still imports, still exposes the
    expected attribute names, and the tests still pass.
    """
    if name == "faultmaven" or name.startswith("faultmaven."):
        raise RuntimeError(
            f"refusing to install a harness stand-in for {name!r}: the harness "
            "may substitute an absent or deliberately excluded third-party "
            "dependency, never a first-party module, which is the thing under "
            "test (#942). Patch the collaborator in the test instead."
        )
    if name in sys.modules:
        return sys.modules[name]

    # The stdlib walks every entry in ``sys.modules`` reading dunders off it
    # (``inspect.getmodule`` reads ``__file__``), so a stand-in that fabricates
    # them breaks introspection process-wide rather than just for its own
    # importers (#1636). Checked by behaviour, not by source shape, so a class
    # ``__getattr__``, an instance-dict ``__getattr__`` and an explicit
    # assignment are all caught alike.
    file_attr = getattr(module, "__file__", None)
    if file_attr is not None and not isinstance(file_attr, str):
        raise RuntimeError(
            f"refusing to install a stand-in for {name!r} whose __file__ is "
            f"{type(file_attr).__name__}: inspect.getmodule() reads __file__ off "
            "every module in sys.modules, so a non-string breaks inspect.stack() "
            "for the whole process (#1636). Raise AttributeError for dunders."
        )
    try:
        fabricated = getattr(module, _UNDEFINED_DUNDER_PROBE)
    except AttributeError:
        pass
    else:
        raise RuntimeError(
            f"refusing to install a stand-in for {name!r} that answers the "
            f"undefined dunder {_UNDEFINED_DUNDER_PROBE!r} with "
            f"{type(fabricated).__name__}: it will answer __file__, __wrapped__ "
            "and the rest the same way (#1636). Call _no_dunder(name) first in "
            "its __getattr__."
        )

    # A real ModuleSpec, so find_spec(name) returns rather than raising
    # ValueError. loader=None matches what a stand-in truthfully is: located,
    # but not loadable from disk.
    #
    # This mutates a caller-owned object, so installing ONE object under two
    # names would silently relabel the first entry's spec and make find_spec
    # answer with the wrong name. Every call site passes a fresh object; this
    # refuses rather than letting a future one re-use one by accident.
    existing = getattr(module, "__spec__", None)
    if existing is not None and getattr(existing, "name", name) != name:
        raise RuntimeError(
            f"refusing to install {existing.name!r} a second time as {name!r}: "
            "one module object cannot carry two names, and re-labelling its "
            "spec would make find_spec answer with the wrong one. Build a "
            "separate stand-in for each name."
        )
    module.__spec__ = importlib.machinery.ModuleSpec(name, loader=None)
    sys.modules[name] = module
    HARNESS_STAND_INS[name] = module
    return module


# CRITICAL: Mock heavy ML dependencies FIRST to prevent PyTorch TORCH_LIBRARY errors
# This must happen before ANY imports that could trigger torch/transformers/sentence-transformers
# The PyTorch TORCH_LIBRARY registration error occurs when torch is imported multiple times

# Mock torch to prevent TORCH_LIBRARY registration errors
if "torch" not in sys.modules:

    class _MockTorchModule(ModuleType):
        """Comprehensive mock for torch module."""

        __version__ = "2.0.0"

        def __getattr__(self, name):
            _no_dunder(name)
            # Return mock for any torch attribute
            if name in (
                "nn",
                "optim",
                "cuda",
                "jit",
                "onnx",
                "autograd",
                "utils",
                "distributed",
            ):
                # Return a module-like mock for submodules
                mock_submodule = ModuleType(f"torch.{name}")

                # A module's own ``__getattr__`` is called with the name only.
                def _submodule_getattr(n):
                    _no_dunder(n)
                    return Mock()

                mock_submodule.__getattr__ = _submodule_getattr
                return mock_submodule
            return Mock()

    _mock_torch = _MockTorchModule("torch")
    _mock_torch.__path__ = (
        []
    )  # Must be iterable; import system iterates __path__ for subpackages
    _mock_torch.Tensor = type("Tensor", (), {})
    _mock_torch.device = Mock
    _mock_torch.dtype = Mock
    _install_stand_in("torch", _mock_torch)
    _install_stand_in("torch.nn", ModuleType("torch.nn"))
    _install_stand_in("torch.optim", ModuleType("torch.optim"))
    _install_stand_in("torch.cuda", ModuleType("torch.cuda"))

# Mock transformers to prevent heavy imports
if "transformers" not in sys.modules:
    _mock_transformers = ModuleType("transformers")
    _mock_transformers.__version__ = "4.36.0"
    _mock_transformers.AutoModel = Mock
    _mock_transformers.AutoTokenizer = Mock
    _mock_transformers.PreTrainedModel = type("PreTrainedModel", (), {})
    _install_stand_in("transformers", _mock_transformers)
    _install_stand_in("transformers.utils", ModuleType("transformers.utils"))

# Mock sentence_transformers to prevent model loading
if "sentence_transformers" not in sys.modules:

    class _MockSentenceTransformer:
        """Mock SentenceTransformer class."""

        def __init__(self, model_name_or_path, *args, **kwargs):
            self.model_name_or_path = model_name_or_path

        def encode(self, sentences, *args, **kwargs):
            # Return deterministic fake embeddings based on text hash
            import hashlib

            import numpy as np

            def get_deterministic_vector(text):
                # Use a simple hash to seed random for deterministic output
                seed = int(hashlib.md5(text.encode("utf-8")).hexdigest()[:8], 16)
                # Save current state
                state = np.random.get_state()
                try:
                    np.random.seed(seed)
                    res = np.random.rand(384).astype(np.float32)
                    return res
                finally:
                    # Restore state so we don't affect global random state
                    np.random.set_state(state)

            if isinstance(sentences, str):
                return get_deterministic_vector(sentences)
            return np.array(
                [get_deterministic_vector(s) for s in sentences], dtype=np.float32
            )

    _mock_st = ModuleType("sentence_transformers")
    _mock_st.SentenceTransformer = _MockSentenceTransformer
    _mock_st.__version__ = "2.2.2"
    _install_stand_in("sentence_transformers", _mock_st)

# CRITICAL: Mock _ctypes FIRST, before any other imports
# This must happen before any module tries to import ctypes (e.g., protobuf, numpy, chromadb)
# Python installations built without libffi support will be missing _ctypes
# Note: We only mock _ctypes, not ctypes itself, to avoid breaking numpy
try:
    import _ctypes
except ImportError:
    # Create a comprehensive mock for _ctypes with dynamic attribute access
    # This allows protobuf/ctypes to import without errors
    # Python installations built without libffi support will be missing _ctypes
    class _CTypesMock(ModuleType):
        """Dynamic mock for _ctypes that provides any requested attribute."""

        __version__ = "1.1.0"  # Must match ctypes expected version

        # Essential type classes
        Union = type("Union", (), {})
        Structure = type("Structure", (), {})
        Array = type("Array", (), {})
        _Pointer = type("_Pointer", (), {})
        CFuncPtr = type("CFuncPtr", (), {})
        _FuncPtr = type("_FuncPtr", (), {})

        # Constants
        RTLD_LOCAL = 0
        RTLD_GLOBAL = 1
        FUNCFLAG_CDECL = 2
        FUNCFLAG_PYTHONAPI = 4
        FUNCFLAG_USE_ERRNO = 8
        FUNCFLAG_USE_LASTERROR = 16

        # Exception classes
        ArgumentError = type("ArgumentError", (Exception,), {})

        def sizeof(self, obj):
            """Mock sizeof that returns reasonable defaults for common types."""
            # Return reasonable sizes for common ctypes types
            type_name = (
                str(type(obj).__name__) if hasattr(obj, "__name__") else str(type(obj))
            )
            size_map = {
                "c_int": 4,
                "c_long": 8,
                "c_void_p": 8,
                "c_char_p": 8,
                "c_double": 8,
                "c_float": 4,
                "str": 8,  # Pointer size on 64-bit
            }
            # Check if it's a known type or return default pointer size
            for key, size in size_map.items():
                if key in type_name.lower():
                    return size
            return 8  # Default to pointer size on 64-bit systems

        def __getattr__(self, name):
            _no_dunder(name)
            # Return appropriate values for known functions
            if name == "sizeof":
                return self.sizeof
            elif name in ("addressof", "alignment"):
                return Mock(return_value=0)
            elif name in ("get_errno", "set_errno"):
                return Mock(return_value=0)
            else:
                # Return a Mock callable for any other missing function/attribute
                return Mock(return_value=None)

    _mock_ctypes = _CTypesMock("_ctypes")
    _install_stand_in("_ctypes", _mock_ctypes)

    # Also create a minimal ctypes mock for numpy compatibility
    # numpy.ctypeslib needs ctypes.c_byte, c_short, etc.
    class _CTypesModuleMock(ModuleType):
        """Minimal ctypes module mock for numpy compatibility."""

        def __getattr__(self, name):
            _no_dunder(name)
            # Return Mock objects for ctypes types (c_int, c_byte, etc.)
            if name.startswith("c_"):
                return type(f"c_{name[2:]}", (), {"_type_": name})
            # Return Mock for functions
            return Mock(return_value=None)

    _mock_ctypes_module = _CTypesModuleMock("ctypes")
    # Add common ctypes types that numpy needs
    for ctype_name in [
        "c_byte",
        "c_short",
        "c_int",
        "c_long",
        "c_longlong",
        "c_ubyte",
        "c_ushort",
        "c_uint",
        "c_ulong",
        "c_ulonglong",
        "c_float",
        "c_double",
        "c_char",
        "c_wchar",
        "c_void_p",
        "c_char_p",
    ]:
        setattr(
            _mock_ctypes_module,
            ctype_name,
            type(ctype_name, (), {"_type_": ctype_name}),
        )
    _install_stand_in("ctypes", _mock_ctypes_module)

# Mock _sqlite3 for Python installations missing this built-in module
# Similar to _ctypes, this can happen when Python is built without sqlite support
try:
    import _sqlite3
except ImportError:
    _mock_sqlite3 = ModuleType("_sqlite3")
    # Add minimal sqlite3 interface
    _mock_sqlite3.connect = Mock(return_value=Mock())
    _mock_sqlite3.version = "3.42.0"  # ChromaDB requires >= 3.35.0
    _mock_sqlite3.version_info = (3, 42, 0)
    _mock_sqlite3.sqlite_version = "3.42.0"
    _mock_sqlite3.sqlite_version_info = (3, 42, 0)
    # Add Row class that sqlite3.dbapi2 needs
    _mock_sqlite3.Row = type("Row", (tuple,), {})
    # Add all sqlite3 exception classes for aiosqlite compatibility
    _mock_sqlite3.Error = type("Error", (Exception,), {})
    _mock_sqlite3.Warning = type("Warning", (Exception,), {})
    _mock_sqlite3.DatabaseError = type("DatabaseError", (_mock_sqlite3.Error,), {})
    _mock_sqlite3.IntegrityError = type(
        "IntegrityError", (_mock_sqlite3.DatabaseError,), {}
    )
    _mock_sqlite3.OperationalError = type(
        "OperationalError", (_mock_sqlite3.DatabaseError,), {}
    )
    _mock_sqlite3.ProgrammingError = type(
        "ProgrammingError", (_mock_sqlite3.DatabaseError,), {}
    )
    _mock_sqlite3.InterfaceError = type("InterfaceError", (_mock_sqlite3.Error,), {})
    _mock_sqlite3.InternalError = type(
        "InternalError", (_mock_sqlite3.DatabaseError,), {}
    )
    _mock_sqlite3.DataError = type("DataError", (_mock_sqlite3.DatabaseError,), {})
    _mock_sqlite3.NotSupportedError = type(
        "NotSupportedError", (_mock_sqlite3.DatabaseError,), {}
    )
    _install_stand_in("_sqlite3", _mock_sqlite3)

    # Also mock sqlite3 module itself to prevent import errors
    # sqlite3.dbapi2 tries to call register_adapter during init, which fails without _sqlite3
    try:
        import sqlite3
    except (ImportError, NameError):
        _mock_sqlite3_module = ModuleType("sqlite3")
        _mock_sqlite3_module.Row = _mock_sqlite3.Row
        # Add Cursor and Connection classes
        _mock_sqlite3_module.Cursor = type("Cursor", (), {})
        _mock_sqlite3_module.Connection = type("Connection", (), {})
        _mock_sqlite3_module.connect = Mock(return_value=Mock())
        _mock_sqlite3_module.version = "3.42.0"  # ChromaDB requires >= 3.35.0
        _mock_sqlite3_module.version_info = (3, 42, 0)
        _mock_sqlite3_module.sqlite_version = "3.42.0"
        _mock_sqlite3_module.sqlite_version_info = (3, 42, 0)
        # Copy all exception classes from _sqlite3
        _mock_sqlite3_module.Error = _mock_sqlite3.Error
        _mock_sqlite3_module.Warning = _mock_sqlite3.Warning
        _mock_sqlite3_module.DatabaseError = _mock_sqlite3.DatabaseError
        _mock_sqlite3_module.IntegrityError = _mock_sqlite3.IntegrityError
        _mock_sqlite3_module.OperationalError = _mock_sqlite3.OperationalError
        _mock_sqlite3_module.ProgrammingError = _mock_sqlite3.ProgrammingError
        _mock_sqlite3_module.InterfaceError = _mock_sqlite3.InterfaceError
        _mock_sqlite3_module.InternalError = _mock_sqlite3.InternalError
        _mock_sqlite3_module.DataError = _mock_sqlite3.DataError
        _mock_sqlite3_module.NotSupportedError = _mock_sqlite3.NotSupportedError
        # Add DB-API 2.0 module attributes that aiosqlite needs
        _mock_sqlite3_module.paramstyle = "qmark"  # Standard SQLite parameter style
        _mock_sqlite3_module.threadsafety = 1
        _mock_sqlite3_module.apilevel = "2.0"
        _mock_sqlite3_module.register_converter = Mock()
        _install_stand_in("sqlite3", _mock_sqlite3_module)


# NOTE: faultmaven.infrastructure.observability.{apm_integration,apm_metrics,
# alerting} used to be stubbed here "to avoid import-side initialization".
# All three exist on disk and have production importers (main.py,
# api/middleware/performance.py), so the stubs made every test that appeared to
# exercise them exercise a SimpleNamespace of lambdas instead -- and one test
# had already grown a hand-rolled `del sys.modules[...]` to reach past them.
# Removed with #942: the harness may substitute what is absent, never a
# first-party module.
#
# What that makes live, stated accurately (an earlier revision of this comment
# claimed "no threads, no I/O and no asyncio tasks", which was false):
#   * `AlertManager.__init__` and `APMIntegration.__init__` both call
#     `get_settings()`, so importing these freezes a settings snapshot for the
#     session.
#   * `alert_manager` and `metrics_collector` are module-level singletons with
#     MUTABLE state, and `PerformanceMiddleware._record_performance_metrics`
#     writes to both on EVERY request. Under the old stub those calls hit a
#     SimpleNamespace lacking the methods and were swallowed, recording nothing.
#   * `alert_manager._schedule_notification` does `asyncio.create_task(...)`,
#     falling back on RuntimeError to `_send_sync_notification`, which itself
#     calls `asyncio.run(...)` (alerting.py:469) -- and that raises inside a
#     running loop.
#   * `apm_integration` buffers a metric for every request through the
#     performance middleware, and a live app flushes the buffer: its lifespan
#     starts a background loop that flushes at once and then every 30 s, and
#     its shutdown flushes once more -- to each enabled APM exporter (in
#     #2296, the Prometheus pushgateway #2780 removed). Left in place, one test's
#     metrics were flushed by whichever app boot ran next on that worker, and
#     the network guard failed THAT test (#2296).
# The accumulating state is therefore reset between tests by the autouse
# `_reset_observability_singletons` fixture below; without it every TestClient
# request leaves residue and any future assertion on /metrics/* would be
# order-dependent.

"""Shared pytest fixtures and configuration for FaultMaven tests."""

import asyncio
import itertools
import os
import re
from unittest.mock import Mock, patch

import pytest

# Accumulating state on the observability singletons that #942 un-stubbed. Named
# explicitly rather than reconstructed, and pinned by
# tests/unit/test_harness_stand_ins.py so the list cannot drift into a no-op.
# Configuration set up in __init__ (alert_rules, channel_configs,
# notification_handlers, alert_thresholds) is deliberately NOT reset -- it is
# not per-request residue.
OBSERVABILITY_RESET_FIELDS = {
    "faultmaven.infrastructure.observability.apm_metrics": (
        "metrics_collector",
        (
            "metrics",
            "aggregated_cache",
            "last_aggregation",
            "start_times",
            "dashboard_data",
        ),
    ),
    "faultmaven.infrastructure.observability.alerting": (
        "alert_manager",
        ("active_alerts", "alert_history", "suppressed_rules"),
    ),
    "faultmaven.infrastructure.observability.apm_integration": (
        "apm_integration",
        ("metrics_buffer",),
    ),
}


@pytest.fixture(autouse=True)
def _reset_observability_singletons():
    """Clear per-request residue off the un-stubbed observability singletons.

    `PerformanceMiddleware` writes to `metrics_collector` and calls
    `alert_manager.evaluate_metric` on every request, and both are module-level
    singletons. Before #942 those calls hit a stub and recorded nothing; now
    they accumulate for the whole session, which would make any assertion on
    /metrics/* order-dependent. No test asserts on those endpoints today -- this
    exists so that the first one to do so is not silently coupled to whatever
    ran before it. The APM buffer is the case that already bit: a live app
    flushes it over the network, so one test's metrics reached the network
    guard in another (#2296).

    Costs one dict lookup per test when the modules were never imported.
    """
    yield
    for module_name, (singleton_name, fields) in OBSERVABILITY_RESET_FIELDS.items():
        module = sys.modules.get(module_name)
        if module is None:
            continue
        singleton = getattr(module, singleton_name, None)
        if singleton is None:
            continue
        for field in fields:
            container = getattr(singleton, field, None)
            if hasattr(container, "clear"):
                container.clear()


@pytest.fixture(scope="session")
def _empty_crl_directory(tmp_path_factory):
    """A directory with no ``root.crl``, for every test's root-set start."""
    return str(tmp_path_factory.mktemp("no-root-crl"))


@pytest.fixture(autouse=True)
def _no_inherited_tls_root_set(monkeypatch, _empty_crl_directory):
    """Each test starts with no TLS root variable set, and leaves none (#2692).

    ``apply_root_set`` (every launcher and ``fm-*`` ``main()``) writes the
    variables into ``os.environ``, and ``PGGSSENCMODE`` unless it is set
    (#2788). Cleared before in every letter case (the
    setting binds in any), so an inherited one never refuses a test's launch;
    restored after, so no test leaks a root set. The Postgres root inputs it
    refuses (#2787) are cleared too, and its default ``root.crl`` lookup reads
    an empty directory, so a developer's ``PGSERVICE`` or
    ``~/.postgresql/root.crl`` changes no in-process test.

    Through ``monkeypatch``, the instance the test shares, because its undo runs
    last in, first out: this fixture's records are undone after the test's own.
    Restored by hand, a test that applied the set and then patched an owned
    variable had monkeypatch put the APPLIED value back after this restore, and
    it reached later module fixtures and subprocesses. Each name is set before
    it is deleted: ``delenv`` records nothing for an absent name.
    """
    from faultmaven.config import tls_root_set
    from faultmaven.config.tls_root_set import (
        EXTRA_CA_FILE_SETTING,
        GSSENC_VARIABLE,
        OWNED_VARIABLES,
        PG_ROOT_INPUT_VARIABLES,
    )

    written = (*OWNED_VARIABLES, EXTRA_CA_FILE_SETTING, GSSENC_VARIABLE)
    owned = {name.upper() for name in (*written, *PG_ROOT_INPUT_VARIABLES)}
    for name in owned | {key for key in os.environ if key.upper() in owned}:
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)
    monkeypatch.setattr(
        tls_root_set, "_crl_directories", lambda: [_empty_crl_directory]
    )


@pytest.fixture(autouse=True)
def _close_the_chroma_clients_the_test_opened(request):
    """Close each ChromaDB client the test registered with ``closed_at_teardown``,
    then fail the test if it left one open under its own ``tmp_path``.

    chromadb keeps every local client's System, about ten file descriptors and
    fifty threads, until that client is closed. Unclosed, they piled up to
    1,130 descriptors in a serial run (``tests/chroma_clients.py``). Autouse,
    so it is torn down after the test's own fixtures have finished with the
    client: a ``reset_container`` or ``fresh_container`` shutdown has closed
    the container's clients by then.

    The check reads chromadb's System cache, a private API
    (``chroma_clients.systems_open_under``). It sees only what is opened under
    the test's ``tmp_path``, a relative path resolved against it, by design: a
    client opened under ``tempfile.mkdtemp()`` or ``tmp_path_factory`` passes,
    so the module- and session-scoped fixtures that share one client across
    tests do too.
    """
    yield
    chroma_clients.close_the_clients_opened()
    tmp_path = request.node.funcargs.get("tmp_path")
    if tmp_path is not None:
        left = chroma_clients.systems_open_under(tmp_path)
        assert left == [], (
            f"the test left ChromaDB clients open under its tmp_path: {left}. "
            "Close each (chroma_clients.closed_at_teardown), or shut down the "
            "container that opened it."
        )


@pytest.fixture(scope="session")
def _kb_index_lock_dir(tmp_path_factory):
    return tmp_path_factory.mktemp("kb-index-lock")


_KB_INDEX_LOCK_IDS = itertools.count()


@pytest.fixture(autouse=True)
def _own_kb_index_host_lock(_kb_index_lock_dir, monkeypatch):
    """Every test its own KB indexing host lock file (#2055).

    The slot ``flock``s ``tempfile.gettempdir()``'s lock, which every xdist
    worker, every other pytest run and any local API process on the box share:
    one holding it fails another's encode deterministically. ``index_slot``
    imports neither torch nor sentence_transformers. And its own encode order
    (#2920): the tickets and the host lock's state are the process's, shared by
    every slot. The test leaves the order idle and its tickets released: a
    leak fails here, the test that leaked it, never charging the next.
    """
    from faultmaven.infrastructure import index_slot

    path = _kb_index_lock_dir / f"{next(_KB_INDEX_LOCK_IDS)}.lock"
    monkeypatch.setattr(index_slot, "HOST_LOCK_PATH", str(path))
    tickets: list = []
    monkeypatch.setattr(index_slot.EncodeSlot, "_tickets", tickets)
    monkeypatch.setattr(index_slot.EncodeSlot, "host_lock_available", True)
    monkeypatch.setattr(index_slot.EncodeSlot, "waiting_for_host_lock", False)
    yield
    # Bounded: an order left blocked fails the teardown, not the run.
    index_slot._EXECUTOR.submit(lambda: None).result(timeout=30)
    assert tickets == [], f"the test left {len(tickets)} encode ticket(s) held"


#: The model workers no test spawns for real (#2851): ``REAL_MODEL_WORKERS``.
REAL_MODEL_WORKERS = frozenset(
    {
        "faultmaven.infrastructure.encode_worker",
        "faultmaven.infrastructure.query_worker",
        "faultmaven.infrastructure.token_count_worker",
    }
)


@pytest.fixture(autouse=True)
def _no_real_model_worker(monkeypatch):
    """No test spawns the real encode, query or token-count worker (#2851,
    #2905).

    Either would load BGE-M3, or its tokenizer, from a snapshot present on one
    machine and absent on another. A spawn of either is refused as a worker
    that could not start, so a token count is unavailable as it is without a
    snapshot; a spawn of the encode worker also fails the test, even when the
    code under test swallowed the refusal: a test of a KB encode serves a stub
    in its place (``index_slot._ENCODE_WORKER``) or replaces
    ``index_slot.encode_in_worker``. A query worker's spawn
    (``query_embedder._spawn``) is refused the same way, and fails the test:
    a test of a query serves a stub (``query_embedder._QUERY_WORKER``) or
    replaces ``query_embedder.embed``. The test's query worker is killed after
    it. ``test_model_workers_on_the_real_model`` lifts this, behind the
    snapshot, by restoring ``REAL_RUN`` and ``REAL_SPAWN``.
    """
    from faultmaven.infrastructure import query_embedder, worker_process

    real_run, real_spawn = worker_process.run, query_embedder._spawn
    spawned: list = []

    async def guarded(module, *args, **kwargs):
        if module in REAL_MODEL_WORKERS:
            spawned.append(module)
            raise worker_process.WorkerNotStarted(f"{module} is not spawned in tests")
        return await real_run(module, *args, **kwargs)

    async def guarded_spawn(module, start):
        if module in REAL_MODEL_WORKERS:
            spawned.append(module)
            raise OSError(f"{module} is not spawned in tests")
        return await real_spawn(module, start)

    guarded.REAL_RUN = real_run
    guarded_spawn.REAL_SPAWN = real_spawn
    monkeypatch.setattr(worker_process, "run", guarded)
    monkeypatch.setattr(query_embedder, "_spawn", guarded_spawn)
    yield
    if query_embedder._current is not None:
        query_embedder._current.kill_now()
        query_embedder._current = None
    unstubbed = [m for m in spawned if not m.endswith(".token_count_worker")]
    assert not unstubbed, (
        f"an un-stubbed path spawned the real {unstubbed[0]}: serve a stub in "
        "its place, or replace index_slot.encode_in_worker or "
        "query_embedder.embed"
    )


# Session-level fixture to clear .env variables that may have been loaded before tests started
@pytest.fixture(scope="session", autouse=True)
def clean_test_environment():
    """Clear all .env-related environment variables before ANY tests run.

    This prevents contamination from the .env file when tests run as part of
    a large suite where settings may have been loaded by previous tests or
    during application initialization.

    Addresses: Test failures due to pydantic-settings caching real .env values
    """
    import os

    # Clear all .env variables
    for var in ENV_VARS_TO_CLEAR:
        os.environ.pop(var, None)
    # Pinned, not cleared: unset, the zero-config preset would supply DEBUG
    # (see ``TEST_LOG_LEVEL``, #1944).
    os.environ["LOG_LEVEL"] = TEST_LOG_LEVEL
    # From here on, what a preset writes is undone after the test that ran it
    # (``pytest_runtest_teardown``); what collection wrote is the baseline.
    preset_environment.journal()

    yield

    # Optionally restore after tests (not needed for CI/CD, but helpful for local dev)
    # If restoration is needed, save original values before clearing


@pytest.fixture(autouse=True)
def _llm_role_pairs_are_per_test():
    """Each test gets the ``<ROLE>_PROVIDER`` / ``<ROLE>_MODEL`` variables as
    they stood before it, whatever it wrote to ``os.environ``. A model belongs
    to a role, not to a provider (#3436), so one left behind is sent to the
    next test's provider: the zero-config ``local`` preset writes
    ``CHAT_MODEL=llama2``, and a later ``CHAT_PROVIDER=openai`` sent it."""
    from faultmaven.config.settings import LLM_ROLES

    names = [
        f"{role}_{half}".upper() for role in LLM_ROLES for half in ("provider", "model")
    ]
    before = {name: os.environ.get(name) for name in names}
    yield
    for name, value in before.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


@pytest.fixture(scope="session", autouse=True)
def _tiktoken_cache_for_child_processes(tmp_path_factory):
    """A child process (the document preparation worker, #2622) inherits the
    environment, not ``offline_tiktoken.install``'s patch, and the network
    guard does not reach it. So the encoding is written where tiktoken's own
    cache lookup finds it, hash-checked, and ``TIKTOKEN_CACHE_DIR`` names that
    directory for every child this session starts: none asks the network."""
    directory = tmp_path_factory.mktemp("tiktoken")
    offline_tiktoken.seed_cache(directory)
    previous = os.environ.get("TIKTOKEN_CACHE_DIR")
    os.environ["TIKTOKEN_CACHE_DIR"] = str(directory)
    yield directory
    if previous is None:
        os.environ.pop("TIKTOKEN_CACHE_DIR", None)
    else:
        os.environ["TIKTOKEN_CACHE_DIR"] = previous


# ---------------------------------------------------------------------------
# One booted application per module (fm#1569)
# ---------------------------------------------------------------------------
#
# ``faultmaven.main.app`` is a module-level singleton whose lifespan composes
# the DI container, runs migrations and bootstraps the KB pack. Entering a
# ``TestClient`` context on it pays that once — measured at ~5.5s per entry on
# a developer box — and the suite used to pay it 29 times across the six files
# that boot the real app, because each test opened its own context on the same
# object.
#
# ``booted_app_client`` boots it once per MODULE and lends the started client
# out. Module rather than session on purpose: a file is the boundary these
# tests already tore the app down at, so cross-test state sharing stays inside
# one file, where every sharer can be read at once. Session scope would collapse
# an estimated three more boots out of this set (not measured) and spread a live
# application across ~15,600 unrelated tests to do it.
#
# A test whose SUBJECT is the lifespan (it boots under a patched environment,
# or asserts the boot refuses) keeps its own ``TestClient`` context and declares
# that by taking ``unshared_app_boot``, which stands the shared boot down for
# the duration. Without that declaration the two boots overlap on one
# app object: the second lifespan re-composes ``app.state`` with services bound
# to its own event loop, and its shutdown stops the app's protection middleware
# the first client is still serving through.
#
# Both are enforced at runtime, by object identity, by the ``TestClient`` guard
# below (fm#1628). It counts the lifespans live on ``faultmaven.main.app`` and
# fails a second one at the moment it is entered, and it fails an undeclared
# entry in a borrowing module whether or not the shared boot happens to be live
# at that moment. ``tests/unit/architecture/test_app_boot_is_shared.py`` holds
# the census, which is the boot BUDGET: it fails on an unlisted site, but it
# does not decide whether a site is safe.


def _import_real_app():
    from faultmaven.main import app

    return app


class _RealAppBoot:
    """Lends out at most ONE started ``faultmaven.main.app`` at a time.

    ``app_factory`` exists so the class can be tested against a throwaway
    application with a real lifespan — see
    ``tests/unit/test_shared_app_boot.py``. Nothing in the suite passes it.
    """

    def __init__(self, app_factory=_import_real_app) -> None:
        self._app_factory = app_factory
        self._app = None
        self._client = None
        self._state_snapshot = None

    def client(self):
        """The started client, booting the app on first use."""
        if self._client is None:
            from fastapi.testclient import TestClient

            app = self._app_factory()
            client = TestClient(app)
            # The one entry on the real app allowed from a fixture wider than
            # one test, and in a borrowing module without ``unshared_app_boot``.
            # The guard below exempts it from those two rules by this flag,
            # raised for this one call and never left on the client, and it
            # still counts this lifespan: a second one live fails it too.
            _APP_BOOT_CONTEXT.broker_entering = True
            try:
                client.__enter__()
            finally:
                _APP_BOOT_CONTEXT.broker_entering = False
            self._app = app
            self._client = client
            # Starlette's ``State`` is a dict behind an attribute facade; a
            # shallow copy taken after the lifespan is what "clean" means for
            # every test that borrows this client.
            self._state_snapshot = dict(app.state._state)
        return self._client

    def restore_state(self) -> None:
        """Undo whatever the borrowing test did to ``app.state``.

        Restores keys it replaced, drops keys it added and puts back keys it
        deleted — the three ways a shared app leaks into the next test.
        """
        if self._state_snapshot is None:
            return
        self._app.state._state.clear()
        self._app.state._state.update(self._state_snapshot)

    def release(self) -> None:
        """Shut the shared boot down, if one is live."""
        if self._client is not None:
            client, self._client = self._client, None
            self._app = None
            self._state_snapshot = None
            client.__exit__(None, None, None)


@pytest.fixture(scope="module")
def _real_app_boot():
    boot = _RealAppBoot()
    try:
        yield boot
    finally:
        boot.release()


@pytest.fixture
def booted_app_client(_real_app_boot):
    """A ``TestClient`` over a started ``faultmaven.main.app``, shared per module.

    Use this wherever the test needs *an* application that has completed
    startup. ``app.state`` is restored to its post-boot contents afterwards, so
    a test may mutate it without arranging its own ``finally``.
    """
    client = _real_app_boot.client()
    try:
        yield client
    finally:
        _real_app_boot.restore_state()


@pytest.fixture
def unshared_app_boot(_real_app_boot):
    """Declare that this test boots ``faultmaven.main.app`` itself.

    Stands the module's shared boot down first and leaves it down, so the
    test's own lifespan is the only one live on that app object and the next
    borrower gets a freshly composed one.
    """
    _real_app_boot.release()
    try:
        yield
    finally:
        _real_app_boot.release()


# ---------------------------------------------------------------------------
# The lifespans on the real app, checked where they are entered (fm#1628)
# ---------------------------------------------------------------------------
#
# Two lifespans live on ``faultmaven.main.app`` at once is the failure the
# shared boot is built to prevent. The census used to look for it by matching
# each ``TestClient(...)`` argument's TEXT against the module's aliases for the
# app. Text is not scope: ``real = app`` read as a scratch app and hid a real
# boot, and a local ``app = FastAPI()`` read as the real one.
#
# So the property itself is checked. ``TestClient.__enter__`` and ``__exit__``
# are wrapped once per process. An entry whose application resolves to the one
# object ``faultmaven.main.app`` names, itself or through the ``.app`` of the
# middleware wrapped around it, meets three rules, in this order:
#   (a) scope: none is opened outside a test's function scope. The running test
#       is recorded by a function-scoped fixture, so a fixture scoped wider than
#       one test is set up before it and reads no test. Its lifespan would
#       outlive the test that set it up (a session-scoped one outlives its
#       module), and it cannot take the function-scoped ``unshared_app_boot``.
#   (b) declaration: in a module that borrows the shared boot, only a test that
#       takes ``unshared_app_boot`` opens one. "Borrows" is read off the
#       session's collected items, so the verdict does not depend on whether a
#       shared boot happens to be live when the test runs: test order and xdist
#       distribution cannot change it.
#   (c) live count: none is opened while another is live. That is the overlap
#       itself, so it catches what (a) and (b) let through: a fixture entering
#       before ``unshared_app_boot`` has stood the shared boot down, a re-entry
#       of a lent client, two nested entries in a declared test, a lifespan
#       left open, and a borrow made by ``request.getfixturevalue``.
# (a) and (b) are checked first so that a failure names the rule that applies.
# With (c) first, an undeclared entry beside a live shared boot would be
# reported as an overlap rather than as the missing declaration.
#
# The shared broker is exempt from (a) and (b), never from (c), by a flag it
# raises on the guard's context for the one entry it makes. No name is
# resolved, so an alias, a rebinding, a keyword argument, a manual
# ``__enter__()`` and an ``ExitStack`` all reach the same comparison, and an
# application built in the test never does. ``fastapi.testclient.TestClient``
# is starlette's class, so one wrapper covers both import paths.
#
# Two more rules are checked around each test. At setup, a test takes
# ``booted_app_client`` or ``unshared_app_boot``, never both: one borrows the
# shared boot and the other stands it down, so whether their lifespans overlap
# would depend on fixture order. At teardown, a test fails if a lifespan it
# opened is still live. That puts a leak on the test that made it rather than
# on the next one to enter, and it closes the one route around (a): a fixture
# scoped wider than one test, pulled in by ``request.getfixturevalue``, is set
# up inside the test's scope but outlives it.
#
# The running test is recorded per pytest session. ``_app_boot_session`` clears
# the record when a session starts and restores it when the session ends, so a
# session run in-process inside a test (``pytester.runpytest_inprocess``)
# starts with no test recorded, and its module-scoped fixtures meet (a) like
# any other.

import functools  # noqa: E402 - kept beside the guard that uses it
import textwrap  # noqa: E402

#: What to do about a boot of ``faultmaven.main.app``. The guard below fails
#: with it, and the census appends it to every message that pins a number, so
#: the two cannot drift apart.
APP_BOOT_GUIDANCE = textwrap.dedent("""
    What to do:
      * a test that needs *a* started application takes the
        `booted_app_client` fixture (tests/conftest.py) and opens no
        TestClient context of its own, not even on the client it is lent;
      * a test whose SUBJECT is the lifespan (a boot under a patched
        environment, or one asserted to refuse) keeps its own TestClient
        context AND takes the `unshared_app_boot` fixture, which stands the
        module's shared boot down first, and does not also take
        `booted_app_client`. It opens one lifespan at a time and exits each
        one it opens;
      * a boot of faultmaven.main.app happens inside a test or a
        function-scoped fixture. Only the shared boot is opened from a
        fixture scoped wider than one test;
      * every TestClient context is listed in EXPECTED in
        tests/unit/architecture/test_app_boot_is_shared.py, the boot budget:
        "real" with the reason if it boots faultmaven.main.app, "scratch" if
        it drives an application the test built. That census tells the two
        apart by NAME, so a rebinding (`real = app`) reads "scratch" and a
        local `app = FastAPI()` in a file that imports the real app reads
        "real". List the site as the census reads it and say so in its
        comment: a misread costs a mis-counted budget line, never an overlap,
        because the overlap is checked by identity when the lifespan is
        entered.
    Two lifespans on one app object is the failure this prevents (fm#1569):
    the second re-composes app.state onto its own event loop, and its
    shutdown stops the app's protection middleware the first client is still
    serving through.
    """)

#: How many ``.app`` hops the guard follows from a client's application to the
#: real app inside the middleware wrapped around it. Bounded, so an object
#: whose ``.app`` never ends (a ``Mock``) cannot loop.
_APP_WRAPPER_DEPTH = 8


def _resolves_to(app, target) -> bool:
    """Whether ``app`` is ``target``, or wraps it through ``.app`` attributes."""
    for _hop in range(_APP_WRAPPER_DEPTH + 1):
        if app is target:
            return True
        try:
            app = getattr(app, "app", None)
        except Exception:
            # An ``.app`` that raises (a property needing a context the test
            # never built) is no route to the real app, and it must not crash
            # the entry of a scratch app that happens to carry it.
            return False
        if app is None:
            return False
    return False


def _install_app_boot_guard() -> SimpleNamespace:
    """Wrap ``TestClient.__enter__`` and ``__exit__`` once; return their context.

    Idempotent across copies of this file. It can be imported under more than
    one module name in one process (see ``TEST_DATA_ROOT_ENV``), and a
    second copy adopts the installed guard's context rather than wrapping twice
    or writing to a context no wrapper reads. That is also why the broker's
    exemption is a field of this shared context and not a global of one copy.
    """
    from starlette.testclient import TestClient

    installed = getattr(TestClient.__enter__, "_fm_app_boot_context", None)
    if installed is not None:
        return installed

    context = SimpleNamespace(
        # The running test, recorded by ``_app_boot_guard``.
        test=None,
        borrows=False,
        declares_unshared=False,
        # Raised by ``_RealAppBoot.client`` around its own entry, and consumed
        # by that entry, so it exempts exactly one.
        broker_entering=False,
        # ``(client, opened_by, owner)`` for each lifespan on the real app now
        # live. ``owner`` is the test that opened it, or None for the shared
        # boot, which outlives its borrowers by design.
        live=[],
    )
    enter = TestClient.__enter__
    exit_ = TestClient.__exit__

    def refuse(message: str) -> None:
        pytest.fail(message + "\n" + APP_BOOT_GUIDANCE, pytrace=False)

    @functools.wraps(enter)
    def guarded_enter(self):
        broker, context.broker_entering = context.broker_entering, False
        main = sys.modules.get("faultmaven.main")
        real = getattr(main, "app", None) if main is not None else None
        if real is None or not _resolves_to(self.app, real):
            return enter(self)

        test = context.test
        if not broker:
            # (a) scope
            if test is None:
                during = os.environ.get("PYTEST_CURRENT_TEST")
                refuse(
                    "the lifespan of faultmaven.main.app is entered outside any "
                    "test's function scope"
                    + (f" (during {during})" if during else "")
                    + ": by a fixture scoped wider than one test, or at import. "
                    "Only the shared boot is opened from there; a wider-scoped "
                    "fixture cannot take `unshared_app_boot`, and its lifespan "
                    "would outlive the test that set it up."
                )
            # (b) declaration
            if context.borrows and not context.declares_unshared:
                refuse(
                    f"{test} enters the lifespan of faultmaven.main.app in a "
                    "module that borrows the shared boot (`booted_app_client`), "
                    "without taking `unshared_app_boot`."
                )
        # (c) live count, the broker included
        if broker:
            entrant = "the shared boot" + (f" for {test}" if test else "")
        else:
            entrant = test
        if context.live:
            refuse(
                f"{entrant} enters the lifespan of faultmaven.main.app while "
                "another lifespan on it is live, opened by "
                + "; ".join(opened_by for _client, opened_by, _owner in context.live)
                + ". Exit one lifespan before the next is entered."
            )
        result = enter(self)
        context.live.append((self, entrant, None if broker else test))
        return result

    @functools.wraps(exit_)
    def guarded_exit(self, *exc_info):
        try:
            return exit_(self, *exc_info)
        finally:
            # Identity, not equality, and whether or not the shutdown raised:
            # the lifespan is over either way.
            for index in range(len(context.live) - 1, -1, -1):
                if context.live[index][0] is self:
                    del context.live[index]
                    break

    guarded_enter._fm_app_boot_context = context
    TestClient.__enter__ = guarded_enter
    TestClient.__exit__ = guarded_exit
    return context


_APP_BOOT_CONTEXT = _install_app_boot_guard()

_BORROWING_MODULES = pytest.StashKey[frozenset]()


def _borrowing_modules(session) -> frozenset:
    """Modules with a collected test that takes ``booted_app_client``.

    Computed once per session. ``fixturenames`` is a test's whole fixture
    closure, so a borrow through another fixture counts as well. A borrow by
    ``request.getfixturevalue`` does not, and is left to the live count.
    """
    borrowing = session.stash.get(_BORROWING_MODULES, None)
    if borrowing is None:
        borrowing = frozenset(
            item.module.__name__
            for item in session.items
            if "booted_app_client" in getattr(item, "fixturenames", ())
        )
        session.stash[_BORROWING_MODULES] = borrowing
    return borrowing


@pytest.fixture(scope="session", autouse=True)
def _app_boot_session():
    """Start each pytest session with no test recorded, and end it as it found it.

    A session run in-process inside a test (``pytester.runpytest_inprocess``)
    would otherwise begin with the outer test recorded, and its module-scoped
    fixtures would pass the scope rule as if they ran inside that test. When it
    ends, the outer test is recorded again.
    """
    context = _APP_BOOT_CONTEXT
    saved = (context.test, context.borrows, context.declares_unshared)
    try:
        context.test, context.borrows, context.declares_unshared = None, False, False
        yield
    finally:
        context.test, context.borrows, context.declares_unshared = saved


@pytest.fixture(autouse=True)
def _app_boot_guard(request):
    """Tell the ``TestClient`` guard which test is running.

    An autouse fixture, so it brackets each test: it records the test at setup,
    and at teardown restores the context it replaced.

    Also refuses, at setup, a test that requests both ``booted_app_client``
    and ``unshared_app_boot``. It is autouse, so it is set up before either.
    At teardown, after the test's own function-scoped fixtures, it fails the
    test if a lifespan the test opened is still live.
    """
    if {"booted_app_client", "unshared_app_boot"} <= set(request.fixturenames):
        pytest.fail(
            f"{request.node.nodeid} requests both `booted_app_client` and "
            "`unshared_app_boot`. One borrows the shared boot and the other "
            "stands it down, so whether their lifespans overlap would depend "
            "on fixture order.\n" + APP_BOOT_GUIDANCE,
            pytrace=False,
        )
    module = getattr(request.node, "module", None)
    context = _APP_BOOT_CONTEXT
    saved = (context.test, context.borrows, context.declares_unshared)
    try:
        context.test = request.node.nodeid
        context.borrows = module is not None and (
            module.__name__ in _borrowing_modules(request.session)
        )
        context.declares_unshared = "unshared_app_boot" in request.fixturenames
        yield
        if any(owner == request.node.nodeid for _c, _by, owner in context.live):
            pytest.fail(
                f"{request.node.nodeid} leaves a lifespan on faultmaven.main.app "
                "open when it ends: a TestClient it entered and never exited, or "
                "a fixture scoped wider than one test, pulled in by "
                "`request.getfixturevalue`, whose lifespan outlives the test.\n"
                + APP_BOOT_GUIDANCE,
                pytrace=False,
            )
    finally:
        context.test, context.borrows, context.declares_unshared = saved


# Mock _ctypes module for Python 3.11 compatibility when libffi is not available
# This is needed for protobuf/chromadb imports that depend on ctypes
if "_ctypes" not in sys.modules:
    _mock_ctypes = ModuleType("_ctypes")

    # Create minimal ctypes interface that protobuf expects
    class _MockPointer:
        pass

    class _MockCData:
        pass

    _mock_ctypes.Union = type("Union", (_MockCData,), {})
    _mock_ctypes.Structure = type("Structure", (_MockCData,), {})
    _mock_ctypes.Array = type("Array", (_MockCData,), {})
    _mock_ctypes._Pointer = _MockPointer
    _mock_ctypes._CData = _MockCData
    _mock_ctypes.POINTER = lambda ctype: type(
        f"LP_{getattr(ctype, '__name__', 'unknown')}", (_MockPointer,), {}
    )
    _mock_ctypes.sizeof = lambda obj: 8
    _mock_ctypes.addressof = Mock(return_value=0)
    _mock_ctypes.byref = Mock()
    _mock_ctypes.cast = Mock()
    _mock_ctypes.get_errno = Mock(return_value=0)
    _mock_ctypes.set_errno = Mock()
    _mock_ctypes.ArgumentError = Exception
    _mock_ctypes.RTLD_GLOBAL = 256
    _mock_ctypes.RTLD_LOCAL = 0
    _install_stand_in("_ctypes", _mock_ctypes)

# Mock ctypes module itself
if "ctypes" not in sys.modules:
    _mock_ctypes_module = ModuleType("ctypes")
    # Add all common ctypes that protobuf/numpy expect
    for ctype_name in [
        "c_byte",
        "c_short",
        "c_int",
        "c_long",
        "c_longlong",
        "c_ubyte",
        "c_ushort",
        "c_uint",
        "c_ulong",
        "c_ulonglong",
        "c_float",
        "c_double",
        "c_longdouble",
        "c_char",
        "c_wchar",
        "c_void_p",
        "c_char_p",
        "c_wchar_p",
        "c_size_t",
        "c_bool",
        "c_int8",
        "c_int16",
        "c_int32",
        "c_int64",
        "c_uint8",
        "c_uint16",
        "c_uint32",
        "c_uint64",
    ]:
        setattr(
            _mock_ctypes_module,
            ctype_name,
            type(ctype_name, (), {"__name__": ctype_name}),
        )
    _mock_ctypes_module.Union = Mock()
    _mock_ctypes_module.Structure = Mock()
    _mock_ctypes_module.Array = Mock()
    _mock_ctypes_module.POINTER = Mock()
    _mock_ctypes_module.sizeof = Mock(return_value=8)
    _mock_ctypes_module.addressof = Mock(return_value=0)
    _mock_ctypes_module.byref = Mock()
    _mock_ctypes_module.cast = Mock()
    _mock_ctypes_module.get_errno = Mock(return_value=0)
    _mock_ctypes_module.set_errno = Mock()
    _mock_ctypes_module.ArgumentError = Exception
    _mock_ctypes_module.RTLD_GLOBAL = 256
    _mock_ctypes_module.RTLD_LOCAL = 0
    # Add DLL loading functions that some libraries need
    _mock_ctypes_module.CDLL = Mock()
    _mock_ctypes_module.PyDLL = Mock()
    _mock_ctypes_module.LoadLibrary = Mock()
    _mock_ctypes_module.pythonapi = Mock()
    _install_stand_in("ctypes", _mock_ctypes_module)

# Stub heavy dependencies to avoid import issues in tests
# These stubs prevent importing sklearn, chromadb, pypdf, etc.
# sklearn must have __spec__ attribute for transformers compatibility
import types

if "sklearn" not in sys.modules:
    # The spec here predates #942 -- transformers probes for sklearn and a
    # spec-less stand-in broke it. _install_stand_in generalises that one-off
    # to every stand-in, and upgrades the hand-rolled SimpleNamespace to a real
    # ModuleSpec (find_spec's contract says it returns one).
    _install_stand_in("sklearn", types.ModuleType("sklearn"))
# NOTE: chromadb stub removed - tests need real ChromaDB
# If chromadb is not installed, tests using it will fail as expected
# NOTE: pypdf stub removed with #942. pypdf is a real, installed dependency;
# standing an empty SimpleNamespace in front of it made `from pypdf import
# PdfReader` fail and every PYPDF_AVAILABLE-style probe read False for the
# whole session, so the suite could not be evidence that the PDF path -- or a
# security bump to it -- works.

# Mock _ctypes and ctypes for Python installations missing this built-in module
# This can happen when Python is built without libffi support
# We need to mock both _ctypes and ctypes before any imports try to use them
try:
    import _ctypes
except ImportError:
    # Create a comprehensive mock for _ctypes
    _mock_ctypes = types.ModuleType("_ctypes")
    for attr in [
        "Union",
        "Structure",
        "Array",
        "_Pointer",
        "CFuncPtr",
        "POINTER",
        "c_int",
        "c_void_p",
        "c_char_p",
        "c_long",
        "c_ulong",
        "c_double",
    ]:
        setattr(_mock_ctypes, attr, Mock)
    _install_stand_in("_ctypes", _mock_ctypes)

# Also mock ctypes module itself to prevent import errors
try:
    import ctypes
except (ImportError, AttributeError):
    _mock_ctypes_module = types.ModuleType("ctypes")
    for attr in [
        "Union",
        "Structure",
        "Array",
        "POINTER",
        "c_int",
        "c_void_p",
        "c_char_p",
        "c_long",
        "c_ulong",
        "c_double",
        "CDLL",
        "Structure",
    ]:
        setattr(_mock_ctypes_module, attr, Mock)
    _install_stand_in("ctypes", _mock_ctypes_module)

# NOTE: stubs for faultmaven.core.knowledge.ingestion and faultmaven.tools
# .web_search were removed with #942. Both are fossils of a layout that moved
# -- neither faultmaven/core/knowledge/ nor faultmaven/tools/ exists, and
# nothing in the tree imports either dotted name -- so they stood in for
# nothing.

# Lazy import tools that may require _ctypes (via chromadb/protobuf) or have version issues
# These will be imported only when needed, not at module level
# Catch all exceptions since the import chain can fail at many levels (torch, transformers, langchain, etc.)
try:
    from faultmaven.modules.agent.tools.web_search import WebSearchTool
except Exception as e:
    # If import fails for any reason (ctypes, langchain version, torch, etc.), create mock versions
    # This allows tests to run even if these heavy dependencies have issues
    WebSearchTool = Mock

# from faultmaven.modules.preprocessing.classifier import DataClassifier  # May need heavy deps
# Conditional import for LLMRouter (may import torch/transformers which can have issues)
try:
    from faultmaven.infrastructure.llm.router import LLMRouter
except Exception:
    # If import fails (torch issues, etc.), create a mock
    LLMRouter = Mock
from faultmaven.infrastructure.security.redaction import DataSanitizer

#: Every ``./data`` default the test session moves: (module, owner, attribute,
#: variable). ``owner`` is a settings class whose FIELD default moves, or None
#: for a module attribute read at call time (the one path with no field).
_DATA_DEFAULT_TARGETS = (
    ("faultmaven.config.settings", "DatabaseSettings", "database_url", "DATABASE_URL"),
    (
        "faultmaven.config.settings",
        "DatabaseSettings",
        "chromadb_kb_persist_dir",
        "CHROMADB_KB_PERSIST_DIR",
    ),
    (
        "faultmaven.config.settings",
        "DatabaseSettings",
        "chromadb_evidence_persist_dir",
        "CHROMADB_EVIDENCE_PERSIST_DIR",
    ),
    (
        "faultmaven.config.settings",
        "EvidenceStorageSettings",
        "evidence_storage_root",
        "EVIDENCE_STORAGE_ROOT",
    ),
    (
        "faultmaven.config.settings",
        "ProtectionSettings",
        "pseudonym_key_path",
        "REDACTION_PSEUDONYM_KEY_PATH",
    ),
    (
        "faultmaven.config.settings",
        "SecuritySettings",
        "jwt_secret_file",
        "JWT_SECRET_FILE",
    ),
    ("faultmaven.utils.runbook_id", None, "KNOWLEDGE_ROOT", None),
)


def _data_default_value(root: str, attribute: str, variable):
    if variable is None:  # KNOWLEDGE_ROOT: a Path, like the shipped value
        return Path(root) / "knowledge"
    return data_paths_under(root)[variable]


def _get_data_default(module_name: str, owner, attribute: str):
    module = importlib.import_module(module_name)
    if owner is None:
        return getattr(module, attribute)
    return getattr(module, owner).model_fields[attribute].default


def _set_data_default(module_name: str, owner, attribute: str, value) -> None:
    module = importlib.import_module(module_name)
    if owner is None:
        setattr(module, attribute, value)
        return
    cls = getattr(module, owner)
    field = cls.model_fields[attribute]
    if field.default == value:
        return
    field.default = value
    cls.model_rebuild(force=True)


def _shipped_data_defaults_of_another_copy():
    """The shipped values a copy of this file imported earlier recorded.

    Only the first copy can read them: by the time the second runs, the
    defaults are already this process's paths.
    """
    here = os.path.abspath(__file__)
    for module in list(sys.modules.values()):
        try:
            namespace = vars(module)
        except TypeError:
            continue
        path = namespace.get("__file__")
        if not isinstance(path, str) or os.path.abspath(path) != here:
            continue
        recorded = namespace.get("SHIPPED_DATA_DEFAULTS")
        if recorded:
            return recorded
    return None


#: ``(module, owner, attribute) -> shipped value`` for every target above, as
#: the code under test ships it. Read by ``shipped_data_defaults`` and pinned by
#: ``tests/unit/test_test_data_root.py``.
SHIPPED_DATA_DEFAULTS: dict = {}


def _default_to_the_test_data_root() -> None:
    """Make this process's data root the DEFAULT of every ``./data`` path.

    See the comment on ``TEST_DATA_ROOT_ENV`` above. Idempotent.
    """
    root = os.environ.get(TEST_DATA_ROOT_ENV)
    if not root:
        return
    from faultmaven.config.settings import reset_settings

    recorded = _shipped_data_defaults_of_another_copy()
    if recorded is None:
        recorded = {
            target[:3]: _get_data_default(*target[:3])
            for target in _DATA_DEFAULT_TARGETS
        }
    SHIPPED_DATA_DEFAULTS.update(recorded)
    for module_name, owner, attribute, variable in _DATA_DEFAULT_TARGETS:
        _set_data_default(
            module_name,
            owner,
            attribute,
            _data_default_value(root, attribute, variable),
        )
    reset_settings()


_default_to_the_test_data_root()


def _default_to_the_test_presidio_port() -> None:
    """Make this process's Presidio port the DEFAULT of both URL fields.

    The variables alone do not survive a test that empties or pins the
    environment (``patch.dict(os.environ, ..., clear=True)``): its next settings
    object falls back to the shipped names, which the guard refuses to resolve.
    So, as for the data root and through the same ``_set_data_default``, the
    port is the fields' default too. Not with the guard off: then the caller's
    URLs, or the shipped ones, stand (see ``PRESIDIO_URL_FIELDS``).
    """
    if network_guard.GUARD is None:
        return
    from faultmaven.config.settings import reset_settings

    for variable, attribute in PRESIDIO_URL_FIELDS.items():
        _set_data_default(
            "faultmaven.config.settings",
            "ProtectionSettings",
            attribute,
            os.environ[variable],
        )
    reset_settings()


_default_to_the_test_presidio_port()


# ---------------------------------------------------------------------------
# Logging is set deliberately, once per test process (#1944)
# ---------------------------------------------------------------------------
#
# The faultmaven logging singleton sets the ROOT logger's level the first time
# anything asks for a logger, from ``LOG_LEVEL``. Under pytest nothing sets
# ``LOG_LEVEL``, so with no Redis or LLM key configured the zero-config
# ``local`` preset supplied DEBUG — and whichever test first built a logger
# (``DataSanitizer()`` is one) lowered the root to DEBUG for the rest of its
# process. Measured: the turn-commit benchmark after the sanitizer tests emitted
# 87,546 aiosqlite DEBUG records and its p50 went from ~70 ms to 224 ms, under
# the Standalone env. Test Cloud's suite declined the preset (then with
# ``REDIS_HOST``; ``CONFIG_PRESET=none`` since #2243), so it ran at INFO: the
# same sequence measured 72 ms, which reproduces the 3.07x Standalone/Cloud gap
# in TURN_COMMIT's p50 (``budgets.py``).
#
# So the level is pinned to the settings default, INFO, in both profiles, and
# the singleton is configured here, at conftest import, before anything else
# in the process can ask for a logger. ``LOG_LEVEL`` stays pinned for the
# session (``clean_test_environment`` re-asserts it), so a rebuilt singleton
# lands on the same level. The settings object built to read it is dropped
# again, as ``_default_to_the_test_data_root`` does, so no test inherits one
# built before the session's environment was cleaned.
#
# ``pytest_runtest_protocol`` below then puts the root logger's level and
# handlers, structlog's configuration and the singleton back after every test
# (its docstring says what that does not undo). A test that wants DEBUG
# records asks for them (``caplog.set_level``) or sets the level itself;
# either way it does not change the level the next test runs at.
# ``tests/unit/test_test_logging_is_set_once.py`` pins all three, in a child run.
TEST_LOG_LEVEL = "INFO"


def _configure_test_logging() -> None:
    from faultmaven.config.settings import reset_settings
    from faultmaven.infrastructure.logging.config import get_logger

    os.environ["LOG_LEVEL"] = TEST_LOG_LEVEL
    get_logger(__name__)
    reset_settings()


_configure_test_logging()


# ---------------------------------------------------------------------------
# No test probes, or starts, a local model server
# ---------------------------------------------------------------------------
#
# Under the zero-config ``local`` preset (no provider key, no Redis) the
# lifespan's startup runs ``check_and_start_local_llm_service``: it probes
# ``localhost:8080`` for a llama.cpp server and, finding none, runs
# ``scripts/local_llm_service.sh`` to start one. Every test that boots the app
# did that -- the shared boot, a rebuilt app (``_app_rebuild``), a lifespan
# entered directly -- so the probe reached whatever listened on 8080 and the
# script could start a model server. The network guard refuses the probe; this
# makes it not happen, at the one function every boot calls. ``False`` is the
# answer the same code gives a box with no such service ("failed to start", a
# warning), so a boot takes the path it takes there. No test exercises the
# function: the stand-in keeps the real signature
# (``tests/unit/test_network_guard.py`` pins that) and the real function stays
# on ``__real__``. After ``_configure_test_logging`` because importing the
# module creates a logger.


def _stand_in_for_the_local_llm_service_check() -> None:
    from faultmaven.infrastructure.llm import local_llm_manager

    real = local_llm_manager.check_and_start_local_llm_service
    if hasattr(real, "__real__"):
        return  # the other copy of this file already did

    async def check_and_start_local_llm_service(
        provider_name: str, base_url: str, model_name: str
    ) -> bool:
        return False

    check_and_start_local_llm_service.__real__ = real
    local_llm_manager.check_and_start_local_llm_service = (
        check_and_start_local_llm_service
    )


_stand_in_for_the_local_llm_service_check()


#: Lanes that run only when the ``-m`` expression names them (#2288). This
#: used to be ``-m "not real_llm"`` in pytest.ini's ``addopts``, but pytest
#: keeps only the last ``-m`` it is given, so any ``-m`` on the command line
#: replaced it, and one the live-model tests satisfy selected them
#: (``pytest -m "not cloud"``, ``scripts/tests.py --ci-full`` and ``--ci-nightly``).
OPT_IN_MARKERS = ("real_llm",)


def markers_named_by(markexpr: str) -> set:
    """The marker names a ``-m`` expression mentions, by pytest's own lexer.

    So ``real_llm-x`` names ``real_llm-x``, and ``skipif(reason="real_llm")``
    names ``skipif`` and ``reason``: the quoted value is a string, not a name.
    An expression the lexer refuses names nothing; pytest refuses it too, with
    its own message. (The lexer raises ``SyntaxError`` from pytest 9 and its
    own ``ParseError`` before.)
    """
    from _pytest.mark.expression import Scanner, TokenType

    try:
        tokens = list(Scanner(markexpr).lex(markexpr))
    except Exception:
        return set()
    return {token.value for token in tokens if token.type is TokenType.IDENT}


def pytest_collection_modifyitems(config, items):
    """Deselect the opt-in lanes the ``-m`` expression does not name."""
    named = markers_named_by(config.option.markexpr or "")
    lanes = [marker for marker in OPT_IN_MARKERS if marker not in named]
    if not lanes:
        return
    kept, deselected = [], []
    for item in items:
        opted_in = any(item.get_closest_marker(lane) for lane in lanes)
        (deselected if opted_in else kept).append(item)
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = kept


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    """Give each test the logging state as the session configured it.

    Three pieces of process-global state are put back after every test:

    * the root logger's level and handlers (#1944);
    * structlog's configuration: the five values ``structlog.get_config()``
      returns, handed back to ``structlog.configure`` with the processors LIST
      object kept as it was (a copy would break ``capture_logs`` for loggers
      cached earlier). ``structlog.reset_defaults()`` in a test's teardown
      clears it (#1972): the loggers the app bound at import (the
      middleware's ``logger``) then write to structlog's default
      ``PrintLogger`` on stdout, not through stdlib logging, so a later
      test's ``caplog`` sees nothing;
    * the faultmaven singleton (``logging.config._logger_config``), because
      ``get_logger`` rebuilds the configuration only while it is ``None``: a
      live singleton over a reset structlog is never rebuilt, and a ``None``
      one is rebuilt from settings read afresh, not as the session set it.

    It does not undo a logger proxy that a test first used while its OWN
    ``structlog.configure(..., cache_logger_on_first_use=True)`` was active
    (that proxy stays bound to that configuration), nor an in-place mutation
    of the processors list. No test does either today: every test-installed
    configuration comes from ``FaultMavenLogger``, whose structlog-side chain
    does not depend on the configuration, and ``capture_logs`` restores its
    own list.

    A hook rather than an autouse fixture: pytest installs a fresh capture
    handler on the root for each of setup, call and teardown, so a fixture's
    snapshot (taken in setup) restored in teardown would put setup's handler
    back and leave it there. Around the whole protocol, the root holds only
    the session's handlers. A wider-scoped fixture is set up inside its first
    test's protocol, so a root change it made would last that test only; no
    fixture makes one today.
    """
    import logging

    import structlog

    from faultmaven.infrastructure.logging import config as logging_config

    undeclared_label_values.current_test = item.nodeid
    log_guard.start()
    root = logging.getLogger()
    level, handlers = root.level, list(root.handlers)
    structlog_config = structlog.get_config()
    singleton = logging_config._logger_config
    try:
        return (yield)
    finally:
        for handler in list(root.handlers):
            if handler not in handlers:
                root.removeHandler(handler)
        for handler in handlers:
            if handler not in root.handlers:
                root.addHandler(handler)
        root.setLevel(level)
        structlog.configure(**structlog_config)
        logging_config._logger_config = singleton


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """Undo what a preset wrote to ``os.environ`` during the test, its setup
    included, after every fixture's teardown (``tests/preset_environment.py``).
    A hook, not a fixture: a fixture of any scope can build the settings, and
    one set up partway through a narrower scope would be inside any snapshot a
    fixture took, so restoring that snapshot would also undo what such a
    fixture set on purpose."""
    try:
        return (yield)
    finally:
        preset_environment.undo()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Fail the phase that made a connection or a lookup the network guard refused.

    The guard raises ``NetworkAccessBlocked`` (``NameResolutionBlocked`` for a
    lookup) at the call site, but code that treats "server unreachable" as a
    fallback catches it and the test passes, which is how a test reached a
    live model server twice and stayed green. So each refusal is also
    recorded, and the report of the phase in which it happened is turned into
    a failure that names the host (and the port, for a connection). A phase
    that had already failed keeps its own failure and gains a section listing
    the refusals. A skipped or xfailed phase fails too: a test that swallows a
    refusal and then skips, or that is marked xfail, reached for the server all
    the same.
    """
    outcome = yield
    refused = network_guard.drain_refusals()
    if not refused:
        return
    report = outcome.get_result()
    listing = "\n".join(refused)
    report.sections.append(("network guard", listing))
    if report.outcome != "failed":
        if hasattr(report, "wasxfail"):
            del report.wasxfail
        report.outcome = "failed"
        report.longrepr = (
            f"the network guard refused {len(refused)} connection(s) or name "
            f"lookup(s) during {call.when} of {item.nodeid}, so the test reached "
            "for a server it does not own (tests/network_guard.py):\n" + listing
        )


@pytest.fixture
def shipped_data_defaults(monkeypatch, tmp_path):
    """The shipped cwd-relative ``./data`` defaults, in a cwd of the test's own.

    For a test that exercises the layout production ships: a relative default
    resolved against the working directory (``knowledge_root()`` is relative
    on purpose). Changes into ``tmp_path`` first, so the shipped defaults land
    there and never in the checkout, which is what this session's data root
    exists to prevent (#1772); a test may still ``chdir`` elsewhere. Unsets the
    variables too, in every letter case, so the defaults are what settings
    resolve, and restores this process's paths afterwards.
    """
    from faultmaven.config.settings import reset_settings
    from tests.utils import delenv_every_spelling

    monkeypatch.chdir(tmp_path)
    root = os.environ[TEST_DATA_ROOT_ENV]
    delenv_every_spelling(
        monkeypatch,
        *(target[3] for target in _DATA_DEFAULT_TARGETS if target[3] is not None),
    )
    for target, shipped in SHIPPED_DATA_DEFAULTS.items():
        _set_data_default(*target, shipped)
    reset_settings()
    yield
    for module_name, owner, attribute, variable in _DATA_DEFAULT_TARGETS:
        _set_data_default(
            module_name,
            owner,
            attribute,
            _data_default_value(root, attribute, variable),
        )
    reset_settings()


# SessionManager has been replaced by SessionService
# from faultmaven.session_management import SessionManager


@pytest.fixture(scope="function")
async def reset_container(monkeypatch):
    """A fresh DI container for the test, shut down after it.

    The container and the settings are reset before and after, so it composes
    from this test's environment, with ``SKIP_SERVICE_CHECKS=true``: set with
    ``monkeypatch``, so the next test's environment is its own again (#2283),
    and read through fresh settings, so it takes effect whatever was cached.
    A test that initializes the container owns what that opened: every hold it
    took ends with it, and the shutdown that follows closes what the
    composition owns (a real Redis client on the loop the test ran on). The
    reset before the test refuses while an earlier one left anything owned.
    """
    # Import here to avoid circular dependencies
    from faultmaven.config.settings import reset_settings
    from faultmaven.container import container

    monkeypatch.setenv("SKIP_SERVICE_CHECKS", "true")
    reset_settings()
    container.reset()

    yield container

    await container.release_every_hold()
    reset_settings()


@pytest.fixture
def private_base_container():
    """A ``BaseDIContainer`` of the test's own; the process singleton restored after.

    ``BaseDIContainer.__new__`` stores the singleton on whichever class it was
    called through, and ``DIContainer`` inherits that attribute until it sets
    its own. So ``BaseDIContainer()`` called before anything in the process
    has called ``DIContainer()`` makes the BASE instance the one every later
    ``DIContainer()`` -- and the ``container`` proxy -- hands out: a sync,
    MagicMock-composed container where the real one is expected. The next
    ``await container.initialize()`` then fails with ``object NoneType can't
    be used in 'await' expression``, or on the ``allow_degraded`` keyword the
    base does not take (#1636). A serial run never showed it because an app
    boot earlier in the run had already made a ``DIContainer``; an xdist worker
    need not have.

    Production never constructs ``BaseDIContainer`` directly, so the fix is
    that a test which does gets a private one and puts back what was there.
    """
    from faultmaven.container.base import BaseDIContainer

    saved = BaseDIContainer.__dict__.get("_instance")
    BaseDIContainer._instance = None
    try:
        yield BaseDIContainer()
    finally:
        BaseDIContainer._instance = saved


# Case persistence fixtures
# =============================================================================
# Personal-tenant retirement — shared fixtures (#1045 D8 R8)
# =============================================================================
#
# Four modules exercise this feature (the CLI's, the login path's, the WorkOS
# adapter's and the PostgreSQL one), and three of them had grown their own copy
# of the same tenant-context reset and their own recording double. One copy
# each, here, because a double that drifts between modules stops being evidence
# about the same thing.


@pytest.fixture
def restore_tenant_context():
    """Keep a bound enterprise from leaking into the next test.

    Deliberately NOT autouse at this scope: it resets a process-wide contextvar,
    and the modules that need it say so with ``pytestmark = pytest.mark
    .usefixtures("restore_tenant_context")`` rather than every test in the suite
    paying for a reset it never asked for.
    """
    from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
    from faultmaven.config.tenant_context import (
        set_current_billing_organization_id,
        set_current_enterprise_id,
    )

    yield
    set_current_enterprise_id(STANDALONE_ENTERPRISE_ID)
    set_current_billing_organization_id(None)


class RecordingIdP:
    """The IdP teardown port, recording every call and its order.

    A hand-written double is right here because what the SDK signatures must be
    is pinned against the real classes with ``autospec`` in
    ``tests/unit/modules/auth/test_sso_personal_org_provider.py``. What the other
    modules need from the port is whether it was called, with which id, and when.

    ``present`` is the set of provider organization ids that still exist. A
    delete removes one — so a second delete of the same id reports it absent,
    exactly as WorkOS would, and a delete of an id that was never present cannot
    masquerade as success.
    """

    def __init__(self, present=(), *, error: Exception | None = None):
        from faultmaven.modules.auth.contracts import RetiredIdPOrganization

        self._result = RetiredIdPOrganization
        self.present = set(present)
        self.error = error
        self.calls: list[str] = []

    def retire_personal_organization(self, *, provider_org_id: str):
        self.calls.append(provider_org_id)
        if self.error is not None:
            raise self.error
        if provider_org_id not in self.present:
            return self._result(
                organization_absent=True,
                memberships_deleted=0,
                organization_deleted=False,
            )
        self.present.discard(provider_org_id)
        return self._result(
            organization_absent=False, memberships_deleted=1, organization_deleted=True
        )


class RecordingRevoker:
    """The auth service, for the one method a retirement uses."""

    def __init__(self, error: Exception | None = None):
        self.revoked: list[str] = []
        self.error = error

    async def revoke_user_tokens(self, user_id: str):
        if self.error is not None:
            raise self.error
        self.revoked.append(user_id)
        from datetime import UTC, datetime

        return datetime.now(UTC)


@pytest.fixture
async def anchor_db(monkeypatch):
    """A real ``enterprises`` table behind ``account_anchor``'s reads.

    The login's org-less verdict and its one anchor-mover both read typed
    columns — ``enterprises.deleted_at`` and
    ``sso_personal_enterprises.retirement_state`` — so a unit test that wants to
    exercise them needs those rows to exist. Real SQLite built from the ORM
    metadata, with only the session factory patched, so the reads under test are
    the production ones rather than a stand-in that could disagree with them.

    Yields a seeder: ``seed(enterprise_id, retired=..., policy=...)``.

    An ``async`` fixture so its teardown disposes the engine on the loop the
    test used: an undisposed engine's pooled aiosqlite connection is collected
    unclosed later, and its worker thread then reports to a closed loop.
    """
    from contextlib import asynccontextmanager

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from faultmaven.infrastructure.persistence.models import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    created = {"done": False}

    @asynccontextmanager
    async def _session(database_url=None):
        if not created["done"]:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            created["done"] = True
        session = sessions()
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

    monkeypatch.setattr(
        "faultmaven.infrastructure.persistence.account_anchor.get_db_session", _session
    )

    async def seed(enterprise_id, *, retired=False, policy=None, name="Personal"):
        async with _session() as session:
            await session.execute(
                text(
                    "INSERT INTO enterprises "
                    "(enterprise_id, name, slug, deleted_at) "
                    "VALUES (:e, :n, :s, :d)"
                ),
                {
                    "e": enterprise_id,
                    "n": name,
                    "s": f"slug-{enterprise_id[:8]}",
                    "d": "2026-09-04 00:00:00" if retired else None,
                },
            )
            if policy is not None:
                # The retirement state lives on the SUBJECT row (ADR-017 D9), so
                # a retired personal tenant needs one — an enterprise on its own
                # cannot express "somebody's personal tenant was retired".
                await session.execute(
                    text(
                        "INSERT INTO sso_personal_enterprises "
                        "(subject, provider, enterprise_id, provider_org_id, "
                        " membership_confirmed, retired_at, retirement_state) "
                        "VALUES (:s, 'workos', :e, :p, 1, :d, :st)"
                    ),
                    {
                        "s": f"subject-{enterprise_id[:8]}",
                        "e": enterprise_id,
                        "p": f"org_{enterprise_id[:8]}",
                        "d": "2026-09-04 00:00:00" if retired else None,
                        "st": policy,
                    },
                )

    yield seed
    await engine.dispose()


# --------------------------------------------------- wall-clock calibration

from tests.wallclock import (  # noqa: E402 - see the module's layout above
    absolute_mode,
    describe_calibration,
    measured_calibration,
    scale_was_used,
)


def pytest_terminal_summary(terminalreporter, exitstatus, config) -> None:
    """Put the calibration in the job log, not only in a passing test's stdout.

    ``benchmark_output.txt`` is what the benchmark workflow tees,
    summarises and comments on a pull request, and pytest does not show a
    passing test's stdout there. Without this line a red run gives a reader
    no way to tell a slow runner from a real regression without downloading
    a 90-day artifact — which is the habit #908 is about breaking. It is
    registered HERE rather than in ``tests/benchmarks/conftest.py`` because
    ``tests/performance/`` asserts calibrated budgets too (#1557), and the
    nightly runs it alone (``pytest tests/performance/``), where this
    conftest is the only one guaranteed loaded; per pull request it runs in
    benchmarks.yml's ``pytest tests/ -m performance`` step (#2090).
    Registering it in two conftests would print the line twice on a full run.

    ``scale_was_used()`` gates the whole thing, so a run that asserts no
    budget — including the ordinary CI invocation's collect-and-deselect of
    ``tests/benchmarks/`` — pays nothing, and nothing is measured. Where a
    budget WAS asserted, absolute mode takes the measurement here even
    though it will not apply it: the nightly job is the one run that
    asserts raw wall-clock, so it is the one that most needs a number to
    read a red against. ~0.8 s on a nightly.
    """
    if not scale_was_used():
        return
    if absolute_mode():
        measured_calibration()  # report only; the scale stays pinned at 1.0
    terminalreporter.write_sep("-", "benchmark calibration")
    terminalreporter.write_line(describe_calibration())


# ------------------------------------------------- the run is warning-free


#: Where a warning raised by an installed package most often comes from: a
#: virtualenv that drifted off the lockfile, which CI never sees.
_THIRD_PARTY_MARKERS = ("site-packages", "dist-packages")

# Warnings that surface at garbage collection or from a thread: where they are
# reported says which code was running then, not which code left the object
# behind, so one reported from an installed package says nothing about the
# package's version.
_REPORTED_WHERE_COLLECTED = (
    "ResourceWarning",
    "PytestUnraisableExceptionWarning",
    "PytestUnhandledThreadExceptionWarning",
)


def _warning_category(report) -> str:
    """The category name ``warnings.formatwarning`` wrote into the report.

    ``path:lineno: Category: message`` on the first line; the report carries
    the text, not the class, so it survives the trip from an xdist worker.
    """
    first_line = report.message.split("\n", 1)[0]
    match = re.search(r":\d+: (\w+): ", first_line)
    return match.group(1) if match else ""


def _a_dependency_warned(warnings_seen) -> bool:
    """Whether an installed package raised a warning that its version decides."""
    return any(
        any(
            marker in str(report.fslocation[0] if report.fslocation else "")
            for marker in _THIRD_PARTY_MARKERS
        )
        and _warning_category(report) not in _REPORTED_WHERE_COLLECTED
        for report in warnings_seen
    )


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_sessionfinish(session, exitstatus):
    """Fail the run when its warnings summary is not empty.

    ``pytest.ini`` raises what it can at the test that caused it. The rest —
    a ``ResourceWarning`` or a thread's unhandled exception — surfaces at
    garbage collection, inside whichever test is running then, so failing
    that test would blame the wrong one. The run fails instead, and every
    test keeps its own outcome: only the exit status changes.

    The outermost wrapper, so it runs after the terminal reporter has printed
    the summary and holds every warning, including those xdist relayed from
    its workers to the controller. The controller decides; a worker's status
    is not the run's.
    """
    result = yield
    if hasattr(session.config, "workerinput"):
        return result
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    warnings_seen = reporter.stats.get("warnings", []) if reporter else []
    if not warnings_seen:
        return result
    if reporter is not None and reporter.hasopt("w"):
        where = "see the warnings summary above."
    else:
        where = (
            "--disable-warnings hid the warnings summary; run again without it "
            "to list them."
        )
    line = (
        f"FAILED: the run raised {len(warnings_seen)} warning(s); {where} The "
        "suite is warning-free (docs/development/testing/standards.md): fix "
        "each where it arises."
    )
    if _a_dependency_warned(warnings_seen):
        line += (
            " Some come from installed packages: if this virtualenv is off the "
            "lockfile, ./scripts/sync-venv.sh test (Test Standalone) or "
            "./scripts/sync-venv.sh cloud (Test Cloud) rebuilds it to what that "
            "job installs."
        )
    if reporter is not None:
        reporter.write_line(line, red=True, bold=True)
    if session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    return result


@pytest.fixture(autouse=True)
def _narration_tokens_fail(monkeypatch):
    """A decision token left unrendered when the turn is recorded fails the
    test (#2636); production logs and strips it
    (``turn_application.record_turn``)."""
    monkeypatch.setattr(
        "faultmaven.core.investigation.narration.codes.TOKENS_FAIL", True
    )


@pytest.fixture(autouse=True)
def _undeclared_label_values_fail(request):
    """A ``.labels()`` value outside its declared set fails the test that
    passed it, swallowed or not (#2749); production records ``other``."""
    yield
    undeclared = undeclared_label_values.take(request.node.nodeid)
    if undeclared:
        pytest.fail("undeclared metric label values:\n" + "\n".join(undeclared))


@pytest.fixture(autouse=True)
def _logged_client_values_fail():
    """A line holding a value the test sent in fails the test (#3635, #3626)."""
    yield
    if found := log_guard.take():
        pytest.fail("a log line holds what the test sent:\n" + "\n".join(found))


@pytest.fixture
def metrics_in_production_mode(monkeypatch):
    """The metrics shim as production runs it: a value outside its set is
    recorded as ``other`` and logged, so nothing is raised or recorded."""
    from faultmaven.infrastructure.shims import metrics

    monkeypatch.setattr(metrics, "undeclared_value_recorder", None)
    monkeypatch.setattr(metrics, "_LOGGED", set())
