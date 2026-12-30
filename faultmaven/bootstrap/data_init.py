"""Data Directory and Database Initialization (Bootstrap).

Handles first-run initialization tasks:
1. Create data directories (data/chroma-kb, data/chroma-evidence, data/evidence,
   and data/knowledge/, the standalone import directory ``POST /knowledge/scan``
   reads)
2. Run Alembic migrations to ensure schema is up-to-date, then refuse a
   database missing a table or column the models declare (#1514)

The default local admin user is not created here: ``bootstrap/startup.py`` calls
:func:`ensure_default_admin_exists` on every startup (skipped under
multi-tenancy), after the default enterprise exists.

This runs at application startup to ensure a smooth out-of-the-box experience
for local deployments without requiring manual setup steps.

It places no runbooks anywhere. The built-in runbooks are ingested from the KB
pack (``KB_PACK_DIR``, default ``resources/knowledge/pack``) by
``faultmaven/bootstrap/kb_init.py``; nothing at startup reads ``data/knowledge/``.

Design Notes:
    - Idempotent: Safe to call multiple times
    - Silent on subsequent runs (only logs on first-time setup)
    - Does not modify existing data
    - Every data directory is resolved from the setting its consumer reads,
      falling back to the project root only where no setting was configured
      (see ``resolve_data_dir``). A second, project-root-derived spelling of a
      configured path does not merely miss the store — it CREATES an empty one
      beside it, which is what made ``fm-reset-kb`` wipe a decoy and report
      success (fm#936).
"""

import asyncio
import logging
import os
from pathlib import Path
from typing import Any, Optional

from faultmaven.config.constants import LOCAL_EMAIL_DOMAIN
from faultmaven.config.tenant_context import get_current_enterprise_id
from faultmaven.infrastructure.concurrency.bounded import wait_within
from faultmaven.modules.auth.contracts import PLATFORM_ADMIN_ROLE_SET
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

# Default admin credentials for local development
DEFAULT_ADMIN_USERNAME = "admin"
DEFAULT_ADMIN_EMAIL = f"admin@{LOCAL_EMAIL_DOMAIN}"
DEFAULT_ADMIN_DISPLAY_NAME = "Local Admin"


def get_project_root() -> Path:
    """Get the project root directory.

    Determines project root using multiple strategies for deployment flexibility:
    1. PROJECT_ROOT environment variable (Docker/custom deployments)
    2. Current working directory if it contains alembic.ini or pyproject.toml
       (deployed apps — the image's WORKDIR holds both)
    3. Relative to this file (development mode)

    Returns:
        Path to project root directory
    """
    # 1. Environment variable override
    env_root = os.environ.get("PROJECT_ROOT")
    if env_root:
        return Path(env_root)

    # 2. Current working directory (if it looks like project root)
    cwd = Path.cwd()
    if (cwd / "alembic.ini").exists() or (cwd / "pyproject.toml").exists():
        return cwd

    # 3. Relative to this file (faultmaven/bootstrap/data_init.py -> project root)
    return Path(__file__).parent.parent.parent


class SchemaBehindModelsError(RuntimeError):
    """The database lacks a table or column the models declare."""


class UnusableDataDirError(ValueError):
    """A data-directory knob is set to something no consumer can open.

    Raised rather than substituted, because substituting is how fm#936 works.
    A blank ``CHROMADB_KB_PERSIST_DIR=`` is the reachable case: pydantic-settings
    runs with ``env_ignore_empty`` off, so an unpopulated ConfigMap key or a
    trailing ``=`` in a .env arrives as a SET field holding ``""``. The
    consumers do not fall back either — ``getattr(db, "chromadb_kb_persist_dir",
    "./data/chroma-kb")`` returns ``""``, because the attribute exists, and
    ``create_persistent_client("")`` dies in ``os.makedirs("")`` with
    ``FileNotFoundError`` (measured). A resolver that quietly answered
    ``./data/chroma-kb`` there would have the bootstrap create a tree the
    container cannot open, log that the default is in effect, and hand
    ``fm-reset-kb`` a decoy — the exact shape of the bug, rebuilt inside its
    own fix.

    Callers decide what to do with it: startup logs and skips that one
    directory (the deployment is broken, but it is not this function's job to
    kill the process), and a destructive command refuses.
    """


def _absolute(path: Path) -> Path:
    """The cwd-anchored absolute form of ``path``, symlinks left alone.

    Anchoring is the point: a relative configured value means "relative to this
    process's working directory", and that is only useful to a human — or to a
    log line an operator compares against the server's — once it is spelled
    out. ``fm-reset-kb`` printing ``data/chroma-kb`` tells nobody which tree it
    is about to delete.

    ``.absolute()``, never ``.resolve()``: resolving would follow symlinks, and
    the identity that matters here is the path a caller was configured with and
    will operate on. A symlinked persist directory must still read back as the
    link (``shutil.rmtree`` refuses symlinks, and the operator needs to see the
    name they configured, not its target).
    """
    return path if path.is_absolute() else Path.cwd() / path


