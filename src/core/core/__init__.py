from importlib.metadata import version

from flask import Flask
from flask_openapi import OpenAPI

from core.api.task import task_validation_error
from core.config import Config
from core.managers import api_manager, auth_manager, db_manager, queue_manager, telemetry_manager
from core.security import init_app as init_security


def granian_app() -> Flask:
    return create_app(False, False)


def create_app(initial_setup: bool = True, db_setup: bool = False) -> Flask:
    app = OpenAPI(
        __name__,
        static_url_path=f"{Config.APPLICATION_ROOT}static",
        doc_ui=False,
        validation_error_status=400,
        validation_error_callback=task_validation_error,
    )
    app.config.from_object("core.config.Config")
    init_security(app)

    with app.app_context():
        if db_setup:
            try:
                initialize_data_managers(app, initial_setup=True, skip_current_build=True)
            finally:
                db_manager.db.engine.dispose()
        else:
            telemetry_manager.initialize(app)
            initialize_data_managers(app, initial_setup=initial_setup)
            auth_manager.initialize(app)
            api_manager.initialize(app)
    return app


def initialize_data_managers(app: Flask, initial_setup: bool, skip_current_build: bool = False):
    db_manager.initialize(app)
    if not initial_setup:
        queue_manager.initialize(app, initial_setup=False)
        return

    with db_manager.startup_transaction() as coordinator:
        if coordinator is None:
            db_manager.initial_database_setup(db_manager.db.engine)
            queue_manager.initialize(app)
            return

        build = version("taranis-core")
        if build == "0.0.dev0" and "BUILD_DATE" in Config.model_fields_set:
            # A standalone Containerfile build has a baked timestamp but no Git version.
            build = f"{build}@{Config.BUILD_DATE.isoformat()}"
        changed = db_manager.setup_postgresql_build(coordinator, build, skip_current_build=skip_current_build)
        queue_manager.initialize(app, initial_setup=False)
        queue_manager.queue_manager.restore_for_build(build, force=changed)
