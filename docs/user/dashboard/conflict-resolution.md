---
title: "Conflict Resolution"
description: Compare incoming MISP changes and resolve Story and News Item conflicts.
weight: 20
---

Conflict resolution is an experimental feature for reviewing incoming MISP changes that cannot be applied automatically because the local content has also changed.

Select **Connectors** from the Dashboard or Admin Dashboard to open **Conflict Overview**, then choose **Story Conflicts** or **News Item Conflicts**. Resolving a conflict requires Assess Update and write access to the affected Stories. Adding unique News Items also requires Assess Create. For connector setup and sharing, see [Connectors](../admin/connectors.md).

## Story conflicts

A Story conflict occurs when the same Story has changed both locally and in MISP, preventing a clean update.

Expand a Story's card to compare its existing and incoming content in the merge editor. Review the proposed changes, prepare the resolved content, and select **Submit Resolution**. The card also indicates whether MISP proposals are present.

The example below shows an incoming Story with a removed News Item and changes to comments and description.

![Story conflict comparison](../images/conflict_resolution_view.png)

## News Item conflicts

News Item conflicts occur when incoming and local Stories contain divergent News Items and local changes prevent an automatic update. Conflicts are grouped by incoming Story.

Expand a card to compare the incoming News Items with the existing local Stories. Local Story links open their details for inspection. Choose one of the following resolutions:

| Action | Result |
| --- | --- |
| **Keep Local Stories + Add Unique Items** | Keeps local Stories unchanged and ingests incoming News Items that are not already present separately. The button shows the number of unique items. When there are none, **Keep Local Stories** discards the incoming conflict. Analysts with Assess Update alone can choose **Keep Local Stories and Discard Incoming Items** to discard new articles too. |
| **Take Incoming Story (Replace Local)** | Ungroups the affected local Stories and ingests the incoming Story as supplied. Replacing matched articles or adopting an existing article requires Assess Update and write access. Adding a new article also requires Assess Create. If an incoming article matches multiple local articles, use Keep Local or correct its identity before retrying. |

![News Item conflict comparison](../images/conflict_news_item_view.png)

Core saves pending conflicts in the database, so you can resume review after a restart. If a local edit or new collection changes a conflict while you review it, reload the conflict and compare the latest versions before submitting again. If a Story resolution uncovers an article match, the Dashboard opens **News Item Conflicts**. If you have access to the review card, it opens. Otherwise, a notice explains that the draft is pending and an analyst with access to the matched Story must review it. If the matching local News Item disappears, Core still waits for a reviewer’s decision on your draft. Reload the card to see which articles each action would add.

When upgrading from a version that kept conflicts in memory, resolve those drafts before restarting Core or collect the affected MISP events again after the upgrade.
