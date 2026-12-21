# Redis Runtime State

Load for: Redis configuration, persistence, restart recovery, RQ durability, or cron startup.

## Contracts

- [Temporary files](../large-file-transfers.md) and their task outcomes live only in Redis. Use `models.file_transfer.FileTransfer` with a binary connection. Keep the per-file worker token out of public responses and job metadata. Transfer slots include ready downloads. Before import commit, `release_parts` drops all bytes and refreshes only the recovery metadata. Redis loss ends transfers without replay.
- PostgreSQL owns application data, source/bot schedules, ordinary completed task results,
  and token revocations. Redis holds disposable caches, coordination leases,
  endpoint health, RQ jobs/registries/dependencies, and materialized cron state.
- Bundled Compose Redis disables both RDB (`save ""`) and AOF (`appendonly no`)
  and mounts `/data` as `tmpfs`. Kubernetes/Helm/ArgoCD retain external Redis;
  operators must apply the same policy at the server and prevent old RDB loading.
- Core rebuilds recurring schedules, endpoint probes and empty word-list downloads on a new build or after Redis loses its startup marker or cron definitions. Same-build starts restore the persisted collector gate, preserve registrations edited during the database read and due times for unchanged schedules, and retry missing or failed endpoint probes whose RQ jobs have ended. Reconciliation watches the definitions hash and the cron event stream (including deletions of already-missing entries) before reading the database and applies all registrations and removals in one transaction. A concurrent change retries from fresh SQL and Redis state. A failed write leaves recovery incomplete. Recovery and explicit word-list requests share one active download per list and preserve the existing owner. A single-list gather returns 409 once the previous download has left the waiting queue because it may already be using an older URL. Bulk gather skips those downloads and reports accepted and skipped counts. A queue failure stops the batch and also reports how many lists were not attempted. If cron finds no `rq:cron:def`, it calls
  authenticated `POST /worker/cron-jobs` to rebuild through Core. Recovery must
  preserve jobs already accepted into the new Redis instance. Starting or restarting Core also preserves queued jobs. Cron retries
  Redis/Core outages on its polling interval. Restoring the collector gate keeps
  saved next-run times for unchanged definitions, including already-due slots.
- Taranis uses one suspension key per controlled RQ queue (`taranis:queue:collectors:suspension` for collectors). Core restores its stop flag and last resume time from the locked settings row. Core and cron watch it when enqueuing, and RQ watches it when promoting delayed collectors. A claimed collector checks the same generation before fetching. Unknown state leaves cron slots due. A scheduled collector already claimed by a worker retries as a delayed job with its original generation.
- Core initializes the collector registry witness once before the first admission. An empty Redis restart loses the witness. Restoring the suspension key never reestablishes it. While stopped, an operator can confirm earlier workers have finished or restarted after the queue is reachable and its registry is empty.
- Transient Redis failures must not permanently set the per-process queue error;
  Granian processes reconnect independently without requiring a Core restart.
- After an empty Redis restart, recurring schedules resume at the next occurrence.
  Pending one-off jobs, retries, delayed MISP pushes, and unfinished bot chains are
  intentionally lost on Redis restart. Without cron, restart Core to rebuild.
  Caches refill on demand; realtime has no history recovery. See
  [Realtime Events](realtime-events.md).

## Code and Tests

`src/core/core/managers/queue_manager.py`, `src/core/core/api/worker.py`,
`src/worker/worker/cron_scheduler.py`, `src/worker/worker/core_api.py`.

Recovery coverage: `src/core/tests/application/worker_pipeline/test_worker_api.py`
and `src/worker/tests/unit/test_cron_scheduler.py`. The scheduled collector
flow in `src/frontend/tests/playwright/test_e2e_rq_tasks.py` flushes the isolated
broker while Core remains running, then verifies recovery and successful execution.
Deployment checks must render
all Compose variants and verify actual Redis persistence settings, empty restarts,
and RAM-backed `/data` on disposable stacks. Operator procedures:
`docker/README.md`, `deploy/README.md`, `dev/README.md`.
