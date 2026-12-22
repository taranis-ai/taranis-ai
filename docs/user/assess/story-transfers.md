---
title: "Story import and export"
description: Share Stories as JSON, resume uploads and find downloads in My Tasks.
weight: 30
---

## Export selected Stories

In **Assess**, select Stories and choose **Share → Export to JSON**. The download includes attributes and tags.

You need read access to every linked source and TLP clearance for every Story and News Item. If any Story is missing or restricted, the whole export fails. Reload Assess and select again.

## Export from Settings

**Admin → Settings → Export Stories** covers the whole instance, including content outside your Assess permissions.

1. Filter by creation time in your profile timezone. **From** and **To** are optional and inclusive. **From** alone ends now. Avoid future dates, reversed ranges and skipped or repeated local times.
2. **Export stories** includes Story IDs and dates plus News Item IDs, titles and content. **Export with metadata** adds attributes and tags.
3. In **My Tasks**, select **Download** when ready. Download again until expiry or choose **Remove file** to free space.

## Import a file

Open **Assess → Create manual news item → Create from file** or **Admin → Settings → Import Stories**.

- Upload a JSON export, a single Story or News Item, or an array of one type. Assess exports need exactly one `items` array.
- Keep the tab open. You can **Pause**, **Resume upload** or **Discard upload**. After a reload, select the unchanged file in the same tab.
- Taranis queues the import after upload. You can leave and check **My Tasks** later. If you see **View earlier import**, check it before resubmitting.

## Transfer limits

Invalid records, duplicate IDs or duplicate News Item hashes cancel the import. Import whole Stories to preserve grouping. Standalone items each get a new Story. Unknown sources default to the manual source.

By default, two files can be active, with one upload per user. Keep each record under 50 MiB, including nested News Items. Files expire after 24 hours or when Redis restarts. If the result is uncertain, check **Assess** before retrying.

Use [backup and restore](../admin/backup-restore.md) to preserve attachments, votes, bookmarks, ordering and report links.
