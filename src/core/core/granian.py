#!/usr/bin/env python

import fcntl
import multiprocessing
import os
import time
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path

from granian.cli import cli
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

from core import create_app
from core.config import Config
from core.managers.db_manager import db


def wait_for_db(max_retries=5):
    db_url = Config.SQLALCHEMY_DATABASE_URI
    if not db_url:
        raise RuntimeError("SQLALCHEMY_DATABASE_URI is not set")
    engine = create_engine(db_url, **Config.SQLALCHEMY_ENGINE_OPTIONS)
    retry_count = 0
    wait_time = 1  # Start with a 1 second wait

    while retry_count < max_retries:
        try:
            with engine.connect():
                return
        except OperationalError:
            retry_count += 1
            print(f"Attempt {retry_count}: Waiting for database to be ready (wait: {wait_time}s)...")
            time.sleep(wait_time)
            wait_time = min(wait_time + 1, 5)
        finally:
            engine.dispose()

    raise RuntimeError(f"Could not connect to the database after {max_retries} attempts.")


def app_loader(target):
    if target != "core":
        raise RuntimeError("Should never get there")
    return create_app(initial_setup=False)


@contextmanager
def core_replica():
    directory = Path(Config.DATA_FOLDER)
    directory.mkdir(parents=True, exist_ok=True)
    # All supervisors of this build hold a shared lock until they exit.
    with (directory / f".core-{version('taranis-core')}.lock").open("a+b") as replicas:
        with (directory / ".core-startup.lock").open("a+b") as startup:
            fcntl.flock(startup, fcntl.LOCK_EX)
            try:
                fcntl.flock(replicas, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass  # A serving replica already completed setup.
            else:
                app = create_app(initial_setup=True, db_setup=True)
                with app.app_context():
                    db.engine.dispose()
            # Join before releasing the startup lock so a concurrent starter
            # cannot serve early or mistake a failed bootstrap for success.
            fcntl.flock(replicas, fcntl.LOCK_SH)
        yield


def main():
    print("Starting Taranis AI")
    wait_for_db()
    with core_replica():
        os.environ["GRANIAN_WORKERS"] = str(os.getenv("GRANIAN_WORKERS", multiprocessing.cpu_count()))
        cli(["--interface", "wsgi", "--factory", "core:granian_app"], auto_envvar_prefix="GRANIAN")


if __name__ == "__main__":
    main()