def resolve_data_dir(section: Any, field: str) -> Path:
    """Resolve a data directory EXACTLY as its consumer resolves it.

    Every one of these directories has a live settings knob, and every consumer
    hands that knob's raw string straight to the filesystem —
    ``create_persistent_client`` does ``os.makedirs(path)``,
    ``FilesystemStorageBackend`` takes ``storage_root`` as given. So a relative
    value is relative to the **process's working directory** there, and must be
    read the same way here.

    Deriving the same directory a second way — anchoring it on
    ``get_project_root()`` — is correct only while the two happen to coincide,
    and when they stop coinciding nothing says so: the bootstrap creates an
    EMPTY directory at the project root that no server ever writes to, and that
    empty directory then reads as "the store is here" to anything that looks
    (fm#936). ``fm-reset-kb`` looked, wiped the decoy, printed "Removed …" and
    exited 0 while the real store kept its vectors and the SQL rows were gone.

    There is therefore **no project-root fallback**, not even for the unset
    case: the unset case is `./data/chroma-kb`, which the consumer reads
    cwd-relative like any other value, and a fallback would reintroduce the
    second spelling for exactly the configuration nobody overrides. In every
    shipped configuration the two agree anyway — the image's ``WORKDIR`` is
    ``/app`` and the dev scripts ``cd`` to the checkout, and the ``PROJECT_ROOT``
    environment variable is set by none of them — so this changes nothing that
    ships and closes the case where they diverge.

    ``get_project_root()`` keeps its job: locating **repo-layout artifacts**
    (``alembic.ini``, the bundled KB pack), which really do live at a fixed
    place in the tree. It is not a source of truth for runtime data paths.

    Args:
        section: The settings sub-model holding the field (``settings.database``,
            ``settings.evidence_storage``). A real settings object, not a mock —
            this reads the field's declared default off the model class.
        field: The field name on that sub-model.
    """
    configured = str(getattr(section, field) or "")
    if configured.strip():
        # Stripped only to decide EMPTINESS — the value itself is passed
        # through unstripped, because the consumer does not strip it either.
        # ``CHROMADB_KB_PERSIST_DIR=" /data/kb "`` names a directory whose
        # components carry spaces, and a caller that tidied it would resolve a
        # different tree from the one the server opens: this bug, one layer in.
        return _absolute(Path(configured))

    # BLANK, not absent, and therefore NOT the default either — see
    # UnusableDataDirError. ``Path("")`` is ``Path(".")``, the working
    # directory, which is what ``fm-reset-kb`` would then ``rmtree``.
    # Whitespace-only is the same thing wearing a hat.
    # Named as the ENVIRONMENT VARIABLE, not the pydantic field. These models
    # carry an empty ``env_prefix``, so the variable is the field name upper-
    # cased — and ``chromadb_kb_persist_dir is set but empty`` sends an
    # operator looking for something they never typed.
    raise UnusableDataDirError(
        f"{field.upper()} is set but empty. An empty path resolves to the "
        "working directory, not to a store, and the consumers do not fall back "
        "to the documented default either (they read the attribute, which "
        "exists and is blank). Unset the variable to get the default, or give "
        "it a path."
    )


def resolve_kb_chroma_dir(settings: Any) -> Path:
    """The local ChromaDB KB tree the server opens (``CHROMADB_KB_PERSIST_DIR``).

    The single spelling shared by the startup bootstrap and ``fm-reset-kb``.
    Says nothing about whether a local tree is the store at all — under an
    external ChromaDB it is not; ask
    :func:`~faultmaven.config.deployment_coherence.is_external_chroma_configured`
    first.
    """
    return resolve_data_dir(settings.database, "chromadb_kb_persist_dir")


def resolve_evidence_chroma_dir(settings: Any) -> Path:
    """The local ChromaDB evidence tree the server opens (``CHROMADB_EVIDENCE_PERSIST_DIR``)."""
    return resolve_data_dir(settings.database, "chromadb_evidence_persist_dir")


def resolve_evidence_storage_dir(settings: Any) -> Path:
    """The evidence-file tree the storage factory opens (``EVIDENCE_STORAGE_ROOT``)."""
    return resolve_data_dir(settings.evidence_storage, "evidence_storage_root")


#: The setting each resolver reads, as the operator spells it: the refusal line
#: names it beside the error's class, which carries no text (#2889).
_RESOLVER_SETTINGS = {
    resolve_kb_chroma_dir: "CHROMADB_KB_PERSIST_DIR",
    resolve_evidence_chroma_dir: "CHROMADB_EVIDENCE_PERSIST_DIR",
    resolve_evidence_storage_dir: "EVIDENCE_STORAGE_ROOT",
}


def _extend(directories: list, resolver: Any, settings: Any) -> None:
    """Append ``resolver(settings)``, or log why that directory has no path.

    A knob set to something no consumer can open (see
    :class:`UnusableDataDirError`) is a misconfiguration the deployment will
    hit on its own, loudly, when the consumer opens it. Startup's job is to
    name it — not to invent a location that nothing will read, and not to kill
    the process over one directory.
    """
    try:
        directories.append(resolver(settings))
    except UnusableDataDirError as exc:
        logger.error(
            "Not creating a data directory for %s: %s",
            _RESOLVER_SETTINGS.get(resolver, getattr(resolver, "__name__", "?")),
            exception_log_name(exc),
        )


