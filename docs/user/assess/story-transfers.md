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

- Upload JSON from Assess (one `items` array) or Settings (a plain array). You can also import a single Story or News Item. Each array must contain only one type.
- Keep the tab open. Files up to 1 MB upload in one request. For larger files, you can **Pause**, **Resume upload** or **Discard upload**. After a reload, select the unchanged file in the same tab.
- Without JavaScript, the whole file must fit in one request (50 MiB by default, including form data). Pause and resume require JavaScript.
- After upload, track the queued import in **My Tasks**. If **View earlier import** appears, check it before resubmitting.

Invalid records, duplicate IDs or duplicate News Item hashes cancel the import. Whole Stories preserve grouping. Standalone items each get a new Story. Unknown sources use the manual source.

## Transfer limits

By default, two files up to 512 MB each can be active, with one upload per user. Aim for under 49 MiB per record, including nested News Items. The 50 MiB buffer also counts whitespace and data read ahead.

The default 24-hour lifetime starts when you begin an upload or request a Settings export. Restarting the bundled Redis service clears temporary files. Check **Assess** before retrying an uncertain import.

Use [backup and restore](../admin/backup-restore.md) to preserve attachments, votes, bookmarks, ordering and report links.
