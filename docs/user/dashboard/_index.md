---
title: "Dashboard"
description: Review workflow counts, build dashboards and pin shared items.
weight: 7
---

**Overview** shows [workflow counts](#workflow-cards) and the first three cards in each group below. Select **Show more** for the rest.

- **Recently Active Tags** ranks up to five tags per type by all-time Story count. Each matching tag counts the Story once. Select a tag to filter Assess or a heading for [tables and maps](settings.md).
- **Saved Filters** opens searches in Assess. **Delete** removes a search from your profile.

![Dashboard overview](../images/dashboard.png)

## Personal dashboards

Choose **New dashboard** in the sidebar. Name it, add cards, reorder them with the arrows and select **Save dashboard**. Use **Edit dashboard** for changes.

To see the optional signal, enable [PizzINT](settings.md#pizzint--doughcon) under **Overview → Edit Dashboard**, even for shared dashboards.

![Dashboard editor with Analyze above Assess](../images/dashboard-editor.png)

## Sharing and pinning

Items start private. Signed-in colleagues can view shared dashboards. **Searches and collections require Assess access**, even on a dashboard. Sharing is read-only and respects Story permissions.

- **Share this dashboard** lets readers open the private searches and collections you include. Remove a card or unshare the dashboard to revoke that access.
- To list a [search](../assess/filter-lists.md#saved-filters) or [collection](../assess/bookmarks.md) separately, enable **Sharing** in Assess and select **Save sharing**. Unsharing removes pins and disables that card on colleagues’ dashboards.

![Shared searches and collections](../images/dashboard-directory.png)

In **Browse shared**, filter by name, owner or type. **Pin** adds a live sidebar link. Pinned searches and collections also appear in Assess.

![Pinned dashboard in the sidebar](../images/dashboard-pinned.png)

## Workflow cards

Select a title to open its workspace. Counts are cached for 30 seconds. For service health and queues, see the [Admin Dashboard](administration.md).

| Card | Counts |
| --- | --- |
| [Assess](../assess/_index.md) | News Items and Stories |
| [Analyze](../analyze/_index.md) | Completed and in-progress Reports |
| [Publish](../publish/_index.md) | All Products, including unpublished ones |
| [Connectors](conflict-resolution.md) | Visible pending Story and News Item conflicts by incoming Story |

The first three totals are instance-wide. **This week** runs from Monday 00:00 UTC through now, using publication dates for News Items and creation dates otherwise.

## Start analyst review

From the Assess card, start a review with an incomplete Report or create one with a title and Report Type.

Review a snapshot of unread Stories from the [current shift](../settings/_index.md), newest first. **Add** (`A`) attaches a Story to the Report. Both **Add** and **Dismiss** (`D`) mark it read and clear Important. **Skip** (`S`) leaves it unchanged. Shortcuts work outside text fields.

Finish the Report, then publish manually. Publish opens the sole matching Product or starts one with the Report selected.

[Required permissions](../admin/user-management.md) include Assess (access, update), Analyze (access, create, update) and Publish (access, create).
