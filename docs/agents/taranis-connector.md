# Taranis AI Connector

See [operator setup and recovery](../user/admin/connectors.md#taranis-ai-connector) for permissions, history, sharing rules and deletion.

## Configuration

- Save the `/config/connectors` catalog row and instance settings atomically. `TaranisConnectorParameters.GENERATION` guards edits and worker writes. Read status uncached. Use the shared pull route and exclude Taranis from Assess push targets.
- HTMX returns issued credentials directly. Native redirects carry a random handle for a user-scoped Redis `GETDEL`. Retain the handle on settings or Redis failure.

## Publication

- With collector bots enabled, mark articles pending in the same transaction as collection or [worker import](misp-auto-update.md). Ignore imported completion markers. Content or membership changes renew generations. Unchanged replays preserve them.
- [Bot pipelines](bot-run-order-dag.md) read selections, revisions and pending generations in one snapshot. Release only those generations on completion, failure or no remaining work. Pending markers follow articles through regrouping and expire on pull after 24 hours.
- `taranis_feed.py` indexes one page per request under the connector row lock. Freeze ordered unpublished articles together. Keep published IDs through deletion and regrouping. Recheck all sources on download. Restore withheld snapshots with a new delivery sequence and their original history boundary.
- Keep the first request’s collection cutoff across backlog pages. Only initial matches pull earlier publications of the current story into scope. Group membership changes replay eligible history.

## Subscription

- Fetch settings privately per pull. Keep credentials and cursors out of RQ. [Stream](http-clients.md) identity-encoded pages up to Core’s limit. On oversize or HTTP 413, retry the same cursor with 10 records, then one.
- `taranis_subscriber.py` commits each page and cursor together before cache invalidation. Reuse Core’s returned position. Report `database_busy` against the previous cursor. Stale pulls leave status untouched. Preserve the original failure if status cannot be saved.
- Mirror [sources](osint-source-management.md) into the local default group. Never add Manual to mirrored groups. Disambiguate recreated catalog names with the provider ID.