def ensure_data_directories() -> None:
    """Create the data directories THIS deployment actually reads and writes.

    Every directory here is resolved from the setting the corresponding
    consumer reads — not from the project root — so the bootstrap cannot
    manufacture an empty look-alike beside the real store (fm#936; see
    :func:`resolve_data_dir`).

    Creates:
        - ``CHROMADB_KB_PERSIST_DIR``        (ChromaDB KB vectors — permanent)
        - ``CHROMADB_EVIDENCE_PERSIST_DIR``  (ChromaDB case evidence — ephemeral)
        - ``EVIDENCE_STORAGE_ROOT``          (uploaded evidence files)
        - ``data/knowledge/`` + ``global/``  (the runbook directory the
          standalone scan imports from, from
          :func:`~faultmaven.utils.runbook_id.knowledge_root`, which is
          relative on purpose).
          Its parent is the shared cwd-relative ``data/`` that the SQLite DSN
          default ``sqlite+aiosqlite:///./data/faultmaven.db`` also needs, so
          that directory exists whenever the knowledge tree does

    The two ChromaDB trees are created ONLY when this deployment opens a local
    store. Under an external ``CHROMADB_URL`` the server never touches a local
    tree, so creating one is precisely the decoy #936 is about — and nothing
    needs the pre-creation in any case: ``create_persistent_client`` does its
    own ``makedirs`` on the path it opens.

    That gate is :func:`is_external_chroma_configured`, the predicate the
    container's client factory dispatches on, so a tree is created exactly
    when the container opens one.

    Takes no settings override on purpose: the whole point is that it reads
    the SAME source the server reads, and a settings parameter is a second
    source — one that tests would then exercise instead of the real path, and
    that a caller could hand a value diverging from the running configuration.

    Idempotent: safe to call on every startup.
    """
    from faultmaven.config.deployment_coherence import is_external_chroma_configured
    from faultmaven.config.settings import get_settings
    from faultmaven.utils.runbook_id import knowledge_root

    settings = get_settings()

    # No literal ``data/`` of its own: the knowledge tree below is created with
    # ``parents=True``, and its parent is that directory. A second spelling
    # would be a path this function writes that no setting or anchor moves —
    # the one a test session could not relocate (#1772).
    directories: list[Path] = []

    if is_external_chroma_configured(settings):
        logger.info(
            "External ChromaDB is configured — not creating local vector "
            "directories (an empty local tree beside an external store is a "
            "decoy, not a store)."
        )
    else:
        _extend(directories, resolve_kb_chroma_dir, settings)
        _extend(directories, resolve_evidence_chroma_dir, settings)

    _extend(directories, resolve_evidence_storage_dir, settings)
    directories.append(_absolute(knowledge_root()))
    directories.append(_absolute(knowledge_root() / "global"))

    for path in directories:
        if path.exists():
            continue
        # These paths are operator-supplied now, so a mkdir here can fail on a
        # read-only mount, a PVC that did not attach, or a knob pointing
        # somewhere this process cannot write. Before fm#936 the bootstrap only
        # touched the project root and could reasonably assume success; now a
        # bad knob must not turn into a CrashLoopBackOff. Every consumer
        # creates its own tree lazily anyway (``create_persistent_client`` does
        # ``os.makedirs``), so the honest response is to say so and continue —
        # a startup that dies here takes down the whole API over one directory.
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.error(
                "Could not create data directory %s: %s. Startup "
                "continues; whatever reads this path will fail on its own if "
                "it genuinely needs it.",
                path,
                exception_log_name(exc),
            )
        else:
            logger.info(f"Created data directory: {path}")


def migration_database_url() -> str:
    """The database the startup migration must target: the one the app opens.

    The app opens ``get_settings().database.database_url`` -- resolved once and
    cached -- with a relative SQLite path resolved against THIS process's cwd.
    ``alembic/env.py`` runs in a subprocess and reads ``DATABASE_URL`` from the
    subprocess's environment, falling back to ``<project_root>/data/faultmaven.db``,
    and runs with ``cwd=project_root``. Those are two sources: whenever the
    environment no longer carries what the settings were built from (a cleared
    or pinned environment, a settings object built before a variable changed),
    or the process runs outside the project root, the migration built one file
    and the app opened another with no tables in it -- ``no such table:
    enterprises`` out of the bootstrap (#1636).

    So the migration is handed the app's own URL, with a relative SQLite path
    made absolute here, where it means what the app means by it.
    """
    from sqlalchemy.engine import make_url

    from faultmaven.config.settings import get_settings

    raw = get_settings().database.database_url
    url = make_url(raw)
    if (
        url.get_backend_name() == "sqlite"
        and url.database
        and url.database != ":memory:"
        and not url.database.startswith("file:")
        and not os.path.isabs(url.database)
    ):
        url = url.set(database=os.path.abspath(url.database))
        return url.render_as_string(hide_password=False)
    return raw


