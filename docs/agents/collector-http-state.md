# Collector HTTP State

Load for: RSS/Simple Web conditional requests, ETag/Last-Modified, 304 results, collector dates, or failure propagation.

## Contracts

- Scheduled collection replays stored validators only when the configured primary URL still matches. Manual runs bypass conditional headers. ETags (including weak tags) are opaque. Stored ETag and Last-Modified validators apply only to the primary URL; never replay feed validators to linked articles, digests, attachments, icons, or a shared browser session.
- Only a primary 200 replaces validators. A primary 304 preserves them and reports `NOT_MODIFIED` unless retaining a failure, `rss_feed_empty` reason/message, or same-URL warning (linked articles, RSS limit, blank entries, or unconfirmed bot scheduling with story IDs). Retained results keep their retryable flag. `HTTPNotModifiedError` carries URL and primary status. Secondary 304s and duplicate-only publication do not retain prior health.
- Validator state is source-keyed runtime data, independent of task retention, exposed as worker-only `http_validators` and returned in task results. Do not put it in editable parameters or derive it from task times.
- RSS and Simple Web report HTTP 304 as `No changes: Source was not modified` in saved results and job metadata. When retaining a legacy failure on 304, replace URL-bearing invalid-feed text with the static RSS message and alternate-feed notice when applicable. Other legacy `Error: ` messages with reason `collection_failed` use the generic failure message. Keep curated messages and preserve status, reason, and validators.
- Fetch, parse, and publication failures propagate to `collector_task`, which records `FAILURE`. Never return from cleanup. On publication failure submit [committed IDs](fuzzy-deduplication.md) and cleared validators before bot dispatch. A failed result write can leave validators active and prevent a full refetch.
- For [RSS images](news-item-images.md), resolve the content field’s XML base against the final feed URL. Keep the [source session](http-clients.md) open through capture.
- RSS and Simple Web digest splitting skip unusable articles and linked-article request failures, including unexpected 304s, and submit usable articles in one batch unless image capture requires per-article submission. Partial runs warn with the skipped-link count even when Core skips the entire batch. Link failures with no usable articles fail before publication. Manual linked URL imports retain saved IDs and append skipped-link warnings to other warnings. The import fails if no links match or none yield a usable article. Both collectors use the reason `digest_article_fetch_failed`, which has a specific message in completed runs.

## Network Failures

Connection failures, timeouts, and interrupted response bodies in `send_get_request` return static DNS/network/`PROXY_SERVER` guidance after the HTTP client's transport handling. Log the exception type at ERROR. Suppress raw transport exceptions and tracebacks that can include signed request URLs. Preserve HTTP request exception types for RT’s per-item fallback. Shared collector tests cover diagnostics/logging; RT tests cover continued collection.

Collection failures preserve curated transport messages. Browser and direct HTTP 429s use the same message advising operators to schedule collection less frequently. Unexpected HTTP errors use the generic collection failure message. The collection task logs unexpected non-request exceptions at debug level before raising the sanitized task error. Request failures and curated collector failures use the error-level summary.

The RQ failure bridge records retryable `job_timeout` when a timeout reaches it. On a per-article publication timeout, the collection task records retryable `job_timeout`, preserves saved IDs, clears validators, and dispatches bots for saved stories. Other publication failures use `collection_failed`. Manual URL imports with saved stories return those IDs with a warning.

Browser fetches raise on HTTP errors, unexpected 304s, and navigation failures or timeouts. Browser HTTP exceptions carry the numeric status. Navigation waits for DOMContentLoaded so stalled images do not block extraction. Discard the page after a failed fetch so a later fragment link cannot reuse its error document. With an extraction XPath, wait for the first match to be attached, including hidden elements. An XPath timeout returns the loaded DOM for the collector’s XPath extraction. Use Playwright's configured timeout for the network-idle wait and extract from the loaded DOM if the network stays busy. Primary-page failures reach the task failure path. RSS entries and digest links use per-article handling.

## Date Fallbacks

RSS uses the first parseable nonblank entry date, linked article date, channel `lastBuildDate`, then feed HTTP Last-Modified. The channel fallback also covers feed-content/no-link entries. Digest items start at linked article date. Browser article fallback uses the main navigation response, never secondary responses to update primary validators.

Ignore invalid Last-Modified dates. Parsed offset-aware dates become naive UTC; timezone-less values are treated as UTC. Persist/replay HTTP validator strings unchanged. Normalize legacy aware `last_attempted` to UTC before GMT formatting.

## Code and Tests

Worker: `src/worker/worker/collectors/base_web_collector.py`, `rss_collector.py`, `simple_web_collector.py`, and `collector_tasks.py` in that directory. Core: `src/core/core/model/osint_source.py`, `src/core/core/service/task.py`.

Tests: `src/worker/tests/collectors/test_collector.py`, `src/worker/tests/collectors/test_collector_tasks.py`, `src/core/tests/application/worker_pipeline/test_worker_api.py`. Scheduled collector E2E accepts SUCCESS, NOT_MODIFIED, and WARNING terminal outcomes. See [RSS Source Health](rss-source-health.md) for feed validation.
