# Dashboard Cards

Load for workflow counts, [analyst review](analyst-review.md), dashboard sharing, admin health or token usage.

## Contracts

- Keep [workflow counts](../user/dashboard/_index.md#workflow-cards) instance-wide and preserve the analyst review permission gate. Cache the Dashboard response for 30 seconds. Weekly counts include Monday 00:00 UTC through now, using publication time for news items and creation time otherwise.
- Read Core’s `Config.DEBUG` from the existing `health_status.core.debug` snapshot.
- Source distribution uses `show_charts` and `source_distribution_limit` (non-negative integer, default 3 even without a user). Zero hides the chart. Group remaining sources as Other. Cap SQL `LIMIT` at total news items to avoid overflow without imposing a profile maximum. Profile saves invalidate the cache.

## Dashboard library

- Overview uses profile settings. Personal dashboards store ordered card keys. Shares reference profile searches or bookmark rows. Sync directory renames and deletions in the source transaction. Pins belong to the viewer.
- `DashboardLibraryService(viewer)` checks dashboard access and card membership on every read. Sharing is read-only. With `ASSESS_ACCESS`, readers can open the owner’s private items through the dashboard. Other owners’ items require an active standalone share. Apply viewer ACL/TLP to bookmark counts and stories.
- Use `DataPersistenceLayer` with `models/dashboard.py`. Cache by viewer, endpoint and query for 30 seconds. Invalidate across affected users on sharing, pin, layout, profile, bookmark, tag or access changes. Revalidate items and cards by ETag. Core authorizes and renders before returning 304.

See the [dashboard roadmap](../dashboard-roadmap.md) for planned work.

## Token usage

- `token_usage` stores one row per LLM call with feature (`LLM_FEATURES`), endpoint ID/name and model copied without foreign keys. Input includes cached tokens and output includes reasoning. Missing values stay NULL (displayed as `–`). `calls_without_usage` counts missing reports.
- `GET /api/config/token-usage` groups UTC days by feature, endpoint or model. The API and **Overview → Token usage** (`admin.token_usage`) require `ADMIN_OPERATIONS` even though all admins see the link. The page requests 30 days by default with `group_by=feature` and stacks uncached input, cached input and output.
- `token_usage_views.py` and the country chart use server-side Plotly Express. Restart the Tailwind watcher after Plotly upgrades so `src/frontend/build_tailwindcss.sh` regenerates `vendor/plotly-<version>.min.js` from the locked package. Map data still comes from Plotly’s CDN.

## Code and Tests

See `src/core/core/service/{dashboard,dashboard_library,token_usage}.py` and `src/frontend/frontend/templates/dashboard/workflow_card.html`. Cover week boundaries in service tests and navigation in the dashboard browser workflow.
