---
title: "Story import and export"
description: Download Stories as JSON, upload a file and follow the import in My Tasks.
weight: 30
---

## Export selected Stories

In **Assess**, open **Share → Export to JSON** on a Story or a selection. The download includes attributes and tags. You need Assess access, read access to every linked source and TLP clearance for every Story and News Item. If a Story changes or becomes unavailable, reload Assess and select again.

## Export from Settings

**Admin → Settings → Export Stories** requires `ADMIN_OPERATIONS`. It covers the whole instance, including content outside your Assess permissions.

1. Optionally filter by Story creation time in your profile timezone. **From** and **To** are inclusive. **From** alone ends now. Avoid future dates, reversed ranges and skipped or repeated local times.
2. **Export stories** includes Story IDs and dates plus News Item IDs, titles and content. **Export with metadata** adds attributes, tags and other supported metadata.
3. Keep the page open until the download finishes. If it times out, try a shorter date range. Start a new download if interrupted.

## Import a file

Open **Assess → Create manual news item → From file** or **Admin → Settings → Import Stories**. Both require `ASSESS_CREATE`.

1. Select the JSON from Assess (an object with an `items` array) or Settings (an array). You can also import a single Story or News Item or an array of News Items. Keep each batch to one type.
2. Keep the tab open during upload. Once **My Tasks** opens, you can leave or close the browser. Refresh the task list to check progress.
3. **Success** shows the number imported. **Failure** means nothing from the file was saved. Correct the problem and start a fresh upload.

If the connection drops, follow the **My Tasks** link on the form before trying again. A receipt can take time to appear. If the task is running, wait and refresh. After a Core restart allow at least 30 seconds for an interrupted import to be detected. If no task appears, resubmit the same file from the original form to reuse its attempt ID. Uploads start from the beginning.

## Transfer limits

- A file can contain up to 512 MB (512,000,000 bytes). Without JavaScript, the entire form must fit within 50 MiB. Keep each record under 49 MiB including nested items. The 50 MiB parsing limit includes UTF-8 conversion, whitespace and read-ahead. Nesting is limited to 64 levels and each record to one million parser events.
- Invalid records, duplicate IDs and duplicate News Item hashes cancel the whole batch. Imports never merge or overwrite existing content.
- Whole Stories preserve grouping. Standalone News Items each get a new Story. Minimal exports and missing sources use the manual source. Review the destination source after import.
- Files omit attachment bytes and discussion history. Imports start a new revision history. Use [backup and restore](../admin/backup-restore.md) to preserve attachments, votes, bookmarks, ordering and report links.
