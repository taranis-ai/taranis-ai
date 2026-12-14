# News Item Ordering

Load for: Story news-item order, drag-and-drop, linked news items, conflict diffs, grouping, ungrouping, and title fallback.

## Contracts

The story editor offers drag handles, keyboard move buttons, and a separate Save order action. The shared order is local to this instance. Saving order preserves unsaved story fields and records the ordered articles in a new story revision without changing the title, content timestamps, or MISP scheduling.

The story edit route and its order-save/reload route require ASSESS_UPDATE. Ordering controls exist only in the editor and use Core's user-specific `can_edit` flag. Core uses the ASSESS_UPDATE route decorator. Story.update and reorder share Story.allowed_to_update: the user must have ASSESS_UPDATE, satisfy the story TLP, have write ACL access to every linked item, and the story must have no `rt_id` attribute. Trusted bot updates without a user retain their existing path. Single-item and RT-managed stories hide ordering controls.

Saved order survives import and conflict resolution. The grouping dialog defaults to descending news-item count, retaining selection order for ties; users can still drag another story into the primary position. Submitted order determines the destination. Grouping keeps destination order and appends source items in their source order. Ungrouped items use their own titles; removal of an item whose title matches the parent promotes the first remaining item's title. Other parent titles remain unchanged. Ungrouping news items that would empty a report-assigned story is checked for every affected story before any change: 403 without report titles if the user lacks ANALYZE_UPDATE (`access_allowed` checks only ACL and TLP) or cannot write one of those reports, otherwise 409 with the reports (`id`, `title`) until the request repeats with `?confirm=true`. Confirmed requests explicitly detach the story from its reports before deletion instead of relying on the `report_item_story` cascade; the new stories are not added to the reports. Partial ungrouping needs no confirmation. Report-linked singletons retain the ungroup action. Confirmation resubmits the reviewed owners and story revisions. Every affected report records one `ungroup_news_items` revision. The frontend shows the 409 as a confirmation dialog listing reports via the reusable `partials/affected_reports.html`; ungroup errors go to the notification bar, never into the story card.

## Code Paths

- `src/core/core/model/story.py`: JSON order column, resolved ordering, serialization, title fallback.
- `src/core/core/service/story.py`, `src/core/core/api/assess.py`: order transaction and API.
- `src/core/core/service/story_operations.py`: append order on transfer.
- `src/core/core/model/story_conflict.py`: news-item comparison by ID.
- `src/frontend/frontend/views/story_views.py`, `src/frontend/frontend/templates/assess/news_item_order.html`: partial save and local SortableJS/Alpine behavior.

## Data Flow

Article tag forms submit the linked-item panel's story ID and revision. Core checks both and returns the revision captured during the save. Only a panel still on the submitted revision accepts the next revision via `tags-saved`. The card refresh may already see another writer's changes. Keep the main Story draft's independent conflict check.

The DOM and form-associated hidden inputs hold the proposed order. HTMX posts to the frontend; core PUT `/assess/stories/<id>/news-item-order` requires `revision`, `news_item_ids` and `expected_news_item_ids`. Core checks the resolved list, validates an exact permutation and advances the revision with a versioned update. A stale revision or changed list returns 409 without overwriting it; the UI retains the proposal and offers explicit reload. Successful saves invalidate existing story/report cache scopes and publish the Assess change notice.

`ordered_news_items` returns saved current IDs followed by unlisted IDs in deterministic ID order. Story links follow this order, including the primary link on Analyze cards. Stale IDs never change membership. Existing stories initially use ID order. The storage field is excluded from external payloads. Conflict normalization sorts news-item copies by ID regardless of display order; it does not sort arbitrary lists or news-item lists containing non-object entries, which remain visible in the conflict.

## Coverage

Coverage: Core `test_assess_api.py`, `test_story_ungroup_report_membership.py`, worker integration, revision/removal, conflict normalization, and RBAC PUT/PATCH/reorder cases. Frontend story-edit tests cover permissions and safe connection errors; `test_story_view.py` covers the ungroup dialog and error routing; `TestEndToEndUser.test_news_item_order` covers drag/keyboard saves, persistence, drafts, and stale recovery, and `test_ungroup_last_news_item_of_report_story_requires_confirmation` the confirmation flow.

## Pitfalls

- Never trust order supplied by imported content or use it to move items between stories.
- After asserting the expected stale-order 409, wait for HTMX to settle and reset its test state before the next action.
- Keep reorder swaps limited to the linked-item area; replacing the full editor loses unsaved content.
- SortableJS already ships in the vendor bundle. Initialize and destroy it with the owning Alpine component.
- The additive PostgreSQL migration runs during normal core startup. Application rollback may leave the unused column in place.