#: How long the at-head check may wait on the database before the migration
#: subprocess (itself bounded at 60 s) runs anyway (#2212). Held by
#: ``wait_within``, not ``wait_for``: a read cancelled against a PostgreSQL that
#: stopped answering never finishes its cancellation, and ``wait_for`` waits for
#: it, so the boot hung instead of falling through (#2266).
AT_HEAD_CHECK_TIMEOUT_SECONDS = 10.0


def _alembic_config_override() -> str:
    """``ALEMBIC_CONFIG``, read from the environment because alembic's own CLI reads
    it there (its ``-c`` default), not through the settings."""
    return os.environ.get("ALEMBIC_CONFIG", "")


def find_alembic_ini() -> tuple[Optional[Path], list[Path]]:
    """The first ``alembic.ini`` that exists, of ``ALEMBIC_CONFIG`` then the project
    root's (``None`` if neither does), and the paths searched."""
    env_path = _alembic_config_override()
    searched = [Path(env_path)] if env_path else []
    searched.append(get_project_root() / "alembic.ini")
    return next((p for p in searched if p.exists()), None), searched


def _script_directory() -> Any:
    """The migration scripts, as the subprocess reads them by default.

    With ``ALEMBIC_CONFIG`` unset, the subprocess (``cwd=project_root``, no ``-c``)
    reads the project root's ``alembic.ini`` and resolves its ``script_location``
    against the project root; this reads the same files from any cwd, and ignores
    ``ALEMBIC_CONFIG``. ``prepend_sys_path`` is cleared: ``from_config`` would
    prepend it to this process's ``sys.path``. Raises when the scripts cannot be read.
    """
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    root = get_project_root()
    ini = root / "alembic.ini"
    if not ini.exists():
        raise FileNotFoundError(f"alembic.ini not found at {ini}")
    config = Config(str(ini))
    location = config.get_main_option("script_location", "")
    config.set_main_option("script_location", str(root / location))
    config.set_main_option("prepend_sys_path", "")
    return ScriptDirectory.from_config(config)


def alembic_script_heads() -> frozenset[str]:
    """The migration scripts' head revisions (see :func:`_script_directory`)."""
    return frozenset(_script_directory().get_heads())


def alembic_script_revisions() -> frozenset[str]:
    """Every revision the migration scripts contain (see :func:`_script_directory`)."""
    return frozenset(script.revision for script in _script_directory().walk_revisions())


def _startup_check_engine(database_url: str) -> Any:
    """An unpooled engine on the app's database for a one-shot startup read.

    Both readers hold their read under ``wait_within`` for
    :data:`AT_HEAD_CHECK_TIMEOUT_SECONDS`. On PostgreSQL the connection is
    bounded like the app's own (#2280), so that deadline aborts the connection
    rather than waiting on a CancelRequest a silent server never answers.
    """
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from faultmaven.config.settings import get_settings
    from faultmaven.infrastructure.persistence.pg_connection import pg_connect_args

    return create_async_engine(
        database_url,
        poolclass=NullPool,
        connect_args=pg_connect_args(database_url, get_settings().database),
    )


async def _database_revisions(database_url: str) -> frozenset[str]:
    """The revisions in ``alembic_version``, empty without the table or a row.

    Plain SQL, so a fresh install never imports alembic here. On SQLite the
    connection creates a missing file, empty, as the subprocess would."""
    from sqlalchemy import inspect, text

    engine = _startup_check_engine(database_url)
    try:
        async with engine.connect() as conn:
            if not await conn.run_sync(
                lambda sync_conn: inspect(sync_conn).has_table("alembic_version")
            ):
                return frozenset()
            rows = await conn.execute(text("SELECT version_num FROM alembic_version"))
            return frozenset(row[0] for row in rows)
    finally:
        await engine.dispose()


def _read_live_schema(
    sync_conn: Any, declared: dict[str, frozenset[str]]
) -> tuple[str, dict[str, frozenset[str]], frozenset[str]]:
    """Over ONE connection: the schema the app reads, the declared tables present
    with their column names, and the stamp (empty without ``alembic_version`` or
    a row). The schema is the dialect's default (``current_schema()`` on
    PostgreSQL, ``main`` on SQLite): what ``get_table_names`` looks in, so a
    search-path divergence from the migration Job's role is diagnosable."""
    from sqlalchemy import inspect, text

    inspector = inspect(sync_conn)
    names = inspector.get_table_names()
    present = {
        table: frozenset(column["name"] for column in inspector.get_columns(table))
        for table in names
        if table in declared
    }
    stamped: frozenset[str] = frozenset()
    if "alembic_version" in names:
        rows = sync_conn.execute(text("SELECT version_num FROM alembic_version"))
        stamped = frozenset(row[0] for row in rows)
    return sync_conn.dialect.default_schema_name or "(default)", present, stamped


