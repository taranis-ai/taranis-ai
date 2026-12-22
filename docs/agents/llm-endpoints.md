# LLM Endpoints

Read for provider settings, Chat, LLM bots and health checks.

## Contracts

- [Provider setup](../user/getting-started/08_llm-bot.md) works independently of `CHAT_ENABLED`. Require a case-insensitive unique name, positive timeout and at least one enabled `api_formats` entry. Formats share credentials and mode (default realtime). Preserve models and assignments when converting single-format settings.
- Resolve `LLM_ENDPOINT`, feature assignment, then default per run or Chat turn. Titles use summarization. [Image2Text](news-item-images.md) uses image descriptions or Media Miner credentials. See [worker parameters](worker-parameters.md) for timeouts and imports.
- Sentiment, classification and HRAG relationship verification use realtime Decisions, preferring `systemone` to `openai_decisions`. Overrides supply full inference URLs. Generative features prefer Responses to Chat Completions and override the base URL.
- The Decisions card submits one format, model and enabled flag. Map OpenRouter both ways to `systemone` at `https://openrouter.ai/api/alpha/decisions`. Disable and hide its override, clearing it on switch away. Map native fields before filtering in `SettingsView.llm_endpoint_action()` to preserve unchecked values on errors.
- Model suggestions refresh on open and URL, Decisions format or mode changes. Match advertised paths against runtime URLs and allow manual IDs. The admin catalog reads one public OpenRouter snapshot without keys. Serialize refreshes per process, allow five seconds and cache success for five minutes or failure for 15 seconds.

## Access and startup

