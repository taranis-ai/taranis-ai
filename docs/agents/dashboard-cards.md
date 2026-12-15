# Dashboard Cards

Load for workflow counts, sharing, admin health or token usage.

## Workflow and health

- Cache [workflow counts](../user/dashboard/_index.md#workflow-cards) for 30 seconds. Preserve the [analyst review](analyst-review.md) permission gate. Test UTC week boundaries in the dashboard service and navigation in the browser workflow.
- Connectors counts each visible pending review once per incoming story. `visible_conflict_counts` batches live ownership and visibility checks without generating editor payloads or versions.
- Read Core’s `Config.DEBUG` from `health_status.core.debug`.
- Source distribution uses `show_charts` and non-negative `source_distribution_limit` (default 3 even without a user). Zero hides the chart. Group remaining sources as Other. Cap SQL `LIMIT` at total news items to prevent overflow. Profile saves invalidate the cache.

## Dashboard library

- Overview uses profile settings. Dashboards store ordered card keys referencing live searches and collections. Sync directory renames and deletions in the source transaction. Pins belong to the viewer.
- Failed statistics reads leave other cards usable. Failed HTMX pin changes preserve the list and show a notification. Redis invalidation failures are logged after successful writes.
- `DashboardLibraryService(viewer)` checks access and card membership on each read. With `ASSESS_ACCESS`, readers can open the [shared dashboard](../user/dashboard/_index.md#sharing-and-pinning) owner’s private items. Other owners’ items require active standalone shares. Apply viewer ACL/TLP to bookmark counts and stories.
- `DataPersistenceLayer` caches `models/dashboard.py` responses by viewer, endpoint and query for 30 seconds. Invalidate affected users on sharing, pin, layout, profile, bookmark, tag or access changes. Core authorizes and renders item and card reads before returning 304 on ETag matches.

See the [roadmap](../dashboard-roadmap.md).

## Token usage

- `src/core/core/service/token_usage.py` records one row per LLM call with copied feature (`LLM_FEATURES`), endpoint ID/name and model, without foreign keys. Input includes cached tokens and output includes reasoning. Missing values stay NULL (`–`). `calls_without_usage` counts missing reports.
- All admins see **Overview → Token usage**. Both `admin.token_usage` and `GET /api/config/token-usage` require `ADMIN_OPERATIONS`. Group UTC days by feature (page default, 30 days), endpoint or model. Stack uncached input, cached input and output.
- Token and country charts use server-side Plotly Express. After upgrades restart the Tailwind watcher to rebuild `vendor/plotly-<version>.min.js` from the locked package. Map data uses Plotly’s CDN.