async def _live_schema(
    database_url: str, declared: dict[str, frozenset[str]]
) -> tuple[str, dict[str, frozenset[str]], frozenset[str]]:
    engine = _startup_check_engine(database_url)
    try:
        async with engine.connect() as conn:
            return await conn.run_sync(_read_live_schema, declared)
    finally:
        await engine.dispose()


async def verify_schema_tables() -> int:
    """Refuse a persistent database missing a table or column the models declare.

    A database stamped at head but structurally behind the models passed every
    startup check (#1514): the at-head skip runs no migration on it, the Cloud
    pod (``RUN_STARTUP_MIGRATIONS=false``) never migrates in the app at all,
    and the first use of the missing table failed with an ``OperationalError``
    after the boot logged success. ``Base.metadata`` is the one declaration of
    the expected tables and their columns, so a live schema missing any of
    them is refused here, naming them, before a request is served. Names are
    the floor: an index, a constraint or a column type an additive revision
    changed is not detected. Extra tables and columns are an operator's own
    and ignored.

    Returns the number of declared tables found, or 0 when no persistent
    database is configured (nothing to check, as the migration run is gated).
    The read is held to :data:`AT_HEAD_CHECK_TIMEOUT_SECONDS` like the at-head
    check's, but past it the boot is refused (``TimeoutError`` naming this
    check), not skipped; a schema that cannot be read at all propagates, as the
    migration run's errors do.
    """
    from faultmaven.config.settings import get_settings, persistent_database_configured
    from faultmaven.infrastructure.persistence.models import Base

    if not persistent_database_configured(get_settings().database.database_url):
        return 0
    declared = {
        name: frozenset(column.name for column in table.columns)
        for name, table in Base.metadata.tables.items()
    }
    schema, present, stamped = await wait_within(
        _live_schema(migration_database_url(), declared),
        AT_HEAD_CHECK_TIMEOUT_SECONDS,
        what="The schema check's database read",
    )
    missing_tables = sorted(set(declared) - set(present))
    missing_columns = sorted(
        f"{table}.{column}"
        for table, columns in present.items()
        for column in declared[table] - columns
    )
    if not missing_tables and not missing_columns:
        return len(declared)
    gaps = []
    if missing_tables:
        gaps.append(f"missing tables {', '.join(missing_tables)}")
    if missing_columns:
        gaps.append(f"missing columns {', '.join(missing_columns)}")
    found = f"{'; '.join(gaps)} (schema {schema!r}, as the app reads it)"
    if not stamped:
        raise SchemaBehindModelsError(
            f"Database schema is behind the models: {found}; the database was "
            "never migrated: run `alembic upgrade head` (or the migration Job)."
        )
    raise SchemaBehindModelsError(
        f"Database schema is behind the models: {found}; the database is stamped "
        f"{', '.join(sorted(stamped))} but those were never created. "
        + _stamped_remedy(stamped)
    )


#: What fixes a database at head that lacks declared names. No migration run
#: does: Alembic records an applied revision by id, not content.
_AT_HEAD_REMEDY = (
    "A revision this database had already applied gained them afterwards, or "
    "they were dropped by hand. Create them from the revision that declares "
    'them, as the migration role (docs/guides/database-migrations.md, "A '
    'Database at Head Missing Tables"), or re-provision the database, which '
    "destroys its data (docs/operations/deployment-wipe.md)."
)


def _stamped_remedy(stamped: frozenset[str]) -> str:
    """The remedy for a stamped database missing declared names, which turns on
    where the stamp sits in the migration scripts.

    - Not in them: the database was migrated by a newer image, or by other
      scripts (an image rolled back across a migration). No run from this
      image can proceed: alembic cannot locate the stamp.
    - Behind head: the migration run that has not happened yet is the remedy,
      and the at-head remedy is named for the case it does not fix.
    - At head: ``alembic upgrade head`` (and so the migration Job) applies
      nothing and reports success, so advising it would send the operator round
      the same loop.

    When the scripts cannot be read, or ``ALEMBIC_CONFIG`` may point the
    migration at other scripts, the run and the at-head remedy are both named
    and neither is claimed.
    """
    heads: Optional[frozenset[str]] = None
    known: Optional[frozenset[str]] = None
    if not _alembic_config_override():
        try:
            heads = alembic_script_heads()
            known = alembic_script_revisions()
        except Exception as exc:  # the refusal stands; only its advice narrows
            heads = known = None
            logger.warning(
                "Could not read the migration scripts (%s)",
                exception_log_name(exc),
            )
    if heads is None or known is None:
        return (
            "If that is not the migration scripts' head, run the migration Job "
            "(`alembic upgrade head`); if it is, no migration run creates them. "
            + _AT_HEAD_REMEDY
        )
    unknown = stamped - known
    if unknown:
        return (
            f"This image's migration scripts do not contain {', '.join(sorted(unknown))}: "
            "the database was migrated by a newer image, or by other scripts, so no "
            "migration run from this image can proceed. Run an image whose "
            "migrations include it."
        )
    if stamped == heads:
        return (
            "That is the migration scripts' head, so re-running the migration Job "
            "(`alembic upgrade head`) changes nothing. " + _AT_HEAD_REMEDY
        )
    return (
        f"The migration scripts' head is {', '.join(sorted(heads))}: run the "
        "migration Job (`alembic upgrade head`). If the database still lacks them "
        "once at head, no migration run will create them. " + _AT_HEAD_REMEDY
    )


