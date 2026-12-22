# News Item Creation

Load for: Assess news-item creation, method selection, manual entry, URL collection, or file-import retries.

## Contracts

The new-item route starts with a three-way chooser (From file, From URL, Manually), with no method selected. Switching methods preserves independent drafts, URL parameters, and selected files until navigation/reload. Keyboard selection moves focus to the chosen form heading. Existing-item editing has no chooser.

Manual entries require a title on create and edit. Blank Published defaults to now (UTC). For untitled URL results, [check identity](fuzzy-deduplication.md) before deriving the title from content.

**From URL** requires confirmed collector availability. A [collector stop](osint-source-management.md#emergency-collector-stop) rejects stale forms with 409. Default to direct automatic extraction of one article. Only linked mode submits a required container XPath and positive limit. Normalize [parameters](worker-parameters.md) in the frontend and expand single-article defaults in the worker. Apply explicit TLP to every item and omit headers from task descriptions.

On 202, track the owner-scoped import ID. Read task history or retained RQ results on load, realtime events or **Check status**. Show partial warnings, open the first saved story and retain the draft if none saved. See [image capture](news-item-images.md).

[File imports](story-export.md) use the shared Settings upload form. Keep an unconfirmed reservation and its size per user in the tab until Core returns an ID. Recover and discard it before switching sizes. Verify earlier parts on resume and open My Tasks after queueing. When a new selection matches an already submitted upload by size and timestamp, link to that task and leave the file selected. The form validates small UTF-8 files regardless of MIME type. Core streams and validates all supported JSON encodings before committing.

## Code and Tests

Flow: `src/frontend/frontend/templates/assess/news_item_create.html`, `news_item_create_url.html`, and `src/frontend/frontend/views/story_views.py`.

Coverage: Core `test_revision_tracking.py` owns manual identity and update conflicts. Frontend `test_story_view.py` checks error routing and request validation; browser `test_news_item_creation_methods` covers chooser/draft/file recovery and editing, `test_url_news_item_creation` covers single/linked collection, and `test_story_file_import` covers import success. Worker `test_collector_tasks.py` covers extraction with native/string flags, browser lifecycle, and safe failure results. The isolated worker image has no Chromium, so browser rendering uses the worker test fixture.
