# Analyst Chat

Load for: Chat routes, `CHAT_ENABLED`, `chat_*` settings, provider integration, conversational Assess search, or conversation persistence/privacy.

## Contracts

- Disabled by default; requires `ASSESS_ACCESS`. Users access only their own conversations. History persists until deletion; disabling Chat preserves it.
- Chat and HRAG synthesis explicitly use the analyst’s saved profile language (English/German), independent of question or source language. One shared prompt uses the configured API format: Responses calls `{base_url}/responses` with `store: false`; Chat Completions calls `{base_url}/chat/completions` with system/user messages and nested function tools. General questions receive plain text; story questions call `search_stories` once, then receive an answer with tools disabled. Responses continuations preserve initial output, including encrypted reasoning, and matching `function_call_output`; Chat Completions preserves the assistant message (including reasoning), followed by a matching tool message. Providers must support function calling. Reasoning is never displayed.
- Both API formats stream; Chat Completions requests `stream_options.include_usage`. Each accepted provider response of a successful turn adds a `token_usage` row in the turn's commit (usage NULL when not reported); failed turns are not counted yet. Chat Completions assembles fragmented tool arguments and requires a successful finish reason plus `[DONE]`; truncated or length-limited completions fail. Rejection before content permits one retry without streaming. Invalid calls/filters or failed/partial streams fail the turn without saving messages; there is no repair loop.
- Search uses `AssessSearchFilters`, current-user ACL/TLP restrictions, and exact catalog/recent-story references. The prompt requires omitting unused filters and forbids `null`, `"null"`, empty strings, and empty arrays. List filters use JSON arrays of strings; validation normalizes text search `"null"` to an unused value regardless of case/whitespace. Recent-story IDs combine only with sort. See [Assess Filters](assess-filters.md).
- Provider context includes the latest 10 saved messages, analyst timezone/current time, visible catalog, and accessible recent results. Search returns an authoritative total and at most `chat_max_stories` summaries containing ID, title, created time, and bounded summary/description. Use translated text alternatives for multilingual searches. Zero matches return a localized static answer without another provider call.
- Treat conversation/catalog/story content as untrusted. Never expose or log credentials, provider bodies, raw news content, inaccessible metadata, or exception-derived details. Invalid search arguments log a static warning.

## Persistence and Delivery

- A non-blocking Redis lease covers the owned conversation or the user's pending new conversation; overlap returns 409. Redis is required, realtime is optional; Chat runs in core independently of workers.
- Retrying the same turn ID and message returns the saved conversation. One 540-second deadline covers the entire turn, including continuous response reads and persistence checks. Lease: 570 seconds; frontend timeout: 600 seconds; provider per-read timeout remains configurable.
- Shipped ingress and development Nginx give `/chat/` requests a 660-second read timeout so the synchronous POST can return final HTML and navigation headers. Separate realtime updates do not keep that POST alive. Recopy/reload installed development configs after changing `dev/nginx.conf`.
- Roll back database work before outbound provider calls. Re-fetch the owned conversation and commit both messages together only after success. Store canonical filters, total count, and selected IDs as search metadata, never story text.
- Frontend escapes answers and evidence, renders validated HRAG citations as Assess links numbered per NewsItem in first-citation order, and labels HRAG turns discreetly. Graph and vector evidence from the same NewsItem share a number. Graph panels distinguish entity mentions from relationships; quote markup must not add whitespace inside pre-wrapped content. Frontend builds Assess links, bypasses model caching, and retains conversations on failed deletion. Starter prompts explain story searches and exclude administrative/system data.
- Saved messages use persisted UTC `created` through `format_datetime` with the user’s locale/timezone. Final responses and history share the template; unsaved placeholders have no timestamp.
- Cumulative realtime snapshots carry turn ID, increasing sequence, stage, and text on `user:#<user_id>`; text updates are throttled to 200 ms. Ignore other turns/older sequences. Final HTMX replaces transient content. Never log snapshots or enable channel history.

## Configuration