async def _schema_already_at_head() -> bool:
    """True only when ``alembic_version`` holds exactly the scripts' heads (#2212).

    Then ``alembic upgrade head`` would change nothing and its subprocess is
    skipped. ``ALEMBIC_CONFIG`` set (alembic may then read other scripts), a
    non-persistent URL, a fresh database, any other revision set, a database read
    slower than :data:`AT_HEAD_CHECK_TIMEOUT_SECONDS` and any exception (logged,
    so a dead check is visible) answer False: the subprocess runs as before. The
    one difference: a database holding both of two heads boots, where
    ``upgrade head`` refuses.
    """
    from faultmaven.config.settings import get_settings, persistent_database_configured

    if _alembic_config_override():
        logger.info(
            "ALEMBIC_CONFIG is set, so the at-head check does not apply; running "
            "the Alembic migration subprocess."
        )
        return False
    try:
        if not persistent_database_configured(get_settings().database.database_url):
            return False
        current = await wait_within(
            _database_revisions(migration_database_url()),
            AT_HEAD_CHECK_TIMEOUT_SECONDS,
            what="The at-head check's database read",
        )
        if not current:
            return False
        heads = alembic_script_heads()
    except Exception as exc:
        logger.warning(
            "Could not tell whether the schema is at head (%s); running "
            "the Alembic migration subprocess.",
            exception_log_name(exc),
        )
        return False
    if current != heads:
        return False
    logger.info(
        "Alembic schema already at head %s; skipping the migration subprocess",
        sorted(heads),
    )
    return True


def run_alembic_migrations() -> bool:
    """Run Alembic migrations using subprocess.

    Ensures the database schema is up-to-date by running
    'alembic upgrade head' in a subprocess (``fm-migrate``).

    Returns:
        True if migrations ran successfully, False otherwise.

    Notes:
        - A subprocess keeps ``alembic/env.py``'s import-time ``fileConfig`` and
          its engine out of this process; it still blocks the event loop
        - Safe to run multiple times (Alembic tracks applied migrations)
        - Creates the database file if it doesn't exist (SQLite)
        - Searches for alembic.ini in multiple locations for deployment flexibility
        - Skipped, returning False, when no PERSISTENT database is configured
          (see below)
    """
    import subprocess
    import sys

    from faultmaven.config.settings import (
        describe_database_url,
        get_settings,
        persistent_database_configured,
        set_env_var,
    )

    # An empty DATABASE_URL, ``:memory:`` or an in-memory SQLite spelling selects
    # the ephemeral stores: there is no database for a migration to target.
    # Deciding it here, from the same predicate the store factories use, keeps
    # two wrong outcomes out: ``make_url("")`` raising and killing the boot, and
    # (before #1636) the subprocess falling back to ``data/faultmaven.db`` and
    # migrating a file nothing reads.
    database_url = get_settings().database.database_url
    if not persistent_database_configured(database_url):
        logger.info(
            "Skipping startup Alembic migrations: DATABASE_URL (%s) configures "
            "no persistent database, so the in-memory stores are in use and "
            "there is no schema to migrate.",
            describe_database_url(database_url),
        )
        return False

    try:
        project_root = get_project_root()
        alembic_ini, search_paths = find_alembic_ini()
        if not alembic_ini:
            logger.warning(
                f"alembic.ini not found in: {[str(p) for p in search_paths]}; no "
                "migration runs, and the schema check next decides whether the "
                "database holds every declared table and column."
            )
            return False

        # The subprocess keeps env.py's ``fileConfig`` off this process's logging
        # (it still blocks the event loop); the same interpreter, the same venv.
        logger.info(f"Running Alembic migrations (config: {alembic_ini})...")
        logger.info(f"Working directory: {project_root}")
        logger.info(f"Python executable: {sys.executable}")

        # The migration targets the database the app will open, never one the
        # subprocess re-derives from its own environment (#1636). Every other
        # letter case of the name goes: the child's settings bind them all, and
        # an inherited ``database_url`` would otherwise override this one.
        env = dict(os.environ)
        set_env_var(env, "DATABASE_URL", migration_database_url())

        # ``fm-migrate``, not the alembic CLI, whose ``FAILED:`` print carries
        # the error's text. Its stderr is inherited: the child's own log chain,
        # its records and an uncaught exception as class and frames. Its stdout
        # holds no log line (#2888), so it is counted and dropped.
        migrate = "faultmaven.cli.migrate"
        result = subprocess.run(
            [sys.executable, "-m", migrate, "--config", str(alembic_ini)],
            cwd=str(project_root),
            env=env,
            stdout=subprocess.PIPE,
            timeout=60,  # 60 second timeout
        )
        printed = len(result.stdout or b"")
        if printed:
            logger.info("The migration printed %d bytes on stdout, dropped", printed)
        if result.returncode == 0:
            logger.info("✅ Alembic migrations complete")
            return True
        logger.error("❌ Alembic migration failed with exit code %s", result.returncode)
        raise RuntimeError(
            f"Alembic migration failed with exit code {result.returncode}"
        )

    except subprocess.TimeoutExpired:
        logger.error("❌ Alembic migration timed out after 60 seconds")
        raise RuntimeError("Alembic migration timed out after 60 seconds")
    except FileNotFoundError as e:
        # A dev environment without alembic: no migration runs, and the schema
        # check next decides whether the database holds what the models declare.
        logger.warning(
            "⚠️ Alembic command not found ("
            f"{exception_log_name(e)}); no migration ran, and the schema "
            "check next decides whether the database holds every declared table "
            "and column."
        )
        return False
    except Exception as e:
        logger.error(
            f"❌ Alembic migration failed with exception: {exception_log_name(e)}",
            exc_info=True,
        )
        raise RuntimeError(f"Alembic migration failed: {e}") from e


