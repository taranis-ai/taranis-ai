---
title: "Backup / Restore"
description: Back up and restore Docker Compose and Kubernetes deployments.
weight: 11
---

Back up PostgreSQL, Core files (`/app/data`), and deployment configuration/secrets together. Redis queues and caches are transient; [Story exports](../assess/story-transfers.md) are not database backups.

## Before you start

Quiesce writers and drain jobs before taking a backup; restore with the matching application release. For encryption, offline copies, and recovery testing, see [CISA's backup guidance](https://www.cisa.gov/stopransomware/ransomware-guide).

## Docker Compose

Use the scripts in [`docker/database/`](https://github.com/taranis-ai/taranis-ai/tree/master/docker/database) from your deployment's `docker/` directory, with its `.env` and Compose project settings.

### Backup

Block external writes and record the current scheduler setting before pausing scheduling.

- On `1.3.x`, set `DISABLE_SCHEDULER=true` in Core’s service environment and apply it with `docker compose up -d --no-deps core`.
- If `docker compose config --services` lists `cron`, run `docker compose stop cron` and set `services.cron.deploy.replicas` to `0` in the maintenance override.

Drain queued and running jobs. Leave `core` and `database` running for the script.

```bash
cd /path/to/taranis-ai/docker
umask 077
docker compose stop ingress frontend collector workers
bash database/backup.sh
```

The script creates `backups/<timestamp>/` containing:

| File | Contents |
| --- | --- |
| `database_backup.tar` | PostgreSQL logical dump (`pg_dump --format=tar`). |
| `core_data.tar.gz` | Core's `/app/data` files. |

Run one backup at a time. Save `.env`, Compose files, and exact image tags alongside the archives.

After a successful routine backup, restore Core’s previous `DISABLE_SCHEDULER` setting on `1.3.x` (remove it if it was unset). On releases with a `cron` service, revert the temporary replica override to restore the previous count. Then run `docker compose up -d` to apply the restored configuration and resume services. For upgrades, stay in maintenance through [verification](../getting-started/10_maintainance.md#standard-image-upgrade).

### Restore

Stop the failed deployment. Restore its last pre-upgrade backup with the saved configuration, credentials, and image tags. Use an unused `COMPOSE_PROJECT_NAME` and fresh storage for all volumes and bind mounts. If either restore fails, leave the deployment stopped and retry both archives on fresh storage. Keep writes and scheduling paused until you [verify recovery](#verify-recovery).

**Bundled PostgreSQL 18 Alpine.** Let the restore script create both volumes. Their names must be unused and the database mount must be `/var/lib/postgresql`.

```bash
cd /path/to/recovery/taranis-ai/docker &&
  docker compose pull &&
  bash database/restore.sh "/secure/backups/<timestamp>" &&
  docker compose up -d --wait
```

Use `--database` or `--core` before the backup directory to restore only that component. Custom volume names and bind mounts require a manual restore.

**PostgreSQL 17 and earlier.** Use the original PostgreSQL image and `/var/lib/postgresql/data` mount, including when recovering from a failed upgrade to 18. Restore both archives before starting Core.

```bash
BACKUP_DIR="/secure/backups/<timestamp>"
if docker compose up -d --wait database &&
   docker compose exec -T database sh -c 'pg_restore --exit-on-error --clean --if-exists -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < "$BACKUP_DIR/database_backup.tar" &&
   docker compose run --rm -T --no-deps --user 0:0 core tar -xzf - -C /app/data < "$BACKUP_DIR/core_data.tar.gz"; then
  docker compose up -d --wait
else
  docker compose stop database
  false # Return the restore failure even if the database stopped successfully.
fi
```

For the physical archive from `upgrade-database.sh`, follow [PostgreSQL volume recovery](https://github.com/taranis-ai/taranis-ai/blob/master/docker/README.md#upgrade-the-bundled-postgresql-database-to-18).

## Kubernetes and Helm

The [deployment manifests](https://github.com/taranis-ai/taranis-ai/tree/master/deploy) use **external PostgreSQL** and a **`core` PVC** mounted at `/app/data`; there is no Kubernetes backup script. Pair your database provider's backup/restore with a Core PVC snapshot, or use the archive procedure below.

### Prepare storage access

Record replica counts, suspend GitOps/autoscaling, and scale `cron` to zero. After draining jobs, scale `ingress`, `frontend`, `collector`, `worker`, and `core` to zero and wait for their pods to terminate.

Mount the `core` PVC in a temporary pod for backup or restore:

```bash
NS=taranis
kubectl -n "$NS" apply -f - <<'YAML'
apiVersion: v1
kind: Pod
metadata:
  name: core-data-maintenance
spec:
  restartPolicy: Never
  containers:
    - name: data
      image: docker.io/library/busybox:1.37.0
      command: ["tail", "-f", "/dev/null"]
      volumeMounts:
        - name: data
          mountPath: /data
  volumes:
    - name: data
      persistentVolumeClaim:
        claimName: core
YAML
kubectl -n "$NS" wait --for=condition=Ready pod/core-data-maintenance --timeout=300s
```

### Backup

Configure local PostgreSQL clients for the external database using libpq connection settings and protected credentials, with a matching client major version.

```bash
umask 077
BACKUP_DIR="backups/$(date +%FT%H%M%S)"
mkdir -p "$BACKUP_DIR"
pg_dump --format=tar --file="$BACKUP_DIR/database_backup.tar"
kubectl -n "$NS" exec core-data-maintenance -- \
  tar -czf - -C /data . > "$BACKUP_DIR/core_data.tar.gz"
```

Save manifests or Helm values, image versions, and secrets separately.

### Restore

Prepare a recovery namespace with an empty `core` PVC, a fresh external database, and separate empty Redis; keep application replicas at zero. Restore configuration/secrets and required PostgreSQL roles, point `NS` and the database connection settings at recovery, and create the maintenance pod above.

```bash
BACKUP_DIR="/secure/backups/<timestamp>"
# PGDATABASE must name the recovery database.
pg_restore --exit-on-error --dbname="$PGDATABASE" "$BACKUP_DIR/database_backup.tar" &&
  kubectl -n "$NS" exec -i core-data-maintenance -- \
    tar -xzf - -C /data < "$BACKUP_DIR/core_data.tar.gz"
```

If either restore fails, keep replicas at zero and retry both archives with a fresh database and PVC. Preserve Core file ownership and use compatible PostgreSQL versions; see [`pg_restore`](https://www.postgresql.org/docs/current/app-pgrestore.html) for ownership mapping.

### Resume

```bash
kubectl -n "$NS" delete pod core-data-maintenance --wait=true
```

Restore recorded replicas and check rollout readiness, then resume GitOps/autoscaling. Keep recovery traffic and outbound publishing isolated until verification.

## Verify recovery

Check `/api/health`, representative Stories/reports and stored files, and Scheduler entries; run a controlled collection before enabling publishing. Retain the original database and storage until recovery is accepted.
