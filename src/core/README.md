# Taranis AI Core

Core could be called the "backend" of Taranis AI.

It offers API Endpoints to the Frontend, is the sole persistence layer (via SQLAlchemy) and schedules tasks via RQ (Redis Queue).

## Requirements

* Python version 3.14 or greater.
* SQLite or PostgreSQL
* Redis (unless `QUEUE_ENABLED=false`)

## Installation

Use the prebuilt container image from <https://github.com/orgs/taranis-ai/packages/container/package/taranis-core>

Or create a local setup for which it's recommended to use a uv to setup an virtual environment.

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
uv venv
```

Source venv and install dependencies

```bash
source .venv/bin/activate
uv sync --all-extras --frozen --python 3.14 --no-install-package taranis-models
uv pip install -e ../models
```

This local-development setup intentionally uses the checked-out `../models` package.
Release/container builds still use the packaged `taranis-models` from the lockfile via `uv sync --frozen`.

## Usage

```bash
taranis-ai
```

Production (`DEBUG=false`) enables Secure JWT/CSRF and session cookies plus browser security headers. Serve browser traffic over HTTPS, keep DEBUG aligned with frontend, and use `DEBUG=true` only for isolated HTTP development.

## News item attachments

News item details and revisions include attachment metadata. Fetch the original bytes with
`GET /api/assess/attachments/{id}`. Core checks current story and source access on each request.
Only validated JPEG, PNG and WebP images display inline. Collectors still submit `captured_images`.

## Optional Queue

`QUEUE_ENABLED=true` is the default. Core requires a working Redis connection at startup
when queues are enabled; connection failures stop startup.

Set `QUEUE_ENABLED=false` explicitly to run core without the queue Redis service.
Core skips queue initialization and scheduling, and `/api/health` reports broker and
workers as `n/a`. Queue-backed actions are unavailable (HTTP 503); persisted data and
ordinary API operations remain available. Analyst Chat turns also require Redis for
coordination and are unavailable in this mode. PizzINT runs without its Redis cache.

Connector pulls return the queue response directly: HTTP 200 means the connector was
scheduled, not that collection completed. Connector pulls and news-item URL fetches
return HTTP 503 when queues are disabled.

Frontend cache invalidation also skips the queue Redis connection in this mode. To keep
an independent cache, set `CACHE_REDIS_URL` explicitly. For a deployment with no Redis
at all, also disable frontend caching (`CACHE_ENABLED=false` on frontend) and Redis-backed
realtime (`REALTIME_ENABLED=false` on core and frontend). Stop existing workers and the
cron scheduler when disabling queues: this setting does not stop separate processes or
remove their existing Redis jobs. Re-enable the setting and restart core with its normal
initial setup to reconcile schedules.

## Operational CLI

The core image also includes `taranis-cli` for direct administrative fixes from the core container.

Set a local database-auth password for an existing user:

```bash
docker exec -it core taranis-cli set-password admin
read -rsp "New password: " PASSWORD
printf '\n'
printf '%s\n' "$PASSWORD" | docker exec -i core taranis-cli set-password admin --password-stdin
unset PASSWORD
kubectl exec -it deploy/core -- taranis-cli set-password admin
```

Replace an existing user's roles. Role arguments are exact role names or role IDs:

```bash
docker exec -it core taranis-cli set-roles user Admin
kubectl exec -it deploy/core -- taranis-cli set-roles user Admin User
```

`set-roles` replaces the user's full role list. Prefer the interactive prompt or `--password-stdin` for passwords so secrets do not land in shell history.

## Story revisions

When grouping stories, Core checks current source write access and TLP clearance for every selected story and its items. A permission change can block grouping with HTTP 403 even when the story revisions still match.

Collection, bots, report edits, forced source deletion, and reordering check and advance story revisions atomically. Multi-story writes proceed in ID order. Reload after HTTP 409. [Revision access](../../docs/agents/rbac-acl.md) requires current story access and clearance for the snapshot’s story and items.

[Forced source deletion](../../docs/agents/osint-source-management.md) clears linked Product renders. Published copies remain public.

## Frontend Cache Invalidation

Core owns frontend cache invalidation for write operations.

* `src/models/models/cache_contract.py` holds the shared cache defaults and key helpers used by both core and frontend
* `CACHE_ENABLED=true|false` toggles frontend-cache invalidation support in core
* `CACHE_REDIS_URL` optionally overrides the Redis URL used for frontend cache invalidation
* `CACHE_REDIS_PASSWORD` optionally overrides the Redis password used for frontend cache invalidation
* `RQ_DEFAULT_JOB_TIMEOUT` sets the default RQ job execution timeout in seconds for queues created by core (default: `1800`, 30 minutes). Explicit environment overrides and bot `EXECUTION_TIMEOUT` values take precedence; queued jobs retain their original deadline.
* when the cache-specific settings are unset, core falls back to `REDIS_URL` and `REDIS_PASSWORD`
* unit tests keep cache disabled by default through `build_config_overrides`
* admin configuration writes under `/api/config/*` currently invalidate the full frontend cache by design
* the manual invalidation endpoint is `POST /api/admin/cache/invalidate`
* `/api/assess/filter-lists` builds filter options from current database state on request; frontend caching may cache that response by user

## Audit Logging

Core writes v1 audit events as JSON lines to stdout.

* `AUDIT_LOG_ENABLED=true|false` toggles audit logging; it defaults to `true`
* audit events are emitted for human JWT-authenticated `POST`, `PUT`, `PATCH`, and `DELETE` API requests
* `/api/auth/login` is audited without a JWT actor and records only the attempted username and response status
* audit records include timestamp, method, path, endpoint, status, user id, username, organization id, client IP, and route ids
* client IP is read from Flask's trusted `request.remote_addr`; proxy middleware must normalize it before audit logging runs
* request bodies, passwords, tokens, connector secrets, story content, and before/after values are not logged
* API-key-only worker and bot routes, ordinary `GET` reads, and `GET` export endpoints are not audited in v1
* audit retention, search, and forwarding belong to the deployment log collector

## Health Endpoints

Core exposes two unauthenticated endpoints for monitoring:

* `/api/isalive` is a fast liveness probe for checking whether the API process responds.
* `/api/health` is the readiness and dependency health endpoint for database, broker, and workers where applicable.

`/api/health` returns `200` when all required services are healthy and `503` when a required dependency is down. In local or test environments using an in-memory broker, broker and worker checks are reported as `n/a`.

## API Error Responses

Core API handlers return JSON responses for structured payloads. Unexpected failures should be logged server-side and exposed to clients as generic error messages, not raw exception text or stack traces. Keep public validation messages only when clients need them to correct a submitted value.

## Development Setup

It is best to follow the [dev setup guide](../../dev/README.md)

### 0. Read the documentation

* [Flask](https://flask.palletsprojects.com)
* [SQLAlchemy](https://www.sqlalchemy.org/)

### 1. Setup Database

Set SQLAlchemy to use a temporary SQLite database.

```bash
export SQLALCHEMY_DATABASE_URI="sqlite:////tmp/taranis.db"
```

### 2. Start Flask

Run the Flask development server:

```bash
./install_and_run_dev.sh
```

This will start the Flask server and run the frontend service at `http://localhost:5000`.

### 3. Test

To run the unit tests just call:

```bash
uv run --no-sync --frozen python -m pytest tests/unit
```

Frontend-owned end-to-end tests now live in [../frontend/tests/playwright/README.md](../frontend/tests/playwright/README.md).