def migrate_before_workers() -> None:
    """Bring the schema to head once, before several worker processes start.

    Each worker's lifespan runs the startup migrations, and launched together
    on a first boot they raced: one failed with ``table ... already exists``
    (#2281). ``run_server`` calls this before uvicorn forks, so every worker
    then finds the schema at head and skips its own run.
    """
    if not asyncio.run(_schema_already_at_head()):
        run_alembic_migrations()


async def _create_admin_user(user_store: Any) -> Any:
    """Create the default admin user if it doesn't already exist.

    Checks by username first, then by email, to avoid duplicates.

    Args:
        user_store: Initialised user store instance

    Returns:
        Existing or newly-created user

    Raises:
        Exception: If user creation fails unexpectedly
    """
    existing = await user_store.get_user_by_username(DEFAULT_ADMIN_USERNAME)
    if existing:
        return existing

    existing_by_email = await user_store.get_user_by_email(DEFAULT_ADMIN_EMAIL)
    if existing_by_email:
        return existing_by_email

    logger.info("Creating default local admin account...")
    user = await user_store.create_user(
        username=DEFAULT_ADMIN_USERNAME,
        email=DEFAULT_ADMIN_EMAIL,
        display_name=DEFAULT_ADMIN_DISPLAY_NAME,
        # The default admin exists only in a standalone deployment, whose one
        # enterprise is what the unbound context already answers.
        enterprise_id=get_current_enterprise_id(),
    )
    logger.info(
        f"Default admin account created: {DEFAULT_ADMIN_USERNAME} ({user.user_id})\n"
        f"  Login via: POST /api/v1/auth/login "
        f'with {{"username": "{DEFAULT_ADMIN_USERNAME}"}}'
    )
    return user


async def assign_operator_roles(
    user_store: Any,
    user: Any,
    invoked_via: str = "startup-regrant",
) -> tuple[Any, list[str], Optional[Exception]]:
    """Ensure the given user holds the operator roles; grants any that are missing.

    The standalone deployment's single account is legitimately both its
    organization's admin and the deployment operator (ADR-012 D9); see
    ``PLATFORM_ADMIN_ROLE_SET`` for why the two are granted together.

    This runs on EVERY startup, not only at creation, so that upgrading a
    deployment whose account predates the operator/org role split re-grants the
    operator role without manual intervention. The consequence is that the
    bootstrap account cannot be demoted durably — the next restart restores it.
    That is intended for *this* account (a standalone deployment with no
    operator is unusable), and ``fm-demote-platform-admin`` says so when
    aimed at it. Every other account demotes permanently.

    **The single writer of this grant.** ``fm-promote-platform-admin`` calls it
    too rather than reimplementing the same three lines: an operator promoted by
    hand and one re-granted at startup must end up with identical roles, and two
    copies of "which roles make an operator" is exactly how they drift.

    Being the single writer, it is also the single **auditor**: every grant is
    recorded to ``operator_access_audit``, whether it came from the CLI or from
    the startup re-grant. Recording it in the CLI instead left the re-grant
    silent, so a demotion followed by a restart showed a revocation and no
    re-grant while the account held ``platform_admin`` again (fm#1050).

    Args:
        user_store: Initialised user store instance
        user: DevUser to check and update
        invoked_via: What performed the grant, recorded in the audit row so the
            trail distinguishes a hand-run promotion from the startup re-grant.

    Returns:
        ``(user, granted, audit_error)`` — the user (updated if roles were
        granted, unchanged otherwise), the list of roles this call added (empty
        when it was a no-op), and the exception from the audit write if it
        failed. Callers that report to a human surface ``audit_error``; startup
        ignores it, having already logged it.
    """
    missing = [r for r in PLATFORM_ADMIN_ROLE_SET if r not in (user.roles or [])]
    if not missing:
        return user, [], None

    logger.info(f"User {user.user_id} missing operator roles {missing} — granting")
    user.roles = list(user.roles or []) + missing
    user = await user_store.update_user(user)
    logger.info(f"Operator roles granted to {user.user_id}: {user.roles}")

    # Audited HERE, not in the CLI, for the same reason the grant itself lives
    # here: this is the single writer. Recording it in the promote command left
    # the startup re-grant silent, so a demotion followed by a restart produced
    # a trail showing a revocation and no re-grant while the account held
    # `platform_admin` again (fm#1050).
    #
    # The exception is returned rather than raised: the grant is already durable,
    # so raising could not undo it, and startup must not fail over an audit sink
    # — a standalone deployment with no operator is unusable. Callers that report
    # to a human surface it; startup logs and continues.
    audit_error: Optional[Exception] = None
    try:
        from faultmaven.cli._operator_role_audit import record_operator_role_change
        from faultmaven.models.interfaces_operator_audit import OperatorAction

        await record_operator_role_change(
            action=OperatorAction.ROLE_GRANTED,
            user=user,
            roles_changed=missing,
            invoked_via=invoked_via,
        )
    except Exception as exc:
        audit_error = exc
        logger.error(
            f"operator_role_grant_unaudited: granted {missing} to "
            f"{user.user_id} via {invoked_via}, but the audit record failed: "
            f"{exception_log_name(exc)}"
        )

    return user, missing, audit_error


