# Temporary files in Redis

Core and the existing `misc` worker share a [FileTransfer](../src/models/models/file_transfer.py) through their binary Redis connection. RQ receives only the opaque file ID. The `transfer-` prefix lets Core protect transfer results without looking up ordinary task IDs in Redis. The worker reads a private token from the assigned file and sends it in `X-Transfer-Token` alongside its API key. No additional service, database table or shared filesystem is required.

## Story transfers

- **[Export](https://github.com/taranis-ai/taranis-ai/issues/1349)**. Settings calls `POST /api/settings/export-stories`. Core checks the filters, reserves a file and returns a job ID with HTTP 202. The worker requests pages of 100 whole stories and writes one JSON array. Core checks permission on every page. For multi-page exports, Core reads just the Story and News Item IDs through the last exported Story in one query. The worker compares that grouping with the file before publishing. If they differ, it discards the export and asks the user to retry. Edits to content can still appear in later pages.
- **Download**. My Tasks reads ready exports from Redis and checks ownership and current permission. `GET /api/settings/export-stories/{id}` streams the file and supports a single byte range. Retrying a download never repeats the database work. `DELETE` frees the slot early.
- **[Import](https://github.com/taranis-ai/taranis-ai/issues/1376)**. Both forms send the file size and a reservation UUID to `POST /api/assess/imports`. Retrying with the same UUID recovers the owner's upload. The browser sends parts starting at zero and verifies saved checksums on resume. Completion and queueing share one Redis transaction. After completion, status and completion retries can return the owner's receipt.
- **Processing**. The worker asks Core to claim the upload once. Core streams UTF-8, UTF-16 or UTF-32 JSON, rechecks permission and expiry, drops the bytes and commits once. Invalid data, including duplicate top-level `items` fields, rolls back the import and any manual source created during it. Core requests an Assess refresh before publishing success.

If a job disappears, My Tasks and new transfers check the active files. Core releases unclaimed jobs and checks interrupted imports without replaying them. Just before commit, Redis keeps only metadata for a fresh TTL, including the [PostgreSQL transaction ID](https://www.postgresql.org/docs/18/functions-info.html#FUNCTIONS-PG-SNAPSHOT) or the ID of an ordinary SQLite Story revision. Recovery leaves active writes alone. If the SQLite revision has disappeared, My Tasks warns that the outcome is uncertain. If nobody checks before recovery metadata expires, the committed records can outlive their confirmation. Check Assess before retrying.

[Story formats and permissions](story-exports.md) also apply to the existing synchronous integration APIs. Assess selection exports still check access to the selected content.

## Reusing the helper

1. Authorize the target in Core. Call `FileTransfer.begin` with the owner, a distinct purpose, the [shared file limits](../docker/README.md) and expected byte count for uploads.
2. Use `append` for ordered 8 MB parts. To retry, reload the file and send the same index and bytes. Conflicting or missing parts fail. Use `write` once for a generated stream. Call `finish` to publish the complete file. An optional enqueue callback receives the Redis pipeline.
3. For [SBOM extraction](https://github.com/taranis-ai/taranis-ai/issues/1121), recheck the user's organization and target access in Core. A worker can load the file with `FileTransfer.get(job.connection, file_id, "sbom", job.meta["user_id"])`, `claim` it once and consume `parts(job.connection)`. Call `delete` in a `finally` block. Preview and confirmation belong to the SBOM workflow.

File bytes have a fixed expiry from creation. An import's queue entry gets its own TTL from completion so a delayed worker can report an expired upload. Redis checks revisions before mutations and stores each part with its checksum. A sorted set reserves capacity across all purposes, including finished downloads. Deletion unlinks the hash and releases the slot. Abandoned files and transfer results expire automatically. Losing Redis ends the transfers. Imported records and their revisions stay in PostgreSQL.
