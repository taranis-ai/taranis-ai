# Story transfers

Start with the [API and permissions](../story-exports.md), [user workflows](../user/assess/story-transfers.md) and [Redis lifecycle](../large-file-transfers.md).

## Contracts

- **Assess** bypasses list pagination and caches. Preserve selection order. Return a generic 404 if any Story, News Item or linked source fails [access checks](rbac-acl.md).
- **Settings** converts profile-local dates to UTC. Apply inclusive bounds to `Story.created`. Only the owner with current admin permission can download or delete a ready file.
- **Metadata and selection exports** use [`Story.to_export_dict()`](../../src/core/core/model/story.py) and batched relationships. Keep worker maps separate. Omit report counts, [comments](../../src/core/core/model/comment.py), file bytes and local ordering fields.
- **Import** shares [record validation](../../src/core/core/service/story.py) across both APIs. The staged parser limits UTF-8 input between records, including read-ahead. Roll back the batch on error.
- **Browser uploads** use the multipart form up to 1 MB or without JavaScript. For larger files, HTMX posts control requests to [StoryView](../../src/frontend/frontend/views/story_views.py). The [browser](../../src/frontend/frontend/static/js/story-upload.js) keeps the reservation per user and tab, verifies saved parts, and sends binary PUTs. Recover a lost reservation before changing sizes. Matching file metadata alone cannot prove a retry.

## Checks

[Staging and dates](../../src/core/tests/application/admin_console/operations/test_admin_api.py) · [Permissions](../../src/core/tests/application/mixed_flows/security/test_rbac.py) · [Settings and imports](../../src/frontend/tests/playwright/test_e2e_admin.py) · [Assess selection](../../src/frontend/tests/playwright/test_e2e_user.py)
