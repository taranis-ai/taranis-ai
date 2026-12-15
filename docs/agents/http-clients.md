# HTTP Client Lifetimes

Load for: HTTP clients, connection pooling, service/source request policies, frontend downloads, or HTTP dependency changes.

## Contracts

- Worker-owned HTTP uses Niquests. Every RQ task entry point and failure hook opens `http_session_scope()`. Task-start notices run inside that scope and reuse the task service connection. Nested scopes reuse the outer scope; all sessions close on success or exception. No live sessions are created at module import or worker startup. Standalone HTTP calls create and close a temporary scope.
- Separate TCP service calls from external fetches. Services reject redirects, so configure final URLs including base paths. Keep credentials out of shared defaults. Configure source sessions once per run.
- External requests honor `DISABLE_HTTP3`. Only external pool GETs hitting HTTP/3 `EMSGSIZE` retry once over TCP and keep TCP for the task. Propagate other failures immediately, including publishing and result submission.
- The external pool follows redirects and clears cookies after each chain, even on failure. [Taranis pulls](taranis-connector.md) support HTTP and HTTPS over a dedicated TCP session with no environment proxies. HTTPS verifies certificates. Pulls and webhook POSTs disable redirects and strip `Location` before Niquests reads the redirect body.
- Image2Text uses one dedicated Niquests session per run for Media Miner login, inference, and polling cookies. Disable redirects and transport retries.
- Source-icon discovery uses one `AsyncSession` per fetch, four request slots, and a shared five-second deadline. Feed/RT icons start first; completed downloads retain preference order: up to three supplied icons, eight declared icons (Apple first), then conventional root paths. Root paths also follow the homepage's final origin. `_fetch_icon` lets Niquests own redirects/cookies; its request hook strips custom source headers outside the configured origin. Sessions close on completion or cancellation.
- Restrict worker egress because icons and images can reach private hosts. RSS and web images omit custom article headers but retain domain/path-scoped source cookies across TCP fallback. Source proxies override environment settings through redirects. Mastodon reuses its Requests session. Browser capture records the fetched URL from the open page.
- Worker connect timeouts are capped at 5 seconds for services and 10 seconds for external fetches, never exceeding the supplied timeout. Read timeouts retain the supplied value (`REQUESTS_TIMEOUT` for service clients, existing collector/icon limits for sources). These are socket inactivity limits, not whole-job deadlines.
- Check image deadlines after headers and between reads. DNS and blocking reads can overrun them.
- Frontend and most Core calls use Requests. Core's public model catalog opens a Niquests `AsyncSession` per refresh, rejects non-200 responses before reading their bodies, and streams up to 4 MiB of decoded data within one five-second deadline. Core's uv build keeps Niquests' `urllib3_future` separate from Requests' `urllib3`. Centrifugo keeps its existing pooled, best-effort, no-retry policy and 200 ms connect/300 ms read limits.
- Frontend `CoreApi` sessions are request-owned and keyed by bearer token. An explicitly supplied token takes precedence over the browser cookie. Request teardown closes every ordinary session; no token-bearing client is shared across requests. Connect timeouts are capped at 5 seconds and reads retain `REQUESTS_TIMEOUT`.
- Downloads own a separate session and response in an `ExitStack`. Request teardown closes unclaimed downloads. `stream_proxy` transfers ownership to the Flask response, whose iterator/final close releases both resources on completion, partial consumption, or abandonment. It must remain usable after request teardown without buffering the whole download.
- Shared models do not depend on an HTTP client. Build `WorkerProduct` from bytes and MIME type at the worker API boundary.

## Code and Tests

Worker: `src/worker/worker/http_client.py`, `core_api.py`, `bot_api.py`, `collectors/base_web_collector.py`, and task entry points. Frontend: `src/frontend/frontend/core_api.py` and `__init__.py`.

Extend collector HTTP coverage in `src/worker/tests/collectors/test_collector.py`, frontend downloads in `src/frontend/tests/unit/views/test_product_view.py`, and bearer-token/cache coverage in `src/frontend/tests/unit/test_data_persistence.py`. Auth tests own repeated `Set-Cookie` forwarding. Do not add standalone client suites or HTTP-server fixtures for this refactor.

Worker tests alias Requests to Niquests for `requests-mock` and bridge async requests through its synchronous transport. These mocks do not prove async transport or SDK compatibility; verify changes to cancellation/redirect transport against a real HTTP server. Pooling does not automatically parallelize sequential collection.
