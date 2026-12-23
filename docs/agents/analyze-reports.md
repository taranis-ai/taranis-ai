# Analyze Reports

Load for: Analyze lists, report editors, story-count sorting, report-type choices, or the saved Product preview.

Completed reports with Affected Systems CPEs update asset links in the report transaction. See [Asset SBOM Import](asset-sbom-import.md).

## Contracts

- Lists load Story IDs and report-type titles without Story content or report attributes. Sort in SQL before paging, with a direction-matching Report ID tie breaker and ACL/TLP-filtered counts.
- Report details and snapshots list every linked ID in `stories`. `/api/analyze/report-editors/<id>` adds `story_context`, keyed by readable Story ID, with `id`, `title`, `summary`, `important`, and `links` for the cards. The editor uses `stories` for ordering, submission, and ID-only labels when context is absent. Story attributes list `story_choices` by ID. The user-scoped `report_editor` cache invalidates on Report, Story, and access changes.
- Report edits, completion, membership and placements are staged until Save. Keep the submitted draft and original revision on 409. API edits without a revision use the request’s loaded version. Report edits and deletions advance affected story revisions in ID order before link changes. Snapshot after membership and relevance updates.
- After a failed save, reload the editor with a live access check. A denied reload returns 403 with only the submitted draft. Resolve additional submitted Story IDs through Assess and label lookup outages as unavailable. Revision reads omit malformed historical Story entries that have no usable ID.
- Report-type `needs_review` is true for a required field or Story field; keep it aligned with [Analyst Review](analyst-review.md).
- Editing requires `ANALYZE_ACCESS`. Product preview additionally requires `PUBLISH_ACCESS`. Skip its catalog lookup for other users and during Analyst Review. `/api/publish/product-choices` returns every visible Product's ID/title and Type title, ordered by title/ID, without renders or presenter parameters. It shares the `product` list-cache namespace with an endpoint-specific key.
- Search debounces at 250 ms and preserves native GET submission.
- POST with `story_action` to `/report/<id>/stories` stages a move, reuse, reorder or removal for this response only. Keep this route separate so older Frontends cannot mistake a draft action for Save after rollback. Reject obsolete layout and removal buttons on the Save route and show the draft. Render native `attributes[id][]` options in placement order and `stories[]` for membership, including explicit empty values. HTMX swaps the pool and returns the fields and membership out of band. Without scripts, return the whole editor with the submitted revision. Sortable uses the same move action. Only Save writes to Core.
- Panels change locally. Only visibility and the selected Product ID belong in per-user, per-Report session storage. Reopen through fresh [Product detail](public-product-publishing.md). Only Open Product and New Product enter the publishing editor with Report preselection.
- Assess **Add to report** uses explicit `search`, `page`, and `limit` on `/api/analyze/report-items`. Core ignores `fetch_all` here. Keep the selected Story IDs and bookmark context in the picker across searches and page changes. If a page disappears while browsing, Previous returns to the last page with matches.

## Code and Tests

Core: `src/core/core/api/analyze.py`, `publish.py`, and their Report/Product models. Frontend: `src/frontend/frontend/views/report_views.py`; shared contracts: `src/models/models/report.py` and `product.py`.

Coverage: `test_analyze_api.py`, `test_publish_api.py`, `test_rbac.py`, `test_cache_invalidation.py`, `test_report_view.py`, and the `test_user_analyze` browser workflow.
