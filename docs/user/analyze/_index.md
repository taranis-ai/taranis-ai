---
title: Analyze
description: Analyze displays a list of all report items. They can be created, edited, deleted and filtered.
weight: 4
---

* [Description](#description)
* [Functionalities](#functionalities)
* [Screenshots](#screenshots)


## Description

Analyze is where analysts create and maintain Reports. Report fields are defined by administrator-managed [Report Types](../admin/report-types.md), and Reports can collect Stories from Assess before they are rendered into Products.

## Functionalities
### CRUD

* Create: Reports can be created for any available Report Type.
* Read & Update: Reports can be opened, edited, completed, and connected to Stories from Assess.
* Clone: Existing Reports can be cloned when a new report should start from the same structure.
* Delete: One or multiple Reports can be deleted at once.

> [!NOTE]
> Reports can be set to **Completed** or **Incomplete** from the report edit view. Products that include incomplete Reports show a warning before manual publishing.

### Report editor

Choose a Report Type when creating a Report. Its fields appear after the first save. Edit the title, fields and completion status, then select **Save** to apply all changes together. Closing a panel keeps your draft. If someone else saves first, your draft stays on screen. Open the latest version in a new tab to reapply your changes.

Open **Stories** to search the Stories linked from [Assess](../assess/_index.md). **Unplaced** shows Stories that have no field yet. **All** includes Stories already in the document. Restricted Stories appear by ID only. Reports without Story fields still show their linked Stories.

* Drag a Story by its handle to place or reorder it. Alternatively, use **Add** in a field or open the Story’s **…** menu to choose a destination or move it up or down.
* Moving a card changes its field. Choose **Also add to…** to keep the original placement as well.
* **Remove from field** keeps the Story linked. **Remove from report** clears every placement and unlinks the Story when you save. **Remove all** asks for confirmation.

With JavaScript disabled, use the Story menus or the multi-select in each field. Story actions reload the draft. Only **Save** updates the Report.

### Product preview

With Publish access, open **Preview** and choose a Product. The panel shows its last saved output and warns if the Report is missing from the Product. Selecting a Product leaves its Report links unchanged. Use **Load preview** for HTML, JSON or text. Expand the preview to read it at full width. With JavaScript disabled, choosing a Product opens its saved preview in a new tab so you can keep editing the Report.

**Refresh** retrieves the saved output. **Render** queues a new output from saved data. Save your Report first to include edits. **Download** retrieves the last saved output, even if a later render failed. Refresh manually if live updates are unavailable. Existing automatic publishing settings still apply when saving.

**Open Product** and **New Product** take you to [Publish](../publish/_index.md) with the Report preselected. Save your draft before leaving. The editor remembers panel visibility and the selected Product for this Report in the current browser tab.

### Version history

Reports keep a revision history. Open **…** and choose **Version History** to inspect saved revisions and compare adjacent revisions. Changes to linked Stories are shown by ID, including Stories that have since been deleted. Revision diffs support audit and troubleshooting. Rollback is currently unavailable.

### Filter

* Search: Items can be filtered by string search
* Display: Number of items displayed per page
* Offset: Number that defines first item displayed
* Filter: Filter time range (creation date)
* Completed/Incomplete: Filter by report status
* Report Type: Filter by Report Type

## Screenshots
Incomplete reports created today

![analyze_view](../images/analyze_view.png)

Add new report item

![report_item_add](../images/report_item_add.png)

Deleting multiple reports at once

![report_item_delete_multiple](../images/report_item_delete_multiple.png)

Report item view

![report_item_view](../images/report_item_view.png)
