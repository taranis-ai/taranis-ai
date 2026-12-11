# Story Export

Load for: Settings story transfers, Assess card/bulk JSON sharing, story serializers, and export date filters.

## Contracts

- Stories are the primary transfer format; standalone news items are a secondary import format, with no dedicated export workflow. Both file-import screens share `assess/story_import_help.html`: accepted formats, separate parent stories, duplicate rejection, and the transfer-guide link. Settings explains minimal versus metadata exports and their instance-wide scope.
- Settings uses `settings/settings.html` → `settings/story_transfer.html` → the admin settings download proxy → Core `/api/settings/export-stories`. This requires `ADMIN_OPERATIONS` and exports the instance, without content ACL filtering.
- Settings downloads remain JSON arrays. The minimal format contains story ID, UTC creation time, and news-item ID/title/content. Metadata export adds story attributes and retains its existing fields, including detailed news items. Both include stories without news items (kept in a report) with `news_items: []`. Import rejects stories with an empty `news_items` list with HTTP 400. Neither export calls `to_detail_dict()` or queries report counts.
- Date inputs and their maximum use the user's profile timezone through the `select_timezone()` fallback. The frontend converts local dates to UTC before forwarding to Core, using each date's daylight-saving offset. Nonexistent or ambiguous local times are rejected. Core API dates retain their UTC/explicit-offset contract; bounds are inclusive and apply to `Story.created`. Blank bounds are optional, future dates and reversed ranges are errors. A From-only range ends at the current time.
- Assess cards and bulk sharing use `story_actions.html` → the sharing dialog/page → frontend `/story/export` → Core `/api/assess/stories/export`. Downloads bypass frontend story caches and list pagination. They keep the `{total_count, items}` envelope and shared model import allowlists, including story/news-item attributes and news-item tags.
- Selected exports require `ASSESS_ACCESS`, story and news-item TLP access, and read access to every linked source. Missing or inaccessible selections return a generic 404 without downloading a partial file. Repeated IDs are deduplicated; selection order is retained. Read-only source ACLs permit export.
- `Story.to_export_dict()` adds attributes to the base payload without UI-only detail counts. Worker payload maps remain distinct because NLP/MISP consumers require them. Export relationships are loaded in batches.
- Comments live in a separate authenticated discussion API. Story updates containing the retired `comments` field return HTTP 400 and direct callers to that API. Story exports, connector payloads, and new Story snapshots omit discussion data. Existing PostgreSQL Story comment text migrates through Yoyo without author or timestamp attribution.
- Local news-item order is reflected in exported arrays, but the local order column is excluded and is not restored on import. These transfers are content exports, not full database backups; user votes, bookmarks, and report relationships are not restored.
- Both Admin import and Assess “Create from file” forward the original JSON to Core `/api/assess/import`. Core accepts the Assess `{total_count, items}` envelope, Admin arrays (minimal or metadata), and single story/news-item objects or homogeneous arrays. Minimal news items default to the manual source. Standalone news items receive new parent stories, ignoring exported parent IDs, so they appear in Assess. Imports are atomic; duplicate IDs/hashes fail without overwriting existing content. Assess form/retry behavior belongs in [News Item Creation](news-item-creation.md).

## Code and Tests

`src/core/core/model/story.py`, `src/core/core/service/story.py`, `src/core/core/service/admin.py`, `src/core/core/api/assess.py`, `src/models/models/admin.py`, and frontend `story_views.py`/`admin_views/settings_views.py`.

Coverage: Core RBAC exports (selection, ACL/TLP, ordering), admin API exports/dates, frontend Settings timezone/DST conversion, `test_story_export`, and admin settings browser workflow. The maximum-date assertion allows the current or prior minute to tolerate render-time rollover.
