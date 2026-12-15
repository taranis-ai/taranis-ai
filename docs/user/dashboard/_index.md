---
title: "Dashboard"
description: Review workflow counts, build dashboards and pin shared items.
weight: 7
---

After login, **Overview** shows workflow counts, active tags and saved searches. Open the sidebar from the top-left menu.

![Dashboard overview](../images/dashboard.png)

## Personal and shared dashboards

Choose **New dashboard**, enter a name and add workflow, tag, search, bookmark or PizzINT cards. Reorder with the arrows and select **Save dashboard**. Use **Edit dashboard** to make changes.

![Dashboard editor with Analyze above Assess](../images/dashboard-editor.png)

## Sharing and pinning

Dashboards, saved searches and bookmark collections start private. Sharing gives signed-in colleagues read-only access. Their Story permissions still apply.

- Check **Share this dashboard** before saving. **Readers with Assess access can open private searches and collections you include.** Remove a card or unshare the dashboard to end that access.
- To list a search or collection separately, open **Sharing** in Assess, check the box and select **Save sharing**. Unsharing removes its pins and disables its cards on colleagues’ dashboards.

![Shared searches and collections](../images/dashboard-directory.png)

In **Browse shared**, search by name or owner, or filter by type. **Pin** adds a live link to your sidebar. Pinned searches also appear in **Save & manage searches** and collections in **Bookmarks**.

![Pinned dashboard in the sidebar](../images/dashboard-pinned.png)

## Workflow cards

Select a title to open its workspace. Counts are cached for 30 seconds.

| Card | Counts |
| --- | --- |
| [Assess](../assess/_index.md) | News Items and Stories |
| [Analyze](../analyze/_index.md) | Completed and in-progress Reports |
| [Publish](../publish/_index.md) | All Products, including unpublished ones |
| [Connectors](conflict-resolution.md) | Visible pending Story and News Item conflicts, grouped by incoming Story |

The first three cards show instance-wide totals. **This week** counts News Items published and Stories, Reports and Products created from Monday 00:00 UTC through now.

## Start analyst review

On **Overview**, select **Start analyst review** in the **Assess** card. Choose an incomplete Report or create one with a title and Report Type.

Review a snapshot of unread Stories from the [current shift](../settings/_index.md), newest first. **Add** (`A`) attaches a Story to the Report. Both **Add** and **Dismiss** (`D`) mark it read and clear Important. **Skip** (`S`) leaves it unchanged. Shortcuts work outside text fields.

Finish the Report if needed. Publish opens the sole Product containing it or starts a new one with the Report selected. Publish manually.

Missing the button? Check [permissions](../admin/user-management.md) for Assess (access, update), Analyze (access, create, update) and Publish (access, create).

## Recently active tags

Select a tag to filter Assess or a card heading for the [tag table and maps](settings.md). By default, cards rank up to five tags seen in the last seven days by all-time Story count. **Total stories** can count a Story once per tag.

## Saved filters

Open a [saved search](../assess/filter-lists.md#saved-filters) in Assess or **Delete** it from your profile. **Show more** reveals additional filters or tag cards after the first three.

## External signals

Each reader enables [PizzINT / DOUGHCON](settings.md#pizzint--doughcon) under **Overview → Edit Dashboard**, even for shared dashboards.

## Administration

The [Admin Dashboard](administration.md) shows queues, releases, service health and task outcomes.
