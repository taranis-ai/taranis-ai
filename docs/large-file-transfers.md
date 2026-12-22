# Temporary files in Redis

Core and the `misc` worker share [FileTransfer](../src/models/models/file_transfer.py) over binary Redis. RQ carries the file ID. See [deployment limits](../docker/README.md#story-transfers) and the [Story API](story-exports.md).

## Store a file

1. Authorize the owner in Core. Call `begin` with a purpose, limits and expected upload size.
2. Call `append` from index zero with 8,000,000-byte parts. Only the last may be shorter. To retry, reload and resend identical bytes at the same index. For generated output, call `write` once.
3. Call `finish` to publish. For uploads, its callback queues the job in the same Redis transaction.
4. Load with `get` using the ID, purpose and owner. For [SBOM extraction](https://github.com/taranis-ai/taranis-ai/issues/1121), recheck organization and target access, `claim` once, stream `parts` and `delete` in `finally`.

## Story transfers

[Workers](../src/worker/worker/misc/story_transfer.py) authenticate to [Core](../src/core/core/api/story_transfer.py) with their API key and the file’s private `X-Transfer-Token`. Keep the token out of job metadata and public responses.

- **Export** writes pages of 100 Stories. Core checks permission on every page. Before publishing a multi-page file, the worker verifies grouping against Core’s final ID query. Content edits can still appear during export.
- **Import** starts after upload. [Core](../src/core/core/service/story_transfer.py) claims the file, streams UTF-8, UTF-16 or UTF-32 JSON, rechecks permission and expiry, drops the bytes and commits once. Never replay the import POST.

## Recovery

File expiry starts at creation. The queued job and result each get a full lifetime when saved. Releasing upload bytes renews only the recovery metadata. Redis loss ends transfers.

My Tasks, new transfers and queue cleanup reconcile interrupted jobs. Core checks the PostgreSQL transaction or SQLite Story revision while metadata survives. A committed import can outlive its confirmation.
