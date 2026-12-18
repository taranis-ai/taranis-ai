# OSINT Source Management

Load for: Source administration, bulk creation/deletion, curated lists, source groups, `/admin/sources`, rolling collection metrics, or version-4 source import.

## Contracts

- [Taranis](taranis-connector.md) source mappings determine ownership. Mapped sources other than local Manual are read-only. Forced deletion stays blocked even with sync off.
- Bulk creation requires at least two URL-based sources sharing all settings except name/primary URL. Supported collectors: RSS, Simple Web, Request Tracker, MISP. Keep the primary-URL mapping explicit; Mastodon/manual/PPN remain single-create.
- Reuse version-4 import for atomic sources and an optional group containing exactly those sources, including normal default-group handling and post-commit scheduling. Do not add a parallel persistence path or merge uploaded files with form defaults.
- Validate all IDs before atomic deletion. With `force=true`, advance story revisions in ID order before clearing linked Product renders across batches. Delete related items and emptied stories (via `remove_empty_story`, which detaches them from their reports with a `delete_empty_story` report revision), snapshot survivors, then clean up queues, schedules and MISP after commit. Reject nonboolean flags.
- Single and bulk deletion discard entire pending reviews referencing the source ID or key, even without force. Draft saves check JSON references under PostgreSQL key-share locks so deletion cannot miss them.
- Native row deletion redirects to the source list with a success/error flash; successful deletes invalidate the same caches as HTMX deletion.
- Curated sources/groups use unique stable names as external identities. Loading overlaps/reloads adds missing records/memberships without overwriting fields or removing anything. Renaming catalog entries creates new records on reload.
- Source-group dropdowns use `GET /config/osint-source-groups/options`: source and collector-includelist IDs/names only, ordered by name, excluding manual sources. Require group, source, and word-list permissions. Select columns directly to avoid status/icon/entry loads; admin mutations retain full cache invalidation.
- A same-name source with a different collector type (even disabled/manual) rejects the entire curated load with 409 and a rename instruction. Ordinary creation may use catalog names.
- Curated loading commits reconciliation, then schedules every selected enabled source when queues are enabled. With `QUEUE_ENABLED=false`, loading succeeds without scheduling. Scheduling failure returns 503 without undoing data; repeat loads retry existing sources too. Successful loads invalidate source/group caches.
- Bulk input errors return 400, core failures retain their status, and transport failures return 502 with the form notification.
- Detail Collect preserves unsaved edits with a notification-only response. Row/Collect All refresh the table; Collect All retains query parameters. Apply the [shared swap/error rules](frontend-development.md).
- Manual-source and status filters apply on change with JavaScript; native GET submission remains available through Apply buttons only when JavaScript is disabled. The OSINT browser workflow checks that the buttons stay hidden before and after filtering.

- Source details show rolling collection counts for the trailing 24 hours, 7 days, or 30 days, defaulting to week, alongside the lifetime news-item count. Use `NewsItem.collected`, never `NewsItem.published`.

## Emergency collector stop

Scheduler and OSINT Sources expose a persistent, instance-wide stop to `ADMIN_OPERATIONS`. The stop survives service restarts until an administrator resumes collection. Core interrupts active RQ executions. Resume requires a closed Redis gate, a confirmed registry, and zero active executions. After Redis data loss, the administrator must verify earlier workers have finished or restarted and confirm interruption. Waiting jobs can remain queued across both actions. Jobs admitted before the stop skip fetching, even after a fresh request for the same source. Until Core reaches Redis, interruption and scheduled admission are unconfirmed. Source configurations and other queues are independent. Both pages render the controls inline and update interruption progress on realtime events. With realtime offline, reload the page to see changes made elsewhere.

Scheduled and manual collection, new previews, and Assess URL fetches all honor the stop. During a stop, preview GET serves a stored result for the current source parameters or returns 409. Changing parameters rotates a durable preview revision. Redis watches the revision-specific job ID and collector gate together so concurrent retriggers share pending work. The previous result remains stored until the worker saves its replacement. Manual entry, JSON imports and reading saved articles stay available. An active run can make further requests until interrupted. A response already being processed may have reached a vulnerable decoder. Verify deployed fixes and investigate suspected compromise before resuming. Browser navigation and external assets fetched by PDF presenters are outside this control.

Source table status refreshes update the toolbar, notice, and rows while preserving search input and selections still visible on the page. Every collector action response triggers a status read because Core can commit the change before returning an error.

While the Redis suspension state is unknown, cron keeps the original collector due time and checks again on the next poll. Preview refresh and retrigger errors replace the waiting or failed preview with “Preview unavailable” and end polling.

## Code and Tests

`src/frontend/frontend/views/admin_views/source_views.py`, `src/frontend/frontend/templates/osint_source/`, `src/core/core/model/osint_source.py`, `src/core/core/api/config.py`, `src/core/core/static/curated_osint_sources.json`.

The bulk parameter fragment omits only the primary URL; ordinary requests, including `bulk=false`, retain it. Frontend builds the version-4 payload from name/URL rows and shared settings.

Tests: `src/frontend/tests/unit/views/test_views.py`, `src/core/tests/application/admin_console/configuration/test_config_api.py`, and `test_admin_osint_workflow` in `src/frontend/tests/playwright/test_e2e_admin.py`. In E2E, run Collect All before loading curated feeds while only the manual source exists; asynchronous feed collection can otherwise recreate cleaned-up stories and contaminate later workflows.

`GET /config/osint-sources/{id}?period=day|week|month` adds the rolling metric alongside `news_items_count`; the overview does not calculate or return collection activity. Count and period validation live in `src/core/core/model/osint_source.py`; the UI lives in `src/frontend/frontend/templates/osint_source/osint_source_form.html`.

Rolling-window and invalid-period coverage lives in `src/core/tests/application/admin_console/configuration/test_osint_source_validation.py`; detail rendering and period selection are covered in `src/frontend/tests/unit/views/test_views.py`.