- [Compose](../../docker/compose.yml) passes `COMPOSE_PROFILES` to Core. If it omits `llm-inference`, Core checks service DNS once per process for CLI profiles. Without either, runtime settings disable only the managed endpoint and preserve its saved state.
- Require `ADMIN_OPERATIONS` for changes. Lock the settings row for endpoint, assignment and bot selection changes. Block incompatible assignments, required format removal and defaults that break inherited Decisions bots. Reject deletion of referenced endpoints, including disabled bots. Unknown IDs return 404. Settings PATCH cannot replace the endpoint dictionary.
- Return only `api_key_configured` to humans. Blank preserves a key, explicit clear removes it. Only authenticated worker configuration responses include credentials, with `Cache-Control: no-store`. Protect backups. HTTP exposes content and credentials, including automatic probes of unused providers.
- Missing enabled flags default off in DEBUG and on in production. Disabled providers block Chat, dispatch, scheduling and dependent chains without fallback or changing bot flags. Workers reject disabled configurations. Active and checkpointed jobs keep their starting configuration. Refresh schedules on changes and probe on enable.
- After `Settings.initialize()`, fresh and update seeding call `pre_seed_llm_endpoints()`. Track the managed `http://llm-inference:8000/v1` provider by ID. Adopt a unique legacy URL match. For ambiguous matches or a deleted managed ID, create a dedicated Chat Completions endpoint with a blank model. Refresh only its key from `LLM_INFERENCE_API_KEY` (blank clears). Fill an empty default and preserve assignments, including Chat-only conversion. See [upgrade and rollback](../../deploy/README.md#shared-llm-endpoint-upgrade).

## Execution

- Pass provider values explicitly to `taranis-llm-bot`. Keep exception details in logs. Map transport, timeout and RQ deadline failures to retryable `bot_service_unavailable`, `llm_request_timeout` and `job_timeout`. Use `llm_invalid_output` or `llm_not_configured` for bad output or missing settings.
- Sentiment saves validated categories and scores. [Topic classification](../../src/worker/README.md#shared-llm-settings) stores `classification` and JSON `classification_scores`. Recompute after edits or grouping, using `none` for unclassified stories. NER enables cybersecurity mode for security incident, vulnerability, threat intelligence, security policy and security news. Validate the whole batch before [tag uploads](bot-run-order-dag.md).
- Successful bot runs record one `token_usage` row per provider call, including repair requests, in the run's commit. Core strips `token_usage` from task result reads and writes, keeping it behind `ADMIN_OPERATIONS`. Workers send each stage's raw usage, from result bodies for batches, with the configured endpoint and model. Failed runs and endpoint checks are not counted. Known gap: calls of a task interrupted before its checkpoint, such as by a job timeout, are not counted.
- Use library prompts and schemas for summaries and titles. Change titles only for multi-item stories. See [clustering inputs](story-clustering.md).

## OpenRouter batch processing

- [Batch](https://openrouter.ai/docs/batch-quickstart) requires a supported model at `https://openrouter.ai/api/v1`. Chat must resolve to realtime even when disabled. Assign Chat explicitly before switching the default to batch.
- Prepare all inputs before choosing sequential or batch execution. Submit API shape and model before inline requests to `/batches`. Split by output schema for Google. Assign positional `custom_id` values even for identical inputs. Cluster the full list in one request. Parse every result before applying changes. Only immediate inference permits a repair attempt.
- The same RQ job retries every five minutes, deferring dependents without occupying a worker. Allow 25 hours per batch including grace, independent of execution deadlines. Retry polling transport errors. Fail on rejected polls, terminal failures or missing, duplicate or failed results. Record success only after completion.
- [Checkpoints](bot-run-order-dag.md) contain content, credentials and token usage. Worker restarts resume jobs, [Redis restarts](redis-runtime-state.md) lose them. Avoid overlapping runs. Never resubmit after a lost response. Local cancellation leaves remote batches and provider retention intact.

## Endpoint checks

- Saving an enabled endpoint or its bot and starting Core probe every enabled format, including Decisions, with synthetic inputs. Allow 180 seconds per format. Probes can incur charges. Start all formats before retrying. Keep completed results in job metadata until final success or failure. All must pass. Retry failures after 10, 30, 120 and 300 seconds, then recheck on save or restart.
- Watch Redis before reading PostgreSQL. Publish the RQ job and `check_id` atomically. Preserve matching active checks and same-build successes through unrelated key rotation. Full rebuilds record rechecks before submission for joining replicas. Legacy job IDs can restart probes. Explicit saves request fresh IDs. Reject stale IDs and fingerprints. Report failed submissions with saved settings and mark down only current or pending checks.
- Deletion or disabling clears state. Disabled endpoints skip probes and aggregate health. With no enabled endpoints or queues, report `n/a`. Pending or failed endpoints return 503 with `worker_endpoints=down` on `/health`. Container checks tolerate endpoint-only degradation. Keep public results free of credentials and provider errors.
- Read each endpoint once per aggregate or filter. Bot status prioritizes disabled, then failed/pending probes, then last execution. Keep health separate from execution failures. Invalidate settings, bots, menu badges, dashboard and health caches on completion.

## HRAG endpoints

- Extraction and graph planning require realtime generation. With HRAG disabled, its inherited assignments allow a batch default. Extraction defaults to low reasoning effort. Probes send it; if the provider rejects it with 400 or 422, they retry without it and record `extraction_rejected`, keeping the endpoint up for Chat and bots while HRAG status reports the error and pauses extraction for generations using that effort. Changing or clearing an override or default must preserve inherited realtime capabilities. Reuse active and successful checks only when the recorded provider, extraction format and effort match. Save again to retry a failed probe (`probe_queued: false` on queue failure).
- Embeddings send explicit dimensions (1–16000) or omit them for discovery. Cache the dimension of a finite, nonzero probe vector by endpoint fingerprint before building an automatic generation.
- Generations freeze format, URL, model, dimension and request mode. Credentials can rotate at the same URL. Moving the URL or removing the format requires a replacement generation.

## Code and Tests

See shared `models/llm.py`, Core `model/settings.py`, `managers/db_seed_manager.py`, `service/endpoint_health.py`, frontend `settings/llm.html` and worker `llm.py`, `llm_batch.py` and `endpoint_health.py`. Extend existing settings, Chat, bot and health suites. Admin E2E covers saved formats and overrides. RQ tests use simulated providers.
