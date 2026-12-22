# Quick project reference

## Prerequisites

- [Docker](https://docs.docker.com/engine/install/)
- [docker-compose](https://docs.docker.com/compose/install/) >= 2
- (Optional) [Vim](https://www.vim.org/) or other text editor - for configuration and development

Please note it is important to use the abovementioned version of
`docker-compose` or newer, otherwise the build and deploy will fail.

## Deployment

Clone via git

```
git clone --depth 1  https://github.com/taranis-ai/taranis-ai
cd taranis-ai/docker/
```

## Configuration

Copy env.sample to .env

```
cp env.sample .env
```

Edit `.env` and replace the default credentials.

### Optional services

The default `compose.yml` starts neither FalkorDB nor bundled inference. Set `COMPOSE_PROFILES` in your private `.env` to include either service in pulls and restarts. For example, use `COMPOSE_PROFILES=falkordb,llm-inference` for both. For a single invocation, pass `--profile falkordb` or `--profile llm-inference` before `up`.

The `falkordb` profile requires `HRAG_FALKORDB_PASSWORD` (generate with `openssl rand -hex 32`). It starts a private graph database with persistent storage. For Chat indexing, use the HRAG overlay below.

### Hybrid retrieval (HRAG)

The overlay requires the `falkordb` profile, adds dedicated indexing workers and switches to PostgreSQL 18 with pgvector. Core needs permission to install `vector`.

The overlay's PostgreSQL image is Debian-based, while the default `postgres:18-alpine` image is not. Alpine and Debian sort text differently, so never start the overlay on an existing Alpine `database_data` volume: PostgreSQL starts without error, but text indexes stop matching their rows. Move the data with a logical dump instead:

1. Run `database/backup.sh` and keep the printed backup directory.
2. Run `docker compose down` and `docker volume rm <project>_database_data`.
3. Complete the `.env` settings below and add `COMPOSE_FILE=compose.yml:compose.hrag.yml`. Run `database/restore.sh --database <backup_dir>`; it initializes the fresh volume with the overlay's image. Keep the backup until the restored data is verified.

The same steps move data from an older PostgreSQL major version.

Add `falkordb` to `COMPOSE_PROFILES` in the private Compose `.env`. Set `CHAT_ENABLED=true` and `HRAG_FALKORDB_PASSWORD` (`openssl rand -hex 32`), then run

```bash
docker compose -f compose.yml -f compose.hrag.yml up -d
```

1. In **Admin Settings → LLM Endpoints**, assign Chat, embeddings, graph planning and extraction. Optional relationship verification needs realtime Decisions.
2. In **Admin Settings → Chat**, set chunking, retrieval limits and the indexing interval (60 minutes by default, 0 for manual). Run topic classification first for topic-specific extraction. Select **Start indexing**. If scheduling fails, save the interval again.
3. Check failures before activating a replacement. An all-failed generation cannot activate. A generation with no stored passages cannot replace a searchable embedding index. Verify graph and passage citations in Chat.

**Start indexing** also rebuilds an empty FalkorDB from saved extractions. **My Tasks** shows when Core processes the manual request. Check progress in **Admin Settings → Chat**. Keep a worker on the `misc` queue. Its maintenance pass resumes unfinished work even in manual mode.

Graph extraction, repair and all verification batches share 600 seconds per item. If they exceed that budget, the worker discards partial results and marks the item failed. Reprocess the generation after addressing the delay. Run matching Core and Worker versions.

Core skips inference and marks an item failed if its vectors could exceed `MAX_CONTENT_LENGTH` (50 MiB by default) or its embedding requests could exceed 600 seconds. Each batch of up to 32 chunks counts as one full endpoint timeout, leaving 120 seconds for the worker to claim the item and submit results. Increase chunk size or lower the indexed content limit, then start indexing again. If you only change the endpoint timeout, reprocess the generation.

### Settings preseeding

Before the first startup, pass `PRE_SEED_SETTINGS` to the core container as a flat JSON object using the keys stored in Admin Settings. Any subset (or all settings) can be supplied; omitted keys retain their built-in defaults. The shipped Compose files (including load, minimal, PPN, and Tor variations) forward this variable from your shell or `.env`, defaulting to `{}`. For example, add this line to `.env`:

```dotenv
PRE_SEED_SETTINGS='{"default_timezone":"Europe/Vienna","rss_collector_max_entries":100,"default_bot_lookback_days":0,"onboarding_enabled":false}'
```

For a directly launched core process, export the same JSON value as `PRE_SEED_SETTINGS`. For Kubernetes, set `PRE_SEED_SETTINGS` in `deploy/kubernetes/00-config.yaml`; for Helm, set `config.preSeedSettings` to the same JSON string. These ConfigMap values must not contain credentials; inject credential-bearing seeds into the core environment through a Secret instead.

Preseeding applies only when the persistent settings row does not exist. Restarts and upgrades preserve saved settings, including administrator edits; they do not merge newly supplied seed keys into an existing row. An empty object `{}` or an unset variable uses normal defaults. Use a JSON object, not the API's `{"settings": {...}}` wrapper. Invalid JSON and non-object values are rejected during configuration loading. Timezone, entry-limit, lookback, and onboarding values use the existing settings validators during initialization.

Onboarding defaults to enabled. Set `PRE_SEED_SETTINGS='{"onboarding_enabled":false}'` to disable it during initialization; the value is copied to existing users. After initialization, use Admin Settings to change values. Removing the variable does not undo persisted settings; no database migration is required.

### Bundled LLM inference

To keep bundled inference, add `llm-inference` to `COMPOSE_PROFILES` before upgrading. To retire it, run `docker compose stop llm-inference` before removing the profile. `--remove-orphans` leaves the container running.

The `llm-inference` profile provides private inference at `http://llm-inference:8000/v1` using Chat Completions. The CPU image `ghcr.io/taranis-ai/gemma4-e4b-gguf:cpu` includes the model and supports amd64 and arm64. Allow several minutes for startup and enough RAM for the model and 8192-token context. Kubernetes requests 6 GiB and limits usage to 12 GiB.

Core disables `internal` when the profile is absent and the service name does not resolve. It preserves saved settings and assignments. Restart Core after switching profiles with CLI flags so it checks the service name again. Set `LLM_INFERENCE_IMAGE` to use another image and leave the endpoint model blank to use that image's default model.

Set `LLM_INFERENCE_API_KEY` in the private `.env`; Core and inference share it. Restart both after rotation. Blank disables authentication and clears the stored internal key.

In **Admin Settings → LLM Endpoints**, assign providers for [Chat](../docs/user/admin/chat.md) and [bots](../docs/user/getting-started/08_llm-bot.md). Before upgrading, review [topic classification](../deploy/README.md#topic-classification-upgrade) and [sentiment](../deploy/README.md#sentiment-decisions-upgrade).

Health checks contact every enabled provider, including unassigned ones. HTTP sends credentials and request content without encryption. Use HTTPS across untrusted networks. Keys are stored in the database, so protect access and backups.

When updating, remove retired bot containers and verify a job for each configured LLM feature:

```bash
docker compose pull
docker compose up -d --remove-orphans
docker compose ps
```

Keep a database backup and previous images/configuration for rollback. See [deployment upgrade notes](../deploy/README.md#shared-llm-endpoint-upgrade).

## Startup & Usage

### Scaling Core

Run `docker compose up -d --wait --scale core=2` to serve frontend and worker traffic through the same `core` service. When scaling a running stack, use `docker compose exec ingress nginx -s reload` to refresh Nginx's Core addresses. In Compose, use a trailing slash in `TARANIS_BASE_PATH` for subpath deployments (for example, `/q/`). The raw Kubernetes frontend and workers derive their Core URL from the normalized base path and `TARANIS_CORE_HOST`. For a subpath, also set the Centrifugo connect proxy endpoint to the corresponding Core API path.

Run matching Core images and configuration against the same writable PostgreSQL database and Redis. Core takes a transaction-scoped PostgreSQL advisory lock during startup. The first replica initializes or upgrades the database and records the installed build. Later starts of that build skip migrations, including after a full stop. An empty Redis triggers schedule recovery and startup preserves queued jobs. For an incompatible schema upgrade, drain workers and stop old replicas before starting the new build.

Core uses its installed package version as the build identifier. Give each changed custom image a distinct version and deploy the same image to every replica. The build script derives the version from the Git tag or commit. For uncommitted changes, set it explicitly, for example `BUILD_VERSION=1.5.4.dev1 ./docker/build_container.sh core`.

All replicas still need the same published reports and editable presenter templates in `core_data`. The default Kubernetes ReadWriteOnce volume restricts the pods to one node. For multiple nodes, use storage writable from each node. Allow PostgreSQL connections for concurrent starters and for the migration and seed connections in addition to the serving pools. See [PostgreSQL tuning](#postgresql-tuning).

### Redis without persistence

All bundled Redis services disable RDB snapshots (`save ""`) and the append-only
log (`appendonly no`). `/data` uses a RAM-backed `tmpfs`, replacing the old
`redis_data` volume and preventing old snapshots from being loaded. PostgreSQL
and `core_data` remain persistent.

[Story transfers](../docs/large-file-transfers.md) share this Redis and the existing
`misc` queue. Keep `Misc` in at least one worker's `WORKER_TYPES` when customizing Compose.
Core defaults to two active files (`TRANSFER_MAX_FILES`) of up to
512,000,000 bytes each (`TRANSFER_MAX_BYTES`) for 24 hours from creation
(`TRANSFER_TTL_SECONDS=86400`). Just before commit, Core drops the upload bytes
and gives recovery metadata a fresh TTL. Task results expire one TTL after
they are saved. Budget more than the 1.024 GB payload maximum
for Redis allocation overhead, clients, queues and caches. Set the same limits
on all Core replicas. Reduce the limits before rollout on smaller hosts.
With multiple slots, one owner's uploads can occupy at most all but one.
A busy transfer can delay other jobs on a single worker. Setting
`TRANSFER_MAX_FILES` below the number of workers serving `misc` reduces
contention. All jobs on this queue still share worker capacity.
Allow 8,000,000-byte requests through the proxy, frontend and Core for large uploads.
Core also limits how much UTF-8 JSON it reads to finish one record using
`MAX_CONTENT_LENGTH` (50 MiB by default), including parser read-ahead.
Roll out matching Core, worker and frontend images together. Finish transfers
before rollback. If a connection drops during import, check Assess before
submitting the file again.

Core rebuilds source, bot, and housekeeping schedules from PostgreSQL when deploying a new build or recovering missing Redis state.
With matching Core and worker images, cron also requests a rebuild when Redis is
empty, retries through Redis/Core outages, and resumes from the next scheduled
run. If Redis retains its data through a connection outage, unchanged schedules
keep their saved run times and cron can process jobs that became due. Endpoint
checks and empty word-list downloads are refreshed. Frontend caches
refill on demand. PostgreSQL retains token revocations and ordinary task results.
Temporary file transfers and their results expire in Redis.

After a collector stop, Resume checks that Redis confirms the stop and that active
runs have ended. If Redis lost its data, verify all earlier collector workers have
finished or restarted, then select **Confirm interruption** before Resume. Waiting jobs may stay queued and will skip collection. See the
[collector controls](../docs/user/admin/osint-sources.md#stop-or-resume-collection).

Pending one-off jobs, delayed MISP pushes, retries, and unfinished bot chains are
disposable and lost when Redis restarts. Let important work finish before an
upgrade and rerun interrupted actions afterward. After an empty Redis restart,
cron resumes at the next scheduled occurrence.

Apply the updated Compose file and matching published Core/worker images:

```bash
docker compose pull
docker compose up -d --wait
docker compose ps
docker compose exec -T redis sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli --raw CONFIG GET save appendonly'
```

Verify an empty `save` value and `appendonly` set to `no`, then check the Scheduler
for restored schedules and healthy workers. Existing `redis_data` volumes are
left untouched and unused; do not run `docker compose down -v`, which would also
delete PostgreSQL and application data. Keep the previous images and Compose file
for rollback. Older Core/worker images require a Core restart after Redis loses
state; avoid restoring stale queue files that could replay old publishing jobs.

Start-up application

For an existing PostgreSQL 14–17 installation, follow the [database upgrade procedure](#upgrade-the-bundled-postgresql-database-to-18) before starting the updated Compose stack; a normal startup would create an empty PostgreSQL 18 volume.

```bash
docker compose up -d
```

The `core` healthcheck uses `/api/ready` to verify the built-in manual source and the configured queue broker. Compose starts collectors, workers, and cron after Core is healthy. Use `/api/health` for seed, worker, and endpoint diagnostics. Worker-related services use the packaged `taranis-worker-healthcheck` command for container health probes. Helm collector and worker readiness uses `--mode local-worker` to check the pod’s RQ registration for its configured queues.

**Note:** If you have development environment variables set (e.g., from sourcing `dev/env.dev`), unset `TARANIS_CORE_URL` for the Docker command to avoid configuration conflicts:

```bash
env -u TARANIS_CORE_URL docker compose up -d
```

Open `/frontend/` on the ingress host and port. For example, with `TARANIS_BASE_PATH=/q/`, open `/q/frontend/`.

### Upgrade the bundled PostgreSQL database to 18

The Compose database defaults to PostgreSQL 18. Its data lives in `database_data`, mounted at `/var/lib/postgresql`; the [official 18 image](https://hub.docker.com/_/postgres) stores the cluster below `/var/lib/postgresql/18/docker`. An existing PostgreSQL 14–17 `database_data` volume cannot be started with the 18 image.

Run [upgrade-database.sh](database/upgrade-database.sh) from the deployment directory where `docker compose` works. It uses the published [pgautoupgrade image](https://github.com/pgautoupgrade/docker-pgautoupgrade) in one-shot mode; no other scripts or running old server are required. It also works after `docker compose down` or when PostgreSQL 18 is restarting against an old cluster.

Configure Compose to use `postgres:18-alpine` and mount `database_data` at `/var/lib/postgresql`. Stop database clients outside Compose, then run:

```bash
./database/upgrade-database.sh
```

The script reads the resolved `database_data` volume name from Compose, including custom and external names. Automatic detection requires `jq`. You can pass an explicit volume name as an optional argument. If you downloaded the script directly into your deployment directory, use `./upgrade-database.sh` instead.

After confirmation, the script pulls the required database images, stops Compose without deleting volumes, writes and checks a private physical backup under `backups/postgres-before-18.*/database.tar.gz`, upgrades the volume, restarts Compose with readiness checks, and verifies PostgreSQL 18. It prints the backup path. The upgrade runs without network access or a Docker socket mount, and preserves existing database roles and passwords. The `core_data` volume is unchanged. Keep the backup: upgrading modifies the database volume in place and removes the old cluster. Never use `docker compose down -v` here.

The script defaults to database user/name `taranis`. For customized deployments, pass the existing `DB_USER` and `DB_DATABASE` values explicitly. Use `UPGRADE_IMAGE=pgautoupgrade/pgautoupgrade:18-trixie` for a Debian-based source cluster; the bundled deployment uses Alpine. For example:

```bash
DB_USER=analyst DB_DATABASE=intelligence ./database/upgrade-database.sh
```

If upgrading fails, retain the printed backup and leave Compose stopped. For rollback, set `UPGRADE_BACKUP` to that archive and extract it into a **fresh** named volume:

```bash
UPGRADE_BACKUP=/path/to/backups/postgres-before-18.XXXXXX/database.tar.gz
docker volume create taranis_database_recovery
docker run --rm -i --network none \
  --mount type=volume,src=taranis_database_recovery,dst=/data \
  busybox tar -xzf - -C /data . < "$UPGRADE_BACKUP"
```

Set the Compose `database_data` volume's `name` to `taranis_database_recovery`, revert the database image to its original PostgreSQL major and distribution, and restore the old mount at `/var/lib/postgresql/data`. Start Compose with `docker compose up -d --wait` and verify the original server version and application data. Keep the failed upgrade volume until recovery is verified. This archive is a physical backup; `database/restore.sh` accepts logical dumps and cannot restore it.

## Public reports

Products published with a `TARANIS_PUBLISHER` preset are stored in the `core_data` volume under `/app/data/published-reports`. Their stable URL is `http://<url>:<TARANIS_PORT>/reports/<product-id>` and intentionally requires no authentication. Republishing a product replaces the file at the same URL.

## Development

See the [development guide](../dev/README.md) for a quick way to get a development environment running.

## Release gate tests

Before tagging or publishing a release, run the release gate against the already published `:latest` images from `ghcr.io/taranis-ai`:

```bash
./docker/run_release_gate_tests.sh
```

The default gate runs the PostgreSQL TLS multiprocess smoke test and then the load test. To rerun one gate:

```bash
./docker/run_release_gate_tests.sh postgres-tls
./docker/run_release_gate_tests.sh load
```

The same gate is available as the manual GitHub Actions workflow `Release gate tests`. It does not build application images. It pulls `ghcr.io/taranis-ai/taranis-core:latest`, `ghcr.io/taranis-ai/taranis-frontend:latest`, `ghcr.io/taranis-ai/taranis-ingress:latest`, and `ghcr.io/taranis-ai/load-test:latest`.

Useful overrides:

```bash
DOCKER_IMAGE_NAMESPACE=ghcr.io/taranis-ai TARANIS_TAG=latest ./docker/run_release_gate_tests.sh
LOCUST_USERS=10 LOCUST_SPAWN_RATE=2 LOCUST_RUN_TIME=10m ./docker/run_release_gate_tests.sh load
```

The load gate seeds synthetic stories and reports before Locust starts. Failed Locust flows are reported but do not fail the release gate; setup and runner errors remain fatal. Load-test artifacts are written to `$LOAD_ARTIFACT_DIR` when set, otherwise to a temporary directory. The GitHub Actions workflow uploads those reports together with its captured release-gate output.

## PostgreSQL TLS multiprocess smoke test

To verify that the `core` service works with PostgreSQL TLS and multiple Granian workers:

```bash
./docker/test_core_postgres_tls_multiprocess.sh
```

The script pulls the configured `taranis-core` image, starts only `database`, `redis`, and `core`, requires PostgreSQL TLS, probes `/api/health`, checks for SSL worker failures, and cleans up its containers and volumes.

For Podman-compatible environments, use an existing image and pass the compose command explicitly if needed:

```bash
CONTAINER_CLI=podman COMPOSE_CMD="podman compose" ./docker/test_core_postgres_tls_multiprocess.sh
```

## Initial Setup 👤

**The default credentials are `user` / `user` and `admin` / `admin`.**

Open `http://<url>:<TARANIS_PORT>/config/sources` and click [Import] to import json-file with sources (see below)

## Advanced monitoring

Taranis AI supports Sentry monitoring in `core` and `frontend`, plus OpenTelemetry monitoring in `core`, `frontend`, and RQ workers. It uses
[OpenTelemetry Flask instrumentation](https://opentelemetry-python-contrib.readthedocs.io/en/latest/instrumentation/flask/flask.html) for the web services.
Set `OTEL_EXPORTER_OTLP_ENDPOINT` to one OTLP/HTTP base URL. Taranis sends traces to `/v1/traces` and metrics to `/v1/metrics`; leaving the base endpoint unset disables OpenTelemetry.

Set `TARANIS_CORE_SENTRY_DSN` and `TARANIS_FRONTEND_SENTRY_DSN` independently to enable Sentry errors, tracing and trace-based profiling. An empty DSN disables Sentry for that service. The default Compose file supports three optional flags, all disabled by default.

- `SENTRY_ENABLE_LOGS` forwards Python logs at INFO and above. Review log content for sensitive data before enabling it.
- `SENTRY_SEND_DEFAULT_PII` enables automatic user information collection. Request bodies, cookies, headers, query parameters, SQL parameters and stack frame variables remain excluded from automatic collection.
- `SENTRY_ENABLE_DB_QUERY_SOURCE` adds source locations to eligible Core database spans.

Every Compose configuration includes an optional [Grafana OpenTelemetry LGTM](https://grafana.com/docs/opentelemetry/docker-lgtm/) service. Start the application and the bundled telemetry stack with:

```bash
OTEL_EXPORTER_OTLP_ENDPOINT=http://telemetry:4318 docker compose --profile telemetry up -d
```

Grafana and OTLP host ports bind to `127.0.0.1` only in every Compose configuration. For remote access, use an SSH tunnel. Before exposing Grafana through a reverse proxy or changing its binding, set a unique `GRAFANA_ADMIN_PASSWORD` and configure TLS and access controls. Keep the unauthenticated OTLP ports private. For an existing `telemetry_data` volume, change the password in Grafana; the environment variable only initializes new data.

Open Grafana at `http://localhost:${GRAFANA_PORT:-3000}` and sign in with `${GRAFANA_ADMIN_USER:-admin}` / `${GRAFANA_ADMIN_PASSWORD:-admin}`. The `telemetry_data` volume persists the local LGTM data. To use an external OTLP backend instead, omit the profile and set its base URL in `OTEL_EXPORTER_OTLP_ENDPOINT`.

Frontend HTTP client spans, core request spans, and RQ job spans share W3C trace context. Workers also export completed-job counts and job-duration histograms. `OTEL_METRIC_EXPORT_INTERVAL` is expressed in milliseconds and defaults to `60000`.

## Advanced build methods

### Individually build the containers

To build the Docker images individually, you need to clone the source code repository.

```bash
git clone https://github.com/taranis-ai/taranis-ai
```

Afterwards go to the cloned repository and launch the `docker build` command for the specific container image, like so:

```bash
cd Taranis AI
docker build -t taranis-core . -f ./docker/Containerfile.core
docker build -t taranis-ingress . -f ./docker/Containerfile.ingress
docker build -t taranis-worker . -f ./docker/Containerfile.worker
docker build -t taranis-frontend . -f ./docker/Containerfile.frontend
```

Each component has a Containerfile:

- [worker](Containerfile.worker)
- [core](Containerfile.core)
- [ingress](Containerfile.ingress)
- [frontend](Containerfile.frontend)

# Configuration

## Container variables

### `database`

#### PostgreSQL tuning

The bundled PostgreSQL 18 service uses these starting values for installations where the database shares a host with Core and workers. Set overrides in the Compose `.env` and run `docker compose up -d --wait`. Changing the database command restarts PostgreSQL on its existing volume.

| Compose variable | Default | How to size it |
| --- | --- | --- |
| `DB_SHARED_BUFFERS` | `128MB` | Caches frequently read story, news-item and index pages. For a dedicated database with at least 1 GiB RAM, start near 25% of its memory budget. A 2 GiB database container could start at `512MB`. |
| `DB_MAX_CONNECTIONS` | `100` | Budget for all Core processes, other database clients, maintenance and reserved slots. Check peak connections before upgrading a scaled deployment from the old 1,000-slot default. |
| `DB_AUTOVACUUM_ANALYZE_SCALE_FACTOR` | `0.05` | Refreshes planner statistics after roughly 5% of a table changes plus the base threshold. This helps the planner track new stories and tag distributions during collection. |
| `DB_WAL_COMPRESSION` | `lz4` | Compresses full-page images in the write-ahead log (WAL). Article revisions touch article, tag and search-index pages. Check LZ4 support on custom primary, standby and recovery images. Use `pglz` or `off` if your recovery environment requires it. |
| `DB_MAX_WAL_SIZE` | `2GB` | Allows more WAL between checkpoints during bulk collection. Use `1GB` on disk-constrained volumes or when a shorter crash-recovery window matters. Allow free space beyond this soft limit. |
| `SQLALCHEMY_POOL_SIZE` / `SQLALCHEMY_MAX_OVERFLOW` | `5` / `5` | Each Core process keeps up to five pooled connections and can open five more for a burst. The stock two-process Core can use up to 20. |
| `SQLALCHEMY_POOL_TIMEOUT` | `30` seconds | Maximum wait for a free connection in a saturated Core pool. |

For Kubernetes, apply server settings through the external PostgreSQL service or its operator. Size Core's connection budget as **peak Core pods × Granian processes per pod × (pool size + overflow)**, including overlapping pods during rollouts. This bound requires a positive pool size and nonnegative overflow. A pool size of `0` or an overflow of `-1` allows unlimited checkouts. Set overflow to `0` with a positive pool size for a fixed limit.

Helm exposes `config.sqlalchemyPoolSize`, `config.sqlalchemyMaxOverflow` and `config.sqlalchemyPoolTimeout`. Raw manifests expose the corresponding environment variables in `taranis-config`. With a shared database server, the administrator can scope statistics tuning to Taranis tables, for example `ALTER TABLE news_item_tag SET (autovacuum_analyze_scale_factor = 0.05)`.

Take samples before and after a typical collection burst. Compare the changes in the counters with Assess latency over the same interval.

```sql
SELECT state, count(*) FROM pg_stat_activity
WHERE backend_type = 'client backend' GROUP BY state;

SELECT relname, n_live_tup, n_dead_tup, n_mod_since_analyze, last_autovacuum, last_autoanalyze
FROM pg_stat_user_tables
WHERE relname IN ('story', 'news_item', 'news_item_tag');

SELECT num_timed, num_requested, stats_reset FROM pg_stat_checkpointer;
SELECT wal_bytes, wal_fpi, stats_reset FROM pg_stat_wal;
SELECT temp_bytes, stats_reset FROM pg_stat_database WHERE datname = current_database();
```

- **Checkpoints and WAL.** If `num_requested` rises during imports, check PostgreSQL logs for WAL-triggered checkpoints. Increase `max_wal_size` when frequent checkpoints coincide with user-facing stalls and disk headroom permits. A longer interval can increase crash-recovery time. Compare `wal_bytes` and CPU for similar batches when selecting compression. [PostgreSQL checkpoint sizing](https://www.postgresql.org/docs/18/wal-configuration.html), [WAL compression](https://www.postgresql.org/docs/18/runtime-config-wal.html#GUC-WAL-COMPRESSION).
- **Vacuum and analyze.** Growing `n_mod_since_analyze` alongside poor row estimates in `EXPLAIN (ANALYZE, BUFFERS)` points to stale statistics. If dead rows accumulate on `story` across vacuum cycles, check for long transactions first. For a large, frequently updated table, try `ALTER TABLE story SET (autovacuum_vacuum_scale_factor = 0.05)` and watch cleanup and I/O through the next collection cycle. [PostgreSQL vacuum settings](https://www.postgresql.org/docs/18/runtime-config-vacuum.html).
- **Memory and storage.** If `temp_bytes` rises, identify the slow query and look for an on-disk sort or batched hash in its plan. Try `SET LOCAL work_mem = '16MB'` in a transaction for that query. A global increase multiplies across operations, parallel workers and sessions. Set `effective_cache_size` using the database's share of RAM available for PostgreSQL buffers and the filesystem cache. Test changes to `random_page_cost` on the actual disk or Kubernetes volume. [Memory settings](https://www.postgresql.org/docs/18/runtime-config-resource.html), [planner cost settings](https://www.postgresql.org/docs/18/runtime-config-query.html#RUNTIME-CONFIG-QUERY-CONSTANTS).

Core creates separate B-trees on `story.created` and `story.updated` for Assess date sorting and range filters. A B-tree on `news_item(osint_source_id, story_id)` provides the ID bounds for paging a single source. Changes to an indexed date or source/story link also update its index. On a large existing installation, building the indexes during startup can delay story and news-item writes. To build ahead of the rollout, run each statement below separately in the Taranis schema outside a transaction. Verify all three indexes are valid before starting the new Core. If a concurrent build fails, drop the invalid index and retry. [PostgreSQL index builds](https://www.postgresql.org/docs/18/sql-createindex.html#SQL-CREATEINDEX-CONCURRENTLY).

```sql
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_story_created ON story (created);
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_story_updated ON story (updated);
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_news_item_source_story ON news_item (osint_source_id, story_id);
SELECT indexrelid::regclass, indisvalid FROM pg_index
WHERE indexrelid IN ('ix_story_created'::regclass, 'ix_story_updated'::regclass, 'ix_news_item_source_story'::regclass);
```

### `core`

Taranis Python clients use redis-py's default RESP3 protocol with maintenance notifications disabled. Redis Cloud and Redis Software Smart Client Handoffs are therefore not used; clients rely on their normal reconnect behavior during server maintenance.

| Environment variable          | Description                                | Default       |
| ----------------------------- | ------------------------------------------ | ------------- |
| `TARANIS_AUTHENTICATOR`       | Authentication method for users.           | `database`    |
| `REDIS_URL`                   | Redis connection URL                       | `redis://redis:6379` |
| `PRE_SEED_PASSWORD_ADMIN`     | Initial password for `admin`               | `admin`       |
| `PRE_SEED_PASSWORD_USER`      | Initial password for `user`                | `user`        |
| `PRE_SEED_SETTINGS`          | Flat JSON object for initial global settings | `{}`        |
| `API_KEY`                     | API Key for communication with workers     | `supersecret` |
| `DEBUG`                       | Debug logging                              | `False`       |
| `DB_URL`                      | PostgreSQL database URL                    | `localhost`   |
| `DB_DATABASE`                 | PostgreSQL database name                   | `taranis`     |
| `DB_USER`                     | PostgreSQL database user                   | `taranis`     |
| `DB_PASSWORD`                 | PostgreSQL database password               | `supersecret` |
| `JWT_SECRET_KEY`              | JWT token secret key.                      | `supersecret` |
| `JWT_COOKIE_SUFFIX`           | Literal suffix for JWT and CSRF cookie names | `''`        |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | OTLP/HTTP base URL for traces and metrics  | `''`          |
| `OTEL_EXPORTER_OTLP_HEADERS`  | Optional OTLP exporter headers             | `''`          |
| `OTEL_METRIC_EXPORT_INTERVAL` | Metric export interval in milliseconds     | `60000`       |
| `REALTIME_ENABLED`            | Enable Centrifugo publication and browser connections | `false` |
| `CENTRIFUGO_API_URL`          | Cluster-internal Centrifugo HTTP API URL   | `http://centrifugo:9000` |
| `CENTRIFUGO_API_KEY`          | Dedicated Centrifugo HTTP API key          | none          |
| `CENTRIFUGO_CONNECT_PROXY_SECRET` | Dedicated connect-proxy shared secret  | none          |
| `CENTRIFUGO_ALLOWED_ORIGINS`  | Space-separated exact browser origins     | `http://localhost:8080` |
| `TARANIS_CORE_SENTRY_DSN`     | Core Sentry DSN                            | `''`          |
| `TARANIS_BASE_PATH`           | Path under which Taranis AI is reachable   | `/`           |
| `GRANIAN_WORKERS_MAX_RSS`     | Per-worker Granian RSS recycle limit in MiB| `4096`        |
| `CHAT_ENABLED`                | Enable the optional analyst Chat API; configure the provider in Admin Settings > LLM Endpoints | `false` |
| `HRAG_ENABLED`                | Enable hybrid retrieval in Chat (`compose.hrag.yml` sets it); ignored with a warning unless `CHAT_ENABLED` is true | `false` |

The supplied Centrifugo configuration enables presence only for `global:events`, which every authenticated browser already receives. Core uses the server API to provide the `ADMIN_OPERATIONS`-protected connected-client snapshot on the Admin Notifications page; browsers are not granted presence access, and organization/user channel presence remains disabled.

`CENTRIFUGO_API_KEY` and `CENTRIFUGO_CONNECT_PROXY_SECRET` must be non-empty and distinct from each other, `API_KEY`, and `JWT_SECRET_KEY`.

The Centrifugo service also reads `CENTRIFUGO_REDIS_URL` directly; core does not. The sample environment derives its Redis URL password from `REDIS_PASSWORD` so the two credentials cannot drift.
All other Centrifugo server behavior is configured through native `CENTRIFUGO_*` environment variables; no configuration file or runtime config volume is required.

### `worker`

| Environment variable    | Description                                | Default                     |
| ----------------------- | ------------------------------------------ | --------------------------- |
| `TARANIS_CORE_URL`      | URL of the Taranis AI core API             | '' *                        |
| `TARANIS_BASE_PATH`     | Path under which Taranis AI is reachable   | `/`                         |
| `TARANIS_CORE_HOST`*    | Hostname and Port of the Taranis AI core   | `core:8080`                 |
| `API_KEY`               | API Key for communication with core        | `supersecret`               |
| `REDIS_URL`             | Redis connection URL                       | `redis://redis:6379`        |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | OTLP/HTTP base URL for job traces and metrics | `''`                  |
| `OTEL_EXPORTER_OTLP_HEADERS` | Optional OTLP exporter headers           | `''`                        |
| `OTEL_METRIC_EXPORT_INTERVAL` | Metric export interval in milliseconds   | `60000`                     |
| `DISABLE_HTTP3`         | Disable HTTP/3 for web-based collectors. With HTTP/3 enabled, an external GET that encounters a “Message too long” socket error retries once over TCP. | `False` |
| `DEBUG`                 | Debug logging                              | `False`                     |


### `frontend`

| Environment variable    | Description                                | Default                     |
| ----------------------- | ------------------------------------------ | --------------------------- |
| `JWT_SECRET_KEY`        | JWT token secret key.                      | `supersecret`               |
| `JWT_COOKIE_SUFFIX`     | Literal suffix for JWT and CSRF cookie names | `''`                      |
| `TARANIS_BASE_PATH`     | Deployment path used to scope authentication cookies | `/`              |
| `TARANIS_CORE_URL`      | URL of the Taranis AI core API             | '' *                        |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | OTLP/HTTP base URL for traces and metrics  | `''`                         |
| `OTEL_EXPORTER_OTLP_HEADERS` | Optional OTLP exporter headers              | `''`                         |
| `OTEL_METRIC_EXPORT_INTERVAL` | Metric export interval in milliseconds     | `60000`                      |
| `REALTIME_ENABLED`      | Open the authenticated same-origin EventSource | `false`                  |
| `TARANIS_FRONTEND_SENTRY_DSN` | Frontend Sentry DSN                        | `''`                         |
| `DEBUG`                 | Debug logging                              | `False`                     |
| `GRANIAN_WORKERS_MAX_RSS` | Per-worker Granian RSS recycle limit in MiB | `1024`       |
| `CHAT_ENABLED`            | Show the optional analyst Chat workspace    | `false`      |


> [!NOTE]
> ** If `TARANIS_CORE_URL` is not set it will be calculated as: `http://{TARANIS_CORE_HOST}/{TARANIS_BASE_PATH}/api`.
>
> If you set `TARANIS_CORE_URL`, `TARANIS_CORE_HOST` is ignored. `TARANIS_BASE_PATH` still scopes authentication cookies.

When multiple deployments share a domain, give each deployment a unique `JWT_COOKIE_SUFFIX` including its separator, such as `_q` for `TARANIS_BASE_PATH=/q/`. Core and frontend must receive the same suffix and base path. The access-token and CSRF cookies are also scoped to that base path.

With `DEBUG=false`, core and frontend require HTTPS browser access: JWT/CSRF and session cookies are Secure, and responses include HSTS and browser security headers. Dynamic responses use `Cache-Control: no-store`; static assets retain caching. Terminate TLS and redirect HTTP at your ingress. Keep DEBUG aligned between both services; the old `JWT_COOKIE_SECURE` override no longer disables Secure cookies. Use `DEBUG=true` only for isolated HTTP development.

### `ingress`

| Environment variable     | Description                                       | Default      |
| ------------------------ | ------------------------------------------------- | ------------ |
| `TARANIS_CORE_API`       | URL of the Taranis core API.                      | `/api/`      |
| `TARANIS_CORE_UPSTREAM`  | nginx upstream for the Taranis Core               | `core:8080`  |
| `NGINX_WORKERS`          | Number of nginx worker threads to spawn.          | `4`          |
| `NGINX_CONNECTIONS`      | Maximum number of connections per worker thread.  | `16`         |
| `TARANIS_BASE_PATH`      | Path under which Taranis AI is reachable          | `/`          |
