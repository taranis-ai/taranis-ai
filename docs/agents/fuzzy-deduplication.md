# Fuzzy Deduplication and Collection Updates

Load for: News-item fingerprints, collection identity, URL updates, fuzzy grouping, revisions, or the fuzzy-hash migration. Also read [use cases](../fuzzy-hash-use-cases.md).

## Contracts

- `CollectionService` owns worker news-item ingestion. Identity is the sanitized URL within the source. Missing URLs use exact source/title/body identity. Manual submissions check the indexed hash before falling back to fields. A titleless submission matches by URL when supplied, or by exact body among items without a URL. Content-only hashes have a `content:` prefix outside the digest so they cannot collide with title/URL hashes.
- Worker story imports match the stored hash first, including the older title/link hash for linked items. Only hash misses with a nonempty link use an exact URL lookup. Never match by producer ID, title or body independently. Ambiguous matches fail closed. Same-source corrections preserve analyst fields and advance newer publication dates even on unchanged text. Changes to manual or analyst-edited text require review.
- Same-URL changes update source-owned title/body/author/language, preserving item ID, original collection date, analyst fields, and membership. A missing title or body preserves the saved field, and a payload missing both is rejected. Core generates a missing title after identity lookup from the first 20 characters of the cleaned body with whitespace collapsed. A new story uses the item title. Core records before/after snapshots of updates to existing stories, whose titles stay unchanged.
- Core hashes sanitized content with fuzzbite after NFC/whitespace normalization. Bodies below 256 UTF-8 bytes have no fingerprint but still support URL updates. Exclude fingerprints from serialization/imports.
- Fallback matches compare same-source items collected in inclusive UTC `[now - collection_lookback_days, now]`. Select the strongest score across cursor partitions of 500. Persistent settings `collection_group_threshold` (default 85, 1–100) and `collection_lookback_days` (default 30, 1–36500) are editable in Admin Settings and validated for API updates and initial seeding. Ties across different stories do not auto-group. Distinct URLs are retained even at score 100; there is no high-score discard band.
- Hold the source row lock across lookup/mutation and lock existing stories for revisions/membership changes. Commit per item. SQLite does not enforce row locks. Never merge/delete historical duplicates; the newest legacy item with the URL is selected.
- Reject incoming items only when their `published` value is strictly older than the stored value. Equal dates still undergo content comparison. Accepted newer dates update `published`, including unchanged content, without changing `updated` or creating revisions solely for a date change. Missing publication dates use the current-UTC fallback. Equal publication dates cannot order different source versions; no extra per-item observation timestamp is stored.
- Changes mark stories unread, refresh the story `updated` timestamp, and clear bot completion attributes when content or membership changes. Unchanged and stale inputs preserve completion attributes. Relative date windows and explicit `timefrom` use the publication-derived story `created` date; updates do not force old stories into Shift. Post-collection dispatch follows [Bot Run Order DAG](bot-run-order-dag.md). MISP refresh follows domain commits.
- Results contain counts and affected IDs, including committed progress when a later item or post-commit scheduling fails. The worker retains these IDs from error responses and dispatches post-collection bots for them before reporting collection failure; this does not retry ingestion. Preserve `All news items were skipped` for unchanged/stale-only runs, which collectors translate to `NOT_MODIFIED`. Invalid payloads are errors, not skipped duplicates.
- The unmerged PostgreSQL migration adds fingerprints and backfills them using the persisted lookback setting (or its default), read through the migration connection. No extra collection timestamp columns are added. No content or old timestamps are rewritten. Increasing the lookback later does not backfill fingerprints for previously excluded historical items.
- RSS summaries and shared boilerplate can cause false grouping. Detection only covers retrieved articles; independent revisits are not implemented. See [Collector HTTP State](collector-http-state.md) for resource-scoped validators.

## Code and Tests

Core: `core/service/collection.py`, `core/service/story_import.py`, `core/model/news_item.py`, `core/model/story.py`, `core/api/worker.py`, `core/managers/queue_manager.py`, and `migrations/20260911_01_f8H2q-add-news-item-fuzzy-hash.py` under `src/core`.

`NewsItem.__init__` resolves sources, including the manual fallback, inside `no_autoflush`: earlier batch items may reference persistent sources before the caller attaches them to the session. The Assess ordering test treats these relationship warnings as errors.

Shared diffs: `src/models/models/revision_diff.py`. Worker: `base_collector.py`, `base_web_collector.py`, `collector_tasks.py`, and `core_api.py`.

`CollectionService.ingest` owns per-item commits; `ingest_item` owns locking/identity dispatch and its helpers own create/update/revision work.

Core worker-pipeline tests cover identity, revisions, stale retries, scope, thresholds, and invalid batches. Partial-batch coverage uses savepoints inside an explicit SQLite transaction; committed progress must notify/invalidate Assess despite later failure. Worker collector tests cover validators and partial-failure dispatch. Frontend `test_collected_article_updates_and_grouping` checks diffs and both retained URLs.
