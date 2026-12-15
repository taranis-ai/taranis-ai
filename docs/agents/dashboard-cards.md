# Dashboard Cards

Load for: Dashboard workflow cards, weekly counts, the analyst review entry, or admin service health.

## Contracts

Assess counts news items/stories, Analyze separates completed/in-progress reports, Publish counts products (not published or ready products), and Connectors counts each visible pending story or article review once per incoming story. `visible_conflict_counts` batches live owner and visibility checks, skipping editor payloads and version generation. Keep existing dashboard-wide scope and the [analyst review](analyst-review.md) permission gate.

Weekly counts run from Monday 00:00 UTC through now, inclusive, excluding future content. News items use publication time; stories/reports/products use creation time. This is not a rolling seven-day window. The shared Dashboard response uses the 30-second frontend cache.

Dashboard `health_status.core.debug` comes from the shared Core health response and reflects Core's `Config.DEBUG`. The admin health card consumes that existing snapshot without another Core request.

Source distribution respects per-user `show_charts` and `source_distribution_limit` (default 3, non-negative integer). Zero disables it, including Other; positive limits group remaining sources as Other. Profile saves invalidate the dashboard cache. The authenticated query uses the user profile; calls without a user retain the default.

The source query caps its SQL limit at the total news-item count, so even configured integers beyond the database's binding range show all available sources without overflowing. No fixed product maximum applies.

`token_usage` stores one row per LLM provider call (feature from `LLM_FEATURES`, endpoint ID/name and model as copies, no foreign keys). Cached input is part of input and reasoning part of output; unreported values stay NULL, never 0. `GET /api/config/token-usage` (`ADMIN_OPERATIONS`) returns daily UTC buckets by feature, endpoint, or model; `calls_without_usage` counts calls without a usage report. Normalizer and aggregation: `src/core/core/service/token_usage.py`.

The **Token usage** admin page (`admin.token_usage`, under Overview) is separate from the Admin Dashboard. The page requires `ADMIN_OPERATIONS`; like Notifications, its sidebar entry is shown to all admins. It fetches the default 30 days with `group_by=feature`, stacks daily uncached input (input minus cached), cached input, and output, and lists features with reported values only (`–` for NULL). The chart renders server-side with plotly.express like the cluster country chart (`build_chart_figure` in `src/frontend/frontend/views/admin_views/token_usage_views.py`). Both charts load plotly.js as the static asset `vendor/plotly-<version>.min.js`, which `src/frontend/build_tailwindcss.sh` writes from the locked Python package; restart the Tailwind watcher after a plotly upgrade. The country chart's map data still comes from plotly's CDN.

## Code and Tests

`src/core/core/service/dashboard.py`, `src/models/models/dashboard.py`, `src/frontend/frontend/templates/dashboard/user_item_cards.html`.

Extend existing dashboard service coverage for calendar boundaries and the user dashboard browser workflow for navigation.
