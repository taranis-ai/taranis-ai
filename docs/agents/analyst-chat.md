# Analyst Chat

Load for Chat routes, provider calls, conversational Assess search, private history or HRAG indexing and retrieval.

## Configuration

Chat defaults off. Set `CHAT_ENABLED=true` on Core and frontend. Each turn resolves its provider from **Admin Settings → LLM Endpoints**. **Admin Settings → Chat** patches submitted fields, including `chat_max_stories` (default 5, range 1–20). Missing configuration returns a curated 503 through the conversation list. See [LLM Endpoints](llm-endpoints.md) and [HRAG deployment and activation](../../docker/README.md#hybrid-retrieval-hrag).

## Contracts

- Use StorySearchFilters for both the search tool schema and provider input. AssessSearchFilters adds private asset filters that the provider may neither see nor submit.

- Require `ASSESS_ACCESS` and conversation ownership. History persists until deleted, including while Chat is disabled. Answers use the analyst’s saved English or German profile language.
- General questions get plain text. Story questions call `search_stories` once, then disable tools. Responses uses `/responses` with `store: false` and continues with the initial output, encrypted reasoning and matching `function_call_output`. Chat Completions uses `/chat/completions`, system/user messages, nested function tools and the assistant’s original message followed by its matching tool response. Keep reasoning private.
- Both formats stream. Chat Completions requests usage, assembles tool-call fragments and requires a successful finish reason and `[DONE]`. Only rejection before content permits one non-streaming retry. Invalid filters or incomplete streams fail the turn. A successful turn records each accepted call under its endpoint and feature (`chat`, `graph_planning` or `embedding`). Unreported usage fields stay NULL.
- The provider sees the last 10 saved messages, analyst timezone and current time, visible catalog and accessible recent results. Validate `AssessSearchFilters` against those references and current ACL/TLP. Omit unused filters. Lists contain strings, text search normalizes case-insensitive, trimmed `"null"`, and recent-story IDs combine only with sort. See [Assess Filters](assess-filters.md).
- Search returns the total and up to `chat_max_stories` bounded summaries with IDs, titles and creation times. Use translated alternatives for multilingual queries. Zero matches return a localized static answer.
- Treat conversation, catalog and story text as untrusted. Keep credentials, provider bodies, raw news content, inaccessible metadata and exception details out of output and logs. Log invalid search arguments with a static warning.

## Persistence and Delivery

- Core runs Chat independently of workers. Redis leases cover both the conversation (or pending new one) and the user's turn ID for 570 seconds. Overlap returns 409. Matching retries return the saved conversation. A mismatched retry returns 409 with `turn_id_reused` and the editor gives the draft a fresh ID. The turn has 540 seconds including reads and persistence. If the final evidence check times out after commit, withhold answers until reload.
- The frontend waits 600 seconds. Ingress and development Nginx allow 660 seconds for the synchronous POST to return HTML and navigation headers. Reload installed development configs after changing `dev/nginx.conf`.
- Roll back before provider calls. Re-fetch the owned conversation and commit both messages together. Save canonical filters, total and selected IDs. Escape answers and evidence, build Assess links in the frontend, bypass model caching and retain conversations on failed deletion.
- Final and history views format persisted UTC timestamps in the user’s locale and timezone. Optional realtime snapshots on `user:#<user_id>` carry turn ID, sequence, stage and cumulative text, throttled to 200 ms. Ignore stale sequences and other turns. Final HTMX replaces the preview. Keep snapshots out of logs and channel history.

## HRAG turns

- Resolve Assess filters before retrieval. The planner sees original-language names, types, relationships and hop limits. Graph and vector search each get half the remaining turn time to leave time for synthesis. The graph query has at most 30 seconds including authorization. SQL enforces story visibility and filters before vector ranking. Source, group and language also restrict individual NewsItems.
- Check source ACLs, story TLP, effective item TLP (source TLP is the fallback) and fingerprints. Check graph paths in pages of 128. Count reverse paths once and keep every authorized edge of each admitted path, including shared edges. If a later page times out, recheck completed paths and flag partial results. For vectors, authorize ranked batches and cap chunks per item and overall.
- Only validated CVEs join document revisions. Traverse allowed relationship types shortest path first. Classification selects the extraction vocabulary. Unclassified and disinformation items use the cybersecurity profile. A profile change invalidates extraction independently of embeddings.
- New embeddings include up to 256 title characters. Reconstruct passages from the generation’s chunk settings, current fingerprint and original offsets. Older generations keep their original inputs.
- Stream only answer text. Inline and structured citations must agree with the supplied IDs. Allow one repair within the deadline and retract text on failure. Number Assess links per NewsItem in first-citation order across graph and passage evidence.
- Save references and inherited dependencies in `HragMessage`. Recheck history and evidence in a fresh transaction before each provider request and before saving. Bound each PostgreSQL statement by the remaining budget, reserving half for the upcoming provider call. On reload, recheck access and freshness independently of saved search filters. Current evidence from replaced generations remains citable.

### Indexing and recovery

PostgreSQL owns results, vectors, leases and cursors. Extraction and embedding generations activate independently after scanning and settling. An all-failed generation cannot activate. A searchable embedding generation requires a replacement with stored passages. Extraction and verification share a [600-second budget](../../docker/README.md#hybrid-retrieval-hrag). Exhaustion fails the item without retry or partial evidence. See [HRAG endpoint requirements](llm-endpoints.md#hrag-endpoints).

[Indexing](../../src/core/core/service/hrag/indexing.py) scans 500 items per page and queues up to 50 jobs per pipeline. Continuations check the cursor. Item callbacks dispatch more work. Misc workers resume unfinished scans and due items on RQ maintenance (normally every ten minutes), even with cron off. This recovers failed dispatches and expired 15-minute leases without starting new scans. Only the active generation and the one matching current settings index; superseded replacements keep their rows and resume if settings return. A pending endpoint recheck keeps a replacement's automatic embedding size. Count crashes toward eight attempts per input. A new extraction result restarts the count for graph projection; cached replays need no new inference and continue while a rejected effort pauses extraction. Retry failed resets only failed rows of a still-indexing generation; reprocessing resets every row. Queue reprocessing before clearing ready results.

Manual scans and reprocessing receive the administrator's RQ `user_id` through the worker-only `X-Task-User-Id` header. Core stores the owner with each unfinished cursor and item so maintenance and retries preserve attribution. Scheduled scans have no owner.

Graph citations bind to `index_id:revision`, which identifies the input fingerprint and accepted result. Only full passes repair or prune projections. Match the snapshot write ID before pruning documents and retry isolated entity cleanup on every full pass.

### Missing stores

The [HRAG overlay](../../docker/compose.hrag.yml) requires the `falkordb` profile and configures Core, frontend, pgvector and dedicated workers.

Core ignores `HRAG_ENABLED` without `CHAT_ENABLED` and starts even if either store is unavailable. Restart Core after installing pgvector to create the chunk table. Missing stores pause indexing until worker maintenance resumes it. Chat needs an active graph index with reachable FalkorDB and a realtime planner, or an active vector index with pgvector and a usable embedding endpoint. Otherwise disable the mode and return 503 before inference.

`dev/test_master_to_branch_migration.sh` tests startup on plain PostgreSQL from `origin/master` by default. Set `BASE_REF=<release-tag>` to test a release upgrade.

## Code and Tests

- Core orchestration and persistence live in `core/service/chat.py`, `core/service/hrag/` and `core/model/` under `src/core/`. Shared contracts live in `src/models/models/{chat,hrag}.py`.
- Core’s `tests/unit/test_chat_client.py` exercises both API formats, fallback, usage and deadlines. Frontend coverage lives in `tests/unit/views/test_chat_view.py` and `tests/playwright/test_realtime_js.py`.
- The browser Chat workflow in `test_e2e_workflow.py` uses the scripted provider to verify search, generation activation, citations and reloaded history. See the [E2E harness](frontend-e2e-harness.md).
