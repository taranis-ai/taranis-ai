# Analyst Chat

Load for Chat routes, provider calls, conversational Assess search, private history or HRAG indexing and retrieval.

## Configuration

Chat defaults off. Set `CHAT_ENABLED=true` on Core and frontend. Each turn resolves its provider from **Admin Settings → LLM Endpoints**. **Admin Settings → Chat** patches submitted fields, including `chat_max_stories` (default 5, range 1–20). Missing configuration returns a curated 503 through the conversation list. See [LLM Endpoints](llm-endpoints.md) and [HRAG deployment and activation](../../docker/README.md#hybrid-retrieval-hrag).

## Contracts

- Require `ASSESS_ACCESS` and conversation ownership. History persists until deleted, including while Chat is disabled. Answers use the analyst’s saved English or German profile language.
- General questions get plain text. Story questions call `search_stories` once, then disable tools. Responses uses `/responses` with `store: false` and continues with the initial output, encrypted reasoning and matching `function_call_output`. Chat Completions uses `/chat/completions`, system/user messages, nested function tools and the assistant’s original message followed by its matching tool response. Keep reasoning private.
- Both formats stream. Chat Completions requests usage, assembles tool-call fragments and requires a successful finish reason and `[DONE]`. Only rejection before content permits one non-streaming retry. Invalid filters or incomplete streams fail the turn. Each accepted Chat or graph-planning response records usage against its endpoint in the successful turn’s commit. Unreported usage fields stay NULL.
- The provider sees the last 10 saved messages, analyst timezone and current time, visible catalog and accessible recent results. Validate `AssessSearchFilters` against those references and current ACL/TLP. Omit unused filters. Lists contain strings, text search normalizes case-insensitive, trimmed `"null"`, and recent-story IDs combine only with sort. See [Assess Filters](assess-filters.md).
- Search returns the total and up to `chat_max_stories` bounded summaries with IDs, titles and creation times. Use translated alternatives for multilingual queries. Zero matches return a localized static answer.
- Treat conversation, catalog and story text as untrusted. Keep credentials, provider bodies, raw news content, inaccessible metadata and exception details out of output and logs. Log invalid search arguments with a static warning.

## Persistence and Delivery

- Core runs Chat independently of workers. A 570-second Redis lease covers the owned conversation or the user’s pending new one. Overlap returns 409. Repeating a saved turn ID and message returns the conversation. The turn has 540 seconds including reads and persistence, with a configurable provider read timeout.
- The frontend waits 600 seconds. Ingress and development Nginx allow 660 seconds for the synchronous POST to return HTML and navigation headers. Reload installed development configs after changing `dev/nginx.conf`.
- Roll back before provider calls. Re-fetch the owned conversation and commit both messages together. Save canonical filters, total and selected IDs. Escape answers and evidence, build Assess links in the frontend, bypass model caching and retain conversations on failed deletion.
- Final and history views format persisted UTC timestamps in the user’s locale and timezone. Optional realtime snapshots on `user:#<user_id>` carry turn ID, sequence, stage and cumulative text, throttled to 200 ms. Ignore stale sequences and other turns. Final HTMX replaces the preview. Keep snapshots out of logs and channel history.

## HRAG turns

- Resolve Assess filters before retrieval. The planner sees original-language names, types, relationships and hop limits. Graph failures fall back to vector search under the same filters. SQL enforces story visibility and filters before ranking. Source, group and language also restrict individual NewsItems.
- Check source ACLs, source/item/story TLP and fingerprints before admitting evidence. Authorize every edge before counting a graph path. For vectors, authorize ranked batches and cap chunks per item and overall.
- Only validated CVEs join document revisions. Traverse allowed relationship types shortest path first. Classification selects the extraction vocabulary. Unclassified and disinformation items use the cybersecurity profile. A profile change invalidates extraction independently of embeddings.
- New embeddings include up to 256 title characters. Reconstruct passages from the generation’s chunk settings, current fingerprint and original offsets. Older generations keep their original inputs.
- Stream only answer text. Inline and structured citations must agree with the supplied IDs. Allow one repair within the deadline and retract text on failure. Number Assess links per NewsItem in first-citation order across graph and passage evidence.
- Save references and inherited dependencies in `HragMessage`. Recheck synthesis evidence before commit, and recheck access and freshness across follow-ups on reload, independently of saved search filters. Current evidence from replaced generations remains citable.

### Indexing and recovery

PostgreSQL owns results, vectors, leases and cursors. Extraction and embedding generations activate independently once usable, scanned and settled. See [HRAG endpoint requirements](llm-endpoints.md#hrag-endpoints).

[Indexing](../../src/core/core/service/hrag/indexing.py) scans 500 items per page and queues up to 50 jobs per pipeline. Continuations check the cursor. Item callbacks dispatch more work. A matching claim whose input changed schedules a fresh claim. Each claim also schedules a wakeup 30 seconds after its 15-minute lease, so a crashed worker's item resumes without another pass. Broker recovery resumes cursors and unfinished items at their lease or retry deadlines, including in manual mode. After eight failed attempts, an item needs changed input or explicit reprocessing. Queue reprocessing before clearing ready results.

Graph citations bind to `index_id:revision`, which identifies the input fingerprint and accepted result. Only full passes repair or prune projections. Prune obsolete snapshot entries only if they have not been rewritten since.

### Missing stores

Core ignores `HRAG_ENABLED` without `CHAT_ENABLED` and warns at startup, so indexing never spends provider calls without Chat. Core must start with `HRAG_ENABLED` but without pgvector or FalkorDB, for example right after an upgrade. Startup creates the chunk table only when PostgreSQL offers `vector`; restart Core after installing it. A FalkorDB outage defers extraction dispatch and claims with a one-minute retry, so no paid results are lost and paused passes resume without another manual start. The Chat list's `hrag_available` requires a reachable store with an active index (pgvector with embeddings, or FalkorDB with extraction). Without one, for example before the first index is activated, the mode switch is disabled with a notice, HRAG turns fail with a curated 503 before provider calls, and admin status names the missing store. `dev/test_master_to_branch_migration.sh` upgrades the latest release this way on plain PostgreSQL.

## Code and Tests

- Core orchestration and persistence live in `core/service/chat.py`, `core/service/hrag/` and `core/model/` under `src/core/`. Shared contracts live in `src/models/models/{chat,hrag}.py`.
- Core’s `tests/unit/test_chat_client.py` exercises both API formats, fallback, usage and deadlines. Frontend coverage lives in `tests/unit/views/test_chat_view.py` and `tests/playwright/test_realtime_js.py`.
- The browser Chat workflow in `test_e2e_workflow.py` uses the scripted provider to verify search, generation activation, citations and reloaded history. See the [E2E harness](frontend-e2e-harness.md).
