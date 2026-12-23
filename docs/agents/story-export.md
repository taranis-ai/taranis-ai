# Story transfers

Start with the [API and permissions](../story-exports.md), [user workflows](../user/assess/story-transfers.md) and [deployment limits](../../docker/README.md#story-transfers).

## Contracts

- **Assess** bypasses list pagination and caches. Preserve selection order. Return a generic 404 if any Story, News Item or linked source fails [access checks](rbac-acl.md).
- **Settings** converts profile-local dates to UTC. Apply inclusive bounds to `Story.created`. Instance exports require `ADMIN_OPERATIONS` and bypass Assess ACLs.
- **Metadata and selection exports** use [`Story.to_export_dict()`](../../src/core/core/model/story.py) and batched relationships. Keep worker maps separate. Omit report counts, [comments](../../src/core/core/model/comment.py), file bytes and local ordering fields.
- **Both downloads** finish a local temporary file in one read snapshot, then recheck access and selected revisions. Page 100 parents at a time and fetch News Items separately to avoid repeating the full order for each item. Hold the export slot through response close. Allow 600 seconds for the frontend read. The shared Nginx timeout covers chat and exports.
- **Both forms** use [one upload](../../src/frontend/frontend/templates/assess/story_import_form.html). HTMX sends a File with the existing CSRF header. Keep `hx-config="timeout:0"` on this form so a slow upload can exceed 60 seconds. Nginx enforces inactivity limits. The native multipart fallback keeps the ordinary request limit. The frontend streams both to `POST /api/assess/imports`. Preserve synchronous `POST /api/assess/import` and shared [record validation](../../src/core/core/service/story.py).
- **File imports** run in a [fresh Core app context](../../src/core/core/service/story_file_import.py). The [Task](../../src/core/core/model/task.py) claim holds a row lock through import and SUCCESS. Roll back before conditional FAILURE. Owner reads and cleanup skip locked rows, allowing 30 seconds for handoff. Age alone cannot prove interruption. Never replay a job after a lost reply.

## Checks

[Staging and dates](../../src/core/tests/application/admin_console/operations/test_admin_api.py) · [Receipts](../../src/core/tests/application/user_workspace/test_user_tasks.py) · [Permissions](../../src/core/tests/application/mixed_flows/security/test_rbac.py) · [Settings and imports](../../src/frontend/tests/playwright/test_e2e_admin.py) · [Assess selection](../../src/frontend/tests/playwright/test_e2e_user.py)
