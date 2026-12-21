---
title: Maintenance
description: Upgrade and maintenance tasks for Taranis AI.
weight: 10
---

## Standard image upgrade

Upgrade to the highest published patch of your current minor version, then to the highest patch of each successive minor version. Migration is not guaranteed if you skip a step. See the [release notes](https://github.com/taranis-ai/taranis-ai/releases) for tags and prerequisites.

**PostgreSQL exception.** When leaving `1.3.x`, run Core on `1.4.0` to convert integer IDs to strings. The path from `1.3.3` is **1.3.3 → 1.3.6 → 1.4.0 → 1.4.4 → 1.5.3**.

**Experimental MISP sync.** Before upgrading to producer hashes, resolve pending reviews and compare previously imported News Item hashes with their original MISP events. Older collectors discarded the original hashes. Mismatches cannot be migrated automatically and can block future imports with HTTP 409.

**Compose profiles.** Before pulling images, add `falkordb` to `COMPOSE_PROFILES` in `docker/.env` if you use the HRAG overlay. Include `llm-inference` to keep running the local model. Otherwise, stop any existing model container with `docker compose stop llm-inference`.

Before the first Compose backup, save this override as `docker/compose.maintenance.yml`.

```yaml
services:
  ingress:
    deploy: { replicas: 0 }
  frontend:
    deploy: { replicas: 0 }
```

For the standard deployment, set `COMPOSE_FILE=compose.yml:compose.maintenance.yml` in `docker/.env`. If you use additional Compose files, include them in their usual order (including any automatically loaded `compose.override.yml`) and put the maintenance file last. Keep this list active for every release so database upgrade scripts use it too.

Pause scheduling in the same override. Under `services`, set `core.environment.DISABLE_SCHEDULER` to `"true"` for `1.3.x`. For each release that defines `cron`, set `cron.deploy.replicas` to `0` before starting it.

Run `docker compose stop ingress frontend` to close traffic before draining jobs. Keep any direct public route to Core closed as well. On Kubernetes or Helm, keep the ingress, frontend, and scheduler disabled in the manifests or values applied at each release.

Repeat these steps for each release.

1. **Take a fresh backup.** For [Compose](../admin/backup-restore.md#backup), run the installed release’s `bash database/backup.sh` from `docker/`. For [Kubernetes or Helm](../admin/backup-restore.md#kubernetes-and-helm), back up PostgreSQL and the Core volume. Proceed only after backup succeeds.
2. Pin the exact release (`TARANIS_TAG` in Compose) and apply its configuration with the maintenance settings above. Complete the [Redis/RQ transition](#redisrq-migration) or [PostgreSQL 18 upgrade](https://github.com/taranis-ai/taranis-ai/blob/1.5.3/docker/README.md#upgrade-the-bundled-postgresql-database-to-18) when applicable. Pull the published images and restart the services (`docker compose pull`, then `docker compose up -d`).
3. Confirm Core finished database initialization. From the private deployment network, check Core’s `/api/health` and retrieve a known story or report through its authenticated API before continuing.

If a step fails, stop the deployment. **The only supported rollback is to [restore the backup taken before that step](../admin/backup-restore.md).**

After the final release passes verification, restore the normal `COMPOSE_FILE` setting and run `docker compose up -d` to reopen traffic and resume scheduling. On Kubernetes or Helm, reapply the normal replica counts and scheduling settings.

## Redis/RQ migration

Taranis AI 1.4.0 replaced Celery/RabbitMQ with Redis/RQ. There is no queue handover from old Celery workers to the new RQ workers.

Before upgrading an older deployment:

1. Let running and queued Celery jobs finish.
2. Stop old Celery/RabbitMQ services.
3. Deploy Redis plus the `collector`, `workers`, and `cron` services. Keep `cron` at zero replicas during the upgrade.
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
