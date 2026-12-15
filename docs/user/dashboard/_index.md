---
title: "Dashboard"
description: Review workflow counts, build dashboards and pin shared items.
weight: 7
---

**Overview** shows [workflow counts](#workflow-cards) and up to three cards per group. Select **Show more** for the rest.

- **Recently Active Tags** ranks up to five tags per type by the number of distinct Stories tagged across all time. Select a tag to filter Assess or a heading for [tables and maps](settings.md).
- **Saved Filters** lets you open [searches](../assess/filter-lists.md#saved-filters) in Assess or delete them from your profile.

![Dashboard overview](../images/dashboard.png)

## Personal dashboards

Choose **New dashboard** or **Edit dashboard**. Set a name, add cards, reorder them with the arrows and select **Save dashboard**.

Open **Revision history** in the editor to see earlier layouts and sharing settings. If another tab saved changes first, open the latest version and reapply your edits.

Enable [PizzINT](settings.md#pizzint--doughcon) under **Overview → Edit Dashboard** to see its card, even on shared dashboards.

![Dashboard editor with Analyze above Assess](../images/dashboard-editor.png)

## Sharing and pinning

Items start private. Sharing gives signed-in colleagues read-only access. Searches and collections always require **Assess access** and respect each reader’s Story permissions.

- **Share this dashboard** lets readers open the private searches and collections you include. Remove a card or unshare the dashboard to revoke that access.
- Deleting a saved search removes its card from your dashboards.
- To list a search or [collection](../assess/bookmarks.md) separately, use **Sharing** in Assess, then **Save sharing**. Unsharing removes pins and disables that card on colleagues’ dashboards.

![Shared searches and collections](../images/dashboard-directory.png)

In **Browse shared**, filter by name, owner or type. **Pin** adds a live sidebar link. Pinned searches and collections also appear in Assess.

![Pinned dashboard in the sidebar](../images/dashboard-pinned.png)

## Workflow cards

Card titles open workspaces. Counts are cached for 30 seconds. See the [Admin Dashboard](administration.md) for service health and queues.

| Card | Counts |
| --- | --- |
| [Assess](../assess/_index.md) | News Items and Stories |
| [Analyze](../analyze/_index.md) | Completed and in-progress Reports |
| [Publish](../publish/_index.md) | All Products, including unpublished ones |
| [Connectors](conflict-resolution.md) | Visible pending Story and News Item conflicts by incoming Story |

The first three totals are instance-wide. **This week** runs from Monday 00:00 UTC through now, using publication dates for News Items and creation dates otherwise.

## Start analyst review

On the Assess card, choose an incomplete Report or create one with a title and Report Type.

Review a snapshot of unread Stories from the [current shift](../settings/_index.md), newest first. **Add** (`A`) and **Dismiss** (`D`) mark a Story read and clear Important. **Add** also attaches it to the Report. **Skip** (`S`) leaves it unchanged. Shortcuts work outside text fields.

Finish the Report, then publish manually. Publish opens the sole matching Product or starts one with the Report selected.

[Required permissions](../admin/user-management.md) include Assess (access, update), Analyze (access, create, update) and Publish (access, create).
