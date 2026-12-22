# Dashboard Cards

Load for sharing, [admin health](frontend-development.md#rendering-and-state), workflow cards or token usage.

## Workflow cards

- Test [counts](../user/dashboard/_index.md#workflow-cards) at UTC week boundaries and the [analyst review](analyst-review.md) permission gate.
- `visible_conflict_counts` batches ownership and visibility checks without generating editor payloads or versions.
- Source distribution requires `show_charts`. Keep `source_distribution_limit` non-negative (default 3 even without a user, 0 hides the chart). Group remaining sources as Other and cap SQL `LIMIT` at total news items to avoid overflow.

## Dashboard library

- Profiles configure Overview. [Personal dashboards](../dashboard-roadmap.md) store ordered card keys. Edits and deletes require the original revision. SQLAlchemy checks it at write time. Only the owner can request prior layouts with `history=1`.
- Sync directory changes and remove deleted search keys from dashboards in the source transaction. Profile imports can reuse IDs. Lock the owner before the bookmark when both rows change.
- On every item and card read, `DashboardLibraryService` checks [sharing rules](../user/dashboard/_index.md#sharing-and-pinning), card membership and `ASSESS_ACCESS` for searches and collections. Require active shares for other owners’ cards. Filter bookmark counts and Stories by viewer ACL/TLP.
- Library reads go directly to Core. If a shared search has no valid criteria, return 404 to avoid opening the reader's default search.
- Statistics failures leave other cards visible. Library writes preserve Core’s 401, 403, 404 and 409 responses. HTMX pin and refresh errors use `oob=False` so the search dialog can select `#notification-message` without replacing the list.

## Token usage

- Only successful [Chat turns](analyst-chat.md#contracts) and [bot runs](llm-endpoints.md#execution) record usage via [`TokenUsage.record`](../../src/core/core/model/token_usage.py). Rows retain endpoint and model snapshots. The [service](../../src/core/core/service/token_usage.py) groups UTC days by feature, endpoint or model. Missing values stay NULL (`–`). `calls_without_usage` counts missing reports.
- All admins see **Overview → Token usage**. The page and `GET /api/config/token-usage` require `ADMIN_OPERATIONS`. The 30-day chart stacks total tokens (input plus output) by feature; the table splits them by token type.
- Token and country charts use Plotly Express. Restart the Tailwind watcher after upgrades to rebuild `vendor/plotly-<version>.min.js` from the locked package. Map data uses Plotly’s CDN.
