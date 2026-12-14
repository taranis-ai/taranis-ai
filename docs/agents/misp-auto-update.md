# MISP Auto-Update

Load for: Worker story imports, conflict review, scheduled MISP pushes, proposal warnings, `has_proposals`, or `StoryMispAutoUpdate`.

## Contracts

- Configuration stores connector/enabled state under **Actions → MISP auto-update** in the story editor. The collapsed controls still submit with Save changes. Only authenticated users with `CONNECTOR_USER_ACCESS` may change it or request connector choices; others can see status/proposal links. Bot payloads cannot change configuration.
- Only editable story forms load connector choices. If choices are unavailable or Core denies connector access, the form omits MISP settings so ordinary saves preserve the stored configuration.
- Approved user/bot content mutations refresh a push scheduled five minutes later. This includes story/news edits, deletion, tags (including tag deletion), attributes, language, grouping, report membership/title, and completed bot results. Only schedule after commit.
- Inbound imports and outbound sync results skip feedback pushes. Article conflict resolution cancels jobs for deleted owners after commit. Ordinary imports never delete owners or scan scheduled jobs.
- `core/service/misp_import.py` handles event batches, proposals, internal edits and explicit membership replacement. `core/service/story_import.py` reconciles both worker endpoints. Ordinary imports retain membership unless explicitly deleted. Article changes, story revisions, affected report revisions and render invalidation commit together. Unversioned replays after analyst edits require review.
- MISP articles use the producer’s SHA-256 hash for deduplication, lookup, writes, conflict review and export. `MispNewsItem` preserves it while ordinary input discards supplied hashes. The local collector source controls automatic edits. Skip the whole event on invalid articles to prevent partial membership replacement. On a partial batch failure, the collector dispatches bots for committed `details.story_ids` before reporting failure.
- Core stores versioned drafts in the database. Article drafts survive destination deletion. [Source deletion](osint-source-management.md) removes drafts referencing that source. Conflict submissions echo a version covering the draft, local revision snapshots and article publication dates. Core checks source access and TLP on read and resolution and denies access for unknown sources. A stale decision returns 409. A saved story resolution that needs article review returns 202 and the frontend redirects to News Item Conflicts.
- Ordinary source collection updates/grouping refresh affected stories after commit through `CollectionService`; unchanged/stale fetches do not schedule pushes. See [Collection Updates](fuzzy-deduplication.md).
- Story/connector/forced-source cleanup cancels obsolete jobs; surviving mixed-source stories are refreshed after forced source deletion.
- Automatic updates of unowned events skip; manual runs retain proposal behavior. External proposals leave auto-update enabled and set the event URL in shared `has_proposals`; successful automatic pushes clear it. Proposal lookup errors fail closed.
- Worker returns explicit sync/blocked/skipped results; entirely failed execution raises curated `misp_sync_failed`. Core ignores invalid individual entries while applying other results, and timestamps/revisions proposal changes. Cards show only the enabled badge; editor status includes proposals independently.
- Empty connector timeout uses the five-second default.

## Code and Tests

`src/core/core/model/story.py`, `src/core/core/service/misp_auto_update.py`, `src/core/core/service/misp_story_sync.py`, `src/worker/worker/connectors/misp_connector.py`, `src/frontend/frontend/templates/assess/story_edit_content.html`.

Tests: `src/core/tests/application/user_workspace/assessment/test_misp_auto_update.py`, `src/frontend/tests/unit/views/test_story_view.py`, `src/worker/tests/connectors/test_misp_connector.py`.
