# Taranis AI Connector

See [setup and recovery](../user/admin/connectors.md#taranis-ai-connector) for sharing limits, permissions and deletion.

- Save the catalog row and settings atomically. Check `GENERATION` on edits and worker writes. SQLAlchemy checks the connector revision on writes. Roll back conflicts with 409, without explicit locks. Return the committed ID and generation with any `schedule_warning`. Preserve unchanged pull times. Read status uncached.
- HTTP and HTTPS are supported deployment choices. MISP content via pull is best effort. MISP synchronization and recovery are out of scope.
- Return credentials directly over HTMX. Native redirects use a random handle for user-scoped Redis `GETDEL`. Retain it on settings or Redis failure.

## Publication

- With collector bots enabled, mark articles during collection or [import](misp-auto-update.md). Ignore imported completion markers. Renew generations only on content or membership changes.
- Capture pending IDs and generations before reading the [bot graph](bot-run-order-dag.md). An empty graph releases only those generations. Otherwise resolve current owners in the selection and revision snapshot. Release snapshot generations on success, failure or no work.
- `taranis_feed.py` commits one page with its new head. Freeze unpublished articles together. Keep published IDs through deletion and regrouping. Restore eligible snapshots with a new delivery sequence and original history boundary.
- Apply the initial collection cutoff even after delayed enrichment. Only initial matches include earlier publications of the current story, bounded by the initial baseline. Group changes replay eligible history.

## Subscription

- Attribute activation and **Sync now** pulls to the requesting user. Cron pulls stay ownerless. Cron rechecks the definition and due time in the enqueue transaction so edits win over stale polls.
- Keep credentials and cursors out of RQ. [Stream](http-clients.md) identity-encoded pages up to Core’s limit. On overflow or HTTP 413 retry the same cursor with 10 records, then one.
- Submit either a page or a failure with the generation and previous cursor. `taranis_subscriber.py` commits each page and cursor together before cache invalidation. Resume at Core’s returned position. Report provider or local contention as `database_busy` against the previous cursor. Ignore stale status writes.
- Add [mirrored sources](osint-source-management.md) to the default group. Protect mirrored groups from deletion and exclude Manual from them. Distinguish recreated names by provider ID.
