---
title: Maintenance
description: Upgrade and maintenance tasks for Taranis AI.
weight: 10
---

## Standard image upgrade

First upgrade to the highest published patch of your current minor version. Then upgrade to the highest published patch of each successive minor version, in order, until you reach your target. **If you skip a minor version or leave it before reaching its highest patch, there is no guarantee the migration will succeed.**

Find the highest patch in each minor version in the [published releases](https://github.com/taranis-ai/taranis-ai/releases).

**Historical exception for PostgreSQL.** When leaving `1.3.x`, start Core on `1.4.0` and let it finish converting integer IDs to strings before installing the highest `1.4.x` patch. Later releases create tables that reference the converted IDs. For an installation going from `1.3.3` to `1.5.3`, the full sequence is **1.3.3 → 1.3.6 → 1.4.0 → 1.4.4 → 1.5.3**.

Manually complete the following steps for **each** release in your sequence.

1. Read the release notes for changes since your installed version. Drain jobs, back up PostgreSQL, Core files, and deployment configuration, and record the current image tags. See [Backup / Restore](../admin/backup-restore.md).
2. Apply the deployment configuration for this release. Complete any prerequisites before restarting, including the [Redis/RQ transition](#redisrq-migration) and the [bundled PostgreSQL 18 upgrade](https://github.com/taranis-ai/taranis-ai/blob/1.5.3/docker/README.md#upgrade-the-bundled-postgresql-database-to-18) when applicable. For Compose, pin `TARANIS_TAG` in `.env` to the exact version for this step. Pull its published images and restart the services from the deployment directory.

   ```bash
   docker compose pull
   docker compose up -d
   ```

3. Wait for Core to finish database initialization. Set `TARANIS_BASE_URL` to your deployment's URL, including any base path. Check service status, Core logs, and the health endpoint.

   ```bash
   docker compose ps
   docker compose logs core
   curl -fsS "$TARANIS_BASE_URL/api/health"
   ```

   Open a known story or report to verify your data. Continue to the next version only after these checks pass.

If a step fails, stop the upgrade. To roll back, stop the services, restore the backup and configuration taken before that step, redeploy the matching previous images, and verify health and data again.

## Redis/RQ migration

Taranis AI 1.4.0 replaced Celery/RabbitMQ with Redis/RQ. There is no queue handover from old Celery workers to the new RQ workers.

Before upgrading an older deployment:

1. Let running and queued Celery jobs finish.
2. Stop old Celery/RabbitMQ services.
3. Deploy Redis plus the `collector`, `workers`, and `cron` services.
4. Verify `/api/health` reports database, seed data, broker, and workers as `up`.

See [Background Jobs](07_background-jobs.md) for the current worker architecture.

## PostgreSQL 14 to 17

Supported upgrade of PostgreSQL 14.x to PostgreSQL 17.x. Expect Taranis AI downtime during the database upgrade.

### Prerequisites

- Installed [Docker Compose V2](https://docs.docker.com/compose/install/) or [podman-compose](https://github.com/containers/podman-compose)
- Running Taranis AI deployment using the `docker/compose.yml` file.
- Running database PostgreSQL of major version 14
- Compose file (`docker/compose.yml`) is setup to use the image of PostgreSQL 17 (check your `POSTGRES_TAG` variable in the `.env` file)

## Steps to upgrade

1. Go to directory: `taranis-ai/docker`
2. Ensure the script `upgrade-database.sh` is executable
3. Run the script: `./upgrade-database.sh`

All containers should now be up and running again. Verify `/api/health` and review database logs before handing the instance back to users.
