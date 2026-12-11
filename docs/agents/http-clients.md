# HTTP Client Lifetimes

Load for: HTTP clients, connection pooling, service/source request policies, frontend downloads, or HTTP dependency changes.

## Contracts

- Worker-owned HTTP uses Niquests. Every RQ task entry point and failure hook opens `http_session_scope()`. Task-start notices run inside that scope and reuse the task service connection. Nested scopes reuse the outer scope; all sessions close on success or exception. No live sessions are created at module import or worker startup. Standalone HTTP calls create and close a temporary scope.
- Service calls and external fetches use separate pools within that scope. Keep source and bot credentials out of shared session defaults. Configure a source-owned session once for its run.
- Image2Text owns a separate Niquests session for one bot run so the Media Intelligence login cookie reaches its inference and polling endpoints. Redirects and transport retries are disabled.
- Service calls reject redirects and use TCP. Configure the final service endpoint, including any base path. External requests honor `DISABLE_HTTP3`. When a GET through the task’s external pool encounters the socket error `EMSGSIZE` with HTTP/3 enabled, it retries once over TCP and reuses the TCP pool for the rest of the task. All other errors propagate on the first attempt, including publishing and result submission failures.
- Webhook POSTs use the external pool with redirects disabled. The webhook response hook drops `Location` before Niquests can read the redirect body to prepare a follow-up request. The task’s external pool follows redirects and retains cookies only within each redirect chain. Clear cookies after every fetch, including failures, preserving the previous isolation between article/icon/feed requests.
- Source-icon discovery uses one `AsyncSession` per fetch, four request slots, and a shared five-second deadline. Feed/RT icons start first; completed downloads retain preference order: up to three supplied icons, eight declared icons (Apple first), then conventional root paths. Root paths also follow the homepage's final origin. `_fetch_icon` lets Niquests own redirects/cookies; its request hook strips custom source headers outside the configured origin. Sessions close on completion or cancellation.
- Icons and images can reach private hosts. Restrict destinations through worker egress policy. RSS and web images use source cookies within domain/path scope, including across TCP fallback. Image requests omit custom article headers. Mastodon reuses its Requests session. Source proxies override environment settings, including on redirects. Browser capture uses the open page and records the URL actually fetched.
- Worker connect timeouts are capped at 5 seconds for services and 10 seconds for external fetches, never exceeding the supplied timeout. Read timeouts retain the supplied value (`REQUESTS_TIMEOUT` for service clients, existing collector/icon limits for sources). These are socket inactivity limits, not whole-job deadlines.
- Image downloads check their deadline after headers and between reads. DNS and blocking reads can outlast it.
- Frontend and most Core calls use Requests. Core's public model catalog opens a Niquests `AsyncSession` per refresh, rejects non-200 responses before reading their bodies, and streams up to 4 MiB of decoded data within one five-second deadline. Core's uv build keeps Niquests' `urllib3_future` separate from Requests' `urllib3`. Centrifugo keeps its existing pooled, best-effort, no-retry policy and 200 ms connect/300 ms read limits.
- Frontend `CoreApi` sessions are request-owned and keyed by bearer token. An explicitly supplied token takes precedence over the browser cookie. Request teardown closes every ordinary session; no token-bearing client is shared across requests. Connect timeouts are capped at 5 seconds and reads retain `REQUESTS_TIMEOUT`.
- Downloads own a separate session and response in an `ExitStack`. Request teardown closes unclaimed downloads. `stream_proxy` transfers ownership to the Flask response, whose iterator/final close releases both resources on completion, partial consumption, or abandonment. It must remain usable after request teardown without buffering the whole download.
- Shared models do not depend on an HTTP client. Build `WorkerProduct` from bytes and MIME type at the worker API boundary.

## Code and Tests

Worker: `src/worker/worker/http_client.py`, `core_api.py`, `bot_api.py`, `collectors/base_web_collector.py`, and task entry points. Frontend: `src/frontend/frontend/core_api.py` and `__init__.py`.

Extend collector HTTP coverage in `src/worker/tests/collectors/test_collector.py`, frontend downloads in `src/frontend/tests/unit/views/test_product_view.py`, and bearer-token/cache coverage in `src/frontend/tests/unit/test_data_persistence.py`. Auth tests own repeated `Set-Cookie` forwarding. Do not add standalone client suites or HTTP-server fixtures for this refactor.

Worker tests alias Requests to Niquests for `requests-mock` and bridge async requests through its synchronous transport. These mocks do not prove async transport or SDK compatibility; verify changes to cancellation/redirect transport against a real HTTP server. Pooling does not automatically parallelize sequential collection.
