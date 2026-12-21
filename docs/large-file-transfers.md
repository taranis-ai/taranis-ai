# Temporary files in Redis

Core and the existing `misc` worker share a [FileTransfer](../src/models/models/file_transfer.py) through their binary Redis connection. RQ receives only the file ID. No additional service, database table or shared filesystem is required.

## Story transfers

- **[Export](https://github.com/taranis-ai/taranis-ai/issues/1349)**. Settings calls `POST /api/settings/export-stories`. Core checks the filters, reserves a file and returns a job ID with HTTP 202. The worker requests pages of 100 whole stories from Core by ID and writes one JSON array. Core checks the owner's current permissions on every page. Concurrent edits can appear in later pages. If regrouping repeats a News Item ID, the worker discards the export and asks the user to retry.
- **Download**. My Tasks reads ready exports from Redis and checks ownership and current permission. `GET /api/settings/export-stories/{id}` streams the file and supports a single byte range. Retrying a download never repeats the database work. `DELETE` frees the slot early.
- **[Import](https://github.com/taranis-ai/taranis-ai/issues/1376)**. Both forms reserve an upload with `POST /api/assess/imports` and the file size. The browser sends numbered parts, starting at zero. After an interruption it reads the saved checksums and verifies the selected file. Completing the upload and enqueuing the job are one Redis transaction.
- **Processing**. The worker asks Core to claim the upload once. Core parses records incrementally, rechecks permission and expiry, commits once and releases the file. Invalid data rolls back the import. The worker holds one Core request for the transaction. If the connection drops, check Assess before retrying.

[Story formats and permissions](story-exports.md) also apply to the existing synchronous integration APIs. Assess selection exports still check access to the selected content.

## Reusing the helper

1. Authorize the target in Core. Call `FileTransfer.begin` with the owner, a distinct purpose, the [shared file limits](../docker/README.md) and expected byte count for uploads.
2. Use `append` for ordered 8 MB parts. To retry, reload the file and send the same index and bytes. Conflicting or missing parts fail. Use `write` once for a generated stream. Call `finish` to publish the complete file. An optional enqueue callback receives the Redis pipeline.
3. For [SBOM extraction](https://github.com/taranis-ai/taranis-ai/issues/1121), recheck the user's organization and target access in Core. A worker can load the file with `FileTransfer.get(job.connection, file_id, "sbom", job.meta["user_id"])`, `claim` it once and consume `parts(job.connection)`. Call `delete` in a `finally` block. Preview and confirmation belong to the SBOM workflow.

Each hash has a fixed expiry from creation. Redis checks revisions before mutations and stores each part with its checksum. A sorted set reserves capacity across all purposes, including finished downloads. Deletion unlinks the hash and releases the slot. Abandoned files and transfer results expire automatically. Losing Redis ends the transfers. Imported records and their revisions stay in PostgreSQL.
