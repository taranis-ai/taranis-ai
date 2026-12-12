import time
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from sqlite3 import SQLITE_BUSY, SQLITE_CONSTRAINT_PRIMARYKEY, SQLITE_CONSTRAINT_UNIQUE, SQLITE_LOCKED
from sqlite3 import Connection as SQLite3Connection

from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from psycopg.errors import DeadlockDetected, LockNotAvailable, SerializationFailure, UniqueViolation
from sqlalchemy import Column, MetaData, Table, Text, event, inspect, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm.exc import StaleDataError

from core.log import logger
from core.managers.db_migration_manager import perform_migration
from core.managers.db_seed_manager import pre_seed, pre_seed_update, refresh_internal_llm_endpoint, sync_enums, sync_presenter_templates


db: SQLAlchemy = SQLAlchemy()
core_bootstrap = Table("core_bootstrap", MetaData(), Column("build", Text, primary_key=True))
TRANSACTION_ERRORS = (OperationalError, StaleDataError)


def begin_sqlite_snapshot() -> None:
    # sqlite3 legacy mode otherwise skips BEGIN for SELECT and can commit on SAVEPOINT release.
    if db.engine.dialect.name == "sqlite":
        connection = db.session.connection()
        driver = connection.connection.driver_connection
        if driver is not None and not driver.in_transaction:
            connection.exec_driver_sql("BEGIN")


def is_unique_violation(error: IntegrityError) -> bool:
    return isinstance(error.orig, UniqueViolation) or getattr(error.orig, "sqlite_errorcode", None) in (
        SQLITE_CONSTRAINT_PRIMARYKEY,
        SQLITE_CONSTRAINT_UNIQUE,
    )


def handle_import_integrity_error(error: IntegrityError):
    db.session.rollback()
    if is_unique_violation(error):
        return {"error": "A story, article or draft changed. Reload before retrying."}, 409
    logger.exception("Import failed a database constraint")
    return {"error": "Import failed a database constraint."}, 500


def handle_database_error(error: OperationalError | StaleDataError):
    db.session.rollback()
    if isinstance(error, StaleDataError):
        return {"error": "This item changed during the save. Open the latest version and reapply your changes."}, 409
    sqlite_code = getattr(error.orig, "sqlite_errorcode", 0) & 0xFF
    if isinstance(error.orig, (DeadlockDetected, LockNotAvailable, SerializationFailure)) or sqlite_code in (SQLITE_BUSY, SQLITE_LOCKED):
        return {"error": "Another edit is in progress. Retry the save."}, 409
    logger.exception("Database operation failed")
    return {"error": "Database operation failed."}, 500


def initial_database_setup(engine: Engine, fresh: bool | None = None):
    import_module("core.model.chat")
    import_module("core.model.ioc")

    if fresh is None:
        fresh = not inspect(engine).get_table_names()
    db.metadata.create_all(bind=engine)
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
    """Called under the startup advisory lock. Only publish the build on success."""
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
    return True


def initialize(app: Flask):
    logger.info(f"Connecting Database: {app.config.get('SQLALCHEMY_DATABASE_URI_MASK')}")
    db.init_app(app)

    logger.debug(f"DB Engine created with {db.engine.pool.status()}")


def setup_fts(engine: Engine, fresh: bool):
    with engine.begin() as conn:
        # Older releases need this function before their search-vector migrations can run.
        if not fresh and conn.scalar(text("SELECT to_regprocedure('fts_build_story_search_vector(character varying)')")) is not None:
            return
        conn.execute(text(Path("core/sql/fulltext_search.sql").read_text(encoding="utf-8")))


@event.listens_for(Engine, "connect")
def set_sqlite_pragma(dbapi_connection, _connection_record):
    if isinstance(dbapi_connection, SQLite3Connection):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
