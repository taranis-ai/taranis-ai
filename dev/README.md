# Taranis AI Development setup

## Easy Mode

The automated setup supports macOS, Ubuntu, and Debian 13. macOS requires Homebrew; the setup uses Podman for containers. The bootstrap downloads pinned uv and Ruff installers and verifies their SHA-256 checksums before execution.

Clone Repository

```bash
git clone git@github.com:taranis-ai/taranis-ai.git
cd taranis-ai
```

### Start development

```bash
./dev/start_dev.sh
```

`start_dev.sh` creates missing component `.env` files from `dev/env.dev` but never overwrites existing ones. If you have `.env` files from an older setup, remove any `?protocol=2` query parameter from `REDIS_URL`; it is no longer needed.

### HRAG development services

For host-run services, start the databases in a separate Compose project. Put `POSTGRES_PASSWORD` and a random `HRAG_FALKORDB_PASSWORD` (`openssl rand -hex 32`) in `~/.config/taranis/hrag.env` with mode 0600. From the repository root run

```bash
export TARANIS_DATABASE_PORT=127.0.0.1:55432
hrag_compose() {
  podman-compose --env-file "$HOME/.config/taranis/hrag.env" -p taranis-hrag \
    -f dev/compose.yml -f dev/compose.hrag.yml "$@"
}
hrag_compose up -d --no-deps database falkordb
```

