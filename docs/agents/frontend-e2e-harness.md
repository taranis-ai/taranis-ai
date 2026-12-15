# Frontend E2E Harness

Load for: Playwright stack setup, `--e2e-ci`, Compose service selection, RQ readiness, screenshots, traces, or slow E2E startup.

## Harness Contracts

- Ordinary stack-backed tests start Core, Redis, and the internal scripted demo chat provider. A selected, non-skipped `e2e_full_stack` test activates the `rq` profile (worker, cron, testdata server, FalkorDB and PostgreSQL) and enables HRAG. PostgreSQL uses the pgvector image with C collation. The stack pins the default RQ timeout to 1800 seconds so bind-mounted local environment files cannot alter validation limits. Mark every worker/cron-dependent test accordingly.
- Local sessions create and remove an isolated Compose project with fresh database and Redis state and random host ports. Fast E2E uses SQLite unless a full-stack test is selected. `--full-e2e` enables the PostgreSQL profile and sets Core’s database URI independently of the `rq` profile. Only the uv package cache volume is shared across runs. Core readiness uses `/isalive`; full-stack startup additionally waits for authenticated RQ worker registration. Endpoint probes can degrade `/health`, so it does not gate stack readiness. RQ fixtures also check cron leadership.
- HTTP test services use matching `DEBUG=true` / `FLASK_DEBUG=1` so production Secure cookies and HSTS do not interfere with the isolated HTTP stack. Production cookie/header behavior has dedicated request-level coverage.
- The frontend runs in a session-scoped spawned Werkzeug process. `pytest-flask`'s fork-based live server is unsafe with native threads on Python 3.14; the separate process also isolates Core requests from per-test HTTP mocks.
- Worker prepares the shared RQ environment once; cron waits for `.e2e-ready`.
- The spawned-worker notification check runs `tests/spawned_task_events.py` inside the existing worker service, using a unique queue on the stack's Redis. It explicitly exercises `TaskEventSpawnWorker` and observes queued/started/finished notifications after their state is readable; no separate container or browser is needed.
- Authenticated page fixtures complete onboarding tasks; onboarding tests explicitly reset them.
- Local E2E servers enable Chat. The landing-page workflow's `demo_chat_provider` fixture assigns `demo-llm` to Chat temporarily and seeds disposable stories; it skips external instances. The scripted Responses service returns search calls and answers from real search results without contacting an LLM, and accepts synthetic endpoint health probes.
- Demo teardown attempts endpoint deletion and news-item cleanup even when restoring the Chat assignment or deleting the endpoint fails. Removing the last news item also removes its story.
- `dev/testpipeline.sh` prepares component environments, then runs fast E2E alongside lint/unit tests by default. Local signoff also defaults to fast. Pass `--full-e2e` to either script or to pytest for all headless cases. Every headless test requires `e2e_ci`. Add `e2e_fast` as well for representative low-cost tests that run on the core stack. Both markers can be inherited from a class or module. Ordinary CI uses fast E2E. The approval smoke workflow runs full E2E in a separate job alongside the deployment check.
- Core installs its own package with a test version because PostgreSQL startup reads the build from package metadata. Keep the generated egg-info isolated from the host checkout.
- Shared stack failures stop pytest after one diagnostic with up to 100 Compose log lines. CI retries only failed tests that opened `taranis_browser_context`, writing traces under `test-results/e2e-traces/`.
- `dev/record_workflow_video.py` records the full user workflow into a temporary `TARANIS_E2E_VIDEO_DIR`, then joins clips with FFmpeg stream copy into `taranis-walkthrough-video.webm`. It prints the output path and the destination under the `taranis.ai` repository's `static/` directory. The browser-context fixture writes `clips.jsonl` in page/test order after closing contexts; do not infer clip order from random filenames or file timestamps. Direct pytest recordings retain the ordinary raw-video destination.
- Recorded viewports match the 1920×1080 video size. The basic-user guard verifies the admin endpoint's 403 with a browser-context HTTP request, keeping access-denied screens out of recordings.

## Entry Points

- Harness: `src/frontend/tests/playwright/e2e_harness.py`, `src/frontend/tests/playwright/conftest.py`
- Services/readiness: `src/frontend/tests/playwright/compose.e2e.yml`, `src/frontend/tests/playwright/rq_e2e_fixtures.py`
- Helpers: `src/frontend/tests/playwright/playwright_helpers.py`
- HTMX waits: `htmx_helpers.py` tracks requests through `htmx:finally:request`, after HTMX 4 processes swapped content. `test_user_assess` covers Share after card replacement and asserts the dialog opens without navigation. Do not gate settlement on swap/process timestamp ordering: swaps without new elements need no process event.
- Use filtered Assess URLs when search interaction is setup rather than the behavior under test. Filling search and immediately pressing Enter schedules both the native search event and a delayed input request; the second card replacement can invalidate focus or open menus after the first request settles.
- Commands: `src/frontend/tests/playwright/README.md`; CI: `.github/workflows/linting.yaml`

## Harness Diagnostics

From `src/frontend`, minimal-stack smoke targets `tests/playwright/test_e2e_admin.py::TestEndToEndAdmin::test_login`; full-stack smoke targets `tests/playwright/test_e2e_rq_tasks.py`. Run either target with `uv run --extra dev pytest <target> --full-e2e`. Render `tests/playwright/compose.e2e.yml` both with and without `--profile rq` when changing service selection. Feature signoff remains the [full pipeline](development-workflow.md#feature-signoff-loop).

The Chat workflow backfills synthetic content with the scripted provider, waits for and activates its own model generations independently of earlier admin backfills, switches Chat/HRAG within one conversation, checks both citation panels and reloads history against the real graph/vector stores. Provider fixtures contain no private articles.
