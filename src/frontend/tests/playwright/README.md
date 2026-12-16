# Playwright guide

## Running tests

### Run headless tests

Run these commands from `src/frontend`.

```bash
# Fast
uv run --extra dev pytest tests/playwright --e2e-ci

# Extended
uv run --extra dev pytest tests/playwright --full-e2e -m "not e2e_fast"

# Full
uv run --extra dev pytest tests/playwright --full-e2e
```

The fast group exercises both logins, role restrictions, news creation and export, analyst triage through report and product creation, Chat, no-JavaScript workflows, and browser-side HTMX and realtime behavior. The extended group includes the worker and scheduler, detailed admin configuration, and the longer Assess and Analyze workflows. Mark every headless test with `e2e_ci` to include it in the full suite. That marker alone puts the test in the extended group. Add `e2e_fast` for fast coverage and keep those tests independent of the worker and cron. Either marker can be applied to the test or inherited from a class or module.

For a runtime profile, append `--durations=20`. Pytest reports setup, call, and teardown separately. The first stack-backed test pays for shared startup and the last item pays for cleanup. Running the full suite in one invocation pays those costs once.

The E2E harness starts and stops a dedicated Docker/Podman Compose stack for each session. The container engine retains the `taranis-e2e-uv-cache` volume for reuse across local runs. Each run creates fresh virtual environments, database and Redis state. Fast E2E uses SQLite. `--full-e2e` selects the PostgreSQL Compose profile even for targeted runs without a worker.
Core is started from a plain Python container with `src/core` mounted, so Core code changes are picked up without image rebuilds.
The harness starts Core, Redis, and a scripted demo chat provider unless a selected `e2e_full_stack` test also requires the worker, cron, and testdata services.
You need Docker Compose or Podman Compose available locally. For Podman, install `podman` and either `podman-compose` or a working `podman compose` provider.
The same frontend-owned test root also contains the RQ/Redis integration E2E suite.
The frontend test app runs in a spawned Werkzeug server process. This avoids Python 3.14's unsafe `fork()` behavior in
multi-threaded test processes while preserving process isolation from test HTTP mocks.

### Run tests in headful mode

From `src/frontend` folder run:

```bash
pytest --e2e-admin
```

All flags:

- `--e2e-ci` - fast headless tests
- `--full-e2e` - all headless tests, including worker and scheduler workflows
- `--e2e-admin` - end to end tests of admin section; generate pictures for documentation (also User sections)
- `--record-video` - record a video (save to `src/frontend/tests/playwright/videos`)
- `--highlight-delay=<float>` - control time (seconds) to highlight elements in the video (pytest default: `0`; recording script default: `2`)
- `--e2e-trace` - record unique traces for stack-backed browser tests
- `-s` - see all logs on stdout

### Record the landing-page workflow

From the repository root, create one final WebM of the complete analyst workflow, including Chat:

```bash
./dev/record_workflow_video.py
```

Requires `uv`, `ffmpeg`, and the normal Playwright/Compose test setup. The script runs all workflow tests,
joins the clips in workflow order without re-encoding, and creates a 1920×1080 WebM. It prints the absolute path and copy instruction:

```text
Video created -> it is here: /path/to/taranis-ai/src/frontend/tests/playwright/videos/taranis-walkthrough-video.webm
Now copy to 'taranis.ai' repository under 'static/taranis-walkthrough-video.webm'
```

Use `--output /path/to/demo.webm` to choose the destination, or `--highlight-delay=0` for a quick run instead of the default two-second highlights.
Clips are recorded in a temporary directory and removed after the run. An existing final video is replaced only after the tests and encoding succeed.
The script requires the isolated local stack so the Chat segment always uses the scripted provider.

To keep separate raw clips instead, run from `src/frontend`:

```bash
uv run pytest tests/playwright/test_e2e_workflow.py --e2e-user-workflow --record-video --highlight-delay=2
```

To record only the Chat segment:

```bash
uv run pytest tests/playwright/test_e2e_workflow.py::TestUserWorkflow::test_chat --e2e-user-workflow --record-video --highlight-delay=2
```

Direct pytest recording saves a WebM per browser page under `tests/playwright/videos/`. The script above joins clips automatically.
The Assess segment keeps triage brief: review two stories, mark them read, then flag those same stories as important. Detailed filtering, bulk actions, clustering, and editing remain covered by the regular user E2E workflows.
The Chat segment shows a ransomware search, an unread follow-up, reopening saved history, clicking the matching-stories link, and opening a source story in Assess to inspect the evidence.
It uses the real frontend, Core search, and conversation persistence with three disposable demo stories.
Only the provider is scripted (`fixtures/chat_provider.py`, the internal `demo-llm` Compose service): no credentials or real LLM calls are needed.
Chat is enabled in the local E2E servers. The fixture temporarily assigns the demo provider only to Chat and restores the assignment afterward.
The demo is skipped against external instances, so recording cannot reconfigure their providers. Successful runs remove their demo conversation and stories.
Chat uses the same highlight helper and instant form filling as the other segments: `--highlight-delay=0` adds no typing or reading delays; a positive delay highlights the controls, answer bubbles, evidence link, and source content for that duration. Headless CI also runs this workflow without highlights or pauses.

### Record the SBOM PoC walkthrough