async def ensure_default_admin_exists(container: Any) -> Optional[Any]:
    """Ensure the default local admin account exists and has the admin role.

    Orchestrates _create_admin_user() + assign_operator_roles() so each
    step is independently testable.

    Args:
        container: DI container with initialized services

    Returns:
        Newly-created user if this was a first-run, None otherwise.

    Notes:
        - Idempotent: safe to call on every startup
        - Only creates the user in local/dev mode (no password required)
    """
    try:
        logger.info("Checking for default admin user...")

        user_store = container.get_user_store()
        if not user_store:
            logger.warning("User store not available — skipping admin creation")
            return None

        logger.info(f"User store type: {type(user_store).__name__}")

        was_new = not bool(
            await user_store.get_user_by_username(DEFAULT_ADMIN_USERNAME)
            or await user_store.get_user_by_email(DEFAULT_ADMIN_EMAIL)
        )

        user = await _create_admin_user(user_store)
        await assign_operator_roles(user_store, user)

        if was_new:
            return user

        logger.info(f"Default admin user check complete: '{DEFAULT_ADMIN_USERNAME}'")
        return None

    except Exception as e:
        logger.warning(
            f"Could not create default admin: {exception_log_name(e)}", exc_info=True
        )
        return None


async def initialize_data_layer(container: Any) -> None:
    """Initialize the data layer on application startup.

    Orchestrates the initialization tasks:
    1. Create data directories
    2. Run database migrations

    (The default admin user is created by ``bootstrap/startup.py``, which calls
    :func:`ensure_default_admin_exists` after the default enterprise exists.)

    Args:
        container: DI container with initialized services

    This function is idempotent and safe to call on every startup.
    It only performs setup actions that are needed.
    """
    logger.info("Initializing data layer...")

    # Step 1: Ensure data directories exist
    ensure_data_directories()

    # Step 2: (removed) Built-in runbooks are no longer copied to
    # data/knowledge/global. They ship pre-chunked + pre-embedded in the KB pack
    # (resources/knowledge/pack, or KB_PACK_DIR) and are ingested directly into
    # knowledge_items + ChromaDB by the KB bootstrap. data/knowledge/ is only the
    # standalone import directory the /knowledge/scan flow reads: authored and
    # converted runbooks live in the database (conversion_drafts.content,
    # knowledge_items.content), never there (#1950).

    # Step 3: Bring the schema to head, or refuse one behind the models.
    await ensure_schema_current()

    # Step 4: Create default admin user if needed
    # Moved to startup.py (Step 3) to ensure it runs after the default enterprise is created
    # otherwise it fails with a foreign key constraint violation.

    logger.info("Data layer initialization complete")


async def ensure_schema_current() -> None:
    """Run the startup migration where this app owns its schema, then refuse a
    database that lacks what the models declare.

    Idempotent: a database at head skips the migration. A cloud start calls it
    before it reads the stored LLM overrides, whose table a first boot has yet
    to create (#3434), and :func:`initialize_data_layer` calls it again.
    """
    # Run database migrations only when this app owns its schema.
    # When an external migration Job owns schema (the K8s deployment) the app
    # connects as a non-owner, no-DDL role, so a startup `alembic upgrade` that
    # needs DDL would be permission-denied and crash-loop the pod. Gate it on
    # RUN_STARTUP_MIGRATIONS (default True for self-contained docker/local).
    from faultmaven.config.settings import get_settings

    if get_settings().run_startup_migrations:
        # The subprocess blocks the event loop while it runs (nothing is served
        # yet); a database already at head skips it (#2212).
        if not await _schema_already_at_head():
            run_alembic_migrations()
    else:
        logger.info(
            "Skipping startup Alembic migrations (RUN_STARTUP_MIGRATIONS=false); "
            "schema is owned by an external migration Job."
        )
    # On either branch the database must hold every table and column the models
    # declare; a database behind them is refused here, not at first use (#1514).
    await verify_schema_tables()
