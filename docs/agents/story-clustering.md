# Story Clustering

Load for: Story bot inputs, clustering execution, or grouping results.

## Contracts

`src/worker/worker/bots/story_bot.py` prepares one `llm_bot.tasks.cluster.prepare_cluster` task for the full selected story list using the locked `taranis-llm-bot` dependency. The shared worker runner either runs that task immediately via `asyncio.run` or submits it to OpenRouter batch processing and resumes the RQ job when its result arrives. Provider resolution and failure handling follow [LLM Endpoints](llm-endpoints.md).

Each `ClusterRequest` story contains its original non-empty `id`, name-keyed `tags` dictionary, and a `summary` built from its earliest-published news item: `Title`, `Published` (UTC, `YYYY-MM-DD HH:MM`), `Source` (link hostname without `www.`, credentials or port, else source hostname; unparseable URLs give no host), and `Lead` (first 100 content characters); the story's own summary is not sent. Missing tags default to `{}`; each tag requires `tag_type`. Other fields are discarded. The library builds the prompt, truncates summaries, validates membership, and maps temporary numeric IDs back to original story IDs.

Only clusters with multiple stories are staged for Core's final bot-result submission. The pipeline applies those groups to its shared context so later bots see merged news items before the Core transaction. The pipeline recomputes the survivor’s derived tag map from those items after grouping, preserving source-only tags in subsequent clustering input. Singleton-only results report no clusters; empty input skips inference. Invalid input/output fails with a static message. Immediate execution can attempt one output repair; invalid batch output fails without a repair request. Queue identity, filters, scheduling, and dependencies use the bot UUID workflow.

Core marks the surviving processed stories complete when the staged run commits, including singleton-only results. Later automatic runs skip these stories until collection changes their content or membership; explicit manual selections can force a rerun.

Grouping and moving news items (`Story.group_stories`, `Story.move_items_to_story`) keep report memberships: `ReportStorySyncService.keep_memberships_after_merge` replaces absorbed stories with the surviving story before the empty stories are deleted, so the `report_item_story` cascade cannot drop them silently. It returns every report that contains a merged story, also when its membership is unchanged. `ReportStorySyncService.record_report_revisions` then records a revision (`group_stories` or `move_items_to_story`) for each of them after `update_stories`, so the snapshot holds the recomputed TLP and status fields. Both run inside the caller's transaction. Deliberate limits: report status such as `completed` is not reset (lifecycle follows #1048). `ungroup_news_items` is not covered yet: removing all items from a report story still drops it from the report (see #1236).

In the same transaction, grouping and moving news items reassign comments from fully absorbed stories to the surviving story before deleting the empty stories. Comments on stories that retain news items stay on their original story.

Analysts need write access to the destination and every source story when grouping stories or moving articles. Bot grouping uses API-key authentication and runs without an analyst’s permissions. Both paths append articles in caller order with one ownership update. Both ungroup operations lock the original parents before refreshing the selected membership. Bot language updates also lock the expected parent first and return 409 if the article moved.

An explicit move skips requested article IDs missing from the initial lookup and can return 200 after moving the remaining articles. Core returns 409 and rolls back if an article loaded for transfer disappears or changes owners before the ownership update. This also applies when an article had no parent at lookup and another request adopts it. If another grouping has already absorbed a source by the time the stories are locked, analyst grouping returns 404. The direct bot grouping endpoints skip the missing source and can return 200 when the destination still exists. A staged bot run checks every submitted story revision before applying any stage. A missing story or changed revision rolls back the run and returns 409.

Core reloads affected memberships before finalizing a merge and recording revisions. PostgreSQL refreshes each affected parent’s search vector once per article insert or delete statement. For updates, it refreshes the old and new parents only when an article’s story ID, title, or content changes. Worker imports of existing stories commit new items, grouping, and incoming story fields together.

The bot multi-group endpoint applies all groups in a single transaction. A rejected group rolls back earlier merges in the same request. Assess notifications and MISP job refresh run after the batch commits.

## Coverage

`src/worker/tests/bots/test_bots.py::test_story_bot_clusters_via_library` covers real prompts/parsing with mocked responses, reduced inputs, original IDs, empty/singleton results, and timeouts. `tests/bots/test_bot_tasks.py::test_llm_bot_failure_is_safe` covers persisted failures. Neither establishes live model quality. Core report membership during grouping/moving is covered by `src/core/tests/application/user_workspace/assessment/test_story_report_membership.py`.
