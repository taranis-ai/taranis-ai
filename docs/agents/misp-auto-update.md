# MISP Auto-Update

Load for: Scheduled MISP pushes, proposal warnings, `has_proposals`, or `StoryMispAutoUpdate`.

## Contracts

- Configuration stores connector/enabled state under **Actions → MISP auto-update** in the story editor. The collapsed controls still submit with Save changes. Only authenticated users with `CONNECTOR_USER_ACCESS` may change it or request connector choices; others can see status/proposal links. Bot payloads cannot change configuration.
- Only editable story forms load connector choices. If choices are unavailable or Core denies connector access, the form omits MISP settings so ordinary saves preserve the stored configuration.
- Approved user/bot content mutations refresh a push scheduled five minutes later. This includes story/news edits, deletion, tags (including tag deletion), attributes, language, grouping, report membership/title, and completed bot results. Only schedule after commit.
- Inbound MISP/conflict ingestion and outbound sync-result application do not schedule feedback pushes. `NewsItemConflictService` uses model primitives for this boundary; ingestion cancels jobs for deleted stories.
- MISP batches commit each story independently. Only `news_items` controls MISP membership. Omission preserves it on an existing story, an empty array clears it, and null is invalid. Creating a story requires at least one article. The collector forwards committed IDs to post-collection bots even on partial failure. Staged conflicts await review. Other import errors fail the collector task.
- Read conflicts through the connector collection or detail URL. The browser submits versioned decisions to `/conflicts/stories/<id>/resolve` or `/conflicts/news-items/resolve`, and the frontend calls the corresponding Core `/connectors/.../resolve` route. Article decisions POST only the incoming story ID, version, action and optional unique article indices. Core reads the stored draft and checks current owners. Older replicas at either hop reject these new URLs. Decisions check the draft version, local history row IDs, article ownership and publication dates. Resolutions record the analyst on the revision so a subsequent MISP update requires review. After a stale version, reload and review the current documents. A staged article match opens its card in News Item Conflicts.
- Ordinary source collection updates/grouping refresh affected stories after commit through `CollectionService`; unchanged/stale fetches do not schedule pushes. See [Collection Updates](fuzzy-deduplication.md).
- Story/connector/forced-source cleanup cancels obsolete jobs; surviving mixed-source stories are refreshed after forced source deletion.
- Automatic updates of unowned events skip; manual runs retain proposal behavior. External proposals leave auto-update enabled and set the event URL in shared `has_proposals`; successful automatic pushes clear it. Proposal lookup errors fail closed.
- Worker returns explicit sync/blocked/skipped results; entirely failed execution raises curated `misp_sync_failed`. Core ignores invalid individual entries while applying other results, and timestamps/revisions proposal changes. Cards show only the enabled badge; editor status includes proposals independently.
- Empty connector timeout uses the five-second default.

## Code and Tests

`src/core/core/model/story.py`, `src/core/core/service/misp_auto_update.py`, `src/core/core/service/misp_story_sync.py`, `src/worker/worker/connectors/misp_connector.py`, `src/frontend/frontend/templates/assess/story_edit_content.html`.

Tests: `src/core/tests/application/user_workspace/assessment/test_misp_auto_update.py`, `src/frontend/tests/unit/views/test_story_view.py`, `src/worker/tests/connectors/test_misp_connector.py`.
