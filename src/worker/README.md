# Taranis Worker

This worker uses RQ (Redis Queue) for background task processing.

Worker and cron Redis clients use RESP2 to keep maintenance-notification probes disabled when RQ rebuilds scheduler or spawned-worker connections.

RSS sources expose collection health through their persisted task status. Responses that are not identifiable as RSS or Atom fail immediately and remain failed across a later 304 response. Parseable feeds with no entries report `NOT_MODIFIED` with an explicit empty-feed message that is preserved across later 304 responses.

Collectors using the shared HTTP request helper (including RSS, Simple Web, and RT) report guidance for connection failures and timeouts to check worker-container DNS, network access, and `PROXY_SERVER`. Read timeouts can occur after a connection succeeds. Technical exception details stay in worker logs at ERROR level, with tracebacks available at DEBUG level. Connection and timeout diagnostics remain HTTP request exceptions, preserving RT’s existing per-item error handling. This does not add automatic retries; see [deployment troubleshooting](../../deploy/README.md#collector-network-errors).

On initial collection, collectors prefer feed/RT images, then declared website icons (Apple touch icons first), then conventional root icons. Downloads share a five-second budget and four request slots; failures do not fail collection. Core validates accepted images, and existing icons are not automatically refreshed. Icon requests honor source proxies and private hosts, while stripping source credentials across origins. See [HTTP client contracts](../../docs/agents/http-clients.md) for network and discovery limits.

Email, FTP, and SFTP publishers use `NETWORK_TIMEOUT` (default: 30 seconds) for network inactivity. Saving a preset rejects explicit or default values above half a positive core `RQ_DEFAULT_JOB_TIMEOUT` (900 seconds with the default 1800-second job timeout); errors show the maximum and required job timeout. Execution also caps the effective value at half the actual job timeout, including existing presets.

Timeout failures identify the stalled operation; RQ deadlines and killed workers produce generic safe failures. This is not a total publishing deadline: DNS resolution, cumulative delays, waits outside socket timeouts, and transfers that keep making progress can still reach the RQ timeout. Publishers do not retry automatically.

## Install

```bash
uv sync --all-extras
```

## Usage

Start the RQ worker:

```bash
uv run --no-sync --frozen taranis-worker
```

Or use the development script with auto-reload:

```bash
./start_dev_worker.py
```

Run the worker container healthcheck command:

```bash
uv run --no-sync --frozen taranis-worker-healthcheck --mode worker
```

Set `OTEL_EXPORTER_OTLP_ENDPOINT` to an OTLP/HTTP base URL to export an RQ consumer span, completed-job count, and duration histogram for every job. Trace context received through RQ metadata is propagated to worker calls back into core. Leave the endpoint unset to disable telemetry.

Check or configure IntelOwl from a worker install/container:

```bash
uv run --no-sync --frozen taranis-intelowl-setup --url http://127.0.0.1:18080
```

## Shared LLM settings

Workers use the bundled `taranis-llm-bot` library. Core resolves [provider settings](../../docs/user/getting-started/08_llm-bot.md) per run. Missing configuration fails the job. Clustering hands the library story IDs, titles, tags and the title, content, publication time, link and source of each news item; the provider receives tags and one short text per story (title, publication time, source host and lead of the earliest item). [Image2Text](../../docs/user/admin/bots.md#image-descriptions) sends stored image bytes to the chosen provider.

Topic classification saves eight probabilities and the highest-scoring topic per item. The story takes the most frequent topic, breaking ties in library order. Empty content clears prior results without inference. Topics include disinformation, security incident, vulnerability, threat intelligence, security policy, security news, general news, and other. Disinformation describes the subject of coverage.

## Bot execution

- Automatic runs skip completed bot types on changed stories. Manual selections force a rerun.
- [Pipelines](../../docs/agents/bot-run-order-dag.md) commit stages together except immediate tag uploads. Uploaded tags survive later failures.
- `REQUESTS_TIMEOUT` overrides network timeouts. `EXECUTION_TIMEOUT` controls each attempt. [Batch polling](../../docs/agents/llm-endpoints.md#openrouter-batch-processing) waits separately.
- Pipelines and queued LLM/tagging jobs resume from Redis after execution timeouts. Redis restarts lose checkpoints. Check My Tasks for outcomes and worker logs for attempts.

## Architecture

See [Architecture and Boundaries](../../docs/agents/architecture-and-boundaries.md).
