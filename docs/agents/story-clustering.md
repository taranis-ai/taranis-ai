# Story Clustering

Load for: Story bot inputs, clustering execution, or grouping results.

## Contracts

`src/worker/worker/bots/story_bot.py` prepares one `llm_bot.tasks.cluster.prepare_cluster` task for the full selected story list using the locked `taranis-llm-bot` dependency. The shared worker runner either runs that task immediately via `asyncio.run` or submits it to OpenRouter batch processing and resumes the RQ job when its result arrives. Provider resolution and failure handling follow [LLM Endpoints](llm-endpoints.md).

Each `ClusterRequest` story contains its original non-empty `id`, its `title`, name-keyed `tags` dictionary, and its `news_items` reduced to `title`, `content`, `published`, `link` and `source` (`CLUSTER_ITEM_FIELDS`); the story's own summary and all other fields are not sent. From these, the library (taranis-llm-bot ≥ 0.2.2) builds one text per story from the earliest-published item: `Title` (the story title when the item has none), `Published` (UTC, `YYYY-MM-DD HH:MM`), `Source` (link hostname without `www.`, credentials or port, else source hostname; unparseable URLs give no host), and `Lead` (first 100 content characters); a story without items is sent with tags only. Missing tags default to `{}`; each tag requires `tag_type`. The library builds the prompt, truncates the text, validates membership, and maps temporary numeric IDs back to original story IDs.

Only clusters with multiple stories are staged for Core's final bot-result submission. The pipeline applies those groups to its shared context so later bots see merged news items before the Core transaction. The pipeline recomputes the survivor’s derived tag map from those items after grouping, preserving source-only tags in subsequent clustering input. Singleton-only results report no clusters; empty input skips inference. Invalid input/output fails with a static message. Immediate execution can attempt one output repair; invalid batch output fails without a repair request. Queue identity, filters, scheduling, and dependencies use the bot UUID workflow.

Core marks the surviving processed stories complete when the staged run commits, including singleton-only results. Later automatic runs skip these stories until collection changes their content or membership; explicit manual selections can force a rerun.

Grouping and moving news items (`Story.group_stories`, `Story.move_items_to_story`) keep report memberships: `ReportStorySyncService.keep_memberships_after_merge` replaces absorbed stories with the surviving story before the empty stories are deleted, because `report_item_story` restricts deleting a linked story. It returns every report that contains a merged story, also when its membership is unchanged. `Story.remove_empty_story` detaches any remaining links with a report revision (`delete_empty_story`). `ReportStorySyncService.record_report_revisions` then records a revision (`group_stories` or `move_items_to_story`) for each of them after `update_stories`, so the snapshot holds the recomputed TLP and status fields. Both run inside the caller's transaction. Deliberate limits: report status such as `completed` is not reset (lifecycle follows #1048).

In the same transaction, grouping and moving news items reassign comments from fully absorbed stories to the surviving story before deleting the empty stories. Comments on stories that retain news items stay on their original story.

Analyst grouping and ungrouping require write access to every affected Story and the reviewed `stories` list of IDs and revisions. Grouping also requires the detail response’s `revision_id` for each Story so a deleted and reimported Story cannot match an old selection. Article ungrouping also requires `expected_owners` keyed by article ID. Versioned story updates precede transfers, which check ownership and append each source’s articles in saved order. A stale revision or changed article owner rolls back the request with HTTP 409. Bot batches commit together. PostgreSQL refreshes each affected story’s search vector once per article statement.

Native Cluster and Open failures redirect to a full grouping page with the submitted order and bookmark context. Retry reads bypass the detail cache and show current stories for review before resubmission. HTMX failures keep the dialog open.

Direct bot grouping skips a source story already absorbed by another merge. Staged bot submissions check every submitted story revision first and return HTTP 409 if any story has disappeared or changed.

## Coverage

`src/worker/tests/bots/test_bots.py::test_story_bot_clusters_via_library` covers real prompts/parsing with mocked responses, reduced inputs, original IDs, empty/singleton results, and timeouts. `tests/bots/test_bot_tasks.py::test_llm_bot_failure_is_safe` covers persisted failures. Neither establishes live model quality. Core report membership during grouping/moving is covered by `src/core/tests/application/user_workspace/assessment/test_story_report_membership.py`.
