# News item images

Read when changing image collection, captioning, or Assess image access.

- **Capture.** The worker sends article fields to `POST /worker/news-items/prepare`. Only `needs_images` triggers capture and a second ingest, which rechecks identity and uses the story revision for changes. If a concurrent manual import saved the article first, count invalid captures separately from images discarded as duplicates. An image or alt-text change alone cannot trigger an update. RSS considers enclosures before article markup. Use original feed markup for lazy and responsive images and sanitized text for the news item.
- **Validation.** The worker fully decodes each candidate before upload so it can try a fallback. Core independently decodes incoming captures. Both skip individual failures and log the exception type and URL without credentials, query or fragment.
- **Storage.** Core deduplicates by SHA-256 within the news item. Matching bytes can fill an empty caption from source alt text. Image bytes load only through authenticated content routes. Assess applies story ACL and TLP checks to downloads and caption search in both PostgreSQL and SQLite.
- **Image2Text.** Runs fill missing descriptions. The story editor sends one `story_id` with `missing_image_description=false` to replace successful captions and skip downstream bots. Checkpoint each realtime caption or completed batch. Match Media Miner results by filename. Partial results commit under the story revision check and leave the stage incomplete.
- **Task history.** Core applies captions to the images and strips `image_descriptions` from both standalone output and pipeline stages on task writes and reads. Task permissions alone do not grant story access.
- **TLP.** Selection checks the stored story TLP and each item's effective TLP. After in-memory grouping, the worker checks every original member's snapshot TLP. At download, Core checks the current TLP of the story that owns the requested image in the database.

Start with [worker image selection](../../src/worker/worker/collectors/news_images.py), [Core ingestion](../../src/core/core/service/collection.py), and the [Image2Text bot](../../src/worker/worker/bots/image2text_bot.py). See [capture limits](../osint-sources.md#news-item-images) and [HTTP session rules](http-clients.md).
