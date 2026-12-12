---
title: "Conflict Resolution"
description: Compare incoming MISP changes and resolve Story and News Item conflicts.
weight: 20
---

Conflict resolution is an experimental feature for reviewing incoming MISP changes that cannot be applied automatically because the local content has also changed.

Select **Connectors** from the Dashboard or Admin Dashboard to open **Conflict Overview**, then choose **Story Conflicts** or **News Item Conflicts**. Both sides must be readable. Resolving requires Assess update and write access to the affected sources. If either side changes, reload and review it again. For connector setup and sharing, see [Connectors](../admin/connectors.md).

## Story conflicts

A Story conflict occurs when the same Story has changed both locally and in MISP, preventing a clean update.

Expand a Story's card to compare its existing and incoming content in the merge editor. Review the proposed changes, prepare the resolved content, and select **Submit Resolution**. If another Story owns a matching article, Taranis saves your decision and opens **News Item Conflicts** to finish the review. The card also indicates whether MISP proposals are present.

The example below shows an incoming Story with a removed News Item and changes to comments and description.

![Story conflict comparison](../images/conflict_resolution_view.png)

## News Item conflicts

A News Item conflict occurs when another local Story owns an incoming article. MISP identifies each article by its original hash, even if the headline or text changes. Keep this hash unchanged in the merge editor. Other imports can also match by exact link when the hash differs. Conflicts are grouped by incoming Story.

Expand a card to compare the incoming News Items with the existing local Stories. Local Story links open their details for inspection. Choose one of the following resolutions:

| Action | Result |
| --- | --- |
| **Discard Incoming Story** | Close this review without changing any local content. This also works when no matching articles remain. |
| **Keep Local Stories + Add Unique Items** | Keep the local Stories and add each unmatched article as a separate Story. Available when there are local Stories and unique articles. |
| **Take Incoming Story** | Ungroup other Stories that own matching articles and apply the incoming content to the destination. An explicit MISP article list replaces its membership. If the destination was deleted, this creates it again. |

![News Item conflict comparison](../images/conflict_news_item_view.png)

When an import changes articles in a Story linked to a Report, Taranis records a Report revision and clears the affected Products’ saved renders. Render them again before publishing.

Core stores pending reviews in the database across restarts. The retention limits in Settings count incoming Stories. Reload the comparison if a local Story, article publication date, or incoming document changes.
