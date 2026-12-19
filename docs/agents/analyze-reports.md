# Analyze Reports

Load for: Analyze lists, report editors, story-count sorting, report-type choices, or the report Publish dialog.

## Contracts

- Lists load Story IDs and report-type titles without Story content or report attributes. Sort in SQL before paging, with a direction-matching Report ID tie breaker and ACL/TLP-filtered counts.
- Report details and snapshots list every linked ID in `stories`. `/api/analyze/report-editors/<id>` adds `story_context`, keyed by readable Story ID, with `id`, `title`, `summary`, `important`, and `links` for the cards. The editor uses `stories` for ordering, submission, and ID-only labels when context is absent. Story attributes list `story_choices` by ID. The user-scoped `report_editor` cache invalidates on Report, Story, and access changes.
- In the Report draft, each STORY picker is a category. Derive badges, picker annotations and Unassigned from native selected options. Card actions update Choices and a move changes only its source and destination. Clearing the last category keeps the Story attached through `stories[]`.
- Story and Report editors retain the original revision across layout switches and keep drafts on 409. API edits without a revision use the request’s loaded version. Report edits and deletions advance affected story revisions in ID order before link changes. Snapshot after membership and relevance updates.
- After a failed save, reload the editor with a live access check. A denied reload returns 403 with only the submitted draft. Resolve additional submitted Story IDs through Assess and label lookup outages as unavailable. Revision reads omit malformed historical Story entries that have no usable ID.
- Report-type `needs_review` is true for a required field or Story field; keep it aligned with [Analyst Review](analyst-review.md).
- Editing requires `ANALYZE_ACCESS`. The Publish dialog additionally requires `PUBLISH_ACCESS`; other users skip its catalog lookup. `/api/publish/product-choices` returns every visible Product's ID/title and Type title, ordered by title/ID, without renders or presenter parameters. It shares the `product` list-cache namespace with an endpoint-specific key.
- Search debounces at 250 ms and preserves native GET submission.
- Choose product opens the publishing product chooser; Add to report in Assess attaches the selected stories without sharing them through a connector.
- Assess **Add to report** uses explicit `search`, `page`, and `limit` on `/api/analyze/report-items`. Core ignores `fetch_all` here. Keep the selected Story IDs and bookmark context in the picker across searches and page changes. If a page disappears while browsing, Previous returns to the last page with matches.

## Code and Tests

Core: `src/core/core/api/analyze.py`, `publish.py`, and their Report/Product models. Frontend: `src/frontend/frontend/views/report_views.py`; shared contracts: `src/models/models/report.py` and `product.py`.

Coverage: `test_analyze_api.py`, `test_publish_api.py`, `test_rbac.py`, `test_cache_invalidation.py`, `test_report_view.py`, and the `test_user_analyze` browser workflow.
