# Story transfer API

See the [user guide](user/assess/story-transfers.md) for formats and retry steps and [OpenAPI](../src/core/core/static/openapi3_1.yaml) for parameters.

| Request | Permission | Result |
| --- | --- | --- |
| `GET /api/assess/stories/export` | `ASSESS_ACCESS` and read access to every Story, News Item and source | `{total_count, items}` in selection order, deduplicated. Repeat `story_ids` for a selection. |
| `GET /api/settings/export-stories` | `ADMIN_OPERATIONS` | Instance-wide array. Set `metadata=true` for attributes and detailed News Items. Inclusive `timefrom` and `timeto` use UTC or explicit offsets. |
| `POST /api/assess/import` | `ASSESS_CREATE` | Synchronous JSON response with `imported_stories` or `imported_news_items`. |
| `POST /api/assess/imports` | `ASSESS_CREATE` | After staging and handoff, HTTP 202 with `{"id":"story-import-<uuid>"}`. |

For a file, send uncompressed JSON bytes as `application/octet-stream` with `Content-Length` from 1 to 512,000,000 and a fresh UUID in `X-Import-ID`. Keep that UUID. Check `GET /api/tasks/user?search=<uuid>` as the owner after acceptance or a lost response. While the receipt exists, another submission with that ID returns 409 and cannot start a second import. A missing result can still mean the request is in flight. Never automatically retry.

RUNNING includes handoff. SUCCESS commits with the data. FAILURE means the batch rolled back. After an interruption, a task read can resolve an unlocked receipt once it is 30 seconds old. Active imports remain protected by the database transaction.

Downloads start after the entire file has been generated and access rechecked. A busy Core process returns 429 with `Retry-After` for that operation. Insufficient temporary space returns 507. See [storage and proxy sizing](../docker/README.md#story-transfers).
