# Story Clustering

Load for: Story bot inputs, clustering execution, or grouping results.

## Contracts

`src/worker/worker/bots/story_bot.py` prepares one `llm_bot.tasks.cluster.prepare_cluster` task for the full selected story list using the locked `taranis-llm-bot` dependency. The shared worker runner either runs that task immediately via `asyncio.run` or submits it to OpenRouter batch processing and resumes the RQ job when its result arrives. Provider resolution and failure handling follow [LLM Endpoints](llm-endpoints.md).

Each `ClusterRequest` story contains its original non-empty `id`, name-keyed `tags` dictionary, and nullable `summary`. Missing tags default to `{}`; each tag requires `tag_type`. News-item content and other fields are discarded. The library builds the prompt, truncates summaries, validates membership, and maps temporary numeric IDs back to original story IDs.

Only clusters with multiple stories are staged for Core's final bot-result submission. The pipeline applies those groups to its shared context so later bots see merged news items before the Core transaction. The pipeline recomputes the survivor’s derived tag map from those items after grouping, preserving source-only tags in subsequent clustering input. Singleton-only results report no clusters; empty input skips inference. Invalid input/output fails with a static message. Immediate execution can attempt one output repair; invalid batch output fails without a repair request. Queue identity, filters, scheduling, and dependencies use the bot UUID workflow.

Core marks the surviving processed stories complete when the staged run commits, including singleton-only results. Later automatic runs skip these stories until collection changes their content or membership; explicit manual selections can force a rerun.

Grouping and moving news items (`Story.group_stories`, `Story.move_items_to_story`) keep report memberships: `ReportStorySyncService.keep_memberships_after_merge` replaces absorbed stories with the surviving story before the empty stories are deleted, because the `report_item_story.story_id` foreign key restricts deleting linked stories. It returns every report that contains a merged story, also when its membership is unchanged. `ReportStorySyncService.record_report_revisions` then records a revision (`group_stories` or `move_items_to_story`) for each of them after `update_stories`, so the snapshot holds the recomputed TLP and status fields. Both run inside the caller's transaction. Deliberate limits: report status such as `completed` is not reset (lifecycle follows #1048). `ungroup_news_items` is not covered yet: removing all items from a report story still drops it from the report (see #1236).

In the same transaction, grouping and moving news items reassign comments from fully absorbed stories to the surviving story before deleting the empty stories. Comments on stories that retain news items stay on their original story.

`report_item_story.story_id` is `ON DELETE RESTRICT` (#1258), so deleting a story never drops its report links silently. Deleting a story or its last news item while the story is in a report returns 409 `Story is used in a report`; `Story.commit_deletion` maps a link committed after the report check to the same answer. The startup cleanup and forced OSINT source deletion keep empty stories that are in a report; deleting all stories removes the links first. An empty story in a report is never deleted by `remove_empty_story`, keeps its stored TLP (`refresh_tlp` never lowers it, even for a lower override), and is hidden from users without ACL bypass while source ACLs are active, because its original sources are unknown.

Paths that merge, ungroup, or attach stories lock rows first (#1258): stories via `Story.lock_many`/`lock_select`, then reports via `ReportItem.lock_for_stories`/`lock_select`, each in one id-ordered statement. Keep this order to avoid deadlocks, and keep DISTINCT out of locking queries because PostgreSQL rejects it with FOR UPDATE. Continue with the stories `lock_many` returned: `get_visible_bulk(lock=True)` reports a story created after the lock as missing, and callers that already hold the report lock pass `locked_ids` so no story is locked after the report. SQLite ignores row locks; `test_row_locks_compile_for_postgres` checks the PostgreSQL SQL.

## Coverage

`src/worker/tests/bots/test_bots.py::test_story_bot_clusters_via_library` covers real prompts/parsing with mocked responses, reduced inputs, original IDs, empty/singleton results, and timeouts. `tests/bots/test_bot_tasks.py::test_llm_bot_failure_is_safe` covers persisted failures. Neither establishes live model quality. Core report membership during grouping/moving is covered by `src/core/tests/application/user_workspace/assessment/test_story_report_membership.py`.
