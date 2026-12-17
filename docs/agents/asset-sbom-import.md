# Asset SBOM Import

Load for CycloneDX uploads, asset inventory, classification tags, or snapshot replacement.

## Preparation

- Only the frontend and Core SBOM upload routes allow 250 MiB including multipart overhead. Keep their `SBOM_MAX_CONTENT_LENGTH` values aligned with the two exact locations in each bundled Nginx config. Compose uses the `frontend/` prefix for the upload form. Other routes retain their usual 50 MiB limit.
- `POST /assets/sbom-imports` stages private bytes in `asset_sbom_upload` and queues a user-attributed `sbom_import_task` on `misc`. Only the upload ID enters the queue. An identical accessible upload for the same owner, organization and target resumes preparation (202) or reopens its ready preview (200).
- The worker reads the source with the API key. Each callback rechecks the importing user's organization, `ASSETS_CREATE` and target access. Core accepts ordered batches of up to 100 grouped components. Replaying a completed batch is safe. Only a complete preview can be opened or applied.
- The progress page polls every two seconds with a native refresh fallback. Success and failure release source bytes. Failure also discards partial inventory. After a one-minute grace period, a missing queued job permits a fresh upload. Status reads and daily cleanup expire queued uploads after 24 hours and stalled processing after one hour. Ready previews have no expiry.
- `models/sbom_parser.py` consumes the inventory fields of CycloneDX JSON 1.5–1.7. It bounds component traversal at 100,000 records and 64 nesting levels. It includes a software metadata root and visits children of excluded files. At least one software CPE must parse as CPE 2.3 formatted text or a CPE URI. Invalid entries remain visible for review.
- Group installed versions by type, canonical package URL and version. Without a package URL, group by type, group, name, version, suppliers and CPEs. Preserve occurrence references, Syft locations, exporter metadata and the original subject name.

## Applying a preview

- Previews require the importing user and organization. Confirmation rechecks group access. An editable name suggestion can use the suffix after a whitespace-delimited slash. No group or tag is inferred from the name. If the organization has no groups, confirming with `asset_group_id=default` creates its first private destination.
- To update, pass `asset_id` during upload and preview, then PUT the import ID and `expected_sha256` to `/assets/{asset_id}/sbom`. Use null for the first inventory. A stale comparison returns 409. Applying the same import twice returns the same asset.
- Confirmation atomically projects valid CPEs into existing report associations. Replacement drops the old snapshot, removes only CPEs recorded in `projected_cpe_ids` that are no longer installed, and refreshes report links. Match both URI and formatted CPE bindings. Report edits reconcile completed Affected Systems entries, while `projected_report_ids` keeps independent links and solved decisions intact. Asset counts and filters respect report visibility. Inventory reads require `ASSETS_ACCESS` and current group access. Pages contain up to 50 components.
- Classification tags never grant access. Trim and lowercase each name, remove duplicates and blanks, and limit each normalized name to 200 characters. Omitting `tags` preserves assignments on update and an empty list clears them. The edit form supplies an `edit_token` covering manual fields to detect conflicting changes (409). The asset list uses exact `tag` filtering and reads the tag catalog without caching.

See [Worker Task Notifications](worker-task-notifications.md) and [Architecture and Boundaries](architecture-and-boundaries.md). The end-to-end workflow lives in `src/frontend/tests/playwright/test_e2e_asset_sbom.py`.
