import time
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from sqlite3 import Connection as SQLite3Connection

from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import Column, MetaData, Table, Text, create_engine, event, inspect, text
from sqlalchemy.engine import Connection, Engine, reflection
from sqlalchemy.exc import OperationalError

from core.config import Config
from core.log import logger
from core.managers.db_migration_manager import perform_migration
from core.managers.db_seed_manager import pre_seed, pre_seed_update, refresh_internal_llm_endpoint, sync_enums, sync_presenter_templates


db: SQLAlchemy = SQLAlchemy()
core_bootstrap = Table("core_bootstrap", MetaData(), Column("build", Text, primary_key=True))


def initial_database_setup(engine: Engine, *, fresh: bool | None = None):
    import_module("core.model.chat")
    import_module("core.model.ioc")

    if fresh is None:
        fresh = is_db_empty(engine)
    db.metadata.create_all(bind=engine)
    setup_fts(engine)
    if fresh:
        logger.debug("Create new Database")
        pre_seed()
        perform_migration("mark")
    else:
        perform_migration("migrate")
        sync_enums(engine)
        pre_seed_update(db.engine)

    db.session.remove()


@contextmanager
def startup_transaction():
    # Keep the coordinator independent of the connections committed by Yoyo and seeding.
    engine = create_engine(Config.SQLALCHEMY_DATABASE_URI, **Config.SQLALCHEMY_ENGINE_OPTIONS)
    try:
        for attempt in range(1, 6):
            try:
                conn = engine.connect()
                break
            except OperationalError:
                logger.warning("Waiting for the database (attempt %s/5)", attempt)
                time.sleep(attempt)
        else:
            raise RuntimeError("Could not connect to the database after 5 attempts.")

        with conn:
            if conn.dialect.name == "postgresql":
                with conn.execution_options(isolation_level="READ COMMITTED").begin():
                    conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('taranis.core.startup', 0))"))
                    yield conn
            else:
                yield None
    finally:
        engine.dispose()


def setup_postgresql_build(coordinator: Connection, build: str) -> bool:
    """Called under the startup advisory lock. Only publish the build on success."""
    fresh_install = f"initializing:{build}"
    with db.engine.begin() as conn:
        tables = inspect(conn).get_table_names()
        if core_bootstrap.name not in tables:
            core_bootstrap.metadata.create_all(conn)
            if not tables:
                # A partially seeded fresh schema needs the fresh-install path on retry.
                conn.execute(core_bootstrap.insert().values(build=fresh_install))
        previous = conn.execute(core_bootstrap.select()).scalar_one_or_none()

    if previous == build:
        sync_presenter_templates()
        return refresh_internal_llm_endpoint()
    if previous and previous.startswith("initializing:") and previous != fresh_install:
        raise RuntimeError(f"Resume the interrupted first startup using Core {previous.removeprefix('initializing:')}.")

    initial_database_setup(db.engine, fresh=previous == fresh_install)
    coordinator.execute(core_bootstrap.delete())
    coordinator.execute(core_bootstrap.insert().values(build=build))
    return True


def initialize(app: Flask, initial_setup: bool = True):
    logger.info(f"Connecting Database: {app.config.get('SQLALCHEMY_DATABASE_URI_MASK')}")
    db.init_app(app)

    if initial_setup:
        initial_database_setup(db.engine)
    logger.debug(f"DB Engine created with {db.engine.pool.status()}")


def setup_fts(engine: Engine):
    if db.engine.dialect.name != "postgresql":
        return
    with engine.begin() as conn:
        conn.execute(text(Path("core/sql/fulltext_search.sql").read_text(encoding="utf-8")))


def is_db_empty(engine: Engine) -> bool:
    inspector = reflection.Inspector.from_engine(engine)
    tables = inspector.get_table_names()
    return len(tables) == 0


@event.listens_for(Engine, "connect")
def set_sqlite_pragma(dbapi_connection, _connection_record):
    if isinstance(dbapi_connection, SQLite3Connection):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
