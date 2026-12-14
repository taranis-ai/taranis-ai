#!/usr/bin/env python

import multiprocessing
import os

from granian.cli import cli

from core import create_app


def app_loader(target):
    if target != "core":
        raise RuntimeError("Should never get there")
    return create_app(initial_setup=False)


def main():
    print("Starting Taranis AI")
    create_app(db_setup=True)

    os.environ["GRANIAN_WORKERS"] = str(os.getenv("GRANIAN_WORKERS", multiprocessing.cpu_count()))
    cli(["--interface", "wsgi", "--factory", "core:granian_app"], auto_envvar_prefix="GRANIAN")


if __name__ == "__main__":
    main()