`test_e2e_asset_sbom.py` has two independent workflows. The first reviews software-name
matching and narrows the PHP rule to `security` or `critical` context, excluding incidental
mentions such as a meetup. The second creates a fresh three-host scenario and demonstrates
imported CVEs, the `production`/`staging` tags, source details, CVE controls, and retiring a
legacy PHP installation through SBOM replacement. Record the second workflow alone for a
continuous showcase; its assets and articles are created and removed within that run.

The walkthrough uses only repository fixtures in a fresh isolated Compose stack:

- `tests/playwright/testdata/sbom/scenario.json`: the three SBOM filenames, asset names,
  and `production`/`staging` classification tags. Each CycloneDX 1.7 document stands alone;
  the production portal includes duplicate PHP 8.4.26 installations, legacy PHP 8.3.35,
  valid CPEs, a private CPE-free component, and one excluded file record.
- `tests/playwright/testdata/sbom-news-items.json`: dated PHP and CERT-EU advisory summaries,
  a clearly fictional CVE-only follow-up, and software-only, community, and partial-name
  examples. News is ingested before import so the automatic historical scan is exercised.

The PHP findings record CVE-2026-109618 and CVE-2026-109619 as a 21 October 2026
snapshot. PHP reported CVSS 4.0 scores of 9.2; its advance notice did not yet establish
exact affected or fixed versions. The fictional assets illustrate source-reported potential
exposure, not confirmed vulnerability. The second workflow checks exact component references,
source details, Assess asset/tag/CVSS filters, on-demand evidence, shared software rules,
CVE decisions, return navigation, and replacement preservation.
Generated pagination stress data remains in the core application tests.

From `src/frontend`, record with readable pauses and highlighted controls:

```bash
uv run pytest tests/playwright/test_e2e_asset_sbom.py -k findings_cti \
  --e2e-user-workflow --record-video --highlight-delay=1.5 --e2e-timeout=15000 -s
```

This opens Chromium. On Linux without a display, prefix `uv run` with
`xvfb-run -a -s '-screen 0 1920x1080x24'`. Leave `TARANIS_E2E_EXTERNAL_*` variables unset
so the harness uses its isolated services. No local database, external SBOM, or collected
advisory is needed. The test removes its three assets and articles, and the harness removes the stack.

Each workflow saves its 1920×1080 recording and screenshots under
`tests/playwright/videos/sbom-showcase-<suffix>/`, with the video named `sbom-showcase.webm`.
The recording prints its path. Remove `-k findings_cti` to record both independent
workflows as separate clips. Artifacts stay ignored by Git.

To make an MP4 for manual sharing, run this inside the printed recording directory
(requires FFmpeg):

```bash
ffmpeg -i sbom-showcase.webm -c:v libx264 -crf 20 -pix_fmt yuv420p \
  -movflags +faststart sbom-showcase.mp4
```

For a quick run without recording or presentation pauses:

```bash
uv run pytest tests/playwright/test_e2e_asset_sbom.py --e2e-ci
```

### Run only the RQ/Redis integration E2E suite

From `src/frontend` folder run:

```bash
pytest tests/playwright/test_e2e_rq_tasks.py --full-e2e
```

### Run the signoff pipeline

At the end of feature development, run the complete push-and-signoff pipeline from the repository root:

```bash
./dev/test_push_signoff.sh
```

Local signoff and PR CI run the fast group. Pass `--full-e2e` to the local pipeline or signoff script to run every headless test. The approval smoke workflow runs the full group alongside the deployment health check. Each E2E run uses a fresh isolated Compose project. If the pipeline fails, fix and commit the problem, then run `./dev/test_push_signoff.sh` again. Do not substitute a focused Playwright target for the complete signoff rerun.

Successful CI runs do not record traces or documentation screenshots. Use `--e2e-trace` for a focused local trace under `test-results/e2e-traces/`. CI retries only failed tests that opened the shared Playwright browser context. If the stack fails to start, pytest stops and shows up to 100 lines of Compose logs before cleanup.

## Use Playwright Codegen tool to generate tests

```bash
playwright codegen --viewport-size=1920,1080 localhost:<port>
```

To use the preseeded test instance for writing tests, place:

```python
page.pause()
```

Where desired, to stop the test execution and allow to connect to the instance with Codegen tool.

## Debug mode

To enter the debug mode, use:

```bash
PWDEBUG=1 pytest <--flag>
```

To halt a test at a certain point, use classic breakpoints, or place `page.pause()` where you want the debugger to stop (works also without `PWDEBUG=1`).

## Waiting for HTMX updates

Prefer Playwright locator assertions when the expected visible result fully describes the wait:

```python
expect(page.get_by_test_id("assess")).to_be_visible()
```

Use `with_htmx_wait(page, action)` when an action triggers HTMX and the next step reads or clicks DOM that may be swapped:

```python
with_htmx_wait(page, lambda: page.locator("#infinite-scroll-trigger").click())
```

Keep `page.expect_response(...)` for tests where the response itself is the behavior under test, such as downloads, imports, or settings submissions.

## Pictures for documentation

To generate most of the pictures for documentation, run:

```bash
pytest --e2e-admin
```

To copy the pictures to the documentation repository, use [this](https://github.com/taranis-ai/taranis.ai/blob/master/scripts/sync_new_pictures.sh) script.

It takes two arguments:

```bash
./sync_new_pictures.sh <path/to/screenshot/folder_in_taranis-ai> <path_to_taranis.ai/static/docs>
```

Script has variables to influence dest. subdirectories of respective pictures. Change as needed.