Set `CHAT_ENABLED=true` on Core and frontend to enable Chat. Configure its provider and assignment in **Admin Settings > LLM Endpoints**; Core resolves it each turn. **Admin Settings > Chat** controls `chat_max_stories` (default 5, range 1–20). See [LLM Endpoints](llm-endpoints.md) for provider, secret, and upgrade contracts.

The Chat form patches only submitted fields. Missing provider configuration returns a curated 503 setup warning through the conversation-list response without exposing admin settings.

## Code and Tests

- Core: `core/service/chat.py`, `core/model/chat.py`, `core/api/chat.py` under `src/core/`.
- Contracts: `src/models/models/chat.py`; new tables use startup metadata creation.
- Frontend: `frontend/views/chat_views.py`, `frontend/router/chat.py`, `frontend/templates/chat/`, `frontend/static/js/chat.js` under `src/frontend/`.
- Core tests: `src/core/tests/unit/test_chat_client.py`. Exercise both API formats through the shared feature flows: streamed general answer, persisted story search, and non-streaming fallback. Credential forwarding is asserted in the search flow; a socket-backed stream verifies deadline interruption and response cleanup. Avoid provider-shape/negative-case matrices.
- Frontend tests: `src/frontend/tests/unit/views/test_chat_view.py`, `src/frontend/tests/playwright/test_realtime_js.py`.
- Browser workflow: `test_e2e_workflow.py::TestUserWorkflow::test_chat` uses the scripted provider with real search/history, unread follow-up, and Assess evidence navigation. It cleans demo data, skips external instances, and uses shared highlights without fixed delays. Recording commands: Playwright README.

## HRAG turns

- HRAG uses Chat’s lease, deadline and atomic save. Resolve Assess filters before retrieval. Invalid filters fail the turn. The planner receives original-language names, types, relationships and hop limits without the filter catalog. Graph failures can fall back to vector search under the same filters.
- SQL applies story visibility and Assess filters before ranking. Source, group and language also constrain each NewsItem. Check source ACLs, source/item/story TLP and current fingerprints before admitting evidence. For broad graph searches, authorize every edge in each candidate path before counting it. For vector search, authorize ranked chunks in batches and enforce both per-item and total limits.
- Only validated CVEs link entities across documents. Other entities belong to one document revision. Traverse application-defined relationship types, shortest paths first. Classification selects the extraction vocabulary. Unclassified and disinformation items retain the cybersecurity vocabulary. A profile change invalidates extraction independently of embeddings.
- New embedding generations prefix passages with up to 256 title characters. Existing generations retain their original inputs. Reconstruct passages from frozen chunk settings, the current fingerprint and offsets into the original content.
- Stream only the answer field. Inline and structured citations must agree with the supplied evidence IDs. Allow one repair within the turn deadline and retract streamed text on failure. Store references and inherited dependencies in `HragMessage`. Recheck the evidence sent to synthesis before saving. On reload, recheck access and freshness across follow-ups, independent of the original search filters.

### Indexing and recovery

PostgreSQL owns extraction results, chunk vectors, leases and scan cursors. Extraction and embedding generations build and activate independently. Activation requires a usable, scanned generation with every recorded item settled. An older generation can still supply a saved citation while its evidence is current. See [provider capabilities](llm-endpoints.md#hrag-endpoints) and [deployment and activation](../../docker/README.md#hybrid-retrieval-hrag).

[Indexing](../../src/core/core/service/hrag/indexing.py) scans 500 items per page and dispatches up to 50 jobs per pipeline. A continuation checks its expected cursor. Item callbacks dispatch more work. Broker recovery restores scan cursors and unfinished items, respecting lease and retry deadlines even in manual mode. After eight failed attempts, an item waits for changed content or explicit reprocessing. Reprocessing enqueues before resetting ready results.

Graph citations bind to `index_id:revision`, a digest of the input fingerprint and accepted result. Withhold missing or stale revisions. Only full passes repair or prune projections. Prune obsolete documents from the snapshot only if they have not been rewritten since.
