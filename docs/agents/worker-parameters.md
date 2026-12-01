# Worker Parameters

Load for: Worker parameter contracts/forms, configured/effective values, secrets, SFTP host trust, dispatch, seeding, or registry migration.

## Contracts

- `src/models/models/worker_parameters.py` is the sole intrinsic contract: one registry entry and `extra="forbid"` Pydantic model per `WORKER_TYPES` member. It owns external uppercase names, native types, defaults, order, constraints, labels/help, secrets, and exceptional widgets.
- Persist only explicitly configured native values, even when equal to defaults. Human APIs return configured non-secrets and `********` markers. Worker APIs validate/expand defaults and include raw secrets; workers revalidate before adding transient task filters.
- LLM bots select `LLM_ENDPOINT`; blank inherits the feature assignment or shared default. Core selects a compatible format and its model from the provider and includes that resolved configuration in worker configuration; `REQUESTS_TIMEOUT` overrides only its network timeout. Blank retains the endpoint request timeout. Old connection parameters remain accepted for imports but are hidden and removed at startup. The topic classifier accepts the obsolete `CLASSIFICATION_THRESHOLD` invisibly; general topic classification always uses the highest probability. See [LLM Endpoints](llm-endpoints.md).
- Collector `TLP_LEVEL` absent/null/blank inherits the global default; explicit CLEAR overrides it. Collection/previews preserve item inheritance and upstream labels.
- Forms use aliased validation-mode JSON Schema; reserve `json_schema_extra` for unsupported widgets. Numbers use `step="any"`, integers the native step. Required controls stay visible; optional controls collapse but submit; type changes replace the shared section. See [News Item Creation](news-item-creation.md) for URL forms.
- POST creates; `PUT.parameters` replaces non-secrets while preserving omitted/masked configured secrets; PATCH merges, with `null` removing a value and omission retaining it. Worker type is immutable.
- Bot type labels use the registry name in the list, type selector, and dependency options. `TOPIC_CLASSIFIER_BOT` is the topic classifier’s canonical type. PostgreSQL migration `20261125_01_p6R2t-rename-topic-classifier-type.py` renames the released enum value, completion attribute keys, and task worker types while preserving bot IDs, custom names, parameters and schedules; rollback restores the old type. Fresh seeds use Topic Classifier.
- Form normalization preserves submitted nullable fields that normalize to `None` as PATCH removal markers; omitted controls remain omitted. Put blank-to-null conversion in field annotations so partial validation also applies it.
- Sources/bots may be incomplete only while disabled; enabling/executing fully validates. Connector contract failures persist `invalid_parameters` before aborting. Stateful reference/template/DAG/deployment checks remain in core/frontend.
- Bot `EXECUTION_TIMEOUT` controls the RQ attempt budget independently of network timeouts. [Bot Run Order DAG](bot-run-order-dag.md) owns defaults, pipeline budgets, and checkpoint continuation. Queued jobs retain their enqueued deadline; see [upgrade notes](../../deploy/README.md#shared-llm-endpoint-upgrade) when replacing the old request-timeout workaround.
- Secret inputs submit only after Replace/Clear. Reveal is an audited, non-cacheable POST requiring the resource's update permission; invalid requests return static 400.
- Webhook presets check the submitted URL for forbidden syntax, then store and deliver the normalized URL. Both the URL and bearer token are masked. The worker render endpoint serves Base64 bytes; forward the ASCII data for JSON mode and decode once for raw mode. See [Webhook Publisher](../user/admin/publishers.md#webhook-publisher).
- Compatibility contracts: omitted email subject expands to empty; TAXII bearer auth uses `bearer`; Kafka supports PLAINTEXT, SSL, SASL_PLAINTEXT, and SASL_SSL.
- RT consumes `FIELDS_TO_INCLUDE` as a native list after registry normalization, including upgraded comma-separated input. An empty/omitted list includes all ticket attributes and resets any previous field selection; collection and preview share setup. Coverage: `src/worker/tests/collectors/test_collector.py::test_rt_collector_collect`.
- SFTP requires an uploaded/pasted OpenSSH `HOST_KEY` or explicit `ACCEPT_ANY_HOST_KEY=true` (default false). Verified mode pins the key to the URL hostname/port; bypass ignores it and uses insecure `AutoAddPolicy`. Each upload uses a fresh client; no filesystem trust store is loaded.
- Webhook, email, FTP, and SFTP use `NETWORK_TIMEOUT` (default: 30 seconds) for network inactivity, not total task duration. Saving parameters rejects explicit or default values above half a positive `RQ_DEFAULT_JOB_TIMEOUT`; errors show the maximum and required job timeout. Execution still caps the effective value at half the actual job timeout, including existing presets. SFTP applies it to connection, banner, authentication, channel opening, and channel I/O.
- Email, FTP, and SFTP use `NETWORK_TIMEOUT` (default: 30 seconds) for network inactivity, not total task duration. Saving parameters rejects explicit or default values above half a positive `RQ_DEFAULT_JOB_TIMEOUT`; errors show the maximum and required job timeout. Execution still caps the effective value at half the actual job timeout, including existing presets. SFTP applies it to connection, banner, authentication, channel opening, and channel I/O.
- FTP and SFTP treat the URL path as the destination directory. They upload a normalized, byte-bounded basename derived from the Product title; title separators and control characters never reach remote path handling.
- The opt-in branch has a rule-specific `codeql[...]` accepted-risk annotation. Python CI includes `AlertSuppression.ql` to mark SARIF results; GitHub alert #268 is separately dismissed as accepted risk because code scanning does not apply inline suppressions automatically. Keep verification enabled by default and the rule active elsewhere.
- The `public-key` widget reads a local file into the submitted textarea. Validation errors rebuild context from submitted values so publisher parameters remain editable. Setup/rollback: [SFTP host trust](../../deploy/README.md#sftp-publisher-host-trust).

## Migration

`src/core/migrations/20260818_01_Wp4rM-worker-parameter-registry.py` is destructive with no reconstructive downgrade. Deployment requires a verified database snapshot; rollback restores it with prior compatible images.

Unsupported types/invalid enabled source or bot configs fail with owner table/ID/type rather than discarding records. Incomplete connector/product-type/publisher-preset configs remain repairable but must validate before execution. Mappings: `TAGGING_BOT.KEYWORDS` to `REGULAR_EXPRESSION` if canonical value is absent; TAXII `token` to `bearer`.

## Code and Tests

Contract above; policy: `src/core/core/service/worker_parameters.py`; human/worker APIs: `src/core/core/api/config.py`, `src/core/core/api/worker.py`; forms: `src/frontend/frontend/views/admin_views/admin_base_view.py`, `src/frontend/frontend/templates/partials/worker_parameters.html`.

Tests: `src/core/tests/unit/test_worker_parameter_registry.py`, `src/core/tests/unit/test_worker_parameter_service.py`, configuration/import tests in `src/core/tests/application/admin_console/configuration/`, frontend admin forms/workflows, and worker dispatch tests. Browser flows must expand optional settings before interacting with them.

Publisher timeout capping and curated network errors: `src/worker/worker/publishers/network.py`. SFTP: `src/worker/worker/publishers/sftp_publisher.py`; real SSH coverage in `src/worker/tests/publishers/test_sftp_publisher.py`; upload, persistence, bypass, and validation recovery in `src/frontend/tests/playwright/test_e2e_admin.py::TestEndToEndAdmin::test_publisher_presets`.

Publisher tests cover real stalled TCP peers for SMTP/FTP, the standalone RQ timeout cap, SFTP uploads/trust, stalled protocol negotiation and size-mismatch rejection, and safe persisted failures. The SFTP channel timeout is set before subsystem negotiation. Avoid separate tests that only echo configured timeout arguments through mocks.
