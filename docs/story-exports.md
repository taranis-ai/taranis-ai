# Exporting stories

Stories are the primary transfer format. See the [Story transfer guide](https://taranis.ai/docs/assess/story-transfers/) for user workflows, permissions, and limitations; both import screens link to it.

In **Settings → Export Stories**, administrators queue an instance-wide JSON export. **My Tasks** offers the finished JSON array for download until it expires. **Export stories** contains story IDs, creation dates, and news-item IDs, titles, and content. **Export with metadata** also contains story attributes, news-item attributes/tags, and the existing story metadata.

From and To are inclusive bounds on the story's creation date, entered in **your profile timezone**, shown beside the form. The application converts them to UTC using the daylight-saving offset for each date. Empty fields leave that bound open; From alone ends at the current time. Future dates and a To earlier than From are rejected. Times skipped or repeated during a daylight-saving transition are rejected; choose an unambiguous boundary. Core API clients retain the UTC/explicit-offset date contract.

In **Assess → story actions → Share → Export to JSON**, the download contains the selected stories as `{ "total_count": ..., "items": [...] }`. The same action supports bulk selections. Exports read fresh data and include story and news-item attributes. If any selected story is missing or inaccessible, no partial file is downloaded: reload Assess and retry with an accessible selection. Read-only access is sufficient, but every linked source and both story/news-item TLP levels must be accessible.

Both import forms [stage files in Redis](large-file-transfers.md) and queue the import after upload. They are content transfers, not database backups: local ordering, bookmarks, user votes, and report relationships are not restored. Exported news-item arrays reflect the current local display order; import does not change the destination's local ordering policy. Selected exports retain the shared import-field allowlists and omit UI-only fields.

Admin **Import Stories** and Assess **Create from file** share the same importer and help text. Both accept Assess and Admin story exports, with or without metadata, plus existing standalone news-item JSON as a secondary format. Each standalone news item receives a separate new parent story. Imports never merge or overwrite existing content: duplicate IDs or news-item hashes cause the entire import to fail. Standalone news-item export is outside this workflow.

## Implementation and measurement

`Story.to_export_dict()` adds story attributes without calling the detail serializer or querying report counts. Settings metadata and selected exports use batched relationship loading. Worker tags and attributes remain maps for NLP/MISP consumers.

A local SQLite comparison used 50 stories, four news items per story, ten tags per news item, and five runs with the ORM identity map cleared between runs. The old metadata query plus `to_dict()` took a median 50.48 ms and 502 SQL queries; the batched export including story attributes took 16.05 ms and 7 queries. These are local measurements, not production throughput guarantees. To reproduce, seed that dataset in an isolated test database and compare `select(Story).join(NewsItem)` plus `to_dict()` against `StoryService.export_page(ExportStoriesQuery(metadata=True))`, counting `before_cursor_execute` events.