Set `CHAT_ENABLED=true` and `HRAG_ENABLED=true` on Core and frontend. Configure Core with `DB_URL=127.0.0.1:55432`, `HRAG_FALKORDB_URL=redis://127.0.0.1:6380` and matching database passwords (`DB_PASSWORD`, `HRAG_FALKORDB_PASSWORD`). Restart both processes. For existing Alpine data, restore a logical dump into the new volume. Follow the [HRAG provider and indexing setup](../docker/README.md#hybrid-retrieval-hrag). To stop the databases, run `hrag_compose stop database falkordb`.

### Create sample data

Sign in as an administrator (the default User role cannot manage OSINT sources) and go to **Settings** → **OSINT Sources** → **Curated sources**. Select your preferred lists and click **Add selected lists**, then go back to **OSINT Sources** and hit the button **Collect all**.

### Stop development


Stop docker container
Note to podman users: Use `podman-compose` instead of `docker compose`

```bash
docker compose -f dev/compose.yml down -d
```

Stop all tmux sessions belonging to taranis

```bash
tmux kill-session -t =taranis
```


## Hard Mode

Install pre dependencies:

* git
* tmux
* deno
* build-essential
* [podman](https://podman.io/docs/installation) or [docker](https://docs.docker.com/engine/install/)

If using docker make sure to allow running it as [non-root user](https://docs.docker.com/engine/install/linux-postinstall/)
if using podman make sure to also install `podman-compose` and `podman-docker`

Starting from the git root:

```bash
cd $(git rev-parse --show-toplevel)
```

Copy env.dev to worker and core and set up the core Flask port

```bash
cp dev/env.dev src/worker/.env
cp dev/env.dev src/core/.env
echo "FLASK_RUN_PORT=5001" >> src/core/.env
```

Copy env.dev to frontend and set the frontend Flask port

```bash
cp dev/env.dev src/frontend/.env
echo "FLASK_RUN_PORT=5002" >> src/frontend/.env
```

Start support services via the dev compose file

```bash
docker compose -f dev/compose.yml up -d
```

This starts local Redis without authentication and a pinned Centrifugo instance. Its client and authenticated admin UI port is available at `http://localhost:8001` and binds to all host interfaces, while its API and health port `9000` remains loopback-only. The development admin password defaults to `admin`; override `CENTRIFUGO_ADMIN_PASSWORD` and `CENTRIFUGO_ADMIN_SECRET` as needed.
If you override `TARANIS_CENTRIFUGO_PORT`, update the realtime upstream in your installed Nginx configuration too. Existing setups must recopy `dev/nginx.conf`, validate with `nginx -t`, and reload Nginx after updating the Compose service.
Queue state is not persisted across local Redis restarts in this dev setup.
Browsers connect through the local NGINX ingress at `http://local.taranis.ai/sse`.
Centrifugo reaches Core through `host.containers.internal`, explicitly mapped to the host gateway for Docker and Podman; set `TARANIS_CORE_PORT` when Core does not use port `5001`.
When `/sse` is unavailable, the browser retries eight times with exponential backoff and then requires a page reload; an internal connect-proxy error does not display a data-change notice.

The development stack starts without a model server. To try LLM-backed features, follow [Run a local model with llama.cpp](../docs/user/getting-started/08_local-llm.md).

If you previously ran the bundled dev model, use `docker ps --filter label=com.docker.compose.service=llm-inference` to identify its development container and stop it by name to free port `8000`. Disable its `internal` endpoint in **Admin Settings > LLM Endpoints** if you had enabled it. Core preserves its saved state across restarts.

To start the optional Grafana LGTM telemetry stack as well:

```bash
docker compose -f dev/compose.yml --profile telemetry up -d
```

Grafana and OTLP ports bind to `127.0.0.1` only. Use an SSH tunnel for remote access.

Set `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318` in the core, frontend, and worker environments, then open Grafana at `http://localhost:3000`. The automated workflow bundles both steps:

```bash
WITH_TELEMETRY=1 ./dev/start_dev.sh
```

The automated workflow preserves profiles already set in `COMPOSE_PROFILES`.

Setup nginx.
Make sure the paths are correct. Some distributions use a different nginx configuration directory hierarchy and rely on `.conf` suffix.
Existing installed nginx configurations are not updated automatically when `dev/nginx.conf` changes. Public product publishing requires the active server block to include the tracked `/reports` proxy; recopy or update the installed configuration before validating that route.
Chat requires the tracked `/chat/` proxy with `proxy_read_timeout 660s` to cover the frontend's 600-second request timeout. Recopy the configuration and reload Nginx when updating an existing development setup.

For `IncompleteRead` or `ERR_CONTENT_LENGTH_MISMATCH`, check Nginx's error log for `proxy_temp` permission failures after mixing root/per-user instances. Match ownership to the worker shown by `ps -Ao user,comm | rg nginx`; for a Homebrew worker running as `nobody`, use `sudo chown -R nobody:admin "$(brew --prefix)/var/run/nginx/proxy_temp"`. Keep private permissions and proxy buffering enabled. No reload is needed; verify the failing response completes without new permission errors.

```bash
# Debian based example
sudo cp dev/nginx.conf /etc/nginx/sites-available/local.taranis.ai
sudo ln -s /etc/nginx/sites-available/local.taranis.ai /etc/nginx/sites-enabled/local.taranis.ai
sudo nginx -t && sudo systemctl restart nginx

# Red Hat based example
sudo cp dev/nginx.conf /etc/nginx/conf.d/local.taranis.ai.conf
sudo nginx -t && sudo systemctl restart nginx
```

Start a tmux session with multiple panes for the different processes:

```bash
# Start a new session named taranis with the first tab and cd to src/core
tmux new-session -s taranis -n core -c src/core -d

# Create the second tab and cd to src/frontend
tmux new-window -t taranis:1 -n frontend -c src/frontend

# Create the third tab and cd to src/worker
tmux new-window -t taranis:2 -n worker -c src/worker

# Optional: enable automatic collection and scheduled bots
# tmux new-window -t taranis:3 -n cron -c src/worker

# Create the fifth tab for rq-dashboard (optional, for monitoring)
tmux new-window -t taranis:4 -n rq-dashboard -c src/worker

# Attach to the session
tmux attach-session -t taranis
```

Or run `./dev/start_tmux.sh` for the core, Tailwind, frontend, and worker windows. Set `WITH_CRON_RQ=1` to also start cron and rq-dashboard:

```bash
WITH_CRON_RQ=1 ./dev/start_tmux.sh
```

### Pausing collection during development

The default `start_dev.sh` / `start_tmux.sh` workflow leaves automatic collection and scheduled bots off. Leave `WITH_CRON_RQ` unset and do not start `taranis-cron` manually. If cron is already running, stop that process (Ctrl-C in its terminal); restarting Core or the worker does not stop a separate cron process. This also pauses scheduled housekeeping.

Workers remain available for manual collection, previews, endpoint checks, and other user-triggered jobs. Already queued jobs and delayed retries can still execute, including their post-collection bots. Core's legacy `DISABLE_SCHEDULER` setting does not control the separate cron process.

To prevent this worker from executing collectors and bots altogether, set the following in `src/worker/.env` and restart the worker:

```dotenv
WORKER_TYPES=["Presenters","Publishers","Connectors","Misc"]
```

This also disables manual collection/previews and manual bot runs on that worker. Queued work remains pending, and other workers using the same Redis can still process it. Remove the override and restart the worker to restore all task types. Use `WITH_CRON_RQ=1` only when you want automatic scheduling as well.

In Core Tab:

```bash
# If venv isn't setup already
uv venv

# Activate venv
source .venv/bin/activate

# Install requirements
uv sync --all-extras --frozen --python 3.14 --no-install-package taranis-models
uv pip install -e ../models

# Run core
flask run
```

In Worker Tab:

```bash
# If venv isn't setup already
uv venv

# Activate venv
source .venv/bin/activate

# Install requirements
uv sync --all-extras --frozen --python 3.13 --no-install-package taranis-models
uv pip install -e ../models

# Run worker
uv run python start_dev_worker.py
```

In Frontend Tab:
If `deno` is not available, check the [install guide](https://docs.deno.com/runtime/getting_started/installation/)

```bash
deno install --allow-scripts

# Watch and rebuild tailwindcss
deno task tw:watch

# Bundle vendor libraries
deno task vendor:bundle

# If venv isn't setup already
uv venv

# Activate venv
source .venv/bin/activate

# Install requirements
uv sync --all-extras --frozen --python 3.14 --no-install-package taranis-models
uv pip install -e ../models

# Write the plotly.js asset for the charts (same step as in build_tailwindcss.sh; rerun after a plotly upgrade)
uv run --frozen python -c 'from pathlib import Path; from plotly.offline import get_plotlyjs, get_plotlyjs_version; Path(f"frontend/static/vendor/plotly-{get_plotlyjs_version()}.min.js").write_text(get_plotlyjs(), encoding="utf-8")'

# Run the frontend dev server
flask run
```

Taranis AI should be reachable on _local.taranis.ai_.

## Dependency updates

Dependency updates use [Renovate](https://docs.renovatebot.com/) with [`.github/renovate.json`](../.github/renovate.json). Each Python component explicitly selects the established Ruff rule baseline so a Ruff upgrade does not silently enable new rules; rule-set migrations should be reviewed separately.

## Development Redis


Development Redis disables RDB snapshots and AOF logging and mounts `/data` as RAM-backed `tmpfs`, so queue state is not persisted across restarts. Recreate it with `docker compose -f dev/compose.yml up -d redis` (Podman: `podman-compose -f dev/compose.yml up -d redis`) to apply the configuration.

Frontend caches refill on demand. With `WITH_CRON_RQ=1`, cron asks Core to restore recurring schedules after Redis loses state; with cron stopped, restart Core to rebuild them. Pending one-off jobs, retries, delayed MISP pushes, and unfinished bot chains are lost and must be rerun.

## Record the landing-page video

Run `./dev/record_workflow_video.py` from the repository root to record the full analyst workflow, including scripted Chat, and export one `taranis-walkthrough-video.webm`.
Install `uv` and `ffmpeg` first and use the normal Playwright/Compose test setup. The script prints the final absolute path on success.
See the [Playwright recording guide](../src/frontend/tests/playwright/README.md#record-the-landing-page-workflow) for output and pacing options.

## Optional local signoff

Run `./dev/testpipeline.sh` for audits, lint, unit tests, and fast frontend E2E on SQLite. Choose `--full-e2e` or `FULL_E2E=1` for all headless tests on disposable PostgreSQL, or `--skip-e2e` or `SKIP_E2E=1` to omit E2E. Both signoff scripts always run at least fast E2E and accept `--full-e2e`. See the [Playwright guide](../src/frontend/tests/playwright/README.md#run-headless-tests) for standalone runs.

PR CI uses fast E2E. After approval, the Compose smoke workflow checks the deployment and runs full E2E on a separate isolated stack. A manual source-build smoke run checks both as well. The published-images-only option starts one Core and the workers together using Compose from the revision recorded on the published Core image. Source builds also exercise replica startup.

This repo accepts either a successful `test and lint` workflow run or a successful local `gh signoff` on the current PR head commit. See [basecamp/gh-signoff](https://github.com/basecamp/gh-signoff/blob/main/README.md) for upstream details.

Setup:

```bash
gh auth login
gh extension install basecamp/gh-signoff
```

Workflow:

1. Commit the completed feature so the worktree is clean.
2. Run `./dev/test_push_signoff.sh` from the repository root. It prepares component environments, runs the complete local lint, unit test, and E2E pipeline, then pushes and calls `gh signoff` after validation passes.
3. If validation fails, fix and commit the problem, then run `./dev/test_push_signoff.sh` again. Every E2E run uses a fresh isolated Compose stack.
4. If you do not use local signoff, the normal `test and lint` GitHub Actions workflow remains the fallback path.

On macOS, the pipeline and worker startup script add Homebrew's library directory to `DYLD_FALLBACK_LIBRARY_PATH` so WeasyPrint can load GLib and Pango. For manual worker commands or `uv run pytest`, set it in the same terminal first:

```bash
export DYLD_FALLBACK_LIBRARY_PATH="$(brew --prefix)/lib${DYLD_FALLBACK_LIBRARY_PATH:+:$DYLD_FALLBACK_LIBRARY_PATH}"
```

If Pango is not installed, run `brew install pango` first (the automated setup installs it).

## Development Tools

### Python type checking

Run `uv run --frozen --all-extras ty check` inside a component directory. Each component uses its own Python environment and checks its application package and entry points. Tests, migrations and generated stubs are outside this scope.

ty infers return types for ordinary unannotated helpers and treats potentially unbound names as errors. Annotate async functions and generators explicitly.

Pre-commit checks the affected component. Changes to shared Models also check Core, Frontend and Worker. The local pipeline and CI check all four components.

### Branch development database

Run `./dev/db.sh EXISTING_LOCAL_BRANCH` outside the application's `taranis` tmux panes; close SQL clients first.
The script fetches master, refreshes its seeded template, switches branches, and recreates `taranis_dev`.
It clears the dedicated development Redis container; branch data and pending jobs are disposable.
Known application panes stop and restart automatically; Core applies branch migrations. Errors stop without rollback.
Uses the local Compose stack, default PostgreSQL credentials, and Core's `.env`; existing `taranis` data stays untouched.
Remove `SQLALCHEMY_DATABASE_URI` from Core's `.env` and unset inherited `DB_DATABASE`/`SQLALCHEMY_DATABASE_URI` before running.
The script rejects these overrides before stopping applications because an explicit URI takes precedence over `DB_DATABASE`.
Set `CONTAINER_CLI=docker` for Docker (default: Podman); `COMPOSE_PROJECT_NAME` selects the stack.
Copy `dev/db.sh` outside the checkout if you need to use it on branches without this script.

### Migration Test Harness

Run the harness with Podman or set `CONTAINER_CLI=docker`.

```bash
./dev/test_master_to_branch_migration.sh
./dev/test_master_to_branch_migration.sh 1.5.3
```

The [harness](test_master_to_branch_migration.sh) seeds a disposable PostgreSQL 18 database from the base ref (default `origin/master`). It restores the data into a renamed schema, sets `search_path`, and applies the current branch’s migrations there.

The [sample checks](migration_samples.py) compare IDs, titles, product/report type eligibility, and shared links to stories and news items against the pre-upgrade snapshot. Only nonblank legacy comments should reach the original story’s discussion.

Pytest then runs `tests/unit` by default. The single-source paging test uses the migrated database. Standard Core fixtures use isolated SQLite.

Useful options:

```bash
BASE_REF=master ./dev/test_master_to_branch_migration.sh
KEEP_MIGRATION_TEST_DB=1 ./dev/test_master_to_branch_migration.sh
PYTEST_TARGET=tests ./dev/test_master_to_branch_migration.sh
CONTAINER_CLI=docker BASE_REF=1.5.3 ./dev/test_master_to_branch_migration.sh
```

`KEEP_MIGRATION_TEST_DB=1` leaves the temporary worktree and PostgreSQL container running for inspection. Do not point this harness at shared or production databases.

CI tests approved schema changes against the latest stable release. For production, follow the [upgrade sequence](../docs/user/getting-started/10_maintainance.md#standard-image-upgrade).

### RQ Cron Scheduler

The development setup includes an **RQ Cron Scheduler** that automatically enqueues recurring jobs based on database schedules. It:

* Monitors OSINT sources and bots with cron schedules in the database
* Automatically enqueues collection and bot tasks at their scheduled times
* Picks up definition changes from Redis on each poll cycle

When using `WITH_CRON_RQ=1 ./dev/start_tmux.sh`, the cron scheduler is started in window 4.

**Manual start:**
```bash
cd src/worker
uv sync --all-extras --frozen --python 3.13 --no-install-package taranis-models
uv pip install -e ../models
uv run --no-sync --frozen taranis-cron
```

**Updating schedules:**
When you update a source/bot schedule in the database (via the UI or API):
1. The change is immediately saved to the database
2. Core updates the cron definition in Redis
3. The cron scheduler picks up the change on the next poll cycle

Scheduler and My Tasks use current, uncached reads on realtime events. Tab navigation replaces one Scheduler content panel, preserving the current query during refresh. Continuous events are throttled with a final refresh, and acknowledged reconnects recover missed changes. Failed refreshes show an error notification while retaining the current table/cards. When realtime is unavailable, use the visible Refresh control. Cron sends one task-change notice per batch and renews its leadership lease before each enqueue. Core also batches notices during bulk cron reconciliation, source/bot registration, source import/curated loading/deletion, Collect All, and word-list gathering, so publisher outages do not add a network timeout for every item.

Core broadcasts task hints to all affected owner channels in one request, alongside one scheduler broadcast. Queue Failures batches Redis job reads. Scheduler completion notices exclude endpoint probes and retain the newest 500 observations per tab; older unresolved observations are discarded without announcing completion.

Dependent jobs remain visible in Scheduled Jobs and My Tasks while RQ moves them from the deferred registry to the queue.

### RQ Dashboard

The development setup includes [rq-dashboard](https://github.com/Parallels/rq-dashboard) for monitoring RQ workers and jobs. It provides:

* Real-time view of queues, workers, and jobs
* Job details including arguments, results, and tracebacks
* Ability to cancel jobs, requeue failed jobs, and empty queues

When using `WITH_CRON_RQ=1 ./dev/start_tmux.sh`, rq-dashboard is started on port **9181** in window 5.

Access it at: http://localhost:9181

**Manual start:**
```bash
cd src/worker
./install_and_run_rq_dashboard.sh
```

## Technology stack

### Backend

* Python: Used for the core backend services including [REST API](../src/core/README.md).
* RQ (Redis Queue): For managing asynchronous tasks and [worker processes](../src/worker/README.md).

### Frontend

The frontend is served by the [Flask & HTMX REST frontend](../src/frontend/README.md).

### Support Services

* PostgreSQL: As the primary database.
* Redis: For message brokering and job queue management (via RQ).

### DevOps and Deployment

* Docker: For containerization.
* docker-compose: For managing multi-container Docker applications.
* OpenTelemetry and Grafana LGTM: For request, RQ job, and metric observability.
* Sentry: For error monitoring.
* CI/CD: GitHub Actions

## Bot execution and troubleshooting

NER uploads each completed item's tags through the existing worker tag update API, preserving existing tags and earlier results if a later item fails. Task errors distinguish execution deadlines (`EXECUTION_TIMEOUT`), provider request timeouts (`REQUESTS_TIMEOUT`), invalid output, and failed uploads.

Core's default RQ execution budget is 1800 seconds (30 minutes); explicit `RQ_DEFAULT_JOB_TIMEOUT` or bot `EXECUTION_TIMEOUT` overrides still apply. Pipelines sum bot budgets with 20% headroom. Job deadlines immediately requeue the same bot/pipeline job from private Redis checkpoints; completed LLM calls and NER uploads are skipped. Three consecutive deadlines without progress produce a final failure; request timeouts do not automatically retry. Check Active Jobs and worker logs during continuation, then My Tasks for the final outcome. Restart Core and workers to load changes when auto-reload is unavailable. Jobs already queued keep their old deadline, and runs created before checkpoint support cannot recover their earlier in-memory progress.

Open **Scheduler > Completed Runs** for individual terminal outcomes across manual and background jobs. Filter by outcome or search by task/job ID; successful jobs remain visible after leaving Active Jobs and after Redis expires their results. Committed pipelines record each bot step separately, updating its Last Run, Last successful run, and error badge only when the entire result transaction succeeds. The former aggregate Execution History is available as **Worker Summary**. Previously saved pipeline results are not automatically backfilled into bot history.

For failed jobs, open **Scheduler > Queue Failures > View Error**. The dialog distinguishes execution deadlines from LLM request failures, shows the actual job budget and attempt count, and includes checkpointed bot/progress information when available. Older runs explicitly report missing checkpoints. Use the displayed job ID to find technical diagnostics in worker logs; raw exception messages and private provider/configuration data are not shown in the browser.

With `DEBUG=true`, newly created endpoints and saved endpoints without an explicit state default to **Disabled**. Disabled endpoints skip health checks and pause Chat and bot scheduling (cron, collector chains, dependent pipelines, and manual runs). Saved states survive restarts. Production defaults to enabled. Jobs already running keep their starting configuration.
