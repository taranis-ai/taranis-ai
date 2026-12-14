---
title: "Filter Lists and Saved Filters"
description: Filter Stories in Assess and save searches for reuse.
weight: 15
---

In the Assess sidebar, combine search text, Tags, dates, Sources, Source Groups and Languages. Filter by Read, Important, In Reports, Relevance, Changed by or Cybersecurity status, then choose a sort order.

![Assess filter lists](../images/assess-filter-lists.png)

Source, Source Group, Tag and Language options come from `/api/assess/filter-lists`. Assess changes clear the per-user cache automatically.

## Saved filters

Apply at least one filter, then open **Save & manage searches**. Save the current search and sort order under a new name or reuse a name to update it. Identical searches cannot have different names.

![Saved filters dialog](../images/assess-saved-filters.png)

Choose **Use as default** to open one saved search at `/assess`. Use `/assess?reset=true` to bypass it. Your searches also appear as [Dashboard shortcuts](../dashboard/_index.md#saved-filters).

Searches start private. Use **Sharing** to [share a search](../dashboard/_index.md#sharing-and-pinning). Opening a pinned search applies the owner’s latest filters to your Assess view.
