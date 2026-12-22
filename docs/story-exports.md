# Story transfer API

See the [user guide](user/assess/story-transfers.md) for formats and retry steps. All paths below start with `/api`.

| Operation | Endpoint | Required permission |
| --- | --- | --- |
| Selected Stories | `GET /assess/stories/export` | `ASSESS_ACCESS` and read access to the full selection |
| Instance export | `GET /settings/export-stories` for JSON or `POST` to queue a file | `ADMIN_OPERATIONS` |
| Import | `POST /assess/import` for JSON or `POST /assess/imports` to reserve an upload | `ASSESS_CREATE` |

Assess returns `{total_count, items}` in selection order, without duplicate IDs. Settings exports are JSON arrays. Pass `timefrom` and `timeto` in UTC or with an explicit offset.

The Settings POST returns a job ID. The owner can download the ready file or request a single byte range. Browser imports and Settings exports require queues. Integrations can use the synchronous endpoints.

For uploads, completion and downloads, see the [OpenAPI definitions](../src/core/core/static/openapi3_1.yaml) and [temporary file lifecycle](large-file-transfers.md).
