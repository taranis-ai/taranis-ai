# Dashboard Cards

Load for: Dashboard workflow cards, weekly counts, the analyst review entry, or admin collector status.

## Contracts

Assess counts news items/stories, Analyze separates completed/in-progress reports, Publish counts products (not published or ready products), and Connectors separates story/news-item conflicts. Keep existing dashboard-wide scope and the [analyst review](analyst-review.md) permission gate.

Weekly counts run from Monday 00:00 UTC through now, inclusive, excluding future content. News items use publication time; stories/reports/products use creation time. This is not a rolling seven-day window. The shared Dashboard response uses the 30-second frontend cache.

Dashboard `health_status.core.debug` comes from the shared Core health response and reflects Core's `Config.DEBUG`. The admin health card consumes that existing snapshot without another Core request.

The Admin Dashboard reads [collector status](osint-source-management.md#emergency-collector-stop) independently of cached statistics and service health. The status panel refreshes on collector changes, reconnects, and scheduler events while interruption is pending. Refresh status also works when realtime is unavailable.

Source distribution respects per-user `show_charts` and `source_distribution_limit` (default 3, non-negative integer). Zero disables it, including Other; positive limits group remaining sources as Other. Profile saves invalidate the dashboard cache. The authenticated query uses the user profile; calls without a user retain the default.

The source query caps its SQL limit at the total news-item count, so even configured integers beyond the database's binding range show all available sources without overflowing. No fixed product maximum applies.

## Dashboard library

The built-in Overview retains the profile dashboard settings. Personal dashboards store ordered card keys. Searches and bookmark collections remain authoritative in the owner’s profile and bookmark table. The library stores references for standalone shares and user-specific pins. Synchronize directory names/deletions in the source transaction.

Dashboard library routes delegate to `DashboardLibraryService` with an explicit viewer. Frontend reads and writes go through DataPersistence using the contracts in `models/dashboard.py`. The user-scoped 30-second library cache includes the endpoint and query in its keys. Sharing, pin, layout, profile, bookmark, tag and access changes invalidate the affected library cache across users. Item and card reads revalidate cached content with Core using ETags. Core authorizes and renders the current representation before returning 304. Core checks both dashboard membership and item ownership or standalone sharing on each card read. Owner-relative references can be private inside the shared dashboard. A foreign reference requires its live standalone share. Bookmark counts and story lists use the viewer’s Assess ACL/TLP query. Sharing grants read access only.

The [dashboard roadmap](../dashboard-roadmap.md) tracks planned integrations and layout work.

## Code and Tests

`src/core/core/service/dashboard.py`, `src/models/models/dashboard.py`, `src/frontend/frontend/templates/dashboard/user_item_cards.html`.

Extend existing dashboard service coverage for calendar boundaries and the user dashboard browser workflow for navigation.

The admin collector panel lives in `admin_dashboard/collector_status.html` and `dashboard_views.py`. The emergency stop workflow is covered in `test_e2e_rq_tasks.py`.
