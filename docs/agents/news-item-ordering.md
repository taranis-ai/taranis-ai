# News Item Ordering

Read for linked items, tag edits, ordering, and ungrouping.

## Editor

- Show drag and keyboard controls for editable multi-item stories. Follow [story write permissions](rbac-acl.md). Save only the linked-item panel so drafts survive. Bind SortableJS to its Alpine lifecycle.
- `PUT /assess/stories/<id>/news-item-order` requires the panel’s `revision`, current `expected_news_item_ids`, and an exact permutation in `news_item_ids`. On 409 keep the proposal and offer reload. A changed order records one revision, invalidates story/report caches and notifies Assess. Title, timestamps and MISP scheduling stay unchanged.
- Order saves advance the main draft only if it still matches the submitted revision. Reloading the panel never rebases the draft. Tag forms submit the panel’s story ID and revision. Apply `tags-saved` only to a matching panel using the revision returned by the write. A refreshed card may already reflect another edit.

## Membership and history

- `Story.ordered_news_items` lists saved members first, then unlisted members by ID. Links follow that order, including Analyze’s primary link. Ignore stale IDs and imported order. The local column stays out of exports and can remain after rollback.
- Conflict comparison sorts news-item objects by ID, preserving mixed lists and other arrays. History shows order changes separately.
- [Grouping](story-clustering.md) defaults to the largest story first, breaking ties by selection order. The submitted first story receives the others’ items in saved order. Ungrouped items use their own titles. If a removed title matches the parent’s, promote the first remaining title.
- Before emptying any report-linked story, require `ANALYZE_UPDATE` and write access to every affected report. Deny with 403 without titles. Otherwise return 409 with report IDs and titles. Confirm with `?confirm=true` and the reviewed owners and revisions. Explicitly unlink before deletion, record one `ungroup_news_items` revision per report and leave new stories unlinked. Partial splits need no confirmation. Keep the action on report-linked singletons.

See Core `test_assess_api.py`, `test_story_ungroup_report_membership.py` and frontend `test_news_item_order`. Settle HTMX and reset its test state after an expected 409.
