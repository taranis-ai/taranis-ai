---
title: Assess
description: Assessing News Items and Stories
weight: 3
---

* [Description](#description)
* [Functionalities](#functionalities)


## Description

Assess is the analyst queue for collected Stories and News Items. It supports search, filtering, sorting, merging, bookmarks, report assignment, connector sharing, and review state changes.

## Functionalities

### Search

Use the Assess sidebar search for Story text search inside the current Assess view. Use the global [Omnisearch](../search/_index.md) field to search across Stories, Reports, and Products, or to open Assess with filter tokens such as:

```text
story: source:"CERT.at" tag:ransomware read:false range:last7
```

For natural-language questions and summaries, use [Chat](../chat/_index.md) when enabled. Search answers link back to Assess with the generated filters applied.

### Filters

![AssessFilters](../images/assess-nav-annotated.png)

Filter by text, source or group, tag, language, read or important status, report membership, relevance, topic, editor or date. **First Day** uses the story creation date, usually the oldest publication date. **Last Day** uses the last update, initially the entry date for manual stories.

Use [Saved filters](filter-lists.md#saved-filters) to share a search, set a default or reopen a search from the dashboard.

### Items

News items collected by [Collectors](../admin/collectors/_index.md) become visible in Assess. They can be grouped into Stories automatically by [Bots](../admin/bots.md) or manually by analysts.

![AssessStory](../images/assess-story.png)

Use the arrows to adjust relevance. Charts show daily totals for the past week. Adjusting the line chart scale changes it for all visible items.

Select stories for bulk actions. Press `Shift+R` to add them to a report or `Shift+B` to [bookmark them](bookmarks.md). In **Add to report**, search by report title or type, or use **Next** and **Previous** to browse the results. Select a report and choose **Add to report**.

Grouping and ungrouping require edit access to every affected story. If a story changes or is replaced, reopen the dialog and review the selection.

### News item images

Search captions and source descriptions in Assess. Open a story with an image count and choose **Open image** or **Open all images**.

For manual imports, enable **From URL → Collect images (experimental)**. Use **Check status** to open the first saved story.

**Edit Story → AI assisted actions → Regenerate image descriptions** replaces captions that [Image2Text](../admin/bots.md#image-descriptions) generates successfully. Failed attempts preserve existing text.

### Story import and export

Use **Share → Export to JSON** for one or more stories. Import Assess or Admin exports via **Create manual news item → Create from file** or **Admin → Settings → Import Stories**. Standalone items each get a new story. [Transfers](story-transfers.md) never overwrite existing content.

Stories from a [Taranis AI connector](../admin/connectors.md#taranis-ai-connector) use local permissions. Edits, grouping, votes and flags stay local.

### Version history

**Version History** compares adjacent revisions. Saving a new item order records a revision and preserves draft text. After a conflict, reloading the list leaves your draft on its original revision. Reapply edits to the latest story in a new tab.

### Bookmarks

[Collections](bookmarks.md) are private by default. The first bookmark creates a default collection if needed. Assess shows up to six collections. Use **All bookmarks** to manage or share them. Removing a bookmark keeps the story.

### Story editor

Open **Edit Story** to edit the title and summary, run AI assisted actions, or view classification and sentiment under **Story status**.
