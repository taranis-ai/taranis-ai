import time
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED
from sqlite3 import Connection as SQLite3Connection

from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from psycopg.errors import DeadlockDetected, LockNotAvailable, SerializationFailure
from sqlalchemy import Column, MetaData, Table, Text, event, inspect, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm.exc import StaleDataError

from core.config import Config
from core.log import logger
from core.managers.db_migration_manager import perform_migration
from core.managers.db_seed_manager import pre_seed, pre_seed_update, refresh_internal_llm_endpoint, sync_enums, sync_presenter_templates


db: SQLAlchemy = SQLAlchemy()
core_bootstrap = Table("core_bootstrap", MetaData(), Column("build", Text, primary_key=True))
TRANSACTION_ERRORS = (OperationalError, StaleDataError)


def handle_database_error(error: OperationalError | StaleDataError):
    db.session.rollback()
    if isinstance(error, StaleDataError):
        return {"error": "This item changed during the save. Open the latest version and reapply your changes."}, 409
    sqlite_code = getattr(error.orig, "sqlite_errorcode", 0) & 0xFF
    if isinstance(error.orig, (DeadlockDetected, LockNotAvailable, SerializationFailure)) or sqlite_code in (SQLITE_BUSY, SQLITE_LOCKED):
        return {"error": "Another edit is in progress. Retry the save.", "code": "database_busy"}, 409
    logger.exception("Database operation failed")
    return {"error": "Database operation failed."}, 500


def ensure_vector_storage(engine: Engine) -> bool:
    """Create HRAG chunk vector storage when PostgreSQL offers pgvector.

    Core must start without pgvector: HRAG then runs without semantic search and reports why.
    """
    from core.model.hrag import chunk_embeddings

    if not Config.HRAG_ENABLED or engine.dialect.name != "postgresql":
        return False
    try:
        with engine.begin() as conn:
            if not conn.scalar(text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")):
                logger.warning("pgvector is not installed in PostgreSQL; HRAG semantic search is disabled")
                return False
            # The table's DDL hook installs the extension, which needs database privileges.
            chunk_embeddings.create(conn, checkfirst=True)
    except DBAPIError:
        logger.warning("HRAG vector storage could not be created; HRAG semantic search is disabled")
        return False
    return True


def initial_database_setup(engine: Engine, fresh: bool | None = None):
    from core.model.hrag import chunk_embeddings

    import_module("core.model.asset_intelligence")
    import_module("core.model.asset_sbom")
    import_module("core.model.chat")
    import_module("core.model.ioc")
    import_module("core.model.token_usage")

    if fresh is None:
        fresh = not inspect(engine).get_table_names()
    # pgvector is optional, so its table is created separately.
    db.metadata.create_all(bind=engine, tables=[table for table in db.metadata.tables.values() if table is not chunk_embeddings])
    ensure_vector_storage(engine)
    if engine.dialect.name == "postgresql":
        setup_fts(engine, fresh)
    if fresh:
        logger.debug("Create new Database")
        pre_seed()
        perform_migration("mark")
    else:
        perform_migration("migrate")
        sync_enums(engine)
        pre_seed_update(engine)

    db.session.remove()


def _connect_for_startup() -> Connection:
    for delay in range(1, 5):
        try:
            return db.engine.connect()
        except OperationalError:
            logger.warning("Database unavailable, retrying in %s seconds", delay)
            time.sleep(delay)
    return db.engine.connect()


@contextmanager
def startup_transaction():
    with _connect_for_startup() as conn:
        if conn.dialect.name == "postgresql":
            conn.execution_options(isolation_level="READ COMMITTED")
            # Leave the pool slot available to seed helpers while this connection holds the lock.
            conn.detach()
            with conn.begin():
                # Migrations and seeds use other connections while this transaction holds the lock.
                conn.execute(text("SET LOCAL idle_in_transaction_session_timeout = 0"))
                if (conn.dialect.server_version_info or ()) >= (17,):
                    conn.execute(text("SET LOCAL transaction_timeout = 0"))
                conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('taranis.core.startup', 0))"))
                yield conn
            return
    yield None


def setup_postgresql_build(coordinator: Connection, build: str, skip_current_build: bool) -> bool:
    """Run setup under the startup lock and report whether the stored build changed."""
    fresh_install = f"initializing:{build}"
    if not inspect(coordinator).has_table(core_bootstrap.name):
        # Commit the fresh-install marker before seed helpers make their own commits.
        with db.engine.begin() as conn:
            empty = not inspect(conn).get_table_names()
            core_bootstrap.create(conn)
            if empty:
                conn.execute(core_bootstrap.insert().values(build=fresh_install))

    previous = coordinator.execute(core_bootstrap.select()).scalar_one_or_none()
    if skip_current_build and previous == build:
        # The overlay can be enabled without changing the Core image.
        ensure_vector_storage(db.engine)
        sync_presenter_templates()
        refresh_internal_llm_endpoint()
        return False
    if previous and previous.startswith("initializing:") and previous != fresh_install:
        raise RuntimeError(f"Resume the interrupted first startup using Core {previous.removeprefix('initializing:')}.")

    initial_database_setup(db.engine, fresh=previous == fresh_install)
    # Commit database setup independently of Redis while the coordinator still holds the lock.
    with db.engine.begin() as conn:
        conn.execute(core_bootstrap.delete())
        conn.execute(core_bootstrap.insert().values(build=build))
    return previous != build


def initialize(app: Flask):
    logger.info(f"Connecting Database: {app.config.get('SQLALCHEMY_DATABASE_URI_MASK')}")
    db.init_app(app)

    logger.debug(f"DB Engine created with {db.engine.pool.status()}")


def setup_fts(engine: Engine, fresh: bool):
    with engine.begin() as conn:
        # Older releases need this function before their search-vector migrations can run.
        if not fresh and conn.scalar(text("SELECT to_regprocedure('fts_build_story_search_vector(character varying)')")) is not None:
            return
        conn.execute(text(Path("core/sql/fulltext_search_20261211.sql").read_text(encoding="utf-8")))


@event.listens_for(Engine, "connect")
def set_sqlite_pragma(dbapi_connection, _connection_record):
    if isinstance(dbapi_connection, SQLite3Connection):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
