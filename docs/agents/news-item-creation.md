# News Item Creation

Load for: Assess news-item creation, method selection, manual entry, URL collection, or file-import retries.

## Contracts

The new-item route starts with a three-way chooser (From file, From URL, Manually), with no method selected. Switching methods preserves independent drafts, URL parameters, and selected files until navigation/reload. Keyboard selection moves focus to the chosen form heading. Existing-item editing has no chooser.

Manual entry requires either title or content. Blank Published defaults to current UTC time. Identity and duplicate rules belong in [Fuzzy Deduplication](fuzzy-deduplication.md).

From URL is disabled when collection is stopped or Core cannot report collector status. Submitting a stale form during a stop returns a 409 notification and preserves its draft. See [OSINT Source Management](osint-source-management.md#emergency-collector-stop).

URL collection defaults to a single article with automatic extraction and direct requests. Linked-article mode requires a container XPath and a positive item limit; the limit is submitted only in that mode. The frontend normalizes parameters through [Worker Parameters](worker-parameters.md) before contacting Core; the single-article worker path independently expands effective values. Explicit TLP applies to every returned item. Request headers are omitted from task descriptions.

Validation failures target notifications without replacing the editor or clearing inputs. File uploads are validated by parsing JSON regardless of MIME type; invalid JSON/encoding returns 400, unexpected local failures return 500, and Core failures preserve its status. Successful imports return to Assess. See [Story Export](story-export.md) for formats and import semantics.

## Code and Tests

Flow: `src/frontend/frontend/templates/assess/news_item_create.html`, `news_item_create_url.html`, and `src/frontend/frontend/views/story_views.py`.

Coverage: Core `test_revision_tracking.py` owns manual identity and update conflicts. Frontend `test_story_view.py` checks error routing and request validation; browser `test_news_item_creation_methods` covers chooser/draft/file recovery and editing, `test_url_news_item_creation` covers single/linked collection, and `test_story_file_import` covers import success. Worker `test_collector_tasks.py` covers extraction with native/string flags, browser lifecycle, and safe failure results. The isolated worker image has no Chromium, so browser rendering uses the worker test fixture.

Each accepted From URL submission returns 202 and an import ID. The form checks the submitting user’s job once on load and again on task, connection, and resync events. The **Check status** button remains available throughout a pending import. A failed post-collection bot dispatch returns a warning with the saved story IDs. It opens the first saved story and keeps the URL draft on failure or an all-skipped result. The worker publishes articles directly to Core. Core reads the saved IDs from task history when available and falls back to the RQ job result while it is retained. Article text and image bytes stay out of job results. Duplicate manual items finish before image capture. If an image-enabled request saves some articles before a later error, it returns the saved IDs with a warning and opens the first saved story. Source alt text seeds an empty image description when the accompanying bytes match. Image metadata belongs to the item, bytes are deferred, and caption search uses both PostgreSQL FTS and the SQLite fallback. Capture and adapter contracts are in [OSINT Source Collection Activity](../osint-sources.md#news-item-images).
