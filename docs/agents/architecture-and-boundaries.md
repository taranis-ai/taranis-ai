# Architecture and Boundaries

Read before component, API, workflow, background-job, persistence, migration, or datetime changes.

## Components and Tasks

- `src/core/`: Flask REST API and SQLAlchemy persistence.
- `src/frontend/`: Flask, HTMX, Alpine, DaisyUI, and Tailwind.
- `src/worker/`: RQ collectors, bots, presenters, publishers, connectors, and miscellaneous tasks.
- `src/models/`: shared Pydantic input/output contracts.
- `src/ingress/`: Nginx routing.

### Service architecture

Production exposes one `core` service to all clients. Solid arrows show direct calls. Dashed arrows trace jobs through Redis from enqueue to execution.

```mermaid
flowchart TD
    ingress["Nginx ingress"] -->|/frontend| frontend["Flask frontend"]
    ingress -->|/api and /reports| core["Core API · one or more replicas"]
    ingress -->|/sse| realtime["Centrifugo"]
    frontend -->|Read and update records| core
    realtime -->|Authorize connection| core

    core -.->|Enqueue jobs and post-collection bots| queue[("Redis · RQ queues")]

    subgraph workers["Workers"]
        cron["Cron scheduler"]
        collector["Collector workers"]
        general["General workers"]
    end

    cron -.->|Enqueue due jobs| queue
    queue -.->|Collect sources| collector
    queue -.->|Enrich, render, publish, sync| general

    collector -->|Submit news items| core
    general -->|Fetch inputs and save results| core
    cron -->|Restore schedules and notify changes| core

    core -->|SQL and startup advisory lock| db[(PostgreSQL)]
    core -->|Published reports and presenter templates| files[("Shared Core data volume")]
```

For example, when an analyst selects **Collect All**, the frontend calls `core` to queue collection jobs. Collectors pull the jobs from Redis, fetch their sources, and upload news items to `core`.

