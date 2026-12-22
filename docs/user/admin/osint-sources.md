---
title: "OSINT Sources"
description: "Configure, preview, import, export, and collect OSINT sources."
weight: 3
---

## Functionalities

OSINT Sources define where collectors gather data from. Administrators can:

- Create and edit sources.
- Enable or disable scheduled collection.
- Assign a source rank and icon.
- Preview collector output before ingesting it into Assess.
- Import and export source configuration as JSON.
- Collect one source or all sources on demand.

## Create a new source

1. Select **New Item** to open editor at the bottom.
2. Enter a **Name** and, optionally, a **Description**.
3. Select a collector. See [Collectors](collectors/_index.md).
4. Configure collector parameters.
5. Save the source.

Use **Source Rank** to prioritize or classify sources for analyst workflows. Upload an icon when source identity should be visible on Story and News Item cards.

## Stop or resume collection

On **Scheduler** or **OSINT Sources**, an administrator with the `ADMIN_OPERATIONS` permission can select **Stop collectors**. The stop applies to the whole instance and persists across restarts until an administrator selects **Resume collectors**. Both pages show interruption progress.

Administrators without access to worker statistics can open **Scheduler** to use the collector controls.

The stop blocks scheduled collection, **Collect**, **Collect All**, live source previews, and **From URL** in the news item editor. Saved news and completed previews remain readable. Manual news entry and JSON file import remain available.

Stopping requests interruption of running collectors. Waiting jobs can stay in the queue and skip collection when a worker picks them up. OSINT Sources shows whether interruption is confirmed. Core saves the stop even when it cannot reach Redis. Until the queue confirms the stop, scheduled or previously queued jobs may still run. Use **Retry interruption** to apply the saved stop and check the queue. Once the queue confirms the stop and active runs have ended, you can resume even with jobs still waiting. Resuming allows new manual collection immediately and preserves each source's enabled state and schedule. Missed slots are skipped.

If Redis loses its data, its empty job registry cannot confirm that earlier collectors stopped. Keep collection stopped, verify that every collector worker active before the loss has finished or restarted, then select **Confirm interruption**. This leaves collection stopped until you select **Resume collectors**. If Resume was saved while the queue was recovering, collection resumes when Core restores the gate.

Deploy the updated Core, worker and cron services together before relying on the stop. Active jobs can make further requests until interruption succeeds. A fetch may already have processed content. Patch affected components and investigate suspected compromise before resuming. Opening a publisher link in a browser or generating a PDF with external resources can still make network requests.

## Preview a source

Use **Preview** from the source editor or table actions to run the collector without storing the result in Assess. Preview results are shown as Story cards. If a preview fails, use **Retrigger preview** after adjusting the source configuration.

Preview is especially useful for RSS, Simple Web, and RT sources where XPath, headers, proxies, or content extraction settings may need tuning.

## Enable and disable sources

The source state button controls whether the source is active for scheduled collection. Disabling a source unschedules its Redis/RQ cron job; enabling it schedules the source again when it has a refresh interval.

## Import sources

Select **Import** and choose the source JSON file. Imports support current exports and legacy source JSON formats.

## Export sources

Select **Export** to download a JSON file. If sources are selected, only those sources are exported; otherwise all visible sources are exported.

## Collect from sources

Use **Collect** to collect one source, or **Collect All** to collect all enabled sources. Collection is worker-backed; if the job is queued but does not run, verify worker health in [Background Jobs](../getting-started/07_background-jobs.md).

Source details show the lifetime number of collected items and the items collected in the last 24 hours, 7 days (default) or 30 days. Changing the period leaves the lifetime total unchanged.

## Deleting sources

Deleting a source also discards pending story and article reviews that contain incoming articles from it. This removes the whole review, even when it includes other sources. If the source has saved articles, deletion requires **Force** and removes those articles and any stories left empty.

## Collection updates and fuzzy grouping

For worker collection, Core matches the sanitized URL within a source regardless of age or text length. The newest collected legacy duplicate wins. Without a URL, only exact source, title and body matches count as repeats. Manual entry, file imports and MISP/RT sync use separate rules.

- **Known URL** — Update changed title, body, author or language. Keep omitted fields, item ID, collection date, analyst edits, tags and memberships. Supply at least a title or body. History shows before and after values.
- **Publication date** — Skip older versions and process equal dates in arrival order. A newer date alone changes only the publication date.
- **New item** — Keep distinct URLs even at 100% similarity. Append to the strongest qualifying same-source story. Ties across stories start a new one. RT-managed stories cannot receive updates or automatic additions.

Changes and grouping record revisions, mark stories unread and refresh MISP. Shift uses publication dates. Published products stay unchanged. Items commit individually. Results include created, updated, grouped, unchanged and stale counts plus saved IDs on partial failure. Bots run once for affected stories. Check scheduling warnings. Unchanged or stale runs return `NOT_MODIFIED`.

Set these controls in **Admin Settings → Collection Similarity Matching**, the settings API or `PRE_SEED_SETTINGS`. Changes apply on the next collection.

| Setting | Default | Range |
| --- | --- | --- |
| `collection_group_threshold` | 85 | 1–100 |
| `collection_lookback_days` | 30 | 1–36500 |

Core compares fingerprints of normalized bodies of at least 256 UTF-8 bytes within the collection window. Short summaries and boilerplate can mislead. The PostgreSQL upgrade backfills only the initial window. Increasing it later leaves older items unindexed.

Only fetched articles are checked. Feed validators apply to the feed alone. A 304 or entry limit can prevent revisits.

## News-item images

Enable **Collect images (experimental)** on RSS, Simple Web, or Mastodon sources. Only new or changed articles trigger capture. Image-only changes are skipped.

- Collectors try up to eight candidates per item. RSS tries enclosures first, then images in article order. On decode failure the collector tries any fallback, reports skipped images, and saves the article.
- **Admin Settings → Limits & retention → Images per news item** keeps 1–8 distinct files (default 8). Lowering it preserves existing images. Static JPEG, PNG, and WebP files may each use up to 5 MiB and 20 megapixels.
- Requests use source proxies and applicable cookies and can reach private hosts. Restrict worker egress. Database backups include original attachments. Story JSON exports omit file bytes.

See [Assess image search](../assess/_index.md#news-item-images) and [Image2Text captioning](bots.md#image-descriptions).
