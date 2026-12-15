# Dashboard Cards

Load for workflow counts, sharing, [admin health](frontend-development.md#rendering-and-state) or token usage.

## Workflow cards

- Test [workflow counts](../user/dashboard/_index.md#workflow-cards) at UTC week boundaries and [analyst review](analyst-review.md) navigation with its permission gate.
- `visible_conflict_counts` batches ownership and visibility checks without generating editor payloads or versions.
- Source distribution requires `show_charts`. Keep `source_distribution_limit` non-negative (default 3 even without a user, 0 hides the chart). Group remaining sources as Other. Cap SQL `LIMIT` at total news items to prevent overflow.

## Dashboard library

- Overview uses profile settings. Personal dashboards store ordered keys. Sync directory renames and deletions in the source transaction.
- Before ETag validation, `DashboardLibraryService` checks [sharing](../user/dashboard/_index.md#sharing-and-pinning), `ASSESS_ACCESS` for searches and collections, and card membership. Other owners’ cards need active standalone shares. Apply viewer ACL/TLP to bookmark counts and Stories.
- `DataPersistenceLayer` caches reads by viewer, endpoint and query for 30 seconds. Invalidate on sharing, pin, layout, profile, bookmark, tag or access changes. Log Redis failures without failing committed writes.
- Keep other cards visible if statistics fail. On HTMX pin or refresh errors, notify the viewer and preserve the list.

See the [roadmap](../dashboard-roadmap.md).

## Token usage

- `src/core/core/service/token_usage.py` records one row per LLM call with copied feature (`LLM_FEATURES`), endpoint ID/name and model, without foreign keys. Input includes cached tokens and output includes reasoning. Missing values stay NULL (`–`). `calls_without_usage` counts missing reports.
- All admins see **Overview → Token usage**. Both `admin.token_usage` and `GET /api/config/token-usage` require `ADMIN_OPERATIONS`. Group UTC days by feature (page default, 30 days), endpoint or model. Stack uncached input, cached input and output.
- Token and country charts use server-side Plotly Express. After upgrades restart the Tailwind watcher to rebuild `vendor/plotly-<version>.min.js` from the locked package. Map data uses Plotly’s CDN.