PostgreSQL serializes Core startup and records the initialized build. Each Core startup reconciles Redis schedules with PostgreSQL. Collectors and workers wait for Core readiness before consuming queued jobs. Readiness checks for the built-in manual source. When queues are enabled, it also checks broker connectivity. See [scaling Core](../../docker/README.md#scaling-core).

Core commits the PostgreSQL build marker before Redis recovery. Fresh databases and those missing the native-ID function install current search SQL. Version each search change in a new SQL snapshot and PostgreSQL migration. Keep earlier snapshots intact.

`src/core/core/managers/queue_manager.py` owns Redis-backed RQ scheduling and cron expressions.

### Worker detail

The single Workers box above splits into the worker types in `WORKER_TYPE_PRIORITIES` (`src/worker/worker/config.py`), each consuming its own jobs from Redis and calling back into Core.

```mermaid
flowchart TD
    core["Core API"] -.->|Enqueue jobs and post-collection bots| queue[("Redis · RQ queues")]

    subgraph workers["Workers"]
        cron["Cron scheduler"]
        collector["Collector workers"]
        bots["Bot workers"]
        connectors["Connector workers"]
        presenters["Presenter workers"]
        publishers["Publisher workers"]
        misc["Misc workers"]
    end

    cron -.->|Enqueue due jobs| queue
    queue -.->|Collect sources| collector
    queue -.->|Run bots| bots
    queue -.->|Sync external systems| connectors
    queue -.->|Render reports| presenters
    queue -.->|Publish products| publishers
    queue -.->|Run miscellaneous tasks| misc

    collector -->|Submit news items| core
    bots -->|Fetch inputs and save results| core
    connectors -->|Fetch inputs and save results| core
    presenters -->|Fetch inputs and save results| core
    publishers -->|Fetch inputs and save results| core
    misc -->|Fetch inputs and save results| core
    cron -->|Restore schedules and notify changes| core
```

### Core internals

Core is a Flask application: authentication and authorization guard the REST blueprints, the service layer enforces RBAC and business rules, and managers own persistence, queuing, realtime, and telemetry.

```mermaid
flowchart TD
    ingress["Nginx ingress"] -->|/api and /reports| core

    subgraph core["Core API · one or more replicas"]
        direction TB
        auth["Authentication and authorization<br/>JWT bearer tokens and API keys, security headers<br/>database · OpenID · external · dev authenticators"]
        api["REST API blueprints<br/>/api/auth · /api/users · /api/settings · /api/realtime<br/>/api/assess · /api/analyze · /api/publish · /reports<br/>/api/config admin · /api/worker · /api/tasks<br/>/api/bots · /api/connectors · /api/taranis-connector<br/>/api/dashboard · /api/discussions · /api/chat"]
        service["Service layer<br/>RBAC permissions · stories and news items · reports and products<br/>collection tasks · dashboards · MISP/CTI · story sync"]
        managers["Managers<br/>auth · queue RQ cron · database · realtime publisher · telemetry"]
        auth --> api --> service --> managers
    end

    core -->|SQL and startup advisory lock| db[(PostgreSQL)]
    managers -.->|Enqueue and schedule jobs| queue[("Redis · RQ queues")]
    managers -->|Realtime events| centrifugo["Centrifugo"]
    core -->|Published reports and presenter templates| files[("Shared Core data volume")]
```

## Shared Validation

- Put intrinsic input types, defaults, required fields, constraints, normalization, and payload-only cross-field rules in `src/models/` Pydantic contracts. Prefer built-in types and `Field` constraints before custom validators; reuse those models at API/worker input boundaries.
- Keep permissions, database references/uniqueness, transactions, and runtime checks in services and persistence. Shared validators must not perform database/network I/O or import application code.
- Distinguish creation, partial-update, and response requirements when needed; do not tighten a response model to enforce creation rules.
- [Worker Parameters](worker-parameters.md) is the existing example of model-owned rules and schema-derived forms. Reuse supported schema constraints for frontend feedback; server-side validation remains authoritative for custom validators.

## API Boundaries

- User-facing frontend views must not import `models.admin` or use admin/config endpoints. Publishing reference data belongs in user-scoped `src/core/core/api/publish.py` endpoints and `src/models/models/product.py` models.
- Prefer frontend `DataPersistenceLayer`; direct `CoreApi()` calls are for raw responses, downloads/streams, or deliberate cache bypasses.
- Config/admin blueprints share constraint handling in `src/core/core/api/config.py`: rollback, then safe unique/not-null validation messages (400) or a logged static 500 for other integrity errors. PostgreSQL duplicate messages identify fields only when the constraint matches a known unique model column; unknown constraints use a generic duplicate message. SQLite uses structured constraint codes for duplicate/required-value messages, never parsed SQL or driver text. Pydantic errors use the shared formatter and rollback boundary. Endpoint catch-alls must let `IntegrityError` and `ValidationError` reach it; curated bot-index and attribute-option conflicts retain their domain message. Coverage: `src/core/tests/unit/test_config_integrity_errors.py` and admin configuration API tests.

## Persistence and Datetimes

- SQLAlchemy 2.1 session execution requires executable statements: wrap standalone EXISTS in SELECT and never pass a legacy ORM Query to `execute`. Use explicit `.subquery()` when placing a `Select` in a FROM clause. `BaseModel.get_filtered_count` removes sorting/pagination before wrapping the filtered query, retaining grouping and HAVING. Model query coverage is in `src/core/tests/unit/test_model_queries.py`.
- Use plain `.distinct()` to deduplicate complete model rows across SQLite/PostgreSQL; `.distinct(column)` is the deprecated PostgreSQL-only DISTINCT ON API. `OSINTSource.get_all_for_collector` joins a unique task primary key and needs no DISTINCT.
- SQLAlchemy 2.1 types result columns individually. Use directly imported `sqlalchemy.select` for typed multi-column queries and row mappings for named aggregate columns; `.tuples()` is deprecated.
- Core's naive persisted datetimes represent UTC. Store UTC clock values, preserve that interpretation during serialization, and normalize incoming Assess/story/news timestamps through `src/models/models/assess.py`. Never persist local `datetime.now()` values in naive columns.

## Database migrations

- **Never migrate SQLite.** Schema upgrades and legacy data backfills apply only to PostgreSQL. This rule includes one-off scripts and startup code. Core's [migration manager](../../src/core/core/managers/db_migration_manager.py) skips SQLite for both marking and applying Yoyo migrations.
- New tables are created from metadata by `src/core/core/managers/db_manager.py`; do not add migrations for them.
- Follow the [release upgrade sequence](../user/getting-started/10_maintainance.md#standard-image-upgrade).
- For existing-table changes/deletion, compare with `master`; do not migrate temporary unmerged changes.
- Launch core once to bootstrap the current database before a migration. If the latest migration is only marked applied, undo/unmark it before reapplying.
