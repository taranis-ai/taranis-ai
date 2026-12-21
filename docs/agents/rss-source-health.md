# RSS Source Health

Load for: RSS/Atom detection, feedparser, empty feeds, source status, or RSS entry limits.

## Contracts

- Fail when feedparser cannot identify RSS/Atom. If an HTML `rel="alternate"` RSS/Atom link is detected, mention it in the static failure message. Keep URLs out of invalid-feed and empty-feed messages, including results retained on 304. `bozo` alone does not make an identifiable feed unusable.
- A parseable feed with no entries is `NOT_MODIFIED` with `rss_feed_empty`, not a failure. This means no parsed entries, not zero items after filtering/digest processing. Do not add retry counters: repeated emptiness cannot distinguish dormant from broken feeds.
- Preserve validators and prior empty/failure state on 304 as defined in [Collector HTTP State](collector-http-state.md).
- `rss_collector_max_entries` is a global positive integer, default 42, applying to normal feeds and digest splitting. Admin Settings warns outside 20–100 but permits any positive value.
- Truncating feed entries reports `WARNING` with `rss_entry_limit` and "Only N entries were considered, in the order provided by the feed (starting at the top). X additional entries were skipped." Count skipped feed entries before filtering, deduplication, or digest expansion; preserve the feed order. Duplicate-only publication still warns when entries were truncated. Successful publication still runs post-collection bots.
- The warning is appended to the normal collection result, preserving publication or duplicate-only context.
- Skip failed linked-article requests and publish usable articles. For ordinary RSS entries, log the entry index and available HTTP status at debug level. Keep URLs and raw transport messages out of those logs. Report the skipped-link count as `WARNING` for partial runs, including duplicate-only runs. Report `FAILURE` if link requests failed and no usable articles remain. Use `rss_article_fetch_failed` for ordinary RSS entries and `digest_article_fetch_failed` for digest links. Preserve any entry-limit message.
- RSS digest entries with missing summaries still count toward the feed entry limit. Digest splitting counts a summary as blank when it has neither article links nor non-whitespace rendered text. Nonblank summaries without links can yield an empty result. Skip malformed links within the digest limit and linked pages that cannot produce a news item. Report these skips under `digest_article_fetch_failed` alongside link fetch failures.
- Standard RSS applies the configured XPath to the loaded DOM after a browser selector timeout. An entry with a feed title can still be usable with an empty body. With image capture enabled, image-only entries use the link or first image URL as title. Skip entries whose sanitized title and body are both blank. Report that count alongside any link-failure and entry-limit messages. Use `rss_empty_entries` when no links failed and `rss_article_fetch_failed` when both kinds of skip occur. Blank-only runs fail without publishing.
- A primary-feed HTTP 304 retains prior entry-limit, empty-entry, and linked-article warnings for the same URL. A fresh response lets the collector reassess the warning, including when Core skips all items as duplicates. Manual collection bypasses validators.
- Warnings update successful-execution timestamps and appear in My Tasks, while source badges/details and task rows display warning styling. Warning completion invalidates frontend content caches like success. Dashboard/history statistics count warnings separately and show warning styling; see [Scheduler Dashboard](scheduler-dashboard.md).

## Code and Tests

`src/worker/worker/collectors/rss_collector.py`, `src/worker/worker/collectors/collector_tasks.py`, `src/core/core/model/settings.py`, `src/core/core/model/osint_source.py`, `src/frontend/frontend/templates/macros/worker.html`.

Tests: `src/worker/tests/collectors/test_collector.py`, `src/worker/tests/collectors/test_collector_tasks.py`; setting changes also need core admin/worker API coverage and Admin Settings persistence verification.
