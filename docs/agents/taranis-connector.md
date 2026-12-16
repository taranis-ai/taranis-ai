# Taranis AI Connector

See [setup and recovery](../user/admin/connectors.md#taranis-ai-connector) for sharing limits, permissions and deletion.

- Save the catalog row and settings atomically. Check `GENERATION` on edits and worker writes. SQLAlchemy checks the connector revision on writes. Roll back conflicts with 409, without explicit locks. Return the committed ID and generation with any `schedule_warning`. Preserve unchanged pull times. Read status uncached.
- HTTP and HTTPS are supported deployment choices. MISP content via pull is best effort. MISP synchronization and recovery are out of scope.
- Return credentials directly over HTMX. Native redirects use a random handle for user-scoped Redis `GETDEL`. Retain it on settings or Redis failure.

## Publication

- Allow five minutes after a collector write to an unpublished article. Publish sooner when every configured [collector bot](bot-run-order-dag.md) type has marked the story complete, or immediately if none are configured. Ignore markers from worker imports. Attribute enrichment preserves the article’s collector and timestamp. Bot jobs carry no feed state.
- A dedicated provider shares report tags and attributes as ordinary metadata, including report titles and IDs. Report membership stays local.
- `taranis_feed.py` commits a page and its head together. Keep article IDs through deletion and regrouping. Invalid stories consume a sequence without a payload. Recheck group membership on download and skip restricted snapshots without requeuing them.
- The first response fixes the collection window. For positive lookback, match against articles in that window even while enrichment delays publication. Zero excludes history. Group changes replay eligible records.
- Limit source ranks to 0–5 and catalog keys to 64 characters. Export invalid legacy ranks as zero and overlong keys as null. Omit invalid IOC enrichments and keep only absolute HTTP(S) article links.

## Subscription

- Attribute activation and **Sync now** pulls to the requesting user. Cron pulls stay ownerless. Saves and manual pulls reload SQL inside the watched cron transaction. Cron rechecks the definition and due time before enqueueing. Refresh Scheduler even if Redis reconciliation fails. A missing or past due time cannot confirm an on-time pull.
- Keep credentials and cursors out of RQ. [Stream](http-clients.md) identity-encoded pages up to Core’s limit. On overflow or HTTP 413 retry the same cursor with 10 records, then one. Resume normal page size after a small page succeeds.
- Submit either a page or a failure with the generation and previous cursor. `taranis_subscriber.py` commits each page and cursor together before cache invalidation. Resume at Core’s returned position. Report provider or local contention as `database_busy` against the previous cursor. Report `subscription_changed` on the task only. Ignore stale status writes.
- Skip a story on a missing source or a local story ID, article ID or hash collision. On catalog conflicts allocate a fresh local ID, suffix duplicate names with the provider ID and a number if needed, and omit duplicate keys. Add [mirrored sources](osint-source-management.md) to the default group. Protect mirrored groups from deletion and exclude Manual from them.
