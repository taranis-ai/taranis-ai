---
title: "Dashboard"
description: Review workflow counts, build dashboards and pin shared items.
weight: 7
---

After login, **Overview** shows workflow counts, active tags and saved searches. Use the top-left menu to open the Dashboard sidebar.

![Dashboard overview](../images/dashboard.png)

## Personal and shared dashboards

Choose **New dashboard**, name it and add cards for workflows, trending tag types, saved searches, bookmark collections or PizzINT. Use the arrows to reorder cards, then **Save dashboard**. To make changes, choose **Edit dashboard**.

![Dashboard editor with Analyze above Assess](../images/dashboard-editor.png)

## Sharing and pinning

Dashboards start private. Select **Share this dashboard** before saving to give signed-in colleagues read-only access.

**Readers with Assess access can open any private search or collection you add.** They see only Stories their permissions allow. Removing a card or unsharing the dashboard ends access through that dashboard.

To list a search or collection separately, open **Sharing** in Assess, check the sharing box and choose **Save sharing**. Unsharing the item removes its pins and disables its cards on other owners’ dashboards.

![Shared directory with searches and bookmark collections](../images/dashboard-directory.png)

In **Browse shared**, search by name or owner, or filter by type. **Pin** adds a live link to your sidebar. Pinned searches also appear in **Save & manage searches** and pinned collections in **Bookmarks**.

![A colleague’s pinned dashboard in the sidebar](../images/dashboard-pinned.png)

## Workflow cards

Select a card title to open its workspace.

| Card | Instance-wide counts |
| --- | --- |
| [Assess](../assess/_index.md) | News Items and Stories, overall and this week |
| [Analyze](../analyze/_index.md) | Completed and in-progress Reports, plus Reports created this week |
| [Publish](../publish/_index.md) | All Products and those created this week, regardless of publication status |
| [Connectors](conflict-resolution.md) | Pending Story and News Item conflicts |

**This week** runs from Monday 00:00 UTC through now. Counts use publication dates for News Items and creation dates for Stories, Reports and Products. They’re cached for 30 seconds and may differ from what you see in a filtered workspace or with limited permissions.

## Start analyst review

Select **Start analyst review** on the Assess card.

1. Choose an incomplete Report or create one with a title and Report Type.
2. Review a fixed snapshot of this shift’s unread Stories, newest first. Set **End of shift** in [User settings](../settings/_index.md).
3. **Add** (`A`) attaches the Story to the Report. Both **Add** and **Dismiss** (`D`) mark it read and clear Important. **Skip** (`S`) leaves it unchanged. Shortcuts work outside editable fields.
4. Finish the Report if needed and continue to Publish. If exactly one Product contains the Report, it opens. Otherwise, a new Product opens with the Report preselected. Review and publish manually.

The button requires Assess access and update permissions, Analyze access/create/update permissions, and Publish access/create permissions. See [User management](../admin/user-management.md) if it is missing.

## Recently active tags

Select a tag to filter Assess or a card heading to explore its type, such as Country or Location. **Show more** reveals cards beyond the first three.

By default, tags qualify if they appear in Stories created in the last seven days. Each card ranks up to five tags by all-time Story count. **Total stories** sums those counts, so a Story with multiple tags can count more than once.

See [Tags and Dashboard Settings](settings.md) for the tag table, map, activity window, and display options.

## Saved filters

On **Overview**, select a saved filter to open it in Assess. Each card shows its URL and a **Default** badge if applicable. **Show more** reveals filters beyond the first three.

**Delete** removes the saved search from your profile and Assess after confirmation. Stories remain intact. [Manage saved searches in Assess](../assess/filter-lists.md#saved-filters).

## External signals

Each reader must enable [PizzINT / DOUGHCON](settings.md#pizzint--doughcon) under **Edit Dashboard** on **Overview** to see the signal, including on shared dashboards.

## Conflict resolution

Open **Connectors** to choose **Story Conflicts** or **News Item Conflicts**. The [Conflict Resolution guide](conflict-resolution.md) explains how to compare incoming MISP changes and choose a resolution.

## Administration

Users with administration privileges also have an [Admin Dashboard](administration.md) with queue information, release details, system health, and task outcomes.
